from queue import Empty, SimpleQueue
import time

from states import State, Event
from threading import Thread
from rfid import RFIDReader

TIME_FOR_VERIFY = 5
ALERT_DURATION = 30
COOLDOWN_DURATION = 60

class AlarmSystem:
    def __init__(self):
        self.events = SimpleQueue()
        self.state = State.DISARMED
        self.should_arm = False
        
        # inputs
        self.rfid = RFID(
            on_scan=self._make_event_listener(Event.RFID_SCAN)
        )
        self.camera = Camera(
            on_confirm=self._make_event_listener(Event.CONFIRM),
            on_clear=self._make_event_listener(Event.CLEAR)
        )
        self.thermal = Thermal(
            on_trip=self._make_event_listener(Event.TRIP)
        )
        self.clock = Clock(
            on_day=self._make_event_listener(Event.DAY),
            on_night=self._make_event_listener(Event.NIGHT)
        )

        # outputs
        self.alert = AlertOutput()
        self.notifier = Notifier()


        self.handlers = {
            State.DISARMED:     self.do_disarmed,
            State.ARMED:        self.do_armed,
            State.VERIFYING:    self.do_verifying,
            State.ALERT:        self.do_alert,
            State.COOLDOWN:     self.do_cooldown
        }

        Thread(target=self._rfid_thread, daemon=True).start()

    def get_event(self, timeout):
        event = self.events.get(timeout == 0, timeout)

        match event:
            case Event.SCHEDULED_ARM:
                self.want_armed = True
            case Event.SCHEDULED_DISARM:
                self.want_armed = False

        return event

    def idle_state(self):
        return State.ARMED if self.want_armed else State.DISARMED

    def _rfid_thread(self):
        while True:
            uid = self.rfid.read_blocking()
            if uid in self.authorized_uids:
                self.events.put(Event.RFID_SCAN)

    # helper function to provide components with consistent way of creating events
    def _make_event_listener(self, event):
        return lambda *_: self.events.put(event)

    def wait_for_event(self, timeout = None):
        try:
            return self.get_event(timeout = timeout)
        except Empty:
            return Event.TIMEOUT

    # removes all events from the queue (for state transitions)
    def clear_events(self):
        while True:
            try:
                self.get_event(0)
            except Empty:
                return

    # main loop
    # though there appears to be no wait here, the handler function will
    # actually hang on an `events.get()` somewhere, waiting for the next
    # event to fire
    def run(self):
        while True:
            next_state = self.handlers[self.state]()

            print(f"{self.state.name} -> {next_state.name}")

            self.state = next_state

    def do_disarmed(self):
        self.clear_events()

        while True:
            event = self.wait_for_event()
            match event:
                case Event.SCHEDULED_ARM:
                    return State.ARMED
                case Event.RFID_SCAN:
                    self.want_armed = True
                    return State.ARMED

    def do_armed(self):
        self.clear_events()

        self.thermal.activate()

        try:
            while True:
                event = self.wait_for_event()
                match event:
                    case Event.SCHEDULED_DISARM:
                        return State.DISARMED
                    case Event.RFID_SCAN:
                        self.want_armed = False
                        return State.DISARMED
                    case Event.TRIP:
                        return State.VERIFYING

        finally:
            self.thermal.deactivate()

    def do_verifying(self):
        self.clear_events()
        end_time = time.monotonic() + TIME_FOR_VERIFY

        try:
            self.camera.activate()
            while True:
                remaining = end_time - time.monotonic()
                if remaining <= 0:
                    return self.idle_state()

                event = self.wait_for_event(remaining)
                match event:
                    case Event.RFID_SCAN:
                        self.want_armed = False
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
        self.clear_events()
        end_time = time.monotonic() + ALERT_DURATION

        try:
            image = self.camera.last_image()
            self.alert.on()
            self.notifier.send("Intruder detected", image)

            while True:
                remaining = end_time - time.monotonic()

                if remaining <= 0:
                    return State.COOLDOWN

                event = self.wait_for_event(remaining)
                match event:
                    case Event.RFID_SCAN:
                        self.want_armed = False
                        return State.DISARMED
                    case Event.TIMEOUT:
                        return State.COOLDOWN
        finally:
            self.alert.off()

    def do_cooldown(self):
        self.clear_events()
        end_time = time.monotonic() + COOLDOWN_DURATION

        while True:
            remaining = end_time - time.monotonic()

            if remaining <= 0:
                return self.idle_state()

            event = self.wait_for_event(remaining)

            match event:
                case Event.RFID_SCAN:
                    self.want_armed = False
                    return State.DISARMED
                case Event.TIMEOUT:
                    return self.idle_state()