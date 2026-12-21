# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Improved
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
