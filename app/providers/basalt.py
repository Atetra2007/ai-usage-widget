"""本地模型：Basalt 推理服务（默认 http://127.0.0.1:8080，安装在 D:\\AI\\Basalt）。

- 实时状态直接轮询 HTTP：/health（是否 Basalt、模型名、上下文、加载状态和进度）、/slots（是否在生成、实时速度、已生成 token）。
  都是只读 GET，超时很短，并且绕过系统代理（开着 Clash 时 127.0.0.1 也可能被代理）。
- 每日 token 和「最近一次」从服务日志 logs\\service-*.out.log 里取（Basalt 自己不持久化）。日志行没有时间戳：
  第一次读到的整份文件按文件名里的日期记，之后跟踪到的新行按读到的时刻记；每个文件读到哪了记在 FileCache 里，重启后接着读。
- BasaltControl 是加载 / 卸载按钮：加载 = scripts\\start.ps1 -NoBrowser，卸载 = scripts\\stop.ps1；
  服务开着但模型被卸载了时先试一次 POST /v1/load（服务端可能只允许它自带的页面调用，被拒就提示「下次请求时自动加载」）。
"""
import glob
import json
import os
import re
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque

from .common import NO_WINDOW, History, now, today  # noqa: F401

DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_DIR = r"D:\AI\Basalt"
TIMEOUT = 0.4           # 秒：轮询不能卡住采集线程
DOWN_RETRY = 5          # 秒：服务没开时多久再探一次
LOAD_TIMEOUT = 600      # 秒：冷启动约 2~3 分钟，留足余量

RE_REQ = re.compile(r"\[server\] request prompt (\d+) cached (\d+) output (\d+).*?decode ([\d.]+) tok/s")
RE_DONE = re.compile(r"\[server\] s\d+ done .*?tg=(\d+) ([\d.]+)t/s(?: acc=(\d+)%)?")
RE_FNAME = re.compile(r"service-(\d{4})(\d\d)(\d\d)-\d{6}\.out\.log$", re.I)

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 不走代理


def get_json(url, timeout=TIMEOUT, opener=None):
    with (opener or _OPENER).open(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def probe(url=DEFAULT_URL, timeout=TIMEOUT, opener=None):
    """/health 是 Basalt 的就返回它，否则 None（连不上、不是 Basalt 都算）。"""
    try:
        h = get_json(url.rstrip("/") + "/health", timeout, opener)
    except Exception:
        return None
    return h if isinstance(h, dict) and h.get("service") == "basalt" else None


def installed(root):
    return bool(root) and os.path.isfile(os.path.join(root, "scripts", "start.ps1"))


def detect(url=DEFAULT_URL, root=DEFAULT_DIR):
    if probe(url) or installed(root) or glob.glob(os.path.join(root or "", "logs", "service-*.out.log")):
        return {"status": "ok", "sources": [{"name": "Basalt", "path": root or url}]}
    return {"status": "missing", "sources": []}


def config_model(root):
    """config\\daily.json 里的模型别名和文件大小：服务没开时也知道「加载」加载的是谁。"""
    try:
        with open(os.path.join(root, "config", "daily.json"), "r", encoding="utf-8-sig") as f:
            m = (json.load(f).get("models") or [{}])[0]
    except Exception:
        return None, 0
    path = m.get("model") or ""
    size = 0
    try:
        if os.path.isfile(path):
            size = os.path.getsize(path)
    except OSError:
        pass
    return m.get("alias") or (os.path.splitext(os.path.basename(path))[0] or None), size


def _file_date(fp):
    m = RE_FNAME.search(os.path.basename(fp))
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else today()


class _Stat:
    """FileCache 按 size/mtime 判断是否命中；读到哪了的状态自己管，所以给个固定的。"""
    st_size = 0
    st_mtime = 0


class BasaltCollector:
    """对外和 LocalCollector 一样：tick() / build(gpu) / full_scan()，还有 port、slots_status。"""

    def __init__(self, url, root, cache, history, opener=None):
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.root = root or DEFAULT_DIR
        self.cache = cache
        self.history = history
        self.opener = opener
        m = re.search(r":(\d+)", self.url.split("//")[-1])
        self.port = int(m.group(1)) if m else None
        self.health = None
        self.up = False
        self._down_at = 0
        self.slots_status = "unknown"
        self.model = config_model(self.root)[0]
        self.ctx = None
        self.loaded = False
        self.loading = False
        self.percent = None
        self._busy, self._spd = False, 0.0
        self.is_gen = False
        self.cur = 0.0
        self.generated = 0
        self.last = None
        self._gen_seen = 0
        self._snap = None          # 生成中最后一次的 (速度, 已生成)：日志读不到时当「最近一次」
        self.cur_file = None
        self.timeline = deque([0.0] * 90, maxlen=90)
        self._last_full = 0

    # ---------------------------------------------------------- 日志：每日 token 和最近一次
    def _files(self):
        return sorted(glob.glob(os.path.join(self.root, "logs", "service-*.out.log")))

    def _current(self, files):
        try:
            with open(os.path.join(self.root, "service.json"), "r", encoding="utf-8-sig") as f:
                p = json.load(f).get("stdout")
            if p and os.path.exists(p):
                return os.path.normcase(os.path.abspath(p))
        except Exception:
            pass
        return os.path.normcase(os.path.abspath(files[-1])) if files else None

    def _state(self, fp):
        v = self.cache.get("basalt:" + fp, _Stat)
        return v if isinstance(v, dict) else {"offset": 0, "daily": {}, "last": None}

    def parse(self, text, day, daily, last=None, pending=None):
        """解析一段日志：request 行计入 daily[day]；done 行的接受率挂到紧跟着的 request 行上。"""
        acc = pending
        for line in text.splitlines():
            if "] request prompt" in line:
                m = RE_REQ.search(line)
                if not m:
                    continue
                prompt, out, spd = int(m.group(1)), int(m.group(3)), float(m.group(4))
                d = daily.setdefault(day, {"total": 0, "output": 0, "count": 0})
                d["total"] += prompt + out
                d["output"] += out
                d["count"] += 1
                last = {"speed": round(spd, 1), "tokens": out, "prompt": prompt, "ts": now(), "draft": acc}
                acc = None
            elif " done " in line:
                m = RE_DONE.search(line)
                if m:
                    acc = int(m.group(3)) if m.group(3) else None
        return last, acc

    def _read(self, fp, live_day=None):
        """把 fp 从上次读到的位置读到最后一个完整行。第一次读按文件名日期记，之后按读到的那天记。"""
        try:
            size = os.path.getsize(fp)
        except OSError:
            return None
        s = self._state(fp)
        if size < s["offset"]:  # 文件被重写了
            s = {"offset": 0, "daily": {}, "last": None}
        if size > s["offset"]:
            try:
                with open(fp, "rb") as f:
                    f.seek(s["offset"])
                    chunk = f.read()
            except OSError:
                return s
            nl = chunk.rfind(b"\n")
            if nl >= 0:
                day = _file_date(fp) if s["offset"] == 0 else (live_day or today())
                daily = {k: dict(v) for k, v in s["daily"].items()}
                last, pend = self.parse(chunk[:nl + 1].decode("utf-8", errors="replace"), day, daily,
                                        s.get("last"), s.get("pending"))
                s = {"offset": s["offset"] + nl + 1, "daily": daily, "last": last, "pending": pend}
                self.cache.put("basalt:" + fp, _Stat, s)
        return s

    def _all_files(self):
        files = [os.path.normcase(os.path.abspath(p)) for p in self._files()]
        cur = self._current(files)
        if cur and cur not in files:
            files.append(cur)
        return files, cur

    def _merged_daily(self, files):
        merged = defaultdict(lambda: {"total": 0, "output": 0, "count": 0})
        for fp in files:
            for day, vals in self._state(fp)["daily"].items():
                for k in ("total", "output", "count"):
                    merged[day][k] += vals.get(k, 0)
        return merged

    def full_scan(self):
        files, cur = self._all_files()
        for fp in files:
            self._read(fp)
        self.cache.prune("basalt:", {"basalt:" + fp for fp in files})
        self.history.merge("local", self._merged_daily(files))
        if cur != self.cur_file:
            self.cur_file = cur
            s = self._state(cur) if cur else None
            if s and s.get("last"):
                self.last = s["last"]
        self._last_full = now()

    def _tail(self):
        if not self.cur_file:
            return
        before = self._state(self.cur_file)
        s = self._read(self.cur_file)
        if s and s["offset"] != before["offset"]:
            if s.get("last"):
                self.last = s["last"]
            if s["daily"] != before["daily"]:
                self.history.merge("local", self._merged_daily(self._all_files()[0]))

    # ---------------------------------------------------------- HTTP
    def _poll(self):
        t = now()
        if not self.up and t - self._down_at < DOWN_RETRY:
            return
        try:
            h = get_json(self.url + "/health", TIMEOUT, self.opener)
            if not isinstance(h, dict) or h.get("service") != "basalt":
                raise ValueError("not basalt")
        except Exception as e:
            if self.is_gen and self._snap:
                self._slots([])  # 生成到一半服务没了：把看到的记成最近一次
            self.up, self.health, self._down_at = False, None, t
            self.loaded = self.loading = False
            self.percent = None
            self.slots_status = f"down {type(e).__name__}"
            self._slots(None)
            return
        self.up, self.health = True, h
        self.model = h.get("model") or self.model
        self.ctx = h.get("max_context") or self.ctx
        self.loaded, self.loading = bool(h.get("loaded")), bool(h.get("loading"))
        p = h.get("percent")
        self.percent = round(float(p)) if isinstance(p, (int, float)) and self.loading else None
        if not self.loaded:
            self.slots_status = "unloaded"
            self._slots(None)
            return
        try:
            slots = get_json(self.url + "/slots", TIMEOUT, self.opener)
            if not isinstance(slots, list):
                raise ValueError("not a list")
            self.slots_status = "ok"
        except Exception as e:
            self.slots_status = f"err {type(e).__name__}"
            slots = None
        self._slots(slots)

    def _slots(self, slots):
        busy, spd, gen, ctx = False, 0.0, 0, None
        for sl in slots or []:
            if not isinstance(sl, dict):
                continue
            ctx = ctx or sl.get("n_ctx")
            if sl.get("is_processing"):
                busy = True
                spd += float(sl.get("tok_s") or 0)
                gen += int(sl.get("generated") or 0)
        if ctx and not self.ctx:
            self.ctx = ctx
        if busy:
            self._snap = (round(spd, 1), gen)
        elif self.is_gen and self._snap and slots is not None:
            # 刚生成完：先用最后看到的速度和 token 数顶上，日志里的 request 行读到后会覆盖
            if not self.last or now() - (self.last.get("ts") or 0) > 3:
                self.last = {"speed": self._snap[0], "tokens": self._snap[1], "prompt": None,
                             "ts": now(), "draft": None, "live": True}
            self._snap = None
        self._busy, self._spd, self.generated = busy, spd, gen if busy else 0

    # ---------------------------------------------------------- 每秒一次
    def tick(self):
        if now() - self._last_full > 20:
            self.full_scan()
        self._busy = False
        self._spd = 0.0
        self._poll()
        self._tail()
        t = now()
        gen, cur = self._busy, self._spd
        if gen:
            self._gen_seen = t
        elif t - self._gen_seen < 2.0 and self.up:  # 多步任务之间的短暂空档不归零
            gen, cur = True, (self.timeline[-1] if self.timeline else 0.0)
        self.is_gen = gen
        self.cur = round(cur, 1)
        self.timeline.append(self.cur)

    def build(self, gpu=None):
        td, tt = self.history.totals("local")
        to, _ = self.history.totals("local", "output")
        live = self.generated if self.is_gen else 0
        return {"ok": self.up or bool(self.cur_file), "model": self.model, "ctx": self.ctx, "loaded": self.loaded,
                "generating": self.is_gen, "speed": self.cur, "estimated": False,
                "last": self.last, "timeline": list(self.timeline),
                "today": td + live, "today_output": to + live, "total": tt + live,
                "slots": self.slots_status, "gpu": gpu, "week": self.history.last_days("local"),
                "engine": "basalt", "loading": self.loading, "percent": self.percent}


class _Script:
    """输出写到临时文件而不是管道：start.ps1 拉起的 basalt.exe 会继承句柄并一直开着，
    用管道的话读输出要等它退出，加载就永远「进行中」。"""

    def __init__(self, cmd, cwd):
        self.out = tempfile.TemporaryFile()
        self.p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=self.out, stderr=subprocess.STDOUT,
                                  creationflags=NO_WINDOW)

    def poll(self):
        return self.p.poll()

    def fail_text(self):
        try:
            self.out.seek(0)
            lines = self.out.read().decode("utf-8", errors="replace").strip().splitlines()
        except Exception:
            return ""
        for ln in reversed(lines):  # PowerShell 报错：最后几行里第一句有内容的
            ln = ln.strip().lstrip("+ ").strip()
            if ln and not ln.startswith(("CategoryInfo", "FullyQualifiedErrorId", "At ", "~")):
                return ln[:160]
        return ""


class BasaltControl:
    """加载 / 卸载按钮。build() 和 LMControl.build() 同样形状。"""

    def __init__(self, url, root, opener=None, runner=None):
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.root = root or DEFAULT_DIR
        self.opener = opener
        self.runner = runner or self._ps
        self.lock = threading.Lock()
        self.busy = None
        self.busy_since = None
        self.target = None
        self.server = False
        self.loaded_model = None
        self.loading = False
        self.percent = None
        self.error = None
        self.last_load = None
        self.key, self.size = config_model(self.root)
        self._load_since = None

    def _ps(self, script, *args):
        """后台运行 Basalt 自带的脚本，返回 _Script（poll() / fail_text()）。"""
        p = os.path.join(self.root, "scripts", script)
        if not os.path.isfile(p):
            raise RuntimeError("no_basalt")
        return _Script(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", p, *args], self.root)

    def _script(self, proc, until=None, timeout=LOAD_TIMEOUT):
        """等脚本：until(health) 成立就算完成（加载时服务就绪即可，不必等脚本退出）；
        否则等脚本自己退出。期间每秒读一次 /health，加载进度就跟着更新。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            h = self._health()
            if until and until(h):
                return
            rc = proc.poll()
            if rc is not None:
                if rc != 0:
                    raise RuntimeError(proc.fail_text() or f"exit {rc}")
                if not until:
                    return
            time.sleep(1)
        raise RuntimeError("timeout")

    def _health(self):
        try:
            h = get_json(self.url + "/health", TIMEOUT * 2, self.opener)
        except Exception:
            h = None
        if not isinstance(h, dict) or h.get("service") != "basalt":
            self.server, self.loaded_model, self.loading, self.percent = False, None, False, None
            return None
        self.server = True
        self.key = h.get("model") or self.key
        self.loaded_model = self.key if h.get("loaded") else None
        self.loading = bool(h.get("loading"))
        if self.loading and not self._load_since:
            self._load_since = time.time()  # 别处（自带页面、第一个请求）触发的加载也计时
        elif not self.loading:
            self._load_since = None
        p = h.get("percent")
        self.percent = round(float(p)) if isinstance(p, (int, float)) and self.loading else None
        return h

    def poll(self):
        if not self.busy:
            self._health()

    def refresh_models(self, force=False):
        return False  # 只有一个模型，不用列

    def _post(self, path):
        r = urllib.request.Request(self.url + path, data=b"{}", method="POST",
                                   headers={"Content-Type": "application/json"})
        with (self.opener or _OPENER).open(r, timeout=30) as resp:
            resp.read()

    def _wait(self, cond, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            h = self._health()
            if cond(h):
                return True
            time.sleep(1)
        return False

    def _run(self, kind, fn):
        with self.lock:
            if self.busy:
                return False
            self.busy, self.busy_since, self.error = kind, time.time(), None
            self.target = self.key if kind == "loading" else None

        def work():
            try:
                fn()
            except subprocess.TimeoutExpired:
                self.error = "timeout"
            except Exception as e:  # noqa
                self.error = str(e)[:160] or type(e).__name__
            finally:
                self._health()
                self.busy, self.target = None, None
        threading.Thread(target=work, daemon=True).start()
        return True

    def load(self, key=None):
        def fn():
            t0 = time.time()
            h = self._health()
            if h and h.get("loaded"):
                return
            if h:  # 服务开着、模型被卸载了：试一下 /v1/load
                if not h.get("loading"):
                    try:
                        self._post("/v1/load")
                    except Exception:
                        raise RuntimeError("basalt_lazy")
            if h:
                if not self._wait(lambda x: bool(x and x.get("loaded")), LOAD_TIMEOUT):
                    raise RuntimeError("timeout")
            else:
                self._script(self.runner("start.ps1", "-NoBrowser"), until=lambda x: bool(x and x.get("loaded")))
            self.last_load = round(time.time() - t0, 1)
        return self._run("loading", fn)

    def unload(self):
        def fn():
            if not self._health():
                return
            self._script(self.runner("stop.ps1"), timeout=90)
            self._wait(lambda x: x is None, 30)
        return self._run("unloading", fn)

    def build(self):
        loaded = [self.loaded_model] if self.loaded_model else []
        models = [{"key": self.key, "name": self.key, "size": self.size or 0, "quant": "", "params": "",
                   "loaded": bool(loaded)}] if self.key else []
        state = self.busy or ("loading" if self.loading else "loaded" if loaded else "unloaded")
        since = self.busy_since if self.busy else self._load_since
        return {"state": state, "server": self.server, "key": self.target or (loaded[0] if loaded else None),
                "target": self.target or (self.key if self.loading else None), "last": self.key, "loaded": loaded,
                "models": models, "listing": False,
                "elapsed": round(time.time() - since) if since else None,
                "last_load": self.last_load, "error": self.error, "percent": self.percent, "engine": "basalt"}
