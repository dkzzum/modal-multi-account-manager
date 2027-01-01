"""Message language: English by default, Russian on request.

Code passes the English text to ``tr``; ``messages_ru`` maps it to Russian.
"""

from __future__ import annotations

from collections.abc import Mapping

from .errors import AccountManagerError
from .messages_ru import MESSAGES as _RUSSIAN
from .settings import environment_option

LANGUAGE_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_LANG"
DEFAULT_LANGUAGE = "en"
LANGUAGES = ("en", "ru")

_language = DEFAULT_LANGUAGE


def get_language() -> str:
    return _language


def set_language(language: str) -> None:
    global _language
    if language not in LANGUAGES:
        raise AccountManagerError(f"unsupported language {language!r}; choose one of: {', '.join(LANGUAGES)}")
    _language = language


def resolve_language(option: str | None = None, environ: Mapping[str, str] | None = None) -> str:
    """Language from ``--lang``, else from ``MODAL_MULTI_ACCOUNT_MANAGER_LANG``, else English."""

    if option is None:
        source, value = environment_option(LANGUAGE_ENV, environ)
    else:
        source, value = "--lang", option
    value = value.strip().lower()
    if not value:
        return DEFAULT_LANGUAGE
    if value not in LANGUAGES:
        raise AccountManagerError(f"unsupported language {value!r} in {source}; choose one of: {', '.join(LANGUAGES)}")
    return value


def tr(message: str, /, **params: object) -> str:
    """Return ``message`` in the selected language with ``params`` filled in."""

    if _language == "ru":
        message = _RUSSIAN.get(message, message)
    return message.format(**params) if params else message
