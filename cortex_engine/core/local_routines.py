"""Routines of Local Cortex: questions that the local model answers by itself at set times, each in a chat of its own.

A routine only reads: with the read-only tools of the connectors that are on, and in the folder of its project if it has one. What would change
something becomes a card and ends the run, always: a routine never has Full Autonomy, commands, GitHub's own tools, a browser or the Mac.

There is one local model, so a routine waits until nobody uses it, and steps aside at once when the user sends a message (ModelGate). It then
starts again later. That is safe, because until then it has only read.
Hosted Cortex never gets here: run_api.py starts the scheduler, and only with LOCAL_ONLY=true.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Generator
from zoneinfo import ZoneInfo

from apscheduler.triggers.cron import CronTrigger

from .attachments import estimate_tokens
from .local_agent import TOOLS, _arguments
from .local_workspace import Workspace, WorkspaceError
from .mcp_client import Connectors, ConnectorTurn, connector_messages, untrusted
from .stop_signal import StopSignal

logger = logging.getLogger("trent_gpt_api")

MIN_MINUTES, MAX_MINUTES = 5, 7 * 24 * 60
MAX_ROUTINES, MAX_RUN_SECONDS = 30, 900.0
QUIET_SECONDS = 15.0  # so long after the user's last use of the model a routine may begin
YIELD_SECONDS = 30.0  # a routine that is told to stop has always stopped by then
POLL_SECONDS = 5.0


class RoutineError(Exception):
    """The message is for the user."""


# -- when ------------------------------------------------------------------------------------------------------------
_DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")


def _weekdays(field: str) -> str:
    """cron counts from Sunday = 0 (or 7), and APScheduler from Monday = 0. Names mean the same in both."""
    if field == "*":
        return field
    found = set()
    for part in field.lower().split(","):
        match = re.fullmatch(r"(\*|[a-z]{3}|[0-7])(?:-([a-z]{3}|[0-7]))?(?:/([1-7]))?", part)
        if not match:
            raise ValueError(part)
        first, last, step = match.groups()

        def number(day: str) -> int:
            return _DAYS.index(day) if day in _DAYS else int(day)

        if first == "*":
            if last:
                raise ValueError(part)
            days = range(0, 7)
        else:
            start = number(first)
            end = number(last) if last else 6 if step else start
            if end < start:
                end += 7  # fri-mon
            days = range(start, end + 1)
        found |= {day % 7 for day in days[:: int(step or 1)]}
    return ",".join(_DAYS[day] for day in sorted(found))


def _cron(expression: str, zone: ZoneInfo) -> CronTrigger:
    try:
        minute, hour, day, month, weekday = expression.split()
        if day != "*" and weekday != "*":  # cron itself means "or" here, which nobody expects
            raise RoutineError("Choose either days of the month or weekdays, not both.")
        return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=_weekdays(weekday), timezone=zone)
    except (ValueError, TypeError, AttributeError):
        raise RoutineError("This is not a schedule. It needs five parts: minute, hour, day of the month, month, weekday. For example 0 8 * * mon-fri.") from None


def zone_of(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:
        raise RoutineError("This time zone is not known.") from None


def next_run(kind: str, expression: str, zone: str, after: datetime) -> datetime:
    """The next time after this one, in UTC."""
    if kind == "interval":
        return after.astimezone(timezone.utc) + timedelta(minutes=int(expression))
    trigger, found = _cron(expression, zone_of(zone)), after.astimezone(timezone.utc)
    while True:
        found = trigger.get_next_fire_time(None, found + timedelta(microseconds=1))
        if not found:
            raise RoutineError("This schedule has no next time.")
        found = found.astimezone(timezone.utc)
        # When summer time ends, an hour comes twice. "Daily at 1:30" means once, and "every 15 minutes" means both.
        if "*" in expression.split()[1] or not found.astimezone(zone_of(zone)).fold:
            return found


def check_schedule(kind: str, expression: str, zone: str, now: datetime) -> str:
    """The schedule as it is saved."""
    zone_of(zone)
    if kind == "interval":
        if not re.fullmatch(r"[0-9]{1,6}", expression.strip()) or not MIN_MINUTES <= int(expression) <= MAX_MINUTES:
            raise RoutineError(f"Choose between {MIN_MINUTES} and {MAX_MINUTES} minutes.")
        return str(int(expression))
    expression = " ".join(expression.split())
    moment = next_run(kind, expression, zone, now)
    for _ in range(100):
        following = next_run(kind, expression, zone, moment)
        if following - moment < timedelta(minutes=MIN_MINUTES):
            raise RoutineError(f"There must be at least {MIN_MINUTES} minutes between two runs.")
        moment = following
    return expression


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- one model for the user and the routines -----------------------------------------------------------------------------
class ModelGate:
    """Every use of the local model by the user goes through user(), and a routine holds the gate for its whole run. The user always comes first."""

    def __init__(self, quiet: float = QUIET_SECONDS):
        self.quiet = quiet
        self._changed = threading.Condition()
        self._users = 0
        self._last = float("-inf")
        self._routine: StopSignal | None = None
        self.stepped_aside: set[StopSignal] = set()

    @contextmanager
    def user(self) -> Generator[None, None, None]:
        with self._changed:
            self._users += 1  # from now on no routine begins
            routine = self._routine
            if routine:
                self.stepped_aside.add(routine)
        try:
            if routine:
                routine.stop()
                with self._changed:
                    if not self._changed.wait_for(lambda: self._routine is not routine, YIELD_SECONDS):
                        logger.warning("routine_did_not_step_aside")
            yield
        finally:
            with self._changed:
                self._users -= 1
                self._last = time.monotonic()

    def begin(self, signal: StopSignal) -> bool:
        with self._changed:
            if self._users or self._routine or time.monotonic() - self._last < self.quiet:
                return False
            self._routine = signal
            return True

    def end(self, signal: StopSignal) -> bool:
        """Whether the user needed the model before it was done."""
        with self._changed:
            aside = signal in self.stepped_aside
            self.stepped_aside.discard(signal)
            if self._routine is signal:
                self._routine = None
            self._changed.notify_all()
            return aside


# -- one run ------------------------------------------------------------------------------------------------------------
_READS = {tool["function"]["name"]: tool for tool in TOOLS if tool["function"]["name"] in ("list_files", "read_file", "search_files")}
_PARAMETERS = {name: tool["function"]["parameters"] for name, tool in _READS.items()}

NOTE = """

This is a routine: the user has set it up to run by itself, and nobody is there now to answer a question. So never ask one. Do what the text says with what you can look up, and write the result as a short report that can be read later.
If there is nothing to report, say so in one sentence."""
FOLDER_NOTE = """
You can also read the files of the user's project, but not change them. Use the connectors first: once you have read a file, they can't look anything up any more in this run, so that nothing from the files gets into a search."""


class RoutineTurn(ConnectorTurn):
    """The connectors, and reading in the folder of the project. There is nothing else, so there is nothing that a routine could do by itself."""

    def __init__(self, connectors: Connectors, folder: Workspace | None, stop: StopSignal):
        super().__init__(connectors, stop)
        self.folder, self.read_files = folder, False

    def open(self) -> None:
        super().open()
        if self.folder:
            self.tool_tokens += sum(estimate_tokens(str(tool)) for tool in _READS.values())

    @property
    def tools(self) -> list[dict]:
        return [*super().tools, *(_READS.values() if self.folder else ())]

    def take(self, name: str, raw: object) -> tuple[str, str]:
        if self.folder and name in _READS:
            arguments = _arguments(name, raw, False, _PARAMETERS)
            self.label = str(arguments.get("path") or arguments.get("query") or "the project")[:200]
            text, summary = getattr(self.folder, name)(**arguments)
            self.read_files = True
            return untrusted(text), summary
        tool = self.by_name.get(name)
        if self.read_files and tool and tool.read_only:
            raise WorkspaceError("Connectors can't look anything up any more in this run, because a file of the project was read. Finish with what you have.")
        return super().take(name, raw)


def routine_messages(routine: dict, now: datetime, steps: int, turn: RoutineTurn, cards: list[dict]) -> list[dict]:
    messages = connector_messages(routine["prompt"], [], now.astimezone(zone_of(routine["timezone"])), steps, turn.problems, cards)
    messages[0]["content"] += NOTE + (FOLDER_NOTE if turn.folder else "")
    return messages


# -- the scheduler --------------------------------------------------------------------------------------------------------
class Scheduler:
    """Runs what is due, one routine at a time."""

    def __init__(self, store: Callable, run: Callable[[dict, StopSignal], dict], gate: ModelGate, busy: Callable[[], bool], now: Callable[[], datetime] = lambda: datetime.now(timezone.utc), lock_file: Path | None = None):
        """run(routine, signal): one run, {status, summary, chat_id}, or {status: "stopped"}. busy: whether the user has a turn going on, also between two uses of the model.
        lock_file: held for as long as it works, so that a second Cortex Engine on this Mac leaves the routines to the first."""
        self.lock_file, self._held = lock_file, None
        self.store, self.run, self.gate, self.busy, self.now = store, run, gate, busy, now
        self._lock = threading.Lock()
        self._current: tuple[int, StopSignal] | None = None
        self._cancelled: set[StopSignal] = set()
        self._awake, self._over = threading.Event(), False
        self._thread: threading.Thread | None = None

    def _is_first(self) -> bool:
        if self._held or not self.lock_file:
            return True
        try:
            import fcntl
        except ImportError:  # Windows
            return True
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        held = open(self.lock_file, "a")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            held.close()
            return False
        self._held = held
        return True

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="routines")
        self._thread.start()

    def shutdown(self) -> None:
        self._over = True
        self.wake()
        self.cancel()
        if self._thread:
            self._thread.join(10)
        if self._held:
            self._held.close()
            self._held = None

    def wake(self) -> None:
        self._awake.set()

    @property
    def running(self) -> int | None:
        current = self._current
        return current[0] if current else None

    def cancel(self, number: int | None = None) -> None:
        """Ends the run of this routine, or whichever there is."""
        with self._lock:
            if not self._current or number not in (None, self._current[0]):
                return
            signal = self._current[1]
            self._cancelled.add(signal)
        signal.stop()

    def _loop(self) -> None:
        ready = False
        while not self._over:
            try:
                if not ready and self._is_first():
                    self.store().end_interrupted_runs(stamp(self.now()))
                    ready = True
                again = ready and self.tick()
            except Exception as exc:
                logger.error("routine_scheduler_failure type=%s", type(exc).__name__)
                again = False
            if not again:
                self._awake.wait(POLL_SECONDS)
                self._awake.clear()

    def tick(self) -> bool:
        """Runs at most one routine that is due. Whether it did."""
        store, now = self.store(), self.now()
        routine = store.due_routine(stamp(now))
        if not routine or self.busy():
            return False
        signal = StopSignal()
        if not self.gate.begin(signal):
            return False
        timer = threading.Timer(MAX_RUN_SECONDS, signal.stop)
        timer.daemon = True
        aside = False
        try:
            with self._lock:
                if self._over:
                    return False
                self._current = (routine["id"], signal)
            due = routine["enabled"] and routine["next_run_at"] <= stamp(now)
            # However many times were missed while the Mac slept, it runs once.
            following = stamp(next_run(routine["schedule_type"], routine["schedule_expr"], routine["timezone"], now)) if due else routine["next_run_at"]
            run_id = store.begin_routine_run(routine, following, stamp(now))
            if run_id is None:  # paused, deleted, or taken by another process meanwhile
                return True
            timer.start()
            try:
                result = self.run(routine, signal)
            except Exception as exc:
                logger.error("routine_failure type=%s", type(exc).__name__)
                result = {"status": "failed", "summary": "Something went wrong. Please try again."}
        finally:
            timer.cancel()
            with self._lock:
                self._current = None
                cancelled = signal in self._cancelled
                self._cancelled.discard(signal)
            aside = self.gate.end(signal)
        if result["status"] == "stopped" and (self._over or (aside and not cancelled)):  # so far it has only read, so it can simply start again, also after the app was closed
            store.postpone_routine_run(routine, run_id)
            return False
        if result["status"] == "stopped":
            result = {**result, "summary": "Stopped." if cancelled else f"Stopped, because it took longer than {MAX_RUN_SECONDS / 60:.0f} minutes.", "status": "stopped" if cancelled else "failed"}
        store.finish_routine_run(routine["id"], run_id, result["status"], result["summary"][:300], result.get("chat_id"), stamp(self.now()))
        logger.info("routine_finished status=%s", result["status"])
        return True
