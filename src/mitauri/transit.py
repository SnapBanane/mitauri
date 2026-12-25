"""Live bus and train times from VRR's public timetable service, which needs no account."""

import functools
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = "https://efa.vrr.de/standard"
TIMEOUT_SECONDS = 15
MAX_NAME_CHARS = 100
LOCAL_TIME = ZoneInfo("Europe/Berlin")
KEEP_CONNECTION_SECONDS = 60
MAX_TRIPS = 3
STOP_CACHE_SECONDS = 86_400  # stops hardly ever move

_stops: dict[str, tuple[float, dict]] = {}


class StopNotFound(ValueError):
    pass


@functools.cache
def _client():
    """One for all threads, which httpx allows. Every answer here takes two or three requests to the same server,
    so keeping the connection saves a TLS handshake each time."""
    import httpx  # on demand, as the server only needs it for trips

    logging.getLogger("httpx").setLevel(logging.WARNING)  # it would log every address, with the stops in it
    return httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=True, limits=httpx.Limits(keepalive_expiry=KEEP_CONNECTION_SECONDS))


def _get(endpoint: str, **params) -> dict:
    from httpx import HTTPError

    try:
        response = _client().get(f"{BASE}/{endpoint}", params={"outputFormat": "rapidJSON", "locationServerActive": 1, **params})
        return response.raise_for_status().json()
    except HTTPError as error:
        raise OSError(f"The timetable service failed: {type(error).__name__}") from error


def find_stop(name: str) -> dict | None:
    """Kept for a day once found, as every departure and trip needs it first."""
    kept, stop = _stops.get(name, (0.0, None))
    if kept <= time.time():
        stop = _look_up_stop(name)
        if stop:
            _stops[name] = time.time() + STOP_CACHE_SECONDS, stop
    return stop


def _look_up_stop(name: str) -> dict | None:
    data = _get("XML_STOPFINDER_REQUEST", name_sf=name[:MAX_NAME_CHARS], type_sf="any", coordOutputFormat="WGS84[DD.DDDDD]")
    stops = [item for item in data.get("locations", []) if item.get("type") == "stop"]
    return next((s for s in stops if s.get("isBest")), stops[0] if stops else None)


def _aware(moment: datetime) -> datetime:
    """A time without an offset means the clock on the wall in Germany, whatever zone this machine is set to."""
    return moment if moment.tzinfo else moment.replace(tzinfo=LOCAL_TIME)


def _local(moment: str | None) -> str | None:
    """The service answers in UTC, which is an hour or two off when read aloud."""
    return moment and datetime.fromisoformat(moment).astimezone(LOCAL_TIME).isoformat()


def _now_params(moment: datetime | None = None) -> dict:
    """The service's own idea of now can lag, so always say which time is meant."""
    local = _aware(moment or datetime.now(timezone.utc)).astimezone(LOCAL_TIME)
    return {"itdDate": local.strftime("%Y%m%d"), "itdTime": local.strftime("%H%M")}


def find_place(name: str) -> dict | None:
    """Any named place the timetable service knows, including shops and addresses."""
    data = _get("XML_STOPFINDER_REQUEST", name_sf=name[:MAX_NAME_CHARS], type_sf="any", coordOutputFormat="WGS84[DD.DDDDD]")
    places = [item for item in data.get("locations", []) if item.get("coord")]
    return next((p for p in places if p.get("isBest")), places[0] if places else None)


def _is_line(wanted: str, number: str) -> bool:
    """Whether "RE1", "RE 1", "Linie 1" or just "RE" means a number like "RE 1 (RRX)". "14" never means "146"."""
    wanted = re.sub(r"^(linie|line|bus|tram|straßenbahn)\b", "", wanted.strip().lower())
    wanted = re.sub(r"^([su])-bahn\s*\1?", r"\1", wanted.strip()).replace(" ", "")  # "S-Bahn 1" and "S-Bahn S1" are "S1"
    parts = number.lower().split()
    return any("".join(parts[i:j]) == wanted for i in range(len(parts)) for j in range(i + 1, len(parts) + 1))


def parse_departures(data: dict, line: str | None = None, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    departures = []
    for event in data.get("stopEvents", []):
        transport = event.get("transportation", {})
        number = transport.get("number") or ""
        if line and not _is_line(line, number):
            continue
        planned = event.get("departureTimePlanned")
        estimated = event.get("departureTimeEstimated")
        delay = None
        if planned and estimated:
            delay = round((datetime.fromisoformat(estimated) - datetime.fromisoformat(planned)).total_seconds() / 60)
        expected = estimated or planned
        if expected and datetime.fromisoformat(expected) < now:
            continue  # already gone
        departures.append({
            "line": number,
            "to": transport.get("destination", {}).get("name"),
            "planned": planned,
            "expected": expected,
            "delay_minutes": delay,
            "platform": event.get("location", {}).get("properties", {}).get("platform"),
            "cancelled": bool(event.get("isCancelled")),
        })
    return departures


def departures(stop_name: str, line: str | None = None, limit: int = 8) -> dict:
    stop = find_stop(stop_name)
    if stop is None:
        return {"error": f"No stop found for {stop_name}."}
    data = _get("XML_DM_REQUEST", name_dm=stop["id"], type_dm="any", mode="direct", useRealtime=1,
                limit=40 if line else limit + 5, **_now_params())
    found = parse_departures(data, line)[:limit]
    answer = {"stop": stop.get("name"), "departures": [
        {**departure, "planned": _local(departure["planned"]), "expected": _local(departure["expected"])} for departure in found
    ]}
    if line and not found and (others := parse_departures(data)):
        # At a big station the next 40 departures can be a quarter of an hour, so this isn't "it doesn't run".
        answer["note"] = f"Line {line} isn't among the departures up to {_local(others[-1]['expected'])}. It may run later."
    return answer


def parse_trips(data: dict, limit: int | None = 3, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    trips = []
    for journey in data.get("journeys", []):
        legs = []
        for leg in journey.get("legs", []):
            origin, destination = leg.get("origin", {}), leg.get("destination", {})
            legs.append({
                "line": leg.get("transportation", {}).get("number") or "on foot",
                "from": origin.get("name"),
                "leaves": origin.get("departureTimeEstimated") or origin.get("departureTimePlanned"),
                "to": destination.get("name"),
                "arrives": destination.get("arrivalTimeEstimated") or destination.get("arrivalTimePlanned"),
            })
        if legs and legs[0]["leaves"] and datetime.fromisoformat(legs[0]["leaves"]) >= now:
            trips.append({"legs": legs})
    return trips[:limit]


def trips(origin: str, destination: str, arrive_by: datetime | None = None) -> dict:
    with ThreadPoolExecutor(2) as pool:
        start, end = pool.map(find_stop, (origin, destination))
    if start is None or end is None:
        return {"error": f"No stop found for {origin if start is None else destination}."}
    params = {
        "name_origin": start["id"], "type_origin": "any",
        "name_destination": end["id"], "type_destination": "any",
        "useRealtime": 1, "calcNumberOfTrips": 6,
    }
    if arrive_by:
        params |= {**_now_params(arrive_by), "itdTripDateTimeDepArr": "arr"}
    else:
        params |= {**_now_params(), "itdTripDateTimeDepArr": "dep"}
    found = parse_trips(_get("XML_TRIP_REQUEST2", **params), limit=None)
    if arrive_by and (in_time := _in_time(found, _aware(arrive_by))):
        found = in_time[-MAX_TRIPS:]  # the last ones, since nobody wants to leave earlier than needed
    found = found[:MAX_TRIPS]
    for trip in found:
        for leg in trip["legs"]:
            leg |= {"leaves": _local(leg["leaves"]), "arrives": _local(leg["arrives"])}
    return {"from": start.get("name"), "to": end.get("name"), "trips": found}


def _in_time(options: list[dict], arrive_by: datetime) -> list[dict]:
    """The connections that arrive in time, the first to leave first. One without an arrival time can't be trusted."""
    return sorted(
        (t for t in options if (arrives := t["legs"][-1]["arrives"]) and datetime.fromisoformat(arrives) <= arrive_by),
        key=lambda t: datetime.fromisoformat(t["legs"][0]["leaves"]),
    )


def best_trip(options: list[dict], arrive_by: datetime) -> dict | None:
    """The latest connection that still arrives in time."""
    return next(reversed(_in_time(options, arrive_by)), None)


def describe_trip(trip: dict) -> str:
    rides = [leg for leg in trip["legs"] if leg["line"] != "on foot" and leg["leaves"]] or trip["legs"]
    first = rides[0]
    leaves = datetime.fromisoformat(first["leaves"]).astimezone(LOCAL_TIME).strftime("%H:%M")
    return f"{first['line']} from {first['from']} at {leaves}"


def leave_plan(origin: str, destination: str, arrive_by: datetime, walk_minutes: int) -> dict | None:
    """When to leave, from live data. Returns None if no connection arrives in time. Raises StopNotFound."""
    found = trips(origin, destination, arrive_by)
    if "error" in found:
        raise StopNotFound(found["error"])
    trip = best_trip(found["trips"], arrive_by)
    if trip is None:
        return None
    leave = datetime.fromisoformat(trip["legs"][0]["leaves"]) - timedelta(minutes=walk_minutes)
    return {"leave": leave, "trip": describe_trip(trip)}
