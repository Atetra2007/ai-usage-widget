"""任务栏模式：把小组件摆在任务栏托盘左边的空白处，并让它一直在任务栏上面。

保持层级的办法是 2026-11-04 在 4K 150% 的 Win11 25H2 上实测后定的（scripts/taskbar_p0_test.py）：
- 把任务栏设成窗口的 owner（被拥有的窗口总在 owner 上面）：连点任务栏空白处和时钟 55 次一次都没被盖住，
  界面线程卡 6 秒时任务栏照样响应。只用前台切换事件补救的话，点时钟每次都会被盖住 30 ms 左右；
- 换 owner 不会改层级，所以设完置顶一次；另外每 0.25 秒查一次，被盖住就重新置顶（explorer 重启后会遇到）。
每秒读一次任务栏、托盘、任务按钮区的位置和任务栏深浅色，变了就重新摆，并算出还剩多少空间。放不下、任务栏自动隐藏、
不在屏幕底部、找不到任务栏时由 main.py 退到托盘图标；Keeper 一直在跑，空间回来了再换回来。

MSTaskSwWClass 的左缘是准的，宽度却是没乘缩放的逻辑像素，按钮变了也不及时更新（UI Automation 读到按钮
实际到 2317，它报 2052）：图标居中时右缘按任务栏中线对称算，靠左时用左缘加宽度乘缩放（可能慢一拍）。
"""
import ctypes
import threading
import time
import winreg
from ctypes import wintypes

STRIP_H = 40     # 任务栏上那条的高度（逻辑像素），在任务栏里上下居中
POLL = 0.25      # 层级检查间隔（秒）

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
u32.MonitorFromWindow.restype = wintypes.HANDLE
u32.MonitorFromWindow.argtypes = [HWND, wintypes.DWORD]
u32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
shell32.SHAppBarMessage.restype = ctypes.c_size_t
shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, ctypes.c_void_p]

HWND_TOPMOST = -1
GW_HWNDPREV = 3
GWLP_HWNDPARENT = -8
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0004, 0x0010


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


class APPBARDATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", HWND), ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT), ("rc", RECT), ("lParam", wintypes.LPARAM)]


def rect(h):
    r = RECT()
    if not h or not u32.GetWindowRect(h, ctypes.byref(r)):
        return None
    return r.l, r.t, r.r, r.b


def monitor(h):
    """窗口所在屏幕的 (整块屏幕, 可用区域)。"""
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    u32.GetMonitorInfoW(u32.MonitorFromWindow(h, 2), ctypes.byref(mi))  # MONITOR_DEFAULTTONEAREST
    m, w = mi.rcMonitor, mi.rcWork
    return (m.l, m.t, m.r, m.b), (w.l, w.t, w.r, w.b)


def find():
    """主屏任务栏，和它里面两个还跟着实际布局走的老窗口：托盘（TrayNotifyWnd）、任务按钮区（MSTaskSwWClass）。"""
    tb = u32.FindWindowW("Shell_TrayWnd", None)
    tray = u32.FindWindowExW(tb, None, "TrayNotifyWnd", None) if tb else None
    rebar = u32.FindWindowExW(tb, None, "ReBarWindow32", None) if tb else None
    tasks = u32.FindWindowExW(rebar, None, "MSTaskSwWClass", None) if rebar else None
    return tb, tray, tasks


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


def _reg(path, name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def left_aligned():
    return _reg(r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced", "TaskbarAl") == 0


def taskbar_dark():
    """任务栏跟「Windows 模式」走（SystemUsesLightTheme），不是 system_dark() 读的应用模式。"""
    return _reg(r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "SystemUsesLightTheme") != 1


def task_right(tb, tasks, sc, left):
    """任务按钮区的右缘（物理像素）。MSTaskSwWClass 的宽度不可靠，见上面。"""
    if not tb or not tasks:
        return None
    if left:
        return tasks[0] + round((tasks[2] - tasks[0]) * sc)
    return tb[0] + tb[2] - tasks[0]


class Keeper:
    """一直读任务栏的位置（info：能不能放、还剩多少空间、深浅色），active 时才挂到任务栏下面、摆位置、保持层级。"""

    def __init__(self, hwnd, gap, on_change, log, err):
        self.hwnd, self.gap, self.on_change, self.log, self.err = hwnd, gap, on_change, log, err
        self.active = False
        self.tb = self.tray = self.tasks = None
        self.geo = None
        self.info = {"ok": False, "reason": "no_taskbar", "dark": True}
        self.covered_at = None
        self.lock = threading.RLock()
        self.stop = threading.Event()

    def start(self):
        with self.lock:
            self._refind("start")
        threading.Thread(target=self._run, daemon=True).start()

    def close(self):
        self.stop.set()
        self.set_active(False)

    def set_active(self, on):
        with self.lock:
            if on == self.active:
                return
            self.active = on
            if on:
                self._own()
                self.place()
            else:
                u32.SetWindowLongPtrW(self.hwnd, GWLP_HWNDPARENT, 0)  # 不再挂在任务栏下面
                self.covered_at = None

    def set_gap(self, gap):
        with self.lock:
            if gap != self.gap:
                self.gap = gap
                self._update(self.geo, "gap changed")

    # ---- 位置
    def _geometry(self):
        """每秒拿来比的那组数据。深浅色也要放进来：换主题时任务栏不会挪，不一起比就要等到位置碰巧变了才读到。"""
        return rect(self.tb), rect(self.tray), rect(self.tasks), (u32.GetDpiForWindow(self.tb) if self.tb else 0), \
            autohide(), left_aligned(), taskbar_dark()

    def _compute(self, g):
        tb, tray, tasks, dpi, ah, left, dark = g
        sc = (dpi or 96) / 96
        out = {"dark": dark, "sc": sc}
        if not tb or not tray or tray[0] <= tb[0]:  # explorer 刚重启时托盘的位置还是 0
            return dict(out, ok=False, reason="no_taskbar")
        if ah:
            return dict(out, ok=False, reason="autohide")
        mon, _ = monitor(self.tb)
        if tb[2] - tb[0] < tb[3] - tb[1] or tb[3] < mon[3]:  # 竖着放、在屏幕上方（ExplorerPatcher 之类）
            return dict(out, ok=False, reason="position")
        gap = round(self.gap * sc)
        end = task_right(tb, tasks, sc, left)
        room = (tray[0] - gap - ((end + gap) if end is not None else tb[0])) / sc
        return dict(out, ok=True, room=int(room), height=round((tb[3] - tb[1]) / sc))

    def _update(self, g, why):
        self.geo = g
        info = self._compute(g)
        if info != self.info:
            old, self.info = self.info, info
            if (old.get("ok"), old.get("reason"), old.get("dark")) != (info.get("ok"), info.get("reason"), info.get("dark")):
                self.log(f"taskbar: {why}: {info}")
            try:
                self.on_change(info)
            except Exception:
                self.err("taskbar on_change")
        self.place()

    def _refind(self, why):
        self.tb, self.tray, self.tasks = find()
        if self.active:
            self._own()
        self._update(self._geometry(), why)

    def _own(self):
        if self.tb:
            u32.SetWindowLongPtrW(self.hwnd, GWLP_HWNDPARENT, self.tb)
            u32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)  # 换 owner 不会改层级

    def place(self):
        """右边对着托盘左缘留间距，底边让收起的条在任务栏里上下居中（展开时卡片向上长）。只挪位置，不改大小、不动层级。"""
        with self.lock:
            if not self.active or not self.info.get("ok"):
                return
            tb, tray = self.geo[0], self.geo[1]
            w = rect(self.hwnd)
            if not w:
                return
            sc = (u32.GetDpiForWindow(self.hwnd) or 96) / 96
            x = tray[0] - round(self.gap * sc) - (w[2] - w[0])
            y = tb[3] - max(0, round((tb[3] - tb[1] - STRIP_H * sc) / 2)) - (w[3] - w[1])
            if (x, y) != (w[0], w[1]):
                u32.SetWindowPos(self.hwnd, None, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    def _watch_geo(self):
        tb = u32.FindWindowW("Shell_TrayWnd", None)
        if not self.tb or not u32.IsWindow(self.tb) or tb != self.tb:  # explorer 重启过，任务栏是新窗口
            self._refind(f"taskbar re-created ({self.tb} -> {tb})")
            return
        g = self._geometry()
        if g != self.geo:
            self._update(g, "changed")
        else:
            self.place()  # 拖走了、展开 / 收起后位置偏了，都摆回来

    # ---- 层级
    def _check(self):
        if not self.active or not self.tb or not u32.IsWindow(self.tb) or not u32.IsWindowVisible(self.hwnd):
            return  # 全屏时窗口被藏起来了
        if above(self.hwnd, self.tb):
            if self.covered_at is not None:
                self.log(f"taskbar: was covered for {int((time.time() - self.covered_at) * 1000)} ms")
                self.covered_at = None
            return
        if self.covered_at is None:
            self.covered_at = time.time()
        u32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def _run(self):
        next_geo = 0.0
        while not self.stop.wait(POLL):
            try:
                with self.lock:
                    self._check()
                    if time.time() >= next_geo:
                        next_geo = time.time() + 1
                        self._watch_geo()
            except Exception:
                self.err("taskbar keeper")
