"""the card side of the alarm: who's allowed in, and what to do when a card shows up

(heads up: the documentation in this file, like this header and the big
explainer comments, was made with the help of AI. the small comments are ours)

this file doesn't touch the hardware. it asks an MFRC522 (see mfrc522.py) for
cards in a background thread and decides what each one means.

how alarm.py uses it:
    rfid = RFID(on_accept=..., on_reject=..., on_add=..., on_remove=...)
    rfid.start()             # the reader doesn't scan until you start it
    rfid.manage_next_card()  # next card scanned gets added/removed instead
    rfid.close()             # stops scanning and closes the reader

all four callbacks get the card's uid (bytes) as their only argument. they run
on the scan thread, so keep them quick. alarm.py just drops an event in its
queue, which is fine.
    on_accept: card is on the allowed list
    on_reject: card is NOT on the allowed list
    on_add / on_remove: manage mode was on, and the card got added to / removed from the list

the scan loop asks the reader for a card about every 0.1 seconds. a card that
stays on the reader gets read every time, so SCAN_COOLDOWN swallows the repeats.
you have to take the card away for a bit to scan again.

manage mode: manage_next_card() opens a window of MANAGE_TIMEOUT seconds. the next
card scanned in that window toggles on/off the allowed list (add if unknown,
remove if known) instead of being accepted/rejected. if nobody scans, it just expires.

the allowed list lives in cards.json (next to this file) as hex strings, and gets
rewritten every time it changes. cards.json is in .gitignore on purpose.

errors: a failed read (or a callback blowing up) gets printed and the loop
retries after a second, it doesn't kill the scanning.

testing without a pi: RFID takes an optional reader=..., which can be anything
with scan_once() and close() methods. mfrc522.py (and spidev) only gets imported
when you don't pass one, so this file loads fine on a laptop.
"""

import json
import threading
import time
from pathlib import Path

# uids saved as hex strings, ex: ["deadbeef"]
CARDS_FILE = Path(__file__).resolve().parent / "cards.json"

<<<<<<< HEAD
BUS = 0
DEVICE = 0

SPI_SPEED = 1_000_000

RESET_PIN = 25
IRQ_PIN = 22


# TODO: replace cooldown system with proper HALT commands
=======
>>>>>>> 0bb4f8cbd886711146199c6c348ffc011151702f
SCAN_INTERVAL = 0.1
SCAN_COOLDOWN = 0.5 # to prevent repeated scanning of same card
MANAGE_TIMEOUT = 10 # seconds manage mode waits for a card before giving up

# the thing alarm.py talks to: start(), close(), manage_next_card() and toggle_uid()
# order of things in here: setup -> handling a scanned card -> the scan loop ->
# start/close -> manage mode -> card list stuff
class RFID:
    def __init__(self, on_accept, on_reject, on_add, on_remove, reader=None):
        self.allowed_uids = self._load_uids()
        # every callback gets the card's uid
        self.on_accept = on_accept # known card, outside manage mode
        self.on_reject = on_reject # unknown card, outside manage mode
        self.on_add = on_add # manage mode: card got added
        self.on_remove = on_remove # manage mode: card got removed
        self.last_uid = None # most recently detected card
        self.last_seen = 0.0 # monotonic timestamp of last detection
        self.lock = threading.RLock() # guards allowed_uids and _manage_deadline

        self._closed = False
        self._manage_deadline = 0.0 # monotonic time manage mode runs out (0 = off)
        self.stop_event = threading.Event()
        self.bg_thread = None # will contain bg thread later

        if reader is None:
            # only here so this file loads on a laptop without spidev
            from mfrc522 import MFRC522
            reader = MFRC522() # cleans up after itself if it fails
        self.reader = reader

    def _handle_card_read(self, uid):
        rn = time.monotonic() # for those new to the chat, im just using slang

        repeat = self.last_uid == uid and rn - self.last_seen < SCAN_COOLDOWN

        self.last_uid = uid
        self.last_seen = rn

        if repeat: return

        # we are competing with webserver for the resources, so we just make local copy
        # and ensure that copy is correct

        added = None
        allowed = False

        with self.lock:
            managing = rn < self._manage_deadline # expired deadline = not managing
            if managing:
                self._manage_deadline = 0.0
                added = self.toggle_uid(uid)
            else:
                allowed = uid in self.allowed_uids

        if managing:
            if added:
                self.on_add(uid)
            else:
                self.on_remove(uid)
        elif allowed:
            self.on_accept(uid)
        else:
            self.on_reject(uid)

    
    def _scan_loop(self):
        while not self.stop_event.is_set():
            # one bad spi read (or a callback blowing up) shouldn't blow up everything
            try:
                uid = self.reader.scan_once()
                if uid is not None:
                    self._handle_card_read(uid)
            except Exception as err:
                print(f"scan failed ({err}), retrying in 1s")
                self.stop_event.wait(1.0)
                continue
            self.stop_event.wait(SCAN_INTERVAL)

    def start(self):
        if self._closed: raise RuntimeError("RFID reader is closed")
        if self.bg_thread is not None and self.bg_thread.is_alive():
            return

        self.stop_event.clear()
        self.bg_thread = threading.Thread(
            target=self._scan_loop,
            name="scan that thang",
            daemon=True)
        self.bg_thread.start()

    def close(self):
        if self._closed: return
        self._closed = True
        self.stop_event.set()
        if self.bg_thread is not None and self.bg_thread.is_alive():
            self.bg_thread.join()

        self.reader.close()

    # turns on manage mode for MANAGE_TIMEOUT seconds. the next card scanned
    # gets toggled on/off the allowed list, and you hear about it through on_add / on_remove
    # (calling it again just restarts the timer)
    def manage_next_card(self):
        with self.lock:
            self._manage_deadline = time.monotonic() + MANAGE_TIMEOUT

    def _load_uids(self):
        try:
            return {bytes.fromhex(h) for h in json.loads(CARDS_FILE.read_text())}
        except (FileNotFoundError, ValueError, TypeError):
            # no file or bad file, so we just start empty
            return set()

    def _save_uids(self):
        # write to a temp file then swap it in, so a crash mid-write can't wreck the real one
        tmp = CARDS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(u.hex() for u in self.allowed_uids), indent=2))
        tmp.replace(CARDS_FILE)

    # True if the card got added, False if it got removed
    def toggle_uid(self, uid):
        with self.lock:
            if uid in self.allowed_uids:
                self.allowed_uids.remove(uid)
                added = False
            else:
                self.allowed_uids.add(uid)
                added = True
            self._save_uids()
            return added
