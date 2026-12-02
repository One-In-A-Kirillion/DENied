"""serving a flask app on this machine's tailscale address, for the pi-to-pi links

    ready = serve(app, tailscale_ips, 5056, "link")   # returns immediately, serves in the background
    ready.wait(10)                                    # optional: until every address is being served
    guard(app)                                # refuse requests a web page could fake

both pis talk to each other over tailscale, and anything on the tailnet may arm or
disarm (there's no login on purpose). binding the tailscale address, and not 0.0.0.0,
keeps those routes off the home wifi and away from the cloudflare tunnel, which only
ever reaches 127.0.0.1.

at boot tailscale can come up after us, so serve() keeps retrying until the address
exists instead of crashing.
"""

from __future__ import annotations

import ipaddress
import logging
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from urllib.parse import urlsplit

from flask import Flask, Response, request
from werkzeug.serving import make_server

BIND_RETRY = 2.0 # s between tries while the address isn't there yet

_print_lock = threading.Lock() # the threads for each address start together, and would mix their lines

Hosts = Sequence[str] | Callable[[], Sequence[str]]


def tailscale_ips() -> list[str]:
    """this machine's tailscale addresses (ipv4 first), or [] if tailscale isn't up yet."""
    try:
        out = subprocess.run(["tailscale", "ip"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    ips: list[str] = []
    for line in out.stdout.split():
        try:
            ipaddress.ip_address(line)
        except ValueError:
            continue
        ips.append(line)
    return ips


def serve(app: Flask, hosts: Hosts, port: int, name: str) -> threading.Event:
    """serves app on every address in hosts, each in its own background thread.
    hosts can be a function (like tailscale_ips): it's asked again until it has an answer.
    the event it returns gets set once every address is being served."""
    # werkzeug prints a line per request. the page polls every 2 s, so that would bury
    # everything else in the journal. errors still get printed
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    ready = threading.Event()
    threading.Thread(target=_serve_all, args=(app, hosts, port, name, ready), name=name, daemon=True).start()
    return ready


def _say(message: str) -> None:
    with _print_lock:
        print(message, flush=True)


def _serve_all(app: Flask, hosts: Hosts, port: int, name: str, ready: threading.Event) -> None:
    told = False
    while True:
        found = list(hosts() if callable(hosts) else hosts)
        if found:
            break
        if not told:
            _say(f"{name}: no tailscale address yet, waiting for it")
            told = True
        time.sleep(BIND_RETRY)
    bound = [threading.Event() for _ in found]
    for host, done in zip(found, bound):
        threading.Thread(target=_serve_one, args=(app, host, port, name, done), name=f"{name} {host}",
                         daemon=True).start()
    for done in bound:
        done.wait()
    ready.set()


def _serve_one(app: Flask, host: str, port: int, name: str, bound: threading.Event) -> None:
    told = False
    while True:
        try:
            server = make_server(host, port, app, threaded=True)
            break
        except (OSError, SystemExit) as err: # werkzeug exits when the port is taken
            if not told:
                _say(f"{name}: can't use {_url(host, port)} yet ({err or 'port taken'}), retrying")
                told = True
        time.sleep(BIND_RETRY)
    _say(f"{name}: {_url(host, port)}")
    bound.set()
    server.serve_forever()


def _url(host: str, port: int) -> str:
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def _hostname(netloc: str) -> str:
    return (urlsplit(f"//{netloc}").hostname or "").lower()


def allowed_host(host: str) -> bool:
    """True if a Host header names this machine the way the tailnet does: an ip address,
    a magicdns short name ("pi-server") or a *.ts.net name. anything else is a dns
    rebinding attempt (some website's own name pointed at our address)."""
    name = _hostname(host)
    if not name:
        return False
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    return "." not in name or name.endswith(".ts.net")


def guard(app: Flask, also: tuple[str, ...] = ()) -> None:
    """refuses requests that a web page in someone's browser could make on its own.
    with no login, these are what stop a random site from disarming the alarm.
    also: content types a POST may have besides json (like "video/mp4"). a form on another
    site can't send those either."""

    @app.before_request
    def tailnet_only() -> Response | None:
        if not allowed_host(request.host):
            return Response("Unknown host name", 403)
        if request.method == "POST":
            # browsers say which site a POST came from: other sites don't get to control the alarm
            origin = request.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != request.host.lower():
                return Response("Cross-site request refused", 403)
            # a form on another site can't send json without asking first (cors), and we never say yes
            if not request.is_json and request.mimetype not in also:
                return Response("Send JSON", 415)
        return None
