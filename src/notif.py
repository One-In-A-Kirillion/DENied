"""Phone notifications for the alarm, sent through ntfy (https://ntfy.sh).

    notifier = Notifier()
    notifier.send("Intruder detected", image)   # phone alert + dashboard, returns immediately
    notifier.log("Armed by schedule")           # dashboard only, no phone alert
    notifier.keep_photo(image)                  # dashboard's "last photo" only
    notifier.on_change = ...                    # called after every new entry (link.py pushes it)

`image` is JPEG bytes (what Camera.last_image() returns) or None.
send() never blocks: the network call runs in a background thread, so a slow
or missing connection cannot stall the alarm's state machine.

Setup:
    pip install requests
    export NTFY_TOPIC="some-long-random-string"   # keep this secret!
    Install the ntfy app on your phone and subscribe to the same topic.
    Without NTFY_TOPIC nothing is sent (alerts show as FAILED on the dashboard): the
    placeholder topic is public, so anyone could read your photos.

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
from collections.abc import Callable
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


# http headers are one line, and bytes because requests can't send e.g. emoji as str
def _header(text: str) -> bytes:
    return " ".join(text.split()).encode("utf-8")


class Notifier:
    def __init__(
        self,
        topic: str | None = None,
        server: str | None = None,
        token: str | None = None,
        dashboard_url: str | None = None,
    ) -> None:
        # strip: a stray space (NTFY_TOPIC= abc in /etc/environment) would be a 404
        self.topic = (topic or os.environ.get("NTFY_TOPIC") or "").strip() or DEFAULT_TOPIC
        self.server = (server or os.environ.get("NTFY_SERVER") or DEFAULT_SERVER).strip().rstrip("/")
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

        # called (from whatever thread added it) after every new history entry
        self.on_change: Callable[[], None] | None = None

        if self.topic == DEFAULT_TOPIC:
            print("Notifier: NTFY_TOPIC is not set, so nothing will be sent. Set it to a long random string.")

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

    def keep_photo(self, image: bytes) -> None:
        """Show a photo on the dashboard without sending it (someone else notified)."""
        self.last_image = image
        self.last_image_time = time.time()

    def _record(self, entry: Entry) -> None:
        with self._lock:
            self.history.append(entry)
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception as err: # the log entry is what matters, not who hears about it
                print(f"Notifier: on_change failed ({err})")

    def recent(self, count: int = 10) -> list[Entry]:
        """The newest `count` entries, newest first (safe to call from any thread)."""
        with self._lock:
            return list(self.history)[-count:][::-1]

    def _headers(self, title: str, priority: str) -> dict[str, str | bytes]:
        headers = {
            "Title": title,
            "Priority": priority,       # min, low, default, high, urgent
            "Tags": "rotating_light",   # shows a siren emoji
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.dashboard_url:
            headers["Click"] = self.dashboard_url
        return {name: _header(value) for name, value in headers.items()}

    def _deliver(self, message: str, image: bytes | None, title: str, priority: str) -> None:
        ok = False
        photo_sent = False

        if self.topic == DEFAULT_TOPIC:
            print("Notifier: not sent, NTFY_TOPIC is not set")
            message += " (not sent: NTFY_TOPIC is not set)"
        else:
            if image:
                photo_sent = ok = self._attempt(message, image, title, priority)
            if not ok:
                # also when the photo was refused (too big, over quota): the words still matter
                ok = self._attempt(message, None, title, priority)

        self._record({
            "time": time.time(),
            "title": title,
            "message": message,
            "ok": ok,
            "had_image": photo_sent,
            "kind": "push",
        })

    # one notification, RETRIES tries. True if it got through
    def _attempt(self, message: str, image: bytes | None, title: str, priority: str) -> bool:
        url = f"{self.server}/{self.topic}"

        for attempt in range(1, RETRIES + 1):
            try:
                headers = self._headers(title, priority)
                if image:
                    # ntfy attachment mode: the body is the file, the text goes in a header.
                    headers["Filename"] = time.strftime("intruder-%Y%m%d-%H%M%S.jpg")
                    headers["Message"] = _header(message)
                    response = requests.put(url, data=image, headers=headers, timeout=TIMEOUT)
                else:
                    response = requests.post(url, data=message.encode("utf-8"),
                                             headers=headers, timeout=TIMEOUT)
                response.raise_for_status()
                return True
            except Exception as err: # anything: a dead thread would leave no record of the alert
                print(f"Notifier: attempt {attempt}/{RETRIES} failed ({err})")
                if attempt < RETRIES:
                    time.sleep(RETRY_DELAY)
        return False
