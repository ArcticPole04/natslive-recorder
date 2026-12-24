"""Tests for local read-only live-watch bridge (virtual HLS, live.ts tail, players, and UI)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from desktop.core import Episode, Planner
from desktop.live_watch import (
    LiveWatchServer,
    WatchStream,
    build_external_player_cmd,
    find_ts_sync_offset,
    stream_slug,
)
from tests._qt_helpers import destroy_window


def _make_ts_packet(payload_byte: int) -> bytes:
    return bytes([0x47, 0x40, 0x00, 0x10]) + bytes([payload_byte]) * 184


def _http_raw(
    port: int,
    path: str,
    *,
    host: str | None = None,
    method: str = "GET",
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    """Raw socket HTTP helper so HEAD bodies (if accidentally sent) are detected verbatim."""
    req_host = host if host is not None else f"127.0.0.1:{port}"
    raw_req = f"{method} {path} HTTP/1.1\r\nHost: {req_host}\r\nConnection: close\r\n\r\n".encode("ascii")
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(raw_req)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    hdrs: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            hdrs[k.strip().lower()] = v.strip()
    return status, hdrs, body


def _walk_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk_strings(k)
            yield from _walk_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_strings(item)


class LiveWatchBridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.rid_main = "a" * 32
        self.rid_sub = "b" * 32
        self.rid_main_2 = "d" * 32
        self.run_main = self.media / "runs" / self.rid_main
        self.run_sub = self.media / "runs" / self.rid_sub
        self.run_main_2 = self.media / "runs" / self.rid_main_2
        (self.run_main / "a000").mkdir(parents=True, exist_ok=True)
        (self.run_sub / "a000").mkdir(parents=True, exist_ok=True)
        (self.run_main_2 / "a000").mkdir(parents=True, exist_ok=True)

    def _start_server(self, provider) -> LiveWatchServer:
        srv = LiveWatchServer(provider)
        srv.start()
        self.addCleanup(srv.stop)
        return srv

    def test_security_token_host_head_csp_license_and_path_anchoring(self):
        streams = [
            WatchStream(
                stream_id=stream_slug("18350"),
                task_key="18350",
                episode_id="18350",
                title="安全测试直播",
                camera="main",
                camera_label="主机位",
                run_dir=self.run_main,
                media_root=self.media,
                active=True,
            )
        ]
        srv = self._start_server(lambda: list(streams))

        # 1. Missing/wrong token & DNS rebinding Host -> 403; HEAD MUST return empty body!
        for path, host in (
            ("/streams.json", None),
            ("/wrong-token/streams.json", None),
            (f"/{srv.token}/streams.json", f"evil.invalid:{srv.port}"),
        ):
            st, _, _ = _http_raw(srv.port, path, host=host, method="GET")
            self.assertEqual(st, 403)
            st_h, _, body_h = _http_raw(srv.port, path, host=host, method="HEAD")
            self.assertEqual(st_h, 403)
            self.assertEqual(body_h, b"")

        # 2. Bare /<token> redirects to /<token>/watch
        st, hdrs, _ = _http_raw(srv.port, f"/{srv.token}")
        self.assertEqual(st, 302)
        self.assertEqual(hdrs.get("location"), f"/{srv.token}/watch")

        # 3. Watch HTML + vendored offline hls.light.min.js + Apache-2.0 full license check
        st, hdrs, html = _http_raw(srv.port, f"/{srv.token}/watch")
        self.assertEqual(st, 200)
        self.assertIn("content-security-policy", hdrs)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        html_text = html.decode("utf-8")
        self.assertIn("assets/hls.light.min.js", html_text)
        self.assertNotIn("https://", html_text)
        # DVR regression guard: must not snap DVR back to live edge with finite max latency
        self.assertIn("liveMaxLatencyDurationCount: Infinity", html_text)
        # Native HLS reuse + run_gen tracking guard
        self.assertIn('p.mode = "native"', html_text)
        self.assertIn("stream.run_gen", html_text)

        st, _, js_bytes = _http_raw(srv.port, f"/{srv.token}/assets/hls.light.min.js")
        self.assertEqual(st, 200)
        self.assertGreater(len(js_bytes), 100_000)

        assets_dir = Path(__file__).resolve().parents[1] / "desktop" / "assets"
        apache_text = (assets_dir / "APACHE-2.0.txt").read_text(encoding="utf-8")
        self.assertIn("Apache License", apache_text)
        self.assertIn("Version 2.0, January 2004", apache_text)
        self.assertIn("9. Accepting Warranty or Additional Liability.", apache_text)
        self.assertIn("END OF TERMS AND CONDITIONS", apache_text)
        self.assertIn("APPENDIX: How to apply the Apache License to your work.", apache_text)
        self.assertTrue((assets_dir / "hls.light.min.js.LICENSE").is_file())

        # 4. Asset traversal rejected
        st, _, _ = _http_raw(srv.port, f"/{srv.token}/assets/../live_watch.py")
        self.assertEqual(st, 404)

        # 5. Escaped run_dir outside media_root/runs/<32-hex> ignored & parsed JSON leaks zero paths
        outside = self.root / "outside" / ("c" * 32)
        (outside / "a000").mkdir(parents=True, exist_ok=True)
        (outside / "a000" / "capture.ts").write_bytes(_make_ts_packet(1) * 4)
        streams.append(
            WatchStream(
                stream_id="escaped",
                task_key="escaped",
                episode_id="999",
                title="越界",
                camera="main",
                camera_label="主机位",
                run_dir=outside,
                media_root=self.media,
                active=True,
            )
        )
        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams.json")
        self.assertEqual(st, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual([s["stream_id"] for s in data["streams"]], ["18350"])
        root_norm = str(self.root).lower()
        root_posix = self.root.as_posix().lower()
        for val in _walk_strings(data):
            low = val.lower()
            self.assertNotIn(root_norm, low)
            self.assertNotIn(root_posix, low)
            self.assertNotIn(self.rid_main, low)
            self.assertNotIn("\\", val)
        st, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/escaped/live.ts")
        self.assertEqual(st, 404)

        # 6. External player command builder enforces loopback-only URL and safe flags
        with self.assertRaises(ValueError):
            build_external_player_cmd("vlc", Path("vlc.exe"), "https://evil.invalid/live.ts")
        vlc_cmd = build_external_player_cmd(
            "vlc", Path("vlc.exe"), srv.ts_url("18350"), title="-bad\ntitle", muted=True, new_instance=True
        )
        self.assertIn("--no-one-instance", vlc_cmd)
        self.assertIn("--no-audio", vlc_cmd)
        self.assertFalse(vlc_cmd[vlc_cmd.index("--meta-title") + 1].startswith("-"))

    def test_slow_client_segment_does_not_lock_capture_ts_and_stop_reaps_threads(self):
        # Write an 8 MiB segment so a slow reader that pauses after headers cannot drain OS buffers
        seg_big = _make_ts_packet(0x55) * 44000  # ~8.27 MiB
        ts0 = self.run_main / "a000" / "capture.ts"
        ev0 = self.run_main / "a000" / "events.jsonl"
        ts0.write_bytes(seg_big)
        ev0.write_text(
            "\n".join([
                json.dumps({"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v1", "target_duration_s": 2.0}),
                json.dumps({"event": "OBSERVED", "ts": 1.0, "seq": 1, "epoch": 0, "duration": 2.0, "uri_id": "u1"}),
                json.dumps({"event": "BUFFERED", "ts": 2.0, "seq": 1, "size": len(seg_big), "sha256": hashlib.sha256(seg_big).hexdigest()}),
            ]) + "\n",
            encoding="utf-8",
        )
        active = [True]
        ws = lambda: [  # noqa: E731
            WatchStream("18350", "18350", "18350", "慢客户端测试", "main", "主机位", self.run_main, self.media, active=active[0])
        ]
        srv = self._start_server(ws)
        gen = srv.run_gen_of(self.run_main)

        # Open a slow socket that reads HTTP 200 headers of the 8 MiB segment and STOPS reading
        slow_seg = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        self.addCleanup(slow_seg.close)
        slow_seg.sendall(
            f"GET /{srv.token}/streams/18350/seg/{gen}/a000/0.ts HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode("ascii")
        )
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            chunk = slow_seg.recv(1024)
            self.assertTrue(chunk)
            header_buf += chunk
        self.assertIn(b"200 OK", header_buf)

        # While slow_seg is STILL OPEN & paused, capture.ts MUST NOT be locked on Windows (rename succeeds!)
        renamed = ts0.with_name("capture_renamed.ts")
        os.replace(ts0, renamed)
        os.replace(renamed, ts0)

        # Also open a live.ts tail client that stays connected indefinitely, then call srv.stop()
        slow_ts = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        self.addCleanup(slow_ts.close)
        slow_ts.sendall(
            f"GET /{srv.token}/streams/18350/live.ts?from=live HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode("ascii")
        )
        ts_head = slow_ts.recv(512)
        self.assertIn(b"200 OK", ts_head)

        httpd_ref = srv._httpd
        self.assertIsNotNone(httpd_ref)
        t0 = time.monotonic()
        srv.stop()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 3.0)
        self.assertFalse(srv.running)
        with httpd_ref._conn_lock:
            self.assertEqual(len(httpd_ref._active_threads), 0)
            self.assertEqual(len(httpd_ref._active_sockets), 0)

        # Deterministic pre-entry race test: thread paused at process_request_thread entry
        # MUST already be registered before stop() runs, and cleanly reaped once stop() finishes.
        srv2 = self._start_server(ws)
        entered = threading.Event()
        release = threading.Event()
        httpd2 = srv2._httpd
        self.assertIsNotNone(httpd2)
        orig_prt = httpd2.process_request_thread

        def gated_prt(req, addr):
            entered.set()
            release.wait(timeout=3.0)
            return orig_prt(req, addr)

        httpd2.process_request_thread = gated_prt
        race_sock = socket.create_connection(("127.0.0.1", srv2.port), timeout=5)
        self.addCleanup(race_sock.close)
        race_sock.sendall(
            f"GET /{srv2.token}/streams.json HTTP/1.1\r\nHost: 127.0.0.1:{srv2.port}\r\n\r\n".encode("ascii")
        )
        self.assertTrue(entered.wait(timeout=3.0))
        with httpd2._conn_lock:
            self.assertEqual(len(httpd2._active_threads), 1)
            self.assertEqual(len(httpd2._active_sockets), 1)

        def release_soon():
            time.sleep(0.15)
            release.set()

        threading.Thread(target=release_soon, daemon=True).start()
        srv2.stop()
        with httpd2._conn_lock:
            self.assertEqual(len(httpd2._active_threads), 0)
            self.assertEqual(len(httpd2._active_sockets), 0)

    def test_virtual_hls_incremental_visibility_discontinuity_cross_run_and_endlist(self):
        cur_run = [self.run_main]
        active_flag = [True]
        streams = lambda: [  # noqa: E731
            WatchStream(
                stream_id="18350",
                task_key="18350",
                episode_id="18350",
                title="渐进分片与跨run接录",
                camera="main",
                camera_label="主机位",
                run_dir=cur_run[0],
                media_root=self.media,
                active=active_flag[0],
            )
        ]
        srv = self._start_server(streams)

        # Before first complete segment -> 503 with Retry-After while active
        st, hdrs, _ = _http_raw(srv.port, f"/{srv.token}/streams/18350/live.m3u8")
        self.assertEqual(st, 503)
        self.assertEqual(hdrs.get("retry-after"), "1")

        seg0 = _make_ts_packet(0x11) * 10
        seg1 = _make_ts_packet(0x22) * 12
        seg2 = _make_ts_packet(0x33) * 8
        seg_run2 = _make_ts_packet(0x44) * 9

        ev0 = self.run_main / "a000" / "events.jsonl"
        ts0 = self.run_main / "a000" / "capture.ts"
        ev_lines = [
            json.dumps({"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v1", "target_duration_s": 2.0}),
            json.dumps({"event": "OBSERVED", "ts": 1.0, "seq": 10, "epoch": 0, "duration": 2.0, "uri_id": "u10", "pdt": "2026-12-23T12:00:00.000+00:00"}),
            json.dumps({"event": "OBSERVED", "ts": 1.0, "seq": 11, "epoch": 0, "duration": 2.0, "uri_id": "u11", "pdt": "2026-12-23T12:00:02.000+00:00"}),
            json.dumps({"event": "BUFFERED", "ts": 2.0, "seq": 10, "size": len(seg0), "sha256": hashlib.sha256(seg0).hexdigest()}),
            json.dumps({"event": "BUFFERED", "ts": 4.0, "seq": 11, "size": len(seg1), "sha256": hashlib.sha256(seg1).hexdigest()}),
        ]
        ev0.write_text("\n".join(ev_lines) + '\n{"event":"OBSERVED","seq":12', encoding="utf-8")
        ts0.write_bytes(seg0 + seg1[:500])

        gen1 = srv.run_gen_of(self.run_main)
        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/18350/live.m3u8")
        self.assertEqual(st, 200)
        m3u8_1 = body.decode("utf-8")
        self.assertIn(f"seg/{gen1}/a000/0.ts", m3u8_1)
        self.assertNotIn(f"seg/{gen1}/a000/1.ts", m3u8_1)
        self.assertNotIn("#EXT-X-ENDLIST", m3u8_1)
        st_unready, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/18350/seg/{gen1}/a000/1.ts")
        self.assertEqual(st_unready, 404)

        # Finish seg1 + roll over to a001
        ts0.write_bytes(seg0 + seg1)
        (self.run_main / "a001").mkdir(exist_ok=True)
        (self.run_main / "a001" / "capture.ts").write_bytes(seg2)
        (self.run_main / "a001" / "events.jsonl").write_text(
            "\n".join([
                json.dumps({"event": "SOURCE", "ts": 5.0, "height": 1080, "variant": "v1", "target_duration_s": 2.0}),
                json.dumps({"event": "OBSERVED", "ts": 5.0, "seq": 15, "epoch": 0, "duration": 2.0, "uri_id": "u15"}),
                json.dumps({"event": "BUFFERED", "ts": 6.0, "seq": 15, "size": len(seg2), "sha256": hashlib.sha256(seg2).hexdigest()}),
            ]) + "\n",
            encoding="utf-8",
        )

        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/18350/live.m3u8")
        self.assertEqual(st, 200)
        m3u8_2 = body.decode("utf-8")
        self.assertIn(f"#EXT-X-DISCONTINUITY\n#EXTINF:2.000,\nseg/{gen1}/a001/0.ts", m3u8_2)
        for path_seg, expected in (
            (f"seg/{gen1}/a000/0.ts", seg0),
            (f"seg/{gen1}/a000/1.ts", seg1),
            (f"seg/{gen1}/a001/0.ts", seg2),
        ):
            st, _, got = _http_raw(srv.port, f"/{srv.token}/streams/18350/{path_seg}")
            self.assertEqual(st, 200)
            self.assertEqual(got, expected)

        # Cross-run reconnect: same stream_id now points to run_main_2 -> new run_gen, stale gen1 rejected!
        (self.run_main_2 / "a000" / "capture.ts").write_bytes(seg_run2)
        (self.run_main_2 / "a000" / "events.jsonl").write_text(
            "\n".join([
                json.dumps({"event": "SOURCE", "ts": 10.0, "height": 1080, "variant": "v1", "target_duration_s": 2.0}),
                json.dumps({"event": "OBSERVED", "ts": 10.0, "seq": 20, "epoch": 0, "duration": 2.0, "uri_id": "u20"}),
                json.dumps({"event": "BUFFERED", "ts": 11.0, "seq": 20, "size": len(seg_run2), "sha256": hashlib.sha256(seg_run2).hexdigest()}),
            ]) + "\n",
            encoding="utf-8",
        )
        cur_run[0] = self.run_main_2
        gen2 = srv.run_gen_of(self.run_main_2)
        self.assertNotEqual(gen1, gen2)

        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/18350/live.m3u8")
        self.assertEqual(st, 200)
        self.assertIn(f"seg/{gen2}/a000/0.ts", body.decode("utf-8"))
        st_stale, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/18350/seg/{gen1}/a000/0.ts")
        self.assertEqual(st_stale, 404)
        st_new, _, got_new = _http_raw(srv.port, f"/{srv.token}/streams/18350/seg/{gen2}/a000/0.ts")
        self.assertEqual(st_new, 200)
        self.assertEqual(got_new, seg_run2)

        # Mark recording ended -> playlist appends #EXT-X-ENDLIST cleanly
        active_flag[0] = False
        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/18350/live.m3u8")
        self.assertEqual(st, 200)
        self.assertIn("#EXT-X-ENDLIST", body.decode("utf-8"))

    def test_continuous_live_ts_tail_streams_across_attempt_and_cross_run_rollover(self):
        cur_run = [self.run_main]
        active_flag = [True]
        streams = lambda: [  # noqa: E731
            WatchStream(
                stream_id="18350",
                task_key="18350",
                episode_id="18350",
                title="尾随流跨attempt与跨run测试",
                camera="main",
                camera_label="主机位",
                run_dir=cur_run[0],
                media_root=self.media,
                active=active_flag[0],
            )
        ]
        srv = self._start_server(streams)

        part1 = _make_ts_packet(0x01) * 16
        part2 = _make_ts_packet(0x02) * 16
        part3 = _make_ts_packet(0x03) * 16
        part4 = _make_ts_packet(0x04) * 16
        ts0 = self.run_main / "a000" / "capture.ts"
        ts0.write_bytes(part1)

        def background_writer():
            time.sleep(0.2)
            with ts0.open("ab") as fh:
                fh.write(part2)
                fh.flush()
            time.sleep(0.2)
            att1 = self.run_main / "a001"
            att1.mkdir(exist_ok=True)
            (att1 / "capture.ts").write_bytes(part3)
            time.sleep(0.25)
            # Cross-run reconnect to run_main_2
            (self.run_main_2 / "a000" / "capture.ts").write_bytes(part4)
            cur_run[0] = self.run_main_2
            time.sleep(0.25)
            active_flag[0] = False

        writer = threading.Thread(target=background_writer, daemon=True)
        writer.start()

        with urllib.request.urlopen(srv.ts_url("18350", from_mode="start"), timeout=8) as resp:
            received = resp.read()
        writer.join(timeout=3)
        self.assertEqual(received, part1 + part2 + part3 + part4)

        junk_ts = self.root / "junk.ts"
        junk_ts.write_bytes(b"X" * 37 + _make_ts_packet(0xAA) * 5)
        self.assertEqual(find_ts_sync_offset(junk_ts, 0), 37)

    def test_dual_camera_truly_concurrent_fetches_and_real_ffprobe_decode(self):
        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            self.skipTest("ffprobe not available")

        fixtures = Path(__file__).resolve().parent / "fixtures" / "sl863"
        b0 = (fixtures / "s0.ts").read_bytes()
        b1 = (fixtures / "s1.ts").read_bytes()
        b2 = (fixtures / "s2.ts").read_bytes()

        def write_fixture_run(run_dir: Path, segs: list[bytes]) -> None:
            att = run_dir / "a000"
            att.mkdir(parents=True, exist_ok=True)
            (att / "capture.ts").write_bytes(b"".join(segs))
            lines = [json.dumps({"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v", "target_duration_s": 2.0})]
            for i, seg in enumerate(segs):
                seq = 100 + i
                pdt = f"2026-12-23T12:00:{i * 2:02d}.000+00:00"
                lines.append(json.dumps({"event": "OBSERVED", "ts": 1.0 + i, "seq": seq, "epoch": 0, "duration": 2.0, "uri_id": f"u{seq}", "pdt": pdt}))
                lines.append(json.dumps({"event": "BUFFERED", "ts": 1.5 + i, "seq": seq, "size": len(seg), "sha256": hashlib.sha256(seg).hexdigest()}))
            (att / "events.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        write_fixture_run(self.run_main, [b0, b1, b2])
        write_fixture_run(self.run_sub, [b0, b1])

        streams = [
            WatchStream(stream_slug("18350"), "18350", "18350", "双机位并发实测", "main", "主机位", self.run_main, self.media, active=False),
            WatchStream(stream_slug("18350::secondary"), "18350::secondary", "18350", "双机位并发实测", "studio-view", "副机位（studio-view）", self.run_sub, self.media, active=False),
        ]
        srv = self._start_server(lambda: list(streams))

        # Truly overlapping concurrent fetches across both cameras (barrier synchronized)
        barrier = threading.Barrier(2, timeout=5)
        targets = [
            (srv.hls_url(stream_slug("18350")), srv.ts_url(stream_slug("18350"), from_mode="start")),
            (srv.hls_url(stream_slug("18350::secondary")), srv.ts_url(stream_slug("18350::secondary"), from_mode="live")),
        ]

        def probe_pair(pair: tuple[str, str]) -> list[tuple[dict[str, tuple[str, int]], str]]:
            barrier.wait()
            results = []
            for url in pair:
                cp = subprocess.run(
                    [
                        ffprobe, "-v", "error", "-count_frames",
                        "-show_entries", "stream=codec_type,codec_name,nb_read_frames",
                        "-of", "json", url,
                    ],
                    capture_output=True,
                    timeout=25,
                )
                self.assertEqual(cp.returncode, 0, f"ffprobe failed for {url}: {cp.stderr.decode('utf-8', errors='replace')}")
                info = json.loads(cp.stdout.decode("utf-8"))
                by_type = {
                    s["codec_type"]: (s["codec_name"], int(s.get("nb_read_frames") or 0))
                    for s in info.get("streams", [])
                    if s.get("codec_type") in ("video", "audio")
                }
                results.append((by_type, cp.stderr.decode("utf-8", errors="replace").strip()))
            return results

        with ThreadPoolExecutor(max_workers=2) as pool:
            all_res = list(pool.map(probe_pair, targets))
        for (hls_streams, hls_err), (ts_streams, _ts_err) in all_res:
            self.assertEqual(hls_err, "")
            self.assertEqual(hls_streams["video"][0], "h264")
            self.assertEqual(hls_streams["audio"][0], "aac")
            self.assertGreaterEqual(hls_streams["video"][1], 100)
            self.assertGreaterEqual(hls_streams["audio"][1], 100)
            # Continuous TS delivers identical frame counts to virtual HLS
            self.assertEqual(ts_streams["video"], hls_streams["video"])
            self.assertEqual(ts_streams["audio"], hls_streams["audio"])

    def test_window_live_watch_ui_dual_camera_ttl_eviction_and_r2_offline_isolation(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6 import QtWidgets as W
        from desktop.window import Window

        _app = W.QApplication.instance() or W.QApplication([])
        now = 1_700_000_000
        ep = Episode("18350", "测试双机位直播", "料理", "出演者", "", now - 10, now + 3600, live=True)
        p = Planner(self.root / "plan_watch.json")
        p.update([ep], now)
        p.book("18350", False, "yes", cameras="both")
        p.tick(now, slots=2)
        p.note_camera("18350::secondary", "studio-view")

        # 1. R2 offline isolation: offline=True with runtime=None MUST hide watch_btn & never start server
        win_off = Window(p, offline=True)
        self.addCleanup(destroy_window, win_off)
        win_off.render()
        win_off.select(0)
        self.assertTrue(win_off.watch_btn.isHidden())
        with patch("desktop.window.G.QDesktopServices.openUrl", side_effect=AssertionError("offline must not open url")), \
             patch("desktop.watch_bridge.launch_external_player", side_effect=AssertionError("offline must not launch player")):
            win_off.watch_live()
        self.assertIsNone(win_off._watch_server)

        # 2. Active live dual-camera runtime shows "实时观看（双机位）" and wires both B (browser) & A (VLC dual)
        seg_m = _make_ts_packet(0x41) * 4
        seg_s = _make_ts_packet(0x42) * 4
        (self.run_main / "a000" / "capture.ts").write_bytes(seg_m)
        (self.run_sub / "a000" / "capture.ts").write_bytes(seg_s)
        for run_d, seg in ((self.run_main, seg_m), (self.run_sub, seg_s)):
            (run_d / "a000" / "events.jsonl").write_text(
                "\n".join([
                    json.dumps({"event": "SOURCE", "ts": 1.0, "height": 1080, "variant": "v", "target_duration_s": 2.0}),
                    json.dumps({"event": "OBSERVED", "ts": 1.0, "seq": 1, "epoch": 0, "duration": 2.0, "uri_id": "u1"}),
                    json.dumps({"event": "BUFFERED", "ts": 2.0, "seq": 1, "size": len(seg), "sha256": hashlib.sha256(seg).hexdigest()}),
                ]) + "\n",
                encoding="utf-8",
            )

        fake_rt = Mock()
        fake_rt.cfg = {"paths": {"media_root": str(self.media)}}
        fake_rt.folders = {"18350": self.run_main, "18350::secondary": self.run_sub}
        fake_rt.live_alerts = {}
        fake_rt.running = {"18350": threading.Event(), "18350::secondary": threading.Event()}
        win_off.runtime = fake_rt
        win_off.render()
        win_off.select(0)
        self.assertFalse(win_off.watch_btn.isHidden())
        self.assertEqual(win_off.watch_btn.text(), "实时观看（双机位）")

        opened_urls: list[str] = []
        launched: list[tuple] = []
        fake_players = {"vlc": Path("C:/fake/vlc.exe"), "ffplay": Path("C:/fake/ffplay.exe")}

        class TriggerBrowserMenu(W.QMenu):
            def exec(self, *_args):
                act = next(a for a in self.actions() if "浏览器实时观看" in a.text())
                act.trigger()
                return act

        class TriggerVlcDualMenu(W.QMenu):
            def exec(self, *_args):
                act = next(a for a in self.actions() if "VLC 双窗口同时打开双机位" in a.text())
                act.trigger()
                return act

        with patch("desktop.watch_bridge.discover_players", return_value=fake_players), \
             patch("desktop.window.W.QMenu", TriggerBrowserMenu), \
             patch("desktop.window.G.QDesktopServices.openUrl", side_effect=lambda qurl: opened_urls.append(qurl.toString())):
            win_off.watch_live()

        self.assertIsNotNone(win_off._watch_server)
        self.assertTrue(win_off._watch_server.running)
        self.assertEqual(len(opened_urls), 1)
        self.assertTrue(opened_urls[0].startswith("http://127.0.0.1:"))
        self.assertIn("/watch?episode=18350", opened_urls[0])

        with patch("desktop.watch_bridge.discover_players", return_value=fake_players), \
             patch("desktop.window.W.QMenu", TriggerVlcDualMenu), \
             patch("desktop.watch_bridge.launch_external_player", side_effect=lambda kind, url, **kw: launched.append((kind, url, kw))):
            win_off.watch_live()

        self.assertEqual(len(launched), 2)
        self.assertFalse(launched[0][2]["muted"])
        self.assertTrue(launched[1][2]["muted"])
        self.assertTrue(launched[1][2]["new_instance"])

        # 3. Populate LiveIndexCache first, assert non-empty (2 states), then verify TTL evicts both!
        payload_before = win_off._watch_server.streams_payload()
        self.assertEqual(len(payload_before["streams"]), 2)
        self.assertEqual(len(win_off._watch_server.cache._states), 2)
        p.tasks["18350"].phase = "done"
        p.tasks["18350::secondary"].phase = "done"
        win_off._watch_recent_ttl_s = 0.05
        snap_ended = win_off._refresh_watch_snapshot()
        self.assertEqual(len(snap_ended), 2)
        self.assertTrue(all(not s.active for s in snap_ended))
        self.assertEqual(len(win_off._watch_server.cache._states), 2)
        time.sleep(0.08)
        snap_evicted = win_off._refresh_watch_snapshot()
        self.assertEqual(snap_evicted, [])
        self.assertEqual(len(win_off._watch_server.cache._states), 0)

        # 4. VOD phase hides watch_btn cleanly
        p.tasks["18350"].phase = "vod"
        p.tasks["18350::secondary"].phase = "vod"
        win_off.render()
        win_off.select(0)
        self.assertTrue(win_off.watch_btn.isHidden())

        # 5. Closing window cleanly stops loopback server
        srv_ref = win_off._watch_server
        win_off.shutdown_runtime()
        self.assertFalse(srv_ref.running)
        self.assertIsNone(win_off._watch_server)

    def test_n1_oversized_event_line_crossing_chunk_boundary_is_discarded_whole(self):
        from desktop.live_watch import _AttemptParserState

        ev_path = self.root / "oversized_events.jsonl"
        tail_json = json.dumps({"event": "BUFFERED", "seq": 1, "size": 188})
        valid_next = json.dumps({"event": "BUFFERED", "seq": 2, "size": 376})
        # One physical line > 4 MiB whose tail is valid JSON, followed by a real valid next line.
        ev_path.write_bytes((b" " * (4 * 1024 * 1024)) + tail_json.encode("utf-8") + b"\n" + valid_next.encode("utf-8") + b"\n")
        st = _AttemptParserState("a001")
        st.update(ev_path)
        self.assertEqual(st.entries, [])
        self.assertTrue(st._discarding_oversized_line)
        st.update(ev_path)
        self.assertFalse(st._discarding_oversized_line)
        # Only seq=2 (the real second line) is parsed; seq=1 tail of oversized line is discarded.
        self.assertEqual([e.seq for e in st.entries], [2])


if __name__ == "__main__":
    unittest.main()
