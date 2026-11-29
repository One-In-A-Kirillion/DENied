"""RC522 RFID reader for the Raspberry Pi."""

import time


class RFIDReader:
    def __init__(self, irq_pin=18, reset_pin=25):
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