"""RC522 RFID reader for the Raspberry Pi."""

import argparse
import time


DEFAULT_IRQ_PIN = 18
DEFAULT_RESET_PIN = 25


class RFIDReader:
    def __init__(self, irq_pin=DEFAULT_IRQ_PIN, reset_pin=DEFAULT_RESET_PIN):
        from RPi import GPIO
        from pirc522 import RFID

        self._reader = RFID(pin_irq=irq_pin, pin_rst=reset_pin, pin_mode=GPIO.BCM)
        self._last_uid = None
        self._last_seen = 0.0

    def read_blocking(self):
        """Wait for the RC522 IRQ and return the next card UID as bytes."""
        while True:
            self._reader.wait_for_tag()
            uid = self._read_uid()
            if uid is None:
                continue

            now = time.monotonic()
            repeated = uid == self._last_uid and now - self._last_seen < 0.75
            self._last_uid = uid
            self._last_seen = now
            if not repeated:
                return uid

    def cleanup(self):
        self._reader.cleanup()

    def _read_uid(self):
        # Current pirc522 supports both 4-byte and 7-byte UIDs.
        if hasattr(self._reader, "read_id"):
            uid = self._reader.read_id()
            return None if uid is None else bytes(uid)

        # Older versions return one cascade level and its checksum via anticoll.
        error, _ = self._reader.request()
        if error:
            return None
        error, uid = self._reader.anticoll()
        if error:
            return None
        if uid[0] == 0x88:
            print("This card needs a pirc522 version with read_id().", flush=True)
            return None
        return bytes(uid[:4])


def main():
    parser = argparse.ArgumentParser(description="Print UIDs from an RC522 reader.")
    parser.add_argument("--irq-pin", type=int, default=DEFAULT_IRQ_PIN, help="BCM GPIO")
    parser.add_argument("--reset-pin", type=int, default=DEFAULT_RESET_PIN, help="BCM GPIO")
    args = parser.parse_args()

    reader = RFIDReader(irq_pin=args.irq_pin, reset_pin=args.reset_pin)
    try:
        print("Waiting for a card. Press Ctrl+C to stop.", flush=True)
        while True:
            uid = reader.read_blocking()
            print(f"Card UID: {uid.hex(' ').upper()}", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        reader.cleanup()


if __name__ == "__main__":
    main()
