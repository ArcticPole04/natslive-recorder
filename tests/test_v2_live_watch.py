"""Tests for M3 V2 in-memory segment index bridge in desktop/live_watch.py."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from desktop.live_watch import (
    LiveWatchServer,
    WatchStream,
    _safe_staging_file,
    _staging_run_gen,
    stream_slug,
)
from recorder.hls import HlsConfig, LiveSegmentIndex, WrittenSegment, record_hls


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


class _MockHlsOrigin:
    """In-process loopback HLS origin serving mutable playlist + TS segments for record_hls."""

    def __init__(self, seg_map: dict[str, bytes]) -> None:
        self._lock = threading.Lock()
        self._seg_map = dict(seg_map)
        self._playlist = "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:2\n#EXT-X-MEDIA-SEQUENCE:0\n"
        origin = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/live.m3u8":
                    body = origin.get_playlist().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.startswith("/seg/"):
                    name = self.path[len("/seg/") :]
                    data = origin.get_segment(name)
                    if data is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.send_header("Connection", "close")
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp2t")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        port = int(self._httpd.server_address[1])
        return f"http://127.0.0.1:{port}/live.m3u8"

    def set_playlist(self, text: str) -> None:
        with self._lock:
            self._playlist = text

    def get_playlist(self) -> str:
        with self._lock:
            return self._playlist

    def get_segment(self, name: str) -> bytes | None:
        with self._lock:
            return self._seg_map.get(name)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


class V2LiveWatchBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.media = self.root / "media"
        self.staging_dir = self.media / ".natslive_staging"
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.staging_name = "f" * 32 + ".ts"
        self.staging_file = self.staging_dir / self.staging_name
        self.run_dir_unused = self.media / "runs" / ("a" * 32)

    def _start_server(self, provider) -> LiveWatchServer:
        srv = LiveWatchServer(provider)
        srv.start()
        self.addCleanup(srv.stop)
        return srv

    def _make_v2_stream(
        self,
        seg_index: object,
        *,
        staging_file: Path | None = None,
        active: bool = True,
        stream_id: str | None = None,
        run_token: str = "",
    ) -> WatchStream:
        sid = stream_id if stream_id is not None else stream_slug("18350")
        return WatchStream(
            stream_id=sid,
            task_key="18350",
            episode_id="18350",
            title="V2 内存索引桥接测试",
            camera="main",
            camera_label="主机位",
            run_dir=self.run_dir_unused,
            media_root=self.media,
            active=active,
            staging_file=self.staging_file if staging_file is None else staging_file,
            segment_index=seg_index,
            run_token=run_token,
        )

    def test_e2e_record_hls_with_live_segment_index_and_watch_server(self) -> None:
        seg0 = _make_ts_packet(0x11) * 10
        seg1 = _make_ts_packet(0x22) * 12
        seg2 = _make_ts_packet(0x33) * 8

        origin = _MockHlsOrigin({"s0.ts": seg0, "s1.ts": seg1, "s2.ts": seg2})
        origin.set_playlist(
            "\n".join(
                [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    "#EXT-X-TARGETDURATION:2",
                    "#EXT-X-MEDIA-SEQUENCE:0",
                    "#EXTINF:2.000,",
                    "seg/s0.ts",
                ]
            )
            + "\n"
        )
        origin.start()
        self.addCleanup(origin.stop)

        seg_index = LiveSegmentIndex()
        active_flag = [True]
        sid = stream_slug("18350")
        srv = self._start_server(lambda: [self._make_v2_stream(seg_index, active=active_flag[0], stream_id=sid)])

        rec_result: list[object] = []
        rec_err: list[BaseException] = []

        def run_recorder() -> None:
            try:
                cfg = HlsConfig(
                    mode="live",
                    segment_threads=2,
                    poll_min_s=0.1,
                    poll_max_s=0.2,
                    stall_timeout_s=10.0,
                    max_runtime_s=20.0,
                )
                res = record_hls(
                    origin.url,
                    self.staging_file,
                    cfg,
                    segment_index=seg_index,
                )
                rec_result.append(res)
            except BaseException as exc:
                rec_err.append(exc)

        rec_thread = threading.Thread(target=run_recorder, daemon=True)
        rec_thread.start()
        self.addCleanup(lambda: rec_thread.join(timeout=5.0))

        # Wait until seg0 is visible in live.m3u8 (and NO #EXT-X-ENDLIST yet)
        deadline = time.monotonic() + 5.0
        m3u8_first = ""
        while time.monotonic() < deadline:
            st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/live.m3u8")
            if st == 200:
                m3u8_first = body.decode("utf-8")
                break
            time.sleep(0.05)

        self.assertTrue(m3u8_first, "Expected live.m3u8 to become ready after seg0")
        expected_gen = _staging_run_gen(self.staging_file.resolve(), segment_index=seg_index)
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{12}", expected_gen))
        self.assertIn(f"seg/{expected_gen}/v2/0.ts", m3u8_first)
        self.assertNotIn("#EXT-X-ENDLIST", m3u8_first)

        st, _, payload_raw = _http_raw(srv.port, f"/{srv.token}/streams.json")
        self.assertEqual(st, 200)
        data = json.loads(payload_raw.decode("utf-8"))
        self.assertEqual(len(data["streams"]), 1)
        entry = data["streams"][0]
        self.assertEqual(entry["stream_id"], sid)
        self.assertEqual(entry["run_gen"], expected_gen)
        self.assertTrue(entry["has_hls"])
        self.assertTrue(entry["has_ts"])
        self.assertTrue(entry["active"])
        root_norm = str(self.root).lower()
        root_posix = self.root.as_posix().lower()
        for val in _walk_strings(data):
            low = val.lower()
            self.assertNotIn(root_norm, low)
            self.assertNotIn(root_posix, low)
            self.assertNotIn(self.staging_name, low)
            self.assertNotIn(".natslive_staging", low)

        origin.set_playlist(
            "\n".join(
                [
                    "#EXTM3U",
                    "#EXT-X-VERSION:3",
                    "#EXT-X-TARGETDURATION:2",
                    "#EXT-X-MEDIA-SEQUENCE:0",
                    "#EXTINF:2.000,",
                    "seg/s0.ts",
                    "#EXTINF:2.000,",
                    "seg/s1.ts",
                    "#EXT-X-DISCONTINUITY",
                    "#EXTINF:2.000,",
                    "seg/s2.ts",
                    "#EXT-X-ENDLIST",
                ]
            )
            + "\n"
        )
        rec_thread.join(timeout=8.0)
        self.assertFalse(rec_thread.is_alive())
        self.assertEqual(rec_err, [])
        self.assertEqual(len(rec_result), 1)
        self.assertTrue(rec_result[0].ended_cleanly)  # type: ignore[attr-defined]

        # Even before active_flag[0] flips False, index.ended=True MUST emit #EXT-X-ENDLIST
        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/live.m3u8")
        self.assertEqual(st, 200)
        m3u8_final = body.decode("utf-8")
        self.assertIn(f"seg/{expected_gen}/v2/0.ts", m3u8_final)
        self.assertIn(f"seg/{expected_gen}/v2/1.ts", m3u8_final)
        self.assertIn(f"#EXT-X-DISCONTINUITY\n#EXTINF:2.000,\nseg/{expected_gen}/v2/2.ts", m3u8_final)
        self.assertIn("#EXT-X-ENDLIST", m3u8_final)

        for idx, expected_bytes in enumerate((seg0, seg1, seg2)):
            st, hdrs, got = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{expected_gen}/v2/{idx}.ts")
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("content-type"), "video/mp2t")
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(got, expected_bytes)

        st_bad_gen, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{'0' * 12}/v2/0.ts")
        self.assertEqual(st_bad_gen, 404)
        st_bad_att, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{expected_gen}/a000/0.ts")
        self.assertEqual(st_bad_att, 404)

        with urllib.request.urlopen(srv.ts_url(sid, from_mode="start"), timeout=5) as resp:
            streamed = resp.read()
        self.assertEqual(streamed, seg0 + seg1 + seg2)

    def test_slow_client_does_not_lock_staging_file(self) -> None:
        seg_big = _make_ts_packet(0x55) * 44000  # ~8.27 MiB
        self.staging_file.write_bytes(seg_big)

        seg_index = LiveSegmentIndex()
        seg_index.set_target_duration(2.0)
        seg_index.append(WrittenSegment(seq=1, byte_offset=0, byte_len=len(seg_big), duration=2.0))

        sid = stream_slug("18350")
        srv = self._start_server(lambda: [self._make_v2_stream(seg_index, active=True, stream_id=sid)])
        run_gen = _staging_run_gen(self.staging_file.resolve(), segment_index=seg_index)

        slow_sock = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
        self.addCleanup(slow_sock.close)
        slow_sock.sendall(
            f"GET /{srv.token}/streams/{sid}/seg/{run_gen}/v2/0.ts HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode("ascii")
        )
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            chunk = slow_sock.recv(1024)
            self.assertTrue(chunk)
            header_buf += chunk
        self.assertIn(b"200 OK", header_buf)

        # While slow client holds socket open after headers, staging file MUST NOT be locked!
        renamed = self.staging_file.with_name("renamed_probe.ts")
        os.replace(self.staging_file, renamed)
        os.replace(renamed, self.staging_file)

    def test_safe_staging_file_rejects_escape_bad_names_and_links(self) -> None:
        valid_bytes = _make_ts_packet(0xAA) * 4
        self.staging_file.write_bytes(valid_bytes)
        self.assertEqual(_safe_staging_file(self.media, self.staging_file), self.staging_file.resolve())

        outside_dir = self.media / "other"
        outside_dir.mkdir(exist_ok=True)
        outside_file = outside_dir / self.staging_name
        outside_file.write_bytes(valid_bytes)
        self.assertIsNone(_safe_staging_file(self.media, outside_file))

        for bad_name in ("evil.ts", "F" * 32 + ".ts", "a" * 31 + ".ts", "a" * 32 + ".mp4"):
            bad_path = self.staging_dir / bad_name
            bad_path.write_bytes(valid_bytes)
            self.assertIsNone(_safe_staging_file(self.media, bad_path), msg=bad_name)
        self.assertIsNone(_safe_staging_file(self.media, self.staging_dir / ".." / "other" / self.staging_name))

        seg_index = LiveSegmentIndex()
        seg_index.append(WrittenSegment(seq=0, byte_offset=0, byte_len=len(valid_bytes), duration=2.0))
        srv = self._start_server(
            lambda: [
                self._make_v2_stream(seg_index, staging_file=outside_file, stream_id="outside"),
                self._make_v2_stream(seg_index, staging_file=self.staging_dir / "evil.ts", stream_id="evilname"),
            ]
        )
        st, _, raw = _http_raw(srv.port, f"/{srv.token}/streams.json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["streams"], [])
        for bad_sid in ("outside", "evilname"):
            st_m3u8, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/{bad_sid}/live.m3u8")
            self.assertEqual(st_m3u8, 404)
            st_ts, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/{bad_sid}/live.ts")
            self.assertEqual(st_ts, 404)

        junc_media = self.root / "junc_media"
        junc_media.mkdir(exist_ok=True)
        real_target = self.root / "real_staging_target"
        real_target.mkdir(exist_ok=True)
        target_file = real_target / self.staging_name
        target_file.write_bytes(valid_bytes)
        junc_staging = junc_media / ".natslive_staging"

        created_link = False
        if os.name == "nt":
            cp = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_staging), str(real_target)],
                capture_output=True,
                encoding="mbcs",
                errors="replace",
                check=False,
            )
            created_link = cp.returncode == 0
        else:
            try:
                os.symlink(real_target, junc_staging, target_is_directory=True)
                created_link = True
            except OSError:
                created_link = False

        if not created_link:
            self.skipTest("Could not create junction or symlink in this environment")
        try:
            self.assertIsNone(_safe_staging_file(junc_media, junc_staging / self.staging_name))
        finally:
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "rmdir", str(junc_staging)], capture_output=True, check=False)
            elif junc_staging.is_symlink():
                junc_staging.unlink()

    def test_v2_run_gen_isolation_and_no_store_header(self) -> None:
        seg0 = _make_ts_packet(0x42) * 4
        self.staging_file.write_bytes(seg0)
        resolved = self.staging_file.resolve()

        idx_a = LiveSegmentIndex()
        idx_a.append(WrittenSegment(seq=0, byte_offset=0, byte_len=len(seg0), duration=2.0))
        idx_b = LiveSegmentIndex()
        idx_b.append(WrittenSegment(seq=0, byte_offset=0, byte_len=len(seg0), duration=2.0))

        gen_tok_1 = _staging_run_gen(resolved, run_token="run-1", segment_index=idx_a)
        gen_tok_2 = _staging_run_gen(resolved, run_token="run-2", segment_index=idx_a)
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{12}", gen_tok_1))
        self.assertIsNotNone(re.fullmatch(r"[0-9a-f]{12}", gen_tok_2))
        self.assertNotEqual(gen_tok_1, gen_tok_2)

        gen_idx_a = _staging_run_gen(resolved, segment_index=idx_a)
        gen_idx_b = _staging_run_gen(resolved, segment_index=idx_b)
        self.assertNotEqual(gen_idx_a, gen_idx_b)

        sid = stream_slug("18350")
        srv = self._start_server(lambda: [self._make_v2_stream(idx_a, stream_id=sid, run_token="run-1")])

        st, _, raw = _http_raw(srv.port, f"/{srv.token}/streams.json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["streams"][0]["run_gen"], gen_tok_1)

        st, hdrs, body = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{gen_tok_1}/v2/0.ts")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("cache-control"), "no-store")
        self.assertEqual(body, seg0)

        st_head, hdrs_head, _ = _http_raw(
            srv.port, f"/{srv.token}/streams/{sid}/seg/{gen_tok_1}/v2/0.ts", method="HEAD"
        )
        self.assertEqual(st_head, 200)
        self.assertEqual(hdrs_head.get("cache-control"), "no-store")

    def test_v2_huge_segment_index_returns_clean_404(self) -> None:
        seg0 = _make_ts_packet(0x77) * 4
        self.staging_file.write_bytes(seg0)
        seg_index = LiveSegmentIndex()
        seg_index.append(WrittenSegment(seq=0, byte_offset=0, byte_len=len(seg0), duration=2.0))

        sid = stream_slug("18350")
        srv = self._start_server(lambda: [self._make_v2_stream(seg_index, stream_id=sid, run_token="tok")])
        run_gen = _staging_run_gen(self.staging_file.resolve(), run_token="tok", segment_index=seg_index)

        huge_idx = "9" * 5000
        st, _, body = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{run_gen}/v2/{huge_idx}.ts")
        self.assertEqual(st, 404)
        self.assertEqual(body, b"Invalid Segment")

    def test_v2_bounded_segment_index_evicts_old_and_keeps_monotonic_urls(self) -> None:
        segs = [_make_ts_packet(0x10 + i) * 4 for i in range(5)]
        self.staging_file.write_bytes(b"".join(segs))
        seg_index = LiveSegmentIndex(max_segments=3)
        offset = 0
        for i, payload in enumerate(segs):
            seg_index.append(WrittenSegment(seq=10 + i, byte_offset=offset, byte_len=len(payload), duration=2.0))
            offset += len(payload)

        sid = stream_slug("18351")
        srv = self._start_server(lambda: [self._make_v2_stream(seg_index, stream_id=sid, run_token="tok2")])
        run_gen = _staging_run_gen(self.staging_file.resolve(), run_token="tok2", segment_index=seg_index)

        st_pl, _, pl_body = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/live.m3u8")
        self.assertEqual(st_pl, 200)
        pl_text = pl_body.decode("utf-8")
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:2", pl_text)
        self.assertNotIn("#EXT-X-PLAYLIST-TYPE:EVENT", pl_text)
        self.assertIn(f"seg/{run_gen}/v2/2.ts", pl_text)
        self.assertIn(f"seg/{run_gen}/v2/4.ts", pl_text)
        self.assertNotIn(f"seg/{run_gen}/v2/0.ts", pl_text)

        st_evicted, _, _ = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{run_gen}/v2/0.ts")
        self.assertEqual(st_evicted, 404)
        st_active, _, active_bytes = _http_raw(srv.port, f"/{srv.token}/streams/{sid}/seg/{run_gen}/v2/4.ts")
        self.assertEqual(st_active, 200)
        self.assertEqual(active_bytes, segs[4])


if __name__ == "__main__":
    unittest.main()
