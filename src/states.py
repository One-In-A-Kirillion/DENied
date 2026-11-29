from enum import Enum

# all the various states that the system can be in
class State(Enum):
    DISARMED = 1
    ARMED = 2
    VERIFYING = 3
    COOLDOWN = 4
    ALERT = 5


# all possible events that can happen to the system
# very likely will change
class Event(Enum):
    DAY = 1
    NIGHT = 2
    RFID_SCANNED = 3
    TRIP = 4
    CONFIRM = 5
    CLEAR = 6
    TIMEOUT = 7
    DEVICE_ADDED = 8
    DEVICE_REMOVED = 9