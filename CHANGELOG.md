# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.2.1] - 2026-12-31

> **交互与状态细粒度硬化 + 首个免装 Python 的 Windows 便携包发布**：全面升级异步非阻塞弹窗、`:focus-visible` 均匀边框与焦点体系、NATSLIVE 全状态细粒度识别与真实报错、边录边看严格 CSP 与主题联动，并正式提供解压即用的 Windows 64 位便携包（`NATSLIVE.exe`）。

### Packaging & Distribution
- Added frozen-executable portable path resolution (`recorder.util.app_base_dir`) and Windows startup registry support (`desktop/windows.py`) so portable `.natslive-data/`, `recordings/`, and `tools/` live directly alongside `NATSLIVE.exe`.
- Extended `find_ffmpeg_tools()` (`recorder/remux.py`) to detect `ffmpeg.exe`/`ffprobe.exe` placed directly inside `tools/` in addition to `tools/ffmpeg*/bin` and system `PATH`.
- Added reproducible Windows portable package builder (`scripts/build_portable.py`) producing `NATSLIVE-Recorder-v0.2.1-win64-portable.zip` (PyInstaller `--onedir`) with SHA-256 verification and automated startup smoke check.

### NATSLIVE State Granularity & Truthful Errors
- Upgraded SQLite schema to **v3** (idempotent `v1/v2 → v3` migration) adding `episodes.live_status`, `archive_status`, and `is_cancelled`; authoritative `archive_status` can now downgrade expired archives from `has_archive=1` to `0` instead of being permanently locked by `MAX()`.
- Preserved full NATSLIVE GraphQL state granularity across `TopPage`, `ScheduledEpisodes`, `FavoriteEpisodeList`, `Category` (including `planningEpisodes`), `EpisodeDetail`, and `ArchiveDetail`: distinguishes `可补录回放`、`回放转码中`、`需 Gold 会员`、`无可用回放`、`场次已取消`、`待定档`, fails closed on Gold archives when `viewer` is anonymous/non-Gold, and evicts cancelled episodes from live buckets.
- Replaced misleading `NO_CAMERA` / `ARCHIVE_NOT_READY` / generic retry storms with truthful terminal codes (`EPISODE_LIVE_ENDED`, `EPISODE_CANCELLED`, `EPISODE_NOT_STARTED`, `ARCHIVE_UNAVAILABLE`, `ARCHIVE_MEMBERSHIP_REQUIRED`, `LIVE_STREAM_UNAVAILABLE`, `STREAM_TARGET_NOT_FOUND`); non-recordable episodes now hide booking controls and provide an async single-flight「重新检查回放状态」button, while Task Hub hides「立即重试」for non-retryable terminal errors.

### Desktop Responsiveness, Accessibility & Visual Polish
- Moved Diagnostics, Auth verification/save, and Add Episode network calls off the Qt UI thread via `_DialogAsyncRunner` with safe cancellation, duplicate-mutation guards, and plaintext credential clearing across all close paths.
- Introduced single-snapshot rendering (`pulse()` shares a single `active_streams()` snapshot across watch bridge and `render()`), row-fingerprint diffing to preserve table scroll position across 1 Hz updates, and small-screen window geometry clamping that restores design `minimumSize` when returning to larger monitors.
- Replaced global `:focus` rings on non-text controls with app-wide `:focus-visible` (`kb_focus="true"`), removed the asymmetric outer `QTableWidget:focus` border, unified 1px sheet borders with inner rounded corners, and painted uniform 2px device-pixel-aligned keyboard row focus frames (3×3×3×3 device pixels at 150% DPI).
- Hardened keyboard accessibility across navigation tabs, switches, `MetricCard`, inline table star (`Space`/`S`), and dialog form buddies/accessible names, plus dynamic per-screen DPR icon rendering.

### Live-Watch Security & Hygiene
- Extracted `watch.css` and `watch.js` out of `watch.html` and locked down `LiveWatchServer` CSP to strict `script-src 'self'; style-src 'self'` (zero `'unsafe-inline'`), with shared light/dark Design Tokens synced to desktop theme preference.
- Added read-only live GraphQL contract probe (`scripts/check_live_contract.py`), eliminated all `assert` statements from production packages (`python -O` safe), and sanitized redundant comments across the repository with AST-verified zero code changes.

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
