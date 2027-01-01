from __future__ import annotations

import copy
import hashlib
import json
import re
import unicodedata
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from .atomic import ensure_private_dir, exclusive_lock, write_text_atomic
from .crypto import LocalCipher, utc_now
from .errors import CryptoError, StoreError
from .i18n import tr
from .isolation import AUTH_METHODS
from .settings import environment_option

INDEX_VERSION = 1
ACCOUNT_KIND = "modal-profile"
BACKUP_KIND = "modal-config-backup"


IDENTITY_FIELDS = ("workspace", "workspace_id", "token_expires_at", "checked_token_id_sha256", "checked_at")
"""What an online check learned about an account. Kept in the index next to the other metadata."""
BACKUP_KEEP_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP"
DEFAULT_BACKUP_KEEP = 20


# Part of the on-disk snapshot format.
TOML_TYPE_KEY = "__modal_cockpit_toml_type__"
TOML_VALUE_KEY = "value"


ESCAPED_DICT_TYPE = "escaped-dict"


def encode_json_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return {TOML_TYPE_KEY: "datetime", TOML_VALUE_KEY: value.isoformat()}
    if isinstance(value, date):
        return {TOML_TYPE_KEY: "date", TOML_VALUE_KEY: value.isoformat()}
    if isinstance(value, time):
        return {TOML_TYPE_KEY: "time", TOML_VALUE_KEY: value.isoformat()}
    if isinstance(value, dict):
        encoded_dict = {str(key): encode_json_value(item) for key, item in value.items()}
        if set(encoded_dict) == {TOML_TYPE_KEY, TOML_VALUE_KEY}:
            return {TOML_TYPE_KEY: ESCAPED_DICT_TYPE, TOML_VALUE_KEY: encoded_dict}
        return encoded_dict
    if isinstance(value, (list, tuple)):
        return [encode_json_value(item) for item in value]
    return value


def decode_json_value(value: Any, *, preserve_tag_shape: bool = False) -> Any:
    if isinstance(value, dict):
        if set(value) == {TOML_TYPE_KEY, TOML_VALUE_KEY}:
            type_name = value[TOML_TYPE_KEY]
            encoded = value[TOML_VALUE_KEY]
            if preserve_tag_shape:
                return {key: decode_json_value(item) for key, item in value.items()}
            if type_name == ESCAPED_DICT_TYPE and isinstance(encoded, dict):
                return decode_json_value(encoded, preserve_tag_shape=True)
            try:
                if type_name == "datetime" and isinstance(encoded, str):
                    return datetime.fromisoformat(encoded)
                if type_name == "date" and isinstance(encoded, str):
                    return date.fromisoformat(encoded)
                if type_name == "time" and isinstance(encoded, str):
                    return time.fromisoformat(encoded)
            except ValueError:
                pass
        return {key: decode_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_json_value(item) for item in value]
    return value


def canonical_json_bytes(value: Any) -> bytes:
    return (json.dumps(encode_json_value(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def validate_name(value: str, *, label: str) -> str:
    if value != value.strip():
        raise StoreError(tr("{label}: leading or trailing whitespace is not allowed", label=label))
    if not value:
        raise StoreError(tr("{label}: the value must not be empty", label=label))
    if len(value) > 256:
        raise StoreError(tr("{label}: the value is too long (256 characters at most)", label=label))
    if any(ord(ch) < 32 or ch == "\x7f" for ch in value):
        raise StoreError(tr("{label}: control characters are not allowed", label=label))
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StoreError(
            tr(
                "{label}: the value has characters that cannot be encoded as UTF-8",
                label=label,
            )
        ) from exc
    return value


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in normalized)
    slug = re.sub(r"[-_]{2,}", "-", slug).strip("-. _")
    return slug[:48] or "account"


def is_automatic_backup(backup_id: str) -> bool:
    """True for a backup modal-multi-account-manager made on its own before changing the config, false for a manual one."""

    parts = backup_id.removesuffix(".mcbackup").split("-", 2)
    return len(parts) == 3 and parts[2].startswith("before-")


def automatic_backup_limit() -> int | None:
    """How many automatic backups to keep: ``MODAL_MULTI_ACCOUNT_MANAGER_BACKUP_KEEP`` (a number or ``all``), 20 by default."""

    source, raw = environment_option(BACKUP_KEEP_ENV)
    raw = raw.strip().lower()
    if not raw:
        return DEFAULT_BACKUP_KEEP
    if raw == "all":
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise StoreError(tr("{env} must be a positive number or 'all', not {value!r}", env=source, value=raw))
    return int(raw)


def fingerprint(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def auth_type(section: dict[str, Any]) -> str:
    for kind, keys in AUTH_METHODS.items():
        if any(section.get(key) for key in keys):
            return kind
    return "settings-only"


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.accounts_dir = root / "accounts"
        self.backups_dir = root / "backups"
        self.index_path = root / "accounts-index.json"
        self.key_path = root / "encryption.key"
        # Older releases must acquire the same lock when opening this store.
        self.lock_path = root / "modal-cockpit.lock"
        self.cipher = LocalCipher(self.key_path)

    def ensure_layout(self) -> None:
        ensure_private_dir(self.root)
        ensure_private_dir(self.accounts_dir)
        ensure_private_dir(self.backups_dir)

    def lock(self):
        self.ensure_layout()
        return exclusive_lock(self.lock_path)

    def _empty_index(self) -> dict[str, Any]:
        return {"version": INDEX_VERSION, "current_account": None, "accounts": {}}

    def load_index(self) -> dict[str, Any]:
        if not self.index_path.exists():
            return self._empty_index()
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StoreError(
                tr(
                    "failed to read the account index {index_path}: {exc}",
                    index_path=self.index_path,
                    exc=exc,
                )
            ) from exc
        if not isinstance(data, dict) or data.get("version") != INDEX_VERSION or not isinstance(data.get("accounts"), dict):
            raise StoreError(
                tr(
                    "the account index {index_path} is damaged or has an unsupported version",
                    index_path=self.index_path,
                )
            )
        for alias, meta in data["accounts"].items():
            if not isinstance(alias, str) or not isinstance(meta, dict) or not isinstance(meta.get("modal_profile"), str) or not isinstance(meta.get("file"), str):
                raise StoreError(
                    tr(
                        "the account index {index_path} has damaged metadata",
                        index_path=self.index_path,
                    )
                )
        data.setdefault("current_account", None)
        return data

    def save_index(self, index: dict[str, Any]) -> None:
        self.ensure_layout()
        write_text_atomic(
            self.index_path,
            json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )

    def account_file_name(self, alias: str) -> str:
        digest = hashlib.sha256(alias.encode("utf-8")).hexdigest()[:24]
        return f"{slugify(alias)}-{digest}.json.enc"

    def account_path(self, alias: str) -> Path:
        return self.accounts_dir / self.account_file_name(alias)

    def list_metadata(self) -> dict[str, dict[str, Any]]:
        return copy.deepcopy(self.load_index()["accounts"])

    def find_alias_by_profile(self, modal_profile: str) -> str | None:
        for alias, meta in self.load_index()["accounts"].items():
            if meta.get("modal_profile") == modal_profile:
                return alias
        return None

    def _validate_unique_profile(self, alias: str, modal_profile: str) -> None:
        existing = self.find_alias_by_profile(modal_profile)
        if existing is not None and existing != alias:
            raise StoreError(
                tr(
                    "Modal profile {modal_profile!r} is already bound to account {existing!r}; duplicate "
                    "aliases are not supported",
                    modal_profile=modal_profile,
                    existing=existing,
                )
            )

    def save_account(
        self,
        alias: str,
        modal_profile: str,
        section: dict[str, Any],
        *,
        mark_switched: bool = False,
        keep_identity: bool = True,
    ) -> dict[str, Any]:
        """Encrypt and store a profile section.

        The workspace recorded by an online check stays with the alias when credentials are picked
        up automatically, so a token of another workspace is noticed. Commands that set credentials
        on purpose pass ``keep_identity=False``.
        """

        alias = validate_name(alias, label=tr("account name"))
        modal_profile = validate_name(modal_profile, label=tr("Modal profile name"))
        if not isinstance(section, dict):
            raise StoreError(tr("the profile section must be an object"))
        self.ensure_layout()
        self._validate_unique_profile(alias, modal_profile)

        index = self.load_index()
        now = utc_now()
        previous_payload: dict[str, Any] = {}
        previous_meta = index["accounts"].get(alias, {})
        account_path = self.account_path(alias)
        if account_path.exists():
            previous_payload = self.load_account(alias)

        created_at = previous_payload.get("created_at") or previous_meta.get("created_at") or now
        last_switched_at = previous_payload.get("last_switched_at") or previous_meta.get("last_switched_at")
        if mark_switched:
            last_switched_at = now
        payload = {
            "schema_version": 2,
            "alias": alias,
            "modal_profile": modal_profile,
            "section": copy.deepcopy(section),
            "created_at": created_at,
            "updated_at": now,
            "last_switched_at": last_switched_at,
        }
        envelope = self.cipher.encrypt(ACCOUNT_KIND, canonical_json_bytes(payload))
        write_text_atomic(account_path, envelope, mode=0o600)

        metadata = {
            "file": account_path.name,
            "modal_profile": modal_profile,
            "created_at": created_at,
            "updated_at": now,
            "last_switched_at": last_switched_at,
            "token_id_sha256": fingerprint(section.get("token_id")),
            "auth_type": auth_type(section),
        }
        if keep_identity:
            metadata.update({key: previous_meta[key] for key in IDENTITY_FIELDS if key in previous_meta})
        index["accounts"][alias] = metadata
        self.save_index(index)
        return copy.deepcopy(metadata)

    def load_account(self, alias: str) -> dict[str, Any]:
        alias = validate_name(alias, label=tr("account name"))
        path = self.account_path(alias)
        if not path.exists():
            raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
        try:
            plaintext = self.cipher.decrypt(path.read_text(encoding="utf-8"), expected_kind=ACCOUNT_KIND)
            payload = decode_json_value(json.loads(plaintext.decode("utf-8")))
        except CryptoError:
            raise
        except Exception as exc:
            raise StoreError(tr("failed to parse encrypted account {alias!r}", alias=alias)) from exc
        if not isinstance(payload, dict) or payload.get("schema_version") not in (1, 2):
            raise StoreError(tr("encrypted account {alias!r} has an unsupported version", alias=alias))
        if (
            payload.get("alias") != alias
            or not isinstance(payload.get("modal_profile"), str)
            or not payload.get("modal_profile")
            or not isinstance(payload.get("section"), dict)
        ):
            raise StoreError(tr("encrypted account {alias!r} is damaged", alias=alias))
        return payload

    def delete_account(self, alias: str) -> None:
        alias = validate_name(alias, label=tr("account name"))
        index = self.load_index()
        if alias not in index["accounts"]:
            raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
        del index["accounts"][alias]
        if index.get("current_account") == alias:
            index["current_account"] = None
        self.save_index(index)
        self.account_path(alias).unlink(missing_ok=True)

    def set_current_account(self, alias: str | None) -> None:
        index = self.load_index()
        if alias is not None and alias not in index["accounts"]:
            raise StoreError(tr("account {alias!r} not found in modal-multi-account-manager", alias=alias))
        index["current_account"] = alias
        self.save_index(index)

    def create_backup(self, config_path: Path, text: str, *, reason: str, automatic: bool = True) -> str:
        """Store an encrypted copy of the config.

        Automatic backups, made before modal-multi-account-manager changes the config, are limited in number: the
        oldest ones beyond the limit are deleted, because each holds the credentials of its time.
        Manual backups are never deleted automatically.
        """

        limit = automatic_backup_limit() if automatic else None
        self.ensure_layout()
        now = utc_now()
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        payload = {
            "schema_version": 1,
            "created_at": now,
            "reason": reason,
            "source_path": str(config_path),
            "sha256": digest,
            "encoding": "utf-8",
            "text": text,
        }
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        safe_reason = slugify(reason)[:32]
        if automatic != safe_reason.startswith("before-"):
            # The name tells the two kinds apart, whatever reason text the caller chose.
            safe_reason = (("before-" if automatic else "manual-") + safe_reason)[:39]
        backup_id = f"{stamp}-{digest[:12]}-{safe_reason}.mcbackup"
        path = self.backups_dir / backup_id
        envelope = self.cipher.encrypt(BACKUP_KIND, canonical_json_bytes(payload))
        write_text_atomic(path, envelope, mode=0o600)
        if limit is not None:
            automatic_backups = sorted(
                item for item in self.backups_dir.glob("*.mcbackup") if item.is_file() and is_automatic_backup(item.name)
            )
            for old in automatic_backups[:-limit]:
                old.unlink()
        return backup_id

    def read_backup(self, backup_id: str) -> dict[str, Any]:
        if backup_id != Path(backup_id).name or not backup_id.endswith(".mcbackup"):
            raise StoreError(tr("invalid backup identifier"))
        path = self.backups_dir / backup_id
        if not path.exists():
            raise StoreError(tr("backup {backup_id!r} not found", backup_id=backup_id))
        try:
            plaintext = self.cipher.decrypt(path.read_text(encoding="utf-8"), expected_kind=BACKUP_KIND)
            payload = json.loads(plaintext.decode("utf-8"))
        except CryptoError:
            raise
        except Exception as exc:
            raise StoreError(tr("backup {backup_id!r} is damaged", backup_id=backup_id)) from exc
        if (
            not isinstance(payload, dict)
            or payload.get("schema_version") != 1
            or not isinstance(payload.get("text"), str)
            or not isinstance(payload.get("sha256"), str)
            or not isinstance(payload.get("source_path"), str)
        ):
            raise StoreError(tr("backup {backup_id!r} has the wrong format", backup_id=backup_id))
        actual = hashlib.sha256(payload["text"].encode("utf-8")).hexdigest()
        if actual != payload["sha256"]:
            raise StoreError(tr("backup {backup_id!r} failed the SHA-256 check", backup_id=backup_id))
        return payload

    def prune_backups(self, keep: int) -> list[str]:
        """Delete the oldest encrypted config backups, keeping the newest ``keep`` files."""

        if keep < 0:
            raise StoreError(tr("the number of backups to keep cannot be negative"))
        self.ensure_layout()
        backups = sorted(path for path in self.backups_dir.glob("*.mcbackup") if path.is_file())
        doomed = backups[: max(0, len(backups) - keep)]
        for path in doomed:
            path.unlink()
        return [path.name for path in doomed]

    def list_backups(self) -> list[dict[str, Any]]:
        self.ensure_layout()
        result: list[dict[str, Any]] = []
        for path in sorted(self.backups_dir.glob("*.mcbackup")):
            try:
                payload = self.read_backup(path.name)
                result.append(
                    {
                        "id": path.name,
                        "created_at": payload.get("created_at"),
                        "reason": payload.get("reason"),
                        "source_path": payload.get("source_path"),
                        "sha256": payload.get("sha256"),
                    }
                )
            except (CryptoError, StoreError, OSError) as exc:
                result.append({"id": path.name, "error": str(exc)})
        return result
