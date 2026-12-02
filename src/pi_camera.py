"""the pi camera side of picam.py (only imported on a pi with a camera, picamera2 is apt-only)

    source = PiSource(0)     # see picam.py for what the methods do

1280x720 at 15 fps goes through the pi 4's hardware h.264 encoder the whole time, and the
last PRE_SECONDS of it stay in memory (ClipBuffer). a 320x180 copy ("lores", also made in
hardware) is what the detector reads.
"""

from __future__ import annotations

import importlib
import threading
from collections import deque
from pathlib import Path
from typing import Any

import cv2
from cv2.typing import MatLike
from picamera2 import Picamera2
from picamera2.encoders import H264Encoder
from picamera2.outputs import Output, PyavOutput

from picam import FPS, MAIN_SIZE, PRE_SECONDS, SMALL_SIZE

BITRATE = 3_000_000 # about 1.4 MB for a 7 s clip

# PyavOutput imports av the first time a clip starts, which took 0.5 s. now instead
importlib.import_module("av")


class ClipBuffer(Output):
    """picamera2 output that keeps the last `seconds` of encoded video (always starting at a
    keyframe), and on start_clip() writes that and then the live video into an mp4.

    picamera2's own CircularOutput2 only writes a frame once it's `seconds` old, so a clip
    couldn't be closed until `seconds` after its end. this one is ready right away."""

    def __init__(self, seconds: float) -> None:
        super().__init__()
        self.needs_add_stream = True
        self.seconds = seconds
        self._lock = threading.Lock() # the encoder's thread calls outputframe
        self._frames: deque[tuple[bytes, bool, int]] = deque() # (frame, keyframe, timestamp µs)
        self._streams: list[tuple[Any, tuple[Any, ...], dict[str, Any]]] = []
        self._clip: Any = None # the PyavOutput being written
        self._offset = 0

    def _add_stream(self, encoder_stream: Any, *args: Any, **kwargs: Any) -> None:
        self._streams.append((encoder_stream, args, kwargs))

    def outputframe(self, frame: bytes, keyframe: bool = True, timestamp: int | None = None,
                    packet: Any = None, audio: bool = False) -> None:
        if timestamp is None or audio:
            return
        with self._lock:
            self._frames.append((frame, keyframe, timestamp))
            # drop the front while a later keyframe is still old enough to start the buffer
            limit = timestamp - self.seconds * 1_000_000
            while True:
                start = next((i for i, f in enumerate(self._frames) if i > 0 and f[1] and f[2] <= limit), None)
                if start is None:
                    break
                for _ in range(start):
                    self._frames.popleft()
            if self._clip is not None:
                self._clip.outputframe(frame, keyframe, timestamp - self._offset)

    def start_clip(self, path: Path) -> float:
        clip = PyavOutput(str(path))
        clip.start()
        for stream, args, kwargs in self._streams:
            clip._add_stream(stream, *args, **kwargs) # type: ignore[reportPrivateUsage]
        with self._lock:
            if not self._frames:
                raise RuntimeError("no video yet")
            self._offset = self._frames[0][2]
            for frame, keyframe, timestamp in self._frames:
                clip.outputframe(frame, keyframe, timestamp - self._offset)
            self._clip = clip
            return (self._frames[-1][2] - self._offset) / 1_000_000

    def end_clip(self) -> None:
        with self._lock:
            clip, self._clip = self._clip, None
        if clip is not None:
            clip.stop()


class PiSource:
    def __init__(self, index: int = 0) -> None:
        self.index = index
        self._camera: Picamera2 | None = None
        self._buffer: ClipBuffer | None = None

    def start(self) -> None:
        camera = Picamera2(self.index)
        try:
            config = camera.create_video_configuration(
                main={"size": MAIN_SIZE, "format": "YUV420"},
                lores={"size": SMALL_SIZE, "format": "YUV420"},
                controls={"FrameRate": FPS},
                sensor=_widest_mode(camera),
            )
            camera.configure(config)
            buffer = ClipBuffer(PRE_SECONDS)
            # a keyframe every second, so a clip never starts more than 1 s short. the
            # headers get repeated with each one, so a clip can start at any of them
            camera.start_recording(H264Encoder(bitrate=BITRATE, iperiod=FPS, repeat=True), buffer)
        except Exception:
            camera.close()
            raise
        self._camera, self._buffer = camera, buffer

    def stop(self) -> None:
        camera, self._camera = self._camera, None
        if camera is None:
            return
        try:
            camera.stop_recording()
        finally:
            camera.close()

    def small(self) -> MatLike | None:
        if self._camera is None:
            return None
        return cv2.cvtColor(self._camera.capture_array("lores"), cv2.COLOR_YUV2BGR_I420)

    def big(self) -> MatLike | None:
        if self._camera is None:
            return None
        return cv2.cvtColor(self._camera.capture_array("main"), cv2.COLOR_YUV2BGR_I420)

    def start_clip(self, path: Path) -> float:
        if self._buffer is None:
            raise RuntimeError("camera is off")
        return self._buffer.start_clip(path)

    def end_clip(self) -> None:
        if self._buffer is not None:
            self._buffer.end_clip()


def _widest_mode(camera: Picamera2) -> dict[str, Any]:
    """picamera2 picks 1920x1080 for 720p on the v2 camera, which is cut out of the middle of
    the sensor (about half the room). this takes the mode that sees the most, and of those
    the smallest that's still at least MAIN_SIZE and fast enough."""
    modes: list[dict[str, Any]] = [
        m for m in camera.sensor_modes
        if m["fps"] >= FPS and m["size"][0] >= MAIN_SIZE[0] and m["size"][1] >= MAIN_SIZE[1]
    ]
    if not modes:
        return {}
    best = max(modes, key=lambda m: (m["crop_limits"][2] * m["crop_limits"][3], -m["size"][0]))
    return {"output_size": best["size"], "bit_depth": best["bit_depth"]}
