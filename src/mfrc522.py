"""low level RC522 (MFRC522 chip) driver: spi registers + talking to cards

(documentation in this file was made with the help of AI. small comments are ours)

only knows chip and cards. alarms, allowed lists and callbacks are in rfid.py.

    reader = MFRC522()   # resets chip, antenna on
    reader.scan_once()   # uid bytes of a card on the reader, or None
    reader.close()       # antenna off, chip held in reset, pins freed

scan_once() = one round:
    1. WUPA ("anybody there?"), card answers with 2 bytes
    2. anticollision + select -> uid (cascade levels handle 7 and 10 byte uids)
    3. HALT, so the card goes quiet until woken
a card left on the reader is read again next call (WUPA wakes halted cards), so
the caller handles repeats. not thread safe: one caller at a time.

errors: no chip (wiring / spi off) raises RuntimeError in MFRC522(). a bad spi
transfer raises OSError from scan_once(). an unreadable card just gives None.

wiring (BCM, spi bus 0 / CE0):
    SDA -> GPIO8   SCK -> GPIO11   MOSI -> GPIO10   MISO -> GPIO9
    IRQ -> GPIO22  RST -> GPIO25   3.3V -> 3.3V     GND -> GND   (3.3V ONLY, not 5V)

pi setup: enable spi (raspi-config), pip install spidev gpiozero
"""

import threading
import time
from enum import Enum, auto
from functools import reduce

import spidev
from gpiozero import OutputDevice, Button

BUS = 0
DEVICE = 0

SPI_SPEED = 1_000_000

RESET_PIN = 25
IRQ_PIN = 22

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
HALT = 0x50
WAKEUP_A = 0x52
CASCADE_LEVELS = (0x93, 0x95, 0x97)
CASCADE_TAG = 0x88

class TransceiveStatus(Enum):
    OK = auto()
    PENDING = auto()
    TIMEOUT = auto()
    COLLISION = auto()
    ERROR = auto()

def crc_a(data: list[int]) -> list[int]:
    crc = 0x6363
    for byte in data:
        byte ^= crc & 0xFF
        byte = (byte ^ (byte << 4)) & 0xFF
        crc = (crc >> 8) ^ (byte << 8) ^ (byte << 3) ^ (byte >> 4)
    return [crc & 0xFF, crc >> 8]

# one RC522 chip. public: scan_once(), close(). underscore stuff is chip internals
class MFRC522:
    def __init__(self, reset_pin: int = RESET_PIN, irq_pin: int = IRQ_PIN) -> None:
        # configuring spi (why doesn't gpiozero handle this)
        self.spi = spidev.SpiDev()
        self.spi.open(BUS, DEVICE)
        self.spi.max_speed_hz = SPI_SPEED  # 1 MB/s max speed
        self.spi.mode = 0
        self.spi.bits_per_word = 8

        self._closed = False
        self._chip_ready = False # true once the chip is initialized

        # these exist early so close() works even if we die halfway through init
        self.reset: OutputDevice | None = None
        self.irq: Button | None = None

        try:
            self._setup(reset_pin, irq_pin)
        except Exception:
            # don't leak the spi/gpio handles if something in here fails
            self.close()
            raise

    def _setup(self, reset_pin: int, irq_pin: int) -> None:
        # gpiozero configured pins
        self.reset = OutputDevice(pin=reset_pin, active_high=False)
        self.irq = Button(pin=irq_pin)
        self.irq_event = threading.Event()
        self.irq.when_activated = self.irq_event.set

        self._init_chip()

    # first byte is formatted as (W/R)(6 bits of address)(0)
    def _write(self, reg: int, value: int) -> None:
        address_byte = (reg << 1) & 0x7E # first bit is 0 for write
        self.spi.xfer2([address_byte, value])

    def _read(self, reg: int) -> int:
        address_byte = (reg << 1) & 0x7E | 0x80 # first bit is 1 for read
        ret = self.spi.xfer2([address_byte, 0]) # second byte is dummy byte
        return ret[1] # data is stored in second return byte

    def _set_bits(self, reg: int, mask: int) -> None:
        old = self._read(reg)
        new = old | mask
        self._write(reg, new)

    def _clear_bits(self, reg: int, mask: int) -> None:
        old = self._read(reg)
        new = old & (~mask)
        self._write(reg, new)

    def _write_fifo(self, data: list[int]) -> None:
        for byte in data:
            self._write(FIFO_DATA_REG, byte)

    def _read_fifo(self) -> list[int]:
        available = self._read(FIFO_LEVEL_REG)
        return [self._read(FIFO_DATA_REG) for _ in range(available)]

    def _field_on(self) -> None:
        self._set_bits(TX_CONTROL_REG, 0x03)
    
    def _field_off(self) -> None:
        self._clear_bits(TX_CONTROL_REG, 0x03)

    def _init_chip(self) -> None:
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
    def _begin_transceive(self, data: list[int], last_bits: int = 0) -> None:
        self._write(COMMAND_REG, IDLE) # enter idle mode
        self._write(COM_IRQ_REG, 0x7F) # clear interrupt flags
        self._write(FIFO_LEVEL_REG, 0x80) # flush FIFO

        self._write_fifo(data) # load outgoing data
        self._write(BIT_FRAMING_REG, last_bits) # specify valid bits num

        self._write(COMMAND_REG, TRANSCEIVE) # issue Transceive
        self._set_bits(BIT_FRAMING_REG, 0x80) # set StartSend bit

    def _read_response(self) -> tuple[TransceiveStatus, list[int], int]:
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

    def _transceive(self, data: list[int], last_bits: int = 0) -> tuple[TransceiveStatus, list[int], int]:
        try:
            self.irq_event.clear()
            self._begin_transceive(data, last_bits)
            # the irq only saves time, the register has the final say: the edge can get
            # missed, or be a late one from the last command (PENDING, so keep waiting)
            deadline = time.monotonic() + 0.03
            while True:
                remaining = deadline - time.monotonic()
                self.irq_event.wait(max(0.0, remaining))
                self.irq_event.clear()
                status, reply, reply_bits = self._read_response()
                if status is not TransceiveStatus.PENDING:
                    return status, reply, reply_bits
                if remaining <= 0:
                    return TransceiveStatus.TIMEOUT, [], 0
        finally:
            self._end_transceive()

    def _end_transceive(self) -> None:
        # clean up, clean up, everybody everywhere
        self._write(COMMAND_REG, 0x00) # stop active command
        self._clear_bits(BIT_FRAMING_REG, 0x80) # clear StartSend
        self._set_bits(CONTROL_REG, 0x80) # stop hardware timer
        self._write(COM_IRQ_REG, 0x7F) # clear interrupt flags
        self._write(FIFO_LEVEL_REG, 0x80) # flush rest of FIFO

    def _check_errors(self) -> TransceiveStatus:
        error_bits = self._read(ERROR_REG)

        if error_bits & 0xD7:
            return TransceiveStatus.ERROR

        if error_bits & 0x08:
            return TransceiveStatus.COLLISION

        return TransceiveStatus.OK

    # determines if rfid card is present
    # uses a Wakeup A (WUPA):
    # - outgoing data: 0x52
    # - 7 last bits
    # - expects two bytes called ATQA back
    # - 0 expected received last bits (aka all)
    def _request(self) -> bool:
        reqa_data = [WAKEUP_A]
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
    def _read_uid(self) -> bytes | None:
        uid: list[int] = []

        # allows for changing the uid based on the level
        for level in CASCADE_LEVELS:
            status, data, last_bits = self._transceive([level, 0x20])
        
            if (
                status is not TransceiveStatus.OK
                or len(data) != 5
                or reduce(lambda a, b: a ^ b, data[:-1], 0) != data[-1]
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
                final_id = uid + data[:4]
                self._send_halt()
                return bytes(final_id)

            if data[0] != CASCADE_TAG: # if more levels, should start with 0x88
                return None
            uid += data[1:4]
        return None

    # HLTA = 0x50, 0x00 + crc. a halted card answers nothing, so TIMEOUT = success.
    # it only wakes for WUPA, hence _request sends WUPA not REQA
    def _send_halt(self) -> None:
        halt_frame = [HALT, 0x00]
        status, _, _ = self._transceive(halt_frame + crc_a(halt_frame))
        if status is not TransceiveStatus.TIMEOUT:
            print(f"unusual reponse: {status}")

    # one round: card there? -> uid -> halt. uid bytes or None
    def scan_once(self) -> bytes | None:
        return self._read_uid() if self._request() else None

    def close(self) -> None:
        if self._closed: return
        self._closed = True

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
