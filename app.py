"""WardPulse AI - start the server.

    python app.py                 (then open http://localhost:8000)

Options (environment variables):
    WARDPULSE_PORT=8000           port to listen on
    WARDPULSE_MODEL=base          Whisper size: tiny | base | small
    WARDPULSE_LANGUAGE=           force a language (en, ur, hi); empty = auto
    WARDPULSE_TELEGRAM_TOKEN / WARDPULSE_TELEGRAM_CHAT_ID   optional phone push
"""
import logging
import os
import socket

import uvicorn


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")
    port = int(os.environ.get("WARDPULSE_PORT", "8000"))
    print("\n  WardPulse AI is starting")
    print(f"  Nurse station : http://localhost:{port}")
    print(f"  Bedside node  : http://localhost:{port}/bedside")
    print(f"  On your Wi-Fi : http://{lan_ip()}:{port}   (open this on the nurse's phone)\n")
    uvicorn.run("wardpulse.server:app", host="0.0.0.0", port=port, log_level="warning")
