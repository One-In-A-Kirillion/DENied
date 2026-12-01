"""the dashboard's web side, as two separate flask apps on two separate sockets

    public = create_app(store, sync, PAGE_DIR, control=False)   # 127.0.0.1, for the cloudflare tunnel
    control = create_app(store, sync, PAGE_DIR, control=True)   # the tailscale address only

the cloudflare tunnel delivers every visitor from 127.0.0.1, so the source address
can't tell the public from us. the socket can: the tunnel only ever points at the
public port, and the public app simply has no routes that change anything (a POST
there is a 404 or 405, whatever the page does).

routes, both apps:
    GET  /                       the page (page/index.html)
    GET  /<file>                 anything else in page/ (css, js)
    GET  /api/v1/state           cached alarm state + whether the alarm is reachable.
                                 public: state name and version only, no log
control app only:
    POST /api/v1/state           the alarm pushing its state (newer wins, see store.py).
                                 also sends a waiting command right away
    POST /api/v1/commands        {"action": "arm" | "disarm"}: queued, pushed in the
                                 background, answers 202 right away
    GET  /api/v1/commands/pending

the page is read from disk on every request, so it can be edited (or replaced) while
the server runs. the server only depends on the api, never on what the page looks like.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from flask import Flask, Response, jsonify, request, send_from_directory
from flask.typing import ResponseReturnValue

from store import Store
from sync import Sync
from tailnet import guard

MAX_BODY = 256 * 1024 # bytes. a state with a long log is a few kB


def _body() -> Any:
    return request.get_json(silent=True)


def create_app(store: Store, sync: Sync, page_dir: Path, control: bool) -> Flask:
    app = Flask(__name__, static_folder=None) # page/ is served by hand, below
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY
    if control:
        guard(app)

    @app.after_request
    def no_caching(response: Response) -> Response:
        # the page can change under us at any time, and the state always does
        response.headers["Cache-Control"] = "no-cache" if response.mimetype != "application/json" else "no-store"
        return response

    @app.get("/")
    def index() -> ResponseReturnValue:
        return send_from_directory(page_dir, "index.html", max_age=0)

    @app.get("/<path:name>")
    def page_file(name: str) -> ResponseReturnValue:
        # send_from_directory refuses ../ and anything else outside page/
        return send_from_directory(page_dir, name, max_age=0)

    @app.get("/api/v1/state")
    def get_state() -> ResponseReturnValue:
        return jsonify(store.view(control))

    if not control:
        return app

    @app.post("/api/v1/state")
    def post_state() -> ResponseReturnValue:
        try:
            kept = store.offer_state(_body())
        except ValueError as err:
            return jsonify(error=str(err)), 400
        # the alarm just showed it's up (it pushes when it starts too): a command that
        # couldn't reach it doesn't have to wait for the next sync
        if store.pending() is not None:
            sync.poke()
        return jsonify(ok=True, kept=kept)

    @app.post("/api/v1/commands")
    def post_command() -> ResponseReturnValue:
        body = _body()
        action = cast("dict[str, Any]", body).get("action") if isinstance(body, dict) else None
        try:
            command = store.add_command(str(action))
        except ValueError as err:
            return jsonify(error=str(err)), 400
        sync.poke() # the push happens on the sync thread, not here
        return jsonify(command), 202

    @app.get("/api/v1/commands/pending")
    def get_pending() -> ResponseReturnValue:
        command = store.pending()
        return jsonify([] if command is None else [command])

    return app
