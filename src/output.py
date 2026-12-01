from pathlib import Path
from subprocess import Popen
from gpiozero import LED, Buzzer

# ? should it be multiple leds, an rgb led, or as it is now?

AUDIO_FILE = Path(__file__).parent / "media" / "intruder.mp3"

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
        else:
            self.buzzer = Buzzer(BUZZER_PIN)

    def on(self) -> None:
        self.led.blink()
        if SPEAKER_SET:
            if self.process is None or self.process.poll() is not None:
                self.process = Popen(['mpg123', '-q', str(AUDIO_FILE)])
        else:
            self.buzzer.beep()

    def off(self) -> None:
        self.led.off()
        if SPEAKER_SET:
            # real point of using subprocess:
            # let's us do these shenanigans to close the audio file
            if self.process is not None:
                self.process.terminate()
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