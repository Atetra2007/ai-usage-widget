"""Codex 自动切号、零消耗进度保存与后台 CLI 续跑测试（全部用临时目录与假数据，不碰真实账号或进程）。"""
import base64
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import paths  # noqa: E402
import settings as S  # noqa: E402
from providers import codex as P_codex  # noqa: E402
from providers import codex_auto as ca  # noqa: E402
from providers import codex_switch as sw  # noqa: E402
from providers.common import FileCache, History  # noqa: E402


def _jwt(payload):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(payload) + ".sig"


def _auth(email, acct, serial=1):
    claim = {P_codex.AUTH_CLAIM: {"chatgpt_account_id": acct, "chatgpt_plan_type": "team", "chatgpt_user_id": "u-" + email}}
    return json.dumps({
        "auth_mode": "chatgpt",
        "tokens": {
            "id_token": _jwt({"email": email, **claim}),
            "access_token": _jwt({"serial": serial, "exp": 4100000000, **claim}),
            "refresh_token": f"fake-rt-{acct}-{serial}",
            "account_id": acct,
        },
    }).encode()


def _mk_acc(aid, h5_used=0, wk_used=0, ts=1000.0, h5_reset=5000.0, wk_reset=90000.0, current=False, error=None, anon=False, h5_passed=False, wk_passed=False):
    acc = {
        "id": aid,
        "label": "Team-" + aid,
        "current": current,
        "anon": anon,
        "updated": ts,
        "error": error,
        "five_hour": {"used": h5_used, "resets_at": h5_reset, "mins": 300, "reset_passed": h5_passed} if h5_used is not None else None,
        "weekly": {"used": wk_used, "resets_at": wk_reset, "mins": 10080, "reset_passed": wk_passed} if wk_used is not None else None,
    }
    return acc


def _wait_until(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


class QuotaAndPick(unittest.TestCase):
    def test_exhausted_and_low_checks(self):
        ts = 1000.0
        # 5h 用完
        a_5h = _mk_acc("a", h5_used=100, wk_used=20, ts=ts)
        self.assertIsNotNone(ca.exhausted_key(a_5h, ts))
        self.assertIsNone(ca.is_low(a_5h, ts, pct=5))
        # 周额度用完，即使 5h 剩 80% 也算耗尽
        a_wk = _mk_acc("b", h5_used=20, wk_used=100, ts=ts)
        self.assertIsNotNone(ca.exhausted_key(a_wk, ts))
        self.assertEqual(ca.account_effective_left(a_wk, ts)[0], 0.0)
        # 窗口已过重置时间：按满额算，不触发
        a_reset_flag = _mk_acc("c", h5_used=100, wk_used=10, ts=ts, h5_passed=True)
        self.assertIsNone(ca.exhausted_key(a_reset_flag, ts))
        a_reset_past = _mk_acc("d", h5_used=100, wk_used=10, ts=ts, h5_reset=ts - 1)
        self.assertIsNone(ca.exhausted_key(a_reset_past, ts))
        # 过期快照：不触发
        a_stale = _mk_acc("e", h5_used=100, wk_used=100, ts=ts - 700)
        self.assertIsNone(ca.exhausted_key(a_stale, ts))
        # 5% 低额度预存
        a_low = _mk_acc("f", h5_used=95, wk_used=40, ts=ts)
        self.assertIsNone(ca.exhausted_key(a_low, ts))
        self.assertIsNotNone(ca.is_low(a_low, ts, pct=5))

    def test_pick_next_slot_among_five_teams(self):
        ts = 1000.0
        slots = [
            {"id": "t1", "label": "T1", "relogin": False},
            {"id": "t2", "label": "T2", "relogin": True},      # 需重登：排除
            {"id": "t3", "label": "T3", "relogin": False},     # 令牌过期：排除
            {"id": "t4", "label": "T4", "relogin": False},     # 周=0%：排除
            {"id": "t5", "label": "T5", "relogin": False},     # 可用且综合余量最高
            {"id": "t6", "label": "T6", "relogin": False},     # 可用但余量次之
        ]
        accs = {
            "t1": _mk_acc("t1", h5_used=100, wk_used=10, ts=ts, current=True),
            "t2": _mk_acc("t2", h5_used=0, wk_used=0, ts=ts),
            "t3": _mk_acc("t3", h5_used=0, wk_used=0, ts=ts, error="token_expired"),
            "t4": _mk_acc("t4", h5_used=10, wk_used=100, ts=ts),
            "t5": _mk_acc("t5", h5_used=20, wk_used=30, ts=ts),   # eff=70
            "t6": _mk_acc("t6", h5_used=40, wk_used=50, ts=ts),   # eff=50
        }
        chosen = ca.pick_next_slot(slots, accs, "t1", set(), ts)
        self.assertEqual(chosen["id"], "t5")
        chosen2 = ca.pick_next_slot(slots, accs, "t1", {"t5"}, ts)
        self.assertEqual(chosen2["id"], "t6")
        self.assertIsNone(ca.pick_next_slot(slots, accs, "t1", {"t5", "t6"}, ts))


class ThreadAndSnapshot(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="aiw-auto-t-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.codex_home = os.path.join(self.base, "codex_home")
        self.data_dir = os.path.join(self.base, "data")
        self.project = os.path.join(self.base, "myproj")
        os.makedirs(self.codex_home)
        os.makedirs(self.data_dir)
        os.makedirs(self.project)
        self.rollout = os.path.join(self.codex_home, "sessions", "2026", "12", "27", "rollout-main.jsonl")
        os.makedirs(os.path.dirname(self.rollout), exist_ok=True)
        self.now = time.time()

    def _write_rollout(self, path, tid, cwd, extra_lines=()):
        lines = [
            {"type": "session_meta", "payload": {"id": tid, "cwd": cwd, "source": "cli"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "<environment_context>skip</environment_context>"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "实现自动切号功能 api_key=sk-secret1234567890"}]}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "edit_file", "input": "token=abc123456789 app/main.py"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "已完成第一步，Bearer eyJhbGciOiJub25lIn0.eyJhIjoxfQ.sig 准备测试"}]}},
            {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "quota"}},
        ]
        lines.extend(extra_lines)
        with open(path, "w", encoding="utf-8") as f:
            for obj in lines:
                f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def test_find_active_thread_sqlite_filters_invalid(self):
        # 故意把临时目录放在非系统 temp 下验证 archived 与 attached_thread_parent_id 过滤
        self._write_rollout(self.rollout, "tid-main", self.project)
        sub_rollout = os.path.join(os.path.dirname(self.rollout), "rollout-sub.jsonl")
        self._write_rollout(sub_rollout, "tid-sub", self.project)
        arch_rollout = os.path.join(os.path.dirname(self.rollout), "rollout-arch.jsonl")
        self._write_rollout(arch_rollout, "tid-arch", self.project)
        tmp_cwd = tempfile.mkdtemp(prefix="wb-review-")
        self.addCleanup(shutil.rmtree, tmp_cwd, True)
        tmp_rollout = os.path.join(os.path.dirname(self.rollout), "rollout-tmp.jsonl")
        self._write_rollout(tmp_rollout, "tid-tmp", tmp_cwd)

        db = os.path.join(self.codex_home, "state_5.sqlite")
        con = sqlite3.connect(db)
        con.execute(
            """CREATE TABLE threads(
                id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, title TEXT,
                model TEXT, reasoning_effort TEXT, archived INTEGER,
                attached_thread_parent_id TEXT, source TEXT,
                updated_at INTEGER, updated_at_ms INTEGER)"""
        )
        ms = int(self.now * 1000)
        con.executemany(
            "INSERT INTO threads VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("tid-tmp", tmp_rollout, tmp_cwd, "tmp", "m", "xhigh", 0, None, "cli", int(self.now), ms + 300),
                ("tid-sub", sub_rollout, self.project, "sub", "m", "xhigh", 0, "tid-main", "cli", int(self.now), ms + 200),
                ("tid-arch", arch_rollout, self.project, "arch", "m", "xhigh", 1, None, "cli", int(self.now), ms + 100),
                ("tid-main", self.rollout, self.project, "主任务", "gpt-6.3-astra", "xhigh", 0, None, "vscode", int(self.now), ms),
            ],
        )
        con.commit()
        con.close()

        with patch.object(ca, "_is_temp_dir", side_effect=lambda p: "wb-review-" in p):
            found = ca.find_active_thread(self.codex_home, ts=self.now, active_window=1800)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "tid-main")
        self.assertTrue(found["recent"])
        self.assertEqual(found["title"], "主任务")

    def test_find_active_thread_rollout_fallback(self):
        self._write_rollout(self.rollout, "tid-fb", self.project)
        with patch.object(ca, "_is_temp_dir", return_value=False):
            found = ca.find_active_thread(self.codex_home, ts=self.now, active_window=1800)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "tid-fb")
        self.assertTrue(found["recent"])

    def test_save_progress_snapshot_merges_and_redacts(self):
        # 构造超过 64KB 但小于 256KB 的 rollout，验证中间修复的 tail_lines 读取分支
        pad_lines = [{"type": "event_msg", "payload": {"type": "heartbeat", "pad": "x" * 200}} for _ in range(380)]
        self._write_rollout(self.rollout, "tid-snap", self.project, extra_lines=[])
        with open(self.rollout, "r", encoding="utf-8") as f:
            head = f.readline()
            rest = f.read()
        with open(self.rollout, "w", encoding="utf-8") as f:
            f.write(head)
            for p in pad_lines:
                f.write(json.dumps(p) + "\n")
            f.write(rest)

        with open(os.path.join(self.project, "PROGRESS.md"), "w", encoding="utf-8") as f:
            f.write("- [x] 完成设计\n- [ ] 实现功能\n- [ ] 运行测试\n")

        wb_db = os.path.join(self.base, "resume.sqlite3")
        con = sqlite3.connect(wb_db)
        con.execute(
            "CREATE TABLE tasks(thread TEXT, root TEXT, goal TEXT, done TEXT, todo TEXT, checks TEXT, progress TEXT, stage TEXT, updated REAL)"
        )
        con.execute(
            "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?)",
            ("tid-snap", self.project, "自动切号", "改完配置", "跑单元测试", "不改真实账号", "1/3", "阶段", self.now),
        )
        con.commit()
        con.close()

        # 初始化 git 仓库验证 status/diff 采集
        git_ok = False
        if shutil.which("git"):
            r = subprocess.run(["git", "init"], cwd=self.project, capture_output=True)
            git_ok = (r.returncode == 0)

        before_proj = set(os.listdir(self.project))
        thread = {"id": "tid-snap", "rollout_path": self.rollout, "cwd": self.project, "title": "自动切号任务"}
        snap = ca.save_progress_snapshot(thread, self.data_dir, wb_db_path=wb_db, ts=self.now, reason="switch")
        self.assertIsNotNone(snap)
        self.assertTrue(os.path.isfile(snap["json_path"]))
        self.assertTrue(os.path.isfile(snap["md_path"]))
        # 不污染项目目录
        self.assertEqual(set(os.listdir(self.project)), before_proj)
        md = Path(snap["md_path"]).read_text(encoding="utf-8")
        self.assertIn("WB-10 断点", md)
        self.assertIn("跑单元测试", md)
        self.assertIn("PROGRESS.md (1/3)", md)
        self.assertIn("实现功能", md)
        self.assertIn("已完成第一步", md)
        self.assertIn("turn_aborted", md)
        if git_ok:
            self.assertIn("Git 工作树", md)
        # 密钥必须被脱敏
        self.assertNotIn("sk-secret1234567890", md)
        self.assertNotIn("abc123456789", md)
        self.assertNotIn("eyJhbGciOiJub25lIn0", md)
        prompt = ca.build_resume_prompt(snap)
        self.assertLessEqual(len(prompt), ca.MAX_PROMPT_CHARS)
        self.assertIn("不要重新扫描整个仓库", prompt)

    def test_handoff_pruning(self):
        self._write_rollout(self.rollout, "tid-p", self.project)
        for i in range(ca.MAX_HANDOFFS + 4):
            t = {"id": f"tid-{i:02d}", "rollout_path": self.rollout, "cwd": self.project, "title": f"t{i}"}
            snap = ca.save_progress_snapshot(t, self.data_dir, wb_db_path="", ts=self.now + i)
            os.utime(snap["json_path"], (self.now + i, self.now + i))
        hdir = os.path.join(self.data_dir, "codex_handoffs")
        jsons = [f for f in os.listdir(hdir) if f.endswith(".json")]
        self.assertEqual(len(jsons), ca.MAX_HANDOFFS)


class CliHelpers(unittest.TestCase):
    def test_find_cli_prefers_aiproxyguard(self):
        with tempfile.TemporaryDirectory() as d:
            guard = os.path.join(d, "AIProxyGuard")
            pydir = os.path.join(d, "Programs", "Python", "Python311")
            os.makedirs(guard)
            os.makedirs(pydir)
            open(os.path.join(guard, "installed"), "w").close()
            route = os.path.join(guard, "openai_route.py")
            py = os.path.join(pydir, "python.exe")
            open(route, "w").close()
            open(py, "w").close()
            self.assertEqual(ca.find_codex_cli(localappdata=d, appx_finder=lambda: None), [py, route])

    def test_detect_running_codex_exe(self):
        with tempfile.TemporaryDirectory() as d:
            managed_old = os.path.join(d, "appdata", "local", "openai", "codex", "bin", "old", "codex.exe")
            managed_new = os.path.join(d, "appdata", "local", "openai", "codex", "bin", "new", "codex.exe")
            pkg_exe = os.path.join(d, "windowsapps", "openai.codex_1", "app", "resources", "codex.exe")
            foreign_exe = os.path.join(d, "npm", "codex.exe")
            svc_exe = os.path.join(d, "windowsapps", "openai.codex_1", "codex-windows-sandbox-service.exe")
            for p in (managed_old, managed_new, pkg_exe, foreign_exe, svc_exe):
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w").close()
            os.utime(managed_old, (1000, 1000))
            os.utime(managed_new, (2000, 2000))
            procs = [
                (1, "codex.exe", foreign_exe, 100),
                (2, "codex-windows-sandbox-service.exe", svc_exe, 1),
                (3, "codex.exe", pkg_exe, 1),
                (4, "codex.exe", managed_old, 1),
                (5, "codex.exe", managed_new, 1),
                (6, "codex.exe", os.path.join(d, "appdata", "local", "openai", "codex", "missing.exe"), 1),
            ]
            self.assertEqual(ca.detect_running_codex_exe(procs), managed_new)
            self.assertEqual(ca.detect_running_codex_exe(procs[:3]), pkg_exe)
            self.assertIsNone(ca.detect_running_codex_exe(procs[:2]))

    def test_find_cli_priority_and_desktop_bin(self):
        with tempfile.TemporaryDirectory() as d:
            home = os.path.join(d, "codex_home")
            os.makedirs(home)
            run_exe = os.path.join(d, "running", "codex.exe")
            bin_old = os.path.join(d, "OpenAI", "Codex", "bin", "hash1", "codex.exe")
            bin_new = os.path.join(d, "OpenAI", "Codex", "bin", "hash2", "codex.exe")
            cfg_exe = os.path.join(d, "cfg", "codex.exe")
            appx_exe = os.path.join(d, "appx", "codex.exe")
            path_exe = os.path.join(d, "onpath", "codex.exe")
            for p in (run_exe, bin_old, bin_new, cfg_exe, appx_exe, path_exe):
                os.makedirs(os.path.dirname(p), exist_ok=True)
                open(p, "w").close()
            os.utime(bin_old, (1000, 1000))
            os.utime(bin_new, (2000, 2000))
            with open(os.path.join(home, "config.toml"), "w", encoding="utf-8") as f:
                f.write(f"CODEX_CLI_PATH = '{cfg_exe}'\n")
            with patch.object(ca.shutil, "which", return_value=path_exe):
                # running_exe > desktop bin
                self.assertEqual(ca.find_codex_cli(home, localappdata=d, running_exe=run_exe, appx_finder=lambda: appx_exe), [run_exe])
                # desktop bin（多个 hash 目录取最新）> config.toml
                self.assertEqual(ca.find_codex_cli(home, localappdata=d, appx_finder=lambda: appx_exe), [bin_new])
                # 移除 desktop bin 后回退 config.toml
                os.remove(bin_old)
                os.remove(bin_new)
                self.assertEqual(ca.find_codex_cli(home, localappdata=d, appx_finder=lambda: appx_exe), [cfg_exe])
                # 移除 config.toml 后回退 appx_finder
                os.remove(os.path.join(home, "config.toml"))
                self.assertEqual(ca.find_codex_cli(home, localappdata=d, appx_finder=lambda: appx_exe), [appx_exe])
                # 无 appx 时回退 PATH
                self.assertEqual(ca.find_codex_cli(home, localappdata=d, appx_finder=lambda: None), [path_exe])

    def test_run_cli_resume_parses_events_and_strips_api_keys(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "fake_cli.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write(
                    "import json, os, sys\n"
                    "prompt = sys.stdin.read()\n"
                    "assert 'OPENAI_API_KEY' not in os.environ\n"
                    "assert 'CODEX_API_KEY' not in os.environ\n"
                    "assert prompt.strip()\n"
                    "print(json.dumps({'type': 'item.completed', 'item': {'type': 'msg'}}), flush=True)\n"
                    "print(json.dumps({'type': 'item.completed', 'item': {'type': 'tool'}}), flush=True)\n"
                    "print(json.dumps({'type': 'turn.completed'}), flush=True)\n"
                )
            steps = []
            with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test", "CODEX_API_KEY": "sk-test2"}):
                res = ca.run_cli_resume([sys.executable, script], d, "tid-1", "continue", threading.Event(), on_step=steps.append)
            self.assertEqual(res["exit_code"], 0)
            self.assertTrue(res["completed"])
            self.assertFalse(res["rate_limited"])
            self.assertEqual(res["steps"], 2)
            self.assertEqual(steps, [1, 2])

    def test_build_resume_args_no_sandbox_conflict_and_fallbacks(self):
        a_default = ca.build_resume_args(["codex.exe"], r"D:\proj", "tid-1")
        self.assertIn("--approve-for-me", a_default)
        self.assertNotIn("--sandbox", a_default)
        self.assertEqual(a_default[-3:], ["resume", "tid-1", "-"])

        a_full = ca.build_resume_args(["codex.exe"], r"D:\proj", "tid-1", approval_flag="--full-auto")
        self.assertIn("--full-auto", a_full)
        self.assertNotIn("--approve-for-me", a_full)
        self.assertNotIn("--sandbox", a_full)

        a_sb = ca.build_resume_args(["codex.exe"], r"D:\proj", "tid-1", approval_flag="--sandbox")
        self.assertIn("--sandbox", a_sb)
        self.assertIn("workspace-write", a_sb)
        self.assertNotIn("--approve-for-me", a_sb)

    def test_run_cli_resume_extracts_clap_error_and_falls_back_for_older_cli(self):
        with tempfile.TemporaryDirectory() as d:
            # 场景 1：旧版 CLI 不认识 --approve-for-me，自动回退 --full-auto 成功
            fallback_cli = os.path.join(d, "fallback_cli.py")
            with open(fallback_cli, "w", encoding="utf-8") as f:
                f.write(
                    "import json, sys\n"
                    "args = sys.argv[1:]\n"
                    "if '--approve-for-me' in args:\n"
                    "    sys.stderr.write(\"error: unexpected argument '--approve-for-me' found\\n\\nUsage: codex exec [OPTIONS]\\n\\nFor more information, try '--help'.\\n\")\n"
                    "    sys.exit(2)\n"
                    "assert '--full-auto' in args\n"
                    "assert '--sandbox' not in args\n"
                    "sys.stdin.read()\n"
                    "print(json.dumps({'type': 'turn.completed'}), flush=True)\n"
                )
            res_ok = ca.run_cli_resume([sys.executable, fallback_cli], d, "tid-1", "continue", threading.Event())
            self.assertEqual(res_ok["exit_code"], 0)
            self.assertTrue(res_ok["completed"])
            self.assertEqual(res_ok["error"], "")

            # 场景 2：始终报非 flag 回退的 Clap 错误时，应提取真实 error 行而非尾注
            err_cli = os.path.join(d, "err_cli.py")
            with open(err_cli, "w", encoding="utf-8") as f:
                f.write(
                    "import sys\n"
                    "sys.stderr.write(\"error: bad session\\n\\nUsage: codex exec [OPTIONS]\\n\\nFor more information, try '--help'.\\n\")\n"
                    "sys.exit(2)\n"
                )
            res_err = ca.run_cli_resume([sys.executable, err_cli], d, "tid-1", "continue", threading.Event())
            self.assertEqual(res_err["exit_code"], 2)
            self.assertFalse(res_err["completed"])
            self.assertEqual(res_err["error"], "error: bad session")


class AutoStateMachine(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="aiw-auto-sm-")
        self.addCleanup(shutil.rmtree, self.base, True)
        self.data_dir = os.path.join(self.base, "data")
        self.codex_home = os.path.join(self.base, "codex")
        self.project = os.path.join(self.base, "proj")
        os.makedirs(self.data_dir)
        os.makedirs(self.codex_home)
        os.makedirs(self.project)
        self.clock = 1000.0
        self.opts = {
            "switch_on": True,
            "auto_switch": True,
            "auto_continue": True,
            "save_pct": 5,
            "countdown": 8,
            "cooldown": 60,
            "max_hops": 0,
        }
        self.sw_state = {
            "enabled": True,
            "running": True,
            "foreign": False,
            "cockpit": False,
            "unsaved": False,
            "auth_unknown": False,
            "no_login": False,
            "slots": [
                {"id": "t1", "label": "T1", "current": True, "relogin": False},
                {"id": "t2", "label": "T2", "current": False, "relogin": False},
                {"id": "t3", "label": "T3", "current": False, "relogin": False},
            ],
        }
        self.accounts = [
            _mk_acc("t1", h5_used=100, wk_used=20, ts=self.clock, current=True),
            _mk_acc("t2", h5_used=10, wk_used=20, ts=self.clock),
            _mk_acc("t3", h5_used=30, wk_used=40, ts=self.clock),
        ]
        self.thread = {"id": "tid-abc", "rollout_path": "", "cwd": self.project, "title": "长任务", "recent": True, "last_ts": self.clock}
        self.switch_calls = []
        self.launches = 0
        self.saved = []
        self.notes = []
        self.runner_calls = []
        self.runner_fn = lambda *a, **kw: {"exit_code": 0, "completed": True, "rate_limited": False, "steps": 3, "error": "", "cancelled": False}
        self.poll_fn = lambda: None

        self.switcher = SimpleNamespace(
            status=lambda: json.loads(json.dumps(self.sw_state)),
            switch=self._do_switch,
            launcher=self._do_launch,
        )
        self.auto = ca.CodexAutoSwitcher(
            self.switcher,
            self.codex_home,
            self.data_dir,
            get_codex_state=lambda: {"accounts": list(self.accounts)},
            get_opts=lambda: dict(self.opts),
            poll_now=lambda: self.poll_fn(),
            kick=lambda: None,
            notify=lambda ev, tgt="", det="": self.notes.append((ev, tgt, det)),
            now_fn=lambda: self.clock,
            thread_finder=lambda *a: self.thread,
            saver=self._do_save,
            cli_finder=lambda *a: ["fake-codex"],
            runner=self._do_run,
        )

    def _do_switch(self, sid, close=False, launch=True):
        self.switch_calls.append((sid, close, launch))
        for s in self.sw_state["slots"]:
            s["current"] = (s["id"] == sid)
        for a in self.accounts:
            a["current"] = (a["id"] == sid)

    def _do_launch(self):
        self.launches += 1

    def _do_save(self, thread, data_dir, ts=None, reason="auto"):
        self.saved.append((thread["id"], reason))
        return {"saved_at": ts or self.clock, "summary_text": "摘要", "thread_id": thread["id"], "cwd": thread["cwd"]}

    def _do_run(self, cli_prefix, cwd, tid, prompt, cancel_ev, on_step=None):
        self.runner_calls.append((cli_prefix, cwd, tid, prompt))
        if on_step:
            on_step(2)
        return self.runner_fn(cli_prefix, cwd, tid, prompt, cancel_ev, on_step)

    def test_disabled_and_blockers_and_idle_guard(self):
        self.opts["auto_switch"] = False
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "idle")

        self.opts["auto_switch"] = True
        self.opts["switch_on"] = False
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "idle")

        self.opts["switch_on"] = True
        for b in ("cockpit", "foreign", "unsaved"):
            self.sw_state[b] = True
            self.auto.tick()
            self.assertEqual(self.auto.status()["blocked"], b)
            self.assertEqual(self.auto.status()["state"], "idle")
            self.sw_state[b] = False

        # 未运行且无近期活跃会话时不误切
        self.sw_state["running"] = False
        self.thread["recent"] = False
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "idle")

    def test_pre_save_dedupe_at_5_percent(self):
        self.accounts[0] = _mk_acc("t1", h5_used=95, wk_used=10, ts=self.clock, current=True)
        self.auto.tick()
        self.assertEqual(self.saved, [("tid-abc", "pre_save")])
        self.auto.tick()
        self.assertEqual(len(self.saved), 1)
        self.clock += ca.PRE_SAVE_DEDUPE + 1
        self.accounts[0]["updated"] = self.clock
        self.auto.tick()
        self.assertEqual(len(self.saved), 2)

    def test_countdown_cancel_and_reset_reactivation(self):
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "countdown")
        self.assertEqual(self.auto.status()["target"], "T2")
        self.assertTrue(self.auto.cancel_countdown())
        self.assertEqual(self.auto.status()["state"], "idle")
        # 同一窗口不再重触发
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "idle")
        # 换到新重置窗口后重新触发
        self.accounts[0] = _mk_acc("t1", h5_used=100, wk_used=20, ts=self.clock, h5_reset=25000.0, current=True)
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "countdown")

    def test_auto_continue_false_switches_and_relaunches_without_cli(self):
        self.opts["auto_continue"] = False
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "countdown")
        self.auto.switch_now()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(self.switch_calls, [("t2", True, True)])
        self.assertEqual(self.runner_calls, [])
        self.assertEqual(self.auto.status()["last_event"], "switched")
        self.assertEqual(self.saved, [("tid-abc", "switch")])

    def test_auto_continue_true_full_cycle(self):
        self.auto.tick()
        self.clock += 9
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(self.switch_calls, [("t2", True, False)])
        self.assertEqual(len(self.runner_calls), 1)
        self.assertEqual(self.runner_calls[0][2], "tid-abc")
        self.assertEqual(self.launches, 1)
        self.assertEqual(self.auto.status()["last_event"], "completed")
        st_json = json.dumps(self.auto.status())
        self.assertNotIn("token", st_json.lower())
        self.assertNotIn("@", st_json)

    def test_chain_hops_on_rate_limit(self):
        seen = []

        def run_fn(cli_prefix, cwd, tid, prompt, cancel_ev, on_step):
            seen.append(len(seen) + 1)
            if len(seen) == 1:
                return {"exit_code": 1, "completed": False, "rate_limited": True, "steps": 1, "error": "429", "cancelled": False}
            return {"exit_code": 0, "completed": True, "rate_limited": False, "steps": 2, "error": "", "cancelled": False}

        self.runner_fn = run_fn
        self.opts["countdown"] = 0
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(self.switch_calls, [("t2", True, False), ("t3", True, False)])
        self.assertEqual(self.launches, 1)
        self.assertEqual(self.auto.status()["last_event"], "completed")
        self.assertEqual(self.auto.status()["last_target"], "T3")

    def test_all_exhausted_and_max_hops(self):
        self.accounts[1] = _mk_acc("t2", h5_used=100, wk_used=0, ts=self.clock)
        self.accounts[2] = _mk_acc("t3", h5_used=0, wk_used=100, ts=self.clock)
        self.auto.tick()
        self.assertEqual(self.auto.status()["state"], "exhausted")
        self.assertEqual(self.switch_calls, [])
        # 再 tick 不重复发通知
        self.auto.tick()
        self.assertEqual(sum(1 for n in self.notes if n[0] == "exhausted"), 1)
        # 恢复后再测试 max_hops=1
        self.auto.dismiss()
        self.accounts[1] = _mk_acc("t2", h5_used=0, wk_used=0, ts=self.clock)
        self.accounts[2] = _mk_acc("t3", h5_used=0, wk_used=0, ts=self.clock)
        self.opts["countdown"] = 0
        self.opts["max_hops"] = 1
        self.runner_fn = lambda *a: {"exit_code": 1, "completed": False, "rate_limited": True, "steps": 1, "error": "usage limit", "cancelled": False}
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "exhausted"))
        self.assertEqual(len(self.switch_calls), 1)
        self.assertEqual(self.launches, 1)

    def test_stop_resuming_relaunches_desktop(self):
        started = threading.Event()

        def run_block(cli_prefix, cwd, tid, prompt, cancel_ev, on_step):
            started.set()
            cancel_ev.wait(5)
            return {"exit_code": 1, "completed": False, "rate_limited": False, "steps": 1, "error": "", "cancelled": cancel_ev.is_set()}

        self.runner_fn = run_block
        self.opts["countdown"] = 0
        self.auto.tick()
        self.assertTrue(started.wait(2))
        self.assertTrue(self.auto.is_busy())
        self.assertTrue(self.auto.stop_resuming())
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(self.auto.status()["last_event"], "stopped")
        self.assertEqual(self.launches, 1)

    def test_error_exit_does_not_loop(self):
        self.opts["countdown"] = 0
        self.runner_fn = lambda *a: {"exit_code": 2, "completed": False, "rate_limited": False, "steps": 0, "error": "boom", "cancelled": False}
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(self.auto.status()["last_event"], "error")
        self.assertEqual(self.launches, 1)
        self.assertIn("boom", self.auto.status()["error"])

    def test_error_exit_code_2_skips_poll_and_exit_1_polls_target_only(self):
        poll_calls = []
        self.auto.poll_now = lambda keys=None: poll_calls.append(keys)
        self.opts["countdown"] = 0

        # exit 2：参数错误不触发多余的 poll_now
        self.runner_fn = lambda *a: {"exit_code": 2, "completed": False, "rate_limited": False, "steps": 0, "error": "error: bad arg", "cancelled": False}
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(poll_calls, [None])  # 仅 _execute_cycle 开始时的无参 poll_now

        # exit 1：失败复核只查当前目标号 [target_id]
        poll_calls.clear()
        self.clock += 61
        self.accounts[0] = _mk_acc("t1", h5_used=100, wk_used=20, ts=self.clock, current=True)
        self.accounts[1] = _mk_acc("t2", h5_used=10, wk_used=20, ts=self.clock)
        self.accounts[2] = _mk_acc("t3", h5_used=30, wk_used=40, ts=self.clock)
        self._do_switch("t1")
        self.auto.dismiss()
        self.runner_fn = lambda *a: {"exit_code": 1, "completed": False, "rate_limited": False, "steps": 0, "error": "boom", "cancelled": False}
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(poll_calls, [None, ["t2"]])

    def test_auto_captures_running_codex_before_closing(self):
        managed = os.path.join(self.base, "appdata", "local", "openai", "codex", "bin", "h1", "codex.exe")
        os.makedirs(os.path.dirname(managed), exist_ok=True)
        open(managed, "w").close()
        live_procs = [(123, "codex.exe", managed, 1)]
        seen_running = []

        def fake_switch(sid, close=False, launch=True):
            live_procs.clear()  # 模拟关窗后进程消失
            self._do_switch(sid, close=close, launch=launch)

        self.switcher.procs = lambda: list(live_procs)
        self.switcher.switch = fake_switch
        self.auto.cli_finder = lambda codex_home, running_exe=None: (seen_running.append(running_exe), [running_exe])[1]
        self.opts["countdown"] = 0
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        self.assertEqual(seen_running, [managed])
        self.assertEqual(self.runner_calls[0][0], [managed])

    def test_single_slot_sets_need_more_slots(self):
        self.sw_state["slots"] = [{"id": "t1", "label": "T1", "current": True, "relogin": False}]
        self.accounts = [_mk_acc("t1", h5_used=100, wk_used=10, ts=self.clock, current=True)]
        self.auto.tick()
        st = self.auto.status()
        self.assertEqual(st["state"], "idle")
        self.assertEqual(st["blocked"], "need_more_slots")
        self.assertEqual(sum(1 for n in self.notes if n[0] == "exhausted"), 0)

    def test_dynamic_hops_scales_past_five_accounts_without_bouncing(self):
        # 8 个已保存账号：t1 耗尽，t2..t7 续跑限流，t8 成功；max_hops=0 自动放行 7 跳且不回跳 t1
        ids = [f"t{i}" for i in range(1, 9)]
        self.sw_state["slots"] = [{"id": sid, "label": sid.upper(), "current": (sid == "t1"), "relogin": False} for sid in ids]
        self.accounts = [
            _mk_acc(sid, h5_used=(100 if sid == "t1" else 10), wk_used=(10 if sid == "t1" else 10), ts=self.clock, current=(sid == "t1"))
            for sid in ids
        ]
        # 模拟续跑中途 t1 窗口刚好恢复额度，验证 failed_ids 仍阻止回跳到起始号 t1
        seen = []

        def run_fn(cli_prefix, cwd, tid, prompt, cancel_ev, on_step):
            seen.append(len(seen) + 1)
            if len(seen) == 1:
                self.accounts[0]["five_hour"]["used"] = 0
            if len(seen) < 7:
                return {"exit_code": 1, "completed": False, "rate_limited": True, "steps": 1, "error": "429", "cancelled": False}
            return {"exit_code": 0, "completed": True, "rate_limited": False, "steps": 2, "error": "", "cancelled": False}

        self.runner_fn = run_fn
        self.opts["countdown"] = 0
        self.opts["max_hops"] = 0
        self.auto.tick()
        self.assertTrue(_wait_until(lambda: self.auto.status()["state"] == "idle"))
        switched_ids = [c[0] for c in self.switch_calls]
        self.assertEqual(len(switched_ids), 7)
        self.assertEqual(len(set(switched_ids)), 7)
        self.assertNotIn("t1", switched_ids)
        self.assertEqual(self.auto.status()["last_event"], "completed")
        self.assertEqual(self.launches, 1)


class Integration(unittest.TestCase):
    def test_switch_launch_false_skips_launcher(self):
        root = tempfile.mkdtemp(prefix="aiw-sw-ln-")
        self.addCleanup(shutil.rmtree, root, True)
        home = os.path.join(root, "codex")
        os.makedirs(home)
        auth_path = os.path.join(home, "auth.json")
        launched = []
        s = sw.CodexSwitcher(home, os.path.join(root, "vault"), procs=lambda: [], closer=lambda p: None, launcher=lambda: launched.append(1))
        with open(auth_path, "wb") as f:
            f.write(_auth("a@x.test", "ws-1"))
        s.save_current()
        with open(auth_path, "wb") as f:
            f.write(_auth("b@x.test", "ws-2"))
        sid_b = s.save_current()
        with open(auth_path, "wb") as f:
            f.write(_auth("a@x.test", "ws-1"))
        s.switch(sid_b, launch=False)
        self.assertEqual(launched, [])
        self.assertEqual(Path(auth_path).read_bytes(), _auth("b@x.test", "ws-2"))

    def test_collector_urgent_exhaust_and_poll_now(self):
        root = tempfile.mkdtemp(prefix="aiw-col-ex-")
        self.addCleanup(shutil.rmtree, root, True)
        c = P_codex.CodexCollector(os.path.join(root, "sessions"), FileCache(os.path.join(root, "c.json")), History(os.path.join(root, "h.json")), root, lambda: {"live": True})
        ident = P_codex.identity(json.loads(_auth("a@x.test", "ws-1").decode()))
        c.current = ident
        k = ident["key"]
        c.store.acc(k, ident)
        c.store.observe(k, 100)
        c.next_poll[k] = time.time() + 180
        c.api_at[k] = 50
        w = {"five_hour": {"used": 100.0, "resets_at": time.time() + 3600, "mins": 300}}
        c._assign_one([time.time(), w, "team", 100], time.time(), {"fp": 0, "login": 0, "anon": 0, "skip": 0})
        self.assertEqual(c.next_poll[k], 0)
        c.next_poll[k] = time.time() + 180
        with patch.object(c, "poll") as m_poll:
            c.poll_now([P_codex.key_id(k)])
            self.assertEqual(c.next_poll[k], 0)
            m_poll.assert_called_once_with(only={P_codex.key_id(k)})

    def test_poll_now_with_keys_only_queries_requested_account(self):
        root = tempfile.mkdtemp(prefix="aiw-col-only-")
        self.addCleanup(shutil.rmtree, root, True)
        c = P_codex.CodexCollector(os.path.join(root, "sessions"), FileCache(os.path.join(root, "c.json")), History(os.path.join(root, "h.json")), root, lambda: {"live": True})
        id_a = P_codex.identity(json.loads(_auth("a@x.test", "ws-a").decode()))
        id_b = P_codex.identity(json.loads(_auth("b@x.test", "ws-b").decode()))
        c.current = id_a
        c.found = {id_a["key"]: id_a, id_b["key"]: id_b}
        c.found_at = time.time()
        c._found_cfg = (True, ())
        c.kick()  # 模拟切号后所有账号的 next_poll 都被清空
        queried = []

        def fake_fetch(ident):
            queried.append(ident["account_id"])
            return {"plan_type": "team", "rate_limit": {"primary_window": {"used_percent": 10, "window_duration_mins": 300, "resets_at": time.time() + 3600}}}

        with patch.object(P_codex, "fetch_usage", side_effect=fake_fetch):
            c.poll_now([P_codex.key_id(id_a["key"])])
        self.assertEqual(queried, ["ws-a"])

    def test_manual_switch_blocked_when_auto_busy_and_settings_clamp(self):
        root = tempfile.mkdtemp(prefix="aiw-api-ex-")
        self.addCleanup(shutil.rmtree, root, True)
        st = S.Settings(root)
        st.update({"codex_switch": True, "codex_auto_switch": True, "codex_auto_continue": False})
        self.assertTrue(st.get("codex_auto_switch"))
        self.assertFalse(st.get("codex_auto_continue"))
        st.update({"codex_auto_save_pct": 99, "codex_auto_countdown": -5, "codex_auto_cooldown": 1, "codex_auto_max_hops": 999}, editable_only=False)
        self.assertEqual(st.get("codex_auto_save_pct"), 30)
        self.assertEqual(st.get("codex_auto_countdown"), 0)
        self.assertEqual(st.get("codex_auto_cooldown"), 10)
        self.assertEqual(st.get("codex_auto_max_hops"), 100)
        st.update({"codex_auto_max_hops": -3}, editable_only=False)
        self.assertEqual(st.get("codex_auto_max_hops"), 0)

        with patch.object(paths, "data_dir", return_value=root):
            main_mod = importlib.import_module("main")
        fake_auto = SimpleNamespace(is_busy=lambda: True, cancel_countdown=lambda: False)
        fake_engine = SimpleNamespace(codex_auto=fake_auto)
        with patch.object(main_mod, "SETTINGS", st), patch.object(main_mod, "ENGINE", fake_engine):
            r = main_mod.Api()._switch_call(lambda: None)
        self.assertEqual(r, {"ok": False, "error": "auto_busy"})


if __name__ == "__main__":
    unittest.main()
