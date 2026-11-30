"""RC522 reader. On the Pi, enable SPI and install the GPIO Zero driver:

python3 -m pip install git+https://github.com/hoffie/pi-rc522-gpiozero.git@1dc878c8a3d6f32ad6601877b00e7316d72811d1
"""

import argparse
import time
from contextlib import ExitStack
from threading import Event, Lock, Thread, current_thread


# BCM pin numbers. SPI uses bus 0, chip select 0.
DEFAULT_IRQ_PIN = 18
DEFAULT_RESET_PIN = 25
# Add the bytes.fromhex(...) values for cards allowed to trigger the alarm.
AUTHORIZED_UIDS = frozenset({bytes.fromhex("LE VI HE LO")})  # your UID here
REPEAT_INTERVAL = 0.75


class RFIDReader:
    """Use read_blocking() for raw UIDs, or on_scanned(uid) for authorized scans."""

    def __init__(self, irq_pin=DEFAULT_IRQ_PIN, reset_pin=DEFAULT_RESET_PIN, *,
                 on_scanned=None, authorized_uids=None):
        from pirc522 import RFID as RC522

        self.on_scanned = on_scanned
        self.authorized_uids = frozenset(
            AUTHORIZED_UIDS if authorized_uids is None else authorized_uids
        )
        self._closed = Event()
        self._io_lock = Lock()
        self._worker = None
        self._last_uid = None
        self._last_seen = 0.0

        self._reader = RC522(pin_irq=irq_pin, pin_rst=reset_pin, pin_mode="BCM")
        with ExitStack() as resources:
            resources.callback(self._reader.spi.close)
            resources.callback(self._reader.output_rst.close)
            resources.callback(self._reader.input_irq.close)
            resources.callback(self._reader.cleanup)

            # With GPIO Zero's pull-up, activation is the IRQ's falling edge.
            self._reader.irq = Event()
            self._reader.input_irq.when_deactivated = None
            self._reader.input_irq.when_activated = self._reader.irq_callback
            self._resources = resources.pop_all()

        if self.on_scanned is not None:
            self._worker = Thread(target=self._listen, name="rfid", daemon=True)
            try:
                self._worker.start()
            except RuntimeError:
                self._resources.close()
                raise

    def _next_uid(self):
        while not self._closed.is_set():
            with self._io_lock:
                if self._closed.is_set():
                    break
                self._reader.wait_for_tag(timeout=0.2)
                raw_uid = self._reader.read_id()
                if raw_uid is None:
                    continue
                uid = bytes(raw_uid)
                now = time.monotonic()
                repeated = uid == self._last_uid and now - self._last_seen < REPEAT_INTERVAL
                self._last_uid, self._last_seen = uid, now
                if not repeated:
                    return uid
        return None

    def read_blocking(self):
        """Wait for a card and return its UID as bytes, including unregistered cards."""
        if self._worker is not None:
            raise RuntimeError("The scan callback already owns this reader")
        uid = self._next_uid()
        if uid is None:
            raise RuntimeError("RFID reader is closed")
        return uid

    def _listen(self):
        while not self._closed.is_set():
            try:
                uid = self._next_uid()
                if uid is not None and uid in self.authorized_uids:
                    self.on_scanned(uid)
            except Exception as err:
                print(f"RFID: read failed ({err}). Retrying in 1 s.")
                self._closed.wait(1.0)

    def cleanup(self):
        self._closed.set()
        if self._worker is not None and self._worker is not current_thread():
            self._worker.join()
        with self._io_lock:
            self._resources.close()
