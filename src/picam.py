"""the camera for camera.py: the pi camera (ribbon cable) through picamera2 if there is one,
otherwise a normal webcam through opencv. same interface for both:

    source = open_source(0)
    source.start()                  # opens it. slow (about a second), so camera.py does it in its thread
    frame = source.small()          # the next small frame (BGR), for the detector
    photo = source.big()            # a full size frame right now (BGR), for photos
    pre = source.start_clip(path)   # the last PRE_SECONDS of video, then live video, go into path (mp4).
                                    # returns how many seconds came from before the call
    source.end_clip()
    source.stop()

pi camera: 1280x720 at 15 fps goes through the pi 4's hardware h.264 encoder the whole time,
and the last PRE_SECONDS of it stay in memory (ClipBuffer). so a clip starts a few seconds
BEFORE whatever triggered it, at full quality, for almost no cpu (about 12% of one core with
the detector's frames, measured). the detector looks at a 320x180 copy ("lores"), also made
in hardware.

webcam (laptops): frames go into a ring buffer, and a clip is written from it with opencv
(software, mp4v). good enough to try things on a laptop, not what the pi uses.
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Protocol

import cv2
import numpy as np
from cv2.typing import MatLike

# libcamera prints a wall of INFO lines every time the camera opens. errors only
os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "ERROR")

try:
    from picamera2 import Picamera2
except ImportError: # laptop, or picamera2 not installed (apt: python3-picamera2)
    Picamera2 = None

MAIN_SIZE = (1280, 720) # clips (720p, what the server checks)
SMALL_SIZE = (320, 180) # what the detector gets. same shape as MAIN_SIZE, so no stretching
FPS = 15
PRE_SECONDS = 3.0 # video kept from before a trigger

WEBCAM_SIZE = (640, 480)
WEBCAM_FPS = 10


class Source(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def small(self) -> MatLike | None: ...
    def big(self) -> MatLike | None: ...
    def start_clip(self, path: Path) -> float: ...
    def end_clip(self) -> None: ...


# ---------------------------------------------------------------- webcam

class WebcamSource:
    def __init__(self, index: int = 0) -> None:
        self.index = index
        self._capture: cv2.VideoCapture | None = None
        self._lock = threading.Condition()
        self._frames: deque[MatLike] = deque(maxlen=max(1, int(PRE_SECONDS * WEBCAM_FPS)))
        self._count = 0 # frames read so far, so small() can wait for a new one
        self._writer: cv2.VideoWriter | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        capture = cv2.VideoCapture(self.index)
        if not capture.isOpened():
            capture.release()
            raise RuntimeError(f"could not open webcam {self.index}")
        self._capture = capture
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._read, args=(capture, self._stop), name="webcam", daemon=True)
        self._thread.start()

    def _read(self, capture: cv2.VideoCapture, stop: threading.Event) -> None:
        while not stop.is_set():
            began = time.monotonic()
            ok, frame = capture.read()
            if ok:
                frame = cv2.resize(frame, WEBCAM_SIZE)
                with self._lock:
                    self._frames.append(frame)
                    self._count += 1
                    if self._writer is not None:
                        self._writer.write(frame)
                    self._lock.notify_all()
            stop.wait(max(0.0, 1 / WEBCAM_FPS - (time.monotonic() - began)))

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self.end_clip()
        if self._capture is not None:
            self._capture.release()
            self._capture = None

    def small(self) -> MatLike | None:
        with self._lock:
            seen = self._count
            self._lock.wait_for(lambda: self._count != seen, timeout=1)
            return self._frames[-1] if self._frames else None

    def big(self) -> MatLike | None:
        with self._lock:
            return self._frames[-1].copy() if self._frames else None

    def start_clip(self, path: Path) -> float:
        with self._lock:
            if not self._frames:
                raise RuntimeError("no video yet")
            writer = cv2.VideoWriter(str(path), cv2.VideoWriter.fourcc(*"mp4v"), WEBCAM_FPS, WEBCAM_SIZE)
            for frame in self._frames:
                writer.write(frame)
            self._writer = writer
            return len(self._frames) / WEBCAM_FPS

    def end_clip(self) -> None:
        with self._lock:
            writer, self._writer = self._writer, None
        if writer is not None:
            writer.release()


def pi_camera_count() -> int:
    """How many pi cameras libcamera sees (0 on the laptop, or with no ribbon camera)."""
    if Picamera2 is None:
        return 0
    try:
        return len(Picamera2.global_camera_info())
    except Exception:
        return 0


def open_source(index: int = 0) -> Source:
    """pi camera `index` if there is one, otherwise webcam `index`. call start() to open it."""
    if index < pi_camera_count():
        from pi_camera import PiSource # only here: picamera2 only exists on the pi
        return PiSource(index)
    return WebcamSource(index)


def blank(size: tuple[int, int] = SMALL_SIZE) -> MatLike:
    return np.zeros((size[1], size[0], 3), np.uint8)
