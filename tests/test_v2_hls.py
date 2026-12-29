"""Offline loopback HTTP tests for the V2 unified urllib3 HLS engine (M2)."""
from __future__ import annotations

import http.server
import socketserver
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Callable

from recorder.hls import (
    HlsConfig,
    HlsError,
    HlsHttpClient,
    LiveSegmentIndex,
    MasterPlaylist,
    MediaPlaylist,
    UnsupportedStreamError,
    parse_m3u8,
    record_hls,
    select_variant,
    validate_media_uri,
)


class _LoopbackServer:
    """Thread-safe local ThreadingHTTPServer bound to 127.0.0.1:0."""

    def __init__(self, handler_fn: Callable[[http.server.BaseHTTPRequestHandler], None]) -> None:
        self._handler_fn = handler_fn

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                handler_fn(self)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = _Server(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _LoopbackServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3.0)
        return False


def _send_bytes(handler: http.server.BaseHTTPRequestHandler, status: int, body: bytes, content_type: str = "application/octet-stream", headers: dict[str, str] | None = None) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    if headers:
        for k, v in headers.items():
            handler.send_header(k, v)
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        pass


def _make_ts_payload(seq: int, size: int = 188 * 16) -> bytes:
    """Deterministic synthetic MPEG-TS-like packet bytes unique per sequence number."""
    block = bytearray()
    pkt_count = max(1, size // 188)
    for i in range(pkt_count):
        pkt = bytearray(188)
        pkt[0] = 0x47
        pkt[1] = seq & 0xFF
        pkt[2] = i & 0xFF
        for j in range(3, 188):
            pkt[j] = (seq * 31 + i * 7 + j) & 0xFF
        block.extend(pkt)
    return bytes(block)


class HlsParserAndSecurityTests(unittest.TestCase):
    def test_validate_media_uri(self) -> None:
        self.assertEqual(
            validate_media_uri("https://cdn.example.com/a/b.m3u8?sig=1"),
            "https://cdn.example.com/a/b.m3u8?sig=1",
        )
        for bad in (
            "",
            "file:///etc/passwd",
            "ftp://example.com/a.m3u8",
            "http:///nohost.m3u8",
            "http://user:pass@example.com/a.m3u8",
            "http://example.com/a.m3u8\r\nInjected: 1",
            "http://example.com/a\x00.m3u8",
            "http://example.com:99999/a.m3u8",
            "http://example.com:0/a.m3u8",
            "http://example.com:abc/a.m3u8",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(UnsupportedStreamError):
                    validate_media_uri(bad)

    def test_config_validation(self) -> None:
        HlsConfig().validate()
        for bad_kwargs in (
            {"mode": "unknown"},
            {"quality": "1080"},
            {"segment_threads": 0},
            {"segment_threads": 11},
            {"segment_threads": True},
            {"connect_timeout_s": float("nan")},
            {"read_timeout_s": 0},
            {"max_runtime_s": float("inf")},
            {"poll_min_s": 2.0, "poll_max_s": 1.0},
            {"max_segment_bytes": False},
        ):
            with self.subTest(kwargs=bad_kwargs):
                with self.assertRaises(ValueError):
                    HlsConfig(**bad_kwargs).validate()

    def test_master_variant_selection_and_separate_av(self) -> None:
        master_text = """#EXTM3U
#EXT-X-I-FRAME-STREAM-INF:BANDWIDTH=100000,URI="iframe.m3u8"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud-sep",NAME="jp",URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=1500000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2"
720_low.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
720_high.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="aud-sep"
1080_sep.m3u8
"""
        parsed = parse_m3u8(master_text, "https://cdn.example.com/live/master.m3u8")
        self.assertIsInstance(parsed, MasterPlaylist)
        assert isinstance(parsed, MasterPlaylist)
        self.assertEqual(len(parsed.variants), 3)

        v720 = select_variant(parsed, "720p")
        self.assertEqual(v720.uri, "https://cdn.example.com/live/720_high.m3u8")
        self.assertEqual(v720.height, 720)

        with self.assertRaisesRegex(UnsupportedStreamError, "QUALITY_UNAVAILABLE"):
            select_variant(parsed, "480p")

        with self.assertRaisesRegex(UnsupportedStreamError, "SEPARATE_AV_TRACKS"):
            select_variant(parsed, "best")

    def test_media_rejects_encryption_m4s_map_byterange_invalid_duration(self) -> None:
        base = "https://cdn.example.com/live/index.m3u8"
        cases = [
            ("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k.key\"\n#EXTINF:2.0,\n0.ts\n", "UNSUPPORTED_ENCRYPTION"),
            ("#EXTM3U\n#EXT-X-MAP:URI=\"init.mp4\"\n#EXTINF:2.0,\n0.ts\n", "UNSUPPORTED_LAYOUT"),
            ("#EXTM3U\n#EXT-X-BYTERANGE:100@0\n#EXTINF:2.0,\n0.ts\n", "UNSUPPORTED_LAYOUT"),
            ("#EXTM3U\n#EXTINF:2.0,\n0.m4s\n", "UNSUPPORTED_LAYOUT"),
            ("#EXTM3U\n#EXT-X-I-FRAMES-ONLY\n#EXTINF:2.0,\n0.ts\n", "UNSUPPORTED_PLAYLIST"),
            ("#EXTM3U\n#EXTINF:nan,\n0.ts\n", "INVALID_DURATION"),
            ("#EXTM3U\n#EXTINF:-1.0,\n0.ts\n", "INVALID_DURATION"),
            ("#EXTM3U\n#EXTINF:0,\n0.ts\n", "INVALID_DURATION"),
            ("#EXTM3U\n#EXTINF:0.0,\n0.ts\n", "INVALID_DURATION"),
            ("#EXTM3UX\n#EXTINF:2.0,\n0.ts\n", "UNSUPPORTED_PLAYLIST"),
            ("NOT A PLAYLIST", "UNSUPPORTED_PLAYLIST"),
        ]
        for body, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                with self.assertRaisesRegex(UnsupportedStreamError, expected_code):
                    parse_m3u8(body, base)

        # METHOD=NONE key is allowed
        ok = parse_m3u8(
            "#EXTM3U\n#EXT-X-KEY:METHOD=NONE\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n0.ts\n#EXT-X-ENDLIST\n",
            base,
        )
        self.assertIsInstance(ok, MediaPlaylist)
        assert isinstance(ok, MediaPlaylist)
        self.assertEqual(len(ok.segments), 1)
        self.assertTrue(ok.is_endlist)

    def test_redirect_security_and_no_x_authorization(self) -> None:
        seen_auth: list[str | None] = []

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            seen_auth.append(req.headers.get("X-Authorization"))
            if req.path == "/redir-ok":
                _send_bytes(req, 302, b"", headers={"Location": "/final"})
            elif req.path == "/final":
                _send_bytes(req, 200, b"hello")
            elif req.path == "/redir-bad-scheme":
                _send_bytes(req, 302, b"", headers={"Location": "file:///etc/passwd"})
            elif req.path == "/redir-userinfo":
                _send_bytes(req, 302, b"", headers={"Location": "http://u:p@127.0.0.1/final"})
            elif req.path.startswith("/loop/"):
                n = int(req.path.rsplit("/", 1)[1])
                _send_bytes(req, 302, b"", headers={"Location": f"/loop/{n + 1}"})
            else:
                _send_bytes(req, 404, b"not found")

        with _LoopbackServer(handler) as srv, HlsHttpClient() as client:
            resp = client.get(
                f"{srv.base_url}/redir-ok",
                headers={"X-Authorization": "Bearer secret"},
            )
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.body, b"hello")
            self.assertEqual(resp.final_url, f"{srv.base_url}/final")
            self.assertTrue(all(v is None for v in seen_auth))

            with self.assertRaisesRegex(UnsupportedStreamError, "UNSUPPORTED_URI"):
                client.get(f"{srv.base_url}/redir-bad-scheme")

            with self.assertRaisesRegex(UnsupportedStreamError, "INVALID_URI"):
                client.get(f"{srv.base_url}/redir-userinfo")

            with self.assertRaisesRegex(HlsError, "TOO_MANY_REDIRECTS"):
                client.get(f"{srv.base_url}/loop/0")

        # After close, client rejects new requests.
        with self.assertRaisesRegex(RuntimeError, "TRANSPORT_CLOSED"):
            client.get("http://127.0.0.1/final")


class HlsRecorderLoopbackTests(unittest.TestCase):
    def test_vod_out_of_order_concurrent_exact_order_and_bounded_buffer(self) -> None:
        segments = {i: _make_ts_payload(i, 188 * 24) for i in range(8)}
        delays = {0: 0.25, 1: 0.12, 2: 0.01, 3: 0.02, 4: 0.18, 5: 0.01, 6: 0.03, 7: 0.0}
        playlist = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
        for i in range(8):
            playlist += f"#EXTINF:2.0,\nseg_{i}.ts\n"
        playlist += "#EXT-X-ENDLIST\n"

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/vod/master.m3u8":
                body = (
                    "#EXTM3U\n"
                    "#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=1280x720\n"
                    "media.m3u8\n"
                ).encode()
                _send_bytes(req, 200, body, "application/vnd.apple.mpegurl")
            elif req.path == "/vod/media.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/vod/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                time.sleep(delays[seq])
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "vod.ts"
            idx = LiveSegmentIndex()
            progress_events: list[dict] = []
            # Tight buffer forces head-of-line admission without deadlocking!
            cfg = HlsConfig(
                mode="vod",
                quality="720p",
                segment_threads=4,
                max_buffer_bytes=188 * 24,
            )
            res = record_hls(
                f"{srv.base_url}/vod/master.m3u8",
                out,
                cfg,
                segment_index=idx,
                on_progress=progress_events.append,
            )
            self.assertTrue(res.ended_cleanly)
            self.assertFalse(res.cancelled)
            self.assertEqual(res.stop_reason, "VOD_COMPLETE")
            self.assertEqual(res.segments_written, 8)
            self.assertEqual(res.segments_missing, 0)
            self.assertEqual(res.selected_height, 720)
            raw = out.read_bytes()
            self.assertEqual(raw, b"".join(segments[i] for i in range(8)))

            written, ended, target_dur = idx.snapshot()
            self.assertTrue(ended)
            self.assertEqual(target_dur, 2.0)
            self.assertEqual(len(written), 8)
            for i, ws in enumerate(written):
                self.assertEqual(ws.seq, i)
                self.assertEqual(raw[ws.byte_offset : ws.byte_offset + ws.byte_len], segments[i])
            self.assertTrue(len(progress_events) >= 1)

            # Exclusive file creation refuses overwriting existing staging file.
            with self.assertRaises(FileExistsError):
                record_hls(f"{srv.base_url}/vod/master.m3u8", out, cfg)

    def test_vod_requires_endlist(self) -> None:
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n0.ts\n"

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            with self.assertRaisesRegex(UnsupportedStreamError, "FINITE_MEDIA_PLAYLIST_REQUIRED"):
                record_hls(f"{srv.base_url}/live.m3u8", Path(td) / "a.ts", HlsConfig(mode="vod"))

    def test_live_sliding_window_and_endlist(self) -> None:
        lock = threading.Lock()
        poll_count = 0
        segments = {i: _make_ts_payload(i, 188 * 8) for i in range(5)}

        def build_pl(step: int) -> bytes:
            # Step 0: [0,1]; Step 1: [1,2,3]; Step 2+: [2,3,4] + ENDLIST
            if step == 0:
                start, end, ended = 0, 2, False
            elif step == 1:
                start, end, ended = 1, 4, False
            else:
                start, end, ended = 2, 5, True
            lines = [
                "#EXTM3U",
                "#EXT-X-TARGETDURATION:1",
                f"#EXT-X-MEDIA-SEQUENCE:{start}",
            ]
            for seq in range(start, end):
                sec = 10 + seq
                lines.append(f"#EXT-X-PROGRAM-DATE-TIME:2026-12-24T12:00:{sec:02d}.000Z")
                lines.append("#EXTINF:1.0,")
                lines.append(f"seg_{seq}.ts")
            if ended:
                lines.append("#EXT-X-ENDLIST")
            return ("\n".join(lines) + "\n").encode()

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            nonlocal poll_count
            if req.path == "/live/index.m3u8":
                with lock:
                    step = poll_count
                    poll_count += 1
                _send_bytes(req, 200, build_pl(step), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/live/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "live.ts"
            cfg = HlsConfig(mode="live", segment_threads=3, poll_min_s=0.05, poll_max_s=0.1)
            res = record_hls(f"{srv.base_url}/live/index.m3u8", out, cfg)
            self.assertTrue(res.ended_cleanly)
            self.assertEqual(res.stop_reason, "ENDLIST")
            self.assertEqual(res.segments_written, 5)
            self.assertEqual(res.segments_missing, 0)
            self.assertIsNotNone(res.first_pdt_ts)
            self.assertIsNotNone(res.last_pdt_end_ts)
            self.assertAlmostEqual(res.last_pdt_end_ts - res.first_pdt_ts, 5.0, places=3)
            self.assertEqual(out.read_bytes(), b"".join(segments[i] for i in range(5)))

    def test_weak_network_retry_and_permanent_404_gap(self) -> None:
        lock = threading.Lock()
        attempts: dict[int, int] = {}
        segments = {i: _make_ts_payload(i, 188 * 6) for i in range(4)}
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
            + "".join(f"#EXTINF:2.0,\nseg_{i}.ts\n" for i in range(4))
            + "#EXT-X-ENDLIST\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                with lock:
                    attempts[seq] = attempts.get(seq, 0) + 1
                    n = attempts[seq]
                if seq == 1 and n <= 2:
                    _send_bytes(req, 503, b"busy")
                    return
                if seq == 2:
                    _send_bytes(req, 404, b"gone")
                    return
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "weak.ts"
            cfg = HlsConfig(
                mode="vod",
                segment_threads=3,
                segment_max_attempts=4,
                retry_backoff_base_s=0.02,
            )
            res = record_hls(f"{srv.base_url}/index.m3u8", out, cfg)
            self.assertTrue(res.ended_cleanly)
            self.assertEqual(res.stop_reason, "VOD_COMPLETE")
            self.assertEqual(res.segments_written, 3)
            self.assertEqual(res.segments_missing, 1)
            self.assertEqual(res.playlist_start_seq, 0)
            self.assertEqual(res.playlist_total_segments, 4)
            self.assertEqual(attempts[1], 3)
            self.assertEqual(attempts[2], 1)  # 404 is not retried
            self.assertEqual(len(res.gaps), 1)
            self.assertEqual(res.gaps[0].seq, 2)
            self.assertEqual(res.gaps[0].reason, "FETCH_FAILED")
            self.assertEqual(res.gaps[0].playlist_index, 3)
            self.assertAlmostEqual(res.gaps[0].media_offset_s or 0.0, 4.0)
            self.assertEqual(res.gaps[0].segment_uri, "seg_2.ts")
            self.assertEqual(res.gaps[0].detail, "HTTP_404")
            self.assertEqual(out.read_bytes(), segments[0] + segments[1] + segments[3])

    def test_live_window_skip_gap_detection(self) -> None:
        lock = threading.Lock()
        poll_count = 0
        segments = {i: _make_ts_payload(i, 188 * 4) for i in (0, 1, 4, 5)}

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            nonlocal poll_count
            if req.path == "/skip/index.m3u8":
                with lock:
                    step = poll_count
                    poll_count += 1
                if step == 0:
                    body = "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n#EXTINF:1.0,\nseg_0.ts\n#EXTINF:1.0,\nseg_1.ts\n"
                else:
                    body = "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:4\n#EXTINF:1.0,\nseg_4.ts\n#EXTINF:1.0,\nseg_5.ts\n#EXT-X-ENDLIST\n"
                _send_bytes(req, 200, body.encode(), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/skip/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "skip.ts"
            cfg = HlsConfig(mode="live", segment_threads=2, poll_min_s=0.05, poll_max_s=0.1)
            res = record_hls(f"{srv.base_url}/skip/index.m3u8", out, cfg)
            self.assertTrue(res.ended_cleanly)
            self.assertEqual(res.segments_written, 4)
            self.assertEqual(res.segments_missing, 2)
            self.assertEqual([g.seq for g in res.gaps], [2, 3])
            self.assertTrue(all(g.reason == "WINDOW_SKIPPED" for g in res.gaps))
            self.assertEqual(out.read_bytes(), segments[0] + segments[1] + segments[4] + segments[5])

    def test_mid_stream_403_seamless_re_resolve(self) -> None:
        segments = {i: _make_ts_payload(i, 188 * 6) for i in range(6)}

        def make_pl(start: int, end: int, ended: bool) -> bytes:
            lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:1", f"#EXT-X-MEDIA-SEQUENCE:{start}"]
            for seq in range(start, end):
                lines.append("#EXTINF:1.0,")
                lines.append(f"seg_{seq}.ts")
            if ended:
                lines.append("#EXT-X-ENDLIST")
            return ("\n".join(lines) + "\n").encode()

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/v1/index.m3u8":
                _send_bytes(req, 200, make_pl(0, 4, False), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/v1/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                if seq >= 3:
                    _send_bytes(req, 403, b"expired")
                else:
                    _send_bytes(req, 200, segments[seq], "video/mp2t")
            elif req.path == "/v2/index.m3u8":
                _send_bytes(req, 200, make_pl(2, 6, True), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/v2/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "renew.ts"
            cfg = HlsConfig(
                mode="live",
                segment_threads=3,
                poll_min_s=0.05,
                poll_max_s=0.1,
                re_resolve_cooldown_s=0.0,
                max_re_resolves=3,
            )
            res = record_hls(
                f"{srv.base_url}/v1/index.m3u8",
                out,
                cfg,
                re_resolve=lambda: f"{srv.base_url}/v2/index.m3u8",
            )
            self.assertTrue(res.ended_cleanly)
            self.assertEqual(res.reconnects, 1)
            self.assertEqual(res.segments_written, 6)
            self.assertEqual(res.segments_missing, 0)
            self.assertEqual(out.read_bytes(), b"".join(segments[i] for i in range(6)))

    def test_cancel_stall_timeout_and_max_runtime(self) -> None:
        playlist = "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n"

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            # 1. cancel_event
            ev = threading.Event()
            threading.Timer(0.1, ev.set).start()
            t0 = time.monotonic()
            res_c = record_hls(
                f"{srv.base_url}/live.m3u8",
                Path(td) / "cancel.ts",
                HlsConfig(mode="live", poll_min_s=0.5, poll_max_s=1.0),
                cancel_event=ev,
            )
            self.assertTrue(res_c.cancelled)
            self.assertEqual(res_c.stop_reason, "CANCELLED")
            self.assertLess(time.monotonic() - t0, 1.0)

            # 2. stall_timeout_s
            res_s = record_hls(
                f"{srv.base_url}/live.m3u8",
                Path(td) / "stall.ts",
                HlsConfig(mode="live", poll_min_s=0.05, poll_max_s=0.1, stall_timeout_s=0.25),
            )
            self.assertFalse(res_s.ended_cleanly)
            self.assertEqual(res_s.stop_reason, "STALL_TIMEOUT")

            # 3. max_runtime_s
            res_m = record_hls(
                f"{srv.base_url}/live.m3u8",
                Path(td) / "maxrt.ts",
                HlsConfig(mode="live", poll_min_s=0.05, poll_max_s=0.1, stall_timeout_s=5.0, max_runtime_s=0.2),
            )
            self.assertFalse(res_m.ended_cleanly)
            self.assertEqual(res_m.stop_reason, "MAX_RUNTIME")

    def test_oversized_segment_rejected_without_oom(self) -> None:
        small = _make_ts_payload(0, 188 * 2)
        big = _make_ts_payload(1, 188 * 200)
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
            "#EXTINF:2.0,\nsmall.ts\n"
            "#EXTINF:2.0,\nbig.ts\n"
            "#EXT-X-ENDLIST\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path == "/small.ts":
                _send_bytes(req, 200, small, "video/mp2t")
            elif req.path == "/big.ts":
                _send_bytes(req, 200, big, "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "capped.ts"
            cfg = HlsConfig(mode="vod", max_segment_bytes=4096, segment_threads=2)
            res = record_hls(f"{srv.base_url}/index.m3u8", out, cfg)
            self.assertEqual(res.segments_written, 1)
            self.assertEqual(res.segments_missing, 1)
            self.assertEqual(res.gaps[0].seq, 1)
            self.assertEqual(res.gaps[0].reason, "FETCH_FAILED")
            self.assertEqual(out.read_bytes(), small)

    def test_slow_trickle_segment_cancelled_promptly(self) -> None:
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:0\n"
            "#EXTINF:10.0,\ntrickle.ts\n#EXT-X-ENDLIST\n"
        )
        # Sub-buffer 512B trickle (much smaller than 16KB chunk size) proves
        # single-recv read1 cancellation does not wait to accumulate 16KB.
        chunk = b"x" * 512

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path == "/trickle.ts":
                req.send_response(200)
                req.send_header("Content-Type", "video/mp2t")
                req.send_header("Content-Length", str(len(chunk) * 200))
                req.end_headers()
                try:
                    for _ in range(200):
                        req.wfile.write(chunk)
                        req.wfile.flush()
                        time.sleep(0.2)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            ev = threading.Event()
            timer = threading.Timer(0.5, ev.set)
            timer.start()
            t0 = time.monotonic()
            try:
                res = record_hls(
                    f"{srv.base_url}/index.m3u8",
                    Path(td) / "trickle.ts",
                    HlsConfig(mode="vod", segment_threads=1, read_timeout_s=10.0),
                    cancel_event=ev,
                )
            finally:
                timer.cancel()
            elapsed = time.monotonic() - t0
            self.assertTrue(res.cancelled)
            self.assertEqual(res.stop_reason, "CANCELLED")
            self.assertLess(elapsed, 1.5)

    def test_max_runtime_stops_segment_retries_immediately(self) -> None:
        lock = threading.Lock()
        attempts = 0
        post_stop_attempts = 0
        stopped_flag = threading.Event()
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
            "#EXTINF:2.0,\nretry.ts\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            nonlocal attempts, post_stop_attempts
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path == "/retry.ts":
                with lock:
                    attempts += 1
                    if stopped_flag.is_set():
                        post_stop_attempts += 1
                _send_bytes(req, 503, b"retry me")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            t0 = time.monotonic()
            res = record_hls(
                f"{srv.base_url}/index.m3u8",
                Path(td) / "maxrt_retry.ts",
                HlsConfig(
                    mode="live",
                    segment_threads=1,
                    segment_max_attempts=10,
                    retry_backoff_base_s=0.5,
                    max_runtime_s=0.25,
                    stall_timeout_s=10.0,
                    poll_min_s=0.5,
                    poll_max_s=1.0,
                ),
            )
            stopped_flag.set()
            elapsed = time.monotonic() - t0
            self.assertEqual(res.stop_reason, "MAX_RUNTIME")
            self.assertLess(elapsed, 1.5)
            time.sleep(0.3)
            with lock:
                self.assertEqual(post_stop_attempts, 0)
                self.assertLessEqual(attempts, 2)

    def test_fetch_segment_value_error_isolated_as_single_gap(self) -> None:
        from recorder.hls import Segment, _fetch_segment_with_retries

        class _ValueErrorClient:
            def get(self, *args, **kwargs):
                raise ValueError("Port out of range")

        seg = Segment(seq=7, uri="http://127.0.0.1:99999/bad.ts", duration=2.0)
        fetched = _fetch_segment_with_retries(
            seg,
            HlsConfig(segment_max_attempts=3),
            _ValueErrorClient(),  # type: ignore[arg-type]
            0,
            None,
        )
        self.assertIsNone(fetched.data)
        self.assertEqual(fetched.missing_reason, "FETCH_FAILED")
        self.assertIn("Port out of range", fetched.error)

    def test_live_segment_index_bytes_flushed_before_publish(self) -> None:
        segments = {i: _make_ts_payload(i, 188 * 12) for i in range(6)}
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:0\n"
            + "".join(f"#EXTINF:1.0,\nseg_{i}.ts\n" for i in range(6))
            + "#EXT-X-ENDLIST\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                time.sleep(0.03)
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "live_flush.ts"
            idx = LiveSegmentIndex()
            consumer_errors: list[str] = []
            seen_seqs: set[int] = set()
            stop_consumer = threading.Event()

            def consumer() -> None:
                while not stop_consumer.is_set():
                    written, ended, _ = idx.snapshot()
                    if written and out.exists():
                        with out.open("rb") as fh:
                            for ws in written:
                                if ws.seq in seen_seqs:
                                    continue
                                fh.seek(ws.byte_offset)
                                data = fh.read(ws.byte_len)
                                if data != segments[ws.seq]:
                                    consumer_errors.append(
                                        f"seq={ws.seq} expected={len(segments[ws.seq])} got={len(data)}"
                                    )
                                seen_seqs.add(ws.seq)
                    if ended:
                        break
                    time.sleep(0.005)

            t = threading.Thread(target=consumer, daemon=True)
            t.start()
            try:
                res = record_hls(
                    f"{srv.base_url}/index.m3u8",
                    out,
                    HlsConfig(mode="vod", segment_threads=3, write_buffer_bytes=1024 * 1024),
                    segment_index=idx,
                )
            except BaseException:
                stop_consumer.set()
                raise
            finally:
                t.join(timeout=2.0)
                stop_consumer.set()

            self.assertTrue(res.ended_cleanly)
            self.assertEqual(consumer_errors, [])
            self.assertEqual(seen_seqs, set(range(6)))

    def test_initial_re_resolve_failure_and_encrypted_stream_leave_no_zero_byte_file(self) -> None:
        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/403.m3u8":
                _send_bytes(req, 403, b"forbidden")
            elif req.path == "/enc.m3u8":
                body = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.key"\n#EXTINF:2.0,\n0.ts\n'
                _send_bytes(req, 200, body.encode(), "application/vnd.apple.mpegurl")
            else:
                _send_bytes(req, 404, b"")

        def broken_resolve() -> str:
            raise RuntimeError("renew exploded")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out1 = Path(td) / "init_403.ts"
            idx1 = LiveSegmentIndex()
            res1 = record_hls(
                f"{srv.base_url}/403.m3u8",
                out1,
                HlsConfig(mode="live", max_re_resolves=2),
                re_resolve=broken_resolve,
                segment_index=idx1,
            )
            self.assertEqual(res1.stop_reason, "FATAL_ERROR")
            self.assertIn("renew exploded", res1.error)
            self.assertFalse(out1.exists())
            _, ended1, _ = idx1.snapshot()
            self.assertTrue(ended1)

            out2 = Path(td) / "enc.ts"
            idx2 = LiveSegmentIndex()
            with self.assertRaisesRegex(UnsupportedStreamError, "UNSUPPORTED_ENCRYPTION"):
                record_hls(
                    f"{srv.base_url}/enc.m3u8",
                    out2,
                    HlsConfig(mode="live"),
                    segment_index=idx2,
                )
            self.assertFalse(out2.exists())
            _, ended2, _ = idx2.snapshot()
            self.assertTrue(ended2)

    def test_cross_origin_redirect_strips_sensitive_headers(self) -> None:
        captured: dict[str, dict[str, str | None]] = {}

        def dest_handler(req: http.server.BaseHTTPRequestHandler) -> None:
            captured["dest"] = {
                "authorization": req.headers.get("Authorization"),
                "cookie": req.headers.get("Cookie"),
                "proxy-authorization": req.headers.get("Proxy-Authorization"),
                "x-custom": req.headers.get("X-Custom"),
            }
            _send_bytes(req, 200, b"ok-dest")

        with _LoopbackServer(dest_handler) as dest:
            def src_handler(req: http.server.BaseHTTPRequestHandler) -> None:
                if req.path == "/cross":
                    _send_bytes(req, 302, b"", headers={"Location": f"{dest.base_url}/final"})
                elif req.path == "/same":
                    _send_bytes(req, 302, b"", headers={"Location": "/same-final"})
                elif req.path == "/same-final":
                    captured["same"] = {
                        "authorization": req.headers.get("Authorization"),
                        "cookie": req.headers.get("Cookie"),
                    }
                    _send_bytes(req, 200, b"ok-same")
                else:
                    _send_bytes(req, 404, b"")

            with _LoopbackServer(src_handler) as src, HlsHttpClient() as client:
                hdrs = {
                    "Authorization": "Bearer topsecret",
                    "Cookie": "sid=abc",
                    "Proxy-Authorization": "Basic xyz",
                    "X-Custom": "keepme",
                }
                r_cross = client.get(f"{src.base_url}/cross", headers=hdrs)
                self.assertEqual(r_cross.body, b"ok-dest")
                self.assertIsNone(captured["dest"]["authorization"])
                self.assertIsNone(captured["dest"]["cookie"])
                self.assertIsNone(captured["dest"]["proxy-authorization"])
                self.assertEqual(captured["dest"]["x-custom"], "keepme")

                r_same = client.get(f"{src.base_url}/same", headers=hdrs)
                self.assertEqual(r_same.body, b"ok-same")
                self.assertEqual(captured["same"]["authorization"], "Bearer topsecret")
                self.assertEqual(captured["same"]["cookie"], "sid=abc")

    def test_gaps_sorted_by_seq(self) -> None:
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
            + "".join(f"#EXTINF:2.0,\nseg_{i}.ts\n" for i in range(4))
            + "#EXT-X-ENDLIST\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/index.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path == "/seg_1.ts":
                time.sleep(0.2)
                _send_bytes(req, 404, b"late-404")
            elif req.path == "/seg_3.ts":
                _send_bytes(req, 404, b"early-404")
            elif req.path.startswith("/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                _send_bytes(req, 200, _make_ts_payload(seq, 188 * 2), "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            res = record_hls(
                f"{srv.base_url}/index.m3u8",
                Path(td) / "gaps.ts",
                HlsConfig(mode="vod", segment_threads=4),
            )
            self.assertEqual([g.seq for g in res.gaps], [1, 3])

    def test_vod_high_concurrency_config_validation(self) -> None:
        HlsConfig(mode="vod", segment_threads=16).validate()
        HlsConfig(mode="vod", segment_threads=32).validate()
        with self.assertRaises(ValueError):
            HlsConfig(mode="vod", segment_threads=33).validate()
        with self.assertRaises(ValueError):
            HlsConfig(mode="live", segment_threads=11).validate()

    def test_vod_cancel_and_resume_with_new_signed_query_and_integrity_checks(self) -> None:
        seg_count = 6
        payloads = [_make_ts_payload(i, 188 * 8) for i in range(seg_count)]
        expected_full = b"".join(payloads)
        run_token = ["sig1"]
        requested_seqs: list[int] = []
        cancel_ev = threading.Event()
        seg3_gate = threading.Event()

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            path_only = req.path.split("?", 1)[0]
            if path_only == "/vod.m3u8":
                pl = (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
                    + "".join(
                        f"#EXTINF:2.0,\nseg_{i}.ts?token={run_token[0]}\n"
                        for i in range(seg_count)
                    )
                    + "#EXT-X-ENDLIST\n"
                )
                _send_bytes(req, 200, pl.encode(), "application/vnd.apple.mpegurl")
                return
            if path_only.startswith("/seg_") and path_only.endswith(".ts"):
                seq = int(path_only[len("/seg_") : -len(".ts")])
                requested_seqs.append(seq)
                if run_token[0] == "sig1" and seq == 2:
                    # Wait briefly after seg 0,1 are written, then trigger cancel while seg 2 blocks
                    seg3_gate.wait(timeout=2.0)
                    cancel_ev.set()
                    time.sleep(0.05)
                _send_bytes(req, 200, payloads[seq], "video/mp2t")
                return
            _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            staging = Path(td) / "vod_job.ts"
            resume = Path(td) / "vod_job.resume.json"

            def on_prog(info: dict) -> None:
                if info["segments_written"] >= 2:
                    seg3_gate.set()

            # Run 1: downloads seg 0 & 1, then cancels
            res1 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=1),
                cancel_event=cancel_ev,
                on_progress=on_prog,
                resume_state_path=resume,
            )
            self.assertTrue(res1.cancelled)
            self.assertFalse(res1.resumed)
            self.assertGreaterEqual(res1.segments_written, 2)
            self.assertLess(res1.segments_written, seg_count)
            self.assertTrue(staging.is_file())
            self.assertTrue(resume.is_file())
            saved_segs = res1.segments_written
            saved_bytes = res1.bytes_written

            # Append garbage trailing uncheckpointed bytes (simulating abrupt crash) -> must truncate cleanly!
            with staging.open("ab") as fh:
                fh.write(b"UNCOMMITTED_TAIL_BYTES")

            # Run 2: new signed URLs (?token=sig2), high concurrency -> must resume from saved_segs!
            requested_seqs.clear()
            run_token[0] = "sig2"
            res2 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=16),
                resume_state_path=resume,
            )
            self.assertFalse(res2.cancelled)
            self.assertTrue(res2.ended_cleanly)
            self.assertTrue(res2.resumed)
            self.assertEqual(res2.resumed_bytes, saved_bytes)
            self.assertEqual(res2.resumed_segments, saved_segs)
            self.assertEqual(res2.segments_written, seg_count)
            # Segments already committed before cancel must NEVER be re-downloaded
            self.assertEqual(sorted(requested_seqs), list(range(saved_segs, seg_count)))
            self.assertEqual(staging.read_bytes(), expected_full)

            # Run 3: checkpoint is now at 100% (next_write_seq == seg_count) -> 0 segment downloads!
            requested_seqs.clear()
            res3 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=16),
                resume_state_path=resume,
            )
            self.assertTrue(res3.ended_cleanly)
            self.assertTrue(res3.resumed)
            self.assertEqual(requested_seqs, [])
            self.assertEqual(staging.read_bytes(), expected_full)

            # Run 4: corrupted tail bytes in .ts -> must reject checkpoint and re-download fresh
            corrupt = bytearray(staging.read_bytes())
            corrupt[-1] ^= 0xFF
            staging.write_bytes(bytes(corrupt))
            requested_seqs.clear()
            res4 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=8),
                resume_state_path=resume,
            )
            self.assertFalse(res4.resumed)
            self.assertTrue(res4.ended_cleanly)
            self.assertEqual(sorted(requested_seqs), list(range(seg_count)))
            self.assertEqual(staging.read_bytes(), expected_full)

    def test_vod_out_of_order_failure_before_cancel_retries_on_resume(self) -> None:
        seg_count = 4
        payloads = [_make_ts_payload(i, 188 * 4) for i in range(seg_count)]
        run_no = [1]
        cancel_ev = threading.Event()
        seg2_failed = threading.Event()

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/vod.m3u8":
                pl = (
                    "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
                    + "".join(f"#EXTINF:2.0,\nseg_{i}.ts\n" for i in range(seg_count))
                    + "#EXT-X-ENDLIST\n"
                )
                _send_bytes(req, 200, pl.encode(), "application/vnd.apple.mpegurl")
                return
            if req.path.startswith("/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                if run_no[0] == 1:
                    if seq == 2:
                        seg2_failed.set()
                        _send_bytes(req, 404, b"transient-miss")
                        return
                    if seq == 1:
                        seg2_failed.wait(timeout=2.0)
                        cancel_ev.set()
                        time.sleep(0.05)
                _send_bytes(req, 200, payloads[seq], "video/mp2t")
                return
            _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            staging = Path(td) / "ooo.ts"
            resume = Path(td) / "ooo.resume.json"
            res1 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=3, segment_max_attempts=1),
                cancel_event=cancel_ev,
                resume_state_path=resume,
            )
            self.assertTrue(res1.cancelled)
            self.assertGreaterEqual(res1.segments_written, 1)

            # Run 2: seq 2 (which failed out-of-order ahead of next_write_seq) is retried cleanly!
            run_no[0] = 2
            res2 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                staging,
                HlsConfig(mode="vod", segment_threads=4),
                resume_state_path=resume,
            )
            self.assertTrue(res2.resumed)
            self.assertTrue(res2.ended_cleanly)
            self.assertEqual(res2.segments_missing, 0)
            self.assertEqual(staging.read_bytes(), b"".join(payloads))

    def test_vod_checkpoint_storage_error_swallowed_and_zero_byte_cancel_cleans_file(self) -> None:
        from unittest import mock
        from recorder.util import StorageError

        payloads = [_make_ts_payload(i, 188 * 2) for i in range(2)]
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
            + "".join(f"#EXTINF:2.0,\nseg_{i}.ts\n" for i in range(2))
            + "#EXT-X-ENDLIST\n"
        )

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            if req.path == "/vod.m3u8":
                _send_bytes(req, 200, playlist.encode(), "application/vnd.apple.mpegurl")
            elif req.path.startswith("/seg_"):
                seq = int(req.path.split("_")[1].split(".")[0])
                _send_bytes(req, 200, payloads[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            # 1. StorageError during best-effort checkpoint write must NOT crash recording
            st1 = Path(td) / "storage_err.ts"
            rp1 = Path(td) / "storage_err.resume.json"
            with mock.patch("recorder.hls.write_json_atomic", side_effect=StorageError("DISK_FULL", rp1)):
                res1 = record_hls(
                    f"{srv.base_url}/vod.m3u8",
                    st1,
                    HlsConfig(mode="vod", segment_threads=2),
                    resume_state_path=rp1,
                )
            self.assertTrue(res1.ended_cleanly)
            self.assertEqual(st1.read_bytes(), b"".join(payloads))
            self.assertFalse(rp1.exists())

            # 2. Pre-cancelled 0-byte fresh run must clean up empty .ts file
            st2 = Path(td) / "zero_cancel.ts"
            rp2 = Path(td) / "zero_cancel.resume.json"
            pre_cancel = threading.Event()
            pre_cancel.set()
            res2 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                st2,
                HlsConfig(mode="vod", segment_threads=2),
                cancel_event=pre_cancel,
                resume_state_path=rp2,
            )
            self.assertTrue(res2.cancelled)
            self.assertEqual(res2.bytes_written, 0)
            self.assertFalse(st2.exists())
            self.assertFalse(rp2.exists())

    def test_hls_config_and_http_client_proxy_modes(self) -> None:
        import os
        from unittest import mock

        HlsConfig(mode="vod", proxy_mode="system").validate()
        HlsConfig(mode="vod", proxy_mode="none").validate()
        HlsConfig(mode="vod", proxy_mode="custom", proxy_url="http://127.0.0.1:7890").validate()
        for bad_kw in (
            {"proxy_mode": "invalid"},
            {"proxy_mode": "custom", "proxy_url": ""},
            {"proxy_mode": "custom", "proxy_url": "socks5://127.0.0.1:1080"},
        ):
            with self.assertRaises(ValueError):
                HlsConfig(mode="vod", **bad_kw).validate()

        direct_pool = mock.MagicMock()
        proxy_pool = mock.MagicMock()
        with (
            mock.patch("recorder.hls.urllib3.PoolManager", return_value=direct_pool) as m_pool,
            mock.patch("recorder.hls.urllib3.ProxyManager", return_value=proxy_pool) as m_proxy,
            mock.patch("recorder.hls.urllib.request.getproxies", return_value={"https": "http://sys:8080"}),
            mock.patch.dict(os.environ, {"NO_PROXY": "*"}, clear=False),
        ):
            with HlsHttpClient(proxy_mode="none") as c_none:
                mgr = c_none._manager_for("https://cdn.example/seg.ts")
                self.assertIs(mgr, direct_pool)
            m_pool.assert_called_once()
            m_proxy.assert_not_called()

            with HlsHttpClient(proxy_mode="custom", proxy_url="http://127.0.0.1:7890") as c_custom:
                mgr2 = c_custom._manager_for("https://cdn.example/seg.ts")
                self.assertIs(mgr2, proxy_pool)
            m_proxy.assert_called_once_with("http://127.0.0.1:7890", maxsize=10)

    def test_vod_gap_strips_query_secrets_emits_progress_totals_and_resumes_legacy_v1_checkpoint(self) -> None:
        segments = {i: _make_ts_payload(i, 188 * 4) for i in range(4)}
        secret_tok = "SECRET_SIGNED_TOKEN_XYZ"
        playlist_body = (
            "#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            "#EXT-X-TARGETDURATION:6\n"
            "#EXT-X-MEDIA-SEQUENCE:100\n"
            f"#EXTINF:5.0,\nseg_100.ts?token={secret_tok}\n"
            f"#EXTINF:6.0,\nseg_101.ts?token={secret_tok}\n"
            f"#EXTINF:7.0,\nseg_102.ts?token={secret_tok}\n"
            f"#EXTINF:4.0,\nseg_103.ts?token={secret_tok}\n"
            "#EXT-X-ENDLIST\n"
        ).encode("utf-8")

        def handler(req: http.server.BaseHTTPRequestHandler) -> None:
            path_only = req.path.split("?", 1)[0]
            if path_only == "/vod.m3u8":
                _send_bytes(req, 200, playlist_body, "application/vnd.apple.mpegurl")
            elif path_only == "/seg_102.ts":
                _send_bytes(req, 404, b"missing")
            elif path_only.startswith("/seg_") and path_only.endswith(".ts"):
                seq = int(path_only[5:-3]) - 100
                _send_bytes(req, 200, segments[seq], "video/mp2t")
            else:
                _send_bytes(req, 404, b"")

        progress_events: list[dict] = []
        with _LoopbackServer(handler) as srv, tempfile.TemporaryDirectory() as td:
            out = Path(td) / "signed.ts"
            res = record_hls(
                f"{srv.base_url}/vod.m3u8",
                out,
                HlsConfig(mode="vod", segment_threads=2),
                on_progress=lambda info: progress_events.append(dict(info)),
            )
            self.assertTrue(res.ended_cleanly)
            self.assertEqual(res.playlist_start_seq, 100)
            self.assertEqual(res.playlist_total_segments, 4)
            self.assertEqual(len(res.gaps), 1)
            gap = res.gaps[0]
            self.assertEqual(gap.seq, 102)
            self.assertEqual(gap.playlist_index, 3)
            self.assertAlmostEqual(gap.media_offset_s or 0.0, 11.0)
            self.assertEqual(gap.segment_uri, "seg_102.ts")
            self.assertNotIn(secret_tok, gap.segment_uri)
            self.assertNotIn(secret_tok, gap.detail)
            self.assertTrue(progress_events)
            self.assertEqual(progress_events[-1]["segments_total"], 4)
            self.assertAlmostEqual(progress_events[-1]["expected_duration_s"], 22.0)

            # Legacy v1 checkpoint (gap without new fields) must resume and backfill metadata cleanly
            import hashlib
            import json
            from recorder.hls import _vod_playlist_fingerprint, parse_m3u8

            pl = parse_m3u8(playlist_body.decode("utf-8"), f"{srv.base_url}/vod.m3u8")
            fp = _vod_playlist_fingerprint(pl)
            out2 = Path(td) / "legacy_resume.ts"
            rp2 = Path(td) / "legacy_resume.resume.json"
            partial = segments[0] + segments[1]
            out2.write_bytes(partial)
            rp2.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "mode": "vod",
                        "quality": "best",
                        "selected_height": None,
                        "media_sequence": 100,
                        "total_segments": 4,
                        "next_write_seq": 103,
                        "bytes_written": len(partial),
                        "duration_s": 11.0,
                        "expected_duration_s": 18.0,
                        "segments_written": 2,
                        "segments_missing": 1,
                        "gaps": [{"seq": 102, "duration_s": 7.0, "reason": "FETCH_FAILED"}],
                        "discontinuities": 0,
                        "first_pdt_ts": None,
                        "last_pdt_end_ts": None,
                        "playlist_fingerprint": fp,
                        "tail_sha256": hashlib.sha256(partial).hexdigest(),
                    }
                ),
                encoding="utf-8",
            )
            res2 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                out2,
                HlsConfig(mode="vod", segment_threads=2),
                resume_state_path=rp2,
            )
            self.assertTrue(res2.resumed)
            self.assertTrue(res2.ended_cleanly)
            self.assertEqual(len(res2.gaps), 1)
            self.assertEqual(res2.gaps[0].playlist_index, 3)
            self.assertAlmostEqual(res2.gaps[0].media_offset_s or 0.0, 11.0)
            self.assertEqual(res2.gaps[0].segment_uri, "seg_102.ts")

            # Malicious checkpoint with signed query URL in segment_uri must never leak token
            out3 = Path(td) / "malicious_resume.ts"
            rp3 = Path(td) / "malicious_resume.resume.json"
            out3.write_bytes(partial)
            rp3.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "mode": "vod",
                        "quality": "best",
                        "selected_height": None,
                        "media_sequence": 100,
                        "total_segments": 4,
                        "next_write_seq": 103,
                        "bytes_written": len(partial),
                        "duration_s": 11.0,
                        "expected_duration_s": 18.0,
                        "segments_written": 2,
                        "segments_missing": 1,
                        "gaps": [
                            {
                                "seq": 102,
                                "duration_s": 7.0,
                                "reason": "FETCH_FAILED",
                                "segment_uri": "https://cdn.example?token=LEAK_SHOULD_NEVER_APPEAR",
                                "detail": "https://cdn.example/x?token=LEAK_SHOULD_NEVER_APPEAR",
                            }
                        ],
                        "discontinuities": 0,
                        "first_pdt_ts": None,
                        "last_pdt_end_ts": None,
                        "playlist_fingerprint": fp,
                        "tail_sha256": hashlib.sha256(partial).hexdigest(),
                    }
                ),
                encoding="utf-8",
            )
            res3 = record_hls(
                f"{srv.base_url}/vod.m3u8",
                out3,
                HlsConfig(mode="vod", segment_threads=2),
                resume_state_path=rp3,
            )
            self.assertTrue(res3.resumed)
            self.assertEqual(res3.gaps[0].segment_uri, "seg_102.ts")
            self.assertNotIn("LEAK_SHOULD_NEVER_APPEAR", res3.gaps[0].segment_uri)
            self.assertNotIn("LEAK_SHOULD_NEVER_APPEAR", res3.gaps[0].detail)

            # Live mode progress callback must forward result.playlist_total_segments
            live_events: list[dict] = []
            out_live = Path(td) / "live_progress.ts"
            res_live = record_hls(
                f"{srv.base_url}/vod.m3u8",
                out_live,
                HlsConfig(mode="live", segment_threads=2),
                on_progress=lambda info: live_events.append(dict(info)),
            )
            self.assertTrue(res_live.ended_cleanly)
            self.assertEqual(res_live.playlist_total_segments, 4)
            self.assertTrue(live_events)
            self.assertEqual(live_events[-1]["segments_total"], 4)


if __name__ == "__main__":
    unittest.main()
