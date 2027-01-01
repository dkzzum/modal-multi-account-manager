"""Volume transfer, driven through the real helper scripts and a fake ``modal`` package."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from modal_multi_account_manager.cli import main
from modal_multi_account_manager.core import ModalMultiAccountManager
from modal_multi_account_manager.errors import AccountManagerError, ExternalCommandError
from modal_multi_account_manager.modal_sdk import interpreter_of
from modal_multi_account_manager.transfer import (
    STATE_KIND,
    PlannedFile,
    TransferState,
    batches,
)

FILES = {"a.txt": "alpha", "b/c.txt": "nested", "b/d.bin": {"hex": "00ff10"}, "e.txt": "", "f.txt": "last one"}


def seed(manager: ModalMultiAccountManager) -> list[str]:
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    messages: list[str] = []
    manager.volumes.report = messages.append
    return messages


def volumes(alpha: dict | None = None, beta: dict | None = None) -> dict:
    return {"profiles": {"alpha": {"volumes": alpha or {}}, "beta": {"volumes": beta or {}}}}


def paths(records: list[dict]) -> list[str]:
    return sorted(path for record in records for path in record.get("paths", [record.get("path")]) if path)


# ---------------------------------------------------------------------------------------------- copying


def test_copies_files_creates_the_destination_and_leaves_the_source_alone(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"data": dict(FILES)})
    state["fs_versions"] = {"alpha:data": 2}
    fake_modal.write(state)

    result = manager.transfer_volume("alpha", "beta", "data")

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert fake_modal.volumes("alpha") == {"data": FILES}
    assert result == {
        "source_account": "alpha",
        "destination_account": "beta",
        "source_volume": "data",
        "destination_volume": "data",
        "created_volume": True,
        "mode": "local",
        "files": 5,
        "directories": 1,
        "bytes": 22,
        "copied_files": 5,
        "copied_bytes": 22,
        "skipped_files": 0,
        "skipped_bytes": 0,
        "verified": False,
        "dry_run": False,
    }
    created = fake_modal.log("create_volume")
    assert [(item["profile"], item["volume"], item["fs_version"]) for item in created] == [("beta", "data", 2)]
    assert [path.name for path in (manager.store.root / "tmp").iterdir()] == []


def test_awkward_names_and_contents_round_trip(manager, fake_modal):
    seed(manager)
    tricky = {
        "Foo.txt": "upper",
        "foo.txt": "lower",
        ".hidden": "dot",
        "empty": "",
        "файл данных.txt": "кириллица",
        "caf\u00e9/e\u0301.txt": "two spellings of an accent",
        "line\nbreak.txt": "newline",
        "back\\slash.txt": "backslash",
        "--help": "looks like an option",
        "$(touch pwned).txt": "looks like a command",
        "emoji-\N{ROCKET}.bin": {"hex": "00ff00ff"},
    }
    fake_modal.write(volumes(alpha={"data": tricky}))

    result = manager.transfer_volume("alpha", "beta", "data", destination_volume="copy", verify=True)

    assert fake_modal.volumes("beta") == {"copy": tricky}
    assert result["verified"] is True and result["files"] == len(tricky)
    assert not (Path.cwd() / "pwned").exists()


def test_all_volumes_or_a_chosen_few(manager, fake_modal):
    seed(manager)
    source = {"one": {"a": "1"}, "two": {"b": "2"}, "three": {"c": "3"}}
    fake_modal.write(volumes(alpha=source))

    chosen = manager.transfer_volumes("alpha", "beta", volumes=["three", "one", "three"])
    assert [item["source_volume"] for item in chosen] == ["three", "one"]
    assert fake_modal.volumes("beta") == {"one": {"a": "1"}, "three": {"c": "3"}}

    everything = manager.transfer_volumes("alpha", "beta")
    assert [item["source_volume"] for item in everything] == ["one", "three", "two"]
    assert [item["copied_files"] for item in everything] == [0, 0, 1]
    assert fake_modal.volumes("beta") == source


def test_multi_volume_runs_reuse_only_their_own_workers_and_never_cache_final_contents(manager, fake_modal):
    seed(manager)
    source = {"one": {"a": "1", "b": "2"}, "two": {"c": "3"}, "three": {}}
    fake_modal.write(volumes(alpha=source))
    manager.volumes.local_batch_files = 1
    manager.transfer_volumes("alpha", "beta", verify=True)
    assert fake_modal.volumes("beta") == source
    assert sorted(r["profile"] for r in fake_modal.log("list_volumes")) == ["alpha", "beta"]
    assert sorted(r["volume"] for r in fake_modal.log("listdir") if r["profile"] == "beta") == sorted(source)
    workers = {r["pid"] for r in fake_modal.log()}
    assert len(workers) == 2
    assert all(len({r["profile"] for r in fake_modal.log() if r["pid"] == pid}) == 1 for pid in workers)
    for pid in workers:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)

    fake_modal.clear_log()
    fake_modal.write(volumes(alpha={**source, "new": {"d": "4"}}, beta=source))
    planned = manager.transfer_volumes("alpha", "beta", dry_run=True)
    assert sorted(r["profile"] for r in fake_modal.log("list_volumes")) == ["alpha", "beta"]
    assert [p["source_volume"] for p in planned if p["create_volume"]] == ["new"]


@pytest.mark.parametrize("remote", [False, True])
def test_selection_is_shared_by_plan_resume_and_verification_without_touching_excluded_paths(manager, fake_modal, remote):
    seed(manager)
    selected = {"weights/v1/data": "abc", "weights/zero": "", "model.json": "{}"}
    excluded = {"logs/log": "noise", "weights/tmp/cache": "hidden", "weights/v1/c.tmp": "ignore"}
    source = {**selected, **excluded}
    existing = {"logs/own": "private", "weights/tmp/cache": "not ours", "other": "not ours"}
    fake_modal.write({**volumes(alpha={"data": source}, beta={"data": existing}),
                      "fail_reads": {"alpha:data": list(excluded)}})
    args = "alpha", "beta", "data"
    options = {"include": ["weights/", "*.json"], "exclude": ["weights/tmp", "*.tmp"], "remote": remote}
    plan = manager.transfer_volume(*args, dry_run=True, **options)
    assert (plan["files"], plan["bytes"], plan["filtered_files"], plan["filtered_bytes"]) == (3, 5, 3, 17)
    assert not plan["needs_force"]
    result = manager.transfer_volume(*args, verify_full=True, **options)
    assert result["verified"] and result["copied_files"] == 3 and result["filtered_files"] == 3
    assert fake_modal.volumes("beta")["data"] == {**existing, **selected}
    assert fake_modal.volumes("alpha")["data"] == source
    assert not set(paths(fake_modal.log("download", "read_file"))) - selected.keys()

    # A different selection shares completed paths, without clearing results outside its scope.
    fake_modal.change(fail_reads={})
    manager.transfer_volume(*args, include=["logs/log"], verify=True, remote=remote)
    fake_modal.clear_log()
    repeated = manager.transfer_volume(*args, verify=True, **options)
    assert repeated["skipped_files"] == 3 and repeated["copied_files"] == 0
    assert not fake_modal.log("download", "read_file", "upload", "remote_call")
    assert manager.transfer_volume(*args, dry_run=True)["skipped_files"] == 4


def test_path_filters_do_not_weaken_collision_or_path_checks(manager, fake_modal):
    seed(manager)
    args = "alpha", "beta", "data"
    fake_modal.write(volumes(alpha={"data": {"logs/a": "one"}}, beta={"data": {"logs/b": "other"}}))
    with pytest.raises(AccountManagerError, match="already has data"):
        manager.transfer_volume(*args, include=["logs"])
    with pytest.raises(AccountManagerError, match="no .*match"):
        manager.transfer_volume(*args, include=["invalid/*"])
    with pytest.raises(AccountManagerError, match="unsafe"):
        manager.transfer_volume(*args, exclude=["../escape"])
    fake_modal.set_file("alpha", "data", "../escape", "x")
    with pytest.raises(AccountManagerError, match="unsafe"):
        manager.transfer_volume(*args, include=["logs/a"])
    fake_modal.write(volumes(alpha={"data": {"logs/a": "one"}}, beta={"data": {"logs": "blocked parent"}}))
    with pytest.raises(AccountManagerError, match="file and a directory"):
        manager.transfer_volume(*args, include=["logs/a"], force=True)
    assert not fake_modal.log("create_volume", "download", "upload", "remote_call")


def test_cli_filters_and_workers_apply_in_both_modes(manager, fake_modal, capfd):
    seed(manager)
    files = {"cfg/x.json": "1", "cfg/tmp/test": "no", "models/one": "2", "models/log": "no", "unused": "no"}
    fake_modal.write(volumes(alpha={"data": files}))
    base = cli(manager, "transfer", "alpha", "beta", "data", "--include", "cfg", "--include", "models",
               "--exclude", "cfg/tmp", "--exclude", "*/log", "--workers", "2", "--json")
    assert main(base + ["--dry-run"]) == 0
    plan = json.loads(capfd.readouterr().out)
    assert plan["total_files"] == 2 and plan["volumes"][0]["filtered_files"] == 3
    assert main(base + ["--yes", "--verify"]) == 0
    assert json.loads(capfd.readouterr().out)["volumes"][0]["copied_files"] == 2
    assert main(base + ["--yes", "--remote", "--dest-volume", "copy"]) == 0
    expected = {"cfg/x.json": "1", "models/one": "2"}
    assert fake_modal.volumes("beta") == {"data": expected, "copy": expected}
    assert fake_modal.log("remote_call")[0]["concurrency"] == 2
    for count in ("0", "33"):
        assert main(base + ["--workers", count, "--dry-run"]) == 2


def test_same_account_and_missing_volume_are_rejected(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "1"}}))
    with pytest.raises(AccountManagerError, match="between different accounts"):
        manager.transfer_volume("alpha", "alpha", "data")
    with pytest.raises(AccountManagerError, match="'nope' not found in account 'alpha'"):
        manager.transfer_volume("alpha", "beta", "nope")


def test_invalid_destination_name_fails_before_modal_is_called(manager, fake_modal):
    seed(manager)
    with pytest.raises(AccountManagerError, match="destination Modal volume"):
        manager.transfer_volume("alpha", "beta", "data", destination_volume="bad/name")
    assert fake_modal.log() == []


def test_empty_volume_creates_an_empty_destination(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {}}))

    result = manager.transfer_volume("alpha", "beta", "data", verify=True)

    assert fake_modal.volumes("beta") == {"data": {}}
    assert (result["files"], result["created_volume"], result["verified"]) == (0, True, True)
    assert fake_modal.log("upload", "download") == []


def test_unsupported_entries_and_unsafe_paths_stop_the_transfer(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"links": {"a": "1"}, "escape": {"../evil": "x"}, "absolute": {"/etc/passwd": "x"}})
    state["special"] = {"alpha:links": [{"path": "shortcut", "type": "SYMLINK"}]}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError, match="unsupported entry 'shortcut' of type 'link'"):
        manager.transfer_volume("alpha", "beta", "links")
    for volume in ("escape", "absolute"):
        with pytest.raises(AccountManagerError, match="unsafe"):
            manager.transfer_volume("alpha", "beta", volume)
    assert fake_modal.volumes("beta") == {}
    assert fake_modal.log("download", "upload", "create_volume") == []


def test_accounts_and_environments_are_pinned_and_force_never_reaches_the_source(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a.txt": "new"}}, beta={"data": {"a.txt": "old"}}))
    for name in ("MODAL_ENVIRONMENT", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_SERVER_URL", "MODAL_PROFILE"):
        monkeypatch.setenv(name, "inherited-override")

    manager.transfer_volume(
        "alpha", "beta", "data", force=True, verify=True, source_environment="main", destination_environment="backup"
    )

    log = fake_modal.log()
    assert fake_modal.volumes("beta") == {"data": {"a.txt": "new"}}
    assert all(record["inherited"] == [] for record in log)
    assert all(record["config_path"] == str(manager.config_path) for record in log)
    assert {record["profile"] for record in log if record["op"] in ("download",)} == {"alpha"}
    assert {record["profile"] for record in log if record["op"] in ("upload", "read_file")} == {"beta"}
    assert [record["force"] for record in log if record["op"] == "upload"] == [True]
    assert {record["environment"] for record in log if record["profile"] == "alpha"} == {"main"}
    assert {record["environment"] for record in log if record["profile"] == "beta"} == {"backup"}


def test_progress_is_reported_on_stderr_and_never_on_stdout(manager, fake_modal, capfd):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))

    manager.transfer_volume("alpha", "beta", "data")

    captured = capfd.readouterr()
    assert captured.out == ""
    assert "data: 5 files (22 B) to copy, 0 already copied" in captured.err
    assert "data: 5/5 files, 22 B of 22 B" in captured.err


def test_custom_staging_directory_is_used_and_left_empty(manager, fake_modal, tmp_path: Path, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    staging_parent = tmp_path / "large-disk"
    seen: list[Path] = []
    upload = manager.sdk.upload
    monkeypatch.setattr(
        manager.sdk, "upload", lambda alias, volume, files, **options: (seen.extend(p for _, p in files), upload(alias, volume, files, **options))
    )

    manager.transfer_volume("alpha", "beta", "data", staging_parent=staging_parent)

    assert seen and all(staging_parent in path.parents for path in seen)
    assert list(staging_parent.iterdir()) == []


def test_staging_holds_one_portion_at_a_time(manager, fake_modal, monkeypatch):
    seed(manager)
    source = {f"file-{index:02d}": "x" * 10 for index in range(11)}
    fake_modal.write(volumes(alpha={"data": source}))
    manager.volumes.local_batch_bytes = 30
    staged_sizes: list[int] = []
    upload = manager.sdk.upload

    def measuring_upload(alias, volume, files, **options):
        directory = files[0][1].parent
        staged_sizes.append(sum(path.stat().st_size for path in directory.iterdir()))
        return upload(alias, volume, files, **options)

    monkeypatch.setattr(manager.sdk, "upload", measuring_upload)

    plan = manager.transfer_volume("alpha", "beta", "data", dry_run=True)
    manager.transfer_volume("alpha", "beta", "data")

    assert plan["staging_bytes"] == 30
    assert staged_sizes == [30, 30, 30, 20], "each portion is deleted before the next one is downloaded"
    assert fake_modal.volumes("beta") == {"data": source}


def test_download_overlaps_upload_only_for_groups_that_fit_together(manager, fake_modal, monkeypatch):
    seed(manager)
    source = {"a": "a" * 8, "b": "b" * 6, "c": "c" * 20, "d": "d" * 5}
    fake_modal.write(volumes(alpha={"data": source}))
    manager.volumes.local_batch_bytes = 16
    manager.volumes.local_batch_files = 1
    second_staged = threading.Event()
    download, upload = manager.sdk.download, manager.sdk.upload
    seen = []

    def watch_download(alias, name, files, **options):
        assert options["workers"] == 3
        result = download(alias, name, files, **options)
        if files[0][0] == "b":
            second_staged.set()
        return result

    def watch_upload(alias, name, files, **options):
        if files[0][0] == "a":
            assert second_staged.wait(5), "the next batch did not download during upload"
        seen.append(sum(f.stat().st_size for f in files[0][1].parent.iterdir()))
        return upload(alias, name, files, **options)

    monkeypatch.setattr(manager.sdk, "download", watch_download)
    monkeypatch.setattr(manager.sdk, "upload", watch_upload)
    result = manager.transfer_volume("alpha", "beta", "data", verify=True, workers=3)
    assert result["copied_files"] == 4 and fake_modal.volumes("beta")["data"] == source
    assert seen == [14, 6, 20, 5]


def test_prefetched_read_not_journaled_if_current_upload_fails(manager, fake_modal):
    seed(manager)
    manager.volumes.local_batch_files = 1
    args = "alpha", "beta", "data"
    fake_modal.write({**volumes(alpha={"data": {"a": "1", "b": "2"}}), "uploads_before_failure": 0})
    with pytest.raises(ExternalCommandError, match="injected upload failure"):
        manager.transfer_volume(*args)
    assert not list((manager.store.root / "tmp").rglob("*"))
    fake_modal.set_file("beta", "data", "b", "x")
    with pytest.raises(AccountManagerError, match="already has data"):
        manager.transfer_volume(*args)
    assert fake_modal.volumes("beta")["data"] == {"b": "x"}


def test_failure_stops_a_stuck_prefetch_before_cleaning_up(manager, fake_modal, monkeypatch, tmp_path):
    seed(manager)
    manager.volumes.local_batch_files = 1
    marker = tmp_path / "stuck.pid"
    monkeypatch.setenv("FAKE_MODAL_PID", str(marker))
    fake_modal.write({**volumes(alpha={"data": {"a": "first", "b": "second"}}), "hang_download": "b"})

    def interrupt(*args, **kwargs):
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(manager.sdk, "upload", interrupt)
    with pytest.raises(KeyboardInterrupt):
        manager.transfer_volume("alpha", "beta", "data")
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
    assert not list((manager.store.root / "tmp").rglob("*"))
    assert fake_modal.volumes("beta")["data"] == {}


def test_serial_mode_and_dry_run_have_the_same_staging_limit(manager, fake_modal, monkeypatch):
    seed(manager)
    manager.volumes.local_batch_files = 1
    fake_modal.write(volumes(alpha={"data": {"a": "first", "b": "second", "c": "third"}}))
    args = "alpha", "beta", "data"
    assert manager.transfer_volume(*args, dry_run=True)["staging_bytes"] == 11
    assert manager.transfer_volume(*args, dry_run=True, workers=1)["staging_bytes"] == 6
    upload = manager.sdk.upload

    def check_stage(alias, volume, files, **options):
        assert list(files[0][1].parent.iterdir()) == [files[0][1]]
        return upload(alias, volume, files, **options)

    monkeypatch.setattr(manager.sdk, "upload", check_stage)
    assert manager.transfer_volume(*args, workers=1)["copied_files"] == 3


def test_fs_version_mismatch_is_visible_in_plan_and_result(manager, fake_modal, capsys):
    seed(manager)
    fake_modal.write({**volumes(alpha={"data": {"a": "one"}}, beta={"data": {}}),
                      "fs_versions": {"alpha:data": 2, "beta:data": 1}})
    command = cli(manager, "transfer", "alpha", "beta", "data")
    assert main(command + ["--dry-run"]) == 0
    assert "VolumeFS v2 -> v1" in capsys.readouterr().out
    assert main(command + ["--yes", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["total_copied_bytes"] == 3
    assert summary["volumes"][0]["fs_mismatch"] is True
    assert not fake_modal.log("create_volume")


def test_batches_respect_both_limits_and_never_split_or_drop_a_file():
    files = [PlannedFile(str(index), size, 0) for index, size in enumerate([5, 5, 50, 1, 1, 1, 1])]
    groups = list(batches(files, max_bytes=10, max_files=3))
    assert [[item.size for item in group] for group in groups] == [[5, 5], [50], [1, 1, 1], [1]]
    assert [item for group in groups for item in group] == files
    assert list(batches([], 10, 3)) == []


def test_not_enough_disk_space_is_reported_before_anything_is_copied(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(100, 99, 1))

    with pytest.raises(AccountManagerError, match="not enough free space for staging .* --staging-dir or use --remote"):
        manager.transfer_volume("alpha", "beta", "data")

    assert fake_modal.volumes("beta") == {}
    assert fake_modal.log("download", "create_volume") == []


# ---------------------------------------------------------------------------------- existing destination


def test_foreign_data_in_the_destination_needs_force(manager, fake_modal):
    seed(manager)
    destination = {"a.txt": "someone else's", "theirs.txt": "keep me"}
    fake_modal.write(volumes(alpha={"data": dict(FILES)}, beta={"data": dict(destination)}))

    with pytest.raises(AccountManagerError, match=r"already has data that modal-multi-account-manager did not copy \(2 files"):
        manager.transfer_volume("alpha", "beta", "data")
    assert fake_modal.volumes("beta") == {"data": destination}
    assert fake_modal.log("download", "upload") == []

    result = manager.transfer_volume("alpha", "beta", "data", force=True, verify=True)

    assert fake_modal.volumes("beta") == {"data": {**FILES, "theirs.txt": "keep me"}}
    assert result["copied_files"] == 5 and result["verified"] is True


def test_only_foreign_files_elsewhere_in_the_destination_also_need_force(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a.txt": "1"}}, beta={"data": {"other.txt": "theirs"}}))
    with pytest.raises(AccountManagerError, match="already has data"):
        manager.transfer_volume("alpha", "beta", "data")


def test_hostile_file_names_are_escaped_in_errors(manager, fake_modal):
    seed(manager)
    hostile = "evil\x1b[2J\x1b]0;owned\x07.txt"
    fake_modal.write(volumes(alpha={"data": {"a.txt": "1"}}, beta={"data": {hostile: "x"}}))
    with pytest.raises(AccountManagerError) as error:
        manager.transfer_volume("alpha", "beta", "data")
    assert "\x1b" not in str(error.value) and "\x07" not in str(error.value)
    assert "evil" in str(error.value)


def test_every_volume_is_planned_before_the_first_one_is_copied(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"aaa": {"a": "1"}, "zzz": {"z": "2"}}, beta={"zzz": {"z": "foreign"}}))

    with pytest.raises(AccountManagerError, match="'zzz' already has data"):
        manager.transfer_volumes("alpha", "beta")

    assert fake_modal.volumes("beta") == {"zzz": {"z": "foreign"}}


def test_unusable_volume_names_stop_a_batch_before_copying(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"aaa": {"a": "1"}, "ap-" + "Z" * 22: {"b": "2"}}))
    with pytest.raises(AccountManagerError, match="ap-ZZZ"):
        manager.transfer_volumes("alpha", "beta")
    assert fake_modal.volumes("beta") == {}


def test_batch_error_names_the_failed_volume_and_the_finished_ones(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"first": {"a": "1"}, "second": {"b": "2"}})
    state["fail_reads"] = {"alpha:second": ["b"]}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError) as error:
        manager.transfer_volumes("alpha", "beta")

    assert "transfer of volume 'second' failed after 1/2 successful volumes [first]" in str(error.value)
    assert fake_modal.volumes("beta")["first"] == {"a": "1"}


# ---------------------------------------------------------------------------------------- verification


def test_verify_reads_every_copied_file_back_from_the_destination(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))

    result = manager.transfer_volume("alpha", "beta", "data", verify=True)

    assert result["verified"] is True
    read_back = fake_modal.log("read_file")
    assert {record["profile"] for record in read_back} == {"beta"}
    assert paths(read_back) == sorted(FILES)


def test_verify_detects_a_corrupted_upload_and_the_next_run_repairs_it(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"data": dict(FILES)})
    state["corrupt_uploads"] = {"beta:data": True}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError, match="verification failed for 5 files"):
        manager.transfer_volume("alpha", "beta", "data", verify=True)
    assert fake_modal.volumes("beta")["data"] != FILES

    fake_modal.change(corrupt_uploads={})
    result = manager.transfer_volume("alpha", "beta", "data", verify=True)

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert result["verified"] is True and result["copied_files"] == 5


def test_a_download_that_does_not_match_the_listing_is_never_uploaded(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"data": {"a.txt": "alpha"}})
    state["corrupt_downloads"] = {"alpha:data": True}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError, match="download of volume 'data' is incomplete: sizes differ for 'a.txt'"):
        manager.transfer_volume("alpha", "beta", "data")

    assert fake_modal.volumes("beta") == {"data": {}}
    assert fake_modal.log("upload") == []


def test_files_that_appear_in_the_destination_during_a_verified_copy_are_reported(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a.txt": "alpha"}}))
    upload = manager.sdk.upload

    def upload_while_someone_else_writes(alias, volume, files, **options):
        upload(alias, volume, files, **options)
        fake_modal.set_file("beta", "data", "intruder.txt", "not from the source")

    monkeypatch.setattr(manager.sdk, "upload", upload_while_someone_else_writes)

    with pytest.raises(AccountManagerError, match="not in the source: 'intruder.txt'"):
        manager.transfer_volume("alpha", "beta", "data", verify=True)


def test_a_file_that_appears_in_the_destination_mid_copy_is_not_overwritten(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a.txt": "alpha"}}))
    download = manager.sdk.download

    def download_while_someone_else_writes(alias, volume, files, **options):
        result = download(alias, volume, files, **options)
        fake_modal.set_file("beta", "data", "a.txt", "written by someone else")
        return result

    monkeypatch.setattr(manager.sdk, "download", download_while_someone_else_writes)

    with pytest.raises(ExternalCommandError, match="destination files exist"):
        manager.transfer_volume("alpha", "beta", "data")
    assert fake_modal.volumes("beta")["data"] == {"a.txt": "written by someone else"}


def test_destination_must_hold_every_file_when_the_copy_ends(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a.txt": "alpha", "b.txt": "beta"}}))
    upload = manager.sdk.upload

    def upload_then_lose_a_file(alias, volume, files, **options):
        upload(alias, volume, files, **options)
        state = fake_modal.read()
        del state["profiles"]["beta"]["volumes"]["data"]["b.txt"]
        fake_modal.write(state)

    monkeypatch.setattr(manager.sdk, "upload", upload_then_lose_a_file)

    with pytest.raises(AccountManagerError, match="is incomplete after the copy: 'b.txt'"):
        manager.transfer_volume("alpha", "beta", "data")


# ---------------------------------------------------------------------------------------------- resuming


@pytest.mark.parametrize("remote", [False, True])
def test_failed_download_gives_no_right_to_overwrite_a_later_file(manager, fake_modal, remote):
    seed(manager)
    fake_modal.write({**volumes(alpha={"data": {"a": "one"}}), "fail_reads": {"alpha:data": ["a"]}})
    with pytest.raises(AccountManagerError, match="injected read failure"):
        manager.transfer_volume("alpha", "beta", "data", remote=remote)
    fake_modal.change(fail_reads={})
    fake_modal.set_file("beta", "data", "a", "two")
    assert manager.transfer_volume("alpha", "beta", "data", remote=remote, dry_run=True)["needs_force"]
    with pytest.raises(AccountManagerError, match="--force"):
        manager.transfer_volume("alpha", "beta", "data", remote=remote, verify=True)
    assert fake_modal.volumes("beta")["data"]["a"] == "two"


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("foreign_edit", [False, True])
def test_failed_update_preserves_previous_revision_not_an_unconditional_overwrite(manager, fake_modal, remote, foreign_edit):
    seed(manager)
    args = ("alpha", "beta", "data")
    fake_modal.write(volumes(alpha={"data": {"a": "old"}}))
    manager.transfer_volume(*args, remote=remote)
    fake_modal.set_file("alpha", "data", "a", "new")
    fake_modal.change(mtimes={"alpha:data": {"a": 1800000000}}, uploads_before_failure=0)
    with pytest.raises(AccountManagerError, match="injected upload failure"):
        manager.transfer_volume(*args, remote=remote)
    assert fake_modal.volumes("beta")["data"]["a"] == "old"
    if foreign_edit:
        fake_modal.set_file("beta", "data", "a", "xyz")
        with pytest.raises(AccountManagerError, match="--force"):
            manager.transfer_volume(*args, remote=remote)
        assert fake_modal.volumes("beta")["data"]["a"] == "xyz"
    else:
        assert manager.transfer_volume(*args, remote=remote)["copied_files"] == 1
        assert fake_modal.volumes("beta")["data"]["a"] == "new"


def test_new_file_in_a_mixed_batch_never_inherits_force(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "old"}}))
    manager.transfer_volume("alpha", "beta", "data")
    fake_modal.set_file("alpha", "data", "a", "updated")
    fake_modal.set_file("alpha", "data", "b", "new")
    download = manager.sdk.download

    def race(*args, **kwargs):
        result = download(*args, **kwargs)
        fake_modal.set_file("beta", "data", "b", "other")
        return result

    monkeypatch.setattr(manager.sdk, "download", race)
    with pytest.raises(AccountManagerError, match="destination files exist"):
        manager.transfer_volume("alpha", "beta", "data")
    assert fake_modal.volumes("beta")["data"]["b"] == "other"


@pytest.mark.parametrize("remote", [False, True])
def test_full_verification_reads_both_sides_even_when_metadata_matches(manager, fake_modal, remote, capfd):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "old", "b": "same"}}))
    manager.transfer_volume("alpha", "beta", "data", verify=True, remote=remote)
    fake_modal.set_file("alpha", "data", "a", "new")
    args = cli(manager, "transfer", "alpha", "beta", "data", "--verify-full", "--yes", "--json")
    assert main(args + (["--remote"] if remote else [])) == 0
    result = json.loads(capfd.readouterr().out)["volumes"][0]
    assert (result["copied_files"], result["copied_bytes"], result["skipped_bytes"]) == (1, 3, 4)
    assert result["verified"] and fake_modal.volumes("beta") == fake_modal.volumes("alpha")
    fake_modal.set_file("beta", "data", "b", "edit")
    with pytest.raises(AccountManagerError, match="--force"):
        manager.transfer_volume("alpha", "beta", "data", verify_full=True, remote=remote)
    assert fake_modal.volumes("beta")["data"]["b"] == "edit"


def test_final_inventory_checks_skipped_files_too(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "old"}}))
    manager.transfer_volume("alpha", "beta", "data", verify=True)
    fake_modal.set_file("alpha", "data", "b", "new")
    upload = manager.sdk.upload

    def lose_previous(*args, **kwargs):
        upload(*args, **kwargs)
        fake_modal.write(volumes(alpha={"data": {"a": "old", "b": "new"}}, beta={"data": {"b": "new"}}))

    monkeypatch.setattr(manager.sdk, "upload", lose_previous)
    with pytest.raises(AccountManagerError, match="incomplete after the copy: 'a'"):
        manager.transfer_volume("alpha", "beta", "data", verify=True)


def test_remote_creates_empty_directories_without_file_batches(manager, fake_modal):
    seed(manager)
    fake_modal.write({**volumes(alpha={"data": {}}), "directories": {"alpha:data": ["empty", "empty/sub"]}})
    manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert manager.sdk.inventory("beta", "data").directories == {"empty", "empty/sub"}
    manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert len(fake_modal.log("remote_call")) == 1


def test_largest_staging_requirement_checked_before_first_volume(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"a": {"x": "a"}, "b": {"y": "longer"}}))
    monkeypatch.setattr(shutil, "disk_usage", lambda path: shutil._ntuple_diskusage(1 << 30, 0, (64 << 20) + 2))
    with pytest.raises(AccountManagerError, match="not enough free space"):
        manager.transfer_volumes("alpha", "beta")
    assert not fake_modal.log("create_volume", "upload")


def test_an_interrupted_transfer_continues_where_it_stopped_without_force(manager, fake_modal):
    seed(manager)
    manager.volumes.local_batch_files = 2
    fake_modal.write({**volumes(alpha={"data": dict(FILES)}), "uploads_before_failure": 1})

    with pytest.raises(ExternalCommandError, match="injected upload failure"):
        manager.transfer_volume("alpha", "beta", "data")
    assert sorted(fake_modal.volumes("beta")["data"]) == ["a.txt", "b/c.txt"]

    fake_modal.clear_log()
    result = manager.transfer_volume("alpha", "beta", "data")

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert (result["copied_files"], result["skipped_files"], result["created_volume"]) == (3, 2, False)
    assert paths(fake_modal.log("download")) == ["b/d.bin", "e.txt", "f.txt"]
    assert [path.name for path in (manager.store.root / "tmp").iterdir()] == []


@pytest.mark.parametrize("verify", [False, True])
def test_a_crash_right_after_an_upload_does_not_block_or_repeat_the_copy(manager, fake_modal, monkeypatch, verify):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    with monkeypatch.context() as crash, pytest.raises(KeyboardInterrupt):
        crash.setattr(TransferState, "finish", lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
        manager.transfer_volume("alpha", "beta", "data")
    assert fake_modal.volumes("beta") == {"data": FILES}

    fake_modal.clear_log()
    manager.volumes.report = lambda message: None
    result = manager.transfer_volume("alpha", "beta", "data", verify=verify)

    assert fake_modal.log("download", "upload") == []
    assert result["verified"] is verify
    # Recovery needs proof of the upload even without --verify.
    assert paths(fake_modal.log("read_file")) == sorted(FILES)
    assert result["copied_files"] == 0


def test_a_second_run_copies_nothing_and_does_not_verify_twice(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data", verify=True)
    fake_modal.clear_log()

    result = manager.transfer_volume("alpha", "beta", "data", verify=True)

    assert (result["copied_files"], result["skipped_files"], result["verified"]) == (0, 5, True)
    assert fake_modal.log("download", "upload", "read_file") == []


def test_an_unverified_copy_is_read_back_by_a_later_verifying_run(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data")
    fake_modal.set_file("beta", "data", "a.txt", "ALPHA")  # same size, different content
    with pytest.raises(AccountManagerError, match="--force"):
        manager.transfer_volume("alpha", "beta", "data", verify=True)
    assert fake_modal.volumes("beta")["data"]["a.txt"] == "ALPHA"
    fake_modal.clear_log()

    result = manager.transfer_volume("alpha", "beta", "data", verify=True, force=True)

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert (result["copied_files"], result["skipped_files"]) == (1, 4)
    assert paths(fake_modal.log("download")) == ["a.txt"]
    assert result["verified"] is True


def test_a_source_file_that_changed_is_copied_again(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data")
    fake_modal.set_file("alpha", "data", "a.txt", "alpha, now longer")
    fake_modal.set_file("alpha", "data", "new.txt", "added later")
    fake_modal.change(mtimes={"alpha:data": {"f.txt": 1_800_000_000}})
    fake_modal.clear_log()

    result = manager.transfer_volume("alpha", "beta", "data")

    assert fake_modal.volumes("beta") == fake_modal.volumes("alpha")
    assert paths(fake_modal.log("download")) == ["a.txt", "f.txt", "new.txt"]
    # f.txt changed timestamp but not content; the recheck avoids uploading it again.
    assert (result["copied_files"], result["skipped_files"]) == (2, 4)
    assert paths(fake_modal.log("upload")) == ["a.txt", "new.txt"]


def test_a_destination_file_changed_by_someone_else_is_not_overwritten_without_force(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data")
    fake_modal.set_file("beta", "data", "a.txt", "edited in the new account")

    with pytest.raises(AccountManagerError, match=r"did not copy \(1 files, for example 'a.txt'\)"):
        manager.transfer_volume("alpha", "beta", "data")
    assert fake_modal.volumes("beta")["data"]["a.txt"] == "edited in the new account"

    manager.transfer_volume("alpha", "beta", "data", force=True)
    assert fake_modal.volumes("beta") == {"data": FILES}


def test_no_resume_treats_earlier_copies_as_foreign(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data")

    with pytest.raises(AccountManagerError, match="already has data"):
        manager.transfer_volume("alpha", "beta", "data", resume=False)
    result = manager.transfer_volume("alpha", "beta", "data", resume=False, force=True)
    assert result["copied_files"] == 5


def test_legacy_resume_record_keeps_confirmed_files_but_distrusts_unstarted_ones(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "one", "b": "two"}}))
    args = ("alpha", "beta", "data")
    manager.transfer_volume(*args, verify=True)
    (path,) = (manager.store.root / "transfers").iterdir()
    cipher = manager.store.cipher
    payload = json.loads(cipher.decrypt(path.read_text(), expected_kind=STATE_KIND))
    payload["schema_version"] = 1
    payload.pop("attempts")
    for entry in payload["files"].values():
        entry.pop("status")
        entry.update(pending=False, verified=True)
    payload["files"]["b"].update(pending=True, verified=False, sha256=None)
    path.write_text(cipher.encrypt(STATE_KIND, json.dumps(payload).encode()))
    fake_modal.set_file("beta", "data", "b", "xxx")
    plan = manager.transfer_volume(*args, verify=True, dry_run=True)
    assert plan["skipped_files"] == 1 and plan["conflicting_files"] == 1
    with pytest.raises(AccountManagerError, match="--force"):
        manager.transfer_volume(*args, verify=True)
    assert fake_modal.volumes("beta")["data"]["b"] == "xxx"


def test_remote_interruption_after_commit_recovers_by_hash(manager, fake_modal, monkeypatch):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "one"}}))
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(TransferState, "finish", lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
        manager.transfer_volume("alpha", "beta", "data", remote=True)
    fake_modal.clear_log()
    result = manager.transfer_volume("alpha", "beta", "data", remote=True)
    assert (result["copied_files"], result["skipped_files"]) == (0, 1)
    assert not fake_modal.log("commit")
    assert [record["account"] for record in fake_modal.log("read_file")] == ["beta"]


def test_transfer_state_is_encrypted_private_and_tied_to_one_destination(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"secret-project/plan.txt": "x"}, "other": {"y": "1"}}))
    manager.transfer_volume("alpha", "beta", "data")
    manager.transfer_volume("alpha", "beta", "data", destination_volume="second-copy")
    manager.transfer_volume("alpha", "beta", "other")

    directory = manager.store.root / "transfers"
    files = sorted(directory.iterdir())
    assert len(files) == 3
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert "secret-project" not in path.read_text(encoding="utf-8") and "plan.txt" not in path.name


def test_unreadable_transfer_state_is_reported_with_a_way_out(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data")
    (state_file,) = (manager.store.root / "transfers").iterdir()
    state_file.write_text("garbage", encoding="utf-8")

    with pytest.raises(AccountManagerError, match="--no-resume"):
        manager.transfer_volume("alpha", "beta", "data")
    assert manager.transfer_volume("alpha", "beta", "data", resume=False, force=True)["copied_files"] == 5


def test_dry_run_reports_the_plan_and_changes_nothing(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}, beta={"data": {"a.txt": "foreign", "x": "1"}}))
    before = fake_modal.read()

    plan = manager.transfer_volume("alpha", "beta", "data", dry_run=True)
    fresh = manager.transfer_volume("alpha", "beta", "data", destination_volume="new", dry_run=True)

    assert fake_modal.read() == before
    assert not (manager.store.root / "transfers").exists()
    assert fake_modal.log("download", "upload", "create_volume", "read_file") == []
    assert (plan["dry_run"], plan["needs_force"], plan["conflicting_files"], plan["foreign_files"]) == (True, True, 1, 1)
    assert (plan["copy_files"], plan["create_volume"], plan["staging_bytes"]) == (5, False, 22)
    assert (fresh["needs_force"], fresh["create_volume"], fresh["copy_bytes"], fresh["mode"]) == (False, True, 22, "local")


def test_crash_marker_is_removed_after_success_and_after_failure(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"good": {"a": "1"}, "bad": {"b": "2"}})
    state["fail_reads"] = {"alpha:bad": ["b"]}
    fake_modal.write(state)
    tmp = manager.store.root / "tmp"

    manager.transfer_volume("alpha", "beta", "good")
    assert list(tmp.glob("transfer-journal-*.json")) == []
    with pytest.raises(ExternalCommandError, match="injected read failure"):
        manager.transfer_volume("alpha", "beta", "bad")
    assert list(tmp.iterdir()) == []


# ------------------------------------------------------------------------------------------ inside Modal


def test_remote_copy_runs_in_the_destination_account_with_the_source_token(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.volumes.remote_batch_files = 2

    result = manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert (result["mode"], result["verified"], result["copied_files"]) == ("remote", True, 5)
    log = fake_modal.log()
    calls = [record for record in log if record["op"] == "remote_call"]
    assert len(calls) == 3 and {record["profile"] for record in calls} == {"beta"}
    assert calls[0]["secret_keys"] == ["MODAL_MULTI_ACCOUNT_MANAGER_SOURCE_TOKEN_ID", "MODAL_MULTI_ACCOUNT_MANAGER_SOURCE_TOKEN_SECRET"]
    assert {record["for_profile"] for record in log if record["op"] == "client_from_credentials"} == {"alpha"}
    assert [record["op"] for record in log if record["op"] in ("app_run", "app_stop")] == ["app_run", "app_stop"]
    assert {record["profile"] for record in log if record["op"] == "commit"} == {"beta"}
    # Nothing is staged on this computer and nothing is uploaded from it.
    assert [record for record in log if record["op"] in ("download", "upload")] == []


def test_remote_copy_resumes_and_repairs_a_failed_verification(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"data": dict(FILES)})
    state["corrupt_uploads"] = {"beta:data": True}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError, match="verification failed for 5 files"):
        manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)

    fake_modal.change(corrupt_uploads={})
    result = manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert fake_modal.volumes("beta") == {"data": FILES}
    assert result["copied_files"] == 5

    fake_modal.clear_log()
    again = manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert (again["copied_files"], again["skipped_files"]) == (0, 5)
    assert fake_modal.log("remote_call", "app_run") == []


def test_remote_groups_results_and_progress_instead_of_streaming_one_event_per_file(manager, fake_modal, monkeypatch):
    seed(manager)
    files = {f"file-{index}": str(index) for index in range(320)}
    fake_modal.write(volumes(alpha={"data": files}))
    events = []
    call = manager.sdk.call

    def observe(alias, request, **options):
        if request["op"] == "copy":
            handle = options["on_event"]

            def relay(event):
                events.append(event["type"])
                handle(event)

            options["on_event"] = relay
        return call(alias, request, **options)

    monkeypatch.setattr(manager.sdk, "call", observe)
    result = manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert result["verified"] and result["copied_files"] == len(files)
    assert fake_modal.volumes("beta")["data"] == files
    assert events.count("prepared") == 1 and events[-1] == "batch"
    assert len(events) < 30
    assert manager.transfer_volume("alpha", "beta", "data", verify=True)["skipped_files"] == len(files)


def test_remote_copy_continues_after_a_failed_batch(manager, fake_modal):
    seed(manager)
    manager.volumes.remote_batch_files = 2
    state = volumes(alpha={"data": dict(FILES)})
    state["fail_reads"] = {"alpha:data": ["e.txt"]}
    fake_modal.write(state)

    with pytest.raises(ExternalCommandError, match="injected read failure"):
        manager.transfer_volume("alpha", "beta", "data", remote=True)
    assert sorted(fake_modal.volumes("beta")["data"]) == ["a.txt", "b/c.txt"]

    fake_modal.change(fail_reads={})
    result = manager.transfer_volume("alpha", "beta", "data", remote=True)
    assert fake_modal.volumes("beta") == {"data": FILES}
    assert (result["copied_files"], result["skipped_files"]) == (3, 2)


def test_remote_copy_rejects_a_source_file_that_does_not_match_the_listing(manager, fake_modal):
    seed(manager)
    state = volumes(alpha={"data": {"a.txt": "alpha"}})
    state["corrupt_downloads"] = {"alpha:data": True}
    fake_modal.write(state)

    with pytest.raises(AccountManagerError, match="download of volume 'data' is incomplete: sizes differ for 'a.txt'"):
        manager.transfer_volume("alpha", "beta", "data", remote=True)

    fake_modal.change(corrupt_downloads={})
    assert manager.transfer_volume("alpha", "beta", "data", remote=True)["copied_files"] == 1
    assert fake_modal.volumes("beta") == {"data": {"a.txt": "alpha"}}


def test_remote_verification_reads_back_files_copied_by_an_unverified_run(manager, fake_modal):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))
    manager.transfer_volume("alpha", "beta", "data", remote=True)
    fake_modal.set_file("beta", "data", "a.txt", "ALPHA")  # same size, different content
    with pytest.raises(AccountManagerError, match="--force"):
        manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True)
    assert fake_modal.volumes("beta")["data"]["a.txt"] == "ALPHA"
    fake_modal.clear_log()

    result = manager.transfer_volume("alpha", "beta", "data", remote=True, verify=True, force=True)

    assert fake_modal.volumes("beta") == {"data": FILES}
    assert (result["copied_files"], result["skipped_files"]) == (1, 4)
    assert result["verified"] is True
    assert paths(record for record in fake_modal.log("read_file") if record["account"] == "alpha") == ["a.txt"]


def test_remote_copy_never_shows_the_source_token(manager, fake_modal, capfd):
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="source-secret-value", activate=True)
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    state = volumes(alpha={"data": {"a.txt": "1"}})
    state["tokens"] = {}  # the fake rejects the token, like Modal would reject a revoked one
    fake_modal.write(state)

    with pytest.raises(ExternalCommandError) as error:
        manager.transfer_volume("alpha", "beta", "data", remote=True)

    captured = capfd.readouterr()
    assert "unknown token" in str(error.value) and "fake modal: rejected" in captured.err
    assert "source-secret-value" not in captured.out + captured.err + str(error.value)
    assert "source-secret-value" not in fake_modal.log_path.read_text(encoding="utf-8")


def test_remote_copy_needs_a_token_in_the_source_account(manager, fake_modal):
    oauth = {"oauth_refresh_token": "refresh-123456", "oauth_client_id": "client-123456", "oauth_jwt_key": "jwt-123456"}
    manager.import_profile_section("alpha", profile=None, section=oauth, activate=True, reason="test")
    manager.add_token_account("beta", profile=None, token_id="ak-beta", token_secret="as-beta")
    manager.volumes.report = lambda message: None
    fake_modal.write(volumes(alpha={"data": {"a.txt": "1"}}))

    with pytest.raises(AccountManagerError, match="--remote needs a source account with token credentials"):
        manager.transfer_volume("alpha", "beta", "data", remote=True)
    assert fake_modal.log("remote_call", "create_volume") == []


# ------------------------------------------------------------------------------------- the helper process


def test_helper_restores_a_missing_profile_and_hides_credentials_it_prints(manager, fake_modal, capfd):
    secrets = {"oauth_refresh_token": "refresh-value-123456", "oauth_client_id": "client-id-123456", "oauth_jwt_key": "jwt-key-123456"}
    manager.add_token_account("alpha", profile=None, token_id="ak-alpha", token_secret="as-alpha", activate=True)
    manager.import_profile_section("sso", profile=None, section=secrets, reason="test")
    manager.config_path.write_text('[alpha]\ntoken_id = "ak-alpha"\ntoken_secret = "as-alpha"\nactive = true\n', encoding="utf-8")
    state = {"profiles": {"sso": {"volumes": {"data": {}}}}, "leak_config": True}
    fake_modal.write(state)

    with pytest.raises(ExternalCommandError) as error:
        manager.sdk.inventory("sso", "data")

    shown = capfd.readouterr()
    everything = shown.out + shown.err + str(error.value)
    assert "[sso]" in shown.err, "the profile is written back to the config before the helper starts"
    assert [value for value in (*secrets.values(), "as-alpha") if value in everything] == []
    assert "[redacted]" in shown.err and "[redacted]" in str(error.value)


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("print('not json')", "malformed output"),
        ("import json; print(json.dumps({'no': 'type'}))", "malformed output"),
        ("import sys; sys.exit(3)", "exited with code 3 without a result"),
        ("import json; print(json.dumps({'type': 'result', 'data': {'entries': 5}}))", "malformed output"),
        ("import json; print(json.dumps({'type': 'result', 'data': {'volumes': 'x'}}))", "malformed output"),
        ("import json, sys; print(json.dumps({'type': 'result', 'data': {'entries': 0}})); sys.exit(3)", "exited with code 3"),
        ("import json; print(json.dumps({'type': 'result', 'data': 'not a dict'}))", "without a result"),
    ],
)
def test_broken_helper_output_fails_closed(manager, fake_modal, tmp_path: Path, monkeypatch, script, message):
    seed(manager)
    launcher = tmp_path / "python"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable} -c \"{script}\"\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON", str(launcher))
    manager.sdk._python = None

    with pytest.raises(ExternalCommandError, match=message):
        manager.sdk.inventory("alpha", "data") if "entries" in script or "volumes" not in script else manager.sdk.list_volume_names("alpha")


def test_a_helper_that_skips_a_file_is_not_trusted(manager, fake_modal, tmp_path: Path, monkeypatch):
    seed(manager)
    launcher = tmp_path / "python"
    script = "import json; print(json.dumps({'type': 'result', 'data': {'files': 2}}))"
    launcher.write_text(f"#!/bin/sh\nexec {sys.executable} -c \"{script}\"\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON", str(launcher))
    manager.sdk._python = None

    with pytest.raises(ExternalCommandError, match="malformed output during hash"):
        manager.sdk.hash("alpha", "data", ["a.txt", "b.txt"])


def test_interpreter_is_read_from_the_modal_console_script(tmp_path: Path):
    def script(text: str) -> str:
        path = tmp_path / f"modal-{abs(hash(text))}"
        path.write_text(text, encoding="utf-8")
        return str(path)

    assert interpreter_of(script("#!/opt/tools/modal/bin/python3.13\nimport sys\n")) == "/opt/tools/modal/bin/python3.13"
    assert interpreter_of(script("#!/usr/bin/env python3\n")) == shutil.which("python3")
    long_path = "/a/very/long/path/bin/python"
    assert interpreter_of(script(f"#!/bin/sh\n'''exec' \"{long_path}\" \"$0\" \"$@\"\n' '''\nimport sys\n")) == long_path
    assert interpreter_of(script("\x7fELF binary")) is None
    assert interpreter_of(str(tmp_path / "missing")) is None


# ------------------------------------------------------------------------------------------ command line


def cli(manager: ModalMultiAccountManager, *args: str) -> list[str]:
    return ["--home", str(manager.store.root), "--config-path", str(manager.config_path), *args]


def test_cli_passes_every_option(manager, monkeypatch, capsys):
    captured = {}

    def fake_transfer(self, source, destination, volume, **options):
        captured.update(source=source, destination=destination, volume=volume, **options)
        name = options.get("destination_volume") or volume
        return {
            "source_volume": volume, "destination_volume": name, "created_volume": True, "files": 2, "bytes": 12,
            "copied_files": 2, "skipped_files": 0, "verified": True,
        }

    monkeypatch.setattr(ModalMultiAccountManager, "transfer_volume", fake_transfer)
    rc = main(
        cli(
            manager, "transfer", "alpha", "beta", "data", "--dest-volume", "data-copy", "--force", "--yes", "--verify",
            "--remote", "--no-resume", "--source-env", "main", "--dest-env", "backup", "--staging-dir", "/big/disk",
        )
    )

    assert rc == 0
    assert captured == {
        "source": "alpha",
        "destination": "beta",
        "volume": "data",
        "destination_volume": "data-copy",
        "force": True,
        "staging_parent": Path("/big/disk"),
        "source_environment": "main",
        "destination_environment": "backup",
        "verify": True,
        "verify_full": False,
        "remote": True,
        "resume": False,
        "dry_run": False,
        "include": (),
        "exclude": (),
        "workers": 16,
    }
    output = capsys.readouterr().out
    assert "transferred: data -> data-copy (2 files, 12 B; copied 2, already there 0, created destination volume, verified)" in output
    assert "source volumes were not modified or deleted" in output


def test_cli_json_is_machine_readable_and_progress_stays_on_stderr(manager, fake_modal, capfd):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES)}))

    rc = main(cli(manager, "transfer", "alpha", "beta", "data", "--yes", "--json", "--verify"))

    captured = capfd.readouterr()
    payload = json.loads(captured.out)
    assert rc == 0
    assert (payload["total_volumes"], payload["total_files"], payload["dry_run"]) == (1, 5, False)
    assert payload["volumes"][0]["verified"] is True
    assert "data: 5/5 files" in captured.err


def test_cli_copies_several_named_volumes(manager, fake_modal, capsys):
    seed(manager)
    fake_modal.write(volumes(alpha={"one": {"a": "1"}, "two": {"b": "2"}, "three": {"c": "3"}}))

    assert main(cli(manager, "transfer", "alpha", "beta", "one", "three", "--yes")) == 0
    assert sorted(fake_modal.volumes("beta")) == ["one", "three"]
    assert "transfer complete: 2 volumes, 2 files" in capsys.readouterr().out

    assert main(cli(manager, "transfer", "alpha", "beta", "one", "two", "--dest-volume", "x", "--yes")) == 2
    assert main(cli(manager, "transfer", "alpha", "beta", "one", "--all-volumes", "--yes")) == 2
    assert main(cli(manager, "transfer", "alpha", "beta", "--yes")) == 2


def test_cli_dry_run_needs_no_confirmation_and_says_when_force_is_required(manager, fake_modal, capsys):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": dict(FILES), "clean": {"a": "1"}}, beta={"data": {"a.txt": "foreign"}}))
    before = fake_modal.read()

    assert main(cli(manager, "transfer", "alpha", "beta", "clean", "--dry-run")) == 0
    clean = capsys.readouterr().out
    assert "plan: clean -> clean (through this computer)" in clean
    assert "to copy:        1 files, 1 B" in clean and "the volume will be created" in clean
    assert "dry run: nothing was changed" in clean

    assert main(cli(manager, "transfer", "alpha", "beta", "data", "--dry-run", "--json")) == 2
    assert json.loads(capsys.readouterr().out)["volumes"][0]["needs_force"] is True
    assert main(cli(manager, "transfer", "alpha", "beta", "data", "--dry-run", "--force")) == 0
    capsys.readouterr()
    assert main(cli(manager, "transfer", "alpha", "beta", "data", "--dry-run", "--remote")) == 2
    blocked = capsys.readouterr().out
    assert "plan: data -> data (inside Modal)" in blocked
    assert "blocked:        the destination has 1 files that modal-multi-account-manager did not copy" in blocked
    assert fake_modal.read() == before


def test_cli_asks_before_writing_and_names_the_token_in_remote_mode(manager, fake_modal, monkeypatch, capsys):
    seed(manager)
    fake_modal.write(volumes(alpha={"data": {"a": "1"}}))

    assert main(cli(manager, "transfer", "alpha", "beta", "data")) == 2
    assert main(cli(manager, "transfer", "alpha", "beta", "data", "--remote")) == 2
    assert fake_modal.volumes("beta") == {}
    capsys.readouterr()

    class Terminal:
        def isatty(self):
            return True

        def readline(self):
            return "no\n"

    monkeypatch.setattr(sys, "stdin", Terminal())
    assert main(cli(manager, "transfer", "alpha", "beta", "data", "--remote")) == 2
    assert "the token of the source account is sent to a container of the destination account" in capsys.readouterr().err


def test_sigterm_stops_the_helper_and_removes_plaintext_staging(manager, fake_modal, tmp_path: Path):
    seed(manager)
    marker = tmp_path / "helper.pid"
    fake_modal.write({**volumes(alpha={"data": {"secret.txt": "PLAINTEXT-DATA!"}}), "hang_download": True})
    env = {**os.environ, "FAKE_MODAL_PID": str(marker)}
    process = subprocess.Popen(
        [sys.executable, "-m", "modal_multi_account_manager", *cli(manager, "transfer", "alpha", "beta", "data", "--yes")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 30
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    helper = int(marker.read_text())
    staged = [path for path in (manager.store.root / "tmp").rglob("*") if path.is_file() and path.suffix != ".json"]
    assert [path.read_text() for path in staged] == ["PLAINTEXT-DATA!"]

    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=30) == 128 + signal.SIGTERM

    assert list((manager.store.root / "tmp").rglob("*")) == []
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            os.kill(helper, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            break
    else:
        pytest.fail("the helper process survived")
