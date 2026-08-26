"""Thin Square Connect v2 client -- only the endpoints this project needs.

Deliberately not using the official SDK: the surface here is three endpoints,
and a small explicit client makes the pagination, rate-limit and retry
behaviour visible instead of buried. Swap it later if the surface grows.

Note on Kiosk: there is no separate Kiosk API. Kiosk orders arrive through the
ordinary Orders API and are distinguished by ``order.source.name``, which this
client preserves so channel mix can be analyzed later.
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Iterator

import httpx

from ..config import SETTINGS, Settings

log = logging.getLogger(__name__)

RETRYABLE = {429, 500, 502, 503, 504}


class SquareError(RuntimeError):
    pass


class SquareClient:
    def __init__(self, settings: Settings = SETTINGS, timeout: float = 30.0):
        if not settings.square_access_token:
            raise SquareError(
                "SQUARE_ACCESS_TOKEN is not set. Copy .env.example to .env and fill it in."
            )
        self.s = settings
        self._client = httpx.Client(
            base_url=settings.square_base_url,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {settings.square_access_token}",
                "Square-Version": settings.square_api_version,
                "Content-Type": "application/json",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- transport ------------------------------------------------------
    def _request(self, method: str, path: str, *, json: dict | None = None, max_retries: int = 6):
        delay = 1.0
        for attempt in range(max_retries + 1):
            resp = self._client.request(method, path, json=json)
            if resp.status_code in RETRYABLE and attempt < max_retries:
                # Square documents 429 on burst; honour Retry-After when present.
                wait = float(resp.headers.get("Retry-After", delay))
                log.warning(
                    "square %s %s -> %s, retry in %.1fs (attempt %d)",
                    method, path, resp.status_code, wait, attempt + 1,
                )
                time.sleep(wait)
                delay = min(delay * 2, 60.0)
                continue
            if resp.status_code >= 400:
                raise SquareError(f"{method} {path} -> {resp.status_code}: {resp.text[:500]}")
            return resp.json()
        raise SquareError(f"{method} {path} exhausted retries")

    # -- endpoints ------------------------------------------------------
    def list_locations(self) -> list[dict]:
        return self._request("GET", "/v2/locations").get("locations", [])

    def search_orders(
        self,
        location_ids: list[str],
        start_at: dt.datetime,
        end_at: dt.datetime,
        *,
        states: tuple[str, ...] = ("COMPLETED", "OPEN"),
        limit: int = 500,
        return_entries: bool = False,
    ) -> Iterator[dict]:
        """Yield orders in [start_at, end_at), paginating until the cursor clears.

        Filters and sorts on ``created_at``. Square requires the sort field to
        match the date-time filter field or the call errors outright -- and
        ``created_at`` is the right field for demand timing anyway (see
        core/buckets.py for why ``closed_at`` is the wrong choice here).
        """
        cursor: str | None = None
        while True:
            body = {
                "location_ids": location_ids,
                "limit": limit,
                "return_entries": return_entries,
                "query": {
                    "filter": {
                        "date_time_filter": {
                            "created_at": {
                                "start_at": _iso(start_at),
                                "end_at": _iso(end_at),
                            }
                        },
                        "state_filter": {"states": list(states)},
                    },
                    "sort": {"sort_field": "CREATED_AT", "sort_order": "ASC"},
                },
            }
            if cursor:
                body["cursor"] = cursor
            data = self._request("POST", "/v2/orders/search", json=body)
            for order in data.get("orders", []) or data.get("order_entries", []):
                yield order
            cursor = data.get("cursor")
            if not cursor:
                return

    def find_earliest_order_at(
        self, location_ids: list[str], *, floor: dt.datetime | None = None
    ) -> dt.datetime | None:
        """Discover the real start of history instead of assuming two years.

        Cheap: one ascending-sorted page of size 1. If the account genuinely has
        less history than the plan assumes, the backfill should shrink to fit
        rather than hammering the API for empty months.
        """
        floor = floor or dt.datetime(2015, 1, 1, tzinfo=dt.timezone.utc)
        now = dt.datetime.now(dt.timezone.utc)
        for order in self.search_orders(location_ids, floor, now, limit=1):
            ts = order.get("created_at")
            return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if ts else None
        return None

    def location_opened_at(self, location_id: str) -> dt.datetime | None:
        """A location's own created_at bounds how far order history can go."""
        for loc in self.list_locations():
            if loc.get("id") == location_id and loc.get("created_at"):
                return dt.datetime.fromisoformat(loc["created_at"].replace("Z", "+00:00"))
        return None


def _iso(t: dt.datetime) -> str:
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
