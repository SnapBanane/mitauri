"""What keeps Mitauri fast: no needless restarts, tidying up only while idle, and work done before it's needed."""

import asyncio
import io
import json
import time
import wave

import numpy as np
import pytest

from mitauri import brain as brain_module
from mitauri import desk, modules, toolbox, trace
from mitauri.api import Api
from mitauri.auth import Devices
from mitauri.skills import Skills
from mitauri.speech import opus_bytes
from mitauri.voices import Speaker

from test_api import BASE, PORT, PUBLIC_B64, FakeBrain, FakeSpeech, signed
from test_core import delta, event, make_brain, reply, starts


def message_start(tokens: int) -> str:
    return event(type="stream_event", event={"type": "message_start", "message": {"usage": {
        "input_tokens": 10, "cache_read_input_tokens": tokens - 10}}})


def lines(tmp_path) -> list[str]:
    return (tmp_path / "lines").read_text().splitlines()


def recording_brain(tmp_path, script: str):
    return make_brain(tmp_path, f"printf '%s\\n' \"$line\" >> {tmp_path}/lines\n{script}")


def test_switching_a_module_off_restarts_at_once(tmp_path):
    brain = make_brain(tmp_path, reply())

    async def go():
        await brain.ask("one")
        modules.set_enabled(tmp_path, "weather", False)
        await brain.ask("two")
        await brain.close()

    asyncio.run(go())
    assert starts(tmp_path) == 2


def test_a_new_skill_waits_but_a_forgotten_one_restarts_at_once(tmp_path):
    brain = recording_brain(tmp_path, reply())
    learned = Skills(tmp_path / "skills.db")

    async def go():
        await brain.ask("one")
        learned.save("bus-home", "asking for the bus home", "1. look it up")
        await brain.ask("two")
        assert starts(tmp_path) == 1
        await brain._stop_process()  # as after a break: the new process knows it
        await brain.ask("three")
        learned.forget("bus-home")
        await brain.ask("four")
        await brain.close()

    asyncio.run(go())
    assert starts(tmp_path) == 3
    assert "bus-home" in lines(tmp_path)[1] and "bus-home" not in lines(tmp_path)[2]


def test_a_fact_told_along_the_way_can_still_be_forgotten(tmp_path):
    brain = recording_brain(tmp_path, reply())

    async def go():
        await brain.ask("one")
        fact = brain._memory.add("likes tea")
        await brain.ask("two")
        brain._memory.remove(fact)
        await brain.ask("three")
        await brain.ask("four")
        await brain.close()
        return fact

    fact = asyncio.run(go())
    assert starts(tmp_path) == 2
    _, two, three, four = lines(tmp_path)
    assert "likes tea" in two and "likes tea" not in three
    assert f"note [{fact}]" in three and "Deleted" not in four  # the resumed conversation still has it, so Claude is told


def test_a_skill_changed_back_and_forth_is_told_each_time(tmp_path):
    brain = recording_brain(tmp_path, reply())
    learned = Skills(tmp_path / "skills.db")

    async def go():
        for when in ("asking for A", "asking for B", "asking for A"):
            learned.save("bus-home", when, "1. look it up")
            await brain.ask("next")
        await brain.close()

    asyncio.run(go())
    first, second, third = lines(tmp_path)
    assert "asking for B" in second and "asking for A" in third


def test_the_next_question_never_gets_the_rest_of_an_abandoned_answer(tmp_path):
    script = f"case \"$line\" in *ONE*) {delta('first half')}; sleep 0.3; {delta('second half')};; esac\n{reply('hi')}"
    brain = make_brain(tmp_path, script)

    async def go():
        stream = brain.stream("ONE")
        assert await anext(stream) == "first half"
        await stream.aclose()
        answer = await brain.ask("TWO")
        await brain.close()
        return answer

    assert asyncio.run(go()) == "hi"


def test_a_break_brings_the_prompt_up_to_date(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_module, "IDLE_SECONDS", 0.05)
    brain = make_brain(tmp_path, reply())

    async def go():
        await brain.ask("one")
        await asyncio.sleep(0.3)
        assert starts(tmp_path) == 1  # nothing new, so nothing to do
        brain._memory.add("likes tea")
        await brain.ask("two")
        await asyncio.sleep(0.4)
        await brain.close()

    asyncio.run(go())
    assert starts(tmp_path) == 2
    assert "likes tea" in (tmp_path / "args").read_text()


@pytest.mark.parametrize(("tokens", "compacts"), [(60_000, True), (20_000, False)])
def test_a_long_conversation_is_summed_up_during_a_break(tmp_path, monkeypatch, tokens, compacts):
    monkeypatch.setattr(brain_module, "IDLE_SECONDS", 0.05)
    brain = recording_brain(tmp_path, f"{message_start(tokens)}\n{reply()}")

    async def go():
        await brain.ask("one")
        await asyncio.sleep(0.4)
        await brain.close()

    asyncio.run(go())
    assert any("/compact" in line for line in lines(tmp_path)) == compacts


def test_a_message_never_waits_for_the_tidying(tmp_path, monkeypatch):
    monkeypatch.setattr(brain_module, "IDLE_SECONDS", 0.05)
    script = f"case \"$line\" in *compact*) sleep 30;; esac\n{message_start(60_000)}\n{reply()}"
    brain = recording_brain(tmp_path, script)

    async def go():
        await brain.ask("one")
        while len(lines(tmp_path)) < 2:  # until it's in the middle of summing up
            await asyncio.sleep(0.02)
        started = time.monotonic()
        answer = await brain.ask("two")
        took = time.monotonic() - started
        await brain.close()
        return answer, took

    answer, took = asyncio.run(go())
    assert answer == "hi" and took < 5


def test_a_tool_called_after_a_few_words_shows_up_in_the_trace(tmp_path):
    script = "\n".join([
        event(type="stream_event", event={"type": "content_block_start", "content_block": {"type": "text"}}),
        event(type="stream_event", event={"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Moment"}}),
        event(type="stream_event", event={"type": "content_block_start",
                                          "content_block": {"type": "tool_use", "id": "t1", "name": "mcp__mitauri__get_weather"}}),
        event(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "t1"}]}),
        reply(),
    ])
    events = []
    stop = trace.subscribe(events.append)

    async def go():
        with trace.request("voice"):
            answer = await brain.ask("one")
        await brain.close()
        return answer

    brain = make_brain(tmp_path, script)
    try:
        assert asyncio.run(go()) == "Moment\nhi"
    finally:
        stop()
    assert [(e["phase"], e["tool"]) for e in events if e["stage"] == "tool"] == [("start", "get_weather"), ("end", "get_weather")]


def test_only_tools_that_change_nothing_may_run_at_once():
    from mitauri import tools
    found = {t.name: t for t in asyncio.run(tools.server.list_tools())}
    assert toolbox.READ_ONLY <= found.keys()  # no typo, no renamed tool
    assert {name for name, t in found.items() if t.annotations.readOnlyHint} == toolbox.READ_ONLY
    changing = ("add_", "cancel_", "clear_", "complete_", "create_", "delete_", "edit_", "forget", "open_", "propose_", "record_",
                "refine_", "remember", "remind_", "remove_", "reply_", "save_", "send_", "set_", "settle_", "start_", "undo_", "update_", "use_")
    assert not [name for name in toolbox.READ_ONLY if name.startswith(changing)]


def test_a_slow_tool_does_not_hold_up_the_next_one(tmp_path, monkeypatch):
    monkeypatch.setenv("MITAURI_DATA_DIR", str(tmp_path))
    from mcp.server.fastmcp import FastMCP
    server = FastMCP("test")
    monkeypatch.setattr(toolbox, "server", server)

    @toolbox.tool_for("core")
    def slow() -> str:
        time.sleep(0.3)
        return "done"

    async def go():
        started = time.monotonic()
        await asyncio.gather(*(server.call_tool("slow", {}) for _ in range(3)))
        return time.monotonic() - started

    assert asyncio.run(go()) < 0.7
    assert slow() == "done"  # still a plain function


def tone_wav(seconds: float, rate: int = 22_050) -> bytes:
    samples = (np.sin(2 * np.pi * 220 * np.arange(int(seconds * rate)) / rate) * 12_000).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(samples.tobytes())
    return buffer.getvalue()


def test_opus_is_much_smaller_and_just_as_long():
    import av
    original = tone_wav(2.0)
    small = opus_bytes(original)
    assert small.startswith(b"OggS") and len(small) < len(original) / 6
    with av.open(io.BytesIO(small)) as file:
        frames = list(file.decode(audio=0))
    assert sum(f.samples for f in frames) / frames[0].sample_rate == pytest.approx(2.0, abs=0.05)


class Voices:
    """Counts how often it had to work out who speaks."""

    def __init__(self):
        self.lengths = []

    def identify(self, speech, enrolling=False):
        self.lengths.append(len(speech))
        return Speaker("owner", "Test", 0.9, 1)

    def has_owner(self):
        return True


def with_server(tmp_path, test, desk_device=False, speech=None):
    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(desk=desk_device), PUBLIC_B64, "desk" if desk_device else "test")
        voices = Voices()
        api = Api(FakeBrain(), "secret", tmp_path, speech or FakeSpeech(), voices=voices, guest_brain=FakeBrain())
        await api.start(["127.0.0.1"], PORT)
        try:
            from aiohttp import ClientSession
            async with ClientSession() as session:
                async def post(path, body, **headers):
                    response = await session.post(f"{BASE}{path}", data=body, headers={**signed("POST", path, body), **headers})
                    return response.status, await response.read()
                return await test(post, voices)
        finally:
            await api.stop()
    return asyncio.run(run())


def test_the_speaker_is_also_found_before_the_recording_ends(tmp_path):
    async def test(post, voices):
        await post("/voice-prepare", bytes(1000))
        await post("/voice", bytes(1500))
        prepared = len(voices.lengths)
        await post("/voice", bytes(1500))  # not prepared, so it's worked out now
        return prepared, len(voices.lengths)

    assert with_server(tmp_path, test) == (1, 2)


def test_a_desk_computer_may_prepare_but_still_nothing_else(tmp_path):
    async def test(post, voices):
        return (await post("/voice-prepare", b"pcm"))[0], (await post("/speak", b"{}"))[0]

    assert with_server(tmp_path, test, desk_device=True) == (202, 401)


def test_an_app_gets_opus_only_if_it_asks_for_it(tmp_path):
    class Speech(FakeSpeech):
        def synthesize(self, text, language):
            return tone_wav(0.5)

    async def test(post, voices):
        import base64
        kinds = []
        for headers in ({}, {"X-Mitauri-Audio": "opus"}):
            _, body = await post("/voice", b"pcm", **headers)
            first = next(e for e in map(json.loads, body.splitlines()) if "audio" in e)
            kinds.append(base64.b64decode(first["audio"])[:4])
        return kinds

    assert with_server(tmp_path, test, speech=Speech()) == [b"RIFF", b"OggS"]


def test_the_desk_prepares_once_in_each_pause():
    end = desk.Endpointer(floor=10.0, heard_speech=False)
    asked = []
    for value in [10.0] * 5 + [2000.0] * 5 + [10.0] * 6 + [2000.0] * 3 + [10.0] * desk.END_FRAMES:
        done = end.done(value)
        asked.append(end.pausing)
        if done:
            break
    assert done and sum(asked) == 2  # one for the pause in the sentence, one for its end
    # What's recorded after preparing has to fit what the server accepts as the quiet end.
    from mitauri.api import PREPARED_MAX_TAIL_BYTES
    assert (desk.END_FRAMES - desk.PREPARE_FRAMES + 1) * desk.FRAME * 2 <= PREPARED_MAX_TAIL_BYTES


def test_the_speed_report_sums_up_spoken_requests_only(tmp_path):
    from datetime import date
    from mitauri import speed
    traces = tmp_path / "traces"
    traces.mkdir()
    events = [
        {"trace": "a", "source": "voice", "stage": "stt", "phase": "end", "status": "ok", "ms": 300},
        {"trace": "b", "source": "voice", "stage": "stt", "phase": "end", "status": "ok", "ms": 500},
        {"trace": "b", "source": "voice", "stage": "tool", "phase": "end", "status": "ok", "tool": "get_weather", "ms": 900},
        {"trace": "b", "source": "voice", "stage": "tts", "phase": "end", "status": "ok", "ms": 0, "cached": True},
        {"trace": "c", "source": "app", "stage": "brain", "phase": "end", "status": "ok", "ms": 9000},
    ]
    today = date(2026, 12, 25)
    (traces / "2026-12-25.jsonl").write_text("\n".join(map(json.dumps, events)) + '\n{"half a li')
    (traces / "2026-12-10.jsonl").write_text(json.dumps(events[0] | {"ms": 99_999}))
    count, found = speed.durations(traces, 7, today)
    assert count == 2 and found == {"stt": [300, 500], "tool get_weather": [900]}
    assert "tool get_weather" in speed.report(tmp_path, 7, today)
    assert speed.report(tmp_path / "empty", 7, today).startswith("No spoken requests")


# Found while auditing, where one fix touches several files


def test_any_failure_while_answering_still_gets_an_answer(tmp_path):
    class Broken(FakeBrain):
        async def stream(self, text, spoken=False, image=None):
            raise FileNotFoundError("claude")
            yield

    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
        api = Api(Broken(), "secret", tmp_path, FakeSpeech())
        await api.start(["127.0.0.1"], PORT)
        try:
            from aiohttp import ClientSession
            async with ClientSession() as session:
                response = await session.post(f"{BASE}/voice", data=b"pcm", headers=signed("POST", "/voice", b"pcm"))
                return [json.loads(line) for line in (await response.read()).splitlines()]
        finally:
            await api.stop()

    events = asyncio.run(run())
    assert any("sentence" in e for e in events) and events[-1]["reply"] == "Da ist etwas schiefgelaufen."


def test_the_server_stops_at_once_with_a_phone_connected(tmp_path):
    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
        api = Api(FakeBrain(), "secret", tmp_path, FakeSpeech())
        await api.start(["127.0.0.1"], PORT)
        from aiohttp import ClientSession
        async with ClientSession() as session:
            async with session.ws_connect(f"{BASE}/ws", headers=signed("GET", "/ws")) as phone:
                reading = asyncio.create_task(phone.receive())
                while api._phone is None:
                    await asyncio.sleep(0.01)
                started = time.monotonic()
                await api.stop()
                reading.cancel()
                return time.monotonic() - started

    assert asyncio.run(asyncio.wait_for(run(), 30)) < 5


def test_an_upload_taken_back_halfway_is_not_an_error(tmp_path, caplog):
    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
        api = Api(FakeBrain(), "secret", tmp_path, FakeSpeech())
        await api.start(["127.0.0.1"], PORT)
        try:
            _, writer = await asyncio.open_connection("127.0.0.1", PORT)
            writer.write(b"POST /voice HTTP/1.1\r\nHost: x\r\nContent-Length: 100\r\n\r\nhalf")
            await writer.drain()
            await asyncio.sleep(0.1)
            writer.transport.abort()
            await asyncio.sleep(0.2)
        finally:
            await api.stop()

    asyncio.run(run())
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_stop_pressed_before_the_speaker_started_counts(tmp_path, monkeypatch):
    from mitauri import wake

    class Found(Exception):
        pass

    def find_speaker(*_):
        assert (tmp_path / wake.STOP_FILE).exists()  # play() used to delete it here
        raise Found

    monkeypatch.setattr(wake, "find_speaker", find_speaker)
    wake.clear_stop(tmp_path)
    wake.request_stop(tmp_path)
    with pytest.raises(Found):
        wake.play("speaker", b"", 1.0, 0.5, tmp_path)
