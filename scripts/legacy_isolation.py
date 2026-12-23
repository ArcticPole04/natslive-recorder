"""Isolation guard retained from the legacy acceptance harness for offline tests.

The retired active acceptance entry is not shipped in the public tree. This
module keeps the media-root isolation contract exercised by
``tests/test_release_boundaries.py::test_legacy_acceptance_never_targets_configured_media``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "tmp" / "acceptance"


def log(msg: str):
    print(msg, flush=True)


def case_discontinuity(results: dict):
    """CLI end-to-end: a supervisor restart must force PARTIAL/2."""
    import os
    import recorder.cli as climod
    from recorder.source import StreamDescriptor

    cfg = climod.load_config(ROOT / "recorder" / "config.toml")
    media = (OUT / "revision_media").resolve()
    if media.parent != OUT.resolve() or media == climod._media_root(cfg).resolve():
        raise ValueError("UNSAFE_ACCEPTANCE_MEDIA_ROOT")
    cfg = {**cfg, "paths": {**cfg["paths"], "media_root": str(media)}}
    cfg["paths"]["work_dir"] = str(OUT / "revision_live_work")
    work_root = Path(cfg["paths"]["work_dir"])
    work_root.mkdir(parents=True, exist_ok=True)
    product_src = OUT / "a3_complete" / "attempt_000.ts"
    if not product_src.exists():
        results["revision_checks"]["discontinuity_cli"] = {"skipped": "no A3 product"}
        return

    class FakeSupervisor:
        def __init__(self, resolver, mode, sup_cfg, out_dir, task, log_dir):
            self.out = Path(out_dir)
            self.out.mkdir(parents=True, exist_ok=True)
            self.target = self.out / "attempt_000.ts"
            if self.target.exists():
                self.target.unlink()
            os.link(product_src, self.target)

        def run(self, max_runtime_s=None):
            return {
                "task": "live_123", "mode": "live", "restarts": 1, "timed_out": False,
                "seconds": 1.2,
                "attempts": [{
                    "attempt": 0, "pid": 1, "output": str(self.target), "exit_code": 1,
                    "seconds": 1.2, "started_at": "2026-12-07T00:00:00Z",
                    "ended_at": "2026-12-07T00:00:01Z", "timed_out": False,
                }],
            }

    class FakeClient:
        def resolve_live(self, episode_id, preferred="main"):
            return StreamDescriptor(url="http://127.0.0.1/local/live.m3u8", mode="live")

        def resolve_archive(self, *a, **k):
            raise RuntimeError("not used")

    import recorder.service as servicemod

    saved = (servicemod.make_tokens, servicemod.make_source, servicemod.Supervisor)
    servicemod.make_tokens = lambda _cfg: None
    servicemod.make_source = lambda _cfg, _tokens: FakeClient()
    servicemod.Supervisor = FakeSupervisor
    try:
        rc = climod.cmd_record_live(cfg, 123, "main")
    finally:
        servicemod.make_tokens, servicemod.make_source, servicemod.Supervisor = saved

    vpath = Path(cfg["paths"]["work_dir"]) / "live_123" / "verify.json"
    data = json.loads(vpath.read_text(encoding="utf-8")) if vpath.exists() else {}
    results["revision_checks"]["discontinuity_cli"] = {
        "exit_code": rc,
        "status": data.get("status"),
        "restarts": data.get("restarts"),
        "timed_out": data.get("timed_out"),
        "reasons": data.get("reasons"),
        "attempts_in_verify": len(data.get("discontinuities", {}).get("attempts", [])),
    }
    log(f"discontinuity CLI: exit={rc} status={data.get('status')} restarts={data.get('restarts')}")
