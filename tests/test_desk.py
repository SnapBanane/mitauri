import asyncio
import json

import numpy as np
from aiohttp import ClientSession

from mitauri import desk
from mitauri.api import Api
from mitauri.auth import Devices
from test_api import BASE, PORT, PUBLIC_B64, FakeBrain, FakeSpeech, signed

QUIET, LOUD = 50.0, 3000.0


def test_a_sentence_starts_after_the_last_half_second_of_quiet():
    levels = [LOUD] * 5 + [QUIET] * 8 + [LOUD] * 20  # someone else talking, a pause, then "Wie wird das Wetter, Jarvis"
    floor = desk.noise_floor(levels)
    assert desk.utterance_start(levels, floor) == 13 - 2  # the second sentence, with a little quiet before it
    assert desk.utterance_start([LOUD] * 30, floor) == 0  # talking all along: everything kept is used


def test_short_pauses_inside_a_sentence_dont_cut_it():
    levels = [QUIET] * 10 + [LOUD] * 10 + [QUIET] * 3 + [LOUD] * 10
    assert desk.utterance_start(levels, desk.noise_floor(levels)) == 8


def test_after_hey_jarvis_it_waits_for_the_question():
    end = desk.Endpointer(QUIET, heard_speech=False)
    assert not any(end.done(QUIET) for _ in range(desk.END_FRAMES * 2))  # a pause before the question is fine
    assert not any(end.done(LOUD) for _ in range(20))
    assert [end.done(QUIET) for _ in range(desk.END_FRAMES)][-1]  # 0.9 s of quiet after it ends the recording


def test_after_jarvis_at_the_end_of_a_sentence_it_stops_soon():
    end = desk.Endpointer(QUIET, heard_speech=True)
    results = [end.done(QUIET) for _ in range(desk.END_FRAMES)]
    assert results[-1] and not any(results[:-1])


def test_nothing_said_or_too_long_ends_the_recording_too():
    end = desk.Endpointer(QUIET, heard_speech=False)
    assert sum(not end.done(QUIET) for _ in range(desk.WAIT_FRAMES)) == desk.WAIT_FRAMES - 1
    end = desk.Endpointer(QUIET, heard_speech=False)
    assert sum(not end.done(LOUD) for _ in range(desk.MAX_FRAMES)) == desk.MAX_FRAMES - 1


def test_a_quiet_room_isnt_speech_and_a_noisy_one_raises_the_bar():
    assert not desk.is_speech(200, desk.noise_floor([10.0] * 50))  # under the absolute minimum
    assert not desk.is_speech(1500, 600) and desk.is_speech(2000, 600)


def test_settings_are_created_with_the_defaults_and_kept(tmp_path):
    assert desk.settings(tmp_path)["speaker"] == "Voicemeeter AUX Input"
    (tmp_path / "settings.json").write_text(json.dumps({"microphone": "C922"}), encoding="utf-8")
    chosen = desk.settings(tmp_path)
    assert chosen["microphone"] == "C922" and chosen["kokoro_threads"] == 8


def test_the_chime_is_short_and_soft():
    sound = desk.chime(24_000)
    assert len(sound) < 24_000 * 0.25 and np.abs(sound).max() <= 0.25


import pytest  # noqa: E402

from mitauri.api import SentenceSplitter, without_wake_word  # noqa: E402


@pytest.mark.parametrize("heard, meant", [
    ("Hi Javis, wie spät ist es?", "wie spät ist es?"),
    ("Hey Jarvis. Wie wird das Wetter?", "Wie wird das Wetter?"),
    ("Jarvis, mach das Licht an.", "mach das Licht an."),
    ("Wie wird das Wetter, Jarvis?", "Wie wird das Wetter?"),
    ("Kannst du mir, Jarvis, sagen, wann der Bus fährt?", "Kannst du mir, Jarvis, sagen, wann der Bus fährt?"),
    ("Hey Jarvis", ""),
])
def test_the_wake_word_is_taken_off_what_was_said(heard, meant):
    assert without_wake_word(heard) == meant


def test_a_date_stays_one_sentence_but_sentences_still_end():
    splitter = SentenceSplitter()
    pieces = splitter.feed("Es ist 16:56 Uhr am Sonntag, dem 22. November 2026. Um 9 Uhr. Dann frei. Platz 3. danach weiter ")
    assert pieces + splitter.flush() == ["Es ist 16:56 Uhr am Sonntag, dem 22. November 2026.", "Um 9 Uhr.", "Dann frei.",
                                         "Platz 3. danach weiter"]


def test_a_date_arriving_in_pieces_waits_for_the_month():
    splitter, spoken = SentenceSplitter(), []
    for piece in ["Es ist 16:56 Uhr am Sonntag, ", "dem 22. ", "November 2026. ", "Bis gleich 2. ", "Okay."]:
        spoken += splitter.feed(piece)
    assert spoken + splitter.flush() == ["Es ist 16:56 Uhr am Sonntag,", "dem 22. November 2026.", "Bis gleich 2.", "Okay."]


def test_a_desk_computer_only_talks_by_voice_and_gets_text_to_speak(tmp_path):
    said = {}

    class Speech(FakeSpeech):
        def transcribe(self, pcm):
            return said["text"], "de"

    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(desk=True), PUBLIC_B64, "desk")
        api = Api(FakeBrain(), "secret", tmp_path, Speech())
        await api.start(["127.0.0.1"], PORT)
        try:
            async with ClientSession() as session:
                async def speak(text, voice):
                    said["text"] = text
                    headers = {**signed("POST", "/voice", b"pcm"), **({"X-Mitauri-Voice": voice} if voice else {})}
                    response = await session.post(f"{BASE}/voice", data=b"pcm", headers=headers)
                    return [json.loads(line) for line in (await response.read()).splitlines()]
                memories = await session.get(f"{BASE}/memories", headers=signed("GET", "/memories"))
                return memories.status, await speak("hallo", "client"), await speak("Hey Jarvis, Tür auf", "client")
        finally:
            await api.stop()

    memories, chat, door = asyncio.run(run())
    assert memories == 401  # nothing but /voice
    sentences = [e for e in chat if "sentence" in e]
    assert sentences and not any("audio" in e for e in chat)  # it speaks them itself
    assert not any("door" in e for e in door) and "Handy" in door[-1]["reply"]  # the door needs the phone's fingerprint
