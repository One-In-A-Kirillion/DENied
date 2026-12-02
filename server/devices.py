"""where the server's checks run: on a helper (the laptop, see helper/) when a good one is
there, otherwise on the server itself

    devices = Devices("fedoravon=http://fedoravon:5070", setting="auto")
    devices.check_health()                    # at start and at every sync (sync.py), never per check
    router = Router(devices, ClipChecker())
    verdict, photo = router.check(clip, pre)  # what elevations.py calls, same as a ClipChecker

INFERENCE_DEVICE (the setting):
    auto     the first helper (in INFERENCE_DEVICES order) whose last health check was good,
             otherwise the server itself
    server   always the server itself (yolo11s on its cpu)
    <name>   only that helper (and the server itself while it's down)

a check sent to a helper gets FORWARD_BUDGET s. if the helper fails or runs out of time the
server does it itself (about 4.5 s more), and that helper counts as down until the next sync
looks at its health again. so with the laptop gone, at most one check pays for finding out.

the budget: a clip gets here about 4.2 s after the trigger, and the alarm waits 15 s
(VERDICT_DEADLINE). a helper that fails at the last moment + our own check has to fit in
that: 4.2 + 5 + 4.5 = 13.7 < 15. (with 6 s it was 14.6 s, measured: too close.) raise both
together.

helpers are a list on purpose: a friend's machine is just another name=url.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, cast

import requests

from inference import Verdict

FORWARD_BUDGET = 5.0 # s a helper gets for one check
HEALTH_TIMEOUT = 2.0 # s per helper per health check (on the sync thread, never on a check)
SETTINGS = ("auto", "server")


class Checker(Protocol):
    def check(self, clip: Path, pre: float) -> tuple[Verdict, bytes | None]: ...


@dataclass
class Device:
    name: str
    url: str
    healthy: bool | None = None # None = not checked yet
    model: str = "" # what it says it runs
    gpu: bool = False
    error: str = "" # why it isn't healthy
    checked: float | None = None # epoch s, last health check


def parse_devices(spec: str) -> list[Device]:
    """ "fedoravon=http://fedoravon:5070, other=http://..." -> devices, in that order. ValueError if bad."""
    devices: list[Device] = []
    for part in (p.strip() for p in spec.split(",")):
        if not part:
            continue
        name, sep, url = part.partition("=")
        if not sep or not name.strip() or not url.strip().startswith(("http://", "https://")):
            raise ValueError(f"INFERENCE_DEVICES: '{part}' should look like name=http://host:port")
        if name.strip() in SETTINGS or any(d.name == name.strip() for d in devices):
            raise ValueError(f"INFERENCE_DEVICES: '{name.strip()}' can't be used as a name (taken)")
        devices.append(Device(name.strip(), url.strip().rstrip("/")))
    return devices


class Devices:
    def __init__(self, spec: str, setting: str = "auto") -> None:
        self.devices = parse_devices(spec)
        names = [d.name for d in self.devices]
        if setting not in SETTINGS and setting not in names:
            print(f"Devices: INFERENCE_DEVICE={setting} isn't auto, server or one of {names}. using auto")
            setting = "auto"
        self.setting = setting
        self._lock = threading.Lock()

    def check_health(self) -> None:
        for device in self.devices:
            healthy, info, error = self._ask(device)
            with self._lock:
                if healthy != device.healthy:
                    print(f"Devices: {device.name} is {'up' if healthy else f'down ({error})'}")
                device.healthy, device.error, device.checked = healthy, error, time.time()
                if healthy:
                    device.model = str(info.get("model", ""))
                    device.gpu = bool(info.get("gpu", False))

    def _ask(self, device: Device) -> tuple[bool, dict[str, Any], str]:
        try:
            response = requests.get(f"{device.url}/api/v1/health", timeout=HEALTH_TIMEOUT)
            response.raise_for_status()
            info = response.json()
        except requests.ConnectionError:
            return False, {}, "not reachable"
        except requests.Timeout:
            return False, {}, "no answer"
        except (requests.RequestException, ValueError) as err:
            return False, {}, type(err).__name__
        if not isinstance(info, dict) or not cast("dict[str, Any]", info).get("ok"):
            return False, {}, "says it isn't ready"
        return True, cast("dict[str, Any]", info), ""

    def choose(self) -> Device | None:
        """the helper to send the next check to, or None for the server itself. reads the cache only."""
        if self.setting == "server":
            return None
        with self._lock:
            for device in self.devices:
                if (self.setting == "auto" or self.setting == device.name) and device.healthy:
                    return device
        return None

    def failed(self, device: Device, error: str) -> None:
        """a check went wrong there: count it as down until the next health check."""
        with self._lock:
            device.healthy, device.error = False, error

    def view(self) -> dict[str, Any]:
        """for the dashboard: the setting, where the next check would go, and each helper."""
        chosen = self.choose()
        with self._lock:
            return {"setting": self.setting, "next": chosen.name if chosen else "server",
                    "devices": [asdict(d) for d in self.devices]}


class Router:
    """a Checker that sends the check to a helper when there's a good one, and does it itself otherwise."""

    def __init__(self, devices: Devices, local: Checker, budget: float = FORWARD_BUDGET) -> None:
        self.devices = devices
        self.local = local
        self.budget = budget

    def check(self, clip: Path, pre: float) -> tuple[Verdict, bytes | None]:
        device = self.devices.choose()
        if device is not None:
            began = time.monotonic()
            try:
                return self._forward(device, clip, pre)
            except (requests.RequestException, ValueError, KeyError, TypeError) as err:
                reason = "ran out of time" if isinstance(err, requests.Timeout) else type(err).__name__
                if isinstance(err, requests.HTTPError) and err.response is not None:
                    reason = f"said {err.response.status_code}"
                print(f"Router: {device.name} {reason} after {time.monotonic() - began:.1f} s, checking it here")
                self.devices.failed(device, reason)
        return self.local.check(clip, pre)

    def _forward(self, device: Device, clip: Path, pre: float) -> tuple[Verdict, bytes | None]:
        response = requests.post(
            f"{device.url}/api/v1/jobs", data=clip.read_bytes(),
            headers={"Content-Type": "video/mp4", "X-Job": json.dumps({"pre": pre, "budget": self.budget})},
            timeout=(HEALTH_TIMEOUT, self.budget),
        )
        response.raise_for_status()
        body = cast("dict[str, Any]", response.json())
        verdict = check_verdict(body["verdict"])
        photo = body.get("photo")
        return verdict, base64.b64decode(photo) if isinstance(photo, str) else None


def check_verdict(raw: Any) -> Verdict:
    """a helper's verdict, checked (it's from another machine). ValueError if it's not one."""
    if not isinstance(raw, dict):
        raise ValueError("verdict isn't an object")
    v = cast("dict[str, Any]", raw)
    if not isinstance(v.get("intruder"), bool):
        raise ValueError("verdict needs intruder: true/false")
    return {
        "intruder": v["intruder"],
        "description": str(v.get("description", ""))[:500],
        "model": str(v.get("model", "?"))[:100],
        "device": str(v.get("device", "?"))[:100],
        "frames": int(v.get("frames", 0)),
        "person_frames": int(v.get("person_frames", 0)),
        "best": float(v.get("best", 0.0)),
        "seconds": float(v.get("seconds", 0.0)),
    }
