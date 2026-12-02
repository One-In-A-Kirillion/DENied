"""the server's own check of a clip: the bigger yolo (yolo11s at 640 px) on a few of its frames

    checker = ClipChecker()
    verdict, photo = checker.check(path, pre=3.2)   # pre: s of the clip from before the trigger
    found = checker.analyze(path, pre=3.2)          # the same, plus the best frame without boxes

the laptop helper (helper/) uses this too, with yolo11x on the gpu and more frames.

on the pi 5 one frame takes about 0.5 s (yolo11n 0.2 s, yolo11m 1.4 s, measured), so
CHECK_FRAMES frames is about 4 s. the frames are spread out, with most of them after the
trigger, since that's when whoever set it off is in view.

intruder = a person in at least MIN_PERSON_FRAMES of them, or one we're SURE about.
pets (and everything else) are named in the description but never make it an intruder.
"""

from __future__ import annotations

import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

import cv2
from cv2.typing import MatLike

from detect import MODELS, NAMES, PERSON, PETS, Detection, Detector, draw, jpeg

MODEL_PATH = MODELS / "yolo11s.onnx" # exported from yolo11s.pt at 640 px, see README
IMAGE_SIZE = 640
CHECK_FRAMES = 8
BEFORE_TRIGGER = 2 # of those, how many come from before the trigger
MIN_PERSON_FRAMES = 2
SURE = 0.75 # one frame with a person this clear is enough
PET_NAMES = {NAMES[i] for i in PETS}


class Verdict(TypedDict):
    intruder: bool
    description: str
    model: str # "yolo11s"
    device: str # "pi-server"
    frames: int # frames checked
    person_frames: int # of those, with a person
    best: float # most confident person, 0 if none
    seconds: float # how long the check took


@dataclass
class Analysis:
    verdict: Verdict
    photo: bytes | None # the best frame as a JPEG, with boxes
    best: MatLike | None # the best frame with a person, without boxes (what the helper's vlm looks at)


class ClipChecker:
    def __init__(self, model_path: Path = MODEL_PATH, size: int = IMAGE_SIZE, frames: int = CHECK_FRAMES,
                 gpu: bool = False, device: str | None = None) -> None:
        self.detector = Detector(model_path, size, gpu=gpu)
        self.frames = frames
        self.device = device or socket.gethostname()

    def check(self, clip: Path, pre: float) -> tuple[Verdict, bytes | None]:
        """the verdict, and a photo (the best frame, with boxes). OSError if the clip can't be read."""
        found = self.analyze(clip, pre)
        return found.verdict, found.photo

    def analyze(self, clip: Path, pre: float, until: float | None = None) -> Analysis:
        """until: time.monotonic() to stop by. frames not checked by then are skipped (the
        verdict counts what was checked), so a slow machine still answers in time."""
        began = time.monotonic()
        # about a quarter of them from before the trigger (2 of 8, 6 of 24)
        frames = read_frames(clip, pre, self.frames, max(1, round(self.frames * BEFORE_TRIGGER / CHECK_FRAMES)))
        if not frames:
            raise OSError("no frames in the clip")

        best_people: tuple[float, MatLike, list[Detection]] | None = None
        best_other: tuple[float, MatLike, list[Detection]] | None = None
        person_frames = 0
        seen: dict[str, int] = {} # other things -> how many frames
        checked = 0
        for frame in frames:
            if until is not None and checked and time.monotonic() >= until:
                break
            checked += 1
            found = self.detector.detect(frame)
            people = [d for d in found if d.cls == PERSON]
            if people:
                person_frames += 1
                if best_people is None or people[0].score > best_people[0]:
                    best_people = (people[0].score, frame, found)
            elif found and (best_other is None or found[0].score > best_other[0]):
                best_other = (found[0].score, frame, found)
            for name in {d.name for d in found if d.cls != PERSON}:
                seen[name] = seen.get(name, 0) + 1

        best = best_people[0] if best_people else 0.0
        intruder = person_frames >= MIN_PERSON_FRAMES or best >= SURE
        pets = sorted(name for name in seen if name in PET_NAMES)
        frames = frames[:checked]
        if intruder:
            description = f"Person in {person_frames} of {len(frames)} frames (best {best:.0%})."
            if pets:
                description += f" Also a {' and a '.join(pets)}."
        elif best_people:
            description = f"Maybe a person in 1 of {len(frames)} frames ({best:.0%}), not enough to call it."
        elif pets:
            description = f"No person, only a {' and a '.join(pets)}."
        else:
            description = f"Nobody in {len(frames)} frames."

        shown = best_people or best_other
        photo = jpeg(draw(shown[1], shown[2])) if shown else jpeg(frames[len(frames) // 2])
        verdict: Verdict = {
            "intruder": intruder,
            "description": description,
            "model": self.detector.name,
            "device": self.device,
            "frames": len(frames),
            "person_frames": person_frames,
            "best": round(best, 3),
            "seconds": round(time.monotonic() - began, 2),
        }
        return Analysis(verdict, photo, best_people[1] if best_people else None)


def read_frames(clip: Path, pre: float, count: int = CHECK_FRAMES, before: int = BEFORE_TRIGGER) -> list[MatLike]:
    """`count` frames from the clip: `before` spread over the part before the trigger, the rest after it."""
    capture = cv2.VideoCapture(str(clip))
    try:
        if not capture.isOpened():
            raise OSError(f"can't open {clip.name}")
        fps = capture.get(cv2.CAP_PROP_FPS) or 15.0
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        if total <= 0:
            raise OSError(f"{clip.name} has no frames")
        trigger = min(total - 1, max(0, round(pre * fps)))
        before = min(before, trigger)
        wanted = set(_spread(0, trigger, before)) | set(_spread(trigger, total, count - before))
        # read straight through: seeking in h.264 is slow and not exact. decoding a 7 s
        # clip on the pi 5 is well under a second
        frames: list[MatLike] = []
        for index in range(total):
            if index in wanted:
                ok, frame = capture.read()
                if ok:
                    frames.append(frame)
            elif not capture.grab():
                break
        return frames
    finally:
        capture.release()


def _spread(start: int, end: int, count: int) -> list[int]:
    """`count` frame numbers evenly spread over start..end-1."""
    if count <= 0 or end <= start:
        return []
    step = (end - start) / count
    return [start + int(step * i + step / 2) for i in range(count)]

