"""Antigravity：额度来自本机正在运行的 Antigravity（Google）后台服务。
只读地问 127.0.0.1，不联网、不碰 Google 登录令牌，也不用另外登录；Antigravity 关着时显示最后一次读到的数据。
接口没有公开（在 Antigravity 2.41 上核对过）：~/.gemini/antigravity/daemon/hub_<端口>.json 记着服务的进程号、端口和校验码，
RetrieveUserQuotaSummary 返回几组额度（现在是 Gemini 一组、Claude 和 GPT 一组），每组一个 5 小时窗口和一个每周窗口。
旧版本没有这个接口时退回 GetUserStatus：那里每个模型只有一个剩余比例和重置时间。"""
import glob
import json
import os
import ssl
import urllib.error
import urllib.request

from .common import IS_WIN, now, parse_iso, window_info

SERVICE = "/exa.language_server_pb.LanguageServerService/"
META = {"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en"}}
POLL = 60            # 服务开着时多久查一次
IDLE_POLL = 15       # 服务没开 / 出错时多久再看一次（没开时只看文件和进程，不发请求）
KEEP = 7 * 86400     # 最后一次的数据保留多久（重启小组件后先显示它）
TIMEOUT = 8
DOWNLOAD_URL = "https://antigravity.google/download"
NAMES = {"gemini": "Gemini", "claude_gpt": "Claude · GPT"}
WINDOWS = {"5h": ("five_hour", 300), "weekly": ("weekly", 10080)}

_ctx = ssl.create_default_context()
_ctx.check_hostname = False
_ctx.verify_mode = ssl.CERT_NONE  # 本机服务用的是自签证书，只连 127.0.0.1
_HTTPS = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=_ctx))
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 不走系统代理


def default_home():
    return os.path.join(os.path.expanduser("~"), ".gemini", "antigravity")


def installed(home=None):
    base = os.environ.get("LOCALAPPDATA")
    exe = os.path.join(base, "Programs", "Antigravity", "Antigravity.exe") if base else None
    return os.path.isdir(home or default_home()) or bool(exe and os.path.isfile(exe))


_k32 = None


def _image(pid):
    """进程还在就返回它的文件名（小写；没权限读名字时是空串），不在了返回 None。"""
    if not IS_WIN:
        try:
            os.kill(pid, 0)
            return ""
        except OSError:
            return None
    import ctypes
    from ctypes import wintypes
    global _k32
    if _k32 is None:
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        _k32 = k
    h = _k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not h:
        return "" if ctypes.get_last_error() == 5 else None  # 5 = 拒绝访问：进程在，只是读不了
    try:
        code = wintypes.DWORD()
        if _k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:  # 259 = STILL_ACTIVE
            return None
        buf, n = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
        if _k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        _k32.CloseHandle(h)


def _mtime(p):
    try:
        return os.path.getmtime(p)
    except OSError:
        return 0


def find_hubs(home=None, image=_image):
    """正在运行的服务，新的在前：[{pid, https, http, csrf}]。留下的旧 hub 文件不删（不是我们的文件）。"""
    files = sorted(glob.glob(os.path.join(home or default_home(), "daemon", "hub_*.json")), key=_mtime, reverse=True)
    out = []
    for f in files[:20]:
        try:
            with open(f, "r", encoding="utf-8") as fh:
                d = json.load(fh)
        except Exception:
            continue
        pid, tok = d.get("pid"), d.get("csrfToken")
        if not isinstance(pid, int) or not tok:
            continue
        name = image(pid)
        if name is None or (name and "language_server" not in name):  # 进程没了，或者进程号已经给了别的程序
            continue
        out.append({"pid": pid, "https": d.get("httpsPort"), "http": d.get("httpPort"), "csrf": tok})
    return out


def detect(home=None, find=find_hubs):
    """ok = 装了 Antigravity（running 说明现在开着，能读到额度）；missing = 没装。"""
    h = home or default_home()
    if find(h):
        return {"status": "ok", "running": True}
    if installed(h):
        return {"status": "ok", "running": False}
    return {"status": "missing"}


def call(hub, method, body=None, timeout=TIMEOUT):
    """POST 到本机服务（先 https 再 http）。服务回了 HTTP 错误就直接抛出，换端口也一样。"""
    data = json.dumps(body or {}).encode()
    last = None
    for scheme, port, opener in (("https", hub.get("https"), _HTTPS), ("http", hub.get("http"), _HTTP)):
        if not port:
            continue
        req = urllib.request.Request(f"{scheme}://127.0.0.1:{int(port)}{SERVICE}{method}", data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                                              "X-Codeium-Csrf-Token": hub["csrf"]})
        try:
            with opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", errors="replace") or "{}")
        except urllib.error.HTTPError:
            raise
        except (OSError, ValueError) as e:
            last = e
    raise last or OSError("no port")


def group_key(name):
    s = str(name or "").lower()
    if "gemini" in s:
        return "gemini"
    if "claude" in s or "gpt" in s:
        return "claude_gpt"
    return s.strip() or "other"


def _used(frac, reset):
    """剩余比例 → 已用百分比。比例是 0 时接口不返回这个字段（只有重置时间），按用完算；两样都没有就是不知道。"""
    if frac is None:
        return 100.0 if reset else None
    return max(0.0, min(100.0, (1 - float(frac)) * 100))


def parse_summary(data):
    """RetrieveUserQuotaSummary → [{key, name, five_hour: (已用%, 重置时间, 分钟), weekly: ...}]。"""
    resp = (data or {}).get("response") or data or {}
    out = []
    for g in resp.get("groups") or []:
        key = group_key(g.get("displayName"))
        item = {"key": key, "name": NAMES.get(key) or str(g.get("displayName") or "?"), "five_hour": None, "weekly": None}
        for b in g.get("buckets") or []:
            slot = WINDOWS.get(str(b.get("window") or "").lower())
            reset = parse_iso(b.get("resetTime"))
            used = _used(b.get("remainingFraction"), reset)
            if slot and used is not None:
                item[slot[0]] = (round(used, 2), reset, slot[1])
        if item["five_hour"] or item["weekly"]:
            out.append(item)
    return out


def parse_status(data):
    """GetUserStatus（旧版本）：每个模型一个剩余比例，按 Gemini / 其他分两组，取各组剩得最少的那个模型。
    不知道是哪种窗口：离重置超过 6 小时的当每周额度，否则当 5 小时额度。"""
    cfgs = ((((data or {}).get("userStatus") or {}).get("cascadeModelConfigData") or {}).get("clientModelConfigs")) or []
    worst = {}
    for c in cfgs:
        q = c.get("quotaInfo") if isinstance(c, dict) else None
        if not isinstance(q, dict):
            continue
        reset = parse_iso(q.get("resetTime"))
        used = _used(q.get("remainingFraction"), reset)
        if used is None:
            continue
        key = "gemini" if "gemini" in str(c.get("label") or "").lower() else "claude_gpt"
        if key not in worst or used > worst[key][0]:
            worst[key] = (used, reset)
    out = []
    for key in sorted(worst, key=lambda k: k != "gemini"):
        used, reset = worst[key]
        weekly = bool(reset and reset - now() > 6 * 3600)
        item = {"key": key, "name": NAMES[key], "five_hour": None, "weekly": None}
        item["weekly" if weekly else "five_hour"] = (round(used, 2), reset, 10080 if weekly else 300)
        out.append(item)
    return out


def pick(groups):
    """胶囊、任务栏和托盘只放一个数：主窗口（5 小时，没有就每周）剩得最少的那组；一样多时取前面的。"""
    best, worst = 0, -1.0
    for i, g in enumerate(groups):
        w = g.get("five_hour") or g.get("weekly")
        if w and w["used"] > worst:
            best, worst = i, w["used"]
    return best


class AntigravityCollector:
    def __init__(self, data_dir, home=None, find=find_hubs, call=call, poll_seconds=POLL):
        self.home = home or default_home()
        self.last_path = os.path.join(data_dir, "antigravity_last.json") if data_dir else None
        self.find, self.call = find, call
        self.poll_s = max(15, int(poll_seconds))
        self.groups = None      # parse_summary 的结果
        self.updated = None     # 这份数据是什么时候读到的
        self.error = None
        self.running = False
        self.next_poll = 0
        try:  # 重启后先显示上一次的额度（只存解析后的百分比和重置时间，不存校验码）
            with open(self.last_path, "r", encoding="utf-8") as f:
                last = json.load(f)
            if now() - float(last["ts"]) < KEEP and isinstance(last.get("groups"), list):
                self.groups, self.updated = last["groups"], float(last["ts"])
        except Exception:
            pass

    def _save(self):
        if not self.last_path:
            return
        try:
            tmp = self.last_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"ts": self.updated, "groups": self.groups}, f, ensure_ascii=False)
            os.replace(tmp, self.last_path)
        except Exception:
            pass

    def _query(self, hub):
        try:
            groups = parse_summary(self.call(hub, "RetrieveUserQuotaSummary", {}))
            if groups:
                return groups
        except urllib.error.HTTPError as e:
            # 404 / 501 = 旧版本没有这个接口，才退回 GetUserStatus。别的错误（比如 500：Antigravity 自己连不上 Google）
            # 照实报出来，GetUserStatus 这时也拿不到额度，退回去只会把原因变成「没有额度数据」
            if e.code not in (404, 501):
                raise
        return parse_status(self.call(hub, "GetUserStatus", META))

    def poll(self):
        if now() < self.next_poll:
            return
        hubs = self.find(self.home)
        self.running = bool(hubs)
        if not hubs:
            self.error = None
            self.next_poll = now() + IDLE_POLL
            return
        err = None
        for hub in hubs[:3]:
            try:
                groups = self._query(hub)
            except urllib.error.HTTPError as e:
                err = f"http_{e.code}"
                continue
            except Exception:  # noqa: BLE001 连不上 / 返回的不是 JSON
                err = "unreachable"
                continue
            if groups:
                self.groups, self.updated, self.error = groups, now(), None
                self._save()
                self.next_poll = now() + self.poll_s
                return
            err = "no_quota"
        self.error = err
        self.next_poll = now() + IDLE_POLL

    def kick(self):
        self.next_poll = 0

    def build(self):
        groups = []
        for g in self.groups or []:
            five = window_info(*g["five_hour"]) if g.get("five_hour") else None
            week = window_info(*g["weekly"]) if g.get("weekly") else None
            if five or week:
                groups.append({"key": g.get("key"), "name": g.get("name"), "five_hour": five, "weekly": week})
        main = pick(groups)
        top = groups[main] if groups else {}
        return {"ok": bool(groups), "running": self.running, "error": self.error, "updated": self.updated,
                "groups": groups, "main": main, "group": top.get("name"),
                "five_hour": top.get("five_hour"), "weekly": top.get("weekly")}
