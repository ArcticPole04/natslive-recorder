"""Read-only segment speed probe (TLS via local proxy, 3 sequential segments).

Breaks latency into TCP-proxy connect, CONNECT, TLS handshake, TTFB and body
download. Reads at most 1 MB per segment. Never prints full URLs or credentials.
"""
from __future__ import annotations

import argparse
import base64
import json
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from recorder import cli as C  # noqa: E402

UA = "research-speed-probe/1.0"


def throughput_mbps(nbytes: int, seconds: float) -> float:
    if seconds <= 0:
        return 0.0
    return round(nbytes * 8 / seconds / 1_000_000, 3)


def redact(url: str) -> dict:
    u = urllib.parse.urlparse(url)
    parts = [p for p in u.path.split("/") if p]
    return {"host": u.hostname, "path_depth": len(parts),
            "has_query": bool(u.query)}


def proxy_from_env() -> dict | None:
    raw = None
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        import os
        raw = os.environ.get(key)
        if raw:
            break
    if not raw:
        return None
    u = urllib.parse.urlparse(raw)
    auth = None
    if u.username:
        auth = "Basic " + base64.b64encode(f"{u.username}:{u.password or ''}".encode()).decode()
    return {"host": u.hostname, "port": u.port or 8080, "auth": auth}


def fetch_playlist(url: str, opener) -> str:
    with opener.open(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
        return r.read(200_000).decode("utf-8", "ignore")


def timed_get(url: str, max_bytes: int = 1_048_576, timeout: float = 20.0,
              mode: str = "proxy") -> dict:
    parsed = urllib.parse.urlparse(url)
    host, port = parsed.hostname, parsed.port or 443
    path = parsed.path + (("?" + parsed.query) if parsed.query else "")
    if mode not in ("proxy", "direct"):
        return {"error": f"BAD_MODE: {mode}", "host": host, "mode": mode}
    proxy = None
    if mode == "proxy":
        proxy = proxy_from_env()
        if not proxy:
            return {"error": "PROXY_FAILED: NO_PROXY", "host": host, "mode": mode}
    t0 = time.monotonic()
    try:
        if mode == "direct":
            raw_sock = socket.create_connection((host, port), timeout=timeout)
            t1 = t2 = time.monotonic()
        else:
            raw_sock = socket.create_connection((proxy["host"], proxy["port"]), timeout=timeout)
            t1 = time.monotonic()
            req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            if proxy["auth"]:
                req += f"Proxy-Authorization: {proxy['auth']}\r\n"
            raw_sock.sendall((req + "\r\n").encode("latin-1"))
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = raw_sock.recv(4096)
                if not chunk:
                    raise OSError("proxy closed CONNECT")
                head += chunk
            t2 = time.monotonic()
            if b" 200 " not in head.split(b"\r\n", 1)[0]:
                raise OSError(f"CONNECT failed: {head.splitlines()[0][:60]!r}")
        ctx = ssl.create_default_context()
        tls = ctx.wrap_socket(raw_sock, server_hostname=host)
        t3 = time.monotonic()
        tls.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {UA}\r\n"
                     f"Connection: close\r\n\r\n").encode("latin-1"))
        t4 = time.monotonic()
        first = tls.recv(1)
        t5 = time.monotonic()
        resp = first
        while b"\r\n\r\n" not in resp:
            chunk = tls.recv(4096)
            if not chunk:
                break
            resp += chunk
        header, _, rest = resp.partition(b"\r\n\r\n")
        status = int(header.split(b" ")[1]) if header.split(b" ")[1:2] else 0
        body = rest
        body_start = time.monotonic()
        while len(body) < max_bytes:
            chunk = tls.recv(min(65536, max_bytes - len(body)))
            if not chunk:
                break
            body += chunk
        body_end = time.monotonic()
        tls.close()
        return {
            "host": host,
            "mode": mode,
            "status": status,
            "bytes": len(body),
            "tcp_proxy_ms": round((t1 - t0) * 1000, 1),
            "connect_ms": round((t2 - t1) * 1000, 1),
            "tls_ms": round((t3 - t2) * 1000, 1),
            "ttfb_ms": round((t5 - t4) * 1000, 1),
            "body_ms": round((body_end - body_start) * 1000, 1),
            "total_ms": round((body_end - t0) * 1000, 1),
            "body_mbps": throughput_mbps(len(body), body_end - body_start),
        }
    except (OSError, ssl.SSLError, ValueError) as exc:
        prefix = "DIRECT_FAILED" if mode == "direct" else "PROXY_FAILED"
        return {"host": host, "mode": mode, "error": f"{prefix}: {type(exc).__name__}"}


def episode_gid(value) -> str:
    """ArchiveDetail expects a GraphQL gid, not the numeric episode id."""
    s = str(value)
    if not s.isdigit():
        return s
    return base64.b64encode(f"Episode-{s}".encode()).decode()


def pick_segments(episode_id, preferred: str, count: int) -> tuple[list[str], dict]:
    cfg = C.load_config(C.ROOT / "recorder" / "config.toml")
    client = C.make_source(cfg, C.make_tokens(cfg))
    desc = client.resolve_archive(episode_gid(episode_id), preferred)
    opener = urllib.request.build_opener()
    master = fetch_playlist(desc.url, opener)
    lines = [ln.strip() for ln in master.splitlines() if ln.strip() and not ln.startswith("#")]
    if lines and "#EXTINF" not in master:
        media_url = urllib.parse.urljoin(desc.url, lines[0])
        media = fetch_playlist(media_url, opener)
        base = media_url
    else:
        base = desc.url
        media = master
    segs = [urllib.parse.urljoin(base, ln.strip()) for ln in media.splitlines()
            if ln.strip() and not ln.startswith("#")]
    if not segs:
        raise RuntimeError("no segments in archive playlist")
    if len(segs) <= count:
        chosen = segs
    else:
        step = max(1, len(segs) // count)
        chosen = [segs[i * step] for i in range(count)]
    meta = {"episode": episode_id, "title": desc.title, "total_segments": len(segs),
            "host": urllib.parse.urlparse(base).hostname}
    return chosen, meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--episode", type=int, default=18280)
    ap.add_argument("--preferred", default="main")
    ap.add_argument("--count", type=int, default=3)
    ap.add_argument("--max-bytes", type=int, default=1_048_576)
    ap.add_argument("--out-dir", default="")
    ap.add_argument("--direct", action="store_true", help="bypass the local proxy (test process only)")
    args = ap.parse_args()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = Path(args.out_dir) if args.out_dir else C.ROOT / "logs" / "live" / f"{stamp}_speed"
    out.mkdir(parents=True, exist_ok=True)
    try:
        segs, meta = pick_segments(args.episode, args.preferred, args.count)
    except Exception as exc:
        result = {"status": "BLOCKED", "error": type(exc).__name__}
        (out / "speed.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False))
        return 2
    samples = []
    mode = "direct" if args.direct else "proxy"
    for url in segs:
        rec = timed_get(url, args.max_bytes, mode=mode)
        rec["redacted"] = redact(url)
        samples.append(rec)
        print(json.dumps({k: rec.get(k) for k in ("mode", "host", "status", "bytes", "tls_ms",
                                                  "ttfb_ms", "body_ms", "body_mbps", "error")}, ensure_ascii=False))
    result = {"status": "OK", "ts": datetime.now(UTC).isoformat(), "mode": mode, "meta": meta,
              "samples": samples}
    (out / "speed.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"SAVED {out / 'speed.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
