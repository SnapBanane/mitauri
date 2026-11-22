"""Who may do what, in one place. Every tool and every action that skips Claude asks here.

A voice that isn't recognised is a guest. Family and friends are greeted by name but have a guest's rights: the owner
decided that nobody else gets their data. So everything not listed for guests is the owner's alone, including every
tool added later, anything that spends money or changes the system, and network blocks.
"""

OWNER = "owner"
ROLES = ("owner", "family", "friend")  # what a stored voice can be; everyone else is a guest

# Harmless for anyone near the phone: no personal data, nothing that acts for the owner.
GUEST_TOOLS = frozenset({"get_weather", "next_departures", "plan_trip", "stock_quotes", "start_countdown", "clear_countdown"})
# Actions that don't go through Claude.
GUEST_ACTIONS = frozenset({"time", "date", "thanks", "timer", "timer_off", "alarm_stop"})


def allows(role: str, action: str) -> bool:
    """action is a tool's name or one of the direct actions: door, reminder, time, timer, alarm_stop and so on."""
    return role == OWNER or action in GUEST_TOOLS or action in GUEST_ACTIONS
