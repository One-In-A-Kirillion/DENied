"""regression tests with fake hardware (no pi, nothing sent, no files touched in src/)

    python3 -m unittest discover tests      # from the repo root

needs flask and requests. everything tied to hardware is faked.
"""

import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
for name in ("gpiozero", "smbus2", "spidev", "cv2", "cv2.typing", "numpy", "onnxruntime", "picam"):
    sys.modules[name] = MagicMock()
for name in ("NTFY_TOPIC", "NTFY_SERVER", "NTFY_TOKEN", "DASHBOARD_URL", "DASHBOARD_PASSWORD"):
    os.environ.pop(name, None)

import alarm
import camera
import clock
import dashboard
import elevate
import mfrc522
import notif
import output
import rfid
import thermal
from states import Event, State


def wait_for(condition: Any, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.01)
    return False


class TempFiles(unittest.TestCase):
    """cards.json and schedule.json go to a temp folder."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        p = patch.object(rfid, "CARDS_FILE", self.dir / "cards.json")
        p.start()
        self.addCleanup(p.stop)


class FakeReader:
    def __init__(self, scans: list[Any]) -> None:
        self.scans = scans   # uid / None / exception. the last one repeats

    def scan_once(self) -> bytes | None:
        scan = self.scans.pop(0) if len(self.scans) > 1 else self.scans[0]
        if isinstance(scan, Exception):
            raise scan
        return scan

    def close(self) -> None:
        pass


# ---------------------------------------------------------------- alarm

class FakeCheck:
    """stands in for elevate.Check: the test decides when (and how) it finishes."""

    def __init__(self, camera: Any, trigger: str, on_done: Any, on_late: Any = None, **_: Any) -> None:
        self.trigger = trigger
        self.on_done = on_done
        self.on_late = on_late
        self.result = elevate.Result()
        self.cancelled = False
        self.person = False

    def start(self) -> None:
        pass

    def cancel(self) -> None:
        self.cancelled = True

    def saw_person(self) -> bool:
        return self.person

    def finish(self, verdict: dict[str, Any] | None = None, claim: str = "", person: bool = False) -> None:
        self.result.verdict, self.result.claim, self.person = verdict, claim, person
        self.result.error = "" if verdict else "no verdict in 20 s"
        self.on_done()

    def late(self, intruder: bool) -> None:
        self.result.verdict = verdict(intruder)
        self.result.late = True
        self.on_late()


def verdict(intruder: bool) -> dict[str, Any]:
    return {"intruder": intruder, "description": "Person in 5 of 8 frames." if intruder else "Nobody in 8 frames.",
            "device": "pi-server", "model": "yolo11s"}


class AlarmTests(TempFiles):
    def setUp(self) -> None:
        super().setUp()
        for target, value in (("Camera", MagicMock()), ("Thermal", MagicMock()), ("RFID", MagicMock()),
                              ("Clock", MagicMock()), ("AlertOutput", MagicMock()), ("AuthOutput", MagicMock()),
                              ("StatusLed", MagicMock()), ("Check", FakeCheck),
                              ("EXIT_DELAY", 0), ("ALERT_DURATION", 0.1), ("COOLDOWN_DURATION", 0.1)):
            p = patch.object(alarm, target, value)
            p.start()
            self.addCleanup(p.stop)

    def start(self) -> alarm.AlarmSystem:
        system = alarm.AlarmSystem()
        system.notifier.send = MagicMock()
        system.camera.photo.return_value = b"jpg"
        self.error: BaseException | None = None

        def run() -> None:
            try:
                system.run()
            except BaseException as err:
                self.error = err

        threading.Thread(target=run, daemon=True).start()
        return system

    def reach(self, system: alarm.AlarmSystem, state: State) -> None:
        self.assertTrue(wait_for(lambda: system.state == state), f"stuck in {system.state}, wanted {state}")

    def logs(self, system: alarm.AlarmSystem) -> list[str]:
        return [e["message"] for e in system.notifier.recent(50)][::-1]

    def check(self, system: alarm.AlarmSystem) -> FakeCheck:
        self.reach(system, State.VERIFYING)
        self.assertTrue(wait_for(lambda: system.check is not None))
        return system.check   # type: ignore[return-value]

    def armed_and_tripped(self, event: Event = Event.TRIP) -> tuple[alarm.AlarmSystem, FakeCheck]:
        system = self.start()
        system.events.put(Event.DASHBOARD_ARM)
        self.reach(system, State.ARMED)
        time.sleep(0.02)   # past the entry flush
        system.events.put(event)
        return system, self.check(system)

    def test_full_cycle(self) -> None:
        system, check = self.armed_and_tripped()
        self.assertEqual(check.trigger, "thermal")
        check.finish(verdict(True))
        self.reach(system, State.COOLDOWN)
        system.alert.on.assert_called_once()
        system.notifier.send.assert_not_called()   # the server notified, not us
        self.reach(system, State.ARMED)
        # first time fresh, after the alert not
        self.assertTrue(wait_for(lambda: system.thermal.activate.call_count == 2))
        self.assertEqual([c.args for c in system.thermal.activate.call_args_list], [(True,), (False,)])
        self.assertEqual([c.args for c in system.camera.watch.call_args_list], [(True,), (False,)])
        # only the real arm is logged, not the re-arm
        self.assertEqual(self.logs(system)[0], "Armed from dashboard")
        self.assertNotIn("Armed from dashboard", self.logs(system)[1:])

    def test_camera_can_trigger_too(self) -> None:
        _, check = self.armed_and_tripped(Event.PERSON)
        self.assertEqual(check.trigger, "camera")

    def test_camera_runs_only_while_armed(self) -> None:
        system = self.start()
        system.events.put(Event.DASHBOARD_ARM)
        self.reach(system, State.ARMED)
        self.assertTrue(wait_for(lambda: system.camera.start.called))
        system.events.put(Event.DASHBOARD_DISARM)
        self.reach(system, State.DISARMED)
        self.assertTrue(wait_for(lambda: system.camera.stop.called))

    def test_false_alarm(self) -> None:
        system, check = self.armed_and_tripped()
        check.finish(verdict(False))
        self.reach(system, State.ARMED)
        time.sleep(0.05)
        system.notifier.send.assert_not_called()
        system.alert.on.assert_not_called()
        self.assertTrue(any(m.startswith("False alarm (pi-server, yolo11s") for m in self.logs(system)))

    def test_no_verdict_but_our_camera_saw_someone(self) -> None:
        system, check = self.armed_and_tripped()
        check.finish(claim="granted", person=True)
        self.reach(system, State.ALERT)
        system.notifier.send.assert_called_once()
        self.assertIn("own camera", system.notifier.send.call_args.args[0])
        self.assertNotIn("priority", system.notifier.send.call_args.kwargs)   # urgent, the default

    def test_no_verdict_and_thermal_only_is_a_quiet_heads_up(self) -> None:
        system, check = self.armed_and_tripped()
        check.finish(claim="unreachable")
        self.reach(system, State.ARMED)
        time.sleep(0.05)
        system.alert.on.assert_not_called()
        system.notifier.send.assert_called_once()
        self.assertEqual(system.notifier.send.call_args.kwargs["priority"], "default")
        self.assertIn("Heads-up", system.notifier.send.call_args.args[0])

    def test_server_finished_at_the_last_moment(self) -> None:
        system, check = self.armed_and_tripped()
        check.finish(verdict(True), claim="denied")   # claim refused, the answer had the verdict
        self.reach(system, State.ALERT)
        system.notifier.send.assert_not_called()

    def test_late_false_alarm_ends_the_alert(self) -> None:
        with patch.object(alarm, "ALERT_DURATION", 5):
            system, check = self.armed_and_tripped()
            check.finish(claim="granted", person=True)
            self.reach(system, State.ALERT)
            check.late(intruder=False)
            self.reach(system, State.ARMED)
        system.alert.off.assert_called()
        self.assertEqual(system.notifier.send.call_count, 2)
        self.assertIn("False alarm after all", system.notifier.send.call_args.args[0])

    def test_late_intruder_after_a_heads_up_sets_it_off(self) -> None:
        system, check = self.armed_and_tripped()
        check.finish(claim="unreachable")
        self.reach(system, State.ARMED)
        check.late(intruder=True)
        self.reach(system, State.ALERT)
        self.assertIn("confirmed after all", system.notifier.send.call_args.args[0])

    def test_disarming_calls_the_check_off(self) -> None:
        system, check = self.armed_and_tripped()
        system.events.put(Event.RFID_ACCEPT)
        self.reach(system, State.DISARMED)
        self.assertTrue(check.cancelled)
        check.finish(verdict(True))   # too late: ignored
        time.sleep(0.05)
        self.assertEqual(system.state, State.DISARMED)
        system.alert.on.assert_not_called()

    def test_disarm_from_every_state(self) -> None:
        paths: dict[State, bool | None] = {State.ARMED: None, State.VERIFYING: False, State.ALERT: True,
                                           State.COOLDOWN: True}
        for target, intruder in paths.items():
            for how, source in ((Event.RFID_ACCEPT, "card"), (Event.DASHBOARD_DISARM, "dashboard"),
                                (Event.SCHEDULED_DISARM, "schedule")):
                with self.subTest(state=target, how=how), \
                     patch.object(alarm, "ALERT_DURATION", 0.05 if target == State.COOLDOWN else 0.5), \
                     patch.object(alarm, "COOLDOWN_DURATION", 0.5):
                    system = self.start()
                    system.events.put(Event.SCHEDULED_ARM)
                    self.reach(system, State.ARMED)
                    if intruder is not None:
                        time.sleep(0.02)   # past the entry flush
                        system.events.put(Event.TRIP)
                        check = self.check(system)
                        if intruder:
                            check.finish(verdict(True))
                    self.reach(system, target)
                    system.events.put(how)
                    if target == State.VERIFYING and how == Event.SCHEDULED_DISARM:
                        time.sleep(0.05)
                        check.finish(verdict(False))   # the schedule waits for the check to end
                    self.reach(system, State.DISARMED)
                    self.assertTrue(wait_for(lambda: f"Disarmed from {source}" in self.logs(system)))
                    self.assertEqual(self.logs(system)[0], "Armed from schedule")

    def test_pressing_arm_twice_logs_once(self) -> None:
        system = self.start()
        system.events.put(Event.DASHBOARD_ARM)
        system.events.put(Event.DASHBOARD_ARM)
        self.reach(system, State.ARMED)
        time.sleep(0.1)
        self.assertEqual(self.logs(system), ["Armed from dashboard"])

    def test_push_goes_out_even_if_the_siren_raises(self) -> None:
        system, check = self.armed_and_tripped()
        system.alert.on.side_effect = OSError("no siren")
        check.finish(claim="granted", person=True)
        self.assertTrue(wait_for(lambda: system.notifier.send.called))

    def test_camera_problems_are_not_spammed(self) -> None:
        system = self.start()
        for _ in range(3):
            system._camera_failed("broken")
        self.assertEqual(self.logs(system).count("broken"), 1)

    def test_link_gets_state_and_commands(self) -> None:
        system = self.start()
        system.link = MagicMock()
        system.link_command("arm")
        self.reach(system, State.ARMED)
        self.assertTrue(wait_for(lambda: system.link.changed.called))   # type: ignore[union-attr]
        state = system.link_state()
        self.assertEqual(state["state"], "ARMED")
        self.assertEqual(state["log"][0]["message"], "Armed from dashboard")
        system.link_command("disarm")
        self.reach(system, State.DISARMED)

    def test_flush_keeps_order(self) -> None:
        system = alarm.AlarmSystem()
        system.events.put(Event.TRIP)
        system.events.put(Event.DASHBOARD_DISARM)
        system.flush(*alarm.SENSOR_EVENTS)
        system.events.put(Event.DASHBOARD_ARM)   # newer
        system.flush(*alarm.SENSOR_EVENTS)
        self.assertEqual([system.get_event(1), system.get_event(1)], [Event.DASHBOARD_DISARM, Event.DASHBOARD_ARM])

    def test_failed_startup_closes_hardware(self) -> None:
        with patch.object(alarm, "Thermal", side_effect=OSError("no sensor")):
            with self.assertRaises(OSError):
                alarm.AlarmSystem()
        alarm.RFID.return_value.close.assert_called_once()   # type: ignore[attr-defined]


class OutputTests(unittest.TestCase):
    def test_audio_file_exists(self) -> None:
        self.assertTrue(output.AUDIO_FILE.is_file())

    def test_model_exists(self) -> None:
        self.assertTrue(camera.MODEL_PATH.is_file())

    def test_missing_mpg123_does_not_raise(self) -> None:
        alert = output.AlertOutput(MagicMock())
        with patch.object(output, "Popen", side_effect=FileNotFoundError("mpg123")):
            alert.on()
        alert.off()


class StatusLedTests(unittest.TestCase):
    """The led is shared: alert blinking and card flashes mustn't lose each other."""

    def setUp(self) -> None:
        p = patch.object(output, "FLASH_TIME", 0.15)
        p.start()
        self.addCleanup(p.stop)
        self.shown: list[Any] = []   # everything the led was told to show
        shown = self.shown

        class FakeRGBLED:
            def __init__(self, *_: Any, **__: Any) -> None: pass
            def __setattr__(self, name: str, value: Any) -> None: shown.append(value)
            def blink(self, on_color: Any) -> None: shown.append("blink")
            def close(self) -> None: shown.append("closed")

        with patch.object(output, "RGBLED", FakeRGBLED):
            self.led = output.StatusLed()
        self.addCleanup(self.led.close)

    def test_flash_ends_off(self) -> None:
        self.led.flash(output.GREEN)
        time.sleep(0.4)
        self.assertEqual(self.shown, [output.GREEN, output.OFF])

    def test_alert_comes_back_after_a_rejected_card(self) -> None:
        self.led.alert(True)
        self.led.flash(output.RED)
        time.sleep(0.4)
        self.assertEqual(self.shown, ["blink", output.RED, "blink"])

    def test_disarming_card_shows_green_then_off(self) -> None:
        self.led.alert(True)
        self.led.flash(output.GREEN)   # get_event()
        self.led.alert(False)          # do_alert() ending
        self.assertEqual(self.shown, ["blink", output.GREEN])
        time.sleep(0.4)
        self.assertEqual(self.shown, ["blink", output.GREEN, output.OFF])

    def test_second_flash_gets_its_full_time(self) -> None:
        self.led.flash(output.GREEN)
        time.sleep(0.1)
        self.led.flash(output.RED)
        time.sleep(0.1)
        self.assertEqual(self.shown, [output.GREEN, output.RED])
        time.sleep(0.3)
        self.assertEqual(self.shown, [output.GREEN, output.RED, output.OFF])

    def test_nothing_after_close(self) -> None:
        self.led.flash(output.GREEN)
        self.led.close()
        self.led.flash(output.RED)
        self.led.alert(True)
        time.sleep(0.3)
        self.assertEqual(self.shown, [output.GREEN, "closed"])


# ---------------------------------------------------------------- thermal

class ThermalTests(unittest.TestCase):
    def make(self) -> tuple[thermal.Thermal, list[int], list[str]]:
        trips: list[int] = []
        errors: list[str] = []
        t = thermal.Thermal(on_trip=lambda: trips.append(1), on_error=errors.append)
        self.addCleanup(t.deactivate)
        return t, trips, errors

    def test_reactivate_while_old_thread_is_stuck(self) -> None:
        t, trips, errors = self.make()
        gate = threading.Event()
        self.addCleanup(gate.set)
        first = threading.Event()

        def watch(stop: threading.Event) -> bool:
            if not first.is_set():
                first.set()
                gate.wait()
            return True

        t._watch = watch   # type: ignore[method-assign]
        t.activate()
        first.wait()
        t._stop.set()      # deactivate() whose join timed out
        t.activate()
        self.assertTrue(wait_for(lambda: errors))   # says it's blind
        self.assertEqual(trips, [])
        gate.set()
        self.assertTrue(wait_for(lambda: trips))
        time.sleep(0.1)
        self.assertEqual(trips, [1])                # the old thread didn't trip too

    def moving(self, t: thermal.Thermal) -> None:
        count = [0]

        def pixels() -> list[float]:
            count[0] += 1
            return [22.0 + (8 if (i + count[0]) % 8 < 4 else 0) for i in range(64)]

        t.read_pixels = pixels   # type: ignore[method-assign]
        t.interrupt_flag = lambda: True   # type: ignore[method-assign]

    def test_rearm_sees_someone_who_keeps_moving(self) -> None:
        t, trips, _ = self.make()
        t._limit = 25.0   # from the first arming
        self.moving(t)
        t.activate(fresh=False)
        self.assertTrue(wait_for(lambda: trips))

    def test_fresh_arm_waits_for_quiet(self) -> None:
        t, trips, _ = self.make()
        t._limit = 25.0
        self.moving(t)
        t.activate(fresh=True)
        time.sleep(1.5)
        self.assertEqual(trips, [])

    def test_standing_still_does_not_raise_the_limit(self) -> None:
        t, _, _ = self.make()
        with patch.object(thermal.time, "monotonic") as clock_now:
            clock_now.return_value = 1000.0
            t._update_limit(25.0)                  # empty room
            clock_now.return_value += 60
            t._update_limit(33.0)                  # somebody standing still
            self.assertEqual(t._limit, 25.0)
            clock_now.return_value += thermal.RECALIBRATE_EVERY_S
            for _ in range(5):                     # a slow raise, once
                t._update_limit(33.0)
            self.assertEqual(t._limit, 25.0 + thermal.MAX_RAISE_C)
            t._update_limit(24.0)                  # lower is always fine
            self.assertEqual(t._limit, 24.0)

    def test_sees_someone_who_stood_still_first(self) -> None:
        t, trips, _ = self.make()
        count = [0]
        walking = threading.Event()
        limit = [99.0]

        def pixels() -> list[float]:
            count[0] += 1
            shift = count[0] * 8 if walking.is_set() else 0
            return [30.0 if (i + shift) % 64 < 12 else 22.0 for i in range(64)]

        t.read_pixels = pixels   # type: ignore[method-assign]
        t.set_interrupt_levels = lambda upper_c, *_: limit.__setitem__(0, upper_c)   # type: ignore[method-assign]
        t.interrupt_flag = lambda: 30.0 > limit[0]   # type: ignore[method-assign]
        t._limit = 25.0          # from when the room was empty
        t._raised_at = time.monotonic()
        t.activate(fresh=False)
        time.sleep(3)
        self.assertEqual(trips, [])
        walking.set()
        self.assertTrue(wait_for(lambda: trips))

    def test_unexpected_error_does_not_kill_it(self) -> None:
        t, trips, errors = self.make()
        results: list[Any] = [ValueError("x"), True]

        def watch(stop: threading.Event) -> bool:
            result = results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        t._watch = watch   # type: ignore[method-assign]
        t.activate()
        self.assertTrue(wait_for(lambda: trips))
        self.assertEqual(len(errors), 1)

    def test_old_not_quiet_time_is_forgotten(self) -> None:
        t, _, errors = self.make()
        t._not_quiet_since = time.monotonic() - 3600
        t._watch = lambda stop: False   # type: ignore[method-assign]
        t.activate()
        t._note_not_quiet()
        self.assertEqual(errors, [])


# ---------------------------------------------------------------- rfid

class RFIDTests(TempFiles):
    def make(self, scans: list[Any], cards: str = '["dead"]') -> tuple[rfid.RFID, list[bytes]]:
        rfid.CARDS_FILE.write_text(cards)
        accepted: list[bytes] = []
        r = rfid.RFID(accepted.append, MagicMock(), MagicMock(), MagicMock(), reader=FakeReader(scans))
        self.addCleanup(r.close)
        return r, accepted

    def test_read_error_is_not_a_second_scan(self) -> None:
        card = b"\xde\xad"
        r, accepted = self.make([card, card, OSError("spi"), OSError("spi"), card])
        r.start()
        time.sleep(3)
        self.assertEqual(accepted, [card])

    def test_removing_the_card_allows_a_rescan(self) -> None:
        card = b"\xde\xad"
        r, accepted = self.make([card] + [None] * 8 + [card, None])
        r.start()
        self.assertTrue(wait_for(lambda: len(accepted) == 2))

    def test_failed_save_is_undone(self) -> None:
        r, _ = self.make([None])
        r._save_uids = MagicMock(side_effect=OSError("disk"))   # type: ignore[method-assign]
        for uid in (b"new", b"\xde\xad"):
            with self.assertRaises(OSError):
                r.toggle_uid(uid)
        self.assertEqual(r.allowed_uids, {b"\xde\xad"})

    def test_bad_file_is_kept(self) -> None:
        r, _ = self.make([None], cards='["dead", ')
        self.assertEqual(r.allowed_uids, set())
        self.assertEqual((self.dir / "cards.json.bad").read_text(), '["dead", ')

    def test_empty_id_is_ignored(self) -> None:
        self.assertEqual(self.make([None], cards='["", "dead"]')[0].allowed_uids, {b"\xde\xad"})


class MFRC522Tests(unittest.TestCase):
    def make(self, irq: int) -> mfrc522.MFRC522:
        with patch.object(mfrc522.MFRC522, "__init__", lambda self: None):
            chip = mfrc522.MFRC522()
        chip.irq_event = threading.Event()   # never set: the edge got missed
        registers = {mfrc522.COM_IRQ_REG: irq, mfrc522.FIFO_LEVEL_REG: 2, mfrc522.FIFO_DATA_REG: 0x44}
        chip._write = MagicMock()   # type: ignore[method-assign]
        chip._read = lambda reg: registers.get(reg, 0)   # type: ignore[method-assign]
        return chip

    def test_missed_irq_still_reads_the_reply(self) -> None:
        self.assertEqual(self.make(0x20)._transceive([0x52], 7), (mfrc522.TransceiveStatus.OK, [0x44, 0x44], 0))

    def test_late_irq_is_not_a_result(self) -> None:
        chip = self.make(0x00)
        chip._begin_transceive = lambda *_: chip.irq_event.set()   # type: ignore[method-assign]
        began = time.monotonic()
        self.assertEqual(chip._transceive([0x52], 7)[0], mfrc522.TransceiveStatus.TIMEOUT)
        self.assertGreater(time.monotonic() - began, 0.025)


# ---------------------------------------------------------------- notif + clock + dashboard

class NotifTests(unittest.TestCase):
    def setUp(self) -> None:
        p = patch.object(notif, "RETRY_DELAY", 0)
        p.start()
        self.addCleanup(p.stop)

    def deliver(self, notifier: notif.Notifier, message: str, put_fails: bool = False) -> tuple[Any, MagicMock]:
        with patch.object(notif, "requests") as requests:
            if put_fails:
                requests.put.side_effect = RuntimeError("413 too large")
            notifier._deliver(message, b"img", "t", "urgent")
        return notifier.recent(1)[0], requests

    def test_placeholder_topic_sends_nothing(self) -> None:
        entry, requests = self.deliver(notif.Notifier(), "hi")
        self.assertFalse(entry["ok"])
        requests.put.assert_not_called()
        requests.post.assert_not_called()

    def test_spaces_around_the_topic_are_ignored(self) -> None:
        with patch.dict(os.environ, {"NTFY_TOPIC": " abc "}):
            self.assertEqual(notif.Notifier().topic, "abc")
        with patch.dict(os.environ, {"NTFY_TOPIC": "  "}):
            self.assertEqual(notif.Notifier().topic, notif.DEFAULT_TOPIC)

    def test_any_text_fits_in_the_headers(self) -> None:
        entry, requests = self.deliver(notif.Notifier(topic="x"), "café ☃\nline 2")
        self.assertTrue(entry["ok"])
        self.assertEqual(requests.put.call_args.kwargs["headers"]["Message"], "café ☃ line 2".encode())

    def test_refused_photo_falls_back_to_text(self) -> None:
        entry, requests = self.deliver(notif.Notifier(topic="x"), "hi", put_fails=True)
        requests.post.assert_called_once()
        self.assertTrue(entry["ok"])
        self.assertFalse(entry["had_image"])


class DashboardTests(TempFiles):
    def setUp(self) -> None:
        super().setUp()
        rfid.CARDS_FILE.write_text('["dead"]')
        self.alarm = MagicMock()
        self.alarm.state = State.ARMED
        self.alarm.notifier = notif.Notifier()
        self.alarm.rfid = rfid.RFID(MagicMock(), MagicMock(), MagicMock(), MagicMock(), reader=FakeReader([None]))
        self.schedule = self.dir / "schedule.json"
        self.alarm.clock = clock.Clock(MagicMock(), MagicMock(), path=self.schedule)
        self.client = dashboard.create_app(self.alarm).test_client()

    WINDOW = [{"days": [0], "start": "22:00", "end": "06:00"}]

    def test_status_while_cards_change(self) -> None:
        stop = threading.Event()
        uids = [b"c%d" % i for i in range(200)]

        def churn() -> None:
            r = self.alarm.rfid
            while not stop.is_set():
                for uid in uids:
                    with r.lock:
                        r.allowed_uids ^= {uid}

        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-6)
        thread = threading.Thread(target=churn)
        thread.start()
        try:
            codes = {self.client.get("/api/status").status_code for _ in range(100)}
        finally:
            stop.set()
            thread.join()
            sys.setswitchinterval(interval)
        self.assertEqual(codes, {200})

    def test_toggle_does_not_log(self) -> None:
        self.client.post("/api/toggle", json={"want": "arm"})
        self.alarm.events.put.assert_called_once_with(Event.DASHBOARD_ARM)
        self.assertEqual(self.alarm.notifier.recent(), [])

    def test_other_sites_are_refused(self) -> None:
        for origin in ("http://evil.example", "null"):
            self.assertEqual(self.client.post("/api/cards/manage", headers={"Origin": origin}).status_code, 403)
        self.assertEqual(self.client.post("/api/cards/manage", headers={"Origin": "http://localhost"}).status_code, 200)

    def test_schedule_needs_json(self) -> None:
        self.assertEqual(self.client.post("/api/schedule", data="[]", content_type="text/plain").status_code, 400)
        self.assertEqual(self.client.post("/api/schedule", json=self.WINDOW).status_code, 200)

    def test_failed_schedule_save_changes_nothing(self) -> None:
        with patch.object(Path, "write_text", side_effect=OSError("disk")):
            response = self.client.post("/api/schedule", json=self.WINDOW)
        self.assertEqual(response.status_code, 500)
        self.assertIn("disk", response.get_json()["error"])
        self.assertEqual(self.alarm.clock.get_schedule(), [])

    def test_odd_json_bodies(self) -> None:
        self.assertEqual(self.client.post("/api/toggle", json=[1]).status_code, 200)
        self.assertEqual(self.client.post("/api/cards/remove", json=[1]).status_code, 404)

    def test_taken_port_is_reported(self) -> None:
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            with patch("builtins.print") as printed:
                dashboard.start_dashboard(self.alarm, port=taken.getsockname()[1])
        self.assertIn("NOT RUNNING", printed.call_args.args[0])

    def test_server_serves(self) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        dashboard.start_dashboard(self.alarm, port=port)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as response:
            self.assertEqual(response.status, 200)

    def test_failed_card_removal(self) -> None:
        self.alarm.rfid._save_uids = MagicMock(side_effect=OSError("disk"))
        response = self.client.post("/api/cards/remove", json={"uid": "dead"})
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.alarm.rfid.allowed_uids, {b"\xde\xad"})


if __name__ == "__main__":
    unittest.main()
