from queue import Empty, SimpleQueue
import time

from notif import Notifier
from states import State, Event
from rfid import RFID
from thermal import Thermal
from camera import Camera
from clock import Clock
from output import AlertOutput, AuthOutput

TIME_FOR_VERIFY = 5
ALERT_DURATION = 30
COOLDOWN_DURATION = 60

# TODO: add flush if needed

class AlarmSystem:
    def __init__(self):
        self.events = SimpleQueue()
        self.state = State.DISARMED
        self.should_arm = False
        
        # inputs
        self.rfid = RFID(
            on_accept=self._make_event_listener(Event.RFID_ACCEPT),
            on_reject=self._make_event_listener(Event.RFID_REJECT),
            on_add=self._make_event_listener(Event.RFID_ADD),
            on_remove=self._make_event_listener(Event.RFID_REMOVE)
        )
        self.camera = Camera(
            on_confirm=self._make_event_listener(Event.CONFIRM),
            on_clear=self._make_event_listener(Event.CLEAR)
        )
        self.thermal = Thermal(
            on_trip=self._make_event_listener(Event.TRIP)
        )
        self.clock = Clock(
            on_start=self._make_event_listener(Event.SCHEDULED_ARM),
            on_end=self._make_event_listener(Event.SCHEDULED_DISARM)
        )

        # outputs
        self.alert = AlertOutput()
        self.auth = AuthOutput() # green/red led for scans
        self.notifier = Notifier()


        self.handlers = {
            State.DISARMED:     self.do_disarmed,
            State.ARMED:        self.do_armed,
            State.VERIFYING:    self.do_verifying,
            State.ALERT:        self.do_alert,
            State.COOLDOWN:     self.do_cooldown
        }

    def get_event(self, timeout):
        event = self.events.get(block=(timeout != 0), timeout=timeout)

        match event:
            case Event.SCHEDULED_ARM:
                self.should_arm = True
            case Event.SCHEDULED_DISARM:
                self.should_arm = False
            case Event.DASHBOARD_ARM:
                self.should_arm = True
            case Event.DASHBOARD_DISARM:
                self.should_arm = False
            case Event.RFID_ACCEPT:
                self.should_arm = (self.state == State.DISARMED)
                self.auth.ok()
            case Event.RFID_REJECT:
                self.auth.deny()

        return event

    # resume the latest requested arming state
    def idle_state(self):
        return State.ARMED if self.should_arm else State.DISARMED

    # helper function to provide components with consistent way of creating events
    def _make_event_listener(self, event):
        return lambda *_: self.events.put(event)

    def wait_for_event(self, timeout = None):
        try:
            return self.get_event(timeout = timeout)
        except Empty:
            return Event.TIMEOUT



    # main loop
    # though there appears to be no wait here, the handler function will
    # actually hang on an `events.get()` somewhere, waiting for the next
    # event to fire
    def run(self):
        self.rfid.start() # reader doesn't scan until started

        try:
            while True:
                next_state = self.handlers[self.state]()

                print(f"{self.state.name} -> {next_state.name}")

                self.state = next_state
        finally:
            self.rfid.close()

    def do_disarmed(self):
        while True:
            event = self.wait_for_event()
            match event:
                case Event.SCHEDULED_ARM:
                    return State.ARMED
                case Event.DASHBOARD_ARM:
                    return State.ARMED
                case Event.RFID_ACCEPT:
                    return State.ARMED

    def do_armed(self):
        self.thermal.activate()

        try:
            while True:
                event = self.wait_for_event()
                match event:
                    case Event.SCHEDULED_DISARM:
                        return State.DISARMED
                    case Event.DASHBOARD_DISARM:
                        return State.DISARMED
                    case Event.RFID_ACCEPT:
                        return State.DISARMED
                    case Event.TRIP:
                        return State.VERIFYING

        finally:
            self.thermal.deactivate()

    def do_verifying(self):
        end_time = time.monotonic() + TIME_FOR_VERIFY

        try:
            self.camera.activate()
            while True:
                remaining = end_time - time.monotonic()
                if remaining <= 0:
                    return self.idle_state()

                event = self.wait_for_event(remaining)
                match event:
                    case Event.RFID_ACCEPT:
                        return State.DISARMED
                    case Event.DASHBOARD_DISARM:
                        return State.DISARMED
                    case Event.CLEAR:
                        return self.idle_state()
                    case Event.TIMEOUT:
                        return self.idle_state()
                    case Event.CONFIRM:
                        return State.ALERT
        finally:
            self.camera.deactivate()

    def do_alert(self):
        self.alert.on()
        end_time = time.monotonic() + ALERT_DURATION

        try:
            image = self.camera.last_image()
            self.notifier.send("Intruder detected", image)

            while True:
                remaining = end_time - time.monotonic()

                if remaining <= 0:
                    return State.COOLDOWN

                event = self.wait_for_event(remaining)
                match event:
                    case Event.RFID_ACCEPT:
                        return State.DISARMED
                    case Event.DASHBOARD_DISARM:
                        return State.DISARMED
                    case Event.TIMEOUT:
                        return State.COOLDOWN
        finally:
            self.alert.off()

    def do_cooldown(self):
        end_time = time.monotonic() + COOLDOWN_DURATION

        while True:
            remaining = end_time - time.monotonic()

            if remaining <= 0:
                return self.idle_state()

            event = self.wait_for_event(remaining)

            match event:
                case Event.RFID_ACCEPT:
                    return State.DISARMED
                case Event.DASHBOARD_DISARM:
                    return State.DISARMED
                case Event.TIMEOUT:
                    return self.idle_state()