"""核实 Codex API key / 无登录用户：假会话、假 key，不扫描真实账号或调用网络。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import codex  # noqa: E402
from providers.common import FileCache, History  # noqa: E402


class CodexApiKey(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-codex-api-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "codex"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        self.data = self.root / "data"
        self.data.mkdir()
        self.options = {"live": True, "others": False}
        self.c = codex.CodexCollector(str(self.sessions), FileCache(str(self.data / "cache.json")),
                                       History(str(self.data / "history.json")), str(self.data), lambda: self.options)
        self.fetch = patch.object(codex, "fetch_usage", side_effect=AssertionError("没有订阅令牌时不应请求额度"))
        self.fetch_mock = self.fetch.start()
        self.addCleanup(self.fetch.stop)
        self.discover = patch.object(codex, "candidate_files", side_effect=AssertionError("不应扫描真实切号工具"))
        self.discover.start()
        self.addCleanup(self.discover.stop)

    def logs(self):
        rows = []
        for inp, cached, out in ((10, 3, 5), (15, 5, 7)):
            rows.append({"timestamp": datetime.now().astimezone().isoformat(), "type": "event_msg",
                         "payload": {"type": "token_count", "info": {"total_token_usage": {
                             "input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
                             "total_tokens": inp + out}}}})
        (self.sessions / "rollout-test.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    def assert_no_limits(self):
        st = self.c.scan()
        self.c.poll()
        self.fetch_mock.assert_not_called()
        self.assertTrue(st["ok"])
        self.assertEqual((st["today"], st["total"]), (22, 22))
        self.assertEqual(self.c.history.totals("codex", "fresh"), (17, 17))
        for field in ("five_hour", "weekly", "error", "account"):
            self.assertIsNone(self.c.state[field])
        self.assertEqual(self.c.state["accounts"], [])
        self.assertTrue(self.c.state["logs_only"])
        self.assertEqual(len(st["week"]), 7)
        json.dumps(self.c.state, allow_nan=False)

    def test_logs_without_auth_work_with_live_query_enabled(self):
        self.logs()
        self.assertEqual(codex.detect(str(self.sessions))["status"], "ok")
        self.assert_no_limits()

    def test_api_key_auth_is_ignored_by_subscription_queries_and_not_modified(self):
        self.logs()
        auth = self.home / "auth.json"
        auth.write_text(json.dumps({"auth_mode": "apikey", "OPENAI_API_KEY": "fake-key-for-tests"}), encoding="utf-8")
        before = auth.read_bytes()
        self.assertIsNone(codex.identity(json.loads(before)))
        self.assert_no_limits()
        self.assertEqual(auth.read_bytes(), before)

    def test_logs_work_with_live_query_disabled(self):
        self.logs()
        self.options["live"] = False
        self.assert_no_limits()

    @unittest.skipUnless(sys.platform == "win32", "托盘模块使用 Win32")
    def test_tray_keeps_existing_no_data_appearance(self):
        import tray

        self.logs()
        state = {"codex": self.c.scan(), "claude": {"logs_only": True, "five_hour": None, "weekly": None}}
        for key in ("claude", "codex"):
            for language in ("zh", "en"):
                spec = tray.quota_item(key, state, tray.T[language])
                self.assertIsNone(spec["pct"])
                self.assertEqual(spec["lv"], "")
                self.assertIn(tray.T[language]["no_data"], spec["tip"])


if __name__ == "__main__":
    unittest.main()
