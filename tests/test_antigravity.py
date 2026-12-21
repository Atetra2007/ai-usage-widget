"""Antigravity 额度：全部用临时目录和假的本机服务，不读真实的 hub 文件，也不发请求。
返回内容的结构照 Antigravity 2.41 实际返回的样子（去掉了账号信息）。"""
import json
import os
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

    def test_pick_least_left(self):
        g = [{"five_hour": {"used": 10}}, {"five_hour": {"used": 60}}, {"weekly": {"used": 30}}]
        self.assertEqual(ag.pick(g), 1)
        self.assertEqual(ag.pick([{"five_hour": {"used": 0}}, {"five_hour": {"used": 0}}]), 0)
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

    def test_poll_builds_groups_and_picks_least_left(self):
        c = self.make(FakeService(summary(gem5=0.9, other5=0.3)))
        c.poll()
        st = c.build()
        self.assertTrue(st["ok"] and st["running"])
        self.assertIsNone(st["error"])
        self.assertEqual([g["name"] for g in st["groups"]], ["Gemini", "Claude · GPT"])
        self.assertEqual(st["main"], 1)
        self.assertEqual(st["group"], "Claude · GPT")
        self.assertAlmostEqual(st["five_hour"]["used"], 70.0)
        self.assertEqual(st["five_hour"]["window_minutes"], 300)
        self.assertIsNotNone(st["five_hour"]["pace"])
        self.assertAlmostEqual(st["groups"][0]["weekly"]["used"], 2.5)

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

    def test_icon_shows_least_left_group_and_lists_the_other(self):
        import tray
        for lang in ("zh", "en"):
            L = tray.T[lang]
            spec = tray.quota_item("antigravity", self.state(other5=0.4), L)
            self.assertEqual(spec["pct"], 40)
            lines = spec["tip"].split("\n")
            self.assertEqual(lines[0], "Antigravity · Claude · GPT  40%")
            self.assertIn("Gemini  90%", lines)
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


if __name__ == "__main__":
    unittest.main()
