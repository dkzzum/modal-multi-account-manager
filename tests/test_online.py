"""Online account checks: are the credentials accepted, whose are they, when do they expire."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from modal_multi_account_manager.cli import main
from modal_multi_account_manager.errors import ExternalCommandError
from modal_multi_account_manager.modal_cli import ModalCli, TokenInfo, parse_token_info

FAKE_CLI = """#!{python}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("modal client version: 1.6.4")
    sys.exit(0)
with open(os.environ["FAKE_CLI_LOG"], "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
assert sys.argv[1:] == ["token", "info"], sys.argv
import tomllib
profile = os.environ["MODAL_PROFILE"]
token_id = tomllib.load(open(os.environ["MODAL_CONFIG_PATH"], "rb"))[profile]["token_id"]
owner = json.load(open(os.environ["FAKE_CLI_STATE"])).get(token_id)
if owner is None:
    print("Token is invalid: " + token_id + " as-secret-of-" + profile, file=sys.stderr)
    sys.exit(1)
print("Token: " + token_id)
print("Name: laptop")
print("Workspace: " + owner["workspace"] + " (" + owner["id"] + ")")
print("User: someone (us-123)")
print("Created at: 2026-11-22 12:25:14 MSK")
if owner.get("expires"):
    print("Expires at: " + owner["expires"] + " MSK")
"""


class Modal:
    def __init__(self, tmp_path: Path, monkeypatch):
        bin_dir = tmp_path / "cli-bin"
        bin_dir.mkdir()
        (bin_dir / "modal").write_text(FAKE_CLI.format(python=sys.executable), encoding="utf-8")
        (bin_dir / "modal").chmod(0o755)
        self.state = tmp_path / "token-owners.json"
        self.log = tmp_path / "cli-log.txt"
        self.log.write_text("", encoding="utf-8")
        # A globally installed manager of a different version would trip doctor --strict.
        monkeypatch.setenv("PATH", str(bin_dir))
        monkeypatch.setenv("FAKE_CLI_STATE", str(self.state))
        monkeypatch.setenv("FAKE_CLI_LOG", str(self.log))
        self.owners({"ak-alpha": {"workspace": "team-a", "id": "ac-AAA"}, "ak-beta": {"workspace": "team-b", "id": "ac-BBB"}})

    def owners(self, owners: dict) -> None:
        self.state.write_text(json.dumps(owners), encoding="utf-8")

    def calls(self) -> int:
        return len(self.log.read_text(encoding="utf-8").splitlines())


@pytest.fixture
def modal(tmp_path: Path, monkeypatch) -> Modal:
    return Modal(tmp_path, monkeypatch)


@pytest.fixture
def accounts(manager, modal):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    return manager


def online(manager) -> dict[str, dict]:
    return {check["name"]: check for check in manager.doctor(online=True)}


def local_time(moment: datetime) -> str:
    return moment.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def cli(manager, *args: str) -> list[str]:
    return ["--home", str(manager.store.root), "--config-path", str(manager.config_path), *args]


def test_output_of_modal_token_info_is_read():
    info = parse_token_info(
        "Token: ak-123\nName: pomorkom\nWorkspace: danil (ac-P3tUq)\nUser: danil (us-khi)\n"
        "Created at: 2026-11-22 12:25:14 MSK\nExpires at: 2027-01-02 03:04:05 MSK\n"
    )
    assert (info.workspace, info.workspace_id) == ("danil", "ac-P3tUq")
    assert info.expires_at == datetime(2027, 1, 2, 3, 4, 5).astimezone(UTC)

    service = parse_token_info("Token: ak-1\nWorkspace: my team (ac-9)\nService User: bot (su-1)\n")
    assert (service.workspace, service.workspace_id, service.expires_at) == ("my team", "ac-9", None)
    unknown = parse_token_info("something else entirely\nExpires at: soon\n")
    assert (unknown.workspace, unknown.workspace_id, unknown.expires_at) == (None, None, None)


def test_plain_doctor_stays_offline(accounts, modal):
    names = {check["name"] for check in accounts.doctor()}
    assert modal.calls() == 0
    assert not any(name.startswith("account-online") for name in names)


def test_online_doctor_confirms_credentials_and_remembers_the_workspace(accounts, modal, capsys):
    checks = online(accounts)

    assert checks["account-online:alpha"] == {
        "level": "ok",
        "name": "account-online:alpha",
        "message": "Modal accepts the credentials; workspace team-a",
    }
    assert checks["account-online:beta"]["message"].endswith("workspace team-b")
    listed = {item["alias"]: item for item in accounts.list_accounts()["accounts"]}
    assert (listed["alpha"]["workspace"], listed["alpha"]["workspace_id"]) == ("team-a", "ac-AAA")
    assert main(cli(accounts, "list")) == 0
    assert "workspace=team-a" in capsys.readouterr().out
    assert main(cli(accounts, "doctor", "--online", "--strict")) == 0


def test_credentials_of_another_workspace_under_the_same_account_are_reported(accounts, modal, capsys):
    online(accounts)
    # Someone ran `modal token new --profile alpha` while signed in to another workspace.
    accounts.config_path.write_text(
        accounts.config_path.read_text(encoding="utf-8").replace("ak-alpha", "ak-other"), encoding="utf-8"
    )
    modal.owners({"ak-other": {"workspace": "stranger", "id": "ac-ZZZ"}, "ak-beta": {"workspace": "team-b", "id": "ac-BBB"}})
    accounts.sync()

    check = online(accounts)["account-online:alpha"]
    assert check["level"] == "error"
    assert "now belong to workspace stranger, but this account was team-a" in check["message"]
    assert "modal-multi-account-manager capture alpha --profile alpha" in check["message"]
    assert accounts.list_accounts()["accounts"][0]["workspace"] == "team-a", "the recorded workspace is not replaced"

    assert main(cli(accounts, "switch", "alpha", "--verify")) == 1
    assert "belong to workspace stranger, but account 'alpha' was team-a" in capsys.readouterr().err
    assert main(cli(accounts, "doctor", "--online", "--strict")) == 2
    capsys.readouterr()

    # The change was intended: capturing the profile again accepts it.
    accounts.capture("alpha", profile="alpha")
    assert online(accounts)["account-online:alpha"]["message"].endswith("workspace stranger")
    assert main(cli(accounts, "switch", "alpha", "--verify")) == 0
    assert "verify: Modal accepts the credentials (workspace: stranger)" in capsys.readouterr().out


def test_a_new_token_of_the_same_workspace_is_fine(accounts, modal):
    online(accounts)
    accounts.config_path.write_text(
        accounts.config_path.read_text(encoding="utf-8").replace("ak-alpha", "ak-rotated"), encoding="utf-8"
    )
    modal.owners({"ak-rotated": {"workspace": "team-a", "id": "ac-AAA"}, "ak-beta": {"workspace": "team-b", "id": "ac-BBB"}})
    accounts.switch("beta")

    assert online(accounts)["account-online:alpha"]["level"] == "ok"


def test_adding_credentials_on_purpose_forgets_the_old_workspace(accounts, modal):
    online(accounts)
    modal.owners({"ak-new": {"workspace": "team-c", "id": "ac-CCC"}, "ak-beta": {"workspace": "team-b", "id": "ac-BBB"}})

    accounts.add_token_account("alpha", profile=None, token_id="ak-new", token_secret="as-new")

    assert accounts.list_accounts()["accounts"][0]["workspace"] is None
    assert online(accounts)["account-online:alpha"]["message"].endswith("workspace team-c")


def test_rejected_credentials_are_an_error_and_are_not_shown(accounts, modal, capsys):
    modal.owners({"ak-beta": {"workspace": "team-b", "id": "ac-BBB"}})

    check = online(accounts)["account-online:alpha"]

    assert check["level"] == "error"
    assert "Modal did not accept the credentials of account 'alpha'" in check["message"]
    assert "ak-alpha" not in check["message"] and "as-secret-of-alpha" not in check["message"]
    assert accounts.list_accounts()["accounts"][0]["workspace"] is None
    assert main(cli(accounts, "switch", "alpha", "--verify")) == 1
    shown = capsys.readouterr()
    assert "verify: Modal did not accept the credentials" in shown.err
    assert "ak-alpha" not in shown.out + shown.err


@pytest.mark.parametrize("failure", ["rejected", "other-workspace", "missing-id"])
def test_switch_verifies_before_publishing_any_changes(accounts, modal, failure, monkeypatch, capsys):
    accounts.check_account_online("beta")
    if failure == "rejected":
        modal.owners({})
    elif failure == "other-workspace":
        modal.owners({"ak-beta": {"workspace": "elsewhere", "id": "ac-XYZ"}})
    else:
        monkeypatch.setattr(ModalCli, "token_info", lambda self, alias: TokenInfo(None, None, None))

    def snapshot():
        return {p: p.read_bytes() for p in accounts.store.root.rglob("*") if p.is_file()}

    before = snapshot()
    config = accounts.config_path.read_bytes()
    assert main(cli(accounts, "switch", "beta", "--verify")) == 1
    output = capsys.readouterr()
    assert "verify:" in output.err and "active profile:" not in output.out
    assert accounts.current_status()["file_active_profile"] == "alpha"
    assert accounts.config_path.read_bytes() == config and snapshot() == before


def test_verified_switch_checks_the_profile_it_will_restore(accounts, modal):
    accounts.config_path.write_text(accounts.config_path.read_text().split("[beta]")[0])
    assert main(cli(accounts, "switch", "beta", "--verify")) == 0
    assert modal.calls() == 1
    assert accounts.current_status()["file_active_profile"] == "beta"
    assert accounts.store.list_metadata()["beta"]["workspace"] == "team-b"
    accounts.switch("alpha")
    accounts.config_path.write_text(accounts.config_path.read_text().replace("ak-beta", "unrecognized"))
    assert main(cli(accounts, "switch", "beta", "--verify", "--force-snapshot")) == 0
    assert accounts.current_status()["file_active_profile"] == "beta"
    assert "unrecognized" not in accounts.config_path.read_text()


def test_modal_that_does_not_answer_is_an_error(accounts, monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="modal", timeout=30)

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(ExternalCommandError, match="did not answer within 30 seconds"):
        accounts.check_account_online("alpha")


def test_a_profile_missing_from_the_config_is_skipped_and_nothing_is_written(accounts, modal):
    accounts.config_path.write_text('[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n', encoding="utf-8")
    before = accounts.config_path.read_text(encoding="utf-8")

    checks = online(accounts)

    assert checks["account-online:beta"]["level"] == "warn"
    assert "not checked" in checks["account-online:beta"]["message"]
    assert accounts.config_path.read_text(encoding="utf-8") == before
    assert modal.calls() == 1


@pytest.mark.parametrize(
    ("days", "expected"),
    [(30, None), (3, "expires on"), (-2, "expired on")],
)
def test_token_expiry_is_remembered_and_reported_offline_too(accounts, modal, days, expected):
    expires = datetime.now(UTC) + timedelta(days=days, hours=1)
    modal.owners(
        {"ak-alpha": {"workspace": "team-a", "id": "ac-AAA", "expires": local_time(expires)}, "ak-beta": {"workspace": "team-b", "id": "ac-BBB"}}
    )

    first = online(accounts)
    calls = modal.calls()
    offline = {check["name"]: check for check in accounts.doctor()}

    assert modal.calls() == calls, "the plain doctor reports from what was recorded"
    for checks in (first, offline):
        if expected is None:
            assert "token-expiry:alpha" not in checks
        else:
            assert checks["token-expiry:alpha"]["level"] == "warn"
            assert expected in checks["token-expiry:alpha"]["message"]
            assert "modal-multi-account-manager login alpha" in checks["token-expiry:alpha"]["message"]
        assert "token-expiry:beta" not in checks
    recorded = accounts.list_accounts()["accounts"][0]["token_expires_at"]
    assert abs(datetime.fromisoformat(recorded) - expires) < timedelta(seconds=2)


def test_a_recorded_expiry_is_not_applied_to_a_different_token(accounts, modal):
    soon = datetime.now(UTC) + timedelta(days=2)
    modal.owners({"ak-alpha": {"workspace": "team-a", "id": "ac-AAA", "expires": local_time(soon)}})
    online(accounts)
    accounts.config_path.write_text(
        accounts.config_path.read_text(encoding="utf-8").replace("ak-alpha", "ak-rotated"), encoding="utf-8"
    )
    accounts.sync()

    assert "token-expiry:alpha" not in {check["name"] for check in accounts.doctor()}
