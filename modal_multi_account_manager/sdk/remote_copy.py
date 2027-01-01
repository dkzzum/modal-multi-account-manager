"""Copy files between volumes of two Modal accounts without the data leaving Modal.

This file runs in two places.

Locally modal-multi-account-manager starts it with the Python interpreter of the Modal CLI, in an environment
pinned to the destination account. It reads one JSON request from stdin, starts an ephemeral app in
the destination account and calls ``copy_files`` once per batch, relaying what happens as JSON lines
(see ``volume_worker.py`` for the protocol).

Inside the container Modal imports this file again to run ``copy_files``. The destination volume is
mounted at ``MOUNT``; the source volume is read through the Modal API with the token of the source
account, which the local side passed as a secret of the app.

Only the standard library and ``modal`` may be imported here.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import sys
import tempfile
import threading
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait

import modal

MOUNT = "/dst"
TOKEN_ID_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_SOURCE_TOKEN_ID"
TOKEN_SECRET_ENV = "MODAL_MULTI_ACCOUNT_MANAGER_SOURCE_TOKEN_SECRET"
STARTUP_TIMEOUT = 15 * 60
"""Seconds to wait for the first message of a batch: the image may have to be built and a container started."""
STALL_TIMEOUT = 10 * 60
"""Seconds without any message after which a batch is considered stuck. The function reports every few seconds."""
LOCAL = modal.is_local() and __name__ == "__main__"

if LOCAL:
    _out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)


def emit(kind: str, **fields) -> None:
    _out.write(json.dumps({"type": kind, **fields}, ensure_ascii=True) + "\n")
    _out.flush()


def read_request() -> dict:
    try:
        request = json.loads(sys.stdin.read())
        for key in ("source_volume", "destination_volume", "source_token", "batches"):
            request[key]
        return request
    except Exception as exc:
        emit("error", error="request", message=f"bad request: {type(exc).__name__}: {exc}")
        raise SystemExit(2) from exc


REQUEST = read_request() if LOCAL else {}
app = modal.App(REQUEST.get("app_name") or "modal-multi-account-manager-transfer")


def function_options() -> dict:
    """Volume and secret of the copy function.

    Modal requires the same objects in the same order on both sides. The local side names the real
    volume and puts the token into the secret; the container, which is handed both ready-made, only
    declares placeholders of the same kind.
    """

    if LOCAL:
        token = REQUEST["source_token"]
        destination = modal.Volume.from_name(
            REQUEST["destination_volume"], environment_name=REQUEST.get("destination_environment") or None
        )
        secret = modal.Secret.from_dict({TOKEN_ID_ENV: token["id"], TOKEN_SECRET_ENV: token["secret"]})
    else:
        destination = modal.Volume.from_name("modal-multi-account-manager-destination")
        secret = modal.Secret.from_dict({})
    return {
        "volumes": {MOUNT: destination},
        "secrets": [secret],
        "timeout": 24 * 60 * 60,
        "cpu": 4.0,
        "memory": 4096,
    }


def until_done(futures, counter: list):
    """Wait for futures, yielding a progress message every two seconds so the caller knows the work is alive."""

    pending = set(futures)
    while pending:
        finished, pending = wait(pending, timeout=2.0, return_when=FIRST_EXCEPTION)
        yield {"type": "progress", "bytes": counter[0]}
        for future in finished:
            future.result()


def hash_remote(volume, path: str) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    for chunk in volume.read_file(path):
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


@app.function(**function_options())
def copy_files(job: dict):
    """Copy one batch into the mounted destination volume and stream bounded result pages."""

    client = modal.Client.from_credentials(os.environ[TOKEN_ID_ENV], os.environ[TOKEN_SECRET_ENV])
    source = modal.Volume.from_name(
        job["source_volume"], environment_name=job.get("source_environment") or None, client=client
    )
    destination = modal.Volume.from_name(
        job["destination_volume"], environment_name=job.get("destination_environment") or None
    )
    for directory in job.get("directories") or []:
        os.makedirs(os.path.join(MOUNT, directory), exist_ok=True)
    files = job["files"]
    copied = [0]

    def stage(item: dict, local: str) -> dict:
        previous = None
        if item["overwrite"] and (item["allowed"] or item["sha256"] or job["verify_full"]):
            previous = hash_remote(destination, item["path"])
            if previous == (item["size"], item["sha256"]):
                return {"size": previous[0], "sha256": previous[1], "verified": True, "copied": False}
            if item["allowed"] and previous[1] not in item["allowed"]:
                raise FileExistsError("destination file changed; use --force to overwrite")
        digest = hashlib.sha256()
        size = 0
        with open(local, "wb") as handle:
            for chunk in source.read_file(item["path"]):
                handle.write(chunk)
                digest.update(chunk)
                size += len(chunk)
                copied[0] += len(chunk)
        if size != item["size"]:
            raise ValueError(f"download of volume {job['source_volume']!r} is incomplete: sizes differ for {item['path']!r}")
        same = previous == (size, digest.hexdigest())
        return {"size": size, "sha256": digest.hexdigest(), "verified": True if same else None, "copied": not same}

    results: dict[int, dict] = {}

    def copy_one(index: int) -> None:
        try:
            results[index] = stage(files[index], os.path.join(scratch, str(index)))
        except Exception as exc:
            raise RuntimeError(f"{files[index]['path']!r}: {type(exc).__name__}: {exc}") from exc

    def publish(index: int) -> None:
        item = files[index]
        target = os.path.join(MOUNT, item["path"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if item["allowed"] and hash_remote(destination, item["path"])[1] not in item["allowed"]:
            raise FileExistsError(f"destination file {item['path']!r} changed; use --force to overwrite")
        mode = "wb" if item["overwrite"] else "xb"
        with open(os.path.join(scratch, str(index)), "rb") as src, open(target, mode) as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)

    def check(index: int) -> None:
        # Read the new file back through the Modal API, which serves what was committed.
        result = results[index]
        if result["verified"] is None:
            read_back = hash_remote(destination, files[index]["path"])
            result["verified"] = read_back == (result["size"], result["sha256"])
            if not result["verified"]:
                result["observed"] = read_back

    # Keep unfinished downloads off the auto-committing mount. Only expose a batch after
    # all reads have succeeded and its intended contents have been sent to the journal.
    with tempfile.TemporaryDirectory() as scratch, ThreadPoolExecutor(max_workers=int(job.get("concurrency") or 16)) as pool:
        try:
            yield from until_done([pool.submit(copy_one, index) for index in range(len(files))], copied)
            writes = [i for i in range(len(files)) if results[i]["copied"]]
            if writes:
                yield {"type": "prepared", "files": [[i, results[i]["sha256"]] for i in writes]}
                yield from until_done([pool.submit(publish, i) for i in writes], copied)
            if writes or job.get("directories"):
                yield from until_done([pool.submit(destination.commit)], copied)
            if job.get("verify"):
                yield from until_done([pool.submit(check, index) for index in range(len(files))], copied)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    # Each yield crosses the network. Preserve request order without one round trip per file.
    for start in range(0, len(files), 256):
        end = min(start + 256, len(files))
        yield {"type": "results", "start": start, "items": [results[i] for i in range(start, end)]}


def with_watchdog(events):
    """Yield from ``events``, failing when the remote function stays silent for too long."""

    messages: queue.Queue = queue.Queue()

    def pump() -> None:
        try:
            for event in events:
                messages.put(("event", event))
            messages.put(("done", None))
        except BaseException as exc:  # noqa: BLE001 - handed over to the waiting thread
            messages.put(("error", exc))

    threading.Thread(target=pump, daemon=True).start()
    limit = STARTUP_TIMEOUT
    while True:
        try:
            kind, value = messages.get(timeout=limit)
        except queue.Empty:
            raise TimeoutError(
                f"the copy function in the destination account sent nothing for {limit // 60} minutes; "
                "see the app logs in the Modal dashboard"
            ) from None
        if kind == "done":
            return
        if kind == "error":
            raise value
        limit = STALL_TIMEOUT
        yield value


def main() -> int:
    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, stop)
    try:
        common = {
            key: REQUEST.get(key)
            for key in (
                "source_volume", "source_environment", "destination_volume", "destination_environment",
                "verify", "verify_full", "concurrency",
            )
        }
        done = 0
        with modal.enable_output(), app.run(environment_name=REQUEST.get("destination_environment") or None):
            for number, files in enumerate(REQUEST["batches"]):
                job = {**common, "files": files, "directories": REQUEST.get("directories") if number == 0 else []}
                for event in with_watchdog(copy_files.remote_gen(job)):
                    if event["type"] in ("results", "prepared"):
                        emit(event["type"], batch=number, **{key: value for key, value in event.items() if key != "type"})
                    elif event["type"] == "progress":
                        emit("progress", bytes=event["bytes"])
                emit("batch", index=number)
                done += len(files)
        emit("result", data={"files": done})
        return 0
    except BaseException as exc:  # noqa: BLE001
        kind = type(exc).__name__
        emit("error", error=kind, message=str(exc) or kind)
        return 1


if LOCAL:
    raise SystemExit(main())
