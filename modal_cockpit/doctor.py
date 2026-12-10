from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from .i18n import tr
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
        add("ok", "modal-cli", tr("Modal CLI found: {modal_path}", modal_path=modal_path))
        try:
            version = ModalCli.read_version(modal_path)
            if version is not None:
                text = ".".join(str(part) for part in version)
                if version >= MINIMUM_VERSION:
                    add("ok", "modal-cli-version", tr("Modal CLI version: {version}", version=text))
                else:
                    add("warn", "modal-cli-version", tr(
                        "Modal CLI {version} is older than the recommended 1.6.x",
                        version=text,
                    ))
            else:
                add("warn", "modal-cli-version", tr("could not determine the Modal CLI version"))
        except Exception as exc:  # noqa: BLE001
            add("warn", "modal-cli-version", tr("could not determine the Modal CLI version: {exc}", exc=exc))
    else:
        add("warn", "modal-cli", tr("Modal CLI not found in PATH; account switching still works"))

    if modal_path:
        try:
            add("ok", "modal-sdk", tr("Python of the Modal CLI, used for transfer and compare: {python}", python=cockpit.sdk.python()))
        except Exception as exc:  # noqa: BLE001
            add("warn", "modal-sdk", str(exc))

    try:
        cfg = cockpit._load_config()
        if cfg.exists:
            add("ok", "config-readable", tr(
                "Modal config is readable: {config_path}",
                config_path=cockpit.config_path,
            ))
        else:
            add("warn", "config-missing", tr(
                "Modal config is missing: {config_path}",
                config_path=cockpit.config_path,
            ))
        actives = active_profiles(cfg.data)
        if len(actives) == 1:
            add("ok", "active-profile", tr("active profile: {profile}", profile=actives[0]))
        elif len(actives) > 1:
            add("error", "active-profile", tr(
                "more than one profile is active: {profiles}",
                profiles=", ".join(actives),
            ))
        elif len(cfg.data) > 1:
            add("error", "active-profile", tr("there are several profiles but none is active"))
        else:
            add("warn", "active-profile", tr("the active profile is not set explicitly"))
    except Exception as exc:  # noqa: BLE001
        add("error", "config-readable", str(exc))
        cfg = None  # type: ignore[assignment]

    if cockpit.config_path.exists() and os.name == "posix":
        mode = stat.S_IMODE(cockpit.config_path.stat().st_mode)
        if mode & 0o077:
            if fix_permissions:
                os.chmod(cockpit.config_path, 0o600)
                add("ok", "config-permissions", tr("Modal config permissions fixed to 0600"))
            else:
                add("warn", "config-permissions", tr(
                    "Modal config permissions are too open: {mode}; 0600 is recommended",
                    mode=oct(mode),
                ))
        else:
            add("ok", "config-permissions", tr("Modal config permissions are private"))

    try:
        cockpit.store.ensure_layout()
        index = cockpit.store.load_index()
        add("ok", "store-index", tr("accounts in the registry: {count}", count=len(index['accounts'])))
        for alias in sorted(index["accounts"]):
            try:
                account = cockpit.store.load_account(alias)
                profile = account["modal_profile"]
                if cfg is not None and cfg.exists and profile not in cfg.data:
                    add("warn", f"account:{alias}", tr(
                        "the profile is missing from Modal config but will be restored from the snapshot "
                        "on switch"
                    ))
                else:
                    add("ok", f"account:{alias}", tr("the encrypted snapshot is readable"))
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
            tr(
                "plaintext temporary files from an interrupted write remain next to Modal config: {count} "
                "({names}); remove them manually",
                count=len(config_leftovers),
                names=", ".join(path.name for path in config_leftovers[:3]),
            ),
        )
    try:
        backup_count = sum(1 for _ in cockpit.store.backups_dir.glob("*.mcbackup"))
    except OSError:
        backup_count = 0
    if backup_count:
        add(
            "ok",
            "backups",
            tr(
                "encrypted backups: {backup_count}; old credentials in them stay decryptable, remove extra "
                "ones with `modal-cockpit backups --prune --keep N`",
                backup_count=backup_count,
            ),
        )

    try:
        state_count = sum(1 for _ in (cockpit.store.root / "transfers").glob("*.mctransfer"))
    except OSError:
        state_count = 0
    if state_count:
        add(
            "ok",
            "transfer-states",
            tr(
                "transfer states: {count}; they record which files were copied so that a transfer can continue, "
                "and can be deleted from {directory} once a migration is finished",
                count=state_count,
                directory=cockpit.store.root / "transfers",
            ),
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
            add("warn", "temporary-files", tr("could not check temporary directories: {exc}", exc=exc))
        else:
            if stale:
                add(
                    "warn",
                    "temporary-files",
                    tr(
                        "leftover plaintext temporary directories found: {count}; inspect and remove them "
                        "manually",
                        count=len(stale),
                    ),
                )
            else:
                add("ok", "temporary-files", tr("no leftover plaintext temporary directories"))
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
                add("warn", "transfer-journal", tr(
                    "damaged transfer journal: {name}; remove it manually",
                    name=journal.name,
                ))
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
            detail = tr(
                " in {parent}: {names}",
                parent=parent,
                names=", ".join(leftovers[:5]),
            ) if leftovers else ""
            add(
                "warn",
                "transfer-journal",
                tr(
                    "interrupted transfer detected (journal {name}){detail}; inspect and remove leftover "
                    "staging and the journal manually",
                    name=journal.name,
                    detail=detail,
                ),
            )

    if os.environ.get("MODAL_PROFILE"):
        add(
            "warn",
            "env-profile",
            tr(
                "MODAL_PROFILE={profile!r} overrides the active file profile in this shell",
                profile=os.environ["MODAL_PROFILE"],
            ),
        )
    else:
        add("ok", "env-profile", tr("MODAL_PROFILE does not override the active profile"))

    env_overrides = [name for name in CREDENTIAL_ENV_VARS if os.environ.get(name)]
    if env_overrides:
        add(
            "warn",
            "env-overrides",
            tr("environment variables override Modal profiles: {names}", names=', '.join(env_overrides)),
        )
    else:
        add("ok", "env-overrides", tr("no credential environment overrides are set"))

    transport_env = [name for name in TRANSPORT_ENV_VARS + RUNTIME_ENV_VARS if os.environ.get(name)]
    if transport_env:
        add("warn", "env-transport", tr(
            "transport environment overrides are set: {names}",
            names=", ".join(transport_env),
        ))
    else:
        add("ok", "env-transport", tr("no transport environment overrides are set"))
    return checks
