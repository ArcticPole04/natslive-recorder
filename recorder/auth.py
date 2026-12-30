"""V2 unified authentication facade over `.natslive-data/auth.json`.

Reuses the battle-tested Firebase single-flight refresh, CAS atomic persistence,
and Windows DACL lockdown from `recorder.credential` and `recorder.util`.
"""
from __future__ import annotations

from pathlib import Path
import threading
from typing import Callable

from .credential import (
    CredentialError,
    CredentialErrorKind,
    TokenManager,
    TokenState,
    default_transport,
    describe_credential_error,
    parse_auth_input,
    setup_auth_state,
)
from .util import app_base_dir, inspect_path_acl_broad_access

DEFAULT_DATA_DIR_NAME = ".natslive-data"
DEFAULT_AUTH_FILENAME = "auth.json"
DEFAULT_SECURETOKEN_URL = "https://securetoken.googleapis.com/v1/token"
DEFAULT_REFRESH_MARGIN_S = 600

__all__ = [
    "AuthManager",
    "CredentialError",
    "CredentialErrorKind",
    "DEFAULT_AUTH_FILENAME",
    "DEFAULT_DATA_DIR_NAME",
    "DEFAULT_REFRESH_MARGIN_S",
    "DEFAULT_SECURETOKEN_URL",
    "TokenManager",
    "TokenState",
    "default_auth_path",
    "default_data_dir",
    "describe_credential_error",
    "parse_auth_input",
    "setup_auth_state",
]


def default_data_dir(root: str | Path | None = None) -> Path:
    base = Path(root).resolve() if root is not None else app_base_dir(__file__)
    return base / DEFAULT_DATA_DIR_NAME


def default_auth_path(data_dir: str | Path | None = None) -> Path:
    base = Path(data_dir) if data_dir is not None else default_data_dir()
    return base / DEFAULT_AUTH_FILENAME


class AuthManager:
    """Thin V2 credential manager bound to `<data_dir>/auth.json`."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        auth_path: str | Path | None = None,
        securetoken_url: str = DEFAULT_SECURETOKEN_URL,
        refresh_margin_s: int = DEFAULT_REFRESH_MARGIN_S,
        transport: Callable[[str, dict[str, str]], tuple[int, dict]] | None = None,
        proxy_provider: Callable[[], tuple[str, str]] | None = None,
    ):
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.auth_path = Path(auth_path) if auth_path is not None else self.data_dir / DEFAULT_AUTH_FILENAME
        self.securetoken_url = securetoken_url
        self.refresh_margin_s = refresh_margin_s
        if transport is not None:
            self._transport = transport
        elif proxy_provider is not None:
            def _proxy_aware_transport(url: str, form: dict[str, str]) -> tuple[int, dict]:
                p_mode, p_url = proxy_provider()
                return default_transport(url, form, proxy_mode=p_mode, proxy_url=p_url)

            self._transport = _proxy_aware_transport
        else:
            self._transport = None
        self._lock = threading.Lock()
        self._manager: TokenManager | None = None

    def exists(self) -> bool:
        return self.auth_path.is_file()

    def load(self, *, reload: bool = False, harden_acl: bool = True) -> TokenManager:
        with self._lock:
            if self._manager is None or reload:
                self._manager = TokenManager.from_file(
                    self.auth_path,
                    self.securetoken_url,
                    refresh_margin_s=self.refresh_margin_s,
                    transport=self._transport,
                    harden_acl=harden_acl,
                )
            return self._manager

    def save(
        self,
        *,
        refresh_token: str,
        api_key: str,
        verify: bool = True,
        force: bool = False,
    ) -> TokenState:
        with self._lock:
            setup_auth_state(
                self.auth_path,
                self.securetoken_url,
                refresh_token=refresh_token,
                api_key=api_key,
                verify=verify,
                force=force,
                transport=self._transport,
            )
            self._manager = TokenManager.from_file(
                self.auth_path,
                self.securetoken_url,
                refresh_margin_s=self.refresh_margin_s,
                transport=self._transport,
            )
            return self._manager.state

    def get_valid_id_token(self, *, stale_token: str | None = None) -> str:
        return self.load().get_valid_id_token(stale_token=stale_token)

    def force_refresh(self, *, stale_token: str | None = None) -> str:
        return self.load().force_refresh(stale_token=stale_token)

    def acl_status(self) -> dict[str, object]:
        if not self.auth_path.is_file():
            return {"exists": False, "file_broad": None, "dir_broad": None, "principals": []}
        file_broad, file_principals = inspect_path_acl_broad_access(self.auth_path)
        dir_broad, dir_principals = inspect_path_acl_broad_access(self.auth_path.parent)
        return {
            "exists": True,
            "file_broad": file_broad,
            "dir_broad": dir_broad,
            "principals": sorted(set(file_principals) | set(dir_principals)),
        }
