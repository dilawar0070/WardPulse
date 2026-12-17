import { $, esc, icons, machineIcon, timeAgo, clockTime, toast, api, connect } from "./common.js";

const params = new URLSearchParams(location.search);
let beds = [], machineTypes = [], bed = null, ws = null;
let listening = false, speechNow = false, wakeLock = null, pendingCalibrate = false;
let audio = null;   // { ctx, stream, node, analyser }
const myAlerts = new Map();

// ------------------------------------------------------------- static bits
$("#logo").innerHTML = icons.logo;
$("#stationLink").innerHTML = icons.monitor;
$("#settingsBtn").innerHTML = icons.settings;
$("#dropIcon").innerHTML = icons.upload;
$("#noticeIcon").innerHTML = icons.checkCircle;
document.querySelectorAll("[data-close]").forEach((b) => (b.innerHTML = icons.x));
renderMic(); setCalibBtn();
emptyLog();

// ------------------------------------------------------------- settings sheet
const openSettings = () => $("#settings").classList.add("show");
const closeSettings = () => $("#settings").classList.remove("show");
$("#settingsBtn").addEventListener("click", openSettings);
$("#settings").addEventListener("click", (e) => { if (e.target.id === "settings" || e.target.closest("[data-close]")) closeSettings(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSettings(); });

// ------------------------------------------------------------- bed selection
async function init() {
  const snap = await api("/api/state");
  beds = snap.beds; machineTypes = snap.machine_types;
  const wanted = params.get("bed") || localStorage.getItem("wp-bed");
  const chosen = beds.find((b) => b.id === wanted) || beds[0];
  $("#bedSelect").innerHTML = beds.map((b) => `<option value="${b.id}">${esc(b.label)} · ${esc(b.patient || "Unassigned")} (${esc(b.ward)})</option>`).join("");
  $("#fMachine").innerHTML = machineTypes.map((m) => `<option>${esc(m)}</option>`).join("");
  if (!chosen) { $("#heroTitle").textContent = "No beds yet"; return; }
  selectBed(chosen.id);
  if (params.get("autostart") === "1") setTimeout(startListening, 800);   // kiosk mode
}

function selectBed(id) {
  if (listening) stopListening();
  $("#bedSelect").value = id;
  localStorage.setItem("wp-bed", id);
  history.replaceState(null, "", `?bed=${encodeURIComponent(id)}${params.get("autostart") ? "&autostart=1" : ""}`);
  emptyLog(); myAlerts.clear(); hideNotice();
  if (ws) ws.close();
  ws = connect(`/ws/bed/${encodeURIComponent(id)}`, {
    onOpen: () => { setConn(true); if (listening) ws.send({ type: "start" }); },
    onClose: () => setConn(false),
    onMessage,
  });
}
$("#bedSelect").addEventListener("change", (e) => selectBed(e.target.value));
function setConn(ok) {
  $("#connPill").innerHTML = ok ? `<span class="dot ok pulse"></span>Connected` : `<span class="dot red"></span>Reconnecting`;
}

// ------------------------------------------------------------- server messages
function onMessage(m) {
  switch (m.type) {
    case "hello": applyBed(m.bed, true); break;
    case "bed": applyBed(m.bed, false); break;
    case "level": onLevel(m); break;
    case "machine": renderMachineLive(m); break;
    case "calibration": onCalibration(m); break;
    case "utterance": onUtterance(m); break;
    case "alert": onAlert(m.alert, m.new); break;
    case "error": toast(esc(m.message), "error"); break;
  }
}

function applyBed(b, fillForm) {
  bed = b;
  $("#bedLine").textContent = `${b.label} · ${b.ward}`;
  $("#heroEyebrow").textContent = `${b.label} · ${b.ward}`;
  $("#heroTitle").textContent = b.patient || "Unassigned bed";
  $("#machinePill").innerHTML = `${machineIcon(b.machine).replace("<svg", '<svg style="width:14px;height:14px"')}${esc(b.machine || "No machine")}`;
  if (fillForm || !$("#settings").classList.contains("show")) {
    $("#fLabel").value = b.label; $("#fWard").value = b.ward; $("#fPatient").value = b.patient || ""; $("#fMachine").value = b.machine;
  }
  const fp = b.baseline;
  $("#fingerprint").hidden = !fp; $("#clearCalib").hidden = !fp;
  if (fp) {
    $("#fpKind").textContent = fp.rate ? `${fp.kind} · ${fp.rate}` : fp.kind;
    $("#fpFreqs").textContent = fp.frequencies.length ? fp.frequencies.map((f) => `${f} Hz`).join(", ") : "Broadband";
    $("#fpWhen").textContent = `${clockTime(fp.created_at)} (${timeAgo(fp.created_at)})`;
  }
  if (!listening) renderMachineIdle();
  setCalibBtn(); renderHeroText();
}

function renderHeroText() {
  if (!bed) return;
  $("#heroSub").innerHTML = listening
    ? `<span class="pill lime"><span class="dot ok pulse"></span>Listening</span>&nbsp; Just speak, for example “Nurse, help” or “pani”.`
    : "The microphone is off. Tap the green button to start.";
}

// ------------------------------------------------------------- machine card
const MS = {
  running: ["Machine is running normally", "ok", icons.checkCircle, "lime"],
  checking: ["Checking the machine…", "warn", icons.alert, "orange"],
  stopped: ["Machine sound stopped", "bad", icons.alert, "red"],
  alarm: ["Machine alarm is ringing", "bad", icons.alert, "red"],
};
function setMachine(title, cls, ico, icoCls, detail) {
  $("#mState").className = `machine-state ${cls}`;
  $("#mIco").className = `icon-circle ${icoCls}`; $("#mIco").innerHTML = ico;
  $("#mTitle").textContent = title; $("#mDetail").textContent = detail;
}
function renderMachineIdle() {
  const cal = bed && bed.calibrated;
  setMachine(cal ? "Machine sound is learned" : "Not set up yet", "idle", icons.activity, "",
    cal ? "Start listening to check it continuously." : "Teach WardPulse the normal sound of the machine.");
  $("#mLive").hidden = true;
}
function renderMachineLive(m) {
  if (m.status === "not_calibrated") {
    setMachine("Not set up yet", "idle", icons.activity, "", "Press the button below while the machine runs normally.");
    $("#mLive").hidden = true;
  } else {
    const [title, cls, ico, icoCls] = MS[m.status] || MS.running;
    setMachine(title, cls, ico, icoCls, m.detail);
    $("#mLive").hidden = false;
    $("#mBar").style.width = `${Math.round(m.score * 100)}%`;
    $("#mBar").style.background = cls === "bad" ? "var(--red)" : cls === "warn" ? "var(--orange)" : "var(--g-600)";
    $("#mScore").textContent = `${Math.round(m.score * 100)}%${m.rate_bpm ? ` · ${Math.round(m.rate_bpm)}/min` : ""}`;
  }
  for (const ev of m.events || []) {
    if (ev === "stopped") addRow(icons.alert, "red", "Machine sound stopped", "The nurse was alerted.");
    if (ev === "resumed") addRow(icons.checkCircle, "lime", "Machine sound is back", "");
    if (ev === "alarm") addRow(icons.alert, "red", "Machine alarm heard", "The nurse was alerted.");
  }
}

function setCalibBtn(busy = false) {
  const b = $("#calibBtn");
  b.disabled = busy;
  b.innerHTML = busy ? `<span class="spinner"></span>Learning the machine sound…`
    : `${icons.sparkles}<span>${bed && bed.calibrated ? "Learn the machine sound again" : "Learn the machine sound (5 sec)"}</span>`;
}
$("#calibBtn").addEventListener("click", async () => {
  if (!listening) { pendingCalibrate = true; await startListening(); return; }
  ws.send({ type: "calibrate", seconds: 5 });
});
$("#clearCalib").addEventListener("click", () => { ws && ws.send({ type: "clear_calibration" }); closeSettings(); });
function onCalibration(m) {
  if (m.status === "recording") {
    setCalibBtn(true); $("#calibBox").hidden = false;
    $("#calibBar").style.width = `${Math.round((m.progress || 0) * 100)}%`;
    return;
  }
  setCalibBtn(false); $("#calibBox").hidden = true;
  if (m.status === "done") {
    toast(`${icons.check} Machine sound learned: ${esc(m.baseline.kind.toLowerCase())}`);
    addRow(icons.sparkles, "green", "Machine sound learned", `${m.baseline.kind}${m.baseline.rate ? " · " + m.baseline.rate : ""}`);
  } else if (m.status === "error") toast(esc(m.message), "error");
  else if (m.status === "cleared") toast("Machine sound forgotten");
}

// ------------------------------------------------------------- bed form
$("#bedForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api(`/api/beds/${bed.id}`, { method: "PUT", body: {
      label: $("#fLabel").value, ward: $("#fWard").value, patient: $("#fPatient").value, machine: $("#fMachine").value } });
    toast(`${icons.check} Saved`);
    const opt = $("#bedSelect").selectedOptions[0];
    if (opt) opt.textContent = `${$("#fLabel").value} · ${$("#fPatient").value || "Unassigned"} (${$("#fWard").value})`;
    closeSettings();
  } catch (err) { toast(esc(err.message), "error"); }
});

// ------------------------------------------------------------- microphone
function renderMic() {
  const b = $("#micBtn");
  b.classList.toggle("on", listening);
  b.innerHTML = listening ? icons.mic : icons.micOff;
  b.setAttribute("aria-label", listening ? "Stop listening" : "Start listening");
  $("#micLabel").textContent = listening ? "Listening · tap to stop" : "Tap to start listening";
  if (!listening) { $("#speechState").textContent = "Microphone is off"; $("#levelText").textContent = ""; }
}

async function startListening() {
  if (!window.isSecureContext) {
    toast("The microphone needs localhost or https. Open this page on the laptop running WardPulse.", "error");
    return;
  }
  try {
    // Browser voice processing OFF: it would erase the machine sound we need to hear.
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: false, noiseSuppression: false, autoGainControl: false },
    });
    let ctx;
    try { ctx = new AudioContext({ sampleRate: 16000 }); ctx.createMediaStreamSource(stream); }
    catch { ctx && ctx.close(); ctx = new AudioContext(); }
    await ctx.audioWorklet.addModule("/static/js/pcm-worklet.js");
    const src = ctx.createMediaStreamSource(stream);
    const node = new AudioWorkletNode(ctx, "pcm-capture");
    const analyser = ctx.createAnalyser(); analyser.fftSize = 2048;
    const mute = ctx.createGain(); mute.gain.value = 0;
    src.connect(node); src.connect(analyser); node.connect(mute).connect(ctx.destination);
    node.port.onmessage = (e) => { if (ws && ws.open) ws.socket.send(e.data); };
    audio = { ctx, stream, node, analyser };
    listening = true;
    ws.send({ type: "start" });
    if (pendingCalibrate) { pendingCalibrate = false; setTimeout(() => ws.send({ type: "calibrate", seconds: 5 }), 400); }
    try { wakeLock = await navigator.wakeLock?.request("screen"); } catch { /* optional */ }
  } catch (err) {
    console.error(err);
    pendingCalibrate = false;
    toast(err.name === "NotAllowedError" ? "Microphone permission is blocked. Allow it in the address bar." : `Microphone error: ${esc(err.message)}`, "error");
  }
  renderMic(); renderHeroText();
}
function stopListening() {
  if (ws) ws.send({ type: "stop" });
  if (audio) { audio.stream.getTracks().forEach((t) => t.stop()); audio.ctx.close(); audio = null; }
  listening = false;
  if (wakeLock) { wakeLock.release(); wakeLock = null; }
  renderMachineIdle(); renderMic(); renderHeroText();
}
$("#micBtn").addEventListener("click", () => (listening ? stopListening() : startListening()));
document.addEventListener("visibilitychange", async () => {
  if (listening && document.visibilityState === "visible" && !wakeLock) {
    try { wakeLock = await navigator.wakeLock?.request("screen"); } catch { /* ignore */ }
  }
});
function onLevel(m) {
  speechNow = m.speech;
  $("#speechState").textContent = m.speech ? "Voice heard…" : "Quiet";
  $("#levelText").textContent = `Room noise ${Math.round(m.floor_db)} dB`;
}

// ------------------------------------------------------------- waveform
const canvas = $("#scope"), g = canvas.getContext("2d");
const hist = new Array(200).fill(0), histSpeech = new Array(200).fill(false);
let buf;
function draw() {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr); }
  g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  let peak = 0;
  if (audio) {
    buf = buf || new Float32Array(audio.analyser.fftSize);
    audio.analyser.getFloatTimeDomainData(buf);
    for (let i = 0; i < buf.length; i++) peak = Math.max(peak, Math.abs(buf[i]));
  }
  hist.push(audio ? Math.min(1, Math.sqrt(peak) * 1.2) : 0); hist.shift();
  histSpeech.push(speechNow && !!audio); histSpeech.shift();
  const bw = w / hist.length, mid = h / 2;
  for (let i = 0; i < hist.length; i++) {
    const a = Math.max(1.5, hist[i] * h * 0.45);
    g.fillStyle = histSpeech[i] ? "#ffffff" : `rgba(214,242,168,${0.3 + 0.7 * (i / hist.length)})`;
    g.beginPath(); g.roundRect(i * bw + 0.5, mid - a, Math.max(1.5, bw - 1.5), a * 2, 2); g.fill();
  }
  requestAnimationFrame(draw);
}
requestAnimationFrame(draw);

// ------------------------------------------------------------- patient log
function emptyLog() {
  $("#log").innerHTML = `<div class="row-item" id="logEmpty"><div class="icon-circle">${icons.speech}</div><div class="row-sub">When the patient speaks, the words show up here.</div></div>`;
}
function addRow(icon, color, title, sub, tags = "", at = Date.now() / 1000) {
  $("#logEmpty")?.remove();
  const el = document.createElement("div");
  el.className = "row-item";
  el.innerHTML = `<div class="icon-circle ${color}">${icon}</div>
    <div style="min-width:0"><div class="row-title">${title}</div>${sub ? `<div class="row-sub">${esc(sub)}</div>` : ""}${tags}</div>
    <div class="right">${clockTime(at)}</div>`;
  $("#log").prepend(el);
  while ($("#log").children.length > 30) $("#log").lastChild.remove();
}
const SEV = { critical: "red", urgent: "orange", normal: "blue" };
function onUtterance(m) {
  if (m.pending_model) { addRow(icons.speech, "", "Voice heard", "Waiting for the speech AI to finish loading…", "", m.at); return; }
  const tags = `<div class="tags">${(m.intents || []).map((i) => `<span class="pill ${SEV[i.severity]}">${esc(i.label)}</span>`).join("")}<span class="pill">${m.noise_removed}% noise removed</span></div>`;
  addRow(icons.speech, m.intents?.length ? SEV[m.intents[0].severity] : "", `“${esc(m.text)}”`, "", tags, m.at);
}

// ------------------------------------------------------------- nurse feedback
function onAlert(a) {
  myAlerts.set(a.id, a);
  const open = [...myAlerts.values()].filter((x) => x.status !== "resolved" && x.kind === "patient_call");
  if (!open.length) {
    if (a.status === "resolved" && a.kind === "patient_call") showNotice("Request completed", "The nurse marked it as done.");
    setTimeout(hideNotice, 5000);
    return;
  }
  const acked = open.find((x) => x.status === "acknowledged");
  if (acked) showNotice("The nurse is on the way", `Your request “${acked.title}” was seen.`);
  else showNotice("The nurse has been told", "Please stay calm. Help is coming.");
}
function showNotice(t, s) { $("#noticeTitle").textContent = t; $("#noticeText").textContent = s; $("#notice").hidden = false; }
function hideNotice() { $("#notice").hidden = true; }

// ------------------------------------------------------------- SOS: press and hold 3 seconds
const HOLD_MS = 3000, CIRC = 301.6;
let holdStart = 0, holdRaf = 0;
const ring = $("#callRing"), callBtn = $("#callBtn");
function holdTick() {
  const p = Math.min(1, (performance.now() - holdStart) / HOLD_MS);
  ring.setAttribute("stroke-dashoffset", String(CIRC * (1 - p)));
  if (p >= 1) { endHold(true); return; }
  holdRaf = requestAnimationFrame(holdTick);
}
function startHold(e) {
  e.preventDefault();
  if (!bed || holdRaf) return;
  holdStart = performance.now(); callBtn.classList.add("holding");
  holdRaf = requestAnimationFrame(holdTick);
}
async function endHold(done) {
  cancelAnimationFrame(holdRaf); holdRaf = 0; callBtn.classList.remove("holding");
  ring.setAttribute("stroke-dashoffset", String(CIRC));
  if (done !== true) { if (holdStart && performance.now() - holdStart < HOLD_MS) toast("Keep holding for 3 seconds to call the nurse"); holdStart = 0; return; }
  holdStart = 0;
  if (navigator.vibrate) navigator.vibrate(200);
  try { await api(`/api/beds/${bed.id}/call`, { method: "POST" }); addRow(icons.phone, "red", "Call button pressed", "The nurse was alerted."); }
  catch (err) { toast(esc(err.message), "error"); }
}
callBtn.addEventListener("pointerdown", startHold);
["pointerup", "pointerleave", "pointercancel"].forEach((ev) => callBtn.addEventListener(ev, () => { if (holdRaf) endHold(false); }));
callBtn.addEventListener("keydown", (e) => { if ((e.key === " " || e.key === "Enter") && !e.repeat) startHold(e); });
callBtn.addEventListener("keyup", (e) => { if ((e.key === " " || e.key === "Enter") && holdRaf) endHold(false); });

// ------------------------------------------------------------- file analysis
const drop = $("#drop");
drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("drag"); });
drop.addEventListener("dragleave", () => drop.classList.remove("drag"));
drop.addEventListener("drop", (e) => { e.preventDefault(); drop.classList.remove("drag"); if (e.dataTransfer.files[0]) analyze(e.dataTransfer.files[0]); });
$("#fileInput").addEventListener("change", (e) => { if (e.target.files[0]) analyze(e.target.files[0]); e.target.value = ""; });

function drawWave(cv, data, color) {
  const dpr = window.devicePixelRatio || 1, w = cv.clientWidth, h = cv.clientHeight;
  cv.width = w * dpr; cv.height = h * dpr;
  const c = cv.getContext("2d"); c.scale(dpr, dpr); c.fillStyle = color;
  const max = Math.max(1e-4, ...data.map(Math.abs)), bw = w / data.length;
  data.forEach((v, i) => { const a = Math.max(0.5, (Math.abs(v) / max) * h * 0.46); c.fillRect(i * bw, h / 2 - a, Math.max(1, bw - 0.4), a * 2); });
}
async function analyze(file) {
  const box = $("#result");
  box.hidden = false;
  box.innerHTML = `<div class="small" style="display:flex; gap:10px; align-items:center"><span class="spinner"></span>Cleaning the audio and listening to “${esc(file.name)}”…</div>`;
  const fd = new FormData();
  fd.append("file", file); fd.append("bed_id", bed ? bed.id : "");
  fd.append("raise_alerts", $("#raiseAlerts").checked ? "true" : "false");
  try {
    const r = await api("/api/analyze", { method: "POST", body: fd });
    const intents = r.intents.length ? r.intents.map((i) => `<span class="pill ${SEV[i.severity]}">${esc(i.label)}</span>`).join(" ") : '<span class="pill ok">No request for help</span>';
    box.innerHTML = `
      <div class="quote"><small>Words heard${r.language ? " · " + esc(r.language.toUpperCase()) : ""}</small>${r.transcript ? esc(r.transcript) : "No speech in this clip."}</div>
      <div class="tags" style="margin:10px 0">${intents}</div>
      <div class="wave-pair">
        <div class="wave-box"><div class="lbl"><span>Original</span><span class="muted">${r.duration}s</span></div><canvas id="wRaw"></canvas><audio controls src="${URL.createObjectURL(file)}"></audio></div>
        <div class="wave-box"><div class="lbl"><span>Noise removed</span><span>−${Math.round(r.noise_removed)}%</span></div><canvas id="wClean"></canvas><audio controls src="${r.clean_wav}"></audio></div>
      </div>
      <dl class="facts" style="margin-top:12px"><dt>Machine check</dt><dd>${r.machine ? esc(r.machine.detail) : "Clip too short"}</dd><dt>Alerts sent</dt><dd>${r.alerts.length || "None"}</dd></dl>`;
    drawWave($("#wRaw"), r.wave_raw, "#d8463a");
    drawWave($("#wClean"), r.wave_clean, "#4a6a40");
  } catch (err) {
    box.innerHTML = `<div class="quote" style="background:var(--red-bg)">${esc(err.message)}</div>`;
  }
}

init().catch((e) => toast(`Could not reach the server: ${esc(e.message)}`, "error"));
