"""Phone notifications for the alarm, sent through ntfy (https://ntfy.sh).

    notifier = Notifier()
    notifier.send("Intruder detected", image)   # phone alert + dashboard, returns immediately
    notifier.log("Armed by schedule")           # dashboard only, no phone alert

`image` is JPEG bytes (what Camera.last_image() returns) or None.
send() never blocks: the network call runs in a background thread, so a slow
or missing connection cannot stall the alarm's state machine.

Setup:
    pip install requests
    export NTFY_TOPIC="some-long-random-string"   # keep this secret!
    Install the ntfy app on your phone and subscribe to the same topic.

Optional environment variables:
    NTFY_SERVER   default "https://ntfy.sh" (set this if you self-host)
    NTFY_TOKEN    access token, if your server requires auth
    DASHBOARD_URL link opened when you tap the notification

To try it on its own: python3 test_notif.py
"""
# pip install requests is needed for this to work
from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Literal, TypedDict

import requests

DEFAULT_SERVER = "https://ntfy.sh"
DEFAULT_TOPIC = "CHANGE-ME-denied-team7"  # override with NTFY_TOPIC env var
TIMEOUT = 10        # seconds per request
RETRIES = 3         # attempts per notification
RETRY_DELAY = 2     # seconds between attempts
HISTORY_SIZE = 50   # sent-notification records kept for the dashboard


class Entry(TypedDict):
    time: float
    title: str
    message: str
    ok: bool
    had_image: bool
    kind: Literal["push", "info"]


class Notifier:
    def __init__(
        self,
        topic: str | None = None,
        server: str | None = None,
        token: str | None = None,
        dashboard_url: str | None = None,
    ) -> None:
        self.topic = topic or os.environ.get("NTFY_TOPIC", DEFAULT_TOPIC)
        self.server = (server or os.environ.get("NTFY_SERVER", DEFAULT_SERVER)).rstrip("/")
        self.token = token or os.environ.get("NTFY_TOKEN")
        self.dashboard_url = dashboard_url or os.environ.get("DASHBOARD_URL")

        # The dashboard can read this to show recent notifications.
        # Each entry: {"time": epoch seconds, "title": str, "message": str, "ok": bool,
        #               "had_image": bool, "kind": "push" or "info"}
        self.history: deque[Entry] = deque(maxlen=HISTORY_SIZE)
        self._lock = threading.Lock()

        # The most recent photo sent (JPEG bytes) and when, for the dashboard.
        self.last_image: bytes | None = None
        self.last_image_time: float | None = None

        if self.topic == DEFAULT_TOPIC:
            print("Notifier: using the placeholder topic. Set NTFY_TOPIC to a long random string.")

    def send(self, message: str, image: bytes | None = None, title: str = "DENied Alarm", priority: str = "urgent") -> None:
        """Queue a notification and return immediately."""
        if image:
            self.last_image = image
            self.last_image_time = time.time()
        threading.Thread(
            target=self._deliver,
            args=(message, image, title, priority),
            name="notifier",
            daemon=True,
        ).start()

    def log(self, message: str, title: str = "DENied") -> None:
        """Show a message in the dashboard's notification list only (no phone alert).

        Use this for routine events: card scanned, schedule started, and so on.
        """
        self._record({
            "time": time.time(),
            "title": title,
            "message": message,
            "ok": True,
            "had_image": False,
            "kind": "info",
        })

    def _record(self, entry: Entry) -> None:
        with self._lock:
            self.history.append(entry)

    def recent(self, count: int = 10) -> list[Entry]:
        """The newest `count` entries, newest first (safe to call from any thread)."""
        with self._lock:
            return list(self.history)[-count:][::-1]

    def _headers(self, title: str, priority: str) -> dict[str, str]:
        headers = {
            "Title": title,
            "Priority": priority,       # min, low, default, high, urgent
            "Tags": "rotating_light",   # shows a siren emoji
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.dashboard_url:
            headers["Click"] = self.dashboard_url
        return headers

    def _deliver(self, message: str, image: bytes | None, title: str, priority: str) -> None:
        url = f"{self.server}/{self.topic}"
        headers = self._headers(title, priority)

        if image:
            # ntfy attachment mode: the body is the file, the text goes in a header.
            headers["Filename"] = time.strftime("intruder-%Y%m%d-%H%M%S.jpg")
            headers["Message"] = message
            request = lambda: requests.put(url, data=image, headers=headers, timeout=TIMEOUT)
        else:
            request = lambda: requests.post(url, data=message.encode("utf-8"),
                                            headers=headers, timeout=TIMEOUT)

        ok = False
        for attempt in range(1, RETRIES + 1):
            try:
                response = request()
                response.raise_for_status()
                ok = True
                break
            except requests.RequestException as err:
                print(f"Notifier: attempt {attempt}/{RETRIES} failed ({err})")
                if attempt < RETRIES:
                    time.sleep(RETRY_DELAY)

        self._record({
            "time": time.time(),
            "title": title,
            "message": message,
            "ok": ok,
            "had_image": image is not None,
            "kind": "push",
        })
