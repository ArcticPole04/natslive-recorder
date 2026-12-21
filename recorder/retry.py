"""Bounded retry policy for small JSON requests (fetch layer only).

This is NOT an HLS downloader. Download retries stay with Streamlink /
N_m3u8DL-RE; this module only governs our own control-plane requests.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable

from .util import build_logger


@dataclass
class RetryPolicy:
    max_attempts: int = 4
    base_s: float = 0.5
    factor: float = 2.0
    cap_s: float = 8.0
    jitter_s: float = 0.0
    max_retry_after_s: float = 60.0


@dataclass
class HttpResult:
    status: int
    payload: dict
    headers: dict = field(default_factory=dict)


class RetryError(RuntimeError):
    def __init__(self, kind: str, attempts: int, last_status: int | None, detail: str = ""):
        super().__init__(f"{kind} after {attempts} attempt(s), last_status={last_status}: {detail}")
        self.kind = kind
        self.attempts = attempts
        self.last_status = last_status
        self.detail = detail


def _retry_after_seconds(headers: dict, cap: float) -> float | None:
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, min(float(raw), cap))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return max(0.0, min(dt.timestamp() - time.time(), cap))
    except Exception:
        return None


def _backoff(policy: RetryPolicy, index: int, rng: random.Random) -> float:
    delay = min(policy.base_s * (policy.factor ** index), policy.cap_s)
    if policy.jitter_s:
        delay += rng.uniform(0, policy.jitter_s)
    return delay


def request_json(transport: Callable[[str, dict, bytes], tuple[int, dict, dict]], url: str,
                 headers: dict, body: bytes = b"", policy: RetryPolicy | None = None,
                 sleep: Callable[[float], None] = time.sleep, logger=None,
                 rng: random.Random | None = None):
    """Return (HttpResult, attempts, intervals). Raises RetryError when exhausted."""
    policy = policy or RetryPolicy()
    rng = rng or random.Random(0)
    logger = logger or build_logger("recorder.retry")
    intervals: list[float] = []
    last_status = None

    for attempt in range(1, policy.max_attempts + 1):
        try:
            status, payload, resp_headers = transport(url, headers, body)
        except Exception as e:  # timeout / connection reset
            last_status = None
            kind = "TRANSIENT"
            logger.info("request attempt=%d/%d error=%s", attempt, policy.max_attempts, type(e).__name__)
            if attempt >= policy.max_attempts:
                raise RetryError(kind, attempt, last_status, type(e).__name__) from e
            delay = _backoff(policy, attempt - 1, rng)
            intervals.append(round(delay, 3))
            sleep(delay)
            continue

        resp_headers = resp_headers or {}
        last_status = status
        if 200 <= status < 400:
            logger.info("request attempt=%d/%d status=%d ok", attempt, policy.max_attempts, status)
            return HttpResult(status, payload or {}, resp_headers), attempt, intervals

        if status == 429:
            logger.info("request attempt=%d/%d status=429 rate_limited", attempt, policy.max_attempts)
            if attempt >= policy.max_attempts:
                raise RetryError("RATE_LIMITED", attempt, status, "retry budget exhausted")
            ra = _retry_after_seconds(resp_headers, policy.max_retry_after_s)
            delay = ra if ra is not None else _backoff(policy, attempt - 1, rng)
            intervals.append(round(delay, 3))
            sleep(delay)
            continue

        if status == 408 or 500 <= status < 600:
            logger.info("request attempt=%d/%d status=%d transient", attempt, policy.max_attempts, status)
            if attempt >= policy.max_attempts:
                raise RetryError("TRANSIENT", attempt, status, f"HTTP {status}")
            delay = _backoff(policy, attempt - 1, rng)
            intervals.append(round(delay, 3))
            sleep(delay)
            continue

        if status == 401:
            logger.info("request attempt=%d status=401 auth_expired", attempt)
            raise RetryError("AUTH_EXPIRED", attempt, status, "HTTP 401")

        logger.info("request attempt=%d/%d status=%d not_retryable", attempt, policy.max_attempts, status)
        raise RetryError("NOT_RETRYABLE", attempt, status, f"HTTP {status}")

    raise RetryError("TRANSIENT", policy.max_attempts, last_status, "loop exhausted")
