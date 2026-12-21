# Offline test fixtures

These files are synthetic local-loopback media and metadata used only by the offline test suite.
They contain no account material, private configuration or real platform recordings.

- `sl863/` — minimal MPEG-TS segments and playlists used by `tests/test_recording.py`.
- `t/` — minimal ordered-segment metadata and segments used by retained-layout evidence tests.

Expected SHA-256 values are listed in `SHA256SUMS`. Do not replace these files with real platform
downloads or signed URLs.
