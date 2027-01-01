"""ModalCli: how modal-multi-account-manager calls the Modal CLI and reads its output, checked with a fake ``modal``."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from modal_multi_account_manager.errors import ExternalCommandError

from .conftest import read_toml


def fake_modal(tmp_path: Path, monkeypatch, script: str) -> None:
    bin_dir = tmp_path / "fake-modal-bin"
    bin_dir.mkdir()
    modal = bin_dir / "modal"
    modal.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    modal.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])


def test_modal_output_redacts_credentials_that_do_not_look_like_tokens(manager, tmp_path: Path, monkeypatch, capfd):
    secrets = {
        "oauth_refresh_token": "refresh-value-123456",
        "oauth_client_id": "client-id-123456",
        "oauth_jwt_key": "jwt-key-value-123456",
    }
    manager.import_profile_section("sso", profile=None, section=secrets, activate=True, reason="test")
    fake_modal(tmp_path, monkeypatch, f'echo "leak {" ".join(secrets.values())}"\necho "leak {" ".join(secrets.values())}" >&2\nexit 3\n')

    with pytest.raises(ExternalCommandError) as streamed:
        manager.modal.run("sso", ["volume", "get"])
    with pytest.raises(ExternalCommandError) as captured:
        manager.modal.run("sso", ["volume", "list"], capture_output=True)

    shown = capfd.readouterr()
    everything = shown.out + shown.err + str(streamed.value) + str(captured.value)
    assert [value for value in secrets.values() if value in everything] == []
    assert "[redacted]" in shown.err and "[redacted]" in str(captured.value)


def test_modal_command_restores_a_profile_missing_from_the_config_first(manager, tmp_path: Path, monkeypatch):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    manager.config_path.write_text('[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n', encoding="utf-8")
    fake_modal(tmp_path, monkeypatch, 'grep -q "^\\[$MODAL_PROFILE\\]" "$MODAL_CONFIG_PATH" || exit 9\n')

    manager.modal.run("beta", ["volume", "list"], capture_output=True)

    config = read_toml(manager.config_path)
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
def test_doctor_reports_whether_the_modal_cli_is_recent_enough(manager, tmp_path: Path, monkeypatch, printed, level):
    fake_modal(tmp_path, monkeypatch, f'echo "{printed}"\n')
    check = next(item for item in manager.doctor() if item["name"] == "modal-cli-version")
    assert check["level"] == level
