"""Patient speech pipeline: voice activity detection -> noise cancelling -> Whisper -> intent.

* ``StreamingVAD`` cuts the live stream into short utterances. The machine's own
  sound (learned at calibration) is subtracted first, so monitor beeps do not
  count as speech.
* ``clean_speech`` removes background noise using the room noise heard just
  before the patient spoke plus the machine's fingerprint.
* ``Transcriber`` wraps faster-whisper (lazy loaded, thread safe).
* ``detect_intents`` finds calls for help in English, Roman Urdu, Urdu and Hindi script.
"""
from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from difflib import get_close_matches

import numpy as np

from .dsp import FREQS, NFFT, SR, frame_power, rms_db

log = logging.getLogger("wardpulse.speech")

# ------------------------------------------------------------------ intents
# severity: critical > urgent > normal
INTENTS = [
    {
        "id": "help", "label": "Calling for help", "severity": "critical",
        "words": ["help", "helpme", "emergency", "bachao", "bachaao", "bachaon", "madad",
                  "mmadad", "مدد", "بچاؤ", "بچاو", "मदद", "बचाओ", "बचाव"],
        "phrases": ["save me", "help me", "somebody help", "koi hai", "meri madad"],
    },
    {
        "id": "breathing", "label": "Breathing difficulty", "severity": "critical",
        "words": ["breathe", "breath", "breathing", "suffocating", "saans", "sans",
                  "سانس", "सांस", "साँस"],
        "phrases": ["can't breathe", "cannot breathe", "cant breathe", "saans nahi"],
    },
    {
        "id": "pain", "label": "In pain", "severity": "urgent",
        "words": ["pain", "painful", "hurts", "hurting", "ache", "dard", "takleef", "taklif",
                  "درد", "تکلیف", "दर्द", "तकलीफ"],
        "phrases": ["chest pain", "it hurts"],
    },
    {
        "id": "nurse", "label": "Calling the nurse", "severity": "urgent",
        "words": ["nurse", "doctor", "sister", "نرس", "ڈاکٹر", "سسٹر", "नर्स", "डॉक्टर", "सिस्टर"],
        "phrases": ["call the nurse", "call the doctor"],
    },
    {
        "id": "water", "label": "Needs water", "severity": "normal",
        "words": ["water", "thirsty", "pani", "paani", "pyaas", "pyas", "پانی", "پیاس",
                  "पानी", "प्यास"],
        "phrases": [],
    },
    {
        "id": "washroom", "label": "Washroom assistance", "severity": "normal",
        "words": ["bathroom", "toilet", "washroom", "ٹوائلٹ", "واش روم", "باتھ روم",
                  "बाथरूम", "टॉयलेट"],
        "phrases": [],
    },
]
SEVERITY_RANK = {"critical": 3, "urgent": 2, "normal": 1}

# Whisper sometimes "hears" these in silence / noise
HALLUCINATIONS = {
    "thank you", "thanks for watching", "thank you for watching", "you", "bye",
    "subscribe", "please subscribe", "thank you so much", "so", "okay", "oh",
}

_LATIN_WORD = re.compile(r"[a-z']+")


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text.lower())
    text = text.replace("\u2019", "'")
    # drop punctuation and symbols but keep letters AND combining marks (Hindi / Urdu)
    return "".join(" " if unicodedata.category(c)[0] in "PS" and c != "'" else c for c in text)


def detect_intents(transcript: str) -> list[dict]:
    """Return matched intents (most severe first), each with the words that matched."""
    text = _normalize(transcript)
    padded = f" {' '.join(text.split())} "
    tokens = _LATIN_WORD.findall(text)
    found: dict[str, dict] = {}

    for intent in INTENTS:
        hits: list[str] = []
        for phrase in intent["phrases"]:
            if f" {phrase} " in padded:
                hits.append(phrase)
        for w in intent["words"]:
            if w.isascii():
                if w in tokens:
                    hits.append(w)
            elif w in text:                         # Urdu / Hindi script: substring match
                hits.append(w)
        if not hits:
            # fuzzy match only for longer English / Roman Urdu words ("hellp", "nurrse")
            latin = [w for w in intent["words"] if w.isascii() and len(w) >= 4]
            for tok in tokens:
                if len(tok) >= 4:
                    close = get_close_matches(tok, latin, n=1, cutoff=0.85)
                    if close:
                        hits.append(f"{close[0]} (heard \u201c{tok}\u201d)")
        if hits:
            found[intent["id"]] = {
                "id": intent["id"], "label": intent["label"], "severity": intent["severity"],
                "matched": list(dict.fromkeys(hits)),
            }
    return sorted(found.values(), key=lambda i: -SEVERITY_RANK[i["severity"]])


# ---------------------------------------------------------------------- VAD
@dataclass
class Utterance:
    audio: np.ndarray
    noise: np.ndarray            # room audio heard just before the speech
    started: float               # wall clock time
    duration: float


@dataclass
class StreamingVAD:
    """Energy based VAD with an adaptive noise floor, run on 32 ms hops.

    The machine's 95th percentile spectrum is subtracted before measuring, so a
    calibrated machine (even a beeping one) does not open the gate.
    """
    machine_p95: np.ndarray | None = None
    threshold_db: float = 9.0          # how far above the noise floor speech must be
    min_level_db: float = -62.0        # absolute minimum (dBFS)
    hang_s: float = 0.8                # silence that ends an utterance
    min_speech_s: float = 0.35
    max_utt_s: float = 10.0
    pre_roll_s: float = 0.3

    hop: int = 512
    _buf: np.ndarray = field(default_factory=lambda: np.zeros(0, np.float32))
    _history: list = field(default_factory=list)      # recent hops (for pre-roll / noise)
    _floor: float | None = None
    _active: bool = False
    _utt: list = field(default_factory=list)
    _speech_hops: int = 0
    _silence_hops: int = 0
    _recent: list = field(default_factory=list)
    _band: np.ndarray = field(default_factory=lambda: (FREQS >= 300) & (FREQS <= 3400))
    last_level_db: float = -120.0
    last_floor_db: float = -120.0
    is_speech: bool = False

    def set_machine(self, p95: list[float] | None):
        self.machine_p95 = None if p95 is None else np.asarray(p95) * 2.0

    def _energy(self, window: np.ndarray) -> float:
        p = frame_power(window[None, :].astype(np.float64))[:, 0]
        if self.machine_p95 is not None:
            p = np.maximum(p - self.machine_p95, 0.0)
        return float(p[self._band].sum()) + 1e-12

    def feed(self, chunk: np.ndarray) -> list[Utterance]:
        out: list[Utterance] = []
        self._buf = np.concatenate([self._buf, chunk.astype(np.float32)])
        while self._buf.size >= NFFT:
            window = self._buf[:NFFT]
            hop = self._buf[: self.hop].copy()
            self._buf = self._buf[self.hop:]
            e = self._energy(window)
            e_db = 10 * np.log10(e)
            # adaptive floor: falls fast, rises slowly
            if self._floor is None:
                self._floor = e
            elif e < self._floor:
                self._floor = 0.8 * self._floor + 0.2 * e
            else:
                self._floor = 0.995 * self._floor + 0.005 * e
            floor_db = 10 * np.log10(self._floor)
            speech = e_db > floor_db + self.threshold_db and e_db > self.min_level_db
            self.last_level_db, self.last_floor_db = e_db, floor_db

            self._recent = (self._recent + [speech])[-5:]
            self._history = (self._history + [hop])[-int(3.0 * SR / self.hop):]

            if not self._active:
                if sum(self._recent) >= 3:
                    self._active = True
                    pre = int(self.pre_roll_s * SR / self.hop) + 3
                    self._utt = self._history[-pre:]
                    noise_hops = self._history[:-pre]
                    self._noise = (np.concatenate(noise_hops) if noise_hops
                                   else np.zeros(0, np.float32))
                    self._speech_hops = 3
                    self._silence_hops = 0
                    self._t0 = time.time() - len(self._utt) * self.hop / SR
            else:
                self._utt.append(hop)
                if speech:
                    self._speech_hops += 1
                    self._silence_hops = 0
                else:
                    self._silence_hops += 1
                dur = len(self._utt) * self.hop / SR
                if self._silence_hops * self.hop / SR >= self.hang_s or dur >= self.max_utt_s:
                    if self._speech_hops * self.hop / SR >= self.min_speech_s:
                        out.append(Utterance(np.concatenate(self._utt), self._noise, self._t0, dur))
                    self._active = False
                    self._utt = []
                    self._recent = []
            self.is_speech = self._active
        return out


# ---------------------------------------------------------- noise cancelling
def clean_speech(audio: np.ndarray, noise: np.ndarray | None = None,
                 machine_noise: np.ndarray | None = None) -> tuple[np.ndarray, float]:
    """Spectral-gating noise reduction. Returns (cleaned audio, % of noise energy removed)."""
    import noisereduce as nr

    audio = np.asarray(audio, dtype=np.float32)
    parts = [p for p in (noise, machine_noise) if p is not None and p.size >= SR // 2]
    if parts:
        ref = np.concatenate(parts).astype(np.float32)
        cleaned = nr.reduce_noise(y=audio, sr=SR, y_noise=ref, stationary=True,
                                  prop_decrease=0.9, n_std_thresh_stationary=1.5)
    else:
        cleaned = nr.reduce_noise(y=audio, sr=SR, stationary=False, prop_decrease=0.85)
    cleaned = np.asarray(cleaned, dtype=np.float32)
    before, after = rms_db(audio), rms_db(cleaned)
    removed = float(np.clip((1 - 10 ** ((after - before) / 10)) * 100, 0, 99))
    return cleaned, removed


# -------------------------------------------------------------- transcriber
class Transcriber:
    """Thread-safe, lazily loaded faster-whisper model."""

    PROMPT = ("Hospital ward. Patient speaking to the nurse, in English or Urdu: "
              "nurse, help, water, pain, madad, pani, dard.")

    def __init__(self, model_size: str = "base", language: str | None = None):
        self.model_size = model_size
        self.language = language or None
        self._model = None
        self._lock = threading.Lock()
        self.state = "idle"          # idle | loading | ready | error
        self.error: str | None = None
        self.loaded_size: str | None = None

    def load(self):
        with self._lock:
            if self._model is not None:
                return
            self.state = "loading"
            from faster_whisper import WhisperModel
            sizes = [self.model_size] + (["tiny"] if self.model_size != "tiny" else [])
            for size in sizes:
                try:
                    log.info("Loading Whisper model '%s' ...", size)
                    self._model = WhisperModel(size, device="cpu", compute_type="int8")
                    self.loaded_size = size
                    self.state = "ready"
                    log.info("Whisper '%s' ready", size)
                    return
                except Exception as exc:  # noqa: BLE001 - try the smaller model next
                    log.warning("Could not load Whisper '%s': %s", size, exc)
                    self.error = str(exc)
            self.state = "error"

    def load_async(self):
        threading.Thread(target=self.load, daemon=True, name="whisper-load").start()

    def transcribe(self, audio: np.ndarray) -> dict:
        if self._model is None:
            self.load()
        if self._model is None:
            raise RuntimeError(f"Speech model unavailable: {self.error}")
        t0 = time.time()
        with self._lock:
            segments, info = self._model.transcribe(
                np.asarray(audio, dtype=np.float32),
                language=self.language,
                beam_size=3,
                temperature=0.0,
                condition_on_previous_text=False,
                initial_prompt=self.PROMPT,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200},
            )
            kept = [s for s in segments if s.no_speech_prob < 0.6 and s.avg_logprob > -1.2]
        text = " ".join(s.text.strip() for s in kept).strip()
        if _normalize(text).strip() in HALLUCINATIONS:
            text = ""
        return {
            "text": text,
            "language": getattr(info, "language", None),
            "seconds": round(time.time() - t0, 2),
        }
