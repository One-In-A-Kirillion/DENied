from queue import SimpleQueue
from states import State

class AlarmSystem:
    def __init__(self):
        self.queue = SimpleQueue()
        self.state = State.DISARMED