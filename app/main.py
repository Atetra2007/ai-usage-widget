"""AI Usage Widget：Claude / Codex / 本地模型用量的桌面悬浮小组件（Windows）。

结构：后台采集线程（providers/*） -> 状态快照 -> pywebview 置顶透明小窗（ui/index.html）
      另有一个本机 JSON 接口 http://127.0.0.1:8765/status.json 可供其他设备读取。
"""
import json
import os
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import paths  # noqa: E402
import settings as S  # noqa: E402
from providers import antigravity as P_antigravity  # noqa: E402
from providers import basalt as P_basalt  # noqa: E402
from providers import claude as P_claude  # noqa: E402
from providers import codex as P_codex  # noqa: E402
from providers import codex_auto as P_auto  # noqa: E402
from providers import codex_switch as P_switch  # noqa: E402
from providers import gpu as P_gpu  # noqa: E402
from providers import local as P_local  # noqa: E402
from providers import lmctl as P_lmctl  # noqa: E402
from providers.common import FileCache, History  # noqa: E402

VERSION = "1.3.1"
TITLE = "AI Usage Widget"
IS_WIN = sys.platform == "win32"
DATA = paths.data_dir()
TRAY_HINT = {  # 第一次换到仅托盘模式时弹的通知：Win11 默认把新图标收进「^」里
    "zh": ("托盘图标可能收在「^」里",
           "点任务栏右边的 ^，把图标拖到任务栏上就能一直看到；也可以在 设置 → 个性化 → 任务栏 → 其他系统托盘图标 里打开。"),
    "en": ("Tray icons may be hidden under ^",
           "Click ^ at the right of the taskbar and drag the icons onto it, or turn them on in "
           "Settings → Personalization → Taskbar → Other system tray icons.")}
CLAUDE_LOGIN_OK = {"zh": ("Claude Code 已登录", "订阅额度马上就会显示。"),
                   "en": ("Claude Code is logged in", "Your subscription limits will show in a moment.")}
CODEX_AUTO_NOTES = {
    "zh": {
        "countdown": ("Codex 额度已用尽", "{1} 秒后自动切换到 {0}（可在卡片里取消）"),
        "switched": ("Codex 已自动切换到 {0}", "进度已保存，桌面端已重新打开。"),
        "resuming": ("Codex 正在后台续跑", "已切换到 {0}，正在沿原对话继续。"),
        "completed": ("Codex 自动续跑已完成", "由 {0} 完成，已重新打开桌面端。"),
        "stopped": ("Codex 自动续跑已停止", "进度已保存，已重新打开桌面端。"),
        "exhausted": ("Codex 所有已保存账号额度已用尽", "进度已保存，等待额度重置后再继续。"),
        "error": ("Codex 自动切号遇到问题", "{1}"),
    },
    "en": {
        "countdown": ("Codex limit reached", "Switching to {0} in {1}s (cancel in card)"),
        "switched": ("Switched Codex to {0}", "Progress saved and desktop app reopened."),
        "resuming": ("Codex resuming in background", "Switched to {0}, continuing the thread."),
        "completed": ("Codex resume finished", "Completed on {0}; desktop app reopened."),
        "stopped": ("Codex resume stopped", "Progress saved and desktop app reopened."),
        "exhausted": ("All saved Codex limits reached", "Progress saved; waiting for reset."),
        "error": ("Codex auto-switch error", "{1}"),
    },
}
CLAUDE_SETUP_URL = "https://docs.claude.com/en/docs/claude-code/setup"


def log_debug(msg):
    try:
        p = os.path.join(DATA, "debug.log")
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def log_error(where):
    try:
        p = os.path.join(DATA, "error.log")
        if os.path.exists(p) and os.path.getsize(p) > 512 * 1024:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {where}\n{traceback.format_exc()}\n")
    except Exception:
        pass


def shutting_down():
    """Windows 正在关机 / 注销。这时桌面已经在关，新开的进程起不来（0xc0000142），
    还会弹「应用程序无法正常启动」，所以采集和自动重启都先停下。"""
    if ENGINE is not None and ENGINE.ending.is_set():
        return True
    if IS_WIN:
        import ctypes
        return bool(ctypes.windll.user32.GetSystemMetrics(0x2000))  # SM_SHUTTINGDOWN
    return False


# ---------------------------------------------------------------- 采集
class Engine:
    def __init__(self, st):
        self.st = st
        self.cache = FileCache(os.path.join(DATA, "cache.json"))
        self.history = History(os.path.join(DATA, "history.json"))
        self.claude = P_claude.ClaudeCollector(P_claude.default_dir(), self.cache, self.history, DATA,
                                               st.get("claude_poll_seconds", 180), st.get("claude_refresh", True))
        self.claude_login = P_claude.LoginFlow(P_claude.default_dir())  # 一键登录 Claude Code
        self.switch = P_switch.CodexSwitcher(P_codex.codex_home(), os.path.join(DATA, "codex_vault"),
                                             on_error=lambda: log_error("codex switch: carry projects"))
        self.codex = P_codex.CodexCollector(P_codex.default_dir(), self.cache, self.history, DATA, self._codex_opts)
        self._notify_cb = None
        self.codex_auto = P_auto.CodexAutoSwitcher(
            self.switch,
            P_codex.codex_home(),
            DATA,
            get_codex_state=lambda: self.codex.state,
            get_opts=self._codex_auto_opts,
            poll_now=self.codex.poll_now,
            kick=self.kick,
            notify=self._codex_auto_notify,
            log_debug=log_debug,
            log_error=log_error,
        )
        self.antigravity = P_antigravity.AntigravityCollector(DATA, cache=self.cache, history=self.history)  # 只读本机 Antigravity 服务与本地会话用量
        self._local_dirs = None
        self._local_key = None
        self._mode_at = 0
        self.local = None
        self._lm_std = P_lmctl.LMControl(state_path=os.path.join(DATA, "lmctl.json"))  # 本地模型加载 / 卸载 / 切换
        self.lmctl = self._lm_std
        self._make_local()
        self.gpu = None
        self.detect = S.detect_all(st.data)
        self.lock = threading.Lock()
        self.state = {}
        self.stop = threading.Event()
        self.ending = threading.Event()  # 收到了关机 / 注销通知（watch_session_end）
        self._slots_logged = None

    def _basalt_mode(self, url, root, dirs):
        """Basalt 可达就用它；没开时，装了 Basalt 而且没有 LM Studio / llama.cpp 日志也用它（这样「加载」能把服务拉起来）。"""
        if P_basalt.probe(url):
            return True
        if not P_basalt.installed(root):
            return False
        if isinstance(self.local, P_basalt.BasaltCollector):
            return True  # 已经在用 Basalt：服务关了也别切回去
        return not P_local.detect([d for d in dirs if d]).get("sources")

    def _make_local(self):
        """每 10 秒判断一次用 Basalt 还是 LM Studio / llama.cpp 日志。"""
        if self.local is not None and time.time() - self._mode_at < 10:
            return
        self._mode_at = time.time()
        url = self.st.get("basalt_url") or P_basalt.DEFAULT_URL
        root = self.st.get("basalt_dir") or P_basalt.DEFAULT_DIR
        dirs = [d for _, d in P_local.default_dirs()] + list(self.st.get("local_log_dirs") or [])
        key = ("basalt", url, root) if self._basalt_mode(url, root, dirs) else ("logs", tuple(dirs))
        if key == self._local_key:
            return
        self._local_key = key
        if key[0] == "basalt":
            self.local = P_basalt.BasaltCollector(url, root, self.cache, self.history)
            self.lmctl = P_basalt.BasaltControl(url, root)
        else:
            self.local = P_local.LocalCollector(dirs, self.cache, self.history)
            self.lmctl = self._lm_std
        log_debug(f"local engine: {key[0]}")

    def on(self, k):
        return bool((self.st.get("sources") or {}).get(k))

    def _loop(self, name, interval, fn):
        while not self.stop.is_set():
            if not shutting_down():  # 关机时 nvidia-smi 每 2 秒开一次就会弹报错
                try:
                    fn()
                except Exception:
                    log_error(name)
            self.stop.wait(interval)

    def _slow(self):
        if self.on("codex"):
            self.codex.scan()
        if self.on("claude"):
            self.claude.scan_tokens()
        if self.on("antigravity"):
            self.antigravity.scan_tokens()
        self.cache.save()

    def _codex_opts(self):
        return {"live": bool(self.st.get("codex_live", True)),
                "others": bool(self.st.get("codex_other_accounts", True)),
                "extra": self.st.get("codex_auth_files") or [],
                "poll": self.st.get("codex_poll_seconds", 180),
                "labels": self.st.get("codex_labels") or {},
                "vault": self.switch.identities if self.st.get("codex_switch") else None,
                "dollar": bool(self.st.get("codex_dollar", True)),
                "prices": self.st.get("codex_prices") or {},
                "fast_mult": self.st.get("codex_fast_multiplier", 2)}

    def _codex_auto_opts(self):
        return {
            "switch_on": bool(self.on("codex") and self.st.get("codex_switch")),
            "auto_switch": bool(self.st.get("codex_auto_switch", False)),
            "auto_continue": bool(self.st.get("codex_auto_continue", True)),
            "save_pct": self.st.get("codex_auto_save_pct", 5),
            "countdown": self.st.get("codex_auto_countdown", 8),
            "cooldown": self.st.get("codex_auto_cooldown", 60),
            "max_hops": self.st.get("codex_auto_max_hops", 0),
        }

    def _codex_auto_notify(self, event, target="", detail=""):
        if self._notify_cb:
            self._notify_cb(event, target, detail)

    def _codex_auto(self):
        self.codex_auto.tick()

    def _codex_api(self):
        if self.on("codex"):
            self.codex.poll()
            if self.st.get("codex_switch") and self.st.get("codex_live", True):
                self.switch.refresh_names()

    def codex_tokens(self, force=False):
        """给保存着、没在用的 Codex 身份换新令牌（开着切号才做）。别的切换工具还没扫过时先不动。"""
        if not (self.on("codex") and self.st.get("codex_switch")) or self.codex.elsewhere is None:
            return None
        skip = set(self.codex.elsewhere)
        r = self.switch.refresh_tokens(force=True, skip=skip) if force else self.switch.refresh_due(skip=skip)
        if r and r["refreshed"]:
            self.codex.kick()  # 马上用新令牌查额度，「登录已过期」随之消失
        return r

    def claude_logged_in(self):
        """一键登录写好了凭证：重新检测，马上查额度。"""
        self.claude.relogged()
        self.kick()

    def _claude(self):
        if self.on("claude"):
            self.claude.allow_refresh = bool(self.st.get("claude_refresh", True))
            self.claude.poll_usage()

    def _antigravity(self):
        if self.on("antigravity"):
            self.antigravity.poll()

    def _gpu(self):
        self.gpu = P_gpu.read_gpu() if (self.on("local") and self.on("gpu")) else None

    def _lm(self):
        if self.on("local"):
            self.lmctl.poll()

    def _detect(self):
        self.detect = S.detect_all(self.st.data)

    def _fast(self):
        self._make_local()
        if self.on("local"):
            self.local.tick()
            if self.local.slots_status != self._slots_logged:
                self._slots_logged = self.local.slots_status
                log_debug(f"local slots: {self.local.slots_status} (port {self.local.port})")
        enabled = {k: self.on(k) for k in S.SOURCES}
        seen = set(self.st.get("seen") or [])
        new = [k for k, v in self.detect.items() if S.detected(v) and not enabled.get(k) and k not in seen]
        st = {"ts": time.time(), "version": VERSION, "enabled": enabled, "detect": self.detect, "new": new,
              "claude": self.claude.build() if enabled["claude"] else None,
              "claude_login": self.claude_login.status(),  # 空状态和设置里的「登录」链接也要看它
              "codex": self.codex.state if enabled["codex"] else None,
              "antigravity": self.antigravity.build() if enabled["antigravity"] else None,
              "local": self.local.build(self.gpu) if enabled["local"] else None,
              "lmctl": self.lmctl.build() if enabled["local"] else None,
              "warn": self.st.get("warn_percent", 70), "danger": self.st.get("danger_percent", 90)}
        with self.lock:
            self.state = st

    def kick(self):
        """设置改动后立刻刷新一遍。"""
        self.claude.next_poll = 0
        self.codex.kick()
        self.antigravity.kick()
        self._mode_at = 0  # 设置改了：重新判断用哪个本地引擎
        if self.local:
            self.local._last_full = 0
        for fn in (self._detect, self._slow, self._claude, self._codex_api, self._antigravity, self._gpu, self._fast):
            threading.Thread(target=lambda f=fn: self._safe(f), daemon=True).start()

    def _safe(self, fn):
        try:
            fn()
        except Exception:
            log_error("kick")

    def start(self):
        for name, iv, fn in (("slow", 15, self._slow), ("claude", 15, self._claude), ("codex_api", 15, self._codex_api),
                             ("codex_tokens", 30, self.codex_tokens), ("codex_auto", 1, self._codex_auto),
                             ("antigravity", 15, self._antigravity), ("gpu", 2, self._gpu),
                             ("lmctl", 2, self._lm), ("detect", 60, self._detect), ("fast", 1, self._fast)):
            threading.Thread(target=self._loop, args=(name, iv, fn), daemon=True).start()

    def snapshot(self):
        with self.lock:
            return self.state


ENGINE = None
SETTINGS = None


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/status.json"):
            body = json.dumps(ENGINE.snapshot(), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def start_http(st):
    host = "0.0.0.0" if st.get("http_lan") else "127.0.0.1"
    srv = ThreadingHTTPServer((host, int(st.get("http_port", 8765))), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


# ---------------------------------------------------------------- 窗口
UI_STATE = os.path.join(DATA, "ui.json")


def load_ui():
    try:
        with open(UI_STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_ui(**kw):
    d = load_ui()
    d.update(kw)
    try:
        with open(UI_STATE, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def whole_px(v, sc):
    """把 v（逻辑像素）往上补到正好是整数个物理像素（150% 缩放时补成偶数）。否则网页里的视口是 538.67 这种小数，
    钉在右下角的任务栏条落在小数位置上，卡片打开 / 关上时文字会上下差 1 像素。"""
    for d in range(4):
        if abs((v + d) * sc - round((v + d) * sc)) < 0.01:
            return v + d
    return v


def system_dark():
    if not IS_WIN:
        return False
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
    except Exception:
        return False


def accent_colors():
    """系统强调色 [深色主题用, 浅色主题用]，读不到时为 None。"""
    if not IS_WIN:
        return None
    try:
        import wallpaper
        return wallpaper.accent()
    except Exception:
        return None


def uptime():
    """开机多少秒。"""
    if not IS_WIN:
        return 0.0
    import ctypes
    f = ctypes.windll.kernel32.GetTickCount64
    f.restype = ctypes.c_ulonglong
    return f() / 1000


def logon_age():
    """登录后过了多少秒（按桌面 explorer.exe 的启动时间算）。桌面还没起来返回 0，拿不到返回 None。"""
    if not IS_WIN:
        return None
    import ctypes
    from ctypes import wintypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    shell = u32.GetShellWindow()
    if not shell:
        return 0.0
    pid = wintypes.DWORD()
    u32.GetWindowThreadProcessId(shell, ctypes.byref(pid))
    h = k32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        ft = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(h, *[ctypes.byref(f) for f in ft]):
            return None
        created = ((ft[0].dwHighDateTime << 32) | ft[0].dwLowDateTime) / 1e7 - 11644473600
        return max(0.0, time.time() - created)
    finally:
        k32.CloseHandle(h)


def wait_for_desktop():
    """开机自启时才登录几秒，显卡驱动、显示器、其他开机程序都还在初始化，这时建出来的透明窗口
    有时会变成不透明，要退出重开才好。所以登录后不满 boot_delay 秒就先等一等再建窗口
    （采集线程照常在跑，只是窗口晚一点出现）。自动重启出来的进程不等。"""
    if not IS_WIN:
        return
    restarts = os.environ.get("AIW_RESTARTS", "0")
    age = logon_age()
    log_debug(f"start v{VERSION}: logon {'?' if age is None else f'{age:.0f}s'} ago, uptime {uptime():.0f}s, "
              f"restarts {restarts}")
    delay = float(SETTINGS.get("boot_delay", 40) or 0)
    if restarts != "0" or age is None or age >= delay:
        return
    t0 = time.time()
    while time.time() - t0 < delay + 20:  # 桌面一直没起来也最多等这么久
        age = logon_age()
        if age is not None and age >= delay:
            break
        time.sleep(1)
    log_debug(f"boot: waited {time.time() - t0:.0f}s for the desktop to settle")


def _dwm_set(hwnd, attr, value):
    import ctypes
    v = ctypes.c_int(value)
    return ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)


def apply_transparency(hwnd, form=None):
    """关掉系统背景、边框、阴影和圆角，窗口按像素透明，外形和透明度完全由网页决定。"""
    import ctypes

    class MARGINS(ctypes.Structure):
        _fields_ = [("l", ctypes.c_int), ("r", ctypes.c_int), ("t", ctypes.c_int), ("b", ctypes.c_int)]
    if form is not None:
        try:  # 窗体底色必须是纯黑，DWM 才会把它当作透明
            from System import Action
            from System.Drawing import Color
            form.Invoke(Action(lambda: setattr(form, "BackColor", Color.Black)))
        except Exception:
            log_error("backcolor")
    m = MARGINS(-1, -1, -1, -1)
    ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m))
    _dwm_set(hwnd, 20, 1 if system_dark() else 0)
    _dwm_set(hwnd, 38, 1)            # DWMSBT_NONE（Win11）
    _dwm_set(hwnd, 33, 1)            # 不要系统圆角（Win11）
    _dwm_set(hwnd, 34, 0xFFFFFFFE)   # 不要边框（Win11）
    _dwm_set(hwnd, 2, 1)             # 关掉非客户区渲染（阴影）


def keep_mica_off():
    """pywebview 在深色主题下会把窗口设成 Mica（attr 38 = 2），之后每收到一次系统的 UserPreferenceChanged
    就再设一遍。不在前台的窗口 Mica 是实心的 #202020，透明窗口就整块变成不透明，直到下次重新应用透明。
    所以换掉它的这一步，窗口从创建起就不用系统背景。"""
    from webview.platforms.winforms import BrowserView

    def update_title_bar_theme(form):
        hwnd = int(form.Handle.ToInt64())
        _dwm_set(hwnd, 20, 1 if system_dark() else 0)
        _dwm_set(hwnd, 38, 1)  # DWMSBT_NONE
    BrowserView.BrowserForm.update_title_bar_theme = update_title_bar_theme


def single_instance():
    """同一时间只运行一个；自动重启时会等旧进程退出。"""
    if not IS_WIN:
        return True
    import ctypes
    for _ in range(40):
        h = ctypes.windll.kernel32.CreateMutexW(None, True, "Global\\AIUsageWidget")
        if ctypes.windll.kernel32.GetLastError() != 183:  # ERROR_ALREADY_EXISTS
            globals()["_MUTEX"] = h
            return True
        ctypes.windll.kernel32.CloseHandle(h)
        time.sleep(0.25)
    return False


def watch_session_end():
    """关机 / 注销时 Windows 给各个程序发 WM_QUERYENDSESSION，有程序没退就停在「正在关闭 N 个应用」的界面等着。
    收到就暂停采集；用户点了取消（WM_ENDSESSION 的 wParam 为 0）再恢复。
    这条消息只发给顶层窗口，pywebview 的窗口又不归我们处理，所以单独建一个不显示的顶层窗口来收。"""
    import ctypes
    from ctypes import wintypes
    u32, k32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")  # 单独一份，改 argtypes 不影响别处
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    u32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u32.DefWindowProcW.restype = LRESULT
    u32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    u32.CreateWindowExW.restype = wintypes.HWND
    k32.GetModuleHandleW.restype = wintypes.HMODULE

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

    def proc(hwnd, msg, wp, lp):
        if msg == 0x0011:  # WM_QUERYENDSESSION
            if not ENGINE.ending.is_set():
                ENGINE.ending.set()
                log_debug("session ending: collectors paused")
            return 1
        if msg == 0x0016 and not wp and ENGINE.ending.is_set():  # WM_ENDSESSION，wParam 为 0：关机被取消了
            ENGINE.ending.clear()
            log_debug("session end cancelled: collectors resumed")
            return 0
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    def run():
        wc = WNDCLASSW(lpfnWndProc=WNDPROC(proc), hInstance=k32.GetModuleHandleW(None),
                       lpszClassName="AIUsageWidgetSession")
        if not u32.RegisterClassW(ctypes.byref(wc)) or not u32.CreateWindowExW(
                0, wc.lpszClassName, TITLE + " session", 0, 0, 0, 0, 0, None, None, wc.hInstance, None):
            log_debug(f"session window failed: {ctypes.GetLastError()}")
            return
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
    threading.Thread(target=run, daemon=True).start()


class Api:
    """暴露给网页的接口（下划线开头的属性不会暴露）。"""

    def __init__(self):
        self._window = None
        self._hwnd = None
        self._show_again = None
        self._pf_handler = None
        self._size = (0, 0)
        self._bd_err = None
        # 显示位置（见 _apply_display）：设置是任务栏、但放不下 / 自动隐藏时，实际会退到托盘
        self._taskbar = None    # taskbar.Keeper
        self._tray = None       # tray.Tray
        self._mode = "desktop"  # 实际的显示位置
        self._fallback = None   # 任务栏模式退到托盘的原因：no_room / autohide / position / no_taskbar
        self._tb_style = None   # 任务栏上实际用的样式（放不下时会从用户选的换成 ring）
        self._tb_need = {}      # 网页量出来的三种样式的宽度（逻辑像素）
        self._card_open = False
        self._tray_anchor = None
        self._tip = None        # 任务栏条上的悬停提示（WinForms ToolTip）
        self._dlock = threading.RLock()

    # ---- 数据
    def state(self):
        st = dict(ENGINE.snapshot())
        st["ui"] = self._ui()
        return st

    def init(self):
        return {"style": SETTINGS.get("style"), "mode": SETTINGS.get("mode"), "lang": SETTINGS.get("lang"),
                "up": self._anchor()[1], "first_run": SETTINGS.first_run, "version": VERSION,
                "dark": system_dark(), "accent": accent_colors(), "ui": self._ui()}

    def _ui(self):
        """给网页的显示位置信息：实际模式、任务栏样式、打开方式、任务栏深浅色、卡片最高多高。"""
        info = self._taskbar.info if self._taskbar else {}
        return {"display": self._mode, "want": SETTINGS.get("display", "desktop"), "fallback": self._fallback,
                "style": self._tb_style or SETTINGS.get("taskbar_style", "stack"), "open": SETTINGS.get("taskbar_open", "click"),
                "tb_dark": info.get("dark", True), "tray": bool(self._tray and self._tray_keys()), "maxh": self._max_card_h()}

    def get_settings(self):
        return {"settings": SETTINGS.public(), "detect": ENGINE.detect, "autostart": S.autostart_enabled(),
                "data_dir": DATA, "version": VERSION}

    def save_settings(self, patch):
        SETTINGS.update(patch or {})
        if "sources" in (patch or {}):
            seen = set(SETTINGS.get("seen") or [])
            seen |= {k for k, v in ENGINE.detect.items() if S.detected(v)}
            SETTINGS.update({"seen": sorted(seen)})
        ENGINE.kick()
        if {"display", "taskbar_style", "tray_icon", "sources"} & set(patch or {}):
            threading.Thread(target=self._apply_display, args=("settings",), daemon=True).start()
        return self.get_settings()

    def finish_setup(self):
        SETTINGS.first_run = False
        seen = {k for k, v in ENGINE.detect.items() if S.detected(v)}
        SETTINGS.update({"seen": sorted(seen | set(SETTINGS.get("seen") or []))})

    def redetect(self):
        ENGINE._detect()
        return self.get_settings()

    def set_autostart(self, on):
        try:
            return S.set_autostart(bool(on))
        except Exception:
            log_error("autostart")
            return S.autostart_enabled()

    def open_url(self, url):
        if isinstance(url, str) and url.startswith("https://"):
            import webbrowser
            webbrowser.open(url)

    def open_data_dir(self):
        if IS_WIN:
            os.startfile(DATA)  # noqa

    def set_mode(self, mode):
        SETTINGS.update({"mode": mode})

    def set_style(self, style):
        SETTINGS.update({"style": style})

    def backdrop(self, ver=None):
        """亚克力样式的底图（模糊壁纸和它相对窗口的位置，见 wallpaper.py），外加系统深浅色和强调色。"""
        out = {"dark": system_dark(), "ver": None, "img": None, "rect": None, "accent": None}
        if not IS_WIN:
            return out
        try:
            import wallpaper
            out.update(wallpaper.backdrop(self._hwnd, ver))
            self._bd_err = None
        except Exception as e:
            if repr(e) != self._bd_err:  # 网页每几秒问一次，同样的错只记一回
                self._bd_err = repr(e)
                log_error("backdrop")
        return out

    def _bd_rect(self):
        """亚克力样式下窗口刚挪过 / 改过大小：把壁纸的新位置一起带回去，网页不用再问一次，展开时底图不会跳。"""
        if not (IS_WIN and self._hwnd) or SETTINGS.get("style") != "acrylic":
            return None
        try:
            import wallpaper
            r = wallpaper.rect(self._hwnd)
            return {"rect": r} if r else None
        except Exception:
            return None

    # ---- 窗口
    def _rects(self):
        """窗口矩形和所在屏幕的可用区域（物理像素）。"""
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]
        r = RECT()
        user32.GetWindowRect(self._hwnd, ctypes.byref(r))
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        user32.GetMonitorInfoW(user32.MonitorFromWindow(self._hwnd, 2), ctypes.byref(mi))
        sc = (user32.GetDpiForWindow(self._hwnd) or 96) / 96
        return r, mi.rcWork, sc

    def _anchor(self):
        """窗口在屏幕右半边就固定右边缘，在下半边就向上展开。"""
        try:
            if IS_WIN and self._hwnd:
                r, W, _ = self._rects()
                return (r.l + r.r) / 2 > (W.l + W.r) / 2, (r.t + r.b) / 2 > (W.t + W.b) / 2
            import webview
            sc = webview.screens[0]
            w = self._window
            return (w.x + w.width / 2) > sc.width / 2, (w.y + w.height / 2) > sc.height / 2
        except Exception:
            return True, False

    def fit(self, width, height):
        """按内容调整窗口大小。自己调 SetWindowPos 并带上 NOACTIVATE / NOZORDER：
        pywebview 自带的 resize 会激活窗口、把它提到最前，正在别的程序里打字时
        会抢走焦点，中文输入法的候选栏就被“吞掉”了。"""
        width, height = int(width), int(height)
        if (width, height) == self._size:
            return
        self._size = (width, height)
        try:
            if IS_WIN and self._hwnd:
                import ctypes
                r, W, sc = self._rects()
                right, up = (r.l + r.r) / 2 > (W.l + W.r) / 2, (r.t + r.b) / 2 > (W.t + W.b) / 2
                if self._mode != "desktop":  # 任务栏 / 托盘模式：内容钉在右下角，宽高要正好是整数个物理像素
                    width, height = whole_px(width, sc), whole_px(height, sc)
                pw, ph = int(round(width * sc)), int(round(height * sc))
                x = r.r - pw if right else r.l
                y = r.b - ph if up else r.t
                SWP_NOZORDER, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x0004, 0x0010, 0x0200
                ctypes.windll.user32.SetWindowPos(self._hwnd, 0, x, y, pw, ph,
                                                  SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
                if self._mode == "taskbar" and self._taskbar:
                    self._taskbar.place()
                return self._bd_rect()
            from webview.window import FixPoint
            right, up = self._anchor()
            fp = (FixPoint.EAST if right else FixPoint.WEST) | (FixPoint.SOUTH if up else FixPoint.NORTH)
            self._window.resize(width, height, fix_point=fp)
        except Exception:
            log_error("fit")

    def snap(self):
        """拖动松手后吸附到屏幕边缘 / 四角 / 上下边中间（按任务栏以外的可用区域算）。"""
        if not (IS_WIN and self._hwnd):
            return
        if self._mode != "desktop":  # 任务栏 / 托盘模式不吸附；任务栏上拖走了就放回原位
            if self._mode == "taskbar" and self._taskbar:
                self._taskbar.place()
            return self._bd_rect()
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            hwnd = self._hwnd

            class RECT(ctypes.Structure):
                _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]
            r = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
            W = mi.rcWork
            sc = (user32.GetDpiForWindow(hwnd) or 96) / 96
            thr = SETTINGS.get("snap_distance", 48) * sc
            m = SETTINGS.get("snap_margin", 8) * sc
            w, h = r.r - r.l, r.b - r.t
            x0, y0 = r.l, r.t
            x, y = x0, y0
            if thr > 0:
                if abs(x - W.l) < thr:
                    x = W.l + m
                elif abs(x + w - W.r) < thr:
                    x = W.r - m - w
                elif abs(x + w / 2 - (W.l + W.r) / 2) < thr:
                    x = (W.l + W.r) / 2 - w / 2
                if abs(y - W.t) < thr:
                    y = W.t + m
                elif abs(y + h - W.b) < thr:
                    y = W.b - m - h
            x = max(W.l, min(x, W.r - w))  # 不允许拖出屏幕
            y = max(W.t, min(y, W.b - h))
            if (round(x), round(y)) == (x0, y0):
                return self._bd_rect()
            steps = 7
            for i in range(1, steps + 1):  # 缓动动画
                k = 1 - (1 - i / steps) ** 3
                user32.SetWindowPos(hwnd, 0, int(round(x0 + (x - x0) * k)), int(round(y0 + (y - y0) * k)),
                                    0, 0, 0x0001 | 0x0004 | 0x0010)
                time.sleep(0.014)
            return self._bd_rect()
        except Exception:
            log_error("snap")

    def refresh(self):
        ENGINE.kick()

    # ---- 一键登录 Claude Code（凭证由 Claude Code 自己写，小工具只看文件有没有变）
    def claude_login(self):
        try:
            return ENGINE.claude_login.start(on_done=self._claude_logged_in)
        except Exception:
            log_error("claude login")
            return {"state": "failed"}

    def claude_login_cancel(self):
        return ENGINE.claude_login.cancel()

    def _claude_logged_in(self):
        log_debug("claude login: credentials written")
        ENGINE.claude_logged_in()
        self.notify("claude", *CLAUDE_LOGIN_OK[self._tray_lang()])

    # ---- 显示位置：桌面 / 任务栏 / 托盘
    def set_display(self, mode):
        SETTINGS.update({"display": mode})
        self._apply_display("menu")

    def tb_need(self, widths):
        """网页量好的三种任务栏样式的宽度：放不下用户选的就换环形，环形也放不下就退到托盘。"""
        need = {k: int(v) for k, v in (widths or {}).items() if k in S.TB_STYLES and isinstance(v, (int, float))}
        if need != self._tb_need:
            self._tb_need = need
            self._apply_display("strip size")

    def _decide(self):
        want = SETTINGS.get("display", "desktop")
        if want != "taskbar":
            return want, None, None
        info = self._taskbar.info if self._taskbar else {"ok": False, "reason": "no_taskbar"}
        if not info.get("ok"):
            return "tray", None, info.get("reason")
        style, room, need = SETTINGS.get("taskbar_style", "stack"), info.get("room", 0), self._tb_need
        if need.get(style) and room < need[style]:
            if need.get("ring") and room >= need["ring"]:
                style = "ring"
            else:
                return "tray", None, "no_room"
        return "taskbar", style, None

    def _tray_keys(self):
        """要显示的托盘图标：仅托盘模式（含任务栏放不下时）总是显示，其他模式看「同时显示托盘图标」。"""
        if self._mode != "tray" and not SETTINGS.get("tray_icon"):
            return []
        en = SETTINGS.get("sources") or {}
        return [k for k in ("claude", "codex", "antigravity", "local") if en.get(k)]

    def _apply_display(self, why=""):
        if not (IS_WIN and self._hwnd):
            return
        with self._dlock:
            mode, style, fb = self._decide()
            old, self._mode, self._tb_style, self._fallback = self._mode, mode, style, fb
            if self._tray:
                self._tray.show(self._tray_keys())
            if mode == old:
                return
            log_debug(f"display: {old} -> {mode} (setting {SETTINGS.get('display')}, {fb or style or '-'}, {why})")
            if self._taskbar:
                self._taskbar.set_active(mode == "taskbar")
            if mode == "tray":
                self._card_open = False
                self._park()
            else:
                if mode == "desktop":
                    self._restore_desktop_pos()
                self._show()
            if mode == "tray" and not load_ui().get("tray_hint") and self._tray:  # 第一次换到托盘：告诉用户图标可能收在「^」里
                save_ui(tray_hint=True)
                threading.Timer(2.0, lambda: self._tray.notify("claude", *TRAY_HINT[self._tray_lang()])).start()
        threading.Thread(target=lambda: run_js(self, "window.pull&&pull()", 3), daemon=True).start()  # 网页马上按新模式重画

    def _on_taskbar(self, info):
        """任务栏变了（Keeper 线程里调）：换个线程重新判断显示位置，免得两边的锁互相等。"""
        threading.Thread(target=self._apply_display, args=("taskbar changed",), daemon=True).start()

    def _may_show(self):
        """全屏程序关掉后要不要把窗口显示回来：托盘模式下只有卡片开着时才显示。"""
        return self._mode != "tray" or self._card_open

    def _park(self):
        """仅托盘模式下卡片收起时把窗口挪到屏幕外，而不是藏起来：WebView2 的窗口藏着时改了大小，
        再显示出来就是一片空白（实测），一直显示着它才会照常画。"""
        import ctypes
        u32 = ctypes.windll.user32
        u32.SetWindowPos(self._hwnd, 0, u32.GetSystemMetrics(76) - 4000, u32.GetSystemMetrics(77), 0, 0,
                         0x0001 | 0x0004 | 0x0010)  # SM_XVIRTUALSCREEN / SM_YVIRTUALSCREEN；NOSIZE | NOZORDER | NOACTIVATE

    def _show(self):
        import ctypes
        if not ctypes.windll.user32.IsWindowVisible(self._hwnd) and self._show_again:
            self._show_again()

    def _restore_desktop_pos(self):
        """从任务栏 / 托盘回到桌面：按 ui.json 记的位置（逻辑像素）放回去，靠哪个角就按哪个角对齐。"""
        import ctypes
        ui = load_ui()
        if ui.get("x") is None:
            return
        r, W, sc = self._rects()
        x, y, w, h = ui["x"] * sc, ui["y"] * sc, ui.get("w", 240) * sc, ui.get("h", 34) * sc
        cw, ch = r.r - r.l, r.b - r.t
        if x + w / 2 > (W.l + W.r) / 2:
            x += w - cw
        if y + h / 2 > (W.t + W.b) / 2:
            y += h - ch
        x, y = max(W.l, min(x, W.r - cw)), max(W.t, min(y, W.b - ch))
        ctypes.windll.user32.SetWindowPos(self._hwnd, 0, int(x), int(y), 0, 0, 0x0001 | 0x0004 | 0x0010)

    def _max_card_h(self):
        """卡片最多多高（逻辑像素）：任务栏 / 托盘模式下卡片向上长，不能超出屏幕。"""
        if not (IS_WIN and self._hwnd):
            return 0
        try:
            _, W, sc = self._rects()
            return int((W.b - W.t) / sc) - 96
        except Exception:
            return 0

    def _work_at(self, x, y):
        import ctypes
        from ctypes import wintypes

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]
        u32 = ctypes.windll.user32
        u32.MonitorFromPoint.restype = wintypes.HANDLE
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u32.GetMonitorInfoW(wintypes.HANDLE(u32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)), ctypes.byref(mi))
        return mi.rcWork

    def _place_tray_card(self):
        """仅托盘模式下卡片弹在托盘上方：右边对着点的那个图标（最多到屏幕右边留 12 px），底边离任务栏 12 px。"""
        import ctypes
        import taskbar
        r, _, sc = self._rects()
        ax, ay = self._tray_anchor or (None, None)
        if ax is None:
            tb = taskbar.rect(taskbar.u32.FindWindowW("Shell_TrayWnd", None))
            ax, ay = (tb[2] - 200 * sc, tb[1]) if tb else (r.r, r.b)
        W = self._work_at(ax, ay)
        right = min(ax + int(40 * sc), W.r - int(12 * sc))
        x, y = right - (r.r - r.l), W.b - int(12 * sc) - (r.b - r.t)
        ctypes.windll.user32.SetWindowPos(self._hwnd, 0, int(x), int(y), 0, 0, 0x0001 | 0x0004 | 0x0010)

    def card(self, is_open):
        """网页告诉我们卡片开了 / 关了：仅托盘模式下窗口跟着挪到托盘上方 / 屏幕外。"""
        self._card_open = bool(is_open)
        if self._mode != "tray" or not IS_WIN:
            return
        if is_open:
            self._show()
            self._place_tray_card()
        else:
            self._park()

    def notify(self, key, title, body=""):
        """切号、加载模型这类操作完成时卡片是关着的：用托盘图标弹通知。没有托盘图标就返回 False，网页会在条上闪一下。"""
        return bool(self._tray and self._tray.notify(key, title, body))

    def context_menu(self):
        if self._tray:
            self._tray.popup_menu()

    def tb_tip(self, text):
        """任务栏条上的悬停提示。条只有 40 px 高，网页里的提示画不下，又不能为了提示改窗口大小（WebView 会闪），
        所以用 WinForms 的 ToolTip，它是一个单独的小窗口，显示在条上方。"""
        if not (IS_WIN and self._window):
            return
        try:
            from System import Action
            from System.Drawing import Point
            from System.Windows.Forms import ToolTip
            import ctypes
            form = self._window.native
            sc = (ctypes.windll.user32.GetDpiForWindow(self._hwnd) or 96) / 96

            def run():
                if self._tip is None:
                    self._tip = ToolTip()
                    self._tip.ShowAlways = True
                if not text:
                    self._tip.Hide(form)
                    return
                h = int((str(text).count("\n") + 1) * 17 * sc + 10 * sc)
                self._tip.Show(str(text), form, Point(0, -h - int(8 * sc)), 10000)
            form.BeginInvoke(Action(run))
        except Exception:
            log_error("tb tip")

    # ---- 托盘线程用（tray.py）
    def _tray_snapshot(self):
        return ENGINE.snapshot()

    def _tray_lang(self):
        lang = SETTINGS.get("lang", "auto")
        if lang in ("zh", "en"):
            return lang
        try:
            import ctypes
            return "zh" if (ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF) == 0x04 else "en"
        except Exception:
            return "zh"

    def _tray_display(self):
        return SETTINGS.get("display", "desktop")

    def _tray_click(self, key, x, y):
        """左键点托盘图标：打开卡片，停在这个来源那一节；再点一次收起。"""
        self._tray_anchor = (x, y)
        run_js(self, f"window.trayOpen&&trayOpen({json.dumps(key)})", 5)

    def _tray_menu(self, cmd, arg):
        if cmd == "switch":
            run_js(self, f"window.menuSwitch&&menuSwitch({json.dumps(arg)})", 5)
        elif cmd in ("load", "unload", "models"):
            run_js(self, f"window.menuLocal&&menuLocal({json.dumps(cmd)},{json.dumps(arg)})", 5)
        elif cmd == "card":
            if self._mode == "tray":
                self._tray_anchor = None
            run_js(self, f"window.trayOpen&&trayOpen({json.dumps(arg)},true)", 5)
        elif cmd == "claude_login":
            if self.claude_login().get("state") == "cli_missing":
                self.open_url(CLAUDE_SETUP_URL)
        elif cmd == "refresh":
            ENGINE.kick()
        elif cmd == "display":
            self.set_display(arg)
        elif cmd == "quit":
            self.quit()

    # ---- 本地模型加载 / 卸载 / 切换
    def local_load(self, key=None):
        ENGINE.lmctl.load(key)
        return ENGINE.lmctl.build()

    def local_models(self):
        """展开模型列表时调：后台用 `lms ls` 刷新一次列表（一分钟内刷过就不跑）。"""
        ENGINE.lmctl.refresh_models()
        return ENGINE.lmctl.build()

    def local_unload(self):
        ENGINE.lmctl.unload()
        return ENGINE.lmctl.build()

    def _codex_auto_notify(self, event, target="", detail=""):
        lang = self._tray_lang()
        tpl = CODEX_AUTO_NOTES.get(lang, CODEX_AUTO_NOTES["zh"]).get(event)
        if not tpl:
            return
        title, body = tpl[0].format(target, detail), tpl[1].format(target, detail)
        self.notify("codex", title, body)

    # ---- Codex 手动切号（只给窗口用，不走 HTTP 接口）
    def switch_state(self):
        if not SETTINGS.get("codex_switch"):
            return {"enabled": False}
        try:
            st = ENGINE.switch.status()
            st["auto"] = ENGINE.codex_auto.status()
            return st
        except Exception:
            log_error("codex switch state")
            return {"enabled": False}

    def _switch_call(self, fn, *a):
        if not SETTINGS.get("codex_switch"):
            return {"ok": False, "error": "failed"}
        if ENGINE.codex_auto.is_busy():
            return {"ok": False, "error": "auto_busy"}
        ENGINE.codex_auto.cancel_countdown()
        try:
            fn(*a)
        except P_switch.SwitchError as e:
            return {"ok": False, "error": e.code}
        except Exception:
            log_error("codex switch")
            return {"ok": False, "error": "failed"}
        ENGINE.kick()
        return {"ok": True}

    def codex_auto_cancel(self):
        return {"ok": ENGINE.codex_auto.cancel_countdown()}

    def codex_auto_now(self):
        return {"ok": ENGINE.codex_auto.switch_now()}

    def codex_auto_stop(self):
        return {"ok": ENGINE.codex_auto.stop_resuming()}

    def codex_auto_dismiss(self):
        return {"ok": ENGINE.codex_auto.dismiss()}

    def codex_switch(self, slot, close=False):
        return self._switch_call(ENGINE.switch.switch, str(slot), bool(close))

    def codex_save(self):
        return self._switch_call(ENGINE.switch.save_current)

    def codex_refresh_tokens(self):
        """一键刷新：保存的身份全部换新令牌（正在用的号由 Codex 自己刷新）。"""
        if not SETTINGS.get("codex_switch"):
            return {"ok": False, "error": "failed"}
        try:
            r = ENGINE.codex_tokens(force=True)
        except P_switch.SwitchError as e:
            return {"ok": False, "error": e.code}
        except Exception:
            log_error("codex refresh tokens")
            return {"ok": False, "error": "failed"}
        if r is None:
            return {"ok": False, "error": "not_ready"}
        return {"ok": True, **r}

    def codex_add(self, close=False):
        return self._switch_call(ENGINE.switch.begin_login, bool(close))

    def codex_delete(self, slot):
        r = self._switch_call(ENGINE.switch.delete, str(slot))
        if r["ok"]:
            try:
                ENGINE.codex.forget(str(slot))
            except Exception:
                log_error("codex forget")
        return r

    def quit(self):
        ENGINE.codex_auto.shutdown()
        ENGINE.stop.set()
        if self._tray:
            self._tray.close()
        self._window.destroy()


def debug_variant():
    """排查用：data/debug_variant.txt 里写 0-4，逐步打开各项窗口特性（不存在则为正常模式）。"""
    try:
        with open(os.path.join(DATA, "debug_variant.txt"), "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def win32_tweaks(api):
    """透明 + 不出现在任务栏/Alt+Tab + 全屏程序（游戏、视频）时自动隐藏。"""
    import ctypes
    from ctypes import wintypes
    import taskbar
    user32 = ctypes.windll.user32
    form = None
    try:
        form = api._window.native
        hwnd = int(form.Handle.ToInt64())
    except Exception:
        hwnd = user32.FindWindowW(None, TITLE)
    if not hwnd:
        return
    api._hwnd = hwnd
    dv = debug_variant()
    if dv in (0, 1, 2):
        return
    try:
        apply_transparency(hwnd, form)
    except Exception:
        log_error("transparency")
    if dv == 3:
        return
    try:
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x80, 0x40000
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
    except Exception:
        pass

    class RECT(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

    def reapply(why):
        """DWM 的“玻璃”设置在显卡驱动重置、显示器重新连接后可能失效（窗口底色变成不透明的黑），重新套一次。"""
        try:
            apply_transparency(hwnd)
            if why:
                log_debug(f"transparency re-applied: {why}")
        except Exception:
            log_error("reapply transparency")

    def backdrop():
        v = ctypes.c_int(-1)  # Win10 没有这个属性，读不到时保持 -1
        ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 38, ctypes.byref(v), 4)  # DWMWA_SYSTEMBACKDROP_TYPE
        return v.value

    shell = user32.GetShellWindow()
    desktop = user32.GetDesktopWindow()
    my_pid = os.getpid()
    GA_ROOT = 2
    WS_EX_TRANSPARENT, WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x20, 0x80000, 0x08000000

    def win_info(w):
        cls, title = ctypes.create_unicode_buffer(128), ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(w, cls, 128)
        user32.GetWindowTextW(w, title, 128)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(w, ctypes.byref(pid))
        exe = ""
        try:
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
            if h:
                buf, n = ctypes.create_unicode_buffer(260), wintypes.DWORD(260)
                if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                    exe = os.path.basename(buf.value)
                ctypes.windll.kernel32.CloseHandle(h)
        except Exception:
            pass
        return cls.value, title.value, pid.value, exe

    def is_fullscreen(fg):
        """前台窗口铺满整块屏幕才算全屏；排除桌面、任务栏、自己，以及各种透明覆盖层（显卡/声卡浮窗等）。"""
        if not fg:
            return False, None
        fg = user32.GetAncestor(fg, GA_ROOT) or fg
        if fg in (hwnd, shell, desktop) or not user32.IsWindowVisible(fg):
            return False, None
        cls, title, pid, exe = win_info(fg)
        if pid == my_pid or cls in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
            return False, None
        ex = user32.GetWindowLongW(fg, GWL_EXSTYLE)
        if ex & WS_EX_TOOLWINDOW or (ex & WS_EX_LAYERED and ex & WS_EX_TRANSPARENT) or ex & WS_EX_NOACTIVATE:
            return False, None
        cloaked = ctypes.c_int(0)
        ctypes.windll.dwmapi.DwmGetWindowAttribute(fg, 14, ctypes.byref(cloaked), 4)  # DWMWA_CLOAKED
        if cloaked.value:
            return False, None
        r = RECT()
        user32.GetWindowRect(fg, ctypes.byref(r))
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        user32.GetMonitorInfoW(user32.MonitorFromWindow(fg, 2), ctypes.byref(mi))
        m = mi.rcMonitor
        full = r.l <= m.l and r.t <= m.t and r.r >= m.r and r.b >= m.b
        return full, (cls, title[:40], exe)

    def show_again():
        """用 ShowWindow 隐藏再显示后，WebView2 不会自己恢复绘制（窗口在、内容空白），
        所以显示后在界面线程里把 WebView2 控件的可见性切一下，强制它重新渲染。"""
        user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        try:
            from System import Action
            wv = getattr(getattr(form, "browser", None), "webview", None)
            if form is not None and wv is not None:
                def kick():
                    wv.Visible = False
                    wv.Visible = True
                    form.Refresh()
                form.Invoke(Action(kick))
        except Exception:
            log_error("show_again")
        reapply("shown again")
        user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # 重新置顶，不抢焦点

    api._show_again = show_again

    def display_sig():
        sm = user32.GetSystemMetrics  # 显示器数量 + 虚拟桌面范围 + 本窗口 DPI
        return sm(80), sm(76), sm(77), sm(78), sm(79), user32.GetDpiForWindow(hwnd)

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    def webview_offset():
        """WebView2 控件（窗体里唯一的子窗口）相对窗体左上角的偏移，正常是 (0, 0)。"""
        child = user32.GetWindow(hwnd, 5)  # GW_CHILD
        if not child:
            return None, None
        r, o = RECT(), POINT()
        user32.GetWindowRect(child, ctypes.byref(r))
        user32.ClientToScreen(hwnd, ctypes.byref(o))
        return (r.l - o.x, r.t - o.y), child

    def fix_webview(child, off, hidden):
        """WebView2 控件偶尔会被挪到窗体外面（见过往下偏 76 像素，150% 缩放下正好是窗体高度的 1.5 倍）：
        窗体还在、网页也正常，但窗体里什么都没画，整块透明，小组件就“消失”了，WinForms 自己不会挪回来。
        挪回左上角，并把当时的情况记下来，方便以后查是哪一步把它挤走的。"""
        w = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(w))
        log_debug(f"webview was off by {off}, moved back: window ({w.l},{w.t},{w.r},{w.b}) "
                  f"page {api._size} hidden={hidden}")
        user32.SetWindowPos(child, 0, 0, 0, 0, 0, 0x0001 | 0x0004 | 0x0010)  # NOSIZE | NOZORDER | NOACTIVATE

    def watch():
        hidden, streak, off_prev = False, 0, None
        sig, t_start, t_reapply = display_sig(), time.time(), time.time()
        while not ENGINE.stop.is_set():
            try:
                s2, b = display_sig(), backdrop()
                if s2 != sig:
                    reapply(f"display changed {sig} -> {s2}")
                    sig, t_reapply = s2, time.time()
                elif b > 1:  # 系统背景（Mica / 亚克力）被打开了，窗口此时是不透明的
                    reapply(f"backdrop was {b}")
                    t_reapply = time.time()
                elif time.time() - t_start < 300 and time.time() - t_reapply > 30:
                    reapply(None)  # 开机后显卡驱动 / 显示器可能还会重置一次，前 5 分钟定时补一次
                    t_reapply = time.time()
                off, child = webview_offset()
                if off and off != (0, 0) and off == off_prev:  # 连续两次一样才算：拖动时两次读数之间窗口可能在动
                    fix_webview(child, off, hidden)
                    off = None
                off_prev = off
                fs, info = (False, None)
                if SETTINGS.get("hide_on_fullscreen", True):
                    fs, info = is_fullscreen(user32.GetForegroundWindow())
                streak = streak + 1 if fs else 0
                # 连续两次（约 3 秒）都是全屏才隐藏，避免误触。看窗口实际可见与否：换显示位置时可能刚被显示出来
                if streak >= 2 and user32.IsWindowVisible(hwnd) and api._mode != "tray":  # 托盘模式下平时就在屏幕外
                    log_debug(f"hide for fullscreen window {info}")
                    user32.ShowWindow(hwnd, 0)
                    hidden = True
                elif not fs and hidden:
                    hidden = False
                    if api._may_show():  # 仅托盘模式下窗口平时就是藏着的
                        log_debug("show (fullscreen window gone)")
                        show_again()
            except Exception:
                log_error("fullscreen watch")
            time.sleep(1.5)
    threading.Thread(target=watch, daemon=True).start()

    try:  # 显示位置：Keeper 一直读任务栏（任务栏模式放不下时要知道什么时候能回来），托盘线程管图标和右键菜单
        import tray
        api._taskbar = taskbar.Keeper(hwnd, SETTINGS.get("taskbar_gap", 8), api._on_taskbar, log_debug, log_error)
        api._taskbar.start()
        api._tray = tray.Tray(api, log_debug, log_error)
        api._tray.start()
    except Exception:
        log_error("display setup")
    api._apply_display("start")


def restart_self(api, why, env_count=None):
    """重启自己。env_count 是额外要 +1 的计数（环境变量名），用来限制同一种原因的重启次数。"""
    if shutting_down():  # 关机时 WebView2 先被关掉也会触发这里，这时再开一个只会弹报错
        return
    log_debug(f"restart: {why}")
    try:
        import subprocess
        cmd = [sys.executable] if paths.FROZEN else [sys.executable, os.path.abspath(__file__)]
        env = dict(os.environ)
        for k in ("AIW_RESTARTS", env_count):
            if k:
                env[k] = str(int(env.get(k, "0") or 0) + 1)
        subprocess.Popen(cmd, cwd=paths.ROOT, env=env, creationflags=0x08000000 if IS_WIN else 0)
    except Exception:
        log_error("restart")
        return
    if ENGINE is not None:
        ENGINE.codex_auto.shutdown()
        ENGINE.stop.set()
    if api._tray:  # 不删掉的话旧图标要等鼠标划过才消失
        api._tray.close()
    try:
        api._window.destroy()
    except Exception:
        pass
    finally:
        os._exit(0)


def hook_process_failed(api, last=True):
    """订阅 WebView2 的 ProcessFailed：GPU 进程崩溃时 JS 还活着、窗口却画不出东西（透明窗口=直接消失），
    普通的心跳检测发现不了，所以直接听这个事件，任何子进程挂掉都自动重启。"""
    try:
        from System import Action
        form = api._window.native
        wv = form.browser.webview

        def attach():
            core = wv.CoreWebView2
            if core is None:
                raise RuntimeError("CoreWebView2 not ready")

            def on_failed(sender, args):
                try:
                    kind = str(args.ProcessFailedKind)
                except Exception:
                    kind = "?"
                log_debug(f"webview process failed: {kind}")
                threading.Thread(target=restart_self, args=(api, f"webview {kind}"), daemon=True).start()
            core.ProcessFailed += on_failed
            api._pf_handler = on_failed
        form.Invoke(Action(attach))
        log_debug("webview crash hook attached")
        return True
    except Exception:
        if last:  # 启动时 WebView2 常常还没就绪，会反复重试，只有最后一次失败才记
            log_error("hook_process_failed")
        return False


SOFTWARE_GL = ("swiftshader", "basic render", "warp", "llvmpipe", "software")


def run_js(api, code, timeout=8):
    """在网页里执行一段 JS；超时或出错返回 (False, 异常)。"""
    res = [None]

    def probe():
        try:
            res[0] = api._window.evaluate_js(code)
        except Exception as e:  # noqa
            res[0] = e
    t = threading.Thread(target=probe, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive() or isinstance(res[0], Exception):
        return False, res[0]
    return True, res[0]


def check_renderer(api, last):
    """WebView2 的 GPU 进程出问题（开机时显卡还没就绪、显存被占满等）后，Chromium 会整个进程
    改用软件渲染，透明窗口就可能变成不透明，而且不会自己恢复。查一下 WebGL 用的是什么渲染器：
    这台电脑以前用过显卡、现在却是软件渲染 / 拿不到 WebGL，就重启自己（最多连续 2 次）。"""
    ok, r = run_js(api, "window.__gpu ? window.__gpu() : ''")
    if not ok or not r:
        return last
    r = str(r)[:160]
    if r != last:
        log_debug(f"webview renderer: {r}")
    soft = r == "none" or any(k in r.lower() for k in SOFTWARE_GL)
    if not soft:
        if load_ui().get("gpu_renderer") != r:
            save_ui(gpu_renderer=r)
        return r
    if load_ui().get("gpu_renderer") and not ENGINE.stop.is_set():  # 这台电脑本来能用显卡
        n = int(os.environ.get("AIW_GPU_RESTARTS", "0") or 0)
        if n < 2:
            restart_self(api, f"webview fell back to software rendering ({r})", env_count="AIW_GPU_RESTARTS")
        elif r != last:
            log_debug("still software rendering after 2 restarts, leaving it")
    return r


def health_check(api):
    """WebView2 偶尔会崩（窗口变空白/消失），检测到就自动重启自己。"""
    fails = 0
    t0 = time.time()
    if IS_WIN:  # 崩溃监听一就绪就挂上：开机时 GPU 进程常常在头几秒就出问题
        while not ENGINE.stop.is_set() and not hook_process_failed(api, last=time.time() - t0 > 60):
            if time.time() - t0 > 60:
                break
            time.sleep(1)
    time.sleep(max(0.0, 15 - (time.time() - t0)))  # 开机时页面加载慢，留点时间再开始探测
    gpu_check = IS_WIN and SETTINGS.get("webview_gpu", True)
    renderer, next_gpu = None, 0
    while not ENGINE.stop.is_set():
        ok, r = run_js(api, "1+1")
        ok = ok and r == 2
        fails = 0 if ok else fails + 1
        if fails >= 2 and not ENGINE.stop.is_set():
            restart_self(api, f"webview unresponsive ({r!r})"[:200])
        if ok and gpu_check and time.time() >= next_gpu:
            # 刚启动的 5 分钟里每 20 秒查一次，之后每 5 分钟
            next_gpu = time.time() + (20 if time.time() - t0 < 300 else 300)
            renderer = check_renderer(api, renderer)
        time.sleep(5)


def file_watcher(api):
    """开发模式：改了 Python 代码自动重启，改了界面自动刷新。"""
    import glob

    def mt(fs):
        out = []
        for f in fs:
            try:
                out.append(os.path.getmtime(f))
            except OSError:
                out.append(0)
        return out
    code_files = lambda: sorted(glob.glob(os.path.join(paths.APP_DIR, "*.py")) +  # noqa: E731
                                glob.glob(os.path.join(paths.APP_DIR, "providers", "*.py")))
    code, ui = mt(code_files()), mt([paths.UI_HTML])
    log_debug("watcher started")
    flag = os.path.join(DATA, "dev_hide_test")
    while not ENGINE.stop.is_set():
        time.sleep(1.0)
        if os.path.exists(flag) and api._hwnd:  # 开发自测：模拟“全屏隐藏后再显示”
            try:
                with open(flag, "r", encoding="utf-8") as f:
                    how = f.read().strip()
                os.remove(flag)
                import ctypes
                log_debug(f"dev hide test: {how}")
                if how == "quit":
                    api.quit()
                    continue
                if how.startswith("display:"):  # 换显示位置（desktop / taskbar / tray），测试脚本用
                    api.set_display(how.split(":", 1)[1])
                    continue
                if how.startswith("hang"):  # 界面线程卡住几秒（默认 6），看任务栏会不会跟着卡（taskbar.py 的 owner 办法）
                    from System import Action
                    secs = float(how[4:] or 6)
                    api._window.native.Invoke(Action(lambda: time.sleep(secs)))
                    log_debug("dev hang test: ui thread free again")
                    continue
                ctypes.windll.user32.ShowWindow(api._hwnd, 0)
                time.sleep(2)
                if how == "old":
                    ctypes.windll.user32.ShowWindow(api._hwnd, 4)
                else:
                    api._show_again()
            except Exception:
                log_error("dev hide test")
        c2, u2 = mt(code_files()), mt([paths.UI_HTML])
        if c2 != code:
            time.sleep(0.8)
            code = c2
            restart_self(api, "code changed")
        if u2 != ui:
            ui = u2
            log_debug("ui changed, reloading")
            api._size = (0, 0)
            try:
                with open(paths.UI_HTML, "r", encoding="utf-8") as f:
                    api._window.load_html(f.read())  # load_url 会命中缓存，直接塞新内容
            except Exception:
                log_error("reload")


def main():
    global ENGINE, SETTINGS
    if not single_instance():
        return
    SETTINGS = S.Settings(DATA)
    ENGINE = Engine(SETTINGS)
    ENGINE.start()
    if IS_WIN:
        try:
            watch_session_end()
        except Exception:
            log_error("watch_session_end")
    if SETTINGS.get("http_enabled", True):
        for _ in range(20):  # 自动重启时旧进程可能还占着端口
            try:
                start_http(SETTINGS)
                break
            except OSError:
                time.sleep(0.3)

    if not SETTINGS.get("webview_gpu", True):
        # 软件渲染：不占显存，但会让 Win11 微软拼音候选栏消失，只建议在 GPU 进程频繁崩溃时手动关掉
        os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
            os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "") + " --disable-gpu").strip()
    wait_for_desktop()
    import webview
    ui = load_ui()
    api = Api()
    ENGINE._notify_cb = api._codex_auto_notify
    W0, H0 = 240, 34
    x, y = ui.get("x"), ui.get("y")
    try:
        screens = [(s.x, s.y, s.x + s.width, s.y + s.height) for s in webview.screens]
    except Exception:
        screens = []
    primary = screens[0] if screens else (0, 0, 1920, 1080)
    if x is None:
        x, y = primary[2] - W0 - 24, primary[1] + 24
    else:
        w, h = ui.get("w", W0), ui.get("h", H0)
        cx, cy = x + w / 2, y + h / 2
        # 按窗口中心所在的那块屏幕还原（多显示器时不再被拉回主屏）
        L, T, R, B = next((s for s in screens if s[0] <= cx < s[2] and s[1] <= cy < s[3]), primary)
        if cx > (L + R) / 2:
            x = x + w - W0
        if cy > (T + B) / 2:
            y = y + h - H0
        x, y = max(L, min(x, R - W0)), max(T, min(y, B - H0))
    if SETTINGS.get("display", "desktop") != "desktop":  # 任务栏 / 托盘模式：先放在屏幕外，摆好位置再出来，不在桌面上闪一下
        x, y = min(s[0] for s in screens or [primary]) - 4000, primary[1]
    dv = debug_variant()
    if dv is not None:
        log_debug(f"debug variant {dv}")
    if IS_WIN and dv not in (0, 1, 2):
        try:
            keep_mica_off()
        except Exception:
            log_error("keep_mica_off")
    win = webview.create_window(
        TITLE, paths.UI_HTML, js_api=api, width=W0, height=H0, x=x, y=y, min_size=(60, 24),
        resizable=False, frameless=True, easy_drag=False,
        on_top=dv != 1, transparent=dv not in (0, 1, 2), hidden=dv == 0,
        focus=not (dv is None or dv >= 4),  # 正常模式 focus=False（WS_EX_NOACTIVATE，不抢焦点）
        background_color="#000000" if dv not in (0, 1, 2) else "#1E1E1D")
    api._window = win

    def on_moved(*args):
        if api._mode != "desktop" or SETTINGS.get("display", "desktop") != "desktop":  # 任务栏 / 托盘上的位置是算出来的，不记
            return
        try:  # 记住窗口四边，重启时按固定的那个角还原
            save_ui(x=win.x, y=win.y, w=win.width, h=win.height)
        except Exception:
            pass

    def on_shown():
        log_debug(f"shown v{VERSION} data={DATA}")
        if IS_WIN:
            try:
                win32_tweaks(api)
            except Exception:
                log_error("win32")
        if SETTINGS.get("dev_reload") and not paths.FROZEN:
            threading.Thread(target=file_watcher, args=(api,), daemon=True).start()
        threading.Thread(target=health_check, args=(api,), daemon=True).start()
    win.events.moved += on_moved
    win.events.shown += on_shown
    webview.start(debug=bool(os.environ.get("AIW_DEBUG")))
    ENGINE.stop.set()
    if api._tray:
        api._tray.close()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log_error("main")
        raise
