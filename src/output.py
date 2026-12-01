from pathlib import Path
from subprocess import DEVNULL, Popen, TimeoutExpired
from gpiozero import LED, Buzzer

# ? should it be multiple leds, an rgb led, or as it is now?

AUDIO_FILE = Path(__file__).resolve().parent.parent / "media" / "intruder.mp3"

ALERT_LED_PIN = 5
BUZZER_PIN = 17

OK_LED_PIN = 13
DENY_LED_PIN = 14

SPEAKER_SET = True

class AlertOutput:
    def __init__(self) -> None:
        self.led = LED(ALERT_LED_PIN)
        self.process: Popen[bytes] | None = None

        if SPEAKER_SET:
            self.process = None
            if not AUDIO_FILE.is_file(): # mpg123 would fail without a sound (literally)
                print(f"Alert: no siren, {AUDIO_FILE} is missing")
        else:
            self.buzzer = Buzzer(BUZZER_PIN)

    def on(self) -> None:
        self.led.blink()
        if SPEAKER_SET:
            if self.process is None or self.process.poll() is not None:
                try:
                    self.process = Popen(['mpg123', '-q', str(AUDIO_FILE)], stdin=DEVNULL)
                except OSError as err:
                    # usually mpg123 not installed. no siren is bad, a dead alarm is worse
                    print(f"Alert: siren failed ({err})")
        else:
            self.buzzer.beep()

    def off(self) -> None:
        self.led.off()
        if SPEAKER_SET:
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
        else:
            self.buzzer.off()

class AuthOutput:
    def __init__(self) -> None:
        self.ok_led = LED(OK_LED_PIN)
        self.deny_led = LED(DENY_LED_PIN)

    def ok(self) -> None:
        self.deny_led.off()
        self.ok_led.blink(n=1)

    def deny(self) -> None:
        self.ok_led.off()
        self.deny_led.blink(n=1)