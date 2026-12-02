"""what the server remembers: the alarm's last known state and the arm/disarm commands

    store = Store(path)
    store.offer_state(state)      # True if it was newer than what we had (and got kept)
    store.add_command("arm")      # queued until the alarm says it got it
    store.view(control=True)      # what GET /api/v1/state answers

the alarm (pi-system) is in charge of its own state: it changes it from cards and the
schedule too, not just from us. so we only ever keep the newest copy it sends.
"newest" = a higher version, or a different boot id (the alarm restarted, so its
counter started over at 1).

commands are the other way round: they're ours until the alarm acks them. arm and
disarm mean "be in this state", so only the newest one matters. a new command
replaces an older pending one, and a pending one expires after COMMAND_TTL s: a
disarm pressed while the alarm was offline shouldn't land hours later, after
someone re-armed it with a card.

everything is saved to one json file (temp file + swap, so a crash can't leave half
a file). thread safe: the web server and the sync thread both use it.
"""

from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

COMMAND_TTL = 600 # s a command waits for the alarm before it's dropped
RECENT_COMMANDS = 10 # finished commands kept, for the dashboard
ACTIONS = ("arm", "disarm")

# alarm state fields the public page may see. the full state also has the log,
# which names card ids, so it stays on the tailnet
PUBLIC_KEYS = ("state", "version", "time")

Status = Literal["pending", "done", "superseded", "expired", "rejected"]


class Command(TypedDict):
    id: str
    action: str
    created: float # epoch s
    status: Status
    finished: float | None


class Saved(TypedDict):
    alarm: dict[str, Any] | None
    last_seen: float | None
    commands: list[Command]


def check_state(state: Any) -> dict[str, Any]:
    """the state as a dict, or ValueError if it isn't one we can use."""
    if not isinstance(state, dict):
        raise ValueError("state must be a JSON object")
    state = cast("dict[str, Any]", state)
    boot = state.get("boot")
    version = state.get("version")
    if not isinstance(boot, str) or not 0 < len(boot) <= 64:
        raise ValueError("state needs a boot id")
    # bool is an int in python, but true isn't a version
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValueError("state needs a version (whole number, 0 or more)")
    if not isinstance(state.get("state"), str):
        raise ValueError("state needs a state name")
    return state


def is_newer(new: dict[str, Any], old: dict[str, Any] | None) -> bool:
    if old is None or new["boot"] != old["boot"]:
        return True
    return new["version"] > old["version"]


class Store:
    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        saved = self._load()
        self._alarm = saved["alarm"]
        self._last_seen = saved["last_seen"] # any contact with the alarm, either way
        self._commands = saved["commands"] # oldest first
        self._reachable: bool | None = None # could we reach it last time we tried (None = not tried)
        self._error = "" # why not

    # ------------------------------------------------------------ alarm state

    def offer_state(self, state: dict[str, Any]) -> bool:
        """keeps state if it's newer than the cached one. True if it was kept."""
        state = check_state(state)
        with self._lock:
            self._last_seen = time.time()
            kept = is_newer(state, self._alarm)
            if kept:
                self._alarm = copy.deepcopy(state)
            self._save()
            return kept

    def reached(self, ok: bool, error: str = "") -> None:
        """result of the server's own attempt to talk to the alarm."""
        with self._lock:
            self._reachable = ok
            self._error = "" if ok else error
            if ok:
                # saved too (once a sync, a tiny file), so after a restart the page doesn't
                # say we last heard from it whenever the state last changed
                self._last_seen = time.time()
                self._save()

    def link(self) -> tuple[bool | None, str]:
        """(could we reach the alarm last time, and if not why). None = haven't tried yet."""
        with self._lock:
            return self._reachable, self._error

    # ------------------------------------------------------------ commands

    def add_command(self, action: str) -> Command:
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        command: Command = {
            "id": secrets.token_hex(8),
            "action": action,
            "created": time.time(),
            "status": "pending",
            "finished": None,
        }
        with self._lock:
            for old in self._commands:
                if old["status"] == "pending":
                    self._finish(old, "superseded")
            self._commands.append(command)
            self._trim()
            self._save()
            return command.copy()

    def pending(self) -> Command | None:
        """the command waiting to go to the alarm, if any. expires old ones first."""
        with self._lock:
            now = time.time()
            changed = False
            waiting: Command | None = None
            for command in self._commands:
                if command["status"] != "pending":
                    continue
                if now - command["created"] > COMMAND_TTL:
                    self._finish(command, "expired")
                    changed = True
                else:
                    waiting = command
            if changed:
                self._trim()
                self._save()
            return None if waiting is None else waiting.copy()

    def finish(self, command_id: str, status: Status) -> None:
        """the alarm answered for this command. ignored if it's not pending anymore."""
        with self._lock:
            for command in self._commands:
                if command["id"] == command_id and command["status"] == "pending":
                    self._finish(command, status)
                    self._trim()
                    self._save()
                    return

    def _finish(self, command: Command, status: Status) -> None:
        command["status"] = status
        command["finished"] = time.time()

    # pending ones always stay, plus the newest RECENT_COMMANDS finished ones
    def _trim(self) -> None:
        finished = [c for c in self._commands if c["status"] != "pending"]
        drop = {c["id"] for c in finished[:-RECENT_COMMANDS]} if len(finished) > RECENT_COMMANDS else set[str]()
        self._commands = [c for c in self._commands if c["id"] not in drop]

    # ------------------------------------------------------------ what the page sees

    def view(self, control: bool) -> dict[str, Any]:
        """the GET /api/v1/state answer. public (control=False) gets no log and no commands."""
        with self._lock:
            alarm = copy.deepcopy(self._alarm)
            if alarm is not None and not control:
                alarm = {key: alarm[key] for key in PUBLIC_KEYS if key in alarm}
            view: dict[str, Any] = {
                "control": control,
                "now": time.time(),
                "alarm": alarm,
                "reachable": self._reachable,
                "last_seen": self._last_seen,
            }
            if control:
                view["error"] = self._error
                view["commands"] = [c.copy() for c in reversed(self._commands)] # newest first
            return view

    # ------------------------------------------------------------ file

    def _load(self) -> Saved:
        empty: Saved = {"alarm": None, "last_seen": None, "commands": []}
        try:
            data = json.loads(self._path.read_text())
            alarm = data["alarm"]
            saved: Saved = {
                "alarm": None if alarm is None else check_state(alarm),
                "last_seen": None if data["last_seen"] is None else float(data["last_seen"]),
                "commands": [_check_command(c) for c in data["commands"]],
            }
            return saved
        except FileNotFoundError:
            return empty # first run
        except (OSError, ValueError, TypeError, KeyError) as err:
            # start empty, but keep the old file: the next save would overwrite it
            print(f"Store: can't use {self._path.name} ({err}), starting empty")
            try:
                self._path.replace(self._path.with_suffix(".json.bad"))
            except OSError:
                pass
            return empty

    # call with the lock held. a failed save is printed, not raised: the server keeps
    # working from memory, and the alarm is the one in charge of its state anyway
    def _save(self) -> None:
        data: Saved = {"alarm": self._alarm, "last_seen": self._last_seen, "commands": self._commands}
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data, indent=2))
            tmp.replace(self._path)
        except OSError as err:
            print(f"Store: couldn't save {self._path.name} ({err})")


def _check_command(raw: Any) -> Command:
    if not isinstance(raw, dict):
        raise ValueError("bad command")
    c = cast("dict[str, Any]", raw)
    if c.get("action") not in ACTIONS or c.get("status") not in ("pending", "done", "superseded", "expired", "rejected"):
        raise ValueError("bad command")
    finished = c.get("finished")
    return {
        "id": str(c["id"]),
        "action": str(c["action"]),
        "created": float(c["created"]),
        "status": c["status"],
        "finished": None if finished is None else float(finished),
    }
