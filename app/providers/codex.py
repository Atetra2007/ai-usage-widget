"""Codex：会话日志（token 用量 + 额度快照）+ 登录信息（区分账号）+ 官方额度接口（实时额度）。

同一台电脑上切换多个 Codex 账号时，日志里的额度快照不带账号信息，只取最新一条就会在几个号之间来回跳。
所以按账号分开记录：
  1. 读 auth.json 知道当前登录的是哪个号（只读，从令牌里解出邮箱和账号 ID）；
  2. 用额度窗口的重置时间当指纹：一个号同一时间只有一个 5 小时窗口和一个周窗口，
     指纹对得上的快照归到那个号；跟某个号已知窗口冲突的快照，一般不是那个号的。
     例外是手动重置额度（旧窗口提前结束、新窗口重新计时，新旧时间重叠）：登录的号对不上时先请接口确认，
     重置前的旧快照直接不用；
  3. 用 auth.json 和切换工具保存的其他账号的 access token 查官方额度接口（Codex /status 用的同一个），
     拿到每个号准确的实时额度。只读：不刷新、不改写任何令牌，令牌也不写进小组件的数据文件。
"""
import base64
import glob
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import statistics
import threading
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

from .common import History, local_date, now, parse_iso, today, window_info  # noqa: F401

try:
    import zstandard as _zstd
except ImportError:
    _zstd = None

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_ACCOUNTS_URL = "https://chatgpt.com/backend-api/wham/accounts/check"  # Codex 桌面版查空间名用的同一个
AUTH_CLAIM = "https://api.openai.com/auth"
PROFILE_CLAIM = "https://api.openai.com/profile"
SAME = 150             # 秒：同一个窗口在不同请求里报的重置时间会差一两秒
MAX_SHOWN = 4          # 界面上最多显示几个账号
DISCOVER_EVERY = 600   # 多久重新找一次切换工具保存的账号
URGENT_EVERY = 60      # 秒：日志跟登录的号对不上时，同一个号最快多久请接口确认一次
EXHAUST_URGENT_EVERY = 20  # 秒：当前号日志显示额度>=95%时，最快多久请接口紧急复核一次

# 切换工具常把其他账号的登录信息放在这些地方（只读；找不到也没关系，只是其他号没法实时查询）
TOOL_HOME_DIRS = (".codex-switch", ".codex_switch", ".codex-switcher", ".codex-accounts", ".codex_accounts",
                  ".codex-auth", ".codex-profiles", ".cc-switch", ".antigravity_cockpit", ".cockpit-tools",
                  ".cli-proxy-api", "cliproxyapi")
TOOL_APPDATA_DIRS = ("com.antigravity.cockpit-tools", "cockpit-tools", "codex-switch", "codex-switcher",
                     "CodexSwitcher", "com.ccswitch.desktop", "cc-switch")
CODEX_SUBDIRS = ("accounts", "profiles", "auths", "auth", "switch", "backup", "backups")
SKIP_DIRS = {"sessions", "archived_sessions", "log", "logs", "cache", "Cache", "Code Cache", "GPUCache",
             "node_modules", ".git", "tmp", "EBWebView", "shell_snapshots", "plugins"}

# 官方 API 标准价（USD / 1M token）：(输入, 缓存输入, 输出)，2026-12 核实
DEFAULT_PRICES = {
    "gpt-6.3-astra": (8.0, 0.40, 40.0),
    "gpt-6-astra": (10.0, 1.0, 50.0),
}
MIN_D = {"5h": 5, "wk": 3}       # 低于该百分比变化量时不出满额估算（整数百分比误差太大）
HIGH_D = {"5h": 20, "wk": 15}    # 达到该变化量时本窗口估算够稳，优先覆盖历史中位数
KEEP_DAYS = 60                   # 窗口统计保留天数
_SUFFIX_RE = re.compile(r"^-(\d{4}-\d{2}-\d{2}|\d{8}|latest|preview)$")
_META_HINTS = ('"token_usage_record"', '"thread_settings_applied"', '"turn_context"')


def kind(mins):
    return "wk" if mins >= 1440 else "5h"


def norm_tier(t):
    return "fast" if str(t or "").strip().lower() in ("priority", "fast") else "default"


def _parse_price(v):
    """接受 [in, cached, out] 或 {"input", "cached", "output"}；不合法返回 None。"""
    if isinstance(v, (list, tuple)) and len(v) == 3:
        vals = v
    elif isinstance(v, dict):
        vals = (v.get("input"), v.get("cached"), v.get("output"))
    else:
        return None
    out = []
    for x in vals:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return None
        fx = float(x)
        if not math.isfinite(fx) or fx < 0:
            return None
        out.append(fx)
    return tuple(out)


def price_table(over=None):
    """合并内置价目表与 settings.json 里的 codex_prices 覆盖项。"""
    table = dict(DEFAULT_PRICES)
    if isinstance(over, dict):
        for k, v in over.items():
            if not isinstance(k, str) or not k.strip():
                continue
            p = _parse_price(v)
            if p is not None:
                table[k.strip().lower()] = p
    return table


def match_price(model, table):
    """先精确匹配，再按最长前缀 + 日期/快照后缀匹配，避免 -mini 误套主模型价格。"""
    m = str(model or "").strip().lower()
    if not m:
        return None
    if m in table:
        return table[m]
    best = None
    for k in table:
        if len(k) < len(m) and m.startswith(k) and _SUFFIX_RE.match(m[len(k):]):
            if best is None or len(k) > len(best):
                best = k
    return table[best] if best is not None else None


def bucket_cost(buckets, table, fast_mult=2.0):
    """按 (model|tier) token 桶折算 (usd, tokens, unknown)；未知模型不计价并标 unknown。"""
    usd = 0.0
    tokens = 0
    unknown = False
    mult = float(fast_mult) if isinstance(fast_mult, (int, float)) and not isinstance(fast_mult, bool) and fast_mult > 0 else 2.0
    for bk, vals in (buckets or {}).items():
        if not isinstance(vals, (list, tuple)) or len(vals) < 3:
            continue
        u, c, o = max(0, int(vals[0] or 0)), max(0, int(vals[1] or 0)), max(0, int(vals[2] or 0))
        tot = u + c + o
        tokens += tot
        if tot <= 0:
            continue
        model, _, tier = str(bk).partition("|")
        p = match_price(model, table)
        if p is None:
            unknown = True
            continue
        cost = (u * p[0] + c * p[1] + o * p[2]) / 1e6
        if tier == "fast":
            cost *= mult
        usd += cost
    return usd, tokens, unknown


def file_key(path):
    """文件路径短哈希：先剥离 .zst 再做路径归一化，压缩前后映射到同一个键。"""
    p = str(path or "")
    if p.lower().endswith(".zst"):
        p = p[:-4]
    p = os.path.normcase(os.path.abspath(p))
    return hashlib.sha256(p.encode("utf-8", "replace")).hexdigest()[:16]


def _open_log(path):
    if path.lower().endswith(".zst"):
        if _zstd is None:
            raise RuntimeError("zstandard not installed")
        raw = open(path, "rb")
        try:
            reader = _zstd.ZstdDecompressor().stream_reader(raw)
            return io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
        except Exception:
            raw.close()
            raise
    return open(path, "r", encoding="utf-8", errors="replace")


def codex_home():
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def default_dir():
    return os.path.join(codex_home(), "sessions")


def detect(sessions_dir=None):
    d = sessions_dir or default_dir()
    if glob.glob(os.path.join(d, "**", "rollout-*.jsonl"), recursive=True):
        return {"status": "ok", "path": d}
    if os.path.isdir(os.path.dirname(d)):
        return {"status": "no_sessions", "path": d}
    return {"status": "missing", "path": d}


# ---------------------------------------------------------------- 账号身份
def jwt_payload(tok):
    """只解出 JWT 的内容（不校验签名，只用来认出是哪个号）。"""
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        v = json.loads(base64.urlsafe_b64decode(p.encode()).decode("utf-8"))
        return v if isinstance(v, dict) else {}
    except Exception:
        return {}


def identity(d):
    """auth.json 格式（或切换工具保存的类似结构）-> 账号身份 + access token；不是 ChatGPT 登录信息就返回 None。"""
    if not isinstance(d, dict):
        return None
    t = d.get("tokens") if isinstance(d.get("tokens"), dict) else d
    at = t.get("access_token") or t.get("accessToken")
    if not isinstance(at, str) or at.count(".") != 2:
        return None
    it = t.get("id_token") or t.get("idToken")
    if isinstance(it, dict):
        it = it.get("raw_jwt") or it.get("rawJwt")
    ap = jwt_payload(at)
    ip = jwt_payload(it) if isinstance(it, str) else {}
    auth = ip.get(AUTH_CLAIM) or ap.get(AUTH_CLAIM)
    if not isinstance(auth, dict):
        return None  # 不是 ChatGPT 账号的令牌
    acct = t.get("account_id") or t.get("accountId") or auth.get("chatgpt_account_id")
    email = ip.get("email") or (ap.get(PROFILE_CLAIM) or {}).get("email") or d.get("email")
    email = email if isinstance(email, str) and email else None
    uid = auth.get("chatgpt_user_id") or auth.get("user_id") or ip.get("sub") or ap.get("sub")
    if not acct and not email:
        return None
    return {"key": f"{acct or '-'}/{(email or uid or '-').lower()}", "email": email, "account_id": acct,
            "user_id": auth.get("chatgpt_user_id") or auth.get("user_id"),
            "plan": auth.get("chatgpt_plan_type"), "token": at, "exp": ap.get("exp")}


def _walk(obj, found, depth=0):
    if depth > 6 or len(found) > 40:
        return
    if isinstance(obj, dict):
        idt = identity(obj)
        if idt:
            found.append(idt)
            return
        for v in obj.values():
            _walk(v, found, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:200]:
            _walk(v, found, depth + 1)
    elif isinstance(obj, str) and obj[:1] in "{[" and ("access_token" in obj or "accessToken" in obj):
        try:
            _walk(json.loads(obj), found, depth + 1)
        except Exception:
            pass


def read_identities(path):
    """从一个 JSON 文件或 SQLite 数据库里找出所有 ChatGPT 登录信息（只读）。"""
    found = []
    try:
        size = os.path.getsize(path)
        if path.lower().endswith(".json"):
            if size > 4 * 1024 * 1024:
                return found
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                _walk(json.load(f), found)
        elif size < 64 * 1024 * 1024:
            con = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
            try:
                tables = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
                for tb in tables[:60]:
                    try:
                        for row in con.execute('select * from "%s" limit 500' % tb.replace('"', '""')):
                            for v in row:
                                if isinstance(v, bytes):
                                    try:
                                        v = v.decode("utf-8")
                                    except Exception:
                                        continue
                                if isinstance(v, str) and ("access_token" in v or "accessToken" in v):
                                    _walk(v, found)
                    except sqlite3.Error:
                        continue
            finally:
                con.close()
    except Exception:
        pass
    return found


def candidate_files(extra=(), home=None):
    """切换工具可能保存账号的文件。extra = 用户在 settings.json 里指定的文件或目录。"""
    home = home or codex_home()
    user = os.path.expanduser("~")
    roots = [(p, 3) for p in (extra or []) if isinstance(p, str) and p]
    roots.append((home, 0))  # 只看第一层，例如 auth-work.json、auth.json.bak
    roots += [(os.path.join(home, s), 3) for s in CODEX_SUBDIRS]
    roots += [(os.path.join(user, s), 3) for s in TOOL_HOME_DIRS]
    for env in ("APPDATA", "LOCALAPPDATA"):
        b = os.environ.get(env)
        if b:
            roots += [(os.path.join(b, s), 3) for s in TOOL_APPDATA_DIRS]
    out = []
    for root, depth in roots:
        root = os.path.expandvars(os.path.expanduser(root))
        if os.path.isfile(root):
            out.append(root)
            continue
        if not os.path.isdir(root):
            continue
        base = root.rstrip("\\/").count(os.sep)
        for d, dirs, files in os.walk(root):
            if d.count(os.sep) - base >= depth:
                dirs[:] = []
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            for f in files:
                fl = f.lower()
                if fl.endswith(".json") or (root != home and fl.endswith((".db", ".sqlite", ".sqlite3"))):
                    out.append(os.path.join(d, f))
            if len(out) > 400:
                break
    seen, res = set(), []
    for p in out:
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen:
            seen.add(k)
            res.append(p)
    return res


# ---------------------------------------------------------------- 额度窗口
def _g(w, *names):
    for n in names:
        if w.get(n) is not None:
            return w[n]
    return None


def norm_windows(rl, ts=None):
    """额度快照 -> {"five_hour": {used, resets_at, mins}, "weekly": {...}}；日志和接口两种格式都认。"""
    out = {}
    if not isinstance(rl, dict):
        return out
    for key, alts in (("primary", ("primary_window", "primaryWindow")),
                      ("secondary", ("secondary_window", "secondaryWindow"))):
        w = _g(rl, key, *alts)
        if not isinstance(w, dict):
            continue
        used = _g(w, "used_percent", "usedPercent")
        if used is None:
            continue
        mins = _g(w, "window_minutes", "window_duration_mins", "windowDurationMins")
        if not mins:
            secs = _g(w, "limit_window_seconds", "limitWindowSeconds")
            mins = (int(secs) + 59) // 60 if secs else None
        # 按窗口长度归类：只有每周额度的套餐里，primary 就是 7 天窗口
        name = ("weekly" if mins >= 1440 else "five_hour") if mins else ("five_hour" if key == "primary" else "weekly")
        if name in out:
            continue
        resets = parse_iso(_g(w, "resets_at", "reset_at", "resetsAt", "resetAt"))
        if resets is None and ts:  # 旧版 Codex / 接口的相对时间格式
            secs = _g(w, "resets_in_seconds", "reset_after_seconds", "resetAfterSeconds")
            if secs is not None:
                resets = ts + float(secs)
        out[name] = {"used": max(0.0, min(100.0, float(used))), "resets_at": resets,
                     "mins": int(mins) if mins else (300 if name == "five_hour" else 10080)}
    return out


def parse_api(data):
    """官方额度接口的返回 -> (windows, plan)。"""
    if not isinstance(data, dict):
        return {}, None
    plan = data.get("plan_type") or data.get("planType")
    rl = data.get("rate_limit") or data.get("rateLimit")
    if not isinstance(rl, dict):
        by = data.get("rate_limits_by_limit_id") or data.get("rateLimitsByLimitId") or {}
        rl = (by.get("codex") if isinstance(by, dict) else None) or data.get("rate_limits") or data.get("rateLimits")
    return norm_windows(rl, now()), plan


def _get_json(url, ident, timeout):
    h = {"Authorization": "Bearer " + ident["token"], "User-Agent": "codex-cli", "Accept": "application/json"}
    if ident.get("account_id"):
        h["ChatGPT-Account-Id"] = ident["account_id"]
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_usage(ident, timeout=10):
    return _get_json(CODEX_USAGE_URL, ident, timeout)


def parse_workspace_name(data, account_id):
    """官方账号接口的返回 -> 这个空间的名字；个人空间或没有名字返回 None。列表和字典两种格式都认。"""
    accs = data.get("accounts") if isinstance(data, dict) else None
    if isinstance(accs, dict):
        accs = [v.get("account") for v in accs.values() if isinstance(v, dict)]
    for a in accs if isinstance(accs, list) else ():
        if isinstance(a, dict) and (a.get("id") or a.get("account_id")) == account_id:
            name = a.get("name")
            return name.strip() or None if isinstance(name, str) and a.get("structure") != "personal" else None
    return None


def fetch_workspace_name(ident, timeout=10):
    return parse_workspace_name(_get_json(CODEX_ACCOUNTS_URL, ident, timeout), ident.get("account_id"))


def _live(x):
    """窗口真的开始计时了才算数。用量 0% 时接口报的重置时间是“现在 + 窗口长度”，每次查都在往后挪，
    几个闲着的号会报出几乎一样的时间，拿来当指纹会把不同的号认成同一个。"""
    return bool(x.get("resets_at")) and (x.get("used") or 0) > 0


def _fp(w):
    """指纹 = 最长那个窗口的 (长度, 重置时间)。"""
    best = None
    for x in w.values():
        if _live(x) and (best is None or x["mins"] > best[0]):
            best = (x["mins"], x["resets_at"])
    return best


def _same(a, b):
    return a[0] == b[0] and abs(a[1] - b[1]) <= SAME


def _overlap(a, b):
    """同样长度、重置时间不同、时间上又重叠的两个窗口，不可能属于同一个号。"""
    return a[0] == b[0] and SAME < abs(a[1] - b[1]) < a[0] * 60 - SAME


# ---------------------------------------------------------------- 账号记录（data/codex_accounts.json，不含令牌）
class Accounts:
    def __init__(self, path):
        self.path = path
        self.d = {"accounts": {}, "switches": [], "checked": 0}
        self.dirty = False
        self._saved_checked = 0
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("accounts"), dict):
                self.d.update(d)
        except Exception:
            pass

    @property
    def accs(self):
        return self.d["accounts"]

    def acc(self, key, ident=None):
        a = self.accs.get(key)
        if a is None:
            a = self.accs[key] = {"snap": None, "fps": [], "seen": 0}
            self.dirty = True
        if ident:
            for k in ("email", "plan"):
                if ident.get(k) and a.get(k) != ident[k]:
                    a[k] = ident[k]
                    self.dirty = True
        return a

    def observe(self, key, mtime):
        """记录 auth.json 里账号的变化：切换时间 = max(文件修改时间, 上次看到旧账号的时间)。"""
        t = now()
        sw = self.d["switches"]
        if not sw or sw[-1][1] != key:
            start = (mtime or t) if not sw else max(mtime or 0, self.d.get("checked") or 0)
            sw.append([min(start, t), key])
            del sw[:-100]
            self.dirty = True
        self.d["checked"] = t
        if t - self._saved_checked > 300:
            self.dirty = True

    def current_at(self, ts):
        for st, key in reversed(self.d["switches"]):
            if st <= ts:
                return key
        return None

    def owner_by_fp(self, w, prefer=None):
        fp = _fp(w)
        if not fp:
            return None
        hit = [k for k, a in self.accs.items() if any(_same(f, fp) for f in a["fps"])]
        hit.sort(key=lambda k: (bool(self.accs[k].get("anon")), k != prefer))
        return hit[0] if hit else None

    def conflicts(self, key, w):
        if key not in self.accs:  # 切换记录里的号已经删掉了（手动删除 / 45 天没见被清理）
            return True
        fps = self.accs[key]["fps"]
        for x in w.values():
            if _live(x) and any(_overlap((x["mins"], x["resets_at"]), f) for f in fps):
                return True
        return False

    def superseded(self, key, w, ts):
        """快照跟这个号冲突的窗口，重置时间都比它已知的窗口早、而且是在已知窗口开始计时之前记下的：
        这是手动重置额度之前的旧窗口，已经过时，不该再算到任何号上。"""
        a = self.accs.get(key)
        hit = False
        for x in w.values() if a else ():
            if not _live(x):
                continue
            for f in a["fps"]:
                if _overlap((x["mins"], x["resets_at"]), f):
                    if not (x["resets_at"] < f[1] and ts < f[1] - f[0] * 60 + SAME):
                        return False
                    hit = True
        return hit

    def new_anon(self, w):
        fp = _fp(w)
        key = "anon:%d" % int(fp[1])
        a = self.acc(key)
        a["anon"] = True
        return key

    def update(self, key, ts, w, src, plan=None):
        a = self.accs[key]
        s = a.get("snap")
        if s is None or ts > s["ts"] + 0.5:
            a["snap"] = {"ts": ts, "src": src, "w": w}
            self.dirty = True
        if plan and not a.get("plan"):
            a["plan"] = plan
        a["seen"] = max(a.get("seen") or 0, ts)
        new = [(x["mins"], x["resets_at"]) for x in w.values() if _live(x)]
        if src == "api":  # 接口是准的：跟它冲突的旧指纹是之前归错的，删掉
            idle = {x["mins"] for x in w.values() if not _live(x)}  # 这个长度的窗口还没开始，没过期的同长度指纹都是错的
            t = now()
            keep = [f for f in a["fps"] if not any(_overlap(tuple(f), n) for n in new)
                    and not (f[0] in idle and f[1] > t)]
            if len(keep) != len(a["fps"]):
                a["fps"] = keep
                self.dirty = True
        for n in new:
            if not any(_same(tuple(f), n) for f in a["fps"]):
                a["fps"].append([n[0], n[1]])
                self.dirty = True
        a["fps"] = sorted(a["fps"], key=lambda f: f[1])[-8:]
        self._merge_anon(key)

    def _merge_anon(self, key):
        a = self.accs.get(key)
        if not a:
            return
        for k2 in list(self.accs):
            b = self.accs[k2]
            if k2 == key or not b.get("anon"):
                continue
            if any(_same(tuple(f), tuple(g)) for f in a["fps"] for g in b["fps"]):
                if b.get("snap") and (not a.get("snap") or b["snap"]["ts"] > a["snap"]["ts"]):
                    a["snap"] = b["snap"]
                for g in b["fps"]:
                    if not any(_same(tuple(f), tuple(g)) for f in a["fps"]):
                        a["fps"].append(g)
                a["seen"] = max(a.get("seen") or 0, b.get("seen") or 0)
                del self.accs[k2]
                self.dirty = True

    def prune(self, keep):
        t = now()
        for k in list(self.accs):
            a = self.accs[k]
            if k in keep:
                continue
            fp = _fp((a.get("snap") or {}).get("w") or {})
            if a.get("anon") and (not fp or fp[1] < t):  # 其他号的窗口都过期了，没必要再显示
                del self.accs[k]
                self.dirty = True
            elif not a.get("anon") and (a.get("seen") or 0) < t - 45 * 86400:
                del self.accs[k]
                self.dirty = True

    def save(self):
        if not self.dirty or not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            self.dirty = False
            self._saved_checked = self.d.get("checked") or 0
        except Exception:
            pass


def _tok_hash(t):
    return hashlib.sha256(t.encode()).hexdigest()[:16]


def key_id(key):
    """账号 key（含邮箱）的短 ID：切号功能的文件名和界面里用它，不暴露邮箱。"""
    return hashlib.sha256(key.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- 窗口满额持久化（data/codex_windows.json，不含邮箱和令牌）
class WindowsStore:
    def __init__(self, path):
        self.path = path
        self.d = {"v": 1, "windows": []}
        self.dirty = False
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                if isinstance(d, dict) and isinstance(d.get("windows"), list):
                    self.d = {"v": 1, "windows": [w for w in d["windows"] if isinstance(w, dict) and isinstance(w.get("files"), dict)]}
            except Exception:
                pass

    @staticmethod
    def _find(wins, mins, resets_at):
        best_i, best_diff = None, None
        for i, w in enumerate(wins):
            if w.get("mins") != mins:
                continue
            ra = w.get("resets_at")
            if ra is None:
                continue
            diff = abs(ra - resets_at)
            if diff <= SAME and (best_diff is None or diff < best_diff):
                best_i, best_diff = i, diff
        return best_i

    def merge_file(self, fk, recs):
        """用单个文件的窗口记录覆盖它在各窗口里的槽位；这次没出现的旧槽位删掉。"""
        wins = self.d["windows"]
        matched = set()
        for rec in recs or ():
            if not isinstance(rec, dict) or not rec.get("mins") or rec.get("resets_at") is None:
                continue
            slot = {
                "first_ts": rec.get("first_ts") or 0,
                "first_used": rec.get("first_used") or 0,
                "max_used": rec.get("max_used") or 0,
                "first": rec.get("first"),
                "b": rec.get("b") or {},
            }
            idx = self._find(wins, rec["mins"], rec["resets_at"])
            if idx is None:
                wins.append({
                    "mins": rec["mins"],
                    "resets_at": rec["resets_at"],
                    "owner": None,
                    "plan": rec.get("plan"),
                    "acct": rec.get("acct"),
                    "wk": rec.get("wk"),
                    "files": {fk: slot},
                })
                matched.add(len(wins) - 1)
                self.dirty = True
            else:
                matched.add(idx)
                w = wins[idx]
                if w["files"].get(fk) != slot:
                    w["files"][fk] = slot
                    self.dirty = True
                if rec.get("wk") is not None and w.get("wk") is None:
                    w["wk"] = rec["wk"]
                    self.dirty = True
                if rec.get("plan") and not w.get("plan"):
                    w["plan"] = rec["plan"]
                    self.dirty = True
                if rec.get("acct") and not w.get("acct"):
                    w["acct"] = rec["acct"]
                    self.dirty = True
        for i, w in enumerate(wins):
            if i not in matched and fk in w["files"]:
                del w["files"][fk]
                self.dirty = True

    def tag(self, mins, resets_at, owner_kid, plan=None):
        if not owner_kid or not mins or resets_at is None:
            return
        idx = self._find(self.d["windows"], mins, resets_at)
        if idx is None:
            return
        w = self.d["windows"][idx]
        if w.get("owner") != owner_kid:
            w["owner"] = owner_kid
            self.dirty = True
        if plan and w.get("plan") != plan:
            w["plan"] = plan
            self.dirty = True

    def tag_w(self, w_dict, owner_kid, plan=None):
        if not owner_kid or not isinstance(w_dict, dict):
            return
        for x in w_dict.values():
            if _live(x):
                self.tag(x["mins"], x["resets_at"], owner_kid, plan)

    def prune(self, ts):
        cutoff = ts - KEEP_DAYS * 86400
        keep = [w for w in self.d["windows"] if w.get("files") and (w.get("resets_at") or 0) >= cutoff]
        if len(keep) != len(self.d["windows"]):
            self.d["windows"] = keep
            self.dirty = True

    def save(self):
        if not self.dirty or not self.path:
            return
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.d, f, ensure_ascii=False)
            os.replace(tmp, self.path)
            self.dirty = False
        except Exception:
            pass

    @staticmethod
    def combine(win, table, mult):
        vals = list((win.get("files") or {}).values())
        if not vals:
            return None
        anchor = min(vals, key=lambda v: (float(v.get("first_used") or 0), float(v.get("first_ts") or 0)))
        u1 = float(anchor.get("first_used") or 0)
        un = max(float(v.get("max_used") or 0) for v in vals)
        d = un - u1
        net = defaultdict(lambda: [0, 0, 0])
        for v in vals:
            for bk, arr in (v.get("b") or {}).items():
                if isinstance(arr, list) and len(arr) >= 3:
                    t = net[bk]
                    t[0] += int(arr[0] or 0)
                    t[1] += int(arr[1] or 0)
                    t[2] += int(arr[2] or 0)
        af = anchor.get("first")
        if isinstance(af, list) and len(af) >= 4:
            t = net[af[0]]
            t[0] = max(0, t[0] - int(af[1] or 0))
            t[1] = max(0, t[1] - int(af[2] or 0))
            t[2] = max(0, t[2] - int(af[3] or 0))
        usd, tokens, unknown = bucket_cost(net, table, mult)
        k = kind(win["mins"])
        ok = (not unknown) and usd > 0 and d >= MIN_D[k]
        full_usd = usd / d * 100 if ok else None
        full_tok = tokens / d * 100 if ok else None
        lo = usd / (d + 1) * 100 if ok else None
        hi = usd / (d - 1) * 100 if (ok and d > 1) else None
        return {"u1": u1, "un": un, "d": d, "usd": usd, "tokens": tokens, "unknown": unknown,
                "full_usd": full_usd, "full_tok": full_tok, "lo": lo, "hi": hi}

    def view(self, table, mult, accs=None):
        accs = accs or {}
        by_kid = {key_id(k): a for k, a in accs.items() if not a.get("anon")}
        acct_hits = defaultdict(list)
        for k, a in accs.items():
            if a.get("anon"):
                continue
            aid = k.split("/", 1)[0]
            if aid and aid != "-":
                acct_hits[hashlib.sha256(aid.encode()).hexdigest()[:12]].append(key_id(k))
        by_acct_h = {h: kids[0] for h, kids in acct_hits.items() if len(kids) == 1}

        def fp_owner(w):
            fp = (w["mins"], w["resets_at"])
            for k, a in accs.items():
                if a.get("anon"):
                    continue
                if any(_same(tuple(f), fp) for f in a.get("fps") or ()):
                    return key_id(k)
            return None

        owners = [w.get("owner") or fp_owner(w) or by_acct_h.get(w.get("acct")) for w in self.d["windows"]]
        wk_rows = [(w["resets_at"], owners[i]) for i, w in enumerate(self.d["windows"])
                   if kind(w["mins"]) == "wk" and owners[i] and w.get("resets_at") is not None]
        out = []
        for i, w in enumerate(self.d["windows"]):
            owner = owners[i]
            k = kind(w["mins"])
            if not owner and k == "5h" and w.get("wk") is not None:
                best_o, best_diff = None, None
                for wr, wo in wk_rows:
                    diff = abs(wr - w["wk"])
                    if diff <= SAME and (best_diff is None or diff < best_diff):
                        best_o, best_diff = wo, diff
                owner = best_o
            plan = w.get("plan") or (by_kid[owner].get("plan") if owner in by_kid else None)
            out.append({"mins": w["mins"], "resets_at": w["resets_at"], "kind": k,
                        "owner": owner, "plan": plan, "comb": self.combine(w, table, mult)})
        return out


def estimate(view, kid, plan, x, ts=None):
    """按高置信本窗口 → 本号历史中位数 → 低阈值本窗口 → 同套餐历史中位数估算满额。"""
    if not x or not x.get("mins"):
        return None
    ts = now() if ts is None else ts
    mins = x["mins"]
    k = kind(mins)
    resets = x.get("resets_at")
    cur_row, best_diff = None, None
    if resets and resets > ts:
        for r in view:
            if r["mins"] == mins:
                diff = abs(r["resets_at"] - resets)
                if diff <= SAME and (best_diff is None or diff < best_diff):
                    cur_row, best_diff = r, diff
    cur = cur_row["comb"] if cur_row else None
    cur_ok = bool(cur and cur["full_usd"] is not None)

    def pack_win():
        return {"usd": round(cur["full_usd"], 2), "tokens": int(round(cur["full_tok"])),
                "src": "window", "n": 1,
                "lo": round(cur["lo"], 2) if cur["lo"] is not None else None,
                "hi": round(cur["hi"], 2) if cur["hi"] is not None else None}

    if cur_ok and cur["d"] >= HIGH_D[k]:
        return pack_win()
    if kid:
        cutoff = cur_row["resets_at"] if cur_row else ts
        hist = [r for r in view if r["kind"] == k and r["owner"] == kid and r is not cur_row
                and (r["resets_at"] < cutoff if cur_row else r["resets_at"] <= cutoff)
                and r["comb"] and r["comb"]["full_usd"] is not None]
        hist.sort(key=lambda r: r["resets_at"], reverse=True)
        hist = hist[:10]
        if hist:
            return {"usd": round(statistics.median(r["comb"]["full_usd"] for r in hist), 2),
                    "tokens": int(round(statistics.median(r["comb"]["full_tok"] for r in hist))),
                    "src": "history", "n": len(hist), "lo": None, "hi": None}
    if cur_ok:
        return pack_win()
    if plan:
        prows = [r for r in view if r["kind"] == k and r["plan"] == plan and r is not cur_row
                 and r["resets_at"] <= ts and r["comb"] and r["comb"]["full_usd"] is not None]
        prows.sort(key=lambda r: r["resets_at"], reverse=True)
        prows = prows[:20]
        if prows:
            return {"usd": round(statistics.median(r["comb"]["full_usd"] for r in prows), 2),
                    "tokens": int(round(statistics.median(r["comb"]["full_tok"] for r in prows))),
                    "src": "plan", "n": len(prows), "lo": None, "hi": None}
    return None


def _own_usage(last, cur):
    """会话日志第一条 token 记录里这一次请求自己的 (总量, 新增)。
    分叉出来的会话，累计数接着原会话往上加，所以用 last_token_usage；没有这个字段时退回累计数。"""
    if not isinstance(last, dict) or "total_tokens" not in last:
        return cur
    total = int(last.get("total_tokens") or 0)
    fresh = (int(last.get("input_tokens") or 0) - int(last.get("cached_input_tokens") or 0)
             + int(last.get("output_tokens") or 0))
    return min(cur[0], max(0, total)), min(cur[1], max(0, fresh))


# ---------------------------------------------------------------- 采集
class CodexCollector:
    def __init__(self, sessions_dir, cache, history, data_dir=None, opts=None):
        self.dir = sessions_dir
        self.home = os.path.dirname(sessions_dir)
        self.auth_path = os.path.join(self.home, "auth.json")
        self.cache = cache
        self.history = history
        self.opts = opts or (lambda: {})
        self.lock = threading.RLock()
        self.store = Accounts(os.path.join(data_dir, "codex_accounts.json") if data_dir else None)
        self.wins = WindowsStore(os.path.join(data_dir, "codex_windows.json") if data_dir else None)
        self._win_view = []
        self.current = None      # auth.json 里当前登录的号（令牌只在内存里）
        self.found = {}          # 切换工具里找到的号：key -> identity
        self.found_paths = {}
        self.found_at = 0
        self._found_cfg = None
        self.vault_keys = set()  # 切号功能保存的身份，界面上优先显示
        self.elsewhere = None    # 别的切换工具里存着的号（key_id）；还没扫过是 None
        self.next_poll = {}
        self.tok = {}
        self.err = {}
        self.backoff = {}
        self.api_at = {}         # 接口最后一次查到某个号是什么时候（发请求的时间）
        self.urgent = {}         # 上次因为日志对不上而提前请接口查某个号的时间
        self.latest = None       # 读不到登录信息时（例如令牌存在系统钥匙串里）退回到“最新一条快照”
        self.files = 0
        self.assign_stats = {}
        self.state = {"ok": False}

    # ---- 日志
    def _parse(self, path):
        daily = defaultdict(lambda: {"total": 0, "fresh": 0})
        over = defaultdict(lambda: {"total": 0, "fresh": 0})  # 旧算法在这个文件里多算的量，用于一次性修正历史
        prev = None
        prev_parts = None
        prev_total = None
        model_rec = None
        model_set = None
        model_ctx = None
        tier = "default"
        wins = []
        rls = {}  # 指纹 -> 这个文件里该窗口最新的一条快照（一个会话里途中换号也能分开）
        start = None  # 会话开始时间：Codex 启动时读一次登录信息，切号前开的会话还用原来的号
        acct_h = None  # session_meta.creator_account_id 的短哈希（只存哈希，不存明文 ID）
        with _open_log(path) as f:
            for n, line in enumerate(f):
                is_tc = '"token_count"' in line
                head = line[:300]
                is_meta = any(h in head for h in _META_HINTS)
                if not is_tc and not is_meta:
                    if n == 0:
                        try:
                            d0 = json.loads(line) or {}
                            start = parse_iso(d0.get("timestamp"))
                            p0 = d0.get("payload") or {}
                            if d0.get("type") == "session_meta" and isinstance(p0, dict):
                                cid = p0.get("creator_account_id")
                                if isinstance(cid, str) and cid:
                                    acct_h = hashlib.sha256(cid.encode()).hexdigest()[:12]
                        except Exception:
                            start = None
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if n == 0:
                    start = parse_iso((d or {}).get("timestamp"))
                    p0 = (d or {}).get("payload") or {}
                    if (d or {}).get("type") == "session_meta" and isinstance(p0, dict):
                        cid = p0.get("creator_account_id")
                        if isinstance(cid, str) and cid:
                            acct_h = hashlib.sha256(cid.encode()).hexdigest()[:12]
                dtype = d.get("type")
                p = d.get("payload") or {}
                if not isinstance(p, dict):
                    continue
                ptype = p.get("type")
                if ptype == "thread_settings_applied":
                    ts_obj = p.get("thread_settings")
                    if isinstance(ts_obj, dict):
                        if isinstance(ts_obj.get("model"), str) and ts_obj["model"]:
                            model_set = ts_obj["model"]
                        if "service_tier" in ts_obj:
                            tier = norm_tier(ts_obj.get("service_tier"))
                    continue
                if dtype == "turn_context":
                    if isinstance(p.get("model"), str) and p["model"]:
                        model_ctx = p["model"]
                    continue
                if dtype == "token_usage_record":
                    if isinstance(p.get("model"), str) and p["model"]:
                        model_rec = p["model"]
                    continue
                if ptype != "token_count":
                    continue
                ts = parse_iso(d.get("timestamp")) or 0
                info = p.get("info") or {}
                tot = info.get("total_token_usage")
                u = c = o = 0
                if tot:
                    cur = (int(tot.get("total_tokens", 0)),
                           int(tot.get("input_tokens", 0)) - int(tot.get("cached_input_tokens", 0))
                           + int(tot.get("output_tokens", 0)))
                    day = local_date(ts) if ts else today()
                    if prev is None:
                        # 分叉出来的会话：第一条的累计数里带着原会话已经用掉的量，只算这一次请求自己的用量
                        delta = _own_usage(info.get("last_token_usage"), cur)
                        if cur[0] > delta[0]:
                            over[day]["total"] += cur[0] - delta[0]
                            over[day]["fresh"] += cur[1] - delta[1]
                    elif cur[0] < prev[0]:
                        delta = cur
                    else:
                        delta = (cur[0] - prev[0], max(0, cur[1] - prev[1]))
                    prev = cur
                    daily[day]["total"] += delta[0]
                    daily[day]["fresh"] += delta[1]

                    # 计费增量：分叉会话首条或累计值变小时优先用 last_token_usage，避免把父会话历史算进当前窗口
                    parts = (int(tot.get("input_tokens", 0) or 0),
                             int(tot.get("cached_input_tokens", 0) or 0),
                             int(tot.get("output_tokens", 0) or 0),
                             int(tot.get("reasoning_output_tokens", 0) or 0))
                    ctot = int(tot.get("total_tokens", 0) or 0)
                    if prev_total is None or ctot < prev_total:
                        last = info.get("last_token_usage")
                        if isinstance(last, dict):
                            dp = (int(last.get("input_tokens", 0) or 0),
                                  int(last.get("cached_input_tokens", 0) or 0),
                                  int(last.get("output_tokens", 0) or 0),
                                  int(last.get("reasoning_output_tokens", 0) or 0))
                        else:
                            dp = parts
                    else:
                        dp = tuple(max(0, parts[i] - prev_parts[i]) for i in range(4))
                    prev_parts = parts
                    prev_total = ctot
                    u = max(0, dp[0] - dp[1])
                    c = max(0, dp[1])
                    o = max(0, dp[2])
                    if info.get("last_usage_includes_reasoning") is False:
                        o += max(0, dp[3])
                bkey = f"{(model_rec or model_set or model_ctx or '').strip().lower()}|{tier}"
                r = p.get("rate_limits") or {}
                if r.get("limit_id") not in (None, "codex"):
                    continue  # 其他功能的单独额度，不是 Codex 主额度
                w = norm_windows(r, ts)
                rplan = r.get("plan_type")
                wk_x = w.get("weekly")
                wk_ra = wk_x["resets_at"] if wk_x and _live(wk_x) else None
                for wname, x in w.items():
                    if not _live(x):
                        continue
                    idx = WindowsStore._find(wins, x["mins"], x["resets_at"])
                    if idx is None:
                        rec = {"mins": x["mins"], "resets_at": x["resets_at"],
                               "first_ts": ts, "first_used": x["used"], "max_used": x["used"],
                               "first": [bkey, u, c, o], "b": {}}
                        if rplan:
                            rec["plan"] = rplan
                        if acct_h:
                            rec["acct"] = acct_h
                        if wname == "five_hour" and wk_ra is not None:
                            rec["wk"] = wk_ra
                        if u + c + o > 0:
                            rec["b"][bkey] = [u, c, o]
                        wins.append(rec)
                    else:
                        rec = wins[idx]
                        if rplan and not rec.get("plan"):
                            rec["plan"] = rplan
                        if acct_h and not rec.get("acct"):
                            rec["acct"] = acct_h
                        if wname == "five_hour" and wk_ra is not None and rec.get("wk") is None:
                            rec["wk"] = wk_ra
                        if rec["max_used"] < 100 and u + c + o > 0:
                            arr = rec["b"].get(bkey)
                            if arr is None:
                                rec["b"][bkey] = [u, c, o]
                            else:
                                arr[0] += u
                                arr[1] += c
                                arr[2] += o
                        if x["used"] > rec["max_used"]:
                            rec["max_used"] = x["used"]
                fp = _fp(w)
                if w and ts:
                    k = "%d:%d" % (fp[0], round(fp[1] / 60)) if fp else "-"
                    if k not in rls or ts >= rls[k][0]:
                        rls[k] = [ts, w, r.get("plan_type"), start]
        snaps = sorted(rls.values(), key=lambda x: x[0])[-6:]
        return json.loads(json.dumps({"daily": dict(daily), "over": dict(over), "snaps": snaps, "wins": wins}))

    def _read_current(self):
        ident, mtime = None, None
        try:
            mtime = os.path.getmtime(self.auth_path)
            with open(self.auth_path, "r", encoding="utf-8") as f:
                ident = identity(json.load(f))
        except Exception:
            ident = None
        self.current = ident
        with self.lock:
            if ident:
                self.store.acc(ident["key"], ident)
            if ident or mtime:  # 退出登录 / 改用 API key 也记一笔，之后的快照就不算到原来的号上
                self.store.observe(ident["key"] if ident else None, mtime)

    def _refresh_win_view(self):
        o = self.opts() or {}
        table = price_table(o.get("prices"))
        mult = o.get("fast_mult", 2)
        self._win_view = self.wins.view(table, mult, self.store.accs)

    def scan(self):
        files = glob.glob(os.path.join(self.dir, "**", "rollout-*.jsonl"), recursive=True)
        jsonl_keys = {file_key(fp) for fp in files}
        zst_files = []
        if _zstd is not None:
            for fp in glob.glob(os.path.join(self.dir, "**", "rollout-*.jsonl.zst"), recursive=True):
                if file_key(fp) not in jsonl_keys:
                    zst_files.append(fp)
        all_files = files + zst_files
        merged = defaultdict(lambda: {"total": 0, "fresh": 0})
        over = defaultdict(lambda: {"total": 0, "fresh": 0})
        snaps = []
        parsed_wins = []
        for fp in all_files:
            try:
                st = os.stat(fp)
            except OSError:
                continue
            v = self.cache.get("codex4:" + fp, st)
            if v is None:
                try:
                    v = self._parse(fp)
                except Exception:
                    continue
                self.cache.put("codex4:" + fp, st, v)
            is_zst = fp.lower().endswith(".zst")
            if not is_zst:
                for day, vals in v["daily"].items():
                    merged[day]["total"] += vals["total"]
                    merged[day]["fresh"] += vals["fresh"]
                for day, vals in (v.get("over") or {}).items():
                    over[day]["total"] += vals["total"]
                    over[day]["fresh"] += vals["fresh"]
                snaps += v.get("snaps") or []
            parsed_wins.append((file_key(fp), v.get("wins") or []))
        for old in ("codex:", "codex2:", "codex3:"):  # 旧版缓存格式
            self.cache.prune(old, set())
        self.cache.prune("codex4:", {"codex4:" + fp for fp in all_files})
        # 以前把分叉会话从原会话带过来的累计数也算成了当天用量，已存的每日用量里减掉一次
        self.history.fix_once("codex_fork_v1", "codex", over)
        self.history.merge("codex", merged)
        self.files = len(files)
        self._read_current()
        self._discover()
        snaps.sort(key=lambda x: x[0])
        self.latest = snaps[-1] if snaps else None
        with self.lock:
            for fk, recs in parsed_wins:
                self.wins.merge_file(fk, recs)
            self._assign(snaps)
            keep = set(self.found) | ({self.current["key"]} if self.current else set())
            self.store.prune(keep)
            self.wins.prune(now())
            self._refresh_win_view()
            self.store.save()
            self.wins.save()
        return self.build()

    def _assign(self, snaps):
        """把日志里的额度快照归到各个账号。拿不准的宁可跳过，也不归错。"""
        st = self.store
        stats = {"fp": 0, "login": 0, "anon": 0, "skip": 0}
        self.assign_stats = stats
        if not any(not a.get("anon") for a in st.accs.values()):
            return  # 一个号都认不出来（读不到 auth.json）：不分账号，按老办法显示最新快照
        t = now()
        for _ in range(2):  # 第一遍学到的指纹能帮第二遍认出更多快照
            for k in stats:
                stats[k] = 0
            for s in snaps:
                self._assign_one(s, t, stats)

    def _assign_one(self, s, t, stats):
        st = self.store
        ts, w, plan = s[0], s[1], s[2]
        start = s[3] if len(s) > 3 else None
        c1 = st.current_at(ts)                         # 快照那一刻登录的号
        c2 = st.current_at(start) if start else c1     # 会话开始时登录的号
        k = st.owner_by_fp(w, c1)
        if k and st.accs[k].get("anon") and c1 == c2 and c1 is not None and not st.conflicts(c1, w):
            k = c1  # 之前记成“其他账号”的，现在知道是谁了（update 时会合并）
        if k:
            stats["fp"] += 1
        else:
            ok = [x for x, a in st.accs.items() if not a.get("anon") and not st.conflicts(x, w)]
            fp = _fp(w)
            # 登录的号对不上，可能是它手动重置过额度：快照早于它的新窗口 = 重置前的旧数据，不用了；
            # 接口还没在这条快照之后查过它 = 先请接口确认，别急着记到别的号上或记成“其他账号”
            held = c1 is not None and c1 not in ok and (st.superseded(c1, w, ts) or self._unverified(c1, ts))
            if c1 == c2 and c1 is not None and c1 in ok:
                k = c1
            elif c1 != c2 and None not in (c1, c2) and (c1 in ok) != (c2 in ok) and not held:
                k = c1 if c1 in ok else c2  # 切号前后各一个号，另一个跟这条快照冲突
            elif not ok and fp and fp[1] > t and not held:
                k = st.new_anon(w)  # 跟所有已知的号都冲突，窗口还没过期：先记成“其他账号”
            else:
                if c1 is not None and c1 in ok:
                    self._unverified(c1, ts)  # 切号前后两个号都说得通：请接口查一下登录的号，下次就分得清
                stats["skip"] += 1
                return
            stats["anon" if k.startswith("anon:") else "login"] += 1
        st.update(k, ts, w, "log", plan)
        if not k.startswith("anon:"):
            self.wins.tag_w(w, key_id(k), plan or st.accs[k].get("plan"))
        cur = self.current["key"] if self.current else None
        if cur and k == cur and any(_live(x) and (x.get("used") or 0) >= 95 for x in w.values()):
            self._urgent_exhaust(k, ts)

    def _urgent_exhaust(self, key, ts):
        """当前号日志出现接近或达到 100% 的额度快照时，短节流触发接口紧急复核。"""
        if key is None or not (self.opts() or {}).get("live", True):
            return False
        if self.api_at.get(key, 0) >= ts:
            return False
        ident = self._targets().get(key)
        if not ident or (ident.get("exp") and ident["exp"] < now() + 30):
            return False
        t = now()
        if t - self.urgent.get(("ex", key), 0) >= EXHAUST_URGENT_EVERY:
            self.urgent[("ex", key)] = t
            self.next_poll[key] = 0
            return True
        return False

    def _unverified(self, key, ts):
        """接口还没在这条快照之后查过这个号：请后台尽快查一次（同一个号最多 URGENT_EVERY 秒一次），返回 True。
        接口查不了（关了实时额度、不是能查的号、令牌过期、上次查询出错）返回 False，照原来的办法处理。"""
        if key is None or not (self.opts() or {}).get("live", True) or self.err.get(key):
            return False
        if self.api_at.get(key, 0) >= ts:
            return False  # 接口在这条快照之后查过：对不上就是真的对不上
        ident = self._targets().get(key)
        if not ident or (ident.get("exp") and ident["exp"] < now() + 30):
            return False
        t = now()
        if t - self.urgent.get(key, 0) >= URGENT_EVERY:
            self.urgent[key] = t
            self.next_poll[key] = 0
        return True

    # ---- 切换工具里保存的其他账号
    def _discover(self, force=False):
        o = self.opts() or {}
        cfg = (bool(o.get("others", True)), tuple(o.get("extra") or ()))
        if not cfg[0]:
            self.found, self.found_paths, self.vault_keys, self.elsewhere = {}, {}, set(), set()
            return
        if not force and cfg == self._found_cfg and now() - self.found_at < DISCOVER_EVERY:
            return
        found, paths, elsewhere = {}, {}, set()
        me = os.path.normcase(os.path.abspath(self.auth_path))
        for path in candidate_files(cfg[1], self.home):
            if os.path.normcase(os.path.abspath(path)) == me:
                continue
            for ident in read_identities(path):
                k = ident["key"]
                elsewhere.add(key_id(k))
                if k not in found or (ident.get("exp") or 0) > (found[k].get("exp") or 0):
                    found[k] = ident
                    paths[k] = path
        vault = o.get("vault")
        vault_keys = set()
        for ident in (vault() if vault else ()):  # 小组件自己切号时加密保存的身份
            k = ident["key"]
            vault_keys.add(k)
            if k not in found or (ident.get("exp") or 0) > (found[k].get("exp") or 0):
                found[k] = ident
                paths[k] = "codex_vault"
        self.vault_keys, self.elsewhere = vault_keys, elsewhere
        self.found, self.found_paths, self.found_at, self._found_cfg = found, paths, now(), cfg
        with self.lock:
            for k, ident in found.items():
                self.store.acc(k, ident)

    def _targets(self):
        """要查询的账号：当前号 + 切换工具里的号；同一个号有多份令牌时用过期最晚的那份。"""
        out = dict(self.found)
        c = self.current
        if c:
            o = out.get(c["key"])
            if not o or (c.get("exp") or 0) >= (o.get("exp") or 0):
                out[c["key"]] = c
        return out

    # ---- 官方额度接口（后台线程每 15 秒调一次，按账号控制频率）
    def poll(self, only=None):
        o = self.opts() or {}
        if not o.get("live", True):
            return
        if self.current is None:
            self._read_current()
        self._discover()
        poll = max(60, int(o.get("poll") or 180))
        cur = self.current["key"] if self.current else None
        changed = False
        for key, ident in self._targets().items():
            if only is not None and key not in only and key_id(key) not in only:
                continue
            h = _tok_hash(ident["token"])
            if self.tok.get(key) != h:  # 令牌换了（刷新 / 重新登录）：马上再查
                self.tok[key] = h
                self.next_poll[key] = 0
            if now() < self.next_poll.get(key, 0):
                continue
            every = poll if key == cur else max(600, poll)
            if ident.get("exp") and ident["exp"] < now() + 30:
                self.err[key] = "token_expired"
                self.next_poll[key] = now() + 600
                continue
            try:
                asked = now()
                w, plan = parse_api(fetch_usage(ident))
                with self.lock:
                    if key != cur and key not in self.found:
                        continue  # 查的途中这个号被删掉了，别再把它加回来
                    self.store.acc(key, ident)
                    if plan and not self.store.accs[key].get("plan"):
                        self.store.accs[key]["plan"] = plan
                    if w:
                        self.store.update(key, now(), w, "api")
                        self.wins.tag_w(w, key_id(key), plan or self.store.accs[key].get("plan"))
                self.api_at[key] = asked
                self.err[key] = None
                self.backoff[key] = every
                self.next_poll[key] = now() + every
                changed = True
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    self.err[key] = "token_expired"
                    self.next_poll[key] = now() + 1800
                else:
                    self.err[key] = f"http_{e.code}"
                    b = self.backoff.get(key) or every
                    self.backoff[key] = min(1800, b * 2) if e.code in (403, 429) else every
                    self.next_poll[key] = now() + self.backoff[key]
            except Exception:
                self.err[key] = "network"
                self.next_poll[key] = now() + every
        if changed:
            with self.lock:
                self._refresh_win_view()
                self.store.save()
                self.wins.save()
        self.build()

    def kick(self):
        self.next_poll.clear()
        self.found_at = 0

    def poll_now(self, keys=None):
        """立即向官方额度接口复核指定账号（或当前号与较久未查的保存号）。"""
        o = self.opts() or {}
        if not o.get("live", True):
            return self.state
        if self.current is None:
            self._read_current()
        self._discover()
        t = now()
        cur = self.current["key"] if self.current else None
        wanted = None
        if keys is not None:
            wanted = {str(k) for k in keys}
            for k in self._targets():
                if k in wanted or key_id(k) in wanted:
                    self.next_poll[k] = 0
        else:
            for k in self._targets():
                if k == cur or (k in self.vault_keys and t - self.api_at.get(k, 0) >= 300):
                    self.next_poll[k] = 0
        self.poll(only=wanted)
        return self.state

    def forget(self, sid):
        """切号里删掉了一个身份：额度记录也一起删，界面上不再显示它。其他切换工具里还存着的话下次扫描会再出现。"""
        with self.lock:
            for k in [k for k in self.store.accs if key_id(k) == sid]:
                del self.store.accs[k]
                self.store.dirty = True
                self.found.pop(k, None)
                self.vault_keys.discard(k)
            self.found_at = 0
            self.store.save()
        self.build()

    # ---- 给界面的状态
    def _label(self, key, a, labels):
        email = a.get("email") or ""
        for k in (email, email.lower(), key):
            if k and labels.get(k):
                return str(labels[k])
        return email.split("@")[0][:16] if email else None

    def build(self):
        o = self.opts() or {}
        labels = o.get("labels") or {}
        show_est = bool(o.get("dollar", True))
        cur = self.current["key"] if self.current else None
        t = now()
        with self.lock:
            accs = self.store.accs
            wview = list(self._win_view)
            keys = [k for k, a in accs.items() if k == cur or a.get("snap")]
            keys.sort(key=lambda k: (k != cur, k not in self.vault_keys, bool(accs[k].get("anon")),
                                     -(accs[k].get("seen") or 0)))
            keys = keys[:max(MAX_SHOWN, len(self.vault_keys))]  # 保存的身份都要有额度可显示
            out, names = [], {}
            for k in keys:
                a = accs[k]
                snap = a.get("snap") or {}
                w = snap.get("w") or {}
                kid = None if a.get("anon") else key_id(k)
                e = {"id": key_id(k), "label": self._label(k, a, labels), "plan": a.get("plan"), "current": k == cur,
                     "anon": bool(a.get("anon")), "updated": snap.get("ts"), "src": snap.get("src"),
                     "error": self.err.get(k) if k in self.found or k == cur else None,
                     "live": bool(self.found.get(k) or k == cur)}
                for name in ("five_hour", "weekly"):
                    x = w.get(name)
                    info = window_info(x["used"], x["resets_at"], x["mins"]) if x else None
                    if info and show_est:
                        info["est"] = estimate(wview, kid, a.get("plan"), x, t)
                    e[name] = info
                if e["label"]:
                    names.setdefault(e["label"], []).append(e)
                out.append(e)
            for same in names.values():  # 同一个邮箱的个人 / 团队空间：加上套餐区分
                if len(same) > 1:
                    for e in same:
                        e["label"] += " " + str(e["plan"] or "?")
            ca = accs.get(cur) if cur else None
        td, tt = self.history.totals("codex")
        st = {"ok": bool(self.files), "today": td, "total": tt, "five_hour": None, "weekly": None, "updated": None,
              "week": self.history.last_days("codex"), "accounts": out,
              "account": out[0]["label"] if out and out[0]["current"] else None,
              "error": self.err.get(cur) if cur else None}
        if ca is not None:
            snap = ca.get("snap") or {}
            st["updated"] = snap.get("ts")
            w = snap.get("w") or {}
            cur_kid = key_id(cur)
            cur_plan = ca.get("plan")
        elif self.latest:  # 认不出账号：退回老办法
            st["updated"], w = self.latest[0], self.latest[1]
            cur_kid = None
            cur_plan = self.latest[2] if len(self.latest) > 2 else None
        else:
            w = {}
            cur_kid = None
            cur_plan = None
        for name in ("five_hour", "weekly"):
            x = w.get(name)
            if x:
                info = window_info(x["used"], x["resets_at"], x["mins"])
                if info and show_est:
                    info["est"] = estimate(wview, cur_kid, cur_plan, x, t)
                st[name] = info
        # 没有订阅登录（API key / 中转站）、日志里也没有额度：只有 token 可显示，界面按「仅 token」画
        st["logs_only"] = bool(self.files) and cur is None and not out and not st["five_hour"] and not st["weekly"]
        self.state = st
        return st


# ---------------------------------------------------------------- 本机自检
def _mask(email):
    if not email or "@" not in email:
        return email or "?"
    u, d = email.split("@", 1)
    return (u[:2] + "***" + u[-2:] if len(u) > 4 else u[:1] + "***") + "@" + d


def diagnose(out_path=None, live=True):
    """在本机跑一遍：列出找到的账号来源、当前账号、接口查询结果和日志快照归属。邮箱打码，不输出令牌。"""
    import tempfile
    from datetime import datetime
    from .common import FileCache
    lines = []

    def p(*a):
        lines.append(" ".join(str(x) for x in a))

    fmt = lambda ts: datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"  # noqa: E731
    tmp = tempfile.mkdtemp(prefix="aiw-codex-")
    cache = FileCache(os.path.join(tmp, "cache.json"))
    hist = History(os.path.join(tmp, "history.json"))
    c = CodexCollector(default_dir(), cache, hist, tmp, lambda: {"live": live})
    p("CODEX_HOME:", c.home)
    p("auth.json:", "存在" if os.path.exists(c.auth_path) else "不存在")
    c._read_current()
    cur = c.current
    p("当前账号:", _mask(cur["email"]) + " plan=" + str(cur["plan"]) + " 令牌到期=" + fmt(cur.get("exp"))
      if cur else "认不出（可能是 API key 登录或令牌存在系统钥匙串里）")
    c._discover(force=True)
    p("候选文件数:", len(candidate_files((), c.home)))
    if not c.found:
        p("切换工具里的账号: 没找到")
    for k, ident in c.found.items():
        p("切换工具里的账号:", _mask(ident["email"]), "plan=" + str(ident["plan"]), "令牌到期=" + fmt(ident.get("exp")),
          "来源=" + c.found_paths.get(k, "?"))
    if live:
        c.poll()
        for k, ident in c._targets().items():
            a = c.store.accs.get(k) or {}
            s = a.get("snap") or {}
            p("接口查询:", _mask(ident["email"]), "错误=" + str(c.err.get(k)), "额度=" + json.dumps(s.get("w"))[:300])
    c.scan()
    p("日志快照归属:", json.dumps(getattr(c, "assign_stats", {})), "日志文件数:", c.files)
    kid_email = {key_id(k): a.get("email") for k, a in c.store.accs.items() if not a.get("anon")}
    for r in sorted(c._win_view, key=lambda x: (x["mins"], x["resets_at"])):
        comb = r["comb"] or {}
        lab = "周" if r["kind"] == "wk" else "5h"
        full = (f"≈{comb['full_tok'] / 1e6:.1f}M/${comb['full_usd']:.1f}"
                if comb.get("full_usd") is not None else "-")
        unk = " [unknown_model]" if comb.get("unknown") else ""
        who = _mask(kid_email[r["owner"]]) if r.get("owner") in kid_email else "?"
        p(f"窗口: {lab} {fmt(r['resets_at'])} {comb.get('u1', 0):.0f}→{comb.get('un', 0):.0f} "
          f"tokens={comb.get('tokens', 0)} cost=${comb.get('usd', 0):.2f} 满额={full}{unk} 账号={who}")
    for k, a in c.store.accs.items():
        s = a.get("snap") or {}
        p("账号:", "其他账号(未识别)" if a.get("anon") else _mask(a.get("email")), "来源=" + str(s.get("src")),
          "时间=" + fmt(s.get("ts")), "额度=" + json.dumps(s.get("w"))[:300])
    p("状态:", json.dumps({k: c.state.get(k) for k in ("account", "five_hour", "weekly")}, ensure_ascii=False)[:600])
    txt = "\n".join(lines)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(txt + "\n")
    return txt
