"""Central config. Everything env-overridable; nothing secret hardcoded."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(key: str, default: str | None = None) -> str | None:
    v = os.environ.get(key, default)
    return v.strip() if isinstance(v, str) else v


@dataclass(frozen=True)
class Settings:
    # --- Square ---------------------------------------------------------
    square_env: str = field(default_factory=lambda: _env("SQUARE_ENV", "sandbox"))
    square_access_token: str | None = field(default_factory=lambda: _env("SQUARE_ACCESS_TOKEN"))
    square_location_id: str | None = field(default_factory=lambda: _env("SQUARE_LOCATION_ID"))
    square_webhook_signature_key: str | None = field(
        default_factory=lambda: _env("SQUARE_WEBHOOK_SIGNATURE_KEY")
    )
    # Must match the URL registered in the Square Developer Console EXACTLY
    # (scheme, host, path, no trailing slash drift) or every signature fails.
    square_notification_url: str | None = field(
        default_factory=lambda: _env("SQUARE_NOTIFICATION_URL")
    )
    square_api_version: str = field(default_factory=lambda: _env("SQUARE_API_VERSION", "2025-01-23"))

    # --- Data layer -----------------------------------------------------
    database_url: str | None = field(default_factory=lambda: _env("DATABASE_URL"))

    # --- Modeling -------------------------------------------------------
    timezone: str = field(default_factory=lambda: _env("KP_TIMEZONE", "America/Denver"))
    bucket_minutes: int = field(default_factory=lambda: int(_env("KP_BUCKET_MINUTES", "30")))
    # Recent-trend window, in weeks. Spec said 2-4; 3 is the middle and is
    # enough same-weekday samples to median without chasing one odd week.
    trend_weeks: int = field(default_factory=lambda: int(_env("KP_TREND_WEEKS", "3")))
    # A bucket is only counted as "open" if this fraction of same-weekday,
    # same-time-of-day observations in history had at least one ticket.
    open_hours_threshold: float = field(
        default_factory=lambda: float(_env("KP_OPEN_HOURS_THRESHOLD", "0.25"))
    )
    # Guard rails so one catering blowout or one dead week can't swing a forecast.
    trend_clip_low: float = field(default_factory=lambda: float(_env("KP_TREND_CLIP_LOW", "0.6")))
    trend_clip_high: float = field(default_factory=lambda: float(_env("KP_TREND_CLIP_HIGH", "1.6")))
    # How much of today's observed over/under-performance carries into the rest
    # of today. 0 = off, which is the correct default until `tune-intraday`
    # proves otherwise on real history. See core/intraday.py.
    intraday_weight: float = field(
        default_factory=lambda: float(_env("KP_INTRADAY_WEIGHT", "0"))
    )

    @property
    def square_base_url(self) -> str:
        return (
            "https://connect.squareupsandbox.com"
            if self.square_env == "sandbox"
            else "https://connect.squareup.com"
        )


SETTINGS = Settings()
