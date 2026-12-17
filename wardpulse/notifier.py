"""Optional push to the nurse's phone through a Telegram bot.

Set two environment variables (see README) and every new / escalated alert is
also sent as a Telegram message. Without them this module does nothing.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request

log = logging.getLogger("wardpulse.notify")

ICON = {"critical": "\U0001F6A8", "urgent": "\u26A0\uFE0F", "normal": "\U0001F514"}


class Notifier:
    def __init__(self):
        self.token = os.environ.get("WARDPULSE_TELEGRAM_TOKEN", "").strip()
        self.chat_id = os.environ.get("WARDPULSE_TELEGRAM_CHAT_ID", "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.chat_id)

    def send_alert(self, alert: dict, escalated: bool = False):
        if not self.enabled:
            return
        head = "ESCALATED - not yet acknowledged\n" if escalated else ""
        text = (f"{ICON.get(alert['severity'], '')} {head}{alert['title']}\n"
                f"{alert['ward']} \u00b7 {alert['bed']} \u00b7 {alert['patient'] or 'Unassigned'}\n"
                f"{alert['detail']}")
        if alert.get("transcript"):
            text += f"\nPatient said: \u201c{alert['transcript']}\u201d"
        threading.Thread(target=self._post, args=(text,), daemon=True).start()

    def _post(self, text: str):
        try:
            body = json.dumps({"chat_id": self.chat_id, "text": text}).encode()
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{self.token}/sendMessage", data=body,
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=8).read()
        except Exception as exc:  # noqa: BLE001 - never break monitoring for a push failure
            log.warning("Telegram push failed: %s", exc)
