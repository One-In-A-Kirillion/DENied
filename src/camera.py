"""Person detection for the alarm, using the pi camera (or a webcam, see picam.py) and the YOLO11n detect model (ONNX Runtime).

    camera = Camera(on_confirm=..., on_clear=..., on_error=...)
    camera.activate()     # returns immediately; checks in a background thread
    camera.deactivate()   # stops checking and releases the camera
    camera.last_image()   # JPEG bytes of the confirmed person, or None

Each activation calls at most one of on_confirm(), on_clear() or on_error().

If a check can't be done (camera won't open, too few frames, crash) it never
confirms. It prints the problem and calls on_error(message). No alert.

To try it on its own (needs a camera): python3 test_camera.py
"""

import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort
from cv2.typing import MatLike

from picam import Capture, open_capture

# (x1, y1, x2, y2, score) of one person, in the coordinates of the frame we passed in
Detection = tuple[float, float, float, float, float]

# the exported yolo11n detect model (made from yolo11n.pt at 320px, see README)
MODEL_PATH = Path(__file__).resolve().parent.parent / "camera_detection" / "yolo11n.onnx"
CAMERA_INDEX = 0
MIN_CONFIDENCE = 0.5     # how sure the model must be that it sees a person
IOU_THRESHOLD = 0.45     # boxes overlapping more than this count as the same person
# cpu threads for the model. set explicitly: leaving it to onnxruntime was 5x slower here.
# the pi 4 has 4 cores, so 4 is the max worth using on the pi.
THREADS = max(1, min(4, os.cpu_count() or 1))
FRAMES_TO_CONFIRM = 2    # frames in a row with a person before confirming
CHECK_DURATION = 8.0     # seconds of looking, after the camera opens (alarm.py builds TIME_FOR_VERIFY from it)
IMAGE_SIZE = 320         # smaller is faster; larger detects people farther away


def _draw(frame: MatLike, detections: list[Detection]) -> MatLike:
    """A copy of the frame with a box and score drawn on each person (the photo we send)."""
    img = frame.copy()
    for x1, y1, x2, y2, score in detections:
        cv2.rectangle(img, (int(x1), int(y1)), (int(x2), int(y2)), (0, 255, 0), 2)
        cv2.putText(img, f"person {score:.2f}", (int(x1), max(15, int(y1) - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
    return img


class Camera:
    def __init__(
        self,
        on_confirm: Callable[[], None],
        on_clear: Callable[[], None],
        index: int = CAMERA_INDEX,
        model_path: Path | str = MODEL_PATH,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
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
        options = ort.SessionOptions()
        options.intra_op_num_threads = THREADS
        options.inter_op_num_threads = 1
        options.log_severity_level = 3   # quiet the thread-affinity chatter on some machines
        self._session = ort.InferenceSession(str(model_path), options, providers=["CPUExecutionProvider"])
        self._input = self._session.get_inputs()[0].name
        # The first prediction is slow, so do it now instead of during an intrusion.
        self._detect(np.zeros((480, 640, 3), dtype=np.uint8))

        # Open the camera once now: this fails early if it is missing, and lets
        # macOS ask for camera permission from the main thread.
        # (the pi camera if there is one, otherwise the webcam, see picam.py)
        try:
            capture = open_capture(index)
        except Exception as err:
            raise RuntimeError(f"Camera: could not open camera {index} ({err})") from err
        opened = capture.isOpened()
        capture.release()
        if not opened:
            raise RuntimeError(f"Camera: could not open camera {index}")

    def activate(self) -> None:
        """Start one check in the background."""
        if self._thread is not None and self._thread.is_alive():
            if not self._stop.is_set():
                return  # already checking
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                # fresh Event: the old check's one is set, and _fail() skips stopped checks
                self._fail(threading.Event(), "previous check is still stopping")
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

    def _detect(self, frame: MatLike) -> list[Detection]:
        """Finds the people in one frame. Returns boxes in the frame's own coordinates."""
        # letterbox: scale the frame to fit IMAGE_SIZE without stretching it
        h, w = frame.shape[:2]
        scale = IMAGE_SIZE / max(h, w)
        nw, nh = round(w * scale), round(h * scale)
        px, py = (IMAGE_SIZE - nw) // 2, (IMAGE_SIZE - nh) // 2
        canvas = np.full((IMAGE_SIZE, IMAGE_SIZE, 3), 114, np.uint8)
        canvas[py:py + nh, px:px + nw] = cv2.resize(frame, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0

        # output is (84, N): centre x, centre y, width, height, then 80 class scores.
        # class 0 is person.
        out = self._session.run(None, {self._input: blob})[0][0]
        scores = out[4]
        keep = scores >= MIN_CONFIDENCE
        if not keep.any():
            return []
        cx, cy, bw, bh = out[0][keep], out[1][keep], out[2][keep], out[3][keep]
        kept_scores = scores[keep]
        boxes = [[float(x - bw_ / 2), float(y - bh_ / 2), float(bw_), float(bh_)]
                 for x, y, bw_, bh_ in zip(cx, cy, bw, bh)]   # NMSBoxes wants x, y, w, h

        # remove duplicate boxes around the same person
        chosen = cv2.dnn.NMSBoxes(boxes, kept_scores.tolist(), MIN_CONFIDENCE, IOU_THRESHOLD)
        detections: list[Detection] = []
        for i in (int(j) for j in np.array(chosen).reshape(-1)):
            x, y, bw_, bh_ = boxes[i]
            detections.append((
                (x - px) / scale, (y - py) / scale,
                (x + bw_ - px) / scale, (y + bh_ - py) / scale,
                float(kept_scores[i]),
            ))
        return detections

    def _run(self, stop: threading.Event) -> None:
        capture: Capture | None = None
        try:
            capture = open_capture(self.index)
            if not capture.isOpened():
                self._fail(stop, f"could not open camera {self.index}")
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

                small = cv2.resize(frame, (640, 480))
                detections = self._detect(small)
                frames_checked += 1

                if not detections:
                    frames_in_a_row = 0
                    continue

                saw_person = True
                frames_in_a_row += 1
                if frames_in_a_row >= FRAMES_TO_CONFIRM:
                    encoded, jpeg = cv2.imencode(".jpg", _draw(small, detections))
                    image = jpeg.tobytes() if encoded else None
                    self._report(stop, self.on_confirm, image)
                    return

            # Only say "clear" if enough frames were checked and none had a person.
            # Otherwise stay quiet and let the alarm's own timeout decide.
            if frames_checked >= FRAMES_TO_CONFIRM and not saw_person:
                self._report(stop, self.on_clear)
            elif frames_checked < FRAMES_TO_CONFIRM:
                # camera not delivering or model too slow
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
