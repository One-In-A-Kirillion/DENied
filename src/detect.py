"""yolo object detection (onnxruntime), shared by the alarm's camera and the server's clip check

    detector = Detector(MODEL_PATH, size=320)    # the alarm's small, fast one (pi 4)
    found = detector.detect(frame)               # everything it recognizes, as Detection tuples
    people = [d for d in found if d.cls == PERSON]
    photo = draw(frame, people)                  # a copy with boxes on it

the models are plain ultralytics exports (`yolo export model=yolo11n.pt format=onnx imgsz=320`).
the alarm uses yolo11n at 320 px (fast enough for the pi 4), the server yolo11s at 640 px.
both see the 80 coco classes, so a dog or a cat shows up as what it is, never as a person.
"""

import os
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np
import onnxruntime as ort
from cv2.typing import MatLike

MODELS = Path(__file__).resolve().parent.parent / "camera_detection"
MIN_CONFIDENCE = 0.5 # how sure the model must be
IOU_THRESHOLD = 0.45 # boxes of the same class overlapping more than this are the same thing
# cpu threads for the model. set explicitly: leaving it to onnxruntime was 5x slower on the pi.
# the pi 4 and 5 both have 4 cores
THREADS = max(1, min(4, os.cpu_count() or 1))

PERSON = 0
PETS = (15, 16) # cat, dog. never an intruder
NAMES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard",
    "cell phone", "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
)


class Detection(NamedTuple):
    """one thing found in a frame, in that frame's own pixel coordinates."""
    x1: float
    y1: float
    x2: float
    y2: float
    score: float
    cls: int

    @property
    def name(self) -> str:
        return NAMES[self.cls] if 0 <= self.cls < len(NAMES) else str(self.cls)


class Detector:
    def __init__(self, model_path: Path | str, size: int, threads: int = THREADS,
                 min_confidence: float = MIN_CONFIDENCE, gpu: bool = False) -> None:
        """gpu: use cuda if onnxruntime has it (onnxruntime-gpu, the laptop helper), else the cpu."""
        if not Path(model_path).is_file():
            raise FileNotFoundError(f"Detector: model not found at {model_path}")
        self.size = size
        self.min_confidence = min_confidence
        self.name = Path(model_path).stem # "yolo11n", for verdicts and logs
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads
        options.inter_op_num_threads = 1
        options.log_severity_level = 3 # quiet the thread-affinity chatter on some machines
        # its threads spin (busy-wait) after every run by default. the alarm runs it a few
        # times a minute, so that was most of its cpu: 46% -> 32% of a core on the pi 4
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        providers = ["CPUExecutionProvider"]
        if gpu and "CUDAExecutionProvider" in ort.get_available_providers():
            providers.insert(0, "CUDAExecutionProvider")
        self._session = ort.InferenceSession(str(model_path), options, providers=providers)
        self._input = self._session.get_inputs()[0].name
        # what it really got: cuda falls back to the cpu without saying so if the driver is broken
        self.gpu = self._session.get_providers()[0] == "CUDAExecutionProvider"
        # the first run is slow, so do it now instead of during an intrusion
        self.detect(np.zeros((size, size, 3), dtype=np.uint8))

    def detect(self, frame: MatLike) -> list[Detection]:
        """everything found in one BGR frame, best first."""
        # letterbox: scale the frame to fit `size` without stretching it
        h, w = frame.shape[:2]
        scale = self.size / max(h, w)
        nw, nh = round(w * scale), round(h * scale)
        px, py = (self.size - nw) // 2, (self.size - nh) // 2
        canvas = np.full((self.size, self.size, 3), 114, np.uint8)
        canvas[py:py + nh, px:px + nw] = cv2.resize(frame, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0

        # output is (84, N): centre x, centre y, width, height, then 80 class scores
        out = self._session.run(None, {self._input: blob})[0][0]
        class_scores = out[4:]
        classes = class_scores.argmax(axis=0)
        scores = class_scores.max(axis=0)
        keep = scores >= self.min_confidence
        if not keep.any():
            return []
        cx, cy, bw, bh = out[0][keep], out[1][keep], out[2][keep], out[3][keep]
        kept_scores = scores[keep]
        kept_classes = classes[keep]
        boxes = [[float(x - bw_ / 2), float(y - bh_ / 2), float(bw_), float(bh_)]
                 for x, y, bw_, bh_ in zip(cx, cy, bw, bh)]   # NMSBoxes wants x, y, w, h

        # remove duplicate boxes around the same thing (per class: a person holding a cat is two things)
        chosen = cv2.dnn.NMSBoxesBatched(boxes, kept_scores.tolist(), kept_classes.tolist(),
                                         self.min_confidence, IOU_THRESHOLD)
        found: list[Detection] = []
        for i in (int(j) for j in np.array(chosen).reshape(-1)):
            x, y, bw_, bh_ = boxes[i]
            found.append(Detection(
                (x - px) / scale, (y - py) / scale, (x + bw_ - px) / scale, (y + bh_ - py) / scale,
                float(kept_scores[i]), int(kept_classes[i]),
            ))
        found.sort(key=lambda d: d.score, reverse=True)
        return found


def draw(frame: MatLike, detections: list[Detection], scale: float = 1.0) -> MatLike:
    """a copy of the frame with a box and label on each detection (the photo we send).
    scale: the detections came from a smaller copy of this frame (4 = it was a quarter the width)"""
    img = frame.copy()
    for d in detections:
        x1, y1, x2, y2 = (int(v * scale) for v in (d.x1, d.y1, d.x2, d.y2))
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(img, f"{d.name} {d.score:.2f}", (x1, max(15, y1 - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
    return img


def jpeg(frame: MatLike) -> bytes | None:
    ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return data.tobytes() if ok else None
