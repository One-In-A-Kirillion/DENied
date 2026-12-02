"""one-sentence descriptions of who's in a frame, from a vision language model through ollama

    describer = Describer("qwen3-vl:4b-instruct")
    describer.start()                           # starts ollama if needed, loads the model (background)
    text = describer.describe(frame, timeout=3)  # "A man in a dark hoodie ..." or None
    describer.close()                           # stops ollama, if we were the ones who started it

ollama (https://ollama.com) runs the model on the gpu and keeps it loaded (keep_alive), so a
description is one short http call to it. it only listens on 127.0.0.1. if it isn't running
already we start `ollama serve` ourselves (from OLLAMA_BIN or the PATH) and stop it on close().

describe() never takes longer than its timeout: a description that's late is dropped, the
verdict goes out without it.
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import cv2
import requests
from cv2.typing import MatLike

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_BIN = os.environ.get("OLLAMA_BIN", "")
IMAGE_WIDTH = 640 # the vlm reads a smaller copy: fewer image tokens, much faster, still enough
MAX_WORDS = 40 # a notification, not an essay
PROMPT = (
    "This is a frame from a home security camera that just saw someone. In one sentence of at most "
    "20 words, describe the person or people: what they look like, what they wear, and what they are "
    "doing. Don't guess who they are. If there's nobody, say so."
)


class Describer:
    def __init__(self, model: str, url: str = OLLAMA_URL, ollama_bin: str = OLLAMA_BIN,
                 log: Path | None = None) -> None:
        self.model = model
        self.url = url.rstrip("/")
        self.ollama_bin = ollama_bin or shutil.which("ollama") or str(Path.home() / ".local/bin/ollama")
        self.log = log
        self.ready = False # the model is loaded and answered once
        self.error = ""
        self._process: subprocess.Popen[bytes] | None = None # an ollama we started

    def start(self) -> None:
        """returns right away. loading the model takes a few seconds the first time."""
        threading.Thread(target=self._start, name="describer", daemon=True).start()

    def _start(self) -> None:
        if not self._up() and not self._launch():
            return
        # an empty request loads the model and keeps it loaded (keep_alive -1)
        try:
            requests.post(f"{self.url}/api/generate", json={"model": self.model, "keep_alive": -1},
                          timeout=300).raise_for_status()
            self.ready, self.error = True, ""
            print(f"Describer: {self.model} loaded")
        except requests.RequestException as err:
            self.error = f"couldn't load {self.model} ({err})"
            print(f"Describer: {self.error}. is it pulled? (ollama pull {self.model})")

    def _up(self) -> bool:
        try:
            return requests.get(f"{self.url}/api/version", timeout=2).ok
        except requests.RequestException:
            return False

    def _launch(self) -> bool:
        if not Path(self.ollama_bin).is_file():
            self.error = "ollama isn't installed (helper/setup.sh installs it)"
            print(f"Describer: {self.error}, so no descriptions")
            return False
        host = self.url.split("://", 1)[-1]
        out = open(self.log, "ab") if self.log else subprocess.DEVNULL
        self._process = subprocess.Popen([self.ollama_bin, "serve"], env={**os.environ, "OLLAMA_HOST": host},
                                         stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        print(f"Describer: started ollama ({self.ollama_bin}) on {host}")
        for _ in range(60):
            if self._up():
                return True
            time.sleep(0.5)
        self.error = "ollama didn't start"
        print(f"Describer: {self.error}")
        return False

    def describe(self, frame: MatLike, timeout: float) -> str | None:
        """one sentence about who's in the frame, or None (not ready, too slow, failed)."""
        if not self.ready or timeout <= 0:
            return None
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (IMAGE_WIDTH, round(h * IMAGE_WIDTH / w))) if w > IMAGE_WIDTH else frame
        ok, data = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            return None
        try:
            response = requests.post(f"{self.url}/api/chat", timeout=timeout, json={
                "model": self.model,
                "messages": [{"role": "user", "content": PROMPT, "images": [base64.b64encode(data.tobytes()).decode()]}],
                "stream": False,
                "keep_alive": -1,
                "options": {"temperature": 0.2, "num_predict": 60},
            })
            response.raise_for_status()
            text = str(response.json()["message"]["content"])
        except requests.Timeout:
            print(f"Describer: no description within {timeout:.1f} s, sending the verdict without one")
            return None
        except (requests.RequestException, ValueError, KeyError) as err:
            print(f"Describer: failed ({err})")
            return None
        return tidy(text)

    def close(self) -> None:
        if self._process is not None:
            self._process.terminate()
            try:
                self._process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._process.kill()
            self._process = None


def tidy(text: str) -> str | None:
    """one line, not too long, ending in a full stop. None if there's nothing."""
    words = " ".join(text.replace("*", "").split()).split(" ")
    if not words or not words[0]:
        return None
    line = " ".join(words[:MAX_WORDS])
    return line if line.endswith((".", "!", "?")) else line + "."
