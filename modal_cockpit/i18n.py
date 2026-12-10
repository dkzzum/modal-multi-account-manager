"""Message language: English by default, Russian on request.

Code passes the English text to ``tr``; ``messages_ru`` maps it to Russian.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from .errors import CockpitError
from .messages_ru import MESSAGES as _RUSSIAN

LANGUAGE_ENV = "MODAL_COCKPIT_LANG"
DEFAULT_LANGUAGE = "en"
LANGUAGES = ("en", "ru")

_language = DEFAULT_LANGUAGE


def get_language() -> str:
    return _language


def set_language(language: str) -> None:
    global _language
    if language not in LANGUAGES:
        raise CockpitError(f"unsupported language {language!r}; choose one of: {', '.join(LANGUAGES)}")
    _language = language


def resolve_language(option: str | None = None, environ: Mapping[str, str] | None = None) -> str:
    """Language from ``--lang``, else from ``MODAL_COCKPIT_LANG``, else English."""

    environ = os.environ if environ is None else environ
    value = option if option is not None else environ.get(LANGUAGE_ENV, "")
    value = value.strip().lower()
    if not value:
        return DEFAULT_LANGUAGE
    if value not in LANGUAGES:
        source = "--lang" if option is not None else LANGUAGE_ENV
        raise CockpitError(f"unsupported language {value!r} in {source}; choose one of: {', '.join(LANGUAGES)}")
    return value


def tr(message: str, /, **params: object) -> str:
    """Return ``message`` in the selected language with ``params`` filled in."""

    if _language == "ru":
        message = _RUSSIAN.get(message, message)
    return message.format(**params) if params else message
