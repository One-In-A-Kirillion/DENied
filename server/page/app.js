// the dashboard page. everything comes from GET /api/v1/state, every POLL ms.
// on the public (cloudflare) side the server says control: false, the button stays
// off, and the server refuses commands anyway: hiding the button isn't the security.
const POLL = 2000;
const $ = id => document.getElementById(id);
let busy = false; // a command is on its way: stops a double click from sending two
let note = "";    // why the last press didn't work, shown until the next one

function when(epoch) {
  return new Date(epoch * 1000).toLocaleString([], {month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit"});
}

// "12 s ago", measured on the server's clock (the phone's clock may be off)
function ago(epoch, now) {
  const s = Math.max(0, Math.round(now - epoch));
  if (s < 90) return s + " s ago";
  if (s < 5400) return Math.round(s / 60) + " min ago";
  return Math.round(s / 3600) + " h ago";
}

function fill(table, rows) {
  table.innerHTML = "";
  if (!rows.length) table.insertRow().insertCell().textContent = "None";
  rows.forEach(cells => {
    const row = table.insertRow();
    cells.forEach(text => { row.insertCell().textContent = text; });
  });
}

async function refresh() {
  let s;
  try {
    const r = await fetch("/api/v1/state", {cache: "no-store"});
    if (!r.ok) throw new Error();
    s = await r.json();
  } catch (e) {
    $("state").textContent = "OFFLINE";
    $("hint").textContent = "dashboard server not reachable";
    $("toggle").className = "stale";
    $("toggle").disabled = true;
    return;
  }

  const alarm = s.alarm;
  const reachable = s.reachable !== false;
  const pending = (s.commands || []).find(c => c.status === "pending");
  const name = alarm ? alarm.state : "NO DATA";
  $("state").textContent = name;
  $("toggle").className = !alarm || !reachable ? "stale" : name.toLowerCase();
  const want = name === "DISARMED" ? "arm" : "disarm";
  $("toggle").dataset.want = want;
  $("toggle").disabled = !s.control || !alarm || busy;

  let hint = "press to " + want;
  if (!s.control) hint = "view only";
  else if (pending) hint = pending.action + " sent, waiting for the alarm";
  if (alarm && !reachable) hint = "Alarm unreachable";
  $("hint").textContent = note || hint;

  const rows = [["Alarm", s.reachable === null ? "checking..." : reachable ? "online" : "NOT REACHABLE" + (s.error ? " (" + s.error + ")" : "")]];
  rows.push(["Last heard", s.last_seen ? ago(s.last_seen, s.now) : "never"]);
  if (alarm) rows.push(["State from", when(alarm.time) + " (v" + alarm.version + ")"]);
  if (s.inference) {
    // where the next check would run, then each helper (the laptop) and how its last health check went
    rows.push(["Checks run on", s.inference.next + (s.inference.setting === "auto" ? "" : " (set to " + s.inference.setting + ")")]);
    s.inference.devices.forEach(d => rows.push([d.name, d.healthy ? "ready" + (d.model ? ": " + d.model : "") + (d.gpu ? " (gpu)" : "")
      : d.healthy === null ? "not checked yet" : "down (" + d.error + ")"]));
  }
  fill($("status"), rows);
  if (!reachable) $("status").rows[0].cells[1].className = "bad";

  drawChecks(s.elevations || [], s.control);

  drawPhoto((s.elevations || []).find(j => j.status === "done"), s.control);

  document.querySelectorAll(".control-only").forEach(el => { el.hidden = !s.control; });
  if (!s.control) return;
  fill($("notes"), ((alarm && alarm.log) || []).map(n => [when(n.time), n.message, n.kind === "info" ? "info" : n.ok ? "sent" : "FAILED"]));
  fill($("commands"), s.commands.map(c => [when(c.created), c.action, c.status]));
}

// the photo of the newest finished check (the frame the server picked, with its boxes), on both
// sides. the picture is only reloaded when the newest check changes
let shownJob = null;
function drawPhoto(job, control) {
  const id = job ? job.id : "";
  if (id === shownJob) return;
  shownJob = id;
  const box = $("photo");
  box.textContent = "";
  if (!job) { box.textContent = "No photo"; return; }
  const img = document.createElement("img");
  img.src = "/api/v1/elevations/" + id + "/photo.jpg";
  img.alt = "last detection";
  img.onerror = () => { box.textContent = "No photo"; };
  const caption = document.createElement("div");
  caption.textContent = when(job.triggered) + ((control ? job.verdict.intruder : job.intruder) ? ": intruder" : ": no intruder");
  box.append(img, caption);
}

// each check of a trigger (see the server's elevations.py). the public side only gets
// when, what, and the answer: no clips or descriptions (the last photo is shown separately)
const WHO = {server: "server notified you", system: "the alarm notified you", cancelled: "called off"};
function verdictText(j, control) {
  if (j.status === "queued" || j.status === "checking") return "checking...";
  if (j.status === "failed") return "check failed" + (control && j.error ? ": " + j.error : "");
  if (j.status === "cancelled") return "called off";
  const intruder = control ? j.verdict.intruder : j.intruder;
  if (!control) return intruder ? "INTRUDER" : "no intruder";
  const v = j.verdict;
  return (intruder ? "INTRUDER. " : "No intruder. ") + v.description + " (" + v.device + ", " + v.model + ", " +
    Math.round(j.finished - j.triggered) + " s" + (j.late ? ", late" : "") + ")";
}

function drawChecks(list, control) {
  const table = $("checks");
  table.innerHTML = "";
  if (!list.length) table.insertRow().insertCell().textContent = "None";
  list.forEach(j => {
    const row = table.insertRow();
    row.insertCell().textContent = when(j.triggered);
    row.insertCell().textContent = j.trigger === "thermal" ? "thermal" : j.trigger === "camera" ? "camera" : j.trigger;
    const result = row.insertCell();
    result.textContent = verdictText(j, control);
    if (j.status === "done" && (control ? j.verdict.intruder : j.intruder)) result.className = "bad";
    if (!control) return;
    const extra = row.insertCell();
    extra.textContent = WHO[j.claim] || "";
    for (const [name, label] of [["photo.jpg", "photo"], ["clip.mp4", "clip"]]) {
      if (name === "photo.jpg" && j.status !== "done") continue;
      const link = document.createElement("a");
      link.href = "/api/v1/elevations/" + j.id + "/" + name;
      link.target = "_blank";
      link.textContent = label;
      if (extra.childNodes.length) extra.append(document.createElement("br"));
      extra.append(link);
    }
  });
}

$("toggle").onclick = async () => {
  busy = true;
  note = "";
  $("toggle").disabled = true;
  try {
    const r = await fetch("/api/v1/commands", {method: "POST", headers: {"Content-Type": "application/json"},
                                               body: JSON.stringify({action: $("toggle").dataset.want})});
    if (!r.ok) note = "refused: " + ((await r.json().catch(() => ({}))).error || r.status);
  } catch (e) {
    note = "dashboard server not reachable";
  }
  busy = false;
  setTimeout(refresh, 300);
};

(async function loop() {
  await refresh();
  setTimeout(loop, POLL);
})();
