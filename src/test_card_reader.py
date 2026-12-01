"""runner for just the card reader (no alarm, camera, thermal, dashboard)

(documentation in this file was made with the help of AI)

makes an RFID directly, prints every scan, starts manage mode on demand.

    cd src
    python3 test_card_reader.py                    # press Enter to start manage mode
    python3 test_card_reader.py --button-pin 26    # hold a button on GPIO26 instead
    python3 test_card_reader.py --button-pin 26 --hold 0.5

button: one leg to the pin, other to GND (internal pull-up, no resistor). use a
free pin, 26 or 6 (alarm uses 5, 13, 14, 17, 24, 25, spi, i2c).

same cards.json as the real alarm. ctrl+c to quit.
"""

import argparse
import sys
import threading
import time

from rfid import RFID, MANAGE_TIMEOUT


def stamp(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def show(uid: bytes) -> str:
    return uid.hex(" ").upper()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="try out the card reader without the rest of the alarm")
    parser.add_argument("--button-pin", type=int, default=None, metavar="BCM_PIN",
                        help="BCM pin of a button that starts manage mode (without this, press Enter instead)")
    parser.add_argument("--hold", type=float, default=2.0, metavar="SECONDS",
                        help="how long the button must be held (default 2)")
    args = parser.parse_args(argv)

    card_changed = threading.Event() # manage mode added/removed a card

    def on_add(uid: bytes) -> None:
        card_changed.set()
        stamp(f"ADDED     {show(uid)}")

    def on_remove(uid: bytes) -> None:
        card_changed.set()
        stamp(f"REMOVED   {show(uid)}")

    try:
        rfid = RFID(
            on_accept=lambda uid: stamp(f"ACCEPTED  {show(uid)}"),
            on_reject=lambda uid: stamp(f"REJECTED  {show(uid)} (not on the list)"),
            on_add=on_add,
            on_remove=on_remove,
        )
    except (RuntimeError, OSError) as err:
        sys.exit(f"couldn't start the reader: {err}")

    def trigger(*_: object) -> None:
        card_changed.clear()
        rfid.manage_next_card()
        stamp(f"manage mode ON, scan a card within {MANAGE_TIMEOUT} seconds")

    # announces expiry (nothing else does)
    def watch_window() -> None:
        was_open = False
        while True:
            with rfid.lock:
                is_open = time.monotonic() < rfid._manage_deadline # pyright: ignore[reportPrivateUsage]
            if was_open and not is_open and not card_changed.is_set():
                stamp("manage mode expired, no card scanned")
            was_open = is_open
            time.sleep(0.1)

    button = None
    if args.button_pin is not None:
        # only import with a button, so keyboard mode runs anywhere
        from gpiozero import Button
        button = Button(args.button_pin, hold_time=args.hold)
        button.when_held = trigger
        how = f"hold the button on GPIO{args.button_pin} for {args.hold:g}s"
    else:
        # no button: Enter does the same
        def read_keyboard() -> None:
            for _ in sys.stdin:
                trigger()
        threading.Thread(target=read_keyboard, daemon=True).start()
        how = "press Enter"

    threading.Thread(target=watch_window, daemon=True).start()

    try:
        rfid.start()
        cards = sorted(show(uid) for uid in rfid.allowed_uids)
        stamp(f"reader running. {len(cards)} allowed card(s): {cards or 'none'}")
        stamp(f"to add/remove a card: {how}, then scan it. ctrl+c to quit")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print()
        stamp("shutting down")
    finally:
        rfid.close()
        if button is not None:
            button.close()


if __name__ == "__main__":
    main()
