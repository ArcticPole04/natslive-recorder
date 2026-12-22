"""Streamlink 8.6.3 adapter. Runs in its own process with the project's engine path.

Reads a request over stdin; never writes media links or headers to its event journal.
Streamlink owns segment fetching, buffering, ordering and retry. This adapter observes
the playlist and hashes the bytes Streamlink hands its buffer; the parent separately
proves whether those bytes reached the file.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from recorder.util import error_record  # noqa: E402


# Streamlink is imported lazily, not at module import time.
#
# In production this module runs as a child process whose PYTHONPATH already
# points at the configured Streamlink module directory. Importing it eagerly
# made every in-process import of this module require the full engine, so
# pure-logic tests (event journal, URI validation, playlist freezing) could not
# run without provisioning tools/ first. Keep the import inside the functions
# that actually touch Streamlink so the module stays importable without it.
def _streamlink():
    """Return the Streamlink symbols this adapter needs, importing on demand."""
    from streamlink import Streamlink
    from streamlink.stream.hls.hls import HLSStream, HLSStreamReader, HLSStreamWorker, HLSStreamWriter
    from streamlink.stream.hls.m3u8 import parse_m3u8
    return Streamlink, HLSStream, HLSStreamReader, HLSStreamWorker, HLSStreamWriter, parse_m3u8


END_WITHOUT_ENDLIST = 3
WORKER_EXCEPTION = 5


class Unsupported(ValueError):
    pass


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def http(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise Unsupported("UNSUPPORTED_URI")
    if any(c in url for c in "\r\n\0"):
        raise Unsupported("INVALID_URI")
    return url


def fetch(session, url):
    with session.http.get(http(url), stream=True, timeout=12) as response:
        data = response.raw.read(16 * 1024 * 1024 + 1, decode_content=True)
        if len(data) > 16 * 1024 * 1024:
            raise Unsupported("MANIFEST_TOO_LARGE")
        return data.decode("utf-8-sig"), http(response.url)


def select(session, request):
    parse_m3u8 = _streamlink()[5]
    text, media_url = fetch(session, request["url"])
    playlist = parse_m3u8(text, base_uri=media_url)
    height = None
    if playlist.is_master:
        variants = [v for v in playlist.playlists if not v.is_iframe]
        if request["quality"] != "best":
            variants = [v for v in variants if v.stream_info.resolution
                        and str(v.stream_info.resolution.height) + "p" == request["quality"]]
        if not variants:
            raise Unsupported("QUALITY_UNAVAILABLE")
        selected = max(variants, key=lambda v: (v.stream_info.resolution.height if v.stream_info.resolution else 0,
                                               v.stream_info.bandwidth))
        if any(media.uri and media.type in {"VIDEO", "AUDIO"} for media in selected.media):
            raise Unsupported("SEPARATE_AV_TRACKS")
        if selected.stream_info.resolution:
            height = selected.stream_info.resolution.height
        text, media_url = fetch(session, selected.uri)
        playlist = parse_m3u8(text, base_uri=media_url)
    if playlist.is_master or playlist.iframes_only:
        raise Unsupported("UNSUPPORTED_PLAYLIST")
    return playlist, media_url, height, text


def check_segment(segment):
    http(segment.uri)
    if segment.key and segment.key.method != "NONE":
        raise Unsupported("UNSUPPORTED_ENCRYPTION")
    if segment.map or segment.byterange or segment.uri.split("?")[0].lower().endswith(".m4s"):
        raise Unsupported("UNSUPPORTED_LAYOUT")
    if not math.isfinite(segment.duration) or segment.duration <= 0:
        raise Unsupported("INVALID_DURATION")


def identity(url):
    # Never collapse different query-selected media into one reusable artifact.
    return digest(url)


def frozen(playlist, text):
    if not playlist.is_endlist or not playlist.segments or playlist.is_master or playlist.iframes_only:
        raise Unsupported("FINITE_MEDIA_PLAYLIST_REQUIRED")
    if any(line.strip().startswith(("#EXT-X-GAP", "#EXT-X-SKIP", "#EXT-X-PART:", "#EXT-X-DISCONTINUITY"))
           for line in text.splitlines()):
        raise Unsupported("VOD_TIMELINE_NOT_CONTIGUOUS")
    entries, seen = [], set()
    for seg in playlist.segments:
        check_segment(seg)
        key = identity(seg.uri)
        if seg.discontinuity or key in seen:
            raise Unsupported("DUPLICATE_OR_DISCONTINUOUS_SOURCE")
        seen.add(key)
        entries.append({"seq": seg.num, "duration": seg.duration, "uri_id": key,
                        "exact": digest(seg.uri), "url": seg.uri})
    return entries


def prepare_vod(session, req):
    parse_m3u8 = _streamlink()[5]
    playlist, base, height, text = select(session, req)
    rows = frozen(playlist, text)
    if req.get("assertion") is not None:
        expected = frozen(parse_m3u8(req["assertion"], base_uri=base), req["assertion"])
        if expected != rows:
            raise Unsupported("PLAYLIST_MISMATCH")
    duration = math.ceil(max(r["duration"] for r in rows))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{duration}",
             "#EXT-X-PLAYLIST-TYPE:VOD", f"#EXT-X-MEDIA-SEQUENCE:{rows[0]['seq']}"]
    for row in rows:
        lines.extend([f"#EXTINF:{row['duration']},", row.pop("url")])
    lines.append("#EXT-X-ENDLIST")
    return {"height": height, "rows": rows, "playlist": "\n".join(lines) + "\n"}


class EventJournal:
    """Keep one append handle for the capture lifetime (flushed per event)."""
    def __init__(self, path):
        self.path = Path(path)
        self._fh = None

    def write(self, record):
        if self._fh is None:
            self._fh = self.path.open("a", encoding="utf-8")
        self._fh.write(json.dumps(record) + "\n")
        self._fh.flush()

    def close(self):
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def capture(session, req):
    journal = EventJournal("events.jsonl")
    try:
        return _capture(session, req, journal)
    finally:
        journal.close()


def _capture(session, req, journal):
    _, HLSStream, HLSStreamReader, HLSStreamWorker, HLSStreamWriter, _ = _streamlink()
    lock = threading.Lock()
    end = threading.Event()
    unsupported = threading.Event()

    def emit(kind, **fields):
        with lock:
            journal.write(dict(event=kind, ts=time.time(), **fields))

    def check_all(playlist):
        for segment in playlist.segments:
            check_segment(segment)

    reported = set()

    def inspect_tags(text):
        # Streamlink 8.6 may ignore these tags: retain the media, not a success claim.
        for tag in ("#EXT-X-GAP", "#EXT-X-SKIP", "#EXT-X-PART:"):
            if tag in text and tag not in reported:
                emit("DECLARED_GAP" if tag == "#EXT-X-GAP" else "PARTIAL_PLAYLIST", tag=tag)
                reported.add(tag)

    first, url, height, text = select(session, req)
    inspect_tags(text)
    check_all(first)
    target_duration = first.targetduration
    if not (isinstance(target_duration, (int, float)) and math.isfinite(target_duration) and target_duration > 0):
        target_duration = None
    emit("SOURCE", height=height, variant=identity(url), target_duration_s=target_duration)
    seen = {}

    class Observer(HLSStreamWorker):
        initial = True

        def _fetch_playlist(self):
            response = super()._fetch_playlist()
            inspect_tags(response.text)
            return response

        def reload(self):
            if self.initial and first.segments:
                self.initial = False
                self.playlist_targetduration = first.targetduration or 0
                self._reload_time = self._get_reload_time(first)
                self.process_segments(first)
                return
            self.initial = False
            return super().reload()

        def process_segments(self, playlist):
            try:
                check_all(playlist)
            except Unsupported as e:
                emit("UNSUPPORTED", reason=str(e))
                unsupported.set()
                self.close()
                return
            epoch = playlist.discontinuity_sequence or 0
            for seg in playlist.segments:
                epoch += int(bool(seg.discontinuity))
                row = dict(seq=seg.num, epoch=epoch, duration=seg.duration,
                           uri_id=identity(seg.uri), pdt=seg.date.isoformat() if seg.date else None)
                if seg.num not in seen:
                    emit("OBSERVED", **row)
                    seen[seg.num] = row
                elif any(row[k] != seen[seg.num][k] for k in ("duration", "epoch", "uri_id")):
                    emit("SEQUENCE_CHANGED", seq=seg.num)
            if playlist.is_endlist:
                end.set()
                emit("ENDLIST", last=playlist.segments[-1].num)
            return super().process_segments(playlist)

    class Receipts(HLSStreamWriter):
        def iter_segment_content(self, segment, response):
            h, size = hashlib.sha256(), 0
            for chunk in super().iter_segment_content(segment, response):
                h.update(chunk)
                size += len(chunk)
                yield chunk
            emit("BUFFERED", seq=segment.num, size=size, sha256=h.hexdigest())

    class Reader(HLSStreamReader):
        __worker__ = Observer
        __writer__ = Receipts

    class RecordedStream(HLSStream):
        __reader__ = Reader

    # Include every segment available at first observation, not just the live edge.
    stream = RecordedStream(session, url, force_restart=True)
    stream.parse_packed_audio = False
    with Path("capture.ts").open("xb") as output, stream.open() as reader:
        while chunk := reader.read(64 * 1024):
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    if unsupported.is_set():
        return 4
    return 0 if end.is_set() else END_WITHOUT_ENDLIST


def main():
    Streamlink = _streamlink()[0]
    req = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    session = Streamlink()
    for key, val in req.get("options", {}).items():
        session.set_option(key, val)
    try:
        if req["mode"] == "vod":
            print(json.dumps(prepare_vod(session, req)))
            return 0
        return capture(session, req)
    except Unsupported as e:
        print(json.dumps({"error": str(e)}))
        return 4
    except Exception as e:
        rec = error_record(e)
        print(json.dumps({"error": "WORKER_EXCEPTION", "error_type": rec["type"],
                          "error_message": rec["message"], "error_location": rec["location"]}))
        return WORKER_EXCEPTION
    finally:
        session.http.close()


if __name__ == "__main__":
    raise SystemExit(main())
