"""亚克力样式的底图：桌面壁纸模糊后交给网页画。

透明的 WebView2 窗口看不到后面的东西（CSS 的 backdrop-filter 只能模糊网页自己），
所以和 Win11 的 Mica 一样只取桌面壁纸：按系统的壁纸设置算出壁纸相对窗口画在哪里，
网页把模糊图贴在同一个位置，再按 Fluent 亚克力的参数压一层底色（见 ui/index.html 的 s-acrylic）。
"""
import ctypes
import os
import threading
import winreg
import zlib
from ctypes import wintypes

TRANSCODED = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Themes\TranscodedWallpaper")
MODES = {"0": "center", "2": "stretch", "6": "fit", "10": "fill", "22": "span"}  # WallpaperStyle
DEFAULT_ACCENT = ["#60CDFF", "#005FB8"]  # Windows 默认蓝（深色 / 浅色主题）

_lock = threading.Lock()
_img = {"key": None, "ver": None, "url": None, "size": None}


class RECT(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


def _reg(path, name, default=None):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return default


def _config():
    """(图片文件或 None, 铺法, 桌面纯色)。纯色桌面时 WallPaper 是空的。"""
    desk = r"Control Panel\Desktop"
    path = _reg(desk, "WallPaper", "") or ""
    tile = str(_reg(desk, "TileWallpaper", "0")) == "1"
    mode = "tile" if tile else MODES.get(str(_reg(desk, "WallpaperStyle", "10")), "fill")
    try:
        r, g, b = (int(c) for c in str(_reg(r"Control Panel\Colors", "Background", "0 0 0")).split()[:3])
        color = f"#{r:02X}{g:02X}{b:02X}"
    except ValueError:
        color = "#000000"
    src = None
    if path:  # 优先用系统转好的那份，原图被删了也还在
        src = TRANSCODED if os.path.exists(TRANSCODED) else (path if os.path.exists(path) else None)
    return src, mode, color


def accent():
    """系统强调色 [深色主题用, 浅色主题用]，和 WinUI 一样取 AccentLight2 / AccentDark1。"""
    p = _reg(r"Software\Microsoft\Windows\CurrentVersion\Explorer\Accent", "AccentPalette")
    if not isinstance(p, bytes) or len(p) < 20:
        return DEFAULT_ACCENT
    return ["#%02X%02X%02X" % tuple(p[i * 4:i * 4 + 3]) for i in (1, 4)]


def _blur(src):
    """缩到很小再一倍一倍地放大，近似亚克力的大半径模糊。返回 (JPEG data URL, 原图大小)。
    缩小用双三次（不丢颜色），放大用双线性：每放大一倍就相当于再做一次小模糊，叠起来接近高斯；
    双三次放大会保留小图的格子，看得出一块一块的。"""
    import clr
    clr.AddReference("System.Drawing")
    from System import Convert
    from System.Drawing import Bitmap, Graphics, GraphicsUnit, Image, Rectangle
    from System.Drawing.Drawing2D import InterpolationMode, PixelOffsetMode, WrapMode
    from System.Drawing.Imaging import ImageAttributes, ImageFormat
    from System.IO import File, MemoryStream

    def resize(img, w, h, mode):
        b = Bitmap(w, h)
        g = Graphics.FromImage(b)
        a = ImageAttributes()
        a.SetWrapMode(WrapMode.TileFlipXY)  # 不然边缘会混进透明，糊出一圈暗边
        g.InterpolationMode = mode
        g.PixelOffsetMode = PixelOffsetMode.HighQuality
        g.DrawImage(img, Rectangle(0, 0, w, h), 0, 0, img.Width, img.Height, GraphicsUnit.Pixel, a)
        g.Dispose()
        a.Dispose()
        return b

    ms = MemoryStream(File.ReadAllBytes(src))  # 不用 FromFile：它会锁住文件，系统换壁纸时写不进去
    img = Image.FromStream(ms)
    size = (img.Width, img.Height)
    cur = img
    for w in (384, 64, 128, 256, 512, 960):
        nxt = resize(cur, w, max(1, round(w * size[1] / size[0])),
                     InterpolationMode.HighQualityBicubic if w < cur.Width else InterpolationMode.HighQualityBilinear)
        cur.Dispose()
        cur = nxt
    out = MemoryStream()
    cur.Save(out, ImageFormat.Jpeg)
    cur.Dispose()
    ms.Dispose()
    return "data:image/jpeg;base64," + Convert.ToBase64String(out.ToArray()), size


def _place(hwnd, mode, size):
    """壁纸画在哪里：[x, y, 宽, 高]，相对窗口左上角，物理像素。"""
    u = ctypes.windll.user32
    r = RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    if mode == "span":  # 跨屏：一张图铺满所有显示器围成的矩形
        L, T, W, H = (u.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    else:
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u.GetMonitorInfoW(u.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
        m = mi.rcMonitor
        L, T, W, H = m.l, m.t, m.r - m.l, m.b - m.t
    iw, ih = size
    if mode in ("fill", "span", "fit"):
        s = (min if mode == "fit" else max)(W / iw, H / ih)
        w, h = iw * s, ih * s
    elif mode == "stretch":
        w, h = W, H
    else:  # center / tile：原始大小
        w, h = iw, ih
    x, y = (L, T) if mode == "tile" else (L + (W - w) / 2, T + (H - h) / 2)
    return [round(x - r.l, 1), round(y - r.t, 1), round(w, 1), round(h, 1)]


def backdrop(hwnd, ver=None):
    """网页要的全部东西。图片只在和网页手上那张（ver）不一样时才带上，平时只有位置。"""
    src, mode, color = _config()
    out = {"ver": None, "img": None, "rect": None, "repeat": mode == "tile", "color": color, "accent": accent()}
    if not src:
        return out
    st = os.stat(src)
    key = f"{src}|{st.st_mtime_ns}|{st.st_size}"
    with _lock:
        if _img["key"] != key:
            _img.update(key=key, ver=None, url=None, size=None)  # 先记下 key：坏图只试一次，换了壁纸再试
            _img["url"], _img["size"] = _blur(src)
            _img["ver"] = str(zlib.crc32(key.encode()))
        v, url, size = _img["ver"], _img["url"], _img["size"]
    out["ver"] = v
    if v != ver:
        out["img"] = url
    if hwnd:
        out["rect"] = _place(hwnd, mode, size)
    return out


def rect(hwnd):
    """只算位置（窗口刚挪过 / 改过大小时用）。还没有壁纸图时返回 None。"""
    size = _img["size"]
    if not (hwnd and size):
        return None
    return _place(hwnd, _config()[1], size)
