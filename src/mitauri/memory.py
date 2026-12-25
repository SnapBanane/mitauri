import sqlite3
from pathlib import Path


def highest_id(db: sqlite3.Connection, table: str) -> int:
    """The highest number ever given out, inside the caller's transaction. SQLite would give a deleted one to the next
    entry, and the chat may still know it as the old one, so "forget 5" would delete the wrong thing."""
    db.execute("BEGIN IMMEDIATE")
    used = db.execute("PRAGMA user_version").fetchone()[0]
    highest = db.execute(f"SELECT COALESCE(MAX(id), 0) FROM {table}").fetchone()[0]
    if highest > used:
        db.execute(f"PRAGMA user_version = {highest}")
    return max(highest, used)


class Memory:
    """Long-term facts about the user, kept across conversations."""

    def __init__(self, path: Path):
        self._db = sqlite3.connect(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS facts (id INTEGER PRIMARY KEY, text TEXT NOT NULL)"
        )
        self._db.commit()

    def add(self, text: str) -> int:
        with self._db:
            fact_id = highest_id(self._db, "facts") + 1
            return self._db.execute("INSERT INTO facts (id, text) VALUES (?, ?)", (fact_id, text)).lastrowid

    def remove(self, fact_id: int) -> bool:
        with self._db:
            highest_id(self._db, "facts")
            return self._db.execute("DELETE FROM facts WHERE id = ?", (fact_id,)).rowcount > 0

    def all(self) -> list[tuple[int, str]]:
        return self._db.execute("SELECT id, text FROM facts ORDER BY id").fetchall()
