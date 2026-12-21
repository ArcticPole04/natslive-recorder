"""Offline smoke test of the dual dispatcher; no credentials, capture or persistent media."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def main() -> int:
    import dual_window_runner as runner

    targets = (1, 2)
    client = SimpleNamespace(list_on_air=lambda: [{"episode_id": str(i)} for i in targets])

    def record(cfg: dict, mode: str, eid: int, **kwargs: object) -> dict:
        if mode != "live" or not kwargs.get("automatic") or kwargs.get("client") is not client:
            raise ValueError("INVALID_DISPATCH")
        return {"verify": {"episode": eid, "status": "PARTIAL", "exit_code": 2}}

    with tempfile.TemporaryDirectory() as directory:
        args = ["dual_window_runner", "--episode-id", "1", "--episode-id", "2",
                "--evidence-root", directory, "--max-runtime", "1"]
        with (patch.object(sys, "argv", args), patch.object(runner.climod, "load_config", return_value={}),
              patch.object(runner.climod, "make_tokens", return_value=None),
              patch.object(runner.climod, "make_source", return_value=client),
              patch.object(runner.climod, "record", side_effect=record)):
            code = runner.main()
        summaries = list(Path(directory).glob("*/summary.json"))
        if code != 2 or len(summaries) != 1:
            return 1
        rows = json.loads(summaries[0].read_text(encoding="utf-8"))["results"]
        expected = [{"verify": {"episode": i, "status": "PARTIAL", "exit_code": 2}} for i in targets]
        return 0 if rows == expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
