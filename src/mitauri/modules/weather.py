import time
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import geo, toolbox, weather

tool = toolbox.tool_for("weather")

POSITION_SECONDS = 300  # weather hardly changes over the distance travelled in that time, and a new fix takes seconds
_position: dict[str, tuple[float, dict]] = {}


def _phone_area() -> dict:
    """Roughly where the phone is, or an error. Only kept in memory, and only to about a kilometre."""
    kept, area = _position.get("phone", (0.0, {}))
    if kept > time.time():
        return area
    position = toolbox.ask_server("/location")
    if "latitude" not in position:
        return position
    area = {"latitude": weather.rough(position["latitude"]), "longitude": weather.rough(position["longitude"])}
    _position["phone"] = time.time() + POSITION_SECONDS, area
    return area


@tool
def get_weather(place: str | None = None) -> dict:
    """Hourly forecast for the next 12 hours, for a place, or else for where the phone is.

    Check that the place in the answer is the one the user meant. If not, add its region or a bigger town nearby.
    """
    try:
        if place:
            # Not near the phone first, as for shops: "Köln" would then be a café of that name around the corner,
            # and it takes a position and up to four searches a second apart.
            found = geo.search(place, limit=1)
            if not found:
                return {"error": f"I couldn't find {place}."}
            area, name = found[0], {"place": found[0]["name"]}
        else:
            area, name = _phone_area(), {}
            if "latitude" not in area:
                return area
        now_hour = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%dT%H:00")
        return {**name, "hours": weather.forecast(area["latitude"], area["longitude"], now_hour)}
    except (OSError, ValueError):
        return {"error": "The weather service couldn't be reached."}
