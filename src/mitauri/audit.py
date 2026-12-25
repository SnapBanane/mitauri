"""A record of what Mitauri did. It holds names and outcomes only, never messages or tool arguments."""

import json
import os
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

MAX_BYTES = 1024 * 1024


def record(data_dir: Path, event: str, **fields) -> None:
    path = data_dir / "audit.log"
    _rotate(path, data_dir / "audit.old.log")
    with path.open("a") as log:
        log.write(json.dumps({"time": int(time.time()), "event": event, **fields}) + "\n")


def _rotate(path: Path, old: Path) -> None:
    """The server and the tool process both write here, so whoever comes second must leave the new log alone."""
    try:
        if path.stat().st_size <= MAX_BYTES:
            return
        if not fcntl:
            path.replace(old)
            return
        with path.open("rb") as log:
            fcntl.flock(log, fcntl.LOCK_EX)
            if os.path.samestat(os.fstat(log.fileno()), path.stat()):
                path.replace(old)
    except FileNotFoundError:
        pass  # the other process has just moved it
