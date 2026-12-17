"""Run with:  python -m pytest tests -q"""
import numpy as np

from wardpulse.machine import MachineMonitor, build_baseline
from wardpulse.speech import StreamingVAD, detect_intents

SR = 16_000
rng = np.random.default_rng(1)


def room(sec, level=0.003):
    return (rng.standard_normal(int(sec * SR)) * level).astype(np.float32)


def hum(sec, amp=0.02):
    t = np.arange(int(sec * SR)) / SR
    s = sum(a * np.sin(2 * np.pi * f * t) for f, a in [(120, 1), (240, .6), (360, .4), (1100, .3)])
    return (amp * s / np.abs(s).max()).astype(np.float32)


def beeps(sec, bpm=75, f=1000, amp=0.05):
    t = np.arange(int(sec * SR)) / SR
    s = np.zeros_like(t)
    for st in np.arange(0.2, sec, 60 / bpm):
        m = (t >= st) & (t < st + 0.12)
        s[m] = np.sin(2 * np.pi * f * t[m])
    return (amp * s).astype(np.float32)


def run(monitor, audio):
    out = []
    for end in range(6 * SR, audio.size + 1, 2 * SR):
        out.append(monitor.evaluate(audio[end - 6 * SR:end], end / SR))
    return out


def test_hum_stop_is_detected():
    m = MachineMonitor(build_baseline(room(5) + hum(5)))
    audio = room(36) + np.r_[hum(18), np.zeros(18 * SR, np.float32)]
    res = run(m, audio)
    assert all(r.status == "running" for r in res[:6])
    assert res[-1].status == "stopped"
    assert sum("stopped" in r.events for r in res) == 1


def test_beep_stop_and_resume():
    m = MachineMonitor(build_baseline(room(5) + beeps(5)))
    audio = room(40) + np.r_[beeps(16), np.zeros(12 * SR, np.float32), beeps(12)]
    events = [e for r in run(m, audio) for e in r.events]
    assert events == ["stopped", "resumed"]


def test_rhythm_change():
    m = MachineMonitor(build_baseline(room(5) + beeps(5)))
    audio = room(36) + np.r_[beeps(18), beeps(18, bpm=130)]
    assert any("rhythm" in r.events for r in run(m, audio))


def test_noise_does_not_false_alarm():
    m = MachineMonitor(build_baseline(room(5) + hum(5)))
    assert all(r.status == "running" for r in run(m, room(30) + hum(30)))


def test_intents_multilingual():
    assert detect_intents("Nurse, please help me")[0]["id"] == "help"
    assert detect_intents("mujhe pani chahiye")[0]["id"] == "water"
    assert detect_intents("مجھے پانی چاہیے")[0]["id"] == "water"
    assert detect_intents("मुझे दर्द हो रहा है")[0]["id"] == "pain"
    assert detect_intents("I can't breathe")[0]["severity"] == "critical"
    assert detect_intents("My dad is here") == []
    assert detect_intents("Thank you.") == []


def test_vad_ignores_calibrated_beeps():
    base = build_baseline(room(5) + beeps(5))
    vad = StreamingVAD()
    vad.set_machine(base.p95_power)
    audio = room(20) + beeps(20)
    utts = []
    for i in range(0, audio.size, 1600):
        utts += vad.feed(audio[i:i + 1600])
    assert utts == []
