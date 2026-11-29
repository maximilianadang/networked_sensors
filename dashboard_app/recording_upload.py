"""Durable, one-way uploads of finalized recordings through a named rclone remote.

Only explicitly queued recordings are uploaded. An upload.json receipt in each
run survives restarts; it is never included in the remote copy. Network I/O runs
on this module's worker, independently of sampling and experiment execution.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
from pathlib import Path


RECEIPT = "upload.json"


def validate_remote(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("recording_upload_remote must be a named rclone remote or blank")
    value = value.strip()
    if value and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_. -]*:[^\r\n]*", value):
        raise ValueError("recording_upload_remote must use remote:path syntax")
    return value


class RecordingUploader:
    def __init__(self, record_dir: Path, remote: str, *, retry_s: float = 30) -> None:
        self.record_dir = Path(record_dir).resolve()
        self.remote = validate_remote(remote)
        self.retry_s = retry_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._status = dict(enabled=bool(self.remote), state="idle" if self.remote else "disabled",
                            run_id=None, remote=self.remote, error=None, pending=0)

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)

    def _report(self, **values: object) -> None:
        with self._lock:
            self._status.update(values)

    @staticmethod
    def _save(path: Path, receipt: dict) -> None:
        # Atomic replacement leaves either the previous retry job or its new state.
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".upload-", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(receipt, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def enqueue(self, directory: Path) -> None:
        if not self.remote:
            return
        directory = Path(directory).resolve()
        if directory.parent != self.record_dir or not (directory / "export.csv").is_file():
            raise ValueError("Only finalized recordings in record_dir can be uploaded")
        try:
            self._save(directory / RECEIPT, dict(remote=self.remote, state="pending", attempts=0,
                                                next_attempt=0, error=None))
        except OSError as exc:
            self._report(state="error", run_id=directory.name, error=f"Could not queue upload: {exc}")
            logging.getLogger(__name__).warning("Could not queue recording %s: %s", directory.name, exc)
            return  # A cloud queue failure must not turn Recording Off into a failed action.
        self._report(state="pending", run_id=directory.name, error=None)
        self._wake.set()

    def start(self) -> None:
        if not self.remote or (self._thread is not None and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="recording-upload", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self._process_once()
            except (OSError, ValueError) as exc:
                self._report(state="error", error=str(exc))
            self._wake.wait(self.retry_s)

    def _process_once(self) -> None:
        pending = []
        for path in sorted(self.record_dir.glob(f"*/{RECEIPT}")):
            try:
                receipt = json.loads(path.read_text(encoding="utf-8"))
                if (not isinstance(receipt, dict) or type(receipt.get("attempts")) is not int
                        or receipt["attempts"] < 0 or type(receipt.get("next_attempt")) not in (int, float)
                        or not math.isfinite(receipt["next_attempt"])):
                    raise ValueError("Invalid upload receipt")
            except (OSError, ValueError) as exc:
                self._report(state="error", run_id=path.parent.name, error=str(exc))
                logging.getLogger(__name__).warning("Could not read upload receipt for %s: %s", path.parent.name, exc)
                continue  # A damaged receipt must not block other recordings.
            if receipt.get("remote") == self.remote and receipt.get("state") != "uploaded":
                pending.append((path, receipt))
        self._report(pending=len(pending))
        remaining = len(pending)
        for path, receipt in pending:
            if self._stop.is_set():
                return
            if receipt.get("next_attempt", 0) > time.time():
                continue
            receipt.update(state="uploading", attempts=receipt.get("attempts", 0) + 1)
            self._save(path, receipt)
            self._report(state="uploading", run_id=path.parent.name, error=None)
            try:
                self._copy(path.parent)
            except (OSError, RuntimeError) as exc:
                backoff = min(self.retry_s * 2 ** min(receipt["attempts"] - 1, 10), 600)
                receipt.update(state="pending", next_attempt=time.time() + backoff, error=str(exc))
                self._report(state="retry", error=str(exc))
            else:
                receipt.update(state="uploaded", next_attempt=0, error=None)
                remaining -= 1
                self._report(state="uploaded", error=None, pending=remaining)
            self._save(path, receipt)

        waiting = [(path, receipt) for path, receipt in pending if receipt["state"] != "uploaded"]
        if waiting:
            path, receipt = waiting[0]
            self._report(state="retry" if receipt.get("error") else "pending", run_id=path.parent.name,
                         error=receipt.get("error"), pending=len(waiting))

    def _copy(self, directory: Path) -> None:
        destination = self.remote.rstrip("/") + ("" if self.remote.endswith(":") else "/") + directory.name
        command = ["rclone", "copy", str(directory), destination,
                   "--exclude", f"/{RECEIPT}", "--exclude", "/.upload-*",
                   "--retries", "1", "--low-level-retries", "1",
                   "--tpslimit", "1", "--tpslimit-burst", "1", "--transfers", "1", "--checkers", "1",
                   "--contimeout", "10s", "--timeout", "60s", "--stats", "0",
                   "--log-level", "ERROR"]
        process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 600
        while True:
            try:
                _, error = process.communicate(timeout=.25)
                break
            except subprocess.TimeoutExpired:
                if not self._stop.is_set() and time.monotonic() < deadline:
                    continue
                process.terminate()
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
                raise RuntimeError("Upload paused on shutdown" if self._stop.is_set() else "Upload attempt timed out")
        if process.returncode:
            raise RuntimeError(error.strip()[-2000:] or f"rclone exited with status {process.returncode}")
