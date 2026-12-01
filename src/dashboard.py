"""Local web dashboard for the alarm.

    from dashboard import start_dashboard
    start_dashboard(alarm)   # returns immediately; open http://127.0.0.1:5055
    alarm.run()

Set the DASHBOARD_PASSWORD environment variable to require a login (any
username). Do this before making the dashboard reachable from other machines.

To try it without the camera or Pi:  python3 test_dashboard.py
"""

from __future__ import annotations

import hmac
import os
import threading
import time
from queue import SimpleQueue
from typing import Any, Protocol

from flask import Flask, Response, jsonify, request
from flask.typing import ResponseReturnValue

from clock import Clock
from notif import Notifier
from rfid import RFID
from states import Event, State

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DENied</title>
<style>
:root{color-scheme:light;--ink:#000;--muted:#444;--faint:#ccc;--green:#1a7f37;--red:#c62828;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;padding:20px;background:#fff;color:var(--ink);font-family:system-ui,sans-serif}
.wrap{max-width:1400px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:16px}
h1{margin:0;font-size:1.5rem}
header span{font-size:.85rem;color:var(--muted)}
.cols{display:flex;gap:16px;align-items:flex-start}
.col{display:flex;flex-direction:column;gap:16px;min-width:0}
.left{flex:1.4 1 0}
.right{flex:1 1 0}
section{background:#fff;border:1px solid var(--ink);padding:0 12px 12px}
h2{margin:0 -12px 12px;padding:8px 12px;border-bottom:1px solid var(--ink);font-size:.85rem;font-weight:600;display:flex;align-items:center;gap:8px}
.help{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border:1px solid var(--ink);border-radius:50%;font-size:.75rem;font-weight:700;cursor:help}
.alarm-row{display:flex;gap:12px}
#state{flex:1;padding:20px 16px;border:1px solid var(--ink);background:#fff;color:var(--ink);font-size:2rem;font-weight:700}
#state.disarmed{background:var(--green);color:#fff}
#state.armed,#state.verifying,#state.alert,#state.cooldown{background:var(--red);color:#fff}
button{padding:8px 14px;border:1px solid var(--ink);border-radius:0;background:#fff;color:var(--ink);font:inherit;font-size:.9rem;cursor:pointer}
button:hover:not(:disabled){background:var(--ink);color:#fff}
button:disabled{opacity:.45;cursor:default}
#toggle{min-width:150px;font-size:1.1rem;font-weight:600}
.scroll{max-height:30vh;overflow:auto}
table{width:100%;border-collapse:collapse;font:.8rem var(--mono)}
td{padding:4px 6px;border-bottom:1px solid var(--faint);vertical-align:top}
td:first-child{white-space:nowrap}
.win{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 0;border-bottom:1px solid var(--faint);font-size:.85rem}
.win label{display:flex;align-items:center;gap:4px;white-space:nowrap}
.days{display:flex;flex-wrap:wrap;gap:4px 12px;width:100%}
.win button{margin-left:auto}
input{accent-color:var(--ink)}
input[type=time]{padding:3px;border:1px solid var(--ink);border-radius:0;background:#fff;color:var(--ink);font:inherit}
#msg{font-size:.85rem;color:var(--muted)}
#photo{color:var(--muted);font-size:.85rem}
#photo img{display:block;width:100%;height:auto;max-height:70vh;object-fit:contain;border:1px solid var(--ink)}
#photo div{margin-top:6px;font:.75rem var(--mono)}
.cardrow{display:flex;gap:8px;align-items:center;padding:6px 0;border-bottom:1px solid var(--faint);font:.85rem var(--mono)}
.cardrow button{margin-left:auto}
#scanning{padding:10px;border:1px solid var(--ink);margin-bottom:8px;display:none}
#cardmsg{font-size:.85rem;color:var(--muted)}
@media(max-width:820px){.cols{flex-direction:column;align-items:stretch}.col{display:contents}.alarm{order:1}.alerts{order:2}.photo{order:3}.schedule{order:4}.cards{order:5}}
</style></head><body>
<div class="wrap">
<header><h1>DENied</h1><span>ESE 1110 | Team 7</span></header>
<div class="cols">
<div class="col left">
<section class="alarm"><h2>Alarm</h2>
<div class="alarm-row"><div id="state">...</div><button id="toggle" disabled>...</button></div></section>
<section class="schedule"><h2>Schedule <span class="help" title="The alarm arms at the start time and disarms at the end time. An end time earlier than the start runs overnight.">?</span></h2>
<div id="windows"></div>
<p><button id="add">Add window</button> <button id="save">Save schedule</button> <span id="msg"></span></p>
</section>
<section class="cards"><h2>Cards <span class="help" title="Press Add / remove card, then scan a card within the time limit. A new card is added to the allowed list. A card already on the list is removed.">?</span></h2>
<div id="scanning"><span id="scantext"></span> <button id="cancel">Cancel</button></div>
<div id="cards"></div>
<p><button id="manage">Add / remove card</button> <span id="cardmsg"></span></p>
</section>
</div>
<div class="col right">
<section class="alerts"><h2>Recent notifications</h2><div class="scroll"><table id="notes"></table></div></section>
<section class="photo"><h2>Last photo</h2><div id="photo">No photo</div></section>
</div>
</div>
</div>
<script>
const $ = id => document.getElementById(id);
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const JSON_POST = {method: "POST", headers: {"Content-Type": "application/json"}};
let windows = [];
let shownPhoto = null;
let knownCards = null;   // card list from the previous poll
let wasManaging = false;
let manageEnds = 0;      // browser clock time (ms) when scan mode runs out
let cardNote = "";

async function refresh() {
  try {
    const s = await (await fetch("/api/status")).json();
    $("state").textContent = s.state;
    $("state").className = s.state.toLowerCase();
    const disarmed = s.state === "DISARMED";
    $("toggle").textContent = disarmed ? "Arm" : "Disarm";
    $("toggle").dataset.want = disarmed ? "arm" : "disarm";
    $("toggle").disabled = false;

    const table = $("notes");
    table.innerHTML = "";
    if (!s.notifications.length) table.insertRow().insertCell().textContent = "None";
    s.notifications.forEach(n => {
      const row = table.insertRow();
      row.insertCell().textContent = n.time;
      row.insertCell().textContent = n.message;
      row.insertCell().textContent = n.kind === "info" ? "info" : (n.ok ? "sent" : "FAILED") + (n.had_image ? " + photo" : "");
    });

    drawCards(s.cards, s.manage_left);

    if (s.photo_time !== shownPhoto) {
      shownPhoto = s.photo_time;
      $("photo").innerHTML = s.photo_time
        ? '<img src="/photo.jpg?t=' + s.photo_time + '"><div>' + s.photo_when + "</div>"
        : "No photo";
    }
  } catch (e) {
    $("state").textContent = "OFFLINE";
    $("state").className = "";
  }
}

function hexGroups(h) { return h.match(/.{1,2}/g).join(" ").toUpperCase(); }

function drawCards(cards, left) {
  const managing = left > 0;
  if (managing) manageEnds = Date.now() + left * 1000;
  if (knownCards !== null) {
    const added = cards.filter(c => !knownCards.includes(c));
    const removed = knownCards.filter(c => !cards.includes(c));
    if (added.length) cardNote = "Card added: " + hexGroups(added[0]);
    else if (removed.length) cardNote = "Card removed: " + hexGroups(removed[0]);
    else if (wasManaging && !managing) cardNote = "No card scanned";
  }
  knownCards = cards;
  wasManaging = managing;
  $("manage").disabled = managing;
  $("scanning").style.display = managing ? "block" : "none";
  $("cardmsg").textContent = managing ? "" : cardNote;
  const box = $("cards");
  box.innerHTML = "";
  if (!cards.length) box.textContent = "No cards yet";
  cards.forEach(c => {
    const row = document.createElement("div");
    row.className = "cardrow";
    const name = document.createElement("span");
    name.textContent = hexGroups(c);
    const rm = document.createElement("button");
    rm.textContent = "Remove";
    rm.onclick = async () => {
      if (!confirm("Remove card " + hexGroups(c) + "?")) return;
      await fetch("/api/cards/remove", {...JSON_POST, body: JSON.stringify({uid: c})});
      refresh();
    };
    row.append(name, rm);
    box.append(row);
  });
}

// countdown text, redrawn often so it ticks smoothly between polls
setInterval(() => {
  const left = Math.ceil((manageEnds - Date.now()) / 1000);
  if ($("scanning").style.display === "block" && left > 0)
    $("scantext").textContent = "Scan a card now (" + left + " s)";
}, 250);

$("manage").onclick = async () => {
  cardNote = "";
  await fetch("/api/cards/manage", {method: "POST"});
  refresh();
};
$("cancel").onclick = async () => {
  await fetch("/api/cards/cancel", {method: "POST"});
  refresh();
};

$("toggle").onclick = async () => {
  $("toggle").disabled = true;  // stops a double click from toggling twice
  await fetch("/api/toggle", {...JSON_POST, body: JSON.stringify({want: $("toggle").dataset.want})});
  setTimeout(refresh, 600);
};

function drawSchedule() {
  $("windows").innerHTML = "";
  windows.forEach((w, i) => {
    const row = document.createElement("div");
    row.className = "win";
    const days = document.createElement("div");
    days.className = "days";
    DAYS.forEach((name, n) => {
      const label = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox";
      box.checked = w.days.includes(n);
      box.onchange = () => { w.days = box.checked ? [...w.days, n] : w.days.filter(x => x !== n); };
      label.append(box, name);
      days.append(label);
    });
    row.append(days);
    for (const key of ["start", "end"]) {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "time";
      input.value = w[key];
      input.onchange = () => { w[key] = input.value; };
      label.append(key[0].toUpperCase() + key.slice(1) + " ", input);
      row.append(label);
    }
    const remove = document.createElement("button");
    remove.textContent = "Remove";
    remove.onclick = () => { windows.splice(i, 1); drawSchedule(); };
    row.append(remove);
    $("windows").append(row);
  });
}

$("add").onclick = () => {
  windows.push({days: [0, 1, 2, 3, 4, 5, 6], start: "22:00", end: "06:00"});
  drawSchedule();
};

$("save").onclick = async () => {
  const r = await fetch("/api/schedule", {...JSON_POST, body: JSON.stringify(windows)});
  const data = await r.json();
  if (r.ok) { windows = data; drawSchedule(); $("msg").textContent = "Saved"; }
  else $("msg").textContent = data.error;
};

(async () => {
  windows = await (await fetch("/api/schedule")).json();
  drawSchedule();
})();
(async function loop() {
  await refresh();
  setTimeout(loop, wasManaging ? 500 : 2000);   // poll faster while waiting for a card
})();
</script></body></html>
"""


# what the dashboard needs from the alarm (AlarmSystem fits, and so does the fake in test_dashboard.py)
class AlarmLike(Protocol):
    state: State
    events: SimpleQueue[Event]
    notifier: Notifier
    clock: Clock
    rfid: RFID


def _fmt(epoch: float) -> str:
    return time.strftime("%b %d %H:%M:%S", time.localtime(epoch))


def create_app(alarm: AlarmLike) -> Flask:
    app = Flask(__name__)
    password = os.environ.get("DASHBOARD_PASSWORD")

    @app.before_request
    def require_login() -> Response | None:
        if not password:
            return None
        auth = request.authorization
        if auth and hmac.compare_digest((auth.password or "").encode(), password.encode()):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="DENied"'})

    @app.get("/")
    def index() -> Response:
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/status")
    def status() -> ResponseReturnValue:
        notifier = alarm.notifier
        entries = notifier.recent(10)  # newest first
        last_time = notifier.last_image_time
        return jsonify(
            state=alarm.state.name,
            notifications=[
                {
                    "time": _fmt(e["time"]),
                    "message": e.get("message", e["title"]),
                    "ok": e["ok"],
                    "had_image": e["had_image"],
                    "kind": e.get("kind", "push"),
                }
                for e in entries
            ],
            photo_time=last_time if notifier.last_image else None,
            photo_when=_fmt(last_time) if notifier.last_image and last_time is not None else None,
            cards=sorted(u.hex() for u in alarm.rfid.allowed_uids),
            manage_left=round(alarm.rfid.manage_time_left(), 1),
        )

    @app.post("/api/toggle")
    def toggle() -> ResponseReturnValue:
        # Explicit arm/disarm events, so a stale page can't flip the alarm the wrong way.
        body: dict[str, Any] = request.get_json(silent=True) or {}
        want = body.get("want")
        if want == "arm":
            alarm.events.put(Event.DASHBOARD_ARM)
            alarm.notifier.log("Armed from dashboard")
        elif want == "disarm":
            alarm.events.put(Event.DASHBOARD_DISARM)
            alarm.notifier.log("Disarmed from dashboard")
        return jsonify(state=alarm.state.name)

    @app.get("/photo.jpg")
    def photo() -> ResponseReturnValue:
        image = alarm.notifier.last_image
        if not image:
            return Response("No photo yet", 404)
        return Response(image, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/schedule")
    def get_schedule() -> ResponseReturnValue:
        return jsonify(alarm.clock.get_schedule())

    @app.post("/api/schedule")
    def set_schedule() -> ResponseReturnValue:
        try:
            alarm.clock.set_schedule(request.get_json(force=True))
        except (ValueError, TypeError) as err:
            return jsonify(error=str(err)), 400
        return jsonify(alarm.clock.get_schedule())

    @app.post("/api/cards/manage")
    def cards_manage() -> ResponseReturnValue:
        alarm.rfid.manage_next_card()
        return jsonify(ok=True, timeout=alarm.rfid.manage_time_left())

    @app.post("/api/cards/cancel")
    def cards_cancel() -> ResponseReturnValue:
        alarm.rfid.cancel_manage()
        return jsonify(ok=True)

    @app.post("/api/cards/remove")
    def cards_remove() -> ResponseReturnValue:
        # removes only: toggling an unknown uid would ADD it, so check first
        body: dict[str, Any] = request.get_json(silent=True) or {}
        try:
            uid = bytes.fromhex(str(body.get("uid", "")))
        except ValueError:
            return jsonify(error="bad card id"), 400
        with alarm.rfid.lock:
            if uid not in alarm.rfid.allowed_uids:
                return jsonify(error="card not on the list"), 404
            alarm.rfid.toggle_uid(uid)
        alarm.notifier.log(f"Card removed from dashboard ({uid.hex(' ').upper()})")
        return jsonify(ok=True)

    return app


def start_dashboard(alarm: AlarmLike, host: str = "127.0.0.1", port: int = 5055) -> None:
    """Serve the dashboard in a background thread and return immediately."""
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("DASHBOARD_PASSWORD"):
        print("Dashboard: WARNING, reachable from other machines with no DASHBOARD_PASSWORD set")
    app = create_app(alarm)
    threading.Thread(
        target=lambda: app.run(host=host, port=port, threaded=True, use_reloader=False),
        name="dashboard",
        daemon=True,
    ).start()
    print(f"Dashboard: http://{host}:{port}")