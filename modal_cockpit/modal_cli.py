from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import IO, Any, Protocol

from .errors import ExternalCommandError
from .i18n import tr

MINIMUM_VERSION = (1, 6, 0)


class AccountContext(Protocol):
    """What the Modal CLI runner needs to know about a managed account."""

    def ensure_profile_present(self, alias: str) -> bool: ...

    def build_exec_environment(self, alias: str, *, keep_credential_env: bool = False) -> dict[str, str]: ...

    def account_secrets(self, alias: str) -> list[str]: ...

    def account_profile(self, alias: str) -> str: ...

    def account_token(self, alias: str) -> tuple[str, str] | None: ...


@dataclass(frozen=True)
class TokenInfo:
    """What Modal says about the credentials of an account."""

    workspace: str | None
    workspace_id: str | None
    expires_at: datetime | None


def parse_token_info(text: str) -> TokenInfo:
    """Read the output of ``modal token info``. Lines that are missing or unreadable become None."""

    workspace = re.search(r"^\s*Workspace:\s*(.+?)\s*(?:\((\S+)\))?\s*$", text, re.MULTILINE)
    expires = re.search(r"^\s*Expires at:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text, re.MULTILINE)
    expires_at = None
    if expires:
        try:
            # Modal prints the time in the zone of this computer.
            expires_at = datetime.strptime(expires.group(1), "%Y-%m-%d %H:%M:%S").astimezone(UTC)
        except ValueError:
            expires_at = None
    return TokenInfo(
        workspace=workspace.group(1) if workspace else None,
        workspace_id=workspace.group(2) if workspace else None,
        expires_at=expires_at,
    )


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def relay_redacted(stream: IO[bytes], redact: Callable[[bytes], bytes]) -> None:
    """Copy a child's output to stderr as it arrives, never splitting a secret across two writes."""

    pending = b""
    while True:
        chunk = stream.read1(4096)  # type: ignore[attr-defined]
        if not chunk:
            break
        pending += chunk
        cut = max(pending.rfind(separator) for separator in (b"\n", b"\r", b" ", b"\t"))
        if cut < 0 and len(pending) <= 1 << 20:
            continue
        cut = len(pending) if cut < 0 else cut + 1
        emit, pending = pending[:cut], pending[cut:]
        _write_all(2, redact(emit))
    if pending:
        _write_all(2, redact(pending))


def stop_process(process: subprocess.Popen[Any]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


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

    def token_info(self, alias: str, *, timeout: float = 30.0) -> TokenInfo:
        """Ask Modal whether the account's credentials work and which workspace they belong to."""

        modal = self.executable()
        if modal is None:
            raise ExternalCommandError(tr("Modal CLI not found in PATH; install modal first"))
        try:
            completed = subprocess.run(
                [modal, "token", "info"],
                env=self.accounts.build_exec_environment(alias),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ExternalCommandError(
                tr("modal token info did not answer within {seconds:.0f} seconds", seconds=timeout)
            ) from exc
        except OSError as exc:
            raise ExternalCommandError(tr("failed to run Modal CLI {modal!r}: {exc}", modal=modal, exc=exc)) from exc
        if completed.returncode != 0:
            detail = self.redact_for_alias((completed.stderr or "") + "\n" + (completed.stdout or ""), alias).strip()
            raise ExternalCommandError(
                tr(
                    "Modal did not accept the credentials of account {alias!r} or could not be reached: {detail}",
                    alias=alias,
                    detail=detail[-600:] or tr("modal token info exited with code {returncode}", returncode=completed.returncode),
                )
            )
        return parse_token_info(completed.stdout or "")

    def token_new(self, modal_path: str, env: dict[str, str], alias: str, *, expires_in: str | None = None) -> int:
        command = [modal_path, "token", "new", "--no-activate"]
        if expires_in:
            command.extend(["--expires-in", expires_in])
        return self.run_streaming_redacted(command, env, alias)

    @staticmethod
    def redact(text: str) -> str:
        return re.sub(r"\b(?:ak|as)-[A-Za-z0-9_-]+\b", "[redacted]", text)

    def redact_for_alias(self, text: str, alias: str, extra_secrets: Sequence[str] = ()) -> str:
        redacted = self.redact(text)
        for secret in (*self.accounts.account_secrets(alias), *extra_secrets):
            redacted = redacted.replace(secret, "[redacted]")
        return redacted

    def _redact_bytes_for_alias(self, data: bytes, alias: str) -> bytes:
        return self.redact_for_alias(data.decode("utf-8", errors="replace"), alias).encode("utf-8")

    def run_streaming_redacted(self, command: list[str], env: dict[str, str], alias: str) -> int:
        process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert process.stdout is not None
        try:
            relay_redacted(process.stdout, lambda data: self._redact_bytes_for_alias(data, alias))
            return process.wait()
        except BaseException:
            stop_process(process)
            raise
        finally:
            process.stdout.close()

    @staticmethod
    def environment_args(environment: str | None) -> list[str]:
        return ["-e", environment] if environment else []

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
tr("Modal CLI not found in PATH; install modal first")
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

    def json_rows(self, alias: str, args: Sequence[str]) -> list[dict[str, Any]]:
        """Run a Modal CLI listing command with ``--json`` and return its rows."""

        completed = self.run(alias, [*args, "--json"], capture_output=True)
        command = " ".join(args[:2])
        try:
            rows = json.loads(completed.stdout or "")
        except json.JSONDecodeError as exc:
            raise ExternalCommandError(tr("modal {command} returned invalid JSON", command=command)) from exc
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ExternalCommandError(tr("modal {command} returned an unexpected JSON format", command=command))
        return rows
