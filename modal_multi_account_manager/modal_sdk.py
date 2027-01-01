from __future__ import annotations

import os
import re
import shlex
import shutil
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from .errors import AccountManagerError, ExternalCommandError
from .i18n import tr
from .modal_cli import ModalCli
from .sdk_process import SdkProcess
from .settings import environment_option

PYTHON_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_MODAL_PYTHON"
PROTOCOL = 1
SCRIPTS = Path(__file__).parent / "sdk"
T = TypeVar("T")


def worker_count(workers: int | None, *, remote: bool = False) -> int:
    if workers is None:
        return 16 if remote else 8
    if type(workers) is not int or not 1 <= workers <= 32:
        raise AccountManagerError(tr("--workers must be between 1 and 32"))
    return workers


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
    """Runs the scripts in ``modal_multi_account_manager/sdk`` under the Python interpreter of the installed Modal CLI.

    A session reuses a separate interpreter and SDK client per account for volume operations.
    Remote apps and calls outside a session always get a fresh, one-shot process.
    """

    def __init__(self, cli: ModalCli):
        self.cli = cli
        self._python: str | None = None
        self._workers: ContextVar[dict[str, SdkProcess] | None] = ContextVar("sdk_workers", default=None)

    def python(self) -> str:
        if self._python is None:
            _, override = environment_option(PYTHON_ENV)
            override = override.strip()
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

    @contextmanager
    def session(self) -> Iterator[None]:
        workers: dict[str, SdkProcess] = {}
        token = self._workers.set(workers)
        try:
            yield
        finally:
            self._workers.reset(token)
            with ExitStack() as cleanup:
                for worker in workers.values():
                    cleanup.callback(worker.close)

    @contextmanager
    def background_read(self, alias: str, read: Callable[[], T]) -> Iterator[Future[T]]:
        """Overlap an existing source worker's read with work on the other account only."""

        workers = self._workers.get()
        assert workers is not None and alias in workers
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(copy_context().run, read)
            try:
                yield future
            finally:
                # An interrupted/failed upload must not wait for a long or stuck download.
                if not future.done():
                    workers[alias].stop()

    def _start(self, alias: str, script: str, secrets: Sequence[str], *, persistent: bool) -> SdkProcess:
        self.cli.accounts.ensure_profile_present(alias)
        env = self.cli.accounts.build_exec_environment(alias)
        # The SDK can still hold the original credentials after a concurrent profile update.
        pinned = (*self.cli.accounts.account_secrets(alias), *secrets)
        return SdkProcess(
            self.python(), SCRIPTS / script, alias, env,
            lambda text: self.cli.redact_for_alias(text, alias, pinned), persistent=persistent,
        )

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

        workers = self._workers.get()
        if workers is None or script != "volume_worker.py" or extra_secrets:
            with closing(self._start(alias, script, extra_secrets, persistent=False)) as worker:
                return worker.request(request, on_event)
        if alias not in workers:
            workers[alias] = self._start(alias, script, (), persistent=True)
        return workers[alias].request(request, on_event)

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
                index, size, digest = int(event["index"]), int(event["size"]), event["sha256"]
                if index in done or size < 0 or not re.fullmatch("[0-9a-f]{64}", digest):
                    raise ValueError("invalid file result")
                done[index] = (size, digest)
            elif event.get("type") == "progress" and on_progress is not None:
                on_progress(int(event["bytes"]))

        try:
            result = self.call(alias, request, on_event=collect)
        except (KeyError, TypeError, ValueError) as exc:
            raise ExternalCommandError(
                tr("the Modal SDK helper returned malformed output during {operation}", operation=request["op"])
            ) from exc
        if result.get("files") != len(done) or sorted(done) != list(range(len(request["files"]))):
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
        workers: int | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[tuple[int, str]]:
        """Download ``(remote path, local file)`` pairs; returns the size and SHA-256 of each downloaded file."""

        request = {
            "op": "download",
            "volume": volume,
            "environment": environment,
            "concurrency": worker_count(workers),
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
        workers: int | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[tuple[int, str]]:
        """Read files back from a volume without storing them; returns the size and SHA-256 of each."""

        request = {
            "op": "hash", "volume": volume, "environment": environment,
            "concurrency": worker_count(workers), "files": [{"path": path} for path in paths],
        }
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
