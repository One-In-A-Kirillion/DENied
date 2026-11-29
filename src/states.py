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
    SCHEDULED_ARM = 1
    SCHEDULED_DISARM = 2
    RFID_SCAN = 3
    TRIP = 4
    CONFIRM = 5
    CLEAR = 6
    TIMEOUT = 7

    # hypothetical, for if we make rfid devices modifiable
    # DEVICE_ADDED = 8
    # DEVICE_REMOVED = 9