# =============================================================================
# amg88xx.py  --  THE "DRIVER" (MODULE) FILE FOR THE AMG8833 THERMAL SENSOR
# =============================================================================
#hi
#
# WHAT THIS FILE IS
#   Think of it as a translator. The sensor chip only understands numbered
#   "settings slots" (called registers) that you read and write over two wires
#   (the I2C connection). This file hides all of that and gives pixels_test.py
#   simple commands such as read_pixels() or wait_for_int().
#
# WHAT YOU NEED TO EDIT IN HERE
#   Almost nothing. The settings you will actually want to change (how
#   sensitive the motion detection is, how long to stay active, etc.) are at the
#   top of pixels_test.py, which has its own comments. The only things you might
#   change here are the default values in __init__ below (bus number, sensor
#   address, frames per second, INT pin).
#
# HOW THE PI USES THE SENSOR IN THIS VERSION ("option 1: Pi stays on")
#   The Pi never sleeps. Instead of reading the sensor over and over, it tells
#   the sensor "pull your INT wire low if anything gets hotter than X", and then
#   simply WAITS for that wire to go low. While waiting it uses almost no CPU.
#
# WIRING THIS FILE EXPECTS (Raspberry Pi 4)
#   Sensor Vin  -> Pi pin 1  (3V3 power)
#   Sensor GND  -> Pi pin 6  (ground)
#   Sensor INT  -> Pi pin 5  (GPIO3)
#   Sensor SDA  -> Pi pin 7  (GPIO4)   <- the data wire of "I2C bus 3"
#   Sensor SCL  -> Pi pin 29 (GPIO5)   <- the clock wire of "I2C bus 3"
#
#   Notes:
#   * In this version INT could go on ANY free GPIO pin (waking from halt is no
#     longer needed). It stays on GPIO3 only because it is already wired there.
#     If you ever move it, change int_gpio below (and INT_GPIO_PIN in
#     pixels_test.py) to the new GPIO number.
#   * GPIO3 is also the Pi's default I2C clock wire (called "I2C bus 1"). If
#     bus 1 is switched on in the Pi's settings, it grabs that pin. So bus 1
#     should be switched OFF once the sensor lives on bus 3.
#   * I2C bus 3 is NOT on by default. It has to be switched on in the Pi's
#     settings (a config file) before this file can talk to the sensor. Until
#     then you will see an error like "No such file or directory: /dev/i2c-3".
# =============================================================================

import time
from smbus2 import SMBus


# -----------------------------------------------------------------------------
# REGISTER ADDRESSES
# A register is a numbered "settings slot" inside the sensor chip.
# These numbers come from the sensor's datasheet. DO NOT change them; changing
# a number here makes the code talk to the wrong slot.
# -----------------------------------------------------------------------------
REG_POWER = 0x00           # power mode (normal / sleep)
REG_RESET = 0x01           # writing special values here resets things
REG_FRAME_RATE = 0x02      # 10 frames per second or 1 frame per second
REG_INT_CONTROL = 0x03     # turns the INT pin on/off and picks its mode
REG_STATUS = 0x04          # tells you if an interrupt happened
REG_UPPER_LIMIT_LOW = 0x08   # "too hot" limit, first half of the number
REG_UPPER_LIMIT_HIGH = 0x09  # "too hot" limit, second half of the number
REG_LOWER_LIMIT_LOW = 0x0A   # "too cold" limit, first half
REG_LOWER_LIMIT_HIGH = 0x0B  # "too cold" limit, second half
REG_HYSTERESIS_LOW = 0x0C    # hysteresis (safety margin), first half
REG_HYSTERESIS_HIGH = 0x0D   # hysteresis (safety margin), second half
REG_PIXEL_START = 0x80       # where the 64 temperature readings begin

# The sensor stores temperatures in steps of a quarter of a degree Celsius.
# (A stored number of 88 means 88 x 0.25 = 22.0 deg C.)
DEGREES_PER_STEP = 0.25


class AMG88XX:
    def __init__(self, bus=3, addr=0x69, fps=10, int_gpio=3):
        """
        Starts up the sensor.

        bus      -- WHICH I2C "wire pair" the sensor is on.
                    3 = the new bus on GPIO4/GPIO5 (pins 7 and 29). This is the
                        default, matching the wiring diagram.
                    1 = the Pi's normal I2C wires (pins 3 and 5). Only use 1 if
                        you move the SDA/SCL wires back there. (INT would then
                        have to move to a different pin, because pin 5 is the
                        bus-1 clock wire.)
        addr     -- the sensor's I2C "street address". 0x69 is the default for
                    the Adafruit breakout. Change to 0x68 ONLY if you changed
                    the board's address-select jumper. You can check what your
                    Pi sees by running "i2cdetect -y 3" in the RPi terminal
                    (use your bus number) and looking for 68 or 69 in the grid.
        fps      -- how many pictures (frames) per second the sensor takes.
                    10 = ten per second (smooth, reacts quickly to motion).
                    1  = one per second (less data; motion detection becomes
                         much slower). Only 1 and 10 are allowed by the chip.
        int_gpio -- the Pi's GPIO number that the sensor's INT wire is connected
                    to. 3 = GPIO3 = physical pin 5. If you move the INT wire to
                    a different pin, put that pin's GPIO number here (GPIO
                    numbers are NOT the same as physical pin numbers: look up
                    a Pi 4 pinout diagram).
        """
        if fps not in (1, 10):
            raise ValueError("fps must be 1 or 10 (the sensor only supports those two)")

        self.bus = SMBus(bus)
        self.addr = addr
        self.int_gpio = int_gpio
        self._gpio = None  # the GPIO helper is only loaded when first needed

        self.bus.write_byte_data(addr, REG_POWER, 0x00)  # normal power mode (awake, measuring)
        time.sleep(0.05)
        # "Initial reset": puts every setting back to factory defaults.
        # NOTE: this also turns OFF the interrupt and clears any old interrupt,
        # so every time the program starts the sensor begins from a clean slate.
        self.bus.write_byte_data(addr, REG_RESET, 0x3F)
        time.sleep(0.05)
        # 0x00 = 10 frames per second, 0x01 = 1 frame per second
        self.bus.write_byte_data(addr, REG_FRAME_RATE, 0x00 if fps == 10 else 0x01)
        time.sleep(0.1)

    # -------------------------------------------------------------------------
    # READING TEMPERATURES
    # -------------------------------------------------------------------------
    def read_pixels(self):
        """
        Returns a list of 64 temperatures in degrees Celsius.
        Order: row by row, left to right, top to bottom. So:
            pixels[0]  = top-left corner
            pixels[7]  = top-right corner
            pixels[56] = bottom-left corner
            pixels[63] = bottom-right corner
        """
        buf = []
        # The I2C library can only fetch 32 bytes at a time, and the 64 pixels
        # take 128 bytes (2 bytes each), so we ask four times.
        for offset in range(0, 128, 32):
            buf += self.bus.read_i2c_block_data(self.addr, REG_PIXEL_START + offset, 32)
        pixels = []
        for i in range(64):
            raw = (buf[2 * i] | (buf[2 * i + 1] << 8)) & 0x0FFF
            if raw & 0x800:      # the number is "signed": this handles below-zero values
                raw -= 0x1000
            pixels.append(raw * DEGREES_PER_STEP)
        return pixels

    # -------------------------------------------------------------------------
    # THE INTERRUPT (INT) PIN: SETTING IT UP
    # -------------------------------------------------------------------------
    @staticmethod
    def _temp_to_raw(temp_c):
        """Turns a temperature like 27.5 into the sensor's 12-bit stored number."""
        raw = int(round(temp_c / DEGREES_PER_STEP))
        raw = max(-2048, min(2047, raw))   # keep it inside what 12 bits can hold
        return raw & 0x0FFF

    def set_interrupt_levels(self, upper_c, lower_c=0.0, hysteresis_c=1.0):
        """
        Tells the sensor WHEN to pull the INT wire low ("something happened").

        upper_c      -- the "too hot" limit, in deg C. If ANY of the 64 pixels
                        reads hotter than this, the sensor triggers.
                        Lower number = more sensitive (triggers more easily).
                        Higher number = less sensitive (needs something hotter).
        lower_c      -- the "too cold" limit, in deg C. If ANY pixel reads
                        colder than this, the sensor triggers.
                        0.0 means "never trigger on cold" in a normal room
                        (a room is never below 0 deg C). Raise it (for example
                        to 10.0) if you also want to trigger on something cold
                        such as ice. Do NOT set it below 0: negative limits are
                        unverified here and could make the sensor trigger
                        constantly.
        hysteresis_c -- a small safety margin, in deg C, so a pixel hovering
                        exactly at the limit does not make the INT wire flicker
                        on and off. 1.0 is a sensible value. Bigger (2.0, 3.0)
                        means the temperature must move further away from the
                        limit before the trigger releases. 0 turns the margin off.
        """
        for low_reg, high_reg, temp in (
            (REG_UPPER_LIMIT_LOW, REG_UPPER_LIMIT_HIGH, upper_c),
            (REG_LOWER_LIMIT_LOW, REG_LOWER_LIMIT_HIGH, lower_c),
            (REG_HYSTERESIS_LOW, REG_HYSTERESIS_HIGH, abs(hysteresis_c)),
        ):
            raw = self._temp_to_raw(temp)
            self.bus.write_byte_data(self.addr, low_reg, raw & 0xFF)          # first 8 bits
            self.bus.write_byte_data(self.addr, high_reg, (raw >> 8) & 0x0F)  # last 4 bits

    def enable_interrupt(self, absolute_mode=True):
        """
        Switches the INT pin ON ("armed"). From now on, the sensor pulls the INT
        wire LOW whenever a pixel goes past the limits you set.

        absolute_mode=True  -- trigger when a pixel is above the upper limit or
                               below the lower limit. This is the simple,
                               predictable mode and what the rest of this
                               project assumes. Leave it True.
        absolute_mode=False -- the chip's other mode, called "difference mode".
                               I am not certain exactly how it behaves, so check
                               the sensor datasheet's interrupt section before
                               using it.
        """
        value = 0x01 | (0x02 if absolute_mode else 0x00)  # bit 0 = on/off, bit 1 = mode
        self.bus.write_byte_data(self.addr, REG_INT_CONTROL, value)

    def disable_interrupt(self):
        """Switches the INT pin OFF. The sensor keeps measuring, but never pulls INT low."""
        self.bus.write_byte_data(self.addr, REG_INT_CONTROL, 0x00)

    def interrupt_flag(self):
        """
        True if the sensor has an interrupt "on record" (it noticed a pixel past
        the limits and nobody has cleared that yet). It carries the same
        information as the INT wire, but is read over the I2C wires instead.
        """
        return bool(self.bus.read_byte_data(self.addr, REG_STATUS) & 0x04)

    def clear_interrupt(self):
        """
        Wipes the sensor's interrupt record and releases the INT wire (it goes
        back to HIGH = quiet). If something is STILL past the limits, the sensor
        will trigger again on its next frame (within about 0.1 s at 10 fps).
        """
        self.bus.write_byte_data(self.addr, REG_RESET, 0x30)  # 0x30 = "reset flags only"

    # -------------------------------------------------------------------------
    # THE INTERRUPT (INT) PIN: WATCHING THE WIRE FROM THE PI SIDE
    # -------------------------------------------------------------------------
    def _setup_gpio(self):
        """Loads the Pi's GPIO helper and sets the INT pin up as an input (done once)."""
        if self._gpio is None:
            import RPi.GPIO as GPIO       # comes with Raspberry Pi OS
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)        # BCM = use GPIO numbers (3), not pin numbers (5)
            GPIO.setup(self.int_gpio, GPIO.IN)  # input only. GPIO3 already has a
                                                # built-in pull-up resistor on the Pi,
                                                # so no extra pull-up setting is needed.
            self._gpio = GPIO
        return self._gpio

    def int_pin_asserted(self):
        """
        Looks DIRECTLY at the INT wire. True = the wire is LOW (the sensor is
        saying "something happened"). False = HIGH (quiet).
        Raises an error if the GPIO helper can't be used; pixels_test.py
        catches that and tells you.
        """
        return self._setup_gpio().input(self.int_gpio) == 0   # LOW = asserted

    def wait_for_int(self, timeout_s):
        """
        Sleeps (using almost no CPU) until the INT wire goes LOW, or until
        timeout_s seconds have passed.
        Returns True if INT went low (the sensor triggered), False if it timed out.

        How it works: the wire stays low until clear_interrupt() is called, so
        first it checks whether the wire is ALREADY low. If not, it asks the
        Pi to wake this program the instant the wire falls. It does that in
        slices of at most 1 second and re-checks the wire between slices, so a
        trigger can never be missed even if it happened at an awkward moment.
        The 1.0 on the "min(remaining, 1.0)" line is that slice length: make it
        bigger for slightly fewer wake-ups (tiny CPU saving, tiny risk of a
        later reaction) or smaller for the opposite.
        """
        GPIO = self._setup_gpio()
        deadline = time.time() + timeout_s
        while True:
            if GPIO.input(self.int_gpio) == 0:        # already low = already triggered
                return True
            remaining = deadline - time.time()
            if remaining <= 0:
                return False
            slice_ms = int(min(remaining, 1.0) * 1000) + 1
            GPIO.wait_for_edge(self.int_gpio, GPIO.FALLING, timeout=slice_ms)

    # -------------------------------------------------------------------------
    # CLEAN-UP
    # -------------------------------------------------------------------------
    def close(self):
        """
        Closes the connection from the Pi side. This does NOT reset or sleep the
        sensor: it keeps measuring (and keeps any armed interrupt armed).
        """
        if self._gpio is not None:
            try:
                self._gpio.cleanup(self.int_gpio)
            except Exception:
                pass
            self._gpio = None
        self.bus.close()