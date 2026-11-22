"""Follows each request through its stages, so it's visible where the time goes.

Every request gets an ID that travels with it, also into the threads that hear and speak. Each stage reports its
start, end, duration and status. Events go to whoever listens live, and to one file per day that is kept for 7 days.
Neither ever gets audio. What was said or answered goes only to live listeners, never to the files.
"""

import contextvars
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

RETENTION_DAYS = 7

_trace: contextvars.ContextVar["Trace | None"] = contextvars.ContextVar("trace", default=None)
_stage: contextvars.ContextVar[dict | None] = contextvars.ContextVar("trace_stage", default=None)
_subscribers: list[Callable[[dict], None]] = []
_lock = threading.Lock()
_folder: Path | None = None
_file = None
_file_day: date | None = None


class Trace:
    def __init__(self, source: str, quiet: bool, details: dict):
        self.id = uuid.uuid4().hex[:12]
        self.source = source
        self.started = time.perf_counter()
        self.details = details
        # A quiet trace only shows up once something happens in it, so idle checks every few seconds leave no trace.
        self.opened = not quiet

    def elapsed_ms(self) -> int:
        return round((time.perf_counter() - self.started) * 1000)


def configure(data_dir: Path) -> None:
    """Starts saving events in data_dir/traces. Without it, events only reach live listeners."""
    global _folder
    _folder = data_dir / "traces"
    _folder.mkdir(mode=0o700, exist_ok=True)
    prune()


def prune(today: date | None = None) -> None:
    if _folder is None:
        return
    oldest = (today or date.today()) - timedelta(days=RETENTION_DAYS - 1)
    for path in _folder.glob("*.jsonl"):
        try:
            if date.fromisoformat(path.stem) < oldest:
                path.unlink()
        except ValueError:
            continue


def subscribe(listener: Callable[[dict], None]) -> Callable[[], None]:
    """Calls listener with each event, from whichever thread it happens in. Returns the function that stops it."""
    _subscribers.append(listener)
    return lambda: _subscribers.remove(listener)


def current() -> Trace | None:
    return _trace.get()


def emit(stage: str, phase: str = "event", ms: int | None = None, status: str = "ok", live: dict | None = None, **details) -> None:
    """Reports one event in the current request. live holds what may be shown but never saved, such as text."""
    trace = _trace.get()
    if trace is None:
        return
    if not trace.opened:
        trace.opened = True
        _publish(trace, {"stage": "request", "phase": "start", "status": "ok", **trace.details})
    event = {"stage": stage, "phase": phase, "status": status, **details}
    if ms is not None:
        event["ms"] = ms
    _publish(trace, event, live)


@contextmanager
def request(source: str, quiet: bool = False, **details) -> Iterator[Trace]:
    """One request from start to end: source is voice, app, discord or proactive."""
    trace = Trace(source, quiet, details)
    token = _trace.set(trace)
    if trace.opened:
        _publish(trace, {"stage": "request", "phase": "start", "status": "ok", **details})
    status = "ok"
    try:
        yield trace
    except BaseException as error:
        status = "error"
        trace.details["error"] = type(error).__name__
        raise
    finally:
        if trace.opened:
            _publish(trace, {"stage": "request", "phase": "end", "status": status, "ms": trace.elapsed_ms(), **trace.details})
        _trace.reset(token)


@contextmanager
def stage(name: str, **details) -> Iterator[dict]:
    """Times one stage. The yielded dict, or note() from deeper code, adds details or sets the status."""
    if _trace.get() is None:
        yield details
        return
    info = {"status": "ok", **details}
    token = _stage.set(info)
    emit(name, "start", **details)
    started = time.perf_counter()
    try:
        yield info
    except BaseException as error:
        info["status"] = "error"
        info["error"] = type(error).__name__
        raise
    finally:
        _stage.reset(token)
        live = info.pop("live", None)
        emit(name, "end", ms=round((time.perf_counter() - started) * 1000), live=live, **info)


def note(**details) -> None:
    """Adds details to the stage this runs in, such as which engine was used. Does nothing outside one."""
    info = _stage.get()
    if info is not None:
        info.update(details)


def _publish(trace: Trace, event: dict, live: dict | None = None) -> None:
    event = {"time": round(time.time(), 3), "trace": trace.id, "source": trace.source, **event}
    for listener in list(_subscribers):
        try:
            listener({**event, **live} if live else event)
        except Exception:
            pass  # a broken viewer must never break a request
    if _folder is not None:
        _write(event)


def _write(event: dict) -> None:
    global _file, _file_day
    line = json.dumps(event, ensure_ascii=False) + "\n"
    with _lock:
        try:
            today = date.today()
            if _file is None or _file_day != today:
                if _file is not None:
                    _file.close()
                _file = (_folder / f"{today.isoformat()}.jsonl").open("a", buffering=1)
                _file_day = today
                prune(today)
            _file.write(line)
        except OSError:
            _file = None  # a full disk loses this event, not the request
