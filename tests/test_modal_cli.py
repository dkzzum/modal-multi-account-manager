"""ModalCli: how modal-cockpit calls the Modal CLI and reads its output, checked with a fake ``modal``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from modal_cockpit.errors import ExternalCommandError
from modal_cockpit.modal_cli import ModalCli
from modal_cockpit.transfer import VolumeTransfer

from .conftest import read_toml


def fake_modal(tmp_path: Path, monkeypatch, script: str) -> None:
    bin_dir = tmp_path / "fake-modal-bin"
    bin_dir.mkdir()
    modal = bin_dir / "modal"
    modal.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    modal.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])


def test_ls_filenames_are_decoded_the_way_modal_escapes_them(cockpit, tmp_path: Path, monkeypatch):
    names = ["plain.txt", "файл данных.txt", "caf\xe9.txt", "line\nbreak.txt", "back\\slash.txt", "emoji-\N{ROCKET}.bin"]

    def as_modal_prints(name: str) -> str:
        return name.encode("unicode_escape").decode("utf-8")

    assert [ModalCli.decode_ls_path(as_modal_prints(name)) for name in names] == names

    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    monkeypatch.setattr(VolumeTransfer, "_filesystem_collision_flags", lambda self, root: (False, False))
    monkeypatch.setattr(
        cockpit.modal,
        "list_volume_entries",
        lambda *a, **k: [{"filename": as_modal_prints(name), "type": "file", "size": 1} for name in names],
    )
    assert sorted(cockpit.volumes.inventory_volume("alpha", "data", collision_root=tmp_path)) == sorted(names)


def test_modal_output_redacts_credentials_that_do_not_look_like_tokens(cockpit, tmp_path: Path, monkeypatch, capfd):
    secrets = {
        "oauth_refresh_token": "refresh-value-123456",
        "oauth_client_id": "client-id-123456",
        "oauth_jwt_key": "jwt-key-value-123456",
    }
    cockpit.import_profile_section("sso", profile=None, section=secrets, activate=True, reason="test")
    fake_modal(tmp_path, monkeypatch, f'echo "leak {" ".join(secrets.values())}"\necho "leak {" ".join(secrets.values())}" >&2\nexit 3\n')

    with pytest.raises(ExternalCommandError) as streamed:
        cockpit.modal.run("sso", ["volume", "get"])
    with pytest.raises(ExternalCommandError) as captured:
        cockpit.modal.run("sso", ["volume", "list"], capture_output=True)

    shown = capfd.readouterr()
    everything = shown.out + shown.err + str(streamed.value) + str(captured.value)
    assert [value for value in secrets.values() if value in everything] == []
    assert "[redacted]" in shown.err and "[redacted]" in str(captured.value)


def test_modal_command_restores_a_profile_missing_from_the_config_first(cockpit, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    cockpit.config_path.write_text('[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n', encoding="utf-8")
    fake_modal(tmp_path, monkeypatch, 'grep -q "^\\[$MODAL_PROFILE\\]" "$MODAL_CONFIG_PATH" || exit 9\n')

    cockpit.modal.run("beta", ["volume", "list"], capture_output=True)

    config = read_toml(cockpit.config_path)
    assert config["beta"] == {"token_id": "ak-beta", "token_secret": "as-beta"}
    assert config["alpha"]["active"] is True


@pytest.mark.parametrize(
    ("printed", "level"),
    [
        ("modal client version: 1.6.0", "ok"),
        ("modal client version: 1.7.0", "ok"),
        ("modal client version: 1.5.9", "warn"),
        ("no version here", "warn"),
    ],
)
def test_doctor_reports_whether_the_modal_cli_is_recent_enough(cockpit, tmp_path: Path, monkeypatch, printed, level):
    fake_modal(tmp_path, monkeypatch, f'echo "{printed}"\n')
    check = next(item for item in cockpit.doctor() if item["name"] == "modal-cli-version")
    assert check["level"] == level
