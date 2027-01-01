"""Volume operations through the Modal Python SDK.

modal-multi-account-manager starts this file with the Python interpreter of the installed Modal CLI, in an
environment pinned to one account. Only the standard library and ``modal`` may be imported here.

Protocol: one JSON request per line on stdin, JSON lines on the original stdout. Lines of type
``entries``, ``file`` and ``progress`` report work; each request ends with ``result`` or ``error``.
Everything the SDK prints goes to stderr.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

PROTOCOL = 1
CHUNK = 1024 * 1024
ENTRY_TYPES = {"FILE": "file", "DIRECTORY": "dir", "SYMLINK": "link", "FIFO": "fifo", "SOCKET": "socket"}

_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
os.dup2(2, 1)
_out_lock = threading.Lock()
_request_id = None


def emit(kind: str, **fields) -> None:
    with _out_lock:
        _out.write(json.dumps({"request_id": _request_id, "type": kind, **fields}, ensure_ascii=True) + "\n")
        _out.flush()


class Progress:
    """Reports the number of bytes handled so far, at most once per second."""

    def __init__(self) -> None:
        self.total = 0
        self.reported = 0.0
        self.lock = threading.Lock()

    def add(self, count: int) -> None:
        with self.lock:
            self.total += count
            now = time.monotonic()
            if now - self.reported < 1.0:
                return
            self.reported = now
            total = self.total
        emit("progress", bytes=total)


def open_volume(request: dict):
    import modal

    return modal.Volume.from_name(request["volume"], environment_name=request.get("environment") or None)


def fs_version(volume) -> int | None:
    """VolumeFS version of a volume. Modal has no public accessor, so this is best effort."""

    try:
        volume.hydrate()
        for owner in (volume, getattr(volume, "_sync_original_wrapped", None), getattr(volume, "__wrapped__", None)):
            metadata = getattr(owner, "_metadata", None)
            if metadata is None and hasattr(owner, "_get_metadata"):
                metadata = owner._get_metadata()
            version = getattr(metadata, "version", None)
            if version:
                return int(version)
    except Exception:  # noqa: BLE001 - a missing private attribute must not break a transfer
        return None
    return None


def sha256_file(path: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def op_info(request: dict) -> dict:
    import modal

    return {"protocol": PROTOCOL, "modal_version": modal.__version__, "python": sys.version.split()[0]}


def op_list_volumes(request: dict) -> dict:
    import modal

    names = []
    for volume in modal.Volume.objects.list(environment_name=request.get("environment") or None):
        name = getattr(volume, "name", None) or volume.info().name
        names.append(name)
    return {"volumes": sorted(names)}


def op_inventory(request: dict) -> dict:
    volume = open_volume(request)
    batch: list[dict] = []
    count = 0
    for entry in volume.listdir("/", recursive=True):
        batch.append(
            {
                "path": entry.path,
                "type": ENTRY_TYPES.get(entry.type.name, entry.type.name.lower()),
                "size": int(entry.size),
                "mtime": int(entry.mtime),
            }
        )
        count += 1
        if len(batch) >= 2000:
            emit("entries", items=batch)
            batch = []
    if batch:
        emit("entries", items=batch)
    return {"entries": count, "fs_version": fs_version(volume)}


def op_create_volume(request: dict) -> dict:
    import modal

    modal.Volume.objects.create(
        request["volume"],
        environment_name=request.get("environment") or None,
        version=request.get("fs_version") or None,
    )
    return {"created": request["volume"]}


def for_each_file(request: dict, work) -> dict:
    """Run ``work(volume, item, progress)`` for every requested file on a thread pool and report each result."""

    volume = open_volume(request)
    volume.hydrate()
    files = request["files"]
    progress = Progress()
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, int(request.get("concurrency") or 8))) as pool:
        futures = {pool.submit(work, volume, item, progress): index for index, item in enumerate(files)}
        try:
            for future in as_completed(futures):
                index = futures[future]
                try:
                    size, digest = future.result()
                except Exception as exc:
                    raise RuntimeError(f"{files[index]['path']!r}: {type(exc).__name__}: {exc}") from exc
                done += 1
                emit("file", index=index, size=size, sha256=digest)
        finally:
            for future in futures:
                future.cancel()
    return {"files": done}


def op_download(request: dict) -> dict:
    def work(volume, item: dict, progress: Progress) -> tuple[int, str]:
        with open(item["local"], "wb") as handle:
            volume.read_file_into_fileobj(
                item["path"], handle, progress_cb=lambda *_, **update: progress.add(int(update.get("advance") or 0))
            )
        return sha256_file(item["local"])

    return for_each_file(request, work)


def op_hash(request: dict) -> dict:
    def work(volume, item: dict, progress: Progress) -> tuple[int, str]:
        digest = hashlib.sha256()
        size = 0
        for chunk in volume.read_file(item["path"]):
            digest.update(chunk)
            size += len(chunk)
            progress.add(len(chunk))
        return size, digest.hexdigest()

    return for_each_file(request, work)


def op_upload(request: dict) -> dict:
    volume = open_volume(request)
    files = request["files"]
    with volume.batch_upload(force=bool(request.get("force"))) as batch:
        for item in files:
            batch.put_file(item["local"], "/" + item["path"])
    return {"files": len(files)}


OPERATIONS = {
    "info": op_info,
    "list_volumes": op_list_volumes,
    "inventory": op_inventory,
    "create_volume": op_create_volume,
    "download": op_download,
    "hash": op_hash,
    "upload": op_upload,
}


def main() -> int:
    global _request_id
    for line in sys.stdin.buffer:
        try:
            request = json.loads(line)
            _request_id = request.get("request_id")
            operation = OPERATIONS[request["op"]]
        except Exception as exc:  # noqa: BLE001
            emit("error", error="request", message=f"bad request: {type(exc).__name__}: {exc}")
            return 2
        try:
            emit("result", data=operation(request))
        except BaseException as exc:  # noqa: BLE001
            kind = type(exc).__name__
            emit("error", error=kind, message=str(exc) or kind)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
