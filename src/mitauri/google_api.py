import select
import threading
import time
from pathlib import Path

import httplib2
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp, Request
from googleapiclient.discovery import build

from .config import write_whole

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/tasks",
]
TIMEOUT_SECONDS = 15
IDLE_SECONDS = 60  # an older connection may have been dropped without a word, so it isn't used again

_lock = threading.Lock()
_loaded: dict[Path, tuple[int, Credentials]] = {}  # by token file, with the file's age when it was read
_services: dict[tuple, object] = {}


class NotLoggedIn(Exception):
    pass


def login(data_dir: Path) -> None:
    secrets = data_dir / "credentials.json"
    if not secrets.exists():
        raise SystemExit(f"Put your Google OAuth client file at {secrets} first (see README).")
    from google_auth_oauthlib.flow import InstalledAppFlow  # slow to load, and only needed here

    credentials = InstalledAppFlow.from_client_secrets_file(secrets, SCOPES).run_local_server(
        port=8765, open_browser=False
    )
    write_whole(data_dir / "token.json", credentials.to_json())


def _credentials(data_dir: Path) -> Credentials:
    """Kept between calls, until a new login or another process's refresh changes the file."""
    token = data_dir / "token.json"
    if not token.exists():
        raise NotLoggedIn("Google is not connected yet. Run: mitauri google-login")
    with _lock:  # also while refreshing, so two tools at once don't both do it
        changed = token.stat().st_mtime_ns
        read, credentials = _loaded.get(token, (None, None))
        if read != changed:
            credentials = Credentials.from_authorized_user_file(token, SCOPES)
        if not credentials.valid:
            try:
                credentials.refresh(Request(httplib2.Http(timeout=TIMEOUT_SECONDS)))
            except RefreshError as error:
                if error.retryable:
                    raise
                raise NotLoggedIn("The Google login has expired. Run: mitauri google-login") from error
            write_whole(token, credentials.to_json())
            changed = token.stat().st_mtime_ns
        _loaded[token] = changed, credentials
        return credentials


def _hung_up(http: AuthorizedHttp) -> bool:
    """Nothing is on its way on an idle connection, so if there's something to read, it's the other side's goodbye."""
    sockets = [connection.sock for connection in http.connections.values() if connection.sock]
    return bool(select.select(sockets, [], [], 0)[0])


class _Connections:
    """Stands in for one httplib2 connection, which can't be shared between threads. Each request takes a free one
    and puts it back, so a follow-up skips the TLS handshake and tools can still run at the same time."""

    def __init__(self, credentials: Credentials):
        self._credentials = credentials
        self._free: list[tuple[float, AuthorizedHttp]] = []

    def request(self, *args, **kwargs):
        http = self._take()
        answer = http.request(*args, **kwargs)  # after a failure it's simply not put back
        self._free.append((time.monotonic(), http))
        return answer

    def _take(self) -> AuthorizedHttp:
        while True:
            try:
                used, http = self._free.pop()
            except IndexError:
                return AuthorizedHttp(self._credentials, http=httplib2.Http(timeout=TIMEOUT_SECONDS))
            if time.monotonic() - used < IDLE_SECONDS and not _hung_up(http):
                return http
            http.close()

    def close(self) -> None:
        while self._free:
            self._free.pop()[1].close()


def _service(name: str, version: str, data_dir: Path):
    credentials = _credentials(data_dir)
    key = name, data_dir
    kept = _services.get(key)
    if kept is None or kept[0] is not credentials:
        kept = _services[key] = credentials, build(name, version, http=_Connections(credentials), cache_discovery=False)
    return kept[1]


def calendar(data_dir: Path):
    return _service("calendar", "v3", data_dir)


def tasks(data_dir: Path):
    return _service("tasks", "v1", data_dir)
