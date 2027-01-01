"""A stand-in for the ``modal`` package, used by the tests instead of the real SDK.

Volumes live in a JSON file named by ``FAKE_MODAL_STATE``; the account is ``MODAL_PROFILE``, exactly
as modal-multi-account-manager pins it. The file can also order faults (corrupted reads or writes, failing calls)
and every call is appended to ``FAKE_MODAL_LOG``.

State layout::

    {"profiles": {"<profile>": {"volumes": {"<volume>": {"<path>": "text" | {"hex": "..."}}}}},
     "tokens": {"<token id>": "<profile>"},
     "mtimes": {"<profile>:<volume>": {"<path>": 1700000000}},
     "special": {"<profile>:<volume>": [{"path": "link", "type": "SYMLINK"}]},
     "fs_versions": {"<profile>:<volume>": 2},
     "corrupt_downloads": {"<profile>:<volume>": true},
     "corrupt_uploads": {"<profile>:<volume>": true},
     "fail_reads": {"<profile>:<volume>": ["<path>"]},
     "uploads_before_failure": 1,
     "hang_download": true,
     "leak_config": true}

``hang_download`` writes the process id to ``FAKE_MODAL_PID`` after a file is staged and then sleeps;
``leak_config`` makes a listing print the Modal config, credentials included, and fail with it.
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

__version__ = "1.6.4"

DEFAULT_MTIME = 1_700_000_000
_mounts: dict[tuple[str, str], str] = {}


class _NotFoundError(Exception):
    pass


class exception:
    NotFoundError = _NotFoundError


def is_local() -> bool:
    return True


def _state_path() -> Path:
    return Path(os.environ["FAKE_MODAL_STATE"])


def _load() -> dict:
    return json.loads(_state_path().read_text(encoding="utf-8"))


def _save(state: dict) -> None:
    # The other account may be reading its own files while this account uploads a batch.
    tmp = _state_path().with_suffix(".pending")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(_state_path())


def _log(op: str, **fields) -> None:
    path = os.environ.get("FAKE_MODAL_LOG")
    if not path:
        return
    record = {
        "op": op,
        "pid": os.getpid(),
        "profile": os.environ.get("MODAL_PROFILE"),
        "config_path": os.environ.get("MODAL_CONFIG_PATH"),
        "inherited": sorted(
            name
            for name in ("MODAL_ENVIRONMENT", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET", "MODAL_SERVER_URL")
            if os.environ.get(name)
        ),
        **fields,
    }
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _to_bytes(content) -> bytes:
    if isinstance(content, str):
        return content.encode("utf-8")
    return bytes.fromhex(content["hex"])


def _from_bytes(data: bytes):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return {"hex": data.hex()}


class FileEntryType(enum.Enum):
    UNSPECIFIED = 0
    FILE = 1
    DIRECTORY = 2
    SYMLINK = 3
    FIFO = 4
    SOCKET = 5


class FileEntry:
    def __init__(self, path: str, type: FileEntryType, mtime: int, size: int):
        self.path, self.type, self.mtime, self.size = path, type, mtime, size


class Client:
    def __init__(self, profile: str):
        self.profile = profile

    @classmethod
    def from_credentials(cls, token_id: str, token_secret: str) -> Client:
        profile = _load().get("tokens", {}).get(token_id)
        if profile is None or not token_secret:
            # Like a real client error, this names the credentials it was given.
            print(f"fake modal: rejected {token_id} {token_secret}", file=sys.stderr, flush=True)
            raise PermissionError(f"fake modal: unknown token {token_id} {token_secret}")
        _log("client_from_credentials", for_profile=profile)
        return cls(profile)


class Secret:
    def __init__(self, values: dict):
        self.values = dict(values)

    @classmethod
    def from_dict(cls, env_dict: dict | None = None) -> Secret:
        return cls(env_dict or {})


class _Metadata:
    def __init__(self, version: int):
        self.version = version


class _Upload:
    def __init__(self, volume: Volume, force: bool):
        self.volume, self.force, self.files = volume, force, {}

    def put_file(self, local_file, remote_path, mode=None) -> None:
        self.files[str(remote_path).lstrip("/")] = Path(local_file).read_bytes()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if exc_type is None:
            self.volume._write(self.files, force=self.force, op="upload")
        return False


class _VolumeManager:
    def list(self, *, environment_name=None, client=None, **_):
        profile = client.profile if client else os.environ["MODAL_PROFILE"]
        _log("list_volumes", environment=environment_name)
        names = sorted(_load()["profiles"].get(profile, {}).get("volumes", {}))
        return [Volume(name, environment_name, client) for name in names]

    def create(self, name: str, *, version=None, allow_existing=False, environment_name=None, client=None, **_):
        profile = client.profile if client else os.environ["MODAL_PROFILE"]
        state = _load()
        volumes = state["profiles"].setdefault(profile, {"volumes": {}}).setdefault("volumes", {})
        if name in volumes and not allow_existing:
            raise FileExistsError(f"fake modal: volume {name} exists")
        volumes.setdefault(name, {})
        if version:
            state.setdefault("fs_versions", {})[f"{profile}:{name}"] = version
        _save(state)
        _log("create_volume", volume=name, environment=environment_name, fs_version=version)


class Volume:
    objects = _VolumeManager()

    def __init__(self, name: str, environment_name=None, client: Client | None = None):
        self.name = name
        self.environment_name = environment_name
        self.profile = client.profile if client else os.environ["MODAL_PROFILE"]
        self.key = f"{self.profile}:{name}"

    @classmethod
    def from_name(cls, name: str, *, environment_name=None, create_if_missing=False, version=None, client=None, **_):
        return cls(name, environment_name, client)

    def _files(self, state: dict | None = None) -> dict:
        volumes = (state or _load())["profiles"].get(self.profile, {}).get("volumes", {})
        if self.name not in volumes:
            raise _NotFoundError(f"fake modal: volume {self.name} not found in {self.profile}")
        return volumes[self.name]

    def hydrate(self, client=None):
        self._files()
        return self

    @property
    def _metadata(self) -> _Metadata:
        return _Metadata(_load().get("fs_versions", {}).get(self.key, 1))

    def info(self):
        return self

    def listdir(self, path: str, *, recursive: bool = False):
        assert path == "/" and recursive, "fake modal supports only a recursive listing of the root"
        state = _load()
        files = self._files(state)
        mtimes = state.get("mtimes", {}).get(self.key, {})
        _log("listdir", volume=self.name, environment=self.environment_name)
        if state.get("leak_config"):
            config = Path(os.environ["MODAL_CONFIG_PATH"]).read_text(encoding="utf-8")
            print(config, file=sys.stderr, flush=True)
            raise RuntimeError(config)
        directories = sorted({"/".join(name.split("/")[:depth]) for name in files for depth in range(1, name.count("/") + 1)})
        directories = sorted(set(directories) | set(state.get("directories", {}).get(self.key, [])))
        entries = [FileEntry(name, FileEntryType.DIRECTORY, DEFAULT_MTIME, 0) for name in directories]
        entries += [
            FileEntry(name, FileEntryType.FILE, mtimes.get(name, DEFAULT_MTIME), len(_to_bytes(content)))
            for name, content in files.items()
        ]
        entries += [
            FileEntry(item["path"], FileEntryType[item["type"]], DEFAULT_MTIME, 0)
            for item in state.get("special", {}).get(self.key, [])
        ]
        return entries

    def _read(self, path: str) -> bytes:
        state = _load()
        files = self._files(state)
        if path in state.get("fail_reads", {}).get(self.key, []):
            raise RuntimeError("fake modal: injected read failure")
        if path not in files:
            raise FileNotFoundError(path)
        data = _to_bytes(files[path])
        if state.get("corrupt_downloads", {}).get(self.key):
            data += b"corruption"
        return data

    def read_file(self, path: str):
        _log("read_file", account=self.profile, volume=self.name, path=path, environment=self.environment_name)
        data = self._read(path)
        for start in range(0, len(data), 7):
            yield data[start : start + 7]

    def read_file_into_fileobj(self, path: str, fileobj, progress_cb=None) -> int:
        _log("download", volume=self.name, path=path, environment=self.environment_name)
        data = self._read(path)
        fileobj.write(data)
        fileobj.flush()
        if progress_cb is not None:
            progress_cb(advance=len(data))
        hang = _load().get("hang_download")
        if hang is True or hang == path:
            Path(os.environ["FAKE_MODAL_PID"]).write_text(str(os.getpid()), encoding="utf-8")
            time.sleep(120)
        return len(data)

    def _write(self, updates: dict[str, bytes], *, force: bool, op: str) -> None:
        state = _load()
        files = self._files(state)
        _log(op, volume=self.name, paths=sorted(updates), force=force, environment=self.environment_name)
        left = state.get("uploads_before_failure")
        if isinstance(left, int):
            state["uploads_before_failure"] = left - 1
            if left <= 0:
                state.pop("uploads_before_failure")
                _save(state)
                raise RuntimeError("fake modal: injected upload failure")
        if not force and set(updates) & set(files):
            raise FileExistsError("fake modal: destination files exist")
        corrupt = state.get("corrupt_uploads", {}).get(self.key)
        for name, data in updates.items():
            files[name] = _from_bytes(data + b"corruption" if corrupt else data)
        _save(state)

    def batch_upload(self, force: bool = False) -> _Upload:
        return _Upload(self, force)

    def commit(self) -> None:
        mount = _mounts[(self.profile, self.name)]
        updates = {
            path.relative_to(mount).as_posix(): path.read_bytes() for path in Path(mount).rglob("*") if path.is_file()
        }
        self._write(updates, force=True, op="commit")
        state = _load()
        directories = state.setdefault("directories", {})
        created = {path.relative_to(mount).as_posix() for path in Path(mount).rglob("*") if path.is_dir()}
        directories[self.key] = sorted(created | set(directories.get(self.key, [])))
        _save(state)


class _Function:
    """Runs the decorated function in this process, the way a container would: with the secrets in
    the environment and the declared volume available under a mount directory."""

    def __init__(self, function, options: dict):
        self.function, self.options = function, options

    def remote_gen(self, *args, **kwargs):
        _log("remote_call", function=self.function.__name__, concurrency=args[0].get("concurrency"),
             secret_keys=sorted(k for s in self.options.get("secrets", []) for k in s.values))
        saved = dict(os.environ)
        mount_dir = tempfile.mkdtemp(prefix="fake-modal-mount-")
        globals_ = self.function.__globals__
        declared = dict(self.options.get("volumes") or {})
        original_mount = globals_.get("MOUNT")
        try:
            for secret in self.options.get("secrets", []):
                os.environ.update({key: value for key, value in secret.values.items() if value is not None})
            for path, volume in declared.items():
                _mounts[(volume.profile, volume.name)] = mount_dir
                if original_mount == path:
                    globals_["MOUNT"] = mount_dir
            yield from self.function(*args, **kwargs)
        finally:
            globals_["MOUNT"] = original_mount
            for volume in declared.values():
                _mounts.pop((volume.profile, volume.name), None)
            shutil.rmtree(mount_dir, ignore_errors=True)
            os.environ.clear()
            os.environ.update(saved)


class App:
    def __init__(self, name: str | None = None):
        self.name = name

    def function(self, **options):
        return lambda function: _Function(function, options)

    @contextlib.contextmanager
    def run(self, *, environment_name=None, **_):
        _log("app_run", app=self.name, environment=environment_name)
        yield self
        _log("app_stop", app=self.name)


@contextlib.contextmanager
def enable_output():
    yield
