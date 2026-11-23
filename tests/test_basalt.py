"""Basalt 采集器和加载 / 卸载控制器的测试：HTTP 是假的，日志是临时目录里的样例，不碰真实的 Basalt。

运行：.venv\\Scripts\\python -m unittest discover -s tests -v
"""
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import basalt  # noqa: E402
from providers.common import FileCache, History  # noqa: E402

HEALTH = {"status": "ok", "max_context": 32768, "model": "flash-next-uncensored", "loaded": True,
          "loading": False, "service": "basalt", "percent": None}
IDLE = [{"id": 0, "n_ctx": 32768, "is_processing": False, "state": "idle", "tok_s": 0.0, "generated": 0,
         "prompt_tokens": 0, "ctx_used": 0, "ttft_s": None, "drafts_offered": None, "drafts_accepted": None}]


def busy(tok_s, generated):
    return [dict(IDLE[0], is_processing=True, state="generating", tok_s=tok_s, generated=generated)]


# 真实日志里的行
DONE = "[server] s1 done  pp=74/0c 0.6s  tg=260 129.5t/s acc=76%  ttft=0.7s  end=stop  hit=77.0%  pcie=0.0%\n"
REQ = ("[server] request prompt 74 cached 0 output 260 prompt_read 642 ms total 2650 ms "
       "prefill 115.3 tok/s decode 129.5 tok/s\n")
DONE2 = "[server] s1 done  pp=38/0c 0.2s  tg=17 109.3t/s acc=59%  ttft=0.2s  end=stop  hit=87.1%  pcie=0.0%\n"
REQ2 = ("[server] request prompt 38 cached 0 output 17 prompt_read 174 ms total 329 ms "
        "prefill 218.7 tok/s decode 109.3 tok/s\n")
NOISE = ("[server] ready    http://127.0.0.1:8080/v1  openai+anthropic  stats http://127.0.0.1:8080/\n"
         "[server] live | s1 tg=120/2048 131.2t/s | total 131.2t/s\n"
         "[server] thinking budget 2048 tokens, output cap 4096 (--no-answer-room disables)\n")


class FakeOpener:
    """按路径返回设好的 JSON；值是异常就抛出；routes 为 None = 服务没开。"""

    def __init__(self, routes=None):
        self.routes = routes
        self.calls = []

    def open(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        path = "/" + url.split("//", 1)[-1].split("/", 1)[-1]
        method = "GET" if isinstance(req, str) else req.get_method()
        self.calls.append((method, path))
        if self.routes is None:
            raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        v = self.routes.get((method, path), self.routes.get(path))
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO(b""))
        return io.BytesIO(json.dumps(v).encode())


class FakeProc:
    """_Script 的替身：rc=None 表示脚本还在跑（像 start.ps1 拉起服务后那样）。"""

    def __init__(self, rc=0, text=""):
        self.rc, self.text = rc, text

    def poll(self):
        return self.rc

    def fail_text(self):
        return self.text


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "Basalt")
        os.makedirs(os.path.join(self.root, "logs"))
        os.makedirs(os.path.join(self.root, "scripts"))
        os.makedirs(os.path.join(self.root, "config"))
        with open(os.path.join(self.root, "config", "daily.json"), "w", encoding="utf-8") as f:
            json.dump({"models": [{"model": "X:\\nope\\m.basalt", "alias": "flash-next-uncensored"}]}, f)
        self.cache = FileCache(os.path.join(self.tmp, "cache.json"))
        self.history = History(os.path.join(self.tmp, "history.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, name, text, mode="a"):
        p = os.path.join(self.root, "logs", name)
        with open(p, mode, encoding="utf-8", newline="\n") as f:
            f.write(text)
        return p

    def set_current(self, p):
        with open(os.path.join(self.root, "service.json"), "w", encoding="utf-8-sig") as f:
            json.dump({"pid": 1, "stdout": p}, f)

    def collector(self, routes):
        self.op = FakeOpener(routes)
        return basalt.BasaltCollector("http://127.0.0.1:8080", self.root, self.cache, self.history, opener=self.op)


class TestParse(Base):
    def test_request_and_draft(self):
        c = self.collector(None)
        daily = {}
        last, pend = c.parse(NOISE + DONE + REQ + DONE2 + REQ2, "2026-11-12", daily)
        self.assertEqual(daily["2026-11-12"], {"total": 74 + 260 + 38 + 17, "output": 277, "count": 2})
        self.assertEqual((last["speed"], last["tokens"], last["prompt"], last["draft"]), (109.3, 17, 38, 59))
        self.assertIsNone(pend)

    def test_done_without_request_carries_over(self):
        c = self.collector(None)
        daily = {}
        last, pend = c.parse(DONE, "2026-11-12", daily)
        self.assertEqual(daily, {})
        self.assertEqual(pend, 76)
        last, _ = c.parse(REQ, "2026-11-12", daily, last, pend)
        self.assertEqual(last["draft"], 76)


class TestLogs(Base):
    def test_history_by_filename_then_live_by_read_day(self):
        old = self.log("service-20261112-111607.out.log", NOISE + DONE + REQ)
        cur = self.log("service-20261113-052315.out.log", NOISE + DONE2 + REQ2)
        self.set_current(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(self.history.data["local"]["2026-11-12"]["total"], 334)
        self.assertEqual(self.history.data["local"]["2026-11-13"]["total"], 55)
        self.assertEqual(c.last["tokens"], 17)
        self.assertEqual(c.cur_file, os.path.normcase(os.path.abspath(cur)))
        # 实时跟踪：新行按读到的那天（今天）记
        self.log("service-20261113-052315.out.log", DONE + REQ)
        c._tail()
        today = datetime.now().strftime("%Y-%m-%d")
        if today != "2026-11-13":
            self.assertEqual(self.history.data["local"][today]["total"], 334)
        else:
            self.assertEqual(self.history.data["local"]["2026-11-13"]["total"], 55 + 334)
        self.assertEqual((c.last["tokens"], c.last["draft"]), (260, 76))
        # 再全量扫一遍不会重复统计
        before = json.dumps(self.history.data, sort_keys=True)
        c.full_scan()
        c._last_full = 0
        c.tick()
        self.assertEqual(json.dumps(self.history.data, sort_keys=True), before)
        self.assertTrue(os.path.exists(old))

    def test_partial_line_waits(self):
        cur = self.log("service-20261113-052315.out.log", REQ[:30])
        self.set_current(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertNotIn("2026-11-13", self.history.data.get("local", {}))
        self.log("service-20261113-052315.out.log", REQ[30:])
        c._tail()
        total = sum(v["total"] for v in self.history.data["local"].values())
        self.assertEqual(total, 334)

    def test_restart_resumes_from_cache(self):
        cur = self.log("service-20261113-052315.out.log", DONE + REQ)
        self.set_current(cur)
        self.collector(None).full_scan()
        self.cache.save()
        self.log("service-20261113-052315.out.log", DONE2 + REQ2)
        cache2 = FileCache(os.path.join(self.tmp, "cache.json"))
        hist2 = History(os.path.join(self.tmp, "history2.json"))
        c2 = basalt.BasaltCollector("http://x:8080", self.root, cache2, hist2, opener=FakeOpener(None))
        c2.full_scan()
        # 重启后接着上次的位置读：旧的那条还在文件名那天，只有新增的那条按今天记
        expected = {"2026-11-13": 334}
        today = datetime.now().strftime("%Y-%m-%d")
        expected[today] = expected.get(today, 0) + 55
        self.assertEqual({k: v["total"] for k, v in hist2.data["local"].items()}, expected)

    def test_truncated_file_restarts(self):
        cur = self.log("service-20261113-052315.out.log", DONE + REQ + REQ2)
        self.set_current(cur)
        c = self.collector(None)
        c.full_scan()
        self.log("service-20261113-052315.out.log", REQ2, mode="w")
        c._tail()
        self.assertEqual(c._state(c.cur_file)["offset"], len(REQ2))


class TestLive(Base):
    def test_loaded_idle(self):
        c = self.collector({"/health": HEALTH, "/slots": IDLE})
        c.tick()
        b = c.build()
        self.assertEqual((b["model"], b["ctx"], b["loaded"], b["generating"], b["speed"]),
                         ("flash-next-uncensored", 32768, True, False, 0.0))
        self.assertTrue(b["ok"])
        self.assertEqual(b["slots"], "ok")
        for k in ("ok", "model", "ctx", "loaded", "generating", "speed", "estimated", "last", "timeline",
                  "today", "today_output", "total", "slots", "gpu", "week"):
            self.assertIn(k, b)

    def test_generating_then_done(self):
        routes = {"/health": HEALTH, "/slots": busy(131.2, 120)}
        c = self.collector(routes)
        c.tick()
        b = c.build()
        self.assertTrue(b["generating"])
        self.assertEqual(b["speed"], 131.2)
        self.assertEqual(b["timeline"][-1], 131.2)
        self.assertEqual(b["today"], 120)  # 正在生成的也算进今日
        routes["/slots"] = busy(128.0, 250)
        c.tick()
        routes["/slots"] = IDLE
        c._gen_seen = 0
        c.tick()
        b = c.build()
        self.assertFalse(b["generating"])
        self.assertEqual(b["speed"], 0.0)
        self.assertEqual((b["last"]["speed"], b["last"]["tokens"]), (128.0, 250))  # 日志还没读到：先用 /slots 看到的

    def test_log_overrides_slot_snapshot(self):
        cur = self.log("service-20261113-052315.out.log", NOISE)
        self.set_current(cur)
        routes = {"/health": HEALTH, "/slots": busy(130.0, 250)}
        c = self.collector(routes)
        c.tick()
        routes["/slots"] = IDLE
        self.log("service-20261113-052315.out.log", DONE + REQ)
        c._gen_seen = 0
        c.tick()
        self.assertEqual((c.last["speed"], c.last["tokens"], c.last["draft"]), (129.5, 260, 76))

    def test_down_is_quiet_and_retries_later(self):
        c = self.collector(None)
        c.tick()
        b = c.build()
        self.assertFalse(b["loaded"])
        self.assertFalse(b["generating"])
        self.assertTrue(b["slots"].startswith("down"))
        n = len(self.op.calls)
        c.tick()
        self.assertEqual(len(self.op.calls), n)  # 5 秒内不再探测
        c._down_at = time.time() - 10
        self.op.routes = {"/health": HEALTH, "/slots": IDLE}
        c.tick()
        self.assertTrue(c.build()["loaded"])

    def test_loading_percent(self):
        c = self.collector({"/health": dict(HEALTH, loaded=False, loading=True, percent=42.4)})
        c.tick()
        b = c.build()
        self.assertEqual((b["loaded"], b["loading"], b["percent"]), (False, True, 42))
        self.assertNotIn(("GET", "/slots"), self.op.calls)

    def test_not_basalt(self):
        c = self.collector({"/health": {"status": "ok"}})
        c.tick()
        self.assertFalse(c.up)
        self.assertIsNone(basalt.probe("http://127.0.0.1:8080", opener=FakeOpener({"/health": {"status": "ok"}})))
        self.assertTrue(basalt.probe("http://127.0.0.1:8080", opener=FakeOpener({"/health": HEALTH})))


class TestControl(Base):
    def ctl(self, routes):
        self.op = FakeOpener(routes)
        self.ran = []

        def runner(script, *args, **kw):
            self.ran.append((script,) + args)
            if script == "start.ps1":
                self.op.routes = {"/health": HEALTH}
            elif script == "stop.ps1":
                self.op.routes = None
            return FakeProc(self.rc)
        self.rc = 0
        return basalt.BasaltControl("http://127.0.0.1:8080", self.root, opener=self.op, runner=runner)

    def wait(self, c):
        t0 = time.time()
        while c.busy and time.time() - t0 < 10:
            time.sleep(0.05)
        self.assertIsNone(c.busy)

    def test_build_shape_when_down(self):
        c = self.ctl(None)
        c.poll()
        b = c.build()
        for k in ("state", "server", "key", "loaded", "models", "error", "last", "target", "listing", "elapsed",
                  "last_load"):
            self.assertIn(k, b)
        self.assertEqual(b["state"], "unloaded")
        self.assertFalse(b["server"])
        self.assertEqual(b["last"], "flash-next-uncensored")  # 服务没开也知道加载谁（来自 config\daily.json）
        self.assertEqual([m["key"] for m in b["models"]], ["flash-next-uncensored"])

    def test_loaded(self):
        c = self.ctl({"/health": HEALTH})
        c.poll()
        b = c.build()
        self.assertEqual((b["state"], b["loaded"], b["key"]), ("loaded", ["flash-next-uncensored"], "flash-next-uncensored"))
        self.assertTrue(b["models"][0]["loaded"])

    def test_load_starts_service(self):
        c = self.ctl(None)
        go, run = threading.Event(), c.runner
        c.runner = lambda *a, **k: (go.wait(5), run(*a, **k))[1]
        self.assertTrue(c.load())
        self.assertEqual(c.build()["state"], "loading")
        self.assertFalse(c.load())  # 加载中再点不会重复启动
        go.set()
        self.wait(c)
        self.assertEqual(self.ran, [("start.ps1", "-NoBrowser")])
        b = c.build()
        self.assertEqual(b["state"], "loaded")
        self.assertIsNone(b["error"])

    def test_load_when_server_up_but_unloaded(self):
        c = self.ctl({"/health": dict(HEALTH, loaded=False)})
        hits = []

        def post_ok(path):
            hits.append(path)
            self.op.routes = {"/health": HEALTH}
        c._post = post_ok
        c.load()
        self.wait(c)
        self.assertEqual(hits, ["/v1/load"])
        self.assertEqual(self.ran, [])
        self.assertEqual(c.build()["state"], "loaded")

    def test_load_refused_gives_hint(self):
        c = self.ctl({"/health": dict(HEALTH, loaded=False),
                      ("POST", "/v1/load"): urllib.error.HTTPError("u", 403, "forbidden", {}, io.BytesIO(b""))})
        c.load()
        self.wait(c)
        self.assertEqual(c.build()["error"], "basalt_lazy")
        self.assertEqual(self.ran, [])

    def test_unload_runs_stop(self):
        c = self.ctl({"/health": HEALTH})
        c.poll()
        c.unload()
        self.wait(c)
        self.assertEqual(self.ran, [("stop.ps1",)])
        self.assertEqual(c.build()["state"], "unloaded")

    def test_loading_progress_from_health(self):
        c = self.ctl({"/health": dict(HEALTH, loaded=False, loading=True, percent=37)})
        c.poll()
        b = c.build()
        self.assertEqual((b["state"], b["percent"], b["elapsed"]), ("loading", 37, 0))

    def test_load_done_while_script_still_running(self):
        """真实情况：start.ps1 拉起的服务一直开着；服务就绪就算加载完成，不等脚本。"""
        c = self.ctl(None)
        self.rc = None
        c.load()
        self.wait(c)
        self.assertEqual(c.build()["state"], "loaded")

    def test_progress_while_loading(self):
        c = self.ctl(None)
        seen = []
        steps = iter([dict(HEALTH, loaded=False, loading=True, percent=25),
                      dict(HEALTH, loaded=False, loading=True, percent=88), HEALTH])

        def runner(script, *a):
            def nxt(*_a, **_k):
                h = next(steps, HEALTH)
                seen.append(c.build()["percent"])
                return io.BytesIO(json.dumps(h).encode())
            self.op.open = nxt
            return FakeProc(None)
        c.runner = runner
        c.load()
        self.wait(c)
        self.assertIn(25, seen + [c.percent])
        self.assertEqual(c.build()["state"], "loaded")

    def test_script_error_reported(self):
        c = self.ctl(None)
        c.runner = lambda *a: FakeProc(1, "Port 8080 is occupied. No existing service was stopped.")
        c.load()
        self.wait(c)
        self.assertEqual(c.build()["error"], "Port 8080 is occupied. No existing service was stopped.")

    def test_real_script_does_not_hang_on_inherited_handle(self):
        """真的起一个 PowerShell 脚本，它再拉起一个一直不退出的进程：_Script 不能被这个进程卡住。"""
        if os.name != "nt":
            self.skipTest("Windows only")
        p = os.path.join(self.root, "scripts", "start.ps1")
        with open(p, "w", encoding="utf-8") as f:
            f.write("Start-Process -FilePath ping -ArgumentList '-n','30','127.0.0.1' -WindowStyle Hidden "
                    "-RedirectStandardOutput (Join-Path $env:TEMP 'aiw_basalt_test.txt') -PassThru | "
                    "Select-Object -ExpandProperty Id | Set-Content (Join-Path $PSScriptRoot 'pid.txt')\n"
                    "Write-Host started\n")
        c = basalt.BasaltControl("http://127.0.0.1:8080", self.root, opener=FakeOpener(None))
        proc = c.runner("start.ps1", "-NoBrowser")
        t0 = time.time()
        while proc.poll() is None and time.time() - t0 < 30:
            time.sleep(0.2)
        try:
            self.assertEqual(proc.poll(), 0)
            self.assertLess(time.time() - t0, 25)
        finally:
            try:
                with open(os.path.join(self.root, "scripts", "pid.txt"), encoding="utf-8-sig") as f:
                    os.kill(int(f.read().strip()), 9)
            except Exception:
                pass
            proc.out.close()

    def test_missing_script(self):
        c = basalt.BasaltControl("http://127.0.0.1:8080", self.root, opener=FakeOpener(None))
        c.load()
        t0 = time.time()
        while c.busy and time.time() - t0 < 10:
            time.sleep(0.05)
        self.assertEqual(c.build()["error"], "no_basalt")


class TestDetect(Base):
    def test_installed(self):
        self.assertFalse(basalt.installed(self.root))
        open(os.path.join(self.root, "scripts", "start.ps1"), "w").close()
        self.assertTrue(basalt.installed(self.root))
        self.assertEqual(basalt.detect("http://127.0.0.1:1", self.root)["status"], "ok")
        self.assertEqual(basalt.detect("http://127.0.0.1:1", os.path.join(self.tmp, "none"))["status"], "missing")


if __name__ == "__main__":
    unittest.main()
