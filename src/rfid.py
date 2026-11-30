"""RC522 reader driven directly with GPIO Zero. On the Pi, enable SPI and install:

sudo apt install python3-gpiozero python3-spidev

Wiring (BCM): SDA=GPIO8 (CE0), SCK=GPIO11, MOSI=GPIO10, MISO=GPIO9,
RST=GPIO25, 3.3V and GND. The IRQ pin is not used.
"""

import time
from threading import Event, Lock, Thread, current_thread


# BCM pin numbers. SPI uses bus 0, chip select 0.
DEFAULT_IRQ_PIN = 18
DEFAULT_RESET_PIN = 25
# Add the bytes.fromhex(...) values for cards allowed to trigger the alarm,
# for example: frozenset({bytes.fromhex("DE AD BE EF")})
AUTHORIZED_UIDS = frozenset()
REPEAT_INTERVAL = 0.75
POLL_INTERVAL = 0.1

# MFRC522 registers (from the chip's datasheet)
COMMAND_REG = 0x01
COM_IRQ_REG = 0x04
ERROR_REG = 0x06
FIFO_DATA_REG = 0x09
FIFO_LEVEL_REG = 0x0A
BIT_FRAMING_REG = 0x0D
COLL_REG = 0x0E
MODE_REG = 0x11
TX_CONTROL_REG = 0x14
TX_ASK_REG = 0x15
T_MODE_REG = 0x2A
T_PRESCALER_REG = 0x2B
T_RELOAD_HIGH_REG = 0x2C
T_RELOAD_LOW_REG = 0x2D
VERSION_REG = 0x37

# Chip commands
IDLE = 0x00
TRANSCEIVE = 0x0C
SOFT_RESET = 0x0F

# Card commands
REQUEST_A = 0x26
CASCADE_LEVELS = (0x93, 0x95, 0x97)
CASCADE_TAG = 0x88


def crc_a(data):
    """The two checksum bytes that ISO 14443-A cards expect."""
    crc = 0x6363
    for byte in data:
        byte ^= crc & 0xFF
        byte = (byte ^ (byte << 4)) & 0xFF
        crc = (crc >> 8) ^ (byte << 8) ^ (byte << 3) ^ (byte >> 4)
    return [crc & 0xFF, crc >> 8]


def _open_hardware(reset_pin):
    """Create the GPIO Zero devices. Imported here so this file loads off the Pi."""
    from gpiozero import DigitalOutputDevice, SPIDevice

    class SPIBus(SPIDevice):
        def transfer(self, data):
            return self._spi.transfer(data)

    spi = SPIBus(port=0, device=0)
    try:
        reset = DigitalOutputDevice(reset_pin, initial_value=True)
    except Exception:
        spi.close()
        raise
    return spi, reset


class MFRC522:
    """Just enough of the RC522 chip to read card UIDs."""

    def __init__(self, reset_pin):
        self._spi, self._reset = _open_hardware(reset_pin)
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _write(self, register, *values):
        self._spi.transfer([(register << 1) & 0x7E, *values])

    def _read(self, register):
        return self._spi.transfer([((register << 1) & 0x7E) | 0x80, 0])[1]

    def _initialize(self):
        time.sleep(0.05)
        self._write(COMMAND_REG, SOFT_RESET)
        time.sleep(0.05)
        if self._read(VERSION_REG) in (0x00, 0xFF):
            raise RuntimeError("No RC522 found. Check the wiring and that SPI is enabled.")
        # Give up on a card reply after about 25 ms.
        self._write(T_MODE_REG, 0x80)
        self._write(T_PRESCALER_REG, 0xA9)
        self._write(T_RELOAD_HIGH_REG, 0x03)
        self._write(T_RELOAD_LOW_REG, 0xE8)
        self._write(TX_ASK_REG, 0x40)
        self._write(MODE_REG, 0x3D)
        self._write(COLL_REG, 0x80)
        self._write(TX_CONTROL_REG, self._read(TX_CONTROL_REG) | 0x03)  # antenna on

    def _transceive(self, data, last_bits=0):
        """Send bytes to a card. Return its reply, or None if there was no clean reply."""
        self._write(COMMAND_REG, IDLE)
        self._write(COM_IRQ_REG, 0x7F)      # clear old interrupt flags
        self._write(FIFO_LEVEL_REG, 0x80)   # empty the buffer
        self._write(FIFO_DATA_REG, *data)
        self._write(COMMAND_REG, TRANSCEIVE)
        self._write(BIT_FRAMING_REG, 0x80 | last_bits)  # start sending

        deadline = time.monotonic() + 0.05
        try:
            while True:
                flags = self._read(COM_IRQ_REG)
                if flags & 0x30:            # reply received
                    break
                if flags & 0x01 or time.monotonic() >= deadline:
                    return None
        finally:
            self._write(BIT_FRAMING_REG, last_bits)

        if self._read(ERROR_REG) & 0x1B:    # overflow, collision, parity or protocol
            return None
        return [self._read(FIFO_DATA_REG) for _ in range(self._read(FIFO_LEVEL_REG))]

    def read_uid(self):
        """Return the UID of a card on the reader as bytes, or None."""
        if self._transceive([REQUEST_A], last_bits=7) is None:
            return None

        uid = []
        for level in CASCADE_LEVELS:
            part = self._transceive([level, 0x20])
            if part is None or len(part) != 5:
                return None
            if part[0] ^ part[1] ^ part[2] ^ part[3] != part[4]:
                return None

            # Select this part to learn whether the UID continues.
            select = [level, 0x70, *part]
            reply = self._transceive(select + crc_a(select))
            if reply is None or len(reply) != 3 or crc_a(reply[:1]) != reply[1:]:
                return None

            if not reply[0] & 0x04:         # UID is complete
                return bytes(uid + part[:4])
            if part[0] != CASCADE_TAG:
                return None
            uid += part[1:4]
        return None

    def close(self):
        try:
            self._reset.off()               # powers the chip down
        finally:
            self._reset.close()
            self._spi.close()


class RFIDReader:
    """Use read_blocking() for raw UIDs, or on_scan(uid) for authorized scans."""

    def __init__(self, irq_pin=DEFAULT_IRQ_PIN, reset_pin=DEFAULT_RESET_PIN, *,
                 on_scan, authorized_uids=None):
        from pirc522 import RFID as RC522

        self.on_scan = on_scan
        self.authorized_uids = frozenset(
            AUTHORIZED_UIDS if authorized_uids is None else authorized_uids
        )
        self._closed = Event()
        self._io_lock = Lock()
        self._worker = None
        self._last_uid = None
        self._last_seen = 0.0
        self._reader = MFRC522(reset_pin)

        if self.on_scan is not None:
            self._worker = Thread(target=self._listen, name="rfid", daemon=True)
            try:
                self._worker.start()
            except RuntimeError:
                self._reader.close()
                raise

    def _next_uid(self):
        while not self._closed.is_set():
            with self._io_lock:
                if self._closed.is_set():
                    break
                uid = self._reader.read_uid()
            if uid is not None:
                now = time.monotonic()
                repeated = uid == self._last_uid and now - self._last_seen < REPEAT_INTERVAL
                self._last_uid, self._last_seen = uid, now
                if not repeated:
                    return uid
            self._closed.wait(POLL_INTERVAL)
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
                    self.on_scan(uid)
            except Exception as err:
                print(f"RFID: read failed ({err}). Retrying in 1 s.")
                self._closed.wait(1.0)

    def cleanup(self):
        if self._closed.is_set():
            return
        self._closed.set()
        if self._worker is not None and self._worker is not current_thread():
            self._worker.join()
        with self._io_lock:
            self._reader.close()


RFID = RFIDReader


def main():
    parser = argparse.ArgumentParser(description="Print UIDs from an RC522 reader.")
    parser.add_argument("--reset-pin", type=int, default=DEFAULT_RESET_PIN, help="BCM GPIO")
    args = parser.parse_args()

    reader = RFIDReader(reset_pin=args.reset_pin)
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
