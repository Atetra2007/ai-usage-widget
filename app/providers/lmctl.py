"""本地模型的手动加载 / 卸载 / 切换（LM Studio v1 REST API，http://127.0.0.1:1234）。

- 模型列表：服务开着时读 /api/v1/models；没开时用 `lms ls --json`（服务关着也能列出硬盘上的模型）。
  只列聊天模型（LLM），嵌入模型不列也不动。列表记在数据目录的 lmctl.json 里，启动时先用它，
  这样不用为了列模型去叫醒 LM Studio；只有服务已经开着、或者用户自己展开列表时才跑 `lms ls`。
- 加载选中的模型前先卸载已加载的（防止两个大模型同时在内存里溢出）。
  不另外指定上下文长度等参数，用 LM Studio 里给每个模型保存的加载设置。
- 卸载 = 卸载全部已加载的 LLM。
- 1234 端口连不上时先 `lms server start` 再重试。
加载请求会一直挂到模型加载完成（90GB 约一分钟），所以放后台线程，界面显示“加载中”。
"""
import json
import os
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter

from .common import NO_WINDOW

LOAD_TIMEOUT = 900      # 秒：首次从硬盘读 90GB 可能比一分钟久
CLI_EVERY = 60          # 秒：`lms ls` 最多这么久跑一次
LMS_HOME = os.path.join(os.path.expanduser("~"), ".lmstudio")

RE_SHARD = re.compile(r"-\d{5}-of-\d{5}$", re.I)
RE_QUANT = re.compile(r"-(UD-)?(I?Q\d.*|F16|BF16|MXFP4.*)$", re.I)  # 和卡片标题（prettyModel）同一套规则


def pretty_name(path):
    """文件名去掉扩展名、分片和量化后缀：.../Qwen3.8-27B-UD-Q6_K.gguf → Qwen3.8-27B。"""
    s = re.split(r"[\\/]", path or "")[-1]
    s = re.sub(r"\.gguf$", "", s, flags=re.I)
    s = RE_SHARD.sub("", s)
    return RE_QUANT.sub("", s) or s


def _get(m, *keys):
    for k in keys:
        v = m.get(k)
        if v not in (None, ""):
            return v
    return None


def normalize(raw):
    """REST（snake_case）和 `lms ls --json`（camelCase）两种格式统一成
    [{key, name, size, quant, params, instances, named}]；named = 名字是从文件名来的。"""
    out = []
    for m in raw or []:
        if not isinstance(m, dict) or (m.get("type") or "llm") != "llm":
            continue
        key = _get(m, "key", "modelKey", "model_key", "id")
        if not key:
            continue
        q = m.get("quantization")
        quant = q.get("name") if isinstance(q, dict) else q
        path = _get(m, "path", "indexedModelIdentifier", "indexed_model_identifier")
        inst = []
        for li in m.get("loaded_instances") or []:
            iid = (li.get("id") or li.get("instance_id") or li.get("identifier")) if isinstance(li, dict) else li
            if iid:
                inst.append(iid)
        try:
            size = int(_get(m, "size_bytes", "sizeBytes") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({"key": key, "name": pretty_name(path) if path else (_get(m, "display_name", "displayName") or key),
                    "size": size, "quant": str(quant or ""), "params": str(_get(m, "params_string", "paramsString") or ""),
                    "instances": inst, "named": bool(path)})
    return out


def _port():
    try:
        with open(os.path.join(LMS_HOME, ".internal", "http-server-config.json"), "r", encoding="utf-8") as f:
            return int(json.load(f).get("port") or 1234)
    except Exception:
        return 1234


def _lms_exe():
    p = os.path.join(LMS_HOME, "bin", "lms.exe")
    return p if os.path.exists(p) else "lms"


class LMError(Exception):
    pass


class LMControl:
    def __init__(self, base=None, lms=None, state_path=None):
        self.base = base or f"http://127.0.0.1:{_port()}"
        self.lms = lms or _lms_exe()
        self.state_path = state_path
        self.lock = threading.Lock()
        self._mlock = threading.Lock()  # 列表会被轮询线程和 `lms ls` 线程同时改
        self.busy = None          # None / "loading" / "unloading"
        self.busy_since = None
        self.target = None        # 正在加载的模型 key
        self.server = False       # REST 接口是否可达
        self.instances = []       # [{"key", "id"}] 当前已加载的 LLM 实例
        self.models = {}          # key -> {key, name, size, quant, params}
        self.last = None          # 上次加载的模型：没加载时「加载」按钮加载它
        self.error = None
        self.last_load = None     # 上次加载耗时（秒）
        self._cli_at = 0
        self._cli_busy = False
        self._cli_ok = True       # 找不到 lms 就别再试了
        self._saved = None
        self._load_state()

    # ---------------------------------------------------------- 记下来的列表和上次的模型
    def _load_state(self):
        if not self.state_path:
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                d = json.load(f)
            self.last = d.get("last") or None
            self.models = {m["key"]: m for m in d.get("models") or [] if isinstance(m, dict) and m.get("key")}
        except Exception:
            pass
        self._saved = self._state_json()

    def _state_json(self):
        with self._mlock:
            return json.dumps({"last": self.last, "models": sorted(self.models.values(), key=lambda m: m["key"])},
                              ensure_ascii=False, indent=1)

    def _save_state(self):
        if not self.state_path:
            return
        s = self._state_json()
        if s == self._saved:
            return
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(s)
            os.replace(tmp, self.state_path)
            self._saved = s
        except OSError:
            pass

    def _set_last(self, key):
        if key and key != self.last:
            self.last = key
            self._save_state()

    def _merge(self, models):
        """用一份完整的列表替换现在的；REST 没给文件路径时沿用之前从文件名来的名字。
        返回 REST 里有、但还不知道文件名的模型（要跑一次 `lms ls` 补名字）。"""
        unnamed = False
        with self._mlock:
            new = {}
            for m in models:
                old = self.models.get(m["key"]) or {}
                e = {k: m[k] for k in ("key", "name", "size", "quant", "params")}
                if not m["named"]:
                    if old.get("name"):
                        e["name"] = old["name"]
                    else:
                        unnamed = True
                new[m["key"]] = e
            changed = new != self.models
            self.models = new
        if changed:
            self._save_state()
        return unnamed

    # ---------------------------------------------------------- HTTP
    def _req(self, method, path, body=None, timeout=5):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.base + path, data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            try:
                msg = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                msg = ""
            if e.code in (401, 403):
                raise LMError("auth")
            raise LMError(f"http {e.code} {msg}".strip())
        return json.loads(raw) if raw.strip() else {}

    def _models(self):
        d = self._req("GET", "/api/v1/models", timeout=4)
        if isinstance(d, list):
            return d
        return d.get("models") or d.get("data") or []

    def _scan(self):
        models = normalize(self._models())
        inst = [{"key": m["key"], "id": i} for m in models for i in m["instances"]]
        self.server, self.instances = True, inst
        if self._merge(models):
            self.refresh_models()  # 服务开着，LM Studio 本来就醒着；最多一分钟一次
        if inst and not self.busy:
            self._set_last(inst[0]["key"])  # 在 LM Studio / Bionic 里加载的也算
        return inst

    # ---------------------------------------------------------- `lms ls --json`：服务没开也能列模型
    def _cli_list(self):
        try:
            r = subprocess.run([self.lms, "ls", "--json"], creationflags=NO_WINDOW, capture_output=True, timeout=30)
        except FileNotFoundError:
            self._cli_ok = False
            return None
        except subprocess.TimeoutExpired:
            return None
        out = r.stdout.decode("utf-8", errors="replace").strip()
        if not out:
            return None
        try:
            d = json.loads(out)
        except ValueError:
            i = out.find("[")  # 前面可能有一行提示
            try:
                d = json.loads(out[i:]) if i >= 0 else None
            except ValueError:
                d = None
        return d if isinstance(d, list) else None

    def refresh_models(self, force=False):
        """后台跑一次 `lms ls --json` 更新列表。force：不管上次是什么时候跑的。"""
        if not self._cli_ok or self._cli_busy or (not force and time.time() - self._cli_at < CLI_EVERY):
            return False
        self._cli_busy, self._cli_at = True, time.time()

        def work():
            try:
                d = self._cli_list()
                if d is not None:
                    self._merge(normalize(d))
            except Exception:
                pass
            finally:
                self._cli_busy = False
        threading.Thread(target=work, daemon=True).start()
        return True

    # ---------------------------------------------------------- 状态轮询（采集线程调用）
    def poll(self):
        if self.busy:          # 加载请求挂着时 LM Studio 可能很忙，别打扰
            return
        try:
            self._scan()
        except LMError:
            self.server = True
        except Exception:
            self.server, self.instances = False, []

    # ---------------------------------------------------------- 服务器
    def _ensure_server(self):
        try:
            return self._scan()
        except LMError:
            raise
        except Exception:
            pass
        try:
            subprocess.run([self.lms, "server", "start"], creationflags=NO_WINDOW,
                           capture_output=True, timeout=60)
        except FileNotFoundError:
            raise LMError("no_lms")
        except subprocess.TimeoutExpired:
            pass
        t0 = time.time()
        while time.time() - t0 < 45:
            try:
                return self._scan()
            except LMError:
                raise
            except Exception:
                time.sleep(1)
        raise LMError("server_down")

    def _unload_all(self, inst):
        for i in inst:
            try:
                self._req("POST", "/api/v1/models/unload", {"instance_id": i["id"]}, timeout=60)
            except LMError as e:
                if "404" not in str(e):  # 已经被别处卸载了就算了
                    raise

    # ---------------------------------------------------------- 动作（界面调用）
    def _run(self, kind, fn, target=None):
        with self.lock:
            if self.busy:
                return False
            self.busy, self.busy_since, self.target, self.error = kind, time.time(), target, None

        def work():
            try:
                fn()
            except LMError as e:
                self.error = str(e)
            except Exception as e:  # noqa
                self.error = f"{type(e).__name__}: {e}"[:160]
            finally:
                try:
                    self._scan()
                except Exception:
                    self.server, self.instances = False, []
                self.busy, self.target = None, None
        threading.Thread(target=work, daemon=True).start()
        return True

    def load(self, key=None):
        """加载 key（不给就加载上次的那个），先卸掉已加载的。"""
        key = key or self.last
        if not key:
            self.error = "no_model"
            return False

        def fn():
            inst = self._ensure_server()
            if [i["key"] for i in inst] == [key]:
                return  # 已经是它了
            self._unload_all(inst)
            t0 = time.time()
            try:
                r = self._req("POST", "/api/v1/models/load", {"model": key}, timeout=LOAD_TIMEOUT)
            except LMError as e:
                if str(e).startswith("http 404"):
                    raise LMError("no_model")
                raise
            self.last_load = round(float(r.get("load_time_seconds") or (time.time() - t0)), 1)
            self._set_last(key)
        return self._run("loading", fn, key)

    def unload(self):
        def fn():
            try:
                inst = self._scan()
            except LMError:
                raise
            except Exception:
                return  # 服务器没开 = 本来就没有加载
            self._unload_all(inst)
        return self._run("unloading", fn)

    def build(self):
        inst = self.instances
        loaded = [i["key"] for i in inst]
        with self._mlock:
            models = sorted(self.models.values(), key=lambda m: m["name"].lower())
        n = Counter(m["name"] for m in models)
        out = [{**m, "name": m["name"] + (f" ({m['quant']})" if n[m["name"]] > 1 and m["quant"] else ""),  # 同一个模型的不同量化
                "loaded": m["key"] in loaded} for m in models]
        for k in loaded:  # 已加载、但列表还没刷新到的
            if k not in self.models:
                out.append({"key": k, "name": pretty_name(k), "size": 0, "quant": "", "params": "", "loaded": True})
        state = self.busy or ("loaded" if loaded else "unloaded")
        return {"state": state, "server": self.server, "key": self.target or (loaded[0] if loaded else None),
                "target": self.target, "last": self.last, "loaded": loaded, "models": out, "listing": self._cli_busy,
                "elapsed": round(time.time() - self.busy_since) if self.busy and self.busy_since else None,
                "last_load": self.last_load, "error": self.error}
