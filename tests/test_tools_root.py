"""Tool root decoupling: NATSLIVE_TOOLS_ROOT override and doctor source report."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from recorder import cli


class ToolsRootTests(unittest.TestCase):
    def test_env_tools_root_resolves_relative_paths_and_doctor_reports_source(self):
        scratch = Path(__file__).resolve().parents[1] / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "streamlink-8.6.3" / "streamlink").mkdir(parents=True)
        (root / "nm3u8dl-0.6.0").mkdir()
        nm = root / "nm3u8dl-0.6.0" / "N_m3u8DL-RE.exe"
        nm.write_bytes(b"fake")
        auth = root / "auth.json"
        auth.write_text("{}")
        cfg = {
            "paths": {"auth_state": str(auth), "media_root": str(root / "media")},
            "supervisor": {"streamlink_pythonpath": "streamlink-8.6.3",
                           "n_m3u8dl_exe": "nm3u8dl-0.6.0/N_m3u8DL-RE.exe"},
        }
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(root)}):
            settings = cli.make_supervisor_cfg(cfg)
            self.assertEqual(Path(settings.streamlink_pythonpath), root / "streamlink-8.6.3")
            self.assertEqual(Path(settings.n_m3u8dl_exe), nm)
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli.cmd_doctor(cfg)
        text = output.getvalue()
        self.assertEqual(code, 0, text)
        self.assertIn(f"tools_root: {root.resolve()} (NATSLIVE_TOOLS_ROOT)", text)
        self.assertIn(str(root.resolve() / "streamlink-8.6.3"), text)
        self.assertIn(str(nm), text)

    def test_absolute_tool_paths_ignore_override_and_default_is_repo_root(self):
        scratch = Path(__file__).resolve().parents[1] / ".scratch"
        scratch.mkdir(exist_ok=True)
        tmp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(tmp.cleanup)
        absolute = Path(tmp.name) / "custom-exe"
        cfg = {"supervisor": {"streamlink_pythonpath": str(Path(tmp.name) / "sl"),
                              "n_m3u8dl_exe": str(absolute)}}
        with patch.dict(os.environ, {"NATSLIVE_TOOLS_ROOT": str(Path(tmp.name) / "other")}):
            settings = cli.make_supervisor_cfg(cfg)
        self.assertEqual(Path(settings.n_m3u8dl_exe), absolute)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NATSLIVE_TOOLS_ROOT", None)
            root, source = cli.tools_root()
        self.assertEqual(root, cli.ROOT)
        self.assertEqual(source, "default:repo_root")


if __name__ == "__main__":
    unittest.main()
