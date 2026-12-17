"""Bedside machine sound monitor.

How it works
------------
1. Calibration: while the machine runs normally we record ~5 s and learn its
   acoustic fingerprint:
     * the tonal peaks that stand out of the spectrum (motor hum, beep tone),
     * how loud those frequencies are,
     * whether the sound is *pulsed* (cardiac monitor beeps) and at what rate.
2. Monitoring: every 2 s the last 6 s of audio are compared against the
   fingerprint, looking only at the machine's own frequencies, so a patient
   talking or a TV in the room does not hide a machine that went silent.
     * continuous machines (oxygen concentrator, ventilator, pump):
       level and tonal shape of the key frequencies,
     * pulsed machines (cardiac monitor): time since the last beep,
       and beep rate compared with the calibrated rate.
3. Any new stable alarm tone (400-4000 Hz) that was not in the fingerprint
   is reported as an equipment alarm, even before calibration.

Decisions are debounced (two consecutive windows) to avoid false alarms.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field

import numpy as np
from scipy.ndimage import maximum_filter1d, median_filter

from .dsp import EPS, FREQS, db, envelope_db, power_spectrogram

HOP = 256
FPS = 16_000 / HOP                    # spectrogram frames per second
BAND = (FREQS >= 50) & (FREQS <= 7000)
ALARM_BAND = (FREQS >= 400) & (FREQS <= 4000)
VOICE_BAND = (FREQS >= 300) & (FREQS <= 3400)


def _other_mask(key_bins) -> np.ndarray:
    """Voice-band bins that are NOT used by the machine (to spot speech / room noise)."""
    m = VOICE_BAND.copy()
    for k in key_bins:
        m[max(0, k - 2): k + 3] = False
    return m


@dataclass
class Baseline:
    machine_type: str
    key_bins: list[int]               # bins used to follow the machine
    peak_bins: list[int]              # centre bins of tonal peaks (may be empty)
    tonal: bool
    key_median_db: float              # median per-frame energy in key bins
    peakiness_db: float               # how far the tonal peaks stand out
    pulsed: bool
    pulse_lo_db: float
    pulse_hi_db: float
    pulse_interval: float | None      # seconds between beeps
    pulse_regular: bool
    other_median_db: float            # voice-band energy outside machine bins
    dominance_db: float               # key-bin share of the band during the sound
    p95_power: list[float]            # per-bin 95th percentile power (for speech VAD)
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Baseline":
        return cls(**d)

    def describe(self) -> dict:
        freqs = [round(float(FREQS[b])) for b in self.peak_bins[:4]]
        if self.pulsed:
            kind = "Pulsed beeps"
            rate = f"{60 / self.pulse_interval:.0f} beeps/min" if self.pulse_interval else "irregular"
        else:
            kind = "Continuous sound"
            rate = None
        return {
            "kind": kind,
            "rate": rate,
            "frequencies": freqs,
            "level_db": round(self.key_median_db, 1),
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------- calibration
class CalibrationError(ValueError):
    pass


def _local_peaks(values: np.ndarray, mask: np.ndarray, min_height: float) -> np.ndarray:
    left = np.r_[-np.inf, values[:-1]]
    right = np.r_[values[1:], -np.inf]
    return np.where(mask & (values >= left) & (values >= right) & (values >= min_height))[0]


def _per_frame_peakiness(power_db: np.ndarray) -> np.ndarray:
    return power_db - median_filter(power_db, size=(31, 1), mode="nearest")


def _pulses(key_db: np.ndarray, threshold: float, tonal_ok: np.ndarray | None = None) -> np.ndarray:
    """Return frame indexes where a pulse starts (rising edges above threshold)."""
    above = key_db > threshold
    if tonal_ok is not None:
        above &= tonal_ok
    # close tiny gaps so one beep is not counted twice
    above = maximum_filter1d(above.astype(np.uint8), size=3).astype(bool)
    edges = np.where(above[1:] & ~above[:-1])[0] + 1
    if above.size and above[0]:
        edges = np.r_[0, edges]
    # ignore re-triggers closer than 150 ms
    keep, last = [], -1e9
    for e in edges:
        if e - last >= 0.15 * FPS:
            keep.append(e)
            last = e
    return np.asarray(keep, dtype=int)


def build_baseline(audio: np.ndarray, machine_type: str = "Machine") -> Baseline:
    if audio.size < 16_000 * 2.5:
        raise CalibrationError("Need at least 3 seconds of machine sound.")
    _, power = power_spectrogram(audio, HOP)
    mean_db = db(power.mean(axis=1))
    if float(np.max(mean_db[BAND])) < -95:
        raise CalibrationError("Microphone is silent. Check the mic and move it closer to the machine.")

    peakiness = mean_db - envelope_db(mean_db)
    peaks = _local_peaks(peakiness, BAND, 6.0)
    peaks = peaks[np.argsort(mean_db[peaks])[::-1]][:6]
    tonal = peaks.size > 0
    if tonal:
        key = sorted({int(b + d) for b in peaks for d in (-1, 0, 1) if 0 <= b + d < FREQS.size})
    else:
        band_idx = np.where(BAND)[0]
        key = sorted(int(b) for b in band_idx[np.argsort(mean_db[band_idx])[::-1][:24]])
    key = np.asarray(key)

    key_db = db(power[key].sum(axis=0))
    lo, hi = float(np.percentile(key_db, 10)), float(np.percentile(key_db, 90))
    depth = hi - lo
    pulsed, interval, regular = False, None, False
    if depth >= 10:
        onsets = _pulses(key_db, lo + depth * 0.5)
        if onsets.size >= 2:
            gaps = np.diff(onsets) / FPS
            pulsed = True
            interval = float(np.median(gaps))
            regular = bool(np.std(gaps) / (interval + EPS) < 0.25)
        elif onsets.size == 1:
            pulsed = True

    other = _other_mask(key)
    other_db = db(power[other].sum(axis=0))
    dominance = key_db - db(power[BAND].sum(axis=0))
    on_frames = key_db > lo + depth * 0.5 if depth >= 10 else np.ones_like(key_db, bool)

    frame_peak = _per_frame_peakiness(db(power))
    peak_level = float(np.median(frame_peak[peaks].mean(axis=0))) if tonal else 0.0
    if pulsed and tonal:
        on = key_db > lo + depth * 0.5
        peak_level = float(np.median(frame_peak[peaks][:, on].mean(axis=0)))

    return Baseline(
        machine_type=machine_type,
        key_bins=[int(k) for k in key],
        peak_bins=[int(p) for p in peaks],
        tonal=bool(tonal),
        key_median_db=float(np.median(key_db)),
        peakiness_db=peak_level,
        pulsed=pulsed,
        pulse_lo_db=lo,
        pulse_hi_db=hi,
        pulse_interval=interval,
        pulse_regular=regular,
        other_median_db=float(np.median(other_db)),
        dominance_db=float(np.median(dominance[on_frames])),
        p95_power=[float(v) for v in np.percentile(power, 95, axis=1)],
    )


# ----------------------------------------------------------------- monitoring
@dataclass
class Evaluation:
    status: str            # not_calibrated | running | checking | stopped | alarm
    score: float           # 0..1 how strongly the machine is heard
    detail: str
    rate_bpm: float | None = None
    alarm_hz: float | None = None
    events: list[str] = field(default_factory=list)   # stopped, resumed, alarm, rhythm

    def to_dict(self) -> dict:
        return asdict(self)


def detect_alarm_tone(power: np.ndarray, exclude_bins: list[int]) -> float | None:
    """Find a stable tone (equipment alarm) that is not part of the baseline."""
    p_db = db(power)
    peak = _per_frame_peakiness(p_db)
    frame_floor = np.median(p_db[BAND], axis=0)
    hit = (peak > 15) & (p_db > frame_floor + 25) & ALARM_BAND[:, None]
    hit = maximum_filter1d(hit.astype(np.uint8), size=3, axis=0)
    occupancy = hit.mean(axis=1)
    if exclude_bins:
        ex = np.zeros(FREQS.size, bool)
        for b in exclude_bins:
            ex[max(0, b - 3): b + 4] = True
        occupancy[ex] = 0
    best = int(np.argmax(occupancy))
    if occupancy[best] >= 0.25:
        return float(FREQS[best])
    return None


class MachineMonitor:
    WINDOW_S = 6.0

    def __init__(self, baseline: Baseline | None = None):
        self.baseline = baseline
        self.status = "not_calibrated" if baseline is None else "running"
        self._bad = 0
        self._alarm_hits = 0
        self._rhythm_hits = 0
        self._alarm_active = False
        self._rhythm_active = False
        self._last_pulse_t: float | None = None
        self._last_score = 1.0

    def set_baseline(self, baseline: Baseline | None):
        self.__init__(baseline)

    def evaluate(self, window: np.ndarray, now: float | None = None) -> Evaluation:
        """Analyse the latest audio window. ``now`` = stream time (s) of the window end."""
        now = time.monotonic() if now is None else now
        _, power = power_spectrogram(window, HOP)
        events: list[str] = []
        b = self.baseline

        # 1) alarm tones -------------------------------------------------
        exclude = (b.peak_bins + (b.key_bins if b.tonal else [])) if b else []
        alarm_hz = detect_alarm_tone(power, exclude)
        self._alarm_hits = self._alarm_hits + 1 if alarm_hz else 0
        if self._alarm_hits >= 2 and not self._alarm_active:
            self._alarm_active = True
            events.append("alarm")
        elif self._alarm_hits == 0 and self._alarm_active:
            self._alarm_active = False

        if b is None:
            status = "alarm" if self._alarm_active else "not_calibrated"
            detail = (f"Equipment alarm tone at {alarm_hz:.0f} Hz" if self._alarm_active and alarm_hz
                      else "Calibrate the machine to monitor it.")
            self.status = status
            return Evaluation(status, 0.0, detail, alarm_hz=alarm_hz, events=events)

        key = np.asarray(b.key_bins)
        key_db = db(power[key].sum(axis=0))
        frame_peak = _per_frame_peakiness(db(power))[b.peak_bins] if b.tonal else None
        rate_bpm = None

        # 2) is the machine still there? ---------------------------------
        if b.pulsed:
            depth = b.pulse_hi_db - b.pulse_lo_db
            dominance = key_db - db(power[BAND].sum(axis=0))
            tonal_ok = dominance > b.dominance_db - 6
            if b.tonal:
                tonal_ok &= frame_peak.mean(axis=0) > max(4.0, b.peakiness_db * 0.4)
            onsets = _pulses(key_db, b.pulse_lo_db + depth * 0.5, tonal_ok)
            win_start = now - window.size / 16_000
            if onsets.size:
                self._last_pulse_t = win_start + onsets[-1] / FPS
            elif self._last_pulse_t is None:
                self._last_pulse_t = win_start
            gap = now - self._last_pulse_t
            limit = max(3.5, 2.5 * (b.pulse_interval or 1.5))
            score = float(np.clip(1 - (gap - limit / 2) / limit, 0, 1))
            present = gap <= limit
            if onsets.size >= 2:
                rate_bpm = float(60 / np.median(np.diff(onsets) / FPS))
            detail = (f"Beeping normally ({rate_bpm:.0f}/min)" if present and rate_bpm
                      else "Beeping normally" if present
                      else f"No beep heard for {gap:.0f} s")
            # rhythm change (only meaningful for a regular baseline)
            if present and rate_bpm and b.pulse_interval and b.pulse_regular:
                base_bpm = 60 / b.pulse_interval
                off = rate_bpm > base_bpm * 1.4 or rate_bpm < base_bpm * 0.6
                self._rhythm_hits = self._rhythm_hits + 1 if off else 0
                if self._rhythm_hits >= 2 and not self._rhythm_active:
                    self._rhythm_active = True
                    events.append("rhythm")
                elif self._rhythm_hits == 0:
                    self._rhythm_active = False
            # pulsed decisions are already time based, no extra debounce
            bad_now = not present
            confirm = 1
        else:
            # ignore frames where speech / room noise covers the machine
            other_db = db(power[_other_mask(key)].sum(axis=0))
            clear = other_db < b.other_median_db + 8
            confirm = 2
            if clear.mean() < 0.15:
                # too noisy to judge right now: keep the previous decision
                score = self._last_score
                bad_now = self._bad > 0
                detail = "Room is noisy, holding last reading"
            else:
                delta = float(np.median(key_db[clear]) - b.key_median_db)
                level_part = float(np.clip((delta + 12) / 9, 0, 1))
                if b.tonal and b.peakiness_db > 0:
                    tonal_now = float(np.median(frame_peak[:, clear].mean(axis=0)))
                    tonal_part = float(np.clip(tonal_now / b.peakiness_db, 0, 1))
                    score = 0.5 * level_part + 0.5 * tonal_part
                else:
                    score = level_part
                bad_now = score < 0.45
                detail = ("Running normally" if not bad_now
                          else f"Machine sound dropped ({delta:+.0f} dB)")
            self._last_score = score

        self._bad = self._bad + 1 if bad_now else 0
        if self._bad >= confirm:
            if self.status != "stopped":
                events.append("stopped")
            status = "stopped"
        elif bad_now:
            status = "checking" if self.status != "stopped" else "stopped"
        else:
            if self.status == "stopped":
                events.append("resumed")
            status = "running"

        if status != "stopped" and self._alarm_active:
            status = "alarm"
            detail = f"Equipment alarm tone at {alarm_hz:.0f} Hz" if alarm_hz else "Equipment alarm tone"
        self.status = status
        return Evaluation(status, round(float(score), 3), detail, rate_bpm=rate_bpm,
                          alarm_hz=alarm_hz, events=events)
