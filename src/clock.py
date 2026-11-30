"""Weekly arming schedule.

    clock = Clock(on_start=..., on_end=...)
    clock.get_schedule()         # [{"days": [0, 1], "start": "22:00", "end": "06:00"}, ...]
    clock.set_schedule(windows)  # validates, saves to schedule.json, takes effect at once

Days are 0=Monday ... 6=Sunday. If end is earlier than start, the window runs
overnight into the next morning. on_start() fires when the schedule becomes
active and on_end() when it stops being active. If the program starts inside a
window, on_start() fires right away, so a reboot at night does not leave the
alarm disarmed.
"""

import copy
import json
import threading
import time
from datetime import datetime
from pathlib import Path

SCHEDULE_FILE = Path(__file__).resolve().parent / "schedule.json"
CHECK_INTERVAL = 1  # seconds


def _clean(windows):
    """Validate a list of windows and return them in a standard form."""
    if not isinstance(windows, list):
        raise ValueError("schedule must be a list")
    clean = []
    for w in windows:
        try:
            days = sorted({int(d) for d in w["days"]})
            start = datetime.strptime(w["start"], "%H:%M").strftime("%H:%M")
            end = datetime.strptime(w["end"], "%H:%M").strftime("%H:%M")
        except (KeyError, TypeError, ValueError):
            raise ValueError("each window needs days, a start time and an end time")
        if not days or days[0] < 0 or days[-1] > 6:
            raise ValueError("each window needs at least one day")
        if start == end:
            raise ValueError("start and end times must differ")
        clean.append({"days": days, "start": start, "end": end})
    return clean


class Clock:
    def __init__(self, on_start, on_end, path=SCHEDULE_FILE):
        self.on_start = on_start
        self.on_end = on_end
        self._path = Path(path)
        self._lock = threading.Lock()
        self._schedule = self._load()
        threading.Thread(target=self._run, name="clock", daemon=True).start()

    def get_schedule(self):
        with self._lock:
            return copy.deepcopy(self._schedule)

    def set_schedule(self, windows):
        clean = _clean(windows)  # raises ValueError if invalid
        with self._lock:
            self._schedule = clean
        self._path.write_text(json.dumps(clean, indent=2))

    def _load(self):
        try:
            return _clean(json.loads(self._path.read_text()))
        except (OSError, ValueError):
            return []

    def _is_active(self, now):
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

    def _run(self):
        was_active = None
        while True:
            active = self._is_active(datetime.now())
            # No on_end() at startup: the alarm already starts disarmed.
            if active != was_active and (active or was_active is not None):
                (self.on_start if active else self.on_end)()
            was_active = active
            time.sleep(CHECK_INTERVAL)
