"""任务栏模式的 P0 验证：把现有胶囊摆到托盘左边，并让它一直在任务栏上面。

数据目录里放一个 taskbar_probe.txt，写 hook 或 owner 就打开（没有这个文件就是平常的桌面模式）。
两种保持层级的办法，都会每 0.25 秒查一次，被任务栏盖住就重新置顶：
- hook：另外前台窗口一变就连着查几次；
- owner：把任务栏设成窗口的 owner（被拥有的窗口总在 owner 上面），设完置顶一次。
被盖住多久、任务栏位置 / 任务按钮区宽度变化、explorer 重启都写进 debug.log（以 "taskbar:" 开头）。

2026-11-04 在 4K 150% 的 Win11 25H2 上实测（scripts/taskbar_p0_test.py）：
- 点任务栏空白处 50 次 + 点时钟 5 次：hook 被盖住 6 次，最长 33 ms（每次都是前台事件那一下补回来的）；owner 一次都没有。
- owner 下界面线程卡 6 秒，点时钟照样 44 ms 就有反应，没出现输入队列连在一起卡任务栏的情况。
- explorer 重启：两种都能找到新任务栏重新摆好；但 owner 换了 owner 不会自己挪到上面，要再置顶一次。
- MSTaskSwWClass 左缘是准的，宽度却是没乘缩放的逻辑像素，按钮变了也不及时更新；
  图标居中时右缘按任务栏中线对称算（task_right），左对齐时要用 UI Automation 读按钮。
"""
import ctypes
import os
import threading
import time
from ctypes import wintypes

MODES = ("hook", "owner")
GAP = 8          # 离托盘多少逻辑像素
PILL_H = 34      # 胶囊收起时的窗口高度（逻辑像素），按它在任务栏里上下居中
POLL = 0.25      # 兜底检查间隔（秒）
BURST = (0, 0.03, 0.1, 0.25, 0.5)  # 前台切换后隔多久各查一次：任务栏常常在事件之后才把自己提上来

HWND = wintypes.HWND
u32 = ctypes.WinDLL("user32")  # 单独一份，改 argtypes 不影响别处
shell32 = ctypes.WinDLL("shell32")
u32.FindWindowW.restype = HWND
u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
u32.FindWindowExW.restype = HWND
u32.FindWindowExW.argtypes = [HWND, HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
u32.GetWindow.restype = HWND
u32.GetWindow.argtypes = [HWND, wintypes.UINT]
u32.GetWindowRect.argtypes = [HWND, ctypes.c_void_p]
u32.IsWindow.argtypes = [HWND]
u32.IsWindowVisible.argtypes = [HWND]
u32.GetDpiForWindow.argtypes = [HWND]
u32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
u32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
u32.SetWindowLongPtrW.argtypes = [HWND, ctypes.c_int, ctypes.c_ssize_t]
u32.GetMessageW.argtypes = [ctypes.c_void_p, HWND, wintypes.UINT, wintypes.UINT]
u32.TranslateMessage.argtypes = [ctypes.c_void_p]
u32.DispatchMessageW.argtypes = [ctypes.c_void_p]
WINEVENTPROC = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, HWND, wintypes.LONG, wintypes.LONG,
                                  wintypes.DWORD, wintypes.DWORD)
u32.SetWinEventHook.restype = wintypes.HANDLE
u32.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WINEVENTPROC,
                                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
shell32.SHAppBarMessage.restype = ctypes.c_size_t
shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, ctypes.c_void_p]

HWND_TOPMOST = -1
GW_HWNDPREV = 3
GWLP_HWNDPARENT = -8
EVENT_SYSTEM_FOREGROUND = 0x0003
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0004, 0x0010


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class APPBARDATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", HWND), ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT), ("rc", RECT), ("lParam", wintypes.LPARAM)]


def probe_mode(data_dir):
    """taskbar_probe.txt 里写的办法；没有文件或写的不认识就返回 None。"""
    try:
        with open(os.path.join(data_dir, "taskbar_probe.txt"), "r", encoding="utf-8") as f:
            m = f.read().strip().lower()
    except OSError:
        return None
    return m if m in MODES else None


def rect(h):
    r = RECT()
    if not h or not u32.GetWindowRect(h, ctypes.byref(r)):
        return None
    return r.l, r.t, r.r, r.b


def find():
    """主屏任务栏，和它里面两个还跟着实际布局走的老窗口：托盘（TrayNotifyWnd）、任务按钮区（MSTaskSwWClass）。"""
    tb = u32.FindWindowW("Shell_TrayWnd", None)
    tray = u32.FindWindowExW(tb, None, "TrayNotifyWnd", None) if tb else None
    rebar = u32.FindWindowExW(tb, None, "ReBarWindow32", None) if tb else None
    tasks = u32.FindWindowExW(rebar, None, "MSTaskSwWClass", None) if rebar else None
    return tb, tray, tasks


def task_right(tb, tasks):
    """任务按钮区的右缘。MSTaskSwWClass 的宽度不可靠（见上面），图标居中时按左缘对称过去。"""
    if not tb or not tasks:
        return None
    return tb[0] + tb[2] - tasks[0]


def autohide():
    d = APPBARDATA()
    d.cbSize = ctypes.sizeof(APPBARDATA)
    return bool(shell32.SHAppBarMessage(4, ctypes.byref(d)) & 1)  # ABM_GETSTATE & ABS_AUTOHIDE


def above(a, b):
    """a 在 b 上面吗：从 b 往上一个个找（顶层窗口一般就几百个）。"""
    h, n = u32.GetWindow(b, GW_HWNDPREV), 0
    while h and n < 5000:
        if h == a:
            return True
        h, n = u32.GetWindow(h, GW_HWNDPREV), n + 1
    return False


class Keeper:
    def __init__(self, hwnd, how, stop, log, err):
        self.hwnd, self.how, self.stop, self.log, self.err = hwnd, how, stop, log, err
        self.tb = self.tray = self.tasks = None
        self.geo = None
        self.wake = threading.Event()
        self.covered_at = None    # 这次被盖住是什么时候开始的
        self.covered_src = None
        self.no_room = False
        self.stats = {"covered": 0, "fixed_event": 0, "fixed_poll": 0, "max_ms": 0}
        self._proc = None         # WinEvent 回调要一直有人引用着，不然会被回收

    def start(self):
        self._refind("start")
        if self.how == "hook":
            threading.Thread(target=self._hook, daemon=True).start()
        threading.Thread(target=self._run, daemon=True).start()

    # ---- 位置
    def _geometry(self):
        return rect(self.tb), rect(self.tray), rect(self.tasks), u32.GetDpiForWindow(self.tb) if self.tb else 0, autohide()

    def _desc(self, g=None):
        g = g or self.geo
        if not g:
            return "no taskbar"
        tb, tray, tasks, dpi, ah = g
        return (f"taskbar {tb} tray.l {tray and tray[0]} tasks {tasks and (tasks[0], tasks[2])} "
                f"dpi {dpi} autohide {ah}")

    def _refind(self, why):
        self.tb, self.tray, self.tasks = find()
        if self.how == "owner" and self.tb:
            u32.SetWindowLongPtrW(self.hwnd, GWLP_HWNDPARENT, self.tb)
            u32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)  # 换 owner 不会改层级
        self.geo = self._geometry()
        self.log(f"taskbar: {why} ({self.how}) {self._desc()}")
        self.place()

    def place(self):
        """右边对着托盘左缘留 GAP，底边让收起的胶囊在任务栏里上下居中（展开时向上长）。只挪位置，不改大小、不动层级。"""
        g = self.geo
        if not g or not g[0] or not g[1]:
            return
        tb, tray, tasks = g[0], g[1], g[2]
        w = rect(self.hwnd)
        if not w:
            return
        sc = (u32.GetDpiForWindow(self.hwnd) or 96) / 96
        gap = round(GAP * sc)
        x = tray[0] - gap - (w[2] - w[0])
        y = tb[3] - round((tb[3] - tb[1] - PILL_H * sc) / 2) - (w[3] - w[1])
        if (x, y) != (w[0], w[1]):
            u32.SetWindowPos(self.hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        end = task_right(tb, tasks)
        tight = end is not None and x < end + gap
        if tight != self.no_room:
            self.no_room = tight
            self.log(f"taskbar: {'no room' if tight else 'room again'}: widget x {x}, task buttons end at {end}")

    def _watch_geo(self):
        tb = u32.FindWindowW("Shell_TrayWnd", None)
        if not self.tb or not u32.IsWindow(self.tb) or tb != self.tb:  # explorer 重启过，任务栏是新窗口
            self._refind(f"taskbar re-created ({self.tb} -> {tb})")
            return
        g = self._geometry()
        if g != self.geo:
            old, self.geo = self.geo, g
            self.log(f"taskbar: changed {self._desc(old)} -> {self._desc()}")
        self.place()  # 拖走了、展开 / 收起后位置偏了，都摆回来

    # ---- 层级
    def check(self, src):
        if not self.tb or not u32.IsWindow(self.tb) or not u32.IsWindowVisible(self.hwnd):  # 全屏时窗口被藏起来了
            return
        covered = not above(self.hwnd, self.tb)
        now = time.time()
        if covered and self.covered_at is None:
            self.covered_at, self.covered_src = now, src
            self.stats["covered"] += 1
        if covered:
            u32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            covered = not above(self.hwnd, self.tb)
        if not covered and self.covered_at is not None:
            ms = int((now - self.covered_at) * 1000)
            self.stats["fixed_" + src] += 1
            self.stats["max_ms"] = max(self.stats["max_ms"], ms)
            self.log(f"taskbar: covered {ms} ms (seen by {self.covered_src}, fixed by {src}) {self.stats}")
            self.covered_at = None

    def _hook(self):
        def on_event(hook, event, hwnd, obj, child, thread, ms):
            self.wake.set()
        self._proc = WINEVENTPROC(on_event)
        h = u32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, None, self._proc,
                                0, 0, 0x0000 | 0x0002)  # WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS
        if not h:
            self.log(f"taskbar: SetWinEventHook failed {ctypes.GetLastError()}")
            return
        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))

    def _run(self):
        next_geo = 0.0
        while not self.stop.is_set():
            woke = self.wake.wait(POLL)
            self.wake.clear()
            try:
                if woke:
                    t0 = time.time()
                    for d in BURST:
                        time.sleep(max(0.0, t0 + d - time.time()))
                        self.check("event")
                else:
                    self.check("poll")
                if time.time() >= next_geo:
                    next_geo = time.time() + 1
                    self._watch_geo()
            except Exception:
                self.err("taskbar keeper")
