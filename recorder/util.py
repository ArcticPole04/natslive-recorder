"""Shared helpers: atomic writes, hashing, redacted JSON logging."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
import traceback
import uuid
from pathlib import Path
from urllib.parse import urlsplit

_SECRET_PATTERNS = [
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.]{20,}", re.IGNORECASE),
    re.compile(r"refresh[_A-Za-z]*token[\"'=:\s]+[A-Za-z0-9_\-]{20,}", re.IGNORECASE),
]
_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
# Relative media paths seen in urllib3/Streamlink errors (e.g. "with url: /natslive/<uuid>/primary.m3u8?token=...").
# Negative lookbehind avoids eating inside absolute URLs, Windows paths, or ordinary words.
_REL_MEDIA_PATH_RE = re.compile(r"(?<![\w:])/[^\s\"'<>]*\.(?:m3u8|ts|m4s|mp4)(?:\?[^\s\"'<>]*)?", re.IGNORECASE)
_REL_NATSLIVE_PATH_RE = re.compile(r"(?<![\w:])/natslive/[^\s\"'<>]+", re.IGNORECASE)
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b((?:cookie|set-cookie|authorization|x-authorization|proxy-authorization|x-goog-api-key|x-api-key)"
    r"\s*[:=]\s*)(?:(?:bearer|basic)\s+)?[^\s,;]+")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(access_token|id_token|refresh_token|token|signature|sig|api_key|apikey|key)\s*([=:])\s*[A-Za-z0-9_\-\.%]{8,}")


class StorageError(RuntimeError):
    """Classified write failure (never silently swallowed by callers)."""

    def __init__(self, kind: str, path: str, detail: str = ""):
        super().__init__(f"{kind}: {path}: {detail}")
        self.kind = kind
        self.path = path
        self.detail = detail


def _inject_fault() -> None:
    """Test-only fault injection; production default is unset/disabled."""
    mode = os.environ.get("P1_FAULT_INJECT", "").strip().upper()
    if mode == "ENOSPC":
        raise OSError(28, "No space left on device (injected)")
    if mode == "WRITE_FAIL":
        raise OSError(5, "write failed (injected)")


def _classify_os_error(e: OSError) -> str:
    return "DISK_FULL" if getattr(e, "errno", None) == 28 else "WRITE_FAILED"


def utc_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_file(path: str | Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def read_json(path: str | Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: str | Path, data: dict, *, compact=False) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".tmp{uuid.uuid4().hex}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=None if compact else 2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        _inject_fault()
        os.replace(tmp, p)
    except OSError as e:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise StorageError(_classify_os_error(e), str(p), str(e)) from e


def append_jsonl(path: str | Path, record: dict) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(p, "a", encoding="utf-8", newline="\n") as f:
            _inject_fault()
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        raise StorageError(_classify_os_error(e), str(p), str(e)) from e


def _redact_url(match) -> str:
    try:
        parts = urlsplit(match.group(0))
        return f"{parts.scheme}://{parts.hostname or ''}/…[URL_REDACTED]"
    except ValueError:
        return "[URL_REDACTED]"


def redact(text: str) -> str:
    """Best-effort scrub of URL queries, token-shaped strings and auth headers before logging."""
    out = _URL_RE.sub(_redact_url, str(text))
    out = _REL_MEDIA_PATH_RE.sub("/…[URL_REDACTED]", out)
    out = _REL_NATSLIVE_PATH_RE.sub("/…[URL_REDACTED]", out)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: m.group(0)[:6] + "…[REDACTED]", out)
    out = _HEADER_SECRET_RE.sub(lambda m: m.group(1) + "[REDACTED]", out)
    out = _KV_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]", out)
    return out


def redact_error(text, limit: int = 300) -> str:
    """One-line, length-bounded, query/token-free error text safe to persist."""
    out = " ".join(redact(str(text)).split())
    if limit and len(out) > limit:
        out = out[: max(1, limit - 1)].rstrip() + "…"
    return out


def error_record(exc: BaseException, limit: int = 300) -> dict:
    """Compact error record: type, redacted message and the raising file:line (no traceback body)."""
    frames = traceback.extract_tb(exc.__traceback__) if exc.__traceback__ else []
    location = ""
    if frames:
        last = frames[-1]
        location = f"{Path(last.filename).name}:{last.lineno}"
    return {"type": type(exc).__name__, "message": redact_error(exc, limit), "location": location}


class RedactedFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def build_logger(name: str, log_path: str | Path | None = None, level=logging.INFO) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.setLevel(level)
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    fmt = RedactedFormatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if log_path:
        p = Path(log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(p, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    logger.propagate = False
    return logger


def token_fingerprint(token: str | None) -> str:
    if not token:
        return "none"
    return f"len={len(token)},sha8={hashlib.sha256(token.encode()).hexdigest()[:8]}"
