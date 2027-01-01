from __future__ import annotations

import copy
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit.container import OutOfOrderTableProxy
from tomlkit.items import AbstractTable

from .errors import ConfigError
from .i18n import tr


@dataclass
class LoadedModalConfig:
    path: Path
    exists: bool
    text: str
    data: dict[str, dict[str, Any]]
    doc: tomlkit.TOMLDocument


def _validate_top_level(data: dict[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    bad = [key for key, value in data.items() if not isinstance(value, dict)]
    if bad:
        raise ConfigError(
            tr(
                "{path}: Modal config must consist of TOML profile sections only; top-level values outside "
                "a section: {keys}",
                path=path,
                keys=", ".join(bad),
            )
        )
    return copy.deepcopy(data)  # type: ignore[return-value]


def load_modal_config(path: Path) -> LoadedModalConfig:
    if not path.exists():
        return LoadedModalConfig(
            path=path,
            exists=False,
            text="",
            data={},
            doc=tomlkit.document(),
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(tr("failed to read Modal config {path}: {exc}", path=path, exc=exc)) from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(tr("{path}: the file is not UTF-8 TOML", path=path)) from exc
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            tr(
                "{path}: the TOML is damaged, nothing was written: {exc}",
                path=path,
                exc=exc,
            )
        ) from exc
    data = _validate_top_level(parsed, path)
    try:
        doc = tomlkit.parse(text)
    except Exception as exc:
        raise ConfigError(
            tr(
                "{path}: tomlkit could not parse the file, nothing was written: {exc}",
                path=path,
                exc=exc,
            )
        ) from exc
    return LoadedModalConfig(path=path, exists=True, text=text, data=data, doc=doc)


def active_profiles(data: dict[str, dict[str, Any]]) -> list[str]:
    return [name for name, section in data.items() if section.get("active") is True]


def detect_active_profile(data: dict[str, dict[str, Any]]) -> str | None:
    actives = active_profiles(data)
    if len(actives) > 1:
        raise ConfigError(
            tr(
                "more than one profile is active in Modal config: {profiles}; fix the file or run switch "
                "first",
                profiles=", ".join(actives),
            )
        )
    if actives:
        return actives[0]
    if "default" in data:
        return "default"
    return None


def ensure_no_multiple_active(data: dict[str, dict[str, Any]]) -> None:
    actives = active_profiles(data)
    if len(actives) > 1:
        raise ConfigError(
            tr(
                "more than one profile is active in Modal config: {profiles}; writing in this state is "
                "unsafe",
                profiles=", ".join(actives),
            )
        )


def section_without_active(section: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(section)
    result.pop("active", None)
    return result


def _put_value(table: AbstractTable, key: str, value: Any) -> None:
    table[key] = copy.deepcopy(value)


def upsert_profile_section(
    doc: tomlkit.TOMLDocument,
    profile: str,
    section: dict[str, Any],
    *,
    replace: bool = False,
) -> None:
    """Insert or merge a profile section, never copying its active flag."""

    clean = section_without_active(section)
    if profile not in doc:
        table = tomlkit.table()
        for key, value in clean.items():
            _put_value(table, key, value)
        doc[profile] = table
        return

    existing = doc[profile]
    if isinstance(existing, OutOfOrderTableProxy):
        raise ConfigError(
            tr(
                "profile {profile!r} is written with dotted keys or split tables; modal-multi-account-manager cannot "
                "rewrite such a section safely, put it in one regular [{profile}] section",
                profile=profile,
            )
        )
    if not isinstance(existing, AbstractTable):
        raise ConfigError(tr("profile {profile!r} is not a table in the TOML", profile=profile))
    if replace:
        for key in list(existing.keys()):
            del existing[key]
    for key, value in clean.items():
        _put_value(existing, key, value)


def set_only_active_profile(doc: tomlkit.TOMLDocument, profile: str) -> None:
    table_types = (AbstractTable, OutOfOrderTableProxy)
    if profile not in doc:
        raise ConfigError(tr("profile {profile!r} is missing from Modal config", profile=profile))
    if not isinstance(doc[profile], table_types):
        raise ConfigError(tr("profile {profile!r} is not a table in the TOML", profile=profile))
    try:
        for item in doc.values():
            if isinstance(item, table_types) and "active" in item:
                del item["active"]
        doc[profile]["active"] = True  # type: ignore[index]
    except Exception as exc:
        raise ConfigError(
            tr(
                "failed to change the active flag in Modal config safely: {exc}",
                exc=exc,
            )
        ) from exc


def remove_profile_section(doc: tomlkit.TOMLDocument, profile: str) -> bool:
    if profile not in doc:
        return False
    del doc[profile]
    return True


def render_toml(doc: tomlkit.TOMLDocument) -> str:
    return tomlkit.dumps(doc)


def validate_rendered_config(text: str, *, expected_active: str | None = None, allow_multiple_active: bool = False) -> dict[str, dict[str, Any]]:
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(tr("internal error: generated damaged TOML: {exc}", exc=exc)) from exc
    data = _validate_top_level(parsed, Path("<memory>"))
    actives = active_profiles(data)
    if len(actives) > 1 and not allow_multiple_active:
        raise ConfigError(tr("internal error: generated several active profiles"))
    if expected_active is not None:
        if expected_active not in data:
            raise ConfigError(
                tr(
                    "internal error: profile {expected_active!r} was lost while generating TOML",
                    expected_active=expected_active,
                )
            )
        if actives != [expected_active]:
            raise ConfigError(
                tr(
                    "internal error: profile {expected_active!r} did not become the only active one",
                    expected_active=expected_active,
                )
            )
    return data
