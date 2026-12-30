"""Offline unit tests for M1 unified urllib3 API client (`recorder.api`)."""
from __future__ import annotations

import base64
import http.server
import json
import os
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

import urllib3

from recorder.api import (
    MAX_JSON_BYTES,
    ApiConfig,
    ProxyConfigError,
    SourceClient,
    Urllib3Transport,
    build_api_headers,
)
from recorder.auth import CredentialError, CredentialErrorKind
from recorder.metadata import episode_gid
from recorder.retry import RetryError, RetryPolicy

SAMPLE_18326_HTML = """<!doctype html>
<html lang="ja">
<head>
  <title>薮島朱音「#32 サンラータン煮込みハンバーグ」ピリッとやぶちゃん飯 | ライブ配信型ファンメディアNATSLIVE</title>
</head>
<body>
  <h1 class="text-xl font-bold">
    #32 サンラータン煮込みハンバーグ
  </h1>
  <a href="/programs/10513">
    <div class="flex items-center gap-2">
      <div class="w-[50px] h-[50px]"><img src="/icon.png" alt="" /></div>
      <div>
        <div class="font-bold text-md">薮島朱音</div>
        <div class="font-medium text-sm">ピリッとやぶちゃん飯</div>
      </div>
    </div>
    <div class="text-sm mt-2 text-justify">
      薮島朱音のレギュラー配信🎉辛いもの好きのやぶちゃんがピリ辛料理に挑戦🌶️
    </div>
  </a>
</body>
</html>
"""


class FakeTokens:
    def __init__(self, initial: str = "tok-1", refreshed: str = "tok-2") -> None:
        self.initial = initial
        self.refreshed = refreshed
        self.current = initial
        self.get_calls = 0
        self.refresh_calls: list[str | None] = []

    def get_valid_id_token(self) -> str:
        self.get_calls += 1
        return self.current

    def force_refresh(self, *, stale_token: str | None = None) -> str:
        self.refresh_calls.append(stale_token)
        self.current = self.refreshed
        return self.refreshed


def _fast_retry() -> RetryPolicy:
    return RetryPolicy(max_attempts=2, base_s=0.0, factor=1.0, cap_s=0.0)


def _program_gid(pid: int) -> str:
    return base64.b64encode(f"Program-{pid}".encode("ascii")).decode("ascii")


def _make_client(
    json_transport,
    *,
    tokens=None,
    public_html_transport=None,
    cfg: ApiConfig | None = None,
) -> SourceClient:
    return SourceClient(
        cfg or ApiConfig(),
        tokens=tokens,
        json_transport=json_transport,
        public_html_transport=public_html_transport or (lambda url, timeout, max_bytes: (404, "")),
        retry_policy=_fast_retry(),
    )


class FetchScheduleTests(unittest.TestCase):
    def test_rich_schedule_populates_program_fields(self):
        gid_live = episode_gid(18326)
        gid_sched = episode_gid(18350)
        queries_seen: list[str] = []
        op_names_seen: list[str | None] = []

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            queries_seen.append(payload["query"])
            op_names_seen.append(payload.get("operationName"))
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "#32 サンラータン煮込みハンバーグ",
                                    "description": "辛いもの好きのやぶちゃんがピリ辛料理に挑戦！",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "program": {"id": _program_gid(10513), "title": "ピリッとやぶちゃん飯"},
                                    "teachers": [{"name": "薮島朱音"}],
                                    "liveStreamings": [
                                        {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/main.m3u8"}
                                    ],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_sched,
                                    "title": "#3 coming soon",
                                    "startsAt": "2026-06-02T11:00:00Z",
                                    "program": {"id": "10601", "title": "まいはぴキッチン", "description": "番組公式紹介文"},
                                    "teachers": [{"name": "倉丸莉子"}],
                                }
                            }
                        ]
                    },
                }
            }, {}

        client = _make_client(fake_json)
        eps, meta = client.fetch_schedule(on_air_limit=30, scheduled_limit=50)
        self.assertEqual(len(queries_seen), 1)
        self.assertEqual(op_names_seen, ["TopPage"])
        # Official query uses fragment references, not inline field expansion
        self.assertIn("...programFields", queries_seen[0])
        self.assertIn("...teacherFields", queries_seen[0])
        self.assertEqual(len(eps), 2)
        by_eid = {e.eid: e for e in eps}
        self.assertEqual(by_eid["18326"].program_id, "10513")
        self.assertEqual(by_eid["18326"].series, "ピリッとやぶちゃん飯")
        self.assertEqual(by_eid["18326"].cast, "薮島朱音")
        self.assertEqual(by_eid["18326"].description, "辛いもの好きのやぶちゃんがピリ辛料理に挑戦！")
        self.assertTrue(by_eid["18326"].is_live)
        self.assertEqual(by_eid["18326"].cameras, ("main",))
        self.assertEqual(by_eid["18350"].program_id, "10601")
        self.assertEqual(by_eid["18350"].series, "まいはぴキッチン")
        self.assertEqual(by_eid["18350"].cast, "倉丸莉子")
        self.assertEqual(by_eid["18350"].description, "番組公式紹介文")
        self.assertFalse(by_eid["18350"].is_live)
        self.assertEqual(meta["on_air_count"], 1)
        self.assertEqual(meta["scheduled_count"], 1)
        self.assertEqual(meta["ended_count"], 0)
        self.assertFalse(meta["on_air_truncated"])
        self.assertFalse(meta["scheduled_truncated"])
        self.assertFalse(meta["ended_truncated"])

    def test_fetch_schedule_parses_ended_episodes_and_dual_archive_cameras(self):
        gid_ended = episode_gid(18300)
        gid_live = episode_gid(18326)
        queries_seen: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            queries_seen.append(payload["query"])
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "Live Now",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "liveStreamings": [
                                        {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/live.m3u8"}
                                    ],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {"edges": []},
                    "convertingArchiveEpisodes": {"edges": []}, "freeArchiveEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_ended,
                                    "title": "Past Replay Dual Cam",
                                    "startsAt": "2026-05-30T11:00:00Z",
                                    "startedAt": "2026-05-30T11:00:00Z",
                                    "endedAt": "2026-05-30T12:00:00Z",
                                    "program": {"id": _program_gid(10513), "title": "ピリッとやぶちゃん飯"},
                                    "teachers": [{"name": "薮島朱音"}],
                                    "archiveStreamings": [
                                        {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/vod-main.m3u8"},
                                        {"streamingType": "SECONDARY", "streamingUrl": "https://cdn.example/vod-sub.m3u8"},
                                    ],
                                }
                            },
                            # Duplicate of live episode in endedEpisodes must be overridden by onAirEpisodes
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "Stale Ended Copy",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "endedAt": "2026-06-01T11:05:00Z",
                                    "archiveStreamings": [],
                                }
                            },
                        ]
                    },
                }
            }, {}

        client = _make_client(fake_json)
        eps, meta = client.fetch_schedule(on_air_limit=10, scheduled_limit=20, ended_limit=2)
        self.assertEqual(len(queries_seen), 1)
        # Official TopPage query includes freeArchiveEpisodes
        self.assertIn("freeArchiveEpisodes", queries_seen[0])
        # TopPage doesn't have archiveStreamingFields (that's in ArchiveDetail)
        self.assertIn("...episodeFields", queries_seen[0])

        by_eid = {e.eid: e for e in eps}
        self.assertEqual(len(by_eid), 2)
        ended = by_eid["18300"]
        self.assertFalse(ended.is_live)
        self.assertTrue(ended.has_archive)
        self.assertEqual(ended.cameras, ("main", "secondary"))
        self.assertEqual(ended.program_id, "10513")
        self.assertEqual(ended.series, "ピリッとやぶちゃん飯")
        self.assertEqual(ended.cast, "薮島朱音")
        self.assertGreater(ended.end_ts, ended.start_ts)

        # onAirEpisodes must override endedEpisodes duplicate
        live = by_eid["18326"]
        self.assertTrue(live.is_live)
        self.assertEqual(live.title, "Live Now")

        # 2 items in freeArchiveEpisodes edges, but one is duplicate of live
        # ended_count counts edges, not unique episodes
        self.assertEqual(meta["ended_count"], 2)
        # ended_limit=2 passed, count=2, so truncated=True (count >= min(limit, 8))
        self.assertTrue(meta["ended_truncated"])

    def test_fetch_schedule_handles_invalid_edges_gracefully(self):
        """Test that invalid edges are skipped without raising.
        
        Since 2026-12-25, the parser skips fields with invalid edges
        instead of raising, allowing partial results.
        """
        def fake_json(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "viewer": {"__typename": "User", "id": "test"},
                    "onAirEpisodes": {"edges": []},
                    "scheduledEpisodes": {"edges": []},
                    "convertingArchiveEpisodes": {"edges": []},
                    "freeArchiveEpisodes": {"edges": "not-a-list"},  # Invalid
                }
            }, {}

        client = _make_client(fake_json)
        # Should not raise - invalid fields are skipped
        eps, meta = client.fetch_schedule()
        self.assertEqual(len(eps), 0)
        self.assertEqual(meta["ended_count"], 0)

    @unittest.skip("Server uses strict query allowlist since 2026-12-25; field degradation no longer applies")
    def test_rich_schedule_degrades_to_basic_and_remembers(self):
        gid_live = episode_gid(18326)
        queries_seen: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            if "program { id title description }" in q:
                return 200, {"errors": [{"message": "Cannot query field 'program' on type 'Episode'."}]}, {}
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "サンラータン煮込みハンバーグ",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "liveStreamings": [
                                        {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/main.m3u8"}
                                    ],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {"edges": []},
                }
            }, {}

        client = _make_client(fake_json)
        eps1, _ = client.fetch_schedule()
        self.assertEqual(len(eps1), 1)
        self.assertEqual(len(queries_seen), 2)
        self.assertIn("program { id title description }", queries_seen[0])
        self.assertNotIn("program { id title description }", queries_seen[1])

        # Second call skips rich query entirely
        eps2, _ = client.fetch_schedule()
        self.assertEqual(len(eps2), 1)
        self.assertEqual(len(queries_seen), 3)
        self.assertNotIn("program { id title description }", queries_seen[2])

    @unittest.skip("Server uses strict query allowlist since 2026-12-25; field degradation no longer applies")
    def test_unrelated_graphql_error_does_not_degrade(self):
        queries_seen: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            return 200, {"errors": [{"message": "node not found"}]}, {}

        client = _make_client(fake_json)
        with self.assertRaisesRegex(RuntimeError, "SCHEDULE_QUERY_FAILED"):
            client.fetch_schedule()
        self.assertEqual(len(queries_seen), 1)
        self.assertIn("program { id title description }", queries_seen[0])
        # Must not have remembered degradation
        with self.assertRaisesRegex(RuntimeError, "SCHEDULE_QUERY_FAILED"):
            client.fetch_schedule()
        self.assertEqual(len(queries_seen), 2)
        self.assertIn("program { id title description }", queries_seen[1])

    @unittest.skip("Server uses strict query allowlist since 2026-12-25; field degradation no longer applies")
    def test_http_400_program_field_error_degrades_with_ttl(self):
        gid_live = episode_gid(18326)
        queries_seen: list[str] = []
        fake_now = [1000.0]

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            if "program { id title description }" in q:
                return 400, {"errors": [{"message": "Unknown field 'program' on type 'Episode'"}]}, {}
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "Ep",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "liveStreamings": [],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {"edges": []},
                }
            }, {}

        client = _make_client(fake_json)
        with patch("recorder.api.time.monotonic", side_effect=lambda: fake_now[0]):
            eps1, _ = client.fetch_schedule()
            self.assertEqual(len(eps1), 1)
            self.assertEqual(len(queries_seen), 2)

            # Within TTL: skips rich query
            fake_now[0] = 1200.0
            client.fetch_schedule()
            self.assertEqual(len(queries_seen), 3)
            self.assertNotIn("program { id title description }", queries_seen[2])

            # After TTL (600s): retries rich query
            fake_now[0] = 1601.0
            client.fetch_schedule()
            self.assertEqual(len(queries_seen), 5)
            self.assertIn("program { id title description }", queries_seen[3])
            self.assertNotIn("program { id title description }", queries_seen[4])

    def test_http_400_unrelated_error_raises_retry_error(self):
        queries_seen: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            return 400, {"errors": [{"message": "syntax error near '}'"}]}, {}

        client = _make_client(fake_json)
        with self.assertRaises(RetryError) as ctx:
            client.fetch_schedule()
        self.assertEqual(ctx.exception.last_status, 400)
        self.assertEqual(len(queries_seen), 1)

    @unittest.skip("Server uses strict query allowlist since 2026-12-25; field degradation no longer applies")
    def test_lookup_program_fallback_does_not_poison_schedule(self):
        gid = episode_gid(18326)
        schedule_queries: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            q = payload["query"]
            if payload.get("operationName") == "EpisodeDetail":
                if "program { id title description }" in q:
                    return 200, {"errors": [{"message": "Cannot query field 'program'"}]}, {}
                return 200, {"data": {"node": {"id": gid, "title": "Ep", "liveStreamings": []}}}, {}
            schedule_queries.append(q)
            return 200, {"data": {"onAirEpisodes": {"edges": []}, "scheduledEpisodes": {"edges": []}}}, {}

        client = _make_client(fake_json)
        client.lookup_episode("18326")
        client.fetch_schedule()
        self.assertEqual(len(schedule_queries), 1)
        self.assertIn("program { id title description }", schedule_queries[0])

    @unittest.skip("Server uses strict query allowlist since 2026-12-25; field degradation no longer applies")
    def test_description_only_rejection_preserves_program_and_cast_with_ttl(self):
        gid_live = episode_gid(18326)
        queries_seen: list[str] = []
        fake_now = [2000.0]

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            if "description" in q:
                return 200, {
                    "errors": [{"message": "Cannot query field 'description' on type 'Episode'."}]
                }, {}
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "#32 テスト",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "program": {"id": _program_gid(10513), "title": "ピリッとやぶちゃん飯"},
                                    "teachers": [{"name": "薮島朱音"}],
                                    "liveStreamings": [],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {"edges": []},
                }
            }, {}

        client = _make_client(fake_json)
        with patch("recorder.api.time.monotonic", side_effect=lambda: fake_now[0]):
            eps1, _ = client.fetch_schedule()
            self.assertEqual(len(queries_seen), 2)
            self.assertIn("description", queries_seen[0])
            self.assertNotIn("description", queries_seen[1])
            self.assertIn("program { id title }", queries_seen[1])
            self.assertEqual(eps1[0].series, "ピリッとやぶちゃん飯")
            self.assertEqual(eps1[0].cast, "薮島朱音")
            self.assertEqual(eps1[0].description, "")

            # Within TTL: goes straight to no-desc program-preserving query (1 request)
            fake_now[0] = 2200.0
            eps2, _ = client.fetch_schedule()
            self.assertEqual(len(queries_seen), 3)
            self.assertNotIn("description", queries_seen[2])
            self.assertIn("program { id title }", queries_seen[2])
            self.assertEqual(eps2[0].series, "ピリッとやぶちゃん飯")

            # After TTL: retries full query with description
            fake_now[0] = 2601.0
            client.fetch_schedule()
            self.assertEqual(len(queries_seen), 5)
            self.assertIn("description", queries_seen[3])
            self.assertNotIn("description", queries_seen[4])
            self.assertIn("program { id title }", queries_seen[4])

    def test_unrelated_error_mentioning_field_description_does_not_degrade(self):
        queries_seen: list[str] = []

        def fake_json(method, url, headers, body, timeout):
            q = json.loads((body or b"{}").decode("utf-8"))["query"]
            queries_seen.append(q)
            return 200, {"errors": [{"message": "rate limit exceeded for field description"}]}, {}

        client = _make_client(fake_json)
        with self.assertRaisesRegex(RuntimeError, "SCHEDULE_QUERY_FAILED"):
            client.fetch_schedule()
        self.assertEqual(len(queries_seen), 1)
        with self.assertRaisesRegex(RuntimeError, "SCHEDULE_QUERY_FAILED"):
            client.fetch_schedule()
        self.assertEqual(len(queries_seen), 2)
        self.assertIn("description", queries_seen[1])

    def test_description_strips_lone_surrogates_and_bidi_controls_for_db_insert(self):
        import tempfile
        from pathlib import Path
        from recorder.db import AppDB

        gid_live = episode_gid(18326)
        gid_sched = episode_gid(18350)

        def fake_json(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "onAirEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_live,
                                    "title": "Surrogate Ep",
                                    "description": "ok\ud800bad\u202e\u2066line1\u2028line2\u2029line3",
                                    "startedAt": "2026-06-01T11:00:00Z",
                                    "startsAt": "2026-06-01T11:00:00Z",
                                    "liveStreamings": [],
                                }
                            }
                        ]
                    },
                    "scheduledEpisodes": {
                        "edges": [
                            {
                                "node": {
                                    "id": gid_sched,
                                    "title": "Surrogate Fallback Ep",
                                    "description": "\ud800\u202e   ",
                                    "startsAt": "2026-06-02T11:00:00Z",
                                    "program": {"id": "10601", "title": "Series", "description": "官方\udfff简介"},
                                }
                            }
                        ]
                    },
                }
            }, {}

        client = _make_client(fake_json)
        eps, _ = client.fetch_schedule()
        by_eid = {e.eid: e for e in eps}
        self.assertEqual(by_eid["18326"].description, "okbadline1\nline2\nline3")
        self.assertEqual(by_eid["18350"].description, "官方简介")

        with tempfile.TemporaryDirectory() as td:
            db = AppDB(Path(td) / "app.sqlite")
            try:
                db.upsert_schedule_batch(eps)
                ep1 = db.get_episode("18326")
                ep2 = db.get_episode("18350")
                self.assertIsNotNone(ep1)
                self.assertIsNotNone(ep2)
                self.assertEqual(ep1["description"], "okbadline1\nline2\nline3")
                self.assertEqual(ep2["description"], "官方简介")
            finally:
                db.close()

    def test_fetch_schedule_expands_scheduled_favorites_and_categories_with_pagination(self):
        calls: list[tuple[str | None, dict, str]] = []

        def _ep(
            eid: int,
            title: str,
            *,
            starts_at: str,
            started_at: str | None = None,
            ends_at: str | None = None,
            ended_at: str | None = None,
            has_archive: bool | None = False,
            live_streamings: list[dict] | None = None,
            program_title: str = "",
            teacher: str = "",
        ) -> dict:
            node: dict = {
                "id": episode_gid(eid),
                "title": title,
                "startsAt": starts_at,
                "hasArchive": has_archive,
            }
            if started_at is not None:
                node["startedAt"] = started_at
            if ends_at is not None:
                node["endsAt"] = ends_at
            if ended_at is not None:
                node["endedAt"] = ended_at
            if live_streamings is not None:
                node["liveStreamings"] = live_streamings
            if program_title:
                node["program"] = {"id": _program_gid(10500 + (eid % 100)), "title": program_title}
            if teacher:
                node["teachers"] = [{"name": teacher}]
            return {"node": node}

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            variables = payload.get("variables") or {}
            query = payload["query"]
            calls.append((op, variables, query))

            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"__typename": "User", "id": "User-1", "gold": True},
                        "categories": {
                            "edges": [
                                {"node": {"id": "Cat-1", "name": "声優", "sortNo": 1}},
                                {"node": {"id": "Cat-2", "name": "アイドル", "sortNo": 2}},
                            ]
                        },
                        "onAirEpisodes": {
                            "edges": [
                                _ep(
                                    18326,
                                    "Live Main",
                                    starts_at="2026-06-01T11:00:00Z",
                                    started_at="2026-06-01T11:00:00Z",
                                    live_streamings=[
                                        {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/m.m3u8"},
                                        {"streamingType": "SECONDARY", "streamingUrl": "https://cdn.example/s.m3u8"},
                                    ],
                                    program_title="Series Live",
                                    teacher="Cast Live",
                                )
                            ]
                        },
                        "scheduledEpisodes": {
                            "edges": [
                                _ep(18401, "Sched 1", starts_at="2026-06-02T11:00:00Z"),
                                _ep(18402, "Sched 2", starts_at="2026-06-03T11:00:00Z"),
                            ]
                        },
                        "convertingArchiveEpisodes": {"edges": []},
                        "freeArchiveEpisodes": {
                            "edges": [
                                _ep(
                                    18300,
                                    "Top Free Archive",
                                    starts_at="2026-05-30T11:00:00Z",
                                    started_at="2026-05-30T11:00:00Z",
                                    ended_at="2026-05-30T12:00:00Z",
                                    has_archive=True,
                                )
                            ]
                        },
                    }
                }, {}

            if op == "ScheduledEpisodes":
                if variables.get("cursor") is None:
                    self.assertTrue(variables.get("includeOnAirEpisodes"))
                    return 200, {
                        "data": {
                            "onAirEpisodes": {
                                "edges": [
                                    # Duplicate live without liveStreamings must NOT wipe TopPage cameras
                                    _ep(
                                        18326,
                                        "Live Main",
                                        starts_at="2026-06-01T11:00:00Z",
                                        started_at="2026-06-01T11:00:00Z",
                                    ),
                                    _ep(
                                        18327,
                                        "Extra Live 5th",
                                        starts_at="2026-06-01T11:05:00Z",
                                        started_at="2026-06-01T11:05:00Z",
                                    ),
                                ]
                            },
                            "scheduledEpisodes": {
                                "edges": [
                                    _ep(18401, "Sched 1", starts_at="2026-06-02T11:00:00Z"),
                                    _ep(18402, "Sched 2", starts_at="2026-06-03T11:00:00Z"),
                                    _ep(18403, "Sched 3", starts_at="2026-06-04T11:00:00Z"),
                                ],
                                "pageInfo": {"endCursor": "cur-1", "hasNextPage": True},
                            },
                        }
                    }, {}
                self.assertEqual(variables.get("cursor"), "cur-1")
                self.assertFalse(variables.get("includeOnAirEpisodes"))
                return 200, {
                    "data": {
                        "scheduledEpisodes": {
                            "edges": [
                                _ep(
                                    18404,
                                    "Sched 4 90min",
                                    starts_at="2026-06-05T11:00:00Z",
                                    ends_at="2026-06-05T12:30:00Z",
                                )
                            ],
                            "pageInfo": {"endCursor": "cur-2", "hasNextPage": False},
                        }
                    }
                }, {}

            if op == "FavoriteEpisodeList":
                if variables.get("cursor") is None:
                    self.assertTrue(variables.get("includeOnAirEpisodes"))
                    self.assertTrue(variables.get("includeScheduledEpisodes"))
                    return 200, {
                        "data": {
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": []},
                            "endedEpisodes": {
                                "edges": [
                                    _ep(
                                        18201,
                                        "Fav Ended 1",
                                        starts_at="2026-05-29T11:00:00Z",
                                        started_at="2026-05-29T11:00:00Z",
                                        ended_at="2026-05-29T12:00:00Z",
                                        has_archive=True,
                                    )
                                ],
                                "pageInfo": {"endCursor": "fav-1", "hasNextPage": True},
                            },
                        }
                    }, {}
                self.assertEqual(variables.get("cursor"), "fav-1")
                self.assertFalse(variables.get("includeOnAirEpisodes"))
                self.assertFalse(variables.get("includeScheduledEpisodes"))
                return 200, {
                    "data": {
                        "endedEpisodes": {
                            "edges": [
                                _ep(
                                    18202,
                                    "Fav Ended 2",
                                    starts_at="2026-05-28T11:00:00Z",
                                    started_at="2026-05-28T11:00:00Z",
                                    ended_at="2026-05-28T12:00:00Z",
                                    has_archive=False,
                                )
                            ],
                            "pageInfo": {"endCursor": "fav-2", "hasNextPage": False},
                        }
                    }
                }, {}

            if op == "Category":
                cid = variables.get("categoryId")
                if cid == "Cat-1":
                    return 200, {
                        "data": {
                            "node": {
                                "id": "Cat-1",
                                "convertingArchiveEpisodes": {
                                    "edges": [
                                        _ep(
                                            18102,
                                            "Converting Ep",
                                            starts_at="2026-05-31T10:00:00Z",
                                            started_at="2026-05-31T10:00:00Z",
                                            ended_at="2026-05-31T11:00:00Z",
                                            has_archive=False,
                                        )
                                    ]
                                },
                                "freeArchiveEpisodes": {
                                    "edges": [
                                        _ep(
                                            18300,
                                            "Top Free Archive",
                                            starts_at="2026-05-30T11:00:00Z",
                                            started_at="2026-05-30T11:00:00Z",
                                            ended_at="2026-05-30T12:00:00Z",
                                            has_archive=True,
                                        )
                                    ]
                                },
                                "goldArchiveEpisodes": {
                                    "edges": [
                                        _ep(
                                            18101,
                                            "Gold Archive 1",
                                            starts_at="2026-05-25T11:00:00Z",
                                            started_at="2026-05-25T11:00:00Z",
                                            ended_at="2026-05-25T12:00:00Z",
                                            has_archive=True,
                                            # Stale liveStreamings on ended episode must NOT populate cameras
                                            live_streamings=[
                                                {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/stale.m3u8"}
                                            ],
                                        )
                                    ]
                                },
                                "scheduledEpisodes": {"edges": []},
                            }
                        }
                    }, {}
                if cid == "Cat-2":
                    return 200, {
                        "data": {
                            "node": {
                                "id": "Cat-2",
                                "convertingArchiveEpisodes": {"edges": []},
                                "freeArchiveEpisodes": {"edges": []},
                                "goldArchiveEpisodes": {
                                    "edges": [
                                        _ep(
                                            18103,
                                            "Gold Archive 2",
                                            starts_at="2026-05-24T11:00:00Z",
                                            started_at="2026-05-24T11:00:00Z",
                                            ended_at="2026-05-24T12:00:00Z",
                                            has_archive=True,
                                        )
                                    ]
                                },
                                "scheduledEpisodes": {
                                    "edges": [_ep(18405, "Cat-2 Sched", starts_at="2026-06-06T11:00:00Z")]
                                },
                            }
                        }
                    }, {}
            raise AssertionError(f"Unexpected call: {op} {variables}")

        client = _make_client(fake_json)
        eps, meta = client.fetch_schedule()
        ops = [c[0] for c in calls]
        self.assertEqual(
            ops,
            [
                "TopPage",
                "ScheduledEpisodes",
                "ScheduledEpisodes",
                "FavoriteEpisodeList",
                "FavoriteEpisodeList",
                "Category",
                "Category",
            ],
        )
        # Verify exact official query constants are sent verbatim
        self.assertEqual(calls[0][2], SourceClient.TOPPAGE_QUERY)
        self.assertEqual(calls[1][2], SourceClient.SCHEDULED_EPISODES_QUERY)
        self.assertEqual(calls[3][2], SourceClient.FAVORITE_EPISODE_LIST_QUERY)
        self.assertEqual(calls[5][2], SourceClient.CATEGORY_QUERY)

        by_eid = {e.eid: e for e in eps}
        self.assertEqual(len(by_eid), 13)
        # TopPage liveStreamings cameras preserved despite ScheduledEpisodes overlap
        self.assertTrue(by_eid["18326"].is_live)
        self.assertEqual(by_eid["18326"].cameras, ("main", "secondary"))
        self.assertTrue(by_eid["18327"].is_live)
        # endsAt honored for 90-min scheduled episode
        self.assertEqual(by_eid["18404"].end_ts - by_eid["18404"].start_ts, 5400)
        # Gold archive has has_archive=True and ignores stale liveStreamings
        self.assertFalse(by_eid["18101"].is_live)
        self.assertTrue(by_eid["18101"].has_archive)
        self.assertEqual(by_eid["18101"].cameras, ())
        self.assertIn("18405", by_eid)
        self.assertIn("18201", by_eid)
        self.assertIn("18202", by_eid)
        self.assertIn("18102", by_eid)
        self.assertIn("18103", by_eid)
        self.assertEqual(meta["on_air_count"], 2)
        self.assertEqual(meta["scheduled_count"], 5)
        self.assertEqual(meta["ended_count"], 6)
        self.assertFalse(meta["on_air_truncated"])
        self.assertFalse(meta["scheduled_truncated"])
        self.assertFalse(meta["ended_truncated"])

    def test_fetch_schedule_guards_duplicate_cursor_and_page_and_category_caps(self):
        sched_calls = 0
        fav_calls = 0
        cat_calls = 0

        def fake_json(method, url, headers, body, timeout):
            nonlocal sched_calls, fav_calls, cat_calls
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            if op == "TopPage":
                cats = [
                    {"node": {"id": f"Cat-{i}", "name": f"C{i}", "sortNo": i}}
                    for i in range(SourceClient.MAX_CATEGORIES + 2)
                ]
                return 200, {
                    "data": {
                        "viewer": {"id": "User-1"},
                        "categories": {"edges": cats},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                        "convertingArchiveEpisodes": {"edges": []},
                        "freeArchiveEpisodes": {"edges": []},
                    }
                }, {}
            if op == "ScheduledEpisodes":
                sched_calls += 1
                # Repeating cursor must terminate loop after 2nd page
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(20000 + sched_calls),
                                        "title": f"S{sched_calls}",
                                        "startsAt": "2026-06-05T11:00:00Z",
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": "stuck-cursor", "hasNextPage": True},
                        },
                    }
                }, {}
            if op == "FavoriteEpisodeList":
                fav_calls += 1
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                        "endedEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(21000 + fav_calls),
                                        "title": f"F{fav_calls}",
                                        "startsAt": "2026-05-01T11:00:00Z",
                                        "endedAt": "2026-05-01T12:00:00Z",
                                        "hasArchive": True,
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": f"fav-cur-{fav_calls}", "hasNextPage": True},
                        },
                    }
                }, {}
            if op == "Category":
                cat_calls += 1
                return 200, {
                    "data": {
                        "node": {
                            "id": f"Cat-{cat_calls}",
                            "convertingArchiveEpisodes": {"edges": []},
                            "freeArchiveEpisodes": {"edges": []},
                            "goldArchiveEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": []},
                        }
                    }
                }, {}
            raise AssertionError(f"Unexpected op: {op}")

        client = _make_client(fake_json)
        eps, meta = client.fetch_schedule()
        self.assertEqual(sched_calls, 2)
        self.assertEqual(fav_calls, SourceClient.MAX_FAVORITE_PAGES)
        self.assertEqual(cat_calls, SourceClient.MAX_CATEGORIES)
        self.assertTrue(meta["scheduled_truncated"])
        self.assertTrue(meta["ended_truncated"])
        self.assertGreaterEqual(len(eps), 2 + SourceClient.MAX_FAVORITE_PAGES)

    def test_fetch_schedule_supplemental_errors_degrade_and_fatal_errors_propagate(self):
        def fake_partial_fail(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            variables = payload.get("variables") or {}
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "User-1"},
                        "categories": {
                            "edges": [
                                {"node": {"id": "Cat-Bad"}},
                                {"node": {"id": "Cat-Ok"}},
                            ]
                        },
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(18501),
                                        "title": "Top Sched",
                                        "startsAt": "2026-06-05T11:00:00Z",
                                        "hasArchive": None,
                                    }
                                }
                            ]
                        },
                        "convertingArchiveEpisodes": {"edges": []},
                        "freeArchiveEpisodes": {"edges": []},
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 400, {"errors": [{"message": "Operation is not allowed"}]}, {}
            if op == "FavoriteEpisodeList":
                raise OSError("transient network error")
            if op == "Category" and variables.get("categoryId") == "Cat-Bad":
                return 200, {"errors": [{"message": "category temporarily unavailable"}]}, {}
            if op == "Category" and variables.get("categoryId") == "Cat-Ok":
                return 200, {
                    "data": {
                        "node": {
                            "id": "Cat-Ok",
                            "goldArchiveEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": episode_gid(18502),
                                            "title": "Recovered Gold",
                                            "startsAt": "2026-05-20T11:00:00Z",
                                            "endedAt": "2026-05-20T12:00:00Z",
                                            "hasArchive": True,
                                        }
                                    }
                                ]
                            },
                        }
                    }
                }, {}
            raise AssertionError(f"Unexpected call: {op} {variables}")

        eps, meta = _make_client(fake_partial_fail).fetch_schedule()
        by_eid = {e.eid: e for e in eps}
        self.assertEqual(set(by_eid.keys()), {"18501", "18502"})
        # JSON null hasArchive must normalize to strict bool False
        self.assertIs(by_eid["18501"].has_archive, False)
        self.assertTrue(meta["scheduled_truncated"])
        self.assertTrue(meta["ended_truncated"])

        # CredentialError during supplemental query MUST propagate
        def fake_cred_fail(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            if payload.get("operationName") == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "User-1"},
                        "categories": {"edges": [{"node": {"id": "Cat-1"}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "revoked")

        with self.assertRaises(CredentialError):
            _make_client(fake_cred_fail).fetch_schedule()

        # ProxyConfigError during supplemental query MUST propagate
        def fake_proxy_fail(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            if payload.get("operationName") == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "User-1"},
                        "categories": {"edges": [{"node": {"id": "Cat-1"}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            raise ProxyConfigError("UNSUPPORTED_PROXY_SCHEME")

        with self.assertRaises(ProxyConfigError):
            _make_client(fake_proxy_fail).fetch_schedule()

    def test_fetch_schedule_upgrades_scheduled_to_live_and_skips_favorites_when_viewer_null(self):
        ops_seen: list[str | None] = []

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            ops_seen.append(op)
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": None,
                        "categories": {"edges": [{"node": {"id": "Cat-1"}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(18600),
                                        "title": "Soon Live",
                                        "startsAt": "2026-06-01T11:00:00Z",
                                        "program": {"id": _program_gid(10999), "title": "My Series"},
                                    }
                                }
                            ]
                        },
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {
                    "data": {
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(18600),
                                        "title": "",
                                        "startedAt": "2026-06-01T11:00:05Z",
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                    }
                }, {}
            if op == "Category":
                return 200, {"data": {"node": {"id": "Cat-1"}}}, {}
            raise AssertionError(f"Unexpected op: {op}")

        eps, meta = _make_client(fake_json).fetch_schedule()
        self.assertEqual(ops_seen, ["TopPage", "ScheduledEpisodes", "Category"])
        self.assertEqual(len(eps), 1)
        ep = eps[0]
        self.assertEqual(ep.eid, "18600")
        self.assertTrue(ep.is_live)
        self.assertEqual(ep.title, "Soon Live")
        self.assertEqual(ep.series, "My Series")
        self.assertEqual(ep.program_id, "10999")
        self.assertEqual(meta["on_air_count"], 1)
        self.assertEqual(meta["scheduled_count"], 0)

    def test_fetch_schedule_enforces_limits_zero_negative_and_category_early_stop(self):
        # 1. Empty TopPage with (0, 0, 0): zero items, all truncated flags MUST be False
        def fake_empty(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "onAirEpisodes": {"edges": []},
                    "scheduledEpisodes": {"edges": []},
                    "convertingArchiveEpisodes": {"edges": []},
                    "freeArchiveEpisodes": {"edges": []},
                }
            }, {}

        eps0, meta0 = _make_client(fake_empty).fetch_schedule(0, 0, 0)
        self.assertEqual(eps0, [])
        self.assertEqual(meta0["on_air_count"], 0)
        self.assertEqual(meta0["scheduled_count"], 0)
        self.assertEqual(meta0["ended_count"], 0)
        self.assertFalse(meta0["on_air_truncated"])
        self.assertFalse(meta0["scheduled_truncated"])
        self.assertFalse(meta0["ended_truncated"])

        # 2. Non-empty TopPage with negative/zero limits clips output and sets truncated=True
        cat_calls = 0

        def fake_rich_with_12_cats(method, url, headers, body, timeout):
            nonlocal cat_calls
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "U1"},
                        "categories": {
                            "edges": [{"node": {"id": f"Cat-{i}"}} for i in range(12)]
                        },
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(22001),
                                        "title": "Live 1",
                                        "startedAt": "2026-06-01T11:00:00Z",
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(22101),
                                        "title": "Sched 1",
                                        "startsAt": "2026-06-02T11:00:00Z",
                                    }
                                }
                            ]
                        },
                        "convertingArchiveEpisodes": {"edges": []},
                        "freeArchiveEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(22200 + i),
                                        "title": f"Ended {i}",
                                        "startsAt": "2026-05-01T11:00:00Z",
                                        "endedAt": "2026-05-01T12:00:00Z",
                                        "hasArchive": True,
                                    }
                                }
                                for i in range(8)
                            ]
                        },
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                    }
                }, {}
            if op == "FavoriteEpisodeList":
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                        "endedEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                    }
                }, {}
            if op == "Category":
                cat_calls += 1
                return 200, {"data": {"node": {"id": "Cat-X"}}}, {}
            raise AssertionError(f"Unexpected op: {op}")

        # ended_limit=1 with 8 ended already in TopPage -> 0 Category calls, clipped to 1
        eps1, meta1 = _make_client(fake_rich_with_12_cats).fetch_schedule(
            on_air_limit=10, scheduled_limit=-5, ended_limit=1
        )
        self.assertEqual(cat_calls, 0)
        self.assertEqual(meta1["on_air_count"], 1)
        self.assertEqual(meta1["scheduled_count"], 0)
        self.assertEqual(meta1["ended_count"], 1)
        self.assertTrue(meta1["scheduled_truncated"])
        self.assertTrue(meta1["ended_truncated"])
        self.assertEqual(len(eps1), 2)  # 1 on_air + 0 scheduled + 1 ended

    def test_fetch_schedule_triggers_without_categories_and_with_ended_limit_zero(self):
        # Case A: viewer present, NO categories -> ScheduledEpisodes & FavoriteEpisodeList still run
        ops_a: list[str | None] = []

        def fake_no_cats(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            ops_a.append(op)
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "U1"},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23001),
                                        "title": "Top S1",
                                        "startsAt": "2026-06-02T11:00:00Z",
                                    }
                                }
                            ]
                        },
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23002),
                                        "title": "Supp S2",
                                        "startsAt": "2026-06-03T11:00:00Z",
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": None, "hasNextPage": False},
                        },
                    }
                }, {}
            if op == "FavoriteEpisodeList":
                return 200, {
                    "data": {
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23003),
                                        "title": "Fav Live",
                                        "startedAt": "2026-06-01T11:00:00Z",
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {"edges": []},
                        "endedEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                    }
                }, {}
            raise AssertionError(f"Unexpected op: {op}")

        eps_a, meta_a = _make_client(fake_no_cats).fetch_schedule()
        self.assertEqual(ops_a, ["TopPage", "ScheduledEpisodes", "FavoriteEpisodeList"])
        self.assertEqual({e.eid for e in eps_a}, {"23001", "23002", "23003"})
        self.assertEqual(meta_a["on_air_count"], 1)
        self.assertEqual(meta_a["scheduled_count"], 2)

        # Case B: viewer present, categories present, ended_limit=0 -> FavoriteEpisodeList still collects live/sched
        ops_b: list[tuple[str | None, dict]] = []

        def fake_ended_zero(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            ops_b.append((op, payload.get("variables") or {}))
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "U1"},
                        "categories": {"edges": [{"node": {"id": "Cat-1"}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                    }
                }, {}
            if op == "FavoriteEpisodeList":
                return 200, {
                    "data": {
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23101),
                                        "title": "Fav Live 0",
                                        "startedAt": "2026-06-01T11:00:00Z",
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23102),
                                        "title": "Fav Sched 0",
                                        "startsAt": "2026-06-04T11:00:00Z",
                                    }
                                }
                            ]
                        },
                        "endedEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(23103),
                                        "title": "Should Not Return",
                                        "startsAt": "2026-05-01T11:00:00Z",
                                        "endedAt": "2026-05-01T12:00:00Z",
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": "c1", "hasNextPage": True},
                        },
                    }
                }, {}
            raise AssertionError(f"Unexpected op: {op}")

        eps_b, meta_b = _make_client(fake_ended_zero).fetch_schedule(ended_limit=0)
        self.assertEqual([o[0] for o in ops_b], ["TopPage", "ScheduledEpisodes", "FavoriteEpisodeList"])
        self.assertEqual({e.eid for e in eps_b}, {"23101", "23102"})
        self.assertEqual(meta_b["ended_count"], 0)
        self.assertFalse(meta_b["ended_truncated"])

    def test_fetch_schedule_marks_truncated_on_abnormal_cursor_and_malformed_data(self):
        # 1. Whitespace cursor "   " must NOT be sent as next cursor and must set truncated=True
        sent_cursors: list[object] = []

        def fake_blank_cursor(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"id": "U1"},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            if op == "ScheduledEpisodes":
                sent_cursors.append((payload.get("variables") or {}).get("cursor"))
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": episode_gid(24001),
                                        "title": "S1",
                                        "startsAt": "2026-06-02T11:00:00Z",
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": "   ", "hasNextPage": True},
                        },
                    }
                }, {}
            if op == "FavoriteEpisodeList":
                return 200, {
                    "data": {
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                        "endedEpisodes": {
                            "edges": [],
                            "pageInfo": {"endCursor": "non-empty-but-empty-edges", "hasNextPage": True},
                        },
                    }
                }, {}
            raise AssertionError(f"Unexpected op: {op}")

        _, meta = _make_client(fake_blank_cursor).fetch_schedule()
        self.assertEqual(sent_cursors, [None])
        self.assertTrue(meta["scheduled_truncated"])
        self.assertTrue(meta["ended_truncated"])

        # 2. Malformed ScheduledEpisodes {"data": {}} must set scheduled_truncated=True
        def fake_malformed_sched(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": None,
                        "categories": {"edges": []},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {"data": {}}, {}
            raise AssertionError(f"Unexpected op: {op}")

        _, meta_bad = _make_client(fake_malformed_sched).fetch_schedule()
        self.assertTrue(meta_bad["scheduled_truncated"])

        # 3. Missing/non-bool pageInfo.hasNextPage on non-empty pages must set truncated=True
        for bad_page_info in (None, {}, {"hasNextPage": None}, {"hasNextPage": "true"}, {"hasNextPage": 1}):
            def fake_bad_pageinfo(method, url, headers, body, timeout, _pi=bad_page_info):
                payload = json.loads((body or b"{}").decode("utf-8"))
                op = payload.get("operationName")
                if op == "TopPage":
                    return 200, {
                        "data": {
                            "viewer": {"id": "U1"},
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": []},
                        }
                    }, {}
                if op == "ScheduledEpisodes":
                    sched_conn: dict = {
                        "edges": [
                            {
                                "node": {
                                    "id": episode_gid(24101),
                                    "title": "S-PI",
                                    "startsAt": "2026-06-02T11:00:00Z",
                                }
                            }
                        ]
                    }
                    if _pi is not None:
                        sched_conn["pageInfo"] = _pi
                    return 200, {
                        "data": {
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": sched_conn,
                        }
                    }, {}
                if op == "FavoriteEpisodeList":
                    ended_conn: dict = {
                        "edges": [
                            {
                                "node": {
                                    "id": episode_gid(24102),
                                    "title": "E-PI",
                                    "startsAt": "2026-05-02T11:00:00Z",
                                    "endedAt": "2026-05-02T12:00:00Z",
                                    "hasArchive": True,
                                }
                            }
                        ]
                    }
                    if _pi is not None:
                        ended_conn["pageInfo"] = _pi
                    return 200, {
                        "data": {
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": []},
                            "endedEpisodes": ended_conn,
                        }
                    }, {}
                raise AssertionError(f"Unexpected op: {op}")

            _, meta_pi = _make_client(fake_bad_pageinfo).fetch_schedule()
            self.assertTrue(meta_pi["scheduled_truncated"], f"failed for pageInfo={bad_page_info!r}")
            self.assertTrue(meta_pi["ended_truncated"], f"failed for pageInfo={bad_page_info!r}")

        # 4. Malformed Category archive connections must NOT clear ended_truncated
        for bad_cat_node in (
            {"id": "C1", "goldArchiveEpisodes": {"edges": "bad"}},
            {"id": "C1", "convertingArchiveEpisodes": {"edges": []}, "freeArchiveEpisodes": None, "goldArchiveEpisodes": {"edges": []}},
            {"id": "C1"},
        ):
            def fake_bad_cat(method, url, headers, body, timeout, _node=bad_cat_node):
                payload = json.loads((body or b"{}").decode("utf-8"))
                op = payload.get("operationName")
                if op == "TopPage":
                    return 200, {
                        "data": {
                            "viewer": None,
                            "categories": {"edges": [{"node": {"id": "C1"}}]},
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": []},
                            "convertingArchiveEpisodes": {"edges": []},
                            "freeArchiveEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": episode_gid(24200 + i),
                                            "title": f"TopEnded {i}",
                                            "startsAt": "2026-05-01T11:00:00Z",
                                            "endedAt": "2026-05-01T12:00:00Z",
                                            "hasArchive": True,
                                        }
                                    }
                                    for i in range(8)
                                ]
                            },
                        }
                    }, {}
                if op == "ScheduledEpisodes":
                    return 200, {
                        "data": {
                            "onAirEpisodes": {"edges": []},
                            "scheduledEpisodes": {"edges": [], "pageInfo": {"endCursor": None, "hasNextPage": False}},
                        }
                    }, {}
                if op == "Category":
                    return 200, {"data": {"node": _node}}, {}
                raise AssertionError(f"Unexpected op: {op}")

            _, meta_cat = _make_client(fake_bad_cat).fetch_schedule()
            self.assertEqual(meta_cat["ended_count"], 8)
            self.assertTrue(meta_cat["ended_truncated"], f"failed for cat_node={bad_cat_node!r}")

    def test_fetch_schedule_preserves_explicit_end_ts_and_rejects_negative_ended_at(self):
        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName")
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": None,
                        "categories": {"edges": [{"node": {"id": "Cat-1"}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                # 90-min episode with explicit endsAt
                                {
                                    "node": {
                                        "id": episode_gid(25001),
                                        "title": "90min Show",
                                        "startsAt": "2026-06-01T11:00:00Z",
                                        "endsAt": "2026-06-01T12:30:00Z",
                                    }
                                },
                                # Missing endsAt initially -> fallback +3600
                                {
                                    "node": {
                                        "id": episode_gid(25002),
                                        "title": "Initially No End",
                                        "startsAt": "2026-06-02T11:00:00Z",
                                    }
                                },
                            ]
                        },
                        "freeArchiveEpisodes": {
                            "edges": [
                                # Invalid endedAt < startsAt must be ignored
                                {
                                    "node": {
                                        "id": episode_gid(25003),
                                        "title": "Bad EndedAt",
                                        "startsAt": "2026-05-01T11:00:00Z",
                                        "endedAt": "2026-05-01T10:00:00Z",
                                        "hasArchive": True,
                                    }
                                }
                            ]
                        },
                    }
                }, {}
            if op == "ScheduledEpisodes":
                return 200, {
                    "data": {
                        "onAirEpisodes": {
                            "edges": [
                                # Transitions 25001 to live WITHOUT endsAt -> must keep 12:30:00Z!
                                {
                                    "node": {
                                        "id": episode_gid(25001),
                                        "title": "90min Show",
                                        "startedAt": "2026-06-01T11:00:05Z",
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {
                            "edges": [
                                # Supplies explicit 2-hour endsAt for 25002 -> must upgrade fallback!
                                {
                                    "node": {
                                        "id": episode_gid(25002),
                                        "title": "Initially No End",
                                        "startsAt": "2026-06-02T11:00:00Z",
                                        "endsAt": "2026-06-02T13:00:00Z",
                                    }
                                }
                            ],
                            "pageInfo": {"endCursor": None, "hasNextPage": False},
                        },
                    }
                }, {}
            if op == "Category":
                return 200, {"data": {"node": {"id": "Cat-1"}}}, {}
            raise AssertionError(f"Unexpected op: {op}")

        eps, _ = _make_client(fake_json).fetch_schedule()
        by_eid = {e.eid: e for e in eps}
        # 25001 upgraded to live AND preserved explicit 12:30:00Z end (5395s from 11:00:05Z)
        self.assertTrue(by_eid["25001"].is_live)
        self.assertEqual(by_eid["25001"].end_ts - by_eid["25001"].start_ts, 5395)
        # 25002 upgraded from fallback +3600 to explicit +7200
        self.assertEqual(by_eid["25002"].end_ts - by_eid["25002"].start_ts, 7200)
        # 25003 rejected endedAt < start_ts and fell back to +3600
        self.assertEqual(by_eid["25003"].end_ts - by_eid["25003"].start_ts, 3600)


class LookupEpisodeTests(unittest.TestCase):
    def test_ended_episode_with_stale_live_streams_is_not_live(self):
        gid = episode_gid(18326)
        past_end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time()) - 3600))
        past_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time()) - 7200))

        def fake_json(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "サンラータン煮込みハンバーグ",
                        "startedAt": past_start,
                        "endedAt": past_end,
                        "liveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/stale.m3u8"}
                        ],
                        "archiveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/vod.m3u8"}
                        ],
                    }
                }
            }, {}

        client = _make_client(fake_json)
        result = client.lookup_episode("18326")
        self.assertFalse(result["has_live"])
        self.assertFalse(result["episode"].is_live)
        self.assertTrue(result["has_archive"])
        self.assertEqual(result["live_cameras"], ["main"])
        self.assertEqual(result["archive_cameras"], ["main"])
        self.assertEqual(result["episode"].cameras, ("main",))

    def test_enrich_public_merges_real_dom_and_survives_public_failure(self):
        gid = episode_gid(18326)
        future_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(time.time()) + 3600))

        def fake_json(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "サンラータン煮込みハンバーグ",
                        "startsAt": future_start,
                        "liveStreamings": [],
                        "archiveStreamings": [],
                    }
                }
            }, {}

        client_ok = _make_client(
            fake_json,
            public_html_transport=lambda url, timeout, max_bytes: (200, SAMPLE_18326_HTML),
        )
        res = client_ok.lookup_episode("https://natslive.jp/episodes/18326", enrich_public=True)
        ep = res["episode"]
        self.assertEqual(ep.program_id, "10513")
        self.assertEqual(ep.series, "ピリッとやぶちゃん飯")
        self.assertEqual(ep.cast, "薮島朱音")
        self.assertEqual(ep.title, "#32 サンラータン煮込みハンバーグ")

        # Public page failure must not block return
        def failing_html(url, timeout, max_bytes):
            raise RuntimeError("public page unreachable")

        client_fail = _make_client(fake_json, public_html_transport=failing_html)
        res2 = client_fail.lookup_episode("18326", enrich_public=True)
        self.assertEqual(res2["episode"].eid, "18326")
        self.assertEqual(res2["episode"].series, "")

    def test_lookup_rejects_mismatched_node_id(self):
        wrong_gid = episode_gid(99999)

        def fake_json(method, url, headers, body, timeout):
            return 200, {"data": {"node": {"id": wrong_gid, "title": "Wrong"}}}, {}

        client = _make_client(fake_json)
        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            client.lookup_episode("18326")


class ResolveAndBoundsTests(unittest.TestCase):
    def test_resolve_live_rest_primary_and_graphql_fallback(self):
        gid = episode_gid(18326)
        expected_rest = f"/live_episodes/18326?fields={SourceClient.LIVE_REST_FIELDS}"

        def fake_rest_ok(method, url, headers, body, timeout):
            if method == "GET" and url.endswith(expected_rest):
                return 200, {
                    "episode": {
                        "id": 18326,
                        "title": "Live Ep",
                        "started_at": "2026-06-01T11:00:00Z",
                        "ended_at": "2026-06-01T12:00:00Z",
                        "program_id": 10513,
                        "program_name": "ピリッとやぶちゃん飯",
                        "teacher_name": "薮島朱音",
                        "live_streamings": [
                            {"streaming_type": "main", "streaming_url": "https://cdn.example/live-main.m3u8"}
                        ],
                    }
                }, {}
            raise AssertionError(f"Unexpected call: {method} {url}")

        target = _make_client(fake_rest_ok).resolve_live(18326, "main")
        self.assertEqual(target.url, "https://cdn.example/live-main.m3u8")
        self.assertEqual(target.mode, "live")
        self.assertEqual(target.episode_id, "18326")
        self.assertEqual(target.camera, "main")
        self.assertEqual(target.started_at, "2026-06-01T11:00:00Z")
        self.assertEqual(target.ended_at, "2026-06-01T12:00:00Z")
        self.assertEqual(target.program_id, "10513")
        self.assertEqual(target.series, "ピリッとやぶちゃん飯")
        self.assertEqual(target.cast, "薮島朱音")

        # Empty REST live_streamings falls back to GraphQL EPISODE_DETAIL
        def fake_rest_empty(method, url, headers, body, timeout):
            if method == "GET":
                return 200, {"episode": {"id": 18326, "live_streamings": []}}, {}
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "Fallback Live",
                        "liveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/gql-main.m3u8"}
                        ],
                    }
                }
            }, {}

        target_fb = _make_client(fake_rest_empty).resolve_live(18326, "main")
        self.assertEqual(target_fb.url, "https://cdn.example/gql-main.m3u8")
        self.assertEqual(target_fb.title, "Fallback Live")

    def test_list_live_cameras_rest_path_and_graphql_fallback(self):
        gid = episode_gid(18326)
        expected_rest = f"/live_episodes/18326?fields={SourceClient.LIVE_REST_FIELDS}"
        seen_urls: list[str] = []

        # REST 404 falls back to GraphQL EPISODE_DETAIL
        def fake_404_then_gql(method, url, headers, body, timeout):
            seen_urls.append(url)
            if method == "GET":
                return 404, {}, {}
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "liveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/main.m3u8"},
                            {"streamingType": "SUB_CAM", "streamingUrl": "https://cdn.example/sub.m3u8"},
                        ],
                    }
                }
            }, {}

        cams = _make_client(fake_404_then_gql).list_live_cameras(18326)
        self.assertEqual(cams, ["main", "sub-cam"])
        self.assertTrue(seen_urls[0].endswith(expected_rest))

        # REST explicit ownership conflict must NOT be masked by GraphQL fallback
        def fake_rest_conflict(method, url, headers, body, timeout):
            if method == "GET":
                return 200, {
                    "episode": {
                        "id": 99999,
                        "live_streamings": [{"streaming_type": "main", "streaming_url": "https://x/a.m3u8"}],
                    }
                }, {}
            raise AssertionError("GraphQL fallback must not run on REST ownership conflict")

        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            _make_client(fake_rest_conflict).list_live_cameras(18326)

        # REST CredentialError must pass through
        def fake_rest_cred(method, url, headers, body, timeout):
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "revoked")

        with self.assertRaises(CredentialError):
            _make_client(fake_rest_cred).list_live_cameras(18326)

    def test_resolve_live_unbound_and_ambiguous(self):
        def fake_unbound(method, url, headers, body, timeout):
            return 200, {
                "episode": {
                    "id": 99999,
                    "live_streamings": [{"streaming_type": "main", "streaming_url": "https://x/a.m3u8"}],
                }
            }, {}

        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            _make_client(fake_unbound).resolve_live(18326, "main")

        def fake_ambiguous(method, url, headers, body, timeout):
            return 200, {
                "episode": {
                    "id": 18326,
                    "live_streamings": [
                        {"streaming_type": "main", "streaming_url": "https://x/a.m3u8"},
                        {"streaming_type": "main", "streaming_url": "https://x/b.m3u8"},
                    ],
                }
            }, {}

        with self.assertRaisesRegex(RuntimeError, "AMBIGUOUS_STREAM_TARGET"):
            _make_client(fake_ambiguous).resolve_live(18326, "main")

    def test_resolve_archive_and_list_archive_cameras_contracts(self):
        gid = episode_gid(18326)

        def fake_not_ready(method, url, headers, body, timeout):
            return 200, {"data": {"node": {"id": gid, "title": "Vod", "archiveStreamings": []}}}, {}

        client_nr = _make_client(fake_not_ready)
        self.assertEqual(client_nr.list_archive_cameras(18326), [])
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_NOT_READY"):
            client_nr.resolve_archive(18326, "main")

        def fake_null_url(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "Vod",
                        "archiveStreamings": [{"streamingType": "MAIN", "streamingUrl": None}],
                    }
                }
            }, {}

        client_null = _make_client(fake_null_url)
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            client_null.list_archive_cameras(18326)
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            client_null.resolve_archive(18326, "main")

        def fake_single_main(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "Vod",
                        "archiveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/vod-main.m3u8"}
                        ],
                    }
                }
            }, {}

        client_main = _make_client(fake_single_main)
        self.assertEqual(client_main.list_archive_cameras(gid), ["main"])
        vod = client_main.resolve_archive(18326, "main")
        self.assertEqual(vod.url, "https://cdn.example/vod-main.m3u8")
        self.assertEqual(vod.mode, "vod")
        self.assertEqual(vod.episode_id, "18326")
        with self.assertRaisesRegex(RuntimeError, "STREAM_TARGET_NOT_FOUND"):
            client_main.resolve_archive(18326, "sub")

        def fake_ambiguous(method, url, headers, body, timeout):
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "title": "Vod",
                        "archiveStreamings": [
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/vod-1.m3u8"},
                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/vod-2.m3u8"},
                        ],
                    }
                }
            }, {}

        with self.assertRaisesRegex(RuntimeError, "AMBIGUOUS_STREAM_TARGET"):
            _make_client(fake_ambiguous).resolve_archive(18326, "main")

        def fake_unbound(method, url, headers, body, timeout):
            return 200, {"data": {"node": {"id": episode_gid(1), "archiveStreamings": []}}}, {}

        with self.assertRaisesRegex(RuntimeError, "UNBOUND_EPISODE"):
            _make_client(fake_unbound).resolve_archive(18326, "main")

    def test_live_bounds_merges_rest_and_graphql_and_rethrows_rest_error(self):
        gid = episode_gid(18326)

        def fake_merge(method, url, headers, body, timeout):
            if method == "GET":
                return 200, {
                    "episode": {
                        "id": 18326,
                        "started_at": "2026-06-01T11:00:00Z",
                        "ended_at": None,
                        "live_streamings": [],
                    }
                }, {}
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "startedAt": None,
                        "endedAt": "2026-06-01T12:00:00Z",
                    }
                }
            }, {}

        self.assertEqual(
            _make_client(fake_merge).live_bounds(18326),
            ("2026-06-01T11:00:00Z", "2026-06-01T12:00:00Z"),
        )

        # REST raises OSError and GraphQL is incomplete -> re-raise REST OSError
        def fake_rest_fail_gql_partial(method, url, headers, body, timeout):
            if method == "GET":
                raise OSError("rest down")
            return 200, {
                "data": {
                    "node": {
                        "id": gid,
                        "startedAt": "2026-06-01T11:00:00Z",
                        "endedAt": None,
                    }
                }
            }, {}

        with self.assertRaises(RetryError) as ctx:
            _make_client(fake_rest_fail_gql_partial).live_bounds(18326)
        self.assertIsInstance(ctx.exception.__cause__, OSError)


class AuthAndTransportTests(unittest.TestCase):
    def test_401_triggers_single_refresh_and_credential_error_passes_through(self):
        tokens = FakeTokens(initial="stale-tok", refreshed="fresh-tok")
        seen_auth: list[str] = []

        def fake_401_then_ok(method, url, headers, body, timeout):
            seen_auth.append(headers.get("X-Authorization", ""))
            if len(seen_auth) == 1:
                return 401, {}, {}
            return 200, {"data": {"node": {"id": episode_gid(18326), "liveStreamings": []}}}, {}

        client = _make_client(fake_401_then_ok, tokens=tokens)
        state = client.probe_episode_live(episode_gid(18326))
        self.assertEqual(state, "not_live")
        self.assertEqual(tokens.refresh_calls, ["stale-tok"])
        self.assertEqual(seen_auth, ["Bearer stale-tok", "Bearer fresh-tok"])

        # CredentialError raised by transport must NOT be swallowed by retry
        attempts = 0

        def fake_cred_err(method, url, headers, body, timeout):
            nonlocal attempts
            attempts += 1
            raise CredentialError(CredentialErrorKind.NEEDS_REAUTH, "token revoked")

        client_err = _make_client(fake_cred_err, tokens=tokens)
        with self.assertRaises(CredentialError) as ctx:
            client_err.resolve_archive(18326)
        self.assertEqual(ctx.exception.kind, CredentialErrorKind.NEEDS_REAUTH)
        self.assertEqual(attempts, 1)

        # probe_episode_live must also propagate CredentialError instead of returning None
        attempts = 0
        with self.assertRaises(CredentialError):
            client_err.probe_episode_live(episode_gid(18326))
        self.assertEqual(attempts, 1)

    def test_fetch_public_metadata_passes_expected_eid(self):
        client = _make_client(
            lambda *a: (200, {}, {}),
            public_html_transport=lambda url, timeout, max_bytes: (200, SAMPLE_18326_HTML),
        )
        with patch("recorder.api.extract_public_episode_html") as mock_extract:
            mock_extract.return_value = MagicMock()
            client.fetch_public_metadata(18326)
            mock_extract.assert_called_once_with(SAMPLE_18326_HTML, expected_eid="18326")

    def test_build_api_headers_contract(self):
        headers = build_api_headers("my-token", ApiConfig())
        self.assertEqual(headers["X-Authorization"], "Bearer my-token")
        self.assertEqual(headers["X-COOKPAD-TV-APP-VERSION"], "261104")
        self.assertIn("com.cookpad.android.cookpad_tv/", headers["User-Agent"])

    def test_invalid_endpoint_url_rejected(self):
        client = _make_client(
            lambda *a: (200, {}, {}),
            cfg=ApiConfig(graphql_url="ftp://invalid.example/graphql", rest_base="not-a-url"),
        )
        with self.assertRaises(ValueError):
            client.fetch_schedule()
        with self.assertRaises(ValueError):
            client.list_live_cameras(18326)

    def test_urllib3_transport_no_proxy_and_proxy_routing(self):
        def make_resp(body_bytes: bytes = b'{"ok": true}'):
            resp = MagicMock()
            resp.status = 200
            resp.headers = {"Content-Type": "application/json"}
            pos = [0]

            def fake_read(n):
                chunk = body_bytes[pos[0] : pos[0] + n]
                pos[0] += len(chunk)
                return chunk

            resp.read.side_effect = fake_read
            return resp

        direct_resp = make_resp()
        direct_pool = MagicMock()
        direct_pool.request.return_value = direct_resp

        proxy_resp = make_resp()
        proxy_pool = MagicMock()
        proxy_pool.request.return_value = proxy_resp

        with (
            patch("recorder.api.urllib3.PoolManager", return_value=direct_pool) as mock_pool,
            patch("recorder.api.urllib3.ProxyManager", return_value=proxy_pool) as mock_proxy,
            patch("recorder.api.urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7890"}),
        ):
            # NO_PROXY=* -> proxy_bypass returns True -> must use direct PoolManager
            with patch("recorder.api.urllib.request.proxy_bypass", return_value=True):
                with Urllib3Transport() as transport:
                    status, payload, _ = transport.request_json(
                        "POST", "https://api.natslive.jp/api/graphql", {"Accept": "application/json"}, b"{}"
                    )
                self.assertEqual(status, 200)
                self.assertEqual(payload, {"ok": True})
                mock_pool.assert_called_once()
                mock_proxy.assert_not_called()
                call_kwargs = direct_pool.request.call_args.kwargs
                self.assertIs(call_kwargs["retries"], False)
                self.assertIs(call_kwargs["redirect"], False)
                self.assertIs(call_kwargs["preload_content"], False)
                direct_resp.release_conn.assert_called_once()

            mock_pool.reset_mock()
            mock_proxy.reset_mock()

            # Not bypassed -> must use ProxyManager
            with (
                patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
                patch.dict(os.environ, {"NO_PROXY": "", "no_proxy": ""}, clear=False),
            ):
                with Urllib3Transport() as transport:
                    status, payload, _ = transport.request_json(
                        "GET", "https://api.natslive.jp/api/v2/episodes/18326", {}
                    )
                self.assertEqual(status, 200)
                mock_proxy.assert_called_once_with("http://127.0.0.1:7890")
                mock_pool.assert_not_called()
                proxy_resp.release_conn.assert_called_once()

    def test_urllib3_transport_proxy_normalization_auth_socks_and_no_proxy_port(self):
        def make_resp(body_bytes: bytes = b'{"ok": true}'):
            resp = MagicMock()
            resp.status = 200
            resp.headers = {}
            pos = [0]

            def fake_read(n):
                chunk = body_bytes[pos[0] : pos[0] + n]
                pos[0] += len(chunk)
                return chunk

            resp.read.side_effect = fake_read
            return resp

        pool = MagicMock()
        pool.request.side_effect = lambda *a, **kw: make_resp()

        # 1. Schemeless proxy normalized to http://
        with (
            patch("recorder.api.urllib3.ProxyManager", return_value=pool) as mock_proxy,
            patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
            patch("recorder.api.urllib.request.getproxies", return_value={"https": "127.0.0.1:7890"}),
            patch.dict(os.environ, {"NO_PROXY": "", "no_proxy": ""}, clear=False),
        ):
            with Urllib3Transport() as transport:
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
            mock_proxy.assert_called_once_with("http://127.0.0.1:7890")

        # 2. Credentialed proxy emits Proxy-Authorization and sanitized URL
        with (
            patch("recorder.api.urllib3.ProxyManager", return_value=pool) as mock_proxy,
            patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
            patch(
                "recorder.api.urllib.request.getproxies",
                return_value={"https": "http://alice:p%40ss@127.0.0.1:7890"},
            ),
            patch.dict(os.environ, {"NO_PROXY": "", "no_proxy": ""}, clear=False),
        ):
            with Urllib3Transport() as transport:
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
            expected_headers = urllib3.make_headers(proxy_basic_auth="alice:p@ss")
            mock_proxy.assert_called_once_with("http://127.0.0.1:7890", proxy_headers=expected_headers)

        # 3. Unsupported socks5:// scheme raises ProxyConfigError immediately with zero retries
        attempts = 0
        with (
            patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
            patch("recorder.api.urllib.request.getproxies", return_value={"https": "socks5://127.0.0.1:1080"}),
            patch.dict(os.environ, {"NO_PROXY": "", "no_proxy": ""}, clear=False),
        ):
            with Urllib3Transport() as transport:
                def counting_transport(method, url, headers, body, timeout):
                    nonlocal attempts
                    attempts += 1
                    return transport.request_json(method, url, headers, body, timeout)

                client = SourceClient(
                    ApiConfig(),
                    json_transport=counting_transport,
                    public_html_transport=lambda u, t, m: (404, ""),
                    retry_policy=RetryPolicy(max_attempts=6, base_s=0.0, factor=1.0, cap_s=0.0),
                )
                with self.assertRaisesRegex(ProxyConfigError, "UNSUPPORTED_PROXY_SCHEME"):
                    client.fetch_schedule()
                self.assertEqual(attempts, 1)

        # 4. NO_PROXY=host:port matches exact port
        direct_pool = MagicMock()
        direct_pool.request.side_effect = lambda *a, **kw: make_resp()
        proxy_pool = MagicMock()
        proxy_pool.request.side_effect = lambda *a, **kw: make_resp()
        with (
            patch("recorder.api.urllib3.PoolManager", return_value=direct_pool) as mock_pool,
            patch("recorder.api.urllib3.ProxyManager", return_value=proxy_pool) as mock_proxy,
            patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
            patch("recorder.api.urllib.request.getproxies", return_value={"https": "http://127.0.0.1:7890"}),
            patch.dict(os.environ, {"NO_PROXY": "api.natslive.jp:443"}, clear=False),
        ):
            with Urllib3Transport() as transport:
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
                transport.request_json("GET", "https://api.natslive.jp:8443/api/v2/test", {})
            mock_pool.assert_called_once()
            mock_proxy.assert_called_once_with("http://127.0.0.1:7890")

    def test_urllib3_transport_thread_safe_close_and_json_size_limit(self):
        created_pools = []

        def make_pool():
            def fake_request(*a, **kw):
                resp = MagicMock()
                resp.status = 200
                resp.headers = {}
                resp.read.side_effect = [b'{"ok": true}', b""]
                return resp

            pool = MagicMock()
            pool.request.side_effect = fake_request
            created_pools.append(pool)
            return pool

        barrier = threading.Barrier(6)
        errors: list[BaseException] = []

        with (
            patch("recorder.api.urllib3.PoolManager", side_effect=make_pool),
            patch("recorder.api.urllib.request.proxy_bypass", return_value=True),
        ):
            transport = Urllib3Transport()

            def worker():
                try:
                    barrier.wait()
                    transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(errors, [])
            self.assertEqual(len(created_pools), 1)

            # After close(), transport must refuse to rebuild pools
            transport.close()
            with self.assertRaisesRegex(RuntimeError, "TRANSPORT_CLOSED"):
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
            with self.assertRaisesRegex(RuntimeError, "TRANSPORT_CLOSED"):
                transport.fetch_public_html("https://natslive.jp/episodes/18326")
            self.assertEqual(len(created_pools), 1)

        # request_json enforces MAX_JSON_BYTES and closes dirty connection
        big_resp = MagicMock()
        big_resp.status = 200
        big_resp.headers = {}
        big_resp.read.side_effect = [b"x" * (MAX_JSON_BYTES + 1)]
        big_pool = MagicMock()
        big_pool.request.return_value = big_resp
        with (
            patch("recorder.api.urllib3.PoolManager", return_value=big_pool),
            patch("recorder.api.urllib.request.proxy_bypass", return_value=True),
        ):
            with Urllib3Transport() as transport:
                with self.assertRaisesRegex(ValueError, "RESPONSE_TOO_LARGE"):
                    transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
            big_resp.close.assert_called_once()
            big_resp.release_conn.assert_not_called()

    def test_urllib3_transport_public_html_truncation_closes_conn_loopback(self):
        large_body = (b"A" * 64) + b"TAIL_MARKER"
        small_body = b"<html>ok-second</html>"
        req_count = [0]

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                req_count[0] += 1
                body = large_body if req_count[0] == 1 else small_body
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with (
                patch("recorder.api.urllib.request.proxy_bypass", return_value=True),
                Urllib3Transport() as transport,
            ):
                status1, html1 = transport.fetch_public_html(
                    f"http://127.0.0.1:{port}/episodes/1", max_bytes=32
                )
                self.assertEqual(status1, 200)
                self.assertEqual(html1, "A" * 32)
                status2, html2 = transport.fetch_public_html(
                    f"http://127.0.0.1:{port}/episodes/2", max_bytes=1024
                )
                self.assertEqual(status2, 200)
                self.assertEqual(html2, "<html>ok-second</html>")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_urllib3_transport_public_html_bounded_no_redirect_no_credentials(self):
        stream = b"<html><body>ok</body></html>"
        pos = 0

        def fake_read(n):
            nonlocal pos
            chunk = stream[pos : pos + n]
            pos += len(chunk)
            return chunk

        resp = MagicMock()
        resp.status = 200
        resp.read.side_effect = fake_read
        pool = MagicMock()
        pool.request.return_value = resp

        with (
            patch("recorder.api.urllib3.PoolManager", return_value=pool),
            patch("recorder.api.urllib.request.proxy_bypass", return_value=True),
        ):
            with Urllib3Transport() as transport:
                status, html = transport.fetch_public_html("https://natslive.jp/episodes/18326", max_bytes=12)
            self.assertEqual(status, 200)
            self.assertEqual(len(html.encode("utf-8")), 12)
            call_kwargs = pool.request.call_args.kwargs
            self.assertEqual(call_kwargs["headers"], {})
            self.assertIs(call_kwargs["retries"], False)
            self.assertIs(call_kwargs["redirect"], False)
            self.assertIs(call_kwargs["preload_content"], False)
            resp.close.assert_called_once()
            resp.release_conn.assert_not_called()

    def test_urllib3_transport_explicit_proxy_modes_and_dynamic_provider(self):
        def make_resp():
            resp = MagicMock()
            resp.status = 200
            resp.headers = {}
            resp.read.side_effect = [b'{"ok": true}', b""]
            return resp

        direct_pool = MagicMock()
        direct_pool.request.side_effect = lambda *a, **kw: make_resp()
        proxy_pool = MagicMock()
        proxy_pool.request.side_effect = lambda *a, **kw: make_resp()

        cur_proxy = ["none", ""]

        with (
            patch("recorder.api.urllib3.PoolManager", return_value=direct_pool) as mock_pool,
            patch("recorder.api.urllib3.ProxyManager", return_value=proxy_pool) as mock_proxy,
            patch("recorder.api.urllib.request.getproxies", return_value={"https": "http://sys-proxy:8080"}),
            patch("recorder.api.urllib.request.proxy_bypass", return_value=False),
            patch.dict(os.environ, {"NO_PROXY": "*"}, clear=False),
        ):
            with Urllib3Transport(proxy_provider=lambda: (cur_proxy[0], cur_proxy[1])) as transport:
                # 1. mode="none" forces direct connection even when system proxy is set
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
                mock_pool.assert_called_once()
                mock_proxy.assert_not_called()

                # 2. mode="custom" uses explicit proxy EVEN when NO_PROXY=* is active in env
                cur_proxy[0] = "custom"
                cur_proxy[1] = "http://alice:s%40cret@127.0.0.1:7890"
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
                expected_hdrs = urllib3.make_headers(proxy_basic_auth="alice:s@cret")
                mock_proxy.assert_called_once_with("http://127.0.0.1:7890", proxy_headers=expected_hdrs)

                # 3. mode="custom" with socks5 raises ProxyConfigError immediately
                cur_proxy[1] = "socks5://127.0.0.1:1080"
                with self.assertRaisesRegex(ProxyConfigError, "UNSUPPORTED_PROXY_SCHEME"):
                    transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})

                # 4. mode="system" respects NO_PROXY=* -> reuses direct pool
                cur_proxy[0] = "system"
                cur_proxy[1] = ""
                transport.request_json("GET", "https://api.natslive.jp/api/v2/test", {})
                self.assertEqual(mock_pool.call_count, 1)
                self.assertEqual(mock_proxy.call_count, 1)

    def test_credential_default_transport_proxy_modes_and_zero_retry_on_bad_scheme(self):
        from recorder.credential import TokenManager, TokenState, default_transport

        seen_handlers: list[dict[str, str]] = []

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"id_token": "tok"}'

        class _FakeOpener:
            def open(self, req, timeout=15.0):
                return _FakeResp()

        def fake_build_opener(handler):
            seen_handlers.append(dict(handler.proxies))
            return _FakeOpener()

        with patch("recorder.credential.urllib.request.build_opener", side_effect=fake_build_opener):
            st1, body1 = default_transport(
                "https://securetoken.googleapis.com/v1/token",
                {"grant_type": "refresh_token"},
                proxy_mode="none",
            )
            self.assertEqual((st1, body1), (200, {"id_token": "tok"}))
            self.assertEqual(seen_handlers[-1], {})

            st2, body2 = default_transport(
                "https://securetoken.googleapis.com/v1/token",
                {"grant_type": "refresh_token"},
                proxy_mode="custom",
                proxy_url="http://alice:p%40ss@127.0.0.1:7890",
            )
            self.assertEqual((st2, body2), (200, {"id_token": "tok"}))
            self.assertEqual(
                seen_handlers[-1]["https"],
                "http://alice:p%40ss@127.0.0.1:7890",
            )

        # TokenManager must NOT retry ProxyConfigError (0 retries)
        calls = 0

        def bad_proxy_transport(u, f):
            nonlocal calls
            calls += 1
            return default_transport(u, f, proxy_mode="custom", proxy_url="socks5://127.0.0.1:1080")

        tm = TokenManager(
            TokenState(refresh_token="rt", api_key="ak"),
            save_path="unused.json",
            securetoken_url="https://securetoken.googleapis.com/v1/token",
            transport=bad_proxy_transport,
            max_refresh_attempts=5,
            backoff_base_s=0.0,
        )
        with self.assertRaises(ProxyConfigError):
            tm._do_refresh()
        self.assertEqual(calls, 1)

    def test_proxy_url_nfkc_and_port_errors_never_leak_password(self):
        from recorder.util import normalize_proxy_url, redact, redact_error, should_bypass_proxy

        secret = "TopSecretPw123"
        for bad_proxy in (
            f"http://user\uff1a{secret}\uff20127.0.0.1:7890",
            f"http://user:{secret}@127.0.0.1:badport",
        ):
            with self.assertRaises(ProxyConfigError) as ctx:
                normalize_proxy_url(bad_proxy)
            self.assertNotIn(secret, str(ctx.exception))
            self.assertNotIn(secret, redact_error(ctx.exception))

        # Fallback redaction also scrubs unicode-separator and numeric-IP bare netlocs
        leaked = f"netloc 'user\uff1a{secret}\uff20127.0.0.1:7890' invalid and user:{secret}@127.0.0.1:7890"
        cleaned = redact(leaked)
        self.assertNotIn(secret, cleaned)
        self.assertEqual(redact("alice@example.com"), "alice@example.com")

        # Bare IPv6 NO_PROXY entry matches without port confusion
        with patch.dict(os.environ, {"NO_PROXY": "::1"}, clear=False):
            self.assertTrue(should_bypass_proxy("http://[::1]:8080/x", proxy_bypass_fn=lambda _h: False))

    def test_episode_state_granularity_schedule_lookup_and_terminal_errors(self):
        gid_avail = episode_gid(41001)
        gid_conv = episode_gid(41002)
        gid_gold = episode_gid(41003)
        gid_unavail = episode_gid(41004)
        gid_cancel = episode_gid(41005)
        gid_plan = episode_gid(41006)
        viewer_gold = [False]

        def fake_json(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName") or ""
            variables = payload.get("variables") or {}
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": {"gold": viewer_gold[0]},
                        "categories": {"edges": [{"node": {"id": "cat-1", "name": "Cat", "sortNo": 1}}]},
                        "onAirEpisodes": {"edges": []},
                        "scheduledEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": gid_cancel,
                                        "title": "取消场次",
                                        "liveStatus": "SCHEDULED",
                                        "isCancelled": True,
                                        "startedAt": "2026-12-31T10:00:00Z",
                                        "endedAt": "2026-12-31T11:00:00Z",
                                        "liveStreamings": [],
                                    }
                                },
                                {
                                    "node": {
                                        "id": gid_plan,
                                        "title": "待定档节目",
                                        "liveStatus": "PLANNING",
                                        "isCancelled": False,
                                        "startedAt": None,
                                        "endedAt": None,
                                        "liveStreamings": [],
                                    }
                                },
                            ]
                        },
                        "endedEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": gid_avail,
                                        "title": "可补录节目",
                                        "liveStatus": "ENDED",
                                        "hasArchive": True,
                                        "startedAt": "2026-12-28T10:00:00Z",
                                        "endedAt": "2026-12-28T11:00:00Z",
                                        "liveStreamings": [],
                                    }
                                },
                                {
                                    "node": {
                                        "id": gid_unavail,
                                        "title": "回放已过期节目",
                                        "liveStatus": "ENDED",
                                        "hasArchive": False,
                                        "startedAt": "2026-12-20T10:00:00Z",
                                        "endedAt": "2026-12-20T11:00:00Z",
                                        "liveStreamings": [],
                                    }
                                },
                            ]
                        },
                        "convertingArchiveEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": gid_conv,
                                        "title": "回放转码中节目",
                                        "liveStatus": "ENDED",
                                        "hasArchive": False,
                                        "startedAt": "2026-12-30T10:00:00Z",
                                        "endedAt": "2026-12-30T11:00:00Z",
                                        "liveStreamings": [],
                                    }
                                }
                            ]
                        },
                    }
                }, {}
            if op == "Category":
                return 200, {
                    "data": {
                        "node": {
                            "id": "cat-1",
                            "convertingArchiveEpisodes": {"edges": []},
                            "freeArchiveEpisodes": {"edges": []},
                            "goldArchiveEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": gid_gold,
                                            "title": "Gold 专属回放",
                                            "liveStatus": "ENDED",
                                            "hasArchive": True,
                                            "requiresGoldSubscription": True,
                                            "startedAt": "2026-12-29T10:00:00Z",
                                            "endedAt": "2026-12-29T11:00:00Z",
                                            "liveStreamings": [],
                                        }
                                    }
                                ]
                            },
                            "scheduledEpisodes": {"edges": []},
                        }
                    }
                }, {}
            if op in ("EpisodeDetail", "ArchiveDetail"):
                req_id = variables.get("episodeId") or variables.get("id")
                nodes = {
                    gid_plan: {
                        "id": gid_plan,
                        "title": "待定档节目",
                        "liveStatus": "PLANNING",
                        "isCancelled": False,
                        "startedAt": None,
                        "endedAt": None,
                        "hasArchive": False,
                        "liveStreamings": [],
                    },
                    gid_unavail: {
                        "id": gid_unavail,
                        "title": "回放已过期节目",
                        "liveStatus": "ENDED",
                        "isCancelled": False,
                        "startedAt": "2026-12-20T10:00:00Z",
                        "endedAt": "2026-12-20T11:00:00Z",
                        "hasArchive": False,
                        "liveStreamings": [],
                    },
                    gid_gold: {
                        "id": gid_gold,
                        "title": "Gold 专属回放",
                        "liveStatus": "ENDED",
                        "isCancelled": False,
                        "startedAt": "2026-12-29T10:00:00Z",
                        "endedAt": "2026-12-29T11:00:00Z",
                        "hasArchive": True,
                        "requiresGoldSubscription": True,
                        "liveStreamings": [],
                    },
                    gid_cancel: {
                        "id": gid_cancel,
                        "title": "取消场次",
                        "liveStatus": "SCHEDULED",
                        "isCancelled": True,
                        "startedAt": "2026-12-31T10:00:00Z",
                        "endedAt": "2026-12-31T11:00:00Z",
                        "hasArchive": False,
                        "liveStreamings": [],
                    },
                }
                return 200, {"data": {"viewer": {"gold": viewer_gold[0]}, "node": nodes[req_id]}}, {}
            return 200, {"data": {}}, {}

        client = _make_client(fake_json)
        eps, _meta = client.fetch_schedule()
        by_eid = {e.eid: e for e in eps}
        self.assertEqual(by_eid["41001"].archive_status, "available")
        self.assertTrue(by_eid["41001"].has_archive)
        self.assertEqual(by_eid["41002"].archive_status, "converting")
        self.assertFalse(by_eid["41002"].has_archive)
        self.assertEqual(by_eid["41003"].archive_status, "gold_required")
        self.assertFalse(by_eid["41003"].has_archive)
        self.assertEqual(by_eid["41004"].archive_status, "unavailable")
        self.assertFalse(by_eid["41004"].has_archive)
        self.assertTrue(by_eid["41005"].is_cancelled)
        self.assertEqual(by_eid["41006"].live_status, "PLANNING")
        self.assertIsNone(by_eid["41006"].start_ts)

        # Gold viewer unlocks goldArchiveEpisodes
        viewer_gold[0] = True
        eps_gold, _ = client.fetch_schedule()
        by_eid_gold = {e.eid: e for e in eps_gold}
        self.assertEqual(by_eid_gold["41003"].archive_status, "available")
        self.assertTrue(by_eid_gold["41003"].has_archive)

        # lookup_episode preserves PLANNING without forging start_ts, and marks unavailable/gold_required
        viewer_gold[0] = False
        plan_info = client.lookup_episode("41006")
        self.assertEqual(plan_info["live_status"], "PLANNING")
        self.assertIsNone(plan_info["episode"].start_ts)
        unavail_info = client.lookup_episode("41004")
        self.assertEqual(unavail_info["archive_status"], "unavailable")
        self.assertFalse(unavail_info["has_archive"])
        gold_info = client.lookup_episode("41003")
        self.assertEqual(gold_info["archive_status"], "gold_required")
        self.assertFalse(gold_info["has_archive"])

        # resolve_live & resolve_archive produce truthful terminal error codes instead of generic NO_CAMERA / ARCHIVE_NOT_READY
        with self.assertRaisesRegex(RuntimeError, "EPISODE_LIVE_ENDED"):
            client.resolve_live("41004", "main")
        with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
            client.resolve_live("41005", "main")
        with self.assertRaisesRegex(RuntimeError, "EPISODE_NOT_STARTED"):
            client.resolve_live("41006", "main")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_UNAVAILABLE"):
            client.resolve_archive("41004", "main")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_MEMBERSHIP_REQUIRED"):
            client.resolve_archive("41003", "main")
        with self.assertRaisesRegex(RuntimeError, "EPISODE_CANCELLED"):
            client.resolve_archive("41005", "main")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_UNAVAILABLE"):
            client.list_archive_cameras("41004")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_MEMBERSHIP_REQUIRED"):
            client.list_archive_cameras("41003")

        # Regression: Category.planningEpisodes ingested, viewer=None fails closed on Gold,
        # and live->cancelled merge across TopPage + Category cancels cleanly.
        gid_cat_plan = episode_gid(41007)
        gid_live_cancel = episode_gid(41008)

        def fake_edge_cases(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            op = payload.get("operationName") or ""
            variables = payload.get("variables") or {}
            if op == "TopPage":
                return 200, {
                    "data": {
                        "viewer": None,
                        "categories": {"edges": [{"node": {"id": "cat-x", "name": "X", "sortNo": 1}}]},
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": gid_live_cancel,
                                        "title": "直播中途取消",
                                        "liveStatus": "ON_AIR",
                                        "startedAt": "2026-12-30T10:00:00Z",
                                        "liveStreamings": [
                                            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/live.m3u8"}
                                        ],
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {"edges": []},
                        "convertingArchiveEpisodes": {"edges": []},
                        "freeArchiveEpisodes": {"edges": []},
                    }
                }, {}
            if op == "Category":
                return 200, {
                    "data": {
                        "node": {
                            "id": "cat-x",
                            "convertingArchiveEpisodes": {"edges": []},
                            "freeArchiveEpisodes": {"edges": []},
                            "goldArchiveEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": gid_gold,
                                            "title": "匿名视角 Gold 回放",
                                            "liveStatus": "ENDED",
                                            "hasArchive": True,
                                            "requiresGoldSubscription": True,
                                            "startedAt": "2026-12-29T10:00:00Z",
                                            "endedAt": "2026-12-29T11:00:00Z",
                                            "liveStreamings": [],
                                        }
                                    }
                                ]
                            },
                            "scheduledEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": gid_live_cancel,
                                            "title": "直播中途取消",
                                            "liveStatus": "SCHEDULED",
                                            "isCancelled": True,
                                            "startedAt": "2026-12-30T10:00:00Z",
                                            "liveStreamings": [],
                                        }
                                    }
                                ]
                            },
                            "planningEpisodes": {
                                "edges": [
                                    {
                                        "node": {
                                            "id": gid_cat_plan,
                                            "title": "分类待定档",
                                            "liveStatus": "PLANNING",
                                            "isCancelled": False,
                                            "startedAt": None,
                                            "startsAt": None,
                                            "liveStreamings": [],
                                        }
                                    }
                                ]
                            },
                        }
                    }
                }, {}
            if op in ("ArchiveDetail", "EpisodeDetail"):
                req_id = variables.get("episodeId") or variables.get("id")
                if req_id == gid_gold:
                    return 200, {
                        "data": {
                            "viewer": None,
                            "node": {
                                "id": gid_gold,
                                "title": "匿名视角 Gold 回放",
                                "liveStatus": "ENDED",
                                "hasArchive": True,
                                "requiresGoldSubscription": True,
                                "archiveStreamings": [],
                            },
                        }
                    }, {}
            return 200, {"data": {}}, {}

        edge_client = _make_client(fake_edge_cases)
        edge_eps, edge_meta = edge_client.fetch_schedule()
        edge_by_eid = {e.eid: e for e in edge_eps}
        self.assertIn("41007", edge_by_eid)
        self.assertEqual(edge_by_eid["41007"].live_status, "PLANNING")
        self.assertIsNone(edge_by_eid["41007"].start_ts)
        self.assertEqual(edge_by_eid["41003"].archive_status, "gold_required")
        self.assertFalse(edge_by_eid["41003"].has_archive)
        self.assertTrue(edge_by_eid["41008"].is_cancelled)
        self.assertFalse(edge_by_eid["41008"].is_live)
        self.assertNotEqual(edge_by_eid["41008"].live_status, "ON_AIR")
        self.assertEqual(edge_meta["on_air_count"], 0)
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_MEMBERSHIP_REQUIRED"):
            edge_client.resolve_archive("41003", "main")
        with self.assertRaisesRegex(RuntimeError, "ARCHIVE_MEMBERSHIP_REQUIRED"):
            edge_client.list_archive_cameras("41003")

        # Direct cancelled node inside TopPage.onAirEpisodes must NOT enter on_air bucket or inflate on_air_count
        gid_direct_cancel = episode_gid(41009)

        def fake_direct_onair_cancel(method, url, headers, body, timeout):
            payload = json.loads((body or b"{}").decode("utf-8"))
            if payload.get("operationName") == "TopPage":
                return 200, {
                    "data": {
                        "onAirEpisodes": {
                            "edges": [
                                {
                                    "node": {
                                        "id": gid_direct_cancel,
                                        "title": "在播连接直接取消",
                                        "liveStatus": "ON_AIR",
                                        "isCancelled": True,
                                        "startedAt": "2026-12-30T10:00:00Z",
                                        "liveStreamings": [],
                                    }
                                }
                            ]
                        },
                        "scheduledEpisodes": {"edges": []},
                    }
                }, {}
            return 200, {"data": {}}, {}

        direct_eps, direct_meta = _make_client(fake_direct_onair_cancel).fetch_schedule()
        self.assertEqual(len(direct_eps), 1)
        self.assertEqual(direct_eps[0].eid, "41009")
        self.assertFalse(direct_eps[0].is_live)
        self.assertTrue(direct_eps[0].is_cancelled)
        self.assertNotEqual(direct_eps[0].live_status, "ON_AIR")
        self.assertEqual(direct_meta["on_air_count"], 0)


if __name__ == "__main__":
    unittest.main()
