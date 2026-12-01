"""the brain, made from a queue and a state machine

how it works:
    everything that can happen (card scans, sensor trips, the schedule, dashboard
    buttons, timeouts) becomes an Event dropped in self.events. each input's
    callback just does events.put(...) so none of them can stall the alarm.
    run() is a loop: every state has a do_<state>() function that waits on the
    queue and returns the NEXT state when something it cares about shows up.
    events a state doesn't care about are just ignored.

states:
    DISARMED   nothing is watching. card, schedule start or dashboard -> ARMED
    ARMED      thermal sensor is on. a trip -> VERIFYING.
               card, schedule end or dashboard -> DISARMED
    VERIFYING  camera looks for a person for TIME_FOR_VERIFY seconds.
               person confirmed -> ALERT. no person / out of time -> back to idle_state().
               card or dashboard disarm -> DISARMED
    ALERT      siren + led on, phone notification with the photo goes out.
               after ALERT_DURATION -> COOLDOWN. card or dashboard disarm -> DISARMED
    COOLDOWN   stays quiet for COOLDOWN_DURATION so one intruder doesn't spam you,
               then idle_state(). card or dashboard disarm -> DISARMED

should_arm / idle_state():
    schedule and dashboard events set should_arm even when we're busy (verifying,
    alert, cooldown). when those states end they go to idle_state(), which is
    ARMED if should_arm else DISARMED, so the latest request wins.
    a card scan flips it: scanning while DISARMED means arm, any other state means disarm.

rfid events (the reader is in rfid.py):
    RFID_ACCEPT flashes green and arms/disarms. RFID_REJECT flashes red.
    RFID_ADD / RFID_REMOVE are from manage mode. every one of them is also
    logged to the dashboard through the notifier, with the card's uid.

stale events: a sensor can queue an event right before it gets switched off. when
ARMED and VERIFYING start we flush() old TRIP / CONFIRM / CLEAR events, otherwise
a leftover confirm would set off the alert instantly. scans, schedule and dashboard
events are never thrown away.

shutdown: ctrl+c (handled in main.py) ends run(), and its finally calls shutdown(),
which closes the rfid reader and thermal sensor and switches the camera and alert off.
"""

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

# events that come from the sensors. if they show up late (queued before a sensor
# got deactivated) they're stale and need to be thrown out
SENSOR_EVENTS = (Event.TRIP, Event.CONFIRM, Event.CLEAR)

class AlarmSystem:
    def __init__(self):
        self.events = SimpleQueue()
        self.state = State.DISARMED
        self.should_arm = False
        
        # inputs
        self.rfid = RFID(
            on_accept=self._make_card_listener(Event.RFID_ACCEPT, "Card accepted"),
            on_reject=self._make_card_listener(Event.RFID_REJECT, "Unknown card scanned"),
            on_add=self._make_card_listener(Event.RFID_ADD, "Card added"),
            on_remove=self._make_card_listener(Event.RFID_REMOVE, "Card removed")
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

    # same as above, but for rfid: logs the card to the dashboard, then queues the event
    # rfid callbacks get the card's uid, which the plain listener just throws away
    def _make_card_listener(self, event, message):
        def listener(uid):
            self.notifier.log(f"{message} ({uid.hex(' ').upper()})")
            self.events.put(event)
        return listener

    # throws out every queued event of the given types and keeps the rest
    # (only the main loop reads from the queue, so nothing gets read mid-flush.
    # an event that lands during the flush might end up ahead of a kept one,
    # which is fine since none of the events we keep depend on order)
    def flush(self, *stale):
        keep = []
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if event not in stale:
                keep.append(event)

        for event in keep:
            self.events.put(event)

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
            self.shutdown()

    # closes everything that holds hardware. each step is separate so that
    # one failing doesn't stop the rest from being cleaned up
    def shutdown(self):
        for name, cleanup in (
            ("rfid", self.rfid.close),
            ("thermal", self.thermal.close),
            ("camera", self.camera.deactivate),
            ("alert", self.alert.off),
        ):
            try:
                cleanup()
            except Exception as err:
                print(f"shutdown: {name} failed to close ({err})")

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
        self.flush(*SENSOR_EVENTS) # old trips from last time shouldn't count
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
            self.flush(*SENSOR_EVENTS) # same, an old confirm would instantly cause an alert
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