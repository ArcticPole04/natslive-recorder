"""Thin CLI entrypoint for NATSLIVE Recorder (delegates to `recorder.commands`)."""
from __future__ import annotations

from .commands import main

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
