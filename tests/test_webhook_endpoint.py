"""End-to-end test of the webhook receiver with the database stubbed out.

Exercises the three behaviours Square's delivery model forces on us: reject bad
signatures, ack fast, and treat a redelivered event_id as a no-op.
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from kitchenpilot.adapters.webhooks import compute_signature

URL = "https://kp.test/webhooks/square"
KEY = "test_signature_key"

PAYLOAD = {
    "merchant_id": "M1",
    "type": "order.created",
    "event_id": "evt_0001",
    "created_at": "2026-08-26T18:05:00Z",
    "data": {
        "type": "order",
        "id": "O1",
        "object": {
            "order": {
                "id": "O1",
                "location_id": "L1",
                "version": 1,
                "state": "COMPLETED",
                "source": {"name": "Square Kiosk"},
                "created_at": "2026-08-26T18:05:00Z",
                "line_items": [{"quantity": "2"}],
                "net_amounts": {"total_money": {"amount": 2400, "currency": "USD"}},
            }
        },
    },
}


@pytest.fixture
def client(monkeypatch):
    import dataclasses

    import app.main as main

    # Settings is a frozen dataclass whose values live on the instance, so the
    # class attribute cannot be patched -- replace the module-level object.
    monkeypatch.setattr(
        main,
        "SETTINGS",
        dataclasses.replace(
            main.SETTINGS,
            square_notification_url=URL,
            square_webhook_signature_key=KEY,
        ),
    )

    seen: set[str] = set()
    processed: list[dict] = []

    def fake_insert(evt, payload):
        if evt["event_id"] in seen:
            return False
        seen.add(evt["event_id"])
        return True

    monkeypatch.setattr(main.db, "insert_raw_event", fake_insert)
    monkeypatch.setattr(main.db, "mark_processed", lambda eid: None)
    monkeypatch.setattr(
        main.process_events,
        "process_payload",
        lambda p: (processed.append(p), {"action": "ingested"})[1],
    )

    c = TestClient(main.app)
    c.processed = processed  # type: ignore[attr-defined]
    return c


def _post(client, payload, *, sign_with=KEY, url=URL):
    body = json.dumps(payload).encode()
    sig = compute_signature(url, body, sign_with)
    return client.post(
        "/webhooks/square",
        content=body,
        headers={
            "x-square-hmacsha256-signature": sig,
            "content-type": "application/json",
        },
    )


def test_valid_event_is_accepted_and_processed(client):
    r = _post(client, PAYLOAD)
    assert r.status_code == 200
    assert len(client.processed) == 1
    assert client.processed[0]["event_id"] == "evt_0001"


def test_bad_signature_is_rejected(client):
    r = _post(client, PAYLOAD, sign_with="wrong_key")
    assert r.status_code == 403
    assert client.processed == []


def test_signature_signed_over_wrong_url_is_rejected(client):
    """A proxy that rewrites the URL must not be able to slip events through."""
    r = _post(client, PAYLOAD, url=URL + "/")
    assert r.status_code == 403


def test_missing_signature_header_is_rejected(client):
    r = client.post("/webhooks/square", content=json.dumps(PAYLOAD).encode())
    assert r.status_code == 403


def test_redelivered_event_acks_but_does_not_double_count(client):
    """Square resends for up to 24h; a duplicate is a success, not an error."""
    assert _post(client, PAYLOAD).status_code == 200
    assert _post(client, PAYLOAD).status_code == 200
    assert len(client.processed) == 1


def test_health_endpoint(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["ok"] is True
