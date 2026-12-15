"""Basalt 采集器和加载 / 切换 / 卸载控制器的测试：HTTP 是假的，日志是临时目录里的样例，不碰真实的 Basalt。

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

QWEN, FLASH = "qwen4-35b-a3b-abliterated-mxfp8", "flash-next-uncensored"
HEALTH = {"status": "ok", "max_context": 65536, "model": QWEN, "loaded": True,
          "loading": False, "service": "basalt", "percent": None, "swap": None}
IDLE = [{"id": 0, "n_ctx": 65536, "is_processing": False, "state": "idle", "tok_s": 0.0, "generated": 0,
         "prompt_tokens": 0, "ctx_used": 0, "ttft_s": None, "drafts_offered": None, "drafts_accepted": None}]
TODAY = datetime.now().strftime("%Y-%m-%d")


def busy(tok_s, generated):
    return [dict(IDLE[0], is_processing=True, state="generating", tok_s=tok_s, generated=generated)]


def models(**status):
    """/v1/models 的真实格式（只留用到的字段）：models(qwen="loaded", flash="unloaded")。"""
    ids = {"qwen": QWEN, "flash": FLASH}
    data = [{"id": ids[k], "object": "model", "owned_by": "basalt", "status": {"value": v}, "context_length": 65536}
            for k, v in status.items()]
    return {"object": "list", "data": data, "models": data}


# v0.7.3 日志里的真实行：request 行先打、里面的 output 和 decode 是 0；真实数字在后面的 done 行
NEW_REQ = ("[server] request prompt 453 cached 0 output 0 prompt_read 570 ms total 570 ms "
           "prefill 794.5 tok/s decode 0.0 tok/s\n")
NEW_DONE = ("[server] s1 done  pp=453/0c 0.6s  tg=76 39.2t/s acc=36% dl=1.7  ttft=1.7s  end=stop  "
            "hit=81.0%  pcie=0.0%\n")
NEW_REQ2 = ("[server] request prompt 32 cached 0 output 0 prompt_read 153 ms total 153 ms "
            "prefill 208.9 tok/s decode 0.0 tok/s\n")
NEW_DONE2 = ("[server] s1 done  pp=32/0c 0.2s  tg=22 130.6t/s acc=100% dl=4.4  ttft=0.2s  end=stop  "
             "hit=84.0%  pcie=0.0%\n")
NEW_NOISE = ("[server] loading qwen4-35b-a3b-abliterated-mxfp8 (1 waiting)\n"
             "[server] swap: qwen4-35b-a3b-abliterated-mxfp8 ready in 18.0 s\n"
             "[server] live | s1 tg=1/1200 | total 0t/s\n"
             "[server] thinking budget 672 tokens, output cap 1200 (answer-room auto)\n"
             "[server] model unloaded, the next request loads it\n")
# v0.3.2 日志里的真实行：done 行在前，request 行在后
OLD_DONE = "[server] s1 done  pp=74/0c 0.6s  tg=260 129.5t/s acc=76%  ttft=0.7s  end=stop  hit=77.0%  pcie=0.0%\n"
OLD_REQ = ("[server] request prompt 74 cached 0 output 260 prompt_read 642 ms total 2650 ms "
           "prefill 115.3 tok/s decode 129.5 tok/s\n")
OLD_DONE_RATE = ("[server] s1 done  pp=1200/0c 2.1s 571t/s  tg=300 120.0t/s acc=70%  ttft=2.2s  end=stop  "
                 "hit=80.0%  pcie=0.0%\n")
ZERO_DONE = "[server] s1 done  pp=40/0c 0.3s  tg=0  ttft=0.3s  end=cancelled  hit=58.0%  pcie=0.0%\n"
OLD_NOISE = ("[server] ready    http://127.0.0.1:8080/v1  openai+anthropic  stats http://127.0.0.1:8080/\n"
             "[server] live | s1 tg=120/2048 131.2t/s | total 131.2t/s\n")


class FakeOpener:
    """按路径返回设好的 JSON；值是异常就抛出、是函数就用请求体调用它；routes 为 None = 服务没开。"""

    def __init__(self, routes=None):
        self.routes = routes
        self.calls = []

    def open(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        path = "/" + url.split("//", 1)[-1].split("/", 1)[-1]
        method = "GET" if isinstance(req, str) else req.get_method()
        body = None if isinstance(req, str) or req.data is None else json.loads(req.data.decode())
        self.calls.append((method, path, body))
        if self.routes is None:
            raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        v = self.routes.get((method, path), self.routes.get(path) if method == "GET" else None)
        if callable(v):
            v = v(body)
        if isinstance(v, Exception):
            raise v
        if v is None:
            raise urllib.error.HTTPError(url, 404, "nf", {}, io.BytesIO(b'{"error": {"message": "not found"}}'))
        return io.BytesIO(json.dumps(v).encode())


def http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b'{"error": {"message": "nope"}}'))


class FakeProc:
    """_Script 的替身：rc=None 表示脚本还在跑（像启动脚本拉起服务后那样）。"""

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
        for d in ("logs", "scripts", "config", "models"):
            os.makedirs(os.path.join(self.root, d))
        self.qwen_file = self.blob("qwen.basalt", 3000)
        self.flash_file = self.blob("flash.basalt", 5000)
        self.write("config/daily.json", {"models": [{"model": self.flash_file, "alias": FLASH}]})
        self.write("config/dual.json", {"models": [{"model": self.qwen_file, "alias": QWEN},
                                                   {"model": self.flash_file, "alias": FLASH}],
                                        "server": {"host": "127.0.0.1", "port": 8080, "lazy": True}})
        self.cache = FileCache(os.path.join(self.tmp, "cache.json"))
        self.history = History(os.path.join(self.tmp, "history.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def blob(self, name, size):
        p = os.path.join(self.root, "models", name)
        with open(p, "wb") as f:
            f.write(b"\0" * size)
        return p

    def write(self, rel, obj, mtime=None):
        p = os.path.join(self.root, *rel.split("/"))
        with open(p, "w", encoding="utf-8-sig") as f:
            json.dump(obj, f)
        if mtime:
            os.utime(p, (mtime, mtime))
        return p

    def log(self, name, text, mode="a"):
        p = os.path.join(self.root, "logs", name)
        with open(p, mode, encoding="utf-8", newline="\n") as f:
            f.write(text)
        return p

    def dual_state(self, stdout, mtime=None, port=8080):
        """guarded_server.py 写的 dual-<端口>.json。"""
        return self.write(f"dual-{port}.json", {"pid": 1, "config": os.path.join(self.root, "config", "dual.json"),
                                                "port": port, "stdout": stdout}, mtime)

    def old_state(self, stdout, mtime=None):
        """旧的 start.ps1 写的 service.json。"""
        return self.write("service.json", {"pid": 1, "config": os.path.join(self.root, "config", "daily.json"),
                                           "stdout": stdout}, mtime)

    def collector(self, routes):
        self.op = FakeOpener(routes)
        return basalt.BasaltCollector("http://127.0.0.1:8080", self.root, self.cache, self.history, opener=self.op)

    def totals(self, hist=None):
        return {k: v["total"] for k, v in (hist or self.history).data.get("local", {}).items()}


class TestParse(Base):
    def test_new_format_counts_done_lines(self):
        daily = {}
        last = basalt.BasaltCollector.parse(NEW_NOISE + NEW_REQ + NEW_DONE + NEW_REQ2 + NEW_DONE2, "2026-12-15", daily)
        self.assertEqual(daily["2026-12-15"], {"total": 453 + 76 + 32 + 22, "output": 98, "count": 2})
        self.assertEqual((last["speed"], last["tokens"], last["prompt"], last["draft"]), (130.6, 22, 32, 100))

    def test_old_format_still_works(self):
        daily = {}
        last = basalt.BasaltCollector.parse(OLD_NOISE + OLD_DONE + OLD_REQ, "2026-11-12", daily)
        self.assertEqual(daily["2026-11-12"], {"total": 334, "output": 260, "count": 1})
        self.assertEqual((last["speed"], last["tokens"], last["prompt"], last["draft"]), (129.5, 260, 74, 76))

    def test_done_variants(self):
        daily = {}
        last = basalt.BasaltCollector.parse(OLD_DONE_RATE, "d", daily)
        self.assertEqual((last["prompt"], last["tokens"], last["speed"], last["draft"]), (1200, 300, 120.0, 70))
        last = basalt.BasaltCollector.parse(ZERO_DONE, "d", daily)  # 没生成出东西：只有 tg=0
        self.assertEqual((last["prompt"], last["tokens"], last["speed"], last["draft"]), (40, 0, 0.0, None))
        self.assertEqual(daily["d"], {"total": 1500 + 40, "output": 300, "count": 2})


class TestLogs(Base):
    def test_dual_logs_found_and_current_from_dual_state(self):
        old = self.log("service-20261203-005644.out.log", OLD_DONE + OLD_REQ)
        a = self.log("dual-8080-20261215-094640.out.log", NEW_REQ + NEW_DONE)
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_REQ2 + NEW_DONE2)
        self.log("dual-18080-20261215-092134.out.log", NEW_REQ + NEW_DONE)  # 别的端口上的测试实例：不算
        self.old_state(old, mtime=time.time() - 86400 * 12)                 # 过期的 service.json
        self.dual_state(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(c.cur_file, os.path.normcase(os.path.abspath(cur)))
        self.assertEqual(self.totals(), {"2026-12-03": 334, "2026-12-15": 529 + 54})
        self.assertEqual(c.last["tokens"], 22)
        self.assertTrue(os.path.exists(a))

    def test_newer_service_json_wins(self):
        """又改回旧的 start.ps1 运行时，service.json 比 dual-8080.json 新，以它为准。"""
        dual = self.log("dual-8080-20261215-095056.out.log", NEW_REQ + NEW_DONE)
        svc = self.log("service-20261216-080000.out.log", OLD_DONE + OLD_REQ)
        self.dual_state(dual, mtime=time.time() - 3600)
        self.old_state(svc)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(c.cur_file, os.path.normcase(os.path.abspath(svc)))

    def test_no_state_uses_newest_by_start_time(self):
        self.log("service-20261203-005644.out.log", OLD_DONE + OLD_REQ)
        dual = self.log("dual-8080-20261215-095056.out.log", NEW_REQ + NEW_DONE)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(c.cur_file, os.path.normcase(os.path.abspath(dual)))

    def test_history_by_filename_then_live_by_read_day(self):
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_NOISE + NEW_REQ + NEW_DONE)
        self.dual_state(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(self.totals(), {"2026-12-15": 529})
        # 实时跟踪：新行按读到的那天（今天）记
        self.log("dual-8080-20261215-095056.out.log", NEW_REQ2 + NEW_DONE2)
        c._tail()
        expected = {"2026-12-15": 529}
        expected[TODAY] = expected.get(TODAY, 0) + 54
        self.assertEqual(self.totals(), expected)
        self.assertEqual((c.last["tokens"], c.last["draft"]), (22, 100))
        # 再全量扫一遍不会重复统计
        before = json.dumps(self.history.data, sort_keys=True)
        c.full_scan()
        c._last_full = 0
        c.tick()
        self.assertEqual(json.dumps(self.history.data, sort_keys=True), before)

    def test_request_line_alone_counts_nothing(self):
        """新版的 request 行先到、done 行还没写：不算，等 done 行。"""
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_REQ)
        self.dual_state(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(self.totals(), {})
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE)
        c._tail()
        self.assertEqual(sum(self.totals().values()), 529)

    def test_partial_line_waits(self):
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_DONE[:30])
        self.dual_state(cur)
        c = self.collector(None)
        c.full_scan()
        self.assertEqual(self.totals(), {})
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE[30:])
        c._tail()
        self.assertEqual(sum(self.totals().values()), 529)

    def test_restart_resumes_from_cache(self):
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_DONE)
        self.dual_state(cur)
        self.collector(None).full_scan()
        self.cache.save()
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE2)
        hist2 = History(os.path.join(self.tmp, "history2.json"))
        c2 = basalt.BasaltCollector("http://x:8080", self.root, FileCache(os.path.join(self.tmp, "cache.json")),
                                    hist2, opener=FakeOpener(None))
        c2.full_scan()
        # 重启后接着上次的位置读：旧的那条还在文件名那天，只有新增的那条按今天记
        expected = {"2026-12-15": 529}
        expected[TODAY] = expected.get(TODAY, 0) + 54
        self.assertEqual(self.totals(hist2), expected)

    def test_resumed_old_file_dates_by_last_write(self):
        """真实情况：上次只读了一半的旧日志，小组件关着的时候写完了；隔了一个月再读，剩下的算它写完的那天，不算今天。"""
        old = self.log("service-20261113-062233.out.log", OLD_DONE + OLD_REQ)
        self.old_state(old)
        self.collector(None).full_scan()
        self.log("service-20261113-062233.out.log", OLD_DONE + OLD_REQ)
        t = datetime(2026, 11, 13, 7, 30).timestamp()
        os.utime(old, (t, t))
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE)
        self.dual_state(os.path.join(self.root, "logs", "dual-8080-20261215-095056.out.log"))
        self.collector(None).full_scan()
        self.assertEqual(self.totals(), {"2026-11-13": 334 * 2, "2026-12-15": 529})

    def test_truncated_file_restarts(self):
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_DONE + NEW_DONE2)
        self.dual_state(cur)
        c = self.collector(None)
        c.full_scan()
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE2, mode="w")
        c._tail()
        self.assertEqual(c._state(c.cur_file)["offset"], len(NEW_DONE2))


class TestLive(Base):
    def test_loaded_idle(self):
        c = self.collector({"/health": HEALTH, "/slots": IDLE})
        c.tick()
        b = c.build()
        self.assertEqual((b["model"], b["ctx"], b["loaded"], b["generating"], b["speed"]), (QWEN, 65536, True, False, 0.0))
        self.assertTrue(b["ok"])
        self.assertEqual(b["slots"], "ok")
        for k in ("ok", "model", "ctx", "loaded", "generating", "speed", "estimated", "last", "timeline",
                  "today", "today_output", "total", "slots", "gpu", "week"):
            self.assertIn(k, b)

    def test_model_name_when_down_comes_from_running_config(self):
        self.dual_state(os.path.join(self.root, "logs", "none.out.log"))
        c = self.collector(None)
        c.tick()
        self.assertEqual(c.build()["model"], QWEN)  # dual.json 的第一个，不是 daily.json 的

    def test_generating_then_done(self):
        routes = {"/health": HEALTH, "/slots": busy(131.2, 120)}
        c = self.collector(routes)
        c.tick()
        b = c.build()
        self.assertTrue(b["generating"])
        self.assertEqual((b["speed"], b["timeline"][-1], b["today"]), (131.2, 131.2, 120))  # 正在生成的也算进今日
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
        cur = self.log("dual-8080-20261215-095056.out.log", NEW_NOISE)
        self.dual_state(cur)
        routes = {"/health": HEALTH, "/slots": busy(130.0, 76)}
        c = self.collector(routes)
        c.tick()
        routes["/slots"] = IDLE
        self.log("dual-8080-20261215-095056.out.log", NEW_REQ + NEW_DONE)
        c._gen_seen = 0
        c.tick()
        self.assertEqual((c.last["speed"], c.last["tokens"], c.last["prompt"], c.last["draft"]), (39.2, 76, 453, 36))

    def test_idle_unloaded_slots_empty(self):
        """空闲自动卸载后 /health loaded=false、/slots 是 []：显示未加载，不去读 /slots。"""
        c = self.collector({"/health": dict(HEALTH, loaded=False), "/slots": []})
        c.tick()
        b = c.build()
        self.assertEqual((b["loaded"], b["generating"], b["slots"]), (False, False, "unloaded"))
        self.assertNotIn("/slots", [p for _, p, _ in self.op.calls])

    def test_down_is_quiet_and_retries_later(self):
        c = self.collector(None)
        c.tick()
        b = c.build()
        self.assertFalse(b["loaded"])
        self.assertTrue(b["slots"].startswith("down"))
        n = len(self.op.calls)
        c.tick()
        self.assertEqual(len(self.op.calls), n)  # 5 秒内不再探测
        c._down_at = time.time() - 10
        self.op.routes = {"/health": HEALTH, "/slots": IDLE}
        c.tick()
        self.assertTrue(c.build()["loaded"])

    def test_loading_percent(self):
        c = self.collector({"/health": dict(HEALTH, model=FLASH, loaded=False, loading=True, percent=42.4)})
        c.tick()
        b = c.build()
        self.assertEqual((b["model"], b["loaded"], b["loading"], b["percent"]), (FLASH, False, True, 42))

    def test_not_basalt(self):
        c = self.collector({"/health": {"status": "ok"}})
        c.tick()
        self.assertFalse(c.up)
        self.assertIsNone(basalt.probe("http://127.0.0.1:8080", opener=FakeOpener({"/health": {"status": "ok"}})))
        self.assertTrue(basalt.probe("http://127.0.0.1:8080", opener=FakeOpener({"/health": HEALTH})))


class TestControl(Base):
    def ctl(self, routes, dual_script=True):
        self.op = FakeOpener(routes)
        self.ran = []
        if dual_script:
            open(os.path.join(self.root, "scripts", "dual.ps1"), "w").close()
        open(os.path.join(self.root, "scripts", "start.ps1"), "w").close()

        def runner(script, *args, **kw):
            self.ran.append((script,) + args)
            if script == "dual.ps1":       # 新版：服务起来、模型都没加载（lazy）
                self.server_up(qwen="unloaded", flash="unloaded")
            elif script == "start.ps1":    # 旧版：起来就加载配置里的那个
                self.op.routes = {"/health": dict(HEALTH, model=FLASH)}
            return FakeProc(self.rc)
        self.rc = 0
        self.dual_state(os.path.join(self.root, "logs", "x.out.log"))
        return basalt.BasaltControl("http://127.0.0.1:8080", self.root, opener=self.op, runner=runner)

    def server_up(self, **status):
        """假服务：/health 和 /v1/models 按 status 回答；POST /v1/load 把指定的换成已加载、另一个卸掉。"""
        state = dict(status)
        ids = {"qwen": QWEN, "flash": FLASH}
        self.posts = getattr(self, "posts", [])

        def health(_):
            on = [k for k, v in state.items() if v == "loaded"]
            shown = ids[on[0]] if on else QWEN
            return dict(HEALTH, model=shown, loaded=bool(on))

        def load(body):
            self.posts.append(("load", body))
            for k in state:
                state[k] = "loaded" if ids[k] == body.get("model") else "unloaded"
            return {"status": "loaded"}

        def unload(body):
            self.posts.append(("unload", body))
            for k in state:
                if body.get("model") in (None, ids[k]):
                    state[k] = "unloaded"
            return {"status": "unloaded"}
        self.state = state
        self.op.routes = {"/health": health, "/v1/models": lambda _: models(**state),
                          ("POST", "/v1/load"): load, ("POST", "/v1/unload"): unload}

    def wait(self, c):
        t0 = time.time()
        while c.busy and time.time() - t0 < 10:
            time.sleep(0.05)
        self.assertIsNone(c.busy)

    def test_build_shape_when_down_lists_config_models(self):
        c = self.ctl(None)
        c.poll()
        b = c.build()
        for k in ("state", "server", "key", "loaded", "models", "error", "last", "target", "listing", "elapsed",
                  "last_load"):
            self.assertIn(k, b)
        self.assertEqual((b["state"], b["server"], b["last"]), ("unloaded", False, QWEN))
        self.assertEqual([(m["key"], m["size"], m["loaded"]) for m in b["models"]],
                         [(QWEN, 3000, False), (FLASH, 5000, False)])  # 大小是各自的模型文件

    def test_lists_both_models_from_server(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        c.poll()
        b = c.build()
        self.assertEqual((b["state"], b["loaded"], b["key"], b["last"]), ("loaded", [QWEN], QWEN, QWEN))
        self.assertEqual([(m["key"], m["size"], m["loaded"]) for m in b["models"]],
                         [(QWEN, 3000, True), (FLASH, 5000, False)])

    def test_switch_model(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        c.poll()
        self.assertTrue(c.load(FLASH))
        self.wait(c)
        self.assertEqual(self.posts, [("load", {"model": FLASH})])
        b = c.build()
        self.assertEqual((b["state"], b["loaded"], b["last"], b["error"]), ("loaded", [FLASH], FLASH, None))
        self.assertEqual(self.ran, [])

    def test_load_last_when_idle_unloaded(self):
        """空闲自动卸载后点「加载」：加载最近用过的那个。"""
        c = self.ctl(None)
        self.server_up(qwen="unloaded", flash="loaded")
        c.poll()
        self.state["flash"] = "unloaded"
        c.poll()
        self.assertEqual(c.build()["state"], "unloaded")
        c.load()
        self.wait(c)
        self.assertEqual(self.posts, [("load", {"model": FLASH})])

    def test_already_loaded_does_nothing(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        c.load(QWEN)
        self.wait(c)
        self.assertEqual(getattr(self, "posts", []), [])

    def test_load_starts_service_then_loads(self):
        c = self.ctl(None)
        go, run = threading.Event(), c.runner
        c.runner = lambda *a, **k: (go.wait(5), run(*a, **k))[1]
        self.assertTrue(c.load(FLASH))
        b = c.build()
        self.assertEqual((b["state"], b["target"]), ("loading", FLASH))
        self.assertFalse(c.load())  # 加载中再点不会重复启动
        go.set()
        self.wait(c)
        self.assertEqual(self.ran, [("dual.ps1", "start", "-NoBrowser")])
        self.assertEqual(self.posts, [("load", {"model": FLASH})])
        self.assertEqual(c.build()["loaded"], [FLASH])

    def test_legacy_start_script(self):
        """没有 dual.ps1 的旧安装：用 start.ps1，它启动时就加载好了，不再发 /v1/load。"""
        c = self.ctl(None, dual_script=False)
        os.remove(os.path.join(self.root, "dual-8080.json"))
        c.load(FLASH)
        self.wait(c)
        self.assertEqual(self.ran, [("start.ps1", "-NoBrowser")])
        self.assertNotIn("POST", [m for m, _, _ in self.op.calls])
        self.assertEqual(c.build()["state"], "loaded")

    def test_busy_refused(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        self.op.routes[("POST", "/v1/load")] = lambda _: http_error(409)
        c.load(FLASH)
        self.wait(c)
        self.assertEqual(c.build()["error"], "busy")

    def test_unknown_model(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        self.op.routes[("POST", "/v1/load")] = lambda _: http_error(404)
        c.load("nope")
        self.wait(c)
        self.assertEqual(c.build()["error"], "basalt_missing")

    def test_unload_only_model_keeps_service(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        c.poll()
        c.unload()
        self.wait(c)
        self.assertEqual(self.posts, [("unload", {"model": QWEN})])
        self.assertEqual(self.ran, [])  # 不跑停止脚本
        b = c.build()
        self.assertEqual((b["state"], b["server"], b["loaded"]), ("unloaded", True, []))

    def test_progress_while_switching(self):
        c = self.ctl(None)
        self.server_up(qwen="loaded", flash="unloaded")
        go = threading.Event()
        load = self.op.routes[("POST", "/v1/load")]
        self.op.routes[("POST", "/v1/load")] = lambda b: (go.wait(5), load(b))[1]
        c.poll()
        c.load(FLASH)
        time.sleep(0.2)
        self.state.update(qwen="unloaded", flash="loading")  # Basalt 先卸掉旧的，再加载新的
        self.op.routes["/health"] = lambda _: dict(HEALTH, model=FLASH, loaded=False, loading=True, percent=40)
        t0 = time.time()
        while (c.percent != 40 or c.build()["loaded"]) and time.time() - t0 < 5:
            time.sleep(0.05)
        b = c.build()
        self.assertEqual((b["state"], b["target"], b["percent"], b["loaded"]), ("loading", FLASH, 40, []))
        self.op.routes["/health"] = lambda _: dict(HEALTH, model=FLASH)
        go.set()
        self.wait(c)
        self.assertEqual(c.build()["state"], "loaded")

    def test_loading_started_elsewhere(self):
        """别处（一个请求、自带页面）触发的加载：显示加载中、目标和进度。"""
        c = self.ctl(None)
        self.server_up(qwen="unloaded", flash="loading")
        self.op.routes["/health"] = lambda _: dict(HEALTH, model=FLASH, loaded=False, loading=True, percent=37)
        c.poll()
        b = c.build()
        self.assertEqual((b["state"], b["target"], b["percent"], b["elapsed"]), ("loading", FLASH, 37, 0))

    def test_script_error_reported(self):
        c = self.ctl(None)
        c.runner = lambda *a: FakeProc(1, "Port 8080 in use. No other process was stopped.")
        c.load()
        self.wait(c)
        self.assertEqual(c.build()["error"], "Port 8080 in use. No other process was stopped.")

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
        open(os.path.join(self.root, "scripts", "dual.ps1"), "w").close()
        self.assertTrue(basalt.installed(self.root))
        self.assertEqual(basalt.start_script(self.root), ("dual.ps1", ("start", "-NoBrowser")))
        self.assertEqual(basalt.detect("http://127.0.0.1:1", self.root)["status"], "ok")
        self.assertEqual(basalt.detect("http://127.0.0.1:1", os.path.join(self.tmp, "none"))["status"], "missing")

    def test_legacy_install(self):
        open(os.path.join(self.root, "scripts", "start.ps1"), "w").close()
        self.assertEqual(basalt.start_script(self.root), ("start.ps1", ("-NoBrowser",)))

    def test_logs_only(self):
        self.log("dual-8080-20261215-095056.out.log", NEW_DONE)
        self.assertEqual(basalt.detect("http://127.0.0.1:1", self.root)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
