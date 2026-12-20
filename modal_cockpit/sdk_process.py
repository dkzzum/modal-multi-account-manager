"""JSON-lines transport for one Modal helper pinned to one account."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .errors import ExternalCommandError
from .i18n import tr
from .modal_cli import relay_redacted, stop_process


class SdkProcess:
    """One outstanding request at a time. Never replay a request after a broken pipe."""

    def __init__(
        self, python: str, script: Path, alias: str, env: dict[str, str],
        redact: Callable[[str], str], *, persistent: bool,
    ):
        self.alias = alias
        self.redact = redact
        self.persistent = persistent
        self.sequence = 0
        try:
            self.process = subprocess.Popen(
                [python, str(script)], env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise ExternalCommandError(
                tr("failed to run the Modal SDK with {python!r}: {exc}", python=python, exc=exc)
            ) from exc
        self.relay = threading.Thread(
            target=relay_redacted,
            args=(self.process.stderr, lambda data: redact(data.decode("utf-8", errors="replace")).encode("utf-8")),
            daemon=True,
        )
        self.relay.start()

    def stop(self) -> None:
        stop_process(self.process)

    def close(self) -> None:
        process = self.process
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        try:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.stop()
        except BaseException:
            self.stop()
            raise
        finally:
            process.stdout.close()
            self.relay.join(timeout=5)
            process.stderr.close()

    def request(
        self, request: dict[str, Any], on_event: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any]:
        process = self.process
        assert process.stdin is not None and process.stdout is not None
        operation = str(request.get("op"))
        self.sequence += 1
        if self.persistent:
            request = {**request, "request_id": self.sequence}
        outcome = None
        try:
            try:
                process.stdin.write(json.dumps(request, ensure_ascii=True).encode("ascii") + b"\n")
                process.stdin.flush()
                if not self.persistent:
                    process.stdin.close()
            except BrokenPipeError:
                pass  # Drain the error message, if any.
            for line in process.stdout:
                try:
                    event = json.loads(line)
                    kind = event["type"]
                    if self.persistent and event.get("request_id") != self.sequence:
                        raise ValueError("unexpected request ID")
                except (ValueError, KeyError, TypeError) as exc:
                    raise ExternalCommandError(
                        tr("the Modal SDK helper returned malformed output during {operation}", operation=operation)
                    ) from exc
                if kind in ("result", "error"):
                    outcome = event
                    if self.persistent:
                        break
                elif on_event is not None:
                    on_event(event)
            if self.persistent and outcome is not None:
                returncode = process.poll()
            else:
                returncode = process.wait()
        except BaseException:
            # Stop writes to staging before the caller starts removing files.
            self.stop()
            raise

        if outcome and outcome["type"] == "result" and returncode in (None, 0) and isinstance(outcome.get("data"), dict):
            return outcome["data"]
        if outcome and outcome["type"] == "error":
            detail = self.redact(f"{outcome.get('error') or 'error'}: {outcome.get('message') or ''}").strip()[-1200:]
        else:
            detail = tr("the helper exited with code {returncode} without a result", returncode=returncode)
        raise ExternalCommandError(
            tr(
                "Modal SDK operation {operation} failed for account {alias!r}: {detail}",
                operation=operation, alias=self.alias, detail=detail,
            )
        )
