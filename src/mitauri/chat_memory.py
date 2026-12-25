"""Long-term memory of past conversations, searched by meaning. Everything stays on this machine. The model runs
locally, so searching sends nothing out, though what a search finds then goes to Claude to answer you.

Comparing against every stored message is exact, and takes milliseconds at this scale, so it needs no index."""

import re
import sqlite3
import threading
import time
from pathlib import Path

from .config import data_dir

MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MAX_TEXT_CHARS = 2_000
RESULTS = 6
MAX_RESULT_CHARS = 800  # of each side: a longer result slows the answer down, and the model only compares the start
BATCH = 16
MAX_NEW_WHILE_WAITING = 48  # about a second of work. Older ones follow in the background
MODEL_THREADS = 2  # half the server, so speech keeps the rest
MIN_SIMILARITY = 0.25  # low on purpose: Claude judges relevance, and scores alone can't separate them
SENSITIVE = re.compile(
    r"(?i)(passw[oö]rt|kennw[oö]rt|password|kreditkarte|credit card|"  # also inside Handypasswort or Passwörter
    r"(sicherheits|bestätigungs|verifizierungs|zugangs|verification |security )code|"
    r"\b(handy|bank|karten|geheim|sim)?(tan|pin)s?\b|\b(otp|2fa|iban)s?\b|"
    r"\d([ -]?\d){14,})"  # a card or account number by itself
)

_model = None
_model_lock = threading.Lock()
_finishing = threading.Lock()


def _embed(texts: list[str]):
    """The vectors as a numpy array. The imports wait until here, so they don't slow down every start of the tools."""
    global _model
    import numpy as np
    with _model_lock:  # tools run in threads, and loading the model twice would double its memory
        if _model is None:
            from fastembed import TextEmbedding
            # The default folder is wiped on reboot.
            _model = TextEmbedding(MODEL, cache_dir=str(data_dir() / "models"), threads=MODEL_THREADS)
        vectors = np.array(list(_model.embed(texts, batch_size=BATCH)), dtype=np.float32)
    return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


def finish_soon(path: Path) -> None:
    """Embeds what's left in the background, so the next search covers everything. If the process ends first, the next
    search carries on."""
    def finish() -> None:
        try:
            ChatMemory(path).finish()
        finally:
            _finishing.release()

    if _finishing.acquire(blocking=False):
        threading.Thread(target=finish, daemon=True).start()


class ChatMemory:
    """The server only stores text. Vectors are made when searching, so the server needs no model in memory."""

    def __init__(self, path: Path, embed=None):
        self._embed = embed or _embed
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS turns (id INTEGER PRIMARY KEY, time REAL NOT NULL, you TEXT NOT NULL, "
            "mitauri TEXT NOT NULL, vector BLOB)"
        )
        self._db.commit()

    def add(self, you: str, mitauri: str, when: float | None = None) -> bool:
        """Skips anything that looks like it holds a password or code, so those are never kept."""
        if not you.strip() or SENSITIVE.search(you) or SENSITIVE.search(mitauri):
            return False
        with self._db:
            self._db.execute(
                "INSERT INTO turns (time, you, mitauri) VALUES (?, ?, ?)",
                (when or time.time(), you[:MAX_TEXT_CHARS], mitauri[:MAX_TEXT_CHARS]),
            )
        return True

    def _embed_new(self, most: int | None = None) -> int:
        """Newest first, saving each batch, so nothing is done twice if this is cut off. Returns how many it did."""
        rows = self._db.execute(
            "SELECT id, time, you, mitauri FROM turns WHERE vector IS NULL ORDER BY id DESC LIMIT ?",
            (MAX_NEW_WHILE_WAITING if most is None else most,),
        ).fetchall()
        for start in range(0, len(rows), BATCH):
            batch = rows[start:start + BATCH]
            vectors = self._embed([f"{you}\n{mitauri}" for _, _, you, mitauri in batch])
            with self._db:
                # The time as well, because the server may have cleared everything meanwhile and given out the ids again.
                self._db.executemany(
                    "UPDATE turns SET vector = ? WHERE id = ? AND time = ?",
                    [(vector.tobytes(), row[0], row[1]) for vector, row in zip(vectors, batch)],
                )
        return len(rows)

    def waiting(self) -> int:
        """How many turns a search can't find yet."""
        return self._db.execute("SELECT COUNT(*) FROM turns WHERE vector IS NULL").fetchone()[0]

    def finish(self) -> None:
        while self._embed_new(BATCH):
            pass

    def search(self, query: str, limit: int = RESULTS) -> list[dict]:
        import numpy as np
        self._embed_new()
        # The server may save another turn at any moment, which has no vector yet.
        rows = self._db.execute("SELECT id, vector FROM turns WHERE vector IS NOT NULL").fetchall()
        if not rows:
            return []
        matrix = np.frombuffer(b"".join(row[1] for row in rows), dtype=np.float32).reshape(len(rows), -1)
        scores = matrix @ self._embed([query[:MAX_TEXT_CHARS]])[0]
        found = []
        for i in np.argsort(-scores)[:limit]:
            if scores[i] < MIN_SIMILARITY:
                break
            row = self._db.execute("SELECT time, you, mitauri FROM turns WHERE id = ?", (rows[i][0],)).fetchone()
            if row:
                found.append({"when": int(row[0]), "you_said": _short(row[1]), "mitauri_said": _short(row[2]),
                              "match": round(float(scores[i]), 2)})
        return found

    def since(self, moment: float) -> list[dict]:
        """Turns after a moment, oldest first, for the nightly review."""
        rows = self._db.execute("SELECT time, you, mitauri FROM turns WHERE time > ? ORDER BY time", (moment,)).fetchall()
        return [{"when": when, "you": you, "mitauri": mitauri} for when, you, mitauri in rows]

    def count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM turns").fetchone()[0]

    def clear(self) -> None:
        with self._db:
            self._db.execute("DELETE FROM turns")
        self._db.execute("VACUUM")  # so deleted text doesn't linger in the file


def _short(text: str) -> str:
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + "…"
