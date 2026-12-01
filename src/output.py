"""what the alarm shows and plays: one rgb led and a siren on the bluetooth speaker

the led is shared. blinking red = alert, solid green / red for FLASH_TIME s = card ok /
rejected. a card flash covers the alert blinking for a moment, then it comes back.

the siren plays on the pi's default audio output, so the bluetooth speaker has to be
connected and set as the default (see README).
"""

import threading
from pathlib import Path
from subprocess import DEVNULL, Popen, TimeoutExpired
from gpiozero import RGBLED

AUDIO_FILE = Path(__file__).resolve().parent.parent / "media" / "intruder.mp3"

RED_PIN = 18
GREEN_PIN = 23
BLUE_PIN = 24
COMMON_ANODE = False # ours is common cathode (long leg to GND)

Color = tuple[int, int, int]
OFF: Color = (0, 0, 0)
RED: Color = (1, 0, 0)
GREEN: Color = (0, 1, 0)

FLASH_TIME = 1.0 # s a card flash lasts

class StatusLed:
    def __init__(self) -> None:
        # pwm off: we only use full colors, and software pwm flickers
        self.led = RGBLED(RED_PIN, GREEN_PIN, BLUE_PIN, active_high=not COMMON_ANODE, pwm=False)
        self._lock = threading.Lock() # alarm thread vs flash timer
        self._alerting = False
        self._flash: threading.Timer | None = None # running card flash
        self._closed = False

    def alert(self, on: bool) -> None:
        with self._lock:
            self._alerting = on
            if self._flash is None: # otherwise the flash shows it when it's done
                self._show()

    def flash(self, color: Color) -> None:
        with self._lock:
            if self._closed: return
            if self._flash is not None:
                self._flash.cancel()
            self.led.color = color # also stops the blinking
            timer = threading.Timer(FLASH_TIME, lambda: self._flash_done(timer))
            timer.daemon = True
            self._flash = timer
            timer.start()

    def _flash_done(self, timer: threading.Timer) -> None:
        with self._lock:
            # a newer flash may have replaced us while we waited for the lock
            if self._flash is timer:
                self._flash = None
                self._show()

    # what the led shows when no card flash is on
    def _show(self) -> None:
        if self._closed: return
        if self._alerting:
            self.led.blink(on_color=RED)
        else:
            self.led.color = OFF

    def close(self) -> None:
        with self._lock:
            if self._closed: return
            self._closed = True
            if self._flash is not None:
                self._flash.cancel()
                self._flash = None
            self.led.close()

class AlertOutput:
    def __init__(self, led: StatusLed) -> None:
        self.led = led
        self.process: Popen[bytes] | None = None

        if not AUDIO_FILE.is_file(): # mpg123 would fail without a sound (literally)
            print(f"Alert: no siren, {AUDIO_FILE} is missing")

    def on(self) -> None:
        self.led.alert(True)
        if self.process is None or self.process.poll() is not None:
            try:
                self.process = Popen(['mpg123', '-q', str(AUDIO_FILE)], stdin=DEVNULL)
            except OSError as err:
                # usually mpg123 not installed. no siren is bad, a dead alarm is worse
                print(f"Alert: siren failed ({err})")

    def off(self) -> None:
        self.led.alert(False)
        # real point of using subprocess:
        # let's us do these shenanigans to close the audio file
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except TimeoutExpired:
                self.process.kill()
                self.process.wait()
            self.process = None

class AuthOutput:
    def __init__(self, led: StatusLed) -> None:
        self.led = led

    def ok(self) -> None:
        self.led.flash(GREEN)

    def deny(self) -> None:
        self.led.flash(RED)
