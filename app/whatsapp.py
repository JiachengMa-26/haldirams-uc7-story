"""Thin WhatsApp Cloud API client. DRY_RUN prints instead of sending."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid

import httpx

log = logging.getLogger("whatsapp")


class WhatsAppClient:
    def __init__(self, phone_number_id: str, access_token: str, api_version: str = "v23.0",
                 dry_run: bool = True, language: str = "en"):
        self.url = f"https://graph.facebook.com/{api_version}/{phone_number_id}/messages"
        self.token = access_token
        self.dry_run = dry_run or not (phone_number_id and access_token)
        self.language = language
        self.outbox: list[dict] = []  # every payload, handy for tests and the demo log
        self._http = None if self.dry_run else httpx.Client(timeout=15)

    def _post(self, payload: dict) -> str:
        self.outbox.append(payload)
        if self.dry_run:
            wamid = f"dry.{uuid.uuid4().hex[:12]}"
            log.info("DRY RUN -> %s\n%s", payload.get("to"), json.dumps(payload, ensure_ascii=False, indent=2))
            return wamid
        r = self._http.post(self.url, json=payload, headers={"Authorization": f"Bearer {self.token}"})
        if r.status_code >= 400:
            # Common codes: 131030 recipient not allow listed, 190 token expired,
            # 132001 template missing or not approved, 131047 outside the 24 hour window
            log.error("WhatsApp API error %s: %s", r.status_code, r.text)
            r.raise_for_status()
        return r.json()["messages"][0]["id"]

    def send_template(self, to: str, name: str, body_params: list[str],
                      button_payloads: list[str] | None = None) -> str:
        components = [{"type": "body",
                       "parameters": [{"type": "text", "text": str(p)} for p in body_params]}]
        for i, payload in enumerate(button_payloads or []):
            components.append({"type": "button", "sub_type": "quick_reply", "index": str(i),
                               "parameters": [{"type": "payload", "payload": payload}]})
        return self._post({
            "messaging_product": "whatsapp",
            "to": to,
            "type": "template",
            "template": {"name": name, "language": {"code": self.language}, "components": components},
        })

    def send_text(self, to: str, text: str) -> str:
        """Free form text. Only delivered inside the 24 hour window (the user messaged or tapped recently)."""
        return self._post({"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}})


def valid_signature(app_secret: str, raw_body: bytes, header: str | None) -> bool:
    """Checks Meta's X-Hub-Signature-256 header: 'sha256=' + HMAC_SHA256(app_secret, raw body)."""
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))
