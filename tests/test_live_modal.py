"""End-to-end checks on real Modal accounts. Opt-in.

    MODAL_COCKPIT_LIVE_SOURCE=<alias> MODAL_COCKPIT_LIVE_DEST=<alias> pytest -m live

The two aliases must be managed accounts in different workspaces. The tests use the default store
and Modal config (or ``MODAL_COCKPIT_HOME`` / ``MODAL_CONFIG_PATH``), create only volumes named
``mc-live-<random>`` and delete them afterwards, run one small Modal function in the destination
account, and never change the active account.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import textwrap
from pathlib import Path

import pytest

from modal_cockpit.core import ModalCockpit
from modal_cockpit.errors import CockpitError
from modal_cockpit.modal_cli import ModalCli
from modal_cockpit.paths import default_modal_config_path, default_store_home

pytestmark = pytest.mark.live

SOURCE_ENV = "MODAL_COCKPIT_LIVE_SOURCE"
DEST_ENV = "MODAL_COCKPIT_LIVE_DEST"

FILES = {
    "plain.txt": b"hello from the source account\n",
    "empty.dat": b"",
    "nested/deep/weights.bin": secrets.token_bytes(256 * 1024),
    "with space/файл данных.txt": "кириллица\n".encode(),
    "emoji-\N{ROCKET}.txt": b"rocket\n",
    "--help": b"a name that looks like an option\n",
    "$(touch pwned).txt": b"a name that looks like a command substitution\n",
    "line\nbreak.txt": b"a newline in the name\n",
    "back\\slash.txt": b"a backslash in the name\n",
}


@pytest.fixture(scope="module")
def accounts() -> tuple[ModalCockpit, str, str]:
    source, destination = os.environ.get(SOURCE_ENV), os.environ.get(DEST_ENV)
    if not source or not destination:
        pytest.skip(f"set {SOURCE_ENV} and {DEST_ENV} to run the checks on real accounts")
    assert ModalCli.executable(), "the modal CLI is not installed"
    cockpit = ModalCockpit(store_home=default_store_home(), config_path=default_modal_config_path())
    managed = {item["alias"] for item in cockpit.list_accounts()["accounts"]}
    assert {source, destination} <= managed and source != destination
    return cockpit, source, destination


def run_modal(cockpit: ModalCockpit, alias: str, *args: str, timeout: int = 600) -> str:
    completed = subprocess.run(
        [ModalCli.executable(), *args],
        env=cockpit.build_exec_environment(alias),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    output = cockpit.modal.redact_for_alias(completed.stdout + completed.stderr, alias)
    assert completed.returncode == 0, output[-2000:]
    return output


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def remote_files(cockpit: ModalCockpit, alias: str, volume: str, scratch: Path) -> dict[str, int]:
    inventory = cockpit.volumes.inventory_volume(alias, volume, collision_root=scratch)
    return {path: size for path, (kind, size) in inventory.items() if kind == "file"}


def test_tokens_are_valid_and_accounts_are_different_workspaces(accounts):
    cockpit, source, destination = accounts
    workspaces = []
    for alias in (source, destination):
        match = re.search(r"Workspace:\s*(\S+)", run_modal(cockpit, alias, "token", "info", timeout=60))
        assert match, f"modal token info for {alias} shows no workspace"
        workspaces.append(match.group(1))
    assert workspaces[0] != workspaces[1]


def test_volume_moves_to_the_other_account_and_work_continues_there(accounts, tmp_path: Path):
    cockpit, source, destination = accounts
    volume = f"mc-live-{secrets.token_hex(4)}"
    active_before = cockpit.current_status()["file_active_profile"]
    tree = tmp_path / "tree"
    for name, data in FILES.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    expected_sizes = {name: len(data) for name, data in FILES.items()}
    expected_hashes = {name: sha256(data) for name, data in FILES.items()}

    try:
        cockpit.modal.create_volume(source, volume)
        cockpit.modal.run(source, ["volume", "put", volume, str(tree), "/."])

        result = cockpit.transfer_volume(source, destination, volume, verify=True)
        assert result["verified"] is True and result["created_volume"] is True
        assert (result["files"], result["bytes"]) == (len(FILES), sum(expected_sizes.values()))

        # The destination holds exactly the source files, checked without the transfer's own verification.
        assert remote_files(cockpit, destination, volume, tmp_path) == expected_sizes
        download = tmp_path / "download"
        download.mkdir()
        cockpit.modal.run(destination, ["volume", "get", volume, "/", str(download)])
        downloaded = {
            path.relative_to(download).as_posix(): sha256(path.read_bytes())
            for path in download.rglob("*")
            if path.is_file()
        }
        assert downloaded == expected_hashes

        # The source is untouched, and a second copy needs explicit consent to overwrite.
        assert remote_files(cockpit, source, volume, tmp_path) == expected_sizes
        with pytest.raises(CockpitError, match="already has data"):
            cockpit.transfer_volume(source, destination, volume, verify=True)
        assert cockpit.transfer_volume(source, destination, volume, verify=True, force=True)["verified"] is True

        # Work continues in the destination account: a function there mounts the volume and reads every file.
        app = tmp_path / "live_app.py"
        app.write_text(
            textwrap.dedent(
                f"""
                import hashlib, json, os
                import modal

                app = modal.App({volume!r})
                volume = modal.Volume.from_name({volume!r})

                @app.function(volumes={{"/data": volume}})
                def digests() -> dict:
                    found = {{}}
                    for root, _dirs, files in os.walk("/data"):
                        for name in files:
                            path = os.path.join(root, name)
                            with open(path, "rb") as handle:
                                found[os.path.relpath(path, "/data")] = hashlib.sha256(handle.read()).hexdigest()
                    return found

                @app.local_entrypoint()
                def main():
                    print("MC_LIVE_RESULT " + json.dumps(digests.remote(), sort_keys=True))
                """
            ),
            encoding="utf-8",
        )
        output = run_modal(cockpit, destination, "run", str(app))
        line = next(line for line in output.splitlines() if line.startswith("MC_LIVE_RESULT "))
        assert json.loads(line.removeprefix("MC_LIVE_RESULT ")) == expected_hashes
    finally:
        for alias in (source, destination):
            cockpit.modal.run(alias, ["volume", "delete", "--yes", "--allow-missing", volume], capture_output=True)

    for alias in (source, destination):
        assert volume not in cockpit.list_volume_names(alias)
    assert cockpit.current_status()["file_active_profile"] == active_before
    assert [check for check in cockpit.doctor() if check["level"] != "ok"] == []
