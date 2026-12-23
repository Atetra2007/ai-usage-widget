"""Antigravity：额度来自本机正在运行的 Antigravity（Google）后台服务；token 用量来自本地会话数据库。
只读地问 127.0.0.1 及本地 SQLite 会话文件，不联网、不碰 Google 登录令牌，也不用另外登录；Antigravity 关着时显示最后一次读到的数据。
接口没有公开（在 Antigravity 2.41/2.42 上核对过）：~/.gemini/antigravity/daemon/hub_<端口>.json 记着服务的进程号、端口和校验码，
RetrieveUserQuotaSummary 返回几组额度（现在是 Gemini 一组、Claude 和 GPT 一组），每组一个 5 小时窗口和一个每周窗口。
旧版本没有这个接口时退回 GetUserStatus：那里每个模型只有一个剩余比例和重置时间。"""
import glob
import json
import os
import re
import sqlite3
import ssl
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

from .common import IS_WIN, local_date, now, parse_iso, today, window_info

SERVICE = "/exa.language_server_pb.LanguageServerService/"
META = {"metadata": {"ideName": "antigravity", "extensionName": "antigravity", "locale": "en"}}
POLL = 60            # 服务开着时多久查一次
IDLE_POLL = 15       # 服务没开 / 出错时多久再看一次（没开时只看文件和进程，不发请求）
KEEP = 7 * 86400     # 最后一次的数据保留多久（重启小组件后先显示它）
TIMEOUT = 8
DOWNLOAD_URL = "https://antigravity.google/download"
NAMES = {"gemini": "Gemini", "claude_gpt": "Claude · GPT"}
WINDOWS = {"5h": ("five_hour", 300), "weekly": ("weekly", 10080)}
_PLACEHOLDER_RE = re.compile(r"MODEL_PLACEHOLDER_M(\d+)$")
# Antigravity 常见模型枚举号 -> 额度分组（运行时若遇到新模型号，会从 GetUserStatus 自动学习并持久化）
DEFAULT_MODEL_GROUPS = {
    **{m: "gemini" for m in (1018, 1036, 1037, 1427, 1437, 1438, 1525, 1526, 1527, 1528,
                             1532, 1533, 1534, 1535, 1537, 1556, 1557, 1558, 1559, 1667)},
    **{m: "claude_gpt" for m in (1026, 1035, 1400, 1401, 1402, 1403, 1404, 1405)},
}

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
    """胶囊、任务栏和托盘只放一个数：优先显示 Gemini 组；没有 Gemini 组时取第 0 组。"""
    for i, g in enumerate(groups):
        if g.get("key") == "gemini":
            return i
    return 0


# ---------------------------------------------------------------- 本地会话 token 用量（只读 SQLite + protobuf）
class _DbSig:
    """结合主库和 WAL 文件的大小与修改时间，避免 WAL 写入时缓存误命中。"""
    __slots__ = ("st_size", "st_mtime")

    def __init__(self, size, mtime):
        self.st_size = size
        self.st_mtime = mtime


def _db_stat(path):
    st = os.stat(path)
    wal_size, wal_mtime = 0, 0.0
    try:
        wst = os.stat(path + "-wal")
        wal_size, wal_mtime = wst.st_size, wst.st_mtime
    except OSError:
        pass
    return _DbSig(st.st_size + (wal_size << 32), max(st.st_mtime, wal_mtime))


def _pb_varint(buf, i):
    val, shift, n = 0, 0, len(buf)
    while i < n and shift < 64:
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, i
        shift += 7
    return None, n


def _pb_iter(buf):
    """按 protobuf wire format 逐字段解码；遇到截断或未知类型就停下，不抛异常。"""
    i, n = 0, len(buf)
    while i < n:
        tag, i = _pb_varint(buf, i)
        if tag is None or tag == 0:
            return
        fno, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = _pb_varint(buf, i)
            if v is None:
                return
            yield fno, wt, v
        elif wt == 1:
            if i + 8 > n:
                return
            yield fno, wt, buf[i:i + 8]
            i += 8
        elif wt == 2:
            ln, i = _pb_varint(buf, i)
            if ln is None or i + ln > n:
                return
            yield fno, wt, buf[i:i + ln]
            i += ln
        elif wt == 5:
            if i + 4 > n:
                return
            yield fno, wt, buf[i:i + 4]
            i += 4
        else:
            return


def parse_model_groups(data):
    """从 GetUserStatus 的 clientModelConfigs 提取 {模型枚举号: 分组 key}。"""
    cfgs = ((((data or {}).get("userStatus") or {}).get("cascadeModelConfigData") or {}).get("clientModelConfigs")) or []
    out = {}
    for c in cfgs:
        if not isinstance(c, dict):
            continue
        model = str((c.get("modelOrAlias") or {}).get("model") or "")
        m = _PLACEHOLDER_RE.search(model)
        if not m:
            continue
        label = str(c.get("label") or "").lower()
        is_3p = any(k in label for k in ("claude", "gpt", "opus", "sonnet", "haiku", "openai"))
        out[1000 + int(m.group(1))] = "claude_gpt" if is_3p else "gemini"
    return out


def parse_step_usage(blob):
    """解析 steps.metadata（StepMetadata protobuf）-> (response_id, ts, model_id, total, fresh) 或 None。
    field 1 = created_at (Timestamp.seconds)；field 9 = ModelUsage (1:model, 2:input, 3:output, 4:cache_write, 5:cache_read, 7:id)。"""
    if not blob:
        return None
    buf = memoryview(blob)
    ts, usage, step_model = 0, None, 0
    for fno, wt, v in _pb_iter(buf):
        if fno == 1 and wt == 2 and not ts:
            for sf, sw, sv in _pb_iter(v):
                if sf == 1 and sw == 0:
                    ts = int(sv)
                    break
        elif fno == 9 and wt == 2:
            usage = v
        elif fno == 11 and wt == 0:
            step_model = int(v)
    if usage is None:
        return None
    model_id = inp = out = cw = cr = 0
    resp_id = ""
    for fno, wt, v in _pb_iter(usage):
        if wt == 0:
            if fno == 1:
                model_id = int(v)
            elif fno == 2:
                inp = int(v)
            elif fno == 3:
                out = int(v)
            elif fno == 4:
                cw = int(v)
            elif fno == 5:
                cr = int(v)
        elif fno == 7 and wt == 2:
            try:
                resp_id = bytes(v).decode("utf-8")
            except UnicodeDecodeError:
                resp_id = ""
    tot = inp + out + cw + cr
    if tot <= 0:
        return None
    return resp_id, ts, model_id or step_model, tot, inp + out + cw


def _conv_files(home):
    """找出 Antigravity 本地会话数据库（默认 home 时顺带扫描同级 antigravity-cli / antigravity-ide 目录）。"""
    roots = [home]
    try:
        if os.path.normcase(os.path.abspath(home)) == os.path.normcase(os.path.abspath(default_home())):
            parent = os.path.dirname(os.path.abspath(home))
            roots += [os.path.join(parent, "antigravity-cli"), os.path.join(parent, "antigravity-ide")]
    except OSError:
        pass
    seen, out = set(), []
    for root in roots:
        for fp in glob.glob(os.path.join(root, "conversations", "*.db")):
            if not os.path.isfile(fp):
                continue
            k = os.path.normcase(os.path.abspath(fp))
            if k not in seen:
                seen.add(k)
                out.append(fp)
    return sorted(out)


def parse_conv_db(path):
    """只读打开一个 Antigravity 会话 SQLite 库 → {请求: [本地日期, 模型枚举号, 总量, 新增]}。
    分支出来的会话会把原会话的记录整份复制到新库，所以不在这里汇总，留给 scan_tokens 跨库去重。"""
    seen = {}
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=1.0)
    try:
        for idx, meta in con.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL"):
            u = parse_step_usage(meta)
            if not u:
                continue
            resp_id, ts, model_id, tot, fresh = u
            key = resp_id or f"idx:{idx}:{ts}:{model_id}:{tot}:{fresh}"  # 没有响应 ID：分支复制过去的那条这几项都一样
            seen[key] = [local_date(ts) if ts else today(), model_id, tot, fresh]
    finally:
        con.close()
    return seen


def _add(daily, day, tot, fresh):
    d = daily.setdefault(day, {"total": 0, "fresh": 0})
    d["total"] += tot
    d["fresh"] += fresh


class AntigravityCollector:
    def __init__(self, data_dir, home=None, find=find_hubs, call=call, poll_seconds=POLL, cache=None, history=None):
        self.home = home or default_home()
        self.cache = cache
        self.history = history
        self.last_path = os.path.join(data_dir, "antigravity_last.json") if data_dir else None
        self.find, self.call = find, call
        self.poll_s = max(15, int(poll_seconds))
        self.groups = None      # parse_summary 的结果
        self.updated = None     # 这份数据是什么时候读到的
        self.error = None
        self.running = False
        self.next_poll = 0
        self.conv_files = 0
        self.model_groups = dict(DEFAULT_MODEL_GROUPS)
        self._tried_models = set()
        try:  # 重启后先显示上一次的额度（只存解析后的百分比和重置时间，不存校验码）
            with open(self.last_path, "r", encoding="utf-8") as f:
                last = json.load(f)
            if isinstance(last.get("models"), dict):
                for k, v in last["models"].items():
                    if v in NAMES:
                        self.model_groups[int(k)] = v
            if now() - float(last["ts"]) < KEEP and isinstance(last.get("groups"), list):
                self.groups, self.updated = last["groups"], float(last["ts"])
        except Exception:
            pass

    def _refresh_model_groups(self, unknown):
        """遇到未知模型枚举号时，向本机服务查一次 GetUserStatus 补全分组映射。"""
        self._tried_models |= unknown
        hubs = self.find(self.home)
        for hub in hubs[:2]:
            try:
                learned = parse_model_groups(self.call(hub, "GetUserStatus", META))
            except Exception:  # noqa: BLE001
                continue
            if learned:
                self.model_groups.update(learned)
                self._save()
                return

    def scan_tokens(self):
        if self.history is None:
            return
        files = _conv_files(self.home)
        self.conv_files = len(files)
        reqs, copies, complete = {}, [], True  # reqs：每个请求只留一份；copies：在别的库里又出现的那几份
        for fp in files:
            try:
                sig = _db_stat(fp)
            except OSError:
                continue
            v = self.cache.get("antigravity3:" + fp, sig) if self.cache is not None else None
            if v is None:
                try:
                    v = parse_conv_db(fp)
                except (sqlite3.Error, OSError) as e:
                    if isinstance(e, (sqlite3.OperationalError, OSError)) and "no such table" not in str(e):
                        complete = False  # 库暂时打不开（比如被锁住），下次再读
                    continue
                if self.cache is not None:
                    self.cache.put("antigravity3:" + fp, sig, v)
            for key, r in v.items():
                old = reqs.get(key)
                if old is None:
                    reqs[key] = r
                else:
                    copies.append(min(old, r, key=lambda x: x[2]))
                    reqs[key] = max(old, r, key=lambda x: x[2])
        unknown = {r[1] for r in reqs.values()} - {0} - self.model_groups.keys() - self._tried_models
        if unknown:
            self._refresh_model_groups(unknown)
        if self.cache is not None:
            for old in ("antigravity:", "antigravity2:"):  # 旧版缓存格式
                self.cache.prune(old, set())
            self.cache.prune("antigravity3:", {"antigravity3:" + fp for fp in files})
        daily, over = self._by_source(reqs.values()), self._by_source(copies)
        for src in ["antigravity"] + ["antigravity_" + g for g in NAMES]:
            if complete:
                self._fix_branch_copies(src, daily.get(src, {}), over.get(src, {}))
            self.history.merge(src, daily.get(src, {}))

    def _by_source(self, rows):
        """[日期, 模型, 总量, 新增] → {history 里的来源名: {日期: {total, fresh}}}，合计一份、每组一份。"""
        out = defaultdict(dict)
        for day, mid, tot, fresh in rows:
            _add(out["antigravity"], day, tot, fresh)
            _add(out["antigravity_" + self.model_groups.get(mid, "gemini")], day, tot, fresh)
        return out

    def _fix_branch_copies(self, src, daily, over):
        """以前没有跨库去重，分支会话带过来的记录算了好几遍；已存的每日用量里扣掉一次，最低扣到现在算出来的值。"""
        minus = {}
        for day, vals in over.items():
            have, true = self.history.day(src, day), daily.get(day, {})
            minus[day] = {k: min(v, max(0, int(have.get(k, 0)) - true.get(k, 0))) for k, v in vals.items()}
        self.history.fix_once(src + "_branch_v1", src, minus)

    def _save(self):
        if not self.last_path:
            return
        try:
            tmp = self.last_path + ".tmp"
            data = {"ts": self.updated or 0, "groups": self.groups,
                    "models": {str(k): v for k, v in self.model_groups.items()}}
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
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
                key = g.get("key")
                g_td, g_tt = self.history.totals("antigravity_" + key) if (self.history is not None and key) else (0, 0)
                groups.append({"key": key, "name": g.get("name"), "five_hour": five, "weekly": week,
                               "today": g_td, "total": g_tt})
        main = pick(groups)
        top = groups[main] if groups else {}
        td, tt = self.history.totals("antigravity") if self.history is not None else (0, 0)
        return {"ok": bool(groups), "running": self.running, "error": self.error, "updated": self.updated,
                "groups": groups, "main": main, "group": top.get("name"),
                "five_hour": top.get("five_hour"), "weekly": top.get("weekly"),
                "today": td, "total": tt}
