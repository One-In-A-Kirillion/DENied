"""the server's one background thread for talking to the alarm (pi-system)

    sync = Sync(store, "http://pi-system:5056", interval=60)
    sync.start()
    sync.poke()     # a command was just queued: push it now

every network call to the alarm happens here, never in a web request, so a slow or
dead alarm can't make the dashboard hang. a request only queues the command and
pokes this thread.

each sync (right away at start, then every `interval` s, or every RETRY_INTERVAL s while
the alarm can't be reached, so at boot, when tailscale isn't up yet, the page doesn't
say "not reachable" for a whole minute):
    1. ask the alarm for its state and keep it if it's newer than ours. the alarm
       also pushes its state whenever it changes, so this only catches lost pushes
       (and a reboot on either side)
    2. push the pending command again, if the last push didn't get through. (web.py
       also pokes us when the alarm pushes its state, so it usually goes sooner)
    0. before both: on_sync(), which is the helpers' health check (devices.py). it only
       happens here, so a check of a clip never waits on a health check
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import requests

from store import Store

TIMEOUT = 5 # s per request to the alarm
RETRY_INTERVAL = 10 # s between syncs while the alarm can't be reached
API = "/api/v1"


class Sync:
    def __init__(self, store: Store, system_url: str, interval: float,
                 on_sync: Callable[[], None] | None = None) -> None:
        self.store = store
        self.on_sync = on_sync
        self.system_url = system_url.rstrip("/")
        self.interval = interval
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="sync", daemon=True)
        self._thread.start()

    def poke(self) -> None:
        """push the pending command now instead of at the next sync."""
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT * 2)

    def _run(self) -> None:
        next_sync = 0.0 # first one right away
        while not self._stop.is_set():
            self._wake.wait(max(0.0, next_sync - time.monotonic()))
            # clear before working: a poke from here on leaves it set, so it isn't lost
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                if time.monotonic() >= next_sync:
                    next_sync = time.monotonic() + self.interval # first, so an error can't make it spin
                    if not self.sync_once():
                        next_sync = time.monotonic() + min(self.interval, RETRY_INTERVAL)
                else:
                    self.push_command()
            except Exception as err: # anything: a dead sync thread would never retry again
                print(f"Sync: error ({err}), carrying on")

    def sync_once(self) -> bool:
        """True if the alarm answered."""
        if self.on_sync is not None:
            try:
                self.on_sync()
            except Exception as err: # a broken health check mustn't stop the sync
                print(f"Sync: on_sync failed ({err})")
        reached = False
        try:
            response = requests.get(f"{self.system_url}{API}/state", timeout=TIMEOUT)
            response.raise_for_status()
            state: Any = response.json()
        except (requests.RequestException, ValueError) as err:
            self._unreachable(err)
        else:
            reached = True
            self.store.reached(True)
            try:
                if self.store.offer_state(state):
                    print(f"Sync: picked up alarm state v{state['version']} ({state['state']})")
            except ValueError as err:
                print(f"Sync: alarm sent a bad state ({err})")
        self.push_command()
        return reached

    def push_command(self) -> None:
        command = self.store.pending()
        if command is None:
            return
        body = {"id": command["id"], "action": command["action"], "created": command["created"]}
        try:
            response = requests.post(f"{self.system_url}{API}/commands", json=body, timeout=TIMEOUT)
        except requests.RequestException as err:
            self._unreachable(err) # stays pending, next sync tries again
            return
        if response.ok:
            self.store.reached(True)
            self.store.finish(command["id"], "done")
            print(f"Sync: alarm got {command['action']} ({command['id']})")
        elif response.status_code < 500:
            # it understood and said no. sending it again won't change that
            self.store.reached(True)
            self.store.finish(command["id"], "rejected")
            print(f"Sync: alarm rejected {command['action']} ({response.status_code} {response.text[:200]})")
        else:
            self.store.reached(False, f"HTTP {response.status_code}")
            print(f"Sync: alarm failed on {command['action']} ({response.status_code}), retrying at next sync")

    # one line per failure would fill the journal every minute while the alarm is off,
    # so only say it when it changes
    def _unreachable(self, err: Exception) -> None:
        reason = type(err).__name__
        if isinstance(err, requests.ConnectionError):
            reason = "can't connect"
        elif isinstance(err, requests.Timeout):
            reason = "timed out"
        elif isinstance(err, requests.HTTPError) and err.response is not None:
            reason = f"HTTP {err.response.status_code}"
        if self.store.link() != (False, reason):
            print(f"Sync: alarm not reachable ({reason})")
        self.store.reached(False, reason)
