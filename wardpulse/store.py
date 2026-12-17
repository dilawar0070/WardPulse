"""Tiny JSON-file storage for beds and alerts (thread safe, atomic writes)."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

DEFAULT_BEDS = [
    {"id": "bed-01", "label": "Bed 01", "ward": "Ward A", "patient": "Ali Raza",
     "machine": "Oxygen Concentrator"},
    {"id": "bed-02", "label": "Bed 02", "ward": "Ward A", "patient": "Fatima Noor",
     "machine": "Cardiac Monitor"},
    {"id": "bed-03", "label": "Bed 03", "ward": "Ward B", "patient": "Ahmed Khan",
     "machine": "Infusion Pump"},
    {"id": "bed-04", "label": "Bed 04", "ward": "ICU", "patient": "Sana Iqbal",
     "machine": "Ventilator / CPAP"},
]

MACHINE_TYPES = ["Oxygen Concentrator", "Cardiac Monitor", "Ventilator / CPAP",
                 "Infusion Pump", "Other / None"]


def _atomic_write(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _read(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


class Store:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._beds_path = self.dir / "beds.json"
        self._alerts_path = self.dir / "alerts.json"
        self._lock = threading.RLock()
        self.beds: list[dict] = _read(self._beds_path, None) or [dict(b) for b in DEFAULT_BEDS]
        self.alerts: list[dict] = _read(self._alerts_path, [])
        self._save_beds()

    # ------------------------------------------------------------- beds
    def _save_beds(self):
        _atomic_write(self._beds_path, self.beds)

    def bed(self, bed_id: str) -> dict | None:
        return next((b for b in self.beds if b["id"] == bed_id), None)

    def update_bed(self, bed_id: str, **fields) -> dict:
        with self._lock:
            bed = self.bed(bed_id)
            if bed is None:
                raise KeyError(bed_id)
            for k in ("label", "ward", "patient", "machine", "baseline"):
                if k in fields:
                    bed[k] = fields[k]
            self._save_beds()
            return bed

    def add_bed(self, label: str, ward: str, patient: str = "", machine: str = "Other / None") -> dict:
        with self._lock:
            n = 1
            while self.bed(f"bed-{n:02d}"):
                n += 1
            bed = {"id": f"bed-{n:02d}", "label": label or f"Bed {n:02d}", "ward": ward or "Ward A",
                   "patient": patient, "machine": machine}
            self.beds.append(bed)
            self._save_beds()
            return bed

    def remove_bed(self, bed_id: str):
        with self._lock:
            self.beds = [b for b in self.beds if b["id"] != bed_id]
            self._save_beds()

    # ----------------------------------------------------------- alerts
    def _save_alerts(self):
        # keep the file small: last 500 alerts
        self.alerts = self.alerts[:500]
        _atomic_write(self._alerts_path, self.alerts)

    def add_alert(self, bed: dict, kind: str, severity: str, title: str, detail: str = "",
                  transcript: str = "", keywords: list[str] | None = None,
                  simulated: bool = False, dedupe_s: float = 30.0) -> tuple[dict, bool]:
        """Create an alert, or bump an identical active one. Returns (alert, is_new)."""
        now = time.time()
        with self._lock:
            for a in self.alerts:
                if (a["status"] == "active" and a["bed_id"] == bed["id"] and a["kind"] == kind
                        and a.get("title") == title and now - a["last_at"] < dedupe_s):
                    a["count"] += 1
                    a["last_at"] = now
                    if transcript:
                        a["transcript"] = transcript
                    self._save_alerts()
                    return a, False
            alert = {
                "id": uuid.uuid4().hex[:10],
                "bed_id": bed["id"], "bed": bed["label"], "ward": bed.get("ward", ""),
                "patient": bed.get("patient", ""),
                "kind": kind, "severity": severity, "title": title, "detail": detail,
                "transcript": transcript, "keywords": keywords or [],
                "status": "active", "count": 1, "simulated": simulated,
                "created_at": now, "last_at": now,
                "ack_at": None, "resolved_at": None, "escalated": False, "note": "",
            }
            self.alerts.insert(0, alert)
            self._save_alerts()
            return alert, True

    def get_alert(self, alert_id: str) -> dict | None:
        return next((a for a in self.alerts if a["id"] == alert_id), None)

    def set_status(self, alert_id: str, status: str, note: str = "") -> dict:
        with self._lock:
            a = self.get_alert(alert_id)
            if a is None:
                raise KeyError(alert_id)
            now = time.time()
            if status == "acknowledged" and a["status"] == "active":
                a["status"], a["ack_at"] = "acknowledged", now
            elif status == "resolved" and a["status"] != "resolved":
                a["status"], a["resolved_at"] = "resolved", now
                a["ack_at"] = a["ack_at"] or now
            if note:
                a["note"] = note
            self._save_alerts()
            return a

    def auto_resolve(self, bed_id: str, kind: str, note: str) -> list[dict]:
        changed = []
        with self._lock:
            for a in self.alerts:
                if a["bed_id"] == bed_id and a["kind"] == kind and a["status"] != "resolved":
                    a["status"], a["resolved_at"], a["note"] = "resolved", time.time(), note
                    changed.append(a)
            if changed:
                self._save_alerts()
        return changed

    def mark_escalated(self, alert_id: str):
        with self._lock:
            a = self.get_alert(alert_id)
            if a:
                a["escalated"] = True
                self._save_alerts()

    def clear_resolved(self):
        with self._lock:
            self.alerts = [a for a in self.alerts if a["status"] != "resolved"]
            self._save_alerts()

    def stats(self) -> dict:
        day_start = time.time() - 24 * 3600
        today = [a for a in self.alerts if a["created_at"] >= day_start and not a.get("simulated")]
        responses = [a["ack_at"] - a["created_at"] for a in today if a.get("ack_at")]
        return {
            "alerts_today": len(today),
            "active": sum(1 for a in self.alerts if a["status"] == "active"),
            "avg_response_s": round(sum(responses) / len(responses), 1) if responses else None,
        }
