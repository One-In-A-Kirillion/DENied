# =============================================================================
# Thermal.py  --  THE AMG8833 THERMAL SENSOR, AS SEEN BY alarm.py
# =============================================================================
#
# HOW alarm.py USES THIS FILE
#       self.thermal = Thermal(on_trip=<function to call>)
#       self.thermal.activate()      # alarm became ARMED: start watching
#       self.thermal.deactivate()    # alarm left ARMED: stop watching
#
#   activate() returns immediately; the watching happens in a background
#   thread. When something warm MOVES in front of the sensor, that thread calls
#   on_trip() (with no arguments) exactly ONCE, then goes quiet. It does not
#   watch again until activate() is called again. (So one activation can never
#   put two TRIP events in alarm.py's queue.)
#   activate() and deactivate() are safe to call over and over, in any order.
#
# WHAT "TRIP" MEANS HERE
#   1. LOOK:    It watches the quiet room for about 2 seconds and finds the
#               hottest pixel. (If something is moving while it looks, it
#               waits and looks again, so the person who just armed the
#               system and is still walking away does not trip it.)
#   2. ARM:     It tells the sensor "raise your interrupt flag if anything gets
#               hotter than that, plus a margin". Then it just checks that one
#               flag 10 times a second.
#   3. CONFIRM: When the flag goes up, it watches the next few seconds of
#               pictures for actual MOVEMENT. Movement = on_trip() fires. A warm
#               thing that does not move (sunlight warming a wall) does not.
#   While armed it re-looks at the room every few minutes so the limit follows
#   the room as it warms and cools through the day.
#
# WIRING THIS FILE EXPECTS (Raspberry Pi 4)
#   Sensor Vin -> pin 1 (3V3), GND -> pin 6, SDA -> pin 3, SCL -> pin 5
#   (I2C bus 1). The INT wire is not connected and not needed: the sensor keeps
#   an "interrupt happened" flag that we read over the same two I2C wires.
# =============================================================================

import time
import threading
from collections import deque

from smbus2 import SMBus


# =============================================================================
# SETTINGS  --  the values you might want to tune
# =============================================================================

<<<<<<< Updated upstream
# How many degrees ONE pixel must change between two pictures to count as
# "changed".
#   More sensitive (catch smaller or slower movement)? LOWER it: 0.7, 0.5.
#   False trips from random flicker in the readings? RAISE it: 1.5, 2.0.
# The readings jitter a little even when nothing moves, so going much below
# 0.5 will probably cause false trips. Tune it by testing.
MOTION_THRESHOLD_C = 1.75
=======
# How much readings wobble by themselves in a quiet room, deg C. Everything
# below is sized for this. Steadier sensor: lower it (more sensitive).
# Noisier: raise it. (Measure: watch one pixel for 30 s.)
SENSOR_JITTER_C = 0.5

# Degrees ONE pixel must change between two pictures to count as "changed".
# Must be well above the jitter (a difference of two noisy readings wobbles
# more than one). At 6x a quiet room never looks like movement; a person
# changes their pixels by many degrees. More sensitive: lower it, but not
# below ~4x the jitter.
MOTION_THRESHOLD_C = 6 * SENSOR_JITTER_C
>>>>>>> Stashed changes

# How many pixels (out of 64) must change at the same time to count as motion.
#   1 = a single pixel is enough (very twitchy). 2 = a good starting point
#   (a person covers several pixels). Raise to 3, 4, 6... to ignore small
#   things; lower to 1 to catch tiny ones.
MIN_PIXELS_CHANGED = 3

# Which earlier picture each new picture is compared against.
#   1 = the one just before it (0.1 s ago). Fine for fast movement, but a slow
#       walker changes only a little per step and can be missed.
#   3 = 0.3 s ago (default). Catches slower movement. Bigger (5, 10) catches
#       slower still, but reacts a bit later to the start of a movement.
# Keep it an ODD number: an even number can line up with a flicker in the
# readings and hide it.
COMPARE_FRAMES_BACK = 3

# The "too hot" limit that raises the sensor's flag, in deg C. Two ways to set it:
#   None  -> AUTOMATIC (default): hottest pixel in the quiet room + TRIGGER_MARGIN_C.
#            Weak spot: something permanently hot in view (a heater, a lamp, a
#            sunny window) raises the limit so much that a person may not reach it.
#   25.0  -> FIXED number. Pick it by looking at the typical numbers in a quiet
#            room (often 20-25) and choosing a few degrees above the hottest
#            one, but below what a person reads. Test it.
TRIGGER_TEMP_C = None

# Only used in AUTOMATIC mode: degrees ABOVE the quiet room's hottest pixel.
#   More sensitive: lower it (2.0). Less sensitive: raise it (5.0).
# Keep it bigger than 1.0 (the sensor's built-in safety margin) or the sensor
# may raise the flag by itself the moment it is armed.
TRIGGER_MARGIN_C = 3.0

# How many pictures to look at to find the quiet room's hottest pixel.
# 20 pictures = 2 seconds. More = a more careful (usually higher) baseline.
BASELINE_FRAMES = 20

# How often (seconds) to re-look at the room while armed and nothing is happening.
#   Room temperature changes quickly? Lower it (60). Very stable room? Raise it (900).
RECALIBRATE_EVERY_S = 300

# After the sensor's flag goes up, how many seconds to wait for actual movement
# before deciding it was a false alarm.
#   Longer = more forgiving for slow movers. Shorter = quicker to give up.
# This is also (roughly) the longest on_trip() can be delayed after something
# warm appears.
CONFIRM_WINDOW_S = 3.0

# Seconds without a quiet look before warning that the sensor isn't watching.
QUIET_WARNING_AFTER_S = 60


# =============================================================================
# END OF SETTINGS
# =============================================================================

# Register addresses: numbered "settings slots" inside the sensor chip, from its
# datasheet. DO NOT change these numbers.
REG_POWER = 0x00
REG_RESET = 0x01
REG_FRAME_RATE = 0x02
REG_INT_CONTROL = 0x03
REG_STATUS = 0x04
REG_UPPER_LIMIT_LOW = 0x08    # "too hot" limit: first 8 bits
REG_UPPER_LIMIT_HIGH = 0x09   # "too hot" limit: last 4 bits
REG_LOWER_LIMIT_LOW = 0x0A    # "too cold" limit: first 8 bits
REG_LOWER_LIMIT_HIGH = 0x0B   # "too cold" limit: last 4 bits
REG_HYSTERESIS_LOW = 0x0C     # safety margin: first 8 bits
REG_HYSTERESIS_HIGH = 0x0D    # safety margin: last 4 bits
REG_PIXEL_START = 0x80        # where the 64 temperature readings begin

DEGREES_PER_STEP = 0.25       # the sensor stores temperatures in quarter-degrees
FRAME_PERIOD_S = 0.1          # the sensor takes 10 pictures per second


class Thermal:
    def __init__(self, on_trip, bus=1, addr=0x69, on_error=None):
        """
        on_trip -- the function to call (with no arguments) when something warm
                   moves in front of the sensor. alarm.py passes a function that
                   puts a TRIP event on its queue.
        bus     -- which I2C bus the sensor is on. 1 = the Pi's normal one (pins
                   3 and 5), matching the wiring above.
        on_error -- optional, called with a message when the sensor has a problem
                   (can't be read, room never quiet). Once per problem.
        addr    -- the sensor's I2C address. 0x69 is the default for the Adafruit
                   board; use 0x68 only if you changed its address jumper.
                   ("i2cdetect -y 1" in the RPi terminal shows what your Pi sees.)
        """
        self.on_trip = on_trip
        self.on_error = on_error
        self._read_failing = False       # sensor unreadable right now (report once)
        self._not_quiet_since = None     # when the room stopped being quiet (None = fine)
        self._not_quiet_warned = False
        self.bus = SMBus(bus)
        self.addr = addr
        self._thread = None
        self._stop = threading.Event()

        self.bus.write_byte_data(addr, REG_POWER, 0x00)  # normal power mode (awake, measuring)
        time.sleep(0.05)
        # Factory reset: also switches the interrupt off and clears old flags.
        self.bus.write_byte_data(addr, REG_RESET, 0x3F)
        time.sleep(0.05)
        self.bus.write_byte_data(addr, REG_FRAME_RATE, 0x00)  # 0x00 = 10 pictures per second
        time.sleep(0.1)

    # -------------------------------------------------------------------------
    # THE INTERFACE alarm.py CALLS
    # -------------------------------------------------------------------------
    def activate(self):
        """Starts watching in the background and returns immediately."""
        if self._thread is not None and self._thread.is_alive():
            return                       # already watching
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def deactivate(self):
        """Stops watching (waits for the background thread to finish) and switches the sensor's interrupt off."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        if thread is None or not thread.is_alive():
            self._thread = None
            try:
                self.disable_interrupt()
                self.clear_interrupt()
            except OSError:
                pass                     # cleanup only: a glitch here must not crash alarm.py

    def close(self):
        """Stops watching and closes the connection to the sensor."""
        self.deactivate()
        self.bus.close()

    # -------------------------------------------------------------------------
    # THE BACKGROUND WATCHING
    # -------------------------------------------------------------------------
    def _run(self):
        """Watches until it trips (calls on_trip once, then ends) or deactivate() is called."""
        while not self._stop.is_set():
            try:
                tripped = self._watch()
                self._read_failing = False   # a full pass worked
                if tripped:
                    self.on_trip()
                    return
            except OSError as err:
                # A momentary I2C glitch (for example a loose jumper wire):
                # report it, wait a second and start watching again.
                print("Thermal: sensor read failed ({}). Retrying in 1 s.".format(err))
                if not self._read_failing:
                    self._read_failing = True
                    self._report("Thermal sensor can't be read ({}). Retrying, but the alarm is blind until it works.".format(err))
                self._stop.wait(1.0)

    def _watch(self):
        """
        One pass of: look at the quiet room, arm the sensor, wait, confirm.
        Returns True if movement was confirmed (a real trip). Returns False if
        nothing happened, it was a false alarm, or it was told to stop; the
        caller then simply starts a fresh pass.
        """
        hottest = self._quiet_room_hottest_pixel()
        if hottest is None:              # told to stop, or something was moving
            if not self._stop.is_set():
                self._note_not_quiet()
            return False
        self._not_quiet_since = None
        self._not_quiet_warned = False
        limit = TRIGGER_TEMP_C if TRIGGER_TEMP_C is not None else hottest + TRIGGER_MARGIN_C

        self.set_interrupt_levels(limit)
        self.clear_interrupt()
        self.enable_interrupt()
        if not self._wait_for_flag(RECALIBRATE_EVERY_S):
            return False                 # nothing happened (or told to stop)

        return self._movement_within(CONFIRM_WINDOW_S)

    def _note_not_quiet(self):
        """
        Room wouldn't hold still. After QUIET_WARNING_AFTER_S of that, warn once:
        sensor too noisy for MOTION_THRESHOLD_C, or something keeps moving.
        """
        now = time.monotonic()
        if self._not_quiet_since is None:
            self._not_quiet_since = now
        elif not self._not_quiet_warned and now - self._not_quiet_since >= QUIET_WARNING_AFTER_S:
            self._not_quiet_warned = True
            self._report("Thermal sensor can't get a quiet look at the room, so it isn't watching. "
                         "Something keeps moving in view, or the readings are noisier than "
                         "SENSOR_JITTER_C ({} C).".format(SENSOR_JITTER_C))

    def _report(self, message):
        print(message)
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception as err:
                print("Thermal: on_error failed ({})".format(err))

    def _quiet_room_hottest_pixel(self):
        """
        Looks at the room for BASELINE_FRAMES pictures and returns the hottest
        pixel seen. Returns None if told to stop, or if something moved while
        looking (so this isn't a quiet room yet).
        """
        hottest = -1000.0
        previous = None
        for _ in range(BASELINE_FRAMES):
            if self._stop.is_set():
                return None
            pixels = self.read_pixels()
            hottest = max(hottest, max(pixels))
            if previous is not None and self._moved(previous, pixels):
                return None
            previous = pixels
            self._stop.wait(FRAME_PERIOD_S)
        return hottest

    def _wait_for_flag(self, timeout_s):
        """
        Checks the sensor's interrupt flag once per picture until it goes up
        (returns True) or timeout_s passes / deactivate() is called (False).
        """
        deadline = time.monotonic() + timeout_s
        while not self._stop.is_set():
            if self.interrupt_flag():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._stop.wait(min(FRAME_PERIOD_S, remaining))
        return False

    def _movement_within(self, seconds):
        """True if movement is seen in the next `seconds` seconds of pictures."""
        history = deque(maxlen=COMPARE_FRAMES_BACK + 1)   # the most recent pictures
        deadline = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < deadline:
            history.append(self.read_pixels())
            if len(history) == history.maxlen and self._moved(history[0], history[-1]):
                return True
            self._stop.wait(FRAME_PERIOD_S)
        return False

    @staticmethod
    def _moved(old, new):
        """True if at least MIN_PIXELS_CHANGED pixels changed by MOTION_THRESHOLD_C or more."""
        changed = sum(1 for a, b in zip(old, new) if abs(b - a) >= MOTION_THRESHOLD_C)
        return changed >= MIN_PIXELS_CHANGED

    # -------------------------------------------------------------------------
    # TALKING TO THE SENSOR CHIP
    # -------------------------------------------------------------------------
    def read_pixels(self):
        """
        Returns a list of 64 temperatures in deg C, row by row, left to right,
        top to bottom (pixels[0] = top-left, pixels[63] = bottom-right).
        """
        buf = []
        # The I2C library fetches at most 32 bytes at a time and the 64 pixels
        # take 128 bytes (2 each), so we ask four times.
        for offset in range(0, 128, 32):
            buf += self.bus.read_i2c_block_data(self.addr, REG_PIXEL_START + offset, 32)
        pixels = []
        for i in range(64):
            raw = (buf[2 * i] | (buf[2 * i + 1] << 8)) & 0x0FFF
            if raw & 0x800:              # a "signed" number: handles below-zero values
                raw -= 0x1000
            pixels.append(raw * DEGREES_PER_STEP)
        return pixels

    @staticmethod
    def _temp_to_raw(temp_c):
        """Turns a temperature like 27.5 into the sensor's 12-bit stored number."""
        raw = int(round(temp_c / DEGREES_PER_STEP))
        raw = max(-2048, min(2047, raw))
        return raw & 0x0FFF

    def set_interrupt_levels(self, upper_c, lower_c=0.0, hysteresis_c=1.0):
        """
        Tells the sensor when to raise its interrupt flag.
        upper_c      -- raise it if ANY pixel is hotter than this (deg C).
        lower_c      -- raise it if ANY pixel is colder than this. 0.0 means
                        "never" in a normal room. Keep it at 0 or above:
                        negative limits are unverified here.
        hysteresis_c -- a small safety margin so a pixel hovering right at a
                        limit doesn't make the flag flicker on and off.
        """
        for low_reg, high_reg, temp in (
            (REG_UPPER_LIMIT_LOW, REG_UPPER_LIMIT_HIGH, upper_c),
            (REG_LOWER_LIMIT_LOW, REG_LOWER_LIMIT_HIGH, lower_c),
            (REG_HYSTERESIS_LOW, REG_HYSTERESIS_HIGH, abs(hysteresis_c)),
        ):
            raw = self._temp_to_raw(temp)
            self.bus.write_byte_data(self.addr, low_reg, raw & 0xFF)
            self.bus.write_byte_data(self.addr, high_reg, (raw >> 8) & 0x0F)

    def enable_interrupt(self):
        """Switches the interrupt on, in the chip's "absolute value" mode (flag when a pixel passes a limit)."""
        self.bus.write_byte_data(self.addr, REG_INT_CONTROL, 0x03)  # bit 0 = on, bit 1 = absolute mode

    def disable_interrupt(self):
        """Switches the interrupt off. The sensor keeps measuring."""
        self.bus.write_byte_data(self.addr, REG_INT_CONTROL, 0x00)

    def interrupt_flag(self):
        """True if the sensor has an interrupt on record that hasn't been cleared yet."""
        return bool(self.bus.read_byte_data(self.addr, REG_STATUS) & 0x02)

    def clear_interrupt(self):
        """
        Wipes the interrupt record. If something is still past a limit, the
        sensor raises it again on its next picture.
        """
        self.bus.write_byte_data(self.addr, REG_RESET, 0x30)  # 0x30 = "reset flags only"