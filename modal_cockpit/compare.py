from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .errors import CockpitError
from .i18n import tr
from .modal_cli import ModalCli
from .store import validate_name

if TYPE_CHECKING:
    from .core import ModalCockpit


def _names(rows: list[dict[str, Any]], key: str, keep: Callable[[dict[str, Any]], bool] = lambda row: True) -> list[str]:
    return sorted({str(row[key]) for row in rows if keep(row) and row.get(key)})


def _sides(source: list[str], destination: list[str]) -> dict[str, list[str]]:
    return {
        "missing": sorted(set(source) - set(destination)),
        "same": sorted(set(source) & set(destination)),
        "extra": sorted(set(destination) - set(source)),
    }


def compare_accounts(
    cockpit: ModalCockpit,
    source_alias: str,
    destination_alias: str,
    *,
    source_environment: str | None = None,
    destination_environment: str | None = None,
) -> dict[str, Any]:
    """What the source account has that the destination lacks: volumes, secrets, deployed apps, environments.

    Reads both accounts and changes nothing. Volumes present on both sides are compared file by file
    (path and size).
    """

    source_alias = validate_name(source_alias, label=tr("source account"))
    destination_alias = validate_name(destination_alias, label=tr("destination account"))
    if source_alias == destination_alias:
        raise CockpitError(tr("compare needs two different accounts"))
    sides = ((source_alias, source_environment), (destination_alias, destination_environment))

    def listing(command: list[str], key: str, keep: Callable[[dict[str, Any]], bool] = lambda row: True) -> dict[str, list[str]]:
        found = []
        for alias, environment in sides:
            scoped = command if command[0] == "environment" else [*command, *ModalCli.environment_args(environment)]
            found.append(_names(cockpit.modal.json_rows(alias, scoped), key, keep))
        return _sides(*found)

    names = [cockpit.sdk.list_volume_names(alias, environment=environment) for alias, environment in sides]
    volumes: dict[str, Any] = {**_sides(*names), "different": [], "fs_versions": {}, "fs_mismatch": []}
    sizes: dict[str, dict[str, int]] = {}
    for name in sorted(set(names[0])):
        source = cockpit.sdk.inventory(source_alias, name, environment=source_environment)
        sizes[name] = {"files": len(source.files), "bytes": source.bytes}
        volumes["fs_versions"][name] = {"source": source.fs_version, "destination": None}
        if name not in names[1]:
            continue
        destination = cockpit.sdk.inventory(destination_alias, name, environment=destination_environment)
        volumes["fs_versions"][name]["destination"] = destination.fs_version
        mismatch = None not in (source.fs_version, destination.fs_version) and source.fs_version != destination.fs_version
        if mismatch:
            volumes["fs_mismatch"].append(name)
        missing = [path for path in source.files if path not in destination.files]
        different = [
            path for path, item in source.files.items() if path in destination.files and destination.files[path].size != item.size
        ]
        if missing or different or mismatch:
            volumes["same"].remove(name)
        if missing or different:
            volumes["different"].append({"name": name, "missing_files": len(missing), "different_files": len(different)})
    volumes["source"] = sizes

    report = {
        "source_account": source_alias,
        "destination_account": destination_alias,
        "volumes": volumes,
        "secrets": listing(["secret", "list"], "name"),
        "apps": listing(["app", "list"], "description", lambda row: row.get("state") == "deployed"),
        "environments": listing(["environment", "list"], "name"),
    }
    report["ready"] = not (
        volumes["missing"] or volumes["different"] or volumes["fs_mismatch"]
        or any(report[kind]["missing"] for kind in ("secrets", "apps", "environments"))
    )
    return report
