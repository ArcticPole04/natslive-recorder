"""Repeatable real-deliverable & failure-hunting acceptance runner for natslive-recorder.

Runs actual deliverable surfaces (no mock-only theater), actively hunts failure
scenarios, and writes a self-contained, redacted evidence bundle suitable for
independent verification without mutating the repository or protected directories.

Usage:
    python -B scripts/run_acceptance.py
    python -B scripts/run_acceptance.py --mode quick --json
    python -B scripts/run_acceptance.py --suite web --out-dir C:\\Temp\\acc-run
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from desktop.live_watch import LiveWatchServer, WatchStream  # noqa: E402
from recorder.db import DB_FILENAME, AppDB  # noqa: E402
from recorder.hls import HlsConfig, LiveSegmentIndex, WrittenSegment, record_hls  # noqa: E402
from recorder.remux import (  # noqa: E402
    deliver_recording,
    find_ffmpeg_tools,
    grade_recording,
    probe_media,
)
from recorder.util import (  # noqa: E402
    ProxyConfigError,
    redact,
    redact_error,
    resolve_proxy_for_url,
)

SCHEMA_VERSION = "natslive-acceptance/v1"
REQUIRED_PLAYWRIGHT_TOOLS = (
    "browser_navigate",
    "browser_snapshot",
    "browser_evaluate",
    "browser_click",
    "browser_console_messages",
    "browser_network_requests",
    "browser_resize",
    "browser_emulate_media",
    "browser_close",
)
_SUBPROCESS_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_TOKEN_SEGMENT_RE = re.compile(r"/(?:[A-Za-z0-9_-]{24,64})/(watch|streams\.json|streams/|assets/)")
_WIN_USER_HOME_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"']+", re.IGNORECASE)
_POSIX_USER_HOME_RE = re.compile(r"(?:/Users/|/home/)[^/\s\"']+")


class AcceptanceAssertionError(RuntimeError):
    """Explicit assertion failure immune to Python -O optimization stripping."""


class AcceptanceSkip(RuntimeError):
    """Environment-gated skip (e.g. non-Windows or headless session)."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise AcceptanceAssertionError(message)


@dataclasses.dataclass
class ScenarioResult:
    id: str
    pillar: str
    kind: str  # "positive" | "failure_hunt"
    status: str  # "PASS" | "FAIL" | "SKIP"
    duration_ms: int
    summary: str
    assertions: dict[str, Any] = dataclasses.field(default_factory=dict)
    artifacts: list[str] = dataclasses.field(default_factory=list)
    error: str = ""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sanitize_evidence_text(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    """Redact credentials, URLs with userinfo, ephemeral tokens, and OS user home paths."""
    out = redact(str(text))
    out = _TOKEN_SEGMENT_RE.sub(r"/<REDACTED_TOKEN>/\1", out)
    out = _WIN_USER_HOME_RE.sub("<USER_HOME>", out)
    out = _POSIX_USER_HOME_RE.sub("<USER_HOME>", out)
    for sec in extra_secrets:
        if sec:
            out = out.replace(sec, "<REDACTED_SECRET>")
    return out


def sanitize_evidence_obj(obj: Any, extra_secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(obj, str):
        return sanitize_evidence_text(obj, extra_secrets)
    if isinstance(obj, dict):
        return {str(k): sanitize_evidence_obj(v, extra_secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_evidence_obj(v, extra_secrets) for v in obj]
    return obj


def _run_cmd_capture(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout_s: float = 30.0,
) -> tuple[int, str, str]:
    cp = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        creationflags=_SUBPROCESS_FLAGS,
    )
    return cp.returncode, cp.stdout, cp.stderr


def _git_snapshot(repo_root: Path) -> dict[str, Any]:
    try:
        rc_head, out_head, _ = _run_cmd_capture(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, timeout_s=10.0
        )
        rc_stat, out_stat, _ = _run_cmd_capture(
            ["git", "status", "--porcelain=v1", "-uall"], cwd=repo_root, timeout_s=10.0
        )
        head = out_head.strip()
        if rc_head == 0 and rc_stat == 0 and head:
            lines = [ln for ln in out_stat.splitlines() if ln.strip()]
            return {
                "available": True,
                "head": head,
                "status_lines": lines,
                "status_sha256": _sha256_bytes(out_stat.encode("utf-8")),
            }
    except Exception:
        pass
    return {"available": False, "head": "", "status_lines": [], "status_sha256": ""}


def _playwright_mcp_command(output_dir: Path, browser: str = "msedge") -> list[str]:
    base_args = [
        "-y",
        "@playwright/mcp@latest",
        "--browser",
        browser,
        "--headless",
        "--isolated",
        "--viewport-size",
        "1280x720",
        "--output-dir",
        str(output_dir),
        "--redact-url-params",
        "access_token,token,password,key",
    ]
    if os.name == "nt":
        return ["cmd.exe", "/c", "npx", *base_args]
    return ["npx", *base_args]


class PlaywrightMcpClient:
    """Minimal stdio JSON-RPC client for @playwright/mcp with strict per-call timeouts."""

    def __init__(self, output_dir: Path, *, browser: str = "msedge") -> None:
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.cmd = _playwright_mcp_command(self.output_dir, browser=browser)
        self._proc: subprocess.Popen[str] | None = None
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_lines: list[str] = []
        self._next_id = 0
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

    def start(self, *, timeout_s: float = 45.0) -> tuple[dict[str, Any], list[str]]:
        self._proc = subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_SUBPROCESS_FLAGS,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

        init = self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "natslive-acceptance", "version": "1.0"},
            },
            timeout_s=timeout_s,
        )
        self._notify("notifications/initialized", {})
        tools_res = self._request("tools/list", {}, timeout_s=20.0)
        server_info = init.get("result", {}).get("serverInfo", {})
        tools = [t["name"] for t in tools_res.get("result", {}).get("tools", []) if "name" in t]
        return server_info, tools

    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._queue.put(None)
            return
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self._queue.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self._queue.put(None)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            if len(self._stderr_lines) < 200:
                self._stderr_lines.append(line.rstrip())

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcceptanceAssertionError("MCP process not started")
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        proc.stdin.flush()

    def _request(self, method: str, params: dict[str, Any], *, timeout_s: float = 30.0) -> dict[str, Any]:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise RuntimeError("MCP process not started")
        self._next_id += 1
        req_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout_s
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                stderr_tail = " | ".join(self._stderr_lines[-5:])
                raise TimeoutError(f"MCP request {method} timed out after {timeout_s}s ({stderr_tail})")
            try:
                msg = self._queue.get(timeout=min(0.5, rem))
            except queue.Empty:
                continue
            if msg is None:
                stderr_tail = " | ".join(self._stderr_lines[-5:])
                raise RuntimeError(f"MCP server exited before answering {method} ({stderr_tail})")
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(f"MCP error on {method}: {msg['error']}")
                return msg

    def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None, *, timeout_s: float = 30.0
    ) -> tuple[bool, str]:
        res = self._request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
            timeout_s=timeout_s,
        )
        result = res.get("result", {})
        txt = "\n".join(c.get("text", "") for c in result.get("content", []) if isinstance(c, dict))
        return bool(result.get("isError", False)), txt

    def call_tool_ok(
        self, name: str, arguments: dict[str, Any] | None = None, *, timeout_s: float = 30.0
    ) -> str:
        is_err, txt = self.call_tool(name, arguments, timeout_s=timeout_s)
        _require(not is_err, f"MCP tool {name} returned error: {txt[:300]}")
        return txt

    def evaluate_json(self, js_fn: str, *, timeout_s: float = 20.0) -> Any:
        txt = self.call_tool_ok("browser_evaluate", {"function": js_fn}, timeout_s=timeout_s)
        m = re.search(r"### Result\s*\n(.*?)(?:\n### |\Z)", txt, flags=re.S)
        raw = (m.group(1) if m else txt).strip()
        return json.loads(raw)

    def close(self) -> None:
        if self._proc is None:
            return
        try:
            self.call_tool("browser_close", {}, timeout_s=8.0)
        except Exception:
            pass
        pid = self._proc.pid
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    creationflags=_SUBPROCESS_FLAGS,
                )
            except Exception:
                pass
        try:
            self._proc.terminate()
            self._proc.wait(timeout=4.0)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass
        self._proc = None


class _OutageGateProxy:
    """Transparent loopback HTTP forwarder allowing deterministic transient outage & recovery tests."""

    def __init__(self, upstream_port: int) -> None:
        self.upstream_port = upstream_port
        self.fail_status: int | None = None
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._srv.server_port) if self._srv is not None else 0

    def start(self) -> int:
        gate = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                forced = gate.fail_status
                if forced is not None:
                    body = b"Injected Transient Outage"
                    self.send_response(forced)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                try:
                    st, hdrs, body = _raw_http_request(gate.upstream_port, self.path, timeout_s=5.0)
                except OSError:
                    body = b"Upstream Unavailable"
                    self.send_response(HTTPStatus.BAD_GATEWAY)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(st)
                for k, v in hdrs.items():
                    if k in ("content-length", "connection", "transfer-encoding"):
                        continue
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if body:
                    self.wfile.write(body)

        class _QuietProxyServer(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                _, exc, _ = sys.exc_info()
                if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
                    return
                super().handle_error(request, client_address)

        self._srv = _QuietProxyServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None


def _generate_synthetic_ts_segments(ffmpeg_bin: Path, count: int = 3, duration_s: int = 2) -> list[bytes]:
    """Generate real H.264 + AAC MPEG-TS segments via ffmpeg stdout pipe (avoids temp AV locks)."""
    segs: list[bytes] = []
    for i in range(count):
        cp = subprocess.run(
            [
                str(ffmpeg_bin),
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size=320x180:rate=25:duration={duration_s}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={440 + i * 80}:duration={duration_s}",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-g",
                "25",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-f",
                "mpegts",
                "pipe:1",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30.0,
            creationflags=_SUBPROCESS_FLAGS,
        )
        _require(bool(cp.stdout) and cp.stdout[0] == 0x47, "Generated synthetic TS missing 0x47 sync byte")
        segs.append(cp.stdout)
    return segs


def _raw_http_request(
    port: int, path: str, *, host_header: str | None = None, timeout_s: float = 5.0
) -> tuple[int, dict[str, str], bytes]:
    host = host_header if host_header is not None else f"127.0.0.1:{port}"
    req = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout_s) as sock:
        sock.settimeout(timeout_s)
        sock.sendall(req)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status, headers, body


def _make_v2_watch_stream(
    media_root: Path,
    job_hex: str,
    sid: str,
    ep: str,
    cam: str,
    label: str,
    seg_bytes: list[bytes],
    *,
    active: bool = True,
    add_segments: bool = True,
) -> WatchStream:
    staging = media_root / ".natslive_staging"
    staging.mkdir(parents=True, exist_ok=True)
    st_file = staging / f"{job_hex}.ts"
    idx = LiveSegmentIndex()
    idx.set_target_duration(2.0)
    off = 0
    with st_file.open("wb") as fh:
        if add_segments:
            for seq, data in enumerate(seg_bytes):
                fh.write(data)
                idx.append(WrittenSegment(seq=seq, byte_offset=off, byte_len=len(data), duration=2.0))
                off += len(data)
    if not active:
        idx.mark_ended()
    return WatchStream(
        stream_id=sid,
        task_key=sid,
        episode_id=ep,
        title="验收实测直播节目",
        camera=cam,
        camera_label=label,
        run_dir=staging,
        media_root=media_root,
        active=active,
        staging_file=st_file,
        segment_index=idx,
        run_token=f"run-{sid}",
    )


def _record_scenario(
    results: list[ScenarioResult],
    *,
    sid: str,
    pillar: str,
    kind: str,
    fn: Callable[[], tuple[str, dict[str, Any], list[str]]],
) -> None:
    t0 = time.monotonic()
    try:
        summary, assertions, artifacts = fn()
        results.append(
            ScenarioResult(
                id=sid,
                pillar=pillar,
                kind=kind,
                status="PASS",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=summary,
                assertions=assertions,
                artifacts=artifacts,
            )
        )
    except AcceptanceSkip as exc:
        results.append(
            ScenarioResult(
                id=sid,
                pillar=pillar,
                kind=kind,
                status="SKIP",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=str(exc),
            )
        )
    except Exception as exc:
        results.append(
            ScenarioResult(
                id=sid,
                pillar=pillar,
                kind=kind,
                status="FAIL",
                duration_ms=int((time.monotonic() - t0) * 1000),
                summary=f"Failed: {type(exc).__name__}",
                error=sanitize_evidence_text(redact_error(exc)),
            )
        )


def _capture_aria_snapshot(
    client: PlaywrightMcpClient, pw_raw_dir: Path, dst_path: Path, secrets: tuple[str, ...]
) -> str:
    txt = client.call_tool_ok("browser_snapshot", {}, timeout_s=20.0)
    m_yaml = re.search(r"```yaml\s*\n(.*?)\n```", txt, flags=re.S)
    if m_yaml:
        raw_yaml = m_yaml.group(1)
    else:
        m_link = re.search(r"\[Snapshot\]\(([^)]+\.yml)\)", txt)
        if m_link:
            cand = Path(m_link.group(1))
            if not cand.is_absolute():
                cand = (REPO_ROOT / cand).resolve()
            if not cand.is_file():
                cand = pw_raw_dir / Path(m_link.group(1)).name
            raw_yaml = cand.read_text(encoding="utf-8", errors="replace")
        else:
            ymls = sorted(pw_raw_dir.glob("*.yml"), key=lambda p: p.stat().st_mtime_ns)
            _require(bool(ymls), "Playwright MCP did not return inline YAML or snapshot .yml file")
            raw_yaml = ymls[-1].read_text(encoding="utf-8", errors="replace")
    content = sanitize_evidence_text(raw_yaml, secrets)
    dst_path.write_text(content, encoding="utf-8")
    return dst_path.name


def _parse_console_error_count(console_txt: str) -> tuple[int, int]:
    """Strictly parse Playwright MCP console output; fail closed on unrecognized responses."""
    m = re.search(r"Errors:\s*(\d+),\s*Warnings:\s*(\d+)", console_txt)
    if m:
        return int(m.group(1)), int(m.group(2))
    if re.search(r"Total messages:\s*0\b", console_txt) or "No console messages" in console_txt:
        return 0, 0
    err_lines = [ln for ln in console_txt.splitlines() if ln.strip().startswith("[ERROR]")]
    warn_lines = [ln for ln in console_txt.splitlines() if ln.strip().startswith("[WARNING]")]
    if err_lines or warn_lines:
        return len(err_lines), len(warn_lines)
    raise AcceptanceAssertionError(f"Unparseable browser_console_messages output: {console_txt[:200]}")


def _read_console_counts(client: PlaywrightMcpClient) -> tuple[int, int, str]:
    txt = client.call_tool_ok("browser_console_messages", {"level": "warning"}, timeout_s=15.0)
    errs, warns = _parse_console_error_count(txt)
    return errs, warns, txt


def _run_web_playwright_pillar(
    results: list[ScenarioResult],
    out_dir: Path,
    seg_bytes: list[bytes],
    *,
    mode: str,
    browser: str,
) -> dict[str, Any]:
    meta: dict[str, Any] = {"playwright_mcp": {}}
    if mode == "quick":
        results.append(
            ScenarioResult(
                id="web.playwright_suite",
                pillar="web",
                kind="positive",
                status="SKIP",
                duration_ms=0,
                summary="Skipped in --mode quick (use --mode full to run Playwright MCP Edge closed-loop)",
            )
        )
        return meta

    pw_evidence_dir = out_dir / "playwright"
    pw_evidence_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="natslive_acc_web_") as td:
        tmp_root = Path(td)
        media_root = tmp_root / "media"
        pw_raw_dir = tmp_root / "pw_raw"
        pw_raw_dir.mkdir()
        current_streams: list[WatchStream] = []
        srv = LiveWatchServer(streams_provider=lambda: list(current_streams))
        srv.start()
        gate = _OutageGateProxy(srv.port)
        gate_port = gate.start()
        secrets = (srv.token,)
        watch_url = f"http://127.0.0.1:{gate_port}/{srv.token}/watch"
        client = PlaywrightMcpClient(pw_raw_dir, browser=browser)

        try:
            def _s_handshake() -> tuple[str, dict[str, Any], list[str]]:
                server_info, tools = client.start(timeout_s=45.0)
                meta["playwright_mcp"] = {"serverInfo": server_info, "tools_count": len(tools)}
                missing = [t for t in REQUIRED_PLAYWRIGHT_TOOLS if t not in tools]
                _require(not missing, f"Missing Playwright MCP tools: {missing}")
                return (
                    f"Playwright MCP {server_info.get('version', 'unknown')} ready ({len(tools)} tools)",
                    {"serverInfo": server_info, "tools_count": len(tools), "required_present": True},
                    [],
                )

            _record_scenario(results, sid="web.mcp_handshake", pillar="web", kind="positive", fn=_s_handshake)
            if results[-1].status != "PASS":
                return meta

            def _s_empty_state() -> tuple[str, dict[str, Any], list[str]]:
                client.call_tool_ok("browser_navigate", {"url": watch_url}, timeout_s=30.0)
                time.sleep(0.9)
                snap_name = _capture_aria_snapshot(client, pw_raw_dir, pw_evidence_dir / "aria_empty.yml", secrets)
                state = client.evaluate_json(
                    """() => {
                        const unnamed = Array.from(document.querySelectorAll('input,select,button')).filter(el => {
                            const hasLabel = el.getAttribute('aria-label') || el.getAttribute('aria-labelledby')
                                || (el.id && document.querySelector(`label[for="${el.id}"]`))
                                || el.textContent.trim();
                            return !hasLabel;
                        }).map(el => el.tagName + '#' + el.id);
                        const bodyText = document.body.innerText || '';
                        return {
                            emptyVisible: !document.getElementById('emptyBanner').classList.contains('hidden'),
                            emptyRole: document.getElementById('emptyBanner').getAttribute('role'),
                            disconnectHidden: document.getElementById('disconnectBanner').classList.contains('hidden'),
                            slotAInert: Boolean(document.getElementById('slotA').inert),
                            slotBInert: Boolean(document.getElementById('slotB').inert),
                            btnPlayDisabled: document.getElementById('btnPlay').disabled,
                            btnSwapDisabled: document.getElementById('btnSwap').disabled,
                            unnamedInputs: unnamed,
                            hasStaleJargon: bodyText.includes('phase=live') || bodyText.includes('查看录制素材'),
                        };
                    }"""
                )
                errs, warns, console_txt = _read_console_counts(client)
                _require(state["emptyVisible"] is True, f"emptyBanner not visible: {state}")
                _require(state["emptyRole"] == "status", f"emptyBanner role mismatch: {state}")
                _require(state["disconnectHidden"] is True, f"disconnectBanner should be hidden: {state}")
                _require(state["slotAInert"] is True and state["slotBInert"] is True, f"slots not inert: {state}")
                _require(state["btnPlayDisabled"] is True and state["btnSwapDisabled"] is True, f"btns active: {state}")
                _require(state["unnamedInputs"] == [], f"Unnamed controls: {state['unnamedInputs']}")
                _require(state["hasStaleJargon"] is False, "Stale V1 jargon detected in watch.html")
                _require(errs == 0, f"Console errors on healthy empty load: {console_txt[:500]}")
                return (
                    "Empty state ARIA/inert/0-console-error verified",
                    {**state, "console_errors": errs, "console_warnings": warns},
                    [f"playwright/{snap_name}"],
                )

            _record_scenario(results, sid="web.empty_state_aria", pillar="web", kind="positive", fn=_s_empty_state)

            def _s_waiting_first_seg() -> tuple[str, dict[str, Any], list[str]]:
                s_wait = _make_v2_watch_stream(
                    media_root, "c" * 32, "19001", "19001", "main", "主镜头", seg_bytes, add_segments=False
                )
                current_streams[:] = [s_wait]
                # Explicitly verify live.m3u8 HTTP 503 + Retry-After: 1 contract
                st_503, hdrs_503, _ = _raw_http_request(srv.port, f"/{srv.token}/streams/19001/live.m3u8")
                _require(st_503 == 503, f"Expected HTTP 503 on empty active stream, got {st_503}")
                _require(hdrs_503.get("retry-after") == "1", f"Missing Retry-After: 1 header: {hdrs_503}")

                deadline = time.monotonic() + 6.0
                st: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    st = client.evaluate_json(
                        """() => ({
                            emptyHidden: document.getElementById('emptyBanner').classList.contains('hidden'),
                            statusA: document.getElementById('statusA').textContent,
                            statusAHidden: document.getElementById('statusA').classList.contains('hidden'),
                            disconnectHidden: document.getElementById('disconnectBanner').classList.contains('hidden'),
                        })"""
                    )
                    if st["emptyHidden"] and not st["statusAHidden"] and "等待首个分片写入" in st["statusA"]:
                        break
                    time.sleep(0.4)
                _require(st["emptyHidden"] is True, f"emptyBanner still visible: {st}")
                _require(st["statusAHidden"] is False, f"statusA hidden: {st}")
                _require("等待首个分片写入" in st["statusA"], f"Unexpected statusA text: {st}")
                _require(st["disconnectHidden"] is True, f"Unexpected disconnect banner: {st}")
                return (
                    "HTTP 503 + Retry-After: 1 and waiting-for-first-segment overlay verified",
                    {**st, "live_m3u8_status": st_503, "retry_after": hdrs_503.get("retry-after")},
                    [],
                )

            _record_scenario(
                results,
                sid="web.failure_waiting_first_segment",
                pillar="web",
                kind="failure_hunt",
                fn=_s_waiting_first_seg,
            )

            s1 = _make_v2_watch_stream(media_root, "a" * 32, "18999", "18999", "main", "主镜头", seg_bytes)
            s2 = _make_v2_watch_stream(
                media_root, "b" * 32, "18999--secondary", "18999", "secondary", "副镜头", seg_bytes
            )

            def _s_dual_live() -> tuple[str, dict[str, Any], list[str]]:
                current_streams[:] = [s1, s2]
                deadline = time.monotonic() + 12.0
                st: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    st = client.evaluate_json(
                        """() => ({
                            layout: document.getElementById('stage').className,
                            epTitle: document.getElementById('epTitle').textContent,
                            emptyHidden: document.getElementById('emptyBanner').classList.contains('hidden'),
                            slotAInert: Boolean(document.getElementById('slotA').inert),
                            slotBInert: Boolean(document.getElementById('slotB').inert),
                            vidAReady: document.getElementById('vidA').readyState,
                            vidAW: document.getElementById('vidA').videoWidth,
                            vidAH: document.getElementById('vidA').videoHeight,
                            vidBReady: document.getElementById('vidB').readyState,
                            vidBW: document.getElementById('vidB').videoWidth,
                            badgeA: document.getElementById('badgeA').textContent,
                            metaA: document.getElementById('metaA').textContent,
                            btnDualPressed: document.getElementById('btnDual').getAttribute('aria-pressed'),
                        })"""
                    )
                    if st["vidAW"] == 320 and st["vidBW"] == 320 and st["vidAReady"] >= 2:
                        break
                    time.sleep(0.5)
                snap_name = _capture_aria_snapshot(client, pw_raw_dir, pw_evidence_dir / "aria_dual_live.yml", secrets)
                errs, warns, console_txt = _read_console_counts(client)
                net_txt = client.call_tool_ok("browser_network_requests", {}, timeout_s=15.0)
                (pw_evidence_dir / "network_dual_live.log").write_text(
                    sanitize_evidence_text(net_txt, secrets), encoding="utf-8"
                )
                _require(st["layout"] == "stage layout-dual", f"Unexpected layout: {st}")
                _require(st["vidAW"] == 320 and st["vidAH"] == 180 and st["vidBW"] == 320, f"Video not decoded: {st}")
                _require(st["slotAInert"] is False and st["slotBInert"] is False, f"Slots still inert: {st}")
                _require(st["btnDualPressed"] == "true", f"btnDual aria-pressed mismatch: {st}")
                _require("LIVE" in st["badgeA"], f"badgeA missing LIVE: {st}")
                _require(errs == 0, f"Console errors during dual playback: {console_txt[:500]}")
                return (
                    f"Real dual H.264+AAC MSE playback verified ({st['vidAW']}x{st['vidAH']}, 0 console errors)",
                    {**st, "console_errors": errs, "console_warnings": warns},
                    [f"playwright/{snap_name}", "playwright/network_dual_live.log"],
                )

            _record_scenario(results, sid="web.dual_live_playback", pillar="web", kind="positive", fn=_s_dual_live)

            def _s_controls_and_a11y() -> tuple[str, dict[str, Any], list[str]]:
                checks = client.evaluate_json(
                    """() => {
                        const out = {};
                        document.getElementById('btnDual60').click();
                        out.dual60 = {
                            cls: document.getElementById('stage').className,
                            pressed: document.getElementById('btnDual60').getAttribute('aria-pressed'),
                        };
                        document.getElementById('btnPip').click();
                        document.getElementById('pipCornerBtn').click();
                        out.pip = {
                            cls: document.getElementById('stage').className,
                            pressed: document.getElementById('btnPip').getAttribute('aria-pressed'),
                        };
                        document.getElementById('btnSingle').click();
                        out.single = {
                            cls: document.getElementById('stage').className,
                            slotBInert: Boolean(document.getElementById('slotB').inert),
                            pressed: document.getElementById('btnSingle').getAttribute('aria-pressed'),
                        };
                        document.getElementById('btnDual').click();
                        const beforeA = document.getElementById('selA').value;
                        document.getElementById('btnSwap').click();
                        const afterA = document.getElementById('selA').value;
                        out.swap = { beforeA, afterA, swapped: beforeA !== afterA };
                        document.getElementById('btnSync').click();
                        out.syncOff = document.getElementById('btnSync').getAttribute('aria-pressed');
                        document.getElementById('btnSync').click();
                        document.getElementById('btnSolo').click();
                        out.soloOff = document.getElementById('btnSolo').getAttribute('aria-pressed');
                        document.getElementById('audioA').click();
                        out.audioAMutedPressed = document.getElementById('audioA').getAttribute('aria-pressed');
                        document.getElementById('audioA').click();
                        document.getElementById('btnSolo').click();
                        return out;
                    }"""
                )
                errs, _, console_txt = _read_console_counts(client)
                _require(checks["dual60"]["cls"] == "stage layout-dual-60", f"dual60 cls: {checks}")
                _require(checks["dual60"]["pressed"] == "true", f"dual60 aria-pressed: {checks}")
                _require("layout-pip" in checks["pip"]["cls"] and "pip-bl" in checks["pip"]["cls"], f"pip: {checks}")
                _require(checks["single"]["slotBInert"] is True and checks["single"]["pressed"] == "true", f"{checks}")
                _require(checks["swap"]["swapped"] is True, f"swap failed: {checks}")
                _require(checks["syncOff"] == "false", f"syncOff: {checks}")
                _require(checks["soloOff"] == "false", f"soloOff: {checks}")
                _require(checks["audioAMutedPressed"] == "false", f"audioA mute: {checks}")
                _require(errs == 0, f"Console errors after interactions: {console_txt[:400]}")
                return (
                    "All layout, swap, sync, solo, and audio ARIA states verified",
                    {**checks, "console_errors": errs},
                    [],
                )

            _record_scenario(
                results, sid="web.controls_and_aria_states", pillar="web", kind="positive", fn=_s_controls_and_a11y
            )

            def _s_responsive_themes() -> tuple[str, dict[str, Any], list[str]]:
                client.call_tool_ok("browser_emulate_media", {"colorScheme": "light"})
                client.call_tool_ok("browser_resize", {"width": 800, "height": 600})
                time.sleep(0.3)
                light_st = client.evaluate_json(
                    """() => ({
                        bg: getComputedStyle(document.body).backgroundColor,
                        overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                    })"""
                )
                client.call_tool_ok("browser_emulate_media", {"colorScheme": "dark"})
                client.call_tool_ok("browser_resize", {"width": 1280, "height": 720})
                time.sleep(0.3)
                dark_st = client.evaluate_json(
                    """() => ({
                        bg: getComputedStyle(document.body).backgroundColor,
                        overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                    })"""
                )
                _require(light_st["bg"] != dark_st["bg"], f"Light/dark palette did not switch: {light_st} vs {dark_st}")
                _require(light_st["overflowX"] <= 2 and dark_st["overflowX"] <= 2, f"Horizontal overflow: {light_st}")
                return (
                    "Light/dark prefers-color-scheme switch and 800x600/1280x720 responsive bounds verified",
                    {"light": light_st, "dark": dark_st},
                    [],
                )

            _record_scenario(
                results, sid="web.responsive_and_themes", pillar="web", kind="positive", fn=_s_responsive_themes
            )

            def _s_stream_churn() -> tuple[str, dict[str, Any], list[str]]:
                client.evaluate_json(
                    """() => {
                        const sel = document.getElementById('selA');
                        sel.dispatchEvent(new Event('change'));
                        return { selA: sel.value };
                    }"""
                )
                current_streams.clear()
                deadline = time.monotonic() + 6.0
                mid: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    mid = client.evaluate_json(
                        """() => ({
                            emptyVisible: !document.getElementById('emptyBanner').classList.contains('hidden'),
                            slotAInert: Boolean(document.getElementById('slotA').inert),
                        })"""
                    )
                    if mid["emptyVisible"] and mid["slotAInert"]:
                        break
                    time.sleep(0.4)
                _require(mid["emptyVisible"] is True and mid["slotAInert"] is True, f"Empty state not reached: {mid}")

                s_new = _make_v2_watch_stream(media_root, "d" * 32, "19002", "19002", "main", "新直播主镜头", seg_bytes)
                current_streams[:] = [s_new]
                deadline = time.monotonic() + 10.0
                rec: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    rec = client.evaluate_json(
                        """() => ({
                            emptyHidden: document.getElementById('emptyBanner').classList.contains('hidden'),
                            selA: document.getElementById('selA').value,
                            vidAW: document.getElementById('vidA').videoWidth,
                            badgeA: document.getElementById('badgeA').textContent,
                        })"""
                    )
                    if rec["emptyHidden"] and rec["selA"] == "19002" and rec["vidAW"] == 320:
                        break
                    time.sleep(0.5)
                _require(
                    rec.get("emptyHidden") is True and rec.get("selA") == "19002" and rec.get("vidAW") == 320,
                    f"Stream churn recovery failed: {rec}",
                )
                return (
                    "Recovered cleanly from user-selected -> empty -> new stream churn without black screen",
                    {"mid_empty": mid, "recovered": rec},
                    [],
                )

            _record_scenario(
                results,
                sid="web.failure_stream_churn_recovery",
                pillar="web",
                kind="failure_hunt",
                fn=_s_stream_churn,
            )

            def _s_disconnect_and_recovery() -> tuple[str, dict[str, Any], list[str]]:
                # Phase A: Transient HTTP 503 outage -> verify alert, locked controls, no HLS re-creation
                gate.fail_status = 503
                deadline = time.monotonic() + 8.0
                disc: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    disc = client.evaluate_json(
                        """() => ({
                            disconnectVisible: !document.getElementById('disconnectBanner').classList.contains('hidden'),
                            disconnectRole: document.getElementById('disconnectBanner').getAttribute('role'),
                            epTitle: document.getElementById('epTitle').textContent,
                            badgeA: document.getElementById('badgeA').textContent,
                            slotAInert: Boolean(document.getElementById('slotA').inert),
                            btnPlayDisabled: document.getElementById('btnPlay').disabled,
                            selADisabled: document.getElementById('selA').disabled,
                            btnDualDisabled: document.getElementById('btnDual').disabled,
                            vidASrc: document.getElementById('vidA').getAttribute('src') || '',
                        })"""
                    )
                    if disc["disconnectVisible"]:
                        break
                    time.sleep(0.4)
                _require(disc.get("disconnectVisible") is True, f"Disconnect banner did not show: {disc}")
                _require(disc.get("disconnectRole") == "alert", f"Disconnect banner role != alert: {disc}")
                _require(disc.get("epTitle") == "本地流服务已断开", f"epTitle mismatch: {disc}")
                _require("LIVE" not in str(disc.get("badgeA")), f"badgeA still claims LIVE: {disc}")
                _require(disc.get("slotAInert") is True, f"slotA not inert during disconnect: {disc}")
                _require(
                    disc.get("btnPlayDisabled") is True
                    and disc.get("selADisabled") is True
                    and disc.get("btnDualDisabled") is True,
                    f"Controls not locked during disconnect: {disc}",
                )
                # Adversarial click & shortcut during disconnect must NOT recreate player
                after_try = client.evaluate_json(
                    """() => {
                        document.getElementById('btnDual').click();
                        document.dispatchEvent(new KeyboardEvent('keydown', { key: '1', bubbles: true }));
                        return {
                            vidASrc: document.getElementById('vidA').getAttribute('src') || '',
                            vidBSrc: document.getElementById('vidB').getAttribute('src') || '',
                            disconnectStillVisible: !document.getElementById('disconnectBanner').classList.contains('hidden'),
                        };
                    }"""
                )
                _require(
                    after_try["vidASrc"] == "" and after_try["vidBSrc"] == "" and after_try["disconnectStillVisible"],
                    f"Disconnected controls allowed player recreation: {after_try}",
                )
                snap_name = _capture_aria_snapshot(
                    client, pw_raw_dir, pw_evidence_dir / "aria_disconnected.yml", secrets
                )

                # Phase B: Clear transient outage -> verify automatic reconnection & live playback recovery
                gate.fail_status = None
                deadline = time.monotonic() + 10.0
                recov: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    recov = client.evaluate_json(
                        """() => ({
                            disconnectHidden: document.getElementById('disconnectBanner').classList.contains('hidden'),
                            slotAInert: Boolean(document.getElementById('slotA').inert),
                            selADisabled: document.getElementById('selA').disabled,
                            vidAW: document.getElementById('vidA').videoWidth,
                            badgeA: document.getElementById('badgeA').textContent,
                        })"""
                    )
                    if recov["disconnectHidden"] and not recov["slotAInert"] and recov["vidAW"] == 320:
                        break
                    time.sleep(0.5)
                _require(
                    recov.get("disconnectHidden") is True
                    and recov.get("slotAInert") is False
                    and recov.get("selADisabled") is False
                    and recov.get("vidAW") == 320,
                    f"Automatic reconnection after outage failed: {recov}",
                )

                # Phase C: Hard server stop -> verify TCP disconnect also transitions cleanly to alert
                srv.stop()
                gate.stop()
                deadline = time.monotonic() + 8.0
                hard: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    hard = client.evaluate_json(
                        """() => ({
                            disconnectVisible: !document.getElementById('disconnectBanner').classList.contains('hidden'),
                            epTitle: document.getElementById('epTitle').textContent,
                        })"""
                    )
                    if hard["disconnectVisible"]:
                        break
                    time.sleep(0.4)
                _require(hard.get("disconnectVisible") is True, f"Hard server stop not detected: {hard}")
                return (
                    "Full disconnect -> locked controls -> auto-recovery playback -> hard stop closed loop verified",
                    {"outage": disc, "blocked_recreate": after_try, "recovered": recov, "hard_stop": hard},
                    [f"playwright/{snap_name}"],
                )

            _record_scenario(
                results,
                sid="web.failure_server_disconnect_and_recovery",
                pillar="web",
                kind="failure_hunt",
                fn=_s_disconnect_and_recovery,
            )
        finally:
            gate.stop()
            srv.stop()
            client.close()
    return meta


def _run_security_pillar(results: list[ScenarioResult], seg_bytes: list[bytes]) -> None:
    with tempfile.TemporaryDirectory(prefix="natslive_acc_sec_") as td:
        root = Path(td)
        media_root = root / "media"
        s1 = _make_v2_watch_stream(media_root, "e" * 32, "18001", "18001", "main", "主镜头", seg_bytes)
        outside = root / ("f" * 32 + ".ts")
        outside.write_bytes(seg_bytes[0])
        idx_out = LiveSegmentIndex()
        idx_out.set_target_duration(2.0)
        idx_out.append(WrittenSegment(seq=0, byte_offset=0, byte_len=len(seg_bytes[0]), duration=2.0))
        s_escape = WatchStream(
            stream_id="18002",
            task_key="18002",
            episode_id="18002",
            title="越界探针",
            camera="main",
            camera_label="越界镜头",
            run_dir=root,
            media_root=media_root,
            active=True,
            staging_file=outside,
            segment_index=idx_out,
            run_token="esc-tok",
        )
        srv = LiveWatchServer(streams_provider=lambda: [s1, s_escape])
        srv.start()
        try:
            def _s_auth_host() -> tuple[str, dict[str, Any], list[str]]:
                st_notok, _, _ = _raw_http_request(srv.port, "/watch")
                st_badtok, _, _ = _raw_http_request(srv.port, "/wrong-token-123/watch")
                st_evil_host, _, _ = _raw_http_request(
                    srv.port, f"/{srv.token}/watch", host_header=f"evil.example:{srv.port}"
                )
                st_ok, hdrs, _ = _raw_http_request(srv.port, f"/{srv.token}/watch")
                _require(st_notok == 403 and st_badtok == 403 and st_evil_host == 403, "Expected 403 on unauthorized")
                _require(st_ok == 200, f"Expected 200 on valid watch, got {st_ok}")
                _require("content-security-policy" in hdrs, "Missing CSP header")
                _require(hdrs.get("x-content-type-options") == "nosniff", "Missing nosniff header")
                _require(hdrs.get("cache-control") == "no-store", "Missing Cache-Control: no-store")
                return (
                    "Token auth, DNS-rebinding Host check, and CSP/nosniff/no-store headers verified",
                    {
                        "missing_token": st_notok,
                        "wrong_token": st_badtok,
                        "forged_host": st_evil_host,
                        "valid_watch": st_ok,
                        "has_csp": True,
                    },
                    [],
                )

            _record_scenario(
                results,
                sid="security.livewatch_token_and_host",
                pillar="security",
                kind="failure_hunt",
                fn=_s_auth_host,
            )

            def _s_traversal_escape() -> tuple[str, dict[str, Any], list[str]]:
                st_asset, _, _ = _raw_http_request(srv.port, f"/{srv.token}/assets/../live_watch.py")
                st_unknown, _, _ = _raw_http_request(srv.port, f"/{srv.token}/streams/no-such-stream/live.m3u8")
                st_stale, _, _ = _raw_http_request(srv.port, f"/{srv.token}/streams/18001/seg/000000000000/v2/0.ts")
                st_valid, _, _ = _raw_http_request(srv.port, f"/{srv.token}/streams/18001/live.m3u8")
                _require(st_valid == 200, f"Expected 200 on valid stream playlist, got {st_valid}")
                st_escape, _, _ = _raw_http_request(srv.port, f"/{srv.token}/streams/18002/live.m3u8")
                _require(
                    st_asset == 404 and st_unknown == 404 and st_stale == 404 and st_escape == 404,
                    f"Expected 404s, got {(st_asset, st_unknown, st_stale, st_escape)}",
                )
                return (
                    "Asset traversal, unknown stream, stale run_gen, and out-of-staging escape all rejected with 404",
                    {
                        "asset_traversal": st_asset,
                        "unknown_stream": st_unknown,
                        "stale_run_gen": st_stale,
                        "staging_escape": st_escape,
                    },
                    [],
                )

            _record_scenario(
                results,
                sid="security.livewatch_traversal_and_escape",
                pillar="security",
                kind="failure_hunt",
                fn=_s_traversal_escape,
            )
        finally:
            srv.stop()


class _LoopbackVodOrigin:
    """Real loopback HTTP HLS VOD origin with programmable 404 gaps and cancel hook."""

    def __init__(self, segments: list[bytes], *, missing_seqs: set[int] | None = None, slow_s: float = 0.0) -> None:
        self.segments = segments
        self.missing_seqs = set(missing_seqs or ())
        self.slow_s = slow_s
        self.served_seqs: list[int] = []
        self.on_segment_served: Callable[[int], None] | None = None
        self._lock = threading.Lock()
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> str:
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path == "/vod.m3u8":
                    lines = [
                        "#EXTM3U",
                        "#EXT-X-VERSION:3",
                        "#EXT-X-TARGETDURATION:2",
                        "#EXT-X-MEDIA-SEQUENCE:0",
                    ]
                    for i in range(len(origin.segments)):
                        lines.append("#EXTINF:2.000,")
                        lines.append(f"seg_{i}.ts?sig=tok")
                    lines.append("#EXT-X-ENDLIST")
                    body = ("\n".join(lines) + "\n").encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                m = re.fullmatch(r"/seg_(\d+)\.ts", path)
                if m:
                    seq = int(m.group(1))
                    if origin.slow_s > 0:
                        time.sleep(origin.slow_s)
                    if seq in origin.missing_seqs or seq >= len(origin.segments):
                        self.send_response(HTTPStatus.NOT_FOUND)
                        self.send_header("Content-Length", "9")
                        self.end_headers()
                        self.wfile.write(b"Not Found")
                        return
                    data = origin.segments[seq]
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "video/mp2t")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    with origin._lock:
                        origin.served_seqs.append(seq)
                    cb = origin.on_segment_served
                    if cb is not None:
                        cb(seq)
                    return
                self.send_response(HTTPStatus.NOT_FOUND)
                self.send_header("Content-Length", "0")
                self.end_headers()

        class _QuietHTTPServer(ThreadingHTTPServer):
            def handle_error(self, request: Any, client_address: Any) -> None:
                _, exc, _ = sys.exc_info()
                if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
                    return
                super().handle_error(request, client_address)

        self._srv = _QuietHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self._srv.server_port}/vod.m3u8"

    def stop(self) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None


def _run_media_pillar(results: list[ScenarioResult], seg_bytes: list[bytes], tools: Any) -> None:
    vod_segs = seg_bytes + seg_bytes  # 6 segments * 2s = 12s
    golden_sha = _sha256_bytes(b"".join(vod_segs))

    with tempfile.TemporaryDirectory(prefix="natslive_acc_media_") as td:
        root = Path(td)

        def _s_vod_resume_remux() -> tuple[str, dict[str, Any], list[str]]:
            cancel_ev = threading.Event()
            origin = _LoopbackVodOrigin(vod_segs, slow_s=0.12)
            origin.on_segment_served = lambda seq: cancel_ev.set() if seq >= 2 else None
            url = origin.start()
            try:
                staging = root / "resume_job.ts"
                resume_json = root / "resume_job.resume.json"

                cfg1 = HlsConfig(mode="vod", segment_threads=1, proxy_mode="none", retry_backoff_base_s=0.05)
                r1 = record_hls(
                    url + "?exp=100", staging, cfg1, cancel_event=cancel_ev, resume_state_path=resume_json
                )
                _require(r1.cancelled is True, f"Expected cancelled=True, got {r1}")
                _require(2 <= r1.segments_written < len(vod_segs), f"Unexpected partial segments: {r1.segments_written}")
                _require(staging.is_file() and resume_json.is_file(), "Staging .ts or .resume.json missing after cancel")

                origin.on_segment_served = None
                origin.slow_s = 0.0
                cfg2 = HlsConfig(mode="vod", segment_threads=8, proxy_mode="none", retry_backoff_base_s=0.05)
                r2 = record_hls(url + "?exp=999", staging, cfg2, resume_state_path=resume_json)
                _require(r2.ended_cleanly is True and r2.segments_missing == 0, f"Resume incomplete: {r2}")
                _require(r2.resumed_segments >= 2, f"Expected resumed_segments >= 2, got {r2.resumed_segments}")
                _require(_sha256_file(staging) == golden_sha, "Resumed TS SHA-256 mismatch against golden")

                target_mp4 = root / "delivered.mp4"
                delivery = deliver_recording(staging, target_mp4, container="mp4", tools=tools, delete_staging=True)
                _require(
                    delivery.ok is True and delivery.file_path is not None and delivery.file_path.is_file(),
                    f"Delivery failed: {delivery}",
                )
                _require(
                    delivery.container == "mp4" and delivery.fallback_to_ts is False,
                    f"Expected lossless mp4 delivery without fallback, got {delivery}",
                )
                metrics = probe_media(delivery.file_path, ffprobe=tools.ffprobe)
                _require(metrics.valid is True, f"Invalid FFprobe metrics: {metrics}")
                _require(metrics.video_codec == "h264" and metrics.audio_codec == "aac", f"Unexpected codecs: {metrics}")
                _require(metrics.width == 320 and metrics.height == 180, f"Unexpected dimensions: {metrics}")
                _require(metrics.duration_s is not None and metrics.duration_s >= 10.0, f"Unexpected duration: {metrics}")
                return (
                    f"VOD resume ({r2.resumed_segments}/{len(vod_segs)} segs) + lossless MP4 remux "
                    f"({metrics.width}x{metrics.height}, {metrics.duration_s:.1f}s) verified",
                    {
                        "first_run_segments": r1.segments_written,
                        "resumed_segments": r2.resumed_segments,
                        "ts_sha256_matched_golden": True,
                        "mp4_sha256": _sha256_file(delivery.file_path),
                        "ffprobe": {
                            "video_codec": metrics.video_codec,
                            "audio_codec": metrics.audio_codec,
                            "width": metrics.width,
                            "height": metrics.height,
                            "duration_s": round(metrics.duration_s, 3),
                            "bytes_size": metrics.bytes_size,
                        },
                    },
                    [],
                )
            finally:
                origin.stop()

        _record_scenario(
            results, sid="media.vod_cancel_resume_and_remux", pillar="media", kind="positive", fn=_s_vod_resume_remux
        )

        def _s_corrupt_resume() -> tuple[str, dict[str, Any], list[str]]:
            cancel_ev = threading.Event()
            origin = _LoopbackVodOrigin(vod_segs, slow_s=0.12)
            origin.on_segment_served = lambda seq: cancel_ev.set() if seq >= 2 else None
            url = origin.start()
            try:
                staging = root / "corrupt_job.ts"
                resume_json = root / "corrupt_job.resume.json"
                cfg = HlsConfig(mode="vod", segment_threads=1, proxy_mode="none", retry_backoff_base_s=0.05)
                r1 = record_hls(url, staging, cfg, cancel_event=cancel_ev, resume_state_path=resume_json)
                _require(r1.cancelled is True and resume_json.is_file(), f"Initial cancel failed: {r1}")
                raw = bytearray(staging.read_bytes())
                for i in range(max(0, len(raw) - 64), len(raw)):
                    raw[i] ^= 0xFF
                staging.write_bytes(bytes(raw))

                origin.on_segment_served = None
                origin.slow_s = 0.0
                cfg2 = HlsConfig(mode="vod", segment_threads=4, proxy_mode="none", retry_backoff_base_s=0.05)
                r2 = record_hls(url, staging, cfg2, resume_state_path=resume_json)
                _require(r2.ended_cleanly is True and r2.segments_missing == 0, f"Recovery download failed: {r2}")
                _require(r2.resumed_segments == 0, f"Corrupt partial should not be resumed (got {r2.resumed_segments})")
                _require(_sha256_file(staging) == golden_sha, "Recovered TS SHA-256 mismatch")
                return (
                    "Corrupted partial .ts tail detected via SHA-256, safely discarded, and redownloaded cleanly",
                    {"resumed_segments": r2.resumed_segments, "recovered_sha256_match": True},
                    [],
                )
            finally:
                origin.stop()

        _record_scenario(
            results,
            sid="media.failure_corrupt_resume_rejected",
            pillar="media",
            kind="failure_hunt",
            fn=_s_corrupt_resume,
        )

        def _s_gap_isolation() -> tuple[str, dict[str, Any], list[str]]:
            origin = _LoopbackVodOrigin(vod_segs, missing_seqs={2})
            url = origin.start()
            try:
                staging = root / "gap_job.ts"
                cfg = HlsConfig(
                    mode="vod",
                    segment_threads=4,
                    segment_max_attempts=2,
                    proxy_mode="none",
                    retry_backoff_base_s=0.02,
                )
                r = record_hls(url, staging, cfg)
                _require(r.segments_missing == 1 and len(r.gaps) == 1, f"Gap not isolated: {r}")
                _require(r.segments_written == len(vod_segs) - 1, f"Unexpected segments_written: {r}")
                delivery = deliver_recording(
                    staging, root / "gap_out.mp4", container="mp4", tools=tools, delete_staging=True
                )
                _require(delivery.ok is True, f"Gap delivery failed: {delivery}")
                verdict = grade_recording(r, delivery)
                _require(verdict.grade != "COMPLETE", f"Expected degraded grade on missing segment, got {verdict.grade}")
                return (
                    f"HTTP 404 segment gap isolated without crash and graded as {verdict.grade}",
                    {
                        "segments_written": r.segments_written,
                        "segments_missing": r.segments_missing,
                        "grade": verdict.grade,
                        "reasons": list(verdict.reasons),
                    },
                    [],
                )
            finally:
                origin.stop()

        _record_scenario(
            results,
            sid="media.failure_404_gap_isolation",
            pillar="media",
            kind="failure_hunt",
            fn=_s_gap_isolation,
        )


def _run_cli_pillar(results: list[ScenarioResult], out_dir: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="natslive_acc_cli_") as td:
        root = Path(td)
        data_dir = root / "data"
        media_dir = root / "media"
        data_dir.mkdir()
        media_dir.mkdir()
        db = AppDB(data_dir)
        db.set_settings({"output_dir": str(media_dir)})
        db.close()

        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONUTF8"] = "1"
        env["NO_PROXY"] = "*"

        def _s_status_and_doctor() -> tuple[str, dict[str, Any], list[str]]:
            rc_st, out_st, err_st = _run_cmd_capture(
                [sys.executable, "-B", "-m", "recorder.cli", "--data-dir", str(data_dir), "--json", "status"],
                cwd=REPO_ROOT,
                env=env,
                timeout_s=20.0,
            )
            _require(rc_st == 0, f"--json status rc={rc_st} stderr={err_st}")
            status_payload = json.loads(out_st)

            sqlite_path = data_dir / DB_FILENAME
            before_sha = _sha256_file(sqlite_path)
            before_files = sorted(p.name for p in data_dir.iterdir())
            bundle_txt = out_dir / "cli_doctor_bundle.txt"
            rc_doc, out_doc, err_doc = _run_cmd_capture(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "recorder.cli",
                    "--data-dir",
                    str(data_dir),
                    "--json",
                    "doctor",
                    "--read-only",
                    "--bundle",
                ],
                cwd=REPO_ROOT,
                env=env,
                timeout_s=20.0,
            )
            _require(rc_doc in (0, 1), f"doctor unexpected rc={rc_doc} stderr={err_doc}")
            doc_payload = json.loads(out_doc)
            after_sha = _sha256_file(sqlite_path)
            after_files = sorted(p.name for p in data_dir.iterdir())
            _require(before_sha == after_sha, "doctor --read-only mutated app.sqlite")
            _require(before_files == after_files, f"doctor --read-only created sidecars: {before_files} -> {after_files}")
            bundle_content = str(doc_payload.get("bundle") or doc_payload.get("bundle_text") or out_doc)
            bundle_txt.write_text(sanitize_evidence_text(bundle_content), encoding="utf-8")
            _require(bundle_txt.stat().st_size > 20, "doctor --bundle output unexpectedly empty")
            return (
                "CLI --json status and --json doctor --read-only --bundle verified with bit-identical SQLite",
                {
                    "status_keys": sorted(status_payload.keys()),
                    "doctor_rc": rc_doc,
                    "doctor_keys": sorted(doc_payload.keys()),
                    "sqlite_unchanged": True,
                    "bundle_sha256": _sha256_file(bundle_txt),
                },
                [bundle_txt.name],
            )

        _record_scenario(
            results,
            sid="cli.status_and_doctor_readonly_bundle",
            pillar="cli",
            kind="positive",
            fn=_s_status_and_doctor,
        )

        def _s_invalid_proxy_redaction() -> tuple[str, dict[str, Any], list[str]]:
            s_socks = "SECRET_SOCKS_99"
            s_nfkc = "SECRET_NFKC_88"
            cases = [
                ("socks5", f"socks5://user:{s_socks}@127.0.0.1:1080", s_socks),
                ("nfkc", f"http://user:{s_nfkc}\uff20proxy.example.com:8080", s_nfkc),
            ]
            verified_cases: list[dict[str, Any]] = []
            for label, bad_url, secret in cases:
                # 1) Direct proxy resolver check
                try:
                    resolve_proxy_for_url("https://api.example.com/", proxy_mode="custom", proxy_url=bad_url)
                    raise AcceptanceAssertionError(f"Expected ProxyConfigError for {label}")
                except ProxyConfigError as exc:
                    red = redact_error(exc)
                    _require(secret not in red and secret not in str(exc), f"Secret leaked in resolver ({label}): {red}")

                # 2) Real CLI subprocesses (doctor --read-only --bundle + record) against DB with raw invalid proxy
                sub_dir = root / f"proxy_cli_{label}"
                sub_dir.mkdir()
                sub_db = AppDB(sub_dir)
                sub_db.set_settings({"output_dir": str(media_dir)})
                sub_db.close()
                conn = sqlite3.connect(str(sub_dir / DB_FILENAME))
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                        ("proxy_mode", json.dumps("custom"), 0.0),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                        ("proxy_url", json.dumps(bad_url), 0.0),
                    )
                    conn.commit()
                finally:
                    conn.close()

                rc_d, out_d, err_d = _run_cmd_capture(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "recorder.cli",
                        "--data-dir",
                        str(sub_dir),
                        "--json",
                        "doctor",
                        "--read-only",
                        "--bundle",
                    ],
                    cwd=REPO_ROOT,
                    env=env,
                    timeout_s=20.0,
                )
                _require(rc_d in (0, 1), f"CLI doctor failed unexpectedly ({label}): rc={rc_d}")
                _require(secret not in out_d and secret not in err_d, f"Secret leaked in CLI doctor ({label})")

                rc_r, out_r, err_r = _run_cmd_capture(
                    [
                        sys.executable,
                        "-B",
                        "-m",
                        "recorder.cli",
                        "--data-dir",
                        str(sub_dir),
                        "--json",
                        "record",
                        "18326",
                    ],
                    cwd=REPO_ROOT,
                    env=env,
                    timeout_s=20.0,
                )
                _require(rc_r != 0, f"CLI record unexpectedly succeeded with invalid proxy ({label})")
                _require(secret not in out_r and secret not in err_r, f"Secret leaked in CLI record ({label})")
                verified_cases.append(
                    {"case": label, "resolver_error": red, "doctor_rc": rc_d, "record_rc": rc_r, "secret_leaked": False}
                )
            return (
                "Invalid socks5 and NFKC proxy credentials rejected across resolver + real CLI doctor/record with zero leakage",
                {"cases": verified_cases},
                [],
            )

        _record_scenario(
            results,
            sid="cli.failure_invalid_proxy_zero_leak",
            pillar="cli",
            kind="failure_hunt",
            fn=_s_invalid_proxy_redaction,
        )


def _run_desktop_pillar(results: list[ScenarioResult]) -> None:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    env["NO_PROXY"] = "*"
    env["QT_QPA_PLATFORM"] = "offscreen"

    probe_code = r"""
import json, re, sys, tempfile
from pathlib import Path
from PySide6 import QtCore as C
from PySide6 import QtGui as G
from PySide6 import QtWidgets as W
from desktop import chrome, dialogs, services, theme, widgets, window as win_mod

repo_root = Path(sys.argv[1])
app = W.QApplication.instance() or W.QApplication(["acceptance"])
with tempfile.TemporaryDirectory(prefix="natslive_acc_qt_") as td:
    root = Path(td)
    data_dir = root / "data"
    out_dir = root / "out"
    data_dir.mkdir()
    out_dir.mkdir()
    staging = out_dir / ".natslive_staging"
    staging.mkdir()
    cancelled_ts = staging / ("a" * 32 + ".ts")
    cancelled_ts.write_bytes(b"\x47" * 376)

    class _StubSource:
        def fetch_schedule(self, *args, **kwargs):
            return [], {}
        def close(self):
            return None

    backend = services.DesktopBackend(data_dir, offline=False, repo_root=repo_root, source=_StubSource())
    backend.db.set_settings({"output_dir": str(out_dir)})
    theme.apply_theme(app, "dark")
    win = win_mod.Window(backend, offline=False)
    try:
        win.show()
        app.processEvents()
        expected_tabs = ("schedule", "past", "booked", "library", "notices")
        tab_states = {}
        for tab in expected_tabs:
            win.set_tab(tab)
            app.processEvents()
            tab_states[tab] = {"key": win.key, "tab": win.tab}

        monitor_bar_height = int(win.monitor_bar.height())
        all_tabs_focusable = (
            len(win.tab_buttons) == 5
            and set(win.tab_buttons.keys()) == set(expected_tabs)
            and all(
                (btn.focusPolicy() == C.Qt.StrongFocus) and (not btn.autoExclusive())
                for btn in win.tab_buttons.values()
            )
        )
        qss_dark = theme.build_qss("dark")
        qss_cached = qss_dark is theme.build_qss("dark")
        dlg_rule_match = re.search(r"QDialog\s*\{([^}]*)\}", qss_dark)
        qdialog_has_border_radius = bool(dlg_rule_match and "border-radius" in dlg_rule_match.group(1))
        has_active_streams_bar = hasattr(win, "active_streams_bar")
        has_unfollow_btn = hasattr(win, "unfollow_btn")
        frameless_main = isinstance(win, chrome.FramelessMainWindow) and hasattr(win, "window_controls")
        task_subtabs = sorted(win.task_subtab_buttons.keys())
        default_camera_val = str(backend.get_setting("default_camera") or "")

        loc_ok = backend.resolve_notice_location({"job_id": "a" * 32})
        loc_fallback = backend.resolve_notice_location({"job_id": "b" * 32})
        loc_none = backend.resolve_notice_location({"title": "普通系统提示"})

        dlg = dialogs.build_settings_dialog(win, win)
        dlg.show()
        app.processEvents()
        dlg_height = dlg.height()
        settings_headers = len(dlg.findChildren(W.QFrame, "dialog_header"))
        settings_titlebars = len(dlg.findChildren(W.QFrame, "window_titlebar"))
        settings_frameless = isinstance(dlg, chrome.FramelessDialog) and (dlg.graphicsEffect() is None)
        settings_labels = " ".join(lbl.text() for lbl in dlg.findChildren(W.QLabel))
        idx_custom = dlg.proxy_mode_combo.findData("custom")
        dlg.proxy_mode_combo.setCurrentIndex(idx_custom)
        dlg.proxy_url_edit.setText("socks5://alice:UI_SECRET_77@127.0.0.1:1080")
        dlg.save_btn.click()
        app.processEvents()
        proxy_err = {
            "severity": dlg.msg_lbl.severity(),
            "text": dlg.msg_lbl.text(),
            "tooltip": dlg.msg_lbl.toolTip(),
            "saved_mode": backend.get_setting("proxy_mode"),
            "leaked_secret": ("UI_SECRET_77" in dlg.msg_lbl.text()) or ("UI_SECRET_77" in dlg.msg_lbl.toolTip()),
        }
        dlg.close()
        app.processEvents()

        add_dlg = dialogs.build_add_episode_dialog(win, win)
        add_headers = len(add_dlg.findChildren(W.QFrame, "dialog_header"))
        add_titlebars = len(add_dlg.findChildren(W.QFrame, "window_titlebar"))
        add_text = " ".join(
            [lbl.text() for lbl in add_dlg.findChildren(W.QLabel)]
            + [add_dlg.ref_edit.placeholderText()]
        )
        add_dlg.close()
        app.processEvents()

        theme.apply_theme(app, "light")
        msg_dlg = widgets.build_message_dialog(
            win, "停止录制", "确定要停止吗？", severity="warning", confirm_text="停止录制", cancel_text="继续录制", danger=True
        )
        msg_dlg.show()
        app.processEvents()
        msg_img = msg_dlg.grab().toImage().convertToFormat(G.QImage.Format_RGB32)
        mw, mh = msg_img.width(), msg_img.height()
        corner_min_luma = min(
            msg_img.pixelColor(cx, cy).red() + msg_img.pixelColor(cx, cy).green() + msg_img.pixelColor(cx, cy).blue()
            for cx, cy in ((0, 0), (1, 1), (mw - 1, 0), (mw - 2, 1), (0, mh - 1), (mw - 1, mh - 1))
        )
        msg_dlg.close()
        app.processEvents()

        contrast_results = {}
        for mode_name in ("dark", "light"):
            tok = theme.TOKENS[mode_name]
            ratio_primary = theme.contrast_ratio(tok["text-primary"], tok["bg-layer"])
            ratio_secondary = theme.contrast_ratio(tok["text-secondary"], tok["bg-layer"])
            contrast_results[mode_name] = {
                "primary": round(ratio_primary, 2),
                "secondary": round(ratio_secondary, 2),
                "aa_pass": ratio_primary >= 4.5 and ratio_secondary >= 4.5,
            }

        print(json.dumps({
            "tabs": tab_states,
            "monitor_bar_height": monitor_bar_height,
            "all_tabs_focusable": all_tabs_focusable,
            "qss_cached": qss_cached,
            "qdialog_has_border_radius": qdialog_has_border_radius,
            "has_active_streams_bar": has_active_streams_bar,
            "has_unfollow_btn": has_unfollow_btn,
            "frameless_main": frameless_main,
            "settings_frameless": settings_frameless,
            "dialog_titlebars_count": [settings_titlebars, add_titlebars],
            "corner_min_luma": corner_min_luma,
            "task_subtabs": task_subtabs,
            "default_camera": default_camera_val,
            "dialog_headers_count": settings_headers + add_headers,
            "vod_jargon_in_settings": "VOD" in settings_labels,
            "gid_jargon_in_add": "GID" in add_text,
            "notice_jump_staging": bool(loc_ok and loc_ok.get("kind") == "staging" and loc_ok.get("file") == cancelled_ts),
            "notice_jump_fallback": bool(loc_fallback and loc_fallback.get("kind") == "output" and loc_fallback.get("file") is None),
            "notice_jump_non_download_none": loc_none is None,
            "settings_height": dlg_height,
            "proxy_err": proxy_err,
            "contrast": contrast_results,
        }, ensure_ascii=False))
    finally:
        win.close()
        backend.shutdown()
        app.processEvents()
"""

    def _s_desktop_e2e() -> tuple[str, dict[str, Any], list[str]]:
        rc, out, err = _run_cmd_capture(
            [sys.executable, "-B", "-c", probe_code, str(REPO_ROOT)],
            cwd=REPO_ROOT,
            env=env,
            timeout_s=40.0,
        )
        _require(rc == 0, f"Desktop offscreen probe exited rc={rc}: {err[:600]}")
        payload = json.loads(out.strip().splitlines()[-1])
        expected_tabs = {"schedule", "past", "booked", "library", "notices"}
        _require(set(payload["tabs"].keys()) == expected_tabs, f"Unexpected tabs payload: {payload['tabs']}")
        _require(
            all(v["key"] == "" and v["tab"] == tab for tab, v in payload["tabs"].items()),
            f"Tab switch mismatch or stale key: {payload['tabs']}",
        )
        _require(payload["monitor_bar_height"] <= 36, f"MonitorBar too tall: {payload['monitor_bar_height']}px")
        _require(payload["all_tabs_focusable"] is True, "Not all 5 nav tabs are Tab-focusable")
        _require(payload["qss_cached"] is True, "theme.build_qss cache did not hit")
        _require(payload["qdialog_has_border_radius"] is False, "QDialog QSS still contains border-radius")
        _require(payload["has_active_streams_bar"] is False, "Deprecated active_streams_bar still present")
        _require(payload["has_unfollow_btn"] is False, "Deprecated unfollow_btn still present")
        _require(payload["frameless_main"] is True, "Main window missing FramelessMainWindow / window_controls")
        _require(payload["settings_frameless"] is True, "Settings dialog missing FramelessDialog or has graphicsEffect")
        _require(payload["dialog_titlebars_count"] == [1, 1], f"Unexpected window_titlebar counts: {payload['dialog_titlebars_count']}")
        _require(payload["corner_min_luma"] > 120, f"Black/dark corner artifact detected (luma={payload['corner_min_luma']})")
        _require(
            payload["task_subtabs"] == ["active", "attention", "queued", "scheduled"],
            f"Unexpected Task Hub subtabs: {payload['task_subtabs']}",
        )
        _require(payload["default_camera"] == "both", f"Expected default_camera='both', got {payload['default_camera']}")
        _require(payload["dialog_headers_count"] == 0, f"Redundant dialog_header found: {payload['dialog_headers_count']}")
        _require(payload["vod_jargon_in_settings"] is False, "VOD jargon leaked into Settings dialog")
        _require(payload["gid_jargon_in_add"] is False, "GID jargon leaked into Add Episode dialog")
        _require(payload["notice_jump_staging"] is True, f"Notice jump staging failed: {payload}")
        _require(payload["notice_jump_fallback"] is True, f"Notice jump fallback failed: {payload}")
        _require(payload["notice_jump_non_download_none"] is True, f"Non-download notice should be None: {payload}")
        _require(payload["settings_height"] <= 600, f"Settings dialog too tall: {payload['settings_height']}px")
        _require(payload["proxy_err"]["severity"] == "error", f"Expected proxy error severity: {payload['proxy_err']}")
        _require(payload["proxy_err"]["leaked_secret"] is False, f"Proxy secret leaked: {payload['proxy_err']}")
        _require(payload["proxy_err"]["saved_mode"] != "custom", f"Invalid proxy was saved: {payload['proxy_err']}")
        _require(payload["contrast"]["dark"]["aa_pass"] is True, f"Dark WCAG AA failed: {payload['contrast']}")
        _require(payload["contrast"]["light"]["aa_pass"] is True, f"Light WCAG AA failed: {payload['contrast']}")
        return (
            f"Offscreen PySide6 GUI tabs, UX invariants (MonitorBar {payload['monitor_bar_height']}px, "
            f"0 dialog_header, 5 focusable tabs), notice jump, proxy rejection, height ({payload['settings_height']}px), "
            "and dark/light WCAG AA contrast verified",
            payload,
            [],
        )

    _record_scenario(
        results,
        sid="desktop.window_proxy_notice_and_contrast",
        pillar="desktop",
        kind="failure_hunt",
        fn=_s_desktop_e2e,
    )

    live_win32_code = r"""
import ctypes as ct, json, sys, tempfile, time
from pathlib import Path
from PySide6 import QtCore as C
from PySide6 import QtWidgets as W
from desktop import chrome, services, theme, widgets, window as win_mod, windows

repo_root = Path(sys.argv[1])
user32 = ct.windll.user32
gdi32 = ct.windll.gdi32
if not user32.GetDesktopWindow():
    print(json.dumps({"skipped": "no_desktop"}))
    sys.exit(0)

def _pump(app, rounds=10):
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.015)

def _print_window_corner_min_luma(hwnd):
    r = windows._RECT()
    if not user32.GetWindowRect(ct.c_void_p(hwnd), ct.byref(r)):
        return -1
    w = max(1, int(r.right - r.left))
    h = max(1, int(r.bottom - r.top))
    hdc_win = user32.GetWindowDC(ct.c_void_p(hwnd))
    hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
    hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old = gdi32.SelectObject(hdc_mem, hbmp)
    try:
        # PW_RENDERFULLCONTENT = 2 captures real DWM-rendered window pixels
        user32.PrintWindow(ct.c_void_p(hwnd), hdc_mem, 2)
        class BITMAPINFOHEADER(ct.Structure):
            _fields_ = [
                ("biSize", ct.c_uint32), ("biWidth", ct.c_int32), ("biHeight", ct.c_int32),
                ("biPlanes", ct.c_uint16), ("biBitCount", ct.c_uint16), ("biCompression", ct.c_uint32),
                ("biSizeImage", ct.c_uint32), ("biXPelsPerMeter", ct.c_int32), ("biYPelsPerMeter", ct.c_int32),
                ("biClrUsed", ct.c_uint32), ("biClrImportant", ct.c_uint32),
            ]
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ct.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        buf = (ct.c_ubyte * (w * h * 4))()
        gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ct.byref(bmi), 0)
        # Inspect inner corner pixels (2px-6px inset avoids Win11 1px transparent anti-aliased corner clip)
        pts = [(2, 2), (4, 4), (w - 3, 2), (w - 5, 4), (2, h - 3), (w - 3, h - 3)]
        lumas = []
        for x, y in pts:
            idx = (y * w + x) * 4
            b, g, red = int(buf[idx]), int(buf[idx + 1]), int(buf[idx + 2])
            lumas.append(red + g + b)
        return min(lumas) if lumas else -1
    finally:
        gdi32.SelectObject(hdc_mem, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc_mem)
        user32.ReleaseDC(ct.c_void_p(hwnd), hdc_win)

app = W.QApplication.instance() or W.QApplication(["acceptance_win32"])
with tempfile.TemporaryDirectory(prefix="natslive_acc_win32_") as td:
    root = Path(td)
    data_dir = root / "data"
    out_dir = root / "out"
    data_dir.mkdir()
    out_dir.mkdir()

    class _StubSource:
        def fetch_schedule(self, *args, **kwargs):
            return [], {}
        def close(self):
            return None

    backend = services.DesktopBackend(data_dir, offline=False, repo_root=repo_root, source=_StubSource())
    backend.db.set_settings({"output_dir": str(out_dir)})
    theme.apply_theme(app, "light")
    win = win_mod.Window(backend, offline=False)
    win2 = None
    try:
        win.show()
        _pump(app, 12)
        hwnd = int(win.winId())
        init_wh = [win.width(), win.height()]
        init_frame_wh = [win.frameGeometry().width(), win.frameGeometry().height()]

        get_long = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        get_long.restype = ct.c_ssize_t
        get_long.argtypes = [ct.c_void_p, ct.c_int]
        style = int(get_long(ct.c_void_p(hwnd), -16))
        style_ok = (
            (style & 0x80000000) == 0  # WS_POPUP cleared
            and bool(style & 0x00C00000)  # WS_CAPTION
            and bool(style & 0x00080000)  # WS_SYSMENU
            and bool(style & 0x00040000)  # WS_THICKFRAME
            and bool(style & 0x00020000)  # WS_MINIMIZEBOX
            and bool(style & 0x00010000)  # WS_MAXIMIZEBOX
        )

        # Synthetic WM_NCHITTEST matrix using lParam (independent of physical cursor position)
        dpr = float(win.devicePixelRatioF() or 1.0)
        def _hit_client_logical(lx, ly):
            pt = windows._POINT(int(round(lx * dpr)), int(round(ly * dpr)))
            user32.ClientToScreen(ct.c_void_p(hwnd), ct.byref(pt))
            lp = (pt.x & 0xFFFF) | ((pt.y & 0xFFFF) << 16)
            return int(user32.SendMessageW(ct.c_void_p(hwnd), windows.WM_NCHITTEST, 0, lp))

        max_tl = win.window_controls.max_btn.mapTo(win, C.QPoint(0, 0))
        max_w, max_h = win.window_controls.max_btn.width(), win.window_controls.max_btn.height()
        min_tl = win.window_controls.min_btn.mapTo(win, C.QPoint(0, 0))
        close_tl = win.window_controls.close_btn.mapTo(win, C.QPoint(0, 0))
        set_tl = win.settings_btn.mapTo(win, C.QPoint(0, 0))
        r_win = windows._RECT()
        user32.GetWindowRect(ct.c_void_p(hwnd), ct.byref(r_win))
        def _hit_screen(sx, sy):
            lp = (sx & 0xFFFF) | ((sy & 0xFFFF) << 16)
            return int(user32.SendMessageW(ct.c_void_p(hwnd), windows.WM_NCHITTEST, 0, lp))

        hittest = {
            "left": _hit_screen(r_win.left + 1, (r_win.top + r_win.bottom) // 2),
            "top": _hit_screen((r_win.left + r_win.right) // 2, r_win.top + 1),
            "max_center": _hit_client_logical(max_tl.x() + max_w // 2, max_tl.y() + max_h // 2),
            "max_neighbor_left": _hit_client_logical(min_tl.x() + 18, min_tl.y() + 15),
            "max_neighbor_right": _hit_client_logical(close_tl.x() + 18, close_tl.y() + 15),
            "max_neighbor_below": _hit_client_logical(max_tl.x() + max_w // 2, max_tl.y() + max_h + 24),
            "settings_btn": _hit_client_logical(set_tl.x() + 16, set_tl.y() + 16),
            "caption_empty": _hit_client_logical(win.width() // 2, 16),
        }

        # Resize -> Maximize -> Restore (exact 940x620) -> Maximize -> Close -> Relaunch -> Restore (exact 940x620)
        win.resize(940, 620)
        _pump(app, 10)
        resized_wh = [win.width(), win.height()]
        win.showMaximized()
        _pump(app, 10)
        saved_normal_wh = [win.saved_normal_geometry().width(), win.saved_normal_geometry().height()]
        win.showNormal()
        _pump(app, 10)
        restored_wh = [win.width(), win.height()]

        # Maximize again and close while maximized so closeEvent persists maximized=True & 940x620
        win.showMaximized()
        _pump(app, 10)
        win._quitting = True
        win.close()
        persisted_state = backend.get_setting("window_state")
        backend.shutdown()
        _pump(app, 6)
        backend2 = services.DesktopBackend(data_dir, offline=False, repo_root=repo_root, source=_StubSource())
        win2 = win_mod.Window(backend2, offline=False)
        win2.show()
        _pump(app, 10)
        relaunch_is_max = bool(win2.isMaximized())
        relaunch_saved_wh = [win2.saved_normal_geometry().width(), win2.saved_normal_geometry().height()]
        win2.showNormal()
        _pump(app, 10)
        relaunch_restored_wh = [win2.width(), win2.height()]

        # Live Win32 PrintWindow corner-pixel verification on light-mode FramelessDialog
        msg_dlg = widgets.build_message_dialog(
            win2, "停止录制", "确定要停止当前录制吗？", severity="warning", confirm_text="停止录制", cancel_text="继续录制", danger=True
        )
        msg_dlg.show()
        _pump(app, 10)
        dlg_hwnd = int(msg_dlg.winId())
        dlg_style = int(get_long(ct.c_void_p(dlg_hwnd), -16))
        dlg_corner_min_luma = _print_window_corner_min_luma(dlg_hwnd)
        dlg_height = msg_dlg.height()
        dlg_titlebars = len(msg_dlg.findChildren(W.QFrame, "window_titlebar"))
        dlg_headers = len(msg_dlg.findChildren(W.QFrame, "dialog_header"))
        msg_dlg.close()
        _pump(app, 6)

        print(json.dumps({
            "platform": app.platformName(),
            "dpr": round(dpr, 2),
            "init_wh": init_wh,
            "init_frame_wh": init_frame_wh,
            "style_ok": style_ok,
            "hittest": hittest,
            "resized_wh": resized_wh,
            "saved_normal_wh": saved_normal_wh,
            "persisted_wh": [persisted_state.get("width"), persisted_state.get("height")],
            "persisted_max": bool(persisted_state.get("maximized")),
            "restored_wh": restored_wh,
            "relaunch_is_max": relaunch_is_max,
            "relaunch_saved_wh": relaunch_saved_wh,
            "relaunch_restored_wh": relaunch_restored_wh,
            "dlg_popup_cleared": (dlg_style & 0x80000000) == 0,
            "dlg_corner_min_luma": dlg_corner_min_luma,
            "dlg_height": dlg_height,
            "dlg_titlebars": dlg_titlebars,
            "dlg_headers": dlg_headers,
        }, ensure_ascii=False))
    finally:
        if win2 is not None:
            win2._quitting = True
            win2.close()
            win2.backend.shutdown()
        win._quitting = True
        win.close()
        backend.shutdown()
        _pump(app, 4)
"""

    def _s_desktop_win32_live() -> tuple[str, dict[str, Any], list[str]]:
        if sys.platform != "win32" or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            raise AcceptanceSkip("Live Win32 DWM desktop scenario requires native Windows GUI session")
        live_env = dict(os.environ)
        live_env.pop("QT_QPA_PLATFORM", None)
        live_env["PYTHONDONTWRITEBYTECODE"] = "1"
        live_env["PYTHONUTF8"] = "1"
        live_env["NO_PROXY"] = "*"
        rc, out, err = _run_cmd_capture(
            [sys.executable, "-B", "-c", live_win32_code, str(REPO_ROOT)],
            cwd=REPO_ROOT,
            env=live_env,
            timeout_s=45.0,
        )
        _require(rc == 0, f"Live Win32 GUI probe exited rc={rc}: {err[:600]}")
        payload = json.loads(out.strip().splitlines()[-1])
        if payload.get("skipped"):
            raise AcceptanceSkip(f"Live Win32 desktop unavailable: {payload['skipped']}")
        _require(payload["platform"].lower() == "windows", f"Expected windows QPA platform: {payload}")
        _require(
            abs(payload["init_wh"][0] - 1240) <= 1 and abs(payload["init_wh"][1] - 780) <= 1,
            f"First-frame geometry drifted from 1240x780: {payload['init_wh']}",
        )
        _require(payload["init_wh"] == payload["init_frame_wh"], f"Non-zero Qt frameMargins detected: {payload}")
        _require(payload["style_ok"] is True, f"Win32 DWM style flags invalid: {payload}")
        ht = payload["hittest"]
        _require(ht["left"] == 10 and ht["top"] == 12, f"Resize border hit-test mismatch: {ht}")
        _require(ht["max_center"] == 9, f"HTMAXBUTTON not returned on max_btn center: {ht}")
        _require(
            ht["max_neighbor_left"] == 1 and ht["max_neighbor_right"] == 1 and ht["max_neighbor_below"] == 1,
            f"HTMAXBUTTON bounding box leaked outside max_btn (breaks Win11 Snap Layouts): {ht}",
        )
        _require(ht["settings_btn"] == 1 and ht["caption_empty"] == 2, f"Caption/interactive hit-test mismatch: {ht}")
        _require(payload["resized_wh"] == [940, 620], f"Resized geometry mismatch: {payload}")
        _require(payload["saved_normal_wh"] == [940, 620], f"Maximized saved_normal_geometry drifted: {payload}")
        _require(payload["persisted_wh"] == [940, 620] and payload["persisted_max"] is True, f"Persisted window_state drifted: {payload}")
        _require(payload["restored_wh"] == [940, 620], f"Restored geometry drifted: {payload}")
        _require(
            payload["relaunch_is_max"] is True
            and payload["relaunch_saved_wh"] == [940, 620]
            and payload["relaunch_restored_wh"] == [940, 620],
            f"Relaunch maximize->restore round-trip drifted: {payload}",
        )
        _require(payload["dlg_popup_cleared"] is True, f"Dialog still has WS_POPUP: {payload}")
        _require(payload["dlg_headers"] == 0 and payload["dlg_titlebars"] == 1, f"Dialog chrome invariant failed: {payload}")
        _require(payload["dlg_height"] <= 600, f"Dialog too tall: {payload['dlg_height']}px")
        _require(payload["dlg_corner_min_luma"] > 120, f"Real PrintWindow black corner detected (luma={payload['dlg_corner_min_luma']})")
        actual_dpr = float(payload.get("dpr") or 0.0)
        if abs(actual_dpr - 1.5) > 0.01:
            raise AcceptanceSkip(
                f"Live Win32 DWM checks passed at {actual_dpr}x DPR, but 150% DPI regression gate requires 1.5x DPR"
            )
        return (
            f"Live Win32 DWM frameless chrome verified at {actual_dpr}x DPR "
            f"(first-frame {payload['init_wh']}, max->restore->relaunch 940x620, exact HTMAXBUTTON bounds, "
            f"PrintWindow corner luma={payload['dlg_corner_min_luma']})",
            payload,
            [],
        )

    _record_scenario(
        results,
        sid="desktop.win32_frameless_chrome_and_geometry",
        pillar="desktop",
        kind="positive",
        fn=_s_desktop_win32_live,
    )


def build_markdown_report(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# NATSLIVE Recorder 实证验收报告",
        "",
        f"- **Schema**: `{report['schema']}`",
        f"- **UTC Timestamp**: `{report['finished_at_utc']}`",
        f"- **Overall**: `{'PASS' if report['ok'] else 'FAIL'}` "
        f"(pass={report['counts']['pass']}, fail={report['counts']['fail']}, skip={report['counts']['skip']})",
        f"- **Mode / Suite**: `{report['mode']}` / `{report['suite']}`",
        f"- **Evidence Bundle**: `{report['evidence_dir']}`",
        f"- **Git HEAD**: `{report['git']['before'].get('head') or 'UNAVAILABLE'}` "
        f"(repo_unchanged=`{report['git']['repo_unchanged']}`)",
        "",
        "## 场景验收矩阵",
        "",
        "| 场景 ID | 维度 | 类型 | 结果 | 耗时(ms) | 实证摘要 |",
        "|---|---|---|---|---:|---|",
    ]
    for sc in report["scenarios"]:
        kind_lbl = "正向交付" if sc["kind"] == "positive" else "失败探针"
        summary = sc["summary"].replace("|", "\\|")
        lines.append(
            f"| `{sc['id']}` | `{sc['pillar']}` | {kind_lbl} | **{sc['status']}** | {sc['duration_ms']} | {summary} |"
        )
    lines.extend(["", "## 独立复核证据清单（SHA-256）", ""])
    if report["artifact_checksums"]:
        for rel, digest in sorted(report["artifact_checksums"].items()):
            lines.append(f"- `{rel}` — `{digest}`")
    else:
        lines.append("- （无外部产物文件）")
    failed = [sc for sc in report["scenarios"] if sc["status"] == "FAIL"]
    if failed:
        lines.extend(["", "## 失败详情", ""])
        for sc in failed:
            lines.append(f"- **`{sc['id']}`**: `{sc['error']}`")
    lines.append("")
    return "\n".join(lines)


def run_acceptance(
    *,
    out_dir: Path,
    mode: str = "full",
    suite: str = "all",
    browser: str = "msedge",
) -> dict[str, Any]:
    out_dir = out_dir.resolve()
    repo_resolved = REPO_ROOT.resolve()
    if out_dir == repo_resolved or out_dir.is_relative_to(repo_resolved):
        raise ValueError("Output directory must be outside the repository root to avoid polluting git status")
    if out_dir.exists():
        if not out_dir.is_dir():
            raise ValueError(f"Output path exists and is not a directory: {out_dir.name}")
        if any(out_dir.iterdir()):
            raise ValueError(f"Output directory must be empty to avoid mixing stale artifacts: {out_dir.name}")
    out_dir.mkdir(parents=True, exist_ok=True)
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    git_before = _git_snapshot(REPO_ROOT)

    tools = find_ffmpeg_tools(repo_root=REPO_ROOT)
    results: list[ScenarioResult] = []
    extra_meta: dict[str, Any] = {}

    need_media = suite in ("all", "web", "security", "media")
    seg_bytes: list[bytes] = []
    if need_media:
        if not tools.available or tools.ffmpeg is None or tools.ffprobe is None:
            results.append(
                ScenarioResult(
                    id="env.ffmpeg_tools",
                    pillar="env",
                    kind="positive",
                    status="FAIL",
                    duration_ms=0,
                    summary="ffmpeg/ffprobe not found",
                    error="FFMPEG_NOT_FOUND",
                )
            )
        else:
            seg_bytes = _generate_synthetic_ts_segments(tools.ffmpeg, count=3, duration_s=2)

    if suite in ("all", "web") and seg_bytes:
        extra_meta.update(_run_web_playwright_pillar(results, out_dir, seg_bytes, mode=mode, browser=browser))
    if suite in ("all", "security") and seg_bytes:
        _run_security_pillar(results, seg_bytes)
    if suite in ("all", "media") and seg_bytes:
        _run_media_pillar(results, seg_bytes, tools)
    if suite in ("all", "cli"):
        _run_cli_pillar(results, out_dir)
    if suite in ("all", "desktop"):
        _run_desktop_pillar(results)

    git_after = _git_snapshot(REPO_ROOT)
    repo_unchanged = (
        bool(git_before.get("available"))
        and bool(git_after.get("available"))
        and bool(git_before.get("head"))
        and bool(git_before.get("status_sha256"))
        and git_before.get("head") == git_after.get("head")
        and git_before.get("status_sha256") == git_after.get("status_sha256")
    )

    produced_rel = {rel for r in results for rel in r.artifacts}
    artifact_checksums: dict[str, str] = {}
    for rel in sorted(produced_rel):
        p = out_dir / rel
        if p.is_file():
            artifact_checksums[rel] = _sha256_file(p)

    counts = {
        "pass": sum(1 for r in results if r.status == "PASS"),
        "fail": sum(1 for r in results if r.status == "FAIL"),
        "skip": sum(1 for r in results if r.status == "SKIP"),
    }
    ok = counts["fail"] == 0 and counts["pass"] > 0 and repo_unchanged

    persisted_report = sanitize_evidence_obj(
        {
            "schema": SCHEMA_VERSION,
            "ok": ok,
            "mode": mode,
            "suite": suite,
            "started_at_utc": started_at,
            "finished_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "evidence_dir": out_dir.name,
            "environment": {
                "python": sys.version.split()[0],
                "platform": sys.platform,
                "ffmpeg_source": tools.source,
                "npx_available": bool(shutil.which("npx") or shutil.which("npx.cmd")),
                **extra_meta,
            },
            "git": {
                "before": git_before,
                "after": git_after,
                "repo_unchanged": repo_unchanged,
            },
            "counts": counts,
            "scenarios": [dataclasses.asdict(r) for r in results],
            "artifact_checksums": artifact_checksums,
        }
    )

    report_json_path = out_dir / "acceptance_report.json"
    report_md_path = out_dir / "ACCEPTANCE_EVIDENCE.md"
    report_json_path.write_text(json.dumps(persisted_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_md_path.write_text(build_markdown_report(persisted_report), encoding="utf-8")

    # Return local absolute paths in memory for the caller while keeping persisted files username-free.
    returned = dict(persisted_report)
    returned["output_path"] = str(out_dir)
    returned["report_json"] = str(report_json_path)
    returned["report_md"] = str(report_md_path)
    return returned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Repeatable real-deliverable & failure-hunting acceptance harness for natslive-recorder."
    )
    parser.add_argument("--mode", choices=("full", "quick"), default="full", help="full includes Playwright MCP Edge")
    parser.add_argument(
        "--suite",
        choices=("all", "web", "security", "media", "cli", "desktop"),
        default="all",
        help="Run all pillars or a single pillar",
    )
    parser.add_argument("--browser", default="msedge", help="Browser channel for @playwright/mcp (default: msedge)")
    parser.add_argument(
        "--out-dir",
        default="",
        help="Empty output directory for evidence bundle (default: fresh %TEMP%/natslive-acceptance-<stamp>)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    if args.out_dir:
        out_dir = Path(args.out_dir)
    else:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out_dir = Path(tempfile.gettempdir()) / f"natslive-acceptance-{stamp}"

    report = run_acceptance(out_dir=out_dir, mode=args.mode, suite=args.suite, browser=args.browser)
    if args.as_json:
        print(
            json.dumps(
                {
                    "ok": report["ok"],
                    "counts": report["counts"],
                    "repo_unchanged": report["git"]["repo_unchanged"],
                    "evidence_dir": report["evidence_dir"],
                    "report_json": report["report_json"],
                    "report_md": report["report_md"],
                    "scenarios": [
                        {"id": s["id"], "kind": s["kind"], "status": s["status"], "summary": s["summary"]}
                        for s in report["scenarios"]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"ACCEPTANCE {'PASS' if report['ok'] else 'FAIL'} — {report['counts']}")
        for s in report["scenarios"]:
            print(f"  [{s['status']}] ({s['kind']}) {s['id']} — {s['summary']} ({s['duration_ms']}ms)")
        print(f"Evidence JSON: {report['report_json']}")
        print(f"Evidence MD:   {report['report_md']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
