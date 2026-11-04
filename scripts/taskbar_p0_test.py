"""任务栏模式的自动测试（见 app/taskbar.py）。

先在设置里把「显示位置」改成任务栏（源码运行时是仓库 data\\settings.json 里的 "display": "taskbar"），从源码启动小组件，再运行：
    .venv\\Scripts\\python.exe scripts\\taskbar_p0_test.py [--clicks 50] [--clock 5]

会接管鼠标大约一分钟：连点任务栏空白处、点时钟打开日历再按 Esc，每次点完 0.7 秒内每 5 ms 看一次
小组件有没有被任务栏盖住；再临时开一个最小化窗口，看任务按钮区（MSTaskSwWClass）跟不跟着变宽。
中途动一下鼠标就会停。结果打印出来，截图和 JSON 写到数据目录（taskbar_p0_<办法>_*）。
"""
import argparse
import ctypes
import json
import os
import struct
import sys
import time
import zlib
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("AIW_DATA") or os.path.join(ROOT, "data")
TITLE = "AI Usage Widget"

HWND, HANDLE = wintypes.HWND, ctypes.c_void_p
u32, gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # 按物理像素读写坐标，和小组件里一致
for name, res, args in (
        ("FindWindowW", HWND, [wintypes.LPCWSTR, wintypes.LPCWSTR]),
        ("FindWindowExW", HWND, [HWND, HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]),
        ("GetWindow", HWND, [HWND, wintypes.UINT]),
        ("GetWindowRect", wintypes.BOOL, [HWND, ctypes.c_void_p]),
        ("ClientToScreen", wintypes.BOOL, [HWND, ctypes.c_void_p]),
        ("IsWindowVisible", wintypes.BOOL, [HWND]),
        ("GetDpiForWindow", wintypes.UINT, [HWND]),
        ("GetDC", HANDLE, [HWND]),
        ("ReleaseDC", ctypes.c_int, [HWND, HANDLE]),
        ("CreateWindowExW", HWND, [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, HWND, HANDLE, HANDLE, ctypes.c_void_p]),
        ("DestroyWindow", wintypes.BOOL, [HWND]),
        ("ShowWindow", wintypes.BOOL, [HWND, ctypes.c_int]),
        ("PeekMessageW", wintypes.BOOL, [ctypes.c_void_p, HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]),
        ("TranslateMessage", wintypes.BOOL, [ctypes.c_void_p]),
        ("DispatchMessageW", ctypes.c_ssize_t, [ctypes.c_void_p])):
    f = getattr(u32, name)
    f.restype, f.argtypes = res, args
for name, res, args in (
        ("CreateCompatibleDC", HANDLE, [HANDLE]),
        ("CreateCompatibleBitmap", HANDLE, [HANDLE, ctypes.c_int, ctypes.c_int]),
        ("SelectObject", HANDLE, [HANDLE, HANDLE]),
        ("BitBlt", wintypes.BOOL, [HANDLE, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, HANDLE,
                                   ctypes.c_int, ctypes.c_int, wintypes.DWORD]),
        ("GetDIBits", ctypes.c_int, [HANDLE, HANDLE, wintypes.UINT, wintypes.UINT, ctypes.c_void_p, ctypes.c_void_p,
                                     wintypes.UINT]),
        ("DeleteObject", wintypes.BOOL, [HANDLE]),
        ("DeleteDC", wintypes.BOOL, [HANDLE])):
    f = getattr(gdi, name)
    f.restype, f.argtypes = res, args


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


def rect(h):
    r = RECT()
    return (r.l, r.t, r.r, r.b) if h and u32.GetWindowRect(h, ctypes.byref(r)) else None


def above(a, b):
    h, n = u32.GetWindow(b, 3), 0  # GW_HWNDPREV
    while h and n < 5000:
        if h == a:
            return True
        h, n = u32.GetWindow(h, 3), n + 1
    return False


def cursor():
    p = wintypes.POINT()
    u32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


class Moved(Exception):
    pass


LAST = [None]


def move(x, y):
    now = cursor()
    if LAST[0] is not None and max(abs(a - b) for a, b in zip(now, LAST[0])) > 4:
        raise Moved(f"鼠标在 {now}，上次放在 {LAST[0]}")  # 鼠标被人动过：停下，不和用户抢
    u32.SetCursorPos(int(x), int(y))
    LAST[0] = (int(x), int(y))


def click(x, y):
    move(x, y)
    time.sleep(0.03)
    u32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    u32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP


def key(vk):
    u32.keybd_event(vk, 0, 0, 0)
    u32.keybd_event(vk, 0, 2, 0)  # KEYEVENTF_KEYUP


def grab(box):
    """截屏幕上一块（物理像素），返回 (宽, 高, RGB 字节)。"""
    l, t, r, b = box
    w, h = r - l, b - t
    sdc = u32.GetDC(None)
    mdc = gdi.CreateCompatibleDC(sdc)
    bmp = gdi.CreateCompatibleBitmap(sdc, w, h)
    old = gdi.SelectObject(mdc, bmp)
    gdi.BitBlt(mdc, 0, 0, w, h, sdc, l, t, 0x00CC0020 | 0x40000000)  # SRCCOPY | CAPTUREBLT
    bi = BITMAPINFOHEADER(biSize=ctypes.sizeof(BITMAPINFOHEADER), biWidth=w, biHeight=-h, biPlanes=1, biBitCount=32)
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
    gdi.SelectObject(mdc, old)
    gdi.DeleteObject(bmp)
    gdi.DeleteDC(mdc)
    u32.ReleaseDC(None, sdc)
    rgb = bytearray(w * h * 3)
    raw = buf.raw
    rgb[0::3], rgb[1::3], rgb[2::3] = raw[2::4], raw[1::4], raw[0::4]
    return w, h, bytes(rgb)


def save_png(path, w, h, rgb):
    rows = b"".join(b"\x00" + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def black_share(box):
    """这块里纯黑像素占多少：透明失效时窗口的透明部分会变成纯黑。"""
    w, h, rgb = grab(box)
    n = sum(1 for i in range(0, len(rgb), 3) if rgb[i] == rgb[i + 1] == rgb[i + 2] == 0)
    return n / max(1, w * h)


def webview_off(widget):
    child = u32.GetWindow(widget, 5)  # GW_CHILD
    if not child:
        return None
    r, o = rect(child), wintypes.POINT()
    u32.ClientToScreen(widget, ctypes.byref(o))
    return r[0] - o.x, r[1] - o.y


def watch(widget, tb, secs=0.7):
    """点完以后每 5 ms 看一次：(第一次被盖住在第几 ms, 一共盖住几 ms, 最后还盖着没有)。"""
    t0 = time.perf_counter()
    first, total, prev, prev_t = None, 0.0, False, 0.0
    while True:
        now = time.perf_counter() - t0
        if now >= secs:
            break
        cov = not above(widget, tb)
        if prev:
            total += now - prev_t
        if cov and first is None:
            first = now
        prev, prev_t = cov, now
        time.sleep(0.005)
    return (None if first is None else round(first * 1000)), round(total * 1000), prev


def summarize(rows):
    hit = [r for r in rows if r["first_ms"] is not None]
    return {"n": len(rows), "covered": len(hit), "max_ms": max([r["covered_ms"] for r in hit], default=0),
            "still_covered": sum(1 for r in rows if r["still"]), "black": sum(1 for r in rows if r["black"] > 0.02),
            "webview_off": sum(1 for r in rows if r["off"] not in (None, (0, 0), [0, 0])),
            "hidden": sum(1 for r in rows if not r["visible"])}


def run_clicks(widget, tb, x, y, n, label, after=None):
    rows = []
    for i in range(n):
        click(x, y)
        first, total, still = watch(widget, tb)
        if after:
            after()
            f2, t2, still = watch(widget, tb)
            if first is None and f2 is not None:
                first = 700 + f2
            total += t2
        w = rect(widget)
        rows.append({"i": i, "first_ms": first, "covered_ms": total, "still": still, "visible": bool(u32.IsWindowVisible(widget)),
                     "black": round(black_share(w), 4), "off": webview_off(widget)})
        time.sleep(0.3)
    s = summarize(rows)
    print(f"  {label}：{s['n']} 次，被盖住 {s['covered']} 次，最长 {s['max_ms']} ms，结束时还盖着 {s['still_covered']} 次，"
          f"黑块 {s['black']} 次，WebView 偏移 {s['webview_off']} 次，窗口不可见 {s['hidden']} 次")
    return rows, s


def pump(secs):
    msg = wintypes.MSG()
    end = time.time() + secs
    while time.time() < end:
        while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        time.sleep(0.02)


def task_buttons(tasks):
    """临时开一个最小化窗口（任务栏上多一个按钮），看任务按钮区的矩形变不变。"""
    before = rect(tasks)
    h = u32.CreateWindowExW(0x40000, "Static", "AIW P0 taskbar test", 0x00CF0000, 0, 0, 300, 200,
                            None, None, None, None)  # WS_EX_APPWINDOW；WS_OVERLAPPEDWINDOW
    if not h:
        return {"error": "CreateWindowExW failed"}
    u32.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE：只在任务栏上出现，不抢焦点
    pump(2.0)
    during = rect(tasks)
    u32.DestroyWindow(h)
    pump(2.0)
    after = rect(tasks)
    return {"before": before, "with_extra_button": during, "after": after,
            "grew": bool(before and during and during[2] - during[0] > before[2] - before[0]),
            "back": before == after}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clicks", type=int, default=50)
    ap.add_argument("--clock", type=int, default=5)
    a = ap.parse_args()
    try:
        with open(os.path.join(DATA, "settings.json"), "r", encoding="utf-8") as f:
            how = json.load(f).get("display", "?")
    except (OSError, ValueError):
        how = "?"
    widget = u32.FindWindowW(None, TITLE)
    tb = u32.FindWindowW("Shell_TrayWnd", None)
    tray = u32.FindWindowExW(tb, None, "TrayNotifyWnd", None)
    rebar = u32.FindWindowExW(tb, None, "ReBarWindow32", None)
    tasks = u32.FindWindowExW(rebar, None, "MSTaskSwWClass", None)
    W, T, Y, K = rect(widget), rect(tb), rect(tray), rect(tasks)
    if not (W and T and Y):
        sys.exit(f"找不到窗口：widget {W} taskbar {T} tray {Y}")
    sc = (u32.GetDpiForWindow(tb) or 96) / 96
    print(f"办法 {how} · 小组件 {W} · 任务栏 {T} · 托盘左缘 {Y[0]} · 任务按钮区 {K}")
    inside = T[1] <= W[1] and W[3] <= T[3]
    print(f"  小组件{'在' if inside else '不在'}任务栏范围内；离托盘 {Y[0] - W[2]} px；"
          f"上下边距 {W[1] - T[1]} / {T[3] - W[3]} px；被任务栏盖着：{not above(widget, tb)}")
    stamp = time.strftime("%m%d-%H%M%S")
    base = os.path.join(DATA, f"taskbar_p0_{how}_{stamp}")
    cx, cy = (W[0] + W[2]) // 2, (T[1] + T[3]) // 2
    empty_x = ((K[2] if K else T[0]) + W[0]) // 2  # 任务按钮区和小组件之间的空白
    clock_x = Y[2] - round(60 * sc)
    home = cursor()
    out = {"how": how, "widget": W, "taskbar": T, "tray": Y, "tasks": K}
    try:
        w, h, rgb = grab((W[0] - round(320 * sc), T[1] - round(16 * sc), T[2], T[3]))
        save_png(base + "_bar.png", w, h, rgb)
        move(cx, cy)  # 悬停：弹窗模式下卡片会向上展开
        time.sleep(1.4)
        W2 = rect(widget)
        w, h, rgb = grab((W2[0] - round(40 * sc), max(T[1] - round(700 * sc), 0), T[2], T[3]))
        save_png(base + "_open.png", w, h, rgb)
        out["open_rect"] = W2
        print(f"  悬停展开后的窗口 {W2}（底边 {'没动' if W2[3] == W[3] else '变了'}，右边 {'没动' if W2[2] == W[2] else '变了'}）")
        move(empty_x, cy)
        time.sleep(0.8)
        print("测试：")
        out["empty"], out["empty_sum"] = run_clicks(widget, tb, empty_x, cy, a.clicks, "点任务栏空白处")
        out["clock"], out["clock_sum"] = run_clicks(widget, tb, clock_x, cy, a.clock, "点时钟再按 Esc",
                                                    after=lambda: (key(0x1B), time.sleep(0.05)))
        out["buttons"] = task_buttons(tasks)
        b = out["buttons"]
        print(f"  任务按钮区：加一个按钮前 {b.get('before')} · 加了以后 {b.get('with_extra_button')} · 关掉以后 {b.get('after')} "
              f"→ {'跟着变' if b.get('grew') and b.get('back') else '没跟着变'}")
        W3 = rect(widget)
        out["widget_after"] = W3
        print(f"  测完小组件在 {W3}（{'没动' if W3 == W else '动过'}）")
    except Moved as e:
        print(f"鼠标被动过，测试停了：{e}")
        out["stopped"] = str(e)
    finally:
        u32.SetCursorPos(*home)
        with open(base + ".json", "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        print(f"结果：{base}.json，截图：{base}_bar.png / _open.png")


if __name__ == "__main__":
    main()
