"""tests for the camera's detector, the server's clip check, and the pi camera's clip buffer,
with real opencv and numpy

    python3 -m unittest discover tests      # from the repo root

(this file sorts before test_regressions.py on purpose: that one swaps opencv for a mock.)
the ClipBuffer tests only run on a pi with picamera2.
"""

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "server"))

import cv2
import numpy as np

import camera
import inference
from detect import Detection, PERSON

try:
    import pi_camera
except ImportError: # laptop: no picamera2
    pi_camera = None


def wait_for(condition: Any, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


class FakeSource:
    """stands in for picam's sources: blank frames, and a box that moves when `moving` is set."""

    def __init__(self, fail_start: bool = False) -> None:
        self.fail_start = fail_start
        self.moving = False
        self.count = 0
        self.clips: list[Path] = []

    def start(self) -> None:
        if self.fail_start:
            raise RuntimeError("no camera")

    def stop(self) -> None:
        pass

    def small(self) -> Any:
        time.sleep(0.005)
        self.count += 1
        frame = np.zeros((180, 320, 3), np.uint8)
        if self.moving:
            x = (self.count * 20) % 280
            frame[40:140, x:x + 40] = 255
        return frame

    def big(self) -> Any:
        return np.zeros((720, 1280, 3), np.uint8)

    def start_clip(self, path: Path) -> float:
        path.write_bytes(b"not really an mp4")
        self.clips.append(path)
        return 3.0

    def end_clip(self) -> None:
        pass


class FakeDetector:
    def __init__(self) -> None:
        self.people = False
        self.runs = 0

    def detect(self, frame: Any) -> list[Detection]:
        self.runs += 1
        return [Detection(10, 10, 50, 100, 0.9, PERSON)] if self.people else []


class CameraTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("IDLE_CHECK", 0.02), ("MOVING_CHECK", 0.0), ("EMPTY_ROOM", 0.3), ("DETECT_FPS", 100),
                            ("CLIPS_DIR", Path(tmp.name)), ("KEEP_CLIPS", 2)):
            p = patch.object(camera, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.people: list[float] = []
        self.errors: list[str] = []
        self.source = FakeSource()
        self.detector = FakeDetector()

    def make(self, source: FakeSource | None = None) -> camera.Camera:
        cam = camera.Camera(on_person=lambda: self.people.append(time.monotonic()), on_error=self.errors.append,
                            source=source or self.source, detector=self.detector)   # type: ignore[arg-type]
        self.addCleanup(cam.stop)
        cam.start()
        self.assertTrue(wait_for(lambda: cam.working))
        return cam

    def test_fresh_watch_waits_for_an_empty_room(self) -> None:
        cam = self.make()
        self.detector.people = True   # whoever armed it is still in view
        cam.watch(fresh=True)
        time.sleep(0.6)
        self.assertEqual(self.people, [])
        self.detector.people = False   # they left
        time.sleep(0.5)
        self.detector.people = True    # someone comes in
        self.assertTrue(wait_for(lambda: self.people))
        time.sleep(0.2)
        self.assertEqual(len(self.people), 1)   # once per watch()

    def test_rearm_sees_someone_already_there(self) -> None:
        cam = self.make()
        self.detector.people = True
        cam.watch(fresh=False)
        self.assertTrue(wait_for(lambda: self.people, timeout=1))

    def test_not_watching_still_remembers(self) -> None:
        cam = self.make()
        began = time.monotonic()
        self.detector.people = True
        self.assertTrue(wait_for(lambda: cam.saw_person(began)))
        self.assertEqual(self.people, [])   # nobody asked
        self.assertIsNotNone(cam.photo())
        cam.unwatch()
        self.assertFalse(cam.saw_person(time.monotonic() + 1))

    def test_yolo_only_runs_on_movement_or_now_and_then(self) -> None:
        with patch.object(camera, "IDLE_CHECK", 10.0):
            self.make()
            time.sleep(0.3)
            idle = self.detector.runs
            self.source.moving = True
            time.sleep(0.3)
        self.assertLessEqual(idle, 1)
        self.assertGreater(self.detector.runs, idle + 5)

    def test_broken_camera_says_so_once(self) -> None:
        cam = camera.Camera(on_person=lambda: None, on_error=self.errors.append,
                            source=FakeSource(fail_start=True), detector=self.detector)   # type: ignore[arg-type]
        cam.start()
        self.assertTrue(wait_for(lambda: self.errors))
        cam.start()
        time.sleep(0.1)
        self.assertEqual(len(self.errors), 1)
        self.assertFalse(cam.working)
        clip = cam.record(0.1)
        self.assertFalse(clip.wait(1))
        self.assertIn("isn't running", clip.error)

    def test_clips_and_old_ones_are_pruned(self) -> None:
        cam = self.make()
        for _ in range(3):
            clip = cam.record(0.05)
            self.assertTrue(clip.wait(2), clip.error)
            self.assertEqual(clip.pre, 3.0)
            time.sleep(1.1)   # clip names are per second
        self.assertEqual(len(list(camera.CLIPS_DIR.glob("clip-*.mp4"))), 2)

    def test_one_clip_at_a_time(self) -> None:
        cam = self.make()
        first = cam.record(0.3)
        second = cam.record(0.1)
        self.assertFalse(second.wait(1))
        self.assertIn("already recording", second.error)
        self.assertTrue(first.wait(2))

    def test_motion_check(self) -> None:
        still = np.full((180, 320, 3), 80, np.uint8)
        _, previous = camera._moved(None, still)
        noise = np.indices(still.shape).sum(axis=0) % 13 - 6   # -6..6 all over, like sensor noise
        noisy = (still.astype(int) + noise).astype(np.uint8)
        self.assertFalse(camera._moved(previous, noisy)[0])   # sensor noise isn't movement
        moved = still.copy()
        moved[40:140, 100:140] = 255
        self.assertTrue(camera._moved(previous, moved)[0])


# ---------------------------------------------------------------- the server's check

def write_clip(path: Path, frames: int = 105, fps: int = 15) -> None:
    """frame i is a flat grey of brightness i*2, so a frame says where it came from."""
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*"mp4v"), fps, (320, 180))
    for i in range(frames):
        writer.write(np.full((180, 320, 3), i * 2, np.uint8))
    writer.release()


class ClipCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.clip = Path(tmp.name) / "clip.mp4"
        write_clip(self.clip)

    def test_frames_mostly_after_the_trigger(self) -> None:
        frames = inference.read_frames(self.clip, pre=3.0)   # trigger = frame 45
        index = [round(float(f.mean()) / 2) for f in frames]
        self.assertEqual(len(frames), inference.CHECK_FRAMES)
        self.assertEqual(sum(i < 45 for i in index), inference.BEFORE_TRIGGER)
        self.assertEqual(index, sorted(index))
        self.assertGreater(max(index), 95)   # reaches the end of the clip

    def test_short_or_broken_clips(self) -> None:
        write_clip(self.clip, frames=3)
        self.assertEqual(len(inference.read_frames(self.clip, pre=3.0)), 3)
        broken = self.clip.with_name("broken.mp4")
        broken.write_bytes(b"nope")
        with self.assertRaises(OSError):
            inference.read_frames(broken, pre=1)

    def verdict(self, found: dict[int, list[Detection]]) -> inference.Verdict:
        """runs the check with a detector that finds `found[i]` in the i-th frame it's shown."""
        shown = [0]

        class Fake:
            name = "fake"

            def detect(self, frame: Any) -> list[Detection]:
                shown[0] += 1
                return found.get(shown[0] - 1, [])

        checker = inference.ClipChecker.__new__(inference.ClipChecker)
        checker.detector = Fake()   # type: ignore[assignment]
        checker.device = "test"
        checker.frames = inference.CHECK_FRAMES
        verdict, photo = checker.check(self.clip, pre=3.0)
        self.assertIsNotNone(photo)
        return verdict

    def test_slow_detector_stops_in_time(self) -> None:
        class Slow:
            name = "slow"

            def __init__(self) -> None:
                self.runs = 0

            def detect(self, frame: Any) -> list[Detection]:
                self.runs += 1
                time.sleep(0.1)
                return [Detection(0, 0, 10, 10, 0.9, PERSON)]

        checker = inference.ClipChecker.__new__(inference.ClipChecker)
        checker.detector = Slow()   # type: ignore[assignment]
        checker.device, checker.frames = "test", inference.CHECK_FRAMES
        began = time.monotonic()
        found = checker.analyze(self.clip, pre=3.0, until=began + 0.25)
        self.assertLess(time.monotonic() - began, 0.5)
        self.assertEqual(found.verdict["frames"], checker.detector.runs)   # counts what was checked
        self.assertLess(found.verdict["frames"], inference.CHECK_FRAMES)
        self.assertTrue(found.verdict["intruder"])
        self.assertIn(f"of {found.verdict['frames']} frames", found.verdict["description"])

    def test_verdict_rules(self) -> None:
        person = lambda score: Detection(0, 0, 10, 10, score, PERSON)   # noqa: E731
        dog = Detection(0, 0, 10, 10, 0.9, 16)
        self.assertTrue(self.verdict({2: [person(0.6)], 5: [person(0.55)]})["intruder"])   # two frames
        one = self.verdict({4: [person(0.6)]})
        self.assertFalse(one["intruder"])                                                    # one unsure frame
        self.assertIn("Maybe", one["description"])
        self.assertTrue(self.verdict({4: [person(0.8)]})["intruder"])                        # one clear one
        pet = self.verdict({i: [dog] for i in range(8)})
        self.assertFalse(pet["intruder"])                                                    # pets never
        self.assertEqual(pet["description"], "No person, only a dog.")
        both = self.verdict({1: [person(0.9), dog], 2: [person(0.9)]})
        self.assertTrue(both["intruder"])
        self.assertIn("Also a dog", both["description"])
        self.assertEqual(self.verdict({})["description"], "Nobody in 8 frames.")


# ---------------------------------------------------------------- the pi camera's clip buffer

@unittest.skipIf(pi_camera is None, "needs picamera2 (on the pi)")
class ClipBufferTests(unittest.TestCase):
    class FakeOutput:
        def __init__(self, name: str) -> None:
            self.frames: list[tuple[bool, int]] = []
            self.stopped = False

        def start(self) -> None:
            pass

        def _add_stream(self, *_: Any, **__: Any) -> None:
            pass

        def outputframe(self, frame: bytes, keyframe: bool, timestamp: int) -> None:
            self.frames.append((keyframe, timestamp))

        def stop(self) -> None:
            self.stopped = True

    def feed(self, buffer: Any, start: int, count: int) -> None:
        for i in range(start, start + count):   # 15 fps, keyframe every second
            buffer.outputframe(b"x", i % 15 == 0, i * 1_000_000 // 15)

    def test_clip_has_the_seconds_before_then_live_video(self) -> None:
        assert pi_camera is not None
        made: list[Any] = []
        with patch.object(pi_camera, "PyavOutput", lambda name: made.append(self.FakeOutput(name)) or made[-1]):
            buffer = pi_camera.ClipBuffer(3.0)
            self.feed(buffer, 0, 150)   # 10 s
            pre = buffer.start_clip(Path("x.mp4"))
            self.feed(buffer, 150, 60)  # 4 s more
            buffer.end_clip()
        out = made[0]
        self.assertTrue(out.stopped)
        self.assertTrue(out.frames[0][0])               # starts at a keyframe
        self.assertEqual(out.frames[0][1], 0)           # with its time moved to 0
        self.assertGreaterEqual(pre, 3.0 - 1 / 15)
        self.assertLess(pre, 4.0)                        # at most a second extra (keyframe spacing)
        self.assertEqual(len(out.frames), round(pre * 15) + 1 + 60)
        stamps = [t for _, t in out.frames]
        self.assertEqual(stamps, sorted(stamps))

    def test_no_writes_after_the_clip_ends(self) -> None:
        assert pi_camera is not None
        made: list[Any] = []
        with patch.object(pi_camera, "PyavOutput", lambda name: made.append(self.FakeOutput(name)) or made[-1]):
            buffer = pi_camera.ClipBuffer(1.0)
            self.feed(buffer, 0, 30)
            buffer.start_clip(Path("x.mp4"))
            buffer.end_clip()
            count = len(made[0].frames)
            self.feed(buffer, 30, 30)
        self.assertEqual(len(made[0].frames), count)

    def test_buffer_stays_small(self) -> None:
        assert pi_camera is not None
        buffer = pi_camera.ClipBuffer(3.0)
        threads = [threading.Thread(target=self.feed, args=(buffer, 0, 1500))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(len(buffer._frames), 4 * 15 + 1)


if __name__ == "__main__":
    unittest.main()
