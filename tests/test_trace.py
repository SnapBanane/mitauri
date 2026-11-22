import asyncio
import json
import time
from datetime import date, timedelta

import pytest

from mitauri import trace


@pytest.fixture(autouse=True)
def fresh_trace(tmp_path):
    """Each test gets its own trace folder and no leftover listeners."""
    trace.configure(tmp_path)
    yield
    if trace._file is not None:
        trace._file.close()
    trace._folder, trace._file, trace._file_day = None, None, None
    trace._subscribers.clear()


def saved(tmp_path) -> list[dict]:
    trace._file.flush()
    return [json.loads(line) for line in (tmp_path / "traces" / f"{date.today().isoformat()}.jsonl").read_text().splitlines()]


def test_a_request_and_its_stages_share_one_id_and_report_their_time(tmp_path):
    with trace.request("app", kind="chat") as current:
        with trace.stage("stt", engine="groq") as info:
            time.sleep(0.01)
            info["chars"] = 5
        trace.emit("first_audio", ms=current.elapsed_ms())
    events = saved(tmp_path)
    assert [(e["stage"], e["phase"]) for e in events] == [
        ("request", "start"), ("stt", "start"), ("stt", "end"), ("first_audio", "event"), ("request", "end")]
    assert {e["trace"] for e in events} == {current.id} and {e["source"] for e in events} == {"app"}
    stt_end = events[2]
    assert stt_end["status"] == "ok" and stt_end["engine"] == "groq" and stt_end["chars"] == 5 and stt_end["ms"] >= 10
    assert events[-1]["kind"] == "chat" and events[-1]["ms"] >= stt_end["ms"]


def test_the_id_follows_the_request_into_threads_where_note_adds_details(tmp_path):
    def hear():
        trace.note(engine="whisper", status="fallback")
        with trace.stage("tts"):
            pass

    async def go():
        with trace.request("voice"):
            with trace.stage("stt"):
                await asyncio.to_thread(hear)

    asyncio.run(go())
    events = saved(tmp_path)
    assert len({e["trace"] for e in events}) == 1
    stt_end = next(e for e in events if e["stage"] == "stt" and e["phase"] == "end")
    assert stt_end["engine"] == "whisper" and stt_end["status"] == "fallback"
    assert [e["stage"] for e in events].count("tts") == 2


def test_a_failing_stage_is_reported_and_still_raises(tmp_path):
    with pytest.raises(ValueError):
        with trace.request("discord"):
            with trace.stage("brain"):
                raise ValueError("what the user said")
    events = saved(tmp_path)
    assert events[2]["status"] == "error" and events[2]["error"] == "ValueError"
    assert events[-1]["status"] == "error"
    assert "what the user said" not in json.dumps(events)  # an error's text can carry anything


def test_text_reaches_live_listeners_but_never_the_files(tmp_path):
    heard = []
    stop = trace.subscribe(heard.append)
    with trace.request("voice"):
        trace.emit("message", chars=12, live={"text": "Mein Geheimnis"})
        with trace.stage("delivery", live={"text": "Die Antwort"}):
            pass
    stop()
    assert heard[1]["text"] == "Mein Geheimnis" and heard[-2]["text"] == "Die Antwort"
    on_disk = (tmp_path / "traces" / f"{date.today().isoformat()}.jsonl").read_text()
    assert "Geheimnis" not in on_disk and "Antwort" not in on_disk and '"chars": 12' in on_disk


def test_a_quiet_request_leaves_nothing_until_something_happens(tmp_path):
    with trace.request("proactive", quiet=True, job="check_left_behind"):
        pass
    assert not (tmp_path / "traces" / f"{date.today().isoformat()}.jsonl").exists()
    with trace.request("proactive", quiet=True, job="deliver_reminders"):
        with trace.stage("delivery", kind="notify"):
            pass
    events = saved(tmp_path)
    assert [(e["stage"], e["phase"]) for e in events][0] == ("request", "start")
    assert events[0]["job"] == "deliver_reminders" and events[-1]["phase"] == "end"


def test_outside_a_request_nothing_is_reported(tmp_path):
    heard = []
    trace.subscribe(heard.append)
    with trace.stage("tts") as info:
        info["cached"] = True
    trace.emit("x")
    trace.note(engine="groq")
    assert heard == []


def test_files_older_than_seven_days_are_deleted(tmp_path):
    folder = tmp_path / "traces"
    today = date(2026, 11, 22)
    for days in (0, 6, 7, 30):
        (folder / f"{(today - timedelta(days=days)).isoformat()}.jsonl").write_text("{}\n")
    (folder / "notes.jsonl").write_text("kept, not a day\n")
    trace.prune(today)
    assert sorted(p.name for p in folder.iterdir()) == ["2026-11-16.jsonl", "2026-11-22.jsonl", "notes.jsonl"]


def test_a_broken_listener_never_breaks_the_request(tmp_path):
    trace.subscribe(lambda event: 1 / 0)
    with trace.request("app"):
        trace.emit("message")
    assert len(saved(tmp_path)) == 3


def test_tracing_adds_no_noticeable_time(tmp_path):
    trace.subscribe(lambda event: None)
    started = time.perf_counter()
    with trace.request("voice"):
        for _ in range(1000):
            with trace.stage("tts", engine="piper", chars=40):
                pass
    per_stage_ms = (time.perf_counter() - started)  # seconds for 1000 stages are ms per stage
    assert per_stage_ms < 0.1, f"{per_stage_ms:.3f} ms per stage"
