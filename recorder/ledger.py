"""SQLite is authoritative. The JSON reports are repairable, per-run projections."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import uuid
from contextlib import contextmanager
from pathlib import Path

from .naming import ensure_within
from .util import FileLock, clean_transient, sha256_file, utc_stamp, write_json_atomic


class Busy(RuntimeError):
    pass


class Monitored(Busy):
    def __init__(self, rid, status, started=None, changed=None):
        super().__init__("ALREADY_MONITORED")
        self.rid = rid
        self.status = status
        self.started = started
        self.changed = changed


def _monitor_retryable(state, report):
    """Only a FATAL run without any product may be retried once automatically."""
    if state != "FATAL":
        return False
    if not report:
        return True
    try:
        body = json.loads(report)
    except (TypeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    if body.get("product"):
        return False
    return not any(isinstance(c, dict) and c.get("product") for c in (body.get("candidates") or []))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def target_key(episode, mode, camera, quality):
    import hashlib
    return hashlib.sha256(canonical([str(episode), mode, camera, quality]).encode()).hexdigest()


def matches(path, report):
    return (path.is_file() and not path.is_symlink() and path.stat().st_size == report["product_bytes"]
            and sha256_file(path) == report["product_sha256"])


_REQUIRED_SCHEMA = frozenset({
    ("table", "runs"),
    ("table", "monitored"),
    ("table", "monitor_retry"),
    ("table", "attempts"),
    ("table", "artifacts"),
    ("index", "single_active"),
    ("index", "results"),
})


class Ledger:
    def __init__(self, root):
        # Create before resolving: on Windows concurrent first creation could otherwise
        # mix 8.3-short/actual-case paths for a missing root and make ensure_within fail.
        Path(root).mkdir(parents=True, exist_ok=True)
        self.root = Path(root).resolve()
        self.base = ensure_within(self.root, self.root / ".natslive")
        self.base.mkdir(exist_ok=True)
        self.db = self.base / "recorder.sqlite"
        if not self._schema_ready():
            with FileLock(self.base / ".schema.lock", timeout=15.0):
                if not self._schema_ready():
                    with self.connection() as db:
                        db.executescript("""
                        CREATE TABLE IF NOT EXISTS runs(
                            run_id TEXT PRIMARY KEY, target TEXT NOT NULL, mode TEXT NOT NULL,
                            request TEXT NOT NULL, started TEXT NOT NULL, state TEXT NOT NULL,
                            report TEXT, changed TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1
                        );
                        CREATE UNIQUE INDEX IF NOT EXISTS single_active ON runs(target)
                            WHERE state IN ('RUNNING','PUBLISHING');
                        CREATE INDEX IF NOT EXISTS results ON runs(target,state);
                        CREATE TABLE IF NOT EXISTS monitored(
                            target TEXT PRIMARY KEY, first_run TEXT NOT NULL REFERENCES runs(run_id)
                        );
                        CREATE TABLE IF NOT EXISTS monitor_retry(
                            target TEXT PRIMARY KEY, attempts INTEGER NOT NULL,
                            last_run TEXT NOT NULL REFERENCES runs(run_id)
                        );
                        CREATE TABLE IF NOT EXISTS attempts(
                            run_id TEXT NOT NULL REFERENCES runs(run_id), ordinal INTEGER NOT NULL,
                            details TEXT NOT NULL, PRIMARY KEY(run_id, ordinal)
                        );
                        CREATE TABLE IF NOT EXISTS artifacts(
                            run_id TEXT NOT NULL REFERENCES runs(run_id), ordinal INTEGER NOT NULL,
                            path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
                            PRIMARY KEY(run_id, ordinal)
                        );
                        """)

    def _schema_ready(self) -> bool:
        if not self.db.is_file():
            return False
        try:
            conn = sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True, timeout=5)
            try:
                found = {
                    (row[0], row[1])
                    for row in conn.execute("SELECT type, name FROM sqlite_master")
                }
            finally:
                conn.close()
            return _REQUIRED_SCHEMA.issubset(found)
        except sqlite3.Error:
            return False

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.db, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    def paths(self, rid):
        if uuid.UUID(hex=rid).hex != rid:
            raise ValueError("INVALID_RUN")
        work = self.root / "runs" / rid
        final = self.root / "verified" / (rid + ".ts")
        if any(ensure_within(self.root, path) != path for path in (work, final)):
            raise ValueError("ALIASED_RUN_PATH")
        return work, final

    def _lock(self, key):
        return FileLock(self.base / (key + ".lock"), timeout=0)

    @contextmanager
    def lease(self, request, limit, *, automatic=False):
        """File locks die with the owner. SQLite serializes admission across CLI processes."""
        if type(limit) is not int or not 1 <= limit <= 32:
            raise ValueError("INVALID_CONCURRENCY")
        self.reconcile()
        key = target_key(**request)
        lock = self._lock(key)
        try:
            lock.__enter__()
        except TimeoutError:
            raise Busy("TARGET_BUSY") from None
        try:
            self._recover_target(key)
            rid = uuid.uuid4().hex
            work, _ = self.paths(rid)
            with self.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                prior = None
                if automatic:
                    prior = db.execute("SELECT first_run FROM monitored WHERE target=?", (key,)).fetchone()
                    if prior:
                        latest = db.execute(
                            "SELECT m.attempts AS attempts, r.run_id AS run_id, r.state AS state, "
                            "r.started AS started, r.changed AS changed, r.report AS report "
                            "FROM monitor_retry m JOIN runs r ON m.last_run=r.run_id WHERE m.target=?",
                            (key,)).fetchone()
                        if latest is None:  # legacy DB: monitored existed before monitor_retry
                            latest = db.execute(
                                "SELECT 1 AS attempts, run_id, state, started, changed, report "
                                "FROM runs WHERE run_id=?", (prior["first_run"],)).fetchone()
                        if latest is None or not (latest["attempts"] == 1 and
                                                  _monitor_retryable(latest["state"], latest["report"])):
                            if latest is not None:
                                raise Monitored(latest["run_id"], latest["state"],
                                                latest["started"], latest["changed"])
                            raise Monitored(prior["first_run"], "UNKNOWN", None, None)
                if db.execute("SELECT COUNT(*) FROM runs WHERE state='RUNNING'").fetchone()[0] >= limit:
                    raise Busy("CAPACITY_BUSY")
                now = utc_stamp()
                db.execute("INSERT INTO runs(run_id,target,mode,request,started,state,changed) "
                           "VALUES(?,?,?,?,?,'RUNNING',?)", (rid, key, request["mode"], canonical(request), now, now))
                if automatic:
                    if prior:
                        db.execute("INSERT INTO monitor_retry(target,attempts,last_run) VALUES(?,2,?) "
                                   "ON CONFLICT(target) DO UPDATE SET attempts=2, last_run=excluded.last_run",
                                   (key, rid))
                    else:
                        db.execute("INSERT INTO monitored VALUES(?,?)", (key, rid))
                        db.execute("INSERT OR REPLACE INTO monitor_retry(target,attempts,last_run) VALUES(?,1,?)",
                                   (key, rid))
                work.mkdir(parents=True, exist_ok=False)
            try:
                yield rid, work
            finally:
                with self.connection() as db:
                    if db.execute("SELECT state FROM runs WHERE run_id=?", (rid,)).fetchone()[0] == "RUNNING":
                        self._interrupt(db, rid)
        finally:
            lock.__exit__(None, None, None)

    def note(self, rid, item):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT state FROM runs WHERE run_id=?", (rid,)).fetchone()[0] != "RUNNING":
                raise RuntimeError("STALE_ATTEMPT")
            db.execute("INSERT INTO attempts VALUES(?,?,?) ON CONFLICT(run_id,ordinal) "
                       "DO UPDATE SET details=excluded.details", (rid, item["attempt"], canonical(item)))
            if item.get("sha256"):
                db.execute("INSERT INTO artifacts VALUES(?,?,?,?,?)", (rid, item["attempt"], item["output"],
                                                                      item["sha256"], item["bytes"]))

    def _update(self, db, rid, expected, state, report):
        count = db.execute("UPDATE runs SET state=?,report=?,changed=?,dirty=1 WHERE run_id=? AND state=?",
                           (state, canonical(report), utc_stamp(), rid, expected)).rowcount
        if count != 1:
            raise RuntimeError("STALE_STATE")

    def _interrupt(self, db, rid):
        attempts = [json.loads(r[0]) for r in db.execute(
            "SELECT details FROM attempts WHERE run_id=? ORDER BY ordinal", (rid,))]
        self._update(db, rid, "RUNNING", "INTERRUPTED",
                     {"status": "INTERRUPTED", "exit_code": 1, "attempts": attempts,
                      "run_id": rid, "reasons": ["OWNER_EXITED"], "coverage": "UNKNOWN"})

    def _archive_matches(self, rid: str, report: dict) -> bool:
        work, final = self.paths(rid)
        raw = work / "a000" / "capture.ts"
        if (not isinstance(report, dict) or report.get("run_id") != rid
                or report.get("status") not in ("PUBLISHING", "VERIFIED")
                or not isinstance(report.get("product_sha256"), str)
                or type(report.get("product_bytes")) is not int or report["product_bytes"] <= 0):
            raise ValueError("INVALID_ARCHIVE_REPORT")
        if report["status"] == "VERIFIED" and report.get("product") != str(final):
            return False
        return matches(final, report) and not (raw.exists() and final.samefile(raw))

    @staticmethod
    def _reuse_origin(db: sqlite3.Connection, rid: str, report: dict) -> dict | None:
        row = db.execute(
            "SELECT origin.report FROM runs AS reuse JOIN runs AS origin "
            "ON origin.target=reuse.target AND origin.run_id=? "
            "WHERE reuse.run_id=? AND reuse.mode='vod' AND origin.mode='vod' "
            "AND origin.state='VERIFIED'", (report.get("reused_run"), rid),
        ).fetchone()
        if not row:
            return None
        origin = json.loads(row[0])
        if (report.get("exit_code") != 0 or report.get("reasons")
                or not origin.get("plan_sha256")
                or report.get("plan_sha256", origin["plan_sha256"]) != origin["plan_sha256"]
                or report.get("product") != origin["product"]
                or report.get("product_sha256") != origin["product_sha256"]):
            return None
        return origin

    def previous(self, request, plan_sha):
        if request["mode"] != "vod" or not plan_sha:
            return None
        with self.connection() as db:
            rows = db.execute("SELECT run_id,report FROM runs WHERE target=? AND state='VERIFIED' ORDER BY rowid DESC",
                              (target_key(**request),)).fetchall()
        for rid, body in rows:
            report = json.loads(body)
            if report.get("plan_sha256") != plan_sha:
                continue
            if self._archive_matches(rid, report):
                self.export(rid)
                return report
            self._lost(rid, report, "VERIFIED")
        return None

    def _invalidate_reuse(self, db: sqlite3.Connection, rid: str, receipt: dict) -> None:
        invalid = dict(receipt, status="LOST", exit_code=1, coverage="UNKNOWN",
                       reasons=["REUSED_ARCHIVE_LOST"])
        self._update(db, rid, "ALREADY_COMPLETE", "LOST", invalid)

    def _lost(self, rid, report, expected):
        report = dict(report, status="LOST", exit_code=1, coverage="UNKNOWN",
                      reasons=["PUBLISHED_FILE_MISSING_OR_CHANGED"])
        changed = [rid]
        with self.connection() as db:
            self._update(db, rid, expected, "LOST", report)
            # Invalidate dependent receipts before any export can fail.
            if expected == "VERIFIED":
                rows = db.execute(
                    "SELECT run_id,report FROM runs WHERE state='ALREADY_COMPLETE' "
                    "AND target=(SELECT target FROM runs WHERE run_id=?)", (rid,),
                ).fetchall()
                for alias, body in rows:
                    receipt = json.loads(body)
                    if receipt.get("reused_run") == rid:
                        self._invalidate_reuse(db, alias, receipt)
                        changed.append(alias)
        for changed_rid in changed:
            self.export(changed_rid)
        return report

    def finish(self, rid, report):
        state = report["status"]
        if state not in {"FATAL", "PARTIAL", "UNKNOWN", "VERIFIED", "ALREADY_COMPLETE"}:
            raise ValueError("INVALID_VERDICT")
        report = dict(report, run_id=rid)
        with self.connection() as db:
            if state == "ALREADY_COMPLETE":
                original = self._reuse_origin(db, rid, report)
                if not original or not report.get("plan_sha256") or not self._archive_matches(report["reused_run"], original):
                    raise ValueError("UNBOUND_REUSE")
            if state == "VERIFIED":
                if not (report["coverage"] == "COMPLETE" and report["decode"] == "PASS"
                        and report["exit_code"] == 0 and not report["reasons"]):
                    raise ValueError("INCOMPLETE_EVIDENCE")
                records = db.execute("SELECT path,sha256,size FROM artifacts WHERE run_id=?", (rid,)).fetchall()
                if len(records) != 1 or tuple(records[0]) != (report["product"], report["product_sha256"],
                                                               report["product_bytes"]):
                    raise ValueError("ARTIFACT_MISMATCH")
                state = "PUBLISHING"
                report = dict(report, raw_product=report["product"], status=state, exit_code=2)
            self._update(db, rid, "RUNNING", state, report)
        if state == "PUBLISHING":
            return self._publish(rid, report)
        self.export(rid)
        return report

    def _publish(self, rid, report):
        work, final = self.paths(rid)
        raw = ensure_within(work, report["raw_product"])
        if raw != work / "a000" / "capture.ts" or not matches(raw, report):
            return self._lost(rid, report, "PUBLISHING")
        final.parent.mkdir(parents=True, exist_ok=True)
        # A deterministic path inside our exclusively-created run allows recovery
        # to clean only this run's interrupted copy, not other recordings.
        stage = work / "publish.part"
        if stage.is_symlink():
            raise ValueError("ALIASED_STAGE")
        stage.unlink(missing_ok=True)
        if not final.exists():
            # Exclusive staging + no-clobber hard-link: never replace a previous archive.
            # Both directories must be on one local volume. Never link the raw file.
            try:
                with raw.open("rb") as src, stage.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                    dst.flush()
                    os.fsync(dst.fileno())
                if not matches(stage, report):
                    return self._lost(rid, report, "PUBLISHING")
                os.link(stage, final)
            finally:
                stage.unlink(missing_ok=True)
        if not self._archive_matches(rid, report):
            return self._lost(rid, report, "PUBLISHING")
        report = dict(report, status="VERIFIED", exit_code=0, product=str(final))
        with self.connection() as db:
            self._update(db, rid, "PUBLISHING", "VERIFIED", report)
        self.export(rid)
        return report

    def export(self, rid):
        with self.connection() as db:
            row = db.execute("SELECT state,report,request FROM runs WHERE run_id=?", (rid,)).fetchone()
            if not row or row["state"] in {"RUNNING", "PUBLISHING"}:
                return
            work, _ = self.paths(rid)
            data = dict(json.loads(row["report"]), request=json.loads(row["request"]),
                        canonical="verify.json", schema_version=1)
            write_json_atomic(work / "manifest.json", dict(data, alias_of="verify.json"))
            write_json_atomic(work / "verify.json", data)
            write_json_atomic(work / "index.jsonl", dict(data, alias_of="verify.json"), compact=True)
            db.execute("UPDATE runs SET dirty=0 WHERE run_id=? AND state=?", (rid, row["state"]))

    def _recover_target(self, target, full=False):
        with self.connection() as db:
            rows = db.execute("SELECT run_id,state,report FROM runs WHERE target=? AND "
                              "(dirty=1 OR ? OR state IN ('RUNNING','PUBLISHING'))", (target, full)).fetchall()
        for rid, state, body in rows:
            if state == "RUNNING":
                with self.connection() as db:
                    self._interrupt(db, rid)
                state = "INTERRUPTED"
            if state == "INTERRUPTED":
                with self.connection() as db:
                    ordinals = [r[0] for r in db.execute("SELECT ordinal FROM attempts WHERE run_id=?", (rid,))]
                for ordinal in ordinals:
                    clean_transient(self.paths(rid)[0] / f"a{ordinal:03d}")
            elif state == "PUBLISHING":
                self._publish(rid, json.loads(body))
                continue
            elif state == "VERIFIED" and not self._archive_matches(rid, json.loads(body)):
                self._lost(rid, json.loads(body), state)
                continue
            elif state == "ALREADY_COMPLETE":
                # Re-read: a preceding origin check may already have revoked this row.
                with self.connection() as db:
                    current = db.execute("SELECT report FROM runs WHERE run_id=? AND state='ALREADY_COMPLETE'",
                                         (rid,)).fetchone()
                    if current:
                        receipt = json.loads(current[0])
                        if not self._reuse_origin(db, rid, receipt):
                            self._invalidate_reuse(db, rid, receipt)
            self.export(rid)

    def reconcile(self, full=False):
        with self.connection() as db:
            targets = db.execute("SELECT DISTINCT target FROM runs WHERE dirty=1 OR ? OR state IN ('RUNNING','PUBLISHING')",
                                 (full,)).fetchall()
        busy, faults = [], []
        for (target,) in targets:
            lock = self._lock(target)
            try:
                lock.__enter__()
            except TimeoutError:
                busy.append(target)
                continue
            try:
                self._recover_target(target, full)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as exc:
                # Malformed persisted reports and blocked exports are target-local faults.
                faults.append({"target": target, "error": type(exc).__name__})
            finally:
                lock.__exit__(None, None, None)
        # Keep the per-run verdict for every invalidated receipt, but account
        # for the missing physical archive only once. Use one DB snapshot.
        with self.connection() as db:
            counts = dict(db.execute("""
                SELECT CASE WHEN state='LOST' AND json_valid(report) THEN
                    CASE WHEN json_extract(report, '$.reasons[0]')='REUSED_ARCHIVE_LOST'
                         THEN 'REUSE_INVALIDATED' ELSE state END
                    ELSE state END AS category, count(*) FROM runs GROUP BY category
            """))
        run_states = counts.copy()
        invalidated = run_states.pop("REUSE_INVALIDATED", 0)
        if invalidated:
            run_states["LOST"] = run_states.get("LOST", 0) + invalidated
        return {"busy": busy, "states": counts, "run_states": run_states, "faults": faults}


class LedgerReader:
    """Independent read-only ledger snapshot.

    Does not construct Ledger (whose constructor creates directories/database),
    opens SQLite with mode=ro and never creates a journal, WAL, SHM, or directory.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.db = self.root / ".natslive" / "recorder.sqlite"

    def snapshot(self, run_ids=None) -> dict:
        try:
            st = os.stat(self.db)
        except (FileNotFoundError, NotADirectoryError):
            return {"status": "unavailable", "runs": {}, "error": "LedgerUnavailable"}
        except OSError as exc:
            return {"status": "unreadable", "runs": {}, "error": type(exc).__name__}
        if not stat.S_ISREG(st.st_mode):
            return {"status": "unreadable", "runs": {}, "error": "NotARegularFile"}
        try:
            db = sqlite3.connect(
                self.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25
            )
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA query_only=ON")
                rows = db.execute(
                    "SELECT run_id,target,mode,request,started,state,report,changed,dirty "
                    "FROM runs ORDER BY rowid"
                ).fetchall()
            finally:
                db.close()
            selected = None
            if run_ids is not None:
                selected = (
                    {str(run_ids)}
                    if isinstance(run_ids, str)
                    else {str(value) for value in run_ids}
                )
            out = {}
            for row in rows:
                if selected is not None and row["run_id"] not in selected:
                    continue
                request = json.loads(row["request"]) if row["request"] else {}
                report = json.loads(row["report"]) if row["report"] else {}
                if not isinstance(request, dict) or not isinstance(report, dict):
                    raise ValueError("INVALID_LEDGER_ROW")
                reasons = report.get("reasons")
                out[row["run_id"]] = {
                    "run_id": row["run_id"],
                    "target": row["target"],
                    "mode": row["mode"],
                    "request": request,
                    "started": row["started"],
                    "state": row["state"],
                    "changed": row["changed"],
                    "dirty": row["dirty"],
                    "report": report,
                    "reasons": list(reasons) if isinstance(reasons, list) else [],
                    "reused_run": report.get("reused_run"),
                }
            return {"status": "ok", "runs": out, "error": ""}
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            return {"status": "unreadable", "runs": {}, "error": type(exc).__name__}


def read_ledger(root, run_ids=None) -> dict:
    """Return {'status', 'runs', 'error'} without creating or modifying files."""
    return LedgerReader(root).snapshot(run_ids)
