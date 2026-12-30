"""Offline contract tests for the repeatable acceptance harness and watch.html a11y/failure UX."""
from __future__ import annotations

import ast
import json
import marshal
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import run_acceptance as acc  # noqa: E402


class TestWatchHtmlAccessibilityAndResilience(unittest.TestCase):
    def setUp(self) -> None:
        assets = REPO_ROOT / "desktop" / "assets"
        self.html = (assets / "watch.html").read_text(encoding="utf-8")
        self.css = (assets / "watch.css").read_text(encoding="utf-8")
        self.js = (assets / "watch.js").read_text(encoding="utf-8")

    def test_inline_favicon_prevents_403_console_error(self) -> None:
        self.assertIn('<link rel="icon" href="data:,">', self.html)

    def test_externalized_assets_and_strict_csp(self) -> None:
        from desktop import live_watch

        self.assertIn('<link rel="stylesheet" href="assets/watch.css">', self.html)
        self.assertIn('<script src="assets/watch.js" defer></script>', self.html)
        self.assertNotIn("<style>", self.html)
        self.assertNotIn('style="', self.html)
        self.assertNotIn("<script>", self.html)
        self.assertNotIn("unsafe-inline", live_watch._CSP_HEADER)
        self.assertIn("object-src 'none'", live_watch._CSP_HEADER)
        self.assertIn("base-uri 'none'", live_watch._CSP_HEADER)
        self.assertIn("form-action 'none'", live_watch._CSP_HEADER)

    def test_all_sliders_have_aria_labels(self) -> None:
        self.assertIn('id="volA"', self.html)
        self.assertIn('aria-label="镜头 A 音量"', self.html)
        self.assertIn('id="volB"', self.html)
        self.assertIn('aria-label="镜头 B 音量"', self.html)
        self.assertIn('id="scrubber"', self.html)
        self.assertIn('aria-label="直播回看进度"', self.html)

    def test_status_and_disconnect_alert_landmarks_present(self) -> None:
        self.assertIn('id="emptyBanner" role="status" aria-live="polite"', self.html)
        self.assertIn('id="disconnectBanner" role="alert" aria-live="assertive"', self.html)
        self.assertIn("handlePollFailure", self.js)
        self.assertIn("els.slotA.inert = overlayActive", self.js)
        self.assertIn("els.slotB.inert = slotBHidden", self.js)

    def test_disconnected_guards_abort_and_preferred_fallback(self) -> None:
        self.assertIn("if (state.disconnected) return;", self.js)
        self.assertIn("els.selA.disabled = state.disconnected", self.js)
        self.assertIn("AbortController", self.js)
        self.assertIn("if (mySeq !== state.pollSeq) return;", self.js)
        self.assertIn("function pickPreferredStreams()", self.js)

    def test_visibility_pagehide_theme_sync_and_button_space_guard(self) -> None:
        self.assertIn('addEventListener("visibilitychange"', self.js)
        self.assertIn('addEventListener("pagehide"', self.js)
        self.assertIn('addEventListener("pageshow"', self.js)
        self.assertIn("state.pollSeq += 1;", self.js)
        self.assertIn("if (ev.ctrlKey || ev.metaKey || ev.altKey) return;", self.js)
        self.assertIn('["BUTTON", "A"].includes(target.tagName)', self.js)
        self.assertIn("target.isContentEditable", self.js)
        self.assertIn("document.documentElement.dataset.theme = themeParam", self.js)
        self.assertIn('html[data-theme="light"]', self.css)
        self.assertIn('html[data-theme="dark"]', self.css)
        self.assertIn(":focus-visible", self.css)

    def test_live_contract_probe_help_readonly_and_verdicts(self) -> None:
        import hashlib
        from scripts import check_live_contract as probe

        cp = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "scripts" / "check_live_contract.py"), "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)

        with tempfile.TemporaryDirectory(prefix="natslive_probe_unit_") as td:
            data_dir = Path(td)
            self.assertEqual(probe.main(["--data-dir", str(data_dir), "--json"]), 1)

            # Present auth -> strictly read-only on --data-dir (bit-identical, zero lock files created)
            auth_file = data_dir / "auth.json"
            auth_payload = json.dumps({"refresh_token": "rt-demo", "api_key": "ak-demo"}).encode("utf-8")
            auth_file.write_bytes(auth_payload)
            before_sha = hashlib.sha256(auth_file.read_bytes()).hexdigest()

            class _OkClient:
                TOPPAGE_QUERY = probe.SourceClient.TOPPAGE_QUERY
                SCHEDULED_EPISODES_QUERY = probe.SourceClient.SCHEDULED_EPISODES_QUERY

                def __init__(self, cfg=None, tokens=None):
                    self.tokens = tokens

                def _graphql(self, _q, _v, *, return_400_payload=False):
                    return 200, {"data": {"scheduledEpisodes": {"edges": []}}}

                def close(self):
                    pass

            with mock.patch.object(probe, "SourceClient", _OkClient):
                rc_ok = probe.main(["--data-dir", str(data_dir), "--json"])
            self.assertEqual(rc_ok, 0)
            self.assertEqual(hashlib.sha256(auth_file.read_bytes()).hexdigest(), before_sha)
            self.assertEqual([p.name for p in data_dir.iterdir()], ["auth.json"])

            class _RejectClient(_OkClient):
                def _graphql(self, _q, _v, *, return_400_payload=False):
                    return 400, {"errors": [{"message": "operation rejected"}]}

            with mock.patch.object(probe, "SourceClient", _RejectClient):
                rc_400 = probe.main(["--data-dir", str(data_dir), "--json"])
            self.assertEqual(rc_400, 2)
            self.assertEqual([p.name for p in data_dir.iterdir()], ["auth.json"])

    def test_no_v1_jargon_in_empty_banner(self) -> None:
        self.assertNotIn("phase=live", self.html)
        self.assertNotIn("查看录制素材", self.html)
        self.assertIn("成片库", self.html)


class TestAcceptanceHarnessContract(unittest.TestCase):
    def test_no_assert_statements_in_acceptance_runner(self) -> None:
        src = (REPO_ROOT / "scripts" / "run_acceptance.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="scripts/run_acceptance.py")
        asserts = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Assert)]
        self.assertEqual(asserts, [], f"Found ast.Assert lines vulnerable to python -O: {asserts}")

    def test_sanitize_evidence_redacts_tokens_secrets_and_user_paths(self) -> None:
        raw = (
            "GET http://127.0.0.1:51234/ZdJ8b4pvBTqibUqsuqpxUloGaSAXLm6G/streams.json "
            "rel=/ZdJ8b4pvBTqibUqsuqpxUloGaSAXLm6G/streams.json "
            "proxy=http://alice:TopSecret99@proxy.example.com:8080 tok=EPHEMERAL_TOK_123 "
            r"win=C:\Users\alice_dev\AppData\Local\Temp\run1 posix=/Users/bob_dev/tmp/x"
        )
        cleaned = acc.sanitize_evidence_text(raw, ("EPHEMERAL_TOK_123",))
        self.assertNotIn("ZdJ8b4pvBTqibUqsuqpxUloGaSAXLm6G", cleaned)
        self.assertNotIn("TopSecret99", cleaned)
        self.assertNotIn("EPHEMERAL_TOK_123", cleaned)
        self.assertNotIn("alice_dev", cleaned)
        self.assertNotIn("bob_dev", cleaned)
        self.assertIn("/<REDACTED_TOKEN>/streams.json", cleaned)
        self.assertIn("<REDACTED_SECRET>", cleaned)
        self.assertIn("<USER_HOME>", cleaned)

    def test_console_parser_fails_closed_on_unrecognized_output(self) -> None:
        self.assertEqual(acc._parse_console_error_count("Total messages: 0 (Errors: 0, Warnings: 0)"), (0, 0))
        self.assertEqual(acc._parse_console_error_count("Total messages: 2 (Errors: 2, Warnings: 0)"), (2, 0))
        with self.assertRaises(acc.AcceptanceAssertionError):
            acc._parse_console_error_count("Error: browser_console_messages failed")

    def test_rejects_non_empty_out_dir(self) -> None:
        with tempfile.TemporaryDirectory(prefix="natslive_acc_nonempty_") as td:
            out_dir = Path(td)
            (out_dir / "stale_artifact.txt").write_text("old", encoding="utf-8")
            with self.assertRaises(ValueError):
                acc.run_acceptance(out_dir=out_dir, mode="quick", suite="cli")

    def test_rejects_out_dir_inside_repo_root(self) -> None:
        in_repo = REPO_ROOT / "_should_never_be_created_acceptance_out"
        with self.assertRaises(ValueError):
            acc.run_acceptance(out_dir=in_repo, mode="quick", suite="cli")
        self.assertFalse(in_repo.exists())
        with self.assertRaises(ValueError):
            acc.run_acceptance(out_dir=REPO_ROOT, mode="quick", suite="cli")

    def test_git_unavailable_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="natslive_acc_nogit_") as td:
            out_dir = Path(td) / "evidence"
            fake_snap = {"available": False, "head": "", "status_lines": [], "status_sha256": ""}
            with mock.patch.object(acc, "_git_snapshot", return_value=fake_snap):
                report = acc.run_acceptance(out_dir=out_dir, mode="quick", suite="cli")
            self.assertFalse(report["git"]["repo_unchanged"])
            self.assertFalse(report["ok"])

    def test_require_still_enforced_under_python_dash_o(self) -> None:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cp = subprocess.run(
            [
                sys.executable,
                "-B",
                "-O",
                "-c",
                "from scripts.run_acceptance import _require; _require(False, 'boom_under_O')",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(cp.returncode, 0)
        self.assertIn("boom_under_O", cp.stderr)

    def test_quick_cli_suite_produces_redacted_evidence_bundle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="natslive_acc_unit_") as td:
            out_dir = Path(td) / "evidence"
            report = acc.run_acceptance(out_dir=out_dir, mode="quick", suite="cli")
            self.assertTrue(report["ok"], report)
            self.assertTrue(report["git"]["repo_unchanged"])
            self.assertEqual(report["counts"]["fail"], 0)
            self.assertGreaterEqual(report["counts"]["pass"], 2)
            json_path = Path(report["report_json"])
            md_path = Path(report["report_md"])
            self.assertTrue(json_path.is_file())
            self.assertTrue(md_path.is_file())
            raw_json = json_path.read_text(encoding="utf-8")
            parsed = json.loads(raw_json)
            self.assertEqual(parsed["schema"], acc.SCHEMA_VERSION)
            self.assertEqual(parsed["evidence_dir"], "evidence")
            self.assertNotIn("C:\\Users\\", raw_json)
            self.assertIn("cli_doctor_bundle.txt", parsed["artifact_checksums"])
            md_text = md_path.read_text(encoding="utf-8")
            self.assertIn("cli.status_and_doctor_readonly_bundle", md_text)
            self.assertIn("cli.failure_invalid_proxy_zero_leak", md_text)

    def test_win32_live_gate_does_not_false_pass_at_100pct_dpr(self) -> None:
        fake_payload = {
            "platform": "windows",
            "dpr": 1.0,
            "init_wh": [1240, 780],
            "init_frame_wh": [1240, 780],
            "style_ok": True,
            "hittest": {
                "left": 10,
                "top": 12,
                "max_center": 9,
                "max_neighbor_left": 1,
                "max_neighbor_right": 1,
                "max_neighbor_below": 1,
                "settings_btn": 1,
                "caption_empty": 2,
            },
            "resized_wh": [940, 620],
            "saved_normal_wh": [940, 620],
            "persisted_wh": [940, 620],
            "persisted_max": True,
            "restored_wh": [940, 620],
            "relaunch_is_max": True,
            "relaunch_saved_wh": [940, 620],
            "relaunch_restored_wh": [940, 620],
            "dlg_popup_cleared": True,
            "dlg_corner_min_luma": 753,
            "dlg_height": 180,
            "dlg_titlebars": 1,
            "dlg_headers": 0,
        }
        orig_capture = acc._run_cmd_capture

        def _fake_capture(cmd, **kwargs):
            if any("acceptance_win32" in str(part) for part in cmd):
                return 0, json.dumps(fake_payload), ""
            return orig_capture(cmd, **kwargs)

        results: list[acc.ScenarioResult] = []
        with (
            mock.patch.object(acc.sys, "platform", "win32"),
            mock.patch.dict(os.environ, {}, clear=False),
            mock.patch.object(acc, "_run_cmd_capture", side_effect=_fake_capture),
        ):
            orig_qpa = os.environ.pop("QT_QPA_PLATFORM", None)
            try:
                acc._run_desktop_pillar(results)
            finally:
                if orig_qpa is not None:
                    os.environ["QT_QPA_PLATFORM"] = orig_qpa
        live = [r for r in results if r.id == "desktop.win32_frameless_chrome_and_geometry"]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0].status, "SKIP")
        self.assertIn("1.5x DPR", live[0].summary)

    def test_portable_bundle_privacy_gate_catches_leaks_and_passes_clean_bundle(self) -> None:
        from scripts import build_portable as bp

        with tempfile.TemporaryDirectory(prefix="natslive_portable_gate_") as td:
            bundle = Path(td) / "NATSLIVE"
            (bundle / "_internal").mkdir(parents=True, exist_ok=True)
            (bundle / "NATSLIVE.exe").write_bytes(b"MZclean")
            (bundle / "README.md").write_text("Clean documentation only.\n", encoding="utf-8")

            fake_repo = Path(td) / "my_secret_repo_path"
            fake_home = Path(td) / "Users" / "alice_secret_user"

            clean = bp.scan_bundle_for_host_leaks(
                bundle,
                username="alice_secret_user",
                hostname="WORKSTATION-XYZ9",
                repo_root=fake_repo,
                home_dir=fake_home,
            )
            self.assertEqual(clean, [])

            (bundle / ".natslive-data").mkdir()
            (bundle / ".natslive-data" / "auth.json").write_text("{}", encoding="utf-8")
            (bundle / "_internal" / "leak.txt").write_bytes(
                b"user=alice_secret_user " + "WORKSTATION-XYZ9".encode("utf-16le")
            )
            bad_code = compile("x = 1\n", str(fake_repo / "mod.py"), "exec")
            with zipfile.ZipFile(bundle / "_internal" / "base_library.zip", "w") as zf:
                zf.writestr("mod.pyc", b"\x00" * 16 + marshal.dumps(bad_code))

            hits = bp.scan_bundle_for_host_leaks(
                bundle,
                username="alice_secret_user",
                hostname="WORKSTATION-XYZ9",
                repo_root=fake_repo,
                home_dir=fake_home,
            )
            joined = "\n".join(hits)
            self.assertIn("forbidden private directory", joined)
            self.assertIn("host_username", joined)
            self.assertIn("host_name", joined)
            self.assertIn("local_repo_path", joined)
            self.assertNotIn("alice_secret_user", joined)
            self.assertNotIn("WORKSTATION-XYZ9", joined)

    def test_portable_builder_enforces_noupx_and_prunes_non_zh_en_ja_translations(self) -> None:
        from scripts import build_portable as bp

        src = (REPO_ROOT / "scripts" / "build_portable.py").read_text(encoding="utf-8")
        self.assertIn('"--noupx"', src)

        with tempfile.TemporaryDirectory(prefix="natslive_qt_tr_") as td:
            bundle = Path(td) / "NATSLIVE"
            tr = bundle / "_internal" / "PySide6" / "translations"
            tr.mkdir(parents=True, exist_ok=True)
            keep = ("qt_zh_CN.qm", "qt_zh_TW.qm", "qt_en.qm", "qt_ja.qm", "qtbase_ja.qm")
            drop = ("qt_de.qm", "qt_fr.qm", "qt_ar.qm", "qtbase_ru.qm", "qt_help_es.qm")
            for name in (*keep, *drop):
                (tr / name).write_bytes(b"qm")

            removed = bp.prune_qt_translations(bundle)
            self.assertEqual(removed, len(drop))
            remaining = sorted(p.name for p in tr.glob("*.qm"))
            self.assertEqual(remaining, sorted(keep))

    def test_portable_builder_prunes_redundant_binaries_and_keeps_core_runtime(self) -> None:
        from scripts import build_portable as bp

        with tempfile.TemporaryDirectory(prefix="natslive_bin_prune_") as td:
            bundle = Path(td) / "NATSLIVE"
            internal = bundle / "_internal"
            keep_rels = (
                "libcrypto-3.dll",
                "libssl-3.dll",
                "PySide6/MSVCP140.dll",
                "PySide6/plugins/platforms/qwindows.dll",
                "PySide6/plugins/platforms/qoffscreen.dll",
                "PySide6/plugins/styles/qmodernwindowsstyle.dll",
                "PySide6/plugins/imageformats/qsvg.dll",
                "PySide6/plugins/imageformats/qico.dll",
                "PySide6/plugins/iconengines/qsvgicon.dll",
                "PySide6/plugins/tls/qschannelbackend.dll",
            )
            drop_rels = (
                "PySide6/opengl32sw.dll",
                "libcrypto-3-x64.dll",
                "libssl-3-x64.dll",
                "PySide6/plugins/tls/qopensslbackend.dll",
                "PySide6/plugins/platforms/qdirect2d.dll",
                "PySide6/plugins/platforms/qminimal.dll",
                "PySide6/plugins/generic/qtuiotouchplugin.dll",
                "PySide6/plugins/imageformats/qtiff.dll",
                "PySide6/plugins/imageformats/qjpeg.dll",
                "PySide6/plugins/imageformats/qwebp.dll",
            )
            for rel in (*keep_rels, *drop_rels):
                p = internal / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"MZ")

            removed = bp.prune_redundant_binaries(bundle)
            self.assertEqual(removed, len(drop_rels))
            for rel in drop_rels:
                self.assertFalse((internal / rel).exists(), rel)
            for rel in keep_rels:
                self.assertTrue((internal / rel).is_file(), rel)
            self.assertFalse((internal / "PySide6" / "plugins" / "generic").exists())


if __name__ == "__main__":
    unittest.main()
