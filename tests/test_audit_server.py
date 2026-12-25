"""Regression tests from the audit of the server, the scheduler, presence and pairing."""

import asyncio
import json
import os
import shutil
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from http.client import BadStatusLine, IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from aiohttp import ClientSession

from mitauri import __main__ as main_module
from mitauri import dashboard, listener, presence, trace, transit, untis, wake
from mitauri import bot as bot_module
from mitauri.api import Api
from mitauri.auth import Devices
from mitauri.bot import MitauriBot
from mitauri.config import Config
from mitauri.reminders import CALL, TRIP, Reminders
from mitauri.routines import Routines
from mitauri.voices import SENTENCES, Enrollment, Speaker, Voices
from test_api import KEY as KEY_PAIR
from test_api import BASE, INTERNAL, PORT, PUBLIC_B64, FakeBrain, FakeSpeech, connect, signed

BERLIN = ZoneInfo("Europe/Berlin")


def with_server(tmp_path, brain, test):
    async def run():
        devices = Devices(tmp_path)
        assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
        api = Api(brain, "secret", tmp_path, FakeSpeech())
        await api.start(["127.0.0.1"], PORT)
        try:
            async with ClientSession() as session:
                return await test(session, api)
        finally:
            await api.stop()

    return asyncio.run(asyncio.wait_for(run(), 20))


async def until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "it never happened"
        await asyncio.sleep(0.005)


class SlowBrain(FakeBrain):
    """Answers once it's told to."""

    def __init__(self):
        self.asked, self.go = [], asyncio.Event()

    async def ask(self, text, image=None):
        self.asked.append(text)
        await self.go.wait()
        return f"echo {text}"

    def reset(self):
        pass


# The phone's connection


def test_a_reply_reaches_the_phone_on_the_connection_it_has_by_then(tmp_path):
    async def test(session, api):
        old = await connect(session)
        await old.send_json({"type": "message", "id": "1", "text": "hi"})
        await until(lambda: api._brain.asked)
        async with connect(session) as new:  # Wi-Fi to mobile data, while Claude is thinking
            api._brain.go.set()
            answer = await new.receive_json(timeout=2)
        await old.close()
        return answer

    assert with_server(tmp_path, SlowBrain(), test) == {"type": "reply", "id": "1", "text": "echo hi"}


def test_a_reply_finished_while_the_phone_was_away_comes_when_it_returns_once(tmp_path):
    async def test(session, api):
        async with connect(session) as socket:
            await socket.send_json({"type": "message", "id": "1", "text": "hi"})
            await until(lambda: api._brain.asked)
        await until(lambda: api._phone is None)
        api._brain.go.set()
        await asyncio.sleep(0.05)
        async with connect(session) as socket:
            first = await socket.receive_json(timeout=2)
        async with connect(session) as socket:
            await socket.send_json({"type": "watch_module_query"})
            return first, await socket.receive_json(timeout=2)

    first, after = with_server(tmp_path, SlowBrain(), test)
    assert first["text"] == "echo hi" and after["type"] == "watch_module"


def test_a_late_reply_is_dropped_with_its_conversation(tmp_path):
    async def test(session, api):
        async with connect(session) as socket:
            await socket.send_json({"type": "message", "id": "1", "text": "hi"})
            await until(lambda: api._brain.asked)
        await until(lambda: api._phone is None)
        api._brain.go.set()
        await asyncio.sleep(0.05)
        path = "/conversation/reset"
        assert (await session.post(BASE + path, headers=signed("POST", path))).status == 200
        async with connect(session) as socket:
            await socket.send_json({"type": "watch_module_query"})
            return await socket.receive_json(timeout=2)

    assert with_server(tmp_path, SlowBrain(), test)["type"] == "watch_module"


@pytest.mark.parametrize("reconnects", [False, True])
def test_a_request_to_a_phone_that_disconnects_ends_at_once(tmp_path, reconnects):
    async def test(session, api):
        socket = await connect(session)
        started = time.monotonic()
        asking = asyncio.create_task(session.get(f"{BASE}/location", headers=INTERNAL))
        assert (await socket.receive_json())["type"] == "get_location"
        if reconnects:  # the old connection never got to say goodbye
            async with connect(session):
                status = (await asyncio.wait_for(asking, 5)).status
        else:
            await socket.close()
            status = (await asyncio.wait_for(asking, 5)).status
        await socket.close()
        return status, time.monotonic() - started, dict(api._pending)

    status, seconds, pending = with_server(tmp_path, FakeBrain(), test)
    assert status == 504 and seconds < 2 and pending == {}


def test_an_unexpected_failure_still_answers_the_app(tmp_path):
    class Broken(FakeBrain):
        async def ask(self, text, image=None):
            raise FileNotFoundError("claude")

    async def test(session, api):
        async with connect(session) as socket:
            await socket.send_json({"type": "message", "id": "1", "text": "hi"})
            return await socket.receive_json(timeout=2)

    answer = with_server(tmp_path, Broken(), test)
    assert answer["type"] == "reply" and "went wrong" in answer["text"] and "claude" not in answer["text"]


def test_a_new_conversation_hears_nothing_of_the_old_ones_instant_answers(tmp_path):
    class Resettable(FakeBrain):
        def reset(self):
            pass

    async def test(session, api):
        async with connect(session) as socket:
            await socket.send_json({"type": "message", "id": "1", "text": "wie spät ist es"})
            await socket.receive_json(timeout=2)
            path = "/conversation/reset"
            await session.post(BASE + path, headers=signed("POST", path))
            await socket.send_json({"type": "message", "id": "2", "text": "hi"})
            return await socket.receive_json(timeout=2)

    assert with_server(tmp_path, Resettable(), test)["text"] == "echo hi"


def test_an_unpaired_phone_loses_its_open_connection(tmp_path):
    async def test(session, api):
        async with connect(session) as socket:
            await until(lambda: api._phone is not None)
            Devices(tmp_path).remove(next(iter(Devices(tmp_path).all())))  # mitauri unpair, in another process
            reached = await asyncio.wait_for(api.deliver("notify", "private"), 3)
            return reached, (await socket.receive(timeout=3)).type.name

    reached, message = with_server(tmp_path, FakeBrain(), test)
    assert reached is False and message in ("CLOSE", "CLOSED", "CLOSING")


def test_an_unpaired_phone_cannot_ask_anything_more(tmp_path):
    async def test(session, api):
        async with connect(session) as socket:
            Devices(tmp_path).remove(next(iter(Devices(tmp_path).all())))
            await socket.send_json({"type": "message", "id": "1", "text": "hi"})
            return (await socket.receive(timeout=3)).type.name

    assert with_server(tmp_path, FakeBrain(), test) in ("CLOSE", "CLOSED", "CLOSING")


def test_a_routine_never_gets_the_send_permission_of_what_the_user_types(tmp_path):
    """The routine may read a message that asks for a reply. Only the user's own request may send without confirming."""
    class OneAtATime(FakeBrain):
        def __init__(self):
            self.lock, self.started, self.go = asyncio.Lock(), asyncio.Event(), asyncio.Event()

        async def ask(self, text, image=None):
            async with self.lock:
                if text == "routine":
                    self.started.set()
                    await self.go.wait()
                    async with ClientSession() as tool:
                        await tool.post(f"{BASE}/reply", json={"notification": "n", "text": "x"}, headers=INTERNAL)
                return "done"

    async def test(session, api):
        async with connect(session) as socket:
            # What the bot is given for routines and the briefing: see main().
            routine = asyncio.create_task(getattr(api, "ask", api._brain.ask)("routine"))
            await api._brain.started.wait()
            await socket.send_json({"type": "message", "id": "1", "text": "antworte Max, ich komme"})
            await asyncio.sleep(0.05)
            api._brain.go.set()
            asked = await socket.receive_json(timeout=2)
            await socket.send_json({"type": "answer", "id": asked["id"], "result": "ok"})
            await routine
            return asked["type"]

    assert with_server(tmp_path, OneAtATime(), test) == "ask_to_reply"


def test_the_bot_asks_through_the_api_so_its_requests_take_turns():
    source = Path(main_module.__file__).read_text()
    assert "reminders, config, api, api, speech, memory)" in source


def test_words_are_gone_a_minute_after_the_last_page_even_if_nothing_happened_since(tmp_path):
    token = dashboard.Access(tmp_path).login(dashboard.Access(tmp_path).new_code())

    async def test(session, api):
        async def ask(after):
            url = f"{BASE}/dashboard/live?after={after}"
            return await (await session.get(url, headers={"Cookie": f"{dashboard.COOKIE}={token}"})).json()

        await ask(-1)
        await session.post(f"{BASE}/voice", data=b"a", headers=signed("POST", "/voice", b"a"))
        await until(lambda: any(e["stage"] == "request" and e["phase"] == "end" for _, e in api._live_events))
        api._live_viewed_at -= 61
        return (await ask(0))["events"]

    assert with_server(tmp_path, FakeBrain(), test) == []


# Pairing


def test_a_signed_request_cannot_be_replayed_after_a_restart(tmp_path):
    devices = Devices(tmp_path)
    assert devices.pair(devices.new_code(), PUBLIC_B64, "test")
    header = signed("GET", "/memories")["X-Mitauri-Auth"]
    assert devices.verify(header, "GET", "/memories", b"")
    assert Devices(tmp_path).verify(header, "GET", "/memories", b"") is None


def test_a_full_disk_while_pairing_keeps_the_devices_already_paired(tmp_path, monkeypatch):
    devices = Devices(tmp_path)
    device = devices.pair(devices.new_code(), PUBLIC_B64, "test")

    def full(self, *_, **__):
        if isinstance(self, Path):
            self.open("w").close()  # as write_text does: emptied first, then the write fails
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_text", full)
        patch.setattr(os, "fdopen", full)
        with pytest.raises(OSError):
            devices.remove("someone else")
        assert devices.verify(signed("GET", "/ws")["X-Mitauri-Auth"], "GET", "/ws", b"") == device
    assert device in Devices(tmp_path).all()


# The scheduler


class Phone:
    def __init__(self, reachable=True):
        self.reachable, self.sent = reachable, []

    async def deliver(self, kind, text, **_):
        self.sent.append((kind, text))
        return self.reachable

    async def show_live(self, *_):
        return True


def make_bot(tmp_path, phone, brain=None, **settings):
    config = Config(data_dir=tmp_path, timezone="Europe/Berlin", model="haiku", claude_bin="unused", **settings)
    bot = MitauriBot(42, brain, Reminders(tmp_path / "reminders.db"), config, phone)
    bot.discord = []

    async def send(text):
        bot.discord.append(text)

    bot._send_to_owner = send
    return bot


def past(seconds=1):
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def this_minute():
    return datetime.now(BERLIN).strftime("%H:%M")


def test_a_slow_briefing_holds_up_no_reminder(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "CHECK_INTERVAL_SECONDS", 0.05)

    async def go():
        brain = SlowBrain()
        phone = Phone()
        bot = make_bot(tmp_path, phone, brain, briefing_time=this_minute())
        await asyncio.wait_for(bot._tick(), 2)
        bot._reminders.add("milk", past())
        await asyncio.wait_for(bot._tick(), 2)
        early = list(phone.sent)
        brain.go.set()
        await asyncio.sleep(0.05)
        await bot._tick()
        assert len(brain.asked) == 1
        return early, phone.sent

    early, sent = asyncio.run(go())
    assert early == [("notify", "milk")] and len(sent) == 2


def test_a_slow_timetable_does_not_delay_the_alarm(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "CHECK_INTERVAL_SECONDS", 0.05)
    lessons = [{"date": 20261102, "startTime": 950, "endTime": 1035, "su": [], "ro": [], "te": []}]
    slow = []

    def upcoming(*_):
        if slow:
            time.sleep(1)
        return lessons

    monkeypatch.setattr(untis, "upcoming", upcoming)
    monkeypatch.setattr(wake, "play", lambda *_: True)
    monkeypatch.setattr(wake, "with_tone", lambda audio: audio)
    monkeypatch.setattr(wake, "wav_seconds", lambda audio: 1)
    wake.save_settings(tmp_path, enabled=True, minutes_before=90)

    async def go():
        phone = Phone()
        bot = make_bot(tmp_path, phone)
        bot._speech = SimpleNamespace(synthesize=lambda *_: b"")
        await bot._check_school_wake(datetime(2026, 11, 2, 7, 0, tzinfo=BERLIN))
        slow.append(1)
        bot._next_timetable_check = 0.0
        started = time.monotonic()
        await bot._check_school_wake(datetime(2026, 11, 2, 8, 21, tzinfo=BERLIN))
        await until(lambda: phone.sent)
        return time.monotonic() - started

    assert asyncio.run(go()) < 0.6


def test_a_slow_connection_lookup_does_not_delay_a_call(tmp_path, monkeypatch):
    monkeypatch.setattr(transit, "leave_plan", lambda *_: time.sleep(0.8))
    monkeypatch.setattr(MitauriBot, "_rain_tip", lambda *_: None)

    async def go():
        phone = Phone()
        bot = make_bot(tmp_path, phone)
        bot._reminders.add(json.dumps(trip_alert(past(5))), past(5), TRIP)
        bot._reminders.add("wake up", past(), CALL)
        started = time.monotonic()
        checking = asyncio.create_task(bot._tick())
        await until(lambda: ("ring", "wake up") in phone.sent)
        seconds = time.monotonic() - started
        await checking
        return seconds

    assert asyncio.run(go()) < 0.4


def test_a_call_due_during_a_slow_connection_lookup_still_rings(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "CHECK_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(transit, "leave_plan", lambda *_: time.sleep(0.8))
    monkeypatch.setattr(MitauriBot, "_rain_tip", lambda *_: None)

    async def go():
        phone = Phone()
        bot = make_bot(tmp_path, phone)
        bot._reminders.add(json.dumps(trip_alert(past(5))), past(5), TRIP)
        await bot._tick()
        bot._reminders.add("wake up", past(), CALL)
        await bot._tick()
        early = list(phone.sent)
        await until(lambda: len(phone.sent) == 2)
        await asyncio.sleep(0.01)
        return early, bot._reminders.pending()

    early, pending = asyncio.run(go())
    assert early == [("ring", "wake up")] and pending == []


def test_a_left_behind_warning_nobody_could_take_waits(tmp_path):
    phone = Phone(False)
    bot = make_bot(tmp_path, phone)
    warnings = [["bag"]]
    bot.presence = SimpleNamespace(newly_left_behind=lambda: warnings.pop() if warnings else [])

    async def down(text):
        raise OSError

    bot._send_to_owner = down
    asyncio.run(bot._tick())
    phone.reachable = True
    phone.sent.clear()
    asyncio.run(bot._tick())
    asyncio.run(bot._tick())
    assert len(phone.sent) == 1 and "left behind" in phone.sent[0][1]


def test_a_reminder_comes_on_time_rather_than_at_the_next_check(tmp_path):
    async def go():
        phone = Phone()
        bot = make_bot(tmp_path, phone)
        due = datetime.now(timezone.utc) + timedelta(seconds=0.3)
        bot._reminders.add("tea", due)
        schedule = asyncio.create_task(bot._run_schedule(discord_wait=0))
        await until(lambda: phone.sent, 4)
        late = datetime.now(timezone.utc) - due
        schedule.cancel()
        return late.total_seconds()

    assert asyncio.run(go()) < 0.5


def test_an_overdue_reminder_does_not_make_the_schedule_spin(tmp_path):
    bot = make_bot(tmp_path, Phone(False))
    bot._reminders.add("tea", past())
    assert bot._seconds_to_next_check() == bot_module.CHECK_INTERVAL_SECONDS


def trip_alert(leave):
    return {"origin": "A", "destination": "B", "arrive_by": leave.isoformat(), "walk": 5, "leave": leave.isoformat(), "trip": "S 1"}


def test_a_leave_alert_survives_an_answer_the_timetable_code_cannot_read(tmp_path, monkeypatch):
    def odd(*_):
        raise KeyError("id")

    monkeypatch.setattr(transit, "leave_plan", odd)
    monkeypatch.setattr(MitauriBot, "_rain_tip", lambda *_: None)
    phone = Phone()
    bot = make_bot(tmp_path, phone)
    bot._reminders.add(json.dumps(trip_alert(past())), past(), TRIP)
    asyncio.run(bot._tick())
    assert len(phone.sent) == 1 and "Time to leave" in phone.sent[0][1]


def test_a_leave_alert_waiting_for_the_phone_asks_the_timetable_only_once(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setattr(transit, "leave_plan", lambda *_: asked.append(1))
    monkeypatch.setattr(MitauriBot, "_rain_tip", lambda *_: None)
    phone = Phone(False)
    bot = make_bot(tmp_path, phone)
    bot._reminders.add(json.dumps(trip_alert(past())), past(), TRIP)
    for _ in range(4):
        asyncio.run(bot._tick())
    phone.reachable = True
    phone.sent.clear()
    asyncio.run(bot._tick())
    asyncio.run(bot._tick())
    assert len(asked) == 1 and len(phone.sent) == 1 and len(bot.discord) == 1
    assert bot._reminders.pending() == []


def test_an_undelivered_briefing_waits_for_the_phone(tmp_path):
    phone = Phone(False)
    bot = make_bot(tmp_path, phone, FakeBrain(), briefing_time=this_minute())
    asyncio.run(bot._tick())
    asyncio.run(bot._tick())
    phone.reachable = True
    phone.sent.clear()
    asyncio.run(bot._tick())
    asyncio.run(bot._tick())
    assert len(phone.sent) == 1 and "briefing" in phone.sent[0][1]
    assert bot.discord == []  # it never goes to Discord


def test_one_broken_routine_does_not_stop_the_next(tmp_path):
    class Broken(FakeBrain):
        async def ask(self, text, image=None):
            if "first" in text:
                raise FileNotFoundError("claude")
            return "second done"

    phone = Phone()
    bot = make_bot(tmp_path, phone, Broken())
    now = datetime.now(BERLIN)
    routines = Routines(tmp_path / "routines.db")
    routines.add("first", now.strftime("%H:%M"))
    routines.add("second", now.strftime("%H:%M"))

    async def go():
        await bot._run_routines(now)
        await bot._routine_task

    asyncio.run(go())
    assert ("notify", "second done") in phone.sent and len(phone.sent) == 2


def test_a_routines_trace_ends_when_the_routine_does(tmp_path):
    class Traced(FakeBrain):
        async def ask(self, text, image=None):
            await asyncio.sleep(0.02)  # the check that started it is over by now
            trace.emit("brain")
            return "done"

    events = []
    bot = make_bot(tmp_path, Phone(), Traced())
    now = datetime.now(BERLIN)
    Routines(tmp_path / "routines.db").add("x", now.strftime("%H:%M"))

    async def go():
        await bot._tick()
        await bot._routine_task

    stop = trace.subscribe(events.append)
    try:
        asyncio.run(go())
    finally:
        stop()
    assert [(e["stage"], e["phase"]) for e in events] == [("request", "start"), ("brain", "event"), ("request", "end")]


def test_any_failure_to_load_the_timetable_warns_the_user(tmp_path, monkeypatch):
    def cut_off(*_):
        raise IncompleteRead(b"")  # not an OSError

    monkeypatch.setattr(untis, "upcoming", cut_off)
    wake.save_settings(tmp_path, enabled=True)
    phone = Phone()
    bot = make_bot(tmp_path, phone)
    asyncio.run(bot._tick())
    assert len(phone.sent) == 1 and "Set an alarm" in phone.sent[0][1]


def test_discord_is_told_about_a_waiting_reminder_once_it_works_again(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "DISCORD_RETRY_SECONDS", 0)
    bot = make_bot(tmp_path, Phone(False))
    working, told = [], []

    async def send(text):
        if not working:
            raise ConnectionResetError
        told.append(text)

    bot._send_to_owner = send
    bot._reminders.add("milk", past())
    asyncio.run(bot._tick())
    working.append(1)
    for _ in range(3):
        asyncio.run(bot._tick())
    assert len(told) == 1


def test_discord_being_down_at_the_start_stops_nothing_else(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "DISCORD_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "DISCORD_WAIT_SECONDS", 0.01)
    phone, tries = Phone(), []
    bot = make_bot(tmp_path, phone)
    bot._reminders.add("milk", past())

    async def start(token):
        tries.append(token)
        if len(tries) < 3:
            raise OSError("no route to discord")
        await until(lambda: phone.sent)

    bot.start = start

    class Quiet:
        async def start(self, hosts): pass
        async def stop(self): pass
        async def warm(self): pass
        async def close(self): pass

    asyncio.run(asyncio.wait_for(main_module.serve(bot, "t", Quiet(), Quiet()), 5))
    assert len(tries) == 3 and phone.sent == [("notify", "milk")]


# Presence


KEY = b"k" * 32


def bag(counter):
    payload = presence.private_beacon_payload(presence.beacon_key(KEY, "bag"), counter)
    return {"listening": True, "sightings": [{"p": payload.hex(), "r": -60}]}


NOTHING = {"listening": True, "sightings": []}


def test_opening_the_app_a_few_times_does_not_raise_a_false_alarm():
    """The app reports at once each time its sensors start, before a scan could have heard anything."""
    sensor = presence.Presence(KEY, ["bag"], ["bag"])
    sensor.handle_report("phone", bag(1), 1000)
    for second in (1005, 1010, 1015, 1020):
        sensor.handle_report("phone", NOTHING, second)
        assert sensor.newly_left_behind(second) == []
    for second in (1080, 1140, 1200):
        sensor.handle_report("phone", NOTHING, second)
    assert sensor.newly_left_behind(1200) == ["bag"]  # really gone


def test_misses_from_before_a_long_silence_do_not_count():
    sensor = presence.Presence(KEY, ["bag"], ["bag"])
    sensor.handle_report("phone", bag(1), 1000)
    for second in (1060, 1120, 9000):  # two missed scans, then hours without a connection
        sensor.handle_report("phone", NOTHING, second)
    assert sensor.newly_left_behind(9000) == []
    for second in (9060, 9120):
        sensor.handle_report("phone", NOTHING, second)
    assert sensor.newly_left_behind(9120) == ["bag"]


def test_an_impossible_signal_strength_cannot_break_the_status():
    sensor = presence.Presence(KEY, ["bag"], ["bag"])
    report = bag(1)
    for strength in (-10**9, float("-inf"), float("nan")):
        report["sightings"][0]["r"] = strength
        sensor.handle_report("laptop", report, 1000)
        sensor.handle_line(json.dumps({"t": presence.token_for(KEY, 3), "r": strength}), 1000)
    assert sensor.status(1000)["sensors"]["bag"]["laptop"]["state"] == "away"


def test_a_sensor_pulled_out_while_it_is_being_opened_is_found_again(monkeypatch):
    import serial
    import termios
    opened = []

    class Port:
        def open(self):
            opened.append(1)
            if len(opened) == 1:
                raise termios.error(5, "Input/output error")  # not an OSError, and pyserial lets it through
            if len(opened) > 2:
                raise SystemExit

        def readline(self):
            raise serial.SerialException("unplugged")

        def close(self):
            pass

    monkeypatch.setattr(serial, "Serial", Port)
    monkeypatch.setattr(presence, "RECONNECT_SECONDS", 0)
    with pytest.raises(SystemExit):
        presence.Presence(KEY)._read_forever("/dev/x", "desk")
    assert len(opened) == 3


def test_a_garbled_answer_does_not_end_the_listener(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    key = KEY_PAIR.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (tmp_path / "key.pem").write_bytes(key)
    (tmp_path / "config.json").write_text(json.dumps({"server": "100.64.0.1", "device": "d"}))
    sent = []

    async def listen_once(heard):
        if len(sent) == 2:
            raise asyncio.CancelledError
        return True

    def send_report(*_):
        sent.append(1)
        raise BadStatusLine("")  # the server was stopped halfway through its answer

    monkeypatch.setattr(listener, "listen_once", listen_once)
    monkeypatch.setattr(listener, "send_report", send_report)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(listener.run(tmp_path))
    assert len(sent) == 2


# Voices


def test_a_cut_off_line_in_the_score_log_does_not_stop_the_server_from_starting(tmp_path):
    now = int(time.time())
    good = json.dumps({"time": now, "score": 0.5})
    (tmp_path / "speaker_scores.jsonl").write_text(f'{good}\n{{"time": {now}, "sc\n{good}\n')
    Voices(tmp_path).prune_scores()
    assert (tmp_path / "speaker_scores.jsonl").read_text() == f"{good}\n{good}\n"


def test_the_owner_cannot_be_stored_a_second_time_as_a_friend(tmp_path):
    """An unclear "lern meine Stimme" counts as a guest. The clear sentences that follow show it's the owner."""
    voices = Voices(tmp_path)
    vector = np.ones(4, dtype=np.float32) / 2
    owner = voices.add("Alex", "owner", [vector])
    enrollment = Enrollment(voices)
    enrollment.handle("lern meine stimme", Speaker("guest", score=0.4), 1.0)
    enrollment.handle("ja", Speaker("guest"), 0.4)
    enrollment.handle("Alex", Speaker("guest"), 0.4)
    said = enrollment.handle(SENTENCES[0], Speaker("owner", "Alex", 0.8, owner, vector), 4.0)
    assert "kenne deine Stimme schon" in said and not enrollment.active
    assert [p["role"] for p in voices.persons()] == ["owner"]


# The status page


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_a_hidden_page_never_starts_polling_live_events(tmp_path):
    page = Path(dashboard.__file__).with_name("page.js").read_text()
    harness = """
const asked = [];
const element = () => new Proxy(function () {}, {get: (t, k) => k in t ? t[k] : k === "style" ? {} : element(), set: () => true, apply: () => element()});
globalThis.Node = class {};
globalThis.document = {hidden: HIDDEN, getElementById: element, createElement: element, createTextNode: element, addEventListener() {}};
globalThis.location = {hash: "", pathname: "/"};
globalThis.requestAnimationFrame = () => {};
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => {};
globalThis.fetch = async (url) => { asked.push(url.split("?")[0]); return {ok: true, status: 200, json: async () => url.includes("live")
  ? {threshold: 0.4, next: 0, events: [], history: []}
  : {issues: [], sensors: {}, phone: {connected: false, location: {}}, watch: {}, server: {uptime_seconds: 1, modules_off: []}, devices: [], reporters: {}, problems: [], now: 1}}; };
process.on("exit", () => console.log(asked.join(" ")));
"""
    asked = {}
    for hidden in ("true", "false"):
        script = tmp_path / f"{hidden}.cjs"
        script.write_text(harness.replace("HIDDEN", hidden) + page)
        run = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
        assert run.returncode == 0, run.stderr
        asked[hidden] = run.stdout.split()
    assert asked == {"true": ["/dashboard/status"], "false": ["/dashboard/status", "/dashboard/live"]}
