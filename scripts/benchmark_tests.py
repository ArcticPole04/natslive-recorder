"""Per-test timing and Qt topLevelWidgets residual benchmark runner (stdlib only).

Runs unittest discovery with per-test wall-clock timings, Top-N slowest tests,
failure/error summaries, optional multi-round same-process repeat checks (for
detecting monotonic Qt/resource degradation), and Qt top-level widget residual
counts. Never modifies repository files.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class TimedResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.timings: list[tuple[str, float]] = []
        self._started: dict[str, float] = {}

    def startTest(self, test):
        self._started[test.id()] = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        tid = test.id()
        elapsed = time.perf_counter() - self._started.pop(tid, time.perf_counter())
        self.timings.append((tid, elapsed))
        super().stopTest(test)


class TimedRunner(unittest.TextTestRunner):
    resultclass = TimedResult


def _qt_top_level_widget_count() -> int | None:
    if "PySide6.QtWidgets" not in sys.modules:
        return None
    qt_widgets = sys.modules["PySide6.QtWidgets"]
    app = qt_widgets.QApplication.instance()
    if app is None:
        return 0
    return len(app.topLevelWidgets())


def _run_once(start_dir: Path, pattern: str, verbosity: int) -> dict:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(start_dir), pattern=pattern, top_level_dir=str(start_dir.parent))
    t0 = time.perf_counter()
    runner = TimedRunner(verbosity=verbosity, buffer=True)
    result: TimedResult = runner.run(suite)  # type: ignore[assignment]
    wall_s = time.perf_counter() - t0
    timings = sorted(result.timings, key=lambda pair: pair[1], reverse=True)
    return {
        "wall_s": round(wall_s, 3),
        "tests_run": result.testsRun,
        "skipped": len(result.skipped),
        "failures": [t.id() for t, _ in result.failures],
        "errors": [t.id() for t, _ in result.errors],
        "ok": result.wasSuccessful(),
        "qt_top_level_widgets": _qt_top_level_widget_count(),
        "timings": [(tid, round(sec, 3)) for tid, sec in timings],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark unittest suite with per-test timings.")
    parser.add_argument("--start-dir", default=str(ROOT / "tests"))
    parser.add_argument("--pattern", default="test_*.py")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--fast", action="store_true", help="Set NATSLIVE_FAST_TESTS=1 for this run")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.top < 0:
        parser.error("--top must be >= 0")
    if args.repeat < 1:
        parser.error("--repeat must be >= 1")

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("NO_PROXY", "*")
    os.environ["NATSLIVE_FAST_TESTS"] = "1" if args.fast else "0"

    start_dir = Path(args.start_dir).resolve()
    root_dir = str(start_dir.parent)
    if root_dir not in sys.path:
        sys.path.insert(0, root_dir)
    if str(start_dir) not in sys.path:
        sys.path.insert(0, str(start_dir))

    rounds: list[dict] = []
    ctx = contextlib.redirect_stdout(sys.stderr) if args.as_json else contextlib.nullcontext()
    with ctx:
        for _ in range(args.repeat):
            rounds.append(_run_once(start_dir, args.pattern, 2 if args.verbose else 0))

    summary = {
        "mode": "fast" if args.fast else "full",
        "start_dir": str(start_dir),
        "pattern": args.pattern,
        "repeat": len(rounds),
        "rounds": [
            {
                "round": idx + 1,
                "wall_s": r["wall_s"],
                "tests_run": r["tests_run"],
                "skipped": r["skipped"],
                "failures": r["failures"],
                "errors": r["errors"],
                "ok": r["ok"],
                "qt_top_level_widgets": r["qt_top_level_widgets"],
                "top_slowest": r["timings"][: args.top],
            }
            for idx, r in enumerate(rounds)
        ],
    }
    if len(rounds) >= 2 and rounds[0]["wall_s"] > 0:
        summary["degradation_ratio"] = round(rounds[-1]["wall_s"] / rounds[0]["wall_s"], 3)

    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        for r in summary["rounds"]:
            print(
                f"\n=== Round {r['round']} ({summary['mode']}) | wall={r['wall_s']:.2f}s | "
                f"run={r['tests_run']} skipped={r['skipped']} fail={len(r['failures'])} "
                f"err={len(r['errors'])} qt_widgets={r['qt_top_level_widgets']} ==="
            )
            top_k = r["top_slowest"][:10]
            if top_k:
                top_sum = sum(sec for _, sec in top_k)
                pct = (top_sum / r["wall_s"] * 100.0) if r["wall_s"] > 0 else 0.0
                print(f"Top-{len(top_k)} sum: {top_sum:.2f}s ({pct:.1f}%)")
            for tid, sec in r["top_slowest"]:
                print(f"  {sec:7.3f}s  {tid}")
            if r["failures"]:
                print("FAILURES:", r["failures"])
            if r["errors"]:
                print("ERRORS:", r["errors"])
        if "degradation_ratio" in summary:
            print(f"\nRepeat degradation ratio (last/first): {summary['degradation_ratio']:.3f}x")

    return 0 if all(r["ok"] for r in rounds) else 1


if __name__ == "__main__":
    raise SystemExit(main())
