"""Read user settings under their current and former names."""

from __future__ import annotations

import os
from collections.abc import Mapping


def environment_option(name: str, environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Return the setting's source name and value, preferring the current name."""

    environ = os.environ if environ is None else environ
    legacy_name = name.replace("MODAL_MULTI_ACCOUNT_MANAGER_", "MODAL_COCKPIT_", 1)
    if name not in environ and legacy_name in environ:
        return legacy_name, environ[legacy_name]
    return name, environ.get(name, "")
