"""Path checks and selection shared by transfer and read-only comparisons."""

from __future__ import annotations

from collections.abc import Sequence
from fnmatch import fnmatchcase
from itertools import chain

from .errors import AccountManagerError
from .i18n import tr
from .modal_sdk import Inventory


def validate_path(path: str) -> str:
    if not path or path.startswith("/") or "\x00" in path:
        raise AccountManagerError(tr("unsafe path in Modal volume: {path!r}", path=path))
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise AccountManagerError(tr("unsafe or non-canonical path in Modal volume: {path!r}", path=path))
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AccountManagerError(tr("unsafe path in Modal volume: {path!r}", path=path)) from exc
    return path


def validate_inventory(volume: str, inventory: Inventory) -> None:
    for path, kind in inventory.other.items():
        validate_path(path)
        raise AccountManagerError(
            tr(
                "volume {volume!r} has an unsupported entry {path!r} of type {entry_type!r}; only regular "
                "files and directories are transferred",
                volume=volume, path=path, entry_type=kind,
            )
        )
    for path in chain(inventory.files, inventory.directories):
        validate_path(path)


class PathSelection:
    """Globs match whole, case-sensitive volume paths. A directory match includes its subtree."""

    def __init__(self, include: Sequence[str] = (), exclude: Sequence[str] = ()):
        self.include = tuple(validate_path(p.removesuffix("/")) for p in include)
        self.exclude = tuple(validate_path(p.removesuffix("/")) for p in exclude)

    def __bool__(self) -> bool:
        return bool(self.include or self.exclude)

    def matches(self, path: str) -> bool:
        if not self:
            return True
        selected = not self.include
        while path:
            if any(fnmatchcase(path, pattern) for pattern in self.exclude):
                return False
            selected = selected or any(fnmatchcase(path, pattern) for pattern in self.include)
            path = path.rpartition("/")[0]
        return selected

    def source(self, volume: str, inventory: Inventory) -> Inventory:
        # A filter must never hide an unsafe path or a link from preflight.
        validate_inventory(volume, inventory)
        if not self:
            return inventory
        files = {path: item for path, item in inventory.files.items() if self.matches(path)}
        directories = {path for path in inventory.directories if self.matches(path)}
        if not files and not directories:
            raise AccountManagerError(tr("no paths match the filters in volume {volume!r}", volume=volume))
        for path in chain(files, tuple(directories)):
            parent = path.rpartition("/")[0]
            while parent:
                directories.add(parent)
                parent = parent.rpartition("/")[0]
        return Inventory(files=files, directories=directories, fs_version=inventory.fs_version)
