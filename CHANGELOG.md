# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Security
- Hardened Windows DACL permissions on dedicated `private_inputs/` directories, `auth_state.json`, atomic temp files (restricted before writing secret bytes), and `.refresh.lock` via pure Win32 `SetNamedSecurityInfoW`, with automatic self-heal on `TokenManager.from_file()` and read-only ACL checks in `doctor` (R8).
- Excluded `LOST` from safe reclaim candidates, enforced full `verified/<run_id>.ts` size/SHA-256/inode-independence verification in `inspect_storage()` and pre-execution re-checks in `reclaim_runs()`, and added `SHQueryRecycleBinW` volume pre-checks with honest Recycle Bin policy wording (R1, `storage.shell.undo`).
- Strictly disabled and guarded real account, doctor, storage, and output entries in `--preview` offline mode (R2).

### Fixed
- Added restart-time ledger reconciliation (`Planner.reconcile_recovered()`) before dispatch so interrupted runs whose archive already committed `VERIFIED`/`ALREADY_COMPLETE` restore `done` + `t.files` with zero duplicate VOD dispatch, while corrupt/missing/unreadable/origin-mismatched cases fail closed to `review` (R10).
- Added locked re-check inside `_FileLock` during offline `setup_auth_state()` to prevent concurrent unverified overwrites (R4).
- Unified `mkdir`, ACL, lock, and `StorageError` handling in `setup_auth_state()` and desktop auth wizard with clear redacted Chinese error messages and retryable UI (R7).
- Added per-directory fine-grained reclaim reporting (`partial_ids`, `details`, accurate `reclaimed_bytes`) and honest three-state desktop dialogs (R3).
- Wired real-time allowlisted `HTTP_403` backend alerts through `Supervisor.emit_alert` with sticky 403 retention and accurate 1-based attempt numbering across retries without leaking raw URLs/tokens (R9).
- Preserved authoritative ledger `PARTIAL` status in `desktop/engine.py` instead of rewriting to `UNKNOWN` so `RESTARTED` runs honor `replay="yes"` auto-backup (R11).
- Added cursor-based pagination, malformed `pageInfo` / duplicate cursor / out-of-order / `max_pages` truncation detection (`COVERAGE_INCOMPLETE`, exit code `2`), and consistent `COVERAGE_GAP` naming in `scripts/live_window_probe.py` (R5).

### Improved
- Aligned `docs/RELIABILITY.md` and `README.md` with current `auth-setup`, `doctor` / `doctor --deep` boundaries, reclaimable states, and dynamic offline test counts (R6, R12).
- Configured UTF-8 console output automatically in `recorder.cli` to prevent garbled Chinese text in Windows PowerShell.
- Added fail-fast pre-validation to manual `verify` so missing product/playlist files or invalid `--work` roots never create directories or index entries; added `diagnostic_only` and human-readable `note` explanations.
- Added safe, redacted Chinese diagnostic details for `CredentialError` (e.g., missing `--from-file` path vs invalid JSON) without echoing paths or tokens.
- Added a clear `stderr` hint when `list` succeeds with zero on-air episodes while keeping `stdout` valid JSON (`[]`).
- Formatted sub-MB sizes in `storage` as KB/B instead of `0.0 MB` and sorted reclaimable candidates by size descending.

## [0.1.0] - 2026-12-21

### Added
- Initial public source preview of NATSLIVE Recorder (Windows PySide6 desktop app `desktop/` + core CLI package `recorder/`).
- Live recording via Streamlink 8.6.3 and VOD recording via N_m3u8DL-RE 0.6.0.
- SQLite authoritative ledger (`media/.natslive/recorder.sqlite`) and `verify.json` multi-factor integrity verification.
- Self-service local account setup (`python -m recorder.cli auth-setup` / `auth-status` + desktop wizard) and environment diagnostics (`doctor` / `doctor --deep`).
- Storage inspection and safe recycle-bin reclamation (`storage` / `reclaim`).
- Operational and diagnostic scripts under `scripts/`, reliability documentation under `docs/RELIABILITY.md`, and standard Python metadata (`pyproject.toml`, `.gitattributes`).
- Unified deterministic offline test suite under `tests/` (229 tests using local loopback and synthetic fixtures).
