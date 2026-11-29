# =============================================================================
# pixels_test.py  --  THE "RUN THIS ONE" FILE (needs Thermal.py in the same folder)
# =============================================================================
#hi
#
# HOW TO RUN IT (type this in the RPi terminal, from the project folder):
#       cd /home/levi/Code/ESE_1110_Final_Project
#       python pixels_test.py
#   Press Ctrl+C to stop it at any time.
#
# WHAT THIS PROGRAM DOES, IN PLAIN ENGLISH ("option 1: the Pi stays on")
#   The Pi never sleeps or restarts. The program has two modes and switches
#   between them forever:
#
#   IDLE mode  (almost no CPU use)
#     1. Looks at the quiet room for a couple of seconds and finds its hottest pixel.
#     2. Sets a "too hot" limit a few degrees above that, and tells the sensor:
#        "pull your INT wire low if anything gets hotter than this".
#     3. Then it simply WAITS for the INT wire to go low. No polling, no
#        reading of pictures: the Pi is basically idle.
#     4. If nothing happens for RECALIBRATE_EVERY_S seconds, it re-measures the
#        room (the room slowly warms and cools during the day) and re-arms.
#
#   ACTIVE mode  (reads 10 pictures per second)
#     5. The moment INT goes low, the program switches to ACTIVE mode, switches
#        the INT trigger off, and starts reading pictures, comparing each with an
#        earlier one to detect actual motion.
#     6. When there has been no motion and nothing hot in view for
#        ACTIVE_HOLD_SECONDS, it goes back to IDLE mode (step 1).
#
#   The INT wire only knows "something hotter than the limit appeared". It
#   cannot tell motion from a warm thing sitting still. That is why the
#   picture-by-picture motion check exists: it takes over once INT fires.
#
# SAFE FIRST-TIME ORDER (recommended)
#   A) Set INT_PIN_TEST_MODE = True and run it. Wave a warm hand in front of
#      the sensor and check the INT pin flips to LOW. Then set it back to False.
#   B) Run it normally and check it goes to ACTIVE mode when you wave a hand
#      and back to IDLE mode after you leave.
# =============================================================================

import time
from collections import deque

from Thermal import Thermal


# =============================================================================
# SETTINGS  --  THIS IS THE SECTION YOU EDIT. Everything below it is the logic.
# =============================================================================

# ---------------------------- SENSOR CONNECTION ------------------------------

# Which I2C bus the sensor's SDA/SCL wires are on.
#   3 = the new bus on pins 7 and 29 (matches the wiring diagram).
#   1 = the Pi's normal bus on pins 3 and 5 (only if you rewire the sensor
#       back, and then INT must NOT be on pin 5).
I2C_BUS = 3

# The sensor's address. 0x69 is the default for the Adafruit board. Change to
# 0x68 only if you changed the board's address jumper.
SENSOR_ADDRESS = 0x69

# How many pictures per second the sensor takes: 10 or 1.
# 10 = quick reactions. 1 = slower, so fast waving is easier to miss.
FRAMES_PER_SECOND = 10

# The Pi's GPIO number for the INT wire. 3 = pin 5. If you move the INT wire
# to another pin, put that pin's GPIO number here (and in Thermal.py if you
# also want the default changed there).
INT_GPIO_PIN = 3


# ---------------------------- MOTION DETECTION -------------------------------
# These are used in ACTIVE mode. "Motion" = at least MIN_PIXELS_CHANGED pixels
# changed by at least MOTION_THRESHOLD_C degrees between two pictures.

# How many degrees ONE pixel must change between two pictures to count as
# "changed".
#   Want it MORE sensitive (catch small/slow movements)? LOWER this: 0.7, 0.5.
#   Getting false alarms from random flicker in the readings? RAISE it: 1.5, 2.0.
# The sensor's readings jitter a little even when nothing moves, so going
# below about 0.5 will probably cause false alarms. Tune it by testing.
MOTION_THRESHOLD_C = 1.0

# How many pixels (out of 64) must change at the same time to count as motion.
#   1 = a single pixel is enough (very twitchy: one noisy pixel can fool it).
#   2 = a good starting point (a hand or person covers several pixels).
#   Raise to 3, 4, 6... to ignore small things; lower to 1 to catch tiny ones.
MIN_PIXELS_CHANGED = 2

# Which earlier picture to compare against.
#   1 = the picture just before this one (0.1 s ago at 10 fps). Good for quick
#       movement but a very SLOW-moving hand changes only a tiny bit per step.
#   5 = the picture from half a second ago (at 10 fps). More sensitive to slow
#       movement. Try 10 for one full second. Bigger = catches slower things
#       but also reacts a bit later to the very start of a movement.
COMPARE_FRAMES_BACK = 1

# How many seconds of "no motion AND nothing hot in view" before ACTIVE mode
# ends and the program goes back to IDLE mode.
#   Want it to stay alert longer after something happens? Raise it (60, 120).
#   Want it to go back to idle sooner? Lower it (10).
ACTIVE_HOLD_SECONDS = 30


# --------------------------- THE INT "TRIP WIRE" -----------------------------
# These are used in IDLE mode to set when the sensor pulls INT low.

# The "too hot" limit, in deg C. Two ways to set it:
#   None  -> AUTOMATIC (default). Every time it arms, the program looks at the
#            hottest pixel in the quiet room and adds TRIGGER_MARGIN_C. This
#            ASSUMES nothing warm is moving in view at that moment (if there
#            is movement, it just goes to ACTIVE mode instead).
#            Weak spot: a permanently hot object in view (a heater, a lamp,
#            a sunny window) raises the limit so much that a person might not
#            reach it. In that case use a fixed number instead.
#   25.0  -> FIXED number of your choice. To pick one, run the program in
#            ACTIVE mode with the grid printing, look at the typical numbers in
#            a quiet room (often 20-25), and choose a value a few degrees above
#            the hottest one but below what a person reads (a person a few
#            metres away may only read a few degrees above the wall). Test it.
TRIGGER_TEMP_C = None

# Only used when TRIGGER_TEMP_C = None. How many degrees ABOVE the quiet room's
# hottest pixel the limit is placed.
#   More sensitive (triggers for smaller warm things, more false alarms):
#       lower it, e.g. 2.0. Keep it BIGGER than TRIGGER_HYSTERESIS_C below, or
#       the sensor may trigger on its own as soon as it is armed.
#   Less sensitive (only triggers for something clearly warm): raise it, e.g. 5.0.
TRIGGER_MARGIN_C = 3.0

# The "too cold" limit, in deg C. 0.0 = never trigger on cold things.
# Set e.g. 10.0 if you also want to trigger for something cold (ice, a cold
# drink). Keep it at 0.0 or above (see the note in Thermal.py).
TRIGGER_LOWER_LIMIT_C = 0.0

# Safety margin that stops the INT wire flickering when a pixel sits right at
# the limit. 1.0 is fine. Raise it for a "stickier" trigger. Keep it smaller
# than TRIGGER_MARGIN_C.
TRIGGER_HYSTERESIS_C = 1.0

# How many pictures to look at to find the quiet room's hottest pixel.
# 20 pictures = 2 seconds at 10 fps.
#   More = a more careful (usually higher) baseline. Fewer = quicker.
BASELINE_FRAMES = 20

# How often (in seconds) IDLE mode re-measures the room and re-arms the sensor
# if nothing has happened. The room's temperature drifts through the day
# (sun, heating, cooling), and in AUTOMATIC mode the limit should follow it.
#   Faster drift in your room? Lower it (60). Very stable room? Raise it (900).
# Has no effect if TRIGGER_TEMP_C is a fixed number (it re-arms with the same
# limit, which does no harm).
RECALIBRATE_EVERY_S = 300


# ---------------------------- HOW TO WAIT FOR INT ----------------------------

# True  = wait on the real INT wire using the Pi's GPIO (best: nearly zero CPU).
# False = don't use the wire; instead ask the sensor over I2C every
#         FLAG_POLL_S seconds whether it has triggered (a bit more CPU, but
#         handy if the INT wire or GPIO3 is giving trouble).
# If the GPIO wait fails for any reason the program prints one warning and
# switches to the second method automatically.
USE_INT_PIN = True

# Only used for the "ask the sensor" method. Seconds between questions.
# Smaller = reacts faster but uses more CPU. 0.1 is plenty.
FLAG_POLL_S = 0.1

# WIRING TEST MODE. True = do NOT run the normal program. Instead, arm the
# sensor and print, twice a second, whether the INT wire is HIGH (quiet) or LOW
# (triggered). Hold a warm hand in front of the sensor: it should flip to LOW.
# If it never does, the INT wire isn't connected properly. Stop with Ctrl+C.
INT_PIN_TEST_MODE = False


# -------------------------------- PRINTING -----------------------------------

# How often to print the full 8x8 grid of temperatures while ACTIVE, in seconds.
#   1.0 = once per second. 0.1 = every picture at 10 fps (a LOT of text).
#   None = never print the grid.
PRINT_FRAME_EVERY_SECONDS = 1.0

# Don't print a "MOTION" line more often than this many seconds, otherwise you
# get ten lines per second during movement.
PRINT_MOTION_EVERY_SECONDS = 1.0


# =============================================================================
# END OF SETTINGS. The rest is the program logic: you shouldn't need to edit it.
# =============================================================================

FRAME_PERIOD_S = 1.0 / FRAMES_PER_SECOND   # seconds between pictures
_pin_ok = USE_INT_PIN                      # turns False if the GPIO wait fails


def stamp():
    """Current time as HH:MM:SS for the printed messages."""
    return time.strftime("%H:%M:%S")


def print_frame(pixels):
    """Prints the 8x8 grid of temperatures."""
    print("[")
    for r in range(8):
        print(", ".join("{:.2f}".format(v) for v in pixels[r * 8:(r + 1) * 8]))
    print("]")
    print()


def count_changed_pixels(old, new):
    """
    Compares two pictures. Returns (how many pixels changed by at least
    MOTION_THRESHOLD_C, the single biggest change in degrees).
    """
    changed = 0
    biggest = 0.0
    for a, b in zip(old, new):
        diff = abs(b - a)
        if diff >= MOTION_THRESHOLD_C:
            changed += 1
        if diff > biggest:
            biggest = diff
    return changed, biggest


# -----------------------------------------------------------------------------
# HOOKS: places where you can plug in your own actions later
# -----------------------------------------------------------------------------
def on_trigger(sensor, pixels):
    """
    Runs ONCE each time ACTIVE mode begins (the sensor tripped, or motion was
    seen while calibrating). `pixels` is the first picture of the event.
    >>> FUTURE: start the Pi camera recording here, send a notification, or
    >>> open a new CSV file (you mentioned wanting a CSV per sensing event).
    """
    pass


def on_active_end(sensor):
    """
    Runs ONCE when ACTIVE mode ends and the program returns to IDLE mode.
    >>> FUTURE: stop the camera / close the CSV file here.
    """
    pass


# -----------------------------------------------------------------------------
# IDLE MODE
# -----------------------------------------------------------------------------
def measure_baseline_and_threshold(sensor):
    """
    Looks at the room for BASELINE_FRAMES pictures.
    Returns (hottest pixel seen, trigger limit in deg C, whether movement was
    seen while measuring).
    """
    hottest = -1000.0
    previous = None
    disturbed = False
    for _ in range(BASELINE_FRAMES):
        pixels = sensor.read_pixels()
        hottest = max(hottest, max(pixels))
        if previous is not None:
            changed, _ = count_changed_pixels(previous, pixels)
            if changed >= MIN_PIXELS_CHANGED:
                disturbed = True
        previous = pixels
        time.sleep(FRAME_PERIOD_S)
    threshold = (hottest + TRIGGER_MARGIN_C) if TRIGGER_TEMP_C is None else TRIGGER_TEMP_C
    return hottest, threshold, disturbed


def arm_sensor(sensor, threshold):
    """Gives the sensor its limits and switches the INT pin on."""
    sensor.set_interrupt_levels(threshold, TRIGGER_LOWER_LIMIT_C, TRIGGER_HYSTERESIS_C)
    sensor.clear_interrupt()        # start with a clean record
    sensor.enable_interrupt(absolute_mode=True)


def wait_for_trigger(sensor, timeout_s):
    """
    Waits up to timeout_s seconds for the sensor to trigger.
    Returns True if it triggered, False if the time ran out.
    Uses the INT wire if possible, otherwise asks the sensor over I2C.
    """
    global _pin_ok
    if _pin_ok:
        try:
            return sensor.wait_for_int(timeout_s)
        except Exception as err:
            print("[{}] WARNING: waiting on the INT pin failed ({}). Switching to "
                  "asking the sensor every {} s instead.".format(stamp(), err, FLAG_POLL_S))
            _pin_ok = False
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if sensor.interrupt_flag():
            return True
        time.sleep(FLAG_POLL_S)
    return False


def idle_mode(sensor):
    """
    IDLE mode: arm the sensor and wait. Returns the trigger limit that was in
    force when something happened, so ACTIVE mode can use it too.
    """
    while True:
        hottest, threshold, disturbed = measure_baseline_and_threshold(sensor)
        if disturbed:
            print("[{}] Movement seen while measuring the room: going straight to "
                  "ACTIVE mode.".format(stamp()))
            return threshold

        arm_sensor(sensor, threshold)
        print("[{}] IDLE: armed. Hottest pixel in the quiet room {:.2f} C, trigger limit "
              "{:.2f} C ({}). Waiting for something to trip it ({}).".format(
                  stamp(), hottest, threshold,
                  "fixed by TRIGGER_TEMP_C" if TRIGGER_TEMP_C is not None
                  else "automatic: hottest + {} C".format(TRIGGER_MARGIN_C),
                  "listening on the INT pin" if _pin_ok else "asking the sensor over I2C"))

        if wait_for_trigger(sensor, RECALIBRATE_EVERY_S):
            pixels = sensor.read_pixels()
            print("[{}] TRIGGERED: hottest pixel {:.2f} C, coldest {:.2f} C.".format(
                stamp(), max(pixels), min(pixels)))
            return threshold

        print("[{}] Nothing happened for {} s. Re-measuring the room.".format(
            stamp(), RECALIBRATE_EVERY_S))


# -----------------------------------------------------------------------------
# ACTIVE MODE
# -----------------------------------------------------------------------------
def active_mode(sensor, threshold):
    """
    ACTIVE mode: read pictures at full speed and look for motion until it has
    been quiet for ACTIVE_HOLD_SECONDS.
    """
    sensor.disable_interrupt()   # switch the trip wire off while we watch directly
    sensor.clear_interrupt()
    history = deque(maxlen=COMPARE_FRAMES_BACK + 1)   # the most recent pictures
    last_activity = time.time()
    last_frame_print = 0.0
    last_motion_print = 0.0
    first = True

    print("[{}] ACTIVE: watching for motion. Back to IDLE after {} s of quiet.".format(
        stamp(), ACTIVE_HOLD_SECONDS))

    while True:
        pixels = sensor.read_pixels()
        now = time.time()
        history.append(pixels)

        if first:
            on_trigger(sensor, pixels)
            first = False

        moving = False
        changed, biggest = 0, 0.0
        if len(history) == history.maxlen:        # have enough pictures to compare
            changed, biggest = count_changed_pixels(history[0], pixels)
            moving = changed >= MIN_PIXELS_CHANGED

        hot = max(pixels) >= threshold            # something warm is still in view

        if moving or hot:
            last_activity = now

        if moving and now - last_motion_print >= PRINT_MOTION_EVERY_SECONDS:
            print("[{}] MOTION: {} pixels changed, biggest change {:.2f} C".format(
                stamp(), changed, biggest))
            last_motion_print = now
            # >>> FUTURE: log a CSV row here for each motion message.

        if (PRINT_FRAME_EVERY_SECONDS is not None
                and now - last_frame_print >= PRINT_FRAME_EVERY_SECONDS):
            print_frame(pixels)
            last_frame_print = now

        if now - last_activity >= ACTIVE_HOLD_SECONDS:
            print("[{}] Quiet for {} s. Leaving ACTIVE mode.".format(
                stamp(), ACTIVE_HOLD_SECONDS))
            on_active_end(sensor)
            return

        time.sleep(FRAME_PERIOD_S)


# -----------------------------------------------------------------------------
# WIRING TEST + MAIN
# -----------------------------------------------------------------------------
def run_int_pin_test(sensor):
    """The wiring test: arm the sensor and show the INT wire's state live."""
    print("-- INT PIN WIRING TEST (Ctrl+C to stop) --")
    print("Measuring the quiet room first: keep warm things OUT of view for "
          "{:.1f} s...".format(BASELINE_FRAMES * FRAME_PERIOD_S))
    hottest, threshold, _ = measure_baseline_and_threshold(sensor)
    print("Hottest pixel: {:.2f} C. Trigger limit: {:.2f} C.".format(hottest, threshold))
    arm_sensor(sensor, threshold)
    print("Armed. Now hold a warm hand a few cm in front of the sensor. INT should "
          "flip to LOW (triggered) and back to HIGH when you move away.")
    while True:
        time.sleep(0.5)
        pixels = sensor.read_pixels()
        flag = sensor.interrupt_flag()
        try:
            pin = sensor.int_pin_asserted()
            pin_text = "LOW (triggered)" if pin else "HIGH (quiet)"
        except Exception as err:
            pin_text = "unavailable ({})".format(err)
        print("[{}] hottest pixel {:.2f} C | limit {:.2f} C | sensor flag: {} | INT pin: {}".format(
            stamp(), max(pixels), threshold, "ON " if flag else "off", pin_text))
        sensor.clear_interrupt()   # release it so the next line shows fresh info


def main():
    sensor = Thermal(bus=I2C_BUS, addr=SENSOR_ADDRESS,
                     fps=FRAMES_PER_SECOND, int_gpio=INT_GPIO_PIN)
    time.sleep(0.1)  # let sensor boot up
    print("-- AMG8833 motion monitor (Raspberry Pi 4, stays on, INT-driven) --")
    print("I2C bus {}  |  {} frames/s  |  INT on GPIO{}".format(
        I2C_BUS, FRAMES_PER_SECOND, INT_GPIO_PIN))
    try:
        if INT_PIN_TEST_MODE:
            run_int_pin_test(sensor)
        else:
            while True:
                threshold = idle_mode(sensor)
                active_mode(sensor, threshold)
    except KeyboardInterrupt:
        print("\nStopped with Ctrl+C.")
    finally:
        try:
            sensor.disable_interrupt()   # don't leave the INT pin armed by accident
            sensor.clear_interrupt()
        except Exception:
            pass
        sensor.close()


if __name__ == "__main__":
    main()