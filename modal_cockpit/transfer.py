from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .atomic import ensure_private_dir, exclusive_lock, write_text_atomic
from .crypto import utc_now
from .errors import CockpitError
from .i18n import tr
from .modal_cli import ModalCli
from .store import Store, validate_name


class VolumeTransfer:
    """Copies Modal volumes between managed accounts through private local staging."""

    def __init__(self, modal: ModalCli, store: Store):
        self.modal = modal
        self.store = store

    @staticmethod
    def _validate_remote_volume_path(path: str) -> None:
        if not path or path.startswith("/") or "\x00" in path:
            raise CockpitError(tr("unsafe path in Modal volume: {path!r}", path=path))
        if any(part in ("", ".", "..") for part in path.split("/")):
            raise CockpitError(tr("unsafe or non-canonical path in Modal volume: {path!r}", path=path))

    @staticmethod
    def _filesystem_collision_flags(root: Path) -> tuple[bool, bool]:
        case_probe = root / f".mc-case-{secrets.token_hex(4)}"
        unicode_probe = root / f".mc-unicode-e\u0301-{secrets.token_hex(4)}"
        try:
            case_probe.touch()
            unicode_probe.touch()
            case_insensitive = (root / case_probe.name.upper()).exists()
            unicode_normalizing = (root / unicodedata.normalize("NFC", unicode_probe.name)).exists()
            return case_insensitive, unicode_normalizing
        finally:
            case_probe.unlink(missing_ok=True)
            unicode_probe.unlink(missing_ok=True)

    def inventory_volume(
        self,
        alias: str,
        volume: str,
        *,
        environment: str | None = None,
        collision_root: Path,
    ) -> dict[str, tuple[str, int]]:
        entries: dict[str, tuple[str, int]] = {}
        collision_seen: dict[str, str] = {}
        case_insensitive, unicode_normalizing = self._filesystem_collision_flags(collision_root)

        def collision_key(path: str) -> str:
            key = unicodedata.normalize("NFC", path) if unicode_normalizing else path
            return key.casefold() if case_insensitive else key

        queue = ["/"]
        visited_dirs: set[str] = set()
        while queue:
            rows = self.modal.list_volume_entries(alias, volume, path=queue.pop(0), environment=environment)
            for row in rows:
                path = self.modal.decode_ls_path(row["filename"])
                self._validate_remote_volume_path(path)
                entry_type = row["type"]
                if entry_type not in ("file", "dir"):
                    raise CockpitError(
                        tr(
                            "volume {volume!r} has an unsupported entry {path!r} of type {entry_type!r}; "
                            "only regular files and directories are transferred",
                            volume=volume,
                            path=path,
                            entry_type=entry_type,
                        )
                    )
                key = collision_key(path)
                if key in collision_seen:
                    raise CockpitError(
                        tr(
                            "volume {volume!r} has names {first!r} and {path!r} that collide on the local "
                            "filesystem",
                            volume=volume,
                            first=collision_seen[key],
                            path=path,
                        )
                    )
                collision_seen[key] = path
                size = row.get("size")
                entries[path] = (entry_type, size if isinstance(size, int) and size >= 0 else 0)
                if entry_type == "dir" and path not in visited_dirs:
                    visited_dirs.add(path)
                    queue.append(path)
        return entries

    @staticmethod
    def _quote_names(names: Sequence[str], limit: int = 5) -> str:
        return ", ".join(repr(name) for name in names[:limit])

    @staticmethod
    def _staging_file_sizes(staging: Path) -> dict[str, int]:
        result: dict[str, int] = {}
        for root, _dirs, files in os.walk(staging):
            for name in files:
                path = Path(root) / name
                if path.is_file() and not path.is_symlink():
                    result[path.relative_to(staging).as_posix()] = path.stat().st_size
        return result

    @staticmethod
    def _validate_downloaded_inventory(
        inventory: dict[str, tuple[str, int]],
        staging: Path,
        *,
        volume: str,
    ) -> None:
        remote_files = {path: size for path, (entry_type, size) in inventory.items() if entry_type == "file"}
        local_files = VolumeTransfer._staging_file_sizes(staging)
        missing = sorted(set(remote_files) - set(local_files))
        unexpected = sorted(set(local_files) - set(remote_files))
        if missing or unexpected:
            details = []
            if missing:
                details.append(tr("not downloaded: {names}", names=VolumeTransfer._quote_names(missing)))
            if unexpected:
                details.append(
                    tr(
                        "unexpected local files: {names}",
                        names=VolumeTransfer._quote_names(unexpected),
                    )
                )
            raise CockpitError(
                tr(
                    "download of volume {volume!r} is incomplete or inconsistent: {details}",
                    volume=volume,
                    details="; ".join(details),
                )
            )
        mismatched = sorted(path for path, size in remote_files.items() if local_files[path] != size)
        if mismatched:
            raise CockpitError(
                tr(
                    "download of volume {volume!r} is incomplete: sizes differ for {names}",
                    volume=volume,
                    names=VolumeTransfer._quote_names(mismatched),
                )
            )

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

    @staticmethod
    def validate_destination_volume_name(volume: str) -> str:
        volume = validate_name(volume, label=tr("destination Modal volume name"))
        if len(volume) > 64 or re.fullmatch(r"[A-Za-z0-9_.-]+", volume) is None or re.fullmatch(r"ap-[A-Za-z0-9]{22}", volume):
            raise CockpitError(
                tr(
                    "invalid destination Modal volume name {volume!r}: use up to 64 Latin letters, digits "
                    "and '-_.'; App ID style names are not allowed",
                    volume=volume,
                )
            )
        return volume

    def preflight_volume_transfer(
        self,
        source_alias: str,
        destination_alias: str,
        volume: str,
        *,
        destination_volume: str,
        force: bool,
        source_environment: str | None,
        destination_environment: str | None,
    ) -> list[str]:
        source_names = self.modal.list_volume_names(source_alias, environment=source_environment)
        if volume not in source_names:
            raise CockpitError(
                tr(
                    "volume {volume!r} not found in account {source_alias!r}",
                    volume=volume,
                    source_alias=source_alias,
                )
            )
        destination_names = self.modal.list_volume_names(destination_alias, environment=destination_environment)
        if destination_volume in destination_names and not force:
            entries = self.modal.list_volume_entries(
                destination_alias,
                destination_volume,
                environment=destination_environment,
            )
            if entries:
                raise CockpitError(
                    tr(
                        "destination volume {destination_volume!r} already has data; use --force to "
                        "merge/overwrite or choose --dest-volume",
                        destination_volume=destination_volume,
                    )
                )
        return destination_names

    @staticmethod
    def _inspect_staging_tree(staging: Path) -> tuple[list[Path], int, int]:
        files: list[Path] = []
        directories = 0
        special_entries = 0
        for root, dirnames, filenames in os.walk(staging, followlinks=False):
            root_path = Path(root)
            for dirname in list(dirnames):
                mode = (root_path / dirname).lstat().st_mode
                if stat.S_ISDIR(mode):
                    directories += 1
                else:
                    special_entries += 1
                    dirnames.remove(dirname)
            for filename in filenames:
                mode = (root_path / filename).lstat().st_mode
                if stat.S_ISREG(mode):
                    files.append(root_path / filename)
                else:
                    special_entries += 1
        if special_entries:
            raise CockpitError(
                tr(
                    "staging has {special_entries} symlinks or special entries; transfer stopped before "
                    "upload",
                    special_entries=special_entries,
                )
            )
        byte_count = sum(path.stat().st_size for path in files)
        return files, byte_count, directories

    @staticmethod
    def _sha256_file(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _file_manifest(self, root: Path, files: Sequence[Path]) -> dict[str, tuple[int, str]]:
        return {
            path.relative_to(root).as_posix(): (path.stat().st_size, self._sha256_file(path))
            for path in files
        }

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
    ) -> dict[str, Any]:
        self.store.ensure_layout()
        transfer_lock = self.store.root / "modal-cockpit-transfer.lock"
        with exclusive_lock(transfer_lock):
            return self._transfer_volume_unlocked(
                source_alias,
                destination_alias,
                volume,
                destination_volume=destination_volume,
                force=force,
                staging_parent=staging_parent,
                source_environment=source_environment,
                destination_environment=destination_environment,
                verify=verify,
            )

    def _transfer_volume_unlocked(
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
    ) -> dict[str, Any]:
        """Copy a whole Modal volume through local temporary staging.

        This is a copy-first operation: the source volume is never deleted or mutated.
        Only regular files are guaranteed to transfer. Empty directories, symlinks,
        special file types and timestamps are not preserved by the Modal CLI path.
        """

        source_alias = validate_name(source_alias, label=tr("source account"))
        destination_alias = validate_name(destination_alias, label=tr("destination account"))
        volume = validate_name(volume, label=tr("source volume"))
        destination_volume = volume if destination_volume is None else validate_name(destination_volume, label=tr(
            "destination volume",
        ))
        self.validate_destination_volume_name(destination_volume)
        if source_alias == destination_alias:
            raise CockpitError(tr("transfer copies between different accounts only"))
        if volume.startswith("-") or destination_volume.startswith("-"):
            raise CockpitError(tr("volume names must not start with '-'"))

        destination_names = self.preflight_volume_transfer(
            source_alias,
            destination_alias,
            volume,
            destination_volume=destination_volume,
            force=force,
            source_environment=source_environment,
            destination_environment=destination_environment,
        )
        created_volume = False

        if staging_parent is None:
            parent = self.store.root / "tmp"
            ensure_private_dir(parent)
        else:
            parent = staging_parent.expanduser()
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise CockpitError(
                    tr(
                        "failed to prepare staging directory {parent}: {exc}",
                        parent=parent,
                        exc=exc,
                    )
                ) from exc
            if not parent.is_dir():
                raise CockpitError(tr("staging parent is not a directory: {parent}", parent=parent))

        transfer_journal = self._write_transfer_journal(parent, volume=volume, phase="transfer")
        try:
            with tempfile.TemporaryDirectory(prefix="volume-transfer-", dir=parent) as temp_dir:
                staging = Path(temp_dir)
                inventory = self.inventory_volume(
                    source_alias,
                    volume,
                    environment=source_environment,
                    collision_root=staging,
                )
                self.modal.run(
                    source_alias,
                    [
                        "volume",
                        "get",
                        *self.modal.environment_args(source_environment),
                        volume,
                        "/",
                        str(staging),
                    ],
                )
                self._validate_downloaded_inventory(inventory, staging, volume=volume)
                files, byte_count, directories = self._inspect_staging_tree(staging)
                source_manifest = self._file_manifest(staging, files)
                if destination_volume not in destination_names:
                    self.modal.create_volume(destination_alias, destination_volume, environment=destination_environment)
                    created_volume = True
                if files:
                    self.modal.run(
                        destination_alias,
                        [
                            "volume",
                            "put",
                            *(["--force"] if force else []),
                            *self.modal.environment_args(destination_environment),
                            destination_volume,
                            str(staging),
                            "/.",
                        ],
                    )

            verified = False
            if verify and files:
                with tempfile.TemporaryDirectory(prefix="volume-verify-", dir=parent) as verify_dir:
                    verify_staging = Path(verify_dir)
                    self.inventory_volume(
                        destination_alias,
                        destination_volume,
                        environment=destination_environment,
                        collision_root=verify_staging,
                    )
                    self.modal.run(
                        destination_alias,
                        [
                            "volume",
                            "get",
                            *self.modal.environment_args(destination_environment),
                            destination_volume,
                            "/",
                            str(verify_staging),
                        ],
                    )
                    verify_files, _, _ = self._inspect_staging_tree(verify_staging)
                    verify_manifest = self._file_manifest(verify_staging, verify_files)
                mismatches = [
                    relative
                    for relative, expected in source_manifest.items()
                    if verify_manifest.get(relative) != expected
                ]
                if not force:
                    mismatches.extend(sorted(set(verify_manifest) - set(source_manifest)))
                if mismatches:
                    raise CockpitError(
                        tr(
                            "verification failed for {count} files ({names}); the destination was not "
                            "rolled back",
                            count=len(mismatches),
                            names=self._quote_names(mismatches),
                        )
                    )
                verified = True
            elif verify:
                destination_inventory = self.inventory_volume(
                    destination_alias,
                    destination_volume,
                    environment=destination_environment,
                    collision_root=parent,
                )
                unexpected = sorted(path for path, (kind, _size) in destination_inventory.items() if kind == "file")
                if unexpected and not force:
                    raise CockpitError(
                        tr(
                            "verification failed: the source is empty but the destination has files: "
                            "{names}",
                            names=self._quote_names(unexpected),
                        )
                    )
                verified = True

            return {
                "source_account": source_alias,
                "destination_account": destination_alias,
                "source_volume": volume,
                "destination_volume": destination_volume,
                "created_volume": created_volume,
                "files": len(files),
                "directories": directories,
                "bytes": byte_count,
                "verified": verified,
            }
        finally:
            transfer_journal.unlink(missing_ok=True)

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
    ) -> list[dict[str, Any]]:
        self.store.ensure_layout()
        transfer_lock = self.store.root / "modal-cockpit-transfer.lock"
        with exclusive_lock(transfer_lock):
            return self._transfer_volumes_locked(
                source_alias,
                destination_alias,
                volumes=volumes,
                force=force,
                staging_parent=staging_parent,
                source_environment=source_environment,
                destination_environment=destination_environment,
                verify=verify,
            )

    def _transfer_volumes_locked(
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
    ) -> list[dict[str, Any]]:
        if volumes is None:
            names = self.modal.list_volume_names(source_alias, environment=source_environment)
        else:
            names = []
            for volume in volumes:
                volume = validate_name(volume, label=tr("Modal volume name"))
                if volume not in names:
                    names.append(volume)
        for volume in names:
            self.validate_destination_volume_name(volume)
            if volume.startswith("-"):
                raise CockpitError(
                    tr(
                        "volume name {volume!r} starts with '-'; such a volume cannot be passed to Modal CLI "
                        "safely",
                        volume=volume,
                    )
                )
        for volume in names:
            self.preflight_volume_transfer(
                source_alias,
                destination_alias,
                volume,
                destination_volume=volume,
                force=force,
                source_environment=source_environment,
                destination_environment=destination_environment,
            )
        results = []
        for volume in names:
            try:
                results.append(
                    self._transfer_volume_unlocked(
                        source_alias,
                        destination_alias,
                        volume,
                        force=force,
                        staging_parent=staging_parent,
                        source_environment=source_environment,
                        destination_environment=destination_environment,
                        verify=verify,
                    )
                )
            except CockpitError as exc:
                completed = ", ".join(item["source_volume"] for item in results) or "(none)"
                raise CockpitError(
                    tr(
                        "transfer of volume {volume!r} failed after {done}/{total} successful volumes "
                        "[{completed}]: {exc}",
                        volume=volume,
                        done=len(results),
                        total=len(names),
                        completed=completed,
                        exc=exc,
                    )
                ) from exc
        return results
