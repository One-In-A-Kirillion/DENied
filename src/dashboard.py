"""Local web dashboard for the alarm.

    from dashboard import start_dashboard
    start_dashboard(alarm)   # returns immediately; open http://127.0.0.1:5055
    alarm.run()

Set the DASHBOARD_PASSWORD environment variable to require a login (any
username). Do this before making the dashboard reachable from other machines.

To try it without the camera or Pi:  python3 dashboard.py
"""

import hmac
import os
import threading
import time

from flask import Flask, Response, jsonify, request

from states import Event, State

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DENied</title>
<style>
:root{color-scheme:light;
--bg:#dcdfe3;--panel:#fff;--head:#eceef1;--line:#b4bac2;--ink:#1d2024;--muted:#5d6570;
--btn:#2c3138;--btn-ink:#fff;--btn-hover:#454c56;
--off:#5d6570;--armed:#2e7d4f;--verify:#c27c0e;--alert:#c0392b;--cool:#3b7ea1;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;padding:20px;background:var(--bg);color:var(--ink);font-family:system-ui,sans-serif}
.wrap{max-width:1400px;margin:0 auto}
header{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:16px}
h1{margin:0;font-size:1.5rem}
header span{font-size:.85rem;color:var(--muted)}
.cols{display:flex;gap:16px;align-items:flex-start}
.col{display:flex;flex-direction:column;gap:16px;min-width:0}
.left{flex:1.4 1 0}
.right{flex:1 1 0}
section{background:var(--panel);border:1px solid var(--line);padding:0 12px 12px}
h2{margin:0 -12px 12px;padding:8px 12px;background:var(--head);border-bottom:1px solid var(--line);font-size:.85rem;font-weight:600;color:var(--muted)}
.alarm-row{display:flex;gap:12px}
#state{flex:1;padding:20px 16px;background:var(--off);color:#fff;font-size:2rem;font-weight:700}
#state.armed{background:var(--armed)}
#state.verifying{background:var(--verify)}
#state.alert{background:var(--alert)}
#state.cooldown{background:var(--cool)}
button{padding:8px 14px;border:1px solid var(--line);border-radius:0;background:var(--head);color:var(--ink);font:inherit;font-size:.9rem;cursor:pointer}
button:hover:not(:disabled){background:var(--line)}
button:disabled{opacity:.45;cursor:default}
#toggle{min-width:150px;font-size:1.1rem;font-weight:600;background:var(--btn);border-color:var(--btn);color:var(--btn-ink)}
#toggle:hover:not(:disabled){background:var(--btn-hover)}
.scroll{max-height:30vh;overflow:auto}
table{width:100%;border-collapse:collapse;font:.8rem var(--mono)}
td{padding:4px 6px;border-bottom:1px solid var(--head);vertical-align:top}
td:first-child{white-space:nowrap}
.hint{margin:0 0 8px;font-size:.85rem;color:var(--muted)}
.win{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 0;border-bottom:1px solid var(--head);font-size:.85rem}
.win label{display:flex;align-items:center;gap:4px;white-space:nowrap}
.days{display:flex;flex-wrap:wrap;gap:4px 12px;width:100%}
.win button{margin-left:auto}
input{accent-color:var(--btn)}
input[type=time]{padding:3px;border:1px solid var(--line);border-radius:0;background:var(--panel);color:var(--ink);font:inherit}
#msg{font-size:.85rem;color:var(--muted)}
#photo{color:var(--muted);font-size:.85rem}
#photo img{display:block;width:100%;height:auto;max-height:70vh;object-fit:contain;background:#000}
#photo div{margin-top:6px;font:.75rem var(--mono)}
@media(max-width:820px){.cols{flex-direction:column;align-items:stretch}.col{display:contents}.alarm{order:1}.alerts{order:2}.photo{order:3}.schedule{order:4}}
</style></head><body>
<div class="wrap">
<header><h1>DENied</h1><span>ESE 1110 | Team 7</span></header>
<div class="cols">
<div class="col left">
<section class="alarm"><h2>Alarm</h2>
<div class="alarm-row"><div id="state">...</div><button id="toggle" disabled>...</button></div></section>
<section class="schedule"><h2>Schedule</h2>
<p class="hint">The alarm arms at the start time and disarms at the end time. An end time earlier than the start runs overnight.</p>
<div id="windows"></div>
<p><button id="add">Add window</button> <button id="save">Save schedule</button> <span id="msg"></span></p>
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
refresh();
setInterval(refresh, 2000);
</script></body></html>
"""


def _fmt(epoch):
    return time.strftime("%b %d %H:%M:%S", time.localtime(epoch))


def create_app(alarm):
    app = Flask(__name__)
    password = os.environ.get("DASHBOARD_PASSWORD")

    @app.before_request
    def require_login():
        if not password:
            return None
        auth = request.authorization
        if auth and hmac.compare_digest((auth.password or "").encode(), password.encode()):
            return None
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="DENied"'})

    @app.get("/")
    def index():
        return Response(PAGE, mimetype="text/html")

    @app.get("/api/status")
    def status():
        notifier = alarm.notifier
        entries = notifier.recent(10)  # newest first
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
            photo_time=notifier.last_image_time if notifier.last_image else None,
            photo_when=_fmt(notifier.last_image_time) if notifier.last_image else None,
        )

    @app.post("/api/toggle")
    def toggle():
        # Arming/disarming reuses the RFID scan event, which already means
        # "toggle" in AlarmSystem. We only send it if it would move the alarm
        # in the direction the page asked for, so a stale page can't flip it
        # the wrong way.
        want = (request.get_json(silent=True) or {}).get("want")
        disarmed = alarm.state == State.DISARMED
        if (want == "arm" and disarmed) or (want == "disarm" and not disarmed):
            alarm.events.put(Event.RFID_SCAN)
        return jsonify(state=alarm.state.name)

    @app.get("/photo.jpg")
    def photo():
        image = alarm.notifier.last_image
        if not image:
            return Response("No photo yet", 404)
        return Response(image, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/schedule")
    def get_schedule():
        return jsonify(alarm.clock.get_schedule())

    @app.post("/api/schedule")
    def set_schedule():
        try:
            alarm.clock.set_schedule(request.get_json(force=True))
        except (ValueError, TypeError) as err:
            return jsonify(error=str(err)), 400
        return jsonify(alarm.clock.get_schedule())

    return app


def start_dashboard(alarm, host="127.0.0.1", port=5055):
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


def _demo():
    """Run the dashboard against a stand-in alarm (no camera, RFID or Pi needed)."""
    from queue import SimpleQueue
    from types import SimpleNamespace

    from clock import Clock
    from notif import Notifier

    alarm = SimpleNamespace(state=State.DISARMED, events=SimpleQueue(), notifier=Notifier())
    alarm.clock = Clock(
        on_start=lambda: alarm.events.put(Event.SCHEDULED_ARM),
        on_end=lambda: alarm.events.put(Event.SCHEDULED_DISARM),
    )

    def fake_state_machine():
        while True:
            event = alarm.events.get()
            if event == Event.RFID_SCAN:
                alarm.state = State.ARMED if alarm.state == State.DISARMED else State.DISARMED
            elif event == Event.SCHEDULED_ARM:
                alarm.state = State.ARMED
            elif event == Event.SCHEDULED_DISARM:
                alarm.state = State.DISARMED
            alarm.notifier.log(f"Alarm {alarm.state.name.lower()}")

    threading.Thread(target=fake_state_machine, daemon=True).start()

    # If detection.jpg exists (from `python3 camera.py`), send a demo alert with it
    # so the notification list and photo panel have something to show.
    try:
        with open("detection.jpg", "rb") as f:
            alarm.notifier.send("Demo alert", f.read())
    except FileNotFoundError:
        alarm.notifier.log("Demo alert (no photo)")

    start_dashboard(alarm)
    threading.Event().wait()  # keep running until Ctrl+C


if __name__ == "__main__":
    _demo()