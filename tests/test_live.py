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
                cookie = {"Cookie": f"{dashboard.COOKIE}={token}"}

                async def ask(after=None):
                    url = f"{BASE}/dashboard/live" + ("" if after is None else f"?after={after}")
                    response = await session.get(url, headers=cookie)
                    return response.status, (await response.json() if response.status == 200 else None)

                return await test(session, ask, api)
        finally:
            await api.stop()

    try:
        return asyncio.run(asyncio.wait_for(run(), 20))
    finally:
        if trace._file is not None:
            trace._file.close()
        trace._folder, trace._file, trace._file_day = None, None, None


async def speak(session):
    await session.post(f"{BASE}/voice", data=b"audio", headers=signed("POST", "/voice", b"audio"))


def test_the_live_page_needs_a_login_then_gets_history_then_live_events_with_words(tmp_path):
    write_traces(tmp_path, date.today(), request_events("earlier", 5.0))

    async def test(session, ask, api):
        refused = (await session.get(f"{BASE}/dashboard/live")).status
        _, first = await ask()
        await speak(session)
        # Whether the phone got it is only known once it has it all, so the last events come just after the reply.
        while not any(e["stage"] == "request" and e["phase"] == "end" for _, e in list(api._live_events)):
            await asyncio.sleep(0.005)
        _, then = await ask(first["next"])
        _, nothing_new = await ask(then["next"])
        return refused, first, then, nothing_new

    refused, first, then, nothing_new = with_live_api(tmp_path, test)
    assert refused == 401
    assert first["threshold"] > 0 and first["events"] == []
    assert [e[0]["trace"] for e in first["history"]] == ["earlier"] and "name" not in first["history"][0][1]
    assert "history" not in then and {e["stage"] for e in then["events"]} >= {"request", "audio_received", "stt", "delivery"}
    assert any(e.get("text") == "hallo" for e in then["events"])  # words only live
    assert nothing_new["events"] == [] and nothing_new["next"] == then["next"]
    assert "hallo" not in (tmp_path / "traces" / f"{date.today().isoformat()}.jsonl").read_text()


def test_nothing_is_kept_when_no_page_has_asked_for_a_minute(tmp_path):
    async def test(session, ask, api):
        _, first = await ask()
        api._live_viewed_at -= 61  # the page was closed a minute ago
        await speak(session)
        kept = len(api._live_events)
        _, later = await ask(first["next"])
        return kept, later

    kept, later = with_live_api(tmp_path, test)
    assert kept == 0 and later["events"] == []


def test_a_restarted_server_sends_the_history_again(tmp_path):
    async def test(session, ask, api):
        status, body = await ask(999)  # a number from before the restart
        bad, _ = await ask("x")
        return status, body, bad

    status, body, bad = with_live_api(tmp_path, test)
    assert status == 200 and "history" in body and body["next"] == 0
    assert bad == 400
