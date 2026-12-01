import json
import threading
import time
from enum import Enum, auto
from functools import reduce
from operator import xor
from pathlib import Path

import spidev
from gpiozero import OutputDevice, Button

# uids saved as hex strings, ex: ["deadbeef"]
CARDS_FILE = Path(__file__).resolve().parent / "cards.json"

BUS = 0
DEVICE = 0

SPI_SPEED = 1_000_000

RESET_PIN = 25
IRQ_PIN = 22


# TODO: replace cooldown system with proper HALT commands
SCAN_INTERVAL = 0.1
SCAN_COOLDOWN = 0.5 # to prevent repeated scanning of same card
MANAGE_TIMEOUT = 10 # seconds manage mode waits for a card before giving up

# MFRC522 registers (from the chip's datasheet)
COMMAND_REG = 0x01
COM_IEN_REG = 0x02
COM_IRQ_REG = 0x04
ERROR_REG = 0x06
FIFO_DATA_REG = 0x09
FIFO_LEVEL_REG = 0x0A
CONTROL_REG = 0x0C
BIT_FRAMING_REG = 0x0D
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

class TransceiveStatus(Enum):
    OK = auto()
    PENDING = auto()
    TIMEOUT = auto()
    COLLISION = auto()
    ERROR = auto()

def crc_a(data):
    crc = 0x6363
    for byte in data:
        byte ^= crc & 0xFF
        byte = (byte ^ (byte << 4)) & 0xFF
        crc = (crc >> 8) ^ (byte << 8) ^ (byte << 3) ^ (byte >> 4)
    return [crc & 0xFF, crc >> 8]

class RFID:
    def __init__(self, on_accept, on_reject, on_add, on_remove):
        # configuring spi (why doesn't gpiozero handle this)
        self.spi = spidev.SpiDev()
        self.spi.open(BUS, DEVICE)
        self.spi.max_speed_hz = SPI_SPEED  # 1 MB/s max speed
        self.spi.mode = 0
        self.spi.bits_per_word = 8

        self._closed = False
        self._chip_ready = False # true once the chip is initialized
        self._manage_deadline = 0.0 # monotonic time manage mode runs out (0 = off)

        # these exist early so close() works even if we die halfway through init
        self.reset = None
        self.irq = None
        self.stop_event = threading.Event()
        self.bg_thread = None # will contain bg thread later

        try:
            self._setup(on_accept, on_reject, on_add, on_remove)
        except Exception:
            # don't leak the spi/gpio handles if something in here fails
            self.close()
            raise

    def _setup(self, on_accept, on_reject, on_add, on_remove):
        # gpiozero configured pins
        self.reset = OutputDevice(pin=RESET_PIN, active_high=False)
        self.irq = Button(pin=IRQ_PIN)
        self.irq_event = threading.Event()
        self.irq.when_activated = self.irq_event.set

        # other jawns
        self.allowed_uids = self._load_uids()
        # every callback gets the card's uid
        self.on_accept = on_accept # known card, outside manage mode
        self.on_reject = on_reject # unknown card, outside manage mode
        self.on_add = on_add # manage mode: card got added
        self.on_remove = on_remove # manage mode: card got removed
        self.last_uid = None # most recently detected card
        self.last_seen = 0.0 # monotonic timestamp of last detection
        self.lock = threading.RLock() # guards allowed_uids and _manage_deadline

        self._init_chip()

    # first byte is formatted as (W/R)(6 bits of address)(0)
    def _write(self, reg, value):
        address_byte = (reg << 1) & 0x7E # first bit is 0 for write
        self.spi.xfer2([address_byte, value])

    def _read(self, reg):
        address_byte = (reg << 1) & 0x7E | 0x80 # first bit is 1 for read
        ret = self.spi.xfer2([address_byte, 0]) # second byte is dummy byte
        return ret[1] # data is stored in second return byte

    def _set_bits(self, reg, mask):
        old = self._read(reg)
        new = old | mask
        self._write(reg, new)

    def _clear_bits(self, reg, mask):
        old = self._read(reg)
        new = old & (~mask)
        self._write(reg, new)

    def _write_fifo(self, data):
        for byte in data:
            self._write(FIFO_DATA_REG, byte)

    def _read_fifo(self):
        available = self._read(FIFO_LEVEL_REG)
        return [self._read(FIFO_DATA_REG) for byte in range(available)]

    def _field_on(self):
        self._set_bits(TX_CONTROL_REG, 0x03)
    
    def _field_off(self):
        self._clear_bits(TX_CONTROL_REG, 0x03)

    def _init_chip(self):
        # cheeky reset first (active_high is False, so on() pulls RST low = reset)
        assert self.reset is not None
        self.reset.on()
        time.sleep(0.05)
        self.reset.off()
        time.sleep(0.05)

        # double check via software reset
        self._write(COMMAND_REG, SOFT_RESET)
        time.sleep(0.05)

        # a missing/unwired chip reads back all 0s or all 1s
        if self._read(VERSION_REG) in (0x00, 0xFF):
            raise RuntimeError("no RC522 found, check wiring and that spi is enabled")

        # configure internal timer
        self._write(T_MODE_REG, 0x8D)
        self._write(T_PRESCALER_REG, 0x3E)
        self._write(T_RELOAD_HIGH_REG, 0x00)
        self._write(T_RELOAD_LOW_REG, 0x1E)

        # configure radio comms
        self._write(TX_ASK_REG, 0x40)
        self._write(MODE_REG, 0x3D) # sets crc starting val to 0x6363

        # we only care about certain signals:
        # bit 7, 0x80: IRqInv - we need set for default high button (standard)
        # bit 5, 0x20: RxIEn - signals when reader finishes receiving a reply
        # bit 2, 0x02: ErrIEn - signals on error
        # bit 1, 0x01: TimerIEn - signals on hardware timer expire (timeout)
        # 0x80 | 0x20 | 0x02 | 0x01 = 0xA3
        self._write(COM_IEN_REG, 0xA3)
        self._write(COM_IRQ_REG, 0x7F) # clear pending interrupt flags

        self._field_on()
        self._chip_ready = True

    # fortunately the reader handles 90% of rf stuff.
    # we are just telling it what to transmit and receive
    def _begin_transceive(self, data, last_bits=0):
        self._write(COMMAND_REG, IDLE) # enter idle mode
        self._write(COM_IRQ_REG, 0x7F) # clear interrupt flags
        self._write(FIFO_LEVEL_REG, 0x80) # flush FIFO

        self._write_fifo(data) # load outgoing data
        self._write(BIT_FRAMING_REG, last_bits) # specify valid bits num

        self._write(COMMAND_REG, TRANSCEIVE) # issue Transceive
        self._set_bits(BIT_FRAMING_REG, 0x80) # set StartSend bit

    def _read_response(self):
        irq_bits = self._read(COM_IRQ_REG)

        if not (irq_bits & 0x33):
            return TransceiveStatus.PENDING, [], 0

        status = self._check_errors()

        if status != TransceiveStatus.OK:
            return status, [], 0

        # read if successful
        if irq_bits & 0x20:
            data = self._read_fifo()
            last_bits = self._read(CONTROL_REG) & 0x07
            return TransceiveStatus.OK, data, last_bits

        # hardware timer expired
        if irq_bits & 0x01:
            return TransceiveStatus.TIMEOUT, [], 0

        # unexpected smth
        return TransceiveStatus.ERROR, [], 0

    def _transceive(self, data, last_bits=0):
        try:
            self.irq_event.clear()
            self._begin_transceive(data, last_bits)
            if self.irq_event.wait(0.03):
                return self._read_response()
            return TransceiveStatus.TIMEOUT, [], 0
        finally:
            self._end_transceive()

    def _end_transceive(self):
        # clean up, clean up, everybody everywhere
        self._write(COMMAND_REG, 0x00) # stop active command
        self._clear_bits(BIT_FRAMING_REG, 0x80) # clear StartSend
        self._set_bits(CONTROL_REG, 0x80) # stop hardware timer
        self._write(COM_IRQ_REG, 0x7F) # clear interrupt flags
        self._write(FIFO_LEVEL_REG, 0x80) # flush rest of FIFO

    def _check_errors(self):
        error_bits = self._read(ERROR_REG)

        if error_bits & 0xD7:
            return TransceiveStatus.ERROR

        if error_bits & 0x08:
            return TransceiveStatus.COLLISION

        return TransceiveStatus.OK

    # determines if rfid card is present and responsive
    # uses a Request Type A (REQA):
    # - outgoing data: 0x26
    # - 7 last bits
    # - expects two bytes called ATQA back
    # - 0 expected received last bits (aka all)
    def _request(self):
        reqa_data = [REQUEST_A]
        status, response, last_bits = self._transceive(reqa_data, 7)

        return (
            (status == TransceiveStatus.OK)
            and len(response) == 2
            and (last_bits == 0)
        )

    # uids are weird
    # originally they used just a 4-byte protocol
    # but for some reason somebody wanted to up the antic
    # so now there's also a 7-byte protocol
    # which is unecessarily complicated
    # 
    # anyways, this handles both by looping through the cascade levels
    # each level does an anticollision + select:
    # - outgoing data: [level, 0x20]
    # - last bits: 0
    # - expected response: 5 bytes (4 uid bytes + bcc checksum)
    # - expected received last bits: 0
    # if the card says the uid isn't done yet (0x88 cascade tag), go to the next level
    def _read_uid(self):
        uid = []

        # allows for changing the uid based on the level
        for level in CASCADE_LEVELS:
            status, data, last_bits = self._transceive([level, 0x20])
        
            if (
                status is not TransceiveStatus.OK
                or len(data) != 5
                or reduce(xor, data[:-1], 0) != data[-1]
                or last_bits != 0
            ):
                return None

            select = [level, 0x70, *data]
            status, reply, last_bits = self._transceive(select + crc_a(select))
            if (
                status is not TransceiveStatus.OK
                or len(reply) != 3
                or crc_a(reply[:1]) != reply[1:]
            ):
                return None

            if not reply[0] & 0x04: # implies UID is complete
                return bytes(uid + data[:4])

            if data[0] != CASCADE_TAG: # if more levels, should start with 0x88
                return None
            uid += data[1:4]
        return None

    def _scan_once(self):
        return self._read_uid() if self._request() else None

    def _handle_card_read(self, uid):
        rn = time.monotonic() # for those new to the chat, im just using slang

        repeat = self.last_uid == uid and rn - self.last_seen < SCAN_COOLDOWN

        self.last_uid = uid
        self.last_seen = rn

        if repeat: return

        # we are competing with webserver for the resources, so we just make local copy
        # and ensure that copy is correct

        added = None
        allowed = False

        with self.lock:
            managing = rn < self._manage_deadline # expired deadline = not managing
            if managing:
                self._manage_deadline = 0.0
                added = self.toggle_uid(uid)
            else:
                allowed = uid in self.allowed_uids

        if managing:
            if added:
                self.on_add(uid)
            else:
                self.on_remove(uid)
        elif allowed:
            self.on_accept(uid)
        else:
            self.on_reject(uid)

    
    def _scan_loop(self):
        while not self.stop_event.is_set():
            # one bad spi read (or a callback blowing up) shouldn't blow up everything
            try:
                uid = self._scan_once()
                if uid is not None:
                    self._handle_card_read(uid)
            except Exception as err:
                print(f"scan failed ({err}), retrying in 1s")
                self.stop_event.wait(1.0)
                continue
            self.stop_event.wait(SCAN_INTERVAL)

    def start(self):
        if self._closed: raise RuntimeError("RFID reader is closed")
        if self.bg_thread is not None and self.bg_thread.is_alive():
            return

        self.stop_event.clear()
        self.bg_thread = threading.Thread(
            target=self._scan_loop,
            name="scan that thang",
            daemon=True)
        self.bg_thread.start()
        

    def close(self):
        if self._closed: return
        self._closed = True
        self.stop_event.set()
        if self.bg_thread is not None and self.bg_thread.is_alive():
            self.bg_thread.join()

        try:
            if self._chip_ready:
                self._field_off()
        finally:
            if self.irq is not None:
                self.irq.close()
            if self.reset is not None:
                self.reset.on() # hold RST low so the chip powers down
                self.reset.close()
            self.spi.close()

    def manage_next_card(self):
        with self.lock:
            self._manage_deadline = time.monotonic() + MANAGE_TIMEOUT

    def _load_uids(self):
        try:
            return {bytes.fromhex(h) for h in json.loads(CARDS_FILE.read_text())}
        except (FileNotFoundError, ValueError, TypeError):
            # no file or bad file, so we just start empty
            return set()

    def _save_uids(self):
        # write to a temp file then swap it in, so a crash mid-write can't wreck the real one
        tmp = CARDS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(u.hex() for u in self.allowed_uids), indent=2))
        tmp.replace(CARDS_FILE)

    # True if the card got added, False if it got removed
    def toggle_uid(self, uid):
        with self.lock:
            if uid in self.allowed_uids:
                self.allowed_uids.remove(uid)
                added = False
            else:
                self.allowed_uids.add(uid)
                added = True
            self._save_uids()
            return added
