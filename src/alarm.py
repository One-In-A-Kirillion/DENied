from queue import Empty, SimpleQueue

from states import State, Event
from threading import Thread
from rfid import RFIDReader

class AlarmSystem:
    def __init__(self):
        self.events = SimpleQueue()
        self.state = State.DISARMED
        
        # all the components: inputs first, then outputs (which are tied together)
        self.rfid = RFID(
            on_scan=self._notifier(Event.RFID_SCANNED)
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
            State.DISARMED: self.disarm,
            State.ARMED:    self.arm,
            
        }

        Thread(target=self._rfid_thread, daemon=True).start()


    def _rfid_thread(self):
        while True:
            uid = self.rfid.read_blocking()
            if uid in self.authorized_uids:
                self.queue.put(Event.RFID_SCANNED)

    # helper function to provide components with consistent way of creating events
    def _notifier(self, event):
        return lambda *_: self.events.put(event)

    def wait_event(self, timeout=None):
        try:
            return self.events.get(timeout=timeout)
        except Empty:
            return Event.TIMEOUT

    def wait_event(timeout)