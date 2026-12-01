"""the brain, made from a queue and a state machine
how it works:
    everything that happens (card scan, sensor trip, schedule, dashboard, timeout)
    becomes an Event in self.events. input callbacks just events.put(...), so
    they can't stall the alarm. run() loops over do_<state>() functions, each
    waits on the queue and returns the next state. events a state doesn't
    care about are ignored.

states:
    DISARMED   nothing watching. card / schedule / dashboard -> ARMED
    ARMED      thermal on (EXIT_DELAY s after arming, so you can leave).
               trip -> VERIFYING. card / schedule / dashboard -> DISARMED
    VERIFYING  camera looks for a person, TIME_FOR_VERIFY s (camera's CHECK_DURATION
               + a few s to open the webcam). person -> ALERT, else idle_state().
               card / dashboard -> DISARMED
    ALERT      siren + led, phone notification with photo. ALERT_DURATION s -> COOLDOWN.
               card / dashboard -> DISARMED
    COOLDOWN   quiet for COOLDOWN_DURATION s, then idle_state().
               card / dashboard -> DISARMED

idle_state(): schedule and dashboard events set should_arm even while busy.
    when a timed state ends it returns ARMED if should_arm else DISARMED.
    a card scan sets it: scanned while DISARMED = arm, any other state = disarm.

rfid events: ACCEPT arms/disarms + green flash, REJECT red flash. ADD/REMOVE come
    from manage mode. all four get logged to the dashboard with the uid.

stale events: a sensor can queue an event just before it's switched off. ARMED and
    VERIFYING flush() old TRIP/CONFIRM/CLEAR on entry (a leftover confirm would
    set off the alert). other events are never thrown away.

shutdown: ctrl+c (main.py) ends run(); its finally runs shutdown(), which closes
    rfid + thermal and switches camera + alert off.
"""

from collections.abc import Callable
from queue import Empty, SimpleQueue
import time

from notif import Notifier
from states import State, Event
from rfid import RFID
from thermal import Thermal
from camera import Camera, CHECK_DURATION
from clock import Clock
from output import AlertOutput, AuthOutput

EXIT_DELAY = 10 # s after arming before thermal goes live
TIME_FOR_VERIFY = CHECK_DURATION + 4 # +4 s for the webcam to open
ALERT_DURATION = 30
COOLDOWN_DURATION = 30

# sensor events. late ones (queued before the sensor was switched off) are stale
SENSOR_EVENTS = (Event.TRIP, Event.CONFIRM, Event.CLEAR)

class AlarmSystem:
    def __init__(self) -> None:
        self.events: SimpleQueue[Event] = SimpleQueue()
        self.state = State.DISARMED
        self.should_arm = False
        self.previous_state = State.DISARMED # state we were in before the current one
        
        # inputs
        self.rfid = RFID(
            on_accept=self._make_card_listener(Event.RFID_ACCEPT, "Card accepted"),
            on_reject=self._make_card_listener(Event.RFID_REJECT, "Unknown card scanned"),
            on_add=self._make_card_listener(Event.RFID_ADD, "Card added"),
            on_remove=self._make_card_listener(Event.RFID_REMOVE, "Card removed")
        )
        self.camera = Camera(
            on_confirm=self._make_event_listener(Event.CONFIRM),
            on_clear=self._make_event_listener(Event.CLEAR),
            on_error=self._log_problem
        )
        self.thermal = Thermal(
            on_trip=self._make_event_listener(Event.TRIP),
            on_error=self._log_problem
        )
        self.clock = Clock(
            on_start=self._make_event_listener(Event.SCHEDULED_ARM),
            on_end=self._make_event_listener(Event.SCHEDULED_DISARM)
        )

        # outputs
        self.alert = AlertOutput()
        self.auth = AuthOutput() # green/red led for scans
        self.notifier = Notifier()


        self.handlers: dict[State, Callable[[], State]] = {
            State.DISARMED:     self.do_disarmed,
            State.ARMED:        self.do_armed,
            State.VERIFYING:    self.do_verifying,
            State.ALERT:        self.do_alert,
            State.COOLDOWN:     self.do_cooldown
        }

    def get_event(self, timeout: float | None) -> Event:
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
            case _:
                pass

        return event

    # resume the latest requested arming state
    def idle_state(self) -> State:
        return State.ARMED if self.should_arm else State.DISARMED

    # helper function to provide components with consistent way of creating events
    def _make_event_listener(self, event: Event) -> Callable[..., None]:
        def listener(*_: object) -> None:
            self.events.put(event)
        return listener

    # sensor problems: dashboard log only, never an alert
    def _log_problem(self, message: str) -> None:
        self.notifier.log(message, title="Sensor problem")

    # rfid version: logs the card (uid) to the dashboard, then queues the event
    def _make_card_listener(self, event: Event, message: str) -> Callable[[bytes], None]:
        def listener(uid: bytes) -> None:
            self.notifier.log(f"{message} ({uid.hex(' ').upper()})")
            self.events.put(event)
        return listener

    # drop queued events of these types, keep the rest. order of kept ones vs
    # events arriving mid-flush can change, which doesn't matter here
    def flush(self, *stale: Event) -> None:
        keep: list[Event] = []
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if event not in stale:
                keep.append(event)

        for event in keep:
            self.events.put(event)

    def wait_for_event(self, timeout: float | None = None) -> Event:
        try:
            return self.get_event(timeout = timeout)
        except Empty:
            return Event.TIMEOUT



    # main loop
    # though there appears to be no wait here, the handler function will
    # actually hang on an `events.get()` somewhere, waiting for the next
    # event to fire
    def run(self) -> None:
        self.rfid.start() # reader doesn't scan until started

        try:
            while True:
                next_state = self.handlers[self.state]()

                print(f"{self.state.name} -> {next_state.name}")

                self.previous_state = self.state
                self.state = next_state
        finally:
            self.shutdown()

    # close hardware. separate steps, so one failing doesn't stop the rest
    def shutdown(self) -> None:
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

    def do_disarmed(self) -> State:
        while True:
            event = self.wait_for_event()
            match event:
                case Event.SCHEDULED_ARM:
                    return State.ARMED
                case Event.DASHBOARD_ARM:
                    return State.ARMED
                case Event.RFID_ACCEPT:
                    return State.ARMED
                case _:
                    pass

    def do_armed(self) -> State:
        self.flush(*SENSOR_EVENTS) # old trips from last time shouldn't count

        # exit delay only when just armed (from DISARMED), not after a false alarm.
        # thermal is off until then, but cards/schedule/dashboard still work
        delay = EXIT_DELAY if self.previous_state == State.DISARMED else 0
        live_at = time.monotonic() + delay
        watching = False

        try:
            while True:
                # this section allows for exit delay in loop
                timeout = None
                if not watching:
                    remaining = live_at - time.monotonic()
                    if remaining <= 0:
                        self.thermal.activate()
                        watching = True
                    else:
                        timeout = remaining

                event = self.wait_for_event(timeout)
                match event:
                    case Event.SCHEDULED_DISARM:
                        return State.DISARMED
                    case Event.DASHBOARD_DISARM:
                        return State.DISARMED
                    case Event.RFID_ACCEPT:
                        return State.DISARMED
                    case Event.TRIP:
                        return State.VERIFYING
                    case _:
                        pass

        finally:
            self.thermal.deactivate()

    def do_verifying(self) -> State:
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
                    case _:
                        pass
        finally:
            self.camera.deactivate()

    def do_alert(self) -> State:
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
                    case _:
                        pass
        finally:
            self.alert.off()

    def do_cooldown(self) -> State:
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
                case _:
                    pass