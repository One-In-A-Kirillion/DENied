"""runner for just the dashboard, with a fake alarm (no camera, RFID or Pi)

(documentation in this file was made with the help of AI)

    cd src
    python3 test_dashboard.py      # then open http://127.0.0.1:5055, ctrl+c to quit

the fake alarm flips armed/disarmed on the page button, schedule or a card scan,
and logs each change.
"""

import threading
from queue import SimpleQueue
from types import SimpleNamespace

from clock import Clock
from dashboard import start_dashboard
from notif import Notifier
from states import Event, State


def main():
    alarm = SimpleNamespace(state=State.DISARMED, events=SimpleQueue(), notifier=Notifier())
    alarm.clock = Clock(
        on_start=lambda: alarm.events.put(Event.SCHEDULED_ARM),
        on_end=lambda: alarm.events.put(Event.SCHEDULED_DISARM),
    )

    def fake_state_machine():
        while True:
            event = alarm.events.get()
            if event == Event.RFID_ACCEPT:
                alarm.state = State.ARMED if alarm.state == State.DISARMED else State.DISARMED
            elif event in (Event.SCHEDULED_ARM, Event.DASHBOARD_ARM):
                alarm.state = State.ARMED
            elif event in (Event.SCHEDULED_DISARM, Event.DASHBOARD_DISARM):
                alarm.state = State.DISARMED
            alarm.notifier.log(f"Alarm {alarm.state.name.lower()}")

    threading.Thread(target=fake_state_machine, daemon=True).start()

    # If detection.jpg exists (from `python3 test_camera.py`), send a demo alert with it
    # so the notification list and photo panel have something to show.
    try:
        with open("detection.jpg", "rb") as f:
            alarm.notifier.send("Demo alert", f.read())
    except FileNotFoundError:
        alarm.notifier.log("Demo alert (no photo)")

    start_dashboard(alarm)
    threading.Event().wait()  # keep running until Ctrl+C


if __name__ == "__main__":
    main()