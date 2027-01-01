from __future__ import annotations

from collections.abc import Callable, Sequence
from functools import partial
from typing import TYPE_CHECKING, Any

from .errors import AccountManagerError
from .i18n import tr
from .modal_cli import ModalCli
from .modal_sdk import Inventory, ModalSdk, worker_count
from .store import validate_name
from .transfer import format_size
from .volume_paths import PathSelection, validate_inventory

if TYPE_CHECKING:
    from .core import ModalMultiAccountManager


def _names(rows: list[dict[str, Any]], key: str, keep: Callable[[dict[str, Any]], bool] = lambda row: True) -> list[str]:
    return sorted({str(row[key]) for row in rows if keep(row) and row.get(key)})


def _sides(source: list[str], destination: list[str]) -> dict[str, list[str]]:
    return {
        "missing": sorted(set(source) - set(destination)),
        "same": sorted(set(source) & set(destination)),
        "extra": sorted(set(destination) - set(source)),
    }


def _checksums(
    sdk: ModalSdk,
    source: Inventory,
    destination: Inventory,
    left: tuple[str, str, str | None],
    right: tuple[str, str, str | None],
    workers: int,
    report: Callable[[str], None],
) -> dict[str, Any]:
    """Stream equal-size pairs through the two account workers, without staging or journaling."""

    paths = sorted(
        path for path, item in source.files.items()
        if path in destination.files and item.size == destination.files[path].size
    )
    size = sum(source.files[path].size for path in paths)
    if paths:
        report(tr(
            "{volume}: comparing SHA-256 for {files} files ({size} per account)",
            volume=left[1], files=len(paths), size=format_size(size),
        ))
    mismatches = 0
    examples = []
    for start in range(0, len(paths), 1000):
        group = paths[start:start + 1000]
        read_source = partial(sdk.hash, left[0], left[1], group, environment=left[2], workers=workers)
        read_destination = partial(sdk.hash, right[0], right[1], group, environment=right[2], workers=workers)
        if workers == 1:
            original, copy = read_source(), read_destination()
        else:
            with sdk.background_read(left[0], read_source) as pending:
                copy = read_destination()
                original = pending.result()
        for path, a, b in zip(group, original, copy, strict=True):
            if a[0] != source.files[path].size or b[0] != destination.files[path].size:
                raise AccountManagerError(tr("file size changed during comparison of volume {volume!r}; retry with writers stopped", volume=left[1]))
            if a != b:
                mismatches += 1
                if len(examples) < 5:
                    examples.append(sdk.cli.redact_for_alias(path, left[0], sdk.cli.accounts.account_secrets(right[0])))
    return {"files": len(paths), "bytes_per_side": size, "mismatches": mismatches, "examples": examples}


def compare_accounts(
    manager: ModalMultiAccountManager,
    source_alias: str,
    destination_alias: str,
    *,
    source_environment: str | None = None,
    destination_environment: str | None = None,
    volumes: Sequence[str] | None = None,
    destination_volume: str | None = None,
    volumes_only: bool = False,
    checksum: bool = False,
    include: Sequence[str] = (),
    exclude: Sequence[str] = (),
    workers: int | None = None,
) -> dict[str, Any]:
    """What the source account has that the destination lacks: volumes, secrets, deployed apps, environments.

    Reads both accounts and changes nothing. Volumes present on both sides are compared file by file
    (path and size; optionally SHA-256). A named or filtered selection is a volume-only check.
    """

    source_alias = validate_name(source_alias, label=tr("source account"))
    destination_alias = validate_name(destination_alias, label=tr("destination account"))
    if source_alias == destination_alias:
        raise AccountManagerError(tr("compare needs two different accounts"))
    workers = worker_count(workers)
    selection = PathSelection(include, exclude)
    requested = {validate_name(name, label=tr("source volume")) for name in volumes or ()}
    volumes_only = volumes_only or bool(requested) or bool(selection)
    if destination_volume is not None:
        if len(requested) != 1:
            raise AccountManagerError(tr("--dest-volume requires exactly one source volume"))
        destination_volume = validate_name(destination_volume, label=tr("destination volume"))
    sides = ((source_alias, source_environment), (destination_alias, destination_environment))

    def listing(command: list[str], key: str, keep: Callable[[dict[str, Any]], bool] = lambda row: True) -> dict[str, list[str]]:
        found = []
        for alias, environment in sides:
            scoped = command if command[0] == "environment" else [*command, *ModalCli.environment_args(environment)]
            found.append(_names(manager.modal.json_rows(alias, scoped), key, keep))
        return _sides(*found)

    available, targets = (set(manager.sdk.list_volume_names(alias, environment=env)) for alias, env in sides)
    if requested - available:
        raise AccountManagerError(tr("volume {volume!r} not found in account {source_alias!r}",
                              volume=min(requested - available), source_alias=source_alias))
    result: dict[str, Any] = {
        "same": [], "missing": [], "different": [], "extra": [] if requested else sorted(targets - available),
        "source": {}, "fs_versions": {}, "fs_mismatch": [], "checksums": {},
    }
    for name in sorted(requested or available):
        target = destination_volume or name
        source = selection.source(name, manager.sdk.inventory(source_alias, name, environment=source_environment))
        result["source"][name] = {"files": len(source.files), "bytes": source.bytes}
        result["fs_versions"][name] = {"source": source.fs_version, "destination": None}
        if target not in targets:
            result["missing"].append(name)
            continue
        destination = manager.sdk.inventory(destination_alias, target, environment=destination_environment)
        validate_inventory(target, destination)
        result["fs_versions"][name]["destination"] = destination.fs_version
        mismatch = None not in (source.fs_version, destination.fs_version) and source.fs_version != destination.fs_version
        if mismatch:
            result["fs_mismatch"].append(name)
        missing = sum(path not in destination.files for path in source.files)
        different = sum(
            path in destination.files and destination.files[path].size != item.size for path, item in source.files.items()
        )
        differences = {"missing_files": missing, "different_files": different}
        if checksum:
            checked = _checksums(
                manager.sdk, source, destination, (source_alias, name, source_environment),
                (destination_alias, target, destination_environment), workers, manager.volumes.report,
            )
            result["checksums"][name] = checked
            differences["checksum_mismatches"] = checked["mismatches"]
        if any(differences.values()):
            result["different"].append({"name": name, **differences})
        elif not mismatch:
            result["same"].append(name)

    report = {
        "source_account": source_alias,
        "destination_account": destination_alias,
        "destination_volume": destination_volume,
        "scope": "volumes" if volumes_only else "account",
        "check": "sha256" if checksum else "metadata",
        "volumes": result,
        "ready": not (result["missing"] or result["different"] or result["fs_mismatch"]),
    }
    if not volumes_only:
        report["secrets"] = listing(["secret", "list"], "name")
        report["apps"] = listing(["app", "list"], "description", lambda row: row.get("state") == "deployed")
        report["environments"] = listing(["environment", "list"], "name")
        if any(report[kind]["missing"] for kind in ("secrets", "apps", "environments")):
            report["ready"] = False
    return report
