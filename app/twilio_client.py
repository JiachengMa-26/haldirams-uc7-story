"""Twilio Sandbox for WhatsApp sender.

Same interface as WhatsAppClient (send_template / send_text), so the filter engine does not change.
The Sandbox cannot use custom templates, so each template is rendered as plain text and the
buttons become numbered replies (1 Working on it, 2 Resolved, 3 False alert, 4 Pause alerts 30 min,
5 Translate).
Free text is allowed because joining the Sandbox opens a 24 hour customer service window.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import threading
import time
import uuid

import httpx

log = logging.getLogger("twilio")

# reply number -> action code used by the engine
REPLY_CODES = {"1": "ACK", "2": "RES", "3": "FALSE", "4": "HOLD", "5": "TR"}
BUTTON_LABELS = {"ACK": "Working on it", "RES": "Resolved", "FALSE": "False alert", "HOLD": "Pause alerts 30 min",
                 "TR": "Translate (English, Hindi, Marathi)"}
CODE_TO_NUMBER = {v: k for k, v in REPLY_CODES.items()}


def render(name: str, p: list, button_payloads: list[str] | None) -> str:
    p = [str(x) for x in p]
    if name == "floor_alert_red":
        text = (f"\U0001F534 Red alert {p[0]}: {p[1]}\nZone: {p[2]}\nShift: {p[3]}\n"
                f"Detected at {p[4]}. Reply 1 when you are on it.")
    elif name == "floor_alert_escalation":
        text = (f"⚠️ Escalation step {p[0]}: {p[1]} in {p[2]} has had no reply "
                f"for {p[3]} minutes. Supervisor: {p[4]}. Please follow up.")
    elif name == "floor_hourly_digest":
        text = (f"\U0001F7E0 Hourly summary for {p[0]}, {p[1]}: average headcount {p[2]} of {p[3]} planned, "
                f"{p[4]} minutes below plan. Red alerts this hour: {p[5]}.")
    elif name == "floor_alert_summary":
        items = "\n".join(f"\u2022 {x}" for x in p[3].split(" ; "))
        text = (f"\U0001F5D2\ufe0f {p[0]}: {p[1]} alert(s) since {p[2]}\n{items}\n\n"
                "Critical alerts always arrive at once. Reply 1 <id> when you are on it or 2 <id> to resolve.")
    else:
        text = f"{name}: " + " | ".join(p)
    if button_payloads:
        inc = button_payloads[0].split("|", 1)[1]
        lines = [f"{CODE_TO_NUMBER[b.split('|')[0]]} {BUTTON_LABELS[b.split('|')[0]]}" for b in button_payloads]
        text += f"\n\nReply with a number (incident #{inc}):\n" + "\n".join(lines)
    return text


class TwilioClient:
    def __init__(self, account_sid: str, auth_token: str, from_number: str,
                 status_callback: str = "", dry_run: bool = False):
        self.sid = account_sid
        self.token = auth_token
        self.from_ = from_number if from_number.startswith("whatsapp:") else f"whatsapp:{from_number}"
        self.status_callback = status_callback
        self.dry_run = dry_run or not (account_sid and auth_token and from_number)
        self.url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
        self.outbox: list[dict] = []
        self._http = None if self.dry_run else httpx.Client(timeout=15, auth=(account_sid, auth_token))
        self._last_send = 0.0
        self._gap = 3.1  # the Sandbox sends at most one message every three seconds
        self._send_lock = threading.Lock()

    def _send(self, to: str, body: str) -> str:
        to_addr = f"whatsapp:+{to.lstrip('+')}"
        data = {"From": self.from_, "To": to_addr, "Body": body}
        if self.status_callback:
            data["StatusCallback"] = self.status_callback
        self.outbox.append(data)
        if self.dry_run:
            log.info("DRY RUN (twilio) -> %s\n%s", to_addr, body)
            return f"dry.{uuid.uuid4().hex[:12]}"
        with self._send_lock:
            wait = self._gap - (time.monotonic() - self._last_send)
            if wait > 0:
                time.sleep(wait)
            r = self._http.post(self.url, data=data)
            self._last_send = time.monotonic()
        if r.status_code >= 400:
            # 63015: recipient has not joined the Sandbox. 63016: outside the 24 hour window (re-send the join code)
            log.error("Twilio error %s: %s", r.status_code, r.text)
            r.raise_for_status()
        return r.json()["sid"]

    def send_template(self, to: str, name: str, body_params: list, button_payloads: list[str] | None = None) -> str:
        return self._send(to, render(name, body_params, button_payloads))

    def send_text(self, to: str, text: str) -> str:
        return self._send(to, text)


def valid_twilio_signature(auth_token: str, url: str, params: dict, signature: str | None) -> bool:
    """Twilio request validation: base64(HMAC_SHA1(token, url + sorted(key + value)))."""
    if not signature:
        return False
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return hmac.compare_digest(base64.b64encode(digest).decode(), signature)
