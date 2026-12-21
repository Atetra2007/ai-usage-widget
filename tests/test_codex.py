"""核实 Codex API key / 无登录用户、手动重置额度：假会话、假 key，不扫描真实账号或调用网络。"""
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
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


def fake_jwt(payload):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(payload) + ".sig"


class CodexManualReset(unittest.TestCase):
    """手动重置额度（/usage 里兑换重置次数）：旧窗口没到期就结束，新窗口重新计时，新旧窗口时间重叠。
    假令牌、假日志、假接口，不碰真实账号也不联网。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-codex-reset-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.home = root / "codex"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        data = root / "data"
        data.mkdir()
        self.options = {"live": True, "others": False, "poll": 180}
        self.c = codex.CodexCollector(str(self.sessions), FileCache(str(data / "cache.json")),
                                       History(str(data / "history.json")), str(data), lambda: self.options)
        self.t = time.time()
        self.clock = [self.t]  # 小组件内部的时钟：测试里手动往前拨，模拟后台每隔一段时间查一次
        clock = patch.object(codex, "now", side_effect=lambda: self.clock[0])
        clock.start()
        self.addCleanup(clock.stop)
        self.api = {}  # account_id -> (5h 用量, 5h 重置时间, 周用量, 周重置时间)
        fetch = patch.object(codex, "fetch_usage", side_effect=lambda ident, timeout=10: self.usage(ident))
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        self.old = (87, self.t + 2 * 3600, 92, self.t + 3 * 86400)              # 重置前：5h 还剩 2 小时，周额度还剩 3 天
        self.r5, self.rw = self.t + 5 * 3600 - 300, self.t + 7 * 86400 - 300   # 重置后的新窗口，5 分钟前开始计时

    def login(self, acct, email):
        tok = fake_jwt({codex.AUTH_CLAIM: {"chatgpt_account_id": acct, "chatgpt_plan_type": "team"},
                        codex.PROFILE_CLAIM: {"email": email}, "exp": int(self.t) + 86400})
        auth = self.home / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": tok, "account_id": acct}}), encoding="utf-8")
        os.utime(auth, (self.t - 86400, self.t - 86400))
        return f"{acct}/{email}"

    def usage(self, ident):
        u5, r5, uw, rw = self.api[ident["account_id"]]
        return {"plan_type": "team", "rate_limit": {
            "primary_window": {"used_percent": u5, "limit_window_seconds": 18000, "reset_at": int(r5)},
            "secondary_window": {"used_percent": uw, "limit_window_seconds": 604800, "reset_at": int(rw)}}}

    def log(self, start, *snaps):
        """写一个会话日志：start = 会话开始时间，snaps = (时间, 5h 用量, 5h 重置, 周用量, 周重置)。"""
        iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).isoformat()  # noqa: E731
        rows = [{"timestamp": iso(start), "type": "session_meta", "payload": {}}]
        for ts, u5, r5, uw, rw in snaps:
            rows.append({"timestamp": iso(ts), "type": "event_msg", "payload": {"type": "token_count", "info": None,
                         "rate_limits": {"limit_id": "codex", "plan_type": "team",
                                         "primary": {"used_percent": u5, "window_minutes": 300, "resets_at": int(r5)},
                                         "secondary": {"used_percent": uw, "window_minutes": 10080,
                                                       "resets_at": int(rw)}}}})
        (self.sessions / "rollout-test.jsonl").write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")

    def test_reset_without_switch_asks_api_instead_of_freezing(self):
        t, old = self.t, self.old
        self.login("acct-a", "a@example.com")
        self.api["acct-a"] = old
        self.log(t - 3000, (t - 600, *old))
        self.c.scan()
        self.c.poll()
        self.assertEqual((self.c.state["five_hour"]["used"], self.fetch.call_count), (87, 1))

        # 重置后用了一会儿：日志里已经是新窗口，接口离下次定时查询还早
        self.clock[0] = t + 120
        self.api["acct-a"] = (6, self.r5, 1, self.rw)
        self.log(t - 3000, (t - 600, *old), (t + 60, 6, self.r5, 1, self.rw))
        self.c.poll()
        self.assertEqual(self.fetch.call_count, 1)  # 平时不会多查
        self.c.scan()
        self.c.poll()
        self.assertEqual(self.fetch.call_count, 2)  # 日志跟这个号对不上：马上请接口确认，不用等 3 分钟
        self.assertEqual((self.c.state["five_hour"]["used"], self.c.state["weekly"]["used"]), (6, 1))

        # 接口确认之后，日志又能马上跟上；重置前的旧快照不会变成一个“其他账号”
        self.clock[0] = t + 180
        self.log(t - 3000, (t - 600, *old), (t + 60, 6, self.r5, 1, self.rw), (t + 150, 9, self.r5, 2, self.rw))
        st = self.c.scan()
        self.assertEqual((st["five_hour"]["used"], st["weekly"]["used"]), (9, 2))
        self.assertEqual([e["anon"] for e in st["accounts"]], [False])
        self.assertEqual(self.fetch.call_count, 2)

    def test_reset_account_usage_not_given_to_account_session_started_with(self):
        t, old = self.t, self.old
        a = self.login("acct-a", "a@example.com")
        b = "acct-b/b@example.com"
        st = self.c.store
        st.d["switches"] = [[t - 7200, b], [t - 60, a]]  # 会话在 B 下开的，途中切到 A
        st.acc(b)
        st.update(b, t - 4000, {"five_hour": {"used": 100, "resets_at": t - 600, "mins": 300},
                                "weekly": {"used": 31, "resets_at": t - 3600, "mins": 10080}}, "api")
        self.api["acct-a"] = old
        self.c.scan()
        self.c.poll()

        self.clock[0] = t + 120
        self.api["acct-a"] = (5, self.r5, 1, self.rw)
        self.log(t - 3000, (t + 60, 5, self.r5, 1, self.rw))
        self.c.scan()
        self.assertEqual(st.accs[b]["snap"]["src"], "api")  # 没有把 A 的用量记到 B 头上
        self.assertEqual(st.accs[b]["snap"]["w"]["five_hour"]["used"], 100)
        self.c.poll()
        self.assertEqual(self.fetch.call_count, 2)
        state = self.c.scan()
        self.assertEqual((state["five_hour"]["used"], state["weekly"]["used"]), (5, 1))
        self.assertEqual(st.accs[b]["snap"]["w"]["five_hour"]["used"], 100)


if __name__ == "__main__":
    unittest.main()
