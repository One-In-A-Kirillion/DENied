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
    RFID_ACCEPT = auto() # known card scanned
    RFID_REJECT = auto() # unknown card scanned
    RFID_ADD = auto() # card added to allowed list
    RFID_REMOVE = auto() # card removed from allowed list
    DASHBOARD_ARM = auto() # arm button on the dashboard
    DASHBOARD_DISARM = auto() # disarm button on the dashboard
    TRIP = auto() # thermal sensor: something warm moved
    PERSON = auto() # camera: confirmed a person (while armed and watching)
    VERDICT = auto() # the check of a trigger finished (the result is on alarm.check)
    LATE_VERDICT = auto() # the server's verdict came after the alarm gave up waiting
    TIMEOUT = auto()

    # hypothetical, for if we make rfid devices modifiable
    # DEVICE_ADDED = 8
    # DEVICE_REMOVED = 9