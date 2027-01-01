"""``compare``: what one account has that another lacks."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from modal_multi_account_manager.cli import main
from modal_multi_account_manager.errors import AccountManagerError, ExternalCommandError

from .conftest import read_toml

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
def accounts(manager, fake_modal, tmp_path: Path, monkeypatch):
    manager.add_token_account("old", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("new", profile=None, token_id="ak-beta", token_secret="as-beta")
    bin_dir = tmp_path / "cli-bin"
    bin_dir.mkdir()
    (bin_dir / "modal").write_text(FAKE_CLI.format(python=sys.executable), encoding="utf-8")
    (bin_dir / "modal").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    return manager


def state(old_cli: dict, new_cli: dict, old_volumes: dict, new_volumes: dict) -> dict:
    return {
        "profiles": {"old": {"volumes": old_volumes}, "new": {"volumes": new_volumes}},
        "cli": {"old": old_cli, "new": new_cli},
    }


def run(manager, *args: str) -> list[str]:
    return ["--home", str(manager.store.root), "--config-path", str(manager.config_path), "compare", "old", "new", *args]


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
    assert "copy them with: modal-multi-account-manager transfer old new absent partial" in text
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


def test_read_only_checksums_detect_equal_size_edits_without_reading_known_differences(accounts, fake_modal, capfd):
    source = {"same": "ok", "empty": "", "changed": "old", "short": "long", "absent": "1"}
    destination = {"same": "ok", "empty": "", "changed": "new", "short": "x", "extra": "keep"}
    fake_modal.write(state({}, {}, {"data": source}, {"data": destination}))
    before = fake_modal.read()
    config = accounts.config_path.read_bytes()
    store = {p: p.read_bytes() for p in accounts.store.root.rglob("*") if p.is_file()}
    assert main(run(accounts, "data", "--checksum", "--json")) == 1
    captured = capfd.readouterr()
    result = json.loads(captured.out)
    assert not result["ready"] and result["scope"] == "volumes"
    assert result["volumes"]["checksums"]["data"] == {
        "files": 3, "bytes_per_side": 5, "mismatches": 1, "examples": ["changed"],
    }
    assert result["volumes"]["different"] == [
        {"name": "data", "missing_files": 1, "different_files": 1, "checksum_mismatches": 1}
    ]
    assert "SHA-256" in captured.err
    assert sorted((r["profile"], r["path"]) for r in fake_modal.log("read_file")) == [
        (account, name) for account in ("new", "old") for name in ("changed", "empty", "same")
    ]
    assert not fake_modal.log("download", "create_volume", "upload", "remote_call")
    assert accounts.config_path.read_bytes() == config and fake_modal.read() == before
    assert store == {p: p.read_bytes() for p in accounts.store.root.rglob("*") if p.is_file()}


def test_renamed_and_filtered_comparison_does_not_check_unrelated_resources(accounts, fake_modal, capfd):
    fake_modal.write(state(
        {"secret": "unavailable"}, {}, {"data": {"a": "abc", "ignore": "other"}, "skip": {"f": "x"}},
        {"renamed": {"a": "def", "ignore": "x"}},
    ))
    args = ("data", "--dest-volume", "renamed", "--exclude", "ignore", "--source-env", "train", "--dest-env", "backup")
    assert main(run(accounts, *args, "--json")) == 0
    report = json.loads(capfd.readouterr().out)
    assert "secrets" not in report and report["volumes"]["same"] == ["data"]
    assert report["destination_volume"] == "renamed"
    assert not fake_modal.log("read_file")
    assert main(run(accounts, *args, "--checksum", "--workers", "1")) == 1
    text = capfd.readouterr().out
    assert "data -> renamed" in text and "1 SHA-256 mismatch" in text and "'a'" in text
    assert "--dest-volume renamed" in text and "--exclude ignore" in text and "--verify-full" in text
    assert "--source-env train" in text and "--dest-env backup" in text
    assert "--force" not in text and "has everything" not in text
    assert {(r["volume"], r["environment"]) for r in fake_modal.log("listdir")} == {
        ("data", "train"), ("renamed", "backup"),
    }
    fake_modal.set_file("new", "renamed", "a", "abc")
    assert main(run(accounts, *args, "--checksum")) == 0


def test_volumes_only_comparison_is_not_a_claim_about_the_entire_account(accounts, fake_modal, capfd):
    data = {"a": {}, "b": {"key": "value"}}
    fake_modal.write(state({"secret": [{"name": "must-recreate"}]}, {}, data, data))
    assert main(run(accounts, "--volumes-only", "--checksum")) == 0
    text = capfd.readouterr().out
    assert "selected volumes" in text and "has everything" not in text
    assert main(run(accounts, "--checksum")) == 1
    assert "must-recreate" in capfd.readouterr().out
    assert main(run(accounts, "nonexistent")) == 2
    assert main(run(accounts, "a", "b", "--dest-volume", "copy")) == 2


def test_checksum_fails_closed_on_bad_reads_even_if_both_sides_return_the_same_bad_size(accounts, fake_modal):
    data = {"data": {"file": "good"}}
    fake_modal.write({**state({}, {}, data, data), "corrupt_downloads": {"old:data": True, "new:data": True}})
    with pytest.raises(AccountManagerError, match="size changed"):
        accounts.compare("old", "new", checksum=True)
    fake_modal.change(corrupt_downloads={}, fail_reads={"new:data": ["file"]})
    with pytest.raises(ExternalCommandError, match="injected read failure"):
        accounts.compare("old", "new", checksum=True)


@pytest.mark.parametrize("options", [[], ["--json"]])
def test_checksum_examples_redact_both_accounts(accounts, fake_modal, capfd, options):
    markers = {"old": "fixture-left", "new": "fixture-right"}
    for alias, marker in markers.items():
        accounts.import_profile_section(alias, profile=None, section={"access_token": marker}, reason="test")
    path = "/".join((*markers.values(), "weights.bin"))
    fake_modal.write(state({}, {}, {"data": {path: "a"}}, {"data": {path: "b"}}))

    assert main(run(accounts, "data", "--checksum", *options)) == 1
    captured = capfd.readouterr()
    assert "[redacted]/[redacted]/weights.bin" in captured.out
    assert not any(marker in captured.out + captured.err for marker in markers.values())


@pytest.mark.parametrize("action", ["compare", "dry-run", "failed-compare"])
def test_previews_pass_only_the_selected_profile_to_each_process(accounts, fake_modal, monkeypatch, action):
    data = {"data": {"weights.bin": "sample"}}
    fake_modal.write(state({}, {}, data, data))
    seen = {}
    spawn = subprocess.Popen

    def check_config(*args, **kwargs):
        env = kwargs["env"]
        profile = env["MODAL_PROFILE"]
        path = Path(env["MODAL_CONFIG_PATH"])
        assert path != accounts.config_path
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert list(read_toml(path)) == [profile]
        assert seen.setdefault(profile, path) == path
        return spawn(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", check_config)
    if action == "dry-run":
        accounts.transfer_volume("old", "new", "data", dry_run=True)
    elif action == "failed-compare":
        fake_modal.change(fail_reads={"new:data": ["weights.bin"]})
        with pytest.raises(ExternalCommandError, match="injected read failure"):
            accounts.compare("old", "new", checksum=True)
    else:
        assert accounts.compare("old", "new", checksum=True)["ready"]
    assert set(seen) == {"old", "new"} and seen["old"] != seen["new"]
    assert all(not path.parent.exists() for path in seen.values())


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
    with pytest.raises(AccountManagerError, match="two different accounts"):
        accounts.compare("old", "old")
    with pytest.raises(ExternalCommandError, match="modal secret list returned invalid JSON"):
        accounts.compare("old", "new")
