"""Who is speaking: voices people chose to have recognised, and nobody else's.

A stored voice is an embedding, 192 numbers from which the voice can't be rebuilt. Recordings are never stored, not
even while someone enrolls: each one becomes an embedding and is dropped. Unknown voices are only compared in memory.
Until the owner has enrolled, recognition is off and every voice counts as the owner, as before.

This isn't strong proof of who is speaking, as a recording of the owner would pass. So it only ever takes rights
away, and the door still needs the fingerprint on the phone.
"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import permissions

MODEL = "nemo_en_titanet_small"  # best gap between same and other voices of the models tried, about 30 ms per 3 s
MODEL_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/{MODEL}.onnx"
MODEL_SHA256 = "ad4a1802485d8b34c722d2a9d04249662f2ece5d28a7a039063ca22f515a789e"
SAMPLE_RATE = 16_000
# Below it, a voice is a guest. Measured on the server: other speakers never scored above 0.38 at any length, while
# the same speaker averaged 0.54 at 1.3 s and 0.61 at 1.8 s, so 0.60 turned the owner's short commands into a guest.
# The score log is there to tune it further.
THRESHOLD = float(os.environ.get("MITAURI_SPEAKER_THRESHOLD", "0.45"))
MIN_SPEECH_SECONDS = 0.5  # shorter than this says too little about a voice, so it's a guest
SCORE_LOG_DAYS = 60
CONSENT_SCOPE = "voice mode: recognise who is speaking"

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Speaker:
    role: str  # owner, family, friend or guest
    name: str | None = None
    score: float | None = None
    person: int | None = None
    vector: np.ndarray | None = None  # kept for this request only, for enrolling

    @property
    def is_owner(self) -> bool:
        return self.role == permissions.OWNER

    def label(self) -> str:
        """How the Brain is told who is speaking."""
        if self.name is None:
            return "unbekannter Gast"
        return f"{self.name} ({self.role})"


EVERYONE_IS_OWNER = Speaker(permissions.OWNER)


def is_on() -> bool:
    """Off unless asked for. Every voice then counts as the owner's, and stored voices are kept but not used."""
    return os.environ.get("MITAURI_SPEAKER_ID") == "on"


class Voices:
    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._db = data_dir / "voices.db"
        self._model_path = data_dir / "models" / f"{MODEL}.onnx"
        self._extractor = None
        self._loading = threading.Lock()
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS persons (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('owner', 'family', 'friend')),
                consent_date TEXT NOT NULL, consent_scope TEXT NOT NULL,
                embeddings TEXT NOT NULL, created TEXT NOT NULL, last_seen TEXT)""")
        self._db.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._db)

    # Profiles

    def persons(self) -> list[dict]:
        with self._connect() as db:
            rows = db.execute("SELECT id, name, role, consent_date, created, last_seen FROM persons ORDER BY id").fetchall()
        return [dict(zip(("id", "name", "role", "consent_date", "created", "last_seen"), row)) for row in rows]

    def has_owner(self) -> bool:
        return any(p["role"] == permissions.OWNER for p in self.persons())

    def add(self, name: str, role: str, vectors: list[np.ndarray]) -> int:
        if role not in permissions.ROLES:
            raise ValueError(f"Unknown role {role}")
        if role == permissions.OWNER and self.has_owner():
            raise ValueError("There is an owner already.")
        now = _now()
        with self._connect() as db:
            cursor = db.execute(
                "INSERT INTO persons (name, role, consent_date, consent_scope, embeddings, created) VALUES (?, ?, ?, ?, ?, ?)",
                (name, role, now, CONSENT_SCOPE, json.dumps([np.round(v, 6).tolist() for v in vectors]), now))
            return cursor.lastrowid

    def delete(self, person: int) -> bool:
        with self._connect() as db:
            return db.execute("DELETE FROM persons WHERE id = ?", (person,)).rowcount > 0

    def set_role(self, person: int, role: str) -> None:
        if role not in permissions.ROLES:
            raise ValueError(f"Unknown role {role}")
        if role == permissions.OWNER and self.has_owner():
            raise ValueError("There is an owner already.")
        with self._connect() as db:
            db.execute("UPDATE persons SET role = ? WHERE id = ?", (role, person))

    def find(self, name: str) -> dict | None:
        return next((p for p in self.persons() if p["name"].lower() == name.lower()), None)

    # Recognition

    def embed(self, audio: np.ndarray) -> np.ndarray:
        """audio is 16 kHz float speech. Returns a unit vector."""
        extractor = self._load()
        stream = extractor.create_stream()
        stream.accept_waveform(SAMPLE_RATE, audio)
        stream.input_finished()
        vector = np.array(extractor.compute(stream), dtype=np.float32)
        return vector / np.linalg.norm(vector)

    def identify(self, speech: np.ndarray, enrolling: bool = False) -> Speaker:
        """speech is the voiced part of a recording. Anyone it isn't sure about is a guest.

        Without an owner, everyone is the owner, and the model only runs when an enrollment needs the voice."""
        with self._connect() as db:
            rows = db.execute("SELECT id, name, role, embeddings FROM persons").fetchall()
        has_owner = any(role == permissions.OWNER for _, _, role, _ in rows)
        seconds = len(speech) / SAMPLE_RATE
        if not has_owner:
            vector = self.embed(speech) if enrolling and seconds >= MIN_SPEECH_SECONDS else None
            return Speaker(permissions.OWNER, vector=vector)
        if seconds < MIN_SPEECH_SECONDS:
            self._log_score(None, None, "guest", seconds)
            return Speaker("guest")
        vector = self.embed(speech)
        best = max(((_score(vector, json.loads(stored)), pid, name, role) for pid, name, role, stored in rows))
        score, pid, name, role = best
        decision = role if score >= THRESHOLD else "guest"
        self._log_score(round(score, 3), pid, decision, seconds)
        if decision == "guest":
            return Speaker("guest", score=score, vector=vector)
        with self._connect() as db:
            db.execute("UPDATE persons SET last_seen = ? WHERE id = ?", (_now(), pid))
        return Speaker(role, name, score, pid, vector)

    def preload(self) -> None:
        """Loads the model in the background if there's a voice to recognise, so the first question doesn't wait for it."""
        def load() -> None:
            try:
                self.embed(np.zeros(SAMPLE_RATE, dtype=np.float32) + 1e-4)
            except Exception:
                log.exception("Couldn't load the speaker model; will retry on first use")

        if self.has_owner():
            threading.Thread(target=load, daemon=True).start()

    def similar(self, first: np.ndarray, second: np.ndarray) -> bool:
        return float(first @ second) >= THRESHOLD

    def _load(self):
        with self._loading:
            if self._extractor is None:
                import sherpa_onnx
                if not self._model_path.exists():
                    _download(self._model_path)
                config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(self._model_path), num_threads=2)
                self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            return self._extractor

    def _log_score(self, score: float | None, person: int | None, decision: str, seconds: float) -> None:
        """Only numbers, to tune the threshold: never audio, never words, never a name."""
        path = self._data_dir / "speaker_scores.jsonl"
        line = json.dumps({"time": int(time.time()), "score": score, "best": person, "decision": decision,
                           "speech_seconds": round(seconds, 2)})
        with path.open("a") as log_file:
            log_file.write(line + "\n")
        path.chmod(0o600)

    def prune_scores(self, now: float | None = None) -> None:
        path = self._data_dir / "speaker_scores.jsonl"
        if not path.exists():
            return
        oldest = (now or time.time()) - SCORE_LOG_DAYS * 86400
        kept = []
        for line in path.read_text(errors="replace").splitlines():
            try:
                if json.loads(line)["time"] >= oldest:
                    kept.append(line)
            except (ValueError, KeyError, TypeError):
                continue  # cut off by a power cut, which must not stop the server from starting
        path.write_text("".join(line + "\n" for line in kept))


def _score(vector: np.ndarray, stored: list[list[float]]) -> float:
    """Against the mean of the enrollment recordings, which is steadier than any one of them."""
    mean = np.mean(np.array(stored, dtype=np.float32), axis=0)
    return float(vector @ (mean / np.linalg.norm(mean)))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _download(path: Path) -> None:
    log.info("Downloading the speaker model %s", path.name)
    path.parent.mkdir(exist_ok=True)
    temporary = path.with_suffix(".part")
    urllib.request.urlretrieve(MODEL_URL, temporary)
    if hashlib.sha256(temporary.read_bytes()).hexdigest() != MODEL_SHA256:
        temporary.unlink()
        raise RuntimeError("The speaker model didn't match its checksum")
    temporary.rename(path)


# Enrolling and forgetting by voice. Claude isn't involved, so nothing it reads can enroll or delete anyone.

LEARN = re.compile(r"\blern(?:e|')?\s+meine\s+stimme\b|\bmeine\s+stimme\s+(?:zu\s+)?(?:lernen|kennen\s?lernen|speichern)\b",
                   re.IGNORECASE)
FORGET = re.compile(r"\bvergiss\s+meine\s+stimme\b|\blösch(?:e|')?\s+meine\s+stimme\b|\bmeine\s+stimme\s+(?:vergessen|löschen)\b",
                    re.IGNORECASE)
TYPED_LEARN = ("Deine Stimme lerne ich im Sprachmodus, weil ich sie dafür hören muss. Öffne ihn und sag: "
               "„Mitauri, lern meine Stimme.“")
TYPED_FORGET = ("Sag das bitte im Sprachmodus: „Vergiss meine Stimme.“ Dann weiß ich, wessen Stimme ich löschen soll. "
                "Auf dem Server geht es auch mit: mitauri voices delete NAME")


def typed_reply(text: str) -> str | None:
    """Typed text can't enroll or delete a voice, as it says nothing about whose voice it is. This says how instead."""
    if FORGET.search(text):
        return TYPED_FORGET
    return TYPED_LEARN if LEARN.search(text) else None
YES = {"ja", "ja bitte", "ja klar", "klar", "einverstanden", "okay", "ok", "ja einverstanden", "ja gerne", "gerne"}
SENTENCES = [
    "Heute ist ein schöner Tag, und ich möchte später noch eine Runde spazieren gehen.",
    "Bitte erinnere mich morgen früh daran, die Bücher in die Bibliothek zu bringen.",
    "Wie wird das Wetter am Wochenende, und fährt mein Bus heute pünktlich?",
    "Zwölf Boxkämpfer jagen Viktor quer über den großen Sylter Deich.",
]
STEP_SECONDS = 120
MIN_SAMPLE_SECONDS = 2.0
EXPLAIN = ("Dann speichere ich einen Stimmabdruck von dir: eine Zahlenreihe, an der ich deine Stimme erkenne, aus der "
           "sie sich aber nicht nachbauen lässt. Aufnahmen speichere ich keine, und mit „Vergiss meine Stimme“ löschst "
           "du ihn jederzeit. Bist du einverstanden? Sag Ja oder Nein.")


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\wäöüß ]", " ", text.lower()).split())


class Enrollment:
    """One enrollment at a time, step by step across voice messages, each step valid for 2 minutes."""

    def __init__(self, voices: Voices):
        self._voices = voices
        self._state: dict | None = None

    @property
    def active(self) -> bool:
        if self._state and time.monotonic() - self._state["at"] > STEP_SECONDS:
            self._state = None
        return self._state is not None

    def handle(self, transcript: str, speaker: Speaker, speech_seconds: float) -> str | None:
        """Returns what to say, or None when this message isn't about voices and goes on as usual."""
        if FORGET.search(transcript) and not self.active:
            return self._forget(speaker)
        if not self.active:
            return self._start(speaker) if LEARN.search(transcript) else None
        step = self._state["step"]
        self._state["at"] = time.monotonic()
        if step == "consent":
            if _plain(transcript) not in YES:
                self._state = None
                return "Okay, ich speichere nichts."
            self._state["step"] = "name"
            return "Danke. Wie heißt du?"
        if step == "name":
            name = _plain(transcript).removeprefix("ich heiße ").removeprefix("ich bin ").strip().title()
            if not name or len(name) > 40:
                return "Das habe ich nicht verstanden. Sag bitte nur deinen Namen."
            self._state.update(step="sample", name=name, vectors=[])
            return f"Hallo {name}. Sag mir bitte diese Sätze nach. Der erste: {SENTENCES[0]}"
        return self._sample(speaker, speech_seconds)

    def _start(self, speaker: Speaker) -> str:
        if speaker.name is not None:
            return f"Ich kenne deine Stimme schon, {speaker.name}."
        # The very first voice on the owner's own phone becomes the owner. Everyone after that is a friend.
        role = permissions.OWNER if not self._voices.has_owner() else "friend"
        self._state = {"step": "consent", "role": role, "at": time.monotonic()}
        return EXPLAIN

    def _sample(self, speaker: Speaker, speech_seconds: float) -> str:
        vectors = self._state["vectors"]
        if speaker.person is not None:  # an unclear first request counted as a guest, but these sentences are clear
            self._state = None
            return f"Ich kenne deine Stimme schon, {speaker.name}."
        if speaker.vector is None or speech_seconds < MIN_SAMPLE_SECONDS:
            return f"Das war zu kurz. Bitte noch einmal: {SENTENCES[len(vectors)]}"
        if vectors and not self._voices.similar(vectors[0], speaker.vector):
            return f"Das klang nach einer anderen Stimme. Bitte noch einmal: {SENTENCES[len(vectors)]}"
        vectors.append(speaker.vector)
        if len(vectors) < len(SENTENCES):
            return f"Danke. Der nächste: {SENTENCES[len(vectors)]}"
        name, role = self._state["name"], self._state["role"]
        self._state = None
        self._voices.add(name, role, vectors)
        return f"Fertig, {name}. Ab jetzt erkenne ich deine Stimme. Mit „Vergiss meine Stimme“ lösche ich sie wieder."

    def _forget(self, speaker: Speaker) -> str:
        if speaker.person is None:
            return "Ich kenne deine Stimme nicht, also habe ich auch nichts von dir gespeichert."
        self._voices.delete(speaker.person)
        return f"Erledigt, {speaker.name}. Ich habe deine Stimme gelöscht."
