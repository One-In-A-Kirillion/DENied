"""the dashboard server, for pi-server (the pi 5). runs forever, as a systemd user service

    ./run.sh server                  from the repo root
    server/install_service.sh        install it as a service (starts at boot, restarts if it dies)

it keeps the alarm's latest state, serves the dashboard page, and passes arm/disarm
from the page on to the alarm (pi-system), all over tailscale. two sockets:
    control  http://pi-server:5055   tailnet only. the full page, arm/disarm, and the
                                     routes the alarm talks to
    public   http://127.0.0.1:8055   point the cloudflare tunnel here and nowhere else.
                                     read-only, see web.py
the alarm runs fine without this. it's only the dashboard (and later, the detection check).

settings, all optional (environment variables, or Environment= in the service):
    SYSTEM_URL     where the alarm's link is            default http://pi-system:5056
    CONTROL_HOST   address(es) for the control socket,  default this machine's
                   comma separated                      tailscale addresses
    CONTROL_PORT   default 5055
    PUBLIC_PORT    default 8055 (always on 127.0.0.1)
    SYNC_INTERVAL  s between checks on the alarm        default 60
    SERVER_DATA    the json file it saves to            default server/server.json
    SERVER_CLIPS   folder for the alarm's clips + jobs  default server/clips
    INFERENCE_DEVICES  helpers that can check clips for us, name=url, comma separated, in
                   order of preference. e.g. fedoravon=http://fedoravon:5070. default none
    INFERENCE_DEVICE   auto | server | <a name from the list>. default auto (see devices.py)
    FORWARD_BUDGET s a helper gets for one check     default 6
    NTFY_TOPIC etc.  phone notifications, same as the alarm's (see notif.py). the server
                   sends the intruder alert when its own check says so
"""

from __future__ import annotations

import os
import signal
import threading
from pathlib import Path

from devices import FORWARD_BUDGET, Devices, Router
from elevations import Elevations
from inference import ClipChecker
from notif import Notifier
from store import Store
from sync import Sync
from tailnet import serve, tailscale_ips
from web import create_app

HERE = Path(__file__).resolve().parent
PAGE_DIR = HERE / "page"

SYSTEM_URL = os.environ.get("SYSTEM_URL", "http://pi-system:5056")
CONTROL_HOST = os.environ.get("CONTROL_HOST", "")
CONTROL_PORT = int(os.environ.get("CONTROL_PORT", "5055"))
PUBLIC_PORT = int(os.environ.get("PUBLIC_PORT", "8055"))
SYNC_INTERVAL = float(os.environ.get("SYNC_INTERVAL", "60"))
DATA_FILE = Path(os.environ.get("SERVER_DATA", str(HERE / "server.json")))
CLIPS_DIR = Path(os.environ.get("SERVER_CLIPS", str(HERE / "clips")))
INFERENCE_DEVICES = os.environ.get("INFERENCE_DEVICES", "")
INFERENCE_DEVICE = os.environ.get("INFERENCE_DEVICE", "auto")
BUDGET = float(os.environ.get("FORWARD_BUDGET", str(FORWARD_BUDGET)))


# `kill` / systemd stop (SIGTERM) should shut down the same way ctrl+c does
def _terminate(*_: object) -> None:
    raise KeyboardInterrupt


def main() -> None:
    signal.signal(signal.SIGTERM, _terminate)

    store = Store(DATA_FILE)
    devices = Devices(INFERENCE_DEVICES, INFERENCE_DEVICE)
    sync = Sync(store, SYSTEM_URL, SYNC_INTERVAL, on_sync=devices.check_health) # syncs right away
    elevations = Elevations(CLIPS_DIR, Router(devices, ClipChecker(), BUDGET), Notifier())
    control_hosts = [h.strip() for h in CONTROL_HOST.split(",") if h.strip()]

    # public first: it never has to wait for tailscale
    serve(create_app(store, sync, PAGE_DIR, control=False, elevations=elevations),
          ["127.0.0.1"], PUBLIC_PORT, "public")
    serve(create_app(store, sync, PAGE_DIR, control=True, elevations=elevations, devices=devices),
          control_hosts or tailscale_ips, CONTROL_PORT, "control")
    elevations.start()
    sync.start()
    print(f"Server: alarm at {SYSTEM_URL}, checking every {SYNC_INTERVAL:g} s. "
          f"clips checked by: {devices.setting} ({', '.join(d.name for d in devices.devices) or 'no helpers'})")

    try:
        threading.Event().wait() # the work happens in the threads
    except KeyboardInterrupt:
        print("\nshutting down")
    finally:
        sync.stop()


if __name__ == "__main__":
    main()
