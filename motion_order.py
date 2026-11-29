"""Local ordering of motion intent; independent of telemetry and transport I/O."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import json
import logging
from pathlib import Path
from queue import Queue
import threading
import uuid
from datetime import datetime, timezone


class MotionSupersededError(RuntimeError):
    """An intervening Stop invalidated this motion request."""
    outcome = "superseded"


_intent: ContextVar[MotionIntent | None] = ContextVar("motion_intent", default=None)
_origin: ContextVar[str] = ContextVar("motion_origin", default="software")


@contextmanager
def motion_origin(name: str):
    token = _origin.set(name)
    try:
        yield
    finally:
        _origin.reset(token)


@dataclass(frozen=True)
class MotionIntent:
    order: MotionOrder
    generation: int
    sequence: int
    epoch: int | None
    stop: bool
    origin: str
    connection: object | None
    connection_revision: int | None

    def check(self) -> None:
        if not self.stop and self.generation != self.order.generation:
            raise MotionSupersededError("Motion request cancelled by a later Stop")
        if not self.stop and self.connection is not None and self.connection_revision != getattr(self.connection, '_motion_connection', None):
            raise MotionSupersededError("Motion request predates the current controller connection")


def current_motion() -> MotionIntent | None:
    return _intent.get()


class MotionOrder:
    def __init__(self, log_path: Path | None = None) -> None:
        self.session = uuid.uuid4().hex
        self.generation = 0
        self.sequence = 0
        self._lock = threading.RLock()
        self._audit_queue = Queue()
        self._audit_thread = None
        self._log_path = None
        self.log_path = log_path

    @property
    def log_path(self) -> Path | None:
        return self._log_path

    @log_path.setter
    def log_path(self, path: Path | None) -> None:
        self._log_path = path
        if path is not None and self._audit_thread is None:
            self._audit_thread = threading.Thread(target=self._write_audit, name="motion-audit", daemon=True)
            self._audit_thread.start()

    def _write_audit(self) -> None:
        while True:
            item = self._audit_queue.get()
            try:
                if item is None:
                    return
                path, entry = item
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(entry, separators=(",", ":")) + "\n")
            except OSError as exc:
                logging.getLogger(__name__).warning("Could not write motion audit: %s", exc)
            finally:
                self._audit_queue.task_done()

    def flush(self) -> None:
        self._audit_queue.join()

    def close(self) -> None:
        with self._lock:
            thread = self._audit_thread
            self._log_path = None
            self._audit_thread = None
            if thread is not None:
                self._audit_queue.put(None)
        if thread is not None:
            thread.join(timeout=1)

    @property
    def token(self) -> str:
        with self._lock:
            return f"{self.session}:{self.generation}"

    def capture(self, *, stop: bool = False, epoch: int | None = None,
                token: str | None = None, origin: str | None = None,
                connection: object | None = None) -> MotionIntent:
        with self._lock:
            self.sequence += 1
            intent = MotionIntent(self, self.generation + int(stop), self.sequence, epoch, stop,
                                  origin or _origin.get(), connection, getattr(connection, '_motion_connection', None))
            if not stop and token is not None and token != self.token:
                self.record(intent, "rejected", error="outdated_dashboard_token", received_token=token)
                raise MotionSupersededError("Motion request predates Stop or this dashboard session")
            if stop:
                self.generation += 1
            self.record(intent, "requested")
            return intent

    def record(self, intent: MotionIntent, event: str, **details: object) -> None:
        entry = dict(timestamp_iso=datetime.now(timezone.utc).isoformat(),
                     session=self.session, sequence=intent.sequence,
                     generation=intent.generation, firmware_epoch=intent.epoch,
                     stop=intent.stop, origin=intent.origin, event=event, **details)
        # No disk I/O in the command path; a slow/full disk cannot delay Stop.
        with self._lock:
            if self.log_path is not None:
                self._audit_queue.put((self.log_path, entry))

    @contextmanager
    def use(self, intent: MotionIntent):
        token = _intent.set(intent)
        try:
            intent.check()
            yield intent
            intent.check()
        except Exception as exc:
            self.record(intent, "superseded" if isinstance(exc, MotionSupersededError) else "failed",
                        error=str(exc))
            raise
        else:
            self.record(intent, "completed")
        finally:
            _intent.reset(token)

    @contextmanager
    def request(self, **values):
        active = current_motion()
        if active is not None and active.order is self and (not values.get("stop") or active.stop):
            active.check()
            yield active
        else:
            with self.use(self.capture(**values)) as intent:
                yield intent


def ordered_control(kind: str):
    """DeviceControls entry point, also covering direct software/SIL callers."""
    def decorate(method):
        @wraps(method)
        def call(self, current, *args, **kwargs):
            stop = kind == "stop" or (kind == "run" and args[0].get("direction") == 0
                                       and not isinstance(args[0].get("direction"), bool))
            with self.motion.request(stop=stop, epoch=current.get("stepper_motion_epoch"),
                                     connection=self.sources.get('stepper')):
                return method(self, current, *args, **kwargs)
        call.motion_kind = kind
        return call
    return decorate
