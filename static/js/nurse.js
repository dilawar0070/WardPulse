import {
  $, $$, esc, icons, KIND_ICON, machineIcon, timeAgo, clockTime, duration, toast, api, connect,
  unlockAudio, audioReady, playAlertSound,
} from "./common.js";

const RANK = { critical: 3, urgent: 2, normal: 1 };
const SEV_COLOR = { critical: "red", urgent: "orange", normal: "blue" };
const state = { beds: new Map(), alerts: [], stats: {}, machineTypes: [], editing: null };

// ------------------------------------------------------------- static icons
$("#logo").innerHTML = icons.logo;
$("#bedsideLink").innerHTML = icons.mic;
$("#addBedBtn").innerHTML = icons.plus;
$("#t1").innerHTML = icons.mic;
$("#t2").innerHTML = icons.bell;
$("#t3").innerHTML = icons.clock;
$("#simI1").innerHTML = icons.speech;
$("#simI2").innerHTML = icons.drop;
$("#simI3").innerHTML = icons.activity;
$$("[data-close]").forEach((b) => (b.innerHTML = icons.x));
$("#openNode").innerHTML = `${icons.mic}<span>Open bedside screen</span>`;

function greet() {
  const h = new Date().getHours();
  const part = h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
  $("#greeting").textContent = `${part} · Nurse station`;
}
greet(); setInterval(greet, 60000);

// ------------------------------------------------------------- sound
let soundWanted = localStorage.getItem("wp-sound") !== "off";
function renderSound() {
  const on = soundWanted && audioReady();
  const b = $("#soundBtn");
  b.classList.toggle("on", on);
  b.innerHTML = on ? icons.volume : icons.volumeOff;
  b.title = on ? "Alert sound is on" : "Tap to turn alert sound on";
}
$("#soundBtn").addEventListener("click", async () => {
  if (soundWanted && audioReady()) soundWanted = false;
  else {
    soundWanted = true;
    await unlockAudio(); playAlertSound("normal");
    if ("Notification" in window && Notification.permission === "default") Notification.requestPermission();
    toast(`${icons.volume} Alert sound is on`);
  }
  localStorage.setItem("wp-sound", soundWanted ? "on" : "off");
  renderSound();
});
// browsers only allow sound after the first tap on the page
document.addEventListener("pointerdown", async () => {
  if (soundWanted && !audioReady()) { await unlockAudio(); renderSound(); }
});
renderSound();

// ------------------------------------------------------------- helpers
const open = () => state.alerts.filter((a) => a.status !== "resolved");
const active = () => state.alerts.filter((a) => a.status === "active");
const sortAlerts = (list) => list.sort((x, y) =>
  (x.status === "active" ? 0 : 1) - (y.status === "active" ? 0 : 1) ||
  RANK[y.severity] - RANK[x.severity] || y.created_at - x.created_at);
const initials = (name) => (name || "?").split(/\s+/).filter(Boolean).slice(0, 2).map((w) => w[0].toUpperCase()).join("") || "?";

function sosAlert() {
  return active().filter((a) => a.severity === "critical").sort((a, b) => b.created_at - a.created_at)[0] || null;
}

// ------------------------------------------------------------- hero
function renderHero() {
  const beds = [...state.beds.values()];
  const listening = beds.filter((b) => b.online && b.listening).length;
  const act = active();
  const crit = act.filter((a) => a.severity === "critical").length;
  const patients = new Set(act.map((a) => a.bed_id)).size;
  $("#heroTitle").textContent = crit ? `${patients} ${patients === 1 ? "patient needs" : "patients need"} you now`
    : act.length ? `${act.length} ${act.length === 1 ? "request is" : "requests are"} waiting`
    : "All patients are calm";
  $("#heroSub").textContent = `${listening} of ${beds.length} beds are being listened to${state.alerts[0] ? ` · last alert ${timeAgo(state.alerts[0].created_at)}` : ""}`;
  $("#kpiBeds").innerHTML = `${listening}<small>/ ${beds.length}</small>`;
  $("#kpiOpen").innerHTML = `${act.length}${crit ? `<small>${crit} urgent</small>` : ""}`;
  const s = state.stats || {};
  $("#kpiResp").textContent = s.avg_response_s == null ? "–" : duration(s.avg_response_s);
}

// ------------------------------------------------------------- SOS card
function renderSos() {
  const a = sosAlert();
  if (!a) { $("#sos").innerHTML = ""; return; }
  const who = a.patient || a.bed;
  const title = a.kind === "patient_call" ? `${who}: ${a.title.toLowerCase()}` : `${a.bed}: ${a.title.toLowerCase()}`;
  $("#sos").innerHTML = `
    <div class="sos" role="alert">
      <div class="sos-ring">${KIND_ICON[a.kind] || icons.alert}</div>
      <div class="grow">
        <div class="sos-eyebrow">Urgent · ${esc(a.bed)} · ${esc(a.ward)} · ${timeAgo(a.created_at)}</div>
        <div class="sos-title">${esc(title.charAt(0).toUpperCase() + title.slice(1))}</div>
        <div class="sos-sub">${a.transcript ? `“${esc(a.transcript)}”` : esc(a.detail)}</div>
      </div>
      <button class="btn white" data-act="ack" data-id="${a.id}">${icons.walk}I'm on my way</button>
    </div>`;
}

// ------------------------------------------------------------- alert cards
function alertCard(a) {
  const acked = a.status === "acknowledged";
  const quote = a.transcript ? `<div class="quote"><small>Patient said</small>“${esc(a.transcript)}”</div>`
    : a.detail ? `<div class="quote">${esc(a.detail)}</div>` : "";
  const actions = acked
    ? `<div class="alert-note grow">${icons.check.replace("<svg", '<svg style="width:15px;display:inline;vertical-align:-2px"')} Nurse on the way · answered in ${duration(a.ack_at - a.created_at)}</div>
       <button class="btn lime sm" data-act="resolve" data-id="${a.id}" style="flex:none">Mark done</button>`
    : `<button class="btn ${a.severity === "critical" ? "danger" : "primary"}" data-act="ack" data-id="${a.id}">${icons.walk}I'm on my way</button>
       <button class="btn secondary" data-act="resolve" data-id="${a.id}" style="flex:0 0 auto">Mark done</button>`;
  return `
    <article class="card alert ${a.severity} ${acked ? "acked" : ""}">
      <div class="alert-top">
        <div class="icon-circle ${acked ? "" : SEV_COLOR[a.severity]}">${KIND_ICON[a.kind] || icons.bell}</div>
        <div style="min-width:0">
          <div class="alert-title">${esc(a.title)}${a.count > 1 ? ` <span class="pill">×${a.count}</span>` : ""}${a.simulated ? ' <span class="pill test">TEST</span>' : ""}${a.escalated && !acked ? ' <span class="pill red">Waiting long</span>' : ""}</div>
          <div class="alert-who"><b>${esc(a.bed)}</b> · ${esc(a.patient || "Unassigned")}</div>
        </div>
        <div class="alert-when">${clockTime(a.created_at)}<br>${timeAgo(a.last_at || a.created_at)}</div>
      </div>
      ${quote}
      <div class="alert-actions">${actions}</div>
    </article>`;
}

function renderAlerts() {
  const sos = sosAlert();
  const list = sortAlerts(open().filter((a) => !sos || a.id !== sos.id));
  const n = active().length;
  $("#needCount").hidden = !n; $("#needCount").textContent = `${n} waiting`;
  if (!list.length) {
    $("#alerts").innerHTML = sos ? "" : `
      <div class="empty" style="grid-column:1/-1"><div class="icon-circle green">${icons.checkCircle}</div>
        <div><b>All clear</b><span>No patient or machine needs you right now.</span></div></div>`;
    return;
  }
  $("#alerts").innerHTML = list.map(alertCard).join("");
}

// ------------------------------------------------------------- beds
const MACHINE = {
  running: ["Running", "ok"], checking: ["Checking", "orange"], stopped: ["Stopped", "red"],
  alarm: ["Alarm", "red"], not_calibrated: ["Not set up", ""], idle: ["Set up", ""],
};
function renderBeds() {
  const beds = [...state.beds.values()];
  $("#beds").innerHTML = beds.map((b, i) => {
    const act = state.alerts.filter((a) => a.bed_id === b.id && a.status === "active")
      .sort((x, y) => RANK[y.severity] - RANK[x.severity]);
    const acked = state.alerts.some((a) => a.bed_id === b.id && a.status === "acknowledged");
    let status, dot, cls = "";
    if (act.length) { status = act[0].title; dot = "red"; cls = "need"; }
    else if (acked) { status = "Nurse on the way"; dot = "orange"; }
    else if (!b.online) { status = "Screen offline"; dot = ""; cls = "offline"; }
    else if (b.listening) { status = "Listening"; dot = "ok pulse"; }
    else { status = "Screen open, not listening"; dot = ""; }
    const live = b.online && b.listening;
    const [mText, mCls] = MACHINE[live ? b.machine_status : (b.calibrated ? "idle" : "not_calibrated")] || ["–", ""];
    const rate = live && b.machine_status === "running" && b.rate_bpm ? ` · ${Math.round(b.rate_bpm)}/min` : "";
    const u = b.last_utterance;
    return `
      <button class="card bed ${cls}" data-bed="${b.id}">
        <div class="bed-top">
          <div class="avatar av-${i % 4}">${esc(initials(b.patient))}</div>
          <div style="min-width:0"><div class="bed-name">${esc(b.patient || "Unassigned")}</div><div class="bed-sub">${esc(b.label)} · ${esc(b.ward)}</div></div>
        </div>
        <div class="bed-status"><span class="dot ${dot}"></span>${esc(status)}</div>
        <div class="bed-line">${machineIcon(b.machine)}<span>${esc(b.machine || "No machine")}</span><span class="right pill ${mCls}">${mText}${rate}</span></div>
        <div class="bed-line">${icons.speech}${u ? `<q>${esc(u.text)}</q><span class="right muted">${timeAgo(u.at)}</span>` : '<span class="muted">Nothing said yet</span>'}</div>
      </button>`;
  }).join("");
}

// ------------------------------------------------------------- history
function renderHistory() {
  const done = state.alerts.filter((a) => a.status === "resolved").slice(0, 8);
  $("#clearBtn").hidden = !done.length;
  $("#history").innerHTML = done.length ? done.map((a) => `
    <div class="row-item">
      <div class="icon-circle">${KIND_ICON[a.kind] || icons.bell}</div>
      <div style="min-width:0"><div class="row-title">${esc(a.title)} · ${esc(a.bed)}</div>
        <div class="row-sub">${esc(a.patient || "Unassigned")} · ${esc(a.note || "Done")}</div></div>
      <div class="right">${clockTime(a.created_at)}${a.ack_at ? `<br>answered in ${duration(a.ack_at - a.created_at)}` : ""}</div>
    </div>`).join("")
    : `<div class="row-item"><div class="icon-circle">${icons.history}</div><div class="row-sub">Finished alerts appear here.</div></div>`;
}

function renderAll() { renderHero(); renderSos(); renderAlerts(); renderBeds(); renderHistory(); }

// ------------------------------------------------------------- actions
async function act(action, id) {
  try {
    await api(`/api/alerts/${id}/${action}`, { method: "POST" });
    toast(action === "ack" ? `${icons.walk} The patient sees that you are coming` : `${icons.check} Marked as done`);
  } catch (e) { toast(esc(e.message), "error"); }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act]");
  if (b) act(b.dataset.act, b.dataset.id);
});
$("#clearBtn").addEventListener("click", async () => { await api("/api/alerts/resolved", { method: "DELETE" }); });

// ------------------------------------------------------------- bed modal
function openModal(bed) {
  state.editing = bed ? bed.id : null;
  $("#modalTitle").textContent = bed ? `${bed.patient || "Unassigned"} · ${bed.label}` : "Add a bed";
  $("#modalSub").textContent = bed ? `${bed.ward} · screen ${bed.online ? "online" : "offline"}` : "It appears in the list right away.";
  $("#fLabel").value = bed?.label || "";
  $("#fWard").value = bed?.ward || "Ward A";
  $("#fPatient").value = bed?.patient || "";
  $("#fMachine").innerHTML = state.machineTypes.map((m) => `<option ${m === bed?.machine ? "selected" : ""}>${esc(m)}</option>`).join("");
  $("#modalExtra").hidden = !bed;
  $("#modalOpen").hidden = !bed;
  if (bed) $("#openNode").href = `/bedside?bed=${encodeURIComponent(bed.id)}`;
  $("#bedModal").classList.add("show");
}
const closeModal = () => $("#bedModal").classList.remove("show");
$("#bedModal").addEventListener("click", (e) => { if (e.target.id === "bedModal" || e.target.closest("[data-close]")) closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });
$("#beds").addEventListener("click", (e) => { const c = e.target.closest("[data-bed]"); if (c) openModal(state.beds.get(c.dataset.bed)); });
$("#addBedBtn").addEventListener("click", () => openModal(null));
$("#bedForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = { label: $("#fLabel").value, ward: $("#fWard").value, patient: $("#fPatient").value, machine: $("#fMachine").value };
  try {
    if (state.editing) await api(`/api/beds/${state.editing}`, { method: "PUT", body });
    else await api("/api/beds", { method: "POST", body });
    toast(`${icons.check} Saved`); closeModal();
  } catch (err) { toast(esc(err.message), "error"); }
});
$("#deleteBed").addEventListener("click", async () => {
  try { await api(`/api/beds/${state.editing}`, { method: "DELETE" }); closeModal(); toast("Bed removed"); }
  catch (err) { toast(esc(err.message), "error"); }
});
$$("[data-sim]").forEach((b) => b.addEventListener("click", async () => {
  try { await api(`/api/beds/${state.editing}/simulate`, { method: "POST", body: { kind: b.dataset.sim } }); closeModal(); }
  catch (err) { toast(esc(err.message), "error"); }
}));

// ------------------------------------------------------------- live link
function notify(a) {
  if (soundWanted) playAlertSound(a.severity);
  if (a.severity === "critical" && navigator.vibrate) navigator.vibrate([250, 120, 250, 120, 250]);
  if (document.hidden && "Notification" in window && Notification.permission === "granted") {
    new Notification(`${a.bed}: ${a.title}`, { body: a.transcript ? `“${a.transcript}”` : a.detail, tag: a.id });
  }
}
function upsert(a) {
  const i = state.alerts.findIndex((x) => x.id === a.id);
  if (i >= 0) state.alerts[i] = a; else state.alerts.unshift(a);
}

const ws = connect("/ws/nurse", {
  onOpen: () => { $("#connPill").innerHTML = `<span class="dot ok pulse"></span>Live`; },
  onClose: () => { $("#connPill").innerHTML = `<span class="dot red"></span>Reconnecting`; },
  onMessage: (m) => {
    switch (m.type) {
      case "snapshot":
        state.beds = new Map(m.beds.map((b) => [b.id, b]));
        state.alerts = m.alerts; state.stats = m.stats; state.machineTypes = m.machine_types;
        renderAll(); break;
      case "bed": state.beds.set(m.bed.id, m.bed); renderBeds(); renderHero(); break;
      case "alert": upsert(m.alert); if (m.new) notify(m.alert); renderAll(); break;
      case "stats": state.stats = m.stats; renderHero(); break;
    }
  },
});
setInterval(() => ws.send("ping"), 25000);
setInterval(renderAll, 15000);   // keep "2m ago" fresh
setInterval(() => { if (soundWanted && sosAlert()) playAlertSound("critical"); }, 6000);
