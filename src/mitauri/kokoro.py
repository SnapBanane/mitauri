"""The German Kokoro voice: an 82M-parameter model that sounds far more natural than Piper, at about 9 times the CPU.

The model is Thorsten-Voice/Kokoro (or another German Kokoro fine-tune), exported to ONNX by scripts/export-kokoro.py,
so the server needs no PyTorch. Text goes through the German front end the voice was trained with (misaki's, on
espeak-ng), after a few fixes for how Mitauri writes: dates without a year, units and minus signs.
"""

import json
import re
from pathlib import Path

import numpy as np

SAMPLE_RATE = 24_000
MAX_TOKENS = 510  # the model's limit, and the voicepack has one style row per length up to it
MONTHS = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"]
UNITS = {"km/h": "Kilometer pro Stunde", "°C": "Grad", "°": "Grad", "%": "Prozent", "km": "Kilometer", "kg": "Kilo",
         "cm": "Zentimeter", "mm": "Millimeter", "ml": "Milliliter", "min": "Minuten", "m": "Meter", "g": "Gramm",
         "l": "Liter", "h": "Stunden"}  # not €: the front end reads 182,40 € as Euro and Cent by itself
# After these, an ordinal ends in -en: "am ersten März", "zum zweiten Platz", not "am erste März".
DATIVE = r"\b(?:am|vom|zum|bis zum|seit dem|ab dem|Am|Vom|Zum|Seit dem|Ab dem)"
ORDINAL = r"\w*(?:erste|zweite|dritte|vierte|fünfte|sechste|siebte|achte|neunte|zehnte|elfte|zwölfte|zigste|ßigste|dertste|sendste)"

_DATE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(?!\d)")  # 12.10. without a year; misaki handles 1.3.2027 itself
_DATE_WITH_YEAR = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{4})\b")
_UNIT = re.compile(r"(\d)\s?(" + "|".join(re.escape(u) for u in sorted(UNITS, key=len, reverse=True)) + r")(?![\w/])")
_MINUS = re.compile(r"(?<![\w\d])[-−–](\d)")
_ORDINAL_AFTER_DATIVE = re.compile(DATIVE + r"\s+" + ORDINAL + r"\b")


def prepare(text: str) -> str:
    """Rewrites what the German front end gets wrong. The rest, like numbers and times, it says well by itself."""
    text = _DATE_WITH_YEAR.sub(lambda m: f"{int(m[1])}. {_month(m[2]) or m[2] + '.'} {m[3]}", text)
    text = _DATE.sub(lambda m: f"{int(m[1])}. {_month(m[2])} " if _month(m[2]) else m[0], text)
    text = _UNIT.sub(lambda m: f"{m[1]} {UNITS[m[2]]}", text)
    return _MINUS.sub(r"minus \1", text)


def fix_dative(normalized: str) -> str:
    return _ORDINAL_AFTER_DATIVE.sub(lambda m: m[0] + "n", normalized)


def _month(number: str) -> str | None:
    return MONTHS[int(number) - 1] if 1 <= int(number) <= 12 else None


def split_tokens(ids: list[int], space: int, limit: int = MAX_TOKENS) -> list[list[int]]:
    """Cuts a long phoneme sequence at spaces, so each part fits the model."""
    parts = []
    while len(ids) > limit:
        cut = max((i for i in range(limit) if ids[i] == space), default=limit)
        parts.append(ids[:cut])
        ids = ids[cut + 1 if cut < limit else cut:]
    return parts + [ids] if ids else parts


class KokoroVoice:
    def __init__(self, folder: Path, voice: str, threads: int):
        import onnxruntime as ort
        from misaki import de

        model, pack = folder / f"{voice}.onnx", folder / f"{voice}.bin"
        if not (model.exists() and pack.exists()):
            raise FileNotFoundError(f"No Kokoro voice {voice} in {folder}")
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")  # no busy threads between sentences
        self._session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self._pack = np.fromfile(pack, dtype=np.float32).reshape(MAX_TOKENS, 256)
        self._vocab = json.loads((folder / "config.json").read_text(encoding="utf-8"))["vocab"]  # IPA, also on Windows
        self._normalize = de.normalize_text_de
        self._g2p = de.DEG2P()

    def phonemes(self, text: str) -> str:
        # misaki normalizes again inside, which leaves already spelled-out text alone.
        phonemes, _ = self._g2p(fix_dative(self._normalize(prepare(text))))
        return phonemes.replace("ʏ", "y")  # short ü isn't in Kokoro's vocabulary, y is what it was trained with

    def synthesize(self, text: str, speed: float) -> np.ndarray:
        """Returns float audio at 24 kHz."""
        ids = [self._vocab[c] for c in self.phonemes(text) if c in self._vocab]
        audio = [self._run(part, speed) for part in split_tokens(ids, self._vocab[" "]) if part]
        return np.concatenate(audio) if audio else np.zeros(0, dtype=np.float32)

    def _run(self, ids: list[int], speed: float) -> np.ndarray:
        return self._session.run(None, {
            "tokens": np.array([[0, *ids, 0]], dtype=np.int64),
            "style": self._pack[len(ids) - 1].reshape(1, 256),
            "speed": np.array([speed], dtype=np.float32),
        })[0]
