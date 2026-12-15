"""本地模型：Basalt 推理服务（默认 http://127.0.0.1:8080，安装在 D:\\AI\\Basalt）。

- 实时状态直接轮询 HTTP：/health（是否 Basalt、当前模型、上下文、加载状态和进度）、/slots（是否在生成、实时速度、
  已生成 token）、/v1/models（配置里的全部模型和各自是否已加载）。都是只读 GET，超时很短，并且绕过系统代理
  （开着 Clash 时 127.0.0.1 也可能被代理）。
- 每日 token 和「最近一次」从服务日志里取（Basalt 不按天记）：dual.ps1 启动的是 logs\\dual-<端口>-*.out.log，
  旧的 start.ps1 是 logs\\service-*.out.log；正在写的那个记在 dual-<端口>.json / service.json 的 stdout 里。
  每个请求结束时打一行 `sN done  pp=提示/缓存c … tg=输出 速度t/s acc=接受率%`，新旧版本都有，只认这一行。
  日志行没有时间戳：第一次读到的整份文件按文件名里的日期记，之后新增的行按文件最后写入的那天记；
  每个文件读到哪了记在 FileCache 里，重启后接着读。
- BasaltControl 是加载 / 切换 / 卸载：服务开着时 POST /v1/load {"model": 名字}（Basalt 自己先卸掉另一个）、
  POST /v1/unload（只卸模型，服务继续开着，下次请求会自动加载）；服务没开时先运行 scripts\\dual.ps1 start
  （没有它就用旧的 scripts\\start.ps1）。这两个接口只拒绝带 Origin 的网页请求，本机程序可以调用。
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

from .common import NO_WINDOW, local_date, now, today

DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_DIR = r"D:\AI\Basalt"
TIMEOUT = 0.4           # 秒：轮询不能卡住采集线程
DOWN_RETRY = 5          # 秒：服务没开时多久再探一次
LOAD_TIMEOUT = 600      # 秒：冷启动约 2~3 分钟，留足余量
CONFIG_EVERY = 30       # 秒：配置文件（模型列表、大小）多久重读一次

# pp= 后面第一个数是全部提示 token（含缓存）；没生成出东西时只有 tg=0，没有速度
RE_DONE = re.compile(r"\[server\] s\d+ done\s+pp=(\d+)/(\d+)c\b.*?\btg=(\d+)(?: ([\d.]+)t/s)?(?: acc=(\d+)%)?")
RE_STAMP = re.compile(r"-(\d{4})(\d\d)(\d\d)-(\d{6})\.out\.log$", re.I)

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


def port_of(url):
    m = re.search(r":(\d+)", (url or DEFAULT_URL).split("//")[-1])
    return int(m.group(1)) if m else None


def start_script(root):
    """(脚本名, 参数)：有 dual.ps1（多模型）就用它，否则旧的 start.ps1；都没有返回 None。"""
    if os.path.isfile(os.path.join(root or "", "scripts", "dual.ps1")):
        return "dual.ps1", ("start", "-NoBrowser")
    if os.path.isfile(os.path.join(root or "", "scripts", "start.ps1")):
        return "start.ps1", ("-NoBrowser",)
    return None


def installed(root):
    return bool(root) and start_script(root) is not None


def detect(url=DEFAULT_URL, root=DEFAULT_DIR):
    logs = os.path.join(root or "", "logs")
    if probe(url) or installed(root) or glob.glob(os.path.join(logs, "service-*.out.log")) \
            or glob.glob(os.path.join(logs, "dual-*.out.log")):
        return {"status": "ok", "sources": [{"name": "Basalt", "path": root or url}]}
    return {"status": "missing", "sources": []}


def service_state(root, port):
    """服务的记录：dual.ps1 写 dual-<端口>.json，旧的 start.ps1 写 service.json；两个都有时用较新的那个。"""
    best, best_t = {}, -1
    for name in ([f"dual-{port}.json"] if port else []) + ["service.json"]:
        p = os.path.join(root or "", name)
        try:
            t = os.path.getmtime(p)
            with open(p, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
        except Exception:
            continue
        if isinstance(d, dict) and t > best_t:
            best, best_t = d, t
    return best


def config_models(root, port=None):
    """配置里的模型 [{key, size}]：先用服务记录里的配置文件，没有再试 dual.json、daily.json。
    服务没开时也知道有哪些模型、「加载」加载的是谁；大小按各自的模型文件算。"""
    cands = []
    cfg = service_state(root, port).get("config")
    if cfg:
        cands.append(cfg)
    cands += [os.path.join(root or "", "config", n) for n in ("dual.json", "daily.json")]
    for c in cands:
        try:
            with open(c, "r", encoding="utf-8-sig") as f:
                ms = json.load(f).get("models") or []
        except Exception:
            continue
        out = []
        for m in ms:
            if not isinstance(m, dict):
                continue
            path = m.get("model") or ""
            key = m.get("alias") or os.path.splitext(os.path.basename(path))[0]
            if not key:
                continue
            try:
                size = os.path.getsize(path) if os.path.isfile(path) else 0
            except OSError:
                size = 0
            out.append({"key": key, "size": size})
        if out:
            return out
    return []


def _stamp(fp):
    m = RE_STAMP.search(os.path.basename(fp))
    return m.group(1) + m.group(2) + m.group(3) + m.group(4) if m else ""


def _file_date(fp):
    m = RE_STAMP.search(os.path.basename(fp))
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
        self.port = port_of(self.url)
        self.health = None
        self.up = False
        self._down_at = 0
        self.slots_status = "unknown"
        cfg = config_models(self.root, self.port)
        self.model = cfg[0]["key"] if cfg else None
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
        """这个端口的服务日志：dual.ps1 的 dual-<端口>-*（不算别的端口上的测试实例）和旧的 service-*，按启动时间排。"""
        pats = ["service-*.out.log"] + ([f"dual-{self.port}-*.out.log"] if self.port else [])
        found = set()
        for p in pats:
            found.update(glob.glob(os.path.join(self.root, "logs", p)))
        return sorted(found, key=lambda p: (_stamp(p), p))

    def _current(self, files):
        p = service_state(self.root, self.port).get("stdout")
        if p and os.path.exists(p):
            return os.path.normcase(os.path.abspath(p))
        return files[-1] if files else None

    def _state(self, fp):
        v = self.cache.get("basalt:" + fp, _Stat)
        return v if isinstance(v, dict) else {"offset": 0, "daily": {}, "last": None}

    @staticmethod
    def parse(text, day, daily, last=None):
        """解析一段日志：每个 done 行是一个结束的请求，计入 daily[day]，并成为「最近一次」。"""
        for line in text.splitlines():
            if " done " not in line:
                continue
            m = RE_DONE.search(line)
            if not m:
                continue
            prompt, out = int(m.group(1)), int(m.group(3))
            d = daily.setdefault(day, {"total": 0, "output": 0, "count": 0})
            d["total"] += prompt + out
            d["output"] += out
            d["count"] += 1
            last = {"speed": round(float(m.group(4)), 1) if m.group(4) else 0.0, "tokens": out, "prompt": prompt,
                    "ts": now(), "draft": int(m.group(5)) if m.group(5) else None}
        return last

    def _read(self, fp):
        """把 fp 从上次读到的位置读到最后一个完整行。第一次读按文件名日期记；之后新增的行按文件最后写入的那天记：
        正在写的日志就是今天，小组件没开时写完的旧日志是它写完的那天（不能算成今天）。"""
        try:
            st = os.stat(fp)
        except OSError:
            return None
        size = st.st_size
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
                day = _file_date(fp) if s["offset"] == 0 else local_date(st.st_mtime)
                daily = {k: dict(v) for k, v in s["daily"].items()}
                last = self.parse(chunk[:nl + 1].decode("utf-8", errors="replace"), day, daily, s.get("last"))
                s = {"offset": s["offset"] + nl + 1, "daily": daily, "last": last}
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
            # 刚生成完：先用最后看到的速度和 token 数顶上，日志里的 done 行读到后会覆盖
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
    """输出写到临时文件而不是管道：脚本拉起的服务会继承句柄并一直开着，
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
    """加载 / 切换 / 卸载。build() 和 LMControl.build() 同样形状，界面和托盘菜单照常显示模型列表。"""

    def __init__(self, url, root, opener=None, runner=None):
        self.url = (url or DEFAULT_URL).rstrip("/")
        self.root = root or DEFAULT_DIR
        self.port = port_of(self.url)
        self.opener = opener
        self.runner = runner or self._ps
        self.lock = threading.Lock()
        self.busy = None
        self.busy_since = None
        self.target = None
        self.server = False
        self.rows = []            # /v1/models：[{key, status}]，status = loaded / loading / unloaded / failed
        self.shown = None         # /health 的 model：当前（切换中是目标）模型
        self.shown_loaded = False
        self.loading = False
        self.percent = None
        self.error = None
        self.last_load = None
        self.last = None          # 最近加载过的模型：没加载时「加载」加载它
        self._cfg, self._cfg_at = [], 0
        self._load_since = None
        self._config()

    def _config(self, force=False):
        if force or time.time() - self._cfg_at > CONFIG_EVERY:
            self._cfg_at = time.time()
            self._cfg = config_models(self.root, self.port) or self._cfg
        return self._cfg

    def _ps(self, script, *args):
        """后台运行 Basalt 自带的脚本，返回 _Script（poll() / fail_text()）。"""
        p = os.path.join(self.root, "scripts", script)
        if not os.path.isfile(p):
            raise RuntimeError("no_basalt")
        return _Script(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", p, *args], self.root)

    def _script(self, proc, until=None, timeout=LOAD_TIMEOUT):
        """等脚本：until(health) 成立就算完成（服务起来即可，不必等脚本退出）；
        否则等脚本自己退出。期间每秒读一次 /health。"""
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

    # ---------------------------------------------------------- 状态
    def _health(self):
        try:
            h = get_json(self.url + "/health", TIMEOUT * 2, self.opener)
        except Exception:
            h = None
        if not isinstance(h, dict) or h.get("service") != "basalt":
            self.server, self.shown_loaded, self.loading, self.percent, self.rows = False, False, False, None, []
            self._load_since = None
            return None
        self.server = True
        self.shown = h.get("model") or self.shown
        self.shown_loaded = bool(h.get("loaded"))
        self.loading = bool(h.get("loading"))
        if self.loading and not self._load_since:
            self._load_since = time.time()  # 别处（自带页面、第一个请求）触发的加载也计时
        elif not self.loading:
            self._load_since = None
        p = h.get("percent")
        self.percent = round(float(p)) if isinstance(p, (int, float)) and self.loading else None
        if self.shown_loaded and self.shown:
            self.last = self.shown
        return h

    def _models(self):
        """读 /v1/models；读不到（旧版、启动中）就只用 /health 的那一个。"""
        try:
            d = get_json(self.url + "/v1/models", TIMEOUT * 2, self.opener)
            data = d.get("data") if isinstance(d, dict) else d
            rows = []
            for m in data or []:
                if isinstance(m, dict) and m.get("id"):
                    st = m.get("status")
                    st = st.get("value") if isinstance(st, dict) else st
                    rows.append({"key": m["id"], "status": st or "unloaded"})
            self.rows = rows
        except Exception:
            self.rows = [{"key": self.shown, "status": "loaded" if self.shown_loaded else
                          "loading" if self.loading else "unloaded"}] if self.shown else []
        for r in self.rows:
            if r["status"] == "loaded":
                self.last = r["key"]
        return self.rows

    def poll(self):
        if self.busy:
            return
        if self._health():
            self._models()
        self._config()

    def refresh_models(self, force=False):
        """展开列表时调：马上读一次 /v1/models。"""
        if not self.busy and self._health():
            self._models()
        self._config(force=True)
        return False

    def _loaded(self):
        ks = [r["key"] for r in self.rows if r["status"] == "loaded"]
        if not ks and self.shown_loaded and self.shown:
            ks = [self.shown]
        return ks

    # ---------------------------------------------------------- 动作
    def _post(self, path, body, timeout):
        r = urllib.request.Request(self.url + path, data=json.dumps(body).encode(), method="POST",
                                   headers={"Content-Type": "application/json"})
        try:
            with (self.opener or _OPENER).open(r, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise RuntimeError("busy")       # 正在生成或排着队
            if e.code == 404:
                raise RuntimeError("basalt_missing")
            try:
                msg = json.loads(e.read().decode("utf-8", errors="replace"))
                msg = (msg.get("error") or {}).get("message") or msg.get("reason") or ""
            except Exception:
                msg = ""
            raise RuntimeError(f"http {e.code} {msg}".strip()[:160])
        try:
            return json.loads(raw.decode("utf-8", errors="replace") or "{}")
        except ValueError:
            return {}

    def _post_watch(self, path, body):
        """POST /v1/load 会一直等到加载完；放在旁边的线程里，这边每秒读 /health 更新进度。"""
        res = {}

        def go():
            try:
                res["r"] = self._post(path, body, LOAD_TIMEOUT)
            except Exception as e:  # noqa
                res["e"] = e
        t = threading.Thread(target=go, daemon=True)
        t.start()
        t0 = time.time()
        while t.is_alive() and time.time() - t0 < LOAD_TIMEOUT + 5:
            t.join(1)
            if self._health():
                self._models()  # 切换时 Basalt 先卸掉旧的：列表跟着变，别一直显示旧的已加载
        if t.is_alive():
            raise RuntimeError("timeout")
        if "e" in res:
            raise res["e"]
        return res.get("r")

    def _run(self, kind, fn, target=None):
        with self.lock:
            if self.busy:
                return False
            self.busy, self.busy_since, self.error, self.target = kind, time.time(), None, target

        def work():
            try:
                fn()
            except subprocess.TimeoutExpired:
                self.error = "timeout"
            except Exception as e:  # noqa
                self.error = str(e)[:160] or type(e).__name__
            finally:
                if self._health():
                    self._models()
                self.busy, self.target = None, None
        threading.Thread(target=work, daemon=True).start()
        return True

    def load(self, key=None):
        """加载 key（不给就加载上次的那个）；已加载的是别的模型就切换过去。服务没开先启动服务。"""
        key = key or self.last or self.shown or (self._config()[0]["key"] if self._config() else None)
        if not key:
            self.error = "basalt_missing"
            return False

        def fn():
            t0 = time.time()
            if not self._health():
                ss = start_script(self.root)
                if not ss:
                    raise RuntimeError("no_basalt")
                self._script(self.runner(ss[0], *ss[1]), until=lambda h: h is not None)
            self._models()
            while self.loading and self.shown == key and time.time() - t0 < LOAD_TIMEOUT:
                time.sleep(1)  # 已经在加载它了（旧版 start.ps1 启动时会自动加载）：等它
                self._health()
            self._models()
            if key in self._loaded():
                return  # 已经是它了
            self._post_watch("/v1/load", {"model": key})
            self.last = key
            self.last_load = round(time.time() - t0, 1)
        return self._run("loading", fn, key)

    def unload(self):
        """只卸模型（POST /v1/unload），服务继续开着；下次请求时 Basalt 会自动加载。"""
        def fn():
            if not self._health():
                return
            self._models()
            for k in self._loaded() or [None]:
                self._post("/v1/unload", {"model": k} if k else {}, 120)
        return self._run("unloading", fn)

    def build(self):
        loaded = self._loaded()
        sizes = {m["key"]: m["size"] for m in self._config()}
        rows = self.rows if self.server and self.rows else \
            [{"key": m["key"], "status": "unloaded"} for m in self._config()]
        models = [{"key": r["key"], "name": r["key"], "size": sizes.get(r["key"], 0), "quant": "", "params": "",
                   "loaded": r["key"] in loaded} for r in rows]
        busy_row = next((r["key"] for r in rows if r["status"] == "loading"), None)
        loading = self.loading or bool(busy_row)
        state = self.busy or ("loading" if loading else "loaded" if loaded else "unloaded")
        since = self.busy_since if self.busy else self._load_since
        target = self.target or ((busy_row or self.shown) if loading else None)
        last = self.last or self.shown or (rows[0]["key"] if rows else None)
        return {"state": state, "server": self.server, "key": target or (loaded[0] if loaded else None),
                "target": target, "last": last, "loaded": loaded, "models": models, "listing": False,
                "elapsed": round(time.time() - since) if since else None,
                "last_load": self.last_load, "error": self.error, "percent": self.percent, "engine": "basalt"}
