from queue import Empty, SimpleQueue

from states import State, Event
from threading import Thread
from rfid import RFIDReader

class AlarmSystem:
    def __init__(self):
        self.events = SimpleQueue()
        self.state = State.DISARMED
        self.should_arm = False
        
        # all the components: inputs first, then outputs (which are tied together)
        self.rfid = RFID(
            on_scan=self._notifier(Event.RFID_SCAN)
        )
        self.camera = Camera(
            on_confirm=self._notifier(Event.CONFIRM),
            on_clear=self._notifier(Event.CLEAR)
        )
        self.thermal = Thermal(
            on_trip=self._notifier(Event.TRIP)
        )
        self.clock = Clock(
            on_day=self._notifier(Event.DAY),
            on_night=self._notifier(Event.NIGHT)
        )

        self.alert = AlertOutput()

        self.handlers = {
            State.DISARMED:     self.do_disarmed,
            State.ARMED:        self.do_armed,
            State.VERIFYING:    self.do_verifing,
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
    def _notifier(self, event):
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
                self.events.get_nowait()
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

        # ! NEED TO ADD CODE TO CHANGE ACTIVE COMPONENTS

        while True:
            event = self.wait_for_event()
            match event:
                case Event.SCHEDULED_ARM:
                    return State.ARMED
                case Event.RFID_SCAN:
                    return State.ARMED