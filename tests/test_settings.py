"""首次勾选、新来源和旧设置兼容性：用临时目录隔离全部数据来源。"""
import importlib
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import paths  # noqa: E402
import settings  # noqa: E402


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-setup-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.home = self.root / "claude"
        self.codex = self.root / "codex"
        for p in (patch.dict(os.environ, {"AIW_DATA": str(self.data), "CLAUDE_CONFIG_DIR": str(self.home),
                                          "CODEX_HOME": str(self.codex), "APPDATA": str(self.root / "appdata")}),
                  patch.object(paths, "ROOT", str(self.root)),
                  patch.object(settings, "detect_local", return_value={"status": "missing", "sources": []}),
                  patch.object(settings.P_gpu, "detect", return_value={"status": "missing"}),
                  patch.object(settings.P_antigravity, "detect", return_value={"status": "missing"})):
            p.start()
            self.addCleanup(p.stop)

    def claude_log(self):
        p = self.home / "projects" / "x" / "y.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text("{}\n", encoding="utf-8")

    def main_module(self):
        # 只导入类定义，不运行 main()，也不创建采集器或窗口。
        with patch.object(paths, "data_dir", return_value=str(self.data)):
            return importlib.import_module("main")

    def test_no_sources_checked_when_nothing_found(self):
        st = settings.Settings(str(self.data))
        self.assertTrue(st.first_run)
        self.assertFalse(any(st.get("sources").values()))
        self.assertEqual(st.get("seen"), [])

    def test_logs_only_is_checked_and_seen_on_first_run(self):
        self.claude_log()
        st = settings.Settings(str(self.data))
        self.assertTrue(st.first_run)
        self.assertEqual(st.get("sources"), {"claude": True, "codex": False, "antigravity": False, "local": False, "gpu": False})
        self.assertEqual(st.get("seen"), ["claude"])
        self.assertFalse(settings.Settings(str(self.data)).first_run)

    def test_subscription_claude_and_codex_are_still_checked(self):
        self.home.mkdir()
        (self.home / ".credentials.json").write_text("{}", encoding="utf-8")
        sessions = self.codex / "sessions" / "date"
        sessions.mkdir(parents=True)
        (sessions / "rollout-test.jsonl").write_text("{}\n", encoding="utf-8")
        st = settings.Settings(str(self.data))
        self.assertEqual(st.get("sources"), {"claude": True, "codex": True, "antigravity": False, "local": False, "gpu": False})

    def test_antigravity_is_checked_when_installed(self):
        with patch.object(settings.P_antigravity, "detect", return_value={"status": "ok", "running": False}):
            st = settings.Settings(str(self.data))
        self.assertTrue(st.get("sources")["antigravity"])
        self.assertEqual(st.get("seen"), ["antigravity"])

    def test_existing_choices_are_not_changed_or_redetected(self):
        self.claude_log()
        original = {"sources": {"claude": False, "codex": True, "local": False, "gpu": False},
                    "seen": [], "lang": "en", "style": "frost", "mode": "pill", "codex_live": False}
        path = self.data / "settings.json"
        path.write_text(json.dumps(original), encoding="utf-8")
        before = path.read_bytes()
        with patch.object(settings, "detect_all", side_effect=AssertionError("旧设置不应重新勾选")):
            st = settings.Settings(str(self.data))
        self.assertFalse(st.first_run)
        for key, value in original.items():
            self.assertEqual(st.get(key), value)
        self.assertEqual(path.read_bytes(), before)

    def test_logs_only_gets_new_badge_until_seen(self):
        main = self.main_module()
        st = settings.Settings(str(self.data))
        engine = main.Engine.__new__(main.Engine)
        engine.st = st
        engine._make_local = Mock()
        engine.detect = {"claude": {"status": "logs_only"}}
        engine.lock = threading.Lock()
        engine.claude = Mock()
        engine.claude_login = Mock()
        engine._fast()
        self.assertEqual(engine.state["new"], ["claude"])
        st.update({"seen": ["claude"]})
        engine._fast()
        self.assertEqual(engine.state["new"], [])

    def test_finishing_setup_marks_logs_only_seen(self):
        main = self.main_module()
        st = settings.Settings(str(self.data))
        engine = SimpleNamespace(detect={"claude": {"status": "logs_only"}, "codex": {"status": "missing"}})
        with patch.object(main, "SETTINGS", st), patch.object(main, "ENGINE", engine):
            main.Api().finish_setup()
        self.assertFalse(st.first_run)
        self.assertEqual(st.get("seen"), ["claude"])
        self.assertFalse(st.get("sources")["claude"])


if __name__ == "__main__":
    unittest.main()
