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
  if (alarm && !reachable) hint = "alarm not reachable, this is its last known state. " + hint;
  $("hint").textContent = note || hint;

  const rows = [["Alarm", s.reachable === null ? "checking..." : reachable ? "online" : "NOT REACHABLE" + (s.error ? " (" + s.error + ")" : "")]];
  rows.push(["Last heard", s.last_seen ? ago(s.last_seen, s.now) : "never"]);
  if (alarm) rows.push(["State from", when(alarm.time) + " (v" + alarm.version + ")"]);
  fill($("status"), rows);
  if (!reachable) $("status").rows[0].cells[1].className = "bad";

  document.querySelectorAll(".control-only").forEach(el => { el.hidden = !s.control; });
  if (!s.control) return;
  fill($("notes"), ((alarm && alarm.log) || []).map(n => [when(n.time), n.message, n.kind === "info" ? "info" : n.ok ? "sent" : "FAILED"]));
  fill($("commands"), s.commands.map(c => [when(c.created), c.action, c.status]));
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
