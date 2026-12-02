"""the brain, made from a queue and a state machine
how it works:
    everything that happens (card scan, sensor trip, schedule, dashboard, timeout)
    becomes an Event in self.events. input callbacks just events.put(...), so
    they can't stall the alarm. run() loops over do_<state>() functions, each
    waits on the queue and returns the next state. events a state doesn't
    care about are ignored.

states:
    DISARMED   nothing watching, camera off. card / schedule / dashboard -> ARMED
    ARMED      camera on (its video buffer fills right away). EXIT_DELAY s after arming,
               so you can leave, the thermal sensor and the camera's person detector go
               live. thermal trip or a person on camera -> VERIFYING.
               card / schedule / dashboard -> DISARMED
    VERIFYING  a check (elevate.py): a clip from a few seconds before the trigger goes to
               the server (pi-server), whose bigger model says intruder or not.
                 intruder -> ALERT (the server already sent the phone notification)
                 not      -> idle_state(), nothing sent
                 no answer in time (server down): we notify ourselves instead.
                   our camera saw someone -> ALERT + urgent notification
                   it didn't (thermal only) -> idle_state() + a quiet heads-up, no siren
               card / dashboard -> DISARMED (and the check is called off, on the server too)
    ALERT      siren + led. ALERT_DURATION s -> COOLDOWN. card / dashboard -> DISARMED
    COOLDOWN   quiet for COOLDOWN_DURATION s, then idle_state().
               card / dashboard -> DISARMED

late verdicts: after we notified on our own, the check keeps listening for the server's
    verdict for a while. "not an intruder" ends the alert with a "false alarm after all"
    message. "intruder" after a quiet heads-up starts the alert after all.

idle_state(): schedule and dashboard events set should_arm even while busy.
    when a timed state ends it returns ARMED if should_arm else DISARMED.
    a card scan sets it: scanned while DISARMED = arm, any other state = disarm.

rfid events: ACCEPT arms/disarms + green flash, REJECT red flash. ADD/REMOVE come
    from manage mode. all four get logged to the dashboard with the uid.
    run() logs each actual arm/disarm with whatever caused it.

stale events: a sensor can queue an event just before it's switched off. ARMED and
    VERIFYING flush() old SENSOR_EVENTS on entry (a leftover trip would start a
    check). other events are never thrown away.

the dashboard server: link.py pushes our state (and log) to it on every change, and
    takes arm/disarm from its page. the alarm works the same without it.

shutdown: ctrl+c (main.py) ends run(); its finally runs shutdown(), which closes
    rfid + thermal and switches camera + alert off.
"""

from collections import deque
from collections.abc import Callable
from queue import Empty, SimpleQueue
from typing import Any
import time

from notif import Notifier
from states import State, Event
from rfid import RFID
from thermal import Thermal
from camera import Camera
from clock import Clock
from elevate import DEADLINE, Check
from link import Link
from output import AlertOutput, AuthOutput, StatusLed

EXIT_DELAY = 5 # s after arming before thermal and the camera go live
CHECK_TIMEOUT = DEADLINE + 15 # s. a check always answers well before this, it's just a safety net
ALERT_DURATION = 30
COOLDOWN_DURATION = 30

# sensor events. late ones (queued before the sensor was switched off) are stale
SENSOR_EVENTS = (Event.TRIP, Event.PERSON)

# the same camera problem isn't logged again within this many seconds
CAMERA_LOG_INTERVAL = 60

# who asked for an arm/disarm, for the dashboard log
SOURCES = {
    Event.SCHEDULED_ARM: "schedule",
    Event.SCHEDULED_DISARM: "schedule",
    Event.DASHBOARD_ARM: "dashboard",
    Event.DASHBOARD_DISARM: "dashboard",
    Event.RFID_ACCEPT: "card",
}

TRIGGERS = {"thermal": "thermal sensor tripped", "camera": "camera saw someone"}


class AlarmSystem:
    def __init__(self) -> None:
        self.events: SimpleQueue[Event] = SimpleQueue()
        self._pending: deque[Event] = deque() # kept by flush(), read before events
        self.state = State.DISARMED
        self.should_arm = False
        self.previous_state = State.DISARMED # state we were in before the current one
        self._source = "" # who last asked for an arm/disarm
        self._camera_problem = ("", 0.0) # last one logged, and when (monotonic)
        self._cleanups: list[tuple[str, Callable[[], None]]] = [] # what shutdown() closes
        self._trigger = "" # what sent us to VERIFYING: "thermal" or "camera"
        self.check: Check | None = None # the newest check (VERIFYING)
        self._fallback: Check | None = None # a check we notified for ourselves, listening for a late verdict
        self._notified: deque[str] = deque(maxlen=10) # its server job ids, so the server knows
        self.link: Link | None = None # set by main.py

        # outputs. first, so the input callbacks always have them
        self.notifier = Notifier()
        self.notifier.on_change = self._changed

        try:
            self._setup_hardware()
        except BaseException:
            # don't leave the half that did start running (antenna on, etc.)
            self.shutdown()
            raise

        self.handlers: dict[State, Callable[[], State]] = {
            State.DISARMED:     self.do_disarmed,
            State.ARMED:        self.do_armed,
            State.VERIFYING:    self.do_verifying,
            State.ALERT:        self.do_alert,
            State.COOLDOWN:     self.do_cooldown
        }

    def _setup_hardware(self) -> None:
        # inputs
        self.rfid = RFID(
            on_accept=self._make_card_listener(Event.RFID_ACCEPT, "Card accepted"),
            on_reject=self._make_card_listener(Event.RFID_REJECT, "Unknown card scanned"),
            on_add=self._make_card_listener(Event.RFID_ADD, "Card added"),
            on_remove=self._make_card_listener(Event.RFID_REMOVE, "Card removed")
        )
        self._cleanups.append(("rfid", self.rfid.close))
        self.camera = Camera(
            on_person=self._make_event_listener(Event.PERSON),
            on_error=self._camera_failed
        )
        self._cleanups.append(("camera", self.camera.stop))
        self.thermal = Thermal(
            on_trip=self._make_event_listener(Event.TRIP),
            on_error=self._log_problem
        )
        self._cleanups.append(("thermal", self.thermal.close))
        self.clock = Clock(
            on_start=self._make_event_listener(Event.SCHEDULED_ARM),
            on_end=self._make_event_listener(Event.SCHEDULED_DISARM)
        )

        # outputs
        self.led = StatusLed() # one rgb led, shared by both
        self._cleanups.append(("led", self.led.close))
        self.alert = AlertOutput(self.led)
        self._cleanups.append(("alert", self.alert.off))
        self.auth = AuthOutput(self.led) # green/red flash for scans

    def get_event(self, timeout: float | None) -> Event:
        if self._pending:
            event = self._pending.popleft()
        else:
            event = self.events.get(block=(timeout != 0), timeout=timeout)

        self._source = SOURCES.get(event, self._source)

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

    # camera version: the same problem at most once a minute
    def _camera_failed(self, message: str) -> None:
        last, when = self._camera_problem
        rn = time.monotonic()
        if message != last or rn - when >= CAMERA_LOG_INTERVAL:
            self._camera_problem = (message, rn)
            self._log_problem(message)

    # rfid version: logs the card (uid) to the dashboard, then queues the event
    def _make_card_listener(self, event: Event, message: str) -> Callable[[bytes], None]:
        def listener(uid: bytes) -> None:
            self.notifier.log(f"{message} ({uid.hex(' ').upper()})")
            self.events.put(event)
        return listener

    # drop queued events of these types, keep the rest. kept ones go to _pending and
    # not back in the queue: that would put them behind events arriving mid-flush,
    # and an arm/disarm pair in the wrong order ends in the wrong state
    def flush(self, *stale: Event) -> None:
        waiting = list(self._pending)
        while True:
            try:
                waiting.append(self.events.get_nowait())
            except Empty:
                break
        self._pending = deque(event for event in waiting if event not in stale)

    def wait_for_event(self, timeout: float | None = None) -> Event:
        try:
            return self.get_event(timeout = timeout)
        except Empty:
            return Event.TIMEOUT

    # ------------------------------------------------------------ the dashboard server (link.py)

    def link_state(self) -> dict[str, Any]:
        """what the server gets: our state, the newest log entries, and checks we notified for."""
        return {"state": self.state.name, "log": self.notifier.recent(10), "notified": list(self._notified)}

    def link_command(self, action: str) -> None:
        self.events.put(Event.DASHBOARD_ARM if action == "arm" else Event.DASHBOARD_DISARM)

    def _changed(self) -> None:
        if self.link is not None:
            self.link.changed()

    # main loop
    # though there appears to be no wait here, the handler function will
    # actually hang on an `events.get()` somewhere, waiting for the next
    # event to fire
    def run(self) -> None:
        try:
            self.rfid.start() # reader doesn't scan until started
            while True:
                next_state = self.handlers[self.state]()

                print(f"{self.state.name} -> {next_state.name}")

                self.previous_state = self.state
                self.state = next_state
                self._log_arming()
                self._camera_power()
                self._changed()
        finally:
            self.shutdown()

    # only real changes: coming back to ARMED after a false alarm isn't one
    def _log_arming(self) -> None:
        if self.previous_state == State.DISARMED and self.state == State.ARMED:
            self.notifier.log(f"Armed from {self._source}")
        elif self.previous_state != State.DISARMED and self.state == State.DISARMED:
            self.notifier.log(f"Disarmed from {self._source}")

    # the camera runs whenever we're armed (so its buffer has the seconds before a trigger),
    # and never while disarmed
    def _camera_power(self) -> None:
        if self.state == State.DISARMED:
            self.camera.stop()
            for check in (self.check, self._fallback):
                if check is not None:
                    check.cancel()
            self.check = self._fallback = None
        else:
            self.camera.start()

    # close hardware, newest first (siren off before anything that might hang).
    # separate steps, so one failing doesn't stop the rest. safe to call twice
    def shutdown(self) -> None:
        while self._cleanups:
            name, cleanup = self._cleanups.pop()
            try:
                cleanup()
            except Exception as err:
                print(f"shutdown: {name} failed to close ({err})")

    # ------------------------------------------------------------ states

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
        # thermal and the camera's detector are off until then, but cards/schedule/dashboard still work
        fresh = self.previous_state == State.DISARMED
        delay = EXIT_DELAY if fresh else 0
        live_at = time.monotonic() + delay
        watching = False

        try:
            while True:
                # this section allows for exit delay in loop
                timeout = None
                if not watching:
                    remaining = live_at - time.monotonic()
                    if remaining <= 0:
                        self.thermal.activate(fresh)
                        self.camera.watch(fresh)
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
                        self._trigger = "thermal"
                        return State.VERIFYING
                    case Event.PERSON:
                        self._trigger = "camera"
                        return State.VERIFYING
                    case Event.LATE_VERDICT:
                        late = self._late_verdict()
                        if late is not None:
                            return late
                    case _:
                        pass

        finally:
            self.thermal.deactivate()
            self.camera.unwatch()

    def do_verifying(self) -> State:
        self.flush(*SENSOR_EVENTS, Event.VERDICT) # a verdict from an older check isn't ours
        if self.check is not None:
            self.check.cancel() # an older one may still be listening for a late verdict
        self.camera.forget_photo()
        check = Check(self.camera, self._trigger, on_done=self._make_event_listener(Event.VERDICT),
                      on_late=self._make_event_listener(Event.LATE_VERDICT))
        self.check = check
        self.notifier.log(f"Checking: {TRIGGERS.get(self._trigger, self._trigger)}")
        check.start()
        end_time = time.monotonic() + CHECK_TIMEOUT

        while True:
            remaining = end_time - time.monotonic()
            if remaining <= 0:
                # never happens: a check always answers by its deadline. but don't hang here
                check.cancel()
                check.result.claim = check.result.claim or "unreachable"
                check.result.error = check.result.error or "the check never answered"
                return self._verdict(check)

            event = self.wait_for_event(remaining)
            match event:
                case Event.RFID_ACCEPT:
                    check.cancel()
                    return State.DISARMED
                case Event.DASHBOARD_DISARM:
                    check.cancel()
                    return State.DISARMED
                case Event.VERDICT:
                    return self._verdict(check)
                case _:
                    pass

    # what to do with a check's answer, and who tells your phone
    def _verdict(self, check: Check) -> State:
        r = check.result
        if r.verdict is not None:
            v = r.verdict
            by = f"{v.get('device', '?')}, {v.get('model', '?')}, {r.seconds:.1f} s after the trigger"
            if r.intruder:
                # the server took the notification (claim) and sent it
                self.notifier.log(f"Intruder confirmed ({by}). {v.get('description', '')}")
                photo = self.camera.photo()
                if photo is not None:
                    self.notifier.keep_photo(photo)
                return State.ALERT
            self.notifier.log(f"False alarm ({by}). {v.get('description', '')}")
            return self.idle_state()

        if not r.we_notify:
            # the server holds the notification but has no verdict: it was called off there
            self.notifier.log(f"Check called off on the server ({r.error})")
            return self.idle_state()

        # no verdict in time, and it's ours to tell you
        self._fallback = check
        if r.job and r.claim == "unreachable":
            self._notified.append(r.job) # so the server won't notify too, once it hears from us
        photo = self.camera.photo()
        if check.saw_person():
            self.notifier.send(f"Intruder detected by the alarm's own camera. It couldn't be double-checked "
                               f"({r.error}).", photo)
            return State.ALERT
        camera = "the camera saw nobody" if self.camera.working else "the camera isn't working"
        self.notifier.send(f"Heads-up: the {TRIGGERS.get(check.trigger, check.trigger)}, but {camera}, "
                           f"and it couldn't be double-checked ({r.error}). No alarm.", photo, priority="default")
        return self.idle_state()

    # the server's verdict for a check we already notified for. a new state, or None to stay
    def _late_verdict(self) -> State | None:
        check = self._fallback
        if check is None or check.cancelled or check.result.verdict is None:
            return None
        self._fallback = None
        v = check.result.verdict
        by = f"{v.get('device', '?')}, {v.get('model', '?')}"
        alerting = self.state in (State.ALERT, State.COOLDOWN)
        if check.result.intruder:
            if alerting:
                self.notifier.log(f"Intruder confirmed after all ({by}). {v.get('description', '')}")
                return None
            self.notifier.send(f"Intruder confirmed after all ({by}). {v.get('description', '')}",
                               self.camera.photo())
            return State.ALERT
        if alerting:
            self.notifier.send(f"False alarm after all: the server checked the clip ({by}). "
                               f"{v.get('description', '')}", priority="default")
            return self.idle_state()
        self.notifier.log(f"Checked after all, no intruder ({by}). {v.get('description', '')}")
        return None

    def do_alert(self) -> State:
        end_time = time.monotonic() + ALERT_DURATION

        try:
            self.alert.on()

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
                    case Event.LATE_VERDICT:
                        late = self._late_verdict()
                        if late is not None:
                            return late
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
                case Event.LATE_VERDICT:
                    late = self._late_verdict()
                    if late is not None:
                        return late
                case _:
                    pass
