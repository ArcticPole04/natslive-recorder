"""Credential abstraction: refresh_token -> ID token, single-flight + CAS.

No password handling, no token logging. Media requests never use these tokens.
"""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from .util import (
    FileLock,
    ProxyConfigError,
    StorageError,
    build_logger,
    inspect_path_acl_broad_access,
    is_dedicated_private_dir,
    redact_error,
    resolve_proxy_for_url,
    restrict_path_acl,
    write_json_atomic,
)

Transport = Callable[[str, dict[str, str]], tuple[int, dict]]
MAX_AUTH_INPUT_BYTES = 65536
OFFICIAL_LOGIN_URL = "https://natslive.jp/auth/id/session/new"
_PLACEHOLDER_MARKERS = (
    "<redacted>",
    "your_token",
    "your_refresh_token",
    "your_api_key",
    "placeholder",
    "example_token",
    "example_key",
    "example_refresh_token",
)


class CredentialErrorKind(str, Enum):
    NEEDS_REAUTH = "NEEDS_REAUTH"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    TRANSIENT = "TRANSIENT"
    CLOCK_SKEW = "CLOCK_SKEW"
    INVALID_STATE = "INVALID_STATE"


class CredentialError(RuntimeError):
    def __init__(self, kind: CredentialErrorKind, detail: str):
        super().__init__(f"{kind.value}: {detail}")
        self.kind = kind
        self.detail = detail


@dataclass
class TokenState:
    refresh_token: str
    api_key: str
    id_token: str = ""
    id_token_exp: float = 0.0
    id_token_iat: float = 0.0
    obtained_at: float = field(default_factory=time.time)
    raw: dict = field(default_factory=dict)


def _b64url_json(part: str) -> dict:
    pad = "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part + pad).decode("utf-8"))


def decode_jwt_claims(token: str) -> dict:
    try:
        return _b64url_json(token.split(".")[1])
    except Exception:
        return {}


def default_transport(
    url: str,
    form: dict[str, str],
    timeout: float = 15.0,
    *,
    proxy_mode: str = "system",
    proxy_url: str = "",
) -> tuple[int, dict]:
    body = urllib.parse.urlencode(form).encode("ascii")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    mode = str(proxy_mode or "system").strip().lower()
    opener: urllib.request.OpenerDirector | None = None
    if mode == "none":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    elif mode != "system":
        resolved = resolve_proxy_for_url(url, proxy_mode=mode, proxy_url=proxy_url)
        if resolved is None:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            sanitized, basic_auth = resolved
            if basic_auth is not None:
                user, _, pwd = basic_auth.partition(":")
                scheme, _, rest = sanitized.partition("://")
                enc_user = urllib.parse.quote(user, safe="")
                enc_pwd = urllib.parse.quote(pwd, safe="")
                proxy_target = f"{scheme}://{enc_user}:{enc_pwd}@{rest}"
            else:
                proxy_target = sanitized
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_target, "https": proxy_target})
            )
    try:
        cm = opener.open(req, timeout=timeout) if opener is not None else urllib.request.urlopen(req, timeout=timeout)
        with cm as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except ProxyConfigError:
        raise
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8"))
        except Exception:
            payload = {}
        return e.code, payload
    except Exception as e:  # timeout / dns / tls
        cause = getattr(e, "reason", None)
        detail = (f"{type(e).__name__}:{type(cause).__name__}: {cause}" if cause is not None
                  else type(e).__name__)
        detail = redact_error(detail, 200)
        raise CredentialError(CredentialErrorKind.TRANSIENT, detail) from e


class TokenManager:
    """Single-flight refresh with CAS semantics.

    `get_valid_id_token(stale_token=...)` only refreshes when the current token
    still equals `stale_token`; concurrent callers share one refresh.
    """

    def __init__(self, state: TokenState, save_path: str | Path,
                 securetoken_url: str, refresh_margin_s: int = 600,
                 transport: Transport | None = None, logger=None,
                 clock: Callable[[], float] = time.time,
                 max_refresh_attempts: int = 5, backoff_base_s: float = 1.0,
                 backoff_cap_s: float = 8.0):
        self._state = state
        self._save_path = Path(save_path)
        self._url = securetoken_url
        self._margin = refresh_margin_s
        self._transport = transport or (lambda u, f: default_transport(u, f))
        self._clock = clock
        self._max_refresh_attempts = max_refresh_attempts
        self._backoff_base_s = backoff_base_s
        self._backoff_cap_s = backoff_cap_s
        self._cv = threading.Condition()
        self._inflight = False
        self._refresh_count = 0
        self.log = logger or build_logger("recorder.credential")

    # ---- loading / saving -------------------------------------------------
    @classmethod
    def from_file(cls, path: str | Path, securetoken_url: str,
                  refresh_margin_s: int = 600, transport: Transport | None = None,
                  logger=None, max_refresh_attempts: int = 5, backoff_base_s: float = 1.0,
                  backoff_cap_s: float = 8.0, *, harden_acl: bool = True) -> "TokenManager":
        p = Path(path)
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError as e:
            raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth_state.json missing") from e
        refresh = raw.get("refresh_token")
        api_key = raw.get("api_key")
        if not refresh or not api_key:
            raise CredentialError(CredentialErrorKind.INVALID_STATE, "refresh_token/api_key missing")
        st = TokenState(
            refresh_token=refresh, api_key=api_key,
            id_token=raw.get("id_token", "") or "",
            id_token_exp=float(raw.get("id_token_exp", 0) or 0),
            id_token_iat=float(raw.get("id_token_iat", 0) or 0),
            obtained_at=float(raw.get("obtained_at", 0) or 0),
            raw=raw,
        )
        if not st.id_token_exp and st.id_token:
            claims = decode_jwt_claims(st.id_token)
            st.id_token_exp = float(claims.get("exp", 0) or 0)
            st.id_token_iat = float(claims.get("iat", 0) or 0)
        manager = cls(st, p, securetoken_url, refresh_margin_s, transport, logger,
                      max_refresh_attempts=max_refresh_attempts, backoff_base_s=backoff_base_s,
                      backoff_cap_s=backoff_cap_s)
        manager._file_backed = True
        if harden_acl:
            manager._harden_existing_acl()
        return manager

    def _harden_existing_acl(self) -> None:
        """Best-effort self-heal for pre-existing permissive auth files, dedicated parent dir, and lock file."""
        p = self._save_path
        targets: list[tuple[Path, bool]] = []
        if is_dedicated_private_dir(p.parent, created_now=False):
            targets.append((p.parent, True))
        targets.append((p, False))
        lock_path = p.with_suffix(p.suffix + ".refresh.lock")
        if lock_path.exists():
            targets.append((lock_path, False))
        for target, is_dir in targets:
            try:
                broad, _ = inspect_path_acl_broad_access(target)
                if broad:
                    restrict_path_acl(target, is_dir=is_dir)
            except OSError as exc:
                self.log.warning("auth_state acl self-heal failed kind=%s", type(exc).__name__)

    def _save_locked(self) -> None:
        raw = dict(self._state.raw)
        raw.update({
            "id_token": self._state.id_token,
            "id_token_exp": self._state.id_token_exp,
            "id_token_iat": self._state.id_token_iat,
            "obtained_at": self._state.obtained_at,
        })
        write_json_atomic(self._save_path, raw, restrict_acl=True)

    # ---- token state ------------------------------------------------------
    def _valid(self, now: float | None = None) -> bool:
        now = self._clock() if now is None else now
        return bool(self._state.id_token) and (self._state.id_token_exp - now) > self._margin

    @property
    def state(self) -> TokenState:
        return self._state

    @property
    def refresh_count(self) -> int:
        return self._refresh_count

    def peek_token(self) -> str | None:
        return self._state.id_token or None

    def get_valid_id_token(self, stale_token: str | None = None) -> str:
        with self._cv:
            while True:
                now = self._clock()
                if self._valid(now):
                    if stale_token is None or self._state.id_token != stale_token:
                        return self._state.id_token
                if self._inflight:
                    if not self._cv.wait(timeout=30):
                        raise CredentialError(CredentialErrorKind.TRANSIENT, "refresh wait timeout")
                    continue
                self._inflight = True
                break
        try:
            lock = self._save_path.with_suffix(self._save_path.suffix + ".refresh.lock")
            parent_existed = lock.parent.exists()
            lock.parent.mkdir(parents=True, exist_ok=True)
            if is_dedicated_private_dir(lock.parent, created_now=not parent_existed):
                try:
                    restrict_path_acl(lock.parent, is_dir=True)
                except OSError as exc:
                    self.log.warning("auth_state dir acl hardening failed kind=%s", type(exc).__name__)
            with FileLock(lock, timeout=30):
                if lock.exists():
                    try:
                        restrict_path_acl(lock, is_dir=False)
                    except OSError as exc:
                        self.log.warning("auth_state lock acl hardening failed kind=%s", type(exc).__name__)
                if getattr(self, "_file_backed", False):
                    current = self.from_file(self._save_path, self._url, self._margin, logger=self.log).state
                    with self._cv:
                        self._state = current
                        if self._valid() and (stale_token is None or current.id_token != stale_token):
                            return current.id_token
                new_state = self._do_refresh()
                with self._cv:
                    previous = self._state
                    self._state = new_state
                    try:
                        self._save_locked()
                    except BaseException:
                        self._state = previous
                        raise
                    self._refresh_count += 1
                self.log.info("token refreshed count=%d", self._refresh_count)
                return new_state.id_token
        finally:
            with self._cv:
                self._inflight = False
                self._cv.notify_all()

    def force_refresh(self, stale_token: str | None = None) -> str:
        with self._cv:
            stale = self._state.id_token if stale_token is None else stale_token
        return self.get_valid_id_token(stale_token=stale)

    # ---- refresh ----------------------------------------------------------
    def _do_refresh(self) -> TokenState:
        url = self._url
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}key={urllib.parse.quote(self._state.api_key, safe='')}"
        form = {"grant_type": "refresh_token", "refresh_token": self._state.refresh_token}
        attempt = 0
        while True:
            attempt += 1
            try:
                status, body = self._transport(url, form)
            except ProxyConfigError:
                raise
            except CredentialError as e:
                if e.kind == CredentialErrorKind.TRANSIENT and attempt < self._max_refresh_attempts:
                    time.sleep(min(self._backoff_base_s * (2 ** (attempt - 1)), self._backoff_cap_s))
                    continue
                raise
            except Exception as e:
                if attempt < self._max_refresh_attempts:
                    time.sleep(min(self._backoff_base_s * (2 ** (attempt - 1)), self._backoff_cap_s))
                    continue
                raise CredentialError(CredentialErrorKind.TRANSIENT, type(e).__name__) from e
            if 500 <= status < 600 and attempt < self._max_refresh_attempts:
                time.sleep(min(self._backoff_base_s * (2 ** (attempt - 1)), self._backoff_cap_s))
                continue
            break

        if status == 200:
            id_token = body.get("id_token") or ""
            if not id_token:
                raise CredentialError(CredentialErrorKind.INVALID_STATE, "200 without id_token")
            claims = decode_jwt_claims(id_token)
            now = self._clock()
            exp = float(claims.get("exp") or 0) or (now + float(body.get("expires_in", 3600)))
            iat = float(claims.get("iat") or now)
            if iat > now + 300:
                raise CredentialError(CredentialErrorKind.CLOCK_SKEW, f"iat in future by {iat - now:.0f}s")
            if exp <= now + 60:
                raise CredentialError(CredentialErrorKind.CLOCK_SKEW, "token already expired")
            new_refresh = body.get("refresh_token") or self._state.refresh_token
            raw = dict(self._state.raw)
            raw["refresh_token"] = new_refresh
            return TokenState(
                refresh_token=new_refresh, api_key=self._state.api_key,
                id_token=id_token, id_token_exp=exp, id_token_iat=iat,
                obtained_at=now, raw=raw,
            )

        err = str(body.get("error") or body.get("error_description") or "")
        if status == 400 and any(k in err for k in ("invalid_grant", "TOKEN_EXPIRED", "USER_DISABLED", "INVALID_GRANT")):
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, err or "invalid_grant")
        if status in (401,):
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, f"HTTP {status}")
        if status == 403:
            raise CredentialError(CredentialErrorKind.PERMISSION_DENIED, f"HTTP {status}")
        if 500 <= status < 600:
            raise CredentialError(CredentialErrorKind.TRANSIENT, f"HTTP {status}")
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"HTTP {status} {err}")


# ---- local self-service auth setup & inspection (F-01) --------------------

def _validate_secret_field(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"{field_name} missing or not a string")
    cleaned = value.strip()
    if not cleaned:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"{field_name} is empty")
    if len(cleaned) > 8192:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"{field_name} exceeds max length")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"{field_name} contains control characters")
    low = cleaned.lower()
    if low == "example" or any(marker in low for marker in _PLACEHOLDER_MARKERS):
        raise CredentialError(CredentialErrorKind.INVALID_STATE, f"{field_name} appears to be a placeholder")
    return cleaned


def validate_auth_pair(refresh_token: Any, api_key: Any) -> tuple[str, str]:
    """Validate and clean (refresh_token, api_key) without echoing secrets in errors."""
    rt = _validate_secret_field(refresh_token, "refresh_token")
    ak = _validate_secret_field(api_key, "api_key")
    return rt, ak


def _extract_from_mapping(obj: dict[str, Any]) -> tuple[Any, Any]:
    rt = obj.get("refresh_token") or obj.get("refreshToken")
    ak = obj.get("api_key") or obj.get("apiKey")
    sts = obj.get("stsTokenManager")
    if isinstance(sts, dict) and not rt:
        rt = sts.get("refreshToken") or sts.get("refresh_token")
    val = obj.get("value")
    if isinstance(val, dict):
        vrt, vak = _extract_from_mapping(val)
        rt = rt or vrt
        ak = ak or vak
    return rt, ak


def parse_auth_input(raw_text: str) -> tuple[str, str]:
    """Parse JSON (auth_state or Firebase firebaseLocalStorageDb object) into (refresh_token, api_key)."""
    if not isinstance(raw_text, str):
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth input must be text")
    if len(raw_text.encode("utf-8", errors="ignore")) > MAX_AUTH_INPUT_BYTES:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth input exceeds 64 KB limit")
    stripped = raw_text.strip()
    if not stripped:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth input is empty")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth input is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth input JSON must be an object")
    rt, ak = _extract_from_mapping(parsed)
    return validate_auth_pair(rt, ak)


def parse_auth_file(path: str | Path) -> tuple[str, str]:
    """Read and parse a local JSON file (<= 64 KB) into (refresh_token, api_key)."""
    p = Path(path)
    try:
        st = p.stat()
    except FileNotFoundError as exc:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth import file not found") from exc
    except OSError as exc:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth import file unreadable") from exc
    if not p.is_file():
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth import path is not a file")
    if st.st_size > MAX_AUTH_INPUT_BYTES:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth import file exceeds 64 KB limit")
    try:
        text = p.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise CredentialError(CredentialErrorKind.INVALID_STATE, "auth import file unreadable") from exc
    return parse_auth_input(text)


def describe_credential_error(err: CredentialError) -> str:
    """Return a safe, human-readable Chinese explanation without echoing secrets or paths."""
    msg = (err.args[0] if err.args and isinstance(err.args[0], str) else "").lower()
    if "not found" in msg:
        return "导入文件不存在，请检查文件路径是否正确。"
    if "not a file" in msg:
        return "指定路径不是普通文件，请传入具体的 JSON 文件路径。"
    if "64 kb" in msg:
        return "输入文件或内容超过 64 KB 上限，请确认导入的是单个凭据 JSON 对象。"
    if "unreadable" in msg:
        return "导入文件无法读取，请检查文件权限与 UTF-8 编码。"
    if "is empty" in msg and "auth input" in msg:
        return "导入内容为空。"
    if "not valid json" in msg or "must be an object" in msg:
        return "输入不是合法的 JSON 对象，请确认已复制完整的凭据 JSON。"
    if "placeholder" in msg:
        return "检测到占位符内容，请填写真实登录产生的 refresh_token 与 api_key。"
    if "refresh_token" in msg or "api_key" in msg:
        return "缺少有效的 refresh_token 或 api_key 字段，请检查导出内容。"
    if "disk_full" in msg:
        return "磁盘空间不足，凭据未保存，原有凭据未被修改；请清理磁盘空间后重试。"
    if "save failed: permission_denied" in msg or "acl failed: permission_denied" in msg:
        return "无权创建凭据目录或写入凭据文件，原有凭据未被修改；请检查目录权限后重试。"
    if "save failed" in msg or "acl failed" in msg:
        return "本地写入凭据文件失败，原有凭据未被修改；请检查磁盘空间与权限后重试。"
    if "lock busy" in msg:
        return "另一进程正在更新凭据文件，请稍后重试。"
    if err.kind == CredentialErrorKind.NEEDS_REAUTH:
        return "本地凭据未配置或已失效，请运行 python -m recorder.cli auth import 或在桌面端点击「账号接入」重新配置。"
    if err.kind == CredentialErrorKind.TRANSIENT:
        return "凭据校验遇到临时网络或服务端异常，请稍后重试。"
    if err.kind == CredentialErrorKind.CLOCK_SKEW:
        return "系统时间偏差导致令牌校验失败，请校准 Windows 系统时间后重试。"
    if err.kind == CredentialErrorKind.PERMISSION_DENIED:
        return "服务端拒绝了该凭据的访问权限，请确认账号状态。"
    return "凭据状态无效，请检查凭据文件内容或重新运行 auth import。"


def inspect_auth_file(path: str | Path, *, now: float | None = None, refresh_margin_s: int = 600) -> dict[str, Any]:
    """Read-only redacted inspection of auth_state.json. Never writes or makes network calls."""
    p = Path(path)
    cur_now = time.time() if now is None else float(now)
    base: dict[str, Any] = {
        "status": "missing",
        "path": str(p),
        "has_refresh_token": False,
        "has_api_key": False,
        "has_id_token": False,
        "id_token_exp": 0.0,
        "obtained_at": 0.0,
        "mtime": None,
        "seconds_remaining": None,
    }
    try:
        st = p.stat()
    except FileNotFoundError:
        return base
    except OSError:
        base["status"] = "unreadable"
        return base
    if not p.is_file():
        base["status"] = "unreadable"
        return base
    base["mtime"] = float(st.st_mtime)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except OSError:
        base["status"] = "unreadable"
        return base
    except (json.JSONDecodeError, UnicodeError):
        base["status"] = "invalid_json"
        return base
    if not isinstance(raw, dict):
        base["status"] = "invalid_json"
        return base
    has_rt = isinstance(raw.get("refresh_token"), str) and bool(raw.get("refresh_token", "").strip())
    has_ak = isinstance(raw.get("api_key"), str) and bool(raw.get("api_key", "").strip())
    id_tok = raw.get("id_token") if isinstance(raw.get("id_token"), str) else ""
    has_id = bool(id_tok.strip())
    base["has_refresh_token"] = has_rt
    base["has_api_key"] = has_ak
    base["has_id_token"] = has_id
    try:
        exp = float(raw.get("id_token_exp", 0) or 0)
    except (TypeError, ValueError):
        exp = 0.0
    if not exp and has_id:
        claims = decode_jwt_claims(id_tok)
        try:
            exp = float(claims.get("exp", 0) or 0)
        except (TypeError, ValueError):
            exp = 0.0
    try:
        obtained_at = float(raw.get("obtained_at", 0) or 0)
    except (TypeError, ValueError):
        obtained_at = 0.0
    base["id_token_exp"] = exp
    base["obtained_at"] = obtained_at
    if not (has_rt and has_ak):
        base["status"] = "incomplete"
        return base
    if has_id and exp > 0:
        rem = int(exp - cur_now)
        base["seconds_remaining"] = rem
        base["status"] = "ready" if (exp - cur_now) > refresh_margin_s else "expired"
    else:
        base["status"] = "expired"
    return base


def setup_auth_state(
    save_path: str | Path,
    securetoken_url: str,
    *,
    refresh_token: str,
    api_key: str,
    verify: bool = True,
    force: bool = False,
    transport: Transport | None = None,
    clock: Callable[[], float] = time.time,
    lock_timeout: float = 30.0,
) -> dict[str, Any]:
    """Validate, optionally verify once via securetoken, and atomically save auth_state.json under FileLock."""
    rt, ak = validate_auth_pair(refresh_token, api_key)
    p = Path(save_path)
    if not verify:
        existing = inspect_auth_file(p, now=clock())
        if existing["status"] in ("ready", "expired") and not force:
            raise CredentialError(
                CredentialErrorKind.INVALID_STATE,
                "existing valid auth_state requires force=True when verify=False",
            )

    if verify:
        probe_state = TokenState(refresh_token=rt, api_key=ak)
        mgr = TokenManager(
            probe_state,
            p,
            securetoken_url,
            transport=transport,
            clock=clock,
            max_refresh_attempts=1,
        )
        # Direct _do_refresh avoids side-effect saves; persists rotated refresh_token returned by server.
        new_state = mgr._do_refresh()
        payload = {
            "refresh_token": new_state.refresh_token,
            "api_key": new_state.api_key,
            "id_token": new_state.id_token,
            "id_token_exp": new_state.id_token_exp,
            "id_token_iat": new_state.id_token_iat,
            "obtained_at": new_state.obtained_at,
        }
    else:
        now = float(clock())
        payload = {
            "refresh_token": rt,
            "api_key": ak,
            "id_token": "",
            "id_token_exp": 0.0,
            "id_token_iat": 0.0,
            "obtained_at": now,
        }

    lock_path = p.with_suffix(p.suffix + ".refresh.lock")
    try:
        parent_existed = p.parent.exists()
        p.parent.mkdir(parents=True, exist_ok=True)
        if is_dedicated_private_dir(p.parent, created_now=not parent_existed):
            restrict_path_acl(p.parent, is_dir=True)
        with FileLock(lock_path, timeout=lock_timeout):
            if lock_path.exists():
                restrict_path_acl(lock_path, is_dir=False)
            # Authoritative locked re-check prevents offline overwrite race (R4).
            if not verify and not force:
                locked_existing = inspect_auth_file(p, now=clock())
                if locked_existing["status"] in ("ready", "expired"):
                    raise CredentialError(
                        CredentialErrorKind.INVALID_STATE,
                        "existing valid auth_state requires force=True when verify=False",
                    )
            write_json_atomic(p, payload, restrict_acl=True)
    except CredentialError:
        raise
    except TimeoutError as exc:
        raise CredentialError(CredentialErrorKind.TRANSIENT, "auth_state lock busy; retry shortly") from exc
    except PermissionError as exc:
        raise CredentialError(CredentialErrorKind.TRANSIENT, "auth_state save failed: PERMISSION_DENIED") from exc
    except StorageError as exc:
        tag = exc.kind or type(exc).__name__
        raise CredentialError(CredentialErrorKind.TRANSIENT, f"auth_state save failed: {tag}") from exc
    except OSError as exc:
        tag = "DISK_FULL" if getattr(exc, "errno", None) == 28 else type(exc).__name__
        raise CredentialError(CredentialErrorKind.TRANSIENT, f"auth_state save failed: {tag}") from exc

    return {
        "status": "saved",
        "verified": bool(verify),
        "path": str(p),
        "id_token_exp": payload["id_token_exp"],
        "obtained_at": payload["obtained_at"],
    }
