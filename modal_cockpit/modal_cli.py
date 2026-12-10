from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from typing import Any, Protocol

from .errors import ExternalCommandError
from .i18n import tr
from .store import validate_name

MINIMUM_VERSION = (1, 6, 0)


class AccountContext(Protocol):
    """What the Modal CLI runner needs to know about a managed account."""

    def ensure_profile_present(self, alias: str) -> bool: ...

    def build_exec_environment(self, alias: str, *, keep_credential_env: bool = False) -> dict[str, str]: ...

    def account_secrets(self, alias: str) -> list[str]: ...


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class ModalCli:
    """Runs the external Modal CLI for a managed account.

    Every assumption about Modal CLI commands, flags and output formats lives in this class, so a
    change in a Modal release has one place to break and one place to fix.
    """

    def __init__(self, accounts: AccountContext):
        self.accounts = accounts

    @staticmethod
    def executable() -> str | None:
        return shutil.which("modal")

    @staticmethod
    def read_version(modal_path: str) -> tuple[int, int, int] | None:
        completed = subprocess.run(
            [modal_path, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", completed.stdout + completed.stderr)
        if match and completed.returncode == 0:
            major, minor, patch = (int(part) for part in match.groups())
            return major, minor, patch
        return None

    def token_new(self, modal_path: str, env: dict[str, str], alias: str, *, expires_in: str | None = None) -> int:
        command = [modal_path, "token", "new", "--no-activate"]
        if expires_in:
            command.extend(["--expires-in", expires_in])
        return self.run_streaming_redacted(command, env, alias)

    @staticmethod
    def redact(text: str) -> str:
        return re.sub(r"\b(?:ak|as)-[A-Za-z0-9_-]+\b", "[redacted]", text)

    def redact_for_alias(self, text: str, alias: str) -> str:
        redacted = self.redact(text)
        for secret in self.accounts.account_secrets(alias):
            redacted = redacted.replace(secret, "[redacted]")
        return redacted

    def _redact_bytes_for_alias(self, data: bytes, alias: str) -> bytes:
        return self.redact_for_alias(data.decode("utf-8", errors="replace"), alias).encode("utf-8")

    def run_streaming_redacted(self, command: list[str], env: dict[str, str], alias: str) -> int:
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert process.stdout is not None
        pending = b""
        try:
            while True:
                chunk = process.stdout.read1(4096)
                if not chunk:
                    break
                pending += chunk
                cut = max(pending.rfind(separator) for separator in (b"\n", b"\r", b" ", b"\t"))
                if cut < 0 and len(pending) <= 1 << 20:
                    continue
                cut = len(pending) if cut < 0 else cut + 1
                emit, pending = pending[:cut], pending[cut:]
                _write_all(2, self._redact_bytes_for_alias(emit, alias))
            if pending:
                _write_all(2, self._redact_bytes_for_alias(pending, alias))
            return process.wait()
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise
        finally:
            process.stdout.close()

    @staticmethod
    def environment_args(environment: str | None) -> list[str]:
        return ["-e", environment] if environment else []

    @staticmethod
    def decode_ls_path(value: str) -> str:
        try:
            return value.encode("utf-8").decode("unicode_escape")
        except UnicodeError as exc:
            raise ExternalCommandError(
                tr(
                    "modal volume ls returned an incorrectly escaped filename",
                )
            ) from exc

    def run(
        self,
        alias: str,
        args: Sequence[str],
        *,
        capture_output: bool = False,
    ) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
        self.accounts.ensure_profile_present(alias)
        modal = self.executable()
        if modal is None:
            raise ExternalCommandError(
                tr(
                    "Modal CLI not found in PATH; install modal before running transfer",
                )
            )
        env = self.accounts.build_exec_environment(alias)
        command = [modal, *args]
        try:
            if capture_output:
                completed = subprocess.run(
                    command,
                    env=env,
                    check=False,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            else:
                returncode = self.run_streaming_redacted(command, env, alias)
                completed = subprocess.CompletedProcess(command, returncode, stdout="", stderr="")
        except OSError as exc:
            raise ExternalCommandError(
                tr(
                    "failed to run Modal CLI {modal!r}: {exc}",
                    modal=modal,
                    exc=exc,
                )
            ) from exc
        if completed.returncode != 0:
            operation = " ".join(args[:2]) or "command"
            detail = ""
            if capture_output:
                combined = self.redact_for_alias((completed.stderr or "") + "\n" + (completed.stdout or ""), alias).strip()
                if combined:
                    detail = ": " + combined[-1200:]
            else:
                detail = tr("; the command output is shown above")
            raise ExternalCommandError(
                tr(
                    "modal {operation} exited with code {returncode} for account {alias!r}{detail}",
                    operation=operation,
                    returncode=completed.returncode,
                    alias=alias,
                    detail=detail,
                )
            )
        return completed

    def list_volume_names(self, alias: str, *, environment: str | None = None) -> list[str]:
        completed = self.run(
            alias,
            ["volume", "list", "--json", *self.environment_args(environment)],
            capture_output=True,
        )
        if not (completed.stdout or "").strip():
            raise ExternalCommandError(tr("modal volume list returned empty stdout"))
        try:
            rows = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ExternalCommandError(tr("modal volume list returned invalid JSON")) from exc
        if not isinstance(rows, list):
            raise ExternalCommandError(tr("modal volume list returned an unexpected JSON format"))
        names: list[str] = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise ExternalCommandError(tr("modal volume list returned an unexpected JSON row"))
            names.append(row["name"])
        return sorted(names)

    def list_volume_entries(
        self,
        alias: str,
        volume: str,
        *,
        path: str = "/",
        environment: str | None = None,
    ) -> list[dict[str, Any]]:
        volume = validate_name(volume, label=tr("Modal volume name"))
        completed = self.run(
            alias,
            ["volume", "ls", "--json", *self.environment_args(environment), volume, path],
            capture_output=True,
        )
        if not (completed.stdout or "").strip():
            raise ExternalCommandError(tr("modal volume ls returned empty stdout"))
        try:
            rows = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ExternalCommandError(tr("modal volume ls returned invalid JSON")) from exc
        if not isinstance(rows, list):
            raise ExternalCommandError(tr("modal volume ls returned an unexpected JSON format"))
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("filename"), str) or not isinstance(row.get("type"), str):
                raise ExternalCommandError(tr("modal volume ls returned an unexpected JSON row"))
        return rows

    def create_volume(self, alias: str, volume: str, *, environment: str | None = None) -> None:
        volume = validate_name(volume, label=tr("Modal volume name"))
        self.run(alias, ["volume", "create", *self.environment_args(environment), volume], capture_output=True)
