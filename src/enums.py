from enum import Enum, auto

# all the various states that the system can be in
class State(Enum):
    DISARMED = auto()
    ARMED = auto()
    VERIFYING = auto()
    ALERT = auto()
    COOLDOWN = auto()


# all possible events that can happen to the system
# very likely will change
class Event(Enum):
    SCHEDULED_ARM = auto()
    SCHEDULED_DISARM = auto()
    RFID_SCAN = auto()
    TRIP = auto()
    CONFIRM = auto()
    CLEAR = auto()
    TIMEOUT = auto()

    # hypothetical, for if we make rfid devices modifiable
    # DEVICE_ADDED = auto()
    # DEVICE_REMOVED = auto()

class TransceiveStatus(Enum):
    OK = auto()
    PENDING = auto()
    TIMEOUT = auto()
    COLLISION = auto()
    ERROR = auto()