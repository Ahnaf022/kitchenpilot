"""Thin Square HTTP client: auth, throttling, retry/backoff.

The only module that knows how to talk to Square over the wire.
"""

from __future__ import annotations

import logging
import random
import time
from typing import Any

import httpx

from kitchenpilot.config import SquareSettings
from kitchenpilot.square.errors import SquareAPIError
from kitchenpilot.square.ratelimit import TokenBucket

log = logging.getLogger(__name__)

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 6
BACKOFF_BASE = 1.0
BACKOFF_CAP = 60.0

__all__ = ["SquareAPIError", "SquareClient"]


def _backoff_delay(attempt: int, retry_after: str | None) -> float:
    """Exponential backoff with full jitter, capped.

    Square does not document a Retry-After header on 429s, but honor it if one
    shows up rather than guessing lower than the server's own advice.
    """
    if retry_after:
        try:
            return min(float(retry_after), BACKOFF_CAP)
        except ValueError:
            pass
    ceiling = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt))
    return random.uniform(0, ceiling)


class SquareClient:
    """Authenticated, throttled, retrying Square client."""

    def __init__(
        self,
        settings: SquareSettings,
        *,
        http_client: httpx.Client | None = None,
        sleep=time.sleep,
    ) -> None:
        self._settings = settings
        self._bucket = TokenBucket(settings.max_rps)
        self._sleep = sleep
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(
            base_url=settings.base_url,
            timeout=httpx.Timeout(30.0, connect=10.0),
        )

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._settings.access_token}",
            "Square-Version": self._settings.api_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """POST with throttle + retry. Returns the decoded JSON body."""
        last_error: Exception | None = None

        for attempt in range(MAX_ATTEMPTS):
            self._bucket.acquire()
            try:
                response = self._http.post(path, json=body, headers=self.headers)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt == MAX_ATTEMPTS - 1:
                    break
                delay = _backoff_delay(attempt, None)
                log.warning("transport error (%s); retrying in %.1fs", exc, delay)
                self._sleep(delay)
                continue

            if response.status_code < 400:
                return response.json()

            payload = _safe_json(response)

            if response.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS - 1:
                delay = _backoff_delay(attempt, response.headers.get("Retry-After"))
                log.warning(
                    "Square returned %s (attempt %d/%d); backing off %.1fs",
                    response.status_code, attempt + 1, MAX_ATTEMPTS, delay,
                )
                self._sleep(delay)
                last_error = SquareAPIError(response.status_code, payload)
                continue

            raise SquareAPIError(response.status_code, payload)

        if isinstance(last_error, SquareAPIError):
            raise last_error
        raise SquareAPIError(0, {"errors": [{"detail": str(last_error)}]})

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    def __enter__(self) -> SquareClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def _safe_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"errors": [{"detail": response.text[:500]}]}
