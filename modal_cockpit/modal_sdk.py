from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ExternalCommandError
from .i18n import tr
from .modal_cli import ModalCli, relay_redacted, stop_process

PYTHON_ENV = "MODAL_COCKPIT_MODAL_PYTHON"
PROTOCOL = 1
SCRIPTS = Path(__file__).parent / "sdk"


@dataclass(frozen=True)
class RemoteFile:
    size: int
    mtime: int


@dataclass
class Inventory:
    """Everything in one volume, from a single recursive listing."""

    files: dict[str, RemoteFile] = field(default_factory=dict)
    directories: set[str] = field(default_factory=set)
    other: dict[str, str] = field(default_factory=dict)
    fs_version: int | None = None

    @property
    def bytes(self) -> int:
        return sum(item.size for item in self.files.values())


def interpreter_of(executable: str) -> str | None:
    """Python interpreter named by the shebang of a console script such as ``modal``."""

    try:
        with open(os.path.realpath(executable), "rb") as handle:
            head = handle.read(4096).decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if not head or not head[0].startswith("#!"):
        return None
    try:
        parts = shlex.split(head[0][2:].strip())
    except ValueError:
        return None
    if not parts:
        return None
    if os.path.basename(parts[0]) == "env":
        names = [part for part in parts[1:] if not part.startswith("-") and "=" not in part]
        return shutil.which(names[0]) if names else None
    if os.path.basename(parts[0]) in ("sh", "bash") and len(head) > 1:
        # pip writes `'''exec' "/long/path/python" "$0" "$@"` when the interpreter path does not fit a shebang.
        match = re.match(r"""^'''exec' "?([^" ]+)"? """, head[1])
        return match.group(1) if match else None
    return parts[0]


class ModalSdk:
    """Runs the scripts in ``modal_cockpit/sdk`` under the Python interpreter of the installed Modal CLI.

    One process serves one account and one operation: the process gets the same pinned environment as
    ``exec``, so credentials are read by Modal itself and two accounts never share a process.
    """

    def __init__(self, cli: ModalCli):
        self.cli = cli
        self._python: str | None = None

    def python(self) -> str:
        if self._python is None:
            override = os.environ.get(PYTHON_ENV, "").strip()
            if override:
                self._python = override
            else:
                executable = ModalCli.executable()
                if executable is None:
                    raise ExternalCommandError(tr("Modal CLI not found in PATH; install modal first"))
                found = interpreter_of(executable)
                if found is None or not os.path.exists(found):
                    raise ExternalCommandError(
                        tr(
                            "cannot find the Python interpreter of the Modal CLI {executable!r}; set {env} to a "
                            "Python that can import modal",
                            executable=executable,
                            env=PYTHON_ENV,
                        )
                    )
                self._python = found
        return self._python

    def call(
        self,
        alias: str,
        request: dict[str, Any],
        *,
        script: str = "volume_worker.py",
        on_event: Callable[[dict[str, Any]], None] | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Run one operation for ``alias`` and return its result; progress lines go to ``on_event``."""

        self.cli.accounts.ensure_profile_present(alias)
        python = self.python()
        env = self.cli.accounts.build_exec_environment(alias)
        operation = str(request.get("op"))

        def redact(text: str) -> str:
            return self.cli.redact_for_alias(text, alias, extra_secrets)

        try:
            process = subprocess.Popen(
                [python, str(SCRIPTS / script)],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise ExternalCommandError(
                tr("failed to run the Modal SDK with {python!r}: {exc}", python=python, exc=exc)
            ) from exc
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None
        relay = threading.Thread(
            target=relay_redacted,
            args=(process.stderr, lambda data: redact(data.decode("utf-8", errors="replace")).encode("utf-8")),
            daemon=True,
        )
        relay.start()
        outcome: dict[str, Any] | None = None
        try:
            try:
                process.stdin.write(json.dumps(request, ensure_ascii=True).encode("ascii"))
                process.stdin.close()
            except BrokenPipeError:
                pass
            for line in process.stdout:
                try:
                    event = json.loads(line)
                    kind = event["type"]
                except (ValueError, KeyError, TypeError) as exc:
                    raise ExternalCommandError(
                        tr("the Modal SDK helper returned malformed output during {operation}", operation=operation)
                    ) from exc
                if kind in ("result", "error"):
                    outcome = event
                elif on_event is not None:
                    on_event(event)
            returncode = process.wait()
        except BaseException:
            stop_process(process)
            raise
        finally:
            process.stdout.close()
            relay.join(timeout=5)
            process.stderr.close()
        if outcome is not None and outcome["type"] == "result" and returncode == 0 and isinstance(outcome.get("data"), dict):
            return outcome["data"]
        if outcome is not None and outcome["type"] == "error":
            detail = redact(f"{outcome.get('error') or 'error'}: {outcome.get('message') or ''}").strip()[-1200:]
        else:
            detail = tr("the helper exited with code {returncode} without a result", returncode=returncode)
        raise ExternalCommandError(
            tr(
                "Modal SDK operation {operation} failed for account {alias!r}: {detail}",
                operation=operation,
                alias=alias,
                detail=detail,
            )
        )

    def info(self, alias: str) -> dict[str, Any]:
        return self.call(alias, {"op": "info"})

    def list_volume_names(self, alias: str, *, environment: str | None = None) -> list[str]:
        names = self.call(alias, {"op": "list_volumes", "environment": environment}).get("volumes")
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ExternalCommandError(tr("the Modal SDK helper returned malformed output during {operation}", operation="list_volumes"))
        return sorted(names)

    def inventory(self, alias: str, volume: str, *, environment: str | None = None) -> Inventory:
        inventory = Inventory()

        def collect(event: dict[str, Any]) -> None:
            if event.get("type") != "entries":
                return
            for item in event["items"]:
                path, kind = item["path"], item["type"]
                if kind == "file":
                    inventory.files[path] = RemoteFile(size=int(item["size"]), mtime=int(item["mtime"]))
                elif kind == "dir":
                    inventory.directories.add(path)
                else:
                    inventory.other[path] = str(kind)

        try:
            result = self.call(alias, {"op": "inventory", "volume": volume, "environment": environment}, on_event=collect)
        except (KeyError, TypeError, ValueError) as exc:
            raise ExternalCommandError(
                tr("the Modal SDK helper returned malformed output during {operation}", operation="inventory")
            ) from exc
        if result.get("entries") != len(inventory.files) + len(inventory.directories) + len(inventory.other):
            raise ExternalCommandError(
                tr("the Modal SDK helper returned malformed output during {operation}", operation="inventory")
            )
        version = result.get("fs_version")
        inventory.fs_version = version if isinstance(version, int) else None
        return inventory

    def create_volume(self, alias: str, volume: str, *, environment: str | None = None, fs_version: int | None = None) -> None:
        self.call(alias, {"op": "create_volume", "volume": volume, "environment": environment, "fs_version": fs_version})

    def _per_file(
        self,
        alias: str,
        request: dict[str, Any],
        on_progress: Callable[[int], None] | None,
    ) -> dict[int, tuple[int, str]]:
        done: dict[int, tuple[int, str]] = {}

        def collect(event: dict[str, Any]) -> None:
            if event.get("type") == "file":
                done[int(event["index"])] = (int(event["size"]), str(event["sha256"]))
            elif event.get("type") == "progress" and on_progress is not None:
                on_progress(int(event["bytes"]))

        try:
            self.call(alias, request, on_event=collect)
        except (KeyError, TypeError, ValueError) as exc:
            raise ExternalCommandError(
                tr("the Modal SDK helper returned malformed output during {operation}", operation=request["op"])
            ) from exc
        if sorted(done) != list(range(len(request["files"]))):
            raise ExternalCommandError(
                tr("the Modal SDK helper returned malformed output during {operation}", operation=request["op"])
            )
        return done

    def download(
        self,
        alias: str,
        volume: str,
        files: Sequence[tuple[str, Path]],
        *,
        environment: str | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[tuple[int, str]]:
        """Download ``(remote path, local file)`` pairs; returns the size and SHA-256 of each downloaded file."""

        request = {
            "op": "download",
            "volume": volume,
            "environment": environment,
            "files": [{"path": path, "local": str(local)} for path, local in files],
        }
        done = self._per_file(alias, request, on_progress)
        return [done[index] for index in range(len(files))]

    def hash(
        self,
        alias: str,
        volume: str,
        paths: Sequence[str],
        *,
        environment: str | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[tuple[int, str]]:
        """Read files back from a volume without storing them; returns the size and SHA-256 of each."""

        request = {"op": "hash", "volume": volume, "environment": environment, "files": [{"path": path} for path in paths]}
        done = self._per_file(alias, request, on_progress)
        return [done[index] for index in range(len(paths))]

    def upload(
        self,
        alias: str,
        volume: str,
        files: Sequence[tuple[str, Path]],
        *,
        environment: str | None = None,
        force: bool = False,
    ) -> None:
        request = {
            "op": "upload",
            "volume": volume,
            "environment": environment,
            "force": force,
            "files": [{"path": path, "local": str(local)} for path, local in files],
        }
        self.call(alias, request)
