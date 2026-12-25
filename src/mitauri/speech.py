"""Speech recognition and voices. The voices always run locally.

Piper speaks. With MITAURI_TTS_ENGINE=kokoro, German uses Kokoro (see kokoro.py) instead, and Piper takes
over whenever Kokoro is missing, fails or is slower than real time. English always uses Piper.

With MITAURI_GROQ_API_KEY set, Groq hears instead, which means recordings leave this machine. Only the part of a
clip with speech in it is sent. Local recognition takes over whenever Groq fails, and stays unloaded until then to
free its memory for the voices.

Without a key, Parakeet hears by default: on this laptop it takes about 0.3 s where Whisper small takes 1.4 s, however
short the clip, because Whisper always processes a full 30 s window. Set MITAURI_SPEECH_ENGINE=whisper to
go back, and Whisper also takes over if Parakeet can't load. Whisper still hears very short clips: Parakeet
guesses the language by itself, so on one or two words it turned "Wecker aus" into "Becca aus" and "Ja" into
"Yeah", and those are the words that stop an alarm or answer a question.
"""

import io
import logging
import os
import threading
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import time
import urllib.request
import wave
from pathlib import Path

import httpx
import numpy as np

from . import kokoro, trace

VOICE_ROOT = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
VOICES = {
    "de": ("de/de_DE/thorsten", "de_DE-thorsten"),
    "en": ("en/en_GB/alan", "en_GB-alan"),  # Marlin's voice, as it always answers in English
}
WAITING = {"de": "Moment.", "en": "One moment."}  # said when Claude goes to a tool without a word
SAMPLE_RATE = 16_000
OPUS_RATE = 24_000
OPUS_BITS_PER_SECOND = 32_000
VOICE_CACHE_SIZE = 64  # phrases like "One moment, let me think" come back often, and stay in memory only
VOICE_CACHE_MAX_CHARS = 60
CONFIDENT_LANGUAGE = 0.8
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3"
GROQ_TIMEOUT_SECONDS = 3.0
GROQ_SECOND_TRY_SECONDS = 0.8  # it normally answers in 0.3 s but can take 3, so a slow answer gets raced
GROQ_KEEPALIVE_SECONDS = 300  # httpx hangs up after 5 s, so nearly every question paid for a new TLS handshake
GROQ_REST_SECONDS = 60  # after a failure, so an outage doesn't add the timeout to every request
PARAKEET_MODEL = "nemo-parakeet-tdt-0.6b-v3"
SHORT_CLIP_SECONDS = 2.0  # counts the bit of silence the filter keeps around the words
WHISPER_THREADS = int(os.environ.get("MITAURI_WHISPER_THREADS", min(8, os.cpu_count() or 4)))
KOKORO_THREADS = int(os.environ.get("MITAURI_KOKORO_THREADS", min(4, os.cpu_count() or 4)))
KOKORO_SLOW_RTF = 1.0  # slower than real time means the CPU is busy with something else, and the phone would wait
KOKORO_REST_SECONDS = 300

log = logging.getLogger(__name__)


def speech_engine() -> str:
    """Which engine hears: the one named in the settings, or Groq if there's a key, or Parakeet."""
    chosen = os.environ.get("MITAURI_SPEECH_ENGINE")
    return chosen or ("groq" if os.environ.get("MITAURI_GROQ_API_KEY") else "parakeet")


def tts_engine() -> str:
    # Piper by default: Kokoro sounds better but took 1.8 s for a typical sentence on 4 cores, where Piper takes 0.2.
    return "kokoro" if os.environ.get("MITAURI_TTS_ENGINE") == "kokoro" else "piper"


def kokoro_voice() -> str:
    return os.environ.get("MITAURI_KOKORO_VOICE", "thorsten")


def kokoro_speed() -> float:
    return float(os.environ.get("MITAURI_KOKORO_SPEED", "1.0"))


def float_wav(audio: np.ndarray, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
    return buffer.getvalue()


def flac_bytes(audio: np.ndarray) -> bytes:
    """Lossless, so Groq hears exactly the same, at about 60 % of a WAV's size for the slower home upload."""
    import av
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="flac") as file:
        stream = file.add_stream("flac", rate=SAMPLE_RATE, layout="mono")
        frame = av.AudioFrame.from_ndarray((np.clip(audio, -1, 1) * 32767).astype(np.int16).reshape(1, -1), format="s16", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        for packet in [*stream.encode(frame), *stream.encode(None)]:
            file.mux(packet)
    return buffer.getvalue()


def opus_bytes(wav: bytes) -> bytes:
    """A voice as Ogg/Opus: about a tenth of the WAV, which matters on the home upload and on mobile data.

    Takes about 20 ms for a 2 s sentence. 32 kbit/s is far more than a single voice needs."""
    import av
    with wave.open(io.BytesIO(wav)) as source:
        rate = source.getframerate()
        samples = np.frombuffer(source.readframes(source.getnframes()), dtype=np.int16).reshape(1, -1)
    buffer = io.BytesIO()
    with av.open(buffer, "w", format="ogg") as file:
        stream = file.add_stream("libopus", rate=OPUS_RATE, layout="mono", options={"application": "voip", "compression_level": "5"})
        stream.bit_rate = OPUS_BITS_PER_SECOND
        resampler = av.AudioResampler("s16", "mono", OPUS_RATE)
        frame = av.AudioFrame.from_ndarray(samples, format="s16", layout="mono")
        frame.sample_rate = rate
        for resampled in [*resampler.resample(frame), *resampler.resample(None)]:
            file.mux(stream.encode(resampled))
        file.mux(stream.encode(None))
    return buffer.getvalue()


def voice_files(language: str) -> tuple[str, str]:
    """Where a voice lives. Medium is for small servers: a sentence took 3.15 s with high and 0.40 s with medium on 2 Arm cores."""
    # Alan doesn't exist in high.
    quality = "medium" if language == "en" or os.environ.get("MITAURI_VOICE_QUALITY") == "medium" else "high"
    folder, name = VOICES[language]
    return f"{folder}/{quality}", f"{name}-{quality}"


def wav_bytes(audio: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(SAMPLE_RATE)
        output.writeframes((audio * 32767).astype(np.int16).tobytes())
    return buffer.getvalue()


def choose_language(language: str, confidence: float, scores: dict[str, float]) -> str:
    """Short clips can fool detection, so unless it's sure, pick between the languages with voices."""
    if confidence >= CONFIDENT_LANGUAGE:
        return language
    return max(VOICES, key=lambda known: scores.get(known, 0))


def only_speech(audio: np.ndarray) -> np.ndarray:
    """Cuts the clip down to its speech. Parakeet would otherwise hear words in silence, like "Thank you."."""
    from faster_whisper.vad import get_speech_timestamps
    spoken = get_speech_timestamps(audio) if audio.size else []
    return audio[spoken[0]["start"]:spoken[-1]["end"]] if spoken else audio[:0]


class Speech:
    def __init__(self, data_dir: Path):
        self._voice_dir = data_dir / "voices"
        # Separate, so a voice being generated never holds up hearing, or the other way round.
        self._hearing = threading.Lock()
        self._speaking = threading.Lock()
        self._parakeet = None
        engine = self._engine = speech_engine()
        self._parakeet_failed = engine != "parakeet"
        # Taken out of the environment, so Claude and the tools it starts never inherit the key.
        key = os.environ.pop("MITAURI_GROQ_API_KEY", "")
        self._groq_key = key if engine == "groq" else ""
        self._groq_client = httpx.Client(
            timeout=GROQ_TIMEOUT_SECONDS, limits=httpx.Limits(keepalive_expiry=GROQ_KEEPALIVE_SECONDS))
        self._groq_rests_until = 0.0
        self._groq_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="groq")
        self._voice_cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self._whisper = None
        self._detector = None
        self._voices = {}
        self._kokoro: kokoro.KokoroVoice | None = None
        self._kokoro_failed = tts_engine() != "kokoro"
        self._kokoro_rests_until = 0.0

    def preload(self) -> None:
        """Loads in the background, so the first request doesn't wait for it."""
        threading.Thread(target=self._preload, daemon=True).start()

    def _preload(self) -> None:
        try:
            # The first run through each model is much slower than the rest, so it's spent here.
            with self._hearing:
                silence = np.zeros(SAMPLE_RATE, dtype=np.float32)
                only_speech(silence)
                if not self._groq_key:
                    if parakeet := self._load_parakeet():
                        parakeet.recognize(silence, sample_rate=SAMPLE_RATE)
                    list(self._load_whisper().transcribe(silence, language="de", beam_size=1)[0])
                if os.environ.get("MITAURI_SPEECH_LANGUAGE") == "auto":
                    self._load_detector()
            for language in VOICES:
                self.synthesize(WAITING[language], language)  # also has it ready in the cache
            log.info("Speech models ready: %s and %s", self._engine.capitalize(), ", ".join(self.voice_names()))
        except Exception:
            log.exception("Couldn't load the speech models; will retry on first use")

    def transcribe(self, pcm: bytes) -> tuple[str, str]:
        """Takes 16 kHz mono 16-bit audio and returns the text and its language."""
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
        with self._hearing:
            language = os.environ.get("MITAURI_SPEECH_LANGUAGE", "de")
            if language == "auto":
                language = self._detect_language(audio)
            return self._recognise(audio, language), language

    def voice_names(self) -> list[str]:
        names = [voice_files(language)[1] for language in VOICES]
        if self._kokoro is not None:
            names[0] = f"Kokoro {kokoro_voice()} (Piper {names[0]} if needed)"
        return names

    def _groq_once(self, audio: tuple[str, bytes, str], language: str) -> str:
        response = self._groq_client.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {self._groq_key}"},
            files={"file": audio},
            data={"model": GROQ_MODEL, "language": language, "response_format": "json", "temperature": "0"},
        )
        response.raise_for_status()
        return response.json()["text"].strip()

    def _ask_groq(self, speech: np.ndarray, language: str) -> str | None:
        """Returns the text, or None if local recognition has to do it."""
        if time.monotonic() < self._groq_rests_until:
            return None
        try:
            upload = ("speech.flac", flac_bytes(speech), "audio/flac")
        except Exception:
            log.exception("Couldn't make FLAC, so Groq gets WAV")
            upload = ("speech.wav", wav_bytes(speech), "audio/wav")
        deadline = time.monotonic() + GROQ_TIMEOUT_SECONDS
        running = {self._groq_pool.submit(self._groq_once, upload, language)}
        second_try = False
        failure: Exception | None = None
        while running and failure is None:
            left = deadline - time.monotonic()
            done, running = wait(
                running, timeout=max(0, GROQ_SECOND_TRY_SECONDS if not second_try else left), return_when=FIRST_COMPLETED,
            )
            for future in done:
                try:
                    return future.result()
                except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as error:
                    if not running:
                        failure = error
            if not done:
                if not second_try:
                    second_try = True
                    running.add(self._groq_pool.submit(self._groq_once, upload, language))
                else:
                    failure = TimeoutError()
        self._groq_rests_until = time.monotonic() + GROQ_REST_SECONDS
        # Only the kind of failure, as an error's text could carry what was said.
        status = failure.response.status_code if isinstance(failure, httpx.HTTPStatusError) else type(failure).__name__
        log.warning("Groq failed (%s), so this machine hears for the next %s s", status, GROQ_REST_SECONDS)
        return None

    def _recognise(self, audio: np.ndarray, language: str = "de") -> str:
        if self._groq_key:
            speech = only_speech(audio)
            if not speech.size:
                return ""
            trace.note(engine="groq", speech_seconds=round(speech.size / SAMPLE_RATE, 2))
            text = self._ask_groq(speech, language)
            if text is not None:
                return text
            trace.note(status="fallback")
        parakeet = self._load_parakeet()
        if parakeet is not None:
            speech = only_speech(audio)
            if not speech.size:
                return ""
            if speech.size >= SHORT_CLIP_SECONDS * SAMPLE_RATE:
                trace.note(engine="parakeet")
                return parakeet.recognize(speech, sample_rate=SAMPLE_RATE).strip()
        trace.note(engine="whisper")
        segments, _ = self._load_whisper().transcribe(
            audio, language=language, beam_size=1, vad_filter=True,
            condition_on_previous_text=False, without_timestamps=True,
        )
        return " ".join(s.text.strip() for s in segments).strip()

    def _detect_language(self, audio: np.ndarray) -> str:
        """Uses the tiny model, because detecting with the main one adds over a second."""
        language, confidence, ranked = self._load_detector().detect_language(audio)
        return choose_language(language, confidence, dict(ranked))

    def synthesize(self, text: str, language: str) -> bytes:
        """Returns WAV audio, using the English voice for languages without their own."""
        with trace.stage("tts", chars=len(text)) as info:
            return self._synthesize(text, language, info)

    def _synthesize(self, text: str, language: str, info: dict) -> bytes:
        with self._speaking:
            voice = self._kokoro_for(language)
            wanted = language == "de" and tts_engine() == "kokoro"
            info.update(engine="kokoro" if voice else "piper", fallback=wanted and voice is None)
            if info["fallback"]:
                info["reason"] = "unavailable" if self._kokoro_failed else "resting"
            key = (info["engine"], language, text)
            if key in self._voice_cache:
                self._voice_cache.move_to_end(key)
                info["cached"] = True
                return self._voice_cache[key]
            audio = self._speak_kokoro(voice, text, info) if voice else None
            if audio is None:
                audio = self._speak_piper(text, language)
            if len(text) <= VOICE_CACHE_MAX_CHARS:
                self._voice_cache[(info["engine"], language, text)] = audio  # Piper's, if Kokoro just failed
                if len(self._voice_cache) > VOICE_CACHE_SIZE:
                    self._voice_cache.popitem(last=False)
        return audio

    def _kokoro_for(self, language: str) -> kokoro.KokoroVoice | None:
        """The Kokoro voice if it should speak now: German, set up, and not resting after an error or slow sentence."""
        if language != "de" or self._kokoro_failed or time.monotonic() < self._kokoro_rests_until:
            return None
        if self._kokoro is None:
            try:
                self._kokoro = kokoro.KokoroVoice(self._voice_dir / "kokoro", kokoro_voice(), KOKORO_THREADS)
            except Exception:
                self._kokoro_failed = True  # until the next start, so a missing model doesn't cost every sentence
                log.exception("Couldn't load the Kokoro voice, so Piper speaks German")
                return None
        return self._kokoro

    def _speak_kokoro(self, voice: kokoro.KokoroVoice, text: str, info: dict) -> bytes | None:
        started = time.perf_counter()
        try:
            audio = voice.synthesize(text, kokoro_speed())
        except Exception:
            self._kokoro_rests_until = time.monotonic() + KOKORO_REST_SECONDS
            log.exception("Kokoro failed, so Piper speaks for the next %s s", KOKORO_REST_SECONDS)
            info.update(engine="piper", fallback=True, reason="error")
            return None
        seconds = len(audio) / kokoro.SAMPLE_RATE
        rtf = (time.perf_counter() - started) / seconds if seconds else 0.0
        info["rtf"] = round(rtf, 2)
        if rtf > KOKORO_SLOW_RTF:
            # This sentence is done already, so it's used; the next ones would keep the phone waiting.
            self._kokoro_rests_until = time.monotonic() + KOKORO_REST_SECONDS
            log.warning("Kokoro was slower than real time (%.2f), so Piper speaks for the next %s s", rtf, KOKORO_REST_SECONDS)
            info["slow"] = True
        return float_wav(audio, kokoro.SAMPLE_RATE)

    def _speak_piper(self, text: str, language: str) -> bytes:
        buffer = io.BytesIO()
        voice = self._load_voice(language if language in VOICES else "en")
        with wave.open(buffer, "wb") as output:
            voice.synthesize_wav(text, output)
        return buffer.getvalue()

    def _load_parakeet(self):
        if self._parakeet is None and not self._parakeet_failed:
            try:
                import onnx_asr
                self._parakeet = onnx_asr.load_model(PARAKEET_MODEL, quantization="int8")
            except Exception:
                self._parakeet_failed = True
                log.exception("Couldn't load Parakeet, so Whisper takes over")
        return self._parakeet

    def _load_whisper(self):
        if self._whisper is None:
            from faster_whisper import WhisperModel
            size = os.environ.get("MITAURI_WHISPER_MODEL", "small")
            self._whisper = WhisperModel(size, device="cpu", compute_type="int8", cpu_threads=WHISPER_THREADS)
        return self._whisper

    def _load_detector(self):
        if self._detector is None:
            from faster_whisper import WhisperModel
            self._detector = WhisperModel("tiny", device="cpu", compute_type="int8")
        return self._detector

    def _load_voice(self, language: str):
        if language not in self._voices:
            from piper import PiperVoice
            folder, name = voice_files(language)
            self._voice_dir.mkdir(exist_ok=True)
            for suffix in (".onnx", ".onnx.json"):
                path = self._voice_dir / f"{name}{suffix}"
                if not path.exists():
                    log.info("Downloading %s", path.name)
                    temporary = path.with_suffix(path.suffix + ".part")
                    urllib.request.urlretrieve(f"{VOICE_ROOT}/{folder}/{name}{suffix}", temporary)
                    temporary.rename(path)
            self._voices[language] = PiperVoice.load(str(self._voice_dir / f"{name}.onnx"))
        return self._voices[language]
