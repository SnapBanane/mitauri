"""Forecasts from Open-Meteo, which needs no account. It only ever gets a rough position."""

import json
import time
from urllib.parse import urlencode
from urllib.request import urlopen

URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_SECONDS = 15
HOURS = 12
RAIN_LIKELY_PERCENT = 50
CACHE_SECONDS = 600
CODES = {
    0: "klar", 1: "meist klar", 2: "teils bewölkt", 3: "bewölkt", 45: "Nebel", 48: "Nebel",
    51: "leichter Niesel", 53: "Niesel", 55: "starker Niesel", 56: "gefrierender Niesel", 57: "gefrierender Niesel",
    61: "leichter Regen", 63: "Regen", 65: "starker Regen", 66: "gefrierender Regen", 67: "gefrierender Regen",
    71: "leichter Schnee", 73: "Schnee", 75: "starker Schnee", 77: "Schneegriesel",
    80: "leichte Schauer", 81: "Schauer", 82: "starke Schauer", 85: "Schneeschauer", 86: "Schneeschauer",
    95: "Gewitter", 96: "Gewitter mit Hagel", 99: "Gewitter mit Hagel",
}

_cache: dict[tuple[float, float], tuple[float, dict]] = {}


def rough(value: float) -> float:
    """About a kilometre, which is plenty for weather and doesn't say which house you're in."""
    return round(value, 2)


def parse_forecast(data: dict, now_hour: str | None = None) -> list[dict]:
    hourly = data.get("hourly", {})
    times = hourly.get("time", [])
    start = next((i for i, t in enumerate(times) if now_hour and t >= now_hour), 0)
    return [
        {
            "time": times[i],
            "temperature_c": hourly["temperature_2m"][i],
            "rain_chance_percent": hourly["precipitation_probability"][i],
            "weather": CODES.get(hourly["weather_code"][i], "unbekannt"),
        }
        for i in range(start, min(start + HOURS, len(times)))
    ]


def forecast(latitude: float, longitude: float, now_hour: str | None = None) -> list[dict]:
    place = rough(latitude), rough(longitude)
    kept, data = _cache.get(place, (0.0, {}))
    if kept <= time.time():
        data = _fetch(place)
        if data.get("hourly"):
            _cache[place] = time.time() + CACHE_SECONDS, data
    return parse_forecast(data, now_hour)


def _fetch(place: tuple[float, float]) -> dict:
    query = urlencode({
        "latitude": place[0], "longitude": place[1],
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "forecast_days": 2, "timezone": "Europe/Berlin",
    })
    with urlopen(f"{URL}?{query}", timeout=TIMEOUT_SECONDS) as response:
        return json.load(response)


def rain_tip(hours: list[dict]) -> str | None:
    """Worth a mention only if rain is likely soon, in the next two hours."""
    if any(hour["rain_chance_percent"] is not None and hour["rain_chance_percent"] >= RAIN_LIKELY_PERCENT for hour in hours[:2]):
        return "Nimm einen Schirm mit."
    return None
