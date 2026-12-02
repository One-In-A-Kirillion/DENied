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
    GET  /api/v1/elevations/<id>/photo.jpg   the picture of a check (public too)
control app only:
    POST /api/v1/state           the alarm pushing its state (newer wins, see store.py).
                                 also sends a waiting command right away
    POST /api/v1/commands        {"action": "arm" | "disarm"}: queued, pushed in the
                                 background, answers 202 right away
    GET  /api/v1/commands/pending
    POST /api/v1/elevations      a clip to check (body: the mp4, header X-Elevation: json
                                 info). answers 202 and the job right away
    GET  /api/v1/elevations/<id>                  the job (its verdict once there is one)
    POST /api/v1/elevations/<id>/claim-fallback   the alarm gave up waiting: may it notify?
    POST /api/v1/elevations/<id>/cancel           the alarm was disarmed: nobody notifies
    GET  /api/v1/elevations/<id>/clip.mp4
(see elevations.py for how the checks and the notification claim work)

the page is read from disk on every request, so it can be edited (or replaced) while
the server runs. the server only depends on the api, never on what the page looks like.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from flask.typing import ResponseReturnValue

from devices import Devices
from elevations import Elevations, check_info
from store import Store
from sync import Sync
from tailnet import guard

MAX_BODY = 256 * 1024 # bytes. a state with a long log is a few kB
MAX_CLIP = 32 * 1024 * 1024 # bytes. a 7 s 720p clip is about 1.5 MB


def _body() -> Any:
    return request.get_json(silent=True)


def create_app(store: Store, sync: Sync, page_dir: Path, control: bool,
               elevations: Elevations | None = None, devices: Devices | None = None) -> Flask:
    app = Flask(__name__, static_folder=None) # page/ is served by hand, below
    app.config["MAX_CONTENT_LENGTH"] = MAX_BODY
    if control:
        guard(app, also=("video/mp4",))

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
        view = store.view(control)
        view["elevations"] = elevations.recent(control) if elevations is not None else []
        if control and devices is not None:
            view["inference"] = devices.view() # where checks run: the helpers and their health
        return jsonify(view)

    if elevations is not None:
        photos = elevations

        # both sides: the picture of a check (read-only, the public page shows it too)
        @app.get("/api/v1/elevations/<job_id>/photo.jpg")
        def elevation_photo(job_id: str) -> ResponseReturnValue:
            if photos.view(job_id) is None: # also keeps job_id from being a path
                abort(404)
            path = photos.photo_path(job_id)
            if not path.is_file():
                abort(404)
            return send_file(path, max_age=0)

    if not control:
        return app

    @app.post("/api/v1/state")
    def post_state() -> ResponseReturnValue:
        body = _body()
        try:
            kept = store.offer_state(body)
        except ValueError as err:
            return jsonify(error=str(err)), 400
        # checks the alarm had to notify for itself (it couldn't reach us to ask)
        notified = cast("dict[str, Any]", body).get("notified")
        if elevations is not None and isinstance(notified, list):
            elevations.system_notified([str(n) for n in cast("list[Any]", notified)])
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

    if elevations is None:
        return app
    jobs = elevations

    @app.post("/api/v1/elevations")
    def post_elevation() -> ResponseReturnValue:
        request.max_content_length = MAX_CLIP
        if request.mimetype != "video/mp4":
            return jsonify(error="send the clip as video/mp4"), 415
        try:
            info = check_info(json.loads(request.headers.get("X-Elevation", "{}")))
        except ValueError as err: # bad json is a ValueError too
            return jsonify(error=str(err)), 400
        try:
            job = jobs.add(request.get_data(), info)
        except ValueError as err:
            return jsonify(error=str(err)), 400
        except OSError as err:
            return jsonify(error=f"couldn't save the clip ({err})"), 500
        return jsonify(job), 202

    @app.get("/api/v1/elevations/<job_id>")
    def get_elevation(job_id: str) -> ResponseReturnValue:
        job = jobs.view(job_id)
        return (jsonify(job), 200) if job is not None else (jsonify(error="no such job"), 404)

    @app.post("/api/v1/elevations/<job_id>/claim-fallback")
    def claim_fallback(job_id: str) -> ResponseReturnValue:
        granted, job = jobs.claim_fallback(job_id)
        return jsonify(granted=granted, job=job)

    @app.post("/api/v1/elevations/<job_id>/cancel")
    def cancel_elevation(job_id: str) -> ResponseReturnValue:
        job = jobs.cancel(job_id)
        return (jsonify(job), 200) if job is not None else (jsonify(error="no such job"), 404)

    @app.get("/api/v1/elevations/<job_id>/clip.mp4")
    def elevation_clip(job_id: str) -> ResponseReturnValue:
        if jobs.view(job_id) is None: # also keeps job_id from being a path
            abort(404)
        path = jobs.clip_path(job_id)
        if not path.is_file():
            abort(404)
        return send_file(path, max_age=0)

    return app
