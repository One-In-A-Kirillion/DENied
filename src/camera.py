"""Person detection for the alarm, using a webcam and the YOLO11n-pose model.

    camera = Camera(on_confirm=..., on_clear=..., on_error=...)
    camera.activate()     # returns immediately; checks in a background thread
    camera.deactivate()   # stops checking and releases the webcam
    camera.last_image()   # JPEG bytes of the confirmed person, or None

Each activation calls at most one of on_confirm() or on_clear().

If a check can't be done (webcam won't open, too few frames, crash) it never
confirms. It prints the problem and calls on_error(message). No alert.

To try it on its own (needs the webcam): python3 test_camera.py
"""

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

import cv2
import numpy as np
from cv2.typing import MatLike

if TYPE_CHECKING:
    from ultralytics.engine.results import Results # only for type hints (ultralytics loads lazily)


MODEL_PATH = Path(__file__).resolve().parent.parent / "camera_detection" / "yolo11n-pose.pt"
CAMERA_INDEX = 0
MIN_CONFIDENCE = 0.5     # how sure the model must be that it sees a person
FRAMES_TO_CONFIRM = 2    # frames in a row with a person before confirming
CHECK_DURATION = 8.0     # seconds of looking, after the webcam opens (alarm.py builds TIME_FOR_VERIFY from it)
IMAGE_SIZE = 320         # smaller is faster; larger detects people farther away


class Camera:
    def __init__(
        self,
        on_confirm: Callable[[], None],
        on_clear: Callable[[], None],
        index: int = CAMERA_INDEX,
        model_path: Path | str = MODEL_PATH,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        from ultralytics import YOLO

        self.on_confirm = on_confirm
        self.on_clear = on_clear
        self.on_error = on_error # includes message
        self.index = index

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._image: bytes | None = None

        if not Path(model_path).is_file():
            raise FileNotFoundError(f"Camera: model not found at {model_path}")
        self._model = YOLO(str(model_path))
        # The first prediction is slow, so do it now instead of during an intrusion.
        self._detect(np.zeros((480, 640, 3), dtype=np.uint8))

        # Open the webcam once now: this fails early if it is missing, and lets
        # macOS ask for camera permission from the main thread.
        capture = cv2.VideoCapture(index)
        opened = capture.isOpened()
        capture.release()
        if not opened:
            raise RuntimeError(f"Camera: could not open webcam {index}")

    def activate(self) -> None:
        """Start one check in the background."""
        if self._thread is not None and self._thread.is_alive():
            if not self._stop.is_set():
                return  # already checking
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                print("Camera: previous check is still stopping, skipping this one")
                return

        with self._lock:
            self._image = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(self._stop,), name="camera", daemon=True
        )
        self._thread.start()

    def deactivate(self) -> None:
        """Stop checking. No callbacks from this check happen after this returns."""
        with self._lock:
            self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)

    def last_image(self) -> bytes | None:
        """JPEG bytes from the most recent confirmation, kept until the next activate()."""
        with self._lock:
            return self._image

    def _detect(self, frame: MatLike) -> "Results":
        results = cast("list[Results]", self._model(
            frame, imgsz=IMAGE_SIZE, conf=MIN_CONFIDENCE, classes=[0], verbose=False
        ))
        return results[0]

    def _run(self, stop: threading.Event) -> None:
        capture: cv2.VideoCapture | None = None
        try:
            capture = cv2.VideoCapture(self.index)
            if not capture.isOpened():
                self._fail(stop, f"could not open webcam {self.index}")
                return

            deadline = time.monotonic() + CHECK_DURATION
            frames_checked = 0
            frames_in_a_row = 0
            saw_person = False

            while not stop.is_set() and time.monotonic() < deadline:
                ok, frame = capture.read()
                if not ok:
                    stop.wait(0.05)
                    continue

                result = self._detect(cv2.resize(frame, (640, 480)))
                frames_checked += 1

                if result.boxes is None or len(result.boxes) == 0:
                    frames_in_a_row = 0
                    continue

                saw_person = True
                frames_in_a_row += 1
                if frames_in_a_row >= FRAMES_TO_CONFIRM:
                    encoded, jpeg = cv2.imencode(".jpg", result.plot())
                    image = jpeg.tobytes() if encoded else None
                    self._report(stop, self.on_confirm, image)
                    return

            # Only say "clear" if enough frames were checked and none had a person.
            # Otherwise stay quiet and let the alarm's own timeout decide.
            if frames_checked >= FRAMES_TO_CONFIRM and not saw_person:
                self._report(stop, self.on_clear)
            elif frames_checked < FRAMES_TO_CONFIRM:
                # webcam not delivering or model too slow
                self._fail(stop, f"only got {frames_checked} frame(s) in {CHECK_DURATION:.0f}s, "
                                 "so nobody could be verified")
        except Exception as err:
            self._fail(stop, f"check crashed ({err})")
        finally:
            if capture is not None:
                capture.release()

    # check couldn't be done: print + on_error. skipped if stopped. never confirms
    def _fail(self, stop: threading.Event, message: str) -> None:
        with self._lock:
            if stop.is_set():
                return
            print(f"Camera: {message}")
            if self.on_error is None:
                return
            try:
                self.on_error(f"Camera could not verify: {message}")
            except Exception as err:
                print(f"Camera: on_error failed ({err})")

    def _report(self, stop: threading.Event, callback: Callable[[], None], image: bytes | None = None) -> None:
        with self._lock:
            if stop.is_set():
                return
            self._image = image
            callback()
