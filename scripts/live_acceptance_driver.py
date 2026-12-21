"""Controlled live admission using the production dispatcher; no directory-derived evidence."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from recorder import cli
from recorder.util import write_json_atomic
from live_window_probe import mark_tested


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("episode", help="numeric ID, GraphQL Episode GID, or explicitly auto")
    ap.add_argument("seconds", nargs="?", type=float, default=900)
    ap.add_argument("preferred", nargs="?", default="main")
    ap.add_argument("--quality", default="best")
    ap.add_argument("--config", default=ROOT / "recorder" / "config.toml")
    ap.add_argument("--manual", action="store_true", help="explicitly re-record a numeric ID or GID")
    args = ap.parse_args()
    if args.manual and args.episode == "auto":
        ap.error("--manual requires an explicit episode")
    from recorder.ledger import Busy, Monitored
    try:
        cfg = cli.load_config(args.config)
        client = cli.make_source(cfg, cli.make_tokens(cfg))
        episode = args.episode
        if episode == "auto":
            items = client.list_on_air()
            if not items:
                print("NO_WINDOW")
                return 2
            episode = items[0]["episode_id"]
        eid = cli.numeric_episode(episode)
        result = cli.record(cfg, "live", eid, args.preferred, quality=args.quality,
                            max_runtime_s=args.seconds, client=client, automatic=not args.manual)
    except Monitored as prior:
        print(json.dumps({"status": "ALREADY_MONITORED", "previous_run": prior.rid,
                          "previous_status": prior.status, "exit_code": 2}))
        return 2
    except Busy as exc:
        print(json.dumps({"status": str(exc), "exit_code": 1}))
        return 1
    except (KeyError, ValueError, TypeError, OSError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"status": "DISPATCH_FAILED", "error_type": type(exc).__name__, "exit_code": 1}))
        return 1
    report = result["verify"]
    ev = ROOT / "logs" / "live" / report["run_id"]
    write_json_atomic(ev / "timeline.json", dict(result, episode_id=eid))
    mark_tested(eid, "FAILED" if report["status"] == "FATAL" else report["status"],
                note="Production run: " + report["run_id"])
    print(json.dumps({"evidence": str(ev), "status": report["status"], "run_id": report["run_id"]}))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
