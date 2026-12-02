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
