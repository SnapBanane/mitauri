"""Recurring tasks Mitauri runs on its own: a request to itself, at a local time on chosen weekdays."""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

WINDOW = timedelta(hours=2)  # after a longer outage the run is skipped, so a backlog can't drain the usage limit
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def parse_days(days: str) -> str:
    """'mon,fri' or '' for every day. Raises ValueError for anything else."""
    chosen = [day.strip().lower()[:3] for day in days.split(",") if day.strip()]
    if any(day not in DAYS for day in chosen):
        raise ValueError(f"days must be from {', '.join(DAYS)}")
    return ",".join(day for day in DAYS if day in chosen)


def parse_time(at: str) -> str:
    """'HH:MM'. Raises ValueError otherwise."""
    return datetime.strptime(at.strip(), "%H:%M").strftime("%H:%M")


def is_due(now: datetime, at: str, days: str, last_date: str | None) -> bool:
    hour, minute = (int(part) for part in at.split(":"))
    scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    on_day = not days or DAYS[now.weekday()] in days.split(",")
    return on_day and last_date != now.date().isoformat() and scheduled <= now < scheduled + WINDOW


class Routines:
    def __init__(self, path: Path):
        self._db = sqlite3.connect(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS routines (id INTEGER PRIMARY KEY, task TEXT NOT NULL, at TEXT NOT NULL, "
            "days TEXT NOT NULL DEFAULT '', last_date TEXT)"
        )
        self._db.commit()

    def add(self, task: str, at: str, days: str = "") -> int:
        with self._db:
            return self._db.execute(
                "INSERT INTO routines (task, at, days) VALUES (?, ?, ?)", (task, at, days)
            ).lastrowid

    def update(self, routine_id: int, **fields) -> bool:
        fields = {key: value for key, value in fields.items() if value is not None and key in ("task", "at", "days")}
        if not fields:
            return self.get(routine_id) is not None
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
        """The routines due now, marked as run today first, so a failure can't repeat all day."""
        due = [r for r in self.all() if is_due(now, r["at"], r["days"], r["last_date"])]
        with self._db:
            for routine in due:
                self._db.execute("UPDATE routines SET last_date = ? WHERE id = ?", (now.date().isoformat(), routine["id"]))
        return due
