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


class CodexForkedSessionDaily(unittest.TestCase):
    """分叉出来的会话：日志第一条的累计数里带着原会话的用量，每日 token 不能再算一遍。
    以前多算进 history.json 的部分一次性减掉。假日志，不碰真实账号也不联网。"""

    # 分叉会话第一条：累计 231.5M（几乎都是原会话的），这次请求自己 200,300（新增 190,300）
    INHERITED, INHERITED_FRESH = 231_500_000 - 200_300, 3_500_000 - 190_300
    TODAY, TODAY_FRESH = 200_300 + 300_700 + 1_200, 190_300 + 10_700 + 1_200

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-codex-fork-")
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.sessions = root / "codex" / "sessions"
        self.sessions.mkdir(parents=True)
        self.data = root / "data"
        self.data.mkdir()
        self.today = datetime.now().strftime("%Y-%m-%d")
        for p in (patch.object(codex, "fetch_usage", side_effect=AssertionError("不应联网")),
                  patch.object(codex, "candidate_files", return_value=[])):
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def ev(ts, kind, payload):
        return {"timestamp": datetime.fromtimestamp(ts).astimezone().isoformat(), "type": kind, "payload": payload}

    @classmethod
    def tc(cls, ts, inp, cached, out, last=None):
        info = {"total_token_usage": {"input_tokens": inp, "cached_input_tokens": cached,
                                      "output_tokens": out, "total_tokens": inp + out}}
        if last:
            li, lc, lo = last
            info["last_token_usage"] = {"input_tokens": li, "cached_input_tokens": lc,
                                        "output_tokens": lo, "total_tokens": li + lo}
        return cls.ev(ts, "event_msg", {"type": "token_count", "info": info})

    def write_logs(self):
        t = time.time() - 2
        fork = [self.ev(t, "session_meta", {"id": "child", "forked_from_id": "parent"}),
                self.tc(t, 231_000_000, 228_000_000, 500_000, last=(200_000, 10_000, 300)),
                self.tc(t + 1, 231_300_000, 228_290_000, 500_700, last=(300_000, 290_000, 700))]
        plain = [self.tc(t, 1_000, 0, 200)]  # 普通会话、没有 last_token_usage：照旧整条算
        for name, rows in (("rollout-fork.jsonl", fork), ("rollout-plain.jsonl", plain)):
            (self.sessions / name).write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    def write_history(self, total, fresh):
        (self.data / "history.json").write_text(
            json.dumps({"codex": {self.today: {"total": total, "fresh": fresh}}}), encoding="utf-8")

    def scan(self):
        history = History(str(self.data / "history.json"))
        c = codex.CodexCollector(str(self.sessions), FileCache(str(self.data / "cache.json")), history,
                                 str(self.data), lambda: {"live": False, "others": False})
        c.scan()
        return history

    def test_forked_session_counts_only_its_own_usage(self):
        self.write_logs()
        h = self.scan()
        self.assertEqual(h.totals("codex"), (self.TODAY, self.TODAY))
        self.assertEqual(h.totals("codex", "fresh"), (self.TODAY_FRESH, self.TODAY_FRESH))

    def test_inflated_history_corrected_once_and_deleted_log_usage_kept(self):
        self.write_logs()
        gone = 10_000_000  # 日志已经删掉的会话的用量，只存在 history.json 里，不能丢
        self.write_history(gone + self.TODAY + self.INHERITED, 500 + self.TODAY_FRESH + self.INHERITED_FRESH)
        self.assertEqual(self.scan().day("codex"), {"total": gone + self.TODAY, "fresh": 500 + self.TODAY_FRESH})
        saved = json.loads((self.data / "history.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["_fixes"], ["codex_fork_v1"])
        # 再扫一次（重启后重新解析）：已经修过，不会再减
        self.assertEqual(self.scan().day("codex"), {"total": gone + self.TODAY, "fresh": 500 + self.TODAY_FRESH})

    def test_history_without_inflation_is_not_reduced(self):
        self.write_logs()
        self.write_history(100_000, 50_000)  # 当时没扫到分叉会话：存的值比要减的量还小，不减，按日志补齐
        self.assertEqual(self.scan().day("codex"), {"total": self.TODAY, "fresh": self.TODAY_FRESH})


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


class CodexQuotaEstimate(unittest.TestCase):
    """Codex 5h / 周满额估算（token 与折合美元）：临时目录、假会话、假令牌，不碰真实账号也不联网。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-codex-est-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "codex"
        self.sessions = self.home / "sessions"
        self.sessions.mkdir(parents=True)
        self.data = self.root / "data"
        self.data.mkdir()
        self.t = 1_797_800_000.0
        self.clock = [self.t]
        self.options = {"live": False, "others": False, "dollar": True, "prices": {}, "fast_mult": 2}
        for p in (patch.object(codex, "now", side_effect=lambda: self.clock[0]),
                  patch.object(codex, "candidate_files", return_value=[]),
                  patch.object(codex, "fetch_usage", side_effect=AssertionError("不应联网"))):
            p.start()
            self.addCleanup(p.stop)
        self.r5 = int(self.t + 3 * 3600)
        self.rw = int(self.t + 5 * 86400)

    def make_collector(self):
        return codex.CodexCollector(str(self.sessions), FileCache(str(self.data / "cache.json")),
                                    History(str(self.data / "history.json")), str(self.data), lambda: self.options)

    def login(self, acct, email, plan="team"):
        tok = fake_jwt({codex.AUTH_CLAIM: {"chatgpt_account_id": acct, "chatgpt_plan_type": plan},
                        codex.PROFILE_CLAIM: {"email": email}, "exp": int(self.t) + 86400})
        auth = self.home / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": tok, "account_id": acct}}), encoding="utf-8")
        os.utime(auth, (self.t - 86400, self.t - 86400))
        return f"{acct}/{email}"

    @staticmethod
    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()

    @classmethod
    def ev_settings(cls, ts, model=None, tier=None):
        s = {}
        if model is not None:
            s["model"] = model
        if tier is not None:
            s["service_tier"] = tier
        return {"timestamp": cls.iso(ts), "type": "event_msg",
                "payload": {"type": "thread_settings_applied", "thread_settings": s}}

    @classmethod
    def ev_turn_ctx(cls, ts, model):
        return {"timestamp": cls.iso(ts), "type": "turn_context", "payload": {"model": model}}

    @classmethod
    def ev_usage_rec(cls, ts, model):
        return {"timestamp": cls.iso(ts), "type": "token_usage_record", "payload": {"model": model}}

    @classmethod
    def ev_tc(cls, ts, tot=None, u5=None, r5=None, uw=None, rw=None, last=None, includes_reasoning=True, limit_id="codex"):
        info = None
        if tot is not None:
            inp, cached, out, reason = (tot + (0,))[:4]
            info = {"total_token_usage": {
                "input_tokens": inp, "cached_input_tokens": cached,
                "output_tokens": out, "reasoning_output_tokens": reason,
                "total_tokens": inp + out}}
            if last is not None:
                li, lc, lo, lr = (last + (0,))[:4]
                info["last_token_usage"] = {
                    "input_tokens": li, "cached_input_tokens": lc,
                    "output_tokens": lo, "reasoning_output_tokens": lr,
                    "total_tokens": li + lo}
            if includes_reasoning is not None:
                info["last_usage_includes_reasoning"] = includes_reasoning
        rl = {"limit_id": limit_id, "plan_type": "team"}
        if u5 is not None:
            rl["primary"] = {"used_percent": u5, "window_minutes": 300, "resets_at": int(r5)}
        if uw is not None:
            rl["secondary"] = {"used_percent": uw, "window_minutes": 10080, "resets_at": int(rw)}
        return {"timestamp": cls.iso(ts), "type": "event_msg",
                "payload": {"type": "token_count", "info": info, "rate_limits": rl}}

    def write_log(self, name, events):
        p = self.sessions / name
        p.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
        return p

    def test_basic_delta_10_percent(self):
        # gpt-6.3-astra 默认档：1M uncached=$8, 1M cached=$0.4, 0.1M out=$4 => 增量 $12.4，Δ=10% => $124
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (500_000, 100_000, 10_000), u5=10, r5=self.r5, uw=5, rw=self.rw),
            self.ev_tc(self.t - 60, (2_500_000, 1_100_000, 110_000), u5=20, r5=self.r5, uw=8, rw=self.rw),
        ])
        st = self.make_collector().scan()
        self.assertEqual(st["five_hour"]["est"]["usd"], 124.0)
        self.assertEqual(st["five_hour"]["est"]["tokens"], 21_000_000)
        self.assertEqual(st["five_hour"]["est"]["src"], "window")
        self.assertEqual(st["five_hour"]["est"]["lo"], round(12.4 / 11 * 100, 2))
        self.assertEqual(st["five_hour"]["est"]["hi"], round(12.4 / 9 * 100, 2))
        # 周窗口 Δ=3% 同样出数
        self.assertAlmostEqual(st["weekly"]["est"]["usd"], round(12.4 / 3 * 100, 2), places=2)

    def test_duplicate_total_not_double_counted(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 80, (1_100_000, 0, 0), u5=20, r5=self.r5),
            self.ev_tc(self.t - 70, (1_100_000, 0, 0), u5=20, r5=self.r5),  # 重复累计值
        ])
        st = self.make_collector().scan()
        self.assertEqual(st["five_hour"]["est"]["usd"], 80.0)  # $8 / 10 * 100

    def test_fast_multiplier_and_mid_file_tier_switch(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 120, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 110, (100_000, 0, 0), u5=10, r5=self.r5),
            # default: 1M uncached = $8
            self.ev_tc(self.t - 90, (1_100_000, 0, 0), u5=15, r5=self.r5),
            self.ev_settings(self.t - 80, tier="priority"),
            # fast (priority): 1M uncached * 2 = $16
            self.ev_tc(self.t - 60, (2_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        st = self.make_collector().scan()
        self.assertEqual(st["five_hour"]["est"]["usd"], 240.0)  # ($8 + $16) / 10 * 100

    def test_unknown_model_hides_est_and_info_null_does_not_mark_unknown(self):
        self.login("acct-a", "a@example.com")
        # 未知模型 -> 不给 est
        self.write_log("rollout-unk.jsonl", [
            self.ev_settings(self.t - 100, "mystery-model", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 60, (1_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        c = self.make_collector()
        st = c.scan()
        self.assertIsNone(st["five_hour"]["est"])
        self.assertTrue(c._win_view[0]["comb"]["unknown"])

        # info:null 出现在模型设置之前不应触发 unknown
        (self.sessions / "rollout-unk.jsonl").unlink()
        self.data.joinpath("codex_windows.json").unlink(missing_ok=True)
        self.write_log("rollout-ok.jsonl", [
            self.ev_tc(self.t - 110, None, u5=5, r5=self.r5),
            self.ev_turn_ctx(self.t - 100, "gpt-6.3-astra"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 60, (1_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        c2 = self.make_collector()
        st2 = c2.scan()
        self.assertFalse(c2._win_view[0]["comb"]["unknown"])
        # info:null 时 first=[bkey,0,0,0]，后续两笔分别 0.1M ($0.8) + 1.0M ($8.0) = $8.8，Δ=20-5=15
        self.assertEqual(st2["five_hour"]["est"]["usd"], round(8.8 / 15 * 100, 2))

    def test_zero_used_skipped_independently_jitter_merged_and_two_accounts_split(self):
        self.login("acct-a", "a@example.com")
        r5_a = self.r5
        r5_b = self.r5 + 3600
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 120, "gpt-6.3-astra", "default"),
            # 5h=0 跳过 5h，周=10 仍计入周
            self.ev_tc(self.t - 110, (100_000, 0, 0), u5=0, r5=r5_a - 1200, uw=10, rw=self.rw),
            self.ev_tc(self.t - 90, (1_100_000, 0, 0), u5=10, r5=r5_a, uw=15, rw=self.rw),
            # resets_at 抖动 +100s 仍归同窗口
            self.ev_tc(self.t - 60, (2_100_000, 0, 0), u5=20, r5=r5_a + 100, uw=20, rw=self.rw + 100),
            # 另一个重置时间 -> 分成第二个窗口
            self.ev_tc(self.t - 50, (2_100_000, 0, 0), u5=10, r5=r5_b),
            self.ev_tc(self.t - 40, (2_600_000, 0, 0), u5=20, r5=r5_b),
        ])
        c = self.make_collector()
        c.scan()
        w5 = sorted([w for w in c._win_view if w["kind"] == "5h"], key=lambda x: x["resets_at"])
        ww = [w for w in c._win_view if w["kind"] == "wk"]
        self.assertEqual(len(w5), 2)
        self.assertEqual(len(ww), 1)
        self.assertEqual(w5[0]["comb"]["full_usd"], 80.0)   # $8 / 10 * 100
        self.assertEqual(w5[1]["comb"]["full_usd"], 40.0)   # $4 / 10 * 100
        self.assertEqual(ww[0]["comb"]["full_usd"], 160.0)  # ($8 + $8) / 10 * 100

    def test_cross_file_merge_picks_lowest_first_used_anchor(self):
        self.login("acct-a", "a@example.com")
        # 文件 B 时间更早但 first_used=20；文件 A 时间稍晚但 first_used=10 => anchor 应选 A
        self.write_log("rollout-b.jsonl", [
            self.ev_settings(self.t - 120, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 110, (500_000, 0, 0), u5=20, r5=self.r5),
            self.ev_tc(self.t - 60, (1_500_000, 0, 0), u5=30, r5=self.r5),
        ])
        self.write_log("rollout-a.jsonl", [
            self.ev_settings(self.t - 105, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 100, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 90, (600_000, 0, 0), u5=15, r5=self.r5),
        ])
        c = self.make_collector()
        st = c.scan()
        # A 桶 = 0.6M，B 桶 = 1.5M，减去 anchor(A.first = 0.1M) => 2.0M uncached = $16，Δ=30-10=20 => $80
        self.assertEqual(st["five_hour"]["est"]["usd"], 80.0)
        self.assertEqual(st["five_hour"]["est"]["tokens"], 10_000_000)

    def test_persistence_survives_deleted_log_file(self):
        self.login("acct-a", "a@example.com")
        p = self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 60, (1_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        self.make_collector().scan()
        p.unlink()
        c2 = self.make_collector()
        # 模拟重启后文件已被压缩消失，但账号快照仍在 store 里
        st = c2.scan()
        self.assertEqual(st["five_hour"]["est"]["usd"], 80.0)

    def test_below_delta_threshold_has_no_est(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5, uw=10, rw=self.rw),
            self.ev_tc(self.t - 60, (500_000, 0, 0), u5=14, r5=self.r5, uw=12, rw=self.rw),  # 5h Δ=4<5, wk Δ=2<3
        ])
        st = self.make_collector().scan()
        self.assertIsNone(st["five_hour"]["est"])
        self.assertIsNone(st["weekly"]["est"])

    def test_estimate_fallback_order(self):
        now_t = self.t
        cur_r = now_t + 3600
        def row(resets, owner, plan, usd, tok, d=25):
            return {"mins": 300, "resets_at": resets, "kind": "5h", "owner": owner, "plan": plan,
                    "comb": {"d": d, "full_usd": usd, "full_tok": tok, "lo": usd * 0.9, "hi": usd * 1.1}}
        x = {"used": 30, "resets_at": cur_r, "mins": 300}
        # 1) 高 Δ 本窗口优先于历史
        v1 = [row(cur_r, "me", "team", 50.0, 5e6, d=25), row(now_t - 1000, "me", "team", 30.0, 3e6)]
        self.assertEqual(codex.estimate(v1, "me", "team", x, now_t)["src"], "window")
        self.assertEqual(codex.estimate(v1, "me", "team", x, now_t)["usd"], 50.0)
        # 2) 低 Δ 本窗口让位于本号历史中位数
        v2 = [row(cur_r, "me", "team", 50.0, 5e6, d=10),
              row(now_t - 1000, "me", "team", 30.0, 3e6),
              row(now_t - 2000, "me", "team", 34.0, 3.4e6),
              row(now_t - 3000, "me", "team", 40.0, 4e6)]
        e2 = codex.estimate(v2, "me", "team", x, now_t)
        self.assertEqual((e2["src"], e2["usd"], e2["n"]), ("history", 34.0, 3))
        # 3) 无本号历史时低 Δ 本窗口兜底
        v3 = [row(cur_r, "me", "team", 50.0, 5e6, d=10), row(now_t - 1000, "other", "team", 30.0, 3e6)]
        self.assertEqual((codex.estimate(v3, "me", "team", x, now_t)["src"],
                          codex.estimate(v3, "me", "team", x, now_t)["usd"]), ("window", 50.0))
        # 4) 无本窗口也无本号历史时回退同套餐中位数
        v4 = [row(now_t - 1000, "other", "team", 32.0, 3e6), row(now_t - 2000, "other2", "team", 36.0, 4e6)]
        e4 = codex.estimate(v4, "me", "team", x, now_t)
        self.assertEqual((e4["src"], e4["usd"], e4["n"]), ("plan", 34.0, 2))
        # 5) 都没有 -> None
        self.assertIsNone(codex.estimate([], "me", "team", x, now_t))

    def test_price_override_recalculates_history_windows(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 60, (1_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        self.assertEqual(self.make_collector().scan()["five_hour"]["est"]["usd"], 80.0)
        self.options["prices"] = {"gpt-6.3-astra": [16.0, 0.8, 80.0]}
        self.assertEqual(self.make_collector().scan()["five_hour"]["est"]["usd"], 160.0)

    def test_prefix_boundary_blocks_mini_allows_date_suffix(self):
        tb = codex.price_table()
        self.assertIsNone(codex.match_price("gpt-6.3-astra-mini", tb))
        self.assertEqual(codex.match_price("gpt-6.3-astra-2026-12-01", tb), codex.DEFAULT_PRICES["gpt-6.3-astra"])
        self.assertEqual(codex.match_price("gpt-6.3-astra-latest", tb), codex.DEFAULT_PRICES["gpt-6.3-astra"])

    def test_capped_at_100_ignores_trailing_events(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 120, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 110, (100_000, 0, 0), u5=90, r5=self.r5),
            self.ev_tc(self.t - 90, (1_100_000, 0, 0), u5=100, r5=self.r5),
            self.ev_tc(self.t - 60, (5_100_000, 0, 0), u5=100, r5=self.r5),  # 封顶后不应再计入
        ])
        self.assertEqual(self.make_collector().scan()["five_hour"]["est"]["usd"], 80.0)

    def test_reasoning_added_only_when_flag_is_explicitly_false(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (0, 0, 10_000, 5_000), u5=10, r5=self.r5, includes_reasoning=False),
            # out 增量 100_000 + reasoning 增量 50_000 = 150_000 => $6.0，Δ=10 => $60
            self.ev_tc(self.t - 60, (0, 0, 110_000, 55_000), u5=20, r5=self.r5, includes_reasoning=False),
        ])
        self.assertEqual(self.make_collector().scan()["five_hour"]["est"]["usd"], 60.0)

        (self.sessions / "rollout-1.jsonl").unlink()
        self.data.joinpath("codex_windows.json").unlink(missing_ok=True)
        self.write_log("rollout-2.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (0, 0, 10_000, 5_000), u5=10, r5=self.r5, includes_reasoning=None),
            # 字段缺失：不加 reasoning，out 增量 100_000 => $4.0，Δ=10 => $40
            self.ev_tc(self.t - 60, (0, 0, 110_000, 55_000), u5=20, r5=self.r5, includes_reasoning=None),
        ])
        self.assertEqual(self.make_collector().scan()["five_hour"]["est"]["usd"], 40.0)

    def test_forked_file_first_event_uses_last_token_usage(self):
        self.login("acct-a", "a@example.com")
        self.write_log("rollout-fork.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            # 分叉首条：total 极大，但 last 只有 100k
            self.ev_tc(self.t - 90, (200_000_000, 0, 0), u5=10, r5=self.r5, last=(100_000, 0, 0)),
            self.ev_tc(self.t - 60, (201_000_000, 0, 0), u5=20, r5=self.r5, last=(1_000_000, 0, 0)),
        ])
        st = self.make_collector().scan()
        self.assertEqual(st["five_hour"]["est"]["usd"], 80.0)
        # 每日 token 也只算分叉后自己的用量：首条 100k + 之后 1M
        self.assertEqual(st["total"], 1_100_000)

    def test_file_key_ignores_zst_suffix(self):
        self.assertEqual(codex.file_key("C:/tmp/rollout-1.jsonl"), codex.file_key("C:/tmp/rollout-1.jsonl.zst"))

    def test_window_owner_survives_fps_eviction(self):
        acct = self.login("acct-a", "a@example.com")
        old_r = int(self.t - 10 * 3600)
        self.write_log("rollout-old.jsonl", [
            self.ev_settings(self.t - 14 * 3600, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 13 * 3600, (100_000, 0, 0), u5=10, r5=old_r),
            self.ev_tc(self.t - 12 * 3600, (1_100_000, 0, 0), u5=20, r5=old_r),
        ])
        c = self.make_collector()
        c.scan()
        # 塞入 10 个互不重叠的更新指纹，把旧窗口挤出 fps[-8:]
        for i in range(1, 11):
            c.store.update(acct, self.t + i, {"five_hour": {"used": 10, "resets_at": self.t + i * 6 * 3600, "mins": 300}}, "api")
        self.assertEqual(len(c.store.accs[acct]["fps"]), 8)
        self.assertFalse(any(abs(f[1] - old_r) <= codex.SAME for f in c.store.accs[acct]["fps"]))
        c._refresh_win_view()
        self.assertEqual(c._win_view[0]["owner"], codex.key_id(acct))
        # 当前新窗口无数据，仍能用该被挤出 fps 的历史窗口算出中位数
        est = codex.estimate(c._win_view, codex.key_id(acct), "team",
                             {"used": 10, "resets_at": self.r5 + 86400, "mins": 300}, self.t)
        self.assertEqual((est["src"], est["usd"]), ("history", 80.0))

    def test_dollar_option_off_omits_est(self):
        self.login("acct-a", "a@example.com")
        self.options["dollar"] = False
        self.write_log("rollout-1.jsonl", [
            self.ev_settings(self.t - 100, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 90, (100_000, 0, 0), u5=10, r5=self.r5),
            self.ev_tc(self.t - 60, (1_100_000, 0, 0), u5=20, r5=self.r5),
        ])
        st = self.make_collector().scan()
        self.assertNotIn("est", st["five_hour"])
        for a in st["accounts"]:
            self.assertNotIn("est", a["five_hour"])

    def test_zst_style_window_uses_plan_and_creator_account_id(self):
        acct = self.login("acct-z", "z@example.com", plan="team")
        old_r = int(self.t - 10 * 3600)
        p = self.write_log("rollout-zst-sim.jsonl", [
            {"timestamp": self.iso(self.t - 14 * 3600), "type": "session_meta",
             "payload": {"creator_account_id": "acct-z"}},
            self.ev_settings(self.t - 14 * 3600 + 1, "gpt-6.3-astra", "default"),
            self.ev_tc(self.t - 13 * 3600, (100_000, 0, 0), u5=10, r5=old_r),
            self.ev_tc(self.t - 12 * 3600, (1_100_000, 0, 0), u5=20, r5=old_r),
        ])
        c = self.make_collector()
        c._read_current()
        # 模拟 .zst：只解析并 merge_file，不走 _assign / snaps
        parsed = c._parse(str(p))
        c.wins.merge_file(codex.file_key(str(p) + ".zst"), parsed["wins"])
        c._refresh_win_view()
        self.assertEqual(len(c._win_view), 1)
        row = c._win_view[0]
        self.assertEqual(row["owner"], codex.key_id(acct))
        self.assertEqual(row["plan"], "team")
        est_hist = codex.estimate(c._win_view, codex.key_id(acct), "team",
                                  {"used": 10, "resets_at": self.r5 + 86400, "mins": 300}, self.t)
        self.assertEqual((est_hist["src"], est_hist["usd"]), ("history", 80.0))
        # 若同 account_id 存在两个账号，不误判 owner，但仍保留 plan 参与套餐中位数
        c.store.acc("acct-z/z2@example.com", {"email": "z2@example.com", "plan": "team"})
        c._refresh_win_view()
        self.assertIsNone(c._win_view[0]["owner"])
        self.assertEqual(c._win_view[0]["plan"], "team")
        est_plan = codex.estimate(c._win_view, codex.key_id(acct), "team",
                                  {"used": 10, "resets_at": self.r5 + 86400, "mins": 300}, self.t)
        self.assertEqual((est_plan["src"], est_plan["usd"]), ("plan", 80.0))


if __name__ == "__main__":
    unittest.main()
