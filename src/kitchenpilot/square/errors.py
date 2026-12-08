"""Square error types.

Kept free of any HTTP dependency so the transform and backfill layers can catch
them without importing httpx — bucketing a local database should not require a
network library to be installed.
"""

from __future__ import annotations

from typing import Any


class SquareAPIError(RuntimeError):
    """Non-retryable Square API error, or retries exhausted."""

    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self.payload = payload
        errors = payload.get("errors") if isinstance(payload, dict) else None
        detail = errors or payload
        super().__init__(f"Square API returned {status_code}: {detail}")
