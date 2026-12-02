"""the inference helper: a stronger machine (the laptop) that checks clips for the dashboard server

    helper/setup.sh      once: its own venv (gpu onnxruntime), the yolo11x model, ollama + the vlm
    ./run.sh helper      start it by hand when you want it. the server notices at its next sync
                         (a minute at most) and sends it the checks from then on

pi-server sends it a clip (POST /api/v1/jobs) and waits for the verdict, within a time budget.
it runs yolo11x on HELPER_FRAMES frames of the clip (24 on the gpu, cheap there), decides
intruder or not the same way the server does, and for an intruder asks a vision language
model (through ollama, describe.py) for one sentence about who's there. what doesn't fit in
the budget is left out: the verdict always comes back in time, sometimes without the sentence.
GET /api/v1/health tells the server it's up and what it runs.

it only listens on this machine's tailscale address (like the server's control side), and
does one check at a time: a second one while it's busy gets a 503, and the server checks
that clip itself.

settings (environment variables, all optional):
    HELPER_NAME    what the server calls it (in verdicts and on the dashboard). default: hostname
    HELPER_PORT    default 5070
    HELPER_MODEL   the detector. default helper/models/yolo11x.onnx (helper/setup.sh makes it)
    HELPER_FRAMES  frames of a clip to check. default 24 with a gpu, 8 without
    HELPER_VLM     ollama model for the descriptions. default qwen3-vl:4b-instruct ("" = none)
    OLLAMA_URL, OLLAMA_BIN   see describe.py
"""

from __future__ import annotations

import base64
import json
import os
import signal
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Protocol

import onnxruntime as ort
from flask import Flask, jsonify, request
from flask.typing import ResponseReturnValue

from describe import Describer
from inference import Analysis, ClipChecker
from tailnet import guard, serve, tailscale_ips

HERE = Path(__file__).resolve().parent
NAME = os.environ.get("HELPER_NAME", socket.gethostname().split(".")[0])
PORT = int(os.environ.get("HELPER_PORT", "5070"))
MODEL = Path(os.environ.get("HELPER_MODEL", str(HERE / "models" / "yolo11x.onnx")))
VLM = os.environ.get("HELPER_VLM", "qwen3-vl:4b-instruct")
FRAMES_GPU, FRAMES_CPU = 24, 8
MARGIN = 0.5 # s kept back from the server's budget, for the answer to get there
VLM_RESERVE = 2.0 # s of the budget kept for the description (when there's a vision model)
MAX_CLIP = 32 * 1024 * 1024


class Analyzer(Protocol):
    device: str
    def analyze(self, clip: Path, pre: float, until: float | None = None) -> Analysis: ...


class Describes(Protocol):
    model: str
    ready: bool
    def describe(self, frame: Any, timeout: float) -> str | None: ...


def create_app(checker: Analyzer, describer: Describes | None, detector_name: str, gpu: bool) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_CLIP
    guard(app, also=("video/mp4",))
    busy = threading.Lock()

    def model() -> str:
        return f"{detector_name} + {describer.model}" if describer is not None and describer.ready else detector_name

    @app.get("/api/v1/health")
    def health() -> ResponseReturnValue:
        return jsonify(ok=True, name=checker.device, model=model(), gpu=gpu,
                       vlm=describer is not None and describer.ready, busy=busy.locked())

    @app.post("/api/v1/jobs")
    def job() -> ResponseReturnValue:
        began = time.monotonic()
        if request.mimetype != "video/mp4":
            return jsonify(error="send the clip as video/mp4"), 415
        try:
            info = json.loads(request.headers.get("X-Job", "{}"))
            pre = max(0.0, float(info.get("pre", 0)))
            budget = float(info.get("budget", 6))
        except (ValueError, TypeError, AttributeError):
            return jsonify(error="X-Job needs pre and budget (numbers)"), 400
        if not busy.acquire(blocking=False):
            return jsonify(error="busy with another check"), 503
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp4") as clip:
                clip.write(request.get_data())
                clip.flush()
                # stop checking frames in time to describe what was found, and answer in budget
                reserve = VLM_RESERVE if describer is not None and describer.ready else 0.0
                try:
                    found = checker.analyze(Path(clip.name), pre, until=began + budget - MARGIN - reserve)
                except OSError as err:
                    return jsonify(error=f"couldn't read the clip ({err})"), 422
            verdict = found.verdict
            verdict["model"] = detector_name
            if verdict["intruder"] and found.best is not None and describer is not None:
                left = budget - MARGIN - (time.monotonic() - began)
                text = describer.describe(found.best, timeout=left)
                if text:
                    verdict["description"] = f"{text} {verdict['description']}"
                    verdict["model"] = model()
            verdict["seconds"] = round(time.monotonic() - began, 2)
            print(f"Helper: {'INTRUDER' if verdict['intruder'] else 'no intruder'} in {verdict['seconds']} s: "
                  f"{verdict['description']}", flush=True)
            photo = base64.b64encode(found.photo).decode() if found.photo else None
            return jsonify(verdict=verdict, photo=photo)
        finally:
            busy.release()

    return app


# `kill` (SIGTERM) should shut down the same way ctrl+c does
def _terminate(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> None:
    signal.signal(signal.SIGTERM, _terminate)
    if not MODEL.is_file():
        raise SystemExit(f"Helper: no model at {MODEL}. run helper/setup.sh first")
    if "CUDAExecutionProvider" in ort.get_available_providers():
        ort.preload_dlls() # the cuda + cudnn libraries pip installed (onnxruntime-gpu[cuda,cudnn])
    checker = ClipChecker(MODEL, 640, gpu=True, device=NAME)
    gpu = checker.detector.gpu # what it really got
    frames = int(os.environ.get("HELPER_FRAMES", str(FRAMES_GPU if gpu else FRAMES_CPU)))
    checker.frames = frames
    print(f"Helper: {NAME}, {MODEL.stem} on the {'gpu' if gpu else 'cpu (no cuda, so fewer frames)'}, "
          f"{frames} frames a clip", flush=True)

    describer = Describer(VLM, log=HERE / "ollama.log") if VLM else None
    if describer is not None:
        describer.start()
    serve(create_app(checker, describer, MODEL.stem, gpu), tailscale_ips, PORT, "helper")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        if describer is not None:
            describer.close()


if __name__ == "__main__":
    main()

