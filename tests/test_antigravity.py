"""Antigravity 额度：全部用临时目录和假的本机服务，不读真实的 hub 文件，也不发请求。
返回内容的结构照 Antigravity 2.41 实际返回的样子（去掉了账号信息）。"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import antigravity as ag  # noqa: E402
from providers.common import FileCache, History  # noqa: E402


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def summary(gem5=0.9, gemw=0.975, other5=None, otherw=None, t=None):
    """和真实返回一样：额度满的窗口没有 resetTime；用完的窗口没有 remainingFraction（protobuf 不输出 0）。"""
    t = t or time.time()

    def bucket(window, frac, secs):
        b = {"bucketId": "x", "displayName": "Weekly Limit Remaining" if window == "weekly" else "Five Hour Limit Remaining",
             "window": window}
        if frac is None or frac < 1:
            b["resetTime"] = iso(t + secs)
        if frac is not None:
            b["remainingFraction"] = frac
        return b

    return {"response": {"description": "Within each group, models share a weekly limit and a 5-hour limit.", "groups": [
        {"displayName": "Gemini Models", "description": "Models within this group: Gemini Neon, Gemini Carbon",
         "buckets": [bucket("weekly", gemw, 6 * 86400), bucket("5h", gem5, 4 * 3600)]},
        {"displayName": "Claude and GPT models", "description": "Models within this group: Claude Opus 5.5",
         "buckets": [bucket("weekly", 1 if otherw is None else otherw, 5 * 86400),
                     bucket("5h", 1 if other5 is None else other5, 3600)]}]}}


class FakeService:
    def __init__(self, summary_data=None, status_data=None, error=None):
        self.summary_data, self.status_data, self.error = summary_data, status_data, error
        self.calls = []

    def __call__(self, hub, method, body=None, timeout=None):
        self.calls.append((hub["pid"], method))
        if self.error:
            raise self.error
        if method == "RetrieveUserQuotaSummary":
            if self.summary_data is None:
                raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)
            return self.summary_data
        return self.status_data or {}


HUB = {"pid": 4242, "https": 1, "http": 2, "csrf": "secret-csrf"}


class Parse(unittest.TestCase):
    def test_summary_groups_and_windows(self):
        t = time.time()
        g = ag.parse_summary(summary(t=t))
        self.assertEqual([x["key"] for x in g], ["gemini", "claude_gpt"])
        self.assertEqual([x["name"] for x in g], ["Gemini", "Claude · GPT"])
        used, reset, mins = g[0]["five_hour"]
        self.assertAlmostEqual(used, 10.0)
        self.assertEqual(mins, 300)
        self.assertAlmostEqual(reset, int(t) + 4 * 3600, delta=1)
        self.assertEqual(g[0]["weekly"][2], 10080)
        self.assertAlmostEqual(g[0]["weekly"][0], 2.5)
        self.assertEqual(g[1]["five_hour"], (0.0, None, 300))  # 满额：没有重置时间

    def test_exhausted_bucket_without_fraction_counts_as_used_up(self):
        g = ag.parse_summary(summary(gem5=None))
        self.assertEqual(g[0]["five_hour"][0], 100.0)
        self.assertIsNotNone(g[0]["five_hour"][1])

    def test_unknown_group_keeps_its_own_name_and_empty_groups_are_dropped(self):
        data = {"response": {"groups": [{"displayName": "Lab Models", "buckets": [{"window": "5h", "remainingFraction": 0.5}]},
                                        {"displayName": "Empty", "buckets": [{"window": "monthly", "remainingFraction": 0.5}]}]}}
        g = ag.parse_summary(data)
        self.assertEqual([(x["key"], x["name"]) for x in g], [("lab models", "Lab Models")])
        self.assertEqual(ag.parse_summary({}), [])

    def test_get_user_status_fallback(self):
        t = time.time()
        data = {"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [
            {"label": "Gemini Neon (High)", "quotaInfo": {"remainingFraction": 0.9, "resetTime": iso(t + 3600)}},
            {"label": "Gemini Carbon", "quotaInfo": {"remainingFraction": 0.6, "resetTime": iso(t + 3600)}},
            {"label": "Claude Sonnet 5.5", "quotaInfo": {"remainingFraction": 0.5, "resetTime": iso(t + 3 * 86400)}},
            {"label": "No quota"}]}}}
        g = ag.parse_status(data)
        self.assertEqual([x["key"] for x in g], ["gemini", "claude_gpt"])
        self.assertAlmostEqual(g[0]["five_hour"][0], 40.0)  # 一组里剩得最少的模型
        self.assertIsNone(g[0]["weekly"])
        self.assertIsNone(g[1]["five_hour"])
        self.assertEqual(g[1]["weekly"][2], 10080)  # 离重置超过 6 小时：当每周额度

    def test_pick_prefers_gemini(self):
        self.assertEqual(ag.pick([{"key": "claude_gpt", "five_hour": {"used": 100}}, {"key": "gemini", "five_hour": {"used": 10}}]), 1)
        self.assertEqual(ag.pick([{"key": "gemini", "five_hour": {"used": 0}}, {"key": "claude_gpt", "five_hour": {"used": 100}}]), 0)
        self.assertEqual(ag.pick([{"key": "other", "five_hour": {"used": 20}}, {"key": "other2", "five_hour": {"used": 80}}]), 0)
        self.assertEqual(ag.pick([]), 0)


class Hubs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-ag-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "antigravity"
        (self.home / "daemon").mkdir(parents=True)
        self.env = patch.dict(os.environ, {"LOCALAPPDATA": str(self.root / "local")})
        self.env.start()
        self.addCleanup(self.env.stop)

    def hub(self, port, pid, age=0, **extra):
        p = self.home / "daemon" / f"hub_{port}.json"
        p.write_text(json.dumps({"pid": pid, "httpsPort": port - 1, "httpPort": port, "lsVersion": "2.41.3",
                                 "csrfToken": "tok%d" % port, **extra}), encoding="utf-8")
        t = time.time() - age
        os.utime(p, (t, t))

    def test_only_live_language_servers_newest_first(self):
        procs = {1: "language_server.exe", 2: None, 3: "notepad.exe", 4: ""}
        self.hub(100, 1, age=50)
        self.hub(200, 2, age=10)            # 进程没了
        self.hub(300, 3, age=5)             # 进程号给了别的程序
        self.hub(400, 4, age=20)            # 没权限读名字：当作还在
        (self.home / "daemon" / "hub_500.json").write_text("{broken", encoding="utf-8")
        self.hub(600, 6, csrfToken="")      # 没有校验码
        hubs = ag.find_hubs(str(self.home), image=lambda pid: procs.get(pid))
        self.assertEqual([(h["pid"], h["http"], h["https"]) for h in hubs], [(4, 400, 399), (1, 100, 99)])
        self.assertEqual(hubs[1]["csrf"], "tok100")

    def test_detect(self):
        none = lambda home: []  # noqa: E731
        self.assertEqual(ag.detect(str(self.root / "nothing"), find=none), {"status": "missing"})
        self.assertEqual(ag.detect(str(self.home), find=none), {"status": "ok", "running": False})
        self.assertEqual(ag.detect(str(self.home), find=lambda home: [HUB]), {"status": "ok", "running": True})
        exe = self.root / "local" / "Programs" / "Antigravity" / "Antigravity.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        self.assertEqual(ag.detect(str(self.root / "nothing"), find=none)["status"], "ok")  # 装了还没用过


class Collector(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-ag-data-")
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.name
        self.hubs = [HUB]
        self.net = patch.object(ag.urllib.request, "urlopen", side_effect=AssertionError("测试不应联网"))
        self.net.start()
        self.addCleanup(self.net.stop)

    def make(self, service):
        return ag.AntigravityCollector(self.data, home=self.data, find=lambda home: list(self.hubs), call=service)

    def test_poll_builds_groups_and_picks_gemini(self):
        c = self.make(FakeService(summary(gem5=0.9, other5=0.0)))
        c.poll()
        st = c.build()
        self.assertTrue(st["ok"] and st["running"])
        self.assertIsNone(st["error"])
        self.assertEqual([g["name"] for g in st["groups"]], ["Gemini", "Claude · GPT"])
        self.assertEqual(st["main"], 0)
        self.assertEqual(st["group"], "Gemini")
        self.assertAlmostEqual(st["five_hour"]["used"], 10.0)
        self.assertEqual(st["five_hour"]["window_minutes"], 300)
        self.assertIsNotNone(st["five_hour"]["pace"])
        self.assertAlmostEqual(st["groups"][0]["weekly"]["used"], 2.5)
        self.assertAlmostEqual(st["groups"][1]["five_hour"]["used"], 100.0)

    def test_poll_waits_for_next_round(self):
        svc = FakeService(summary())
        c = self.make(svc)
        c.poll()
        c.poll()
        self.assertEqual(len(svc.calls), 1)
        c.kick()
        c.poll()
        self.assertEqual(len(svc.calls), 2)

    def test_last_data_survives_restart_without_secrets(self):
        c = self.make(FakeService(summary(gem5=0.5)))
        c.poll()
        raw = Path(self.data, "antigravity_last.json").read_text(encoding="utf-8")
        self.assertNotIn("secret-csrf", raw)
        self.hubs = []
        c2 = self.make(FakeService(error=AssertionError("没开时不该发请求")))
        c2.poll()
        st = c2.build()
        self.assertTrue(st["ok"])
        self.assertFalse(st["running"])
        self.assertIsNone(st["error"])
        self.assertAlmostEqual(st["groups"][0]["five_hour"]["used"], 50.0)
        self.assertAlmostEqual(st["updated"], c.updated, delta=1)

    def test_old_last_data_is_ignored(self):
        Path(self.data, "antigravity_last.json").write_text(json.dumps(
            {"ts": time.time() - ag.KEEP - 60, "groups": [{"key": "gemini", "name": "Gemini", "five_hour": [10, None, 300]}]}),
            encoding="utf-8")
        self.assertFalse(self.make(FakeService()).build()["ok"])

    def test_falls_back_to_get_user_status(self):
        t = time.time()
        svc = FakeService(None, {"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [
            {"label": "Gemini Neon", "quotaInfo": {"remainingFraction": 0.75, "resetTime": iso(t + 3600)}}]}}})
        c = self.make(svc)
        c.poll()
        self.assertEqual([m for _, m in svc.calls], ["RetrieveUserQuotaSummary", "GetUserStatus"])
        self.assertAlmostEqual(c.build()["five_hour"]["used"], 25.0)

    def test_server_error_is_reported_without_fallback(self):
        """Antigravity 自己连不上 Google 时 RetrieveUserQuotaSummary 回 500：报 http_500，不去问 GetUserStatus。"""
        svc = FakeService(error=urllib.error.HTTPError("u", 500, "Internal Server Error", {}, None))
        c = self.make(svc)
        c.poll()
        self.assertEqual(c.error, "http_500")
        self.assertEqual([m for _, m in svc.calls], ["RetrieveUserQuotaSummary"])

    def test_errors_keep_last_data(self):
        c = self.make(FakeService(summary(gem5=0.8)))
        c.poll()
        for err, code in ((urllib.error.URLError("refused"), "unreachable"),
                          (urllib.error.HTTPError("u", 403, "Forbidden", {}, None), "http_403")):
            c.call = FakeService(error=err)
            c.kick()
            c.poll()
            st = c.build()
            self.assertEqual(st["error"], code)
            self.assertTrue(st["ok"] and st["running"])
            self.assertAlmostEqual(st["five_hour"]["used"], 20.0)

    def test_tries_next_hub_when_first_fails(self):
        self.hubs = [dict(HUB, pid=1), dict(HUB, pid=2)]
        good = FakeService(summary())

        def svc(hub, method, body=None, timeout=None):
            if hub["pid"] == 1:
                raise urllib.error.URLError("refused")
            return good(hub, method, body)
        c = self.make(svc)
        c.poll()
        self.assertTrue(c.build()["ok"])
        self.assertIsNone(c.error)

    def test_reset_window_counts_as_full(self):
        c = self.make(FakeService())
        c.groups = [{"key": "gemini", "name": "Gemini", "five_hour": [80.0, time.time() - 5, 300], "weekly": None}]
        st = c.build()
        self.assertEqual(st["five_hour"]["used"], 0.0)
        self.assertTrue(st["five_hour"]["reset_passed"])


@unittest.skipUnless(sys.platform == "win32", "托盘只在 Windows 上")
class Tray(unittest.TestCase):
    def state(self, running=True, other5=None):
        with tempfile.TemporaryDirectory(prefix="aiw-ag-tray-") as d:
            c = ag.AntigravityCollector(d, home=d, find=lambda home: [HUB] if running else [],
                                        call=FakeService(summary(gem5=0.9, other5=other5)))
            if not running:  # 先读到一次，再关掉
                c.find = lambda home: [HUB]
                c.poll()
                c.find = lambda home: []
                c.kick()
            c.poll()
            return {"ts": time.time(), "warn": 70, "danger": 90, "antigravity": c.build()}

    def test_icon_shows_gemini_and_lists_the_other(self):
        import tray
        for lang in ("zh", "en"):
            L = tray.T[lang]
            spec = tray.quota_item("antigravity", self.state(other5=0.4), L)
            self.assertEqual(spec["pct"], 90)
            lines = spec["tip"].split("\n")
            self.assertEqual(lines[0], "Antigravity · Gemini  90%")
            self.assertIn("Claude · GPT  40%", lines)
            self.assertLessEqual(len(spec["tip"]), 127)

    def test_unused_window_and_not_running(self):
        import tray
        L = tray.T["zh"]
        spec = tray.quota_item("antigravity", self.state(), L)  # Gemini 用了 10%，Claude · GPT 满额
        self.assertTrue(spec["tip"].startswith("Antigravity · Gemini  90%"))
        self.assertIn("Claude · GPT  100%", spec["tip"])
        off = tray.quota_item("antigravity", self.state(running=False), L)
        self.assertEqual(off["pct"], 90)
        self.assertIn("没在运行 · ", off["tip"])
        empty = tray.quota_item("antigravity", {"ts": 1, "antigravity": {"running": False}}, L)
        self.assertIsNone(empty["pct"])
        self.assertIn(L["ag_off_none"], empty["tip"])
        unused = tray.quota_item("antigravity", {"ts": 1, "antigravity": {"running": True, "five_hour": {"used": 0.0, "resets_at": None}}}, L)
        self.assertIn(L["unused"], unused["tip"])
        self.assertEqual(tray.KEYS.index("antigravity"), 3)  # uID 4：前三个图标的位置不变


def _pb_varint(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        if v:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_field_varint(fno, v):
    return _pb_varint((fno << 3) | 0) + _pb_varint(v)


def _pb_field_bytes(fno, data):
    return _pb_varint((fno << 3) | 2) + _pb_varint(len(data)) + data


def _step_meta(ts, inp=0, out=0, cw=0, cr=0, resp_id="", model_id=1532):
    ts_msg = _pb_field_varint(1, int(ts))
    usage = b""
    if model_id:
        usage += _pb_field_varint(1, model_id)
    if inp:
        usage += _pb_field_varint(2, inp)
    if out:
        usage += _pb_field_varint(3, out)
    if cw:
        usage += _pb_field_varint(4, cw)
    if cr:
        usage += _pb_field_varint(5, cr)
    if resp_id:
        usage += _pb_field_bytes(7, resp_id.encode("utf-8"))
    return _pb_field_bytes(1, ts_msg) + _pb_field_bytes(9, usage)


class TokenUsage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="aiw-ag-tok-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.conv = self.home / "conversations"
        self.conv.mkdir(parents=True)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)

    def _create_db(self, name, rows, wal=False):
        p = self.conv / name
        con = sqlite3.connect(str(p))
        if wal:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB)")
        con.executemany("INSERT INTO steps (idx, step_type, status, metadata) VALUES (?, ?, ?, ?)", rows)
        con.commit()
        return p, con

    def test_parse_step_usage_valid_and_malformed(self):
        t = int(time.time())
        blob = _step_meta(t, inp=100, out=50, cw=20, cr=300, resp_id="resp-1", model_id=1532)
        self.assertEqual(ag.parse_step_usage(blob), ("resp-1", t, 1532, 470, 170))
        self.assertIsNone(ag.parse_step_usage(b""))
        self.assertIsNone(ag.parse_step_usage(None))
        self.assertIsNone(ag.parse_step_usage(_pb_field_bytes(1, _pb_field_varint(1, t))))  # 没有 field 9
        self.assertIsNone(ag.parse_step_usage(_step_meta(t, inp=0, out=0)))  # 0 token
        self.assertIsNone(ag.parse_step_usage(b"\xff\xff\xff\x07\x99"))  # 损坏数据不崩溃

    def test_parse_model_groups(self):
        data = {"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [
            {"label": "Gemini Neon (High)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M532"}},
            {"label": "Orchestrator (Neon)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M537"}},
            {"label": "Claude Opus 5.5 (High)", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M402"}},
            {"label": "GPT-5 Codex", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M777"}},
        ]}}}
        self.assertEqual(ag.parse_model_groups(data), {1532: "gemini", 1537: "gemini", 1402: "claude_gpt", 1777: "claude_gpt"})

    def test_scan_tokens_splits_by_group_and_learns_unknown_model(self):
        t_now = int(time.time())
        t_yest = t_now - 86400
        _, con = self._create_db("conv1.db", [
            (1, 15, 3, _step_meta(t_now, inp=1000, out=200, cr=5000, resp_id="r1", model_id=1532)),   # Gemini
            (2, 15, 3, _step_meta(t_now, inp=1000, out=200, cr=5000, resp_id="r1", model_id=1532)),   # 重复 resp_id 只算一次
            (3, 23, 3, _step_meta(t_now, inp=500, out=100, cw=50, resp_id="", model_id=1402)),        # Claude · GPT (已知)
            (4, 15, 3, _step_meta(t_now, inp=200, out=50, resp_id="r3", model_id=1999)),              # 未知新模型 -> 从 GetUserStatus 学到 claude_gpt
            (5, 15, 3, _step_meta(t_yest, inp=300, out=40, cr=660, resp_id="r2", model_id=1532)),     # 昨日 Gemini
            (6, 1, 3, None),
        ])
        con.close()
        (self.conv / "broken.db").write_bytes(b"not a sqlite file")  # 损坏文件应安全跳过

        status = {"userStatus": {"cascadeModelConfigData": {"clientModelConfigs": [
            {"label": "Claude Next", "modelOrAlias": {"model": "MODEL_PLACEHOLDER_M999"}},
        ]}}}
        cache = FileCache(str(self.data / "cache.json"))
        history = History(str(self.data / "history.json"))
        c = ag.AntigravityCollector(str(self.data), home=str(self.home), find=lambda h: [HUB],
                                    call=FakeService(summary(), status), cache=cache, history=history)
        c.poll()
        c.scan_tokens()
        st = c.build()
        self.assertEqual(st["today"], 7100)   # 6200 + 650 + 250
        self.assertEqual(st["total"], 8100)   # 7100 + 1000
        by_key = {g["key"]: (g["today"], g["total"]) for g in st["groups"]}
        self.assertEqual(by_key["gemini"], (6200, 7200))
        self.assertEqual(by_key["claude_gpt"], (900, 900))

    def test_scan_tokens_detects_wal_updates_and_preserves_history(self):
        t_now = int(time.time())
        p, con = self._create_db("live.db", [
            (1, 15, 3, _step_meta(t_now, inp=100, out=20, resp_id="w1", model_id=1532)),
        ], wal=True)
        try:
            cache = FileCache(str(self.data / "cache.json"))
            history = History(str(self.data / "history.json"))
            c = ag.AntigravityCollector(str(self.data), home=str(self.home), find=lambda h: [],
                                        call=FakeService(), cache=cache, history=history)
            c.scan_tokens()
            self.assertEqual(c.build()["today"], 120)

            # 在不 checkpoint 主库的情况下继续写入 WAL，缓存签名应立即感知变化
            con.execute("INSERT INTO steps (idx, step_type, status, metadata) VALUES (?, ?, ?, ?)",
                        (2, 15, 3, _step_meta(t_now, inp=400, out=80, cr=500, resp_id="w2", model_id=1402)))
            con.commit()
            c.scan_tokens()
            self.assertEqual(c.build()["today"], 1100)
            self.assertEqual(history.totals("antigravity_gemini"), (120, 120))
            self.assertEqual(history.totals("antigravity_claude_gpt"), (980, 980))
        finally:
            con.close()

        # 删掉会话库后，history 里已记录的每日用量不丢失，cache 中旧键被清理
        p.unlink()
        for ext in ("-wal", "-shm"):
            wp = Path(str(p) + ext)
            if wp.exists():
                wp.unlink()
        c.scan_tokens()
        self.assertEqual(c.build()["today"], 1100)
        self.assertFalse(any(k.startswith("antigravity") for k in cache.data))

    def _branched(self):
        """原会话 + 两个分支：分支把原会话的记录整份复制过去，再各自往下走。返回 (昨天, 今天) 的日期。"""
        t_now = int(time.time())
        t_yest = t_now - 86400
        shared = [
            (1, 15, 3, _step_meta(t_yest, inp=300, out=40, cr=660, resp_id="s1", model_id=1532)),   # 昨天 Gemini 1000
            (2, 15, 3, _step_meta(t_now, inp=500, out=100, cr=1400, resp_id="s2", model_id=1559)),  # 今天 Gemini 2000
            (3, 15, 3, _step_meta(t_now, inp=200, out=100, resp_id="", model_id=1402)),             # 今天 Claude 300，没有响应 ID
        ]
        for name, own in (("a-origin.db", None), ("b-branch.db", "b4"), ("c-branch.db", "c4")):
            rows = shared + ([(4, 15, 3, _step_meta(t_now, inp=10, out=40, resp_id=own, model_id=1532))] if own else [])
            self._create_db(name, rows)[1].close()
        return ag.local_date(t_yest), ag.local_date(t_now)

    def _collector(self):
        cache = FileCache(str(self.data / "cache.json"))
        history = History(str(self.data / "history.json"))
        c = ag.AntigravityCollector(str(self.data), home=str(self.home), find=lambda h: [],
                                    call=FakeService(), cache=cache, history=history)
        return c, cache, history

    def test_branched_conversations_count_shared_requests_once(self):
        yest, today = self._branched()
        c, cache, history = self._collector()
        for _ in range(2):  # 第二遍全部走缓存，结果一样
            c.scan_tokens()
            self.assertEqual(history.totals("antigravity"), (2400, 3400))  # 今天 2000 + 300 + 50 + 50
            self.assertEqual(history.totals("antigravity_gemini"), (2100, 3100))
            self.assertEqual(history.totals("antigravity_claude_gpt"), (300, 300))
        self.assertEqual(history.day("antigravity_gemini", yest), {"total": 1000, "fresh": 340})
        self.assertEqual(sum(k.startswith("antigravity3:") for k in cache.data), 3)

        # 原会话删掉后，分支里还有同样的记录，用量不变
        (self.conv / "a-origin.db").unlink()
        c.scan_tokens()
        self.assertEqual(history.totals("antigravity"), (2400, 3400))

    def test_history_inflated_by_branches_corrected_once(self):
        yest, today = self._branched()
        c, cache, history = self._collector()
        old_day = "2026-01-02"  # 会话库早已删掉的一天，没有依据可扣，原样保留
        history.merge("antigravity", {old_day: {"total": 777, "fresh": 70}, yest: {"total": 3000, "fresh": 1020},
                                      today: {"total": 7000, "fresh": 2800}})
        history.merge("antigravity_gemini", {yest: {"total": 3500, "fresh": 1200},   # 多出的 500 来自已删掉的会话，要留着
                                             today: {"total": 4050, "fresh": 1250}})  # 旧版没来得及算第三份
        history.merge("antigravity_claude_gpt", {today: {"total": 900, "fresh": 900}})
        cache.data["antigravity2:x"] = {}
        c.scan_tokens()
        self.assertEqual(history.day("antigravity", old_day), {"total": 777, "fresh": 70})
        self.assertEqual(history.day("antigravity", yest), {"total": 1000, "fresh": 340})
        self.assertEqual(history.day("antigravity", today), {"total": 2400, "fresh": 1000})
        self.assertEqual(history.day("antigravity_gemini", yest), {"total": 1500, "fresh": 520})
        self.assertEqual(history.day("antigravity_gemini", today), {"total": 2100, "fresh": 700})
        self.assertEqual(history.day("antigravity_claude_gpt", today), {"total": 300, "fresh": 300})
        self.assertNotIn("antigravity2:x", cache.data)

        # 只扣一次：重启后再扫不会继续减
        c2, _, history2 = self._collector()
        c2.scan_tokens()
        self.assertEqual(history2.day("antigravity_gemini", yest), {"total": 1500, "fresh": 520})
        self.assertEqual(history2.day("antigravity", today), {"total": 2400, "fresh": 1000})

    def test_correction_waits_until_every_db_is_readable(self):
        yest, today = self._branched()
        c, _, history = self._collector()
        history.merge("antigravity", {yest: {"total": 3000, "fresh": 1020}})
        real = ag.parse_conv_db

        def locked(path):
            if path.endswith("c-branch.db"):
                raise sqlite3.OperationalError("database is locked")
            return real(path)

        with patch.object(ag, "parse_conv_db", locked):
            c.scan_tokens()
        self.assertEqual(history.day("antigravity", yest)["total"], 3000)  # 少读一个库，多算了几份还说不准，先不扣
        c.scan_tokens()
        self.assertEqual(history.day("antigravity", yest)["total"], 1000)


if __name__ == "__main__":
    unittest.main()
