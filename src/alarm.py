from queue import SimpleQueue
from amg88xx import AMG88XX
from states import State

class AlarmSystem:
    def __init__(self):
        self.queue = SimpleQueue()
        self.state = State.DISARMED

        make_notifier = lambda x: 
        # all the components
        self.rfid = RFID()
        self.thermal = AMG88XX()
        self.alert = AlertOutput()
        self.clock = Clock()

        self.camera = Camera()

    def wait_event(timeout)