"""WardPulse AI server: bedside audio nodes stream in, nurse stations get live alerts."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import dsp
from .machine import Baseline, CalibrationError, MachineMonitor, build_baseline
from .notifier import Notifier
from .speech import SEVERITY_RANK, StreamingVAD, Transcriber, clean_speech, detect_intents
from .store import MACHINE_TYPES, Store

log = logging.getLogger("wardpulse")

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
DATA = Path(os.environ.get("WARDPULSE_DATA", ROOT / "data"))
CALIB_DIR = DATA / "calibration"
ESCALATE_AFTER_S = float(os.environ.get("WARDPULSE_ESCALATE_AFTER", "60"))

store = Store(DATA)
notifier = Notifier()
transcriber = Transcriber(os.environ.get("WARDPULSE_MODEL", "base"),
                          os.environ.get("WARDPULSE_LANGUAGE") or None)
dsp_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="dsp")
asr_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr")


# ======================================================================= hub
class Hub:
    """Keeps live state of every bed and fans messages out to nurse stations."""

    def __init__(self):
        self.nurses: set[WebSocket] = set()
        self.sessions: dict[str, "BedSession"] = {}
        self.runtime: dict[str, dict] = {}

    def bed_state(self, bed: dict) -> dict:
        rt = self.runtime.setdefault(bed["id"], {})
        baseline = bed.get("baseline")
        return {
            "id": bed["id"], "label": bed["label"], "ward": bed.get("ward", ""),
            "patient": bed.get("patient", ""), "machine": bed.get("machine", ""),
            "online": bed["id"] in self.sessions,
            "listening": rt.get("listening", False),
            "calibrated": bool(baseline),
            "baseline": Baseline.from_dict(baseline).describe() if baseline else None,
            "machine_status": rt.get("machine_status", "not_calibrated" if not baseline else "idle"),
            "machine_detail": rt.get("machine_detail", ""),
            "machine_score": rt.get("machine_score"),
            "rate_bpm": rt.get("rate_bpm"),
            "last_utterance": rt.get("last_utterance"),
            "last_seen": rt.get("last_seen"),
        }

    def snapshot(self) -> dict:
        return {
            "type": "snapshot",
            "beds": [self.bed_state(b) for b in store.beds],
            "alerts": store.alerts[:200],
            "stats": store.stats(),
            "model": model_info(),
            "machine_types": MACHINE_TYPES,
            "telegram": notifier.enabled,
        }

    async def to_nurses(self, msg: dict):
        dead = []
        for ws in list(self.nurses):
            try:
                await ws.send_json(msg)
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.nurses.discard(ws)

    async def push_bed(self, bed_id: str):
        bed = store.bed(bed_id)
        if bed:
            state = self.bed_state(bed)
            await self.to_nurses({"type": "bed", "bed": state})
            s = self.sessions.get(bed_id)
            if s:
                await s.send({"type": "bed", "bed": state})

    async def push_alert(self, alert: dict, new: bool):
        await self.to_nurses({"type": "alert", "alert": alert, "new": new})
        await self.to_nurses({"type": "stats", "stats": store.stats()})
        s = self.sessions.get(alert["bed_id"])
        if s:
            await s.send({"type": "alert", "alert": alert, "new": new})

    async def raise_alert(self, bed: dict, kind: str, severity: str, title: str, **kw) -> dict:
        alert, new = store.add_alert(bed, kind, severity, title, **kw)
        await self.push_alert(alert, new)
        if new:
            notifier.send_alert(alert)
        return alert


hub = Hub()


def model_info() -> dict:
    return {"state": transcriber.state, "size": transcriber.loaded_size or transcriber.model_size,
            "error": transcriber.error if transcriber.state == "error" else None}


def calib_path(bed_id: str) -> Path:
    return CALIB_DIR / f"{bed_id}.wav"


def load_calib_audio(bed_id: str) -> np.ndarray | None:
    p = calib_path(bed_id)
    if not p.exists():
        return None
    audio, _ = sf.read(p, dtype="float32")
    return audio


def save_baseline(bed_id: str, audio: np.ndarray, machine_type: str) -> Baseline:
    baseline = build_baseline(audio, machine_type)
    CALIB_DIR.mkdir(parents=True, exist_ok=True)
    sf.write(calib_path(bed_id), audio, dsp.SR, subtype="PCM_16")
    store.update_bed(bed_id, baseline=baseline.to_dict())
    return baseline


def clock(ts: float) -> str:
    return time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")


# ================================================================ bed session
class BedSession:
    """One live bedside listener (one browser tab streaming PCM audio)."""

    RING_S = 8.0

    def __init__(self, ws: WebSocket, bed: dict):
        self.ws = ws
        self.bed_id = bed["id"]
        self.ring = np.zeros(0, np.float32)
        self.samples = 0
        self.since_eval = 0
        self.since_level = 0
        self.listening = False
        self.stopped_cleanly = False
        self.calib_buf: list[np.ndarray] | None = None
        self.calib_target = 0
        self.pending_asr = 0
        self.since_calibration = 99.0
        self.vad = StreamingVAD()
        self.monitor = MachineMonitor()
        self.machine_noise: np.ndarray | None = None
        self._send_lock = asyncio.Lock()
        self.reload_baseline()

    @property
    def bed(self) -> dict:
        return store.bed(self.bed_id) or {"id": self.bed_id, "label": self.bed_id}

    @property
    def rt(self) -> dict:
        return hub.runtime.setdefault(self.bed_id, {})

    def reload_baseline(self):
        raw = self.bed.get("baseline")
        baseline = Baseline.from_dict(raw) if raw else None
        self.monitor.set_baseline(baseline)
        self.vad.set_machine(baseline.p95_power if baseline else None)
        self.machine_noise = load_calib_audio(self.bed_id) if baseline else None
        self.rt["machine_status"] = "not_calibrated" if baseline is None else "idle"
        self.rt["machine_detail"] = "" if baseline else "Calibrate the machine to monitor it."

    async def send(self, msg: dict):
        try:
            async with self._send_lock:
                await self.ws.send_json(msg)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------- control
    async def on_text(self, msg: dict):
        kind = msg.get("type")
        if kind == "start":
            self.listening, self.stopped_cleanly = True, False
            self.rt["listening"] = True
            for a in store.auto_resolve(self.bed_id, "node_offline", "Listener reconnected"):
                await hub.push_alert(a, False)
            await hub.push_bed(self.bed_id)
        elif kind == "stop":
            self.listening, self.stopped_cleanly = False, True
            self.rt["listening"] = False
            self.rt["machine_status"] = "idle" if self.bed.get("baseline") else "not_calibrated"
            await hub.push_bed(self.bed_id)
        elif kind == "calibrate":
            secs = float(np.clip(msg.get("seconds", 5), 3, 15))
            self.calib_buf, self.calib_target = [], int(secs * dsp.SR)
            await self.send({"type": "calibration", "status": "recording", "progress": 0})
        elif kind == "clear_calibration":
            store.update_bed(self.bed_id, baseline=None)
            calib_path(self.bed_id).unlink(missing_ok=True)
            self.reload_baseline()
            await self.send({"type": "calibration", "status": "cleared"})
            await hub.push_bed(self.bed_id)

    # ------------------------------------------------------------ audio
    async def on_audio(self, buf: bytes):
        if not self.listening:
            return
        chunk = dsp.pcm16_to_float(buf)
        loop = asyncio.get_running_loop()
        self.samples += chunk.size
        self.rt["last_seen"] = time.time()
        self.ring = np.concatenate([self.ring, chunk])[-int(self.RING_S * dsp.SR):]

        utterances = await loop.run_in_executor(dsp_pool, self.vad.feed, chunk)
        self.since_calibration += chunk.size / dsp.SR

        self.since_level += chunk.size
        if self.since_level >= dsp.SR // 5:
            self.since_level = 0
            level = {"type": "level", "level_db": round(dsp.rms_db(chunk), 1),
                     "speech": self.vad.is_speech,
                     "vad_db": round(self.vad.last_level_db, 1),
                     "floor_db": round(self.vad.last_floor_db, 1)}
            await self.send(level)
            await hub.to_nurses({"type": "telemetry", "bed_id": self.bed_id,
                                 "level_db": level["level_db"], "speech": level["speech"],
                                 "machine_score": self.rt.get("machine_score")})

        if self.calib_buf is not None:
            self.since_calibration = 0.0
            await self._calibration_step(chunk)
        else:
            self.since_eval += chunk.size
            if self.since_eval >= 2 * dsp.SR and self.ring.size >= 3 * dsp.SR:
                self.since_eval = 0
                await self._evaluate_machine()

        if self.calib_buf is not None or self.since_calibration < 1.0:
            utterances = []          # ignore the machine sound recorded for calibration
        for utt in utterances:
            if self.pending_asr >= 3:
                log.warning("Speech backlog on %s, skipping an utterance", self.bed_id)
                continue
            self.pending_asr += 1
            asyncio.create_task(self._handle_utterance(utt))

    async def _calibration_step(self, chunk):
        self.calib_buf.append(chunk)
        got = sum(c.size for c in self.calib_buf)
        if got < self.calib_target:
            if got % (dsp.SR // 2) < chunk.size:
                await self.send({"type": "calibration", "status": "recording",
                                 "progress": round(got / self.calib_target, 2)})
            return
        audio = np.concatenate(self.calib_buf)[: self.calib_target]
        self.calib_buf = None
        loop = asyncio.get_running_loop()
        try:
            baseline = await loop.run_in_executor(
                dsp_pool, save_baseline, self.bed_id, audio, self.bed.get("machine", "Machine"))
        except CalibrationError as exc:
            await self.send({"type": "calibration", "status": "error", "message": str(exc)})
            return
        self.reload_baseline()
        self.rt["machine_status"] = "running"
        self.rt["machine_detail"] = "Calibrated"
        for a in store.auto_resolve(self.bed_id, "machine_stopped", "Machine re-calibrated"):
            await hub.push_alert(a, False)
        await self.send({"type": "calibration", "status": "done", "baseline": baseline.describe()})
        await hub.push_bed(self.bed_id)

    async def _evaluate_machine(self):
        loop = asyncio.get_running_loop()
        window = self.ring[-int(MachineMonitor.WINDOW_S * dsp.SR):]
        ev = await loop.run_in_executor(dsp_pool, self.monitor.evaluate, window,
                                        self.samples / dsp.SR)
        rt = self.rt
        changed = rt.get("machine_status") != ev.status
        rt.update(machine_status=ev.status, machine_detail=ev.detail,
                  machine_score=ev.score, rate_bpm=ev.rate_bpm)
        await self.send({"type": "machine", **ev.to_dict()})
        bed = self.bed
        machine = bed.get("machine") or "Machine"
        for event in ev.events:
            if event == "stopped":
                await hub.raise_alert(bed, "machine_stopped", "critical", f"{machine} sound stopped",
                                      detail=f"{ev.detail}. Check power, tubing and the device.")
            elif event == "alarm":
                await hub.raise_alert(bed, "machine_alarm", "critical", "Equipment alarm sounding",
                                      detail=ev.detail)
            elif event == "rhythm":
                base = Baseline.from_dict(bed["baseline"])
                base_bpm = 60 / base.pulse_interval if base.pulse_interval else 0
                await hub.raise_alert(bed, "rhythm_change", "urgent", "Monitor beep rate changed",
                                      detail=f"Now about {ev.rate_bpm:.0f} beeps/min "
                                             f"(calibrated {base_bpm:.0f}/min).")
        if ev.status == "running" and any(
                a["bed_id"] == self.bed_id and a["kind"] == "machine_stopped" and a["status"] != "resolved"
                for a in store.alerts):
            for a in store.auto_resolve(self.bed_id, "machine_stopped",
                                        f"Machine sound came back at {clock(time.time())}"):
                await hub.push_alert(a, False)
        if changed or ev.events:
            await hub.push_bed(self.bed_id)

    async def _handle_utterance(self, utt):
        loop = asyncio.get_running_loop()
        try:
            cleaned, removed = await loop.run_in_executor(
                dsp_pool, clean_speech, utt.audio, utt.noise, self.machine_noise)
            if transcriber.state != "ready":
                await self.send({"type": "utterance", "text": "", "pending_model": True,
                                 "duration": round(utt.duration, 1), "at": utt.started})
            result = await loop.run_in_executor(asr_pool, transcriber.transcribe, cleaned)
        except Exception as exc:  # noqa: BLE001
            log.exception("Speech processing failed")
            await self.send({"type": "error", "message": f"Speech processing failed: {exc}"})
            return
        finally:
            self.pending_asr -= 1

        text = result["text"]
        if not text:
            return
        intents = detect_intents(text)
        entry = {"text": text, "at": utt.started, "intents": intents,
                 "language": result["language"], "noise_removed": round(removed),
                 "duration": round(utt.duration, 1)}
        alert = None
        if intents:
            top = intents[0]
            alert = await hub.raise_alert(
                self.bed, "patient_call", top["severity"], top["label"],
                detail=", ".join(i["label"] for i in intents),
                transcript=text, keywords=[m for i in intents for m in i["matched"]])
        self.rt["last_utterance"] = {"text": text, "at": utt.started,
                                     "intents": [i["label"] for i in intents]}
        await self.send({"type": "utterance", **entry, "alert_id": alert["id"] if alert else None})
        await hub.push_bed(self.bed_id)


# ================================================================== the app
async def background_loop():
    last_model_state = None
    last_retry = time.time()
    while True:
        await asyncio.sleep(5)
        if transcriber.state == "error" and time.time() - last_retry > 60:
            last_retry = time.time()        # e.g. Wi-Fi came back: try the download again
            transcriber.state = "idle"
            transcriber.load_async()
        if transcriber.state != last_model_state:
            last_model_state = transcriber.state
            msg = {"type": "model", "model": model_info()}
            await hub.to_nurses(msg)
            for s in list(hub.sessions.values()):
                await s.send(msg)
        now = time.time()
        for a in list(store.alerts):
            if (a["status"] == "active" and not a["escalated"] and not a.get("simulated")
                    and SEVERITY_RANK.get(a["severity"], 0) >= 2
                    and now - a["created_at"] > ESCALATE_AFTER_S):
                store.mark_escalated(a["id"])
                notifier.send_alert(a, escalated=True)
                await hub.push_alert(a, False)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    transcriber.load_async()
    task = asyncio.create_task(background_loop())
    yield
    task.cancel()


app = FastAPI(title="WardPulse AI", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def nurse_station():
    return FileResponse(STATIC / "index.html")


@app.get("/bedside")
def bedside():
    return FileResponse(STATIC / "bedside.html")


@app.get("/api/state")
def state():
    return hub.snapshot()


@app.get("/api/health")
def health():
    return {"ok": True, "model": model_info(), "beds_online": len(hub.sessions)}


class BedIn(BaseModel):
    label: str | None = None
    ward: str | None = None
    patient: str | None = None
    machine: str | None = None


@app.post("/api/beds")
async def add_bed(body: BedIn):
    bed = store.add_bed(body.label or "", body.ward or "", body.patient or "",
                        body.machine or "Other / None")
    await hub.to_nurses(hub.snapshot())
    return bed


@app.put("/api/beds/{bed_id}")
async def update_bed(bed_id: str, body: BedIn):
    fields = {k: v.strip() for k, v in body.model_dump().items() if v is not None}
    try:
        store.update_bed(bed_id, **fields)
    except KeyError:
        raise HTTPException(404, "Unknown bed")
    await hub.push_bed(bed_id)
    return hub.bed_state(store.bed(bed_id))


@app.delete("/api/beds/{bed_id}")
async def remove_bed(bed_id: str):
    if bed_id in hub.sessions:
        raise HTTPException(409, "This bed is online. Stop its listener first.")
    store.remove_bed(bed_id)
    await hub.to_nurses(hub.snapshot())
    return {"ok": True}


@app.post("/api/alerts/{alert_id}/{action}")
async def alert_action(alert_id: str, action: str):
    status = {"ack": "acknowledged", "resolve": "resolved"}.get(action)
    if not status:
        raise HTTPException(404, "Unknown action")
    try:
        alert = store.set_status(alert_id, status)
    except KeyError:
        raise HTTPException(404, "Unknown alert")
    await hub.push_alert(alert, False)
    return alert


@app.delete("/api/alerts/resolved")
async def clear_resolved():
    store.clear_resolved()
    await hub.to_nurses(hub.snapshot())
    return {"ok": True}


class SimIn(BaseModel):
    kind: str


@app.post("/api/beds/{bed_id}/simulate")
async def simulate(bed_id: str, body: SimIn):
    """Demo helper: raise a clearly-marked test alert without any audio."""
    bed = store.bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    machine = bed.get("machine") or "Machine"
    samples = {
        "help": ("patient_call", "critical", "Calling for help", "Calling for help, Calling the nurse",
                 "Nurse, please help me!", ["help", "nurse"]),
        "water": ("patient_call", "normal", "Needs water", "Needs water",
                  "Mujhe pani chahiye", ["pani"]),
        "machine": ("machine_stopped", "critical", f"{machine} sound stopped",
                    "No machine sound for 6 s. Check power, tubing and the device.", "", []),
    }
    if body.kind not in samples:
        raise HTTPException(400, "kind must be help, water or machine")
    kind, sev, title, detail, said, kws = samples[body.kind]
    return await hub.raise_alert(bed, kind, sev, title, detail=detail, transcript=said,
                                 keywords=kws, simulated=True, dedupe_s=0)


@app.post("/api/beds/{bed_id}/call")
async def call_button(bed_id: str):
    """The patient held the SOS button on the bedside screen."""
    bed = store.bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    return await hub.raise_alert(bed, "patient_call", "critical", "Call button pressed",
                                 detail="The patient held the SOS button on the bedside screen.")


def _decode_upload(data: bytes) -> np.ndarray:
    try:
        return dsp.decode_audio_file(data)
    except Exception:  # noqa: BLE001 - fall back to PyAV (mp3, m4a, webm ...)
        import io
        from faster_whisper.audio import decode_audio
        return decode_audio(io.BytesIO(data), sampling_rate=dsp.SR).astype(np.float32)


def _analyze(audio: np.ndarray, bed: dict | None) -> dict:
    baseline = Baseline.from_dict(bed["baseline"]) if bed and bed.get("baseline") else None
    machine_noise = load_calib_audio(bed["id"]) if baseline else None

    # machine timeline (6 s windows every 2 s, or the whole clip if short)
    monitor = MachineMonitor(baseline)
    timeline, ev = [], None
    win, step = int(6 * dsp.SR), int(2 * dsp.SR)
    if audio.size >= 3 * dsp.SR:
        ends = list(range(min(win, audio.size), audio.size + 1, step)) or [audio.size]
        for end in ends:
            ev = monitor.evaluate(audio[max(0, end - win):end], end / dsp.SR)
            timeline.append({"t": round(end / dsp.SR, 1), "status": ev.status,
                             "score": ev.score, "events": ev.events})
    machine = None
    if ev is not None:
        events = [e for t in timeline for e in t["events"]]
        machine = {**ev.to_dict(), "events": events, "timeline": timeline}

    # speech: Whisper's own VAD skips silence in uploaded clips
    cleaned, removed = clean_speech(audio, None, machine_noise)
    result = transcriber.transcribe(cleaned)
    intents = detect_intents(result["text"]) if result["text"] else []
    return {
        "duration": round(audio.size / dsp.SR, 2),
        "noise_removed": round(removed, 1),
        "transcript": result["text"], "language": result["language"],
        "asr_seconds": result["seconds"],
        "intents": intents, "machine": machine,
        "wave_raw": dsp.waveform_preview(audio),
        "wave_clean": dsp.waveform_preview(cleaned),
        "clean_wav": "data:audio/wav;base64,"
                     + base64.b64encode(dsp.to_wav_bytes(cleaned, normalize=True)).decode(),
    }


@app.post("/api/analyze")
async def analyze(file: UploadFile = File(...), bed_id: str = Form(""), raise_alerts: bool = Form(True)):
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    loop = asyncio.get_running_loop()
    try:
        audio = await loop.run_in_executor(dsp_pool, _decode_upload, data)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Could not read that audio file. Use WAV, MP3, M4A, OGG or WEBM.")
    if audio.size < dsp.SR // 2:
        raise HTTPException(400, "Clip is too short (need at least 0.5 s).")
    audio = audio[: 60 * dsp.SR]
    bed = store.bed(bed_id) if bed_id else None
    try:
        res = await loop.run_in_executor(asr_pool, _analyze, audio, bed)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    alerts = []
    if bed and raise_alerts:
        if res["intents"]:
            top = res["intents"][0]
            alerts.append(await hub.raise_alert(
                bed, "patient_call", top["severity"], top["label"],
                detail=", ".join(i["label"] for i in res["intents"]) + " (from audio file)",
                transcript=res["transcript"],
                keywords=[m for i in res["intents"] for m in i["matched"]]))
        m = res["machine"]
        if m and "stopped" in m["events"] and m["status"] == "stopped":
            alerts.append(await hub.raise_alert(
                bed, "machine_stopped", "critical", f"{bed.get('machine') or 'Machine'} sound stopped",
                detail=f"{m['detail']} (from audio file)"))
        if m and "alarm" in m["events"]:
            alerts.append(await hub.raise_alert(bed, "machine_alarm", "critical",
                                                "Equipment alarm sounding",
                                                detail=f"{m['detail']} (from audio file)"))
    res["alerts"] = [a["id"] for a in alerts]
    return JSONResponse(res)


@app.post("/api/beds/{bed_id}/calibrate-file")
async def calibrate_file(bed_id: str, file: UploadFile = File(...)):
    bed = store.bed(bed_id)
    if not bed:
        raise HTTPException(404, "Unknown bed")
    loop = asyncio.get_running_loop()
    try:
        audio = await loop.run_in_executor(dsp_pool, _decode_upload, await file.read())
        baseline = await loop.run_in_executor(dsp_pool, save_baseline, bed_id, audio[: 15 * dsp.SR],
                                              bed.get("machine", "Machine"))
    except CalibrationError as exc:
        raise HTTPException(400, str(exc))
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Could not read that audio file.")
    if bed_id in hub.sessions:
        hub.sessions[bed_id].reload_baseline()
    await hub.push_bed(bed_id)
    return baseline.describe()


@app.websocket("/ws/nurse")
async def ws_nurse(ws: WebSocket):
    await ws.accept()
    hub.nurses.add(ws)
    try:
        await ws.send_json(hub.snapshot())
        while True:
            await ws.receive_text()      # keep-alive pings
    except WebSocketDisconnect:
        pass
    finally:
        hub.nurses.discard(ws)


@app.websocket("/ws/bed/{bed_id}")
async def ws_bed(ws: WebSocket, bed_id: str):
    bed = store.bed(bed_id)
    await ws.accept()
    if bed is None:
        await ws.send_json({"type": "error", "message": "Unknown bed"})
        await ws.close()
        return
    old = hub.sessions.get(bed_id)
    if old:
        old.stopped_cleanly = True
        await old.send({"type": "error", "message": "This bed was opened on another device."})
        try:
            await old.ws.close()
        except Exception:  # noqa: BLE001
            pass
    session = BedSession(ws, bed)
    hub.sessions[bed_id] = session
    await session.send({"type": "hello", "bed": hub.bed_state(bed), "model": model_info(),
                        "machine_types": MACHINE_TYPES})
    await hub.push_bed(bed_id)
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                await session.on_audio(msg["bytes"])
            elif msg.get("text"):
                try:
                    await session.on_text(json.loads(msg["text"]))
                except ValueError:
                    pass
    except WebSocketDisconnect:
        pass
    finally:
        if hub.sessions.get(bed_id) is session:
            del hub.sessions[bed_id]
            rt = hub.runtime.setdefault(bed_id, {})
            rt["listening"] = False
            if session.listening and not session.stopped_cleanly:
                await hub.raise_alert(store.bed(bed_id) or bed, "node_offline", "urgent",
                                      "Bedside listener disconnected",
                                      detail="The bedside device stopped sending audio. "
                                             "Check the device, its power and Wi-Fi.")
            await hub.push_bed(bed_id)
