import asyncio
import json
from datetime import date, timedelta

from aiohttp import ClientSession

from mitauri import dashboard, trace
from mitauri.api import Api
from mitauri.auth import Devices
from test_api import BASE, PORT, PUBLIC_B64, FakeBrain, FakeSpeech, signed


def write_traces(folder, day, events):
    (folder / "traces").mkdir(exist_ok=True)
    with (folder / "traces" / f"{day.isoformat()}.jsonl").open("a") as file:
        for event in events:
            file.write(json.dumps(event) + "\n")


def request_events(trace_id, start, source="voice"):
    return [
        {"time": start, "trace": trace_id, "source": source, "stage": "request", "phase": "start", "status": "ok"},
        {"time": start + 0.1, "trace": trace_id, "source": source, "stage": "speaker_id", "phase": "end", "status": "ok",
         "ms": 30, "role": "owner", "score": 0.61},
        {"time": start + 0.9, "trace": trace_id, "source": source, "stage": "request", "phase": "end", "status": "ok", "ms": 900},
    ]


def test_recent_traces_groups_requests_over_two_days_and_keeps_the_newest(tmp_path):
    today = date(2026, 11, 22)
    write_traces(tmp_path, today - timedelta(days=1), request_events("old", 1.0))
    write_traces(tmp_path, today, request_events("a", 10.0) + request_events("b", 20.0))
    (tmp_path / "traces" / f"{today.isoformat()}.jsonl").open("a").write("{broken\n")
    found = dashboard.recent_traces(tmp_path, today)
    assert [events[0]["trace"] for events in found] == ["old", "a", "b"]
    assert [e["stage"] for e in found[1]] == ["request", "speaker_id", "request"]
    assert [events[0]["trace"] for events in dashboard.recent_traces(tmp_path, today, limit=2)] == ["a", "b"]


def test_a_big_trace_file_is_read_from_its_end_without_a_broken_first_line(tmp_path, monkeypatch):
    today = date(2026, 11, 22)
    write_traces(tmp_path, today, [request_events(f"r{i}", float(i))[0] | {"pad": "x" * 200} for i in range(50)])
    monkeypatch.setattr(dashboard, "LIVE_TAIL_BYTES", 2000)
    found = dashboard.recent_traces(tmp_path, today)
    assert found and found[-1][0]["trace"] == "r49" and all(e[0]["stage"] == "request" for e in found)


async def read_events(response, count):
    """Server-sent events as (name, data), skipping keepalive comments."""
    found, name, data = [], "message", ""
    while len(found) < count:
        line = (await response.content.readline()).decode().rstrip("\n")
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: "):
            data = line[6:]
        elif line == "" and data:
            found.append((name, json.loads(data)))
            name, data = "message", ""
    return found


def with_live_api(tmp_path, test):
    token = dashboard.Access(tmp_path).login(dashboard.Access(tmp_path).new_code())
    trace.configure(tmp_path)

    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
        api = Api(FakeBrain(), "secret", tmp_path, FakeSpeech())
        await api.start(["127.0.0.1"], PORT)
        try:
            async with ClientSession() as session:
                return await test(session, {"Cookie": f"{dashboard.COOKIE}={token}"})
        finally:
            await api.stop()  # also ends open live pages, which must not hold up a restart

    try:
        return asyncio.run(asyncio.wait_for(run(), 20))
    finally:
        if trace._file is not None:
            trace._file.close()
        trace._folder, trace._file, trace._file_day = None, None, None


def test_the_live_page_needs_a_login_then_gets_history_and_live_events_with_words(tmp_path):
    write_traces(tmp_path, date.today(), request_events("earlier", 5.0))

    async def test(session, cookie):
        assert (await session.get(f"{BASE}/dashboard/live")).status == 401
        live = await session.get(f"{BASE}/dashboard/live", headers=cookie)
        assert live.headers["Content-Type"].startswith("text/event-stream")
        [(name, hello)] = await read_events(live, 1)
        await session.post(f"{BASE}/voice", data=b"audio", headers=signed("POST", "/voice", b"audio"))
        events = []
        while not (events and events[-1]["stage"] == "request" and events[-1]["phase"] == "end"):
            events += [data for _, data in await read_events(live, 1)]
        live.close()
        return name, hello, events

    name, hello, events = with_live_api(tmp_path, test)
    assert name == "hello" and hello["threshold"] > 0
    assert [e[0]["trace"] for e in hello["history"]] == ["earlier"] and "name" not in hello["history"][0][1]
    assert {e["stage"] for e in events} >= {"request", "audio_received", "stt"}
    assert any(e.get("text") == "hallo" for e in events)  # words only live
    saved = (tmp_path / "traces" / f"{date.today().isoformat()}.jsonl").read_text()
    assert "hallo" not in saved


def test_at_most_three_live_pages_and_closing_one_frees_its_place(tmp_path):
    async def test(session, cookie):
        pages = [await session.get(f"{BASE}/dashboard/live", headers=cookie) for _ in range(3)]
        for page in pages:
            await read_events(page, 1)
        fourth = (await session.get(f"{BASE}/dashboard/live", headers=cookie)).status
        pages[0].close()
        await asyncio.sleep(1.5)  # the server looks once a second
        again = await session.get(f"{BASE}/dashboard/live", headers=cookie)
        return fourth, again.status

    fourth, again = with_live_api(tmp_path, test)
    assert fourth == 429 and again == 200


def test_a_page_that_never_reads_doesnt_slow_a_request(tmp_path):
    async def test(session, cookie):
        await session.get(f"{BASE}/dashboard/live", headers=cookie)  # opened, never read
        for _ in range(3):
            with trace.request("app"):
                for _ in range(500):
                    trace.emit("message")
        response = await session.post(f"{BASE}/voice", data=b"audio", headers=signed("POST", "/voice", b"audio"))
        return response.status

    assert with_live_api(tmp_path, test) == 200
