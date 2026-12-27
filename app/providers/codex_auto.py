"""仅限 Codex 的额度耗尽自动切号、切号前零消耗进度保存与后台 CLI 原对话续跑。

安全与隐私约定：
  1. 只作用于 Codex（不影响 Claude / Antigravity），且默认关闭（依赖手动切号开启）。
  2. 切号前只在本机零消耗整合已有断点、PROGRESS.md、git 状态与会话末尾摘要，写到数据目录
     的 codex_handoffs/ 下，不污染用户项目目录，也不消耗旧号任何 token。
  3. 后台 CLI 接续只跑一轮（codex exec ... resume <id> -），跑完立即退出并拉回桌面端；
     期间不拉起桌面端，避免两个进程抢同一份 refresh token。
  4. 日志、status() 和交接摘要均不保存令牌、邮箱原文或 API Key。
"""
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from .codex_switch import MANAGED_DIRS, NOT_CODEX, PACKAGE_DIR, SwitchError, _write_atomic
from .common import NO_WINDOW

MAX_HANDOFFS = 20
MAX_TAIL_BYTES = 256 * 1024
MAX_HEAD_BYTES = 64 * 1024
MAX_PROGRESS_BYTES = 64 * 1024
MAX_PROMPT_CHARS = 2500
ACTIVE_WINDOW = 1800
PRE_SAVE_DEDUPE = 300
MAX_STALE = 600
THREAD_SOURCES = ("cli", "vscode", '{"custom":"atlas"}', '{"custom":"chatgpt"}')
IGNORED_PREFIXES = (
    "<environment_context",
    "<permissions",
    "<INSTRUCTIONS",
    "<system-reminder",
    "# AGENTS.md",
)
RATE_LIMIT_RE = re.compile(
    r"quota|rate.limit|usage.limit|(?<!\w)429(?!\w)|hit your (?:\w+ )?limit|usage_limit",
    re.I,
)
_REDACT_RULES = (
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{6,}", re.I), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "[REDACTED]"),
    (
        re.compile(
            r"(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd|secret|cookie)\s*[:=]\s*)[^\s\"'`,;]+",
            re.I,
        ),
        r"\1[REDACTED]",
    ),
)
_CLI_PATH_RE = re.compile(r"""CODEX_CLI_PATH\s*=\s*['"]([^'"]+)['"]""")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_DROP_ENV_KEYS = ("OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY")
_APPROVAL_FALLBACKS = ("--approve-for-me", "--full-auto", "--sandbox")
_ERR_NOISE_RE = re.compile(r"^(?:usage:|for more information|tip:|try ['\"]?--help|codex(?:\.exe)?\s+exec\b)", re.I)
_ERR_HEAD_RE = re.compile(r"^(?:error|fatal|exception|traceback|failed)\b[:\s]", re.I)
_CLI_FLAG_ERR_RE = re.compile(r"unexpected argument|unknown (?:option|argument)|unrecognized|cannot be used with|found argument", re.I)


def redact_text(text):
    """清洗常见密钥、令牌与 Authorization 头。"""
    s = str(text or "")
    for pat, repl in _REDACT_RULES:
        s = pat.sub(repl, s)
    return s


def _clip(text, limit):
    s = re.sub(r"\s+", " ", redact_text(text)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _safe_id(value):
    s = _SAFE_ID_RE.sub("_", str(value or "").strip()).strip("._-")
    return (s or "thread")[:96]


def _norm_dir(path):
    try:
        return os.path.normcase(os.path.realpath(path))
    except Exception:
        return os.path.normcase(os.path.abspath(str(path or "")))


def _is_temp_dir(cwd):
    if not cwd:
        return True
    nc = _norm_dir(cwd)
    if "wb-review-" in nc:
        return True
    tmp = _norm_dir(tempfile.gettempdir())
    if nc == tmp or nc.startswith(tmp.rstrip("\\/") + os.sep):
        return True
    return False


# ---------------------------------------------------------------- 额度判断与选号
def window_left(w, ts=None):
    """计算单个窗口剩余百分比；窗口不存在返回 None，已过重置时间按 100% 计。"""
    if not isinstance(w, dict):
        return None
    ts = time.time() if ts is None else ts
    if w.get("reset_passed"):
        return 100.0
    ra = w.get("resets_at")
    if ra is not None:
        try:
            if float(ra) <= ts:
                return 100.0
        except (TypeError, ValueError):
            pass
    used = w.get("used")
    if used is None:
        return None
    try:
        return max(0.0, min(100.0, 100.0 - float(used)))
    except (TypeError, ValueError):
        return None


def account_effective_left(acc, ts=None):
    """返回 (有效剩余, 5h剩余, 周剩余)；周额度为 0 时有效剩余也为 0。"""
    if not isinstance(acc, dict):
        return None, None, None
    ts = time.time() if ts is None else ts
    h5 = window_left(acc.get("five_hour"), ts)
    wk = window_left(acc.get("weekly"), ts)
    vals = [x for x in (h5, wk) if x is not None]
    eff = min(vals) if vals else None
    return eff, h5, wk


def is_fresh(acc, ts, max_stale=MAX_STALE):
    if not isinstance(acc, dict) or acc.get("anon"):
        return False
    upd = acc.get("updated")
    if upd is None:
        return False
    try:
        age = ts - float(upd)
    except (TypeError, ValueError):
        return False
    return 0 <= age <= max_stale


def _active_window_tag(tag, w, ts):
    if not isinstance(w, dict) or w.get("reset_passed"):
        return None
    ra = w.get("resets_at")
    if ra is None:
        return None
    try:
        raf = float(ra)
    except (TypeError, ValueError):
        return None
    if raf <= ts:
        return None
    return (tag, round(raf / 60))


def exhausted_key(acc, ts, max_stale=MAX_STALE):
    """若账号快照新鲜且任一未过期窗口剩余 <= 0%，返回窗口指纹元组；否则 None。"""
    if not is_fresh(acc, ts, max_stale):
        return None
    hits = []
    for tag, name in (("5h", "five_hour"), ("wk", "weekly")):
        w = acc.get(name)
        key = _active_window_tag(tag, w, ts)
        left = window_left(w, ts)
        if key is not None and left is not None and left <= 0:
            hits.append(key)
    return tuple(hits) if hits else None


def is_low(acc, ts, pct=5, max_stale=MAX_STALE):
    """若账号快照新鲜且 0 < 有效剩余 <= pct，返回低额度窗口指纹元组。"""
    if not is_fresh(acc, ts, max_stale):
        return None
    eff, _, _ = account_effective_left(acc, ts)
    if eff is None or not (0 < eff <= pct):
        return None
    keys = []
    for tag, name in (("5h", "five_hour"), ("wk", "weekly")):
        w = acc.get(name)
        left = window_left(w, ts)
        if left is not None and left <= pct:
            k = _active_window_tag(tag, w, ts)
            keys.append(k if k is not None else (tag, 0))
    return tuple(keys) if keys else None


def pick_next_slot(slots, accounts_by_id, current_id, failed_ids, ts):
    """从已保存身份中选出双窗口均可用且综合余量最高的候选槽位。"""
    failed = set(failed_ids or ())
    best = None
    best_rank = None
    for s in slots or ():
        sid = s.get("id")
        if not sid or sid == current_id or s.get("relogin") or sid in failed:
            continue
        acc = (accounts_by_id or {}).get(sid)
        if not isinstance(acc, dict) or acc.get("error") == "token_expired":
            continue
        eff, h5, wk = account_effective_left(acc, ts)
        if eff is None or eff <= 0:
            continue
        rank = (eff >= 5, eff, wk if wk is not None else 100.0, h5 if h5 is not None else 100.0)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best = s
    return best


# ---------------------------------------------------------------- 活跃原对话定位
def _valid_thread_row(tid, rpath, cwd, title, model, effort, updated_sec, ts, active_window):
    if not tid or not rpath or not cwd:
        return None
    if not os.path.isfile(rpath) or not os.path.isdir(cwd) or _is_temp_dir(cwd):
        return None
    try:
        mtime = os.path.getmtime(rpath)
    except OSError:
        return None
    last_ts = max(float(updated_sec or 0), float(mtime))
    return {
        "id": str(tid),
        "rollout_path": str(rpath),
        "cwd": str(cwd),
        "title": _clip(title or "", 160),
        "model": str(model) if model else None,
        "effort": str(effort) if effort else None,
        "last_ts": last_ts,
        "recent": (ts - last_ts) <= active_window,
    }


def _find_thread_sqlite(codex_home, ts, active_window):
    db_path = os.path.join(codex_home, "state_5.sqlite")
    if not os.path.isfile(db_path):
        return None
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    con = None
    try:
        con = sqlite3.connect(uri, uri=True, timeout=1.5)
        rows = con.execute(
            """
            SELECT id, rollout_path, cwd, title, model, reasoning_effort, updated_at, updated_at_ms
            FROM threads
            WHERE archived = 0
              AND attached_thread_parent_id IS NULL
              AND source IN (?, ?, ?, ?)
            ORDER BY COALESCE(updated_at_ms, updated_at * 1000) DESC
            LIMIT 8
            """,
            THREAD_SOURCES,
        ).fetchall()
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    for tid, rpath, cwd, title, model, effort, upd, upd_ms in rows:
        upd_sec = (float(upd_ms) / 1000.0) if upd_ms else float(upd or 0)
        info = _valid_thread_row(tid, rpath, cwd, title, model, effort, upd_sec, ts, active_window)
        if info:
            return info
    return None


def _find_thread_rollouts(codex_home, ts, active_window):
    pattern = os.path.join(codex_home, "sessions", "**", "rollout-*.jsonl")
    files = glob.glob(pattern, recursive=True)
    if not files:
        return None
    scored = []
    for fp in files:
        try:
            scored.append((os.path.getmtime(fp), fp))
        except OSError:
            continue
    scored.sort(key=lambda x: x[0], reverse=True)
    for mtime, fp in scored[:8]:
        try:
            with open(fp, "r", encoding="utf-8", errors="replace") as f:
                first = f.readline(MAX_HEAD_BYTES)
            obj = json.loads(first)
        except Exception:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "session_meta":
            continue
        p = obj.get("payload") or {}
        if not isinstance(p, dict) or p.get("attached_thread_parent_id"):
            continue
        src = p.get("source")
        if isinstance(src, dict) and "subagent" in json.dumps(src).lower():
            continue
        if isinstance(src, str) and "subagent" in src.lower():
            continue
        tid = p.get("id") or p.get("session_id")
        cwd = p.get("cwd")
        info = _valid_thread_row(tid, fp, cwd, "", None, None, mtime, ts, active_window)
        if info:
            return info
    return None


def find_active_thread(codex_home, ts=None, active_window=ACTIVE_WINDOW):
    """定位最近活跃的 Codex 原对话（优先 state_5.sqlite 只读，回退扫描 rollout-*.jsonl）。"""
    if not codex_home:
        return None
    ts = time.time() if ts is None else ts
    info = _find_thread_sqlite(codex_home, ts, active_window)
    if info:
        return info
    return _find_thread_rollouts(codex_home, ts, active_window)


# ---------------------------------------------------------------- 零消耗本地进度保存
def _default_wb_db():
    base = os.environ.get("LOCALAPPDATA") or ""
    if not base:
        return None
    return os.path.join(base, "AIWorkbench", "checkpoints", "resume.sqlite3")


def _read_wb_checkpoint(wb_db_path, thread_id, cwd):
    if not wb_db_path or not os.path.isfile(wb_db_path):
        return None
    con = None
    try:
        uri = Path(wb_db_path).resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.5)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT root, goal, done, todo, checks, progress, stage, updated FROM tasks WHERE thread=?",
            (thread_id,),
        ).fetchall()
    except Exception:
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    target_cwd = _norm_dir(cwd)
    for row in rows:
        if _norm_dir(row["root"]) == target_cwd:
            return {
                "goal": _clip(row["goal"] or "", 240),
                "done": _clip(row["done"] or "", 300),
                "todo": _clip(row["todo"] or "", 300),
                "checks": _clip(row["checks"] or "", 240),
                "progress": _clip(row["progress"] or "", 120),
                "stage": _clip(row["stage"] or "", 60),
                "updated": float(row["updated"] or 0),
            }
    return None


def _read_progress_md(cwd):
    p = os.path.join(cwd, "PROGRESS.md")
    try:
        if not os.path.isfile(p) or os.path.getsize(p) > MAX_PROGRESS_BYTES:
            return None
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            text = f.read(MAX_PROGRESS_BYTES + 1)
    except OSError:
        return None
    if len(text) > MAX_PROGRESS_BYTES:
        return None
    checked = 0
    total = 0
    pending = []
    for line in text.splitlines():
        m = re.match(r"^\s*[-*]\s*\[([ xX])\]\s*(.*)$", line)
        if not m:
            continue
        total += 1
        if m.group(1) != " ":
            checked += 1
        elif len(pending) < 10:
            item = _clip(m.group(2), 120)
            if item:
                pending.append(item)
    return {"checked": checked, "total": total, "pending": pending}


def _run_git(cwd, args):
    try:
        r = subprocess.run(
            ["git", "-C", cwd, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=3,
            creationflags=NO_WINDOW,
        )
        if r.returncode != 0:
            return None
        return r.stdout
    except Exception:
        return None


def _read_git_state(cwd):
    inside = _run_git(cwd, ["rev-parse", "--is-inside-work-tree"])
    if not inside or inside.strip().lower() != "true":
        return None
    status_raw = _run_git(cwd, ["status", "--short"]) or ""
    diff_raw = _run_git(cwd, ["diff", "--stat"]) or ""
    status_lines = [_clip(ln, 140) for ln in status_raw.splitlines() if ln.strip()][:20]
    diff_lines = [_clip(ln, 140) for ln in diff_raw.splitlines() if ln.strip()][:15]
    return {"status": status_lines, "diff_stat": diff_lines}


def _extract_msg_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in ("input_text", "output_text", "text"):
                txt = item.get("text")
                if isinstance(txt, str):
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _is_boilerplate(text):
    t = text.lstrip()
    return any(t.startswith(p) for p in IGNORED_PREFIXES)


def _tool_summary(payload):
    name = str(payload.get("name") or payload.get("tool") or "tool")
    raw = payload.get("input") or payload.get("arguments") or ""
    if not isinstance(raw, str):
        try:
            raw = json.dumps(raw, ensure_ascii=False)
        except Exception:
            raw = str(raw)
    snippet = _clip(raw, 60)
    return _clip(f"{name}: {snippet}" if snippet else name, 80)


def _read_rollout_context(rollout_path, title=""):
    ctx = {
        "first_user": _clip(title, 240) if title else "",
        "last_user": "",
        "last_assistant": "",
        "recent_tools": [],
        "aborted": False,
    }
    if not rollout_path or not os.path.isfile(rollout_path):
        return ctx
    head_lines = []
    tail_lines = []
    try:
        size = os.path.getsize(rollout_path)
        with open(rollout_path, "rb") as f:
            head_raw = f.read(MAX_HEAD_BYTES)
            head_lines = head_raw.decode("utf-8", errors="replace").splitlines()[:40]
            if size <= MAX_TAIL_BYTES:
                f.seek(0)
                tail_lines = f.read().decode("utf-8", errors="replace").splitlines()
            else:
                f.seek(size - MAX_TAIL_BYTES)
                chunk = f.read(MAX_TAIL_BYTES).decode("utf-8", errors="replace")
                parts = chunk.splitlines()
                tail_lines = parts[1:] if len(parts) > 1 else parts
    except OSError:
        return ctx

    def handle_msg(role, text, allow_first=False):
        if not text or _is_boilerplate(text):
            return
        if role == "user":
            if allow_first and not ctx["first_user"]:
                ctx["first_user"] = _clip(text, 240)
            ctx["last_user"] = _clip(text, 300)
        elif role == "assistant":
            ctx["last_assistant"] = _clip(text, 600)

    if not ctx["first_user"]:
        for ln in head_lines:
            try:
                obj = json.loads(ln)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            p = obj.get("payload") or {}
            if not isinstance(p, dict):
                continue
            if obj.get("type") == "response_item" and p.get("type") == "message" and p.get("role") == "user":
                txt = _extract_msg_text(p.get("content"))
                if txt and not _is_boilerplate(txt):
                    ctx["first_user"] = _clip(txt, 240)
                    break
            elif obj.get("type") == "event_msg" and p.get("type") == "user_message":
                txt = p.get("message") or p.get("text") or ""
                if isinstance(txt, str) and txt and not _is_boilerplate(txt):
                    ctx["first_user"] = _clip(txt, 240)
                    break

    for ln in tail_lines:
        try:
            obj = json.loads(ln)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        dtype = obj.get("type")
        p = obj.get("payload") or {}
        if not isinstance(p, dict):
            continue
        ptype = p.get("type")
        if dtype == "response_item" and ptype == "message":
            handle_msg(p.get("role"), _extract_msg_text(p.get("content")), allow_first=True)
        elif dtype == "event_msg" and ptype == "user_message":
            txt = p.get("message") or p.get("text") or ""
            if isinstance(txt, str):
                handle_msg("user", txt, allow_first=True)
        elif dtype == "event_msg" and ptype == "agent_message":
            txt = p.get("message") or p.get("text") or ""
            if isinstance(txt, str):
                handle_msg("assistant", txt)
        elif dtype == "event_msg" and ptype == "turn_aborted":
            ctx["aborted"] = True
        elif dtype == "response_item" and ptype in ("function_call", "custom_tool_call"):
            ctx["recent_tools"].append(_tool_summary(p))
            if len(ctx["recent_tools"]) > 8:
                ctx["recent_tools"] = ctx["recent_tools"][-8:]
    return ctx


def _render_handoff_md(snap):
    lines = ["# Codex 自动切号交接摘要"]
    lines.append(f"- 时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(snap['saved_at']))}")
    lines.append(f"- 原因: {snap.get('reason') or 'auto'}")
    if snap.get("title"):
        lines.append(f"- 对话标题: {snap['title']}")
    ctx = snap.get("context") or {}
    if ctx.get("first_user"):
        lines.append(f"- 初始目标: {ctx['first_user']}")
    if ctx.get("last_user"):
        lines.append(f"- 最近用户要求: {ctx['last_user']}")
    if ctx.get("aborted"):
        lines.append("- 中断标记: 末尾存在 turn_aborted")
    wb = snap.get("wb_checkpoint")
    if wb:
        lines.append("\n## WB-10 断点")
        for label, key in (("目标", "goal"), ("已完成", "done"), ("下一步", "todo"), ("验证与边界", "checks"), ("进度", "progress")):
            if wb.get(key):
                lines.append(f"- {label}: {wb[key]}")
    pm = snap.get("progress_md")
    if pm and pm.get("total"):
        lines.append(f"\n## PROGRESS.md ({pm['checked']}/{pm['total']})")
        for item in pm.get("pending") or ():
            lines.append(f"- [ ] {item}")
    gs = snap.get("git")
    if gs and (gs.get("status") or gs.get("diff_stat")):
        lines.append("\n## Git 工作树")
        for ln in gs.get("status") or ():
            lines.append(f"- {ln}")
        for ln in gs.get("diff_stat") or ():
            lines.append(f"  {ln}")
    if ctx.get("last_assistant"):
        lines.append(f"\n## 最近助手结论\n{ctx['last_assistant']}")
    if ctx.get("recent_tools"):
        lines.append("\n## 最近工具调用")
        for item in ctx["recent_tools"]:
            lines.append(f"- {item}")
    return "\n".join(lines).strip() + "\n"


def _prune_handoffs(handoff_dir, keep=None):
    try:
        keep_norm = os.path.normcase(os.path.abspath(keep)) if keep else None
        entries = []
        for fn in os.listdir(handoff_dir):
            if fn.endswith(".json"):
                fp = os.path.join(handoff_dir, fn)
                if keep_norm and os.path.normcase(os.path.abspath(fp)) == keep_norm:
                    continue
                entries.append((os.path.getmtime(fp), fp))
        entries.sort(key=lambda x: x[0])
        limit = MAX_HANDOFFS - (1 if keep_norm else 0)
        for _, fp in entries[:-limit] if limit > 0 else entries:
            md = fp[:-5] + ".md"
            for p in (fp, md):
                try:
                    os.remove(p)
                except OSError:
                    pass
    except OSError:
        pass


def save_progress_snapshot(thread, data_dir, wb_db_path=None, ts=None, reason="auto"):
    """在本机零消耗整合进度并写入 <data_dir>/codex_handoffs/<thread_id>.{json,md}。"""
    if not thread or not data_dir:
        return None
    ts = time.time() if ts is None else ts
    tid = str(thread.get("id") or "")
    cwd = str(thread.get("cwd") or "")
    rpath = str(thread.get("rollout_path") or "")
    title = _clip(thread.get("title") or "", 160)
    if not tid or not cwd or not os.path.isdir(cwd):
        return None
    wb_path = _default_wb_db() if wb_db_path is None else wb_db_path
    snap = {
        "v": 1,
        "saved_at": ts,
        "reason": str(reason or "auto"),
        "thread_id": tid,
        "cwd": cwd,
        "title": title,
        "wb_checkpoint": _read_wb_checkpoint(wb_path, tid, cwd),
        "progress_md": _read_progress_md(cwd),
        "git": _read_git_state(cwd),
        "context": _read_rollout_context(rpath, title=title),
    }
    md_text = _render_handoff_md(snap)
    snap["summary_text"] = md_text
    out_dir = os.path.join(data_dir, "codex_handoffs")
    os.makedirs(out_dir, exist_ok=True)
    stem = _safe_id(tid)
    json_path = os.path.join(out_dir, stem + ".json")
    md_path = os.path.join(out_dir, stem + ".md")
    json_payload = {k: v for k, v in snap.items() if k != "summary_text"}
    _write_atomic(json_path, json.dumps(json_payload, ensure_ascii=False, indent=2).encode("utf-8"))
    _write_atomic(md_path, md_text.encode("utf-8"))
    _prune_handoffs(out_dir, keep=json_path)
    snap["json_path"] = json_path
    snap["md_path"] = md_path
    return snap


def build_resume_prompt(snapshot):
    """生成精简、高信号的续接提示词（<= 2500 字），减少新号重复读仓库消耗。"""
    header = (
        "上一个 Codex Team 额度已用完，小组件已自动切换到当前 Team 并保留了本原对话。\n"
        "请先核对下面的本机进度摘要、工作树状态和已完成步骤，跳过已完成工作，"
        "不要重新扫描整个仓库或重放已执行操作，直接从未完成处继续。\n"
        "若所有步骤都已完成或需要用户做决策，请直接汇报结论并停止。\n"
    )
    if not snapshot:
        return header
    body = redact_text(snapshot.get("summary_text") or _render_handoff_md(snapshot)).strip()
    if len(header) + len(body) + 1 <= MAX_PROMPT_CHARS:
        return header + "\n" + body
    keep = max(0, MAX_PROMPT_CHARS - len(header) - 2)
    return header + "\n" + body[:keep].rstrip() + "…"


# ---------------------------------------------------------------- CLI 入口与执行
def _safe_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def detect_running_codex_exe(procs):
    """在关掉桌面端之前，从正在运行的受管子进程里捕获真实 codex.exe 路径。"""
    managed, pkg = [], []
    for item in procs or ():
        if not item or len(item) < 3:
            continue
        name = str(item[1] or "").lower()
        path = str(item[2] or "")
        path_l = path.lower()
        if name != "codex.exe" or name in NOT_CODEX or not path or not os.path.isfile(path):
            continue
        if any(d in path_l for d in MANAGED_DIRS):
            managed.append(path)
        elif PACKAGE_DIR in path_l:
            pkg.append(path)
    for pool in (managed, pkg):
        if pool:
            pool.sort(key=_safe_mtime, reverse=True)
            return pool[0]
    return None


def _find_appx_codex_exe():
    """从当前用户注册表读取微软商店版 Codex 包目录（无需管理员权限、不枚举 WindowsApps）。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except ImportError:
        return None
    base_key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
    found = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base_key) as root:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, idx)
                    idx += 1
                except OSError:
                    break
                if not sub.lower().startswith("openai.codex_"):
                    continue
                try:
                    with winreg.OpenKey(root, sub) as pk:
                        pkg_root, _ = winreg.QueryValueEx(pk, "PackageRootFolder")
                except OSError:
                    continue
                if isinstance(pkg_root, str) and pkg_root:
                    cand = os.path.join(pkg_root, "app", "resources", "codex.exe")
                    if os.path.isfile(cand):
                        found.append(cand)
    except OSError:
        return None
    if not found:
        return None
    found.sort(key=_safe_mtime, reverse=True)
    return found[0]


def find_codex_cli(codex_home=None, localappdata=None, running_exe=None, appx_finder=_find_appx_codex_exe):
    """按 6 级优先级解析本机 Codex CLI 命令前缀（支持普通商店版用户免装 CLI）。"""
    la = os.environ.get("LOCALAPPDATA") if localappdata is None else localappdata
    if la:
        guard = os.path.join(la, "AIProxyGuard")
        if os.path.isfile(os.path.join(guard, "installed")):
            route_py = os.path.join(guard, "openai_route.py")
            py311 = os.path.join(la, "Programs", "Python", "Python311", "python.exe")
            if os.path.isfile(route_py) and os.path.isfile(py311):
                return [py311, route_py]
            cmd_path = os.path.join(guard, "bin", "codex.cmd")
            if os.path.isfile(cmd_path):
                return ["cmd.exe", "/d", "/c", cmd_path]
    if isinstance(running_exe, str) and running_exe and os.path.isfile(running_exe):
        return [running_exe]
    if la:
        desk_bins = [
            p for p in glob.glob(os.path.join(la, "OpenAI", "Codex", "bin", "*", "codex.exe"))
            if os.path.isfile(p)
        ]
        if desk_bins:
            desk_bins.sort(key=_safe_mtime, reverse=True)
            return [desk_bins[0]]
    if codex_home:
        cfg_path = os.path.join(codex_home, "config.toml")
        if os.path.isfile(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read()
                m = _CLI_PATH_RE.search(txt)
                if m and os.path.isfile(m.group(1)):
                    return [m.group(1)]
            except OSError:
                pass
    if callable(appx_finder):
        try:
            appx_exe = appx_finder()
        except Exception:
            appx_exe = None
        if isinstance(appx_exe, str) and appx_exe and os.path.isfile(appx_exe):
            return [appx_exe]
    w = shutil.which("codex")
    if w:
        return [w]
    return None


def build_resume_args(cli_prefix, cwd, thread_id, approval_flag="--approve-for-me"):
    args = [*cli_prefix, "exec"]
    if approval_flag == "--sandbox":
        args.extend(["--sandbox", "workspace-write"])
    elif approval_flag:
        args.append(approval_flag)
    args.extend([
        "--skip-git-repo-check",
        "--json",
        "-C",
        str(cwd),
        "resume",
        str(thread_id),
        "-",
    ])
    return args


def _pick_cli_error(out_errs, err_lines):
    if out_errs:
        return _clip(out_errs[-1], 200)
    if not err_lines:
        return ""
    for ln in err_lines:
        if _ERR_HEAD_RE.match(ln):
            return _clip(ln, 200)
    useful = [ln for ln in err_lines if not _ERR_NOISE_RE.match(ln)]
    if useful:
        return _clip(useful[-1], 200)
    return _clip(err_lines[0], 200)


def _terminate_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
            tk = os.path.join(sysroot, "System32", "taskkill.exe")
            subprocess.run(
                [tk, "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=5,
                creationflags=NO_WINDOW,
            )
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _run_cli_once(args, cwd, prompt, cancel_event, on_step=None):
    env = os.environ.copy()
    for k in _DROP_ENV_KEYS:
        env.pop(k, None)
    env["PYTHONIOENCODING"] = "utf-8"
    res = {
        "exit_code": None,
        "completed": False,
        "rate_limited": False,
        "steps": 0,
        "error": "",
        "cancelled": False,
    }
    err_lines = []
    out_errs = []

    proc = subprocess.Popen(
        args,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=NO_WINDOW,
    )
    try:
        if proc.stdin is not None:
            proc.stdin.write((prompt or "").encode("utf-8"))
            proc.stdin.flush()
            proc.stdin.close()
    except OSError:
        pass

    def read_stdout():
        if proc.stdout is None:
            return
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                typ = ev.get("type")
                if typ == "item.completed":
                    res["steps"] += 1
                    if on_step:
                        try:
                            on_step(res["steps"])
                        except Exception:
                            pass
                elif typ == "turn.completed":
                    res["completed"] = True
                elif typ in ("error", "turn.failed"):
                    msg = ev.get("message") or (ev.get("error") or {}).get("message") if isinstance(ev.get("error"), dict) else (ev.get("message") or ev.get("error") or "")
                    txt = _clip(msg, 240)
                    if txt:
                        out_errs.append(txt)
                    if RATE_LIMIT_RE.search(str(msg or "")):
                        res["rate_limited"] = True
        except Exception:
            pass

    def read_stderr():
        if proc.stderr is None:
            return
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                if len(err_lines) < 40:
                    err_lines.append(line[:300])
                if RATE_LIMIT_RE.search(line):
                    res["rate_limited"] = True
        except Exception:
            pass

    t_out = threading.Thread(target=read_stdout, daemon=True)
    t_err = threading.Thread(target=read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    while proc.poll() is None:
        if cancel_event.is_set():
            res["cancelled"] = True
            _terminate_tree(proc)
            break
        time.sleep(0.3)

    t_out.join(timeout=2)
    t_err.join(timeout=2)
    res["exit_code"] = proc.returncode
    if not res["cancelled"] and not res["completed"]:
        combined = " ".join(out_errs + err_lines)
        if combined and RATE_LIMIT_RE.search(combined):
            res["rate_limited"] = True
        res["error"] = _pick_cli_error(out_errs, err_lines)
    return res, err_lines


def run_cli_resume(cli_prefix, cwd, thread_id, prompt, cancel_event, on_step=None):
    """执行一次 codex exec resume（不常驻），流式解析进度、兼容旧版审批参数并支持及时取消进程树。"""
    last_res = None
    for i, flag in enumerate(_APPROVAL_FALLBACKS):
        args = build_resume_args(cli_prefix, cwd, thread_id, approval_flag=flag)
        res, err_lines = _run_cli_once(args, cwd, prompt, cancel_event, on_step=on_step)
        last_res = res
        has_next = (i + 1) < len(_APPROVAL_FALLBACKS)
        err_text = " ".join(err_lines)
        if (
            has_next
            and res["exit_code"] == 2
            and not res["completed"]
            and not res["cancelled"]
            and res["steps"] == 0
            and flag in err_text
            and _CLI_FLAG_ERR_RE.search(err_text)
        ):
            continue
        return res
    return last_res


# ---------------------------------------------------------------- 状态机
class CodexAutoSwitcher:
    def __init__(
        self,
        switcher,
        codex_home,
        data_dir,
        get_codex_state,
        get_opts,
        poll_now=None,
        kick=None,
        notify=None,
        log_debug=None,
        log_error=None,
        now_fn=time.time,
        thread_finder=find_active_thread,
        saver=save_progress_snapshot,
        cli_finder=find_codex_cli,
        runner=run_cli_resume,
    ):
        self.switcher = switcher
        self.codex_home = codex_home
        self.data_dir = data_dir
        self.get_codex_state = get_codex_state
        self.get_opts = get_opts
        self.poll_now = poll_now or (lambda: None)
        self.kick = kick or (lambda: None)
        self.notify = notify or (lambda *a, **kw: None)
        self.log_debug = log_debug or (lambda msg: None)
        self.log_error = log_error or (lambda where: None)
        self.now_fn = now_fn
        self.thread_finder = thread_finder
        self.saver = saver
        self.cli_finder = cli_finder
        self.runner = runner

        self.lock = threading.RLock()
        self._cancel_ev = threading.Event()
        self._shutting_down = False
        self._worker = None

        self.state = "idle"
        self.target_id = None
        self.target_label = None
        self.until = None
        self.started_at = None
        self.steps = 0
        self.hops = 0
        self.last_saved = None
        self.last_event = None
        self.last_target = None
        self.error = ""
        self.blocked = None

        self._suppressed = None          # (acc_id, ex_key)
        self._exhausted_notified = None  # (acc_id, ex_key)
        self._last_switch_at = 0.0
        self._pre_saved = None           # ((acc_id, low_key, thread_id), ts)
        self._pending_ex = None
        self._pending_thread = None

    def is_busy(self):
        with self.lock:
            return self.state in ("saving", "switching", "resuming")

    def _emit(self, event, target="", detail=""):
        try:
            self.notify(event, target, detail)
        except Exception:
            pass

    def _accounts_ctx(self):
        st = self.get_codex_state() or {}
        accs = st.get("accounts") or []
        by_id = {a.get("id"): a for a in accs if a.get("id") and not a.get("anon")}
        cur = next((a for a in accs if a.get("current") and not a.get("anon")), None)
        return cur, by_id

    def _reset_pending(self):
        self._pending_ex = None
        self._pending_thread = None
        self.target_id = None
        self.target_label = None
        self.until = None

    def _safe_save(self, thread, reason):
        if not thread:
            return None
        try:
            snap = self.saver(thread, self.data_dir, ts=self.now_fn(), reason=reason)
        except Exception:
            self.log_error("codex auto save")
            return None
        if snap:
            with self.lock:
                self.last_saved = snap.get("saved_at")
            self.log_debug(f"codex auto: saved snapshot ({reason}) tid={str(thread.get('id'))[-8:]}")
        return snap

    def _start_worker(self):
        with self.lock:
            if self._worker is not None and self._worker.is_alive():
                return False
            self._cancel_ev.clear()
            t = threading.Thread(target=self._execute_cycle, daemon=True)
            self._worker = t
            self.state = "saving"
            self.until = None
            self.error = ""
            self.blocked = None
        t.start()
        return True

    def tick(self):
        opts = self.get_opts() or {}
        enabled = bool(opts.get("switch_on") and opts.get("auto_switch"))
        ts = self.now_fn()
        if not enabled:
            with self.lock:
                if self.state == "countdown":
                    self.state = "idle"
                    self._reset_pending()
                self.blocked = None
            return

        with self.lock:
            if self.state in ("saving", "switching", "resuming") or self._shutting_down:
                return
            st_name = self.state

        cur, by_id = self._accounts_ctx()
        cur_id = cur.get("id") if cur else None
        ex_key = exhausted_key(cur, ts) if cur else None

        if st_name == "countdown":
            with self.lock:
                pending_ex = self._pending_ex
                until = self.until or 0
            if pending_ex and (cur_id != pending_ex[0] or ex_key is None):
                with self.lock:
                    self.state = "idle"
                    self._reset_pending()
                return
            if ts >= until:
                self._start_worker()
            return

        if st_name == "exhausted":
            try:
                sw = self.switcher.status()
            except Exception:
                return
            target = pick_next_slot(sw.get("slots") or [], by_id, cur_id, set(), ts)
            with self.lock:
                ex_note = self._exhausted_notified
            if target is not None or (ex_note and cur_id != ex_note[0]) or (ex_note and cur_id == ex_note[0] and ex_key is None):
                with self.lock:
                    self.state = "idle"
                    self._exhausted_notified = None
                    self._reset_pending()
            return

        # idle
        if not cur or not cur_id:
            return
        save_pct = int(opts.get("save_pct", 5))
        low_key = is_low(cur, ts, pct=save_pct)
        if low_key is not None:
            thread = self.thread_finder(self.codex_home, ts, ACTIVE_WINDOW)
            if thread:
                sig = (cur_id, low_key, thread.get("id"))
                with self.lock:
                    prev = self._pre_saved
                if not prev or prev[0] != sig or (ts - prev[1]) >= PRE_SAVE_DEDUPE:
                    snap = self._safe_save(thread, "pre_save")
                    if snap:
                        with self.lock:
                            self._pre_saved = (sig, ts)
                            if not self.last_event:
                                self.last_event = "saved"

        if ex_key is None:
            with self.lock:
                self.blocked = None
            return

        with self.lock:
            if self._suppressed == (cur_id, ex_key):
                return
            cooldown = max(10, int(opts.get("cooldown", 60)))
            if self._last_switch_at and (ts - self._last_switch_at) < cooldown:
                return

        try:
            sw = self.switcher.status()
        except Exception:
            return
        blocker = next((k for k in ("cockpit", "foreign", "unsaved", "auth_unknown", "no_login") if sw.get(k)), None)
        if blocker:
            with self.lock:
                self.blocked = blocker
            return
        with self.lock:
            self.blocked = None

        if len(sw.get("slots") or []) <= 1:
            with self.lock:
                self.blocked = "need_more_slots"
            return

        thread = self.thread_finder(self.codex_home, ts, ACTIVE_WINDOW)
        if not sw.get("running") and not (thread and thread.get("recent")):
            return

        target = pick_next_slot(sw.get("slots") or [], by_id, cur_id, set(), ts)
        if target is None:
            with self.lock:
                self.state = "exhausted"
                already = self._exhausted_notified == (cur_id, ex_key)
                self._exhausted_notified = (cur_id, ex_key)
            if not already:
                self._emit("exhausted")
            return

        countdown = max(0, int(opts.get("countdown", 8)))
        tlabel = target.get("label") or str(target.get("id") or "")[:6]
        with self.lock:
            self._pending_ex = (cur_id, ex_key)
            self._pending_thread = thread
            self.target_id = target["id"]
            self.target_label = tlabel
            if countdown <= 0:
                self.until = None
            else:
                self.state = "countdown"
                self.until = ts + countdown
        if countdown <= 0:
            self._start_worker()
        else:
            self.log_debug(f"codex auto: countdown {countdown}s -> {tlabel}")
            self._emit("countdown", tlabel, str(countdown))

    def _safe_launch(self):
        with self.lock:
            if self._shutting_down:
                return
        try:
            self.switcher.launcher()
        except Exception:
            self.log_error("codex auto launch")

    def _find_cli(self, running_exe=None):
        try:
            return self.cli_finder(self.codex_home, running_exe=running_exe)
        except TypeError:
            return self.cli_finder(self.codex_home)

    def _poll_now(self, keys=None):
        if keys is not None:
            try:
                return self.poll_now(keys)
            except TypeError:
                pass
        return self.poll_now()

    def _execute_cycle(self):
        desktop_suppressed = False
        failed_ids = set()
        hops = 0
        thread = None
        captured_exe = None
        try:
            with self.lock:
                thread = self._pending_thread
            try:
                self.poll_now()
            except Exception:
                self.log_error("codex auto poll_now")

            opts = self.get_opts() or {}
            raw_max = int(opts.get("max_hops", 0) or 0)
            auto_continue = bool(opts.get("auto_continue", True))
            ts = self.now_fn()
            cur, by_id = self._accounts_ctx()
            cur_id = cur.get("id") if cur else None
            ex_key = exhausted_key(cur, ts) if cur else None
            if not cur or ex_key is None:
                with self.lock:
                    self.state = "idle"
                    self._reset_pending()
                return
            if cur_id:
                failed_ids.add(cur_id)

            while True:
                if self._cancel_ev.is_set() or self._shutting_down:
                    if desktop_suppressed:
                        self._safe_launch()
                        desktop_suppressed = False
                    with self.lock:
                        self.state = "idle"
                        self.last_event = "stopped"
                        self._reset_pending()
                    return

                ts = self.now_fn()
                try:
                    sw = self.switcher.status()
                except Exception:
                    sw = {}
                max_hops = raw_max if raw_max > 0 else max(1, len(sw.get("slots") or ()) - 1)
                if hops >= max_hops:
                    break
                blocker = next((k for k in ("cockpit", "foreign", "unsaved", "auth_unknown", "no_login") if sw.get(k)), None)
                if blocker:
                    if desktop_suppressed:
                        self._safe_launch()
                        desktop_suppressed = False
                    with self.lock:
                        self.blocked = blocker
                        self.error = blocker
                        self.last_event = "error"
                        self.state = "idle"
                        self._suppressed = (cur_id, ex_key)
                        self._reset_pending()
                    self._emit("error", "", blocker)
                    return

                with self.lock:
                    self.state = "saving"
                if hops == 0:
                    found = self.thread_finder(self.codex_home, ts, ACTIVE_WINDOW)
                    if found:
                        thread = found
                snap = self._safe_save(thread, "switch" if hops == 0 else f"chain_{hops}")

                cur, by_id = self._accounts_ctx()
                cur_id = cur.get("id") if cur else cur_id
                target = pick_next_slot(sw.get("slots") or [], by_id, cur_id, failed_ids, ts)
                if target is None:
                    if desktop_suppressed:
                        self._safe_launch()
                        desktop_suppressed = False
                    with self.lock:
                        self.state = "exhausted"
                        self._exhausted_notified = (cur_id, ex_key)
                        self._reset_pending()
                    self._emit("exhausted")
                    return

                tlabel = target.get("label") or str(target.get("id") or "")[:6]
                if not captured_exe:
                    procs_fn = getattr(self.switcher, "procs", None)
                    if callable(procs_fn):
                        try:
                            captured_exe = detect_running_codex_exe(procs_fn())
                        except Exception:
                            captured_exe = None
                cli_prefix = self._find_cli(running_exe=captured_exe) if auto_continue else None
                will_continue = bool(auto_continue and thread and cli_prefix)
                with self.lock:
                    self.state = "switching"
                    self.target_id = target["id"]
                    self.target_label = tlabel
                    self.hops = hops

                try:
                    self.switcher.switch(target["id"], close=True, launch=not will_continue)
                except SwitchError as e:
                    if desktop_suppressed:
                        self._safe_launch()
                        desktop_suppressed = False
                    with self.lock:
                        self.error = e.code
                        self.last_event = "error"
                        self.state = "idle"
                        self._suppressed = (cur_id, ex_key)
                        self._reset_pending()
                    self._emit("error", tlabel, e.code)
                    return
                except Exception:
                    self.log_error("codex auto switch")
                    if desktop_suppressed:
                        self._safe_launch()
                        desktop_suppressed = False
                    with self.lock:
                        self.error = "failed"
                        self.last_event = "error"
                        self.state = "idle"
                        self._suppressed = (cur_id, ex_key)
                        self._reset_pending()
                    self._emit("error", tlabel, "failed")
                    return

                hops += 1
                desktop_suppressed = will_continue
                with self.lock:
                    self._last_switch_at = self.now_fn()
                    self.hops = hops
                    self.last_target = tlabel
                self.log_debug(f"codex auto: switched -> {tlabel} (hop {hops}/{max_hops}, continue={will_continue})")
                try:
                    self.kick()
                except Exception:
                    pass

                if not will_continue:
                    with self.lock:
                        self.last_event = "switched"
                        self.state = "idle"
                        self._reset_pending()
                    self._emit("switched", tlabel)
                    return

                with self.lock:
                    self.state = "resuming"
                    self.started_at = self.now_fn()
                    self.steps = 0
                self._emit("resuming", tlabel)
                prompt = build_resume_prompt(snap)

                def on_step(n):
                    with self.lock:
                        self.steps = n

                try:
                    res = self.runner(cli_prefix, thread["cwd"], thread["id"], prompt, self._cancel_ev, on_step=on_step)
                except Exception as e:
                    self.log_error("codex auto runner")
                    res = {"exit_code": 1, "completed": False, "rate_limited": False, "steps": 0, "error": _clip(str(e), 160), "cancelled": False}

                if res.get("cancelled") or self._cancel_ev.is_set() or self._shutting_down:
                    self._safe_save(thread, "stopped")
                    self._safe_launch()
                    desktop_suppressed = False
                    _, by_id_after = self._accounts_ctx()
                    ex_after = exhausted_key(by_id_after.get(target["id"]), self.now_fn())
                    with self.lock:
                        self._suppressed = (target["id"], ex_after) if ex_after else None
                        self.last_event = "stopped"
                        self.state = "idle"
                        self._reset_pending()
                    self._emit("stopped", tlabel)
                    return

                rate_limited = bool(res.get("rate_limited"))
                if not rate_limited and not res.get("completed") and res.get("exit_code") not in (0, 2):
                    try:
                        self._poll_now([target["id"]])
                    except Exception:
                        pass
                    cur_after, by_id_after = self._accounts_ctx()
                    check_acc = by_id_after.get(target["id"]) or cur_after
                    if exhausted_key(check_acc, self.now_fn()) is not None:
                        rate_limited = True

                if rate_limited:
                    failed_ids.add(target["id"])
                    self._safe_save(thread, "rate_limited")
                    self.log_debug(f"codex auto: {tlabel} hit limit during resume (hop {hops}/{max_hops})")
                    if hops < max_hops:
                        cur_id = target["id"]
                        continue
                    self._safe_launch()
                    desktop_suppressed = False
                    _, by_id_after = self._accounts_ctx()
                    with self.lock:
                        self.state = "exhausted"
                        self._exhausted_notified = (target["id"], exhausted_key(by_id_after.get(target["id"]), self.now_fn()))
                        self._reset_pending()
                    self._emit("exhausted", tlabel)
                    return

                if res.get("completed") or res.get("exit_code") == 0:
                    self._safe_save(thread, "completed")
                    self._safe_launch()
                    desktop_suppressed = False
                    with self.lock:
                        self.last_event = "completed"
                        self.error = ""
                        self.state = "idle"
                        self._reset_pending()
                    self._emit("completed", tlabel)
                    return

                self._safe_save(thread, "error")
                self._safe_launch()
                desktop_suppressed = False
                err_txt = _clip(res.get("error") or f"exit {res.get('exit_code')}", 160)
                self.log_debug(f"codex auto: resume failed on {tlabel} (exit={res.get('exit_code')}, steps={res.get('steps')}): {err_txt}")
                cur_after, by_id_after = self._accounts_ctx()
                ex_after = exhausted_key(by_id_after.get(target["id"]) or cur_after, self.now_fn())
                with self.lock:
                    self.error = err_txt
                    self.last_event = "error"
                    self._suppressed = (target["id"], ex_after) if ex_after else None
                    self.state = "idle"
                    self._reset_pending()
                self._emit("error", tlabel, err_txt)
                return
        finally:
            if desktop_suppressed:
                self._safe_launch()
            with self.lock:
                self._worker = None
                if self.state in ("saving", "switching", "resuming"):
                    self.state = "idle"
                    self._reset_pending()

    # ---- 界面控制
    def cancel_countdown(self):
        with self.lock:
            if self.state == "countdown":
                self._suppressed = self._pending_ex
                self.state = "idle"
                self._reset_pending()
                return True
        return False

    def switch_now(self):
        with self.lock:
            if self.state != "countdown":
                return False
            self.until = 0
        return self._start_worker()

    def stop_resuming(self):
        with self.lock:
            if self.state in ("saving", "switching", "resuming"):
                self._cancel_ev.set()
                return True
        return False

    def dismiss(self):
        with self.lock:
            if self.state == "exhausted":
                self.state = "idle"
                self._exhausted_notified = None
                self._suppressed = None
                self._reset_pending()
            self.last_event = None
            self.last_target = None
            self.error = ""
            self.blocked = None
        return True

    def shutdown(self):
        with self.lock:
            self._shutting_down = True
            self._cancel_ev.set()
            if self.state == "countdown":
                self.state = "idle"
                self._reset_pending()

    def status(self):
        ts = self.now_fn()
        with self.lock:
            rem = max(0, int(round(self.until - ts))) if (self.state == "countdown" and self.until is not None) else None
            elapsed = max(0, int(round(ts - self.started_at))) if (self.state == "resuming" and self.started_at is not None) else None
            return {
                "state": self.state,
                "target": self.target_label,
                "countdown": rem,
                "elapsed": elapsed,
                "steps": self.steps,
                "hops": self.hops,
                "last_saved": self.last_saved,
                "last_event": self.last_event,
                "last_target": self.last_target,
                "error": self.error,
                "blocked": self.blocked,
            }
