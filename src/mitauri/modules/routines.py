from .. import toolbox
from ..config import data_dir
from ..routines import Routines, parse_days, parse_time

MAX_TASK_CHARS = 500
MAX_ROUTINES = 20  # each run costs usage, so keep the total bounded

tool = toolbox.tool_for("routines")


def _routines() -> Routines:
    return Routines(data_dir() / "routines.db")


@tool
def add_routine(task: str, at: str, days: str = "") -> str:
    """Set up a recurring task you carry out yourself, and the result goes to the user's phone.

    task is the request to yourself, like "Check my calendar for tomorrow and tell me what to prepare". at is the local
    time as HH:MM. days is a comma list like "mon,wed,fri", with no ranges, or empty for every day.
    """
    if len(task) > MAX_TASK_CHARS:
        return "Not set: that's too long. Shorten it."
    try:
        at, days = parse_time(at), parse_days(days)
    except ValueError as error:
        return f"Not set: {error}."
    routines = _routines()
    if len(routines.all()) >= MAX_ROUTINES:
        return "Not set: too many routines already. Ask the user which to delete."
    return f"Routine [{routines.add(task, at, days)}] set."


@tool
def list_routines() -> list[dict]:
    """List the recurring tasks, with their id, local time, days (empty means every day) and last run date."""
    return _routines().all()


@tool
def edit_routine(routine_id: int, task: str | None = None, at: str | None = None, days: str | None = None) -> str:
    """Change a recurring task by its id. Only the fields given change; formats as in add_routine."""
    if task is not None and len(task) > MAX_TASK_CHARS:
        return "Not changed: that's too long. Shorten it."
    try:
        at = parse_time(at) if at is not None else None
        days = parse_days(days) if days is not None else None
    except ValueError as error:
        return f"Not changed: {error}."
    return "Changed." if _routines().update(routine_id, task=task, at=at, days=days) else "No routine has that id."


@tool
def delete_routine(routine_id: int) -> str:
    """Delete a recurring task by its id."""
    return "Deleted." if _routines().remove(routine_id) else "No routine has that id."
