# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.0] - 2026-12-30

> **V2 单核统一架构正式发布**：彻底移除外部下载器依赖，升级原生 `urllib3` HLS 引擎、单库便携状态、任务中心 4 分段工作台、分片时间轴对照与 Win10/11 原生无边框 Fluent 3 桌面端。

### Architecture & Core (V2)
- Replaced external V1 downloaders (`Streamlink` / `N_m3u8DL-RE`) with a native `urllib3` HLS recording engine (`recorder/hls.py`) supporting high-concurrency live/VOD fetching, SHA-256 tail-verified VOD resume across signed URL rotations, and single-pass FFmpeg MP4/TS remux delivery (`recorder/remux.py`).
- Consolidated all runtime state into a single portable SQLite database (`.natslive-data/app.sqlite`, schema v2 with atomic v1→v2 migration adding `artifacts.continuity_json`) and DACL-hardened `.natslive-data/auth.json`.
- Enforced strict L0–L5 unidirectional layer boundaries (`recorder/*` never imports `desktop/*`; `desktop/services.py` is the sole `recorder.*` bridge) via AST static checks in `tests/test_architecture_boundaries.py`.
- Added thin V2 CLI (`recorder/cli.py` + `recorder/commands.py`) covering `record`, `status`, `doctor` (`--read-only`, `--bundle`), `auth status|import`, and non-destructive `migrate-v1`.
- Adopted official Android client allowlisted GraphQL queries (`TopPage`, `ScheduledEpisodes`, `FavoriteEpisodeList`, `Category`, `EpisodeDetail`, `ArchiveDetail`) with structured `query_hash` diagnostics for HTTP 400 allowlist rejections.

### Desktop UI & Experience
- Built a pure `PySide6-Essentials` Fluent 3 desktop UI with light/dark Design Tokens, native Win32 DWM frameless chrome (`desktop/chrome.py` + `desktop/windows.py`) across the main window and all 8 dialogs, zero dialog corner artifacts, and 150% DPI zero-drift geometry persistence across maximize/restore/relaunch.
- Reorganized top navigation into 5 views (`节目表` / `过往回放` / `任务中心` / `成片库` / `通知`) with a single-line compact `MonitorBar` aligned 1:1 with landing sub-tabs, removing the redundant `active_streams_bar` and fixing object repr leakage.
- Upgraded「任务中心」to a 4-bucket job-level workbench (`进行中` / `预约守候` / `排队下载` / `异常`) with 5s sliding-window speed telemetry, resumed-segment-aware ETA, retry/dismiss/cancel controls, and Library grade filters.
- Recorded and rendered human-readable segment-gap timeline summaries and collapsible, sanitized M3U8/TS manifest correspondence drawers in「成片库」, decoupling VOD `ended_cleanly` from missing segments.
- Made dual-camera (`both`) the desktop archival default with strict 3-state camera resolution (silent convergence on authoritatively known single-camera episodes; explicit runtime notice when unknown-camera episodes lack a secondary stream), merged Follow/Unfollow into a single stateful toggle, added cross-year `YYYY-MM-DD HH:MM` date display, and added configurable close-window behavior (`ask` / `tray` / `quit`) and HTTP(S) proxy settings.
- Added a read-only loopback (`127.0.0.1`) live-watch HTTP server (`desktop/live_watch.py`) with random path tokens, DNS-rebinding `Host` checks, and `hls.js` dual-stream preview.

### Verification & CI
- Added a repeatable 5-pillar empirical acceptance runner (`scripts/run_acceptance.py` + `docs/ACCEPTANCE.md`) covering Playwright MCP headless Edge DOM/ARIA checks, HTTP security/traversal hunts, real FFmpeg resume/remux, CLI read-only & proxy redaction checks, offscreen PySide6 GUI checks, and live Win32 DWM 1.5x DPR + `PrintWindow` verification.
- Hardened `NATSLIVE.cmd` argument pass-through, updated `NOTICE` bundled third-party asset attributions (`@fluentui/svg-icons v1.1.348`), and fixed Windows 8.3 short-path (`RUNNER~1`) test failures on GitHub Actions CI.

## [0.1.0] - 2026-12-21

### Added
- Initial public V1 source preview of NATSLIVE Recorder (Windows PySide6 desktop app `desktop/` + core CLI package `recorder/`).
- Live recording via Streamlink 8.6.3 and VOD recording via N_m3u8DL-RE 0.6.0.
- SQLite authoritative ledger (`media/.natslive/recorder.sqlite`) and `verify.json` multi-factor integrity verification.
- Self-service local account setup (`auth-setup` / `auth-status` + desktop wizard), environment diagnostics (`doctor` / `doctor --deep`), and storage inspection / safe recycle-bin reclamation.
- Unified deterministic offline test suite under `tests/` using local loopback and synthetic fixtures.
