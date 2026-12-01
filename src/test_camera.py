"""runner for just the camera: one check, prints the result

(documentation in this file was made with the help of AI)

    cd src
    python3 test_camera.py

needs webcam + yolo model. a confirmed person is saved to detection.jpg here
(test_notif.py and test_dashboard.py use it).
"""

import threading
from pathlib import Path

from camera import Camera, CHECK_DURATION

WEBCAM_OPEN_TIME = 4 # same slack as alarm.py's TIME_FOR_VERIFY


def main() -> None:
    done = threading.Event()

    def report(message: str) -> None:
        print(message)
        done.set()

    camera = Camera(
        on_confirm=lambda: report("CONFIRM: person detected"),
        on_clear=lambda: report("CLEAR: no person detected"),
        on_error=lambda message: report(f"ERROR: {message}"),
    )
    try:
        print("Checking...", flush=True)
        camera.activate()
        if not done.wait(CHECK_DURATION + WEBCAM_OPEN_TIME):
            print("No result")
    finally:
        camera.deactivate()

    image = camera.last_image()
    if image is not None:
        Path("detection.jpg").write_bytes(image)
        print("Saved detection.jpg")


if __name__ == "__main__":
    main()
