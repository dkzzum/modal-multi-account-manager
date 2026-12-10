from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from .isolation import CREDENTIAL_ENV_VARS, RUNTIME_ENV_VARS, TRANSPORT_ENV_VARS
from .modal_cli import MINIMUM_VERSION, ModalCli
from .toml_config import active_profiles

if TYPE_CHECKING:
    from .core import ModalCockpit


def run_doctor(cockpit: ModalCockpit, *, fix_permissions: bool = False) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    def add(level: str, name: str, message: str) -> None:
        checks.append({"level": level, "name": name, "message": message})

    modal_path = ModalCli.executable()
    if modal_path:
        add("ok", "modal-cli", f"Modal CLI найден: {modal_path}")
        try:
            version = ModalCli.read_version(modal_path)
            if version is not None:
                text = ".".join(str(part) for part in version)
                if version >= MINIMUM_VERSION:
                    add("ok", "modal-cli-version", f"Modal CLI version: {text}")
                else:
                    add("warn", "modal-cli-version", f"Modal CLI {text} старше рекомендуемого 1.6.x")
            else:
                add("warn", "modal-cli-version", "не удалось определить версию Modal CLI")
        except Exception as exc:  # noqa: BLE001
            add("warn", "modal-cli-version", f"не удалось определить версию Modal CLI: {exc}")
    else:
        add("warn", "modal-cli", "Modal CLI не найден в PATH; ядро переключения всё равно работает")

    try:
        cfg = cockpit._load_config()
        if cfg.exists:
            add("ok", "config-readable", f"Modal config читается: {cockpit.config_path}")
        else:
            add("warn", "config-missing", f"Modal config отсутствует: {cockpit.config_path}")
        actives = active_profiles(cfg.data)
        if len(actives) == 1:
            add("ok", "active-profile", f"активный профиль: {actives[0]}")
        elif len(actives) > 1:
            add("error", "active-profile", "активно больше одного профиля: " + ", ".join(actives))
        elif len(cfg.data) > 1:
            add("error", "active-profile", "профилей несколько, но ни один не активен")
        else:
            add("warn", "active-profile", "активный профиль явно не задан")
    except Exception as exc:  # noqa: BLE001
        add("error", "config-readable", str(exc))
        cfg = None  # type: ignore[assignment]

    if cockpit.config_path.exists() and os.name == "posix":
        mode = stat.S_IMODE(cockpit.config_path.stat().st_mode)
        if mode & 0o077:
            if fix_permissions:
                os.chmod(cockpit.config_path, 0o600)
                add("ok", "config-permissions", "права Modal config исправлены на 0600")
            else:
                add("warn", "config-permissions", f"права Modal config слишком широкие: {oct(mode)}; рекомендуется 0600")
        else:
            add("ok", "config-permissions", "права Modal config приватные")

    try:
        cockpit.store.ensure_layout()
        index = cockpit.store.load_index()
        add("ok", "store-index", f"аккаунтов в реестре: {len(index['accounts'])}")
        for alias in sorted(index["accounts"]):
            try:
                account = cockpit.store.load_account(alias)
                profile = account["modal_profile"]
                if cfg is not None and cfg.exists and profile not in cfg.data:
                    add("warn", f"account:{alias}", "профиль отсутствует в Modal config, но будет восстановлен из снапшота при switch")
                else:
                    add("ok", f"account:{alias}", "зашифрованный снапшот читается")
            except Exception as exc:  # noqa: BLE001
                add("error", f"account:{alias}", str(exc))
    except Exception as exc:  # noqa: BLE001
        add("error", "store-index", str(exc))

    try:
        config_leftovers = sorted(cockpit.config_path.parent.glob(f".{cockpit.config_path.name}.*.tmp"))
    except OSError:
        config_leftovers = []
    if config_leftovers:
        add(
            "warn",
            "config-temp-files",
            f"рядом с Modal config остались plaintext временные файлы прерванной записи: {len(config_leftovers)} "
            f"({', '.join(path.name for path in config_leftovers[:3])}); удалите их вручную",
        )
    try:
        backup_count = sum(1 for _ in cockpit.store.backups_dir.glob("*.mcbackup"))
    except OSError:
        backup_count = 0
    if backup_count:
        add(
            "ok",
            "backups",
            f"encrypted backups: {backup_count}; старые credentials в них остаются расшифровываемыми, "
            "лишние удаляются командой `modal-cockpit backups --prune --keep N`",
        )

    tmp_dir = cockpit.store.root / "tmp"
    if tmp_dir.exists():
        try:
            stale = sorted(
                path.name
                for pattern in ("volume-transfer-*", "volume-verify-*", "login-*")
                for path in tmp_dir.glob(pattern)
            )
        except OSError as exc:
            add("warn", "temporary-files", f"не удалось проверить temporary directories: {exc}")
        else:
            if stale:
                add(
                    "warn",
                    "temporary-files",
                    f"найдены остатки plaintext temporary directories: {len(stale)}; "
                    "проверьте и удалите их вручную",
                )
            else:
                add("ok", "temporary-files", "остатков plaintext temporary directories нет")
        try:
            journals = sorted(tmp_dir.glob("transfer-journal-*.json"))
        except OSError:
            journals = []
        for journal in journals:
            try:
                payload = json.loads(journal.read_text(encoding="utf-8"))
                pid = payload.get("pid")
                parent = payload.get("staging_parent")
            except (OSError, ValueError):
                add("warn", "transfer-journal", f"повреждённый transfer journal: {journal.name}; удалите вручную")
                continue
            pid_alive = False
            if isinstance(pid, int) and pid > 0 and os.name == "posix":
                try:
                    os.kill(pid, 0)
                    pid_alive = True
                except ProcessLookupError:
                    pid_alive = False
                except PermissionError:
                    pid_alive = True
                except OSError:
                    pid_alive = False
            if pid_alive:
                continue
            leftovers: list[str] = []
            if isinstance(parent, str) and Path(parent).is_dir():
                try:
                    leftovers = sorted(
                        path.name
                        for pattern in ("volume-transfer-*", "volume-verify-*")
                        for path in Path(parent).glob(pattern)
                    )
                except OSError:
                    pass
            detail = f" в {parent}: {', '.join(leftovers[:5])}" if leftovers else ""
            add(
                "warn",
                "transfer-journal",
                f"обнаружен прерванный transfer (journal {journal.name}){detail}; "
                "проверьте и удалите остатки staging и journal вручную",
            )

    if os.environ.get("MODAL_PROFILE"):
        add(
            "warn",
            "env-profile",
            f"MODAL_PROFILE={os.environ['MODAL_PROFILE']!r} переопределяет активный профиль из файла в текущем shell",
        )
    else:
        add("ok", "env-profile", "MODAL_PROFILE не переопределяет активный профиль")

    env_overrides = [name for name in CREDENTIAL_ENV_VARS if os.environ.get(name)]
    if env_overrides:
        add(
            "warn",
            "env-overrides",
            "переменные окружения переопределяют профили Modal: " + ", ".join(env_overrides),
        )
    else:
        add("ok", "env-overrides", "credential env overrides не установлены")

    transport_env = [name for name in TRANSPORT_ENV_VARS + RUNTIME_ENV_VARS if os.environ.get(name)]
    if transport_env:
        add("warn", "env-transport", "установлены transport env overrides: " + ", ".join(transport_env))
    else:
        add("ok", "env-transport", "transport env overrides не установлены")
    return checks
