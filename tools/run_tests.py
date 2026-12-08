#!/usr/bin/env python3
"""Stdlib fallback test runner.

`pytest` is the supported way to run these tests:

    uv run pytest

This runner exists only for environments with no package index reachable (no
pytest wheel to install). The test files deliberately avoid fixtures and
parametrize so both runners see identical behaviour — this collects every
module-level `test_*` function in tests/ and calls it.
"""

from __future__ import annotations

import importlib
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    modules = sorted(p.stem for p in (ROOT / "tests").glob("test_*.py"))
    passed: list[str] = []
    failed: list[tuple[str, str]] = []

    for module_name in modules:
        module = importlib.import_module(f"tests.{module_name}")
        for name in sorted(dir(module)):
            if not name.startswith("test_"):
                continue
            func = getattr(module, name)
            if not callable(func):
                continue
            label = f"{module_name}::{name}"
            try:
                func()
            except Exception:  # noqa: BLE001 - a test runner reports everything
                failed.append((label, traceback.format_exc()))
                print("F", end="", flush=True)
            else:
                passed.append(label)
                print(".", end="", flush=True)

    print(f"\n\n{len(passed)} passed, {len(failed)} failed\n")
    for label, tb in failed:
        print(f"--- FAILED {label} ---\n{tb}")
    if not failed:
        for label in passed:
            print(f"  ok  {label}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
