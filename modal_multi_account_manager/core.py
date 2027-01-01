from __future__ import annotations

import copy
import hashlib
import os
import shutil
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tomlkit

from .atomic import ensure_private_dir, write_text_atomic
from .compare import compare_accounts
from .crypto import utc_now
from .doctor import run_doctor
from .errors import AccountManagerError, ConfigError, ExternalCommandError, StoreError
from .i18n import tr
from .isolation import (
    AUTH_CONFIG_KEYS,
    AUTH_METHODS,
    CREDENTIAL_ENV_VARS,
    isolated_environment,
)
from .modal_cli import ModalCli, TokenInfo
from .modal_sdk import ModalSdk
from .signals import run_forwarding_signals
from .store import Store, canonical_json_bytes, validate_name
from .toml_config import (
    LoadedModalConfig,
    detect_active_profile,
    ensure_no_multiple_active,
    load_modal_config,
    remove_profile_section,
    render_toml,
    section_without_active,
    set_only_active_profile,
    upsert_profile_section,
    validate_rendered_config,
)
from .transfer import VolumeTransfer


@dataclass
class SwitchResult:
    alias: str
    modal_profile: str
    backup_id: str | None
    changed: bool
    restored_missing_profile: bool
    synced_accounts: list[str]
    verification: TokenInfo | None = None


@dataclass(frozen=True)
class _PreparedProfile:
    name: str
    config_path: Path
    section: dict[str, Any] = field(repr=False)


class ModalMultiAccountManager:
    def __init__(self, store_home: Path, config_path: Path):
        self.store = Store(store_home)
        self.config_path = config_path.resolve()
        self.modal = ModalCli(self)
        self.sdk = ModalSdk(self.modal)
        self.volumes = VolumeTransfer(self.sdk, self.store)
        self._prepared: dict[str, _PreparedProfile] | None = None

    def _load_config(self) -> LoadedModalConfig:
        return load_modal_config(self.config_path)

    def _backup_if_exists(self, cfg: LoadedModalConfig, reason: str, *, automatic: bool = True) -> str | None:
        if not cfg.exists:
            return None
        return self.store.create_backup(self.config_path, cfg.text, reason=reason, automatic=automatic)

    def _write_config(self, text: str) -> None:
        write_text_atomic(self.config_path, text, mode=0o600)

    def _write_config_transaction(self, original: LoadedModalConfig, text: str) -> None:
        current = self._load_config()
        if current.exists != original.exists or current.text != original.text:
            raise ConfigError(
                tr(
                    "{config_path} changed during the operation; nothing was written, the encrypted backup "
                    "is kept",
                    config_path=self.config_path,
                )
            )
        self._write_config(text)

    @staticmethod
    def _auth_part(section: dict[str, Any]) -> dict[str, Any]:
        return {key: section[key] for key in AUTH_CONFIG_KEYS if key in section}

    @classmethod
    def _section_digest(cls, section: dict[str, Any]) -> str:
        return hashlib.sha256(canonical_json_bytes(cls._auth_part(section))).hexdigest()

    @staticmethod
    def _has_auth(section: dict[str, Any]) -> bool:
        return any(key in section for key in AUTH_CONFIG_KEYS)

    def _is_restored_stale(self, alias: str, live: dict[str, Any], index: dict[str, Any]) -> bool:
        """True when the live section is exactly what an old backup restore wrote and has not changed since."""

        protection = index.get("restore_protection")
        if protection is True:
            return True
        if not isinstance(protection, dict):
            return False
        return protection.get(alias) == self._section_digest(live)

    def _resolve_live_section(
        self,
        alias: str,
        live: dict[str, Any],
        snapshot: dict[str, Any],
        index: dict[str, Any],
        *,
        accept_restored: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Decide which section is authoritative: returns (section to use, whether to store it as snapshot).

        - a section restored from an old backup and untouched since never overwrites a newer snapshot;
        - a damaged or credential-less live section is repaired from the snapshot credentials instead of
          erasing them;
        - otherwise live config is newer and wins.
        """

        def with_snapshot_auth(section: dict[str, Any]) -> dict[str, Any]:
            merged = {key: value for key, value in section.items() if key not in AUTH_CONFIG_KEYS}
            merged.update(self._auth_part(snapshot))
            return merged

        if not accept_restored and self._is_restored_stale(alias, live, index):
            return with_snapshot_auth(live), False
        try:
            self._validate_auth_section(live)
            live_valid = True
        except StoreError:
            live_valid = False
        if live_valid and (self._has_auth(live) or not self._has_auth(snapshot)):
            return live, True
        # Prefer the snapshot's credential type when the live profile mixes several.
        candidates = sorted(AUTH_METHODS.values(), key=lambda keys: not any(key in snapshot for key in keys))
        for keep in candidates:
            if not any(key in live for key in keep):
                continue
            narrowed = {key: value for key, value in live.items() if key not in AUTH_CONFIG_KEYS or key in keep}
            try:
                self._validate_auth_section(narrowed)
            except StoreError:
                continue
            if not accept_restored and self._is_restored_stale(alias, narrowed, index):
                return with_snapshot_auth(narrowed), False
            return narrowed, True
        if self._has_auth(snapshot):
            return with_snapshot_auth(live), True
        return live, False

    def _clear_restore_protection(self, aliases: Sequence[str] | None = None) -> None:
        index = self.store.load_index()
        protection = index.get("restore_protection")
        if not protection:
            return
        if aliases is None or not isinstance(protection, dict):
            if aliases is None:
                index.pop("restore_protection", None)
                self.store.save_index(index)
            return
        for alias in aliases:
            protection.pop(alias, None)
        if not protection:
            index.pop("restore_protection", None)
        self.store.save_index(index)

    def _sync_managed_from_data_locked(
        self,
        data: dict[str, dict[str, Any]],
        *,
        exclude_alias: str | None = None,
        accept_restored: bool = False,
    ) -> list[str]:
        synced: list[str] = []
        resolved: list[str] = []
        index = self.store.load_index()
        for alias, meta in index["accounts"].items():
            if alias == exclude_alias:
                continue
            profile = meta.get("modal_profile")
            if not isinstance(profile, str) or profile not in data:
                continue
            live = section_without_active(data[profile])
            try:
                snapshot = self.store.load_account(alias)["section"]
            except AccountManagerError:
                if accept_restored:
                    raise
                continue
            section, store_it = self._resolve_live_section(alias, live, snapshot, index, accept_restored=accept_restored)
            if not store_it or section != live:
                continue
            resolved.append(alias)
            if live != snapshot:
                self.store.save_account(alias, profile, live)
            synced.append(alias)
        if not accept_restored:
            self._clear_restore_protection(resolved)
        return synced

    def sync(self) -> list[str]:
        """Refresh encrypted snapshots for managed profiles currently present in Modal config.

        This is also the explicit way to accept credentials restored from a backup.
        """

        with self.store.lock():
            cfg = self._load_config()
            synced = self._sync_managed_from_data_locked(cfg.data, accept_restored=True)
            self._clear_restore_protection()
            return synced

    def capture(self, alias: str | None = None, *, profile: str | None = None, force: bool = False) -> dict[str, Any]:
        with self.store.lock():
            cfg = self._load_config()
            if profile is None:
                profile = os.environ.get("MODAL_PROFILE") or detect_active_profile(cfg.data)
                if profile is None:
                    raise ConfigError(tr("Modal config has no active profile; pass --profile explicitly"))
            profile = validate_name(profile, label=tr("Modal profile name"))
            if profile not in cfg.data:
                raise ConfigError(
                    tr(
                        "profile {profile!r} is missing from {config_path}",
                        profile=profile,
                        config_path=self.config_path,
                    )
                )
            alias = validate_name(alias or profile, label=tr("account name"))
            existing = self.store.load_index()["accounts"].get(alias)
            if existing and existing.get("modal_profile") != profile and not force:
                raise StoreError(
                    tr(
                        "account {alias!r} is already bound to profile {bound_profile!r}; use --force to "
                        "rebind",
                        alias=alias,
                        bound_profile=existing.get("modal_profile"),
                    )
                )
            section = section_without_active(cfg.data[profile])
            self._validate_auth_section(section)
            return self.store.save_account(alias, profile, section, keep_identity=False)

    @staticmethod
    def _validate_auth_section(section: dict[str, Any]) -> None:
        present = [kind for kind, keys in AUTH_METHODS.items() if any(key in section for key in keys)]
        if len(present) > 1:
            raise StoreError(tr("Modal does not allow multiple credential types in the same profile"))
        if not present:
            return

        def complete(keys: tuple[str, ...]) -> bool:
            return all(isinstance(section.get(key), str) and section[key].strip() for key in keys)

        kind = present[0]
        if kind == "token" and not complete(AUTH_METHODS[kind]):
            raise StoreError(tr("token_id and token_secret must both be set and non-empty"))
        if kind == "access-token" and not complete(AUTH_METHODS[kind]):
            raise StoreError(tr("access_token must be a non-empty string"))
        if kind == "oidc" and not complete(AUTH_METHODS[kind]):
            raise StoreError(tr("oidc_token_file and oidc_trust_id must both be set and non-empty"))
        if kind == "oauth":
            if not complete(("oauth_refresh_token", "oauth_client_id")):
                raise StoreError(tr("an OAuth profile must contain oauth_refresh_token and oauth_client_id"))
            if not (complete(("oauth_client_secret",)) or complete(("oauth_jwt_key",))):
                raise StoreError(tr("an OAuth profile must contain oauth_client_secret or oauth_jwt_key"))

    def _merge_authenticated_section(
        self,
        existing_section: dict[str, Any],
        incoming_section: dict[str, Any],
    ) -> dict[str, Any]:
        merged = section_without_active(existing_section)
        if any(incoming_section.get(key) for key in AUTH_CONFIG_KEYS):
            for key in AUTH_CONFIG_KEYS:
                merged.pop(key, None)
        merged.update(section_without_active(incoming_section))
        return merged

    def import_profile_section(
        self,
        alias: str,
        *,
        profile: str | None,
        section: dict[str, Any],
        activate: bool = False,
        reason: str,
    ) -> dict[str, Any]:
        alias = validate_name(alias, label=tr("account name"))
        profile = validate_name(profile or alias, label=tr("Modal profile name"))
        if not isinstance(section, dict) or not section:
            raise StoreError(tr("the imported profile section is empty or damaged"))
        self._validate_auth_section(section)
        with self.store.lock():
            existing_meta = self.store.load_index()["accounts"].get(alias)
            if existing_meta and existing_meta.get("modal_profile") != profile:
                raise StoreError(
                    tr(
                        "account {alias!r} is already bound to profile {bound_profile!r}",
                        alias=alias,
                        bound_profile=existing_meta.get("modal_profile"),
                    )
                )
            self.store._validate_unique_profile(alias, profile)
            self.store.cipher.validate_or_create_key()
            if self.store.account_path(alias).exists():
                self.store.load_account(alias)
            cfg = self._load_config()
            ensure_no_multiple_active(cfg.data)
            backup_id = self._backup_if_exists(cfg, reason)

            existing_section = copy.deepcopy(cfg.data.get(profile, {}))
            was_active = detect_active_profile(cfg.data) == profile
            merged = self._merge_authenticated_section(existing_section, section)

            upsert_profile_section(cfg.doc, profile, merged, replace=True)
            make_active = activate or was_active or not cfg.data
            if make_active:
                set_only_active_profile(cfg.doc, profile)
            new_text = render_toml(cfg.doc)
            new_data = validate_rendered_config(new_text, expected_active=profile if make_active else None)
            self._write_config_transaction(cfg, new_text)

            saved = self.store.save_account(
                alias, profile, section_without_active(new_data[profile]), mark_switched=make_active, keep_identity=False
            )
            if make_active:
                self.store.set_current_account(alias)
            saved["backup_id"] = backup_id
            saved["active"] = make_active
            return saved

    def add_token_account(
        self,
        alias: str,
        *,
        profile: str | None,
        token_id: str,
        token_secret: str,
        activate: bool = False,
    ) -> dict[str, Any]:
        if not token_id or not token_secret:
            raise StoreError(tr("token_id and token_secret must not be empty"))
        return self.import_profile_section(
            alias,
            profile=profile,
            section={"token_id": token_id, "token_secret": token_secret},
            activate=activate,
            reason=f"before-add-{alias}",
        )

    @contextmanager
    def _prepared_view(self, profiles: dict[str, tuple[str, dict[str, Any]]]) -> Iterator[ModalMultiAccountManager]:
        """Give each preview process only its own profile, without syncing the user's config."""
        with tempfile.TemporaryDirectory(prefix="profile-check-", dir=self.store.root) as directory:
            prepared = {}
            for index, (alias, (profile, section)) in enumerate(profiles.items()):
                doc = tomlkit.document()
                upsert_profile_section(doc, profile, section)
                path = Path(directory) / f"profile-{index}.toml"
                write_text_atomic(path, render_toml(doc), mode=0o600)
                prepared[alias] = _PreparedProfile(profile, path, section)
            view = ModalMultiAccountManager(self.store.root, next(iter(prepared.values())).config_path)
            view._prepared = prepared
            view.volumes.local_batch_bytes = self.volumes.local_batch_bytes
            view.volumes.local_batch_files = self.volumes.local_batch_files
            yield view

    def _preview_profiles(self, *aliases: str) -> dict[str, tuple[str, dict[str, Any]]]:
        cfg = self._load_config()
        ensure_no_multiple_active(cfg.data)
        index = self.store.load_index()
        profiles = {}
        for alias in aliases:
            account = self.store.load_account(alias)
            profile, section = account["modal_profile"], account["section"]
            if profile in cfg.data:
                section, _ = self._resolve_live_section(alias, section_without_active(cfg.data[profile]), section, index)
            profiles[alias] = (profile, section)
        return profiles

    def _verify_candidate(self, alias: str, profile: str, section: dict[str, Any]) -> TokenInfo:
        with self._prepared_view({alias: (profile, section)}) as view:
            try:
                info = view.modal.token_info(alias)
            except AccountManagerError as exc:
                raise ExternalCommandError(tr("verify: {message}", message=exc), exit_code=1) from exc
        meta = self.store.load_index()["accounts"][alias]
        if not info.workspace_id:
            raise ExternalCommandError(tr("verify: Modal did not report a workspace ID"), exit_code=1)
        if meta.get("workspace_id") and info.workspace_id != meta["workspace_id"]:
            raise ExternalCommandError(
                tr(
                    "verify: the credentials belong to workspace {current}, but account {alias!r} was {recorded}; if "
                    "that is intended, accept it with `modal-multi-account-manager capture {alias} --profile {profile}`",
                    current=info.workspace, alias=alias, recorded=meta.get("workspace"), profile=profile,
                ), exit_code=1,
            )
        return info

    def switch(self, alias: str, *, force_snapshot: bool = False, verify: bool = False) -> SwitchResult:
        alias = validate_name(alias, label=tr("account name"))
        with self.store.lock():
            account = self.store.load_account(alias)
            modal_profile = account["modal_profile"]
            cfg = self._load_config()
            backup_id: str | None = None

            restored_missing = modal_profile not in cfg.data
            store_target = True
            adopted_live = False
            if restored_missing or force_snapshot:
                upsert_profile_section(cfg.doc, modal_profile, account["section"], replace=True)
            else:
                live = section_without_active(cfg.data[modal_profile])
                section, store_target = self._resolve_live_section(
                    alias, live, account["section"], self.store.load_index()
                )
                adopted_live = store_target and section == live
                if section != live:
                    upsert_profile_section(cfg.doc, modal_profile, section, replace=True)

            set_only_active_profile(cfg.doc, modal_profile)
            new_text = render_toml(cfg.doc)
            new_data = validate_rendered_config(new_text, expected_active=modal_profile)
            candidate = section_without_active(new_data[modal_profile])
            verification = self._verify_candidate(alias, modal_profile, candidate) if verify else None
            changed = new_text != cfg.text
            if verify and not changed and self._load_config().text != cfg.text:
                raise ConfigError(tr("Modal config changed during verification; retry the switch"))
            synced = self._sync_managed_from_data_locked(cfg.data, exclude_alias=alias)
            if changed:
                backup_id = self._backup_if_exists(cfg, f"before-switch-{alias}")
                self._write_config_transaction(cfg, new_text)

            self.store.save_account(
                alias,
                modal_profile,
                candidate if store_target else account["section"],
                mark_switched=True,
            )
            self.store.set_current_account(alias)
            self._clear_restore_protection([alias])
            if verification:
                self._record_online_locked(alias, verification)
            if adopted_live and alias not in synced:
                synced.append(alias)
            return SwitchResult(
                alias=alias,
                modal_profile=modal_profile,
                backup_id=backup_id,
                changed=changed,
                restored_missing_profile=restored_missing,
                synced_accounts=synced,
                verification=verification,
            )

    def ensure_profile_present(self, alias: str) -> bool:
        """Ensure the managed profile exists in Modal config without changing active profile."""

        alias = validate_name(alias, label=tr("account name"))
        if self._prepared is not None:
            if alias not in self._prepared:
                raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
            return False
        with self.store.lock():
            account = self.store.load_account(alias)
            modal_profile = account["modal_profile"]
            cfg = self._load_config()
            ensure_no_multiple_active(cfg.data)
            section = account["section"]
            store_it = False
            if modal_profile in cfg.data:
                live = section_without_active(cfg.data[modal_profile])
                section, store_it = self._resolve_live_section(alias, live, account["section"], self.store.load_index())
                if section == live:
                    if store_it:
                        if live != account["section"]:
                            self.store.save_account(alias, modal_profile, live)
                        self._clear_restore_protection([alias])
                    return False
            self._backup_if_exists(cfg, f"before-restore-profile-{alias}")
            upsert_profile_section(cfg.doc, modal_profile, section, replace=True)
            new_text = render_toml(cfg.doc)
            validate_rendered_config(new_text)
            self._write_config_transaction(cfg, new_text)
            if store_it and section != account["section"]:
                self.store.save_account(alias, modal_profile, section)
            self._clear_restore_protection([alias])
            return True

    def backup_now(self, *, reason: str = "manual") -> str:
        with self.store.lock():
            cfg = self._load_config()
            if not cfg.exists:
                raise ConfigError(
                    tr(
                        "Modal config {config_path} does not exist",
                        config_path=self.config_path,
                    )
                )
            backup_id = self._backup_if_exists(cfg, reason, automatic=False)
            assert backup_id is not None
            return backup_id

    def restore_backup(self, backup_id: str) -> str | None:
        payload = self.store.read_backup(backup_id)
        if Path(payload["source_path"]).resolve() != self.config_path:
            raise ConfigError(
                tr(
                    "the backup was created for a different Modal config: {source_path}",
                    source_path=payload["source_path"],
                )
            )
        text = payload["text"]
        restored = validate_rendered_config(text, allow_multiple_active=True)
        with self.store.lock():
            cfg = self._load_config()
            index = self.store.load_index()
            previous = index.get("restore_protection")
            protection = {}
            for alias, meta in index["accounts"].items():
                profile = meta.get("modal_profile")
                if not isinstance(profile, str) or profile not in restored:
                    continue
                restored_section = self._auth_part(restored[profile])
                if profile in cfg.data and restored_section == self._auth_part(cfg.data[profile]):
                    if previous is True:
                        protection[alias] = self._section_digest(restored_section)
                    elif isinstance(previous, dict) and alias in previous:
                        protection[alias] = previous[alias]
                    continue
                try:
                    snapshot_account = self.store.load_account(alias)
                except AccountManagerError:
                    snapshot_account = None
                if snapshot_account is not None:
                    if restored_section == self._auth_part(snapshot_account["section"]):
                        continue
                    snapshot_updated = snapshot_account.get("updated_at")
                    backup_created = payload.get("created_at")
                    if isinstance(snapshot_updated, str) and isinstance(backup_created, str) and snapshot_updated < backup_created:
                        continue
                protection[alias] = self._section_digest(restored_section)
            if protection:
                index["restore_protection"] = protection
            else:
                index.pop("restore_protection", None)
            self.store.save_index(index)
            pre_restore_backup = self._backup_if_exists(cfg, "before-restore")
            self._write_config_transaction(cfg, text)
            return pre_restore_backup

    def remove_account(self, alias: str, *, delete_profile: bool = False) -> dict[str, Any]:
        alias = validate_name(alias, label=tr("account name"))
        with self.store.lock():
            metadata = self.store.load_index()["accounts"].get(alias)
            if metadata is None:
                raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
            modal_profile = metadata.get("modal_profile")
            if not isinstance(modal_profile, str):
                raise StoreError(tr("metadata of account {alias!r} is damaged", alias=alias))
            try:
                payload_profile = self.store.load_account(alias).get("modal_profile")
            except AccountManagerError:
                if delete_profile:
                    raise
            else:
                if payload_profile != modal_profile:
                    raise StoreError(
                        tr(
                            "metadata and encrypted snapshot of account {alias!r} do not match; removal "
                            "stopped",
                            alias=alias,
                        )
                    )
            backup_id: str | None = None
            removed_profile = False
            if delete_profile:
                cfg = self._load_config()
                ensure_no_multiple_active(cfg.data)
                active = detect_active_profile(cfg.data)
                if active == modal_profile:
                    raise ConfigError(
                        tr(
                            "cannot remove the active Modal profile {modal_profile!r}; switch to another "
                            "account first",
                            modal_profile=modal_profile,
                        )
                    )
                backup_id = self._backup_if_exists(cfg, f"before-remove-profile-{alias}")
                removed_profile = remove_profile_section(cfg.doc, modal_profile)
                new_text = render_toml(cfg.doc)
                validate_rendered_config(new_text)
                self._write_config_transaction(cfg, new_text)
            self.store.delete_account(alias)
            self._clear_restore_protection([alias])
            return {"alias": alias, "modal_profile": modal_profile, "removed_profile": removed_profile, "backup_id": backup_id}

    def list_accounts(self) -> dict[str, Any]:
        active_error: str | None = None
        try:
            cfg = self._load_config()
            config_data = cfg.data
        except ConfigError as exc:
            config_data = {}
            file_active = None
            active_error = str(exc)
        else:
            try:
                file_active = detect_active_profile(config_data)
            except ConfigError as exc:
                file_active = None
                active_error = str(exc)
        env_override = os.environ.get("MODAL_PROFILE") or None
        active = env_override or file_active
        accounts = []
        index = self.store.load_index()
        for alias, meta in sorted(index["accounts"].items()):
            profile = meta.get("modal_profile")
            accounts.append(
                {
                    "alias": alias,
                    "modal_profile": profile,
                    "active": profile == active,
                    "present_in_config": profile in config_data if isinstance(profile, str) else False,
                    "auth_type": meta.get("auth_type"),
                    "token_id_sha256": meta.get("token_id_sha256"),
                    "created_at": meta.get("created_at"),
                    "updated_at": meta.get("updated_at"),
                    "last_switched_at": meta.get("last_switched_at"),
                    "workspace": meta.get("workspace"),
                    "workspace_id": meta.get("workspace_id"),
                    "token_expires_at": meta.get("token_expires_at"),
                }
            )
        return {
            "config_path": str(self.config_path),
            "store_home": str(self.store.root),
            "active_profile": active,
            "file_active_profile": file_active,
            "env_profile_override": env_override,
            "active_error": active_error,
            "current_account": index.get("current_account"),
            "accounts": accounts,
        }

    def current_status(self) -> dict[str, Any]:
        cfg = self._load_config()
        file_active = detect_active_profile(cfg.data)
        env_override = os.environ.get("MODAL_PROFILE") or None
        active = env_override or file_active
        alias = self.store.find_alias_by_profile(active) if active else None
        return {
            "config_path": str(self.config_path),
            "active_profile": active,
            "file_active_profile": file_active,
            "env_profile_override": env_override,
            "account_alias": alias,
            "profiles": sorted(cfg.data),
            "env_credentials_override": any(os.environ.get(name) for name in CREDENTIAL_ENV_VARS),
        }

    def build_exec_environment(self, alias: str, *, keep_credential_env: bool = False) -> dict[str, str]:
        path = self._prepared[alias].config_path if self._prepared is not None else self.config_path
        return isolated_environment(self.account_profile(alias), path, keep_credential_env=keep_credential_env)

    def account_secrets(self, alias: str) -> list[str]:
        """Credential values of an account, longest first, for redacting Modal CLI output."""

        try:
            section = self._prepared[alias].section if self._prepared is not None else self.store.load_account(alias)["section"]
        except AccountManagerError:
            section = {}
        return sorted(
            (value for key in AUTH_CONFIG_KEYS if isinstance((value := section.get(key)), str) and len(value) >= 6),
            key=len,
            reverse=True,
        )

    def check_account_online(self, alias: str) -> dict[str, Any]:
        """Ask Modal about an account: do the credentials work, whose are they, when do they expire.

        The first successful check records the workspace with the alias. Later checks compare: if the
        credentials now belong to another workspace, nothing is recorded and ``workspace_changed`` is
        true. Raises when Modal does not accept the credentials or cannot be reached.
        """

        alias = validate_name(alias, label=tr("account name"))
        info = self.modal.token_info(alias)
        with self.store.lock():
            return self._record_online_locked(alias, info)

    def _record_online_locked(self, alias: str, info: TokenInfo) -> dict[str, Any]:
        expires_at = info.expires_at.isoformat(timespec="seconds").replace("+00:00", "Z") if info.expires_at else None
        index = self.store.load_index()
        meta = index["accounts"].get(alias)
        if meta is None:
            raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
        recorded = meta.get("workspace")
        changed = bool(info.workspace_id and meta.get("workspace_id") and meta["workspace_id"] != info.workspace_id)
        if not changed and info.workspace_id:
            meta.update(
                workspace=info.workspace,
                workspace_id=info.workspace_id,
                token_expires_at=expires_at,
                checked_token_id_sha256=meta.get("token_id_sha256"),
                checked_at=utc_now(),
            )
            self.store.save_index(index)
        return {
            "alias": alias,
            "workspace": info.workspace,
            "workspace_id": info.workspace_id,
            "recorded_workspace": recorded,
            "workspace_changed": changed,
            "expires_at": expires_at,
        }

    def account_profile(self, alias: str) -> str:
        if self._prepared is not None:
            return self._prepared[alias].name
        return self.store.load_account(alias)["modal_profile"]

    def account_token(self, alias: str) -> tuple[str, str] | None:
        """Token id and secret of an account, or None when it does not use a token."""

        section = self.store.load_account(alias)["section"]
        token_id, token_secret = section.get("token_id"), section.get("token_secret")
        if isinstance(token_id, str) and isinstance(token_secret, str) and token_id and token_secret:
            return token_id, token_secret
        return None

    def exec(self, alias: str, command: Sequence[str], *, keep_credential_env: bool = False) -> int:
        if not command:
            raise AccountManagerError(tr("exec requires a command after the account name"))
        self.ensure_profile_present(alias)
        env = self.build_exec_environment(alias, keep_credential_env=keep_credential_env)
        try:
            returncode = run_forwarding_signals(command, env)
        except FileNotFoundError as exc:
            raise ExternalCommandError(tr("command not found: {command!r}", command=command[0]), exit_code=127) from exc
        except PermissionError as exc:
            raise ExternalCommandError(tr("command is not executable: {command!r}", command=command[0]), exit_code=126) from exc
        except OSError as exc:
            raise ExternalCommandError(tr("failed to run command {command!r}: {exc}", command=command[0], exc=exc), exit_code=126) from exc
        return 128 + abs(returncode) if returncode < 0 else returncode


    def login_with_modal_cli(
        self,
        alias: str,
        *,
        profile: str | None = None,
        activate: bool = False,
        expires_in: str | None = None,
    ) -> dict[str, Any]:
        alias = validate_name(alias, label=tr("account name"))
        profile = validate_name(profile or alias, label=tr("Modal profile name"))
        existing = self.store.load_index()["accounts"].get(alias)
        if existing and existing.get("modal_profile") != profile:
            raise StoreError(
                tr(
                    "account {alias!r} is already bound to profile {bound_profile!r}",
                    alias=alias,
                    bound_profile=existing.get("modal_profile"),
                )
            )
        other = self.store.find_alias_by_profile(profile)
        if other and other != alias:
            raise StoreError(
                tr(
                    "Modal profile {profile!r} is already bound to account {other!r}",
                    profile=profile,
                    other=other,
                )
            )
        modal = ModalCli.executable()
        if modal is None:
            raise ExternalCommandError(tr("Modal CLI not found in PATH; install modal or use add"))

        self.store.ensure_layout()
        tmp_parent = self.store.root / "tmp"
        ensure_private_dir(tmp_parent)
        tmp_dir = Path(tempfile.mkdtemp(prefix="login-", dir=tmp_parent))
        try:
            cfg = self._load_config()
            template_source: dict[str, Any] = {}
            if profile in cfg.data:
                template_source = cfg.data[profile]
            else:
                try:
                    active = detect_active_profile(cfg.data)
                except ConfigError:
                    active = None
                if active and active in cfg.data:
                    template_source = cfg.data[active]
            template = {
                key: copy.deepcopy(value)
                for key, value in section_without_active(template_source).items()
                if key not in AUTH_CONFIG_KEYS
            }
            doc = tomlkit.document()
            upsert_profile_section(doc, profile, template, replace=True)
            temp_config = tmp_dir / "modal.toml"
            write_text_atomic(temp_config, render_toml(doc), mode=0o600)

            env = isolated_environment(profile, temp_config)
            try:
                returncode = self.modal.token_new(modal, env, alias, expires_in=expires_in)
            except OSError as exc:
                raise ExternalCommandError(
                    tr(
                        "failed to run Modal CLI {modal!r}: {exc}",
                        modal=modal,
                        exc=exc,
                    )
                ) from exc
            if returncode != 0:
                raise ExternalCommandError(
                    tr(
                        "modal token new exited with code {returncode}; the account was not captured",
                        returncode=returncode,
                    )
                )

            login_cfg = load_modal_config(temp_config)
            if profile not in login_cfg.data:
                raise ExternalCommandError(
                    tr(
                        "modal token new succeeded but did not write the expected profile",
                    )
                )
            login_section = login_cfg.data[profile]
            if not any(login_section.get(key) for key in AUTH_CONFIG_KEYS):
                raise ExternalCommandError(
                    tr(
                        "modal token new succeeded but did not write credentials to the profile",
                    )
                )
            return self.import_profile_section(
                alias,
                profile=profile,
                section=login_cfg.data[profile],
                activate=activate,
                reason=f"before-login-{alias}",
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def list_volume_names(self, alias: str, *, environment: str | None = None) -> list[str]:
        return self.sdk.list_volume_names(alias, environment=environment)

    @staticmethod
    def validate_destination_volume_name(volume: str) -> str:
        return VolumeTransfer.validate_destination_volume_name(volume)

    def transfer_volume(self, source_alias: str, destination_alias: str, volume: str, **options: Any) -> dict[str, Any]:
        """Copy one volume to another account; see ``VolumeTransfer.transfer_volume`` for the options."""

        if options.get("dry_run"):
            with self._prepared_view(self._preview_profiles(source_alias, destination_alias)) as view:
                return view.volumes.transfer_volume(source_alias, destination_alias, volume, **options)
        return self.volumes.transfer_volume(source_alias, destination_alias, volume, **options)

    def transfer_volumes(self, source_alias: str, destination_alias: str, **options: Any) -> list[dict[str, Any]]:
        """Copy several or all volumes; see ``VolumeTransfer.transfer_volumes`` for the options."""

        if options.get("dry_run"):
            with self._prepared_view(self._preview_profiles(source_alias, destination_alias)) as view:
                return view.volumes.transfer_volumes(source_alias, destination_alias, **options)
        return self.volumes.transfer_volumes(source_alias, destination_alias, **options)

    def compare(self, source_alias: str, destination_alias: str, **options: Any) -> dict[str, Any]:
        """Report what the source account has that the destination lacks; see ``compare_accounts``."""

        with self._prepared_view(self._preview_profiles(source_alias, destination_alias)) as view, view.sdk.session():
            return compare_accounts(view, source_alias, destination_alias, **options)

    def doctor(self, *, fix_permissions: bool = False, online: bool = False) -> list[dict[str, str]]:
        return run_doctor(self, fix_permissions=fix_permissions, online=online)
