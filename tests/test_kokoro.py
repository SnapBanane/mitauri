import io
import wave

import av
import numpy as np
import pytest

from mitauri import kokoro, speech as speech_module, trace
from mitauri.kokoro import fix_dative, prepare, split_tokens
from mitauri.speech import Speech, flac_bytes


@pytest.mark.parametrize("text, spoken", [
    ("Ich habe es am 12.10. ausgeliehen.", "Ich habe es am zwölften Oktober ausgeliehen."),
    ("Am 1.3.2027 um 9 Uhr", "Am ersten März zweitausendsiebenundzwanzig um neun Uhr"),
    ("Heute ist Montag, der 23. November.", "Heute ist Montag, der dreiundzwanzigste November."),
    ("Draußen sind es -3 °C.", "Draußen sind es minus drei Grad."),
    ("Noch 5 km, also 20 %.", "Noch fünf Kilometer, also zwanzig Prozent."),
    ("Um 11:15 Uhr, Linie 440.", "Um elf Uhr fünfzehn, Linie vierhundertvierzig."),
    ("Mit 120 km/h zum 2. Platz", "Mit einhundertzwanzig Kilometer pro Stunde zum zweiten Platz"),
    ("Seit dem 21. Mai, am 3. Tag", "Seit dem einundzwanzigsten Mai, am dritten Tag"),
])
def test_mitauri_sentences_are_spelled_out_the_way_they_are_said(text, spoken):
    from misaki.de import normalize_text_de
    assert " ".join(fix_dative(normalize_text_de(prepare(text))).split()) == spoken


def test_what_isnt_a_date_or_unit_stays_alone():
    assert prepare("Version 3.14 kostet 182,40 €, 5 mal") == "Version 3.14 kostet 182,40 €, 5 mal"
    assert prepare("U-3 und 3-5") == "U-3 und 3-5"
    assert prepare("am 31.13.") == "am 31.13."  # no thirteenth month


def test_long_phonemes_are_cut_at_spaces_to_fit_the_model():
    space = 16
    ids = ([1] * 300 + [space]) * 3
    parts = split_tokens(ids, space)
    assert all(len(part) <= kokoro.MAX_TOKENS for part in parts)
    assert sum(len(p) for p in parts) == len(ids) - (len(parts) - 1)  # only the space at each cut is dropped
    assert split_tokens([1] * 600, space)[0] == [1] * 510  # no space at all: a hard cut


class FakePiper:
    def synthesize_wav(self, text, output):
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(22_050)
        output.writeframes(b"\1\0" * 10)


class FakeKokoro:
    def __init__(self, seconds=1.0, fails=False):
        self.seconds, self.fails, self.said = seconds, fails, []

    def synthesize(self, text, speed):
        if self.fails:
            raise RuntimeError("onnx broke")
        self.said.append((text, speed))
        return np.zeros(int(self.seconds * kokoro.SAMPLE_RATE), dtype=np.float32)


def speech_with(tmp_path, monkeypatch, voice):
    monkeypatch.setenv("MITAURI_TTS_ENGINE", "kokoro")
    monkeypatch.setattr(kokoro, "KokoroVoice", lambda folder, name, threads: voice)
    speech = Speech(tmp_path)
    speech._voices = {"de": FakePiper(), "en": FakePiper()}
    return speech


def rate(audio: bytes) -> int:
    with wave.open(io.BytesIO(audio)) as file:
        return file.getframerate()


def traced_tts(call):
    heard = []
    stop = trace.subscribe(heard.append)
    try:
        with trace.request("voice"):
            call()
    finally:
        stop()
    return [e for e in heard if e["stage"] == "tts" and e["phase"] == "end"]


def test_kokoro_speaks_german_and_piper_english(tmp_path, monkeypatch):
    monkeypatch.setenv("MITAURI_KOKORO_SPEED", "0.95")
    voice = FakeKokoro()
    speech = speech_with(tmp_path, monkeypatch, voice)
    events = traced_tts(lambda: (speech.synthesize("Guten Morgen.", "de"), speech.synthesize("Hello.", "en")))
    assert rate(speech.synthesize("Guten Morgen.", "de")) == 24_000 and rate(speech.synthesize("Hello.", "en")) == 22_050
    assert voice.said == [("Guten Morgen.", 0.95)]  # the second time came from the cache
    assert [(e["engine"], e["fallback"]) for e in events] == [("kokoro", False), ("piper", False)]


def test_a_failing_kokoro_hands_over_to_piper_and_rests(tmp_path, monkeypatch):
    speech = speech_with(tmp_path, monkeypatch, FakeKokoro(fails=True))
    events = traced_tts(lambda: speech.synthesize("Hallo.", "de"))
    assert rate(speech.synthesize("Hallo.", "de")) == 22_050
    assert events[0]["engine"] == "piper" and events[0]["fallback"] and events[0]["reason"] == "error"
    assert speech._kokoro_rests_until > 0
    events = traced_tts(lambda: speech.synthesize("Noch etwas.", "de"))
    assert events[0]["reason"] == "resting"


def test_a_sentence_slower_than_real_time_is_used_but_piper_takes_the_next(tmp_path, monkeypatch):
    voice = FakeKokoro(seconds=0.0001)  # any real work is slower than this much audio
    speech = speech_with(tmp_path, monkeypatch, voice)
    monkeypatch.setattr(speech_module, "KOKORO_SLOW_RTF", -1.0)
    events = traced_tts(lambda: speech.synthesize("Eins.", "de"))
    assert events[0]["engine"] == "kokoro" and events[0]["slow"]
    assert rate(speech.synthesize("Zwei.", "de")) == 22_050 and len(voice.said) == 1


def test_a_missing_model_means_piper_without_trying_again(tmp_path, monkeypatch):
    calls = []

    def missing(folder, name, threads):
        calls.append(name)
        raise FileNotFoundError(name)

    monkeypatch.setenv("MITAURI_TTS_ENGINE", "kokoro")
    monkeypatch.setattr(kokoro, "KokoroVoice", missing)
    speech = Speech(tmp_path)
    speech._voices = {"de": FakePiper()}
    events = traced_tts(lambda: [speech.synthesize(t, "de") for t in ("A.", "B.")])
    assert calls == ["thorsten"] and [e["reason"] for e in events] == ["unavailable", "unavailable"]


@pytest.mark.parametrize("setting", [None, "piper"])
def test_piper_is_the_default_and_never_loads_kokoro(tmp_path, monkeypatch, setting):
    if setting:
        monkeypatch.setenv("MITAURI_TTS_ENGINE", setting)
    else:
        monkeypatch.delenv("MITAURI_TTS_ENGINE", raising=False)
    monkeypatch.setattr(kokoro, "KokoroVoice", lambda *args: pytest.fail("loaded Kokoro"))
    speech = Speech(tmp_path)
    speech._voices = {"de": FakePiper()}
    events = traced_tts(lambda: speech.synthesize("Hallo.", "de"))
    assert events[0]["engine"] == "piper" and not events[0]["fallback"]


def test_flac_for_groq_is_lossless_and_smaller():
    rng = np.random.default_rng(1)
    audio = (np.sin(np.arange(32_000) / 9) * 0.3 + rng.normal(0, 0.01, 32_000)).astype(np.float32)
    encoded = flac_bytes(audio)
    with av.open(io.BytesIO(encoded)) as file:
        decoded = np.concatenate([frame.to_ndarray().reshape(-1) for frame in file.decode(audio=0)])
    assert encoded[:4] == b"fLaC" and len(encoded) < len(audio) * 2
    assert np.array_equal(decoded, (np.clip(audio, -1, 1) * 32767).astype(np.int16))
