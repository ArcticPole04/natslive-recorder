"""Manual read-only live GraphQL contract smoke probe for NATSLIVE.

NEVER run automatically in offline CI. Run manually when verifying that NATSLIVE's
upstream GraphQL allowlist queries still match this client's contract:

    python -B scripts/check_live_contract.py --data-dir .natslive-data
    python -B scripts/check_live_contract.py --data-dir .natslive-data --json

Strictly read-only with respect to `--data-dir`: the credential file is copied into
an ephemeral directory under the system temp folder before probing, so `--data-dir`
never receives lock files, token write-backs, or ACL mutations.

Exit codes:
    0 — All probed allowlisted queries returned HTTP 200 with expected schema shape.
    2 — Upstream GraphQL contract mismatch / HTTP 400 allowlist rejection detected.
    1 — Local auth/network/environment failure (inconclusive contract probe).
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from recorder.api import ApiConfig, SourceClient  # noqa: E402
from recorder.auth import DEFAULT_AUTH_FILENAME, AuthManager  # noqa: E402
from recorder.credential import CredentialError  # noqa: E402
from recorder.util import redact_error  # noqa: E402


def _has_edges_list(data: object, field: str) -> bool:
    if not isinstance(data, dict):
        return False
    conn = data.get(field)
    return isinstance(conn, dict) and isinstance(conn.get("edges"), list)


def _probe_queries(client: SourceClient) -> list[dict[str, Any]]:
    probes: tuple[tuple[str, str, dict[str, Any], str], ...] = (
        ("TopPage", SourceClient.TOPPAGE_QUERY, {}, "scheduledEpisodes"),
        (
            "ScheduledEpisodes",
            SourceClient.SCHEDULED_EPISODES_QUERY,
            {"cursor": None, "includeOnAirEpisodes": True},
            "scheduledEpisodes",
        ),
    )
    results: list[dict[str, Any]] = []
    for name, query, variables, expected_field in probes:
        status, payload = client._graphql(query, variables, return_400_payload=True)  # noqa: SLF001
        errors = payload.get("errors") if isinstance(payload, dict) else None
        data = payload.get("data") if isinstance(payload, dict) else None
        has_edges = _has_edges_list(data, expected_field)
        if status == 400:
            verdict = "contract_rejected"
        elif status != 200:
            verdict = "http_error"
        elif errors:
            verdict = "graphql_error"
        elif not has_edges:
            verdict = "schema_drift"
        else:
            verdict = "ok"
        results.append(
            {
                "probe": name,
                "status": int(status),
                "verdict": verdict,
                "has_edges": bool(has_edges),
                "error_count": len(errors) if isinstance(errors, list) else 0,
            }
        )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only manual smoke check for NATSLIVE GraphQL allowlist contract."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path(".natslive-data"),
        help="Path to NATSLIVE Recorder data directory containing auth state (never modified).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit redacted JSON report.",
    )
    args = parser.parse_args(argv)

    src_auth_file = args.data_dir / DEFAULT_AUTH_FILENAME
    if not src_auth_file.is_file():
        report = {
            "ok": False,
            "code": "AUTH_MISSING",
            "message": "No credentials found in data-dir; run manual login first.",
            "probes": [],
        }
        if args.as_json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"[SKIP/FAIL] {report['message']}")
        return 1

    # Isolate credentials in an ephemeral temp directory so --data-dir is strictly read-only.
    with tempfile.TemporaryDirectory(prefix="natslive_contract_probe_") as td:
        tmp_dir = Path(td)
        tmp_auth_file = tmp_dir / DEFAULT_AUTH_FILENAME
        shutil.copyfile(src_auth_file, tmp_auth_file)
        auth = AuthManager(tmp_dir, auth_path=tmp_auth_file)
        client = SourceClient(cfg=ApiConfig(), tokens=auth)
        try:
            probes = _probe_queries(client)
        except CredentialError as exc:
            report = {
                "ok": False,
                "code": f"AUTH_{exc.kind.name}",
                "message": redact_error(exc, limit=240),
                "probes": [],
            }
            if args.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(f"[AUTH ERROR] {report['message']}")
            return 1
        except Exception as exc:
            report = {
                "ok": False,
                "code": "NET_ERROR",
                "message": redact_error(exc, limit=240),
                "probes": [],
            }
            if args.as_json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(f"[ERROR] {report['message']}")
            return 1
        finally:
            client.close()

    contract_broken = any(
        p["verdict"] in ("contract_rejected", "schema_drift", "graphql_error") for p in probes
    )
    all_ok = all(p["verdict"] == "ok" for p in probes)
    report = {
        "ok": all_ok,
        "code": "OK" if all_ok else ("CONTRACT_MISMATCH" if contract_broken else "HTTP_ERROR"),
        "probes": probes,
    }
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for p in probes:
            print(f"  [{p['verdict'].upper()}] {p['probe']} — HTTP {p['status']}")
        print(f"Result: {report['code']}")
    if all_ok:
        return 0
    return 2 if contract_broken else 1


if __name__ == "__main__":
    raise SystemExit(main())
