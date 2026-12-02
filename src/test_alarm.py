"""runner for the whole alarm with a pretend thermal sensor: Enter (or kill -USR1) is a thermal trip

    cd src
    python3 test_alarm.py                     # everything real (cards, camera, siren, server link)
                                              # except the thermal sensor
    python3 test_alarm.py --clip person.mp4   # checks send this clip instead of the camera's
    python3 test_alarm.py --clip x.mp4 --saw-person   # and pretend our own camera saw someone

it starts armed. same settings as the real alarm (NTFY_TOPIC, SERVER_URL, VERDICT_DEADLINE ...),
so it really notifies and the siren really goes off. ctrl+c to quit.
"""

import argparse
import shutil
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import alarm
from camera import CLIPS_DIR, Camera, Clip
from link import Link
from states import Event


class FakeThermal:
    """stands in for thermal.Thermal. trip() is a trip, if it's watching."""

    def __init__(self, on_trip: Callable[[], None], **_: Any) -> None:
        self.on_trip = on_trip
        self.active = False

    def activate(self, fresh: bool = True) -> None:
        self.active = True

    def deactivate(self) -> None:
        self.active = False

    def close(self) -> None:
        self.active = False

    def trip(self) -> None:
        if self.active:
            print("(thermal trip)", flush=True)
            self.on_trip()
        else:
            print("(thermal isn't watching right now, ignored)", flush=True)


def clip_camera(path: Path, pre: float, saw_person: bool) -> type[Camera]:
    """a Camera whose clips are a copy of `path` (the first `pre` s count as before the
    trigger), and that maybe always 'saw' someone."""

    class FileCamera(Camera):
        def record(self, after: float) -> Clip:
            clip = Clip(CLIPS_DIR / f"test-{path.name}")
            shutil.copy(path, clip.path)
            clip.pre = pre
            threading.Timer(after, clip.finish).start() # same timing as a real clip
            return clip

        def saw_person(self, since: float) -> bool:
            return saw_person or super().saw_person(since)

    return FileCamera


def main() -> None:
    parser = argparse.ArgumentParser(description="the whole alarm, with a pretend thermal sensor")
    parser.add_argument("--clip", type=Path, help="send this mp4 instead of the camera's clip")
    parser.add_argument("--pre", type=float, default=3.0, help="seconds of --clip from before the trigger")
    parser.add_argument("--saw-person", action="store_true", help="pretend our own camera saw someone")
    args = parser.parse_args()

    alarm.Thermal = FakeThermal # type: ignore[misc, assignment]
    if args.clip is not None:
        alarm.Camera = clip_camera(args.clip.resolve(), args.pre, args.saw_person) # type: ignore[misc]
    elif args.saw_person:
        parser.error("--saw-person only goes with --clip")

    system = alarm.AlarmSystem()
    thermal: FakeThermal = system.thermal # type: ignore[assignment]

    def trip(*_: object) -> None:
        threading.Thread(target=thermal.trip, daemon=True).start()

    def terminate(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGUSR1, trip)
    signal.signal(signal.SIGTERM, terminate)
    try:
        system.link = Link(system.link_state, system.link_command)
        system.link.start()
        system.events.put(Event.DASHBOARD_ARM)
        threading.Thread(target=system.run, name="alarm", daemon=True).start()
        print(f"armed (thermal goes live in {alarm.EXIT_DELAY} s). Enter = thermal trip, ctrl+c = quit", flush=True)
        for _ in sys.stdin:
            trip()
        threading.Event().wait() # stdin closed (running in the background): keep going
    except KeyboardInterrupt:
        pass
    finally:
        if system.link is not None:
            system.link.close()
        system.shutdown()


if __name__ == "__main__":
    main()
