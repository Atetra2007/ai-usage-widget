"""本地模型切换的测试：LM Studio 的 REST 接口和 lms 命令都是假的，不碰真实的 LM Studio。

运行：.venv\\Scripts\\python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

from providers import lmctl  # noqa: E402

# `lms ls --json` 的真实输出格式（camelCase，带文件路径）
CLI = [
    {"type": "llm", "modelKey": "qwen3.8-flash-next", "displayName": "Qwen3.8 Flash Next UD", "publisher": "unsloth",
     "path": "unsloth/Qwen3.8-Flash-Next-GGUF/Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00003.gguf",
     "sizeBytes": 90890357824, "paramsString": "512x56B", "quantization": {"name": "Q3_K_XL", "bits": 3}},
    {"type": "embedding", "modelKey": "text-embedding-nomic-embed-text-v1.5", "path": "nomic-ai/x/nomic.gguf", "sizeBytes": 84106624},
    {"type": "llm", "modelKey": "qwen3.8-27b", "displayName": "Qwen3.8 27B UD",
     "path": "unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-Q6_K.gguf", "sizeBytes": 22911284832, "paramsString": "27B",
     "quantization": {"name": "Q6_K", "bits": 6}},
    {"type": "llm", "modelKey": "qwen3.8-27b-uncensored",
     "path": "JonathanColetti/Qwen3.8-27B-Uncensored-GGUF/Qwen3.8-27B-Uncensored-Q6_K.gguf", "sizeBytes": 22430999968,
     "paramsString": "27B", "quantization": {"name": "Q6_K", "bits": 6}},
]


def rest_models(loaded=(), with_path=False):
    """/api/v1/models 的格式（snake_case）；loaded = 已加载的 key。"""
    out = []
    for m in CLI:
        r = {"type": m["type"], "key": m["modelKey"], "display_name": m.get("displayName") or m["modelKey"],
             "size_bytes": m["sizeBytes"], "quantization": m.get("quantization"),
             "loaded_instances": [{"id": m["modelKey"]}] if m["modelKey"] in loaded else []}
        if with_path:
            r["path"] = m["path"]
        out.append(r)
    return {"models": out}


class FakeLM:
    """假的 LM Studio：记下调用顺序，按调用改已加载的模型。"""

    def __init__(self, up=True, loaded=()):
        self.up, self.loaded, self.calls = up, list(loaded), []

    def req(self, method, path, body=None, timeout=5):
        if not self.up:
            raise ConnectionRefusedError()
        self.calls.append((method, path, body))
        if path == "/api/v1/models":
            return rest_models(self.loaded)
        if path == "/api/v1/models/unload":
            self.loaded.remove(body["instance_id"])
            return {}
        if path == "/api/v1/models/load":
            if body["model"] not in [m["modelKey"] for m in CLI]:
                raise lmctl.LMError("http 404 model not found")
            self.loaded.append(body["model"])
            return {"load_time_seconds": 4.2}
        raise AssertionError(path)


def wait_idle(c, t=5):
    end = time.time() + t
    while (c.busy or c._cli_busy) and time.time() < end:
        time.sleep(0.01)
    assert not c.busy and not c._cli_busy


class NamesTest(unittest.TestCase):
    def test_pretty_name(self):
        """和卡片标题一样去掉量化后缀，分片的大模型也去掉 -00001-of-00003。"""
        self.assertEqual(lmctl.pretty_name("unsloth/Qwen3.8-27B-GGUF/Qwen3.8-27B-UD-Q6_K.gguf"), "Qwen3.8-27B")
        self.assertEqual(lmctl.pretty_name("a/Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00003.gguf"), "Qwen3.8-Flash-Next")
        self.assertEqual(lmctl.pretty_name("b\\Qwen3.8-Flash-Next-Uncensored-IQ4_XS-00001-of-00003.gguf"),
                         "Qwen3.8-Flash-Next-Uncensored")
        self.assertEqual(lmctl.pretty_name("Some-Model.gguf"), "Some-Model")

    def test_normalize_both_formats(self):
        cli = lmctl.normalize(CLI)
        self.assertEqual([m["key"] for m in cli], ["qwen3.8-flash-next", "qwen3.8-27b", "qwen3.8-27b-uncensored"])  # 嵌入模型不列
        self.assertEqual(cli[1], {"key": "qwen3.8-27b", "name": "Qwen3.8-27B", "size": 22911284832, "quant": "Q6_K",
                                  "params": "27B", "instances": [], "named": True})
        rest = lmctl.normalize(rest_models(loaded=["qwen3.8-27b"])["models"])
        self.assertEqual(rest[1]["instances"], ["qwen3.8-27b"])
        self.assertFalse(rest[1]["named"])  # REST 没给路径：名字先用显示名
        self.assertEqual(rest[1]["name"], "Qwen3.8 27B UD")


class ControlTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "lmctl.json")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def make(self, lm, cli=CLI):
        c = lmctl.LMControl(base="http://x", lms="lms-fake", state_path=self.path)
        c._req = lm.req
        c._cli_list = MagicMock(return_value=cli)
        return c

    def test_list_from_cli_when_server_down(self):
        """服务没开：展开列表时用 lms ls 读，按名字排好，嵌入模型不在里面。"""
        c = self.make(FakeLM(up=False))
        c.poll()
        self.assertFalse(c.server)
        self.assertTrue(c.refresh_models())
        wait_idle(c)
        b = c.build()
        self.assertEqual([m["name"] for m in b["models"]], ["Qwen3.8-27B", "Qwen3.8-27B-Uncensored", "Qwen3.8-Flash-Next"])
        self.assertEqual(b["state"], "unloaded")
        self.assertFalse(c.refresh_models())  # 一分钟内不再跑

    def test_rest_keeps_file_names_and_remembers_last(self):
        """服务开着：已加载的标出来；REST 没给路径时沿用 lms 读到的名字；在别处加载的也记成「上次」。"""
        c = self.make(FakeLM(loaded=["qwen3.8-27b"]))
        c.poll()  # 第一次：名字还不知道，会去跑一次 lms ls
        wait_idle(c)
        c.poll()
        b = c.build()
        self.assertEqual(b["state"], "loaded")
        self.assertEqual(b["loaded"], ["qwen3.8-27b"])
        self.assertEqual([(m["name"], m["loaded"]) for m in b["models"]],
                         [("Qwen3.8-27B", True), ("Qwen3.8-27B-Uncensored", False), ("Qwen3.8-Flash-Next", False)])
        self.assertEqual(b["last"], "qwen3.8-27b")
        self.assertEqual(c._cli_list.call_count, 1)

    def test_switch_unloads_first(self):
        """换模型：先卸掉已加载的，再只带 key 加载（参数用 LM Studio 里每个模型自己的设置）。"""
        lm = FakeLM(loaded=["qwen3.8-27b"])
        c = self.make(lm)
        c.poll()
        wait_idle(c)
        lm.calls.clear()
        self.assertTrue(c.load("qwen3.8-flash-next"))
        self.assertEqual(c.build()["target"], "qwen3.8-flash-next")
        wait_idle(c)
        posts = [(p, b) for m, p, b in lm.calls if m == "POST"]
        self.assertEqual(posts, [("/api/v1/models/unload", {"instance_id": "qwen3.8-27b"}),
                                 ("/api/v1/models/load", {"model": "qwen3.8-flash-next"})])
        b = c.build()
        self.assertEqual((b["state"], b["loaded"], b["last"], b["last_load"], b["error"]),
                         ("loaded", ["qwen3.8-flash-next"], "qwen3.8-flash-next", 4.2, None))
        self.assertIsNone(b["target"])

    def test_load_without_key_uses_last_and_persists(self):
        """没加载时「加载」= 加载上次的那个；上次的模型和列表存在 lmctl.json 里，重启后还在。"""
        lm = FakeLM(loaded=["qwen3.8-27b-uncensored"])
        c = self.make(lm)
        c.poll()
        wait_idle(c)
        c.unload()
        wait_idle(c)
        self.assertEqual(c.build()["state"], "unloaded")
        c2 = self.make(lm)  # 重启
        b = c2.build()
        self.assertEqual(b["last"], "qwen3.8-27b-uncensored")
        self.assertEqual(len(b["models"]), 3)
        c2.load()
        wait_idle(c2)
        self.assertEqual(lm.loaded, ["qwen3.8-27b-uncensored"])

    def test_load_same_model_is_noop(self):
        lm = FakeLM(loaded=["qwen3.8-27b"])
        c = self.make(lm)
        c.load("qwen3.8-27b")
        wait_idle(c)
        self.assertFalse([1 for m, p, b in lm.calls if m == "POST"])

    def test_unknown_model(self):
        lm = FakeLM()
        c = self.make(lm)
        c.load("gone-model")
        wait_idle(c)
        self.assertEqual(c.build()["error"], "no_model")
        c2 = lmctl.LMControl(base="http://x", lms="lms-fake")  # 没有上次的模型，也没给 key
        self.assertFalse(c2.load())
        self.assertEqual(c2.build()["error"], "no_model")

    def test_same_name_different_quant(self):
        """同一个模型下了两种量化：名字后面补上量化方式。"""
        two = CLI + [{"type": "llm", "modelKey": "qwen3.8-27b@q4_k_m", "path": "u/Qwen3.8-27B-GGUF/Qwen3.8-27B-Q4_K_M.gguf",
                      "sizeBytes": 16e9, "quantization": {"name": "Q4_K_M"}}]
        c = self.make(FakeLM(up=False), cli=two)
        c.refresh_models()
        wait_idle(c)
        names = [m["name"] for m in c.build()["models"]]
        self.assertIn("Qwen3.8-27B (Q6_K)", names)
        self.assertIn("Qwen3.8-27B (Q4_K_M)", names)

    def test_cli_output_with_banner(self):
        """lms 在 JSON 前面多打一行提示也能读。"""
        c = lmctl.LMControl(base="http://x", lms="lms-fake")
        out = MagicMock(stdout=("Waking up LM Studio service...\n" + json.dumps(CLI)).encode())
        with patch.object(lmctl.subprocess, "run", return_value=out):
            self.assertEqual(len(c._cli_list()), 4)
        with patch.object(lmctl.subprocess, "run", side_effect=FileNotFoundError):
            self.assertIsNone(c._cli_list())
        self.assertFalse(c.refresh_models(force=True))  # 没有 lms 就别再试


class MenuTest(unittest.TestCase):
    """右键菜单里的「切换模型」子菜单：Win32 调用全是假的，只看加了哪些菜单项。"""

    def menu(self, lmstate, pick=None):
        import tray
        items, picked, done = [], [], threading.Event()
        u = MagicMock()
        n = iter(range(1000, 2000))
        u.CreatePopupMenu.side_effect = lambda: next(n)
        u.AppendMenuW.side_effect = lambda menu, flags, cid, text: items.append((menu, flags, cid, text))

        def track(*a):
            for menu, flags, cid, text in items:
                if pick and text and text.startswith(pick):
                    return cid
            return 0
        u.TrackPopupMenuEx.side_effect = track
        host = MagicMock()
        host._tray_snapshot.return_value = {"enabled": {"local": True}, "local": {"model": "Qwen3.8-27B-UD-Q6_K"},
                                            "lmctl": lmstate}
        host._tray_lang.return_value = "zh"
        host._tray_display.return_value = "desktop"
        host._tray_menu.side_effect = lambda *a: (picked.append(a), done.set())
        t = tray.Tray(host, lambda *a: None, lambda *a: None)
        with patch.object(tray, "u32", u), patch.object(tray.Tray, "_foreground", return_value=None):
            t._menu(10, 10)
        if pick:
            done.wait(2)
        return items, picked

    def test_switch_submenu(self):
        C = lmctl.LMControl(base="http://x", lms="lms-fake")
        C.models = {m["key"]: {k: m[k] for k in ("key", "name", "size", "quant", "params")} for m in lmctl.normalize(CLI)}
        C.instances = [{"key": "qwen3.8-27b", "id": "qwen3.8-27b"}]
        items, picked = self.menu(C.build(), pick="Qwen3.8-Flash-Next")
        texts = [x[3] for x in items]
        self.assertIn("本地模型 · 已加载 Qwen3.8-27B", texts)
        self.assertIn("切换模型", texts)
        self.assertIn("卸载", texts)
        cur = next(x for x in items if x[3] and x[3].startswith("Qwen3.8-27B\t"))
        self.assertEqual(cur[3], "Qwen3.8-27B\t21G")
        self.assertTrue(cur[1] & 0x0008 and cur[1] & 0x0001)  # 当前的打勾、不能点
        self.assertEqual(picked, [("load", "qwen3.8-flash-next")])

    def test_no_list_yet(self):
        """还没读到列表：给一个「选择模型…」，在卡片里打开列表。"""
        items, picked = self.menu({"state": "unloaded", "models": [], "loaded": []}, pick="选择模型")
        texts = [x[3] for x in items]
        self.assertIn("本地模型 · 模型未加载", texts)
        self.assertNotIn("加载模型", texts)  # 空的子菜单不放
        self.assertNotIn("卸载", texts)
        self.assertEqual(picked, [("models", None)])


if __name__ == "__main__":
    unittest.main()
