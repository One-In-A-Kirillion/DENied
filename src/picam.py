"""Opens the camera for camera.py: the pi camera (ribbon cable) through Picamera2 if
there is one, otherwise a normal webcam through OpenCV.

Both give back the same thing, so camera.py doesn't care which one it got:

    capture = open_capture(0)
    ok, frame = capture.read()   # frame is BGR uint8, (height, width, 3), like OpenCV
    capture.release()

On the laptop picamera2 isn't installed, so it's always the webcam there.
"""

import os
from typing import Protocol

import cv2
import numpy as np
from cv2.typing import MatLike

# libcamera prints a wall of INFO lines every time the camera opens. errors only
os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "ERROR")

try:
    from picamera2 import Picamera2
except ImportError:  # laptop, or picamera2 not installed (apt: python3-picamera2)
    Picamera2 = None

# the pi camera gives frames this size. camera.py resizes to 640x480 anyway, so
# asking for it here means that resize does nothing
PICAM_SIZE = (640, 480)
PICAM_FPS = 30


class Capture(Protocol):
    """The part of cv2.VideoCapture that camera.py uses."""

    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, MatLike]: ...
    def release(self) -> None: ...


class PiCamera:
    """The pi camera, behaving like cv2.VideoCapture."""

    def __init__(self, camera_num: int = 0) -> None:
        assert Picamera2 is not None
        self._camera = Picamera2(camera_num)
        try:
            # libcamera's "RGB888" is stored B, G, R in memory, which is what OpenCV wants.
            # ("BGR888" would be the wrong way round: blue people, worse detections)
            config = self._camera.create_video_configuration(
                main={"size": PICAM_SIZE, "format": "RGB888"},
                controls={"FrameRate": PICAM_FPS},
            )
            self._camera.configure(config)
            self._camera.start()
        except Exception:
            self._camera.close()
            raise
        self._open = True

    def isOpened(self) -> bool:
        return self._open

    def read(self) -> tuple[bool, MatLike]:
        if not self._open:
            return False, np.empty((0, 0, 3), np.uint8)
        try:
            frame = self._camera.capture_array("main")
        except Exception as err:
            print(f"Camera: pi camera read failed ({err})")
            return False, np.empty((0, 0, 3), np.uint8)
        if frame.ndim == 3 and frame.shape[2] == 4:  # XRGB8888, in case the format changes
            frame = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        return True, frame

    def release(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            self._camera.stop()
        finally:
            self._camera.close()


def pi_camera_count() -> int:
    """How many pi cameras libcamera sees (0 on the laptop, or with no ribbon camera)."""
    if Picamera2 is None:
        return 0
    try:
        return len(Picamera2.global_camera_info())
    except Exception:
        return 0


def open_capture(index: int) -> Capture:
    """Pi camera `index` if there is one, otherwise webcam `index` through OpenCV.
    Check isOpened() afterwards, same as with cv2.VideoCapture."""
    if index < pi_camera_count():
        return PiCamera(index)
    return cv2.VideoCapture(index)
