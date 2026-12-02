"""tests for the dashboard server (server/) and the alarm's side of it (src/link.py, src/tailnet.py)

    python3 -m unittest discover tests      # from the repo root

no tailscale or pis needed: the end-to-end ones run both sides on 127.0.0.1.
"""

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "server"))

import elevate
import elevations
import link
import store
import sync
import tailnet
import web


def wait_for(condition: Any, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def get(url: str, timeout: float = 5) -> Any:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


def state(version: int = 1, boot: str = "b1", name: str = "ARMED") -> dict[str, Any]:
    return {"boot": boot, "version": version, "state": name, "time": time.time(),
            "log": [{"time": 1.0, "message": "Card accepted (DE AD)", "kind": "info", "ok": True}]}


class TempDir(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.file = self.dir / "server.json"


# ---------------------------------------------------------------- store

class StoreTests(TempDir):
    def test_newest_state_wins(self) -> None:
        s = store.Store(self.file)
        self.assertTrue(s.offer_state(state(5)))
        self.assertFalse(s.offer_state(state(4)))   # a late, older push
        self.assertFalse(s.offer_state(state(5)))
        self.assertTrue(s.offer_state(state(6, name="DISARMED")))
        self.assertEqual(s.view(True)["alarm"]["state"], "DISARMED")

    def test_restarted_alarm_counts_as_newer(self) -> None:
        s = store.Store(self.file)
        s.offer_state(state(57, boot="old"))
        self.assertTrue(s.offer_state(state(1, boot="new")))
        self.assertEqual(s.view(True)["alarm"]["version"], 1)

    def test_bad_states_are_refused(self) -> None:
        s = store.Store(self.file)
        for bad in ([], {"version": 1, "state": "X"}, {"boot": "b", "version": True, "state": "X"},
                    {"boot": "b", "version": -1, "state": "X"}, {"boot": "b", "version": 1},
                    {"boot": "", "version": 1, "state": "X"}, {"boot": "b", "version": "2", "state": "X"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s.offer_state(bad)   # type: ignore[arg-type]
        self.assertIsNone(s.view(True)["alarm"])

    def test_public_view_has_no_log_or_commands(self) -> None:
        s = store.Store(self.file)
        s.offer_state(state(3))
        s.add_command("arm")
        public = s.view(False)
        self.assertEqual(set(public["alarm"]), {"state", "version", "time"})
        self.assertNotIn("commands", public)
        self.assertNotIn("DE AD", json.dumps(public))
        self.assertIn("DE AD", json.dumps(s.view(True)))

    def test_new_command_replaces_the_pending_one(self) -> None:
        s = store.Store(self.file)
        first = s.add_command("arm")
        second = s.add_command("disarm")
        pending = s.pending()
        assert pending is not None
        self.assertEqual(pending["id"], second["id"])
        statuses = {c["id"]: c["status"] for c in s.view(True)["commands"]}
        self.assertEqual(statuses, {first["id"]: "superseded", second["id"]: "pending"})

    def test_old_commands_expire(self) -> None:
        s = store.Store(self.file)
        command = s.add_command("disarm")
        with patch.object(store.time, "time", return_value=command["created"] + store.COMMAND_TTL + 1):
            self.assertIsNone(s.pending())
        self.assertEqual(s.view(True)["commands"][0]["status"], "expired")

    def test_finish_only_touches_pending(self) -> None:
        s = store.Store(self.file)
        old = s.add_command("arm")
        s.add_command("disarm")
        s.finish(old["id"], "done")   # a late ack for one that was already replaced
        self.assertEqual(s.view(True)["commands"][1]["status"], "superseded")

    def test_bad_action(self) -> None:
        with self.assertRaises(ValueError):
            store.Store(self.file).add_command("explode")

    def test_kept_across_restarts(self) -> None:
        s = store.Store(self.file)
        s.offer_state(state(9))
        command = s.add_command("arm")
        again = store.Store(self.file)
        self.assertEqual(again.view(True)["alarm"]["version"], 9)
        pending = again.pending()
        assert pending is not None
        self.assertEqual(pending["id"], command["id"])
        self.assertIsNone(again.link()[0])   # reachable isn't remembered: unknown until tried

    def test_bad_file_is_kept_aside(self) -> None:
        self.file.write_text('{"alarm": ')
        with patch("builtins.print"):
            s = store.Store(self.file)
        self.assertIsNone(s.view(True)["alarm"])
        self.assertEqual((self.dir / "server.json.bad").read_text(), '{"alarm": ')

    def test_last_contact_is_kept_across_restarts(self) -> None:
        s = store.Store(self.file)
        s.reached(True)
        seen = s.view(True)["last_seen"]
        self.assertIsNotNone(seen)
        self.assertEqual(store.Store(self.file).view(True)["last_seen"], seen)

    def test_only_recent_finished_commands_are_kept(self) -> None:
        s = store.Store(self.file)
        for _ in range(store.RECENT_COMMANDS + 5):
            s.add_command("arm")
        commands = s.view(True)["commands"]
        self.assertEqual(len(commands), store.RECENT_COMMANDS + 1)   # + the pending one
        self.assertEqual(commands[0]["status"], "pending")

    def test_failed_save_keeps_working(self) -> None:
        s = store.Store(self.dir / "missing" / "server.json")   # folder isn't there
        with patch("builtins.print"):
            self.assertTrue(s.offer_state(state(1)))
        self.assertEqual(s.view(True)["alarm"]["version"], 1)


# ---------------------------------------------------------------- web

class WebTests(TempDir):
    def setUp(self) -> None:
        super().setUp()
        self.page = self.dir / "page"
        self.page.mkdir()
        (self.page / "index.html").write_text("<p>one</p>")
        (self.page / "app.js").write_text("// js")
        self.store = store.Store(self.file)
        self.sync = MagicMock()
        self.public = web.create_app(self.store, self.sync, self.page, control=False).test_client()
        self.control = web.create_app(self.store, self.sync, self.page, control=True).test_client()

    def test_public_side_refuses_everything_that_changes_something(self) -> None:
        for path, body in (("/api/v1/commands", {"action": "disarm"}), ("/api/v1/state", state(99)),
                           ("/api/v1/commands/pending", None)):
            with self.subTest(path=path):
                response = self.public.post(path, json=body)
                self.assertIn(response.status_code, (404, 405))
        self.assertEqual(self.public.get("/api/v1/commands/pending").status_code, 404)
        self.assertIsNone(self.store.pending())
        self.assertIsNone(self.store.view(True)["alarm"])
        self.sync.poke.assert_not_called()

    def test_public_state_is_read_only_view(self) -> None:
        self.store.offer_state(state(2))
        data = self.public.get("/api/v1/state").get_json()
        self.assertFalse(data["control"])
        self.assertEqual(data["alarm"]["state"], "ARMED")
        self.assertNotIn("log", data["alarm"])

    def test_command_is_queued_and_pushed_in_the_background(self) -> None:
        response = self.control.post("/api/v1/commands", json={"action": "arm"})
        self.assertEqual(response.status_code, 202)
        self.sync.poke.assert_called_once()
        pending = self.control.get("/api/v1/commands/pending").get_json()
        self.assertEqual([c["action"] for c in pending], ["arm"])
        self.assertTrue(self.control.get("/api/v1/state").get_json()["control"])

    def test_bad_commands(self) -> None:
        self.assertEqual(self.control.post("/api/v1/commands", json={"action": "nope"}).status_code, 400)
        self.assertEqual(self.control.post("/api/v1/commands", json=["arm"]).status_code, 400)
        self.assertEqual(self.control.post("/api/v1/commands", data="action=arm",
                                           content_type="application/x-www-form-urlencoded").status_code, 415)
        self.assertIsNone(self.store.pending())

    def test_other_sites_are_refused(self) -> None:
        for headers in ({"Origin": "http://evil.example"}, {"Origin": "null"}, {"Host": "evil.example:5055"}):
            with self.subTest(headers=headers):
                response = self.control.post("/api/v1/commands", json={"action": "disarm"}, headers=headers)
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.control.get("/", headers={"Host": "rebind.evil.example"}).status_code, 403)
        self.assertIsNone(self.store.pending())
        same = {"Host": "pi-server:5055", "Origin": "http://pi-server:5055"}
        self.assertEqual(self.control.post("/api/v1/commands", json={"action": "arm"}, headers=same).status_code, 202)

    def test_alarm_pushes_state(self) -> None:
        response = self.control.post("/api/v1/state", json=state(4))
        self.assertEqual(response.get_json(), {"ok": True, "kept": True})
        self.assertEqual(self.control.post("/api/v1/state", json={"state": "X"}).status_code, 400)
        self.assertEqual(self.store.view(True)["alarm"]["version"], 4)
        self.sync.poke.assert_not_called()   # nothing waiting for it

    def test_a_push_from_the_alarm_sends_the_waiting_command(self) -> None:
        self.control.post("/api/v1/commands", json={"action": "arm"})
        self.control.post("/api/v1/state", json=state(1))
        self.assertEqual(self.sync.poke.call_count, 2)

    def test_page_is_read_from_disk_every_time(self) -> None:
        with self.control.get("/") as response:
            self.assertIn(b"one", response.data)
        (self.page / "index.html").write_text("<p>two</p>")
        with self.public.get("/") as response:
            self.assertIn(b"two", response.data)
            self.assertIn("no-cache", response.headers["Cache-Control"])
        with self.public.get("/app.js") as response:
            self.assertEqual(response.status_code, 200)

    def test_nothing_outside_the_page_folder(self) -> None:
        for path in ("/../server.json", "/%2e%2e/server.json", "/..%2fserver.json"):
            with self.subTest(path=path):
                self.assertEqual(self.public.get(path).status_code, 404)

    def test_real_page_files_exist(self) -> None:
        for name in ("index.html", "style.css", "app.js"):
            self.assertTrue((ROOT / "server" / "page" / name).is_file())


# ---------------------------------------------------------------- elevations (the server's checks)

INFO = {"trigger": "thermal", "triggered": 1000.0, "pre": 3.0, "local": False}


class FakeChecker:
    """stands in for inference.ClipChecker. check() waits for `go` (if set) and gives `intruder`."""

    def __init__(self, intruder: bool = True, delay: float = 0.0) -> None:
        self.intruder = intruder
        self.delay = delay
        self.go: threading.Event | None = None
        self.fail = False
        self.checked: list[Path] = []

    def check(self, clip: Path, pre: float) -> tuple[Any, bytes | None]:
        if self.go is not None:
            self.go.wait(5)
        time.sleep(self.delay)
        if self.fail:
            raise OSError("no frames in the clip")
        self.checked.append(clip)
        return {"intruder": self.intruder, "description": "test", "model": "fake", "device": "test",
                "frames": 8, "person_frames": 8 if self.intruder else 0, "best": 0.9, "seconds": 0.0}, b"jpg"


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, message: str, image: bytes | None = None, title: str = "", priority: str = "urgent") -> None:
        self.sent.append((message, priority))


class ElevationTests(TempDir):
    def make(self, checker: FakeChecker | None = None) -> tuple[elevations.Elevations, FakeChecker, FakeNotifier]:
        checker = checker or FakeChecker()
        notifier = FakeNotifier()
        jobs = elevations.Elevations(self.dir / "clips", checker, notifier)
        jobs.start()
        return jobs, checker, notifier

    def done(self, jobs: elevations.Elevations, job_id: str) -> Any:
        self.assertTrue(wait_for(lambda: (jobs.view(job_id) or {}).get("status") in ("done", "failed")))
        return jobs.view(job_id)

    def test_intruder_is_notified_once_by_the_server(self) -> None:
        jobs, _, notifier = self.make()
        job = self.done(jobs, jobs.add(b"clip", INFO)["id"])
        self.assertEqual(job["claim"], "server")
        self.assertEqual(len(notifier.sent), 1)
        self.assertEqual(notifier.sent[0][1], "urgent")
        granted, after = jobs.claim_fallback(job["id"])   # the alarm, too late
        self.assertFalse(granted)
        self.assertTrue(after["verdict"]["intruder"])      # so it acts on our verdict
        self.assertTrue(jobs.photo_path(job["id"]).is_file())

    def test_nobody_there_means_no_notification(self) -> None:
        jobs, _, notifier = self.make(FakeChecker(intruder=False))
        job = self.done(jobs, jobs.add(b"clip", INFO)["id"])
        self.assertIsNone(job["claim"])
        self.assertEqual(notifier.sent, [])
        granted, after = jobs.claim_fallback(job["id"])
        self.assertFalse(granted)                           # there's a verdict: act on that
        self.assertFalse(after["verdict"]["intruder"])

    def test_alarm_gave_up_first(self) -> None:
        checker = FakeChecker()
        checker.go = threading.Event()
        jobs, _, notifier = self.make(checker)
        job_id = jobs.add(b"clip", INFO)["id"]
        self.assertEqual(jobs.claim_fallback(job_id), (True, jobs.view(job_id)))
        self.assertTrue(jobs.claim_fallback(job_id)[0])     # asking again is fine
        checker.go.set()
        job = self.done(jobs, job_id)
        self.assertTrue(job["late"])
        self.assertEqual(notifier.sent, [])                  # the alarm already notified

    def test_verdict_and_claim_at_the_same_moment(self) -> None:
        # whoever gets the lock first wins, the other one doesn't notify. many times over
        for _ in range(50):
            checker = FakeChecker()
            checker.go = threading.Event()
            jobs, _, notifier = self.make(checker)
            job_id = jobs.add(b"clip", INFO)["id"]
            answers: list[bool] = []
            claimer = threading.Thread(target=lambda: answers.append(jobs.claim_fallback(job_id)[0]))
            checker.go.set()
            claimer.start()
            claimer.join()
            self.done(jobs, job_id)
            server_notified = len(notifier.sent) == 1
            alarm_notifies = answers == [True]
            self.assertNotEqual(server_notified, alarm_notifies, "exactly one of them")

    def test_cancelled_is_never_notified(self) -> None:
        checker = FakeChecker()
        checker.go = threading.Event()
        jobs, _, notifier = self.make(checker)
        first = jobs.add(b"clip", INFO)["id"]     # being checked
        second = jobs.add(b"clip", INFO)["id"]    # waiting its turn
        self.assertTrue(wait_for(lambda: jobs.view(first)["status"] == "checking"))   # type: ignore[index]
        jobs.cancel(first)
        jobs.cancel(second)
        checker.go.set()
        self.done(jobs, first)
        time.sleep(0.1)
        self.assertEqual(notifier.sent, [])
        self.assertEqual(jobs.view(second)["status"], "cancelled")   # never checked at all
        self.assertEqual(len(checker.checked), 1)
        self.assertFalse(jobs.claim_fallback(first)[0])

    def test_failed_check_lets_the_alarm_notify(self) -> None:
        checker = FakeChecker()
        checker.fail = True
        jobs, _, notifier = self.make(checker)
        job = self.done(jobs, jobs.add(b"clip", INFO)["id"])
        self.assertEqual(job["status"], "failed")
        self.assertTrue(jobs.claim_fallback(job["id"])[0])
        self.assertTrue(jobs.claim_fallback("never-heard-of-it")[0])
        self.assertEqual(notifier.sent, [])

    def test_alarm_reports_it_notified(self) -> None:
        checker = FakeChecker()
        checker.go = threading.Event()
        jobs, _, notifier = self.make(checker)
        job_id = jobs.add(b"clip", INFO)["id"]
        jobs.system_notified([job_id])   # it couldn't reach us to ask, and told us later
        checker.go.set()
        self.done(jobs, job_id)
        self.assertEqual(notifier.sent, [])

    def test_kept_across_restarts(self) -> None:
        checker = FakeChecker()
        checker.go = threading.Event()
        jobs, _, _ = self.make(checker)
        done_id = jobs.add(b"clip", INFO)["id"]
        checker.go.set()
        self.done(jobs, done_id)
        checker.go.clear()
        stuck_id = jobs.add(b"clip", INFO)["id"]
        time.sleep(0.1)
        again = elevations.Elevations(self.dir / "clips", FakeChecker(), FakeNotifier())
        self.assertEqual(again.view(done_id)["status"], "done")
        self.assertEqual(again.view(stuck_id)["status"], "failed")   # it was mid-check when we "restarted"
        checker.go.set()
        self.done(jobs, stuck_id)   # let the first one finish before the folder goes

    def test_old_jobs_and_files_go(self) -> None:
        with patch.object(elevations, "KEEP", 3):
            jobs, _, _ = self.make(FakeChecker(intruder=False))
            ids = [jobs.add(b"clip", INFO)["id"] for _ in range(5)]
            self.done(jobs, ids[-1])
        self.assertIsNone(jobs.view(ids[0]))
        self.assertFalse(jobs.clip_path(ids[0]).exists())
        self.assertTrue(jobs.clip_path(ids[-1]).exists())

    def test_info_header(self) -> None:
        self.assertEqual(elevations.check_info({"trigger": "camera", "time": 5, "pre": 2.5, "local": 1}),
                         {"trigger": "camera", "triggered": 5.0, "pre": 2.5, "local": True})
        for bad in ([], {"trigger": "nope"}, {"trigger": "thermal", "pre": "x"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                elevations.check_info(bad)


class ElevationRouteTests(TempDir):
    def setUp(self) -> None:
        super().setUp()
        self.store = store.Store(self.file)
        self.checker = FakeChecker()
        self.notifier = FakeNotifier()
        self.jobs = elevations.Elevations(self.dir / "clips", self.checker, self.notifier)
        self.jobs.start()
        page = ROOT / "server" / "page"
        self.control = web.create_app(self.store, MagicMock(), page, control=True, elevations=self.jobs).test_client()
        self.public = web.create_app(self.store, MagicMock(), page, control=False, elevations=self.jobs).test_client()

    def upload(self, client: Any, body: bytes = b"mp4", info: Any = None, kind: str = "video/mp4") -> Any:
        header = json.dumps(info if info is not None else {"trigger": "thermal", "time": time.time(), "pre": 3})
        return client.post("/api/v1/elevations", data=body, content_type=kind, headers={"X-Elevation": header})

    def test_upload_check_and_files(self) -> None:
        response = self.upload(self.control)
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["id"]
        self.assertTrue(wait_for(lambda: self.control.get(f"/api/v1/elevations/{job_id}").get_json()["verdict"]))
        with self.control.get(f"/api/v1/elevations/{job_id}/photo.jpg") as r:
            self.assertEqual(r.data, b"jpg")
        with self.control.get(f"/api/v1/elevations/{job_id}/clip.mp4") as r:
            self.assertEqual(r.data, b"mp4")
        self.assertEqual(self.control.get("/api/v1/elevations/nope/clip.mp4").status_code, 404)
        self.assertEqual(self.control.get(f"/api/v1/elevations/{job_id}/../server.json").status_code, 404)
        view = self.control.get("/api/v1/state").get_json()
        self.assertEqual(view["elevations"][0]["verdict"]["description"], "test")

    def test_bad_uploads(self) -> None:
        self.assertEqual(self.upload(self.control, kind="application/octet-stream").status_code, 415)
        self.assertEqual(self.upload(self.control, info={"trigger": "x"}).status_code, 400)
        self.assertEqual(self.upload(self.control, body=b"").status_code, 400)
        response = self.control.post("/api/v1/elevations", data=b"mp4", content_type="video/mp4",
                                     headers={"X-Elevation": "{not json"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.upload(self.control, body=b"x" * (web.MAX_CLIP + 1)).status_code, 413)
        self.assertEqual(self.control.post("/api/v1/state", data=b"x" * (web.MAX_BODY + 1),
                                           content_type="application/json").status_code, 413)

    def test_public_side_has_only_the_photo(self) -> None:
        job_id = self.upload(self.control).get_json()["id"]
        self.assertTrue(wait_for(lambda: self.jobs.view(job_id)["verdict"]))   # type: ignore[index]
        self.assertIn(self.upload(self.public).status_code, (404, 405))
        for path in (f"/api/v1/elevations/{job_id}", f"/api/v1/elevations/{job_id}/clip.mp4"):
            self.assertEqual(self.public.get(path).status_code, 404)
        with self.public.get(f"/api/v1/elevations/{job_id}/photo.jpg") as r: # the one thing it does serve
            self.assertEqual(r.data, b"jpg")
        self.assertEqual(self.public.get("/api/v1/elevations/nope/photo.jpg").status_code, 404)
        for action in ("claim-fallback", "cancel"):
            self.assertIn(self.public.post(f"/api/v1/elevations/{job_id}/{action}", json={}).status_code, (404, 405))
        shown = self.public.get("/api/v1/state").get_json()["elevations"][0]
        self.assertEqual(set(shown), {"id", "triggered", "trigger", "status", "intruder"})
        self.assertTrue(shown["intruder"])

    def test_alarm_says_it_notified(self) -> None:
        self.checker.go = threading.Event()
        job_id = self.upload(self.control).get_json()["id"]
        self.control.post("/api/v1/state", json=dict(state(1), notified=[job_id]))
        self.checker.go.set()
        self.assertTrue(wait_for(lambda: self.jobs.view(job_id)["status"] == "done"))   # type: ignore[index]
        self.assertEqual(self.notifier.sent, [])


class CheckTests(TempDir):
    """the alarm's side (elevate.Check) against the real control app, with a fake checker."""

    def setUp(self) -> None:
        super().setUp()
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        for name, value in (("AFTER_TRIGGER", 0.1), ("POLL", 0.05), ("MIN_DEADLINE", 0.2)):
            p = patch.object(elevate, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.checker = FakeChecker()
        self.notifier = FakeNotifier()
        self.jobs = elevations.Elevations(self.dir / "clips", self.checker, self.notifier)
        self.jobs.start()
        app = web.create_app(store.Store(self.file), MagicMock(), ROOT / "server" / "page", control=True,
                             elevations=self.jobs)
        port = free_port()
        tailnet.serve(app, ["127.0.0.1"], port, "control")
        self.url = f"http://127.0.0.1:{port}"
        self.assertTrue(wait_for(lambda: EndToEndTests._up(self.url)))
        self.clip = self.dir / "clip.mp4"
        self.clip.write_bytes(b"pretend mp4")

    def camera(self, person: bool = False, broken: bool = False) -> Any:
        cam = MagicMock()
        clip = MagicMock()
        clip.wait.return_value = not broken
        clip.error = "camera isn't running" if broken else ""
        clip.path, clip.pre = self.clip, 3.0
        cam.record.return_value = clip
        cam.saw_person.return_value = person
        return cam

    def run_check(self, deadline: float = 3.0, url: str = "", **camera: bool) -> tuple[elevate.Check, threading.Event,
                                                                                        threading.Event]:
        done, late = threading.Event(), threading.Event()
        check = elevate.Check(self.camera(**camera), "thermal", on_done=done.set, on_late=late.set,
                              server_url=url or self.url, deadline=deadline)
        check.start()
        return check, done, late

    def test_verdict_in_time(self) -> None:
        check, done, _ = self.run_check()
        self.assertTrue(done.wait(3))
        self.assertTrue(check.result.intruder)
        self.assertFalse(check.result.we_notify)
        self.assertEqual(len(self.notifier.sent), 1)   # the server did

    def test_no_verdict_in_time_then_a_late_one(self) -> None:
        self.checker.delay = 1.0
        check, done, late = self.run_check(deadline=0.4)
        self.assertTrue(done.wait(3))
        self.assertEqual(check.result.claim, "granted")
        self.assertTrue(check.result.we_notify)
        self.assertTrue(late.wait(5))                 # still listening
        self.assertTrue(check.result.late)
        self.assertTrue(check.result.intruder)
        self.assertEqual(self.notifier.sent, [])      # the server didn't: the alarm holds the claim

    def test_deadline_is_never_shorter_than_the_clip(self) -> None:
        check = elevate.Check(self.camera(), "thermal", on_done=lambda: None, deadline=0.05)
        self.assertEqual(check.deadline, elevate.MIN_DEADLINE)

    def test_server_down_answers_fast(self) -> None:
        began = time.monotonic()
        check, done, _ = self.run_check(deadline=20, url=f"http://127.0.0.1:{free_port()}")
        self.assertTrue(done.wait(10))
        self.assertLess(time.monotonic() - began, 5)  # didn't wait out the 20 s
        self.assertEqual(check.result.claim, "unreachable")
        self.assertTrue(check.result.we_notify)
        self.assertIn("couldn't send the clip", check.result.error)

    def test_no_clip(self) -> None:
        check, done, _ = self.run_check(broken=True)
        self.assertTrue(done.wait(10))
        self.assertTrue(check.result.we_notify)
        self.assertIn("no clip", check.result.error)
        self.assertEqual(self.jobs.recent(True), [])  # nothing was sent

    def test_failed_check_doesnt_wait_out_the_deadline(self) -> None:
        self.checker.fail = True
        began = time.monotonic()
        check, done, _ = self.run_check(deadline=20)
        self.assertTrue(done.wait(10))
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(check.result.claim, "granted")
        self.assertIn("couldn't check it", check.result.error)

    def test_cancel_tells_the_server(self) -> None:
        self.checker.go = threading.Event()
        check, done, _ = self.run_check()
        self.assertTrue(wait_for(lambda: check.result.job))
        check.cancel()
        self.assertTrue(wait_for(lambda: self.jobs.view(check.result.job)["claim"] == "cancelled"))   # type: ignore[index]
        self.checker.go.set()
        time.sleep(0.3)
        self.assertFalse(done.is_set())
        self.assertEqual(self.notifier.sent, [])

    def test_deadline_and_verdict_together_send_exactly_one(self) -> None:
        # the deadline lands right around when the verdict does, many times over
        for i in range(20):
            self.checker.delay = 0.15 + (i % 5) * 0.03
            before = len(self.notifier.sent)
            check, done, late = self.run_check(deadline=0.35)
            self.assertTrue(done.wait(5))
            if check.result.we_notify:
                late.wait(3)
            self.assertTrue(wait_for(lambda: self.jobs.view(check.result.job)["status"] == "done"))   # type: ignore[index]
            server = len(self.notifier.sent) - before
            self.assertEqual(server + int(check.result.we_notify), 1, f"round {i}")


# ---------------------------------------------------------------- tailnet

class TailnetTests(unittest.TestCase):
    def test_host_names(self) -> None:
        for host in ("pi-server", "pi-server:5055", "100.71.202.53:5055", "[fd7a:115c:a1e0::1]:5055",
                     "pi-server.tail749c5e.ts.net", "PI-SERVER.tail749c5e.TS.NET:5055", "127.0.0.1"):
            self.assertTrue(tailnet.allowed_host(host), host)
        for host in ("evil.example", "evil.example:5055", "pi-server.evil.example", "ts.net.evil.example", ""):
            self.assertFalse(tailnet.allowed_host(host), host)

    def test_waits_for_the_address_to_exist(self) -> None:
        port = free_port()
        answers: list[list[str]] = [[], [], ["127.0.0.1"]]   # tailscale still starting, twice
        app = web.Flask("t")
        app.get("/")(lambda: "up")
        with patch.object(tailnet, "BIND_RETRY", 0.05), patch("builtins.print"):
            tailnet.serve(app, lambda: answers.pop(0) if len(answers) > 1 else answers[0], port, "t")
            self.assertTrue(wait_for(lambda: self._up(port)))

    def test_retries_a_taken_port(self) -> None:
        taken = socket.socket()
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        app = web.Flask("t")
        app.get("/")(lambda: "up")
        with patch.object(tailnet, "BIND_RETRY", 0.05), patch("builtins.print"):
            tailnet.serve(app, ["127.0.0.1"], port, "t")
            time.sleep(0.3)
            taken.close()
            self.assertTrue(wait_for(lambda: self._up(port)))

    def test_ready_once_every_address_is_served(self) -> None:
        app = web.Flask("t")
        app.get("/")(lambda: "up")
        port = free_port()
        with patch("builtins.print"):
            ready = tailnet.serve(app, ["127.0.0.1", "::1"], port, "t")
            self.assertTrue(ready.wait(5))
        self.assertTrue(self._up(port))

    @staticmethod
    def _up(port: int) -> bool:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1) as r:
                return r.read() == b"up"
        except (urllib.error.URLError, OSError):
            return False


# ---------------------------------------------------------------- link + sync, end to end

class FakeAlarm:
    def __init__(self) -> None:
        self.armed = False
        self.commands: list[str] = []
        self.delay = 0.0
        self.link: link.Link | None = None

    def get_state(self) -> dict[str, Any]:
        time.sleep(self.delay)
        return {"state": "ARMED" if self.armed else "DISARMED"}

    def on_command(self, action: str) -> None:
        time.sleep(self.delay)
        self.commands.append(action)
        self.armed = action == "arm"
        assert self.link is not None
        self.link.changed()


class EndToEndTests(TempDir):
    """the server's control app and sync thread, and a Link with a fake alarm, all on 127.0.0.1."""

    def setUp(self) -> None:
        super().setUp()
        self.server_port = free_port()
        self.link_port = free_port()
        self.store = store.Store(self.file)
        self.sync = sync.Sync(self.store, f"http://127.0.0.1:{self.link_port}", interval=0.5)
        app = web.create_app(self.store, self.sync, ROOT / "server" / "page", control=True)
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        tailnet.serve(app, ["127.0.0.1"], self.server_port, "control")
        self.server = f"http://127.0.0.1:{self.server_port}"
        self.assertTrue(wait_for(lambda: self._up(self.server)))
        self.addCleanup(self.sync.stop)

    @staticmethod
    def _up(url: str) -> bool:
        try:
            get(f"{url}/api/v1/state", timeout=1)
            return True
        except (urllib.error.URLError, OSError):
            return False

    def start_alarm(self, push: bool = True, port: int | None = None) -> tuple[FakeAlarm, link.Link]:
        alarm = FakeAlarm()
        the_link = link.Link(alarm.get_state, alarm.on_command, server_url=self.server if push else None,
                             hosts=["127.0.0.1"], port=port or self.link_port)
        alarm.link = the_link
        the_link.start()
        self.addCleanup(the_link.close)
        self.assertTrue(wait_for(lambda: self._up(f"http://127.0.0.1:{port or self.link_port}")))
        return alarm, the_link

    def command(self, action: str) -> dict[str, Any]:
        request = urllib.request.Request(f"{self.server}/api/v1/commands", data=json.dumps({"action": action}).encode(),
                                         headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 202)
            return json.loads(response.read())

    def alarm_state(self) -> str | None:
        alarm = get(f"{self.server}/api/v1/state")["alarm"]
        return None if alarm is None else alarm["state"]

    def test_state_shows_up_and_a_command_gets_through(self) -> None:
        alarm, _ = self.start_alarm()
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.alarm_state() == "DISARMED"))
        command = self.command("arm")
        self.assertTrue(wait_for(lambda: self.alarm_state() == "ARMED"))
        self.assertEqual(alarm.commands, ["arm"])
        statuses = {c["id"]: c["status"] for c in get(f"{self.server}/api/v1/state")["commands"]}
        self.assertEqual(statuses[command["id"]], "done")
        self.assertTrue(get(f"{self.server}/api/v1/state")["reachable"])

    def test_command_waits_for_an_alarm_that_is_down(self) -> None:
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.store.link()[0] is False))
        self.command("arm")
        time.sleep(1)
        self.assertIsNotNone(self.store.pending())
        alarm, _ = self.start_alarm()   # comes back: the next sync delivers it
        self.assertTrue(wait_for(lambda: alarm.commands == ["arm"]))
        self.assertTrue(wait_for(lambda: self.alarm_state() == "ARMED"))
        self.assertIsNone(self.store.pending())

    def test_alarm_coming_back_gets_the_command_before_the_next_sync(self) -> None:
        self.sync.interval = 60
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.store.link()[0] is False))   # first sync: alarm down
        self.command("arm")
        time.sleep(0.5)
        self.assertIsNotNone(self.store.pending())
        alarm, _ = self.start_alarm()   # pushes its state as it starts
        self.assertTrue(wait_for(lambda: alarm.commands == ["arm"], timeout=3))

    def test_first_push_waits_until_the_alarm_can_take_commands(self) -> None:
        self.sync.interval = 60
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.store.link()[0] is False))
        self.command("disarm")

        def slow_tailscale() -> list[str]:
            time.sleep(0.5)   # asking tailscale for the address takes a moment
            return ["127.0.0.1"]

        alarm = FakeAlarm()
        the_link = link.Link(alarm.get_state, alarm.on_command, server_url=self.server, hosts=[], port=self.link_port)
        alarm.link = the_link
        self.addCleanup(the_link.close)
        with patch.object(link, "tailscale_ips", slow_tailscale):
            the_link.start()
            self.assertTrue(wait_for(lambda: alarm.commands == ["disarm"], timeout=3))

    def test_looks_again_soon_while_the_alarm_is_unreachable(self) -> None:
        self.sync.interval = 60
        with patch.object(sync, "RETRY_INTERVAL", 0.3):
            self.sync.start()
            self.assertTrue(wait_for(lambda: self.store.link()[0] is False))   # at boot, alarm not there yet
            self.start_alarm(push=False)   # nothing pushed: only a sync can find it
            self.assertTrue(wait_for(lambda: self.alarm_state() == "DISARMED", timeout=3))
            self.assertTrue(self.store.link()[0])

    def test_sync_catches_a_change_that_was_never_pushed(self) -> None:
        alarm, the_link = self.start_alarm(push=False)
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.alarm_state() == "DISARMED"))
        alarm.armed = True   # a card scan, and the push got lost
        the_link.changed()
        self.assertTrue(wait_for(lambda: self.alarm_state() == "ARMED"))

    def test_a_resent_command_is_only_done_once(self) -> None:
        alarm, _ = self.start_alarm(push=False)
        body = json.dumps({"id": "abc", "action": "arm", "created": time.time()}).encode()
        answers = []
        for _ in range(2):
            request = urllib.request.Request(f"http://127.0.0.1:{self.link_port}/api/v1/commands", data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(request, timeout=5) as response:
                answers.append(json.loads(response.read()))
        self.assertEqual(alarm.commands, ["arm"])
        self.assertEqual([a["repeat"] for a in answers], [False, True])

    def test_a_failed_command_is_retried_for_real(self) -> None:
        alarm, the_link = self.start_alarm(push=False)
        calls: list[str] = []

        def flaky(action: str) -> None:
            calls.append(action)
            if len(calls) == 1:
                raise RuntimeError("queue full")
            alarm.commands.append(action)

        the_link.on_command = flaky
        self.sync.start()
        self.command("disarm")
        self.assertTrue(wait_for(lambda: alarm.commands == ["disarm"]))
        self.assertEqual(calls, ["disarm", "disarm"])

    def test_slow_alarm_does_not_slow_the_dashboard(self) -> None:
        alarm, _ = self.start_alarm(push=False)
        alarm.delay = 4   # every request to the alarm takes 4 s (sync timeout is 5)
        self.sync.start()
        time.sleep(0.3)   # the sync thread is now stuck waiting on the alarm
        began = time.monotonic()
        for _ in range(10):
            get(f"{self.server}/api/v1/state")
        self.command("arm")
        self.assertLess(time.monotonic() - began, 1.0)

    def test_restarted_alarm_replaces_its_old_state(self) -> None:
        alarm, first = self.start_alarm()
        self.sync.start()
        self.assertTrue(wait_for(lambda: self.alarm_state() == "DISARMED"))
        for _ in range(5):
            first.changed()   # version goes up to 6
        self.assertTrue(wait_for(lambda: get(f"{self.server}/api/v1/state")["alarm"]["version"] == 6))
        first.close()
        alarm2, second = self.start_alarm(port=free_port())   # the "rebooted" alarm, version 1 again
        alarm2.armed = True
        second.changed()
        self.assertTrue(wait_for(lambda: get(f"{self.server}/api/v1/state")["alarm"]["boot"] == second.boot))
        self.assertTrue(wait_for(lambda: self.alarm_state() == "ARMED"))


if __name__ == "__main__":
    unittest.main()
