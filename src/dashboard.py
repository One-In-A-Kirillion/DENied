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
from contextlib import AbstractContextManager
from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request
from flask.typing import ResponseReturnValue
from werkzeug.serving import make_server

from clock import Clock
from notif import Notifier
from states import Event, State

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DENied</title>
<style>
:root{color-scheme:light;--ink:#000;--muted:#444;--faint:#ccc;--green:#1a7f37;--red:#c62828;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;padding:20px;display:flex;flex-direction:column;gap:16px;background:#fff;color:var(--ink);font-family:system-ui,sans-serif}
header{display:flex;justify-content:space-between;align-items:baseline}
h1{margin:0;font-size:1.5rem}
header span{font-size:.85rem;color:var(--muted)}
.grid{flex:1;min-height:560px;display:grid;gap:16px;grid-template-columns:1fr 1fr;grid-template-rows:1fr 1fr}
section{background:#fff;border:1px solid var(--ink);padding:0 12px 12px;display:flex;flex-direction:column;min-width:0;min-height:0}
h2{margin:0 -12px 12px;padding:8px 12px;border-bottom:1px solid var(--ink);font-size:.85rem;font-weight:600;display:flex;align-items:center;justify-content:center;gap:8px}
button{padding:8px 14px;border:1px solid var(--ink);border-radius:0;background:#fff;color:var(--ink);font:inherit;font-size:.9rem;cursor:pointer}
button:hover:not(:disabled){background:var(--ink);color:#fff}
button:disabled{opacity:.45;cursor:default}
.help{position:relative;display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;padding:0;border-radius:50%;font-size:.75rem;font-weight:700}
.help::after{content:"";position:absolute;inset:-8px} /* bigger tap target than the circle looks */
.help[aria-expanded=true]{background:var(--ink);color:#fff}
.helptext{margin:0 0 12px;padding:8px 10px;border:1px solid var(--faint);font-size:.85rem}
#toggle{--bg:#fff;--fg:var(--ink);display:flex;flex-direction:column;align-items:center;justify-content:center;gap:4px;width:min(100%,560px);min-height:96px;margin:0 auto;padding:12px 32px;border:0;border-radius:999px;background:var(--bg);color:var(--fg)}
#toggle:hover:not(:disabled){background:var(--bg);color:var(--fg);filter:brightness(.9)}
#toggle.disarmed{--bg:var(--green);--fg:#fff}
#toggle.armed,#toggle.verifying,#toggle.alert,#toggle.cooldown{--bg:var(--red);--fg:#fff}
#state{font-size:clamp(1.6rem,4vw,2.4rem);font-weight:700;line-height:1.1}
#hint{font-size:.8rem;font-weight:400;opacity:.9}
.scroll{flex:1;min-height:0;overflow:auto}
table{width:100%;border-collapse:collapse;font:.8rem var(--mono)}
td{padding:4px 6px;border-bottom:1px solid var(--faint);vertical-align:top}
td:first-child{white-space:nowrap}
#windows{flex:1;min-height:0;overflow:auto}
.win{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 0;border-bottom:1px solid var(--faint);font-size:.85rem}
.win label{display:flex;align-items:center;gap:4px;white-space:nowrap}
.days{display:flex;flex-wrap:wrap;gap:4px 12px;width:100%}
.win button{margin-left:auto}
.actions{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:8px;margin-top:12px}
#msg{width:100%;text-align:center;min-height:1.2em}
input{accent-color:var(--ink)}
input[type=time]{padding:3px;border:1px solid var(--ink);border-radius:0;background:#fff;color:var(--ink);font:inherit}
#msg{font-size:.85rem;color:var(--muted)}
.cardrow{display:flex;gap:8px;align-items:center;padding:6px 0;border-bottom:1px solid var(--faint);font:.85rem var(--mono)}
.cardrow button{margin-left:auto}
#scanning{padding:10px;border:1px solid var(--ink);margin-bottom:8px;display:none}
#cardmsg{font-size:.85rem;color:var(--muted)}
#cards{flex:1;min-height:0;overflow:auto}
#photo{flex:1;min-height:0;display:flex;flex-direction:column;gap:6px;color:var(--muted);font-size:.85rem}
#photo img{flex:1;min-height:0;width:100%;object-fit:contain;border:1px solid var(--ink)}
#photo div{font:.75rem var(--mono)}
@media(max-width:820px){body{height:auto}.grid{display:flex;flex-direction:column}section{height:max(55vh,440px)}#toggle{min-height:88px}}
</style></head><body>
<header><h1>DENied</h1><span>ESE 1110 | Team 7</span></header>
<button id="toggle" disabled><span id="state">...</span><span id="hint"></span></button>
<div class="grid">
<section><h2>Recent notifications</h2><div class="scroll"><table id="notes"></table></div></section>
<section><h2>Last photo</h2><div id="photo">No photo</div></section>
<section><h2>Schedule <button type="button" class="help" aria-label="Schedule help" aria-expanded="false" aria-controls="schedule-help">?</button></h2>
<p class="helptext" id="schedule-help" hidden>The alarm arms at the start time and disarms at the end time. An end time earlier than the start runs overnight.</p>
<div id="windows"></div>
<div class="actions"><button id="add" disabled>Add window</button><button id="save" disabled>Save schedule</button><button id="import" disabled>Import</button><button id="export" disabled>Export</button><span id="msg"></span></div>
<input type="file" id="file" accept=".json,application/json" hidden>
</section>
<section><h2>Cards <button type="button" class="help" aria-label="Cards help" aria-expanded="false" aria-controls="cards-help">?</button></h2>
<p class="helptext" id="cards-help" hidden>Press Add / remove card, then scan a card within the time limit. A new card is added to the allowed list. A card already on the list is removed.</p>
<div id="scanning"><span id="scantext"></span> <button id="cancel">Cancel</button></div>
<div id="cards"></div>
<div class="actions"><button id="manage">Add / remove card</button><span id="cardmsg"></span></div>
</section>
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
let cancelled = false;   // scan mode was ended by the Cancel button

// returns {ok, data}. never throws, so a dead server or an error page can't leave the page stuck
async function post(url, body) {
  try {
    const r = await fetch(url, {...JSON_POST, body: JSON.stringify(body === undefined ? {} : body)});
    const data = await r.json().catch(() => ({}));
    return {ok: r.ok, data: r.ok ? data : {error: data.error || "Error " + r.status}};
  } catch (e) {
    return {ok: false, data: {error: "Alarm not reachable"}};
  }
}

async function refresh() {
  try {
    const s = await (await fetch("/api/status")).json();
    $("state").textContent = s.state;
    $("toggle").className = s.state.toLowerCase(); // the whole button takes the state's color
    const disarmed = s.state === "DISARMED";
    $("hint").textContent = disarmed ? "press to arm" : "press to disarm";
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
    $("hint").textContent = "";
    $("toggle").className = "";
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
    else if (wasManaging && !managing) cardNote = cancelled ? "Cancelled" : "No card scanned";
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
      const r = await post("/api/cards/remove", {uid: c});
      if (!r.ok) cardNote = r.data.error;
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
  cancelled = false;
  const r = await post("/api/cards/manage");
  cardNote = r.ok ? "" : r.data.error;
  refresh();
};
$("cancel").onclick = async () => {
  cancelled = (await post("/api/cards/cancel")).ok;
  refresh();
};

$("toggle").onclick = async () => {
  $("toggle").disabled = true;  // stops a double click from toggling twice
  await post("/api/toggle", {want: $("toggle").dataset.want});
  setTimeout(refresh, 600);
};

// (?) buttons: tap to show or hide the help text (a hover tooltip wouldn't work on phones)
document.querySelectorAll(".help").forEach(button => {
  button.onclick = () => {
    const text = $(button.getAttribute("aria-controls"));
    text.hidden = !text.hidden;
    button.setAttribute("aria-expanded", String(!text.hidden));
  };
});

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
  const r = await post("/api/schedule", windows);
  if (r.ok) { windows = r.data; drawSchedule(); $("msg").textContent = "Saved"; }
  else $("msg").textContent = r.data.error;
};

// export: download what's in the editor as schedule.json
$("export").onclick = () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([JSON.stringify(windows, null, 2)], {type: "application/json"}));
  link.download = "schedule.json";
  link.click();
  URL.revokeObjectURL(link.href);
  $("msg").textContent = "Exported";
};

// import: load a file into the editor. nothing changes until Save is pressed (the server checks it then)
$("import").onclick = () => $("file").click();
$("file").onchange = async () => {
  const file = $("file").files[0];
  $("file").value = ""; // so picking the same file again still fires
  if (!file) return;
  try {
    const data = JSON.parse(await file.text());
    const ok = w => w && Array.isArray(w.days) && typeof w.start === "string" && typeof w.end === "string";
    if (!Array.isArray(data) || !data.every(ok)) throw new Error("not a list of schedule windows");
    windows = data;
    drawSchedule();
    $("msg").textContent = "Imported " + data.length + " window(s). Press Save to apply";
  } catch (e) {
    $("msg").textContent = "Couldn't import: " + e.message;
  }
};

// the schedule buttons stay off until this works: saving an editor that never loaded
// would wipe the real schedule
(async function loadSchedule() {
  try {
    const r = await fetch("/api/schedule");
    if (!r.ok) throw new Error();
    windows = await r.json();
    drawSchedule();
    ["add", "save", "import", "export"].forEach(id => { $(id).disabled = false; });
    $("msg").textContent = "";
  } catch (e) {
    $("msg").textContent = "Couldn't load the schedule, retrying";
    setTimeout(loadSchedule, 2000);
  }
})();
(async function loop() {
  await refresh();
  setTimeout(loop, wasManaging ? 500 : 2000);   // poll faster while waiting for a card
})();
</script></body></html>
"""


# the card reader parts the dashboard uses (RFID fits, and so does the fake in test_dashboard.py)
class CardManager(Protocol):
    @property
    def allowed_uids(self) -> set[bytes]: ...
    @property
    def lock(self) -> AbstractContextManager[Any]: ...
    def manage_next_card(self) -> None: ...
    def cancel_manage(self) -> None: ...
    def manage_time_left(self) -> float: ...
    def toggle_uid(self, uid: bytes) -> bool: ...


# what the dashboard needs from the alarm (AlarmSystem fits, and so does the fake in test_dashboard.py)
class AlarmLike(Protocol):
    state: State
    events: SimpleQueue[Event]
    notifier: Notifier
    clock: Clock
    @property
    def rfid(self) -> CardManager: ...


def _fmt(epoch: float) -> str:
    return time.strftime("%b %d %H:%M:%S", time.localtime(epoch))


# the request's JSON object, or {} if it's anything else
def _body() -> dict[str, Any]:
    body = request.get_json(silent=True)
    return cast("dict[str, Any]", body) if isinstance(body, dict) else {}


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

    # browsers say which site a POST came from: other sites don't get to control the alarm
    @app.before_request
    def same_site_only() -> Response | None:
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin is not None and urlsplit(origin).netloc != request.host:
            return Response("Cross-site request refused", 403)
        return None

    @app.get("/")
    def index() -> Response:
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/status")
    def status() -> ResponseReturnValue:
        notifier = alarm.notifier
        entries = notifier.recent(10)  # newest first
        last_time = notifier.last_image_time
        with alarm.rfid.lock: # the scan thread may be changing the set
            cards = sorted(u.hex() for u in alarm.rfid.allowed_uids)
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
            cards=cards,
            manage_left=round(alarm.rfid.manage_time_left(), 1),
        )

    @app.post("/api/toggle")
    def toggle() -> ResponseReturnValue:
        # Explicit arm/disarm events, so a stale page can't flip the alarm the wrong way.
        # The alarm logs it, if it actually changes anything.
        want = _body().get("want")
        if want == "arm":
            alarm.events.put(Event.DASHBOARD_ARM)
        elif want == "disarm":
            alarm.events.put(Event.DASHBOARD_DISARM)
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
            alarm.clock.set_schedule(request.get_json(silent=True)) # not JSON = None = ValueError
        except (ValueError, TypeError) as err:
            return jsonify(error=str(err)), 400
        except OSError as err:
            return jsonify(error=f"couldn't save: {err}"), 500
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
        try:
            uid = bytes.fromhex(str(_body().get("uid", "")))
        except ValueError:
            return jsonify(error="bad card id"), 400
        with alarm.rfid.lock:
            if uid not in alarm.rfid.allowed_uids:
                return jsonify(error="card not on the list"), 404
            try:
                alarm.rfid.toggle_uid(uid)
            except OSError as err:
                return jsonify(error=f"couldn't save: {err}"), 500
        alarm.notifier.log(f"Card removed from dashboard ({uid.hex(' ').upper()})")
        return jsonify(ok=True)

    return app


def start_dashboard(alarm: AlarmLike, host: str = "127.0.0.1", port: int = 5055) -> None:
    """Serve the dashboard in a background thread and return immediately."""
    if host not in ("127.0.0.1", "localhost") and not os.environ.get("DASHBOARD_PASSWORD"):
        print("Dashboard: WARNING, reachable from other machines with no DASHBOARD_PASSWORD set")
    try:
        # makes the socket here and not in the thread, so a taken port gets noticed
        server = make_server(host, port, create_app(alarm), threaded=True)
    except (OSError, SystemExit): # werkzeug exits when the port is taken
        # the alarm still works with cards + schedule, so don't take it down too
        print(f"Dashboard: NOT RUNNING, can't use {host}:{port}. Anything open there is NOT this alarm")
        return
    threading.Thread(target=server.serve_forever, name="dashboard", daemon=True).start()
    print(f"Dashboard: http://{host}:{port}")
