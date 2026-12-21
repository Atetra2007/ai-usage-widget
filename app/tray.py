"""托盘图标（每个来源一个）、右键菜单和操作完成后的通知。

都在一个单独的线程里跑：自己建一个不显示的顶层窗口收托盘消息（顶层窗口才收得到 explorer 重启时广播的
TaskbarCreated，收到就把图标重新加回去）。Shell_NotifyIcon 和菜单（TrackPopupMenuEx）直接用 Win32：
Win11 下系统菜单是圆角的，打开 AllowDark 以后跟着系统深浅色走。图标用 System.Drawing 画（pywebview 在
Windows 上已经加载了 .NET），按任务栏的 DPI 和深浅色画，内容变了才重画。

host 是 main.Api，用到它的 _tray_snapshot / _tray_lang / _tray_click / _tray_menu / switch_state。
"""
import ctypes
import re
import threading
import time
from ctypes import wintypes

import taskbar
from providers.claude import needs_login

KEYS = ("claude", "codex", "local", "antigravity")   # 图标 uID 依次是 1、2、3、4（Windows 按 exe 路径 + uID 记住用户把哪个拖到了任务栏上，
                                                    # 所以新来源只能加在最后）
WM_APP = 0x8000
WM_TRAY, WM_MENU, WM_NOTE = WM_APP + 1, WM_APP + 2, WM_APP + 3
WM_TIMER, WM_DESTROY, WM_CLOSE, WM_CONTEXTMENU = 0x0113, 0x0002, 0x0010, 0x007B
NIN_SELECT, NIN_KEYSELECT = 0x0400, 0x0401
NIM_ADD, NIM_MODIFY, NIM_DELETE, NIM_SETVERSION = 0, 1, 2, 4
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO, NIF_SHOWTIP = 0x01, 0x02, 0x04, 0x10, 0x80
NIIF_INFO, NIIF_RESPECT_QUIET_TIME = 0x01, 0x80
MF_STRING, MF_GRAYED, MF_CHECKED, MF_POPUP, MF_SEPARATOR = 0x0000, 0x0001, 0x0008, 0x0010, 0x0800
TPM_RIGHTBUTTON, TPM_RIGHTALIGN, TPM_BOTTOMALIGN, TPM_NONOTIFY, TPM_RETURNCMD = 0x0002, 0x0008, 0x0020, 0x0080, 0x0100

T = {
    "zh": {"reset_in": "{0} 后重置", "window_reset": "窗口已重置", "weekly": "本周 {0}%", "week_only": "每周额度", "m": "{0}分钟",
           "wk": ["周日", "周一", "周二", "周三", "周四", "周五", "周六"], "no_data": "暂无数据", "fast": "偏快，预计 {0} 用完",
           "alt": "{0} 还剩 {1}%", "other": "其他账号", "local": "本地模型", "generating": "生成中", "idle": "空闲",
           "unloaded": "模型未加载", "loading": "加载中 {0}", "unloading": "卸载中…", "vram": "显存 {0}/{1}G", "no_logs": "没找到本地模型日志",
           "m_codex": "Codex · 当前：{0}", "m_unsaved": "还没保存", "m_switch_to": "切换到", "m_manage": "管理身份…",
           "m_local": "本地模型 · {0}", "m_loaded": "已加载 {0}", "m_pick": "切换模型", "m_load_pick": "加载模型", "m_pick_card": "选择模型…",
           "m_unload": "卸载", "m_unload_all": "全部卸载", "m_refresh": "刷新", "m_settings": "设置…", "m_display": "显示位置",
           "d_desktop": "桌面", "d_taskbar": "任务栏", "d_tray": "托盘", "m_quit": "退出",
           "m_claude_login": "登录 Claude Code…", "m_claude_wait": "Claude Code · 等待浏览器授权…",
           "unused": "未使用", "ag_off": "没在运行 · {0} 的数据", "ag_off_none": "没在运行，打开 Antigravity 后显示额度",
           "ag_stale": "取不到最新额度 · {0} 的数据"},
    "en": {"reset_in": "resets in {0}", "window_reset": "window reset", "weekly": "week {0}%", "week_only": "weekly limit", "m": "{0}m",
           "wk": ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"], "no_data": "no data", "fast": "burning fast, out by {0}",
           "alt": "{0} has {1}% left", "other": "Other account", "local": "Local model", "generating": "generating", "idle": "idle",
           "unloaded": "model not loaded", "loading": "loading {0}", "unloading": "unloading…", "vram": "VRAM {0}/{1}G",
           "no_logs": "no local model logs found",
           "m_codex": "Codex · current: {0}", "m_unsaved": "not saved", "m_switch_to": "Switch to", "m_manage": "Manage identities…",
           "m_local": "Local model · {0}", "m_loaded": "{0} loaded", "m_pick": "Switch model", "m_load_pick": "Load model", "m_pick_card": "Choose model…",
           "m_unload": "Unload", "m_unload_all": "Unload all", "m_refresh": "Refresh", "m_settings": "Settings…",
           "m_display": "Show on", "d_desktop": "Desktop", "d_taskbar": "Taskbar", "d_tray": "Tray", "m_quit": "Quit",
           "m_claude_login": "Log in to Claude Code…", "m_claude_wait": "Claude Code · waiting for browser sign-in…",
           "unused": "unused", "ag_off": "not running · data from {0}", "ag_off_none": "not running; open Antigravity to see usage",
           "ag_stale": "can't get the latest usage · data from {0}"},
}

HWND, HICON, HMENU = wintypes.HWND, wintypes.HICON, wintypes.HMENU
LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
u32, k32, shell32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32"), ctypes.WinDLL("shell32")  # 单独一份，改 argtypes 不影响别处
for _n, _r, _a in (
        ("DefWindowProcW", LRESULT, [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
        ("CreateWindowExW", HWND, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, HWND, HMENU, wintypes.HINSTANCE, wintypes.LPVOID]),
        ("DestroyWindow", wintypes.BOOL, [HWND]),
        ("GetMessageW", wintypes.BOOL, [ctypes.c_void_p, HWND, wintypes.UINT, wintypes.UINT]),
        ("TranslateMessage", wintypes.BOOL, [ctypes.c_void_p]),
        ("DispatchMessageW", LRESULT, [ctypes.c_void_p]),
        ("PostMessageW", wintypes.BOOL, [HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]),
        ("PostQuitMessage", None, [ctypes.c_int]),
        ("SetTimer", ctypes.c_size_t, [HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]),
        ("RegisterWindowMessageW", wintypes.UINT, [wintypes.LPCWSTR]),
        ("CreatePopupMenu", HMENU, []),
        ("AppendMenuW", wintypes.BOOL, [HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]),
        ("TrackPopupMenuEx", wintypes.BOOL, [HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, HWND, ctypes.c_void_p]),
        ("DestroyMenu", wintypes.BOOL, [HMENU]),
        ("SetForegroundWindow", wintypes.BOOL, [HWND]),
        ("GetForegroundWindow", HWND, []),
        ("GetWindowThreadProcessId", wintypes.DWORD, [HWND, ctypes.c_void_p]),
        ("AttachThreadInput", wintypes.BOOL, [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]),
        ("GetCursorPos", wintypes.BOOL, [ctypes.c_void_p]),
        ("DestroyIcon", wintypes.BOOL, [HICON]),
        ("GetSystemMetricsForDpi", ctypes.c_int, [ctypes.c_int, wintypes.UINT]),
        ("GetDpiForWindow", wintypes.UINT, [HWND]),
        ("FindWindowW", HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]),
        ("MonitorFromPoint", wintypes.HANDLE, [wintypes.POINT, wintypes.DWORD]),
        ("GetMonitorInfoW", wintypes.BOOL, [wintypes.HANDLE, ctypes.c_void_p])):
    _f = getattr(u32, _n)
    _f.restype, _f.argtypes = _r, _a
k32.GetModuleHandleW.restype = wintypes.HMODULE
k32.GetCurrentThreadId.restype = wintypes.DWORD
shell32.Shell_NotifyIconW.restype = wintypes.BOOL
shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.c_void_p]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", HWND), ("uID", wintypes.UINT), ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT), ("hIcon", HICON), ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD), ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT), ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID), ("hBalloonIcon", HICON)]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


# ---------------------------------------------------------------- 图标内容（和网页里同样的算法）
def level(w, st):
    if not w:
        return ""
    if w["used"] >= st.get("danger", 90):
        return "bad"
    if w["used"] >= st.get("warn", 70) or (w.get("ahead") and w.get("eta")):
        return "warn"
    return "ok"


def left_pct(w):
    """显示用的剩余百分比（100 - 已用）；颜色阈值仍按已用算。窗口已过重置时间、新数据还没到时按满额算。"""
    if w.get("reset_passed") or (w.get("resets_at") and w["resets_at"] <= time.time()):
        return 100
    return round(min(100.0, max(0.0, 100 - (w.get("used") or 0))))


def until(ts, L):
    s = ts - time.time()
    if s <= 0:
        return L["window_reset"]
    m = round(s / 60)
    if m < 60:
        return L["m"].format(m)
    if m // 60 < 24:
        return f"{m // 60}h{m % 60:02d}m"
    d = time.localtime(ts)
    return L["wk"][int(time.strftime("%w", d))] + time.strftime(" %H:%M", d)


def pretty_model(m):
    return re.sub(r"-(UD-)?(I?Q\d.*|F16|BF16|MXFP4.*)$", "", m or "", flags=re.I)


def lm_name(C, key):
    """模型 key 在列表里的名字（和卡片里一样），找不到就用 key 凑一个。"""
    m = next((x for x in (C or {}).get("models") or [] if x.get("key") == key), None)
    return m["name"] if m else pretty_model((key or "").split("/")[-1])


def gib(b):
    g = (b or 0) / 1073741824  # 和显存一样按 GiB
    return f"{round(g)}G" if g >= 10 else f"{g:.1f}G"


def best_other(d, st):
    """其他账号里额度最充足的那个 (名字, 剩余 %)，用来提示可以切过去。"""
    best = None
    for e in d.get("accounts") or []:
        if e.get("anon") or e.get("current"):
            continue
        ws = [x for x in (e.get("five_hour"), e.get("weekly")) if x]
        if not ws:
            continue
        used = max(x["used"] for x in ws)
        if used < st.get("warn", 70) and (not best or 100 - used > best[1]):
            best = (e.get("label") or "?", round(100 - used))
    return best


def reset_text(w, L):
    if w.get("reset_passed"):
        return L["window_reset"]
    if not w.get("resets_at"):
        return L["unused"]  # Antigravity 满额的窗口没有重置时间
    return L["reset_in"].format(until(w["resets_at"], L))


def clock(ts):
    """今天的只写时间，更早的带上日期（和网页里的 ago 一样）。"""
    d = time.localtime(ts)
    return time.strftime("%H:%M" if time.strftime("%Y%m%d", d) == time.strftime("%Y%m%d") else "%m-%d %H:%M", d)


NAMES = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}


def quota_item(key, st, L):
    d = st.get(key) or {}
    w, wk = d.get("five_hour"), d.get("weekly")
    wk_only = not w and bool(wk)
    if wk_only:
        w, wk = wk, None
    sub = d.get("account") if key == "codex" else d.get("group") if key == "antigravity" else None
    head = NAMES[key] + (f" · {sub}" if sub else "")
    off = None
    if key == "antigravity" and not d.get("running"):
        off = L["ag_off"].format(clock(d["updated"])) if d.get("updated") and w else L["ag_off_none"]
    elif key == "antigravity" and d.get("error") and d.get("updated") and w:
        off = L["ag_stale"].format(clock(d["updated"]))  # 开着但这次没取到：下面是上次的数
    if not w:
        return {"kind": "ring", "pct": None, "lv": "", "tip": head + "\n" + (off or L["no_data"])}
    if not w.get("reset_passed") and w.get("resets_at") and w["resets_at"] <= time.time():
        w = {**w, "used": 0.0, "reset_passed": True, "eta": None, "ahead": False}  # 数据还没刷新，窗口已经过了重置时间
    pct, lv = left_pct(w), level(w, st)  # 数字是剩余；圆环和以前一样按已用画（arc）
    lines = [f"{head}  {pct}%",
             (L["week_only"] + " · " if wk_only else "") + reset_text(w, L)
             + (" · " + L["weekly"].format(left_pct(wk)) if wk else "")]
    if w.get("eta") and lv != "bad":
        lines.append(L["fast"].format(time.strftime("%H:%M", time.localtime(w["eta"]))))
    alt = best_other(d, st) if key == "codex" and lv in ("warn", "bad") else None
    if alt:
        lines.append(L["alt"].format(*alt))
    if key == "antigravity":  # 其他组只写剩余（提示最多 127 个字）
        for i, g in enumerate(d.get("groups") or []):
            gw = g.get("five_hour") or g.get("weekly")
            if i != d.get("main") and gw:
                lines.append(f"{g.get('name')}  {left_pct(gw)}%")
        if off:
            lines.append(off)
    return {"kind": "ring", "pct": pct, "arc": round(w["used"]), "lv": lv, "tip": "\n".join(lines)}


def load_text(C):
    """加载计时，Basalt 报了进度就跟在后面：1:05 · 42%。"""
    e = int((C or {}).get("elapsed") or 0)
    p = (C or {}).get("percent")
    return f"{e // 60}:{e % 60:02d}" + (f" · {p}%" if p is not None else "")


def local_state(st):
    L, C = st.get("local") or {}, st.get("lmctl")
    cs = C.get("state") if C else None
    gen, busy = bool(L.get("generating")), cs in ("loading", "unloading")
    up = cs == "loaded" if C else bool(L.get("loaded"))
    return L, C, cs, gen, busy, up


def local_item(st, Ls):
    L, C, cs, gen, busy, up = local_state(st)
    model = pretty_model(L.get("model")) or Ls["local"]
    lines = [f"{model}  {round(L.get('speed') or 0) if gen else 0} tok/s" if L.get("ok") else model]
    if busy:
        state = Ls["loading"].format(load_text(C)) if cs == "loading" else Ls["unloading"]
    elif not L.get("ok") and not C:
        state = Ls["no_logs"]
    else:
        state = Ls["generating"] if gen else Ls["idle"] if up else Ls["unloaded"]
    g = L.get("gpu")
    if g:
        state += " · " + Ls["vram"].format(f"{g['used']:.1f}", f"{g['total']:.1f}")
    lines.append(state)
    return {"kind": "bolt", "pct": None, "lv": "live" if gen else "busy" if busy else "idle" if up else "off",
            "tip": "\n".join(lines), "spin": busy}


# ---------------------------------------------------------------- 画图标
COLORS = {True: {"text": (255, 255, 255, 255), "track": (255, 255, 255, 72), "ok": (85, 219, 160, 255), "warn": (255, 194, 77, 255),
                 "bad": (255, 128, 112, 255), "idle": (255, 255, 255, 230), "off": (255, 255, 255, 110)},
          False: {"text": (17, 17, 17, 255), "track": (0, 0, 0, 56), "ok": (30, 143, 91, 255), "warn": (176, 114, 5, 255),
                  "bad": (201, 62, 46, 255), "idle": (17, 17, 17, 230), "off": (0, 0, 0, 110)}}
BOLT = ((.58, .06), (.2, .56), (.46, .56), (.38, .94), (.8, .42), (.54, .42), (.66, .06))


def draw_icon(spec, dark, size):
    """返回 HICON（int）；用完要 DestroyIcon。"""
    from System.Drawing import Bitmap, Color, Font, FontStyle, Graphics, GraphicsUnit, Pen, PointF, RectangleF, SolidBrush, \
        StringAlignment, StringFormat
    from System.Drawing.Drawing2D import LineCap, SmoothingMode
    from System.Drawing.Imaging import PixelFormat
    from System.Drawing.Text import TextRenderingHint
    C = COLORS[dark]
    col = lambda k: Color.FromArgb(C[k][3], C[k][0], C[k][1], C[k][2])  # noqa: E731
    bmp = Bitmap(size, size, PixelFormat.Format32bppArgb)
    g = Graphics.FromImage(bmp)
    try:
        g.SmoothingMode = SmoothingMode.AntiAlias
        g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit
        lw = max(1.5, size * 0.12)
        inset = lw / 2 + size * 0.02
        box = RectangleF(inset, inset, size - 2 * inset, size - 2 * inset)
        if spec["kind"] == "ring":
            g.DrawEllipse(Pen(col("track"), lw), box)
            pct, arc = spec["pct"], spec.get("arc")
            if arc:
                p = Pen(col(spec["lv"] or "ok"), lw)
                p.StartCap = p.EndCap = LineCap.Round
                g.DrawArc(p, box, -90, 360 * min(arc, 100) / 100)
            text = "—" if pct is None else str(pct)
            fs, inner = size * 0.47, size - 2 * lw - 1
            font = Font("Segoe UI", fs, FontStyle.Bold, GraphicsUnit.Pixel)
            while g.MeasureString(text, font).Width > inner * 1.25 and fs > 6:
                fs -= 0.5
                font = Font("Segoe UI", fs, FontStyle.Bold, GraphicsUnit.Pixel)
            sf = StringFormat()
            sf.Alignment = sf.LineAlignment = StringAlignment.Center
            g.DrawString(text, font, SolidBrush(col("text")), RectangleF(0, size * 0.03, size, size), sf)
        else:
            lv = {"live": "ok", "busy": "warn"}.get(spec["lv"], spec["lv"])
            if spec.get("spin"):  # 加载中：外面一圈转起来（每秒重画一次）
                g.DrawEllipse(Pen(col("track"), lw * 0.8), box)
                p = Pen(col("warn"), lw * 0.8)
                p.StartCap = p.EndCap = LineCap.Round
                g.DrawArc(p, box, (time.time() * 120) % 360, 100)
                k, o = 0.62, size * 0.19
            else:
                k, o = 1.0, 0.0
            pts = [PointF(o + x * size * k, o + y * size * k) for x, y in BOLT]
            from System import Array
            g.FillPolygon(SolidBrush(col(lv)), Array[PointF](pts))
        return int(bmp.GetHicon().ToInt64())
    finally:
        g.Dispose()
        bmp.Dispose()


# ---------------------------------------------------------------- 托盘线程
class Tray:
    def __init__(self, host, log, err):
        self.host, self.log, self.err = host, log, err
        self.hwnd = None
        self.want = []          # 要显示的图标（KEYS 里的子集）
        self.icons = {}         # key -> {"hicon", "sig", "tip", "added"}
        self.notes = []
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self._proc = None
        self._created_msg = 0

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        self.ready.wait(3)

    def show(self, keys):
        with self.lock:
            self.want = [k for k in KEYS if k in keys]
        if self.hwnd:
            u32.PostMessageW(self.hwnd, WM_TIMER, 1, 0)  # 马上对一遍，不等下一秒

    def shown(self):
        return [k for k in KEYS if self.icons.get(k, {}).get("added")]

    def notify(self, key, title, body):
        """用托盘图标弹一条系统通知；一个图标都没显示时返回 False（网页会改成在条上闪一下）。"""
        keys = self.shown()
        if not keys or not self.hwnd:
            return False
        with self.lock:
            self.notes.append((key if key in keys else keys[0], title, body))
        u32.PostMessageW(self.hwnd, WM_NOTE, 0, 0)
        return True

    def popup_menu(self):
        """在鼠标位置弹右键菜单（任务栏条 / 桌面胶囊上右键）。"""
        if self.hwnd:
            u32.PostMessageW(self.hwnd, WM_MENU, 0, 0)

    def close(self):
        if self.hwnd:
            u32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            time.sleep(0.3)

    # ---- 线程里
    def _run(self):
        try:
            ux = ctypes.WinDLL("uxtheme")
            mode = ux[135]  # SetPreferredAppMode（未公开，Win10 1903 起有）：1 = AllowDark，菜单跟着系统深浅色
            mode.argtypes = [ctypes.c_int]
            mode(1)
            ux[136]()       # FlushMenuThemes
        except Exception:
            pass
        self._proc = WNDPROC(self._wndproc)
        wc = WNDCLASSW(lpfnWndProc=self._proc, hInstance=k32.GetModuleHandleW(None), lpszClassName="AIUsageWidgetTray")
        u32.RegisterClassW(ctypes.byref(wc))
        self.hwnd = u32.CreateWindowExW(0, wc.lpszClassName, "AI Usage Widget tray", 0, 0, 0, 0, 0,
                                        None, None, wc.hInstance, None)
        if not self.hwnd:
            self.log(f"tray window failed: {ctypes.GetLastError()}")
            self.ready.set()
            return
        try:
            ux = ctypes.WinDLL("uxtheme")
            allow = ux[133]  # AllowDarkModeForWindow
            allow.argtypes = [HWND, wintypes.BOOL]
            allow(self.hwnd, True)
        except Exception:
            pass
        self._created_msg = u32.RegisterWindowMessageW("TaskbarCreated")
        u32.SetTimer(self.hwnd, 1, 1000, None)
        self.ready.set()
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def _wndproc(self, hwnd, msg, wp, lp):
        try:
            if msg == WM_TRAY:
                ev, uid = lp & 0xFFFF, (lp >> 16) & 0xFFFF
                x, y = ctypes.c_short(wp & 0xFFFF).value, ctypes.c_short((wp >> 16) & 0xFFFF).value
                key = KEYS[uid - 1] if 1 <= uid <= len(KEYS) else None
                if ev in (NIN_SELECT, NIN_KEYSELECT) and key:
                    threading.Thread(target=self.host._tray_click, args=(key, x, y), daemon=True).start()
                elif ev == WM_CONTEXTMENU:
                    self._menu(x, y)
                return 0
            if msg == WM_TIMER:
                self._sync()
                return 0
            if msg == WM_MENU:
                pt = wintypes.POINT()
                u32.GetCursorPos(ctypes.byref(pt))
                self._menu(pt.x, pt.y)
                return 0
            if msg == WM_NOTE:
                self._flush_notes()
                return 0
            if msg == self._created_msg and msg:  # explorer 重启：图标都没了，重新加
                for ic in self.icons.values():
                    ic["added"] = False
                self._sync()
                return 0
            if msg == WM_DESTROY:
                for k in KEYS:
                    self._remove(k)
                u32.PostQuitMessage(0)
                return 0
        except Exception:
            self.err("tray wndproc")
        return u32.DefWindowProcW(hwnd, msg, wp, lp)

    def _nid(self, key, flags=0):
        n = NOTIFYICONDATAW()
        n.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        n.hWnd, n.uID, n.uFlags = self.hwnd, KEYS.index(key) + 1, flags
        return n

    def _icon_size(self):
        dpi = u32.GetDpiForWindow(u32.FindWindowW("Shell_TrayWnd", None)) or 96
        return u32.GetSystemMetricsForDpi(49, dpi) or 16  # SM_CXSMICON

    def _sync(self):
        """每秒一次：按最新数据对一遍该显示哪些图标、图标和提示文字变没变。"""
        with self.lock:
            want = list(self.want)
        before = self.shown()
        try:
            self._sync_icons(want)
        finally:
            if self.shown() != before:
                self.log(f"tray: icons {before} -> {self.shown()}")

    def _sync_icons(self, want):
        st = self.host._tray_snapshot() or {}
        Ls = T[self.host._tray_lang()]
        dark, size = taskbar.taskbar_dark(), self._icon_size()
        for key in KEYS:
            ic = self.icons.setdefault(key, {"hicon": None, "sig": None, "tip": None, "added": False})
            if key not in want or not st.get("ts"):
                self._remove(key)
                continue
            spec = local_item(st, Ls) if key == "local" else quota_item(key, st, Ls)
            sig = (spec["kind"], spec["pct"], spec.get("arc"), spec["lv"], dark, size, int(time.time()) if spec.get("spin") else 0)
            changed = False
            if sig != ic["sig"]:
                old, ic["hicon"], ic["sig"] = ic["hicon"], draw_icon(spec, dark, size), sig
                if old:
                    u32.DestroyIcon(old)
                changed = True
            tip = spec["tip"][:127]
            if tip != ic["tip"]:
                ic["tip"], changed = tip, True
            if not ic["added"] or changed:
                n = self._nid(key, NIF_MESSAGE | NIF_ICON | NIF_TIP | NIF_SHOWTIP)
                n.uCallbackMessage, n.hIcon, n.szTip = WM_TRAY, ic["hicon"], tip
                if not ic["added"]:
                    if shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(n)):
                        n.uVersion = 4  # NOTIFYICON_VERSION_4：点击位置放在 wParam 里
                        shell32.Shell_NotifyIconW(NIM_SETVERSION, ctypes.byref(n))
                        ic["added"] = True
                else:
                    shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(n))

    def _remove(self, key):
        ic = self.icons.get(key)
        if not ic:
            return
        if ic["added"]:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid(key)))
            ic["added"] = False
        if ic["hicon"]:
            u32.DestroyIcon(ic["hicon"])
            ic["hicon"], ic["sig"], ic["tip"] = None, None, None

    def _flush_notes(self):
        with self.lock:
            notes, self.notes = self.notes, []
        for key, title, body in notes:
            n = self._nid(key, NIF_INFO)
            n.szInfoTitle, n.szInfo = (title or "")[:63], (body or " ")[:255]
            n.dwInfoFlags = NIIF_INFO | NIIF_RESPECT_QUIET_TIME
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(n))

    def _foreground(self):
        """菜单要求自己的窗口在前台，否则点菜单外面它不会关。右键在网页上时输入是 WebView2 进程收到的，
        Windows 不让直接抢前台，所以临时把输入接到前台线程上再设。返回之前的前台窗口，菜单关了还给它。"""
        prev = u32.GetForegroundWindow()
        if u32.SetForegroundWindow(self.hwnd):
            return prev
        fg_thread, me = u32.GetWindowThreadProcessId(prev, None), k32.GetCurrentThreadId()
        if fg_thread and fg_thread != me:
            u32.AttachThreadInput(me, fg_thread, True)
            u32.SetForegroundWindow(self.hwnd)
            u32.AttachThreadInput(me, fg_thread, False)
        return prev

    def _menu(self, x, y):
        st = self.host._tray_snapshot() or {}
        Ls = T[self.host._tray_lang()]
        en = st.get("enabled") or {}
        root, cmds = u32.CreatePopupMenu(), {}

        def add(menu, text, cmd=None, gray=False, checked=False):
            cid = 0
            if cmd:
                cid = 100 + len(cmds)
                cmds[cid] = cmd
            u32.AppendMenuW(menu, MF_STRING | (MF_GRAYED if gray or not cmd else 0) | (MF_CHECKED if checked else 0), cid, text)

        sep = lambda m: u32.AppendMenuW(m, MF_SEPARATOR, 0, None)  # noqa: E731
        sw = self.host.switch_state() if en.get("codex") else {"enabled": False}
        if sw.get("enabled"):
            slots, accs = sw.get("slots") or [], {a.get("id"): a for a in (st.get("codex") or {}).get("accounts") or []}
            cur = next((s for s in slots if s.get("current")), None)
            add(root, Ls["m_codex"].format(cur["label"] if cur else Ls["m_unsaved"]))
            sub = u32.CreatePopupMenu()
            for s in slots:
                a = accs.get(s["id"]) or {}
                w = a.get("five_hour") or a.get("weekly")
                add(sub, (s.get("label") or s.get("email") or "?") + (f"\t{left_pct(w)}%" if w else ""),
                    None if s.get("current") else ("switch", s["id"]), checked=bool(s.get("current")))
            if slots:
                sep(sub)
            add(sub, Ls["m_manage"], ("card", "codex"))
            u32.AppendMenuW(root, MF_POPUP, sub, Ls["m_switch_to"])
            sep(root)
        if en.get("local") and st.get("lmctl"):
            L, C, cs, gen, busy, up = local_state(st)
            models, loaded = C.get("models") or [], C.get("loaded") or []
            if busy:
                state = Ls["loading"].format(load_text(C)) if cs == "loading" else Ls["unloading"]
            elif up:
                state = Ls["m_loaded"].format(", ".join(lm_name(C, k) for k in loaded) or pretty_model(L.get("model")))
            else:
                state = Ls["unloaded"]
            add(root, Ls["m_local"].format(state))
            if models:  # 当前的打勾；换模型时先卸掉已加载的，正在生成的话在卡片里确认
                sub = u32.CreatePopupMenu()
                for m in models:
                    add(sub, m["name"] + (f"\t{gib(m.get('size'))}" if m.get("size") else ""),
                        None if busy or m.get("loaded") else ("load", m["key"]), checked=bool(m.get("loaded")))
                u32.AppendMenuW(root, MF_POPUP | (MF_GRAYED if busy else 0), sub, Ls["m_pick" if up else "m_load_pick"])
            elif not busy:
                add(root, Ls["m_pick_card"], ("models", None))  # 列表还没读到：打开卡片里的列表（会去读）
            if up and not busy:
                add(root, Ls["m_unload_all" if len(loaded) > 1 else "m_unload"], ("unload", None))
            sep(root)
        if en.get("claude") and needs_login(st.get("claude")):  # 没登录 / 登录过期：一键登录
            waiting = (st.get("claude_login") or {}).get("state") == "waiting"
            add(root, Ls["m_claude_wait" if waiting else "m_claude_login"], None if waiting else ("claude_login", None))
            sep(root)
        add(root, Ls["m_refresh"], ("refresh", None))
        add(root, Ls["m_settings"], ("card", "set"))
        disp, dm = self.host._tray_display(), u32.CreatePopupMenu()
        for k in ("desktop", "taskbar", "tray"):
            add(dm, Ls["d_" + k], ("display", k), checked=disp == k)
        u32.AppendMenuW(root, MF_POPUP, dm, Ls["m_display"])
        sep(root)
        add(root, Ls["m_quit"], ("quit", None))

        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u32.GetMonitorInfoW(u32.MonitorFromPoint(wintypes.POINT(x, y), 2), ctypes.byref(mi))
        m = mi.rcMonitor
        flags = TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY | (TPM_RIGHTALIGN if x > (m.l + m.r) / 2 else 0) \
            | (TPM_BOTTOMALIGN if y > (m.t + m.b) / 2 else 0)
        prev = self._foreground()
        cid = u32.TrackPopupMenuEx(root, flags, x, y, self.hwnd, None)
        u32.PostMessageW(self.hwnd, 0, 0, 0)  # WM_NULL：Win32 托盘菜单的老规矩，不然下次可能关不掉
        u32.DestroyMenu(root)  # 子菜单一起销毁
        cmd = cmds.get(cid)
        if prev and (not cmd or cmd[0] not in ("card", "switch")):
            u32.SetForegroundWindow(prev)  # 焦点还给原来的窗口
        if cmd:
            threading.Thread(target=self.host._tray_menu, args=cmd, daemon=True).start()
