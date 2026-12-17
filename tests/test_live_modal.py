"""End-to-end checks on real Modal accounts. Opt-in.

    MODAL_COCKPIT_LIVE_SOURCE=<alias> MODAL_COCKPIT_LIVE_DEST=<alias> pytest -m live

The two aliases must be managed accounts in different workspaces. The tests use the default store
and Modal config (or ``MODAL_COCKPIT_HOME`` / ``MODAL_CONFIG_PATH``), create only volumes named
``mc-live-<random>`` and delete them and their transfer state afterwards, run small Modal functions
in the destination account, and never change the active account. The remote test sends the token of
the source account to a container of the destination account, as ``transfer --remote`` does.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import textwrap
from contextlib import ExitStack
from pathlib import Path

import pytest

from modal_cockpit.core import ModalCockpit
from modal_cockpit.errors import CockpitError, ExternalCommandError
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
    "Case.txt": b"upper\n",
    "case.txt": b"lower\n",
    "emoji-\N{ROCKET}.txt": b"rocket\n",
    "--help": b"a name that looks like an option\n",
    "$(touch pwned).txt": b"a name that looks like a command substitution\n",
    "line\nbreak.txt": b"a newline in the name\n",
    "back\\slash.txt": b"a backslash in the name\n",
}
EXPECTED = {name: (len(data), hashlib.sha256(data).hexdigest()) for name, data in FILES.items()}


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


@pytest.fixture
def scenario(accounts, tmp_path: Path):
    """A fresh source volume holding ``FILES``; both volumes and the transfer state are removed afterwards."""

    cockpit, source, destination = accounts
    volume = f"mc-live-{secrets.token_hex(4)}"
    active_before = cockpit.current_status()["file_active_profile"]
    staged = []
    for index, (name, data) in enumerate(FILES.items()):
        local = tmp_path / f"{index:03d}"
        local.write_bytes(data)
        staged.append((name, local))
    def remove_test_volume(alias: str) -> None:
        cockpit.modal.run(alias, ["volume", "delete", "--yes", "--allow-missing", volume], capture_output=True)

    with ExitStack() as cleanup:
        cockpit.sdk.create_volume(source, volume)
        cleanup.callback(remove_test_volume, source)
        cockpit.sdk.upload(source, volume, staged)
        plan, state = cockpit.volumes.plan_volume(source, destination, volume)
        assert plan.create_volume and not state.path.exists(), "test destination or migration record already exists"
        cleanup.callback(state.path.unlink, missing_ok=True)
        cleanup.callback(remove_test_volume, destination)
        yield cockpit, source, destination, volume
    for alias in (source, destination):
        assert volume not in cockpit.list_volume_names(alias)
    assert cockpit.current_status()["file_active_profile"] == active_before
    assert [check for check in cockpit.doctor() if check["level"] != "ok"] == []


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


def contents(cockpit: ModalCockpit, alias: str, volume: str) -> dict[str, tuple[int, str]]:
    """Size and SHA-256 of every file in a volume, read through the Modal API independently of a transfer."""

    names = sorted(cockpit.sdk.inventory(alias, volume).files)
    return dict(zip(names, cockpit.sdk.hash(alias, volume, names), strict=True))


def test_tokens_are_valid_and_accounts_are_different_workspaces(accounts):
    cockpit, source, destination = accounts
    workspaces = []
    for alias in (source, destination):
        match = re.search(r"Workspace:\s*(\S+)", run_modal(cockpit, alias, "token", "info", timeout=60))
        assert match, f"modal token info for {alias} shows no workspace"
        workspaces.append(match.group(1))
    assert workspaces[0] != workspaces[1]


def test_volume_moves_through_this_computer_survives_an_interruption_and_work_continues(scenario, tmp_path, monkeypatch):
    cockpit, source, destination, volume = scenario
    cockpit.volumes.local_batch_files = 4

    plan = cockpit.transfer_volume(source, destination, volume, dry_run=True)
    assert (plan["copy_files"], plan["create_volume"], plan["needs_force"]) == (len(FILES), True, False)
    assert volume not in cockpit.list_volume_names(destination)

    # The second portion fails to upload, as a dropped connection would make it fail.
    upload, calls = cockpit.sdk.upload, []

    def flaky_upload(alias, name, files, **options):
        calls.append(len(files))
        if len(calls) == 2:
            raise ExternalCommandError("simulated network failure")
        return upload(alias, name, files, **options)

    with monkeypatch.context() as patch:
        patch.setattr(cockpit.sdk, "upload", flaky_upload)
        with pytest.raises(ExternalCommandError, match="simulated network failure"):
            cockpit.transfer_volume(source, destination, volume, verify=True)
    assert len(cockpit.sdk.inventory(destination, volume).files) == 4

    result = cockpit.transfer_volume(source, destination, volume, verify=True)
    assert (result["copied_files"], result["skipped_files"], result["verified"]) == (len(FILES) - 4, 4, True)
    assert contents(cockpit, destination, volume) == EXPECTED
    assert contents(cockpit, source, volume) == EXPECTED

    again = cockpit.transfer_volume(source, destination, volume, verify=True)
    assert (again["copied_files"], again["skipped_files"]) == (0, len(FILES))
    with pytest.raises(CockpitError, match="already has data"):
        cockpit.transfer_volume(source, destination, volume, resume=False)

    comparison = cockpit.compare(source, destination)
    assert volume in comparison["volumes"]["same"]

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
    assert json.loads(line.removeprefix("MC_LIVE_RESULT ")) == {name: digest for name, (_size, digest) in EXPECTED.items()}


def test_volume_moves_inside_modal(scenario):
    cockpit, source, destination, volume = scenario
    cockpit.volumes.remote_batch_files = 6

    result = cockpit.transfer_volume(source, destination, volume, remote=True, verify=True)

    assert (result["mode"], result["copied_files"], result["verified"]) == ("remote", len(FILES), True)
    assert contents(cockpit, destination, volume) == EXPECTED
    assert contents(cockpit, source, volume) == EXPECTED
    again = cockpit.transfer_volume(source, destination, volume, remote=True, verify=True)
    assert (again["copied_files"], again["skipped_files"]) == (0, len(FILES))
    full = cockpit.transfer_volume(source, destination, volume, remote=True, verify_full=True)
    assert full["verified"] and full["copied_files"] == 0 and full["skipped_files"] == len(FILES)
    assert volume in cockpit.compare(source, destination)["volumes"]["same"]
