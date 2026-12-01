"""runner for just the link to the dashboard server, with a fake alarm (no sensors, nothing armed for real)

    cd src
    python3 test_link.py              # then arm/disarm from http://pi-server:5055
    python3 test_link.py --slow 30    # every request to us takes 30 s (a stuck alarm)
    python3 test_link.py --no-push    # never push, so the server only learns from its sync

the fake alarm is just ARMED or DISARMED. dashboard commands switch it and push the
new state. press Enter (or `kill -USR1` it) to switch it locally, like a card scan
would. ctrl+c to quit.
"""

import argparse
import signal
import sys
import threading
import time
from typing import Any

from link import SERVER_URL, Link


class FakeAlarm:
    def __init__(self, slow: float) -> None:
        self.slow = slow
        self.armed = False
        self.log: list[dict[str, Any]] = [] # newest first, like the real dashboard's
        self.lock = threading.Lock()
        self.link: Link | None = None

    def get_state(self) -> dict[str, Any]:
        time.sleep(self.slow)
        with self.lock:
            return {"state": "ARMED" if self.armed else "DISARMED", "log": list(self.log)}

    def on_command(self, action: str) -> None:
        time.sleep(self.slow)
        self.set_armed(action == "arm", "dashboard")

    def set_armed(self, armed: bool, source: str) -> None:
        with self.lock:
            if armed == self.armed:
                return
            self.armed = armed
            message = f"{'Armed' if armed else 'Disarmed'} from {source}"
            self.log.insert(0, {"time": time.time(), "message": message, "kind": "info", "ok": True})
            del self.log[10:]
        print(message, flush=True)
        if self.link is not None:
            self.link.changed()


def main() -> None:
    parser = argparse.ArgumentParser(description="the link to the dashboard server, with a fake alarm")
    parser.add_argument("--slow", type=float, default=0, help="seconds every request to us takes")
    parser.add_argument("--no-push", action="store_true", help="never push, only answer the server")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True) # so a log file (nohup) shows each line right away

    alarm = FakeAlarm(args.slow)
    link = Link(alarm.get_state, alarm.on_command, server_url=None if args.no_push else SERVER_URL)
    alarm.link = link

    # kill -USR1: a card scan. set_armed() takes a lock, which a signal handler mustn't
    # wait on (it runs between two lines of whatever the main thread was doing)
    def card(*_: object) -> None:
        threading.Thread(target=alarm.set_armed, args=(not alarm.armed, "card (USR1)"), daemon=True).start()

    def terminate(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGUSR1, card)
    signal.signal(signal.SIGTERM, terminate)
    link.start()
    print(f"fake alarm DISARMED, boot {link.boot}. Enter = card scan, ctrl+c = quit", flush=True)

    try:
        for _ in sys.stdin: # Enter
            alarm.set_armed(not alarm.armed, "card (Enter)")
        threading.Event().wait() # stdin closed (run in the background): keep going
    except KeyboardInterrupt:
        pass
    finally:
        link.close()


if __name__ == "__main__":
    main()
