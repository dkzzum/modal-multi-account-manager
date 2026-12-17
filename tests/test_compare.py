"""``compare``: what one account has that another lacks."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from modal_cockpit.cli import main
from modal_cockpit.errors import CockpitError, ExternalCommandError

FAKE_CLI = """#!{python}
import json, os, sys
state = json.load(open(os.environ["FAKE_MODAL_STATE"]))
kind, command, *options = sys.argv[1:]
assert command == "list" and "--json" in options, sys.argv
environment = options[options.index("-e") + 1] if "-e" in options else None
rows = state.get("cli", {{}}).get(os.environ["MODAL_PROFILE"], {{}}).get(kind, [])
if isinstance(rows, str):
    print(rows)
else:
    print(json.dumps([row for row in rows if row.get("environment") == environment or kind == "environment"]))
"""


@pytest.fixture
def accounts(cockpit, fake_modal, tmp_path: Path, monkeypatch):
    cockpit.add_token_account("old", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    cockpit.add_token_account("new", profile=None, token_id="ak-beta", token_secret="as-beta")
    bin_dir = tmp_path / "cli-bin"
    bin_dir.mkdir()
    (bin_dir / "modal").write_text(FAKE_CLI.format(python=sys.executable), encoding="utf-8")
    (bin_dir / "modal").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    return cockpit


def state(old_cli: dict, new_cli: dict, old_volumes: dict, new_volumes: dict) -> dict:
    return {
        "profiles": {"old": {"volumes": old_volumes}, "new": {"volumes": new_volumes}},
        "cli": {"old": old_cli, "new": new_cli},
    }


def run(cockpit, *args: str) -> list[str]:
    return ["--home", str(cockpit.store.root), "--config-path", str(cockpit.config_path), "compare", "old", "new", *args]


def test_reports_everything_the_destination_lacks(accounts, fake_modal, capsys):
    fake_modal.write(
        state(
            old_cli={
                "secret": [{"name": "api-key"}, {"name": "shared"}],
                "app": [
                    {"description": "web", "state": "deployed"},
                    {"description": "scratch", "state": "stopped"},
                    {"description": "both", "state": "deployed"},
                ],
                "environment": [{"name": "main"}, {"name": "staging"}],
            },
            new_cli={
                "secret": [{"name": "shared"}, {"name": "only-new"}],
                "app": [{"description": "both", "state": "deployed"}],
                "environment": [{"name": "main"}],
            },
            old_volumes={"copied": {"a": "1", "b": "22"}, "partial": {"a": "1", "b": "22", "c": "333"}, "absent": {"x": "1"}},
            new_volumes={"copied": {"a": "1", "b": "22", "extra": "kept"}, "partial": {"a": "1", "b": "changed"}, "unrelated": {}},
        )
    )
    before = fake_modal.read()

    report = accounts.compare("old", "new")

    assert fake_modal.read() == before
    assert report["ready"] is False
    assert report["volumes"]["missing"] == ["absent"]
    assert report["volumes"]["same"] == ["copied"]
    assert report["volumes"]["extra"] == ["unrelated"]
    assert report["volumes"]["different"] == [{"name": "partial", "missing_files": 1, "different_files": 1}]
    assert report["volumes"]["source"]["partial"] == {"files": 3, "bytes": 6}
    assert report["secrets"] == {"missing": ["api-key"], "same": ["shared"], "extra": ["only-new"]}
    assert report["apps"] == {"missing": ["web"], "same": ["both"], "extra": []}
    assert report["environments"] == {"missing": ["staging"], "same": ["main"], "extra": []}

    assert main(run(accounts)) == 1
    text = capsys.readouterr().out
    assert "missing in new: absent (1 files, 1 B)" in text
    assert "incomplete in new: partial (3 files, 6 B); 1 files missing, 1 files of another size" in text
    assert "copy them with: modal-cockpit transfer old new absent partial" in text
    assert "missing in new: api-key" in text and "Modal does not reveal secret values" in text
    assert "missing in new: web" in text and "missing in new: staging" in text
    assert "new does not have everything old has yet" in text


def test_a_complete_destination_is_ready(accounts, fake_modal, capsys):
    cli = {"secret": [{"name": "s"}], "app": [{"description": "web", "state": "deployed"}], "environment": [{"name": "main"}]}
    fake_modal.write(state(cli, cli, {"data": {"a": "1"}}, {"data": {"a": "1"}, "more": {}}))

    assert main(run(accounts, "--json")) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ready"] is True and report["volumes"]["same"] == ["data"]

    assert main(run(accounts)) == 0
    assert "new has everything old has" in capsys.readouterr().out


def test_a_volume_that_only_differs_in_one_file_size_is_not_ready(accounts, fake_modal, capsys):
    cli = {"environment": [{"name": "main"}]}
    fake_modal.write(state(cli, cli, {"data": {"a": "1", "b": "22"}}, {"data": {"a": "1", "b": "truncated"}}))

    report = accounts.compare("old", "new")

    assert report["volumes"]["different"] == [{"name": "data", "missing_files": 0, "different_files": 1}]
    assert report["volumes"]["same"] == [] and report["ready"] is False
    assert main(run(accounts)) == 1
    assert "incomplete in new: data (2 files, 3 B); 0 files missing, 1 files of another size" in capsys.readouterr().out


def test_environments_are_passed_to_modal(accounts, fake_modal):
    fake_modal.write(
        state(
            old_cli={"secret": [{"name": "prod-key", "environment": "prod"}, {"name": "default-key"}]},
            new_cli={"secret": [{"name": "prod-key", "environment": "backup"}]},
            old_volumes={},
            new_volumes={},
        )
    )

    report = accounts.compare("old", "new", source_environment="prod", destination_environment="backup")

    assert report["secrets"] == {"missing": [], "same": ["prod-key"], "extra": []}
    assert {record["environment"] for record in fake_modal.log("list_volumes")} == {"prod", "backup"}


def test_same_files_do_not_hide_a_volume_version_mismatch(accounts, fake_modal, capsys):
    data = {"data": {"a": "same"}}
    fake_modal.write({**state({}, {}, data, data), "fs_versions": {"old:data": 2, "new:data": 1}})
    assert main(run(accounts, "--json")) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ready"] is False and result["volumes"]["same"] == []
    assert result["volumes"]["fs_versions"]["data"] == {"source": 2, "destination": 1}
    assert main(run(accounts)) == 1
    report = capsys.readouterr().out
    assert "VolumeFS v2 -> v1" in report and "copy them with" not in report


def test_previews_do_not_restore_or_sync_live_profiles(accounts, fake_modal):
    fake_modal.write(state({}, {}, {"data": {}, "extra": {}}, {}))
    accounts.config_path.write_text(accounts.config_path.read_text().split("[new]")[0] + 'environment = "prod"\n')

    def snapshot():
        return {p: p.read_bytes() for p in accounts.store.root.rglob("*") if p.is_file()}

    config = accounts.config_path.read_bytes()
    before = snapshot()
    assert not accounts.compare("old", "new")["ready"]
    assert accounts.transfer_volume("old", "new", "data", dry_run=True)["create_volume"]
    assert len(accounts.transfer_volumes("old", "new", dry_run=True)) == 2
    assert accounts.config_path.read_bytes() == config and snapshot() == before
    assert not list(accounts.store.root.glob("profile-check-*"))


def test_same_account_and_unreadable_listings_are_errors(accounts, fake_modal):
    fake_modal.write(state({"secret": "not json"}, {}, {}, {}))
    with pytest.raises(CockpitError, match="two different accounts"):
        accounts.compare("old", "old")
    with pytest.raises(ExternalCommandError, match="modal secret list returned invalid JSON"):
        accounts.compare("old", "new")
