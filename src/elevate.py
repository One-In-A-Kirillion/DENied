"""asking the dashboard server (pi-server) whether a trigger was really an intruder

    check = Check(camera, "thermal", on_done=..., on_late=...)
    check.start()     # returns right away, everything happens in the check's own thread
    check.result      # filled in before on_done() is called
    check.cancel()    # disarmed: stop, and tell the server not to notify anyone

the steps, all in the check's thread (the alarm never waits on the network):
    1. record a clip: the camera's last few seconds + AFTER_TRIGGER s more
    2. send it to the server (POST /api/v1/elevations). it answers with a job id right away
    3. ask for the verdict every POLL s, until DEADLINE s after the trigger
    4. verdict in time: on_done(). if it was an intruder the server has already sent the
       phone notification
    5. no verdict in time: ask the server for the notification (claim-fallback)
         granted, or the server can't be reached: the alarm notifies itself
         denied: the server finished just now, and its answer has the verdict
       the server takes the claim under one lock, so exactly one of us notifies
    6. after a fallback, keep asking for a late verdict for LATE_WAIT s and call on_late()
       if one comes, so the alarm can say "false alarm after all" (or "confirmed")

settings (environment variables):
    SERVER_URL        the server, same as link.py. default http://pi-server:5055
    VERDICT_DEADLINE  s after the trigger to wait for a verdict. default 15. measured on the
                      pis: a verdict comes 8.4 to 9.1 s after the trigger (4 s of clip after
                      it, then about 4.3 s for yolo11s on the pi 5)
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import requests

from link import SERVER_URL

AFTER_TRIGGER = 4.0 # s of clip after the trigger (the camera adds about 3 s from before it)
MIN_DEADLINE = AFTER_TRIGGER + 2 # shorter, and the clip isn't even finished when it runs out
DEADLINE = max(MIN_DEADLINE, float(os.environ.get("VERDICT_DEADLINE", "15")))
POLL = 0.5 # s between "verdict yet?" questions
LATE_WAIT = 60.0 # s after a fallback to still listen for a verdict
UPLOAD_TRIES = 2 # a dead server shouldn't cost the whole deadline
TIMEOUT = 5 # s per request (the upload gets longer, it's a few MB)


class ClipCamera(Protocol):
    """what a check needs from the camera (camera.Camera fits)."""
    def record(self, after: float) -> Any: ...
    def saw_person(self, since: float) -> bool: ...


@dataclass
class Result:
    verdict: dict[str, Any] | None = None # the server's, None if there wasn't one in time
    claim: str = "" # after a deadline: "granted", "denied" or "unreachable"
    job: str = "" # the server's id for it ("" = it never got there)
    error: str = "" # why there's no verdict
    clip: Path | None = None
    late: bool = False # the verdict came after we gave up (on_late)
    seconds: float = 0.0 # trigger to verdict (or to giving up)

    @property
    def intruder(self) -> bool | None:
        """the server's answer, None if it didn't give one."""
        return None if self.verdict is None else bool(self.verdict.get("intruder"))

    @property
    def we_notify(self) -> bool:
        """no verdict, and the server agreed (or couldn't be asked): the alarm sends it."""
        return self.verdict is None and self.claim in ("granted", "unreachable")


@dataclass
class Check:
    camera: ClipCamera
    trigger: str # "thermal" or "camera"
    on_done: Callable[[], None]
    on_late: Callable[[], None] = lambda: None
    server_url: str = SERVER_URL
    deadline: float = DEADLINE
    result: Result = field(default_factory=Result)

    def __post_init__(self) -> None:
        self.server_url = self.server_url.rstrip("/")
        self.deadline = max(MIN_DEADLINE, self.deadline)
        self.started = time.monotonic() # the trigger
        self.started_at = time.time()
        self._cancelled = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="check", daemon=True)
        self._thread.start()

    def cancel(self) -> None:
        """no callbacks after this. the server is told (in the background) not to notify."""
        self._cancelled.set()
        if self.result.job:
            threading.Thread(target=self._post, args=(f"/{self.result.job}/cancel",), daemon=True).start()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def saw_person(self) -> bool:
        """the alarm's own camera confirmed someone, from a bit before the trigger until now."""
        return self.camera.saw_person(self.started - 3)

    # ------------------------------------------------------------ the thread

    def _run(self) -> None:
        try:
            self._check()
        except Exception as err: # anything: the alarm must always hear back
            self.result.error = f"check crashed ({err})"
            self.result.claim = self.result.claim or "unreachable"
            self._done()

    def _check(self) -> None:
        r = self.result
        clip = self.camera.record(AFTER_TRIGGER)
        if not clip.wait(AFTER_TRIGGER + 5):
            r.error = f"no clip ({clip.error or 'timed out'})"
            r.claim = "unreachable" # nothing to send, so the server can't have notified
            self._done()
            return
        r.clip = clip.path
        if self.cancelled:
            return

        r.job = self._upload(clip.path, clip.pre)
        if not r.job:
            r.claim = "unreachable"
            self._done()
            return
        if self.cancelled:
            # disarmed while it was uploading: cancel() didn't know the job yet
            self._post(f"/{r.job}/cancel")
            return

        while not self.cancelled and time.monotonic() < self.started + self.deadline:
            job = self._get(f"/{r.job}")
            if job is not None and job.get("verdict") is not None:
                r.verdict = job["verdict"]
                self._done()
                return
            if job is not None and job.get("status") == "failed":
                r.error = f"the server couldn't check it ({job.get('error', '?')})"
                break # no point waiting out the deadline
            self._cancelled.wait(POLL)
        if self.cancelled:
            return

        if not r.error:
            r.error = f"no verdict in {self.deadline:g} s"
        answer = self._post(f"/{r.job}/claim-fallback")
        if answer is None:
            r.claim = "unreachable"
        elif answer.get("granted"):
            r.claim = "granted"
        else:
            r.claim = "denied"
            finished: dict[str, Any] = answer.get("job") or {}
            if finished.get("verdict") is not None:
                r.verdict = finished["verdict"] # it finished at the last moment: act on it
                r.error = ""
        self._done()
        if r.we_notify:
            self._wait_for_late_verdict()

    def _wait_for_late_verdict(self) -> None:
        r = self.result
        until = time.monotonic() + LATE_WAIT
        while not self.cancelled and time.monotonic() < until:
            job = self._get(f"/{r.job}")
            if job is not None and job.get("verdict") is not None:
                r.verdict = job["verdict"]
                r.late = True
                if not self.cancelled:
                    self.on_late()
                return
            if job is not None and job.get("status") == "failed":
                return
            self._cancelled.wait(1.0)

    def _done(self) -> None:
        self.result.seconds = time.monotonic() - self.started
        if not self.cancelled:
            self.on_done()

    # ------------------------------------------------------------ talking to the server

    def _upload(self, path: Path, pre: float) -> str:
        info = {"trigger": self.trigger, "time": self.started_at, "pre": round(pre, 3),
                "local": self.saw_person()}
        error = ""
        for attempt in range(UPLOAD_TRIES):
            left = self.started + self.deadline - time.monotonic()
            if self.cancelled or left <= 0:
                break
            try:
                # a server that hangs mustn't hold us past the deadline
                response = requests.post(
                    f"{self.server_url}/api/v1/elevations", data=path.read_bytes(),
                    headers={"Content-Type": "video/mp4", "X-Elevation": json.dumps(info)},
                    timeout=(min(TIMEOUT, left), max(1.0, left)),
                )
                response.raise_for_status()
                return str(response.json()["id"])
            except (requests.RequestException, ValueError, KeyError, OSError) as err:
                error = _why(err)
                print(f"Check: upload {attempt + 1}/{UPLOAD_TRIES} failed ({err})")
                self._cancelled.wait(1.0)
        self.result.error = f"couldn't send the clip to the server: {error or 'out of time'}"
        return ""

    def _get(self, path: str) -> dict[str, Any] | None:
        try:
            response = requests.get(f"{self.server_url}/api/v1/elevations{path}", timeout=TIMEOUT)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError):
            return None

    def _post(self, path: str) -> dict[str, Any] | None:
        try:
            response = requests.post(f"{self.server_url}/api/v1/elevations{path}", json={}, timeout=TIMEOUT)
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError):
            return None


def _why(err: Exception) -> str:
    """a short reason, for the dashboard log and the phone (not the whole urllib3 error)."""
    if isinstance(err, requests.ConnectionError):
        return "server not reachable"
    if isinstance(err, requests.Timeout):
        return "server didn't answer in time"
    if isinstance(err, requests.HTTPError) and err.response is not None:
        return f"server said {err.response.status_code}"
    return type(err).__name__
