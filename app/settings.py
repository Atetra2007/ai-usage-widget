"""用户设置（settings.json）+ 自动识别数据来源 + 开机自启。"""
import json
import os
import subprocess
import sys
import threading

import paths
from providers import antigravity as P_antigravity
from providers import basalt as P_basalt
from providers import claude as P_claude
from providers import codex as P_codex
from providers import gpu as P_gpu
from providers import local as P_local
from providers.common import NO_WINDOW

SOURCES = ("claude", "codex", "antigravity", "local", "gpu")
STYLES = ("smoke", "frost", "clear", "acrylic")
DISPLAYS = ("desktop", "taskbar", "tray")
TB_STYLES = ("stack", "row", "ring")

DEFAULTS = {
    "version": 1,
    "sources": None,            # 第一次运行时按识别结果填
    "seen": [],                 # 用户已经看过的来源（新识别到的来源会在设置里提示）
    "style": "smoke",
    "mode": "popup",            # popup = 悬停展开；pill = 只显示胶囊
    "display": "desktop",       # desktop = 桌面悬浮；taskbar = 贴在任务栏托盘左边；tray = 只有托盘图标
    "taskbar_style": "stack",   # stack = 双行；row = 单行；ring = 环形（放不下时也会临时换成它）
    "taskbar_open": "click",    # click = 点击展开卡片；hover = 悬停展开
    "taskbar_gap": 8,           # 离托盘多少逻辑像素
    "tray_icon": False,         # 桌面 / 任务栏模式下也显示托盘图标（仅托盘模式总会显示）
    "lang": "auto",             # auto / zh / en
    "claude_refresh": True,     # 访问令牌过期时自动刷新并写回 Claude Code 凭证
    "claude_poll_seconds": 180,
    "codex_live": True,         # 用 Codex 登录令牌查官方额度接口（只读，不刷新令牌）；关掉就只看会话日志
    "codex_other_accounts": True,  # 读取切换工具保存的其他 Codex 账号，一起查询额度
    "codex_auth_files": [],     # 其他账号登录信息的位置（文件或目录），自动找不到时手动填
    "codex_labels": {},         # 账号显示名，例如 {"me@example.com": "主号"}
    "codex_poll_seconds": 180,
    "codex_switch": False,      # 手动切号（只在点按钮时换 auth.json，见 providers/codex_switch.py）
    "codex_auto_switch": False,     # 仅 Codex：5h 或周剩余 0% 时自动切号（依赖 codex_switch，默认关闭）
    "codex_auto_continue": True,    # 自动切号后由后台 CLI 沿原对话续跑；关闭则只保存进度并切号重开桌面端
    "codex_auto_save_pct": 5,       # 剩余 <= 该百分比时提前静默保存本地零消耗进度快照
    "codex_auto_countdown": 8,      # 自动切号前倒计时秒数（支持取消）
    "codex_auto_cooldown": 60,      # 两次非链式自动切号最小间隔秒数
    "codex_auto_max_hops": 0,       # 单次连续自动切号上限（0 = 按已保存账号数量自动适配）
    "codex_dollar": True,       # Codex 5h / 周满额估算（token 与按官方 API 价折算的美元，只读本机日志）
    "codex_prices": {},         # 自定义或覆盖的模型单价：{"model": [输入, 缓存输入, 输出]}（USD / 1M token）
    "codex_fast_multiplier": 2, # Fast / priority 档位的计价倍率
    "warn_percent": 70,
    "danger_percent": 90,
    "snap_distance": 48,
    "snap_margin": 8,
    "hide_on_fullscreen": True,
    "local_log_dirs": [],       # 额外的 llama.cpp 日志目录
    "basalt_url": "http://127.0.0.1:8080",  # Basalt 推理服务的地址（/health 返回 service=basalt 就用它）
    "basalt_dir": "D:\\AI\\Basalt",         # Basalt 安装目录：日志、service.json、scripts\start.ps1 / stop.ps1
    "http_enabled": True,
    "http_port": 8765,
    "http_lan": False,
    "webview_gpu": True,        # WebView2 用 GPU 渲染。关掉（软件渲染）会让透明窗口变成分层窗口，
                                # 导致 Win11 微软拼音候选栏不显示，所以默认开；GPU 进程崩溃由崩溃监听自动重启
    "boot_delay": 40,           # 开机自启时登录后至少过这么多秒再显示窗口（太早建窗口透明可能失效），0 = 不等
    "dev_reload": False,        # 开发用：改代码自动重启
}

# 允许界面修改的键
EDITABLE = {"sources", "style", "mode", "lang", "claude_refresh", "codex_live", "codex_switch",
            "codex_auto_switch", "codex_auto_continue", "codex_dollar", "warn_percent", "danger_percent",
            "snap_distance", "snap_margin", "hide_on_fullscreen", "local_log_dirs", "seen",
            "display", "taskbar_style", "taskbar_open", "tray_icon"}


class Settings:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "settings.json")
        self.lock = threading.Lock()
        self.first_run = False
        self.data = dict(DEFAULTS)
        loaded = False
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    self.data.update(json.load(f))
                loaded = True
            except Exception:  # 文件损坏：留一份 .bad 备份，按第一次运行重新生成
                self.data = dict(DEFAULTS)
                try:
                    os.replace(self.path, self.path + ".bad")
                except OSError:
                    pass
        if not loaded or not isinstance(self.data.get("sources"), dict):
            migrated = self._migrate(data_dir) if not loaded else False
            det = detect_all(self.data)
            self.data["sources"] = {k: detected(det[k]) for k in SOURCES}
            self.data["seen"] = [k for k in SOURCES if detected(det[k])]
            self.first_run = not migrated
            self.save()

    def _migrate(self, data_dir):
        """从早期版本（仓库根目录的 config.json + data/ui.json）迁移。"""
        done = False
        old = os.path.join(paths.ROOT, "config.json")
        if os.path.exists(old):
            try:
                with open(old, "r", encoding="utf-8") as f:
                    c = json.load(f)
                for k in ("claude_poll_seconds", "warn_percent", "danger_percent", "snap_distance",
                          "snap_margin", "hide_on_fullscreen", "http_port", "http_lan"):
                    if k in c:
                        self.data[k] = c[k]
                self.data["dev_reload"] = c.get("dev_reload", True)
                done = True
            except Exception:
                pass
        try:
            with open(os.path.join(data_dir, "ui.json"), "r", encoding="utf-8") as f:
                u = json.load(f)
            if u.get("style") in STYLES:
                self.data["style"] = u["style"]
            if u.get("mode") in ("pill", "popup"):
                self.data["mode"] = u["mode"]
            done = True
        except Exception:
            pass
        return done

    def get(self, k, default=None):
        with self.lock:
            v = self.data.get(k, DEFAULTS.get(k, default))
            return v if v is not None else default

    def update(self, patch, editable_only=True):
        with self.lock:
            for k, v in (patch or {}).items():
                if editable_only and k not in EDITABLE:
                    continue
                if k == "sources" and isinstance(v, dict):
                    cur = dict(self.data.get("sources") or {})
                    cur.update({s: bool(v[s]) for s in SOURCES if s in v})
                    v = cur
                elif k == "style" and v not in STYLES:
                    continue
                elif k == "mode" and v not in ("pill", "popup"):
                    continue
                elif k == "lang" and v not in ("auto", "zh", "en"):
                    continue
                elif (k == "display" and v not in DISPLAYS) or (k == "taskbar_style" and v not in TB_STYLES) \
                        or (k == "taskbar_open" and v not in ("click", "hover")):
                    continue
                elif k in ("tray_icon", "codex_dollar", "codex_auto_switch", "codex_auto_continue"):
                    v = bool(v)
                elif k in ("codex_auto_save_pct", "codex_auto_countdown", "codex_auto_cooldown", "codex_auto_max_hops"):
                    bounds = {
                        "codex_auto_save_pct": (1, 30),
                        "codex_auto_countdown": (0, 60),
                        "codex_auto_cooldown": (10, 3600),
                        "codex_auto_max_hops": (0, 100),
                    }
                    lo, hi = bounds[k]
                    try:
                        v = max(lo, min(hi, int(v)))
                    except Exception:
                        continue
                elif k in ("warn_percent", "danger_percent", "snap_distance", "snap_margin"):
                    try:
                        v = max(0, min(100 if "percent" in k else 400, int(v)))
                    except Exception:
                        continue
                self.data[k] = v
        self.save()

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

    def public(self):
        with self.lock:
            return {k: self.data.get(k) for k in EDITABLE | {"http_port", "http_lan"}}


def detected(result):
    """订阅额度和仅本机日志都算可显示的数据。"""
    return (result or {}).get("status") in ("ok", "logs_only")


def detect_local(settings_data=None):
    """LM Studio / llama.cpp 日志和 Basalt 都算本地模型，两者的来源合在一起。"""
    sd = settings_data or {}
    a = P_local.detect(sd.get("local_log_dirs") or [])
    b = P_basalt.detect(sd.get("basalt_url") or P_basalt.DEFAULT_URL, sd.get("basalt_dir") or P_basalt.DEFAULT_DIR)
    src = (a.get("sources") or []) + (b.get("sources") or [])
    return {"status": "ok" if src else "missing", "sources": src}


def detect_all(settings_data=None):
    out = {}
    for name, fn in (("claude", lambda: P_claude.detect()), ("codex", lambda: P_codex.detect()),
                     ("antigravity", lambda: P_antigravity.detect()),
                     ("local", lambda: detect_local(settings_data)), ("gpu", lambda: P_gpu.detect())):
        try:
            out[name] = fn()
        except Exception:
            out[name] = {"status": "missing"}
    return out


# ---------------------------------------------------------------- 开机自启
LNK_NAMES = ("AI Usage Widget.lnk", "AI 用量小组件.lnk")  # 后者是早期版本的名字


def _startup_dir():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def autostart_enabled():
    d = _startup_dir()
    return any(os.path.exists(os.path.join(d, n)) for n in LNK_NAMES)


def set_autostart(on):
    d = _startup_dir()
    for n in LNK_NAMES:
        p = os.path.join(d, n)
        if os.path.exists(p):
            os.remove(p)
    if not on:
        return False
    if paths.FROZEN:
        target, args = sys.executable, ""
    else:
        exe = sys.executable
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        target = w if os.path.exists(w) else exe
        args = '"' + os.path.join(paths.APP_DIR, "main.py") + '"'
    env = dict(os.environ, AIW_LNK=os.path.join(d, LNK_NAMES[0]), AIW_TGT=target, AIW_ARGS=args,
               AIW_CWD=paths.ROOT)
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:AIW_LNK);"
          "$s.TargetPath=$env:AIW_TGT;$s.Arguments=$env:AIW_ARGS;$s.WorkingDirectory=$env:AIW_CWD;"
          "$s.Description='AI Usage Widget';$s.Save()")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                   creationflags=NO_WINDOW, timeout=20, capture_output=True)
    return autostart_enabled()
