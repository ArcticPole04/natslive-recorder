"""Desktop Layer-4 backend gateway: single adapter from UI layers to recorder.*."""
from __future__ import annotations

from pathlib import Path

from recorder import service as recorder_service
from recorder.credential import (
    OFFICIAL_LOGIN_URL,
    CredentialError,
    describe_credential_error,
    inspect_auth_file,
    parse_auth_file,
    parse_auth_input,
    setup_auth_state,
)
from recorder.doctor import run_doctor
from recorder.ledger import Ledger, read_ledger
from recorder.storage import inspect_storage, reclaim_runs
from recorder.util import StorageError

__all__ = [
    "CredentialError",
    "Ledger",
    "OFFICIAL_LOGIN_URL",
    "StorageError",
    "auth_path",
    "describe_credential_error",
    "format_bytes",
    "inspect_auth_file",
    "inspect_storage",
    "load_config",
    "media_root",
    "parse_auth_file",
    "parse_auth_input",
    "read_ledger",
    "reclaim_runs",
    "reconcile_ledger",
    "run_doctor",
    "setup_auth_state",
]


def load_config() -> dict:
    return recorder_service.load_config()


def media_root(cfg: dict) -> Path:
    return recorder_service.media_root(cfg)


def auth_path(cfg: dict) -> Path:
    return recorder_service.auth_path(cfg)


def format_bytes(num_bytes: int | None) -> str:
    return recorder_service.format_bytes(num_bytes)


def reconcile_ledger(root: Path, *, full: bool = True) -> dict:
    return Ledger(root).reconcile(full=full)
