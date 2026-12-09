"""FastAPI service: sensor events in, WhatsApp alerts out, button taps back in.

Run:  uvicorn app.main:app --port 8000
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi.concurrency import run_in_threadpool
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response

from .config import ROOT, load_settings
from .engine import Engine
from .store import Store
from .twilio_client import TwilioClient, valid_twilio_signature
from .whatsapp import WhatsAppClient, valid_signature

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

settings = load_settings()
store = Store(ROOT / "alerts.db")

PROVIDER = os.getenv("WA_PROVIDER", "meta").strip().lower()      # meta | twilio
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")    # your ngrok https address
TWILIO_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")

if PROVIDER == "twilio":
    wa = TwilioClient(os.getenv("TWILIO_ACCOUNT_SID", ""), TWILIO_TOKEN,
                      os.getenv("TWILIO_WHATSAPP_FROM", "+14155238886"),
                      status_callback=f"{PUBLIC_BASE_URL}/twilio/status" if PUBLIC_BASE_URL else "",
                      dry_run=settings.dry_run)
else:
    wa = WhatsAppClient(settings.phone_number_id, settings.access_token, settings.api_version, settings.dry_run)
engine = Engine(settings, store, wa)
_seen_message_ids: set[str] = set()
_stop = threading.Event()


def _ticker():
    interval = max(0.5, min(5.0, 30 / settings.time_scale))
    while not _stop.is_set():
        try:
            for r in engine.tick():
                log.info("tick: %s", r)
        except Exception:
            log.exception("tick failed")
        time.sleep(interval)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("PROVIDER=%s  DRY_RUN=%s  time_scale=%s  force_shift=%s",
             PROVIDER, wa.dry_run, settings.time_scale, settings.force_shift)
    if not settings.app_secret:
        log.warning("WA_APP_SECRET is empty: webhook signatures are NOT checked (fine for local testing only)")
    t = threading.Thread(target=_ticker, daemon=True)
    t.start()
    yield
    _stop.set()


app = FastAPI(title="Haldiram's floor alerts (UC7)", lifespan=lifespan)


@app.get("/")
def health():
    return {"ok": True, "provider": PROVIDER, "dry_run": wa.dry_run, "time_scale": settings.time_scale}


# ---------------------------------------------------------------- sensor side
@app.post("/events")
async def ingest(request: Request, x_api_key: str | None = Header(default=None)):
    if settings.ingest_api_key and x_api_key != settings.ingest_api_key:
        raise HTTPException(401, "bad X-API-Key")
    body = await request.json()
    events = body if isinstance(body, list) else [body]
    results = []
    for e in events:
        results += await run_in_threadpool(engine.ingest, e)  # engine may call the WhatsApp API
    for r in results:
        if r.get("result") in {"sent", "held_over_cap", "suppressed"}:
            log.info("event: %s", r)
    return {"results": results}


# ---------------------------------------------------------------- Meta webhook
@app.get("/webhook")
def verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == settings.verify_token:
        return Response(content=q.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(403, "verify token mismatch")


@app.post("/webhook")
async def receive(request: Request, background: BackgroundTasks,
                  x_hub_signature_256: str | None = Header(default=None)):
    raw = await request.body()
    if settings.app_secret and not valid_signature(settings.app_secret, raw, x_hub_signature_256):
        raise HTTPException(401, "bad signature")
    background.add_task(_process_webhook, json.loads(raw or b"{}"))
    return {"ok": True}  # answer fast, work in the background


def _process_webhook(body: dict):
    for entry in body.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for st in value.get("statuses", []):
                err = json.dumps(st.get("errors")) if st.get("errors") else None
                store.log_status(st.get("id"), st.get("status"), st.get("timestamp"), err)
                if err:
                    log.error("delivery failed for %s: %s", st.get("id"), err)
            for msg in value.get("messages", []):
                mid = msg.get("id")
                if mid in _seen_message_ids:
                    continue  # Meta retries; process each message once
                _seen_message_ids.add(mid)
                phone = msg.get("from", "")
                payload = None
                if msg.get("type") == "button":
                    payload = msg.get("button", {}).get("payload")
                elif msg.get("type") == "interactive":
                    payload = msg.get("interactive", {}).get("button_reply", {}).get("id")
                if payload:
                    log.info("button: %s", engine.handle_button(payload, phone))
                elif msg.get("type") == "text":
                    r = engine.handle_text(msg.get("text", {}).get("body", ""), phone)
                    if r:
                        log.info("text: %s", r)


# ---------------------------------------------------------------- Twilio Sandbox webhooks
def _twilio_phone(addr: str) -> str:
    return addr.replace("whatsapp:", "").lstrip("+")


async def _twilio_form(request: Request, path: str) -> dict:
    form = {k: str(v) for k, v in (await request.form()).items()}
    if TWILIO_TOKEN and PUBLIC_BASE_URL:
        sig = request.headers.get("X-Twilio-Signature")
        if not valid_twilio_signature(TWILIO_TOKEN, f"{PUBLIC_BASE_URL}{path}", form, sig):
            raise HTTPException(401, "bad Twilio signature")
    return form


@app.post("/twilio/inbound")
async def twilio_inbound(request: Request):
    """Twilio Console > Sandbox settings > 'When a message comes in' points here."""
    form = await _twilio_form(request, "/twilio/inbound")
    phone, body = _twilio_phone(form.get("From", "")), form.get("Body", "")
    log.info("inbound from %s: %r", phone, body)
    result = await run_in_threadpool(engine.handle_reply_text, body, phone)
    log.info("reply: %s", result)
    return Response(content="<Response></Response>", media_type="application/xml")


@app.post("/twilio/status")
async def twilio_status(request: Request):
    form = await _twilio_form(request, "/twilio/status")
    err = form.get("ErrorCode")
    store.log_status(form.get("MessageSid"), form.get("MessageStatus"), None, err)
    if err:
        log.error("Twilio delivery %s for %s: error %s", form.get("MessageStatus"), form.get("MessageSid"), err)
    return Response(status_code=204)


# ---------------------------------------------------------------- demo helpers
def _local_only(request: Request):
    """Demo helpers answer only on this computer, never through the public ngrok tunnel."""
    if request.headers.get("x-forwarded-for") or request.headers.get("ngrok-trace-id"):
        raise HTTPException(403, "dev endpoints are local only")


@app.post("/dev/digest")
def dev_digest(request: Request):
    """Send the hourly digest now, so the demo does not wait an hour."""
    _local_only(request)
    return engine.force_digest()


@app.post("/dev/summary")
def dev_summary(request: Request):
    """Send every waiting frequency summary now, so the demo does not wait a day."""
    _local_only(request)
    return engine.send_summaries_now()


@app.post("/dev/reply")
def dev_reply(body: dict):
    """Pretend a supervisor typed a reply. Only in DRY_RUN. body = {"text": "1", "phone": "1..."}"""
    if not wa.dry_run:
        raise HTTPException(403, "only available when DRY_RUN=true")
    return engine.handle_reply_text(body["text"], body["phone"])


# ---------------------------------------------------------------- dry run helper
@app.post("/dev/tap")
def dev_tap(body: dict):
    """Pretend a supervisor tapped a button. Only in DRY_RUN. body = {"payload": "ACK|1", "phone": "1..."}"""
    if not wa.dry_run:
        raise HTTPException(403, "only available when DRY_RUN=true")
    return engine.handle_button(body["payload"], body["phone"])


# ---------------------------------------------------------------- reporting
@app.post("/dev/history")
def dev_history(request: Request):
    """Load the sample week of Zone 2 history (past fixes and supervisor responses to review)."""
    _local_only(request)
    from .demo_history import seed
    return seed(store, engine.clock())


@app.post("/dev/review")
def dev_review(request: Request):
    """Send the weekly review to the plant manager now (the learning loop, demo helper)."""
    _local_only(request)
    phone = settings.phone_for_role("plant_manager")
    if not phone:
        raise HTTPException(400, "no plant_manager phone in contacts.yaml")
    return engine.send_review(phone)


@app.get("/metrics")
def metrics():
    return store.metrics(settings.time_scale)


@app.get("/incidents")
def incidents(limit: int = 50):
    rows = store._all("SELECT * FROM incidents ORDER BY id DESC LIMIT ?", (limit,))
    return [dict(r) for r in rows]
