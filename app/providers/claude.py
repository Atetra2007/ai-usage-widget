"""Claude：额度来自 Claude Code 登录凭证 + 非公开的 oauth/usage 接口；token 来自 Claude Code 本地日志。"""
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime

from .common import FileCache, History, local_date, now, parse_iso, today, window_info  # noqa: F401

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_TOKEN_URLS = ["https://platform.claude.com/v1/oauth/token",
                     "https://console.anthropic.com/v1/oauth/token"]
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"


def default_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def _log_files(claude_dir):
    """检测和 token 统计共用日志位置，找到第一个文件即可确认有本机日志。"""
    patterns = [os.path.join(claude_dir, "projects", "**", "*.jsonl")]
    appdata = os.environ.get("APPDATA")
    if appdata:
        for name in ("local-agent-mode-sessions", "claude-code-sessions"):
            patterns.append(os.path.join(appdata, "Claude", name, "**", "projects", "**", "*.jsonl"))
    for pattern in patterns:
        for path in glob.iglob(pattern, recursive=True):
            if os.path.isfile(path):
                yield path


def find_cli():
    """Claude Code 命令行在哪：先找 PATH，再找官方安装脚本的默认位置。只看文件，不运行它。"""
    p = shutil.which("claude")
    if p:
        return p
    exe = os.path.join(os.path.expanduser("~"), ".local", "bin", "claude.exe" if os.name == "nt" else "claude")
    return exe if os.path.isfile(exe) else None


def detect(claude_dir=None):
    """ok = 有订阅登录；logs_only = 只有本机日志；no_login = 装了 Claude Code（或有目录）但没登录；missing = 没装。
    cli = 找到了 Claude Code 命令行（能一键登录）。"""
    d = claude_dir or default_dir()
    if os.path.exists(os.path.join(d, ".credentials.json")):
        return {"status": "ok", "path": d}
    cli = find_cli() is not None
    if next(_log_files(d), None) is not None:
        return {"status": "logs_only", "path": d, "cli": cli}
    if cli or os.path.isdir(d):
        return {"status": "no_login", "path": d, "cli": cli}
    return {"status": "missing", "path": d, "cli": False}


LOGIN_ERRORS = ("not_logged_in", "login_expired", "refresh_failed", "token_expired")


def needs_login(st):
    """Claude 卡片的状态（ClaudeCollector.build 的结果）是否该给「登录 Claude Code」入口。"""
    return bool(st) and (not st.get("logged_in") or st.get("error") in LOGIN_ERRORS)


class LoginFlow:
    """一键登录：在新的控制台窗口里运行 `claude auth login --claudeai`（可能要在里面粘贴授权码），
    再看 .credentials.json 出现或被改写，就算登录好了。命令写死，不接受网页传来的参数。
    状态：idle / waiting / ok / failed / timeout / cli_missing；结束后的状态显示一分钟再回到 idle。"""
    TIMEOUT = 300
    SHOW = 60

    def __init__(self, claude_dir, find=find_cli, popen=subprocess.Popen, interval=2.0, clock=time.time):
        self.cred_path = os.path.join(claude_dir, ".credentials.json")
        self.find, self.popen, self.interval, self.clock = find, popen, interval, clock
        self.lock = threading.Lock()
        self.state, self.since, self.proc, self._run = "idle", 0.0, None, 0

    def _sig(self):
        try:
            st = os.stat(self.cred_path)
            return st.st_mtime_ns, st.st_size
        except OSError:
            return None

    def status(self):
        with self.lock:
            if self.state not in ("idle", "waiting") and self.clock() - self.since > self.SHOW:
                self.state = "idle"
            return {"state": self.state}

    def _set(self, state):
        self.state, self.since = state, self.clock()

    def start(self, on_done=None):
        with self.lock:
            if self.state == "waiting":
                return {"state": "waiting"}  # 同一时间只有一个登录流程
            cli = self.find()
            if not cli:
                self._set("cli_missing")
                return {"state": "cli_missing"}
            before = self._sig()
            try:
                self.proc = self.popen([cli, "auth", "login", "--claudeai"], cwd=os.path.expanduser("~"),
                                       creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
            except OSError:
                self._set("failed")
                return {"state": "failed"}
            self._set("waiting")
            self._run += 1
            run = self._run
        threading.Thread(target=self._watch, args=(run, before, on_done), daemon=True).start()
        return {"state": "waiting"}

    def cancel(self):
        with self.lock:
            if self.state == "waiting":
                self._run += 1  # 让等待线程不再改状态
                self._kill()
                self._set("idle")
            return {"state": self.state}

    def _kill(self):
        p, self.proc = self.proc, None
        try:
            if p and p.poll() is None:
                p.terminate()
        except Exception:
            pass

    def _watch(self, run, before, on_done):
        start = self.clock()
        while True:
            time.sleep(self.interval)
            with self.lock:
                if run != self._run:
                    return
                sig = self._sig()
                done = sig is not None and sig != before
                exited = self.proc is None or self.proc.poll() is not None
                if not done and exited:  # 控制台关了：再看一眼文件（命令行可能刚写完就退出）
                    sig = self._sig()
                    done = sig is not None and sig != before
                if done:
                    self.proc = None  # 登录好了，控制台留给命令行自己收尾
                    self._set("ok")
                elif exited:
                    self.proc = None
                    self._set("failed")
                elif self.clock() - start > self.TIMEOUT:
                    self._kill()
                    self._set("timeout")
                else:
                    continue
                ok = self.state == "ok"
            if ok and on_done:
                on_done()
            return


class TokenExpired(Exception):
    pass


class LoginExpired(Exception):
    """Claude Code 的登录本身失效了（refresh token 到期或被吊销）：换不了新令牌，只能在命令行重新 /login。
    Claude 桌面版的登录是另一份，不会写 .credentials.json。"""


def _oauth_error(http_error):
    """令牌接口出错时返回的 {"error": "invalid_grant", ...} -> "invalid_grant"；读不出来返回 None。"""
    try:
        d = json.loads(http_error.read().decode("utf-8", "replace"))
    except Exception:
        return None
    e = d.get("error") if isinstance(d, dict) else None
    if isinstance(e, dict):
        e = e.get("type") or e.get("code")
    return e if isinstance(e, str) else None


class ClaudeCollector:
    def __init__(self, claude_dir, cache, history, data_dir, poll_seconds=180, allow_refresh=True):
        self.allow_refresh = allow_refresh
        self.dir = claude_dir
        self.cred_path = os.path.join(claude_dir, ".credentials.json")
        self.cache = cache
        self.history = history
        self.data_dir = data_dir
        self.poll = max(60, int(poll_seconds))
        self.next_poll = 0
        self.backoff = self.poll
        self.usage = None
        self.usage_ts = None
        self.error = None
        self._dead_mtime = None  # 登录失效时 .credentials.json 的修改时间，文件变了（重新登录）才再查
        self.state = {"ok": False}
        try:  # 重启后先显示上一次的额度，不用等第一次查询
            last = os.path.join(data_dir, "claude_last_response.json")
            if now() - os.path.getmtime(last) < 3600:
                with open(last, "r", encoding="utf-8") as f:
                    self.usage = self._parse_usage(json.load(f))
                self.usage_ts = os.path.getmtime(last)
        except Exception:
            pass

    # ---- 令牌
    def _read_creds(self):
        with open(self.cred_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def _refresh(self, creds):
        oauth = creds["claudeAiOauth"]
        body = json.dumps({"grant_type": "refresh_token", "refresh_token": oauth["refreshToken"],
                           "client_id": CLAUDE_CLIENT_ID}).encode()
        last_err = None
        for url in CLAUDE_TOKEN_URLS:
            req = urllib.request.Request(url, data=body, method="POST", headers={
                "Content-Type": "application/json", "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "ai-usage-widget/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    resp = json.loads(r.read().decode())
                break
            except urllib.error.HTTPError as e:
                if e.code in (400, 401) and _oauth_error(e) == "invalid_grant":
                    raise LoginExpired() from None  # 服务器说这份 refresh token 不能用了，换个地址也一样
                last_err = e
                resp = None
            except Exception as e:  # noqa
                last_err = e
                resp = None
        if not resp:
            raise RuntimeError(f"refresh_failed: {last_err}")
        # 写回前先读一次最新文件（Claude Code 可能刚刷新过），再备份
        try:
            fresh = self._read_creds()
            if fresh["claudeAiOauth"].get("accessToken") != oauth.get("accessToken"):
                return fresh  # 别人已经刷新过了
        except Exception:
            fresh = creds
        try:
            with open(self.cred_path + ".bak", "w", encoding="utf-8") as f:
                json.dump(fresh, f)
        except Exception:
            pass
        o = fresh["claudeAiOauth"]
        o["accessToken"] = resp["access_token"]
        if resp.get("refresh_token"):
            o["refreshToken"] = resp["refresh_token"]
        o["expiresAt"] = int((now() + float(resp.get("expires_in", 3600))) * 1000)
        tmp = self.cred_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(fresh, f)
        os.replace(tmp, self.cred_path)
        return fresh

    def _token(self, force=False):
        creds = self._read_creds()
        o = creds["claudeAiOauth"]
        exp = (o.get("expiresAt") or 0) / 1000
        rexp = (o.get("refreshTokenExpiresAt") or 0) / 1000
        if force or exp - now() < 300:
            if not self.allow_refresh and exp > now():
                return o["accessToken"], o.get("subscriptionType")
            if rexp and rexp <= now():
                raise LoginExpired()  # refresh token 有最后期限，过了就只能重新登录，不用再去试
            if not self.allow_refresh:
                raise TokenExpired()
            creds = self._refresh(creds)
        return creds["claudeAiOauth"]["accessToken"], creds["claudeAiOauth"].get("subscriptionType")

    def _fetch_usage(self, retry=True):
        token, plan = self._token()
        req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
            "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json", "User-Agent": "ai-usage-widget/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and retry:
                self._token(force=True)
                return self._fetch_usage(retry=False)
            raise
        try:
            with open(os.path.join(self.data_dir, "claude_last_response.json"), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        return data, plan

    @staticmethod
    def _pct(v):
        if v is None:
            return None
        v = float(v)
        return v  # 接口返回 0-100 的百分比（首次运行后用 claude_last_response.json 核对）

    def _parse_usage(self, data):
        out = {}
        for key, name, mins in (("five_hour", "five_hour", 300), ("seven_day", "weekly", 10080)):
            w = data.get(key)
            if isinstance(w, dict) and w.get("utilization") is not None:
                out[name] = (self._pct(w.get("utilization")), parse_iso(w.get("resets_at")), mins)
        for lim in data.get("limits") or []:
            kind = str(lim.get("kind", "")).lower()
            if lim.get("scope"):
                continue
            pct = lim.get("percent", lim.get("utilization"))
            if pct is None:
                continue
            if ("5h" in kind or "five" in kind or "session" in kind) and "five_hour" not in out:
                out["five_hour"] = (float(pct), parse_iso(lim.get("resets_at")), 300)
            elif ("7d" in kind or "seven" in kind or "week" in kind) and "weekly" not in out:
                out["weekly"] = (float(pct), parse_iso(lim.get("resets_at")), 10080)
        return out

    def relogged(self):
        """一键登录刚写好凭证：清掉旧错误，马上查额度（不等下一轮）。"""
        self.error = None
        self._dead_mtime = None
        self.backoff = self.poll
        self.next_poll = 0

    def poll_usage(self):
        if now() < self.next_poll:
            return
        if not os.path.exists(self.cred_path):
            self.usage = self.usage_ts = None
            self.error = None if next(_log_files(self.dir), None) is not None else "not_logged_in"
            self.next_poll = now() + 30
            return
        try:
            mtime = os.path.getmtime(self.cred_path)
        except OSError:
            mtime = None
        if self.error == "login_expired" and mtime == self._dead_mtime:
            self.next_poll = now() + 30  # 登录文件没变（还没重新 /login）：不联网，重新登录后 30 秒内恢复
            return
        try:
            data, plan = self._fetch_usage()
            self.usage = self._parse_usage(data)
            self.plan = plan
            self.usage_ts = now()
            try:
                self._track_quota()
            except Exception:
                pass
            self.error = None
            self.backoff = self.poll
            self.next_poll = now() + self.poll
        except urllib.error.HTTPError as e:
            self.error = f"http_{e.code}"
            self.backoff = min(900, self.backoff * 2) if e.code == 429 else self.poll
            self.next_poll = now() + self.backoff
        except LoginExpired:
            self.error = "login_expired"
            self._dead_mtime = mtime
            self.next_poll = now() + 30
        except TokenExpired:
            self.error = "token_expired"
            self.next_poll = now() + 60
        except Exception as e:  # noqa
            self.error = "refresh_failed" if "refresh_failed" in str(e) else "network"
            self.next_poll = now() + self.poll

    # ---- 云端用量（Cowork / claude.ai / 手机 App）不会在本机留日志，接口也只给百分比：
    #      用额度百分比的增量累计出「今天用了多少额度」，单位是 0.1%。
    def _track_quota(self):
        path = os.path.join(self.data_dir, "claude_quota_state.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}
        add = {}
        for name, field in (("five_hour", "five10"), ("weekly", "week10")):
            cur = (self.usage or {}).get(name)
            if not cur or cur[0] is None:
                continue
            used, resets, _ = cur
            key = int(round((resets or 0) / 60))  # 同一个窗口每次返回的 resets_at 只差几毫秒
            prev = state.get(name)
            if prev is None:
                delta = 0  # 第一次只记基线
            elif abs(int(prev.get("key", 0)) - key) <= 1:
                delta = used - float(prev.get("used", 0))  # 同一窗口：增量（偶尔回落就当 0）
            else:
                delta = used  # 窗口已重置：新窗口里用掉的全算今天
            if delta > 0:
                add[field] = int(round(delta * 10))
            state[name] = {"key": key, "used": used}
        state["ts"] = now()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, path)
        if add:
            self.history.add("claude_quota", today(), add)
        elif not self.history.day("claude_quota"):
            self.history.add("claude_quota", today(), {"week10": 0, "five10": 0})  # 标记今天已在统计

    # ---- Claude Code 本地 token
    @staticmethod
    def _parse_project_file(path):
        rows = {}
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                msg = d.get("message") or {}
                u = msg.get("usage")
                if not isinstance(u, dict):
                    continue
                key = f'{msg.get("id")}:{d.get("requestId")}'
                ts = parse_iso(d.get("timestamp")) or 0
                inp = int(u.get("input_tokens", 0) or 0)
                cw = int(u.get("cache_creation_input_tokens", 0) or 0)
                cr = int(u.get("cache_read_input_tokens", 0) or 0)
                out = int(u.get("output_tokens", 0) or 0)
                rows[key] = [local_date(ts) if ts else today(), inp + cw + cr + out, inp + cw + out]
        return rows

    def scan_tokens(self):
        files = sorted(set(_log_files(self.dir)))
        self.log_files = len(files)
        seen = {}
        for fp in files:
            try:
                st = os.stat(fp)
            except OSError:
                continue
            v = self.cache.get("claude:" + fp, st)
            if v is None:
                try:
                    v = self._parse_project_file(fp)
                except Exception:
                    continue
                self.cache.put("claude:" + fp, st, v)
            seen.update(v)
        self.cache.prune("claude:", {"claude:" + fp for fp in files})
        daily = defaultdict(lambda: {"total": 0, "fresh": 0})
        for day, tot, fresh in seen.values():
            daily[day]["total"] += tot
            daily[day]["fresh"] += fresh
        self.history.merge("claude", daily)

    def build(self):
        td, tt = self.history.totals("claude")
        logged_in = os.path.exists(self.cred_path)
        logs_only = not logged_in and bool(getattr(self, "log_files", 0))
        st = {"ok": self.usage is not None or logs_only, "logged_in": logged_in, "logs_only": logs_only,
              "error": None if logs_only else self.error, "today": td, "total": tt,
              "updated": None if logs_only else self.usage_ts,
              "five_hour": None, "weekly": None, "week": self.history.last_days("claude"),
              "log_files": getattr(self, "log_files", None),
              "plan": getattr(self, "plan", None) if logged_in and not logs_only else None}
        q = self.history.day("claude_quota")
        st["quota_today"] = ({"weekly": q.get("week10", 0) / 10, "five_hour": q.get("five10", 0) / 10}
                             if q and not logs_only else None)
        if self.usage and not logs_only:
            for name in ("five_hour", "weekly"):
                if name in self.usage:
                    st[name] = window_info(*self.usage[name])
        self.state = st
        return st
