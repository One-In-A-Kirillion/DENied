"""low level driver for the RC522 (MFRC522 chip): spi registers and talking to cards

(heads up: the documentation in this file, like this header and the big
explainer comments, was made with the help of AI. the small comments are ours)

this file only knows about the chip and the cards. it has no idea about alarms,
allowed cards or callbacks, that's all in rfid.py.

how rfid.py uses it:
    reader = MFRC522()       # resets the chip and turns the antenna on
    reader.scan_once()       # bytes uid of a card on the reader, or None
    reader.close()           # antenna off, chip held in reset, frees the pins

scan_once() does a whole round of talking to the card:
    1. send WUPA ("anybody there?"), a card in range answers with 2 bytes
    2. anticollision + select to read the uid (loops over cascade levels for 7 and 10 byte uids)
    3. send HALT so the card stops answering until it gets woken again
a card that stays on the reader gets read again on the next call (that's what WUPA
is for), so whoever calls this has to deal with the repeats.
only call it from one thread at a time, nothing in here is locked.

errors: no chip at all (wiring or spi turned off) raises RuntimeError when you
make the MFRC522 object. a bad spi transfer raises OSError out of scan_once().
a card that just doesn't answer properly is not an error, you just get None.

wiring (BCM numbers, spi bus 0 / chip select 0):
    SDA -> GPIO8 (CE0)      SCK  -> GPIO11     MOSI -> GPIO10    MISO -> GPIO9
    IRQ -> GPIO24           RST  -> GPIO25     3.3V -> 3.3V      GND  -> GND
    (3.3V ONLY, the RC522 doesn't like 5V)

setup on the pi: turn on spi (sudo raspi-config), then
    pip install spidev gpiozero
"""

import threading
import time
from enum import Enum, auto
from functools import reduce
from operator import xor

import spidev
from gpiozero import OutputDevice, Button

BUS = 0
DEVICE = 0

SPI_SPEED = 1_000_000

RESET_PIN = 25
IRQ_PIN = 24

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

def crc_a(data):
    crc = 0x6363
    for byte in data:
        byte ^= crc & 0xFF
        byte = (byte ^ (byte << 4)) & 0xFF
        crc = (crc >> 8) ^ (byte << 8) ^ (byte << 3) ^ (byte >> 4)
    return [crc & 0xFF, crc >> 8]

# talks to one RC522 chip. the only public methods are scan_once() and close(),
# everything with an underscore is the low level chip stuff
# order of things in here: spi register helpers -> chip setup -> talking to cards
# (transceive, request, read uid, halt) -> scan_once -> close
class MFRC522:
    def __init__(self, reset_pin=RESET_PIN, irq_pin=IRQ_PIN):
        # configuring spi (why doesn't gpiozero handle this)
        self.spi = spidev.SpiDev()
        self.spi.open(BUS, DEVICE)
        self.spi.max_speed_hz = SPI_SPEED  # 1 MB/s max speed
        self.spi.mode = 0
        self.spi.bits_per_word = 8

        self._closed = False
        self._chip_ready = False # true once the chip is initialized

        # these exist early so close() works even if we die halfway through init
        self.reset = None
        self.irq = None

        try:
            self._setup(reset_pin, irq_pin)
        except Exception:
            # don't leak the spi/gpio handles if something in here fails
            self.close()
            raise

    def _setup(self, reset_pin, irq_pin):
        # gpiozero configured pins
        self.reset = OutputDevice(pin=reset_pin, active_high=False)
        self.irq = Button(pin=irq_pin)
        self.irq_event = threading.Event()
        self.irq.when_activated = self.irq_event.set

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

    # determines if rfid card is present
    # uses a Wakeup A (WUPA):
    # - outgoing data: 0x52
    # - 7 last bits
    # - expects two bytes called ATQA back
    # - 0 expected received last bits (aka all)
    def _request(self):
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
                final_id = uid + data[:4]
                self._send_halt()
                return bytes(final_id)

            if data[0] != CASCADE_TAG: # if more levels, should start with 0x88
                return None
            uid += data[1:4]
        return None

    # puts the selected card to sleep (HLTA = 0x50, 0x00 + crc)
    # a card that accepted the halt says NOTHING back, so the timeout is the good outcome.
    # anything else gets printed. the card only wakes back up for a WUPA, which is
    # why _request sends WUPA and not REQA
    def _send_halt(self):
        halt_frame = [HALT, 0x00]
        status, response, last_bits = self._transceive(halt_frame + crc_a(halt_frame))
        if status is not TransceiveStatus.TIMEOUT:
            print(f"unusual reponse: {status}")

    # one full round: is there a card, what's its uid, then put it to sleep.
    # gives back the uid as bytes, or None if nothing (or nothing readable) is there
    def scan_once(self):
        return self._read_uid() if self._request() else None

    def close(self):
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
