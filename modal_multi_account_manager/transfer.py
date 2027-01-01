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
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from .atomic import ensure_private_dir, exclusive_lock, write_text_atomic
from .crypto import utc_now
from .errors import AccountManagerError, CryptoError
from .i18n import tr
from .modal_sdk import Inventory, ModalSdk, worker_count
from .store import Store, canonical_json_bytes, validate_name
from .volume_paths import PathSelection, validate_inventory

STATE_KIND = "modal-transfer-state"
REMOTE_APP_NAME = "modal-multi-account-manager-transfer"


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
    """Expected content of this source revision, if already read."""
    allowed: tuple[str, ...] = ()
    """Destination hashes we can replace. An empty tuple on overwrite means explicit --force."""


@dataclass
class LocalBatch:
    files: list[PlannedFile]
    prefetch: bool
    """Can be staged while the previous batch is being published."""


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
    destination_fs_version: int | None
    workers: int
    selection: PathSelection
    filtered_files: int
    filtered_bytes: int
    total_files: int
    total_bytes: int
    directories: list[str]
    expected: dict[str, int]
    missing_directories: list[str]
    verify_full: bool = False
    copy: list[PlannedFile] = field(default_factory=list)
    skipped_files: int = 0
    skipped_bytes: int = 0
    conflicts: list[str] = field(default_factory=list)
    """Source paths the destination already has, in files modal-multi-account-manager did not copy."""
    foreign: list[str] = field(default_factory=list)
    """Destination-only files modal-multi-account-manager did not copy."""
    staging_bytes: int = 0
    local_batches: list[LocalBatch] = field(default_factory=list)

    @property
    def copy_bytes(self) -> int:
        return sum(item.size for item in self.copy)

    def needs_force(self) -> bool:
        return bool(self.conflicts or self.foreign)

    def scope(self) -> dict[str, Any]:
        details = {}
        if self.selection:
            details.update(filtered_files=self.filtered_files, filtered_bytes=self.filtered_bytes)
        if self.destination_fs_version and self.fs_version and self.destination_fs_version != self.fs_version:
            details.update(fs_mismatch=True, fs_version=self.fs_version, destination_fs_version=self.destination_fs_version)
        return details

    def summary(self) -> dict[str, Any]:
        return {
            **self.scope(),
            "source_account": self.source_account,
            "destination_account": self.destination_account,
            "source_volume": self.source_volume,
            "destination_volume": self.destination_volume,
            "mode": self.mode,
            "create_volume": self.create_volume,
            "fs_version": self.fs_version,
            "workers": self.workers,
            "files": self.total_files,
            "bytes": self.total_bytes,
            "directories": len(self.directories),
            "copy_files": len(self.copy),
            "copy_bytes": self.copy_bytes,
            "check_files": sum(bool(item.allowed) for item in self.copy),
            "skipped_files": self.skipped_files,
            "skipped_bytes": self.skipped_bytes,
            "conflicting_files": len(self.conflicts),
            "foreign_files": len(self.foreign),
            "needs_force": self.needs_force(),
            "staging_bytes": self.staging_bytes,
        }


class TransferState:
    """What modal-multi-account-manager has copied into one destination volume, kept encrypted in the store.

    Keep in-flight writes separate: even a fully staged batch is not proof of a successful upload.
    After a crash the destination may still hold the previous confirmed revision.
    """

    def __init__(self, store: Store, identity: dict[str, Any]):
        self.store = store
        self.identity = identity
        digest = hashlib.sha256(canonical_json_bytes(identity)).hexdigest()
        self.path = store.root / "transfers" / f"{digest[:32]}.mctransfer"
        self.files: dict[str, dict[str, Any]] = {}
        self.attempts: dict[str, dict[str, Any]] = {}

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.store.cipher.decrypt(self.path.read_text(encoding="utf-8"), expected_kind=STATE_KIND))
        except (CryptoError, OSError, ValueError) as exc:
            raise AccountManagerError(
                tr(
                    "transfer state {path} cannot be read: {exc}; remove the file or pass --no-resume to start over",
                    path=self.path,
                    exc=exc,
                )
            ) from exc
        files = payload.get("files") if isinstance(payload, dict) else None
        if (
            not isinstance(files, dict)
            or payload.get("schema_version") not in (1, 2)
            or not isinstance(payload.get("attempts", {}), dict)
            or payload.get("transfer") != self.identity
        ):
            raise AccountManagerError(
                tr(
                    "transfer state {path} has an unexpected format; remove the file or pass --no-resume to start over",
                    path=self.path,
                )
            )
        for entries, target in ((files, self.files), (payload.get("attempts", {}), self.attempts)):
            for path, entry in entries.items():
                if not isinstance(entry, dict) or not isinstance(entry.get("size"), int):
                    continue
                if not re.fullmatch("[0-9a-f]{64}", str(entry.get("sha256"))):
                    continue  # 0.5 marked even files never read as pending.
                if payload["schema_version"] == 1:
                    if entry.pop("pending", False):
                        self.attempts[path] = entry
                        continue
                    entry["status"] = "verified" if entry.pop("verified", False) else "uploaded"
                target[path] = entry

    def save(self) -> None:
        ensure_private_dir(self.path.parent)
        payload = {
            "schema_version": 2, "transfer": self.identity, "updated_at": utc_now(),
            "files": self.files, "attempts": self.attempts,
        }
        write_text_atomic(self.path, self.store.cipher.encrypt(STATE_KIND, canonical_json_bytes(payload)), mode=0o600)

    def start(self, item: PlannedFile, sha256: str) -> None:
        self.attempts[item.path] = {"size": item.size, "mtime": item.mtime, "sha256": sha256}

    def finish(self, item: PlannedFile, sha256: str, *, verified: bool) -> None:
        self.attempts.pop(item.path, None)
        self.files[item.path] = {
            "size": item.size, "mtime": item.mtime, "sha256": sha256,
            "status": "verified" if verified else "uploaded",
        }

    def failed(self, item: PlannedFile, observed: tuple[int, str]) -> None:
        # The upload succeeded but its immediate read-back differed. Only this exact copy is repairable.
        self.attempts.pop(item.path, None)
        self.files[item.path] = {"size": observed[0], "sha256": observed[1], "status": "failed"}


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
        self.total = plan.copy_bytes

    def __call__(self, files_done: int, bytes_done: int, *, final: bool = False) -> None:
        now = time.monotonic()
        if not final and now - self.printed < 10.0:
            return
        self.printed = now
        elapsed = now - self.started
        rate = bytes_done / elapsed if elapsed > 0 else 0
        estimate = ""
        if rate and elapsed >= 1:
            estimate = tr(", {rate}/s", rate=format_size(int(rate)))
            if not final and self.total > bytes_done:
                estimate += tr(", about {seconds:.0f} s left", seconds=(self.total - bytes_done) / rate)
        self.report(
            tr(
                "{volume}: {files_done}/{files} files, {done} of {total}, {seconds:.0f} s",
                volume=self.plan.destination_volume,
                files_done=files_done,
                files=len(self.plan.copy),
                done=format_size(bytes_done),
                total=format_size(self.total),
                seconds=elapsed,
            ) + estimate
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
    def _quote_names(names: Sequence[str], limit: int = 5) -> str:
        return ", ".join(repr(name) for name in names[:limit])

    @staticmethod
    def validate_destination_volume_name(volume: str) -> str:
        volume = validate_name(volume, label=tr("destination Modal volume name"))
        if len(volume) > 64 or re.fullmatch(r"[A-Za-z0-9_.-]+", volume) is None or re.fullmatch(r"ap-[A-Za-z0-9]{22}", volume):
            raise AccountManagerError(
                tr(
                    "invalid destination Modal volume name {volume!r}: use up to 64 Latin letters, digits and "
                    "'-_.'; App ID style names are not allowed",
                    volume=volume,
                )
            )
        return volume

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
            raise AccountManagerError(tr("failed to prepare staging directory {parent}: {exc}", parent=parent, exc=exc)) from exc
        if not parent.is_dir():
            raise AccountManagerError(tr("staging parent is not a directory: {parent}", parent=parent))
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
        verify_full: bool = False,
        remote: bool = False,
        resume: bool = True,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        workers: int | None = None,
        catalog: tuple[set[str], set[str]] | None = None,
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
            raise AccountManagerError(tr("transfer copies between different accounts only"))
        if volume.startswith("-") or destination_volume.startswith("-"):
            raise AccountManagerError(tr("volume names must not start with '-'"))

        selection = PathSelection(include, exclude)
        workers = worker_count(workers, remote=remote)
        if catalog is None:
            catalog = (
                set(self.sdk.list_volume_names(source_alias, environment=source_environment)),
                set(self.sdk.list_volume_names(destination_alias, environment=destination_environment)),
            )
        if volume not in catalog[0]:
            raise AccountManagerError(
                tr("volume {volume!r} not found in account {source_alias!r}", volume=volume, source_alias=source_alias)
            )
        inventory = self.sdk.inventory(source_alias, volume, environment=source_environment)
        source = selection.source(volume, inventory)
        exists = destination_volume in catalog[1]
        destination = (
            self.sdk.inventory(destination_alias, destination_volume, environment=destination_environment)
            if exists
            else Inventory()
        )
        validate_inventory(destination_volume, destination)
        conflicts = (source.files.keys() & destination.directories) | (source.directories & destination.files.keys())
        if conflicts:
            raise AccountManagerError(tr("path is both a file and a directory across the two volumes: {path!r}", path=min(conflicts)))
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
        if resume or selection:
            state.load()
            if not resume:
                # A scoped restart must not erase a different subtree's recovery records.
                for records in (state.files, state.attempts):
                    for path in list(records):
                        if selection.matches(path):
                            del records[path]

        selected_bytes = source.bytes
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
            destination_fs_version=destination.fs_version,
            workers=workers,
            selection=selection,
            filtered_files=len(inventory.files) - len(source.files),
            filtered_bytes=inventory.bytes - selected_bytes if selection else 0,
            total_files=len(source.files),
            total_bytes=selected_bytes,
            directories=sorted(source.directories),
            missing_directories=sorted(source.directories - destination.directories),
            expected={path: item.size for path, item in source.files.items()},
            verify_full=verify_full,
        )
        for path, item in sorted(source.files.items()):
            existing = destination.files.get(path)
            entry = state.files.get(path)
            if existing is None:
                plan.copy.append(PlannedFile(path, item.size, item.mtime))
                continue
            attempt = state.attempts.get(path)
            candidates = [record for record in (attempt, entry) if record and record["size"] == existing.size]
            if not candidates:
                plan.conflicts.append(path)
                plan.copy.append(PlannedFile(path, item.size, item.mtime, overwrite=True))
                continue
            current = next((
                record for record in candidates
                if record["size"] == item.size and record.get("mtime") == item.mtime and record.get("status") != "failed"
            ), None)
            if not verify_full and not attempt and current and (not verify or current["status"] == "verified"):
                plan.skipped_files += 1
                plan.skipped_bytes += item.size
                continue
            plan.copy.append(PlannedFile(
                path, item.size, item.mtime, overwrite=True,
                known_sha256=current["sha256"] if current and not verify_full else None,
                allowed=() if force else tuple(record["sha256"] for record in candidates),
            ))
        plan.foreign = sorted(
            path for path, item in destination.files.items()
            if path not in source.files and selection.matches(path) and state.files.get(path, {}).get("size") != item.size
        )
        if not remote:
            self._plan_staging(plan)
        return plan, state

    def _plan_staging(self, plan: TransferPlan) -> None:
        # Leave room for the next portion on long transfers. An oversized file still runs alone.
        limit = self.local_batch_bytes
        if plan.workers > 1 and plan.copy_bytes > limit:
            limit = min(limit, 512 << 20)
        previous = 0
        for group in batches(plan.copy, limit, self.local_batch_files):
            size = sum(item.size for item in group)
            overlap = (
                bool(plan.local_batches) and plan.workers > 1 and previous + size <= self.local_batch_bytes
                and not any(item.known_sha256 for item in group)
            )
            plan.staging_bytes = max(plan.staging_bytes, previous + size if overlap else size)
            plan.local_batches.append(LocalBatch(group, overlap))
            previous = size

    def _require_unblocked(self, plan: TransferPlan, force: bool) -> None:
        if plan.needs_force() and not force:
            names = plan.conflicts or plan.foreign
            raise AccountManagerError(
                tr(
                    "destination volume {destination_volume!r} already has data that modal-multi-account-manager did not copy "
                    "({count} files, for example {names}); use --force to merge/overwrite or choose --dest-volume",
                    destination_volume=plan.destination_volume,
                    count=len(plan.conflicts) + len(plan.foreign),
                    names=self._quote_names(names, limit=3),
                )
            )

    @contextmanager
    def _transfer_lock(self, dry_run: bool) -> Iterator[None]:
        if dry_run:
            yield
            return
        self.store.ensure_layout()
        # Coordinate transfers with older releases sharing this store.
        with exclusive_lock(self.store.root / "modal-cockpit-transfer.lock"):
            yield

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
        verify_full: bool = False,
        remote: bool = False,
        resume: bool = True,
        dry_run: bool = False,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        workers: int | None = None,
    ) -> dict[str, Any]:
        with self._transfer_lock(dry_run), self.sdk.session():
            plan, state = self.plan_volume(
                source_alias,
                destination_alias,
                volume,
                destination_volume=destination_volume,
                force=force,
                source_environment=source_environment,
                destination_environment=destination_environment,
                verify=verify,
                verify_full=verify_full,
                remote=remote,
                resume=resume,
                include=include,
                exclude=exclude,
                workers=workers,
            )
            if dry_run:
                return {**plan.summary(), "dry_run": True}
            self._require_unblocked(plan, force)
            return self._execute(plan, state, force=force, staging_parent=staging_parent, verify=verify or verify_full)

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
        verify_full: bool = False,
        remote: bool = False,
        resume: bool = True,
        dry_run: bool = False,
        include: Sequence[str] = (),
        exclude: Sequence[str] = (),
        workers: int | None = None,
    ) -> list[dict[str, Any]]:
        """Copy several volumes, or every volume of the source account when ``volumes`` is None."""

        if source_alias == destination_alias:
            raise AccountManagerError(tr("transfer copies between different accounts only"))
        with self._transfer_lock(dry_run), self.sdk.session():
            source_names = set(self.sdk.list_volume_names(source_alias, environment=source_environment))
            names = sorted(source_names) if volumes is None else list(
                dict.fromkeys(validate_name(volume, label=tr("Modal volume name")) for volume in volumes)
            )
            if not names:
                return []
            for volume in names:
                self.validate_destination_volume_name(volume)
                if volume.startswith("-"):
                    raise AccountManagerError(
                        tr(
                            "volume name {volume!r} starts with '-'; such a volume cannot be passed to Modal CLI safely",
                            volume=volume,
                        )
                    )
            # Every volume is planned before the first byte is copied, so a problem with a later
            # volume is reported while nothing has been written yet.
            catalog = source_names, set(self.sdk.list_volume_names(destination_alias, environment=destination_environment))
            planned = [
                self.plan_volume(
                    source_alias,
                    destination_alias,
                    volume,
                    force=force,
                    source_environment=source_environment,
                    destination_environment=destination_environment,
                    verify=verify,
                    verify_full=verify_full,
                    remote=remote,
                    resume=resume,
                    include=include,
                    exclude=exclude,
                    workers=workers,
                    catalog=catalog,
                )
                for volume in names
            ]
            if dry_run:
                return [{**plan.summary(), "dry_run": True} for plan, _state in planned]
            for plan, _state in planned:
                self._require_unblocked(plan, force)
            if planned and not remote:
                peak = max(plan.staging_bytes for plan, _ in planned)
                self._check_space(self._staging_parent(staging_parent), peak)
            results: list[dict[str, Any]] = []
            for plan, state in planned:
                try:
                    results.append(self._execute(plan, state, force=force, staging_parent=staging_parent, verify=verify or verify_full))
                except AccountManagerError as exc:
                    completed = ", ".join(item["source_volume"] for item in results) or "(none)"
                    raise AccountManagerError(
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

    @staticmethod
    def _check_space(parent: Path, size: int) -> None:
        if not size:
            return
        free = shutil.disk_usage(parent).free
        needed = size + size // 20 + (64 << 20)
        if free < needed:
            raise AccountManagerError(
                tr(
                    "not enough free space for staging in {parent}: {needed} needed, {free} free; choose "
                    "another disk with --staging-dir or use --remote",
                    parent=parent, needed=format_size(needed), free=format_size(free),
                )
            )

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
        parent = self._staging_parent(None if remote else staging_parent)
        if not remote:
            self._check_space(parent, plan.staging_bytes)
        source_token = None
        if remote:
            source_token = self.sdk.cli.accounts.account_token(plan.source_account)
            if source_token is None:
                raise AccountManagerError(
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
            if plan.copy or (remote and plan.missing_directories):
                if remote:
                    assert source_token is not None
                    self._copy_remote(plan, state, source_token, verify=verify)
                else:
                    self._copy_local(plan, state, parent, verify=verify)

            # The destination is listed once more: every source file must be there with its size.
            final = self.sdk.inventory(
                plan.destination_account, plan.destination_volume, environment=plan.destination_environment
            )
            expected = plan.expected
            wrong = sorted(path for path, size in expected.items() if path not in final.files or final.files[path].size != size)
            if remote:
                wrong.extend(sorted(set(plan.directories) - final.directories))
            if wrong:
                raise AccountManagerError(
                    tr(
                        "destination volume {volume!r} is incomplete after the copy: {names}",
                        volume=plan.destination_volume,
                        names=self._quote_names(wrong),
                    )
                )
            if verify and not force:
                known = set(expected) | set(state.files)
                unexpected = sorted(path for path in final.files if path not in known and plan.selection.matches(path))
                if unexpected:
                    raise AccountManagerError(
                        tr(
                            "verification failed: the destination has files that are not in the source: {names}",
                            names=self._quote_names(unexpected),
                        )
                    )
            return {
                **plan.scope(),
                "source_account": plan.source_account,
                "destination_account": plan.destination_account,
                "source_volume": plan.source_volume,
                "destination_volume": plan.destination_volume,
                "created_volume": plan.create_volume,
                "mode": plan.mode,
                "files": plan.total_files,
                "directories": len(plan.directories),
                "bytes": plan.total_bytes,
                "copied_files": plan.total_files - plan.skipped_files,
                "copied_bytes": plan.total_bytes - plan.skipped_bytes,
                "skipped_files": plan.skipped_files,
                "skipped_bytes": plan.skipped_bytes,
                "verified": verify,
                "dry_run": False,
            }
        finally:
            journal.unlink(missing_ok=True)

    def _verification_failed(self, names: Sequence[str]) -> AccountManagerError:
        return AccountManagerError(
            tr(
                "verification failed for {count} files ({names}); the destination was not rolled back",
                count=len(names),
                names=self._quote_names(names),
            )
        )

    @staticmethod
    def _kept(plan: TransferPlan, state: TransferState, item: PlannedFile, digest: str) -> None:
        state.finish(item, digest, verified=True)
        plan.skipped_files += 1
        plan.skipped_bytes += item.size

    def _publish_local(
        self, plan: TransferPlan, state: TransferState, files: list[tuple[PlannedFile, Path, str]], *, verify: bool,
    ) -> None:
        destination = (plan.destination_account, plan.destination_volume)
        environment = plan.destination_environment
        # Recheck previously owned files just before replacing them, including same-size edits.
        checks = [item.path for item, _, _ in files if item.allowed or (item.overwrite and plan.verify_full)]
        observed = {}
        if checks:
            hashes = self.sdk.hash(*destination, checks, environment=environment, workers=plan.workers)
            observed = dict(zip(checks, hashes, strict=True))
        writes = []
        for item, local, digest in files:
            previous = observed.get(item.path)
            if item.allowed and (previous is None or previous[1] not in item.allowed):
                raise AccountManagerError(tr("destination file {path!r} changed; use --force to overwrite", path=item.path))
            if previous == (item.size, digest):
                self._kept(plan, state, item, digest)
            else:
                writes.append((item, local, digest))

        # Modal applies force to the entire upload, never mix new paths and replacements.
        for overwrite in (True, False):
            group = [(item, local, digest) for item, local, digest in writes if item.overwrite == overwrite]
            if not group:
                continue
            for item, _, digest in group:
                state.start(item, digest)
            state.save()
            self.sdk.upload(
                *destination, [(item.path, local) for item, local, _ in group],
                environment=environment, force=overwrite,
            )
            different = []
            if verify:
                hashes = self.sdk.hash(
                    *destination, [item.path for item, _, _ in group], environment=environment, workers=plan.workers,
                )
            for index, (item, _, digest) in enumerate(group):
                if verify and hashes[index] != (item.size, digest):
                    state.failed(item, hashes[index])
                    different.append(item.path)
                else:
                    state.finish(item, digest, verified=verify)
            state.save()
            if different:
                raise self._verification_failed(different)
        if observed and not writes:
            state.save()

    def _recheck_local(
        self, plan: TransferPlan, state: TransferState, group: list[PlannedFile],
    ) -> list[PlannedFile]:
        """Keep earlier uploads only if the destination still has the recorded content."""

        recheck = [item for item in group if item.known_sha256]
        if not recheck:
            return group
        read_back = self.sdk.hash(
            plan.destination_account, plan.destination_volume, [item.path for item in recheck],
            environment=plan.destination_environment, workers=plan.workers,
        )
        kept = set()
        for item, (size, digest) in zip(recheck, read_back, strict=True):
            if (size, digest) == (item.size, item.known_sha256):
                self._kept(plan, state, item, digest)
                kept.add(item.path)
            elif item.allowed and digest not in item.allowed:
                raise AccountManagerError(tr("destination file {path!r} changed; use --force to overwrite", path=item.path))
        if kept:
            state.save()
        return [item for item in group if item.path not in kept]

    def _stage_local(
        self, plan: TransferPlan, group: list[PlannedFile], staging: Path, number: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[tuple[PlannedFile, Path, str]]:
        if not group:
            return []
        staged = [(item.path, staging / f"{number}-{index:06d}") for index, item in enumerate(group)]
        downloaded = self.sdk.download(
            plan.source_account, plan.source_volume, staged,
            environment=plan.source_environment, workers=plan.workers, on_progress=on_progress,
        )
        changed = [item.path for item, (size, _) in zip(group, downloaded, strict=True) if size != item.size]
        if changed:
            raise AccountManagerError(
                tr(
                    "download of volume {volume!r} is incomplete: sizes differ for {names}",
                    volume=plan.source_volume, names=self._quote_names(changed),
                )
            )
        return [
            (item, local, digest)
            for item, (_, local), (_, digest) in zip(group, staged, downloaded, strict=True)
        ]

    def _copy_local(self, plan: TransferPlan, state: TransferState, parent: Path, *, verify: bool) -> None:
        """Only source reads can run ahead; publication and journal changes stay ordered."""

        progress = ProgressLine(plan, self.report)
        files_done = bytes_done = 0
        prefetched = None
        with tempfile.TemporaryDirectory(prefix="volume-transfer-", dir=parent) as directory:
            staging = Path(directory)
            for number, batch in enumerate(plan.local_batches):
                files = prefetched
                if files is None:
                    files = self._stage_local(
                        plan, self._recheck_local(plan, state, batch.files), staging, number,
                        lambda count, done=files_done, base=bytes_done: progress(done, base + count),
                    )
                following = plan.local_batches[number + 1] if number + 1 < len(plan.local_batches) else None
                if files and following and following.prefetch:
                    read = partial(self._stage_local, plan, following.files, staging, number + 1)
                    pending = self.sdk.background_read(plan.source_account, read)
                else:
                    pending = nullcontext()
                with pending as incoming:
                    if files:
                        self._publish_local(plan, state, files, verify=verify)
                    for _item, local, _digest in files:
                        local.unlink(missing_ok=True)
                    files_done += len(batch.files)
                    bytes_done += sum(item.size for item in batch.files)
                    progress(files_done, bytes_done)
                    prefetched = incoming.result() if incoming is not None else None
        progress(files_done, bytes_done, final=True)

    def _copy_remote(self, plan: TransferPlan, state: TransferState, source_token: tuple[str, str], *, verify: bool) -> None:
        """Run a function in the destination account that reads the source volume with the source token."""

        groups = list(batches(plan.copy, self.remote_batch_bytes, self.remote_batch_files)) or [[]]
        request = {
            "op": "copy",
            "app_name": REMOTE_APP_NAME,
            "source_volume": plan.source_volume,
            "source_environment": plan.source_environment,
            "source_token": {"id": source_token[0], "secret": source_token[1]},
            "destination_volume": plan.destination_volume,
            "destination_environment": plan.destination_environment,
            "verify": verify,
            "verify_full": plan.verify_full,
            "concurrency": plan.workers,
            "directories": plan.missing_directories,
            "batches": [
                [
                    {"path": item.path, "size": item.size, "sha256": item.known_sha256,
                     "overwrite": item.overwrite, "allowed": item.allowed}
                    for item in group
                ] for group in groups
            ],
        }
        progress = ProgressLine(plan, self.report)
        totals = {"files": 0, "base": 0}
        received: list[dict[str, Any]] = []
        completed: set[int] = set()
        problems: dict[str, list[str]] = {"size": [], "hash": []}

        def on_event(event: dict[str, Any]) -> None:
            kind = event.get("type")
            if kind == "progress":
                progress(totals["files"], totals["base"] + int(event["bytes"]))
            elif kind == "prepared":
                group = groups[int(event["batch"])]
                for position, digest in event["files"]:
                    state.start(group[position], digest)
                state.save()
            elif kind == "results":
                if event["batch"] != len(completed) or event["start"] != len(received):
                    raise AccountManagerError(tr("the Modal SDK helper returned malformed output during {operation}", operation="copy"))
                received.extend(event["items"])
            elif kind == "batch":
                index = int(event["index"])
                if index != len(completed) or index >= len(groups) or len(received) != len(groups[index]):
                    raise AccountManagerError(tr("the Modal SDK helper returned malformed output during {operation}", operation="copy"))
                completed.add(index)
                group = groups[index]
                for item, result in zip(group, received, strict=True):
                    if int(result["size"]) != item.size:
                        problems["size"].append(item.path)
                    elif verify and result.get("verified") is not True:
                        problems["hash"].append(item.path)
                        if result.get("observed"):
                            state.failed(item, tuple(result["observed"]))
                    elif not result["copied"]:
                        self._kept(plan, state, item, result["sha256"])
                    else:
                        state.finish(item, str(result["sha256"]), verified=verify)
                received.clear()
                if group:
                    state.save()
                totals["files"] += len(group)
                totals["base"] += sum(item.size for item in group)
                progress(totals["files"], totals["base"])

        outcome = self.sdk.call(
            plan.destination_account,
            request,
            script="remote_copy.py",
            on_event=on_event,
            extra_secrets=source_token,
        )
        if len(completed) != len(groups) or outcome.get("files") != len(plan.copy):
            raise AccountManagerError(tr("the Modal SDK helper returned malformed output during {operation}", operation="copy"))
        progress(totals["files"], totals["base"], final=True)
        if problems["size"]:
            raise AccountManagerError(
                tr(
                    "download of volume {volume!r} is incomplete: sizes differ for {names}",
                    volume=plan.source_volume,
                    names=self._quote_names(problems["size"]),
                )
            )
        if problems["hash"]:
            raise self._verification_failed(problems["hash"])
