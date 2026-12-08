"""Settings loaded from the environment. No credential ever appears in source."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:  # optional convenience; the env vars work fine without it
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover - trivial fallback
    def load_dotenv(path: str = ".env") -> None:
        """Minimal .env reader so the project runs without python-dotenv."""
        env_file = Path(path)
        if not env_file.exists():
            return
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))

    load_dotenv()

SANDBOX_BASE_URL = "https://connect.squareupsandbox.com"
PRODUCTION_BASE_URL = "https://connect.squareup.com"


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or nonsensical."""


def _env(key: str, default: str | None = None) -> str | None:
    value = os.environ.get(key, default)
    if value is not None:
        value = value.strip()
    return value or None


def _env_int(key: str, default: int) -> int:
    raw = _env(key)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class SquareSettings:
    access_token: str
    environment: str
    api_version: str
    max_rps: float
    page_limit: int

    @property
    def base_url(self) -> str:
        return SANDBOX_BASE_URL if self.environment == "sandbox" else PRODUCTION_BASE_URL


@dataclass(frozen=True, slots=True)
class TenantSettings:
    tenant_id: str
    location_id: str
    location_tz: str


@dataclass(frozen=True, slots=True)
class Settings:
    square: SquareSettings
    tenant: TenantSettings
    db_path: Path


def load_settings(*, require_square_token: bool = True) -> Settings:
    """Build Settings from the environment.

    `require_square_token` is False for commands that never call Square
    (bucketing, stats, the synthetic seeder), so those run without credentials.
    """
    token = _env("SQUARE_ACCESS_TOKEN")
    if require_square_token and not token:
        raise ConfigError(
            "SQUARE_ACCESS_TOKEN is not set. Copy .env.example to .env and add your "
            "Square sandbox access token, or export it in your shell."
        )
    if token and token.startswith("REPLACE_WITH"):
        raise ConfigError(
            "SQUARE_ACCESS_TOKEN still holds the placeholder value from .env.example."
        )

    environment = (_env("SQUARE_ENV", "sandbox") or "sandbox").lower()
    if environment not in {"sandbox", "production"}:
        raise ConfigError(f"SQUARE_ENV must be 'sandbox' or 'production', got {environment!r}")

    page_limit = _env_int("SQUARE_PAGE_LIMIT", 500)
    if not 1 <= page_limit <= 1000:
        raise ConfigError(f"SQUARE_PAGE_LIMIT must be 1..1000 (Square's max), got {page_limit}")

    max_rps = float(_env("SQUARE_MAX_RPS", "8") or 8)
    if max_rps <= 0:
        raise ConfigError("SQUARE_MAX_RPS must be greater than 0")

    location_id = _env("KP_LOCATION_ID", "")
    if location_id and location_id.startswith("REPLACE_WITH"):
        location_id = ""

    return Settings(
        square=SquareSettings(
            access_token=token or "",
            environment=environment,
            api_version=_env("SQUARE_API_VERSION", "2025-01-23") or "2025-01-23",
            max_rps=max_rps,
            page_limit=page_limit,
        ),
        tenant=TenantSettings(
            tenant_id=_env("KP_TENANT_ID", "cooks-underground") or "cooks-underground",
            location_id=location_id or "",
            location_tz=_env("KP_LOCATION_TZ", "America/Denver") or "America/Denver",
        ),
        db_path=Path(_env("KP_DB_PATH", "data/kitchenpilot.duckdb") or "data/kitchenpilot.duckdb"),
    )
