from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .atomic import ensure_private_dir, exclusive_lock, write_text_atomic
from .crypto import utc_now
from .errors import CockpitError, CryptoError
from .i18n import tr
from .modal_sdk import Inventory, ModalSdk
from .store import Store, canonical_json_bytes, validate_name

STATE_KIND = "modal-transfer-state"
REMOTE_APP_NAME = "modal-cockpit-transfer"


def format_size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{int(amount)} B" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


@dataclass(frozen=True)
class PlannedFile:
    path: str
    size: int
    mtime: int
    overwrite: bool = False
    """The destination already has a file at this path."""
    known_sha256: str | None = None
    """Hash recorded by an earlier run; the copy is kept when the destination still has that content."""


@dataclass
class TransferPlan:
    """What a transfer of one volume will do, decided before anything is written."""

    source_account: str
    destination_account: str
    source_volume: str
    destination_volume: str
    source_environment: str | None
    destination_environment: str | None
    mode: str
    create_volume: bool
    fs_version: int | None
    total_files: int
    total_bytes: int
    directories: list[str]
    copy: list[PlannedFile] = field(default_factory=list)
    skipped_files: int = 0
    skipped_bytes: int = 0
    conflicts: list[str] = field(default_factory=list)
    """Source paths the destination already has, in files modal-cockpit did not copy."""
    foreign: list[str] = field(default_factory=list)
    """Destination-only files modal-cockpit did not copy."""
    staging_bytes: int = 0

    @property
    def copy_bytes(self) -> int:
        return sum(item.size for item in self.copy)

    def needs_force(self) -> bool:
        return bool(self.conflicts or self.foreign)

    def summary(self) -> dict[str, Any]:
        return {
            "source_account": self.source_account,
            "destination_account": self.destination_account,
            "source_volume": self.source_volume,
            "destination_volume": self.destination_volume,
            "mode": self.mode,
            "create_volume": self.create_volume,
            "fs_version": self.fs_version,
            "files": self.total_files,
            "bytes": self.total_bytes,
            "directories": len(self.directories),
            "copy_files": len(self.copy),
            "copy_bytes": self.copy_bytes,
            "skipped_files": self.skipped_files,
            "skipped_bytes": self.skipped_bytes,
            "conflicting_files": len(self.conflicts),
            "foreign_files": len(self.foreign),
            "needs_force": self.needs_force(),
            "staging_bytes": self.staging_bytes,
        }


class TransferState:
    """What modal-cockpit has copied into one destination volume, kept encrypted in the store.

    It lets an interrupted transfer continue and tells the files modal-cockpit wrote from files that
    were already in the destination. An entry is ``pending`` from the moment a copy is started until
    it is confirmed.
    """

    def __init__(self, store: Store, identity: dict[str, Any]):
        self.store = store
        self.identity = identity
        digest = hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
        self.path = store.root / "transfers" / f"{digest[:32]}.mctransfer"
        self.files: dict[str, dict[str, Any]] = {}
        self.changed = False

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.store.cipher.decrypt(self.path.read_text(encoding="utf-8"), expected_kind=STATE_KIND))
        except (CryptoError, OSError, ValueError) as exc:
            raise CockpitError(
                tr(
                    "transfer state {path} cannot be read: {exc}; remove the file or pass --no-resume to start over",
                    path=self.path,
                    exc=exc,
                )
            ) from exc
        files = payload.get("files") if isinstance(payload, dict) else None
        if not isinstance(files, dict) or payload.get("schema_version") != 1 or payload.get("transfer") != self.identity:
            raise CockpitError(
                tr(
                    "transfer state {path} has an unexpected format; remove the file or pass --no-resume to start over",
                    path=self.path,
                )
            )
        self.files = {
            path: entry
            for path, entry in files.items()
            if isinstance(path, str) and isinstance(entry, dict) and isinstance(entry.get("size"), int)
        }

    def save(self) -> None:
        ensure_private_dir(self.path.parent)
        payload = {"schema_version": 1, "transfer": self.identity, "updated_at": utc_now(), "files": self.files}
        write_text_atomic(self.path, self.store.cipher.encrypt(STATE_KIND, canonical_json_bytes(payload)), mode=0o600)
        self.changed = False

    def owns(self, path: str, destination_size: int) -> bool:
        """True when the destination file at ``path`` was written by modal-cockpit and not changed since."""

        entry = self.files.get(path)
        return entry is not None and (bool(entry.get("pending")) or entry["size"] == destination_size)

    def start(self, item: PlannedFile) -> None:
        self.files[item.path] = {"size": item.size, "mtime": item.mtime, "sha256": None, "verified": False, "pending": True}

    def finish(self, item: PlannedFile, sha256: str, *, verified: bool) -> None:
        self.files[item.path] = {"size": item.size, "mtime": item.mtime, "sha256": sha256, "verified": verified, "pending": False}


def batches(files: Sequence[PlannedFile], max_bytes: int, max_files: int) -> Iterator[list[PlannedFile]]:
    """Split files into groups that stay within both limits; a single larger file is a group of its own."""

    group: list[PlannedFile] = []
    size = 0
    for item in files:
        if group and (size + item.size > max_bytes or len(group) >= max_files):
            yield group
            group, size = [], 0
        group.append(item)
        size += item.size
    if group:
        yield group


class ProgressLine:
    """Prints how far a copy has got, at most once every ten seconds."""

    def __init__(self, plan: TransferPlan, report: Callable[[str], None]):
        self.plan = plan
        self.report = report
        self.started = time.monotonic()
        self.printed = 0.0

    def __call__(self, files_done: int, bytes_done: int, *, final: bool = False) -> None:
        now = time.monotonic()
        if not final and now - self.printed < 10.0:
            return
        self.printed = now
        self.report(
            tr(
                "{volume}: {files_done}/{files} files, {done} of {total}, {seconds:.0f} s",
                volume=self.plan.destination_volume,
                files_done=files_done,
                files=len(self.plan.copy),
                done=format_size(bytes_done),
                total=format_size(self.plan.copy_bytes),
                seconds=now - self.started,
            )
        )


class VolumeTransfer:
    """Copies Modal volumes between managed accounts.

    A transfer never deletes or changes the source. It copies the files the destination lacks, either
    through private local staging in bounded portions or, in remote mode, inside Modal. It can be
    stopped and started again: the state kept in the store records what has been copied.
    """

    local_batch_bytes = 1 << 30
    local_batch_files = 2000
    remote_batch_bytes = 8 << 30
    remote_batch_files = 5000

    def __init__(self, sdk: ModalSdk, store: Store, report: Callable[[str], None] | None = None):
        self.sdk = sdk
        self.store = store
        self.report = report or (lambda message: print(message, file=sys.stderr, flush=True))

    @staticmethod
    def _validate_remote_volume_path(path: str) -> None:
        if not path or path.startswith("/") or "\x00" in path:
            raise CockpitError(tr("unsafe path in Modal volume: {path!r}", path=path))
        if any(part in ("", ".", "..") for part in path.split("/")):
            raise CockpitError(tr("unsafe or non-canonical path in Modal volume: {path!r}", path=path))
        try:
            path.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise CockpitError(tr("unsafe path in Modal volume: {path!r}", path=path)) from exc

    @staticmethod
    def _quote_names(names: Sequence[str], limit: int = 5) -> str:
        return ", ".join(repr(name) for name in names[:limit])

    @staticmethod
    def validate_destination_volume_name(volume: str) -> str:
        volume = validate_name(volume, label=tr("destination Modal volume name"))
        if len(volume) > 64 or re.fullmatch(r"[A-Za-z0-9_.-]+", volume) is None or re.fullmatch(r"ap-[A-Za-z0-9]{22}", volume):
            raise CockpitError(
                tr(
                    "invalid destination Modal volume name {volume!r}: use up to 64 Latin letters, digits and "
                    "'-_.'; App ID style names are not allowed",
                    volume=volume,
                )
            )
        return volume

    def source_inventory(self, alias: str, volume: str, *, environment: str | None = None) -> Inventory:
        """List a source volume and refuse anything that cannot be copied faithfully."""

        inventory = self.sdk.inventory(alias, volume, environment=environment)
        for path, kind in sorted(inventory.other.items()):
            self._validate_remote_volume_path(path)
            raise CockpitError(
                tr(
                    "volume {volume!r} has an unsupported entry {path!r} of type {entry_type!r}; only regular "
                    "files and directories are transferred",
                    volume=volume,
                    path=path,
                    entry_type=kind,
                )
            )
        for path in (*inventory.files, *inventory.directories):
            self._validate_remote_volume_path(path)
        return inventory

    def _write_transfer_journal(self, staging_parent: Path, *, volume: str, phase: str) -> Path:
        journal_dir = self.store.root / "tmp"
        ensure_private_dir(journal_dir)
        journal = journal_dir / f"transfer-journal-{os.getpid()}-{secrets.token_hex(6)}.json"
        payload = {
            "schema_version": 1,
            "phase": phase,
            "volume": volume,
            "staging_parent": str(staging_parent),
            "pid": os.getpid(),
            "created_at": utc_now(),
        }
        write_text_atomic(journal, json.dumps(payload, ensure_ascii=False, indent=2) + "\n", mode=0o600)
        return journal

    def _staging_parent(self, staging_parent: Path | None) -> Path:
        if staging_parent is None:
            parent = self.store.root / "tmp"
            ensure_private_dir(parent)
            return parent
        parent = staging_parent.expanduser()
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CockpitError(tr("failed to prepare staging directory {parent}: {exc}", parent=parent, exc=exc)) from exc
        if not parent.is_dir():
            raise CockpitError(tr("staging parent is not a directory: {parent}", parent=parent))
        return parent

    def plan_volume(
        self,
        source_alias: str,
        destination_alias: str,
        volume: str,
        *,
        destination_volume: str | None = None,
        force: bool = False,
        source_environment: str | None = None,
        destination_environment: str | None = None,
        verify: bool = False,
        remote: bool = False,
        resume: bool = True,
    ) -> tuple[TransferPlan, TransferState]:
        """Compare source and destination and decide what to copy. Reads both accounts, writes nothing."""

        source_alias = validate_name(source_alias, label=tr("source account"))
        destination_alias = validate_name(destination_alias, label=tr("destination account"))
        volume = validate_name(volume, label=tr("source volume"))
        destination_volume = (
            volume if destination_volume is None else validate_name(destination_volume, label=tr("destination volume"))
        )
        self.validate_destination_volume_name(destination_volume)
        if source_alias == destination_alias:
            raise CockpitError(tr("transfer copies between different accounts only"))
        if volume.startswith("-") or destination_volume.startswith("-"):
            raise CockpitError(tr("volume names must not start with '-'"))

        if volume not in self.sdk.list_volume_names(source_alias, environment=source_environment):
            raise CockpitError(
                tr("volume {volume!r} not found in account {source_alias!r}", volume=volume, source_alias=source_alias)
            )
        source = self.source_inventory(source_alias, volume, environment=source_environment)
        exists = destination_volume in self.sdk.list_volume_names(destination_alias, environment=destination_environment)
        destination = (
            self.sdk.inventory(destination_alias, destination_volume, environment=destination_environment)
            if exists
            else Inventory()
        )
        accounts = self.sdk.cli.accounts
        state = TransferState(
            self.store,
            {
                "source_account": source_alias,
                "source_profile": accounts.account_profile(source_alias),
                "source_environment": source_environment or "",
                "source_volume": volume,
                "destination_account": destination_alias,
                "destination_profile": accounts.account_profile(destination_alias),
                "destination_environment": destination_environment or "",
                "destination_volume": destination_volume,
            },
        )
        if resume:
            state.load()

        plan = TransferPlan(
            source_account=source_alias,
            destination_account=destination_alias,
            source_volume=volume,
            destination_volume=destination_volume,
            source_environment=source_environment,
            destination_environment=destination_environment,
            mode="remote" if remote else "local",
            create_volume=not exists,
            fs_version=source.fs_version,
            total_files=len(source.files),
            total_bytes=source.bytes,
            directories=sorted(source.directories),
        )
        for path, item in sorted(source.files.items()):
            existing = destination.files.get(path)
            entry = state.files.get(path)
            if existing is None:
                plan.copy.append(PlannedFile(path, item.size, item.mtime))
            elif not state.owns(path, existing.size):
                plan.conflicts.append(path)
                plan.copy.append(PlannedFile(path, item.size, item.mtime, overwrite=True))
            elif entry is None or existing.size != item.size or entry["size"] != item.size or entry.get("mtime") != item.mtime:
                # Our own copy is incomplete or the source file has changed since: copy it again.
                plan.copy.append(PlannedFile(path, item.size, item.mtime, overwrite=True))
            elif verify and not entry.get("verified"):
                # Copied by an interrupted or unverified run: read it back, copy again only if it differs.
                plan.copy.append(PlannedFile(path, item.size, item.mtime, overwrite=True, known_sha256=entry.get("sha256")))
            else:
                if entry.get("pending"):
                    # An interrupted run did finish this file: it is complete in the destination.
                    entry["pending"] = False
                    state.changed = True
                plan.skipped_files += 1
                plan.skipped_bytes += item.size
        plan.foreign = sorted(
            path for path, item in destination.files.items() if path not in source.files and not state.owns(path, item.size)
        )
        if not remote:
            groups = batches(plan.copy, self.local_batch_bytes, self.local_batch_files)
            plan.staging_bytes = max((sum(item.size for item in group) for group in groups), default=0)
        return plan, state

    def _require_unblocked(self, plan: TransferPlan, force: bool) -> None:
        if plan.needs_force() and not force:
            names = plan.conflicts or plan.foreign
            raise CockpitError(
                tr(
                    "destination volume {destination_volume!r} already has data that modal-cockpit did not copy "
                    "({count} files, for example {names}); use --force to merge/overwrite or choose --dest-volume",
                    destination_volume=plan.destination_volume,
                    count=len(plan.conflicts) + len(plan.foreign),
                    names=self._quote_names(names, limit=3),
                )
            )

    def transfer_volume(
        self,
        source_alias: str,
        destination_alias: str,
        volume: str,
        *,
        destination_volume: str | None = None,
        force: bool = False,
        staging_parent: Path | None = None,
        source_environment: str | None = None,
        destination_environment: str | None = None,
        verify: bool = False,
        remote: bool = False,
        resume: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        self.store.ensure_layout()
        with exclusive_lock(self.store.root / "modal-cockpit-transfer.lock"):
            plan, state = self.plan_volume(
                source_alias,
                destination_alias,
                volume,
                destination_volume=destination_volume,
                force=force,
                source_environment=source_environment,
                destination_environment=destination_environment,
                verify=verify,
                remote=remote,
                resume=resume,
            )
            if dry_run:
                return {**plan.summary(), "dry_run": True}
            self._require_unblocked(plan, force)
            return self._execute(plan, state, force=force, staging_parent=staging_parent, verify=verify)

    def transfer_volumes(
        self,
        source_alias: str,
        destination_alias: str,
        *,
        volumes: Sequence[str] | None = None,
        force: bool = False,
        staging_parent: Path | None = None,
        source_environment: str | None = None,
        destination_environment: str | None = None,
        verify: bool = False,
        remote: bool = False,
        resume: bool = True,
        dry_run: bool = False,
    ) -> list[dict[str, Any]]:
        """Copy several volumes, or every volume of the source account when ``volumes`` is None."""

        self.store.ensure_layout()
        with exclusive_lock(self.store.root / "modal-cockpit-transfer.lock"):
            if volumes is None:
                names = self.sdk.list_volume_names(source_alias, environment=source_environment)
            else:
                names = list(dict.fromkeys(validate_name(volume, label=tr("Modal volume name")) for volume in volumes))
            for volume in names:
                self.validate_destination_volume_name(volume)
                if volume.startswith("-"):
                    raise CockpitError(
                        tr(
                            "volume name {volume!r} starts with '-'; such a volume cannot be passed to Modal CLI safely",
                            volume=volume,
                        )
                    )
            # Every volume is planned before the first byte is copied, so a problem with a later
            # volume is reported while nothing has been written yet.
            planned = [
                self.plan_volume(
                    source_alias,
                    destination_alias,
                    volume,
                    force=force,
                    source_environment=source_environment,
                    destination_environment=destination_environment,
                    verify=verify,
                    remote=remote,
                    resume=resume,
                )
                for volume in names
            ]
            if dry_run:
                return [{**plan.summary(), "dry_run": True} for plan, _state in planned]
            for plan, _state in planned:
                self._require_unblocked(plan, force)
            results: list[dict[str, Any]] = []
            for plan, state in planned:
                try:
                    results.append(self._execute(plan, state, force=force, staging_parent=staging_parent, verify=verify))
                except CockpitError as exc:
                    completed = ", ".join(item["source_volume"] for item in results) or "(none)"
                    raise CockpitError(
                        tr(
                            "transfer of volume {volume!r} failed after {done}/{total} successful volumes "
                            "[{completed}]: {exc}",
                            volume=plan.source_volume,
                            done=len(results),
                            total=len(names),
                            completed=completed,
                            exc=exc,
                        )
                    ) from exc
            return results

    def _execute(
        self,
        plan: TransferPlan,
        state: TransferState,
        *,
        force: bool,
        staging_parent: Path | None,
        verify: bool,
    ) -> dict[str, Any]:
        remote = plan.mode == "remote"
        parent = self._staging_parent(staging_parent)
        if not remote and plan.staging_bytes:
            free = shutil.disk_usage(parent).free
            needed = plan.staging_bytes + plan.staging_bytes // 20 + (64 << 20)
            if free < needed:
                raise CockpitError(
                    tr(
                        "not enough free space for staging in {parent}: {needed} needed, {free} free; choose "
                        "another disk with --staging-dir or use --remote",
                        parent=parent,
                        needed=format_size(needed),
                        free=format_size(free),
                    )
                )
        source_token = None
        if remote:
            source_token = self.sdk.cli.accounts.account_token(plan.source_account)
            if source_token is None:
                raise CockpitError(
                    tr(
                        "--remote needs a source account with token credentials; {alias!r} uses another kind of "
                        "authorization",
                        alias=plan.source_account,
                    )
                )

        self.report(
            tr(
                "{volume}: {copy_files} files ({copy_size}) to copy, {skipped_files} already copied",
                volume=plan.destination_volume,
                copy_files=len(plan.copy),
                copy_size=format_size(plan.copy_bytes),
                skipped_files=plan.skipped_files,
            )
        )
        journal = self._write_transfer_journal(parent, volume=plan.source_volume, phase="transfer")
        try:
            if plan.create_volume:
                self.sdk.create_volume(
                    plan.destination_account,
                    plan.destination_volume,
                    environment=plan.destination_environment,
                    fs_version=plan.fs_version,
                )
            if plan.copy:
                for item in plan.copy:
                    state.start(item)
                state.save()
                if remote:
                    assert source_token is not None
                    self._copy_remote(plan, state, source_token, verify=verify)
                else:
                    self._copy_local(plan, state, parent, verify=verify)

            # The destination is listed once more: every source file must be there with its size.
            final = self.sdk.inventory(
                plan.destination_account, plan.destination_volume, environment=plan.destination_environment
            )
            expected = {item.path: item.size for item in plan.copy}
            wrong = sorted(path for path, size in expected.items() if path not in final.files or final.files[path].size != size)
            if wrong:
                raise CockpitError(
                    tr(
                        "destination volume {volume!r} is incomplete after the copy: {names}",
                        volume=plan.destination_volume,
                        names=self._quote_names(wrong),
                    )
                )
            if verify and not force:
                known = set(expected) | set(state.files)
                unexpected = sorted(path for path in final.files if path not in known)
                if unexpected:
                    raise CockpitError(
                        tr(
                            "verification failed: the destination has files that are not in the source: {names}",
                            names=self._quote_names(unexpected),
                        )
                    )
            if state.changed:
                state.save()
            return {
                "source_account": plan.source_account,
                "destination_account": plan.destination_account,
                "source_volume": plan.source_volume,
                "destination_volume": plan.destination_volume,
                "created_volume": plan.create_volume,
                "mode": plan.mode,
                "files": plan.total_files,
                "directories": len(plan.directories),
                "bytes": plan.total_bytes,
                "copied_files": len(plan.copy),
                "copied_bytes": plan.copy_bytes,
                "skipped_files": plan.skipped_files,
                "skipped_bytes": plan.skipped_bytes,
                "verified": verify,
                "dry_run": False,
            }
        finally:
            journal.unlink(missing_ok=True)

    def _verification_failed(self, names: Sequence[str]) -> CockpitError:
        return CockpitError(
            tr(
                "verification failed for {count} files ({names}); the destination was not rolled back",
                count=len(names),
                names=self._quote_names(names),
            )
        )

    def _copy_local(self, plan: TransferPlan, state: TransferState, parent: Path, *, verify: bool) -> None:
        """Download a bounded portion, upload it, read it back when asked, delete it, repeat."""

        source = (plan.source_account, plan.source_volume)
        destination = (plan.destination_account, plan.destination_volume)
        progress = ProgressLine(plan, self.report)
        files_done = bytes_done = 0
        with tempfile.TemporaryDirectory(prefix="volume-transfer-", dir=parent) as directory:
            staging = Path(directory)
            for group in batches(plan.copy, self.local_batch_bytes, self.local_batch_files):
                # Files copied by an earlier run are kept when the destination still has the recorded content.
                recheck = [item for item in group if item.known_sha256]
                if recheck:
                    read_back = self.sdk.hash(*destination, [item.path for item in recheck], environment=plan.destination_environment)
                    for item, (size, digest) in zip(recheck, read_back, strict=True):
                        if (size, digest) == (item.size, item.known_sha256):
                            state.finish(item, digest, verified=True)
                    state.save()
                todo = [item for item in group if not (item.known_sha256 and state.files[item.path].get("verified"))]
                staged = [(item.path, staging / f"{index:06d}") for index, item in enumerate(todo)]
                try:
                    if todo:
                        downloaded = self.sdk.download(
                            *source,
                            staged,
                            environment=plan.source_environment,
                            on_progress=lambda count, files=files_done, base=bytes_done: progress(files, base + count),
                        )
                        changed = [item.path for item, (size, _digest) in zip(todo, downloaded, strict=True) if size != item.size]
                        if changed:
                            raise CockpitError(
                                tr(
                                    "download of volume {volume!r} is incomplete: sizes differ for {names}",
                                    volume=plan.source_volume,
                                    names=self._quote_names(changed),
                                )
                            )
                        # The hash is recorded before the upload, so a run interrupted right after it can
                        # confirm these files by reading them back and need not copy them again.
                        for item, (_size, digest) in zip(todo, downloaded, strict=True):
                            state.files[item.path]["sha256"] = digest
                        state.save()
                        self.sdk.upload(
                            *destination,
                            staged,
                            environment=plan.destination_environment,
                            force=any(item.overwrite for item in todo),
                        )
                        if verify:
                            # Until the read-back matches, the files stay marked as an unfinished copy of
                            # ours, so a failed verification is repaired by simply running again.
                            read_back = self.sdk.hash(
                                *destination, [item.path for item in todo], environment=plan.destination_environment
                            )
                            different = [
                                item.path
                                for item, original, copy in zip(todo, downloaded, read_back, strict=True)
                                if original != copy
                            ]
                            if different:
                                raise self._verification_failed(different)
                        for item, (_size, digest) in zip(todo, downloaded, strict=True):
                            state.finish(item, digest, verified=verify)
                        state.save()
                finally:
                    for _path, local in staged:
                        local.unlink(missing_ok=True)
                files_done += len(group)
                bytes_done += sum(item.size for item in group)
                progress(files_done, bytes_done)
        progress(files_done, bytes_done, final=True)

    def _copy_remote(self, plan: TransferPlan, state: TransferState, source_token: tuple[str, str], *, verify: bool) -> None:
        """Run a function in the destination account that reads the source volume with the source token."""

        groups = list(batches(plan.copy, self.remote_batch_bytes, self.remote_batch_files))
        request = {
            "op": "copy",
            "app_name": REMOTE_APP_NAME,
            "source_volume": plan.source_volume,
            "source_environment": plan.source_environment,
            "source_token": {"id": source_token[0], "secret": source_token[1]},
            "destination_volume": plan.destination_volume,
            "destination_environment": plan.destination_environment,
            "verify": verify,
            "directories": plan.directories,
            "batches": [
                [{"path": item.path, "size": item.size, "sha256": item.known_sha256} for item in group] for group in groups
            ],
        }
        progress = ProgressLine(plan, self.report)
        totals = {"files": 0, "base": 0}
        received: dict[int, dict[int, dict[str, Any]]] = {}
        problems: dict[str, list[str]] = {"size": [], "hash": []}

        def on_event(event: dict[str, Any]) -> None:
            kind = event.get("type")
            if kind == "progress":
                progress(totals["files"], totals["base"] + int(event["bytes"]))
            elif kind == "file":
                received.setdefault(int(event["batch"]), {})[int(event["index"])] = event
            elif kind == "batch":
                index = int(event["index"])
                group = groups[index]
                results = received.pop(index, {})
                for position, item in enumerate(group):
                    result = results.get(position)
                    if result is None or int(result["size"]) != item.size:
                        problems["size"].append(item.path)
                    elif verify and result.get("verified") is not True:
                        problems["hash"].append(item.path)
                    else:
                        state.finish(item, str(result["sha256"]), verified=verify)
                state.save()
                totals["files"] += len(group)
                totals["base"] += sum(item.size for item in group)
                progress(totals["files"], totals["base"])

        self.sdk.call(
            plan.destination_account,
            request,
            script="remote_copy.py",
            on_event=on_event,
            extra_secrets=source_token,
        )
        progress(totals["files"], totals["base"], final=True)
        if problems["size"]:
            raise CockpitError(
                tr(
                    "download of volume {volume!r} is incomplete: sizes differ for {names}",
                    volume=plan.source_volume,
                    names=self._quote_names(problems["size"]),
                )
            )
        if problems["hash"]:
            raise self._verification_failed(problems["hash"])
