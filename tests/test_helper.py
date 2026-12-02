"""tests for the laptop helper (helper/) and how the server picks where a check runs (server/devices.py)

    python3 -m unittest discover tests      # from the repo root

no gpu or ollama needed: the helper's detector and vision model are fakes, ollama is a small
fake server. the helper itself is the real flask app, on 127.0.0.1.
"""

import json
import socket
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
for folder in ("src", "server", "helper"):
    sys.path.insert(0, str(ROOT / folder))

import numpy as np
from flask import Flask, jsonify, request

import describe
import devices
import helper
import inference
import tailnet
from sync import Sync


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1):
            return True
    except OSError:
        return False


def wait_for(condition: Any, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.02)
    return False


def verdict(intruder: bool, device: str = "test") -> inference.Verdict:
    return {"intruder": intruder, "description": "Person in 20 of 24 frames (best 95%)." if intruder else "Nobody.",
            "model": "fake", "device": device, "frames": 24, "person_frames": 20 if intruder else 0,
            "best": 0.95 if intruder else 0.0, "seconds": 0.0}


class FakeAnalyzer:
    def __init__(self, intruder: bool = True, delay: float = 0.0, device: str = "laptop") -> None:
        self.intruder = intruder
        self.delay = delay
        self.device = device
        self.fail = False

    def analyze(self, clip: Path, pre: float, until: float | None = None) -> inference.Analysis:
        self.until = until
        time.sleep(self.delay)
        if self.fail:
            raise OSError("no frames in the clip")
        best = np.zeros((720, 1280, 3), np.uint8) if self.intruder else None
        return inference.Analysis(verdict(self.intruder, self.device), b"jpg", best)


class FakeDescriber:
    model = "fake-vlm"

    def __init__(self, seconds: float = 0.0) -> None:
        self.ready = True
        self.seconds = seconds   # how long a description takes
        self.timeouts: list[float] = []

    def describe(self, frame: Any, timeout: float) -> str | None:
        self.timeouts.append(timeout)
        if self.seconds > timeout:
            time.sleep(max(0.0, timeout))
            return None
        time.sleep(self.seconds)
        return "A person in a red jacket walking in."


class LocalChecker:
    """the server's own check, faked: it says so in the device."""

    def __init__(self) -> None:
        self.calls = 0

    def check(self, clip: Path, pre: float) -> tuple[inference.Verdict, bytes | None]:
        self.calls += 1
        return verdict(True, "pi-server"), b"local"


def serve_helper(analyzer: FakeAnalyzer, describer: FakeDescriber | None) -> str:
    """the real helper app on 127.0.0.1, returns its url."""
    port = free_port()
    with patch("builtins.print"):
        tailnet.serve(helper.create_app(analyzer, describer, "yolo11x", gpu=True), ["127.0.0.1"], port, "helper")
    url = f"http://127.0.0.1:{port}"
    assert wait_for(lambda: up(f"{url}/api/v1/health"))
    return url


# ---------------------------------------------------------------- the server's side

class DevicesTests(unittest.TestCase):
    def setUp(self) -> None:
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.clip = Path(__file__)   # any file: the fakes don't read it

    def test_parse(self) -> None:
        found = devices.parse_devices(" laptop=http://fedoravon:5070/ ,friend=https://x:1")
        self.assertEqual([(d.name, d.url) for d in found], [("laptop", "http://fedoravon:5070"), ("friend", "https://x:1")])
        self.assertEqual(devices.parse_devices(""), [])
        for bad in ("laptop", "laptop=fedoravon:5070", "=http://x", "server=http://x", "a=http://x,a=http://y"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                devices.parse_devices(bad)

    def test_unknown_setting_means_auto(self) -> None:
        self.assertEqual(devices.Devices("laptop=http://x:1", "nope").setting, "auto")

    def test_health_and_choice(self) -> None:
        url = serve_helper(FakeAnalyzer(), FakeDescriber())
        dead = f"http://127.0.0.1:{free_port()}"
        d = devices.Devices(f"gone={dead},laptop={url}")
        self.assertIsNone(d.choose())                  # nothing checked yet: the server itself
        d.check_health()
        chosen = d.choose()
        assert chosen is not None
        self.assertEqual(chosen.name, "laptop")        # the first one that's up
        self.assertEqual(chosen.model, "yolo11x + fake-vlm")
        self.assertTrue(chosen.gpu)
        view = d.view()
        self.assertEqual(view["next"], "laptop")
        self.assertEqual([x["healthy"] for x in view["devices"]], [False, True])
        self.assertEqual(view["devices"][0]["error"], "not reachable")

    def test_settings(self) -> None:
        url = serve_helper(FakeAnalyzer(), None)
        for setting, expected in (("server", None), ("laptop", "laptop"), ("auto", "laptop")):
            d = devices.Devices(f"laptop={url}", setting)
            d.check_health()
            chosen = d.choose()
            self.assertEqual(chosen.name if chosen else None, expected, setting)
        named = devices.Devices(f"laptop={url},other=http://127.0.0.1:{free_port()}", "other")
        named.check_health()
        self.assertIsNone(named.choose())              # only "other", and it's down: the server itself

    def test_router_uses_the_helper(self) -> None:
        url = serve_helper(FakeAnalyzer(), FakeDescriber())
        d = devices.Devices(f"laptop={url}")
        d.check_health()
        local = LocalChecker()
        result, photo = devices.Router(d, local, budget=3).check(self.clip, 3.0)
        self.assertEqual(result["device"], "laptop")
        self.assertEqual(result["model"], "yolo11x + fake-vlm")
        self.assertTrue(result["description"].startswith("A person in a red jacket"))
        self.assertEqual(photo, b"jpg")
        self.assertEqual(local.calls, 0)

    def test_slow_helper_falls_back_and_counts_as_down(self) -> None:
        analyzer = FakeAnalyzer(delay=2.0)
        url = serve_helper(analyzer, None)
        d = devices.Devices(f"laptop={url}")
        d.check_health()
        local = LocalChecker()
        began = time.monotonic()
        result, _ = devices.Router(d, local, budget=0.5).check(self.clip, 3.0)
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual(result["device"], "pi-server")
        self.assertIsNone(d.choose())                   # down until the next health check...
        self.assertEqual(d.view()["devices"][0]["error"], "ran out of time")
        time.sleep(1.6)                                 # (let the slow check finish, it's busy till then)
        d.check_health()
        self.assertIsNotNone(d.choose())                # ...which finds it up again

    def test_broken_helper_answers_fall_back(self) -> None:
        analyzer = FakeAnalyzer()
        analyzer.fail = True                            # 422 from the helper
        url = serve_helper(analyzer, None)
        port = free_port()
        weird = Flask("weird")                          # answers 200 with nonsense
        weird.add_url_rule("/api/v1/jobs", "jobs", lambda: jsonify(verdict={"intruder": "yes"}), methods=["POST"])
        weird.add_url_rule("/api/v1/health", "health", lambda: jsonify(ok=True))
        with patch("builtins.print"):
            tailnet.serve(weird, ["127.0.0.1"], port, "weird")
        self.assertTrue(wait_for(lambda: up(f"http://127.0.0.1:{port}/api/v1/health")))
        for name, address in (("failing", url), ("weird", f"http://127.0.0.1:{port}")):
            with self.subTest(helper=name):
                d = devices.Devices(f"{name}={address}")
                d.check_health()
                local = LocalChecker()
                result, _ = devices.Router(d, local, budget=3).check(self.clip, 3.0)
                self.assertEqual(result["device"], "pi-server")
                self.assertEqual(local.calls, 1)
                self.assertIsNone(d.choose())

    def test_verdict_from_a_helper_is_checked(self) -> None:
        self.assertEqual(devices.check_verdict(dict(verdict(True)), )["intruder"], True)
        for bad in ([], {"intruder": 1}, {"intruder": True, "frames": "many"}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, TypeError)):
                devices.check_verdict(bad)

    def test_health_checks_happen_at_each_sync(self) -> None:
        calls: list[int] = []
        store = unittest.mock.MagicMock()
        store.link.return_value = (None, "")
        store.pending.return_value = None
        sync = Sync(store, f"http://127.0.0.1:{free_port()}", 60, on_sync=lambda: calls.append(1))
        sync.sync_once()
        sync.sync_once()
        self.assertEqual(len(calls), 2)


# ---------------------------------------------------------------- the helper

class HelperTests(unittest.TestCase):
    def setUp(self) -> None:
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)

    def post(self, client: Any, budget: float = 3.0, body: bytes = b"mp4", kind: str = "video/mp4",
             job: str | None = None) -> Any:
        header = job if job is not None else json.dumps({"pre": 3.0, "budget": budget})
        return client.post("/api/v1/jobs", data=body, content_type=kind, headers={"X-Job": header})

    def test_intruder_gets_a_description(self) -> None:
        client = helper.create_app(FakeAnalyzer(), FakeDescriber(), "yolo11x", gpu=True).test_client()
        answer = self.post(client).get_json()
        self.assertEqual(answer["verdict"]["description"],
                         "A person in a red jacket walking in. Person in 20 of 24 frames (best 95%).")
        self.assertEqual(answer["verdict"]["model"], "yolo11x + fake-vlm")
        self.assertEqual(answer["photo"], "anBn")   # base64 of b"jpg"

    def test_nobody_gets_no_description(self) -> None:
        describer = FakeDescriber()
        client = helper.create_app(FakeAnalyzer(intruder=False), describer, "yolo11x", gpu=True).test_client()
        answer = self.post(client).get_json()
        self.assertEqual(answer["verdict"]["model"], "yolo11x")
        self.assertEqual(describer.timeouts, [])

    def test_description_never_breaks_the_budget(self) -> None:
        describer = FakeDescriber(seconds=5.0)          # far too slow
        client = helper.create_app(FakeAnalyzer(delay=0.3), describer, "yolo11x", gpu=True).test_client()
        began = time.monotonic()
        answer = self.post(client, budget=2.0).get_json()
        self.assertLess(time.monotonic() - began, 2.0 - helper.MARGIN + 0.3)
        self.assertLessEqual(describer.timeouts[0], 2.0 - helper.MARGIN - 0.3 + 0.05)
        self.assertTrue(answer["verdict"]["intruder"])  # the verdict still comes
        self.assertEqual(answer["verdict"]["model"], "yolo11x")

    def test_frames_stop_in_time_for_the_description(self) -> None:
        analyzer = FakeAnalyzer()
        client = helper.create_app(analyzer, FakeDescriber(), "yolo11x", gpu=True).test_client()
        began = time.monotonic()
        self.post(client, budget=5.0)
        assert analyzer.until is not None
        self.assertAlmostEqual(analyzer.until - began, 5.0 - helper.MARGIN - helper.VLM_RESERVE, delta=0.2)
        plain = FakeAnalyzer()
        helper.create_app(plain, None, "yolo11x", gpu=True).test_client().post(
            "/api/v1/jobs", data=b"mp4", content_type="video/mp4", headers={"X-Job": '{"budget": 5}'})
        assert plain.until is not None
        self.assertAlmostEqual(plain.until - time.monotonic(), 5.0 - helper.MARGIN, delta=0.3)   # no vlm, no reserve

    def test_one_check_at_a_time(self) -> None:
        client = helper.create_app(FakeAnalyzer(delay=0.5), None, "yolo11x", gpu=False).test_client()
        codes: list[int] = []
        first = threading.Thread(target=lambda: codes.append(self.post(client).status_code))
        first.start()
        time.sleep(0.1)
        codes.append(self.post(client).status_code)
        first.join()
        self.assertEqual(sorted(codes), [200, 503])

    def test_bad_requests(self) -> None:
        analyzer = FakeAnalyzer()
        client = helper.create_app(analyzer, None, "yolo11x", gpu=False).test_client()
        self.assertEqual(self.post(client, kind="application/octet-stream").status_code, 415)
        self.assertEqual(self.post(client, job="{nope").status_code, 400)
        self.assertEqual(self.post(client, job='{"pre": "x"}').status_code, 400)
        analyzer.fail = True
        self.assertEqual(self.post(client).status_code, 422)
        refused = client.post("/api/v1/jobs", data=b"mp4", content_type="video/mp4",
                              headers={"X-Job": "{}", "Host": "evil.example"})
        self.assertEqual(refused.status_code, 403)

    def test_health(self) -> None:
        client = helper.create_app(FakeAnalyzer(), FakeDescriber(), "yolo11x", gpu=True).test_client()
        self.assertEqual(client.get("/api/v1/health").get_json(),
                         {"ok": True, "name": "laptop", "model": "yolo11x + fake-vlm", "gpu": True, "vlm": True,
                          "busy": False})


# ---------------------------------------------------------------- talking to ollama

class FakeOllama:
    """the three ollama routes the describer uses."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.chats: list[dict[str, Any]] = []
        self.loaded: list[str] = []
        app = Flask("ollama")
        app.get("/api/version")(lambda: jsonify(version="0.0"))

        @app.post("/api/generate")
        def generate() -> Any:
            self.loaded.append(request.get_json()["model"])
            return jsonify(done=True)

        @app.post("/api/chat")
        def chat() -> Any:
            self.chats.append(request.get_json())
            time.sleep(self.delay)
            return jsonify(message={"role": "assistant", "content": "  A tall man in a **grey hoodie**\nopens the door  "})

        self.port = free_port()
        with patch("builtins.print"):
            tailnet.serve(app, ["127.0.0.1"], self.port, "ollama")
        self.url = f"http://127.0.0.1:{self.port}"
        assert wait_for(lambda: up(f"{self.url}/api/version"))


class DescriberTests(unittest.TestCase):
    def setUp(self) -> None:
        quiet = patch("builtins.print")
        quiet.start()
        self.addCleanup(quiet.stop)
        self.frame = np.zeros((720, 1280, 3), np.uint8)

    def test_describes_with_the_image(self) -> None:
        ollama = FakeOllama()
        d = describe.Describer("fake-vlm", url=ollama.url)
        self.assertIsNone(d.describe(self.frame, timeout=1))   # not loaded yet
        d.start()
        self.assertTrue(wait_for(lambda: d.ready))
        self.assertEqual(ollama.loaded, ["fake-vlm"])
        self.assertEqual(d.describe(self.frame, timeout=2), "A tall man in a grey hoodie opens the door.")
        sent = ollama.chats[0]
        self.assertEqual(sent["keep_alive"], -1)
        self.assertEqual(len(sent["messages"][0]["images"]), 1)

    def test_slow_model_is_given_up_on(self) -> None:
        ollama = FakeOllama(delay=2.0)
        d = describe.Describer("fake-vlm", url=ollama.url)
        d.start()
        self.assertTrue(wait_for(lambda: d.ready))
        began = time.monotonic()
        self.assertIsNone(d.describe(self.frame, timeout=0.5))
        self.assertLess(time.monotonic() - began, 1.0)

    def test_no_ollama_means_no_descriptions(self) -> None:
        d = describe.Describer("fake-vlm", url=f"http://127.0.0.1:{free_port()}", ollama_bin="/nonexistent/ollama")
        d.start()
        self.assertTrue(wait_for(lambda: d.error))
        self.assertFalse(d.ready)
        self.assertIn("isn't installed", d.error)
        self.assertIsNone(d.describe(self.frame, timeout=1))

    def test_tidy(self) -> None:
        self.assertEqual(describe.tidy("a b c"), "a b c.")
        self.assertEqual(describe.tidy("Yes!"), "Yes!")
        self.assertIsNone(describe.tidy("   "))
        self.assertEqual(len(describe.tidy("w " * 100).split()), describe.MAX_WORDS)


if __name__ == "__main__":
    unittest.main()
