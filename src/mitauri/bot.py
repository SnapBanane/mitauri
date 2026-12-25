import asyncio
import functools
import json
import logging
import time as time_module
from collections import deque
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import discord

from . import modules, proposals, reflection, research, trace, transit, untis, wake, wake_planner, weather
from .audit import record
from .brain import Brain, BrainError
from .config import Config
from .reminders import CALL, TRIP, Reminders
from .routines import Routines
from .voices import typed_reply

MAX_MESSAGE_LENGTH = 2000
CHECK_INTERVAL_SECONDS = 5
MAX_CALL_LATENESS_SECONDS = 900
TIMETABLE_CHECK_SECONDS = 1800
PHONE_BACKUP_DELAY_SECONDS = 180
PLAN_DAYS_AHEAD = 2
DISCORD_WAIT_SECONDS = 30
DISCORD_RETRY_SECONDS = 60
MAX_HELD_NOTICES = 20
BRIEFING_WINDOW = timedelta(hours=3)  # a much later briefing is no use, so skip that day
ROUTINE_PROMPT = (
    "This is one of the recurring tasks I set up earlier, running on its own now: {task}\n"
    "Do it, then answer with a short result; it's sent to my phone."
)
BRIEFING_PROMPT = (
    "Give me my morning briefing: today's calendar events and my open tasks, especially any due "
    "today or overdue. Keep it short. If there is nothing, say so in one line."
)

log = logging.getLogger(__name__)


def split_message(text: str) -> list[str]:
    return [text[i:i + MAX_MESSAGE_LENGTH] for i in range(0, len(text), MAX_MESSAGE_LENGTH)] or ["(empty reply)"]


def is_from_owner(message: discord.Message, owner_id: int) -> bool:
    """Mitauri only answers direct messages from its owner, never server channels."""
    return message.author.id == owner_id and message.guild is None


def briefing_due(now: datetime, at: time, last_date: str | None) -> bool:
    scheduled = datetime.combine(now.date(), at, now.tzinfo)
    return last_date != now.date().isoformat() and scheduled <= now < scheduled + BRIEFING_WINDOW


class MitauriBot(discord.Client):
    def __init__(self, owner_id: int, brain: Brain, reminders: Reminders, config: Config, phone=None, briefing_brain=None, speech=None, facts=None):
        # Direct messages to a bot include their text without any privileged intent.
        intents = discord.Intents.none()
        intents.dm_messages = True
        super().__init__(intents=intents)
        self._owner_id = owner_id
        self._brain = brain
        self._reminders = reminders
        self._phone = phone
        self._speech = speech
        self._facts = facts
        self._first_lessons = {}
        self._next_timetable_check = 0.0
        self._warned_timetable = False
        self._timetable_task = None
        self._wake_task = None
        self.presence = None
        self.watched_labels: dict[str, str] = {}
        self._briefing_brain = briefing_brain or brain
        self._tell_again: dict[int, float] = {}  # when Discord may next hear that a reminder is waiting
        self._held: deque[str] = deque(maxlen=MAX_HELD_NOTICES)  # notices the phone hasn't taken yet; memory only
        self._running: dict[str, asyncio.Task] = {}  # the steps of a check that are still busy, by name
        self._background: set[asyncio.Task] = set()
        self._data_dir = config.data_dir
        self._timezone = ZoneInfo(config.timezone)
        self._briefing_time = time.fromisoformat(config.briefing_time) if config.briefing_time else None
        self._briefing_file = config.data_dir / "last_briefing.txt"
        self._scheduler = None
        self._reflect_time = config.reflect_time
        self._reflecting = False
        self._routines = Routines(config.data_dir / "routines.db")
        self._routine_task = None

    def start_schedule(self) -> None:
        """Doesn't need Discord, which may be down when the server starts."""
        self._scheduler = asyncio.create_task(self._run_schedule(DISCORD_WAIT_SECONDS))

    async def on_ready(self) -> None:
        log.info("Connected to Discord as %s", self.user)

    async def on_message(self, message: discord.Message) -> None:
        if not is_from_owner(message, self._owner_id) or not message.content:
            return
        if message.content.strip() == "/new":
            self._brain.reset()
            await message.channel.send("Starting a fresh conversation. I still remember your saved facts.")
            return
        if how := typed_reply(message.content):  # voices are only learned and deleted in voice mode
            await message.channel.send(how)
            return
        with trace.request("discord"):
            trace.emit("message", chars=len(message.content), live={"text": message.content})
            async with message.channel.typing():
                reply = await self._ask(message.content)
            with trace.stage("delivery", live={"text": reply}):
                for part in split_message(reply):
                    await message.channel.send(part)

    async def _ask_for_briefing(self) -> str:
        try:
            return await self._briefing_brain.ask(BRIEFING_PROMPT)
        except BrainError as error:
            return f"Something went wrong: {error}"

    async def _ask(self, text: str) -> str:
        try:
            return await self._brain.ask(text)
        except BrainError as error:
            log.warning("Brain error: %s", error)
            return f"Something went wrong: {error}"

    async def _run_schedule(self, discord_wait: float) -> None:
        if discord_wait:  # at a normal start it's ready within seconds, and can then say that something is waiting
            try:
                await asyncio.wait_for(self.wait_until_ready(), discord_wait)
            except TimeoutError:
                log.warning("Discord isn't ready, so reminders and alarms start without it")
        while not self.is_closed():
            started = time_module.monotonic()
            pause = CHECK_INTERVAL_SECONDS
            try:
                await self._tick()
                pause = self._seconds_to_next_check()
            except Exception:  # a Discord hiccup must not stop reminders for good
                log.exception("Scheduled check failed")
            if self._running:  # the check already waited for its slow steps
                pause -= time_module.monotonic() - started
            await asyncio.sleep(max(0, pause))

    def _seconds_to_next_check(self) -> float:
        """Until the next reminder if that's sooner, so a short timer doesn't end seconds late."""
        now = time_module.time()
        soonest = min((due - now for _, _, due, _ in self._reminders.pending() if due > now), default=CHECK_INTERVAL_SECONDS)
        return min(CHECK_INTERVAL_SECONDS, soonest)

    async def _tick(self) -> None:
        now = datetime.now(self._timezone)
        # The alarm goes first, and each step on its own: one that breaks or takes long, as Claude, the timetable or
        # Discord can, must not hold up the rest. One still busy from an earlier check isn't started again.
        steps = {
            "check_school_wake": lambda: self._check_school_wake(now), "deliver_reminders": lambda: self._deliver_reminders(now),
            "send_held": self._send_held, "report_proposals": self._report_proposals,
            "check_left_behind": self._check_left_behind, "report_research": self._report_research,
            "send_briefing": lambda: self._send_briefing(now), "run_routines": lambda: self._run_routines(now),
            "reflect": lambda: self._reflect(now),
        }
        for name, step in steps.items():
            self._start(name, step)
        deadline = time_module.monotonic() + self._seconds_to_next_check()
        while self._running and (left := deadline - time_module.monotonic()) > 0:  # a step can start more, one per reminder
            await asyncio.wait(self._running.values(), timeout=left)

    def _start(self, name: str, step) -> None:
        if name not in self._running:
            self._running[name] = self._in_background(name.split()[0], step())  # a reminder's id stays out of the trace
            self._running[name].add_done_callback(lambda _: self._running.pop(name))

    def _in_background(self, job: str, work) -> asyncio.Task:
        """Keeps a reference, as asyncio can drop a task nobody holds. It gets its own trace, as whatever starts it may
        end first, and a quiet one, so the checks that find nothing to do every few seconds don't show up."""
        async def run() -> None:
            try:
                with trace.request("proactive", quiet=True, job=job):
                    await work
            except Exception:
                log.exception("A scheduled step failed")

        task = asyncio.create_task(run())
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def _notify(self, text: str) -> None:
        """For what must not go to Discord. If the phone can't take it now, it waits here until it can."""
        if self._phone and not await self._phone.deliver("notify", text):
            self._held.append(text)

    async def _send_held(self) -> None:
        while self._held and self._phone and await self._phone.deliver("notify", self._held[0]):
            self._held.popleft()

    async def _deliver_reminders(self, now: datetime) -> None:
        due = self._reminders.due(now)
        ids = {reminder_id for reminder_id, *_ in due}
        # Ids get reused, so one that was cancelled while waiting must not silence the next.
        self._tell_again = {reminder_id: when for reminder_id, when in self._tell_again.items() if reminder_id in ids}
        for reminder_id, text, kind, when in due:
            # Side by side, as looking up a connection can take a minute and a call must not wait for that.
            self._start(f"reminder {reminder_id}", functools.partial(self._deliver_reminder, reminder_id, text, kind, now.timestamp() - when))

    async def _deliver_reminder(self, reminder_id: int, text: str, kind: str, late_seconds: float) -> None:
        # Stays waiting until the phone confirms it, so nothing is lost while it's offline.
        if await self._deliver(text, kind, late_seconds):
            self._reminders.remove_matching(reminder_id, text)  # the id may already belong to a new one
        elif time_module.monotonic() >= self._tell_again.get(reminder_id, 0):
            # Said once, but tried again if Discord is down too.
            self._tell_again[reminder_id] = time_module.monotonic() + DISCORD_RETRY_SECONDS
            # Discord isn't private, so this says that something is waiting, not what.
            await self._send_to_owner("⏰ Ich habe etwas für dich, aber dein Handy ist nicht erreichbar. Öffne die Mitauri-App.")
            self._tell_again[reminder_id] = float("inf")
            record(self._data_dir, "delivery_waiting", kind=kind)

    async def _send_briefing(self, now: datetime) -> None:
        if self._briefing_time and briefing_due(now, self._briefing_time, self._last_briefing()):
            # Recorded first, so a failure can't retry and drain the usage limit all morning.
            self._briefing_file.write_text(now.date().isoformat())
            # Your calendar doesn't belong on Discord, so the briefing only goes to the phone.
            if self._phone:
                await self._notify(await self._ask_for_briefing())

    async def _run_routines(self, now: datetime) -> None:
        if not modules.is_enabled(self._data_dir, "routines"):
            return
        due = self._routines.take_due(now)
        if due:
            # In the background: the brain may take a while, and reminders and alarms must not wait for it.
            self._routine_task = self._in_background("routines", self._carry_out(due))

    async def _carry_out(self, due: list[dict]) -> None:
        for routine in due:
            try:
                answer = await self._briefing_brain.ask(ROUTINE_PROMPT.format(task=routine["task"]))
            except BrainError as error:
                answer = f"Routine fehlgeschlagen: {error}"
            except Exception:  # the routines after it still have to run
                log.exception("A routine failed")
                answer = "Routine fehlgeschlagen."
            record(self._data_dir, "routine", id=routine["id"])
            # Like the briefing, it may hold personal data, so it only goes to the phone.
            await self._notify(answer)

    async def _reflect(self, now: datetime) -> None:
        """The nightly review. It runs at most once a day, and only when there were chats to learn from."""
        if not self._reflect_time or self._reflecting or not modules.is_enabled(self._data_dir, "skills"):
            return
        last = self._data_dir / reflection.LAST_DATE_FILE
        if not reflection.is_due(now, self._reflect_time, last.read_text() if last.exists() else None):
            return
        # Recorded first, so a failure can't retry all night and drain the usage limit.
        last.write_text(now.date().isoformat())
        self._reflecting = True
        # In the background: it can take minutes, and reminders and alarms must not wait for it.
        self._reflection_task = self._in_background("reflection", self._run_reflection())

    async def _run_reflection(self) -> None:
        try:
            report = await asyncio.to_thread(reflection.reflect, self._data_dir, self._timezone)
            text = reflection.summary(report) if report else None
            # What it learned comes from your chats, so like the briefing it only goes to the phone.
            if text:
                await self._notify(text)
        except Exception:
            log.exception("The nightly review failed")
        finally:
            self._reflecting = False

    async def _check_school_wake(self, now: datetime) -> None:
        settings = wake.load_settings(self._data_dir)
        if not settings["enabled"] or not modules.is_enabled(self._data_dir, "school"):
            return
        if self._timetable_task is None and time_module.monotonic() >= self._next_timetable_check:
            self._next_timetable_check = time_module.monotonic() + TIMETABLE_CHECK_SECONDS
            self._timetable_task = self._in_background("timetable", self._update_timetable(now, settings))
        if self._timetable_task:
            # Normally done at once. WebUntis and Claude can also take minutes, and the alarm must not wait that long.
            done, _ = await asyncio.wait({self._timetable_task}, timeout=CHECK_INTERVAL_SECONDS)
            if done:
                self._timetable_task = None
        fired = now.date() if wake.already_fired(self._data_dir, now.date()) else None
        chosen = wake_planner.load_plans(self._data_dir)
        plan = wake.next_wake(self._first_lessons, now, settings["minutes_before"], fired, chosen)
        if plan and plan["day"] == now.date() and plan["wake"] <= now:
            wake.mark_fired(self._data_dir, now.date())
            record(self._data_dir, "school_wake")
            self._wake_task = self._in_background("school_wake", self._sound_school_wake(plan, settings))

    async def _update_timetable(self, now: datetime, settings: dict) -> None:
        try:
            lessons = await asyncio.to_thread(untis.upcoming, self._data_dir, now.date())
            self._first_lessons = untis.first_lessons(lessons)
            await self._plan_next_wake(lessons, now, settings)
        except Exception as error:
            # An older timetable is still better than no alarm, and failing silently isn't an option.
            log.warning("Couldn't update the timetable: %s", error)
            if not self._warned_timetable and self._phone:
                self._warned_timetable = await self._phone.deliver("notify", "Stundenplan konnte nicht geladen werden. Stell dir sicherheitshalber einen Wecker.")
        else:
            self._warned_timetable = False

    async def _plan_next_wake(self, lessons: list[dict], now: datetime, settings: dict) -> None:
        """Asks only when something that matters changed, so it costs about one small request a day."""
        day = wake_planner.day_to_plan(self._first_lessons, now)
        if day is None or (day - now.date()).days > PLAN_DAYS_AHEAD or self._facts is None:
            return
        first = self._first_lessons[day]
        facts = [text for _, text in self._facts.all()]
        plan, changed = await asyncio.to_thread(
            wake_planner.ensure_plan, self._data_dir, lessons, day, first, facts, settings["minutes_before"],
        )
        if plan is None:  # keeps the plain setting, and tries again at the next check
            log.warning("Couldn't work out a wake-up time from the rules")
        elif changed:
            await self._notify(f"Wecker am {day.strftime('%d.%m.')}: {plan['wake']} Uhr. {plan['why']}")

    async def _sound_school_wake(self, plan: dict, settings: dict) -> None:
        text = wake.alarm_text(plan["lesson"])
        wake.clear_stop(self._data_dir)
        if self._phone:
            await self._phone.deliver("alarm", text)
        sound = asyncio.create_task(self._play_alarm(text, settings))
        try:
            await asyncio.wait_for(asyncio.shield(sound), PHONE_BACKUP_DELAY_SECONDS if settings["phone_backup"] else None)
        except TimeoutError:
            # Still ringing after a few minutes, so the phone joins in. Answering or declining stops both.
            if self._phone:
                await self._phone.deliver("ring", text)
        stopped = await sound
        if stopped is None and self._phone:  # the speaker failed, so the phone has to do it alone
            await self._phone.deliver("ring", text)
        if self._phone:
            await self._phone.deliver("alarm_over", "")

    async def _play_alarm(self, text: str, settings: dict) -> bool | None:
        try:
            audio = wake.with_tone(await asyncio.to_thread(self._speech.synthesize, text, "de"))
            return await asyncio.to_thread(
                wake.play, settings["device"], audio, wake.wav_seconds(audio), settings["volume"], self._data_dir,
            )
        except Exception:  # whatever went wrong with the speaker, the phone still has to ring
            log.exception("The speaker alarm failed")
            return None

    async def _check_left_behind(self) -> None:
        if self.presence is None or not modules.is_enabled(self._data_dir, "presence"):
            return
        for name in self.presence.newly_left_behind():
            label = self.watched_labels.get(name, name)
            text = (f"{label} zurückgelassen? Seit 3 Minuten nicht mehr in Reichweite vom Handy. "
                    "Oder sie hat keinen Strom mehr.")
            record(self._data_dir, "left_behind_alert")  # no name or place, as nothing about location is kept
            if not (self._phone and await self._phone.deliver("notify", text)):
                try:
                    await self._send_to_owner(text)
                except Exception:  # it's only ever reported once, so it has to wait for one of them
                    self._held.append(text)
                    raise

    async def _report_research(self) -> None:
        for job in research.unreported(self._data_dir):
            text = (f"Deine Recherche ist fertig: {job['question'][:80]}. Frag mich danach."
                    if job["status"] == "ready" else f"Die Recherche hat nicht geklappt: {job['question'][:80]}")
            if self._phone and await self._phone.deliver("notify", text):
                research.mark_told(job["id"], self._data_dir)

    async def _report_proposals(self) -> None:
        for proposal in proposals.unreported(self._data_dir):
            text = (f"Vorschlag {proposal['id']} ist fertig. Prüfe ihn am Computer: mitauri proposal show {proposal['id']}"
                    if proposal["status"] == "ready" else f"Vorschlag {proposal['id']} hat nicht geklappt.")
            if self._phone and await self._phone.deliver("notify", text):
                proposals.mark_told(proposal["id"], self._data_dir)

    def _rain_tip(self, stop_name: str) -> str | None:
        """A bonus only, so any failure just leaves it out."""
        try:
            stop = transit.find_stop(stop_name)
            now_hour = datetime.now(self._timezone).strftime("%Y-%m-%dT%H:00")
            return weather.rain_tip(weather.forecast(*stop["coord"], now_hour))
        except (OSError, ValueError, TypeError, KeyError):
            return None

    async def _check_trip(self, text: str) -> bool:
        """Looks up live data shortly before leaving, then schedules the alert for the real time."""
        alert = json.loads(text)
        try:
            plan = await asyncio.to_thread(
                transit.leave_plan, alert["origin"], alert["destination"],
                datetime.fromisoformat(alert["arrive_by"]), alert["walk"],
            )
        except Exception as error:  # whatever the timetable service did, the user still has to leave
            log.warning("Couldn't check a connection again: %s", type(error).__name__)
            plan = None
        leave = plan["leave"] if plan else datetime.fromisoformat(alert["leave"])
        trip = plan["trip"] if plan else f"{alert['trip']} (Fahrplan nicht geprüft)"
        tip = await asyncio.to_thread(self._rain_tip, alert["origin"])
        message = f"Zeit loszugehen: {trip}" + (f" {tip}" if tip else "")
        if leave <= datetime.now(timezone.utc):
            if not (self._phone and await self._phone.deliver("notify", message)):
                self._reminders.add(message, leave)  # waits as a plain one, so the timetable isn't asked every few seconds
            return True
        self._reminders.add(message, leave)
        if self._phone and modules.is_enabled(self._data_dir, "island"):
            await self._phone.show_live("Losgehen", leave.timestamp(), trip)
        record(self._data_dir, "trip_rechecked", changed=bool(plan) and trip != alert["trip"])
        return True

    async def _deliver(self, text: str, kind: str, late_seconds: float) -> bool:
        if kind == TRIP:
            return await self._check_trip(text)
        # A call that's long overdue, say after the server was off, shouldn't wake anyone.
        ring = kind == CALL and late_seconds < MAX_CALL_LATENESS_SECONDS
        delivered = bool(self._phone) and await self._phone.deliver(
            "ring" if ring else "notify", text, snooze=not ring)  # only real reminders can be put off, not a briefing
        if delivered:
            record(self._data_dir, "delivered", kind="call" if ring else "reminder")
        return delivered

    def _last_briefing(self) -> str | None:
        return self._briefing_file.read_text() if self._briefing_file.exists() else None

    async def _send_to_owner(self, text: str) -> None:
        owner = await self.fetch_user(self._owner_id)
        for part in split_message(text):
            await owner.send(part)
