"""FastAPI service: webhook receiver + prediction endpoints.

Webhook contract, per Square's documented behaviour:
  * verify the HMAC signature over the RAW body before parsing anything
  * acknowledge with 2xx fast -- Square gives ~10s before it counts a timeout
    and starts a 24-hour retry schedule
  * do the real work in a background task
  * dedupe on event_id, because redelivery is normal, not exceptional
"""
from __future__ import annotations

import json
import logging

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response

from kitchenpilot.adapters import db
from kitchenpilot.adapters.normalize import extract_event
from kitchenpilot.adapters.webhooks import SIGNATURE_HEADER, is_valid_signature
from kitchenpilot.config import SETTINGS
from kitchenpilot.jobs import predict as predict_job
from kitchenpilot.jobs import process_events

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("kitchenpilot")

app = FastAPI(title="KitchenPilot", version="0.1.0")


@app.get("/health")
def health():
    return {
        "ok": True,
        "square_env": SETTINGS.square_env,
        "bucket_minutes": SETTINGS.bucket_minutes,
        "timezone": SETTINGS.timezone,
        "webhook_configured": bool(
            SETTINGS.square_webhook_signature_key and SETTINGS.square_notification_url
        ),
    }


@app.post("/webhooks/square")
async def square_webhook(request: Request, background: BackgroundTasks):
    # RAW bytes. Parsing and re-serializing changes whitespace/key order and
    # breaks the signature every time.
    body = await request.body()
    signature = request.headers.get(SIGNATURE_HEADER)

    if not is_valid_signature(
        SETTINGS.square_notification_url or "",
        body,
        SETTINGS.square_webhook_signature_key or "",
        signature,
    ):
        log.warning("rejected webhook with bad signature")
        raise HTTPException(status_code=403, detail="invalid signature")

    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="malformed json")

    evt = extract_event(payload)
    if not evt.get("event_id"):
        raise HTTPException(status_code=400, detail="missing event_id")

    is_new = db.insert_raw_event(evt, payload)
    if is_new:
        background.add_task(_handle, evt["event_id"], payload)
    else:
        log.info("duplicate event %s ignored", evt["event_id"])

    # Ack immediately either way. A duplicate is a success, not an error.
    return Response(status_code=200, content='{"ok":true}', media_type="application/json")


def _handle(event_id: str, payload: dict) -> None:
    try:
        process_events.process_payload(payload)
        db.mark_processed(event_id)
    except Exception:
        log.exception("event %s failed; left unprocessed for drain()", event_id)


@app.get("/predictions")
def predictions(location_id: str | None = None, horizon_days: int = 2):
    df = predict_job.run(location_id, horizon_days=horizon_days, persist=True)
    if df.empty:
        return {"predictions": []}
    df = df[df["model_name"] == "seasonal_blend"]
    df = df[df["is_open"]] if "is_open" in df else df
    return {
        "predictions": [
            {
                "bucket_start": r.bucket_start.isoformat(),
                "tickets": round(float(r.yhat_tickets), 1),
                "lo": round(float(r.yhat_lo), 1),
                "hi": round(float(r.yhat_hi), 1),
            }
            for r in df.itertuples(index=False)
        ]
    }


@app.post("/admin/drain")
def drain():
    return {"processed": process_events.drain()}


@app.post("/admin/reconcile")
def reconcile(location_id: str | None = None, hours: int = 24):
    return {"orders_refreshed": process_events.reconcile(location_id, hours)}
