"""runner for just the dashboard, with a fake alarm (no camera, RFID or Pi)

(documentation in this file was made with the help of AI)

    cd src
    python3 test_dashboard.py      # then open http://127.0.0.1:5055, ctrl+c to quit

the fake alarm flips armed/disarmed on the page button, schedule or a card scan,
and logs each change.
"""

import threading
import time
from queue import SimpleQueue

from clock import Clock
from dashboard import start_dashboard
from notif import Notifier
from states import Event, State


class FakeRFID:
    """Stands in for rfid.RFID. A fake card is scanned 4 s into scan mode so the panel can be tried."""

    def __init__(self) -> None:
        self.allowed_uids: set[bytes] = {bytes.fromhex("deadbeef")}
        self.lock = threading.RLock()
        self._deadline = 0.0

    def manage_next_card(self) -> None:
        with self.lock:
            self._deadline = time.monotonic() + 10
        threading.Thread(target=self._fake_scan, daemon=True).start()

    def _fake_scan(self) -> None:
        time.sleep(4)
        with self.lock:
            if time.monotonic() < self._deadline:   # not cancelled / expired
                self._deadline = 0.0
                self.toggle_uid(bytes.fromhex("0a1b2c3d"))

    def cancel_manage(self) -> None:
        with self.lock:
            self._deadline = 0.0

    def manage_time_left(self) -> float:
        with self.lock:
            return max(0.0, self._deadline - time.monotonic())

    def toggle_uid(self, uid: bytes) -> bool:
        with self.lock:
            if uid in self.allowed_uids:
                self.allowed_uids.remove(uid)
                return False
            self.allowed_uids.add(uid)
            return True


class FakeAlarm:
    def __init__(self) -> None:
        self.state = State.DISARMED
        self.events: SimpleQueue[Event] = SimpleQueue()
        self.notifier = Notifier()
        self.rfid = FakeRFID()
        self.clock = Clock(
            on_start=lambda: self.events.put(Event.SCHEDULED_ARM),
            on_end=lambda: self.events.put(Event.SCHEDULED_DISARM),
        )


def main() -> None:
    alarm = FakeAlarm()

    def fake_state_machine() -> None:
        while True:
            event = alarm.events.get()
            if event in (Event.SCHEDULED_ARM, Event.DASHBOARD_ARM):
                alarm.state = State.ARMED
            elif event in (Event.SCHEDULED_DISARM, Event.DASHBOARD_DISARM):
                alarm.state = State.DISARMED
            if event in (Event.SCHEDULED_ARM, Event.SCHEDULED_DISARM):
                alarm.notifier.log(f"{alarm.state.name.lower()} from schedule")

    threading.Thread(target=fake_state_machine, daemon=True).start()

    # If detection.jpg exists (from `python3 test_camera.py`), send a demo alert with it
    # so the notification list and photo panel have something to show.
    try:
        with open("detection.jpg", "rb") as f:
            alarm.notifier.send("Demo alert", f.read())
    except FileNotFoundError:
        alarm.notifier.send("Demo alert (no photo)")

    start_dashboard(alarm)
    threading.Event().wait()  # keep running until Ctrl+C


if __name__ == "__main__":
    main()