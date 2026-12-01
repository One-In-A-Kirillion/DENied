"""Weekly arming schedule.

    clock = Clock(on_start=..., on_end=...)
    clock.get_schedule()         # [{"days": [0, 1], "start": "22:00", "end": "06:00"}, ...]
    clock.set_schedule(windows)  # validates, saves to schedule.json, takes effect at once

Days are 0=Monday ... 6=Sunday. If end is earlier than start, the window runs
overnight into the next morning. on_start() fires when the schedule becomes
active and on_end() when it stops being active. If the program starts inside a
window, on_start() fires right away, so a reboot at night does not leave the
alarm disarmed.

No polling: the thread sleeps until the next window start/end. set_schedule()
wakes it to recompute. It also wakes every MAX_SLEEP s as a safety net (a Pi has
no battery clock, so time can jump after boot).
"""
from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypedDict

SCHEDULE_FILE = Path(__file__).resolve().parent / "schedule.json"
MAX_SLEEP = 300  # seconds; longest sleep, in case the clock jumps


class Window(TypedDict):
    days: list[int]
    start: str # "HH:MM"
    end: str


def _clean(windows: Any) -> list[Window]:
    """Validate a list of windows and return them in a standard form."""
    if not isinstance(windows, list):
        raise ValueError("schedule must be a list")
    raw: list[Any] = windows # type: ignore[reportUnknownVariableType]
    clean: list[Window] = []
    for w in raw:
        try:
            days = sorted({int(d) for d in w["days"]})
            start = datetime.strptime(w["start"], "%H:%M").strftime("%H:%M")
            end = datetime.strptime(w["end"], "%H:%M").strftime("%H:%M")
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ValueError("each window needs days, a start time and an end time")
        if not days or days[0] < 0 or days[-1] > 6:
            raise ValueError("each window needs at least one day")
        if start == end:
            raise ValueError("start and end times must differ")
        clean.append({"days": days, "start": start, "end": end})
    return clean


class Clock:
    def __init__(self, on_start: Callable[[], None], on_end: Callable[[], None], path: Path | str = SCHEDULE_FILE) -> None:
        self.on_start = on_start
        self.on_end = on_end
        self._path = Path(path)
        self._lock = threading.Lock()
        self._wake = threading.Event() # wakes the thread early
        self._schedule: list[Window] = self._load()
        threading.Thread(target=self._run, name="clock", daemon=True).start()

    def get_schedule(self) -> list[Window]:
        with self._lock:
            return copy.deepcopy(self._schedule)

    def set_schedule(self, windows: Any) -> None:
        clean = _clean(windows)  # raises ValueError if invalid
        with self._lock:
            # file first (OSError if it can't be saved), so we never run an unsaved schedule.
            # temp file + swap, so a crash can't leave half a file
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(clean, indent=2))
            tmp.replace(self._path)
            self._schedule = clean
        self._wake.set() # next change time may have moved

    def _load(self) -> list[Window]:
        try:
            return _clean(json.loads(self._path.read_text()))
        except (OSError, ValueError):
            return []

    def _is_active(self, now: datetime) -> bool:
        t = now.strftime("%H:%M")
        today = now.weekday()
        yesterday = (today - 1) % 7
        with self._lock:
            for w in self._schedule:
                overnight = w["end"] < w["start"]
                if today in w["days"]:
                    if (overnight and t >= w["start"]) or (not overnight and w["start"] <= t < w["end"]):
                        return True
                if overnight and yesterday in w["days"] and t < w["end"]:
                    return True
        return False

    # next window start/end after `now`, or None. not every boundary changes
    # anything (windows can overlap), so _run re-checks _is_active() there
    def _next_boundary(self, now: datetime) -> datetime | None:
        best: datetime | None = None
        with self._lock:
            for w in self._schedule:
                start_time = datetime.strptime(w["start"], "%H:%M").time()
                end_time = datetime.strptime(w["end"], "%H:%M").time()
                overnight = w["end"] < w["start"]
                # from yesterday, so a running overnight window counts its end
                for offset in range(-1, 8):
                    day = now.date() + timedelta(days=offset)
                    if day.weekday() not in w["days"]:
                        continue
                    start = datetime.combine(day, start_time)
                    end = datetime.combine(day + timedelta(days=1 if overnight else 0), end_time)
                    for moment in (start, end):
                        if moment > now and (best is None or moment < best):
                            best = moment
        return best

    # seconds to sleep (None = until woken)
    def _sleep_time(self, now: datetime) -> float | None:
        boundary = self._next_boundary(now)
        if boundary is None:
            return None
        return min((boundary - now).total_seconds(), MAX_SLEEP)

    def _run(self) -> None:
        was_active = None
        while True:
            try:
                # clear before reading the schedule: a set_schedule() after this
                # leaves the flag set, so the wait below returns immediately
                self._wake.clear()
                now = datetime.now()
                active = self._is_active(now)
                changed = active != was_active
                # No on_end() at startup: the alarm already starts disarmed.
                fire = changed and (active or was_active is not None)
                was_active = active # first, so a failing callback can't refire forever
                if fire:
                    (self.on_start if active else self.on_end)()
                delay = self._sleep_time(now)
            except Exception as err:
                print(f"Clock: error ({err}), retrying in 1 s")
                delay = 1.0
            self._wake.wait(delay)
