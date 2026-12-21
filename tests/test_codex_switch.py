"""切号模块的测试：全部用假令牌和临时目录，不碰真实的 ~/.codex。

运行：.venv\\Scripts\\python -m unittest discover -s tests -v
"""
import base64
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import codex_switch as sw  # noqa: E402
from providers.codex import AUTH_CLAIM, identity, jwt_payload, key_id, parse_workspace_name  # noqa: E402


def jwt(payload):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return enc({"alg": "none"}) + "." + enc(payload) + ".sig"


def auth(email, acct, serial=1):
    """假的 auth.json；serial 模拟 Codex 换新令牌。"""
    claim = {AUTH_CLAIM: {"chatgpt_account_id": acct, "chatgpt_plan_type": "team", "chatgpt_user_id": "u-" + email}}
    return json.dumps({"auth_mode": "chatgpt", "tokens": {
        "id_token": jwt({"email": email, **claim}), "access_token": jwt({"serial": serial, "exp": 4000000000, **claim}),
        "refresh_token": "fake-refresh-%s-%s-%d" % (email, acct, serial), "account_id": acct}}).encode()


A1, A2, B = ("a@x.test", "ws-a1"), ("a@x.test", "ws-a2"), ("b@x.test", "ws-b")


def sid(pair):
    return key_id(identity(json.loads(auth(*pair)))["key"])


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="aiw-switch-")
        self.addCleanup(shutil.rmtree, self.root, True)
        self.home = os.path.join(self.root, "codex")
        os.makedirs(self.home)
        self.auth_path = os.path.join(self.home, "auth.json")
        self.proc_list = []
        self.closed, self.launched = [], []
        self.s = sw.CodexSwitcher(self.home, os.path.join(self.root, "vault"), procs=lambda: list(self.proc_list),
                                  closer=self._close, launcher=lambda: self.launched.append(1))

    def _close(self, pids):
        self.closed.append(list(pids))
        self.proc_list = [p for p in self.proc_list if p[0] not in pids]

    def login(self, pair, serial=1):
        with open(self.auth_path, "wb") as f:
            f.write(auth(*pair, serial))

    def on_disk(self):
        with open(self.auth_path, "rb") as f:
            return f.read()

    def setup_two(self):
        self.login(A1)
        self.s.save_current()
        self.login(B)
        self.s.save_current()


class Dpapi(unittest.TestCase):
    def test_roundtrip(self):
        data = b"secret-token"
        blob = sw.protect(data)
        self.assertNotIn(data, blob)
        self.assertEqual(sw.unprotect(blob), data)

    def test_wrong_blob_rejected(self):
        with self.assertRaises(OSError):
            sw.unprotect(b"not a dpapi blob")


class Classify(unittest.TestCase):
    PKG = "c:\\program files\\windowsapps\\openai.codex_26.1_x64__x\\app\\"

    def test_package_foreign_cockpit(self):
        r = sw.classify([(1, "chatgpt.exe", self.PKG + "chatgpt.exe", 0), (2, "codex.exe", self.PKG + "resources\\codex.exe", 1),
                         (3, "codex.exe", "c:\\npm\\codex.exe", 900), (4, "cockpit-tools.exe", "c:\\x\\cockpit-tools.exe", 0),
                         (5, "codex-windows-sandbox-service.exe", "", 0), (6, "chatgpt.exe", "c:\\other\\chatgpt.exe", 0),
                         (7, "codex.exe", "", 900)])
        self.assertEqual(r["package"], [1, 2])
        self.assertEqual(r["foreign"], [3, 7])   # 读不到路径的 codex 也不能当成没在运行
        self.assertTrue(r["cockpit"])

    def test_desktop_app_server_outside_install_dir(self):
        """真实情况：桌面版的 app-server 和 computer-use 都在 %LOCALAPPDATA%\\OpenAI\\Codex 下，由 ChatGPT.exe 启动。"""
        managed = "c:\\users\\pc\\appdata\\local\\openai\\codex\\"
        r = sw.classify([(1, "chatgpt.exe", self.PKG + "chatgpt.exe", 0),
                         (2, "codex.exe", managed + "bin\\22cf\\codex.exe", 1),
                         (3, "codex-computer-use-swift.exe", managed + "runtimes\\cua\\codex-computer-use-swift.exe", 1),
                         (4, "node.exe", "c:\\users\\pc\\.cache\\codex-runtimes\\node.exe", 1),
                         (5, "extension-host.exe", "c:\\users\\pc\\.codex\\plugins\\extension-host.exe", 800)])
        self.assertEqual(r["package"], [1, 2, 3])
        self.assertEqual(r["foreign"], [])       # 这些都不是用户开的命令行

    def test_leftover_app_server_after_window_closed(self):
        r = sw.classify([(2, "codex.exe", "c:\\users\\pc\\appdata\\local\\openai\\codex\\bin\\22cf\\codex.exe", 1)])
        self.assertEqual(r["package"], [2])      # 窗口关了后台还在：手里有令牌，也要算

    def test_codex_started_inside_the_app_counts_as_app(self):
        r = sw.classify([(1, "chatgpt.exe", self.PKG + "chatgpt.exe", 0), (2, "powershell.exe", "c:\\ps.exe", 1),
                         (3, "codex.exe", "c:\\npm\\codex.exe", 2)])
        self.assertEqual(r["package"], [1, 3])
        self.assertEqual(r["foreign"], [])

    def test_terminal_cli_still_foreign(self):
        r = sw.classify([(1, "chatgpt.exe", self.PKG + "chatgpt.exe", 0), (2, "powershell.exe", "c:\\ps.exe", 800),
                         (3, "codex.exe", "c:\\npm\\codex.exe", 2)])
        self.assertEqual(r["foreign"], [3])      # 用户自己终端里的 CLI 不替他关

    def test_parent_loop_does_not_hang(self):
        r = sw.classify([(3, "codex.exe", "c:\\npm\\codex.exe", 4), (4, "x.exe", "", 3)])
        self.assertEqual(r["foreign"], [3])

    def test_real_process_list_runs(self):
        self.assertTrue(any(p[0] == os.getpid() for p in sw.list_procs()))


class Switching(Base):
    def test_saved_files_are_encrypted(self):
        self.login(A1)
        s = self.s.save_current()
        with open(os.path.join(self.s.dir, s + ".dpapi"), "rb") as f:
            blob = f.read()
        self.assertNotIn(b"fake-refresh", blob)
        self.assertNotIn(b"access_token", blob)
        with open(self.s.meta_path, "rb") as f:
            self.assertNotIn(b"fake-refresh", f.read())

    def test_switch_swaps_and_keeps_rotated_token(self):
        self.setup_two()
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1))
        self.login(A1, serial=2)              # Codex 用着用着换了新令牌
        self.s.switch(sid(B))
        self.assertEqual(self.on_disk(), auth(*B))
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1, 2))  # 切回来拿到的是新令牌，不是旧的
        self.assertEqual(len(self.launched), 3)

    def test_same_account_two_workspaces_are_separate(self):
        self.login(A1)
        self.s.save_current()
        self.login(A2)
        self.s.save_current()
        self.assertEqual(len(self.s.status()["slots"]), 2)
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1))

    def test_running_codex_needs_confirmation(self):
        self.setup_two()
        self.proc_list = [(10, "chatgpt.exe", "c:\\windowsapps\\openai.codex_1\\app\\chatgpt.exe", 0)]
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError) as c:
            self.s.switch(sid(A1))
        self.assertEqual(c.exception.code, "running")
        self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.closed, [])
        self.s.switch(sid(A1), close=True)
        self.assertEqual(self.closed, [[10]])
        self.assertEqual(self.on_disk(), auth(*A1))

    def test_new_child_during_close_is_closed_too(self):
        self.setup_two()
        pkg = "c:\\windowsapps\\openai.codex_1\\app\\chatgpt.exe"
        self.proc_list = [(10, "chatgpt.exe", pkg, 0)]
        rounds = []

        def close(pids):
            rounds.append(list(pids))
            self.proc_list = [(11, "chatgpt.exe", pkg, 0)] if len(rounds) == 1 else []
        self.s.closer = close
        self.s.switch(sid(A1), close=True)
        self.assertEqual(rounds, [[10], [11]])
        self.assertEqual(self.on_disk(), auth(*A1))

    def test_token_rotated_while_closing_is_not_lost(self):
        self.setup_two()
        self.proc_list = [(10, "chatgpt.exe", "c:\\windowsapps\\openai.codex_1\\app\\chatgpt.exe", 0)]

        def close_rotating(pids):
            self.login(B, serial=9)
            self.proc_list = []
        self.s.closer = close_rotating
        self.s.switch(sid(A1), close=True)
        self.s.switch(sid(B))
        self.assertEqual(self.on_disk(), auth(*B, 9))

    def test_blocked_by_cockpit_and_cli(self):
        self.setup_two()
        before = self.on_disk()
        for proc, code in (((1, "cockpit-tools.exe", "c:\\x\\cockpit-tools.exe", 0), "cockpit"),
                           ((2, "codex.exe", "c:\\npm\\codex.exe", 0), "foreign")):
            self.proc_list = [proc]
            with self.assertRaises(sw.SwitchError) as c:
                self.s.switch(sid(A1), close=True)
            self.assertEqual(c.exception.code, code)
            self.assertEqual(self.on_disk(), before)
        self.assertEqual(self.closed, [])

    def test_close_failure_changes_nothing(self):
        self.setup_two()
        self.proc_list = [(10, "chatgpt.exe", "c:\\windowsapps\\openai.codex_1\\app\\chatgpt.exe", 0)]
        self.s.closer = lambda pids: None
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError) as c:
            self.s.switch(sid(A1), close=True)
        self.assertEqual(c.exception.code, "close_failed")
        self.assertEqual(self.on_disk(), before)

    def test_unsaved_login_is_never_overwritten(self):
        self.setup_two()
        self.login(A2)                         # 比如在 Codex 里换了空间，账号和保存的都对不上
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError) as c:
            self.s.switch(sid(A1))
        self.assertEqual(c.exception.code, "unsaved")
        self.assertEqual(self.on_disk(), before)
        self.assertTrue(self.s.status()["unsaved"])

    def test_api_key_login_is_never_overwritten(self):
        self.setup_two()
        with open(self.auth_path, "wb") as f:
            f.write(b'{"auth_mode":"apikey","OPENAI_API_KEY":"fake"}')
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError) as c:
            self.s.switch(sid(A1))
        self.assertEqual(c.exception.code, "auth_unknown")
        self.assertEqual(self.on_disk(), before)

    def test_slot_with_wrong_identity_is_rejected(self):
        self.setup_two()
        shutil.copy(os.path.join(self.s.dir, sid(B) + ".dpapi"), os.path.join(self.s.dir, sid(A1) + ".dpapi"))
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError) as c:
            self.s.switch(sid(A1))
        self.assertEqual(c.exception.code, "slot_unreadable")
        self.assertEqual(self.on_disk(), before)

    def test_corrupt_slot_is_rejected(self):
        self.setup_two()
        with open(os.path.join(self.s.dir, sid(A1) + ".dpapi"), "wb") as f:
            f.write(b"garbage")
        before = self.on_disk()
        with self.assertRaises(sw.SwitchError):
            self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), before)

    def test_add_identity_moves_auth_without_losing_it(self):
        self.login(A1)
        self.s.save_current()
        self.s.begin_login()
        self.assertFalse(os.path.exists(self.auth_path))
        st = self.s.status()
        self.assertTrue(st["no_login"])
        self.login(B)                          # 用户在浏览器里登录了 B
        st = self.s.status()
        self.assertTrue(st["unsaved"])
        self.s.save_current()
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1))

    def test_add_identity_refuses_unsaved_current(self):
        self.login(A1)
        with self.assertRaises(sw.SwitchError) as c:
            self.s.begin_login()
        self.assertEqual(c.exception.code, "unsaved")
        self.assertTrue(os.path.exists(self.auth_path))

    def test_cancel_add_by_switching_back(self):
        self.login(A1)
        self.s.save_current()
        self.s.begin_login()
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1))

    def test_backup_restores_and_is_capped(self):
        self.setup_two()
        for n in range(sw.MAX_BACKUPS + 4):
            self.s.switch(sid(A1) if n % 2 == 0 else sid(B))
        files = os.listdir(self.s.backups)
        self.assertLessEqual(len(files), sw.MAX_BACKUPS)
        with open(os.path.join(self.s.backups, sorted(files)[-1]), "rb") as f:
            self.assertTrue(identity(json.loads(sw.unprotect(f.read()))))

    def test_no_temp_files_left(self):
        self.setup_two()
        self.s.switch(sid(A1))
        self.assertEqual(sorted(os.listdir(self.home)), ["auth.json"])

    def test_status_never_contains_tokens(self):
        self.setup_two()
        text = json.dumps(self.s.status())
        for bad in ("fake-refresh", "access_token", "eyJ"):
            self.assertNotIn(bad, text)

    def test_identities_read_from_vault(self):
        self.setup_two()
        keys = {i["key"] for i in self.s.identities()}
        self.assertEqual(len(keys), 2)

    def test_delete_saved_identity(self):
        self.setup_two()                      # 当前登录的是 B
        self.s.delete(sid(A1))
        self.assertEqual([x["id"] for x in self.s.status()["slots"]], [sid(B)])
        self.assertFalse(os.path.exists(os.path.join(self.s.dir, sid(A1) + ".dpapi")))
        self.assertEqual(self.on_disk(), auth(*B))  # auth.json 不动
        kept = [f for f in os.listdir(self.s.backups) if f.endswith(sid(A1) + "-deleted.dpapi")]
        self.assertEqual(len(kept), 1)        # 删错了还能从备份恢复
        with self.assertRaises(sw.SwitchError) as e:
            self.s.switch(sid(A1))
        self.assertEqual(e.exception.code, "slot_unreadable")

    def test_delete_current_refused(self):
        self.setup_two()
        with self.assertRaises(sw.SwitchError) as e:
            self.s.delete(sid(B))
        self.assertEqual(e.exception.code, "delete_current")
        self.assertEqual(len(self.s.status()["slots"]), 2)

    def test_delete_unknown_refused(self):
        self.setup_two()
        with self.assertRaises(sw.SwitchError):
            self.s.delete("000000000000")

    def test_no_rename_api_left(self):
        self.assertFalse(hasattr(self.s, "rename"))


def owner(pair):
    return sw.owner_id(identity(json.loads(auth(*pair))))


# Codex 自己算作“按账号存”的全局键（真实列表更长，这里够测试用）
ACCOUNT_GLOBALS = sw.PROJECT_KEYS + sw.THREAD_KEYS + ("selected-project", "queued-follow-ups")
SHARED_ATOMS = {"window-layout"}


def codex_start(state, ident):
    """照 Codex 26.11 的 selectRendererOwner 写的：启动时登录的人和 owner 对不上，就换成那个人自己那份。"""
    t, r = state.get(sw.RENDERER_KEY), sw.owner_id(ident)
    if t is None or t["owner"] == r:
        return
    atoms = state.get("electron-persisted-atom-state", {})
    n = dict(t["inactive"])
    if t["owner"] is not None:
        n[t["owner"]] = {"atoms": {k: v for k, v in atoms.items() if k not in SHARED_ATOMS},
                         "globals": {k: state[k] for k in ACCOUNT_GLOBALS if k in state}}
    o = n.pop(r, None)
    state["electron-persisted-atom-state"] = {**(o["atoms"] if o else {}),
                                              **{k: v for k, v in atoms.items() if k in SHARED_ATOMS}}
    for k in ACCOUNT_GLOBALS:
        if o and k in o["globals"]:
            state[k] = o["globals"][k]
        else:
            state.pop(k, None)
    state[sw.RENDERER_KEY] = {"owner": r, "inactive": n}


PROJECTS = {"local-projects": {"p1": {"id": "p1", "name": "研发"}, "p2": {"id": "p2", "name": "qqbot"}},
            "project-order": ["p2", "p1"], "thread-project-assignments": {"t1": {"projectId": "p1"}},
            "projectless-thread-ids": ["t0"], "selected-project": {"type": "local", "projectId": "p1"}}


class CarryProjects(Base):
    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.home, sw.STATE_FILE)
        self.errors = []
        self.s.on_error = lambda: self.errors.append(1)

    def write_state(self, d, bak=True):
        for p in (self.state_path, self.state_path + ".bak") if bak else (self.state_path,):
            with open(p, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, separators=(",", ":"))

    def state(self, suffix=""):
        with open(self.state_path + suffix, encoding="utf-8") as f:
            return json.load(f)

    def base_state(self, cur, extra=None, inactive=None):
        """cur 正在用，现在这份有 extra 里的全局键；inactive 是其他账号收起来的。"""
        return {"electron-main-window-bounds": {"x": 1}, "electron-persisted-atom-state": {"window-layout": 1, "drafts": "a"},
                sw.RENDERER_KEY: {"owner": owner(cur), "inactive": inactive or {}}, **(extra or {})}

    def test_owner_matches_codex_formula(self):
        import hashlib
        self.assertEqual(identity(json.loads(auth(*A1)))["user_id"], "u-a@x.test")
        self.assertEqual(owner(A1), hashlib.sha256(b'["u-a@x.test","ws-a1"]').hexdigest())
        self.assertNotEqual(owner(A1), owner(A2))   # 同一个人的两个空间也算两份
        self.assertIsNone(sw.owner_id({"account_id": "x"}))

    def test_switch_keeps_current_projects(self):
        self.setup_two()                          # 现在是 B
        self.write_state(self.base_state(B, PROJECTS))
        self.s.switch(sid(A1))
        st = self.state()
        self.assertEqual(self.s.carried, "kept")
        self.assertEqual(st[sw.RENDERER_KEY]["owner"], owner(A1))
        self.assertEqual(st["local-projects"], PROJECTS["local-projects"])
        self.assertEqual(self.state(".bak"), st)
        before = self.base_state(B, PROJECTS)
        before[sw.RENDERER_KEY]["owner"] = owner(A1)
        self.assertEqual(st, before)              # 除了 owner 什么都没动
        codex_start(st, identity(json.loads(auth(*A1))))
        self.assertEqual(st["local-projects"], PROJECTS["local-projects"])   # Codex 打开后项目还在
        self.assertEqual(st["electron-persisted-atom-state"]["drafts"], "a")
        self.assertEqual(len(os.listdir(self.s.state_backups)), 1)

    def test_switch_back_and_forth_never_loses_projects(self):
        self.setup_two()
        self.write_state(self.base_state(B, PROJECTS))
        for pair in (A1, B, A1, B):
            self.s.switch(sid(pair))
            st = self.state()
            codex_start(st, identity(json.loads(auth(*pair))))
            st["thread-project-assignments"] = {**st["thread-project-assignments"], "t-" + pair[1]: {"projectId": "p2"}}
            self.write_state(st)                  # 在这个号上又开了个聊天放进 p2
        st = self.state()
        self.assertEqual(st["local-projects"], PROJECTS["local-projects"])
        self.assertEqual(set(st["thread-project-assignments"]), {"t1", "t-ws-a1", "t-ws-b"})

    def test_restores_projects_hidden_by_earlier_switch(self):
        """用户现在的情况：以前切号后 Codex 给了一份空的，项目留在另一个号收起来的那份里。"""
        self.setup_two()                          # 现在是 B，什么项目都没有，只有切过来后新开的聊天 t9
        hidden = {"atoms": {"drafts": "old"}, "globals": dict(PROJECTS)}
        small = {"atoms": {}, "globals": {"queued-follow-ups": {}}}
        self.write_state(self.base_state(B, {"projectless-thread-ids": ["t9"], "thread-workspace-root-hints": {"t9": "d:\\x"}},
                                         {"0" * 64: hidden, owner(A2): small}))
        self.s.switch(sid(A1))
        st = self.state()
        self.assertEqual(self.s.carried, "restored")
        self.assertEqual(st[sw.RENDERER_KEY]["owner"], owner(B))          # 让 Codex 自己换
        self.assertEqual(st[sw.RENDERER_KEY]["inactive"]["0" * 64], hidden)  # 原来那份不动
        codex_start(st, identity(json.loads(auth(*A1))))
        self.assertEqual(st["local-projects"], PROJECTS["local-projects"])
        self.assertEqual(st["thread-project-assignments"], PROJECTS["thread-project-assignments"])
        self.assertEqual(st["projectless-thread-ids"], ["t0", "t9"])      # 新聊天也带上了
        self.assertEqual(st["thread-workspace-root-hints"], {"t9": "d:\\x"})
        self.assertEqual(st["electron-persisted-atom-state"]["window-layout"], 1)
        # B 那份被 Codex 收起来了，再切回 B 也有项目
        self.write_state(st)
        self.s.switch(sid(B))
        self.assertEqual(self.s.carried, "kept")
        st = self.state()
        codex_start(st, identity(json.loads(auth(*B))))
        self.assertEqual(st["local-projects"], PROJECTS["local-projects"])

    def test_restore_picks_the_one_with_most_projects(self):
        self.setup_two()
        one = {"atoms": {}, "globals": {"local-projects": {"p9": {}}, "project-order": ["p9"]}}
        self.write_state(self.base_state(B, {}, {"1" * 64: one, "2" * 64: {"atoms": {}, "globals": dict(PROJECTS)}}))
        self.s.switch(sid(A1))
        self.assertEqual(self.state()[sw.RENDERER_KEY]["inactive"][owner(A1)]["globals"]["local-projects"],
                         PROJECTS["local-projects"])

    def test_target_already_has_the_projects(self):
        self.setup_two()
        d = self.base_state(B, {}, {owner(A1): {"atoms": {}, "globals": dict(PROJECTS)}})
        self.write_state(d)
        self.s.switch(sid(A1))
        self.assertIsNone(self.s.carried)         # Codex 自己就会换回来，不用改
        self.assertEqual(self.state(), d)
        self.assertFalse(os.path.exists(self.s.state_backups))

    def test_nothing_to_do(self):
        self.setup_two()
        cases = [{"electron-main-window-bounds": {"x": 1}, **PROJECTS},          # 旧版 Codex：本来就共用
                 self.base_state(A1, PROJECTS),                                    # 本来就是 A1 的
                 self.base_state(B, {}, {"1" * 64: {"atoms": {}, "globals": {}}})]  # 哪里都没有项目
        for d in cases:
            self.write_state(d)
            with open(self.state_path, "rb") as f:
                before = f.read()
            self.s.switch(sid(A1))
            with open(self.state_path, "rb") as f:
                self.assertEqual(f.read(), before)
            self.assertIsNone(self.s.carried)
            self.login(B)
        self.assertFalse(os.path.exists(self.s.state_backups))

    def test_no_state_file(self):
        self.setup_two()
        self.s.switch(sid(A1))
        self.assertIsNone(self.s.carried)
        self.assertEqual(sorted(os.listdir(self.home)), ["auth.json"])

    def test_broken_state_does_not_block_switch(self):
        self.setup_two()
        with open(self.state_path, "wb") as f:
            f.write(b"{not json")
        self.s.switch(sid(A1))
        self.assertEqual(self.on_disk(), auth(*A1))   # 号照样切了
        self.assertEqual(self.s.carried, "error")
        self.assertEqual(self.errors, [1])
        with open(self.state_path, "rb") as f:
            self.assertEqual(f.read(), b"{not json")
        self.assertEqual(len(self.launched), 1)

    def test_unicode_and_lone_surrogate_survive(self):
        self.setup_two()
        with open(self.state_path, "w", encoding="utf-8") as f:
            f.write('{"%s":{"owner":"%s","inactive":{}},"local-projects":{"p":{"name":"电路（二）\\ud800"}}}'
                    % (sw.RENDERER_KEY, owner(B)))
        self.s.switch(sid(A1))
        self.assertEqual(self.s.carried, "kept")
        self.assertEqual(self.state()["local-projects"]["p"]["name"], "电路（二）\ud800")

    def test_state_backups_are_capped_and_restorable(self):
        self.setup_two()
        self.write_state(self.base_state(B, PROJECTS))
        first = self.state()
        for n in range(sw.MAX_STATE_BACKUPS + 3):
            self.s.switch(sid(A1) if n % 2 == 0 else sid(B))
            st = self.state()
            st["n"] = n                           # Codex 用的时候文件会变，每次备份内容不同
            self.write_state(st)
        files = sorted(os.listdir(self.s.state_backups))
        self.assertLessEqual(len(files), sw.MAX_STATE_BACKUPS)
        with open(os.path.join(self.s.state_backups, files[-1]), encoding="utf-8") as f:
            self.assertIn("local-projects", json.load(f))
        self.assertNotEqual(first, self.state())


class WorkspaceNames(Base):
    def test_parse_list_and_map_formats(self):
        rows = {"accounts": [{"id": "ws", "name": " 研发组 ", "structure": "workspace"},
                             {"id": "me", "name": None, "structure": "personal"}]}
        self.assertEqual(parse_workspace_name(rows, "ws"), "研发组")
        self.assertIsNone(parse_workspace_name(rows, "me"))
        self.assertIsNone(parse_workspace_name(rows, "missing"))
        as_map = {"accounts": {"ws": {"account": {"account_id": "ws", "name": "研发组", "structure": "workspace"}}}}
        self.assertEqual(parse_workspace_name(as_map, "ws"), "研发组")
        for bad in (None, {}, {"accounts": "x"}, {"accounts": [1]}, {"accounts": {"ws": 1}}):
            self.assertIsNone(parse_workspace_name(bad, "ws"))

    def test_personal_name_is_ignored(self):
        rows = {"accounts": [{"id": "me", "name": "Personal", "structure": "personal"}]}
        self.assertIsNone(parse_workspace_name(rows, "me"))

    def labels(self):
        return {s["id"]: s["label"] for s in self.s.status()["slots"]}

    def test_name_replaces_old_label_and_survives_resave(self):
        self.login(A1)
        s = self.s.save_current()
        self.s.fetch_name = lambda ident: "研发组"
        self.s.refresh_names()
        self.assertEqual(self.labels()[s], "研发组")
        self.s.save_current()
        self.assertEqual(self.labels()[s], "研发组")

    def test_failure_keeps_label_and_retries_later(self):
        self.login(A1)
        s = self.s.save_current()
        before = self.labels()[s]
        calls = []

        def boom(ident):
            calls.append(1)
            raise OSError("offline")
        self.s.fetch_name = boom
        self.s.refresh_names()
        self.s.refresh_names()                 # 马上再调不会重复请求
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.labels()[s], before)
        self.s._name_tried[s] -= sw.NAME_RETRY + 1
        self.s.refresh_names()
        self.assertEqual(len(calls), 2)

    def test_success_is_not_requested_again_until_stale(self):
        self.login(A1)
        s = self.s.save_current()
        calls = []
        self.s.fetch_name = lambda ident: calls.append(1) or "研发组"
        self.s.refresh_names()
        self.s._name_tried.clear()
        self.s.refresh_names()
        self.assertEqual(len(calls), 1)
        meta = self.s._meta()
        meta[s]["named"] -= sw.NAME_EVERY + 1
        self.s._save_meta(meta)
        self.s._name_tried.clear()
        self.s.refresh_names()
        self.assertEqual(len(calls), 2)

    def test_same_workspace_name_on_two_accounts_is_told_apart(self):
        self.setup_two()
        self.s.fetch_name = lambda ident: "团队"
        self.s.refresh_names()
        self.assertEqual(sorted(self.labels().values()), ["团队 · a", "团队 · b"])

    def test_no_name_keeps_label(self):
        self.login(A1)
        s = self.s.save_current()
        before = self.labels()[s]
        self.s.fetch_name = lambda ident: None
        self.s.refresh_names()
        self.assertEqual(self.labels()[s], before)


class RefreshTokens(Base):
    """保存着、没在用的身份由小组件换新令牌；正在用的号留给 Codex。全部用假的换令牌函数，不联网。"""

    def setUp(self):
        super().setUp()
        self.calls, self.reply = [], None
        self.s.refresher = self._refresh

    def _refresh(self, tokens):
        self.calls.append(tokens["refresh_token"])
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        # 服务器换给的新令牌：访问令牌带新的到期时间，refresh token 也换新
        p = jwt_payload(tokens["access_token"])
        p["exp"], p["serial"] = 4100000000, p.get("serial", 0) + 100
        return {"access_token": jwt(p), "refresh_token": tokens["refresh_token"] + "-new", "id_token": tokens["id_token"]}

    def save_with_exp(self, pair, exp):
        d = json.loads(auth(*pair))
        p = jwt_payload(d["tokens"]["access_token"])
        p["exp"] = exp
        d["tokens"]["access_token"] = jwt(p)
        with open(self.auth_path, "wb") as f:
            f.write(json.dumps(d).encode())
        self.s.save_current()

    def slot(self, pair):
        return json.loads(self.s._read_slot(sid(pair)).decode())

    def test_force_refreshes_saved_not_current(self):
        self.setup_two()  # 当前是 B
        before = self.on_disk()
        r = self.s.refresh_tokens(force=True)
        self.assertEqual(r, {"refreshed": 1, "failed": 0, "relogin": 0})
        self.assertEqual(len(self.calls), 1)
        self.assertIn(A1[0], self.calls[0])
        d = self.slot(A1)
        self.assertTrue(d["tokens"]["refresh_token"].endswith("-new"))
        self.assertIn("last_refresh", d)
        self.assertEqual(self.on_disk(), before)  # auth.json 不动
        self.assertNotIn("-new", self.slot(B)["tokens"]["refresh_token"])

    def test_auto_only_when_close_to_expiry(self):
        import time
        self.save_with_exp(A1, int(time.time()) + 3 * 86400)   # 还有 3 天：不换
        self.save_with_exp(A2, int(time.time()) + 3600)        # 1 小时后过期：换
        self.login(B)
        self.s.save_current()
        r = self.s.refresh_due()
        self.assertEqual(r["refreshed"], 1)
        self.assertIn("ws-a2", self.calls[0])
        self.assertIsNone(self.s.refresh_due())  # 刚查过：不到 REFRESH_CHECK 不再看
        self.s._refresh_at = 0
        self.assertEqual(self.s.refresh_due()["refreshed"], 0)  # 换过的已经是新令牌了

    def test_skip_held_elsewhere(self):
        self.setup_two()
        r = self.s.refresh_tokens(force=True, skip={sid(A1)})
        self.assertEqual(r["refreshed"], 0)
        self.assertEqual(self.calls, [])

    def test_dead_token_needs_relogin(self):
        self.setup_two()
        self.reply = sw.RefreshDead("refresh_token_reused")
        r = self.s.refresh_tokens(force=True)
        self.assertEqual(r["relogin"], 1)
        st = {x["id"]: x for x in self.s.status()["slots"]}
        self.assertTrue(st[sid(A1)]["relogin"])
        self.assertFalse(st[sid(B)]["relogin"])
        self.assertEqual(self.s.refresh_tokens(force=True)["relogin"], 0)  # 不再拿失效的令牌去试
        self.assertEqual(len(self.calls), 1)
        self.login(A1, serial=2)  # 重新登录后保存：恢复正常
        self.s.save_current()
        self.assertFalse({x["id"]: x for x in self.s.status()["slots"]}[sid(A1)]["relogin"])

    def test_network_error_retries_later(self):
        import time
        self.save_with_exp(A1, int(time.time()) + 60)
        self.login(B)
        self.s.save_current()
        self.reply = OSError("timed out")
        self.assertEqual(self.s.refresh_tokens()["failed"], 1)
        self.assertEqual(self.s.refresh_tokens()["failed"], 0)  # REFRESH_RETRY 内不重试
        self.assertEqual(self.s.refresh_tokens(force=True)["failed"], 1)  # 一键刷新照样试
        self.assertNotIn("-new", self.slot(A1)["tokens"]["refresh_token"])

    def test_bad_reply_not_stored(self):
        self.setup_two()
        before = self.slot(A1)
        self.reply = {"error": "x"}
        self.assertEqual(self.s.refresh_tokens(force=True)["failed"], 1)
        self.reply = {"access_token": jwt({"exp": 4100000000, AUTH_CLAIM: {"chatgpt_account_id": "other"}}),
                      "id_token": jwt({"email": "c@x.test", AUTH_CLAIM: {"chatgpt_account_id": "other"}})}
        self.assertEqual(self.s.refresh_tokens(force=True)["failed"], 1)  # 换回来认不出是这个号：不存
        self.assertEqual(self.slot(A1), before)

    def test_cockpit_running(self):
        self.setup_two()
        self.proc_list = [(1, "cockpit-tools.exe", "c:\\x\\cockpit-tools.exe", 0)]
        self.assertEqual(self.s.refresh_tokens()["refreshed"], 0)
        with self.assertRaises(sw.SwitchError) as c:
            self.s.refresh_tokens(force=True)
        self.assertEqual(c.exception.code, "cockpit")
        self.assertEqual(self.calls, [])

    def test_unknown_current_touches_nothing(self):
        self.setup_two()
        with open(self.auth_path, "wb") as f:
            f.write(b"{half written")
        self.assertEqual(self.s.refresh_tokens(force=True)["refreshed"], 0)
        self.assertEqual(self.calls, [])

    def test_no_login_refreshes_all(self):
        self.setup_two()
        os.remove(self.auth_path)  # 添加身份途中：两个都已保存，都不在用
        self.assertEqual(self.s.refresh_tokens(force=True)["refreshed"], 2)


class RefreshOAuth(unittest.TestCase):
    """换令牌请求：发给 Codex 的地址，失效的 refresh token 报 RefreshDead，其他错误原样抛出。"""

    def run_with(self, fn):
        import urllib.request
        orig = urllib.request.urlopen
        urllib.request.urlopen = fn
        try:
            return sw.refresh_oauth({"refresh_token": "rt", "oauth_provenance": {"client_id": "app_x"}})
        finally:
            urllib.request.urlopen = orig

    def http_error(self, code, body):
        import io
        import urllib.error
        def fn(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, io.BytesIO(body))
        return fn

    def test_request(self):
        import io
        seen = {}
        def fn(req, timeout=None):
            seen["url"], seen["body"], seen["method"] = req.full_url, json.loads(req.data), req.get_method()
            return io.BytesIO(b'{"access_token": "a"}')
        self.assertEqual(self.run_with(fn), {"access_token": "a"})
        self.assertEqual(seen["url"], sw.REFRESH_URL)
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["body"]["client_id"], "app_x")
        self.assertEqual(seen["body"]["grant_type"], "refresh_token")
        self.assertEqual(seen["body"]["refresh_token"], "rt")

    def test_dead_codes(self):
        for code, body in ((401, b'{"error": {"code": "refresh_token_expired"}}'),
                           (400, b'{"error": "invalid_grant"}'),
                           (400, b'{"error": {"code": "refresh_token_reused"}}')):
            with self.assertRaises(sw.RefreshDead):
                self.run_with(self.http_error(code, body))

    def test_other_errors_raise(self):
        import urllib.error
        for code in (400, 429, 500):
            with self.assertRaises(urllib.error.HTTPError):
                self.run_with(self.http_error(code, b'{"error": "rate"}'))


class LaunchCodex(unittest.TestCase):
    """切号后重启 Codex：本机启用 AIProxyGuard 时走专用代理快捷方式，否则走商店原入口。"""

    def run_launch(self, localappdata):
        calls = []
        orig_env = os.environ.get("LOCALAPPDATA")
        orig_popen = sw.subprocess.Popen
        orig_win = sw.IS_WIN
        os.environ["LOCALAPPDATA"] = localappdata
        sw.IS_WIN = True
        sw.subprocess.Popen = lambda cmd, **kw: calls.append((cmd, kw))
        try:
            sw.launch_codex()
        finally:
            sw.subprocess.Popen = orig_popen
            sw.IS_WIN = orig_win
            if orig_env is None:
                os.environ.pop("LOCALAPPDATA", None)
            else:
                os.environ["LOCALAPPDATA"] = orig_env
        return calls

    def test_prefers_aiproxyguard_when_installed(self):
        with tempfile.TemporaryDirectory() as d:
            guard = os.path.join(d, "AIProxyGuard")
            os.makedirs(guard)
            open(os.path.join(guard, "installed"), "w").close()
            lnk = os.path.join(guard, "openai.lnk")
            open(lnk, "w").close()
            calls = self.run_launch(d)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], ["explorer.exe", lnk])

    def test_falls_back_to_store_aumid_when_not_installed(self):
        with tempfile.TemporaryDirectory() as d:
            guard = os.path.join(d, "AIProxyGuard")
            os.makedirs(guard)
            open(os.path.join(guard, "openai.lnk"), "w").close()  # 没有 installed 标记
            calls = self.run_launch(d)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0], ["explorer.exe", "shell:AppsFolder\\" + sw.CODEX_AUMID])


if __name__ == "__main__":
    unittest.main()
