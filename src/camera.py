"""the alarm's camera: on the whole time the alarm is armed, keeps the last few seconds of
video, and looks for people with the small yolo model (yolo11n at 320 px, fast enough for the pi 4)

    camera = Camera(on_person=..., on_error=...)
    camera.start()             # camera on: video buffer + detector. returns immediately
    camera.watch(fresh=True)   # call on_person() once, when someone is confirmed
    camera.unwatch()
    camera.saw_person(since)   # confirmed someone since then (time.monotonic())? the alarm's own answer
    camera.photo()             # JPEG: the newest confirmed person with boxes, else what it sees now
    clip = camera.record(4)    # mp4 of the last few seconds + 4 more. clip.wait(), then clip.path
    camera.stop()              # camera off

the detector reads small frames at DETECT_FPS. yolo is the slow part (about 150 ms a frame on
the pi 4), so it only runs when something moved (at most every MOVING_CHECK s), or every
IDLE_CHECK s anyway (someone standing very still). FRAMES_TO_CONFIRM checks in a row with a
person = confirmed. with nothing moving the whole camera takes about 21% of one core.

watch(fresh=True), just after arming: whoever armed it may still be in view, so it waits until
it has seen nobody for EMPTY_ROOM s before it starts looking. same idea as the thermal
sensor's quiet look. fresh=False (re-armed after an alert) looks right away.

if the camera can't be opened or stops giving frames it says so once through on_error(message),
and nothing is ever confirmed. no alert comes from a broken camera, the thermal sensor still works.

To try it on its own (needs a camera): python3 test_camera.py
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np
from cv2.typing import MatLike

from detect import MODELS, PERSON, Detection, Detector, draw, jpeg
from picam import Source, open_source

MODEL_PATH = MODELS / "yolo11n.onnx" # exported from yolo11n.pt at 320 px, see README
IMAGE_SIZE = 320 # smaller is faster; larger detects people farther away
CAMERA_INDEX = 0
DETECT_FPS = 5 # small frames looked at per second (most only get the cheap motion check)
IDLE_CHECK = 5.0 # s: run yolo at least this often even with nothing moving. every 2 s cost 50% more cpu
MOVING_CHECK = 0.33 # s: and at most this often while something moves (about 150 ms each on the pi 4)
FRAMES_TO_CONFIRM = 2 # yolo checks in a row with a person before it counts
EMPTY_ROOM = 3.0 # s of nobody before a fresh watch() starts looking
MOTION_PIXELS = 0.004 # fraction of the (tiny) frame that has to change to count as movement
MOTION_LEVEL = 18 # how much (0-255) a pixel has to change
FAILS_BEFORE_REPORT = 10 # bad frames in a row before it's called broken

CLIPS_DIR = Path(__file__).resolve().parent.parent / "clips" # gitignored
KEEP_CLIPS = 20 # the alarm's own copies, in case the server never got them


class Clip:
    """one recording. path is ready once wait() returns True."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.pre = 0.0 # seconds of it from before record() was called
        self.error = ""
        self._done = threading.Event()

    def wait(self, timeout: float | None = None) -> bool:
        """True once the clip is finished and good."""
        return self._done.wait(timeout) and not self.error

    def finish(self, error: str = "") -> None:
        self.error = error
        self._done.set()


class Camera:
    def __init__(
        self,
        on_person: Callable[[], None],
        on_error: Callable[[str], None] | None = None,
        source: Source | None = None,
        detector: Detector | None = None,
    ) -> None:
        self.on_person = on_person
        self.on_error = on_error
        self.detector = detector or Detector(MODEL_PATH, IMAGE_SIZE)
        self._source = source or open_source(CAMERA_INDEX)

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ready = False # frames are flowing
        self._clip: Clip | None = None
        self._watching = False
        self._live = False # watching, and (for a fresh watch) the room has been seen empty
        self._watch_start = 0.0
        self._last_person = -1e9 # last check that saw anyone (monotonic)
        self._seen_at = -1e9 # last confirmed person (monotonic)
        self._photo: bytes | None = None
        self._problem = "" # last reported, so each is said once
        CLIPS_DIR.mkdir(exist_ok=True)

    # ------------------------------------------------------------ what alarm.py calls

    def start(self) -> None:
        """camera on. returns right away (opening it takes about a second)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop,), name="camera", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """camera off. no on_person() after this returns."""
        with self._lock:
            self._stop.set()
            self._watching = False
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)

    def watch(self, fresh: bool) -> None:
        with self._lock:
            self._watching = True
            self._live = not fresh # fresh: wait for an empty room first
            self._watch_start = time.monotonic()

    def unwatch(self) -> None:
        with self._lock:
            self._watching = False

    def saw_person(self, since: float) -> bool:
        with self._lock:
            return self._seen_at >= since

    @property
    def working(self) -> bool:
        with self._lock:
            return self._ready and not self._problem

    def photo(self) -> bytes | None:
        """the newest confirmed person (with boxes) if there is one, otherwise what it sees now."""
        with self._lock:
            if self._photo is not None:
                return self._photo
        try:
            frame = self._source.big() if self._ready else None
        except Exception:
            return None
        return None if frame is None else jpeg(frame)

    def forget_photo(self) -> None:
        """the next photo() shows what's there now. called when a new check starts."""
        with self._lock:
            self._photo = None

    def record(self, after: float) -> Clip:
        """starts a clip: what's buffered (a few seconds) plus `after` more seconds."""
        clip = Clip(CLIPS_DIR / time.strftime("clip-%Y%m%d-%H%M%S.mp4"))
        with self._lock:
            if not self._ready:
                clip.finish("camera isn't running")
                return clip
            if self._clip is not None:
                clip.finish("already recording")
                return clip
            self._clip = clip
        try:
            clip.pre = self._source.start_clip(clip.path)
        except Exception as err:
            with self._lock:
                self._clip = None
            clip.finish(f"couldn't start the clip ({err})")
            return clip
        threading.Thread(target=self._end_clip, args=(clip, after), name="clip", daemon=True).start()
        return clip

    # ------------------------------------------------------------ background

    def _end_clip(self, clip: Clip, after: float) -> None:
        self._stop.wait(after) # camera off early = a shorter clip, still a clip
        error = ""
        try:
            self._source.end_clip()
        except Exception as err:
            error = f"couldn't finish the clip ({err})"
        with self._lock:
            self._clip = None
        if not error and (not clip.path.is_file() or clip.path.stat().st_size == 0):
            error = "the clip came out empty"
        clip.finish(error)
        self._prune()

    def _run(self, stop: threading.Event) -> None:
        try:
            self._source.start()
        except Exception as err:
            self._report(f"Camera could not start ({err})")
            return
        previous: MatLike | None = None
        last_check = 0.0
        in_a_row = 0
        fails = 0
        try:
            while not stop.is_set():
                began = time.monotonic()
                try:
                    frame = self._source.small()
                except Exception as err:
                    frame = None
                    print(f"Camera: frame failed ({err})")
                if frame is None:
                    fails += 1
                    if fails == FAILS_BEFORE_REPORT:
                        self._report("Camera stopped giving frames")
                    stop.wait(0.2)
                    continue
                if fails or not self._ready:
                    fails = 0
                    with self._lock:
                        self._ready = True
                        self._problem = ""

                moved, previous = _moved(previous, frame)
                since = began - last_check
                if (moved and since >= MOVING_CHECK) or since >= IDLE_CHECK:
                    last_check = began
                    people = [d for d in self.detector.detect(frame) if d.cls == PERSON]
                    in_a_row = in_a_row + 1 if people else 0
                    with self._lock:
                        if people:
                            self._last_person = began
                        # a fresh watch goes live on a check that finds nobody, EMPTY_ROOM s
                        # after it started and after the last person it saw
                        elif self._watching and not self._live and \
                                began - max(self._watch_start, self._last_person) >= EMPTY_ROOM:
                            self._live = True
                    if in_a_row >= FRAMES_TO_CONFIRM:
                        self._confirmed(frame, people)
                stop.wait(max(0.0, 1 / DETECT_FPS - (time.monotonic() - began)))
        except Exception as err: # a dead thread would leave the camera on and blind
            self._report(f"Camera crashed ({err})")
        finally:
            with self._lock:
                self._ready = False
            try:
                self._source.end_clip()
                self._source.stop()
            except Exception as err:
                print(f"Camera: couldn't close it ({err})")

    def _confirmed(self, small: MatLike, people: list[Detection]) -> None:
        now = time.monotonic()
        try:
            big = self._source.big()
        except Exception:
            big = None
        frame, scale = (big, big.shape[1] / small.shape[1]) if big is not None else (small, 1.0)
        photo = jpeg(draw(frame, people, scale))
        with self._lock:
            self._seen_at = now
            if photo is not None:
                self._photo = photo
            fire = self._watching and self._live
            if fire:
                self._watching = False # once per watch()
        if fire:
            self.on_person()

    def _report(self, message: str) -> None:
        with self._lock:
            if message == self._problem:
                return
            self._problem = message
        print(message)
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception as err:
                print(f"Camera: on_error failed ({err})")

    def _prune(self) -> None:
        clips = sorted(CLIPS_DIR.glob("clip-*.mp4"))
        for old in clips[:-KEEP_CLIPS]:
            old.unlink(missing_ok=True)


def _moved(previous: MatLike | None, frame: MatLike) -> tuple[bool, MatLike]:
    """cheap motion check on a tiny blurred grey copy. returns (moved, the copy for next time)."""
    tiny = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(frame, (80, 45)), cv2.COLOR_BGR2GRAY), (5, 5), 0)
    if previous is None:
        return False, tiny
    changed = np.count_nonzero(cv2.absdiff(tiny, previous) > MOTION_LEVEL)
    return bool(changed > MOTION_PIXELS * tiny.size), tiny
