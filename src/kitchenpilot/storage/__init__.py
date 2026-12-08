"""Storage layer. `base.OrderStore` is the seam a Postgres backend slots into.

Backends are imported lazily so that a missing driver for one engine never
breaks the other.
"""

from __future__ import annotations

import logging
from pathlib import Path

from kitchenpilot.storage.base import OrderStore

log = logging.getLogger(__name__)

__all__ = ["OrderStore", "open_store", "available_backends"]

_DUCKDB_SUFFIXES = {".duckdb", ".ddb"}
_SQLITE_SUFFIXES = {".sqlite", ".sqlite3", ".db"}


def available_backends() -> list[str]:
    """Which backends can actually be constructed in this environment."""
    backends = ["sqlite"]  # stdlib, always present
    try:
        import duckdb  # noqa: F401

        backends.insert(0, "duckdb")
    except ImportError:
        pass
    return backends


def open_store(db_path: str | Path = ":memory:", backend: str | None = None) -> OrderStore:
    """Open a store. `backend` of None infers from the file suffix, then falls
    back to DuckDB when its driver is installed and SQLite otherwise."""
    if backend is None:
        suffix = Path(str(db_path)).suffix.lower()
        if suffix in _SQLITE_SUFFIXES:
            backend = "sqlite"
        elif suffix in _DUCKDB_SUFFIXES:
            backend = "duckdb"
        else:
            backend = available_backends()[0]

    if backend == "duckdb":
        try:
            from kitchenpilot.storage.duckdb_store import DuckDBOrderStore
        except ImportError as exc:
            raise ImportError(
                "DuckDB backend requested but the duckdb package is not installed. "
                "Install it with `uv pip install duckdb`, or pass backend='sqlite'."
            ) from exc
        return DuckDBOrderStore(db_path)

    if backend == "sqlite":
        from kitchenpilot.storage.sqlite_store import SQLiteOrderStore

        return SQLiteOrderStore(db_path)

    raise ValueError(f"unknown backend {backend!r}; expected 'duckdb' or 'sqlite'")
