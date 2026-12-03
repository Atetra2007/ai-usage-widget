"""Claude 检测和仅日志模式：全部使用临时目录，不读取真实凭证或请求额度接口。"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import claude  # noqa: E402
from providers.common import FileCache, History, today  # noqa: E402


class ClaudeLogs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-claude-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "claude"
        self.data = self.root / "data"
        self.data.mkdir()
        self.env = patch.dict(os.environ, {"APPDATA": str(self.root / "appdata"),
                                           "CLAUDE_CONFIG_DIR": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.network = patch.object(claude.urllib.request, "urlopen", side_effect=AssertionError("测试不应联网"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def log(self, path=None, day=None, message="m1"):
        path = path or self.home / "projects" / "x" / "nested" / "y.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"timestamp": (day or datetime.now().astimezone()).isoformat(), "requestId": message,
               "message": {"id": message, "usage": {"input_tokens": 10, "output_tokens": 5,
                            "cache_creation_input_tokens": 2, "cache_read_input_tokens": 3}}}
        # 流式重复记录应按消息去重，不能把 token 算两遍。
        path.write_text((json.dumps(row) + "\n") * 2, encoding="utf-8")
        return path

    def collector(self):
        return claude.ClaudeCollector(str(self.home), FileCache(str(self.data / "cache.json")),
                                      History(str(self.data / "history.json")), str(self.data))

    def test_missing_and_empty_directory(self):
        self.assertEqual(claude.detect()["status"], "missing")
        self.home.mkdir()
        self.assertEqual(claude.detect()["status"], "no_login")

    def test_nested_project_log_is_detected(self):
        self.log()
        self.assertEqual(claude.detect(), {"status": "logs_only", "path": str(self.home)})

    def test_each_desktop_log_location_is_detected_and_counted(self):
        for name in ("local-agent-mode-sessions", "claude-code-sessions"):
            with self.subTest(name=name), patch.dict(os.environ, {"APPDATA": str(self.root / name)}):
                self.log(self.root / name / "Claude" / name / "session" / "projects" / "x" / "y.jsonl")
                self.assertEqual(claude.detect()["status"], "logs_only")
                c = self.collector()
                c.scan_tokens()
                self.assertEqual(c.build()["today"], 20)
                self.assertEqual(c.log_files, 1)

    def test_unrelated_files_and_jsonl_directory_do_not_count(self):
        self.home.mkdir()
        self.log(self.home / "other" / "usage.jsonl")
        (self.home / "projects" / "directory.jsonl").mkdir(parents=True)
        self.assertEqual(claude.detect()["status"], "no_login")

    def test_credentials_take_priority_without_reading_contents(self):
        self.log()
        (self.home / ".credentials.json").write_text("{}", encoding="utf-8")
        with patch("builtins.open", side_effect=AssertionError("检测只看凭证文件是否存在")):
            self.assertEqual(claude.detect()["status"], "ok")

    def test_tokens_history_and_status_work_without_credentials(self):
        self.log()
        self.log(self.home / "projects" / "x" / "old.jsonl", datetime.now().astimezone() - timedelta(days=1), "m2")
        c = self.collector()
        with patch.object(c, "_fetch_usage") as fetch:
            c.scan_tokens()
            c.poll_usage()
            st = c.build()
        fetch.assert_not_called()
        self.assertTrue(st["ok"])
        self.assertTrue(st["logs_only"])
        self.assertFalse(st["logged_in"])
        self.assertIsNone(st["error"])
        self.assertIsNone(st["five_hour"])
        self.assertIsNone(st["weekly"])
        self.assertIsNone(st["quota_today"])
        self.assertEqual((st["today"], st["total"]), (20, 40))
        self.assertEqual(c.history.totals("claude", "fresh"), (17, 34))
        self.assertEqual(len(st["week"]), 7)
        self.assertEqual(st["week"][-1], [today(), 20])
        self.assertEqual(sum(v for _, v in st["week"]), 40)
        self.assertTrue({"ok", "logged_in", "error", "today", "total", "updated", "five_hour", "weekly",
                         "week", "log_files", "quota_today"}.issubset(st))
        json.dumps(st, allow_nan=False)

    def test_cached_subscription_usage_is_hidden_without_credentials(self):
        self.log()
        cache = {"five_hour": {"utilization": 95, "resets_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()}}
        (self.data / "claude_last_response.json").write_text(json.dumps(cache), encoding="utf-8")
        c = self.collector()
        self.assertIsNotNone(c.usage)
        c.history.add("claude_quota", today(), {"week10": 100})
        c.scan_tokens()
        c.error = "not_logged_in"
        st = c.build()
        self.assertIsNone(st["five_hour"])
        self.assertIsNone(st["weekly"])
        self.assertIsNone(st["quota_today"])
        self.assertIsNone(st["updated"])
        self.assertIsNone(st["error"])
        c.poll_usage()
        self.assertIsNone(c.usage)

    def test_subscription_mode_still_shows_limits(self):
        self.log()
        c = self.collector()
        c.scan_tokens()
        c.poll_usage()
        (self.home / ".credentials.json").write_text("{}", encoding="utf-8")
        response = {"five_hour": {"utilization": 25, "resets_at": (datetime.now().astimezone() + timedelta(hours=1)).isoformat()},
                    "seven_day": {"utilization": 10, "resets_at": (datetime.now().astimezone() + timedelta(days=1)).isoformat()}}
        c.next_poll = 0
        with patch.object(c, "_fetch_usage", return_value=(response, "pro")):
            c.poll_usage()
        st = c.build()
        self.assertFalse(st["logs_only"])
        self.assertTrue(st["logged_in"])
        self.assertEqual(st["five_hour"]["used"], 25)
        self.assertEqual(st["weekly"]["used"], 10)
        self.assertIsNone(st["error"])

    def test_no_logs_keeps_missing_login_state(self):
        c = self.collector()
        c.scan_tokens()
        c.poll_usage()
        self.assertEqual(c.build()["error"], "not_logged_in")
        self.assertFalse(c.build()["logs_only"])


class ClaudeLogin(unittest.TestCase):
    """Claude Code 登录过期：refresh token 到期或被吊销时提示重新 /login，重新登录（文件变了）后马上恢复。不联网。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-claude-login-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "claude"
        self.home.mkdir()
        self.data = self.root / "data"
        self.data.mkdir()
        self.env = patch.dict(os.environ, {"APPDATA": str(self.root / "appdata")})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.calls = []
        self.token_reply = None  # None = 令牌接口不该被调用
        self.net = patch.object(claude.urllib.request, "urlopen", side_effect=self._urlopen)
        self.net.start()
        self.addCleanup(self.net.stop)
        self.c = claude.ClaudeCollector(str(self.home), FileCache(str(self.data / "cache.json")),
                                        History(str(self.data / "history.json")), str(self.data))

    def _urlopen(self, req, timeout=None):
        import io
        import urllib.error
        url = req.full_url
        self.calls.append(url)
        if url == claude.CLAUDE_USAGE_URL:
            return io.BytesIO(json.dumps({"five_hour": {"utilization": 12, "resets_at": None}}).encode())
        r = self.token_reply
        if r is None:
            raise AssertionError("不该去换令牌")
        if isinstance(r, tuple):
            raise urllib.error.HTTPError(url, r[0], "x", {}, io.BytesIO(r[1]))
        return io.BytesIO(json.dumps(r).encode())

    def creds(self, exp_in, rexp_in=None, token="old"):
        import time
        o = {"accessToken": token, "refreshToken": "rt-" + token, "expiresAt": int((time.time() + exp_in) * 1000),
             "subscriptionType": "pro"}
        if rexp_in is not None:
            o["refreshTokenExpiresAt"] = int((time.time() + rexp_in) * 1000)
        p = self.home / ".credentials.json"
        p.write_text(json.dumps({"claudeAiOauth": o}), encoding="utf-8")
        return p

    def poll(self):
        self.c.next_poll = 0
        self.c.poll_usage()
        return self.c.error

    def test_refresh_token_past_deadline(self):
        self.creds(-3600, rexp_in=-60)
        self.assertEqual(self.poll(), "login_expired")
        self.assertEqual(self.calls, [])  # 本地就知道过期了，不联网
        self.assertEqual(self.poll(), "login_expired")
        self.assertEqual(self.calls, [])
        p = self.creds(8 * 3600, rexp_in=30 * 86400, token="new")  # 在命令行重新 /login
        os.utime(p, (os.path.getmtime(p) + 5, os.path.getmtime(p) + 5))
        self.assertIsNone(self.poll())
        self.assertEqual(self.calls, [claude.CLAUDE_USAGE_URL])

    def test_valid_access_token_still_used_after_refresh_deadline(self):
        self.creds(3600, rexp_in=-60)  # 访问令牌还没过期：照常查
        self.assertIsNone(self.poll())

    def test_invalid_grant_means_login_expired(self):
        self.creds(-3600)
        self.token_reply = (400, b'{"error": "invalid_grant", "error_description": "Refresh token not found or invalid"}')
        self.assertEqual(self.poll(), "login_expired")
        self.assertEqual(self.calls, [claude.CLAUDE_TOKEN_URLS[0]])  # 不用再试第二个地址
        self.assertEqual(self.poll(), "login_expired")
        self.assertEqual(len(self.calls), 1)  # 文件没变：不再联网

    def test_other_refresh_errors_unchanged(self):
        self.creds(-3600)
        self.token_reply = (500, b"oops")
        self.assertEqual(self.poll(), "refresh_failed")

    def test_refresh_still_works(self):
        self.creds(-3600, rexp_in=86400)
        self.token_reply = {"access_token": "fresh", "refresh_token": "rt-fresh", "expires_in": 28800}
        self.assertIsNone(self.poll())
        o = json.loads((self.home / ".credentials.json").read_text(encoding="utf-8"))["claudeAiOauth"]
        self.assertEqual(o["accessToken"], "fresh")


if __name__ == "__main__":
    unittest.main()
