"""Lightweight unittest tiering helpers (stdlib only).

Default mode runs the full offline suite. Set NATSLIVE_FAST_TESTS=1 (or true/yes)
to skip heavy real-engine / subprocess / wall-clock integration tests for rapid
local feedback (< 15s).
"""
from __future__ import annotations

import os
import unittest

_TRUTHY = frozenset({"1", "true", "yes"})


def is_fast_mode() -> bool:
    return os.environ.get("NATSLIVE_FAST_TESTS", "").strip().lower() in _TRUTHY


def slow_integration(reason: str):
    """Mark a heavy real-engine / subprocess / wall-clock integration test."""
    return unittest.skipIf(
        is_fast_mode(),
        f"slow integration (NATSLIVE_FAST_TESTS=1): {reason}",
    )
