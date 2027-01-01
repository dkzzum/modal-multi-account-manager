from __future__ import annotations

import ast
import re
import string
from pathlib import Path

import pytest

from modal_multi_account_manager import i18n
from modal_multi_account_manager.cli import main
from modal_multi_account_manager.errors import AccountManagerError, StoreError
from modal_multi_account_manager.i18n import tr
from modal_multi_account_manager.messages_ru import MESSAGES

PACKAGE = Path(i18n.__file__).parent
CYRILLIC = re.compile("[А-Яа-яЁё]")


def source_messages() -> dict[str, str]:
    """Every literal passed to ``tr`` in the package, with the place it is used."""

    found: dict[str, str] = {}
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "tr":
                message = node.args[0]
                assert isinstance(message, ast.Constant) and isinstance(message.value, str), (
                    f"{path.name}:{node.lineno}: tr() needs a literal message so it can be translated"
                )
                found.setdefault(message.value, f"{path.name}:{node.lineno}")
    return found


def placeholders(template: str) -> set[tuple[str, str, str]]:
    return {
        (name, conversion or "", spec or "")
        for _, name, spec, conversion in string.Formatter().parse(template)
        if name is not None
    }


def test_every_message_has_a_russian_translation_and_none_is_stale():
    used = source_messages()
    assert len(used) > 200
    missing = {where: message for message, where in used.items() if message not in MESSAGES}
    assert missing == {}
    assert set(MESSAGES) - set(used) == set()


def test_translations_keep_the_same_placeholders():
    different = {en: ru for en, ru in MESSAGES.items() if placeholders(en) != placeholders(ru)}
    assert different == {}


def test_russian_text_lives_only_in_the_catalog():
    offenders = [
        f"{path.name}:{number}"
        for path in sorted(PACKAGE.glob("*.py"))
        if path.name != "messages_ru.py"
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if CYRILLIC.search(line)
    ]
    assert offenders == []


def test_translations_are_really_russian():
    same_in_both = {
        "verify: {message}",
        "backup: {backup_id}",
        "backups:",
        "volumes:",
        "secrets:",
        "environments:",
    }
    untranslated = [en for en, ru in MESSAGES.items() if not CYRILLIC.search(ru) and en not in same_in_both]
    assert untranslated == []


def test_english_is_the_default_and_russian_is_selectable():
    assert i18n.get_language() == "en"
    assert tr("account {alias!r} not found in modal-multi-account-manager", alias="x") == "account 'x' not found in modal-multi-account-manager"
    i18n.set_language("ru")
    assert tr("account {alias!r} not found in modal-multi-account-manager", alias="x") == "аккаунт 'x' не найден в modal-multi-account-manager"
    assert tr("not in the catalog {value}", value=1) == "not in the catalog 1"


def test_core_errors_follow_the_selected_language(manager):
    with pytest.raises(StoreError, match="not found in modal-multi-account-manager"):
        manager.switch("ghost")
    i18n.set_language("ru")
    with pytest.raises(StoreError, match="не найден в modal-multi-account-manager"):
        manager.switch("ghost")


def test_unknown_language_is_rejected():
    with pytest.raises(AccountManagerError, match="unsupported language"):
        i18n.set_language("de")
    with pytest.raises(AccountManagerError, match="MODAL_MULTI_ACCOUNT_MANAGER_LANG"):
        i18n.resolve_language(None, {"MODAL_MULTI_ACCOUNT_MANAGER_LANG": "de"})
    assert i18n.get_language() == "en"


@pytest.mark.parametrize(
    ("option", "environ", "expected"),
    [
        (None, {}, "en"),
        (None, {"MODAL_COCKPIT_LANG": "ru"}, "ru"),
        (None, {"MODAL_COCKPIT_LANG": "ru", "MODAL_MULTI_ACCOUNT_MANAGER_LANG": "en"}, "en"),
        (None, {"MODAL_MULTI_ACCOUNT_MANAGER_LANG": "ru"}, "ru"),
        (None, {"MODAL_MULTI_ACCOUNT_MANAGER_LANG": " RU "}, "ru"),
        (None, {"MODAL_MULTI_ACCOUNT_MANAGER_LANG": ""}, "en"),
        ("en", {"MODAL_MULTI_ACCOUNT_MANAGER_LANG": "ru"}, "en"),
        ("ru", {}, "ru"),
    ],
)
def test_option_wins_over_environment(option, environ, expected):
    assert i18n.resolve_language(option, environ) == expected


def run(tmp_path: Path, *args: str) -> list[str]:
    return ["--home", str(tmp_path / "store"), "--config-path", str(tmp_path / ".modal.toml"), *args]


def test_cli_output_and_errors_in_both_languages(tmp_path: Path, capsys, monkeypatch):
    assert main(run(tmp_path, "switch", "ghost")) == 2
    assert "modal-multi-account-manager: error: account 'ghost' not found in modal-multi-account-manager" in capsys.readouterr().err

    assert main(["--lang", "ru", *run(tmp_path, "switch", "ghost")]) == 2
    assert "modal-multi-account-manager: ошибка: аккаунт 'ghost' не найден в modal-multi-account-manager" in capsys.readouterr().err

    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_LANG", "ru")
    assert main(run(tmp_path, "list")) == 0
    assert "аккаунты: (нет)" in capsys.readouterr().out

    assert main(["--lang=en", *run(tmp_path, "list")]) == 0
    assert "accounts: (none)" in capsys.readouterr().out


def test_language_does_not_leak_into_the_next_invocation(tmp_path: Path, capsys):
    assert main(["--lang", "ru", *run(tmp_path, "list")]) == 0
    assert "аккаунты: (нет)" in capsys.readouterr().out
    assert main(run(tmp_path, "list")) == 0
    assert "accounts: (none)" in capsys.readouterr().out


def test_help_is_translated(capsys):
    with pytest.raises(SystemExit) as stop:
        main(["--lang", "ru", "--help"])
    assert stop.value.code == 0
    russian = capsys.readouterr().out
    assert "показать управляемые аккаунты без секретов" in russian

    with pytest.raises(SystemExit):
        main(["--help"])
    english = capsys.readouterr().out
    assert "list managed accounts without secrets" in english
    assert not CYRILLIC.search(english)


def test_invalid_language_values_fail_cleanly(tmp_path: Path, capsys, monkeypatch):
    with pytest.raises(SystemExit) as stop:
        main(["--lang", "de", *run(tmp_path, "list")])
    assert stop.value.code == 2

    monkeypatch.setenv("MODAL_MULTI_ACCOUNT_MANAGER_LANG", "de")
    assert main(run(tmp_path, "list")) == 2
    assert "unsupported language 'de' in MODAL_MULTI_ACCOUNT_MANAGER_LANG" in capsys.readouterr().err


def test_lang_after_the_command_belongs_to_the_command():
    from modal_multi_account_manager.cli import _language_option

    assert _language_option(["--lang", "ru", "list"]) == "ru"
    assert _language_option(["--home", "/store", "--lang=ru", "list"]) == "ru"
    assert _language_option(["exec", "alpha", "--", "tool", "--lang", "ru"]) is None
    assert _language_option(["list", "--lang", "ru"]) is None


def test_json_keys_and_machine_fields_stay_stable_in_russian(tmp_path: Path, capsys):
    import json

    assert main(["--lang", "ru", *run(tmp_path, "doctor", "--json")]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {check["level"] for check in report["checks"]} <= {"ok", "warn", "error"}
    assert "store-index" in {check["name"] for check in report["checks"]}
