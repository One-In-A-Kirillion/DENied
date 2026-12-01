"""runner for just the thermal sensor: shows live why it does or doesn't trip

(documentation in this file was made with the help of AI)

    cd src
    python3 test_thermal.py              # 10 s to get out of view, then it watches
    python3 test_thermal.py --delay 1    # same, with another exit delay

a trip needs two things at once, and each line shows both:
    hottest   hottest pixel now, has to get above the limit
    changed   pixels that changed enough over the last few pictures (motion)

ctrl+c to quit. don't run it while the alarm is running (same sensor).
"""

import argparse
import sys
import time
from collections import deque

import thermal
from thermal import Thermal


def stamp(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def changed_pixels(old: list[float], new: list[float]) -> int:
    return sum(1 for a, b in zip(old, new) if abs(b - a) >= thermal.MOTION_THRESHOLD_C)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="try out the thermal sensor without the rest of the alarm")
    parser.add_argument("--delay", type=float, default=10.0, metavar="SECONDS",
                        help="time to get out of view before it starts (default 10)")
    args = parser.parse_args(argv)

    trips: list[float] = []
    try:
        sensor = Thermal(on_trip=lambda: trips.append(time.monotonic()), on_error=lambda _: None)
    except OSError as err:
        sys.exit(f"couldn't talk to the sensor: {err} (check wiring, and that 'i2cdetect -y 1' shows 69)")

    try:
        stamp(f"get out of view, starting in {args.delay:g} s")
        time.sleep(args.delay)
        sensor.activate()
        stamp("watching. it needs about 2 s of stillness first")

        frames: deque[list[float]] = deque(maxlen=thermal.COMPARE_FRAMES_BACK + 1)
        seen = 0
        hottest, most_changed = -1000.0, 0
        next_line = time.monotonic() + 0.5
        while True:
            try:
                frames.append(sensor.read_pixels())
            except OSError as err:
                stamp(f"read failed: {err}")
                time.sleep(1)
                continue
            hottest = max(hottest, max(frames[-1]))
            if len(frames) == frames.maxlen:
                most_changed = max(most_changed, changed_pixels(frames[0], frames[-1]))

            if len(trips) > seen:
                seen = len(trips)
                stamp("*** TRIP ***  (re-arming, like after a false alarm)")
                sensor.deactivate()
                sensor.activate(fresh=False)

            if time.monotonic() >= next_line:
                limit = sensor._limit # pyright: ignore[reportPrivateUsage]
                heat = "no limit yet, waiting for a still room" if limit is None else \
                    f"limit {limit:5.2f} {'HOT ENOUGH' if hottest > limit else 'not hot enough'}"
                motion = "MOTION" if most_changed >= thermal.MIN_PIXELS_CHANGED else "no motion"
                stamp(f"hottest {hottest:5.2f} | {heat} | changed {most_changed:2d} "
                      f"(needs {thermal.MIN_PIXELS_CHANGED}) {motion}")
                hottest, most_changed = -1000.0, 0
                next_line = time.monotonic() + 0.5
            time.sleep(thermal.FRAME_PERIOD_S)
    except KeyboardInterrupt:
        print()
    finally:
        sensor.close()


if __name__ == "__main__":
    main()
