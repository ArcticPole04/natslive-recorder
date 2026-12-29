"""Offline unit tests for M1 metadata parsing, series naming, and V2 auth facade."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from recorder.auth import AuthManager
from recorder.metadata import (
    EpisodeMeta,
    PublicPageMeta,
    _normalize_program_id,
    episode_gid,
    extract_program_fields,
    extract_public_episode_html,
    merge_episode_meta,
    normalize_cameras,
    numeric_episode,
    parse_episode_ref,
    parse_iso_epoch,
)
from recorder.naming import (
    DEFAULT_UNCLASSIFIED_SERIES,
    build_series_output_path,
    camera_filename_tag,
    normalize_series_folder,
)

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

SAMPLE_18304_HTML = """<!doctype html>
<html lang="ja">
<head>
  <title>SHOW-WA&amp;MATSURI「#22 白味噌ノクターングラタン」ムーンライト青山通り | ライブ配信型ファンメディアNATSLIVE</title>
</head>
<body>
  <h1 class="text-xl font-bold">#22 白味噌ノクターングラタン</h1>
  <a href="/programs/10562">
    <div class="flex items-center gap-2">
      <div class="w-[50px] h-[50px]"><img src="/icon2.png" alt="" /></div>
      <div>
        <div class="font-bold text-md">SHOW-WA&amp;MATSURI</div>
        <div class="font-medium text-sm">ムーンライト青山通り</div>
      </div>
    </div>
    <div class="text-sm mt-2 text-justify">
      SHOW-WAメンバーとMATSURIメンバーが月明かりの下で料理をお届けします。
    </div>
  </a>
</body>
</html>
"""

SAMPLE_18350_HTML = """<!doctype html>
<html lang="ja">
<head>
  <title>中村舞「#3 coming soon」まいはぴキッチン | ライブ配信型ファンメディアNATSLIVE</title>
</head>
<body>
  <h1 class="text-xl font-bold">#3 coming soon</h1>
  <a href="/programs/10601">
    <div class="flex items-center gap-2">
      <div class="w-[50px] h-[50px]"><img src="/icon3.png" alt="" /></div>
      <div>
        <div class="font-bold text-md">中村舞</div>
        <div class="font-medium text-sm">まいはぴキッチン</div>
      </div>
    </div>
    <div class="text-sm mt-2 text-justify">
      中村舞のクッキング配信。
    </div>
  </a>
</body>
</html>
"""


def _make_fake_jwt(exp: int, iat: int | None = None) -> str:
    iat_val = iat if iat is not None else exp - 3600
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').rstrip(b"=").decode("ascii")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp, "iat": iat_val}).encode("utf-8"))
        .rstrip(b"=")
        .decode("ascii")
    )
    return f"{header}.{payload}.signature_part"


class MetadataHtmlExtractionTests(unittest.TestCase):
    def test_real_sample_18326(self):
        meta = extract_public_episode_html(SAMPLE_18326_HTML)
        self.assertEqual(meta.program_id, "10513")
        self.assertEqual(meta.cast, "薮島朱音")
        self.assertEqual(meta.series, "ピリッとやぶちゃん飯")
        self.assertEqual(meta.title, "#32 サンラータン煮込みハンバーグ")
        self.assertIn("薮島朱音のレギュラー配信", meta.description)

    def test_real_sample_18304_html_entities(self):
        meta = extract_public_episode_html(SAMPLE_18304_HTML)
        self.assertEqual(meta.program_id, "10562")
        self.assertEqual(meta.cast, "SHOW-WA&MATSURI")
        self.assertEqual(meta.series, "ムーンライト青山通り")
        self.assertEqual(meta.title, "#22 白味噌ノクターングラタン")
        self.assertIn("SHOW-WAメンバーとMATSURIメンバー", meta.description)

    def test_real_sample_18350_coming_soon(self):
        meta = extract_public_episode_html(SAMPLE_18350_HTML)
        self.assertEqual(meta.program_id, "10601")
        self.assertEqual(meta.cast, "中村舞")
        self.assertEqual(meta.series, "まいはぴキッチン")
        self.assertEqual(meta.title, "#3 coming soon")
        self.assertEqual(meta.description, "中村舞のクッキング配信。")

    def test_nested_corner_brackets_in_title(self):
        html = """<html><head>
        <title>出演者A「#10 特集「夏野菜」スペシャル」料理番組X | NATSLIVE</title>
        </head><body></body></html>"""
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.program_id, "")
        self.assertEqual(meta.cast, "出演者A")
        self.assertEqual(meta.title, "#10 特集「夏野菜」スペシャル")
        self.assertEqual(meta.series, "料理番組X")

    def test_title_without_corner_brackets(self):
        html = "<html><head><title>特別生配信イベント｜NATSLIVE</title></head><body></body></html>"
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.program_id, "")
        self.assertEqual(meta.cast, "")
        self.assertEqual(meta.series, "")
        self.assertEqual(meta.title, "特別生配信イベント")

    def test_single_block_program_anchor_disambiguation(self):
        html_series = """<html><head>
        <title>薮島朱音「#1 初回」ピリッとやぶちゃん飯 | NATSLIVE</title>
        </head><body><a href="/programs/10513"><div>ピリッとやぶちゃん飯</div></a></body></html>"""
        m_series = extract_public_episode_html(html_series)
        self.assertEqual(m_series.program_id, "10513")
        self.assertEqual(m_series.series, "ピリッとやぶちゃん飯")
        self.assertEqual(m_series.cast, "薮島朱音")

        html_cast = """<html><head>
        <title>薮島朱音「#1 初回」ピリッとやぶちゃん飯 | NATSLIVE</title>
        </head><body><a href="/programs/10513"><div>薮島朱音</div></a></body></html>"""
        m_cast = extract_public_episode_html(html_cast)
        self.assertEqual(m_cast.program_id, "10513")
        self.assertEqual(m_cast.cast, "薮島朱音")
        self.assertEqual(m_cast.series, "ピリッとやぶちゃん飯")

    def test_next_data_and_json_ld_priority(self):
        next_payload = {
            "props": {
                "pageProps": {
                    "episode": {
                        "title": "#5 JSON優先タイトル",
                        "description": "from next data",
                        "program": {
                            "id": "Program-9999",
                            "name": "NEXTシリーズ",
                            "teacher": {"name": "NEXT出演者"},
                        },
                    }
                }
            }
        }
        html_next = (
            f'<html><head><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
            '<title>Fallback「#5 old」oldSeries | NATSLIVE</title></head><body></body></html>'
        )
        meta_next = extract_public_episode_html(html_next)
        self.assertEqual(meta_next.program_id, "9999")
        self.assertEqual(meta_next.series, "NEXTシリーズ")
        self.assertEqual(meta_next.cast, "NEXT出演者")
        self.assertEqual(meta_next.title, "#5 JSON優先タイトル")
        self.assertEqual(meta_next.description, "from next data")

        ld_payload = {
            "@context": "https://schema.org",
            "@type": "VideoObject",
            "name": "#8 LDタイトル",
            "description": "LD概要",
            "partOfSeries": {"name": "LDシリーズ", "url": "https://natslive.jp/programs/7777"},
            "performer": [{"name": "A"}, {"name": "B"}],
        }
        html_ld = (
            f'<html><head><script type="application/ld+json">{json.dumps(ld_payload)}</script></head><body></body></html>'
        )
        meta_ld = extract_public_episode_html(html_ld)
        self.assertEqual(meta_ld.program_id, "7777")
        self.assertEqual(meta_ld.series, "LDシリーズ")
        self.assertEqual(meta_ld.cast, "A / B")
        self.assertEqual(meta_ld.title, "#8 LDタイトル")
        self.assertEqual(meta_ld.description, "LD概要")

    def test_malformed_json_does_not_crash(self):
        html = (
            '<html><head><script id="__NEXT_DATA__">{not valid json</script>'
            '<script type="application/ld+json">[broken</script>'
            '<title>中村舞「#3 テスト」まいはぴキッチン | NATSLIVE</title></head>'
            '<body><a href="/programs/10601"><div>中村舞</div><div>まいはぴキッチン</div></a></body></html>'
        )
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.program_id, "10601")
        self.assertEqual(meta.cast, "中村舞")
        self.assertEqual(meta.series, "まいはぴキッチン")
        self.assertEqual(meta.title, "#3 テスト")

    def test_json_ld_ignores_organization_and_breadcrumb_list(self):
        ld_graph = {
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "Organization", "name": "NATSLIVE株式会社", "description": "会社概要"},
                {"@type": "BreadcrumbList", "name": "パンくず"},
                {"@type": "WebSite", "name": "NATSLIVEトップ"},
                {
                    "@type": ["VideoObject", "CreativeWork"],
                    "name": "#12 正しいタイトル",
                    "description": "正しい概要",
                    "partOfSeries": {"name": "正しいシリーズ", "url": "https://natslive.jp/programs/10513"},
                    "performer": {"name": "薮島朱音"},
                },
            ],
        }
        html = (
            f'<html><head><script type="application/ld+json">{json.dumps(ld_graph)}</script>'
            '</head><body></body></html>'
        )
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.title, "#12 正しいタイトル")
        self.assertEqual(meta.description, "正しい概要")
        self.assertEqual(meta.series, "正しいシリーズ")
        self.assertEqual(meta.program_id, "10513")
        self.assertEqual(meta.cast, "薮島朱音")

    def test_next_data_skips_related_and_matches_expected_eid(self):
        next_payload = {
            "props": {
                "pageProps": {
                    "related": [
                        {
                            "id": "99999",
                            "title": "関連番組タイトル",
                            "program": {"id": "999", "name": "関連シリーズ", "teacher": {"name": "別人"}},
                        }
                    ],
                    "current": {
                        "id": "18326",
                        "title": "#32 本編タイトル",
                        "description": "本編概要",
                        "program": {"id": "10513", "name": "ピリッとやぶちゃん飯", "teacher": {"name": "薮島朱音"}},
                    },
                }
            }
        }
        html = (
            f'<html><head><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_payload)}</script>'
            '</head><body></body></html>'
        )
        meta_eid = extract_public_episode_html(html, expected_eid="18326")
        self.assertEqual(meta_eid.program_id, "10513")
        self.assertEqual(meta_eid.series, "ピリッとやぶちゃん飯")
        self.assertEqual(meta_eid.cast, "薮島朱音")
        self.assertEqual(meta_eid.title, "#32 本編タイトル")

        # Without expected_eid, must NOT blindly scan related/arbitrary keys
        meta_no_eid = extract_public_episode_html(html)
        self.assertEqual(meta_no_eid.program_id, "")
        self.assertEqual(meta_no_eid.title, "")

    def test_dom_ignores_nav_and_recommended_and_rejects_mismatched_anchor(self):
        html_with_nav_and_rec = """<!doctype html>
        <html><head>
          <title>薮島朱音「#32 サンラータン」ピリッとやぶちゃん飯 | NATSLIVE</title>
        </head><body>
          <nav><a href="/programs/999"><div>別出演者</div><div>別シリーズ</div></a></nav>
          <header><a href="/programs/888"><div>ヘッダー出演者</div><div>ヘッダー番組</div></a></header>
          <h1>#32 サンラータン</h1>
          <a href="/programs/10513">
            <div>薮島朱音</div>
            <div>ピリッとやぶちゃん飯</div>
            <div>本編説明</div>
          </a>
          <h2>エピソード一覧</h2>
          <a href="/programs/777"><div>おすすめ出演者</div><div>おすすめ番組</div></a>
          <footer><a href="/programs/666"><div>フッター</div><div>番組</div></a></footer>
        </body></html>"""
        meta = extract_public_episode_html(html_with_nav_and_rec)
        self.assertEqual(meta.program_id, "10513")
        self.assertEqual(meta.cast, "薮島朱音")
        self.assertEqual(meta.series, "ピリッとやぶちゃん飯")
        self.assertEqual(meta.title, "#32 サンラータン")

        html_conflict = """<!doctype html>
        <html><head>
          <title>薮島朱音「#32 サンラータン」ピリッとやぶちゃん飯 | NATSLIVE</title>
        </head><body>
          <h1>#32 サンラータン</h1>
          <a href="/programs/999">
            <div>無関係なタレント</div>
            <div>無関係な番組</div>
          </a>
        </body></html>"""
        meta_conflict = extract_public_episode_html(html_conflict)
        self.assertEqual(meta_conflict.program_id, "")
        self.assertEqual(meta_conflict.cast, "薮島朱音")
        self.assertEqual(meta_conflict.series, "ピリッとやぶちゃん飯")
        self.assertEqual(meta_conflict.title, "#32 サンラータン")

    def test_verified_dom_overrides_unmatched_json_ld(self):
        ld_payload = {
            "@type": "VideoObject",
            "name": "無関係なLD動画",
            "partOfSeries": {"name": "別LDシリーズ", "url": "https://natslive.jp/programs/999"},
            "performer": {"name": "別LD出演者"},
        }
        html = (
            f'<html><head><script type="application/ld+json">{json.dumps(ld_payload)}</script>'
            '<title>薮島朱音「#32 サンラータン」ピリッとやぶちゃん飯 | NATSLIVE</title></head>'
            '<body><h1>#32 サンラータン</h1>'
            '<a href="/programs/10513"><div>薮島朱音</div><div>ピリッとやぶちゃん飯</div></a>'
            '</body></html>'
        )
        meta = extract_public_episode_html(html, expected_eid="18326")
        self.assertEqual(meta.program_id, "10513")
        self.assertEqual(meta.series, "ピリッとやぶちゃん飯")
        self.assertEqual(meta.cast, "薮島朱音")
        self.assertEqual(meta.title, "#32 サンラータン")

    def test_deeply_nested_json_does_not_raise_recursion_error(self):
        deep_json = ("[" * 500) + "{}" + ("]" * 500)
        html = (
            f'<html><head><script id="__NEXT_DATA__" type="application/json">{deep_json}</script>'
            f'<script type="application/ld+json">{deep_json}</script>'
            '<title>出演者「#1 テスト」シリーズ | NATSLIVE</title></head><body></body></html>'
        )
        meta = extract_public_episode_html(html, expected_eid="18326")
        self.assertEqual(meta.cast, "出演者")
        self.assertEqual(meta.title, "#1 テスト")
        self.assertEqual(meta.series, "シリーズ")

    def test_pipe_inside_corner_brackets_is_preserved(self):
        html = (
            "<html><head>"
            "<title>出演者X「A | B」番組名 | ライブ配信型ファンメディアNATSLIVE</title>"
            "</head><body></body></html>"
        )
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.cast, "出演者X")
        self.assertEqual(meta.title, "A | B")
        self.assertEqual(meta.series, "番組名")

    def test_single_block_anchor_equal_to_cast_is_not_series(self):
        html = (
            "<html><head>"
            "<title>薮島朱音「#1 初回」ピリッとやぶちゃん飯 | NATSLIVE</title>"
            "</head><body>"
            '<a href="/programs/10513"><div>薮島朱音</div></a>'
            "</body></html>"
        )
        meta = extract_public_episode_html(html)
        self.assertEqual(meta.program_id, "10513")
        self.assertEqual(meta.cast, "薮島朱音")
        self.assertEqual(meta.series, "ピリッとやぶちゃん飯")


class MetadataHelpersAndMergeTests(unittest.TestCase):
    def test_extract_program_fields_graphql_and_rest(self):
        b64_pid = base64.b64encode(b"Program-10513").decode("ascii")
        gql_node = {
            "program": {
                "id": b64_pid,
                "name": "ピリッとやぶちゃん飯",
                "teacher": {"name": "薮島朱音"},
            }
        }
        self.assertEqual(
            extract_program_fields(gql_node),
            ("10513", "ピリッとやぶちゃん飯", "薮島朱音"),
        )

        rest_node = {
            "program_id": 10562,
            "program_name": "ムーンライト青山通り",
            "casts": [{"name": "SHOW-WA"}, {"name": "MATSURI"}, "SHOW-WA"],
        }
        self.assertEqual(
            extract_program_fields(rest_node),
            ("10562", "ムーンライト青山通り", "SHOW-WA / MATSURI"),
        )

    def test_normalize_program_id_rejects_injection_strings(self):
        bad_id = "../../x; DROP"
        self.assertEqual(_normalize_program_id(bad_id), "")
        self.assertEqual(extract_program_fields({"program": {"id": bad_id, "name": "S"}}), ("", "S", ""))
        self.assertEqual(extract_program_fields({"program_id": bad_id}), ("", "", ""))

    def test_merge_episode_meta_enriches_without_overwriting_live_facts(self):
        primary = EpisodeMeta(
            eid="18326",
            gid=episode_gid(18326),
            title="サンラータン煮込みハンバーグ",
            series="已有シリーズ",
            start_ts=1_700_000_000,
            end_ts=1_700_003_600,
            is_live=True,
            cameras=("main", "sub"),
            has_archive=False,
        )
        public = PublicPageMeta(
            program_id="10513",
            series="网页シリーズ不应覆盖",
            cast="薮島朱音",
            title="#32 サンラータン煮込みハンバーグ",
            description="简介内容",
        )
        merged = merge_episode_meta(primary, public)
        self.assertEqual(merged.title, "#32 サンラータン煮込みハンバーグ")
        self.assertEqual(merged.series, "已有シリーズ")
        self.assertEqual(merged.program_id, "10513")
        self.assertEqual(merged.cast, "薮島朱音")
        self.assertEqual(merged.description, "简介内容")
        self.assertEqual(merged.is_live, True)
        self.assertEqual(merged.cameras, ("main", "sub"))
        self.assertEqual(merged.start_ts, 1_700_000_000)
        self.assertEqual(merged.end_ts, 1_700_003_600)
        self.assertEqual(merged.has_archive, False)

    def test_merge_episode_meta_replaces_placeholder_title(self):
        primary = EpisodeMeta(eid="18350", gid=episode_gid(18350), title="标题待公布")
        public = PublicPageMeta(title="#3 coming soon", cast="中村舞")
        merged = merge_episode_meta(primary, public)
        self.assertEqual(merged.title, "#3 coming soon")
        self.assertEqual(merged.cast, "中村舞")

    def test_parse_episode_ref_valid_and_invalid(self):
        gid_padded = episode_gid("18326")
        gid_unpadded = gid_padded.rstrip("=")
        self.assertEqual(parse_episode_ref("18326"), ("18326", gid_padded))
        self.assertEqual(parse_episode_ref(gid_padded), ("18326", gid_padded))
        self.assertEqual(parse_episode_ref(gid_unpadded), ("18326", gid_padded))
        self.assertEqual(parse_episode_ref("Episode-18326"), ("18326", gid_padded))
        self.assertEqual(parse_episode_ref("https://natslive.jp/episodes/18326"), ("18326", gid_padded))
        self.assertEqual(parse_episode_ref("https://www.natslive.jp/episodes/18326/"), ("18326", gid_padded))

        invalid_cases = [
            "",
            "0",
            "018326",
            "18326\n",
            "18 326",
            "https://evil.example/episodes/18326",
            "http://natslive.jp/episodes/18326",
            "https://user:pass@natslive.jp/episodes/18326",
            "https://natslive.jp:8443/episodes/18326",
            "https://natslive.jp/episodes/18326/extra",
            "https://natslive。jp/episodes/18326",
        ]
        for bad in invalid_cases:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_episode_ref(bad)

        # Ensure sensitive credentials / query tokens are NEVER echoed in ValueError messages.
        secret_inputs = [
            "https://alice:SUPER_SECRET_PW@natslive.jp/episodes/18326",
            "https://natslive.jp/episodes/badpath?token=SECRET_QUERY_TOKEN_999",
            "http://natslive.jp/episodes/18326?sig=SECRET_SIG_TOKEN_888",
            "https://evil.example/episodes/18326?api_key=SECRET_API_KEY_777",
        ]
        for secret_url in secret_inputs:
            with self.subTest(secret_url=secret_url):
                with self.assertRaises(ValueError) as ctx:
                    parse_episode_ref(secret_url)
                msg = str(ctx.exception)
                for leak in (
                    "SUPER_SECRET_PW",
                    "SECRET_QUERY_TOKEN_999",
                    "SECRET_SIG_TOKEN_888",
                    "SECRET_API_KEY_777",
                    "alice",
                    "badpath",
                ):
                    self.assertNotIn(leak, msg)

        with self.assertRaises(ValueError):
            numeric_episode(True)
        with self.assertRaises(ValueError):
            episode_gid(True)

    def test_normalize_cameras_and_parse_iso_epoch(self):
        items = [
            {"streamingType": "MAIN", "streamingUrl": "https://cdn.example/main.m3u8"},
            {"streaming_type": "sub_cam", "streaming_url": "https://cdn.example/sub.m3u8"},
            {"streamingType": "main", "streamingUrl": "https://cdn.example/dup.m3u8"},
            {"streamingType": "unknown", "streamingUrl": "https://cdn.example/u.m3u8"},
            {"streamingType": "empty", "streamingUrl": "   "},
        ]
        self.assertEqual(normalize_cameras(items), ("main", "sub-cam"))

        self.assertEqual(parse_iso_epoch("2026-01-02T03:04:05Z"), 1767323045)
        self.assertEqual(parse_iso_epoch(1767323045), 1767323045)
        self.assertIsNone(parse_iso_epoch(True))
        self.assertIsNone(parse_iso_epoch(float("nan")))
        self.assertIsNone(parse_iso_epoch(float("inf")))
        self.assertIsNone(parse_iso_epoch(100))
        self.assertIsNone(parse_iso_epoch("2026-01-02T03:04:05"))


class NamingSeriesTests(unittest.TestCase):
    def test_normalize_series_folder_and_camera_tag(self):
        self.assertEqual(normalize_series_folder("ＡＢＣ／Ｄ：Ｅ"), "ABC_D_E")
        self.assertEqual(normalize_series_folder("   ...   "), "")
        self.assertEqual(normalize_series_folder("///"), "")
        self.assertEqual(normalize_series_folder("\u200b"), "")
        self.assertEqual(normalize_series_folder("\u200b\u200c\u200d"), "")
        self.assertEqual(normalize_series_folder("abc\u202edef"), "abcdef")
        self.assertEqual(camera_filename_tag("main"), "主机位")
        self.assertEqual(camera_filename_tag("sub"), "副机位")

    def test_build_series_output_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            ts = 1_767_323_045

            p_single = build_series_output_path(
                root,
                "ピリッとやぶちゃん飯",
                ts,
                "#32 サンラータン煮込みハンバーグ",
                camera="main",
                include_camera_suffix=False,
                container="mp4",
            )
            self.assertEqual(p_single.parent, root / "ピリッとやぶちゃん飯")
            self.assertTrue(p_single.name.endswith("_#32 サンラータン煮込みハンバーグ.mp4"))
            self.assertNotIn("主机位", p_single.name)

            p_main = build_series_output_path(
                root,
                "",
                ts,
                "#1 テスト",
                camera="main",
                include_camera_suffix=True,
                container="ts",
            )
            self.assertEqual(p_main.parent, root / DEFAULT_UNCLASSIFIED_SERIES)
            self.assertTrue(p_main.name.endswith("_主机位.ts"))

            p_sub = build_series_output_path(
                root,
                "番組A",
                ts,
                "#1 テスト",
                camera="sub",
                include_camera_suffix=True,
                container="mp4",
            )
            self.assertTrue(p_sub.name.endswith("_副机位.mp4"))

            # Collision resolution -> _2
            p_sub.parent.mkdir(parents=True, exist_ok=True)
            p_sub.write_bytes(b"data")
            p_sub_2 = build_series_output_path(
                root,
                "番組A",
                ts,
                "#1 テスト",
                camera="sub",
                include_camera_suffix=True,
                container="mp4",
            )
            self.assertTrue(p_sub_2.name.endswith("_副机位_2.mp4"))

            with self.assertRaises(ValueError):
                build_series_output_path(root, "番組A", ts, "bad", container="mkv")

            # Path traversal is neutralized into a safe folder name inside root
            p_safe = build_series_output_path(root, "../../escape", ts, "ep1")
            self.assertTrue(p_safe.resolve().is_relative_to(root.resolve()))

            # Out-of-range start_ts raises ValueError
            with self.assertRaises(ValueError):
                build_series_output_path(root, "番組A", 1e18, "ep_overflow")


class AuthManagerTests(unittest.TestCase):
    @staticmethod
    def _reset_windows_acl(path: Path) -> None:
        if os.name == "nt" and path.exists():
            subprocess.run(
                ["icacls", str(path), "/reset", "/T", "/Q"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                encoding="mbcs",
                errors="replace",
            )

    def test_save_load_refresh_and_acl_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / ".natslive-data"
            try:
                calls: list[dict[str, str]] = []
                now = int(time.time())

                def fake_transport(url: str, form: dict[str, str]) -> tuple[int, dict]:
                    calls.append(dict(form))
                    n = len(calls)
                    return 200, {
                        "id_token": _make_fake_jwt(now + 3600 * n, now),
                        "refresh_token": f"refresh_token_value_{n}_0123456789",
                        "expires_in": "3600",
                    }

                mgr = AuthManager(data_dir=data_dir, transport=fake_transport)
                self.assertFalse(mgr.exists())
                self.assertEqual(mgr.acl_status()["exists"], False)

                state = mgr.save(
                    refresh_token="initial_refresh_token_0123456789",
                    api_key="AIzaSyFakeApiKeyForUnitTest0123456789",
                    verify=True,
                    force=False,
                )
                self.assertTrue(mgr.exists())
                self.assertTrue(state.id_token)
                self.assertEqual(len(calls), 1)

                tok1 = mgr.get_valid_id_token()
                self.assertEqual(tok1, state.id_token)
                self.assertEqual(len(calls), 1)

                tok2 = mgr.force_refresh()
                self.assertNotEqual(tok2, tok1)
                self.assertEqual(len(calls), 2)

                acl = mgr.acl_status()
                self.assertTrue(acl["exists"])
                self.assertFalse(acl["file_broad"], acl)
                self.assertFalse(acl["dir_broad"], acl)
            finally:
                self._reset_windows_acl(data_dir)

    def test_concurrent_load_creates_single_token_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / ".natslive-data"
            mgr = AuthManager(data_dir=data_dir)
            create_count = 0
            count_lock = threading.Lock()
            barrier = threading.Barrier(6)
            results: list[object] = []
            errors: list[BaseException] = []

            def fake_from_file(*args, **kwargs):
                nonlocal create_count
                time.sleep(0.05)
                with count_lock:
                    create_count += 1
                    return object()

            def worker():
                try:
                    barrier.wait()
                    results.append(mgr.load())
                except BaseException as exc:
                    errors.append(exc)

            with mock.patch("recorder.auth.TokenManager.from_file", side_effect=fake_from_file):
                threads = [threading.Thread(target=worker) for _ in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertEqual(create_count, 1)
            self.assertEqual(len(results), 6)
            self.assertTrue(all(r is results[0] for r in results))


if __name__ == "__main__":
    unittest.main()
