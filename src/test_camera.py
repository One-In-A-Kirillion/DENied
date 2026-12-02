"""runner for just the camera: turns it on, watches for a person, then saves a clip

(documentation in this file was made with the help of AI)

    cd src
    python3 test_camera.py              # 15 s of watching, then a clip
    python3 test_camera.py --seconds 60

needs a camera + the yolo model. prints when it confirms a person. at the end it saves a
clip (the last few seconds + 4 more) to clips/ and the photo to detection.jpg here
(test_notif.py and test_dashboard.py use it).
"""

import argparse
import time
from pathlib import Path

from camera import Camera


def main() -> None:
    parser = argparse.ArgumentParser(description="the camera on its own")
    parser.add_argument("--seconds", type=float, default=15, help="how long to watch before the clip")
    args = parser.parse_args()

    camera = Camera(
        on_person=lambda: print("PERSON: confirmed someone", flush=True),
        on_error=lambda message: print(f"ERROR: {message}", flush=True),
    )
    try:
        print("Opening the camera...", flush=True)
        camera.start()
        began = time.monotonic()
        while not camera.working and time.monotonic() - began < 10:
            time.sleep(0.2)
        print(f"Watching for {args.seconds:g} s", flush=True)
        end = time.monotonic() + args.seconds
        while time.monotonic() < end:
            camera.watch(fresh=False) # again after each person, so every one gets printed
            time.sleep(0.5)

        print("Recording a clip...", flush=True)
        clip = camera.record(4)
        if clip.wait(10):
            print(f"Saved {clip.path} ({clip.pre:.1f} s from before)")
        else:
            print(f"No clip: {clip.error}")
        photo = camera.photo()
        if photo is not None:
            Path("detection.jpg").write_bytes(photo)
            print("Saved detection.jpg" + (" (a person)" if camera.saw_person(began) else " (nobody seen)"))
    finally:
        camera.stop()


if __name__ == "__main__":
    main()
