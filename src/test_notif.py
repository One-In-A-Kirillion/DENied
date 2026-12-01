"""runner for just the notifier: sends test notifications

(documentation in this file was made with the help of AI)

    cd src
    export NTFY_TOPIC="your-topic"
    python3 test_notif.py

one plain, then one with a photo if detection.jpg exists (run test_camera.py).
"""

import time

from notif import Notifier


def main() -> None:
    notifier = Notifier()
    notifier.send("Test notification (no image)")
    time.sleep(3)

    try:
        with open("detection.jpg", "rb") as f:  # produced by `python3 test_camera.py`
            notifier.send("Test notification (with image)", f.read())
    except FileNotFoundError:
        print("No detection.jpg found, skipping the image test.")

    time.sleep(5)  # give the daemon threads time to finish
    print(list(notifier.history))


if __name__ == "__main__":
    main()