import subprocess

from gpiozero import MotionSensor, LED
from pathlib import Path

from src.alarm import AlarmSystem
from states import State

# ===== PARAMETER DECLARATION =====
audio_file = Path(__file__).parent / "intruder.mp3"

# Initialize PIR sensor on GPIO 17
pir = MotionSensor(17)

RED = LED(5)    #red
BLU = LED(6)    #blue
GRN = LED(13)   #green
YLW = LED(19)   #yellow
WHI = LED(26)   #white
# ===== END PARAMETER DECLARATION =====



# ===== THE CODE =====
print("PIR program started!")
print("Monitoring GPIO 17...")

audio_process = None
prev_state = AlarmSystem.State
curr_state = AlarmSystem.State


def stateToLED(s: State): #returns the led pin corresponding to the state
    match s:
        case State.DISARMED:
            return WHI
        case State.ARMED:
            return GRN
        case State.ALERT:
            return RED
        case State.VERIFYING:
            return BLU
        case State.COOLDOWN:
            return YLW
    return None #!!! should never reach this point due to the match case covering all possible State values !!!
    # if STL returns None you have a big problem!

while True:
    curr_state = AlarmSystem.State
    if curr_state != prev_state:
        stateToLED(prev_state).off()
        stateToLED(curr_state).on()
        prev_state = curr_state

    match curr_state:
        case State.ALERT:
            # Description: Continually repeats the audio file until the state is no longer ALERT.

            # Technical Notes:
            # automatically short circuits if a_p is None, preventing a None.poll().
            # .poll() returns None when audio is still playing.
            if audio_process is None or audio_process.poll() is not None:
                audio_process = subprocess.Popen(["mpg123", "-q", str(audio_file)])

        case State.COOLDOWN:
            # Description: Allows the audio file from the ALERT state to finish playing, then turns it off
            # (sets audio_process to None).

            # Design notes:
            # If desired, we can also have the audio file continue to play during COOLDOWN or
            # stop some time (e.g. 20 seconds) after entering COOLDOWN state, or
            # stop immediately once entering COOLDOWN.

            # Technical note: No need to check for (audio_process is not None) as ALERT will ensure audio_process
            # is never None by the time the State shifts to COOLDOWN.
            if audio_process.poll() is not None: #if the file is done playing
                audio_process = None

        case state if type(state) == State:
            audio_process = None



