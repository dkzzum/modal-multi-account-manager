from __future__ import annotations

import os
from pathlib import Path

from .settings import environment_option

STORE_HOME_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_HOME"
MODAL_CONFIG_ENV = "MODAL_CONFIG_PATH"
DEFAULT_STORE_DIRNAME = ".modal-multi-account-manager"
LEGACY_STORE_DIRNAME = ".modal-cockpit"
DEFAULT_MODAL_CONFIG = ".modal.toml"


def default_store_home() -> Path:
    _, override = environment_option(STORE_HOME_ENV)
    if override.strip():
        return Path(override).expanduser()

    home = Path.home()
    current_store = home / DEFAULT_STORE_DIRNAME
    legacy_store = home / LEGACY_STORE_DIRNAME
    if current_store.is_symlink() or current_store.exists():
        return current_store
    if legacy_store.is_symlink() or legacy_store.exists():
        return legacy_store
    return current_store


def default_modal_config_path() -> Path:
    override = os.environ.get(MODAL_CONFIG_ENV)
    if override and override.strip():
        return Path(override).expanduser()
    return Path.home() / DEFAULT_MODAL_CONFIG


def coerce_path(value: str | None, fallback: Path) -> Path:
    if value and value.strip():
        return Path(value).expanduser().absolute()
    return fallback.absolute()
