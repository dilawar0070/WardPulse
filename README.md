# WardPulse AI

**An acoustic AI nurse-call system.** A small device next to each hospital bed listens
for two things and alerts the nurse's phone or station in seconds:

1. **The patient asking for help.** "Nurse, help", "I need water", "pani", "madad",
   "dard", "I can't breathe", in English, Roman Urdu, Urdu and Hindi script.
2. **The bedside machine going silent or alarming.** An oxygen concentrator stops humming,
   a cardiac monitor stops beeping or changes rhythm, or an equipment alarm starts.

Background ward noise is filtered out, and audio is never stored. Only short speech clips
are processed in memory.

![Nurse station](docs/nurse-station.png)

## Quick start (Windows)

1. Unzip, then double-click **`run.bat`**. The first run installs packages and downloads
   the Whisper speech model (about 150 MB, so it needs internet once).
2. Open **http://localhost:8000**, which is the **Nurse Station**.
3. Open **http://localhost:8000/bedside**, which is the **Bedside Node**. Pick a bed and press
   the microphone button.
4. On the nurse's phone (same Wi-Fi), open the address printed in the console, for example
   `http://192.168.1.20:8000`. Tap **Sound** once so alarms can play.

Manual start (any OS):

```bash
python -m venv venv
venv\Scripts\activate          # macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
python app.py
```

Run the tests with `pip install pytest` and then `python -m pytest tests -q`.

## Demo script (about 2 minutes)

1. **Calibrate.** Play a cardiac-monitor beep (or run a fan for a "hum" machine) near the
   laptop. On the bedside screen press **Learn the machine sound** and keep quiet for 5 seconds. The
   card shows the learned fingerprint, for example *Pulsed beeps · 75 beeps/min · 1000 Hz*.
2. **Patient call.** Say *"Nurse, please help me"* or *"mujhe pani chahiye"*. Within a few
   seconds the nurse station flashes red and plays an alarm, and the patient sees
   *"The nurse has been told"*.
   The patient can also press and hold the red **SOS** button on the bedside screen for 3 seconds.
3. Press **I'm on my way** on the nurse station. The bedside screen changes to *"The nurse is on the way"*.
   The response time is tracked in the KPI row.
4. **Machine failure.** Stop the beep sound. After about 5 seconds a critical
   *"Cardiac Monitor sound stopped"* alert appears. Start it again and the alert resolves itself.
5. **No microphone at the venue?** Use **Test with an audio file** (gear icon on the bedside screen), or the
   **Try a test alert** buttons after tapping a bed on the nurse station (those alerts are marked TEST).

Kiosk mode: `http://localhost:8000/bedside?bed=bed-01&autostart=1` starts listening on load
and keeps the screen awake.

## How it works

```
 Bedside browser                         Server (FastAPI)                      Nurse station / phone
 mic (browser DSP OFF) --16 kHz PCM-->  machine monitor (every 2 s)  --alert-->  live dashboard (WebSocket)
                        WebSocket       VAD -> noise cancel -> Whisper            alarm sound, vibration
                                        -> multilingual intent detection          optional Telegram push
```

* **Machine monitor** (`wardpulse/machine.py`): calibration learns the machine's tonal
  peaks, level and beep rhythm. Monitoring looks only at those frequencies and ignores frames
  where speech covers them, so a talking patient cannot hide a stopped machine. Decisions are
  debounced to avoid false alarms. It also detects new stable alarm tones (400 to 4000 Hz).
* **Speech** (`wardpulse/speech.py`): an adaptive voice-activity detector (with the
  machine's own sound subtracted) cuts utterances. Noise is removed using the room sound just
  before the patient spoke plus the machine fingerprint. Then faster-whisper transcribes and
  keywords are matched with severity levels:
  *critical* (help, can't breathe), *urgent* (pain, calling nurse), *normal* (water, washroom).
* **Safety nets**: alerts escalate if not acknowledged within 60 s, repeated calls are grouped
  (×3), and a bedside device that disconnects raises its own alert.

## Settings (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `WARDPULSE_PORT` | `8000` | Port |
| `WARDPULSE_MODEL` | `base` | Whisper size: `tiny` (fastest), `base`, `small` (most accurate). If it cannot be downloaded, `tiny` is used. |
| `WARDPULSE_LANGUAGE` | auto | Force `en`, `ur` or `hi` |
| `WARDPULSE_ESCALATE_AFTER` | `60` | Seconds before an unacknowledged alert escalates |
| `WARDPULSE_TELEGRAM_TOKEN`, `WARDPULSE_TELEGRAM_CHAT_ID` | – | Also push alerts to a Telegram chat (create a bot with @BotFather) |

Example in a Windows terminal: `set WARDPULSE_MODEL=tiny` and then `python app.py`.

## Notes

* The microphone only works on `localhost` or `https`. Run the bedside node in the browser on
  the laptop that runs the server (or on any device through an https tunnel). Nurse phones only
  need plain http.
* Data (beds, alerts, calibration clips) is saved in the `data/` folder. Delete it to reset.
* This is a hackathon prototype, not a certified medical device.

---

### Roman Urdu mein short guide

1. `run.bat` par double-click karein. Pehli baar internet chahiye (speech model download hota hai).
2. Laptop par `http://localhost:8000/bedside` kholein, bed select karein, mic button dabayein.
3. Machine ke paas device rakh kar **Learn the machine sound** dabayein aur 5 second khamosh rahein.
4. Nurse ke phone par console mein likha hua Wi-Fi address kholein aur **Sound** button ek dafa dabayein.
5. Mareez "nurse help", "pani", "madad", "dard" bolay, ya machine band ho, to nurse ko foran alert milta hai.
