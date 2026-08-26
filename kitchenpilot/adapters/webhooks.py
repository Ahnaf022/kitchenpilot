"""Square webhook signature verification.

Square signs ``notification_url + raw_request_body`` with HMAC-SHA256 using the
subscription's signature key, and sends the base64 digest in the
``x-square-hmacsha256-signature`` header.

Three things that break this in practice, all handled here:

1. The URL must match what is registered in the Developer Console *byte for
   byte*. A proxy that rewrites http->https, adds a port, or strips a trailing
   slash will produce a valid-looking request whose signature never matches.
   ``SQUARE_NOTIFICATION_URL`` is therefore configured explicitly rather than
   reconstructed from the inbound request.

2. The body must be the raw bytes as received. Parse-then-reserialize changes
   whitespace and key order and invalidates the signature. The FastAPI handler
   reads ``await request.body()`` before touching JSON.

3. Comparison must be constant-time -- Square's own docs call out the timing
   attack explicitly.
"""
from __future__ import annotations

import base64
import hashlib
import hmac

SIGNATURE_HEADER = "x-square-hmacsha256-signature"


def compute_signature(notification_url: str, body: bytes, signature_key: str) -> str:
    mac = hmac.new(
        signature_key.encode("utf-8"),
        notification_url.encode("utf-8") + body,
        hashlib.sha256,
    )
    return base64.b64encode(mac.digest()).decode("utf-8")


def is_valid_signature(
    notification_url: str, body: bytes, signature_key: str, received_signature: str | None
) -> bool:
    if not received_signature or not signature_key or not notification_url:
        return False
    expected = compute_signature(notification_url, body, signature_key)
    return hmac.compare_digest(expected, received_signature)
