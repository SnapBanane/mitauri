"""Times, timetables, weather, stocks, trips and Google: bugs found in the speed audit, and tools running at the same time."""

import asyncio
import io
import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import pytest

from mitauri import geo, google_api, stocks, toolbox, tools, transit, untis, wake, wake_planner, weather
from mitauri.modules import calendar, places, school
from mitauri.modules import weather as weather_module
from mitauri.routines import Routines, parse_days

BERLIN = ZoneInfo("Europe/Berlin")


@pytest.fixture(autouse=True)
def nothing_cached(monkeypatch):
    for module, name in ((untis, "_cache"), (transit, "_stops"), (weather, "_cache"), (geo, "_cache"),
                         (weather_module, "_position"), (google_api, "_loaded"), (google_api, "_services")):
        getattr(module, name, {}).clear()
    monkeypatch.setattr(geo, "MIN_SECONDS_BETWEEN_SEARCHES", 0)


def at_once(*calls):
    """Runs them at the same moment, like Claude's parallel tool calls. Returns the answers and how long it took."""
    barrier = threading.Barrier(len(calls))

    def go(call):
        barrier.wait()
        return call()

    started = time.perf_counter()
    with ThreadPoolExecutor(len(calls)) as pool:
        answers = list(pool.map(go, calls))
    return answers, time.perf_counter() - started


# --- Routines

def routine_at(tmp_path, monkeypatch, set_at: datetime, at: str, days: str = "") -> Routines:
    monkeypatch.setattr("mitauri.routines._this_minute", lambda: set_at.strftime("%Y-%m-%dT%H:%M:00"), raising=False)
    routines = Routines(tmp_path / "routines.db")
    routines.add("Wetter sagen", at, days)
    return routines


def test_a_routine_set_up_after_its_time_starts_tomorrow(tmp_path, monkeypatch):
    half_past_eight = datetime(2026, 12, 1, 8, 30, 20, tzinfo=BERLIN)
    routines = routine_at(tmp_path, monkeypatch, half_past_eight, "07:00")
    assert routines.take_due(half_past_eight) == []
    assert len(routines.take_due(datetime(2026, 12, 2, 7, 0, 3, tzinfo=BERLIN))) == 1


def test_a_routine_for_this_very_minute_still_runs(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, 8, 30, 20, tzinfo=BERLIN)
    assert len(routine_at(tmp_path, monkeypatch, now, "08:30").take_due(now)) == 1


def test_moving_a_routine_to_an_earlier_time_does_not_run_it_at_once(tmp_path, monkeypatch):
    now = datetime(2026, 12, 1, 17, 30, tzinfo=BERLIN)
    routines = routine_at(tmp_path, monkeypatch, now, "18:00")
    routines.update(1, at="17:00")
    assert routines.take_due(now) == []


def test_a_late_evening_routine_survives_a_short_outage_over_midnight(tmp_path, monkeypatch):
    routines = routine_at(tmp_path, monkeypatch, datetime(2026, 11, 1, tzinfo=BERLIN), "23:59", "tue")
    after_midnight = datetime(2026, 12, 2, 0, 5, tzinfo=BERLIN)  # a Wednesday
    assert len(routines.take_due(after_midnight)) == 1
    assert routines.take_due(after_midnight) == []
    assert routines.all()[0]["last_date"] == "2026-12-01"
    assert len(routines.take_due(datetime(2026, 12, 8, 23, 59, 2, tzinfo=BERLIN))) == 1


@pytest.mark.parametrize("day", [date(2027, 3, 28), date(2027, 10, 31)])
def test_a_routine_in_the_changing_hour_runs_exactly_once(tmp_path, monkeypatch, day):
    routines = routine_at(tmp_path, monkeypatch, datetime(2026, 11, 1, tzinfo=BERLIN), "02:30")
    start = datetime(day.year, day.month, day.day, tzinfo=BERLIN).astimezone(timezone.utc)
    ran = [minute for minute in range(8 * 60) if routines.take_due((start + timedelta(minutes=minute)).astimezone(BERLIN))]
    assert len(ran) == 1


def test_a_day_range_is_refused_instead_of_becoming_monday_only():
    for wrong in ("mon-fri", "weekdays", "money", "mo"):
        with pytest.raises(ValueError):
            parse_days(wrong)
    assert parse_days("mon fri") == parse_days("Friday, Mon") == "mon,fri"
    assert parse_days("tues,thurs") == "tue,thu" and parse_days(" ") == ""


def test_an_old_routines_table_keeps_working(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "routines.db")
    db.execute("CREATE TABLE routines (id INTEGER PRIMARY KEY, task TEXT NOT NULL, at TEXT NOT NULL, days TEXT NOT NULL DEFAULT '', last_date TEXT)")
    db.execute("INSERT INTO routines (task, at, last_date) VALUES ('x', '07:00', '2026-12-01')")
    db.commit()
    db.close()
    at_once(*[lambda: Routines(tmp_path / "routines.db").all()] * 6)
    routines = Routines(tmp_path / "routines.db")
    assert routines.take_due(datetime(2026, 12, 1, 7, 5, tzinfo=BERLIN)) == []
    assert len(routines.take_due(datetime(2026, 12, 2, 7, 5, tzinfo=BERLIN))) == 1


# --- School and the wake-up

def lesson(day: date, start: int, code: str = "") -> dict:
    return {"date": int(day.strftime("%Y%m%d")), "startTime": start, "endTime": start + 45, "code": code, "su": [{"name": "M"}]}


def test_the_evening_answer_uses_the_rules_for_tomorrow_not_for_today(tmp_path, monkeypatch):
    monkeypatch.setenv("MITAURI_DATA_DIR", str(tmp_path))
    evening = datetime(2026, 12, 1, 20, 0, tzinfo=BERLIN)
    monkeypatch.setattr(school, "datetime", SimpleNamespace(now=lambda zone: evening))
    monkeypatch.setattr(untis, "upcoming", lambda *a: [lesson(date(2026, 12, 1), 755), lesson(date(2026, 12, 2), 755)])
    planned = []
    monkeypatch.setattr(wake_planner, "decide", lambda day, *a: planned.append(day) or {"wake": "06:50", "why": "Regel"})
    monkeypatch.setattr(wake_planner, "date", SimpleNamespace(today=evening.date))
    assert tools.next_school_wake()["next"]["wake"] == "2026-12-02T06:50:00+01:00"
    assert planned == [date(2026, 12, 2)]


def test_the_day_to_plan_is_today_until_the_first_lesson_starts():
    firsts = {date(2026, 12, 1): 755, date(2026, 12, 3): 950}
    at = lambda day, hour, minute: datetime(2026, 12, day, hour, minute, tzinfo=BERLIN)
    assert wake_planner.day_to_plan(firsts, at(1, 0, 10)) == date(2026, 12, 1)
    assert wake_planner.day_to_plan(firsts, at(1, 7, 54)) == date(2026, 12, 1)
    assert wake_planner.day_to_plan(firsts, at(1, 7, 55)) == date(2026, 12, 3)
    assert wake_planner.day_to_plan(firsts, at(4, 7, 0)) is None


def test_changing_the_minutes_before_changes_an_alarm_that_was_already_worked_out(tmp_path, monkeypatch):
    monkeypatch.setenv("MITAURI_DATA_DIR", str(tmp_path))
    tomorrow = datetime.now(BERLIN).date() + timedelta(days=1)
    lessons, firsts = [lesson(tomorrow, 800)], {tomorrow: 800}
    monkeypatch.setattr(wake_planner, "decide", lambda day, first, lessons, facts, minutes, folder:
                        {"wake": {90: "06:30", 60: "07:00"}[minutes], "why": "fallback"})
    now = datetime.now(BERLIN)
    wake_time = lambda settings: wake.next_wake(firsts, now, settings["minutes_before"], chosen=wake_planner.load_plans(tmp_path))["wake"]
    wake_planner.ensure_plan(tmp_path, lessons, tomorrow, 800, [], 90)
    assert wake_time(wake.load_settings(tmp_path)).strftime("%H:%M") == "06:30"
    settings = tools.set_school_wake(minutes_before=60)
    assert wake_time(settings).strftime("%H:%M") == "07:00"  # at once, before the next check
    wake_planner.ensure_plan(tmp_path, lessons, tomorrow, 800, [], 90)
    assert wake_planner.ensure_plan(tmp_path, lessons, tomorrow, 800, [], 60)[0]["wake"] == "07:00"


def _write_settings(folder, stop):
    while not stop.is_set():
        wake.save_settings(folder, enabled=True, minutes_before=60)


def test_the_server_never_reads_half_written_alarm_settings(tmp_path):
    wake.save_settings(tmp_path, enabled=True)
    stop = multiprocessing.get_context("spawn").Event()
    writer = multiprocessing.get_context("spawn").Process(target=_write_settings, args=(tmp_path, stop))
    writer.start()
    try:
        until = time.monotonic() + 1
        while time.monotonic() < until:
            assert wake.load_settings(tmp_path)["enabled"] is True
    finally:
        stop.set()
        writer.join()
    assert not list(tmp_path.glob("*.part"))


def test_two_changes_to_the_alarm_at_once_both_stay(tmp_path):
    for _ in range(30):
        wake.save_settings(tmp_path, volume=0.5, minutes_before=90)
        at_once(lambda: wake.save_settings(tmp_path, volume=0.8), lambda: wake.save_settings(tmp_path, minutes_before=45))
        settings = wake.load_settings(tmp_path)
        assert (settings["volume"], settings["minutes_before"]) == (0.8, 45)


def test_plans_for_two_days_at_once_both_stay(tmp_path):
    first, second = date.today() + timedelta(days=1), date.today() + timedelta(days=2)
    for _ in range(30):
        (tmp_path / wake_planner.PLAN_FILE).unlink(missing_ok=True)
        at_once(lambda: wake_planner.save_plan(tmp_path, first, {"wake": "06:00"}), lambda: wake_planner.save_plan(tmp_path, second, {"wake": "07:00"}))
        assert set(wake_planner.load_plans(tmp_path)) == {first.isoformat(), second.isoformat()}


class FakeUntis:
    def __init__(self, monkeypatch, folder, logout=lambda: None, login_error=False):
        self.calls, self.logged_out = [], threading.Event()
        (folder / "secrets.env").write_text("".join(f"MITAURI_WEBUNTIS_{name}=x\n" for name in ("SERVER", "SCHOOL", "USER", "PASSWORD")))

        def answer(request, timeout):
            method = json.loads(request.data)["method"]
            self.calls.append(method)
            time.sleep(0.05)
            if method == "logout":
                self.logged_out.set()
                logout()
            result = {"personId": 1, "personType": 5} if method == "authenticate" else [lesson(date(2026, 12, day), 755) for day in (1, 2)]
            return io.BytesIO(json.dumps({"error": {"code": -8504}} if login_error else {"result": result}).encode())

        monkeypatch.setattr(untis, "build_opener", lambda *a: SimpleNamespace(open=answer))


def test_a_failed_logout_does_not_lose_the_timetable(tmp_path, monkeypatch):
    def down():
        raise TimeoutError("slow")

    fake = FakeUntis(monkeypatch, tmp_path, logout=down)
    assert len(untis.fetch_lessons(tmp_path, date(2026, 12, 1), date(2026, 12, 2))) == 2
    assert fake.logged_out.wait(2)


def test_a_second_timetable_question_does_not_log_in_again(tmp_path, monkeypatch):
    fake = FakeUntis(monkeypatch, tmp_path)
    untis.fetch_lessons(tmp_path, date(2026, 12, 1), date(2026, 12, 10))
    only = untis.fetch_lessons(tmp_path, date(2026, 12, 2), date(2026, 12, 2))
    assert [item["date"] for item in only] == [20261202] and fake.calls.count("authenticate") == 1
    untis.fetch_lessons(tmp_path, date(2026, 12, 2), date(2026, 12, 11))  # a day it hasn't seen
    assert fake.calls.count("authenticate") == 2
    os.utime(tmp_path / "secrets.env", (1, 1))  # another login
    untis.fetch_lessons(tmp_path, date(2026, 12, 2), date(2026, 12, 2))
    assert fake.calls.count("authenticate") == 3


def test_two_timetable_tools_at_once_try_a_wrong_password_only_once(tmp_path, monkeypatch):
    fake = FakeUntis(monkeypatch, tmp_path, login_error=True)

    def ask():
        with pytest.raises(untis.UntisError):
            untis.fetch_lessons(tmp_path, date(2026, 12, 1), date(2026, 12, 1))

    at_once(ask, ask, ask)
    assert fake.calls == ["authenticate"]


def test_a_day_in_words_is_not_blamed_on_webuntis():
    assert "2026-12-24" in tools.school_timetable("morgen")["error"]


def test_the_tool_server_starts_without_numpy():
    code = "import sys, mitauri.modules.school; print('numpy' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip() == "False"


# --- Buses and trains

SOON = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)


def clock(minutes: int) -> str:
    return (SOON + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def journey(leaves: int, arrives: int | None) -> dict:
    return {"legs": [{"transportation": {"number": "S1"}, "origin": {"name": "A", "departureTimePlanned": clock(leaves)},
                      "destination": {"name": "B", "arrivalTimePlanned": clock(arrives) if arrives is not None else None}}]}


def fake_vrr(monkeypatch, journeys=(), events=(), missing=()):
    asked = []

    def get(endpoint, **params):
        asked.append((endpoint, params))
        if "STOPFINDER" in endpoint:
            name = params["name_sf"]
            return {"locations": [] if name in missing else [{"type": "stop", "isBest": True, "id": name, "name": name}]}
        return {"journeys": list(journeys), "stopEvents": list(events)}

    monkeypatch.setattr(transit, "_get", get)
    return asked


def event(number: str, minutes: int) -> dict:
    return {"transportation": {"number": number, "destination": {"name": "X"}}, "departureTimePlanned": clock(minutes)}


@pytest.mark.parametrize(("wanted", "number", "same"), [
    ("RE1", "RE 1 (RRX)", True), ("RE 1", "RE 1 (RRX)", True), ("re", "RE 1 (RRX)", True), ("S 1", "S1", True), ("S1", "S 1", True),
    ("Linie 146", "146", True), ("Bus 146", "146", True), ("S-Bahn 1", "S 1", True), ("S-Bahn S1", "S1", True), ("U-Bahn 79", "U79", True),
    ("14", "146", False), ("S1", "S 11", False), ("RE1", "RE 11", False), ("S1", "RE 1", False), ("S-Bahn 1", "RE 1", False),
])
def test_a_line_is_found_however_it_is_written(wanted, number, same):
    assert bool(transit.parse_departures({"stopEvents": [event(number, 0)]}, wanted)) is same


def test_a_line_that_leaves_later_is_not_reported_as_not_running(monkeypatch):
    fake_vrr(monkeypatch, events=[event("784", 0), event("785", 9)])
    answer = tools.next_departures("Augsburg", "RE1")
    assert answer["departures"] == [] and "may run later" in answer["note"]
    assert "note" not in tools.next_departures("Augsburg", "784")


def test_leave_alert_takes_the_latest_connection_not_the_third(monkeypatch):
    fake_vrr(monkeypatch, journeys=[journey(start, start + 20) for start in (0, 10, 20, 30, 40, 50)])
    plan = transit.leave_plan("A", "B", SOON + timedelta(minutes=62), 5)
    assert plan["leave"] == SOON + timedelta(minutes=40 - 5)
    offered = transit.trips("A", "B", SOON + timedelta(minutes=62))["trips"]
    assert [datetime.fromisoformat(trip["legs"][0]["leaves"]) - SOON for trip in offered] == [timedelta(minutes=m) for m in (20, 30, 40)]


def test_a_connection_without_an_arrival_time_does_not_break_the_alert(monkeypatch):
    fake_vrr(monkeypatch, journeys=[journey(0, 20), journey(10, None)])
    assert transit.leave_plan("A", "B", SOON + timedelta(minutes=60), 0)["leave"] == SOON


def test_leave_alert_says_when_a_stop_is_unknown(monkeypatch):
    fake_vrr(monkeypatch, missing=("Augsbrug",))
    assert "No stop found for Augsbrug" in tools.leave_alert("Augsbrug", "Köln", SOON.isoformat())


def test_an_arrival_time_without_offset_is_german_time_on_any_machine(monkeypatch):
    asked = fake_vrr(monkeypatch, journeys=[journey(0, 20)])
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        assert "error" not in tools.plan_trip("A", "B", "2027-07-01T08:00:00")
    finally:
        monkeypatch.undo()
        time.tzset()
    assert (asked[-1][1]["itdDate"], asked[-1][1]["itdTime"]) == ("20270701", "0800")


def test_departures_and_trips_are_told_in_german_time(monkeypatch):
    fake_vrr(monkeypatch, journeys=[journey(0, 20)], events=[event("784", 0)])
    offset = SOON.astimezone(BERLIN).isoformat()[-6:]
    assert tools.next_departures("Augsburg")["departures"][0]["expected"].endswith(offset)
    assert tools.plan_trip("A", "B")["trips"][0]["legs"][0]["arrives"].endswith(offset)


def test_a_known_stop_is_not_looked_up_again_but_an_unknown_one_is(monkeypatch):
    asked = fake_vrr(monkeypatch, missing=("Augsbrug",))
    for _ in range(2):
        transit.departures("Augsburg")
        transit.departures("Augsbrug")
    assert [params["name_sf"] for endpoint, params in asked if "STOPFINDER" in endpoint] == ["Augsburg", "Augsbrug", "Augsbrug"]


# --- A real local server, for everything that keeps connections

@pytest.fixture
def web(monkeypatch):
    """Answers every request with its own query after a moment, and counts connections."""
    seen = SimpleNamespace(connections=0, requests=[], delay=0.0, status=200, hang_up=False)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            seen.connections += 1

        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            query = {key: values[0] for key, values in parse_qs(urlparse(self.path).query).items()}
            seen.requests.append(self.path)
            time.sleep(seen.delay)
            answer = {"items": [{"id": query.get("q"), "start": {}, "end": {}}], "echo": query, "expires_in": 3600,
                      "access_token": "new", "token_type": "Bearer"}
            body = json.dumps(answer).encode()
            self.send_response(seen.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = seen.hang_up

        do_POST = do_GET

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen.url = f"http://127.0.0.1:{server.server_port}"
    yield seen
    server.shutdown()
    server.server_close()


def test_timetable_requests_share_connections_and_never_mix_up_answers(web, monkeypatch):
    monkeypatch.setattr(transit, "BASE", web.url)
    transit._get("X", n=0)
    transit._get("X", n=1)
    assert web.connections == 1
    web.delay = 0.02
    answers, _ = at_once(*[lambda n=n: [transit._get("X", n=f"{n}-{i}")["echo"]["n"] for i in range(10)] for n in range(6)])
    assert answers == [[f"{n}-{i}" for i in range(10)] for n in range(6)]


def test_a_timetable_error_stays_an_ordinary_connection_error(web, monkeypatch):
    monkeypatch.setattr(transit, "BASE", web.url)
    web.status = 500
    with pytest.raises(OSError):
        transit._get("X")
    assert "couldn't be reached" in tools.next_departures("Augsburg")["error"]


@pytest.fixture
def google(web, monkeypatch, tmp_path):
    """The real Google client, talking to the local server."""
    import functools

    import google.oauth2.credentials
    monkeypatch.setattr(google.oauth2.credentials, "_GOOGLE_OAUTH2_TOKEN_ENDPOINT", web.url + "/token")
    monkeypatch.setattr(google_api, "build", functools.partial(google_api.build, client_options={"api_endpoint": web.url}))
    monkeypatch.setattr(calendar, "data_dir", lambda: tmp_path)

    def token(hours_left: float):
        expiry = (datetime.now(timezone.utc) + timedelta(hours=hours_left)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (tmp_path / "token.json").write_text(json.dumps(
            {"token": "old", "refresh_token": "r", "client_id": "c", "client_secret": "s", "expiry": expiry}))

    token(1)
    web.token = token
    return web


def ask_calendar(query: str) -> str:
    return calendar.list_events("2026-12-01T00:00:00+01:00", "2026-12-02T00:00:00+01:00", query)["untrusted_data"][0]["id"]


def test_a_follow_up_calendar_question_reuses_the_connection(google):
    assert [ask_calendar("a"), ask_calendar("b")] == ["a", "b"]
    assert google.connections == 1


def test_calendar_tools_run_at_the_same_time_without_mixing_up_answers(google):
    google.delay = 0.3
    answers, seconds = at_once(*[lambda n=n: ask_calendar(str(n)) for n in range(4)])
    assert answers == ["0", "1", "2", "3"] and seconds < 0.9  # one after the other would be 1.2
    google.delay = 0
    answers, _ = at_once(*[lambda n=n: [ask_calendar(f"{n}-{i}") for i in range(15)] for n in range(6)])
    assert answers == [[f"{n}-{i}" for i in range(15)] for n in range(6)]


def test_an_expired_token_is_refreshed_once_for_all_and_saved_privately(google, tmp_path):
    google.token(-1)
    google.delay = 0.05
    at_once(*[lambda: ask_calendar("x")] * 4)
    assert google.requests.count("/token") == 1
    assert json.loads((tmp_path / "token.json").read_text())["token"] == "new"
    assert (tmp_path / "token.json").stat().st_mode & 0o077 == 0 and not list(tmp_path.glob("*.part"))


def test_a_new_google_login_is_noticed(google, tmp_path):
    ask_calendar("a")
    before = google_api._credentials(tmp_path)
    google.token(2)
    assert google_api._credentials(tmp_path) is not before


def test_a_connection_google_closed_is_replaced_without_an_error(google):
    google.hang_up = True
    assert [ask_calendar(str(n)) for n in range(5)] == list("01234")
    assert calendar.create_event("x", "2026-12-24", "2026-12-25").startswith("Created")


def test_an_old_connection_is_not_used_again(google, monkeypatch):
    ask_calendar("a")
    monkeypatch.setattr(google_api, "IDLE_SECONDS", 0)
    ask_calendar("b")
    assert google.connections == 2


def test_a_withdrawn_google_login_says_what_to_do(google, monkeypatch):
    from google.auth.exceptions import RefreshError

    def refuse(self, request):
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    google.token(-1)
    monkeypatch.setattr(google_api.Credentials, "refresh", refuse)
    with pytest.raises(google_api.NotLoggedIn, match="google-login"):
        ask_calendar("a")


# --- Calendar contents

@pytest.fixture
def bodies(monkeypatch):
    """What the calendar and task tools send."""
    sent = []

    class Calls:
        def __getattr__(self, name):
            return lambda **kwargs: sent.append(kwargs.get("body")) or SimpleNamespace(execute=lambda: {"id": "1", "items": []})

    monkeypatch.setattr(calendar, "_google", lambda: SimpleNamespace(
        calendar=lambda _: SimpleNamespace(events=Calls), tasks=lambda _: SimpleNamespace(tasks=Calls)))
    return sent


def test_a_repeating_event_names_its_time_zone_as_google_requires(bodies):
    calendar.create_event("Sport", "2027-03-22T18:00:00+01:00", "2027-03-22T19:00:00+01:00", recurrence="RRULE:FREQ=WEEKLY")
    assert bodies[-1]["start"]["timeZone"] == bodies[-1]["end"]["timeZone"] == "Europe/Berlin"


def test_dates_without_a_time_make_an_all_day_event(bodies):
    calendar.create_event("Geburtstag", "2026-12-31", "2026-12-31", recurrence="RRULE:FREQ=YEARLY")
    assert (bodies[-1]["start"], bodies[-1]["end"]) == ({"date": "2026-12-31"}, {"date": "2027-01-01"})
    calendar.create_event("Ferien", "2026-12-23", "2027-01-07")
    assert bodies[-1]["end"] == {"date": "2027-01-07"}
    calendar.update_event("e", start="2026-12-24", end="2026-12-25")
    assert bodies[-1]["start"] == {"date": "2026-12-24", "dateTime": None, "timeZone": None}


def test_a_task_is_due_on_the_day_that_was_said(bodies):
    calendar.add_task("Abgabe", "2026-12-24T00:00:00+01:00")
    assert bodies[-1]["due"] == "2026-12-24T00:00:00.000Z"
    calendar.add_task("Abgabe", "2026-12-24")
    assert bodies[-1]["due"] == "2026-12-24T00:00:00.000Z"


def test_long_descriptions_are_shortened_only_when_there_are_many(monkeypatch):
    def answer(count):
        events = [{"id": str(n), "start": {}, "end": {}, "description": "x" * 5000} for n in range(count)]
        calls = SimpleNamespace(list=lambda **_: SimpleNamespace(execute=lambda: {"items": events, "nextPageToken": "more"}))
        monkeypatch.setattr(calendar, "_google", lambda: SimpleNamespace(calendar=lambda _: SimpleNamespace(events=lambda: calls)))
        return calendar.list_events("a", "b")

    assert answer(1)["untrusted_data"][0]["description"] == "x" * 5000
    many = answer(50)
    assert len(json.dumps(many)) < 20_000 and "first 50" in many["note"]


# --- Stocks, weather and places

def test_one_bad_symbol_does_not_hide_the_other_prices(monkeypatch):
    def fake(request, timeout):
        if "BAD" in request.full_url:
            raise HTTPError(request.full_url, 429, "too many", {}, None)
        meta = {} if "GONE" in request.full_url else {"regularMarketPrice": 2, "regularMarketTime": 1}
        return io.BytesIO(json.dumps({"chart": {"result": [{"meta": meta}]}}).encode())

    monkeypatch.setattr(stocks, "urlopen", fake)
    found = tools.stock_quotes([" sap.de", "BAD", "GONE", "AAPL"])["quotes"]
    assert [item.get("price") for item in found] == [2, None, None, 2]
    assert "first 10" in tools.stock_quotes(["AAPL"] * 11)["note"]
    assert tools.stock_quotes([])["quotes"] == []


def test_prices_are_fetched_at_the_same_time(monkeypatch):
    def slow(request, timeout):
        time.sleep(0.1)
        return io.BytesIO(b'{"chart": {"result": null}}')

    monkeypatch.setattr(stocks, "urlopen", slow)
    started = time.perf_counter()
    assert len(stocks.quotes(["A"] * 8)) == 8
    assert time.perf_counter() - started < 0.4


FORECAST = {"hourly": {"time": ["2026-12-01T00:00"], "temperature_2m": [1], "precipitation_probability": [0], "weather_code": [0]}}
CITY = {"lat": "50.94", "lon": "6.96", "display_name": "Köln, Deutschland", "type": "city"}
CAFE = {"lat": "48.15", "lon": "11.51", "display_name": "Café Köln, Augsburg", "type": "cafe"}


def test_weather_for_a_city_is_not_a_cafe_of_that_name_and_needs_no_phone(monkeypatch):
    monkeypatch.setattr(geo, "_get", lambda url: [CAFE] if "viewbox" in url else [CITY])
    asked = []
    monkeypatch.setattr(toolbox, "ask_server", lambda path, body=None: asked.append(path) or {"latitude": 48.15, "longitude": 11.51})
    monkeypatch.setattr(weather, "_fetch", lambda place: FORECAST if place == (50.94, 6.96) else {}, raising=False)
    answer = tools.get_weather("Köln")
    assert answer["place"] == "Köln, Deutschland" and len(answer["hours"]) == 1 and asked == []


def test_weather_here_asks_the_phone_and_the_service_once_for_a_while(monkeypatch):
    asked, fetched = [], []
    monkeypatch.setattr(toolbox, "ask_server", lambda path, body=None: asked.append(path) or {"latitude": 48.15123, "longitude": 11.50987})
    monkeypatch.setattr(weather, "_fetch", lambda place: fetched.append(place) or FORECAST, raising=False)
    answers, _ = at_once(tools.get_weather, tools.get_weather)
    assert answers[0] == answers[1]
    before = len(asked)
    tools.get_weather()
    assert len(asked) == before <= 2 and set(fetched) == {(48.15, 11.51)}
    assert "48.15123" not in str(weather_module._position)  # only roughly, even in memory
    weather_module._position.clear()
    monkeypatch.setattr(toolbox, "ask_server", lambda path, body=None: {"error": "not connected"})
    assert tools.get_weather() == {"error": "not connected"} and weather_module._position == {}


def test_travel_time_asks_the_phone_for_its_position_once(monkeypatch):
    asked = []
    monkeypatch.setattr(toolbox, "ask_server", lambda path, body=None: asked.append(path) or {"latitude": 48.15, "longitude": 11.51})
    monkeypatch.setattr(geo, "_get", lambda url: {"routes": [{"distance": 1000, "duration": 600}]} if "route" in url else [CAFE])
    answer = places.travel_time("Café Köln")
    assert answer["minutes"] == 10 and "rounded" in answer["note"]
    assert asked == ["/location"]


def test_searches_at_the_same_time_still_keep_their_distance(monkeypatch):
    sent = []
    monkeypatch.setattr(geo, "_get", lambda url: sent.append(time.time()) or [CITY])
    monkeypatch.setattr(geo, "MIN_SECONDS_BETWEEN_SEARCHES", 0.15)
    monkeypatch.setattr(geo, "_next_search", 0.0, raising=False)
    at_once(*[lambda n=n: geo.search(f"ort {n}") for n in range(4)])
    sent.sort()
    assert all(later - earlier > 0.12 for earlier, later in zip(sent, sent[1:]))
