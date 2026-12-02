"""the server's side of checking a trigger: the jobs, their verdicts, and who notifies

    jobs = Elevations(folder, checker, notifier)
    jobs.start()                          # the worker thread that checks clips, one at a time
    job = jobs.add(clip_bytes, info)      # saved + queued. the alarm gets job["id"] back right away
    jobs.view(job_id)                     # what the alarm polls for
    jobs.claim_fallback(job_id)           # (granted, job): the alarm gave up waiting, may it notify?
    jobs.cancel(job_id)                   # the alarm was disarmed: nobody notifies

exactly one party sends the phone notification for a job. job["claim"] says who:
    None         nobody yet
    "server"     we did: an intruder verdict, before the alarm gave up waiting
    "system"     the alarm did: it gave up waiting first (its fallback)
    "cancelled"  nobody: the alarm was disarmed
the claim is only ever taken under self._lock, so the server's verdict and the alarm's
claim-fallback can't both win, even when they arrive at the same moment.

claim-fallback is granted when there's no verdict yet (or the check failed, or we never heard
of the job, e.g. after a restart: then nobody here would notify). once there's a verdict it's
denied, and the answer carries the verdict, so the alarm acts on it instead.

a verdict that comes after the alarm took the claim is "late": we keep it (the dashboard
shows it, the alarm still polls for it) but don't notify. the alarm sends the follow-up.

the clips and photos are kept in `folder` (the newest KEEP jobs), the job list in jobs.json.
"""

from __future__ import annotations

import queue
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, cast

import jsonfile
from inference import Verdict

KEEP = 30 # jobs (with their clips) kept for the dashboard
Status = Literal["queued", "checking", "done", "failed", "cancelled"]
STATUSES = ("queued", "checking", "done", "failed", "cancelled")
Claim = Literal["server", "system", "cancelled"] | None
TRIGGERS = ("thermal", "camera", "test")
TRIGGER_NAMES = {"thermal": "thermal sensor", "camera": "camera", "test": "test"}


class Job(TypedDict):
    id: str
    created: float # epoch s, when the server got it
    trigger: str # what set the alarm off: "thermal" or "camera"
    triggered: float # epoch s, when it went off (the alarm's clock)
    pre: float # s of the clip from before the trigger
    local: bool # the alarm's own camera saw someone
    status: Status
    error: str
    verdict: Verdict | None
    claim: Claim
    late: bool # verdict came after the alarm took the claim
    finished: float | None # epoch s, verdict (or failure) time


class Checker(Protocol):
    def check(self, clip: Path, pre: float) -> tuple[Verdict, bytes | None]: ...


class Sender(Protocol):
    def send(self, message: str, image: bytes | None = None, title: str = ..., priority: str = ...) -> None: ...


def check_info(raw: Any) -> dict[str, Any]:
    """the X-Elevation header the alarm sends with a clip, cleaned up. ValueError if it's no good."""
    if not isinstance(raw, dict):
        raise ValueError("X-Elevation must be a JSON object")
    info = cast("dict[str, Any]", raw)
    trigger = info.get("trigger")
    if trigger not in TRIGGERS:
        raise ValueError(f"trigger must be one of {', '.join(TRIGGERS)}")
    try:
        return {"trigger": trigger, "triggered": float(info.get("time", time.time())),
                "pre": max(0.0, float(info.get("pre", 0))), "local": bool(info.get("local", False))}
    except (TypeError, ValueError):
        raise ValueError("time and pre must be numbers")


class Elevations:
    def __init__(self, folder: Path, checker: Checker, notifier: Sender) -> None:
        self.folder = folder
        self.checker = checker
        self.notifier = notifier
        self.folder.mkdir(parents=True, exist_ok=True)
        self._file = folder / "jobs.json"
        self._lock = threading.Lock()
        self._jobs: list[Job] = self._load() # oldest first
        self._queue: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        # a check that was running when the server stopped will never finish
        with self._lock:
            for job in self._jobs:
                if job["status"] in ("queued", "checking"):
                    job["status"], job["error"] = "failed", "server restarted"
            self._save()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._work, name="elevations", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ what web.py calls

    def add(self, clip: bytes, info: dict[str, Any]) -> Job:
        if not clip:
            raise ValueError("empty clip")
        job: Job = {
            "id": secrets.token_hex(8), "created": time.time(),
            "trigger": info["trigger"], "triggered": info["triggered"], "pre": info["pre"], "local": info["local"],
            "status": "queued", "error": "", "verdict": None, "claim": None, "late": False, "finished": None,
        }
        self.clip_path(job["id"]).write_bytes(clip) # OSError goes back to the alarm as a 500
        with self._lock:
            self._jobs.append(job)
            self._trim()
            self._save()
            copy = _copy(job)
        self._queue.put(job["id"])
        return copy

    def view(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._find(job_id)
            return None if job is None else _copy(job)

    def claim_fallback(self, job_id: str) -> tuple[bool, Job | None]:
        with self._lock:
            job = self._find(job_id)
            if job is None:
                return True, None # never heard of it, so nobody here will notify
            if job["claim"] == "system":
                return True, _copy(job) # asked twice (an answer got lost)
            if job["claim"] is None and job["verdict"] is None: # still checking, or the check failed
                job["claim"] = "system"
                self._save()
                return True, _copy(job)
            # there's a verdict (we notified, or it was nobody), or it was cancelled
            return False, _copy(job)

    def cancel(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._find(job_id)
            if job is None:
                return None
            if job["claim"] is None:
                job["claim"] = "cancelled"
                if job["status"] == "queued":
                    job["status"] = "cancelled" # don't bother checking it
                self._save()
            return _copy(job)

    def system_notified(self, job_ids: list[str]) -> None:
        """the alarm says it notified for these itself (it couldn't reach us to ask). so we won't."""
        with self._lock:
            changed = False
            for job_id in job_ids:
                job = self._find(str(job_id))
                if job is not None and job["claim"] is None:
                    job["claim"] = "system"
                    changed = True
            if changed:
                self._save()

    def recent(self, control: bool, count: int = 10) -> list[dict[str, Any]]:
        """newest first, for the page. public: when, what, and the answer. nothing else."""
        with self._lock:
            jobs = [_copy(j) for j in reversed(self._jobs[-count:])]
        if control:
            return [dict(j) for j in jobs]
        return [{"id": j["id"], "triggered": j["triggered"], "trigger": j["trigger"], "status": j["status"],
                 "intruder": None if j["verdict"] is None else j["verdict"]["intruder"]} for j in jobs]

    def clip_path(self, job_id: str) -> Path:
        return self.folder / f"{job_id}.mp4"

    def photo_path(self, job_id: str) -> Path:
        return self.folder / f"{job_id}.jpg"

    # ------------------------------------------------------------ the worker

    def _work(self) -> None:
        while True:
            job_id = self._queue.get()
            try:
                self._check(job_id)
            except Exception as err: # anything: a dead worker would never check anything again
                print(f"Elevations: check of {job_id} crashed ({err})")
                self._failed(job_id, f"crashed ({err})")

    def _check(self, job_id: str) -> None:
        with self._lock:
            job = self._find(job_id)
            if job is None or job["status"] != "queued":
                return # cancelled (or trimmed) while waiting
            job["status"] = "checking"
            pre = job["pre"]
        try:
            verdict, photo = self.checker.check(self.clip_path(job_id), pre)
        except OSError as err:
            self._failed(job_id, str(err))
            return
        if photo is not None:
            try:
                self.photo_path(job_id).write_bytes(photo)
            except OSError as err:
                print(f"Elevations: couldn't save the photo ({err})")

        with self._lock:
            job = self._find(job_id)
            if job is None:
                return
            job["verdict"] = verdict
            job["status"] = "done"
            job["finished"] = time.time()
            notify = verdict["intruder"] and job["claim"] is None
            if notify:
                job["claim"] = "server"
            job["late"] = late = job["claim"] == "system"
            self._save()
            trigger, took = job["trigger"], time.time() - job["triggered"]
        print(f"Elevations: {job_id} {'INTRUDER' if verdict['intruder'] else 'no intruder'} "
              f"({verdict['description']}) {took:.1f} s after the trigger"
              f"{', notifying' if notify else ''}{', late' if late else ''}")
        if notify:
            self.notifier.send(
                f"Intruder detected ({TRIGGER_NAMES.get(trigger, trigger)}). "
                f"{verdict['description']} Checked by {verdict['device']} ({verdict['model']}).",
                photo, priority="urgent")

    def _failed(self, job_id: str, error: str) -> None:
        with self._lock:
            job = self._find(job_id)
            if job is not None:
                job["status"], job["error"], job["finished"] = "failed", error, time.time()
                self._save()

    # ------------------------------------------------------------ bookkeeping (lock held)

    def _find(self, job_id: str) -> Job | None:
        return next((j for j in self._jobs if j["id"] == job_id), None)

    def _trim(self) -> None:
        for old in self._jobs[:-KEEP]:
            self.clip_path(old["id"]).unlink(missing_ok=True)
            self.photo_path(old["id"]).unlink(missing_ok=True)
        self._jobs = self._jobs[-KEEP:]

    def _save(self) -> None:
        jsonfile.save(self._file, self._jobs)

    def _load(self) -> list[Job]:
        data = jsonfile.load(self._file)
        if data is None:
            return []
        try:
            raw = cast("list[dict[str, Any]]", list(data))
            for j in raw:
                if not isinstance(j.get("id"), str) or j.get("status") not in STATUSES or "claim" not in j:
                    raise ValueError("bad job")
            return [cast(Job, j) for j in raw]
        except (TypeError, ValueError, KeyError) as err:
            jsonfile.set_aside(self._file, err)
            return []


def _copy(job: Job) -> Job:
    copy = job.copy()
    if job["verdict"] is not None:
        copy["verdict"] = job["verdict"].copy()
    return copy
