"""Recurring tasks Mitauri runs on its own: a request to itself, at a local time on chosen weekdays."""

import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

WINDOW = timedelta(hours=2)  # after a longer outage the run is skipped, so a backlog can't drain the usage limit
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
LOCAL_TIME = ZoneInfo("Europe/Berlin")


def parse_days(days: str) -> str:
    """'mon,fri' or '' for every day. Raises ValueError for anything else, like 'mon-fri', rather than guess."""
    chosen = set()
    for word in re.split(r"[,\s]+", days.strip().lower()):
        matching = [name[:3] for name in DAY_NAMES if len(word) >= 3 and name.startswith(word)]
        if word and not matching:
            raise ValueError(f"days must be a comma list from {', '.join(DAYS)}")
        chosen.update(matching)
    return ",".join(day for day in DAYS if day in chosen)


def parse_time(at: str) -> str:
    """'HH:MM'. Raises ValueError otherwise."""
    return datetime.strptime(at.strip(), "%H:%M").strftime("%H:%M")


def _wall_clock(now: datetime) -> str:
    return now.replace(tzinfo=None).isoformat(timespec="seconds")


def due_day(now: datetime, at: str, days: str, last_date: str | None, since: str | None = None) -> date | None:
    """The day whose run is due now, which after midnight can still be yesterday's. since is when the time was set, on
    the local clock: a routine for 7:00 that's set up at 8:30 starts tomorrow."""
    hour, minute = (int(part) for part in at.split(":"))
    for scheduled in (now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(days=back) for back in (0, 1)):
        day = scheduled.date()
        if (scheduled <= now < scheduled + WINDOW and (not days or DAYS[day.weekday()] in days.split(","))
                and (last_date is None or last_date < day.isoformat()) and (since is None or _wall_clock(scheduled) >= since)):
            return day
    return None


def is_due(now: datetime, at: str, days: str, last_date: str | None) -> bool:
    return due_day(now, at, days, last_date) is not None


def _this_minute() -> str:
    """Without the seconds, so a routine set at 8:30 for 8:30 still runs today."""
    return _wall_clock(datetime.now(LOCAL_TIME).replace(second=0))


class Routines:
    def __init__(self, path: Path):
        self._db = sqlite3.connect(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS routines (id INTEGER PRIMARY KEY, task TEXT NOT NULL, at TEXT NOT NULL, "
            "days TEXT NOT NULL DEFAULT '', last_date TEXT, since TEXT)"
        )
        self._db.commit()
        if "since" not in self._columns():
            with self._db:
                self._db.execute("BEGIN IMMEDIATE")  # the server and the tools may both get here after an update
                if "since" not in self._columns():
                    self._db.execute("ALTER TABLE routines ADD COLUMN since TEXT")

    def _columns(self) -> list[str]:
        return [row[1] for row in self._db.execute("PRAGMA table_info(routines)")]

    def add(self, task: str, at: str, days: str = "") -> int:
        with self._db:
            return self._db.execute(
                "INSERT INTO routines (task, at, days, since) VALUES (?, ?, ?, ?)", (task, at, days, _this_minute())
            ).lastrowid

    def update(self, routine_id: int, **fields) -> bool:
        fields = {key: value for key, value in fields.items() if value is not None and key in ("task", "at", "days")}
        if not fields:
            return self.get(routine_id) is not None
        if "at" in fields or "days" in fields:
            fields["since"] = _this_minute()
        with self._db:
            return self._db.execute(
                f"UPDATE routines SET {', '.join(f'{key} = ?' for key in fields)} WHERE id = ?",
                (*fields.values(), routine_id),
            ).rowcount > 0

    def remove(self, routine_id: int) -> bool:
        with self._db:
            return self._db.execute("DELETE FROM routines WHERE id = ?", (routine_id,)).rowcount > 0

    def get(self, routine_id: int) -> dict | None:
        return next((r for r in self.all() if r["id"] == routine_id), None)

    def all(self) -> list[dict]:
        rows = self._db.execute("SELECT id, task, at, days, last_date FROM routines ORDER BY at").fetchall()
        return [dict(zip(("id", "task", "at", "days", "last_date"), row)) for row in rows]

    def take_due(self, now: datetime) -> list[dict]:
        """The routines due now, marked as run for that day first, so a failure can't repeat all day."""
        since = dict(self._db.execute("SELECT id, since FROM routines"))
        due = []
        with self._db:
            for routine in self.all():
                day = due_day(now, routine["at"], routine["days"], routine["last_date"], since.get(routine["id"]))
                if day:
                    self._db.execute("UPDATE routines SET last_date = ? WHERE id = ?", (day.isoformat(), routine["id"]))
                    due.append(routine)
        return due
