"""Structural type for "something that can POST to Square".

Depending on this instead of the concrete `SquareClient` keeps httpx out of the
import path for bucketing and testing, and lets a fake client in tests satisfy
the contract without subclassing anything.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class SupportsSquarePost(Protocol):
    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]: ...
