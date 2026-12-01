"""the alarm's side of the connection to the dashboard server (pi-server), over tailscale

    link = Link(get_state=..., on_command=...)
    link.start()      # returns immediately; serves + pushes in background threads
    link.changed()    # the state changed: push it to the server
    link.close()

get_state() returns the alarm's state as a dict, at least {"state": "ARMED"} (more keys
are fine, like "log"). the link adds "boot", "version" and "time" to it. on_command(action)
gets "arm" or "disarm" from the dashboard. both are called from web request threads,
so keep them quick (put an event on a queue, don't wait on anything).

how the two stay in step:
    - every changed() bumps the version and pushes the whole state to the server. the
      push runs in its own thread, so a slow or dead server never stalls the alarm. if it
      fails it's retried (only the newest state, never a backlog of old ones)
    - the server also asks for the state itself every minute or so (GET /api/v1/state
      here), so a lost push or a reboot on either side can't leave it wrong for long
    - "boot" is random for each run: after a restart our version starts at 1 again, and
      a new boot id tells the server that's newer than the v57 it remembers
    - commands come in as POST /api/v1/commands {"id", "action", "created"}. the 200
      answer is the ack. a command can arrive twice (the ack got lost, so the server
      sent it again), so ids we've already done are acked without doing them again

settings (environment variables, all optional):
    SERVER_URL   default http://pi-server:5055 (empty = don't push, only answer)
    LINK_HOST    address(es) to serve on, comma separated. default: the tailscale ones
    LINK_PORT    default 5056

to try it without the alarm: python3 test_link.py
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any, cast

import requests
from flask import Flask, jsonify, request
from flask.typing import ResponseReturnValue

from tailnet import guard, serve, tailscale_ips

SERVER_URL = os.environ.get("SERVER_URL", "http://pi-server:5055")
LINK_HOST = os.environ.get("LINK_HOST", "")
LINK_PORT = int(os.environ.get("LINK_PORT", "5056"))

TIMEOUT = 5 # s per push
READY_WAIT = 10 # s the first push waits for our own address to be up (see start())
RETRY_DELAYS = (2, 5, 10, 30) # s between failed pushes, then every 30 s
SEEN_IDS = 100 # command ids remembered, so a resent command isn't done twice
ACTIONS = ("arm", "disarm")


class Link:
    def __init__(
        self,
        get_state: Callable[[], dict[str, Any]],
        on_command: Callable[[str], None],
        server_url: str | None = SERVER_URL,
        hosts: list[str] | None = None,
        port: int = LINK_PORT,
    ) -> None:
        self.get_state = get_state
        self.on_command = on_command
        self.server_url = (server_url or "").rstrip("/") # "" = never push
        self.hosts = hosts if hosts is not None else [h.strip() for h in LINK_HOST.split(",") if h.strip()]
        self.port = port

        self.boot = secrets.token_hex(4)
        self._version = 1
        self._pushed = 0 # newest version the server took
        self._lock = threading.Lock() # version + seen ids: web threads and the alarm both touch them
        self._seen: deque[str] = deque(maxlen=SEEN_IDS)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._ready = threading.Event() # set once we can take commands
        self.app = self._make_app()

    def start(self) -> None:
        # the first push tells the server we're back, and it answers with any command
        # that was waiting for us. so it waits until we can take that command (binding
        # takes a moment: tailscale has to be asked for the address first)
        self._ready = serve(self.app, self.hosts or tailscale_ips, self.port, "link")
        if self.server_url:
            threading.Thread(target=self._push_loop, name="link push", daemon=True).start()
            self._wake.set() # tell the server we're here (and what boot we are)

    def changed(self) -> None:
        """the alarm's state changed. never blocks."""
        with self._lock:
            self._version += 1
        self._wake.set()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()

    def state(self) -> dict[str, Any]:
        """what the server gets: get_state() plus boot, version and time."""
        with self._lock:
            version = self._version
        state = dict(self.get_state())
        state.update(boot=self.boot, version=version, time=time.time())
        return state

    def _push_loop(self) -> None:
        # not forever: if we can't bind at all, the server should still see our state
        self._ready.wait(READY_WAIT)
        failures = 0
        while not self._stop.is_set():
            # after a failure, come back on our own even if nothing changes
            delay = RETRY_DELAYS[min(failures, len(RETRY_DELAYS) - 1)] if failures else None
            self._wake.wait(delay)
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._lock:
                if self._version <= self._pushed:
                    failures = 0
                    continue
            state = self.state()
            try:
                response = requests.post(f"{self.server_url}/api/v1/state", json=state, timeout=TIMEOUT)
                response.raise_for_status()
            except requests.RequestException as err:
                if failures == 0:
                    print(f"Link: couldn't push the state to the server ({err}), retrying", flush=True)
                failures += 1
                continue
            with self._lock:
                self._pushed = max(self._pushed, state["version"])
            if failures:
                print("Link: server reachable again", flush=True)
            failures = 0

    def _make_app(self) -> Flask:
        app = Flask(__name__)
        guard(app)

        @app.get("/api/v1/state")
        def get_state() -> ResponseReturnValue:
            return jsonify(self.state())

        @app.post("/api/v1/commands")
        def post_command() -> ResponseReturnValue:
            raw = request.get_json(silent=True)
            body = cast("dict[str, Any]", raw) if isinstance(raw, dict) else {}
            command_id = body.get("id")
            action = body.get("action")
            if not isinstance(command_id, str) or not command_id or action not in ACTIONS:
                return jsonify(error=f"need an id and an action ({', '.join(ACTIONS)})"), 400
            with self._lock:
                repeat = command_id in self._seen
                if not repeat:
                    self._seen.append(command_id)
            if not repeat:
                try:
                    self.on_command(str(action))
                except Exception as err:
                    # not done, so not seen either: the server's retry should really do it
                    with self._lock:
                        self._seen.remove(command_id)
                    return jsonify(error=f"couldn't {action} ({err})"), 500
            return jsonify(id=command_id, ok=True, repeat=repeat)

        return app
