"""card side of the alarm: who's allowed, and what to do when a card shows up

(documentation in this file was made with the help of AI. small comments are ours)

no hardware in here. a background thread asks an MFRC522 (mfrc522.py) for cards.

    rfid = RFID(on_accept=..., on_reject=..., on_add=..., on_remove=...)
    rfid.start()             # doesn't scan until started
    rfid.manage_next_card()  # next card gets added/removed instead
    rfid.close()

callbacks get the uid (bytes). they run on the scan thread, so keep them quick.
    on_accept: on the allowed list       on_reject: not on the list
    on_add / on_remove: manage mode, card added to / removed from the list

scan loop: asks for a card every ~0.1s. a held card reads every time, so
SCAN_COOLDOWN swallows repeats. take the card away to scan again. a failed read
doesn't count as taking it away.

manage mode: manage_next_card() opens a MANAGE_TIMEOUT s window. next card in it
toggles on/off the list (unknown = add, known = remove). expires silently.

allowed list: cards.json next to this file, hex strings, rewritten on every change
(gitignored on purpose).

errors: a failed read or a callback raising gets printed, loop retries after 1s.

testing: RFID(reader=...) takes anything with scan_once() and close(). mfrc522
(and spidev) is only imported if you don't pass one, so this loads on a laptop.
"""

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

# uids saved as hex strings, ex: ["deadbeef"]
CARDS_FILE = Path(__file__).resolve().parent / "cards.json"

# TODO: replace cooldown system with proper HALT commands
SCAN_INTERVAL = 0.1
SCAN_COOLDOWN = 0.5 # to prevent repeated scanning of same card
MANAGE_TIMEOUT = 10 # seconds manage mode waits for a card before giving up

# anything that can hand us card uids (the real one is MFRC522 in mfrc522.py)
class CardReader(Protocol):
    def scan_once(self) -> bytes | None: ...
    def close(self) -> None: ...

# what alarm.py talks to: start(), close(), manage_next_card(), toggle_uid()
class RFID:
    def __init__(
        self,
        on_accept: Callable[[bytes], None],
        on_reject: Callable[[bytes], None],
        on_add: Callable[[bytes], None],
        on_remove: Callable[[bytes], None],
        reader: CardReader | None = None,
    ) -> None:
        self.allowed_uids: set[bytes] = self._load_uids()
        # every callback gets the card's uid
        self.on_accept = on_accept # known card, outside manage mode
        self.on_reject = on_reject # unknown card, outside manage mode
        self.on_add = on_add # manage mode: card got added
        self.on_remove = on_remove # manage mode: card got removed
        self.last_uid: bytes | None = None # most recently detected card
        self.last_seen = 0.0 # monotonic timestamp of last detection
        self.lock = threading.RLock() # guards allowed_uids and _manage_deadline

        self._closed = False
        self._manage_deadline = 0.0 # monotonic time manage mode runs out (0 = off)
        self.stop_event = threading.Event()
        self.bg_thread: threading.Thread | None = None # will contain bg thread later

        if reader is None:
            # only here so this file loads on a laptop without spidev
            from mfrc522 import MFRC522
            reader = MFRC522() # cleans up after itself if it fails
        self.reader: CardReader = reader

    def _handle_card_read(self, uid: bytes) -> None:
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

    
    def _scan_loop(self) -> None:
        while not self.stop_event.is_set():
            # one bad spi read (or a callback blowing up) shouldn't blow up everything
            try:
                uid = self.reader.scan_once()
                if uid is not None:
                    self._handle_card_read(uid)
            except Exception as err:
                print(f"scan failed ({err}), retrying in 1s")
                # we can't tell if the card left during the retry wait (longer than
                # SCAN_COOLDOWN), so don't let it count as a second scan
                held = time.monotonic() - self.last_seen < SCAN_COOLDOWN
                self.stop_event.wait(1.0)
                if held:
                    self.last_seen = time.monotonic()
                continue
            self.stop_event.wait(SCAN_INTERVAL)

    def start(self) -> None:
        if self._closed: raise RuntimeError("RFID reader is closed")
        if self.bg_thread is not None and self.bg_thread.is_alive():
            return

        self.stop_event.clear()
        self.bg_thread = threading.Thread(
            target=self._scan_loop,
            name="scan that thang",
            daemon=True)
        self.bg_thread.start()

    def close(self) -> None:
        if self._closed: return
        self._closed = True
        self.stop_event.set()
        if self.bg_thread is not None and self.bg_thread.is_alive():
            self.bg_thread.join()

        self.reader.close()

    # next card scanned gets toggled on/off the list (on_add / on_remove), for MANAGE_TIMEOUT s
    # calling again restarts the timer
    def manage_next_card(self) -> None:
        with self.lock:
            self._manage_deadline = time.monotonic() + MANAGE_TIMEOUT

    # stop manage mode early (dashboard Cancel button)
    def cancel_manage(self) -> None:
        with self.lock:
            self._manage_deadline = 0.0

    # seconds of manage mode left, 0.0 if it isn't on (dashboard countdown)
    def manage_time_left(self) -> float:
        with self.lock:
            return max(0.0, self._manage_deadline - time.monotonic())

    def _load_uids(self) -> set[bytes]:
        try:
            uids = {bytes.fromhex(h) for h in json.loads(CARDS_FILE.read_text())}
            return uids - {b""}
        except FileNotFoundError:
            return set() # first run
        except (OSError, ValueError, TypeError) as err:
            # start empty, but keep the old file: the next save would overwrite it
            print(f"RFID: can't use {CARDS_FILE.name} ({err}), starting with no cards")
            try:
                CARDS_FILE.replace(CARDS_FILE.with_suffix(".json.bad"))
            except OSError:
                pass
            return set()

    def _save_uids(self) -> None:
        # write to a temp file then swap it in, so a crash mid-write can't wreck the real one
        tmp = CARDS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(sorted(u.hex() for u in self.allowed_uids), indent=2))
        tmp.replace(CARDS_FILE)

    # True if the card got added, False if it got removed. OSError if it couldn't be saved
    def toggle_uid(self, uid: bytes) -> bool:
        with self.lock:
            if uid in self.allowed_uids:
                self.allowed_uids.remove(uid)
                added = False
            else:
                self.allowed_uids.add(uid)
                added = True
            try:
                self._save_uids()
            except OSError:
                # undo, so what we accept always matches what's saved
                self.allowed_uids ^= {uid}
                raise
            return added