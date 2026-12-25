"""Always-on voice for a computer at the desk: say "Hey Jarvis", or "Jarvis" anywhere in a sentence.

Listening happens here and costs about 3 % of one core: two small wake-word models on one thread at low priority,
nothing on the GPU. Until one of them hears Jarvis, no audio leaves this computer; the last few seconds only live in
memory, so a sentence that ends in "Jarvis" is heard whole. Then the recording goes to the server like the phone's,
over Tailscale, where speech recognition and speaker recognition run. The server answers sentence by sentence in
text, and this computer speaks each one with Kokoro while the next is still being written.

Set up with `mitauri pair-desk` on the server and `mitauri-desk setup SERVER CODE` here. Settings are in
settings.json next to the key: which microphone and speaker to use, and how eager the wake words are.
"""

import argparse
import collections
import ctypes
import hashlib
import json
import logging
import os
import queue
import sys
import tarfile
import threading
import urllib.request
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import numpy as np

from .config import API_PORT

RATE = 16_000
FRAME = 1280  # 80 ms, what openWakeWord takes
FRAMES_PER_SECOND = RATE // FRAME
PREROLL_FRAMES = 5 * FRAMES_PER_SECOND  # kept in memory only, for sentences that end in "Jarvis"
GAP_FRAMES = 6  # this much quiet (0.5 s) separates one sentence from the one before
END_FRAMES = 11  # and this much after speech ends the recording (0.9 s)
PREPARE_FRAMES = 3  # after 0.24 s of quiet the server already starts hearing, so the rest of the wait hides that time
WAIT_FRAMES = 4 * FRAMES_PER_SECOND  # after "Hey Jarvis", how long to wait for the question
MAX_FRAMES = 15 * FRAMES_PER_SECOND
MIN_LEVEL = 250.0  # int16 RMS below which nothing counts as speech, however quiet the room
SPEECH_RATIO = 3.0  # speech is this many times louder than the room's floor
KWS_MODEL = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
KWS_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/{KWS_MODEL}.tar.bz2"
KWS_SHA256 = "f170013b4716e41b62b9bfd809687c207cef798ef9bc6534d524e17af9b6561a"
# "Jarvis" in the model's BPE tokens, and how a German speaker's Jarvis also comes out. With these and the
# defaults below, synthetic German speech woke it in 11 of 18 sentences with Jarvis and in none of 30 without.
KWS_KEYWORDS = ["▁JA R VI S", "▁JA VI S", "▁JE R VI S", "▁JA R VE S", "▁CHA R VI S"]
DEFAULTS = {
    "microphone": None,  # part of the device name; None is Windows' default microphone
    "speaker": "Voicemeeter AUX Input",
    "kokoro_voice": "thorsten",
    "kokoro_speed": 1.0,
    "kokoro_threads": 8,  # only used while speaking, about 0.4 s a sentence on 8 threads
    "volume": 1.0,  # 1 is as loud as the sound card allows without distortion; more squeezes it louder still
    "hey_jarvis_threshold": 0.5,
    "jarvis_threshold": 0.05,  # lower wakes more easily; at 0.03, "Das ist ja wirklich viel" woke it too
    "jarvis_boost": 3.5,
}
UNREACHABLE = "Ich erreiche den Server gerade nicht."
NOT_PAIRED = "Dieser Computer ist nicht mehr mit Mitauri verbunden."

log = logging.getLogger(__name__)


def folder() -> Path:
    base = os.environ.get("LOCALAPPDATA") or Path.home() / ".local/share"
    return Path(os.environ.get("MITAURI_DESK_DIR", Path(base) / "mitauri-desk"))


def settings(directory: Path) -> dict:
    path = directory / "settings.json"
    if not path.exists():
        path.write_text(json.dumps(DEFAULTS, indent=2), encoding="utf-8")
    return {**DEFAULTS, **json.loads(path.read_text(encoding="utf-8"))}


# Finding where a sentence starts and ends, from loudness alone

def level(frame: np.ndarray) -> float:
    return float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))


def noise_floor(levels: list[float]) -> float:
    """The room's own loudness: what most of the last seconds were at their quietest."""
    return float(np.percentile(levels, 20)) if levels else MIN_LEVEL


def is_speech(value: float, floor: float) -> bool:
    return value > max(floor * SPEECH_RATIO, MIN_LEVEL)


def utterance_start(levels: list[float], floor: float) -> int:
    """Where the sentence that was just heard began: after the last half second of quiet."""
    quiet = 0
    for index in range(len(levels) - 1, -1, -1):
        quiet = 0 if is_speech(levels[index], floor) else quiet + 1
        if quiet >= GAP_FRAMES:
            return index + quiet - 2  # a little quiet before the first word helps speech recognition
    return 0


class Endpointer:
    """Decides when the speaker is done: after speech and then quiet, or nothing said for a while, or too long."""

    def __init__(self, floor: float, heard_speech: bool):
        self.floor = floor
        self.heard_speech = heard_speech
        self.quiet = 0
        self.frames = 0

    @property
    def pausing(self) -> bool:
        """True once per pause, early in it: probably the end, but the speaker may still go on."""
        return self.heard_speech and self.quiet == PREPARE_FRAMES

    def done(self, value: float) -> bool:
        self.frames += 1
        if is_speech(value, self.floor):
            self.heard_speech, self.quiet = True, 0
        else:
            self.quiet += 1
        if self.frames >= MAX_FRAMES:
            return True
        return self.quiet >= END_FRAMES if self.heard_speech else self.frames >= WAIT_FRAMES


# The wake words

class Wake:
    def __init__(self, directory: Path, chosen: dict):
        import openwakeword
        import sherpa_onnx
        from openwakeword.model import Model

        openwakeword.utils.download_models(["hey_jarvis"])
        self._hey = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        self._hey_threshold = chosen["hey_jarvis_threshold"]
        model = _kws_model(directory / "models")
        keywords = model / "jarvis.txt"
        keywords.write_text("".join(f"{tokens} @JARVIS\n" for tokens in KWS_KEYWORDS), encoding="utf-8")
        self._spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(model / "tokens.txt"),
            encoder=str(model / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            decoder=str(model / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            joiner=str(model / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
            num_threads=1, keywords_file=str(keywords), keywords_score=chosen["jarvis_boost"],
            keywords_threshold=chosen["jarvis_threshold"], provider="cpu")
        self._stream = self._spotter.create_stream()

    def heard(self, frame: np.ndarray) -> str | None:
        """ "hey" after "Hey Jarvis", which comes before the question, "jarvis" for Jarvis anywhere in a sentence."""
        hey = self._hey.predict(frame)["hey_jarvis"] >= self._hey_threshold
        self._stream.accept_waveform(RATE, frame.astype(np.float32) / 32768)
        while self._spotter.is_ready(self._stream):
            self._spotter.decode_stream(self._stream)
        anywhere = bool(self._spotter.get_result(self._stream))
        if not (hey or anywhere):
            return None
        log.info("Woke up (%s)", "hey jarvis" if hey else "jarvis")
        self.reset()
        return "hey" if hey else "jarvis"

    def reset(self) -> None:
        self._hey.reset()
        self._spotter.reset_stream(self._stream)


def _kws_model(models: Path) -> Path:
    target = models / KWS_MODEL
    if target.exists():
        return target
    models.mkdir(parents=True, exist_ok=True)
    archive = models / f"{KWS_MODEL}.tar.bz2"
    log.info("Downloading the Jarvis keyword model")
    urllib.request.urlretrieve(KWS_URL, archive)
    if hashlib.sha256(archive.read_bytes()).hexdigest() != KWS_SHA256:
        archive.unlink()
        raise RuntimeError("The keyword model didn't match its checksum")
    with tarfile.open(archive) as file:
        file.extractall(models, filter="data")
    archive.unlink()
    return target


# Speaking

def find_device(name: str | None, output: bool) -> int | None:
    """The first device whose name contains name, or None for Windows' default."""
    if not name:
        return None
    import sounddevice
    channels = "max_output_channels" if output else "max_input_channels"
    for index, device in enumerate(sounddevice.query_devices()):
        if name.lower() in device["name"].lower() and device[channels] > 0:
            return index
    raise SystemExit(f"No {'speaker' if output else 'microphone'} called {name}. See: mitauri-desk devices")


def chime(rate: int) -> np.ndarray:
    """A soft rising two-note sound, so you know Jarvis is listening."""
    notes = []
    for frequency in (660, 880):
        t = np.arange(int(0.09 * rate)) / rate
        notes.append(np.sin(2 * np.pi * frequency * t) * np.hanning(len(t)) * 0.25)
    return np.concatenate(notes).astype(np.float32)


def louder(audio: np.ndarray, volume: float) -> np.ndarray:
    """Brings every sentence to the same loudness. Above 1, a soft limiter makes it louder without crackling."""
    peak = float(np.abs(audio).max()) if audio.size else 0.0
    if peak == 0.0:
        return audio
    scaled = audio / peak * 0.95 * volume
    return (np.tanh(scaled) / np.tanh(0.95 * volume) * 0.95).astype(np.float32) if volume > 1 else scaled.astype(np.float32)


class Mouth:
    """Speaks sentences in order: one thread makes the next sentence while the other plays the current one.

    stop() cuts it off, also what's still on its way: every answer has a number, and only the newest one is spoken.
    """

    def __init__(self, voice, speed: float, volume: float, device: int | None, rate: int):
        self._voice, self._speed, self._volume, self._device, self._rate = voice, speed, volume, device, rate
        self._texts: queue.Queue[tuple[int, str]] = queue.Queue()
        self._sounds: queue.Queue[tuple[int, np.ndarray, str]] = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0
        self._answer = 0
        self.saying = ""  # the sentence being played, so its own "Jarvis" can't wake the computer
        threading.Thread(target=self._make, daemon=True).start()
        threading.Thread(target=self._play, daemon=True).start()

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._pending > 0

    def new_answer(self) -> int:
        with self._lock:
            return self._answer

    def say(self, text: str, answer: int) -> None:
        with self._lock:
            if answer != self._answer:
                return
            self._pending += 1
        self._texts.put((answer, text))

    def sound(self, audio: np.ndarray) -> None:
        with self._lock:
            self._pending += 1
            answer = self._answer
        self._sounds.put((answer, audio, ""))

    def stop(self) -> None:
        import sounddevice
        with self._lock:
            self._answer += 1
        sounddevice.stop()
        log.info("Interrupted")

    def _make(self) -> None:
        while True:
            answer, text = self._texts.get()
            if answer != self.new_answer():
                self._done()
                continue
            try:
                self._sounds.put((answer, louder(self._voice.synthesize(text, self._speed), self._volume), text))
            except Exception:
                log.exception("Couldn't speak a sentence")
                self._done()

    def _play(self) -> None:
        import sounddevice
        while True:
            answer, audio, text = self._sounds.get()
            try:
                if answer == self.new_answer():
                    self.saying = text
                    sounddevice.play(audio, self._rate, device=self._device, blocking=True)
            except Exception:
                log.exception("Couldn't play")
            finally:
                self.saying = ""
                self._done()

    def _done(self) -> None:
        with self._lock:
            self._pending -= 1


# Talking to the server

def prepare(server: str, device: str, key, pcm: bytes) -> None:
    """Lets the server start hearing before the recording ends. It acts on nothing until ask() sends the whole one."""
    from .listener import auth_header
    headers = {"X-Mitauri-Auth": auth_header(key, device, "POST", "/voice-prepare", pcm)}
    try:
        with urlopen(Request(f"http://{server}:{API_PORT}/voice-prepare", data=pcm, headers=headers), timeout=5):
            pass
    except (URLError, OSError):
        pass  # only saves time; the recording that follows still gets heard


def ask(server: str, device: str, key, pcm: bytes):
    """Yields the server's events: the transcript, each sentence of the reply, and the whole reply at the end."""
    from .listener import auth_header
    headers = {"X-Mitauri-Auth": auth_header(key, device, "POST", "/voice", pcm), "X-Mitauri-Voice": "client"}
    with urlopen(Request(f"http://{server}:{API_PORT}/voice", data=pcm, headers=headers), timeout=120) as response:
        for line in response:
            if line.strip():
                yield json.loads(line)


def answer(server: str, device: str, key, pcm: bytes, mouth: Mouth) -> None:
    """Runs next to the listening, so a new "Jarvis" can cut this answer off while it's still being written."""
    number = mouth.new_answer()
    try:
        for event in ask(server, device, key, pcm):
            if number != mouth.new_answer():
                return  # interrupted: the rest of this answer isn't wanted any more
            if "sentence" in event:
                mouth.say(event["sentence"], number)
            elif "transcript" in event:
                log.info("Heard %d characters", len(event["transcript"]))  # what was said stays out of the log
    except HTTPError as error:
        log.warning("The server refused (%s)", error.code)
        mouth.say(NOT_PAIRED if error.code == 401 else UNREACHABLE, number)
    except (URLError, OSError, ValueError) as error:
        log.warning("Can't reach the server: %s", error)
        mouth.say(UNREACHABLE, number)


# Running

def listen(directory: Path) -> None:
    from cryptography.hazmat.primitives import serialization
    import sounddevice
    from .kokoro import SAMPLE_RATE, KokoroVoice
    from .listener import is_on_tailnet

    try:
        config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
        key = serialization.load_pem_private_key((directory / "key.pem").read_bytes(), password=None)
    except OSError:
        raise SystemExit("Not set up yet: run mitauri pair-desk on the server, then mitauri-desk setup SERVER CODE")
    if not is_on_tailnet(config["server"]):
        raise SystemExit("The saved server isn't a Tailscale address.")
    chosen = settings(directory)
    voice = KokoroVoice(directory / "voices" / "kokoro", chosen["kokoro_voice"], chosen["kokoro_threads"])
    voice.synthesize("Hallo.", 1.0)  # the first run is slow, so it happens now and not at the first answer
    mouth = Mouth(voice, chosen["kokoro_speed"], chosen["volume"], find_device(chosen["speaker"], output=True), SAMPLE_RATE)
    wake = Wake(directory, chosen)
    beep = chime(SAMPLE_RATE)
    frames: queue.Queue[np.ndarray] = queue.Queue(maxsize=10 * FRAMES_PER_SECOND)

    def on_audio(data, count, timing, status) -> None:
        try:
            frames.put_nowait(data[:, 0].copy())
        except queue.Full:
            pass  # only if this computer is so busy that listening falls behind

    recent: collections.deque[np.ndarray] = collections.deque(maxlen=PREROLL_FRAMES)
    with sounddevice.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME,
                                 device=find_device(chosen["microphone"], output=False), callback=on_audio):
        log.info("Listening for Jarvis, answers from %s", config["server"])
        while True:
            frame = frames.get()
            recent.append(frame)
            woke = wake.heard(frame)
            if mouth.busy and "jarvis" in mouth.saying.lower():
                continue  # the answer itself said Jarvis, and the microphone heard it
            if not woke:
                continue
            if mouth.busy:
                mouth.stop()  # "Jarvis" while it's talking cuts it off, and what follows is the new question
            levels = [level(f) for f in recent]
            floor = noise_floor(levels)
            recording = list(recent)[utterance_start(levels, floor):]
            mouth.sound(beep)
            # After "Hey Jarvis" the question is still to come; a "Jarvis" mid-sentence is in the middle of one.
            end = Endpointer(floor, heard_speech=woke == "jarvis")
            while not end.done(level(frame := frames.get())):
                recording.append(frame)
                if end.pausing:
                    threading.Thread(target=prepare, daemon=True, args=(
                        config["server"], config["device"], key, np.concatenate(recording).tobytes())).start()
            recording.append(frame)
            threading.Thread(target=answer, daemon=True,
                             args=(config["server"], config["device"], key, np.concatenate(recording).tobytes(), mouth)).start()
            recent.clear()


def lower_priority() -> None:
    """Below normal, so a game or a build always comes first."""
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)
    else:
        os.nice(10)


def main() -> None:
    parser = argparse.ArgumentParser(prog="mitauri-desk")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="listen for Jarvis, for the logon task")
    set_up = commands.add_parser("setup", help="connect to the server with a code from mitauri pair-desk")
    set_up.add_argument("server", help="the server's Tailscale address")
    set_up.add_argument("code")
    commands.add_parser("devices", help="list microphones and speakers, for settings.json")
    say = commands.add_parser("say", help="speak a sentence, to check the speaker")
    say.add_argument("text", nargs="?", default="Hallo, hier ist Marlin. Ich höre dich.")
    args = parser.parse_args()
    directory = folder()
    directory.mkdir(parents=True, exist_ok=True)
    handlers = [RotatingFileHandler(directory / "desk.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
    if sys.stderr is not None:
        handlers.append(logging.StreamHandler())
    else:  # pythonw has no console, and download progress bars would crash writing to it
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)
    if args.command == "setup":
        from .listener import setup
        print(f"Connected as {setup(args.server, args.code, directory, name='desk')}.")
        settings(directory)
    elif args.command == "devices":
        import sounddevice
        for index, device in enumerate(sounddevice.query_devices()):
            kinds = [k for k, n in (("microphone", "max_input_channels"), ("speaker", "max_output_channels")) if device[n]]
            print(f"{index:3} {', '.join(kinds):20} {device['name']}")
    elif args.command == "say":
        from .kokoro import SAMPLE_RATE, KokoroVoice
        import sounddevice
        chosen = settings(directory)
        voice = KokoroVoice(directory / "voices" / "kokoro", chosen["kokoro_voice"], chosen["kokoro_threads"])
        sounddevice.play(louder(voice.synthesize(args.text, chosen["kokoro_speed"]), chosen["volume"]), SAMPLE_RATE,
                         device=find_device(chosen["speaker"], output=True), blocking=True)
    else:
        lower_priority()
        try:
            listen(directory)
        except Exception:
            log.exception("Stopped")
            raise


if __name__ == "__main__":
    main()
