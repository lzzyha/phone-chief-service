# -*- coding: utf-8 -*-
"""server.py - 103 手机主理人服务（ThreadingHTTPServer，端口 8765）。

接口：
  POST /v1/tasks          下单 {"command","customer"} -> {"task_id","status":"queued"}
  GET  /v1/tasks/{id}    轮询 {"task_id","status","command","result","error"}
  GET  /v1/health        服务+手机体检
  GET  /v1/tasks         全部任务列表（调试）

任务队列落盘 tasks.jsonl（追加），结果 results.jsonl（追加），重启不丢任务。
串行执行：worker 线程一次只跑一个任务。
"""

import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

class ChiefServer(ThreadingHTTPServer):
    """allow_reuse_address=False：Windows 上 SO_REUSEADDR 允许多进程绑定同一端口，
    会导致重启时旧实例未死透、新实例静默并存、请求随机分发到旧实例（曾致
    adb 调用随机失败）。禁止复用，第二实例 bind 立即报错退出。"""
    allow_reuse_address = False
    daemon_threads = True

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import adbops
import brain

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
TASKS_FILE = os.path.join(BASE_DIR, "tasks.jsonl")
RESULTS_FILE = os.path.join(BASE_DIR, "results.jsonl")

DEFAULT_CONFIG = {
    "api_key": "",
    "base_url": "https://api.openai.com/v1",
    "model": "gpt-4o-mini",
    "adb_path": "D:/03_Test03_wb/envs/toolchain/android-sdk/platform-tools/adb.exe",
    "serial": "AREMUT5421001023",
    "port": 8765,
    "screenshot_dir": "D:/03_Test03_db/android_scrcpy/103/screenshots",
    "attendpeer_package": "cn.workbuddy.attendpeer",
    "min_alarm_count": 8,
}

QUEUE = []          # task_id list
LOCK = threading.Lock()
TASKS = {}          # task_id -> task dict
RESULTS = {}        # task_id -> result dict
WORKER_RUNNING = False

# 插队调度：长任务（拟人化浏览）执行时在 op 边界让位给短任务；
# 防抖：长任务每 PREEMPT_MIN_INTERVAL 秒最多被插队一次，避免短任务风暴饿死长任务。
PREEMPT_MIN_INTERVAL = 60.0
_last_preempt = 0.0

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception as e:
            print("[config] load failed, use defaults: %s" % e)
    else:
        save_config(cfg)
    if migrate_api_keys(cfg):
        try:
            save_config(cfg)
        except Exception as e:
            print("[config] migrate save failed: %s" % e)
    return cfg

def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

def migrate_api_keys(cfg):
    """迁移：若无 api_keys 且扁平 api_key 非空 → 种子一条。返回 True 表示有变更需保存。"""
    if "api_keys" in cfg:
        return False
    api_key = (cfg.get("api_key") or "").strip()
    cfg["api_keys"] = []
    if api_key:
        cfg["api_keys"] = [{
            "id": uuid.uuid4().hex[:8],
            "label": "初始Key",
            "api_key": cfg["api_key"],
            "base_url": cfg.get("base_url", ""),
            "model": cfg.get("model", ""),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }]
    return True

def mask_api_key(key):
    """api_key 打码：只显示前6位 + ***。"""
    key = (key or "").strip()
    if not key:
        return ""
    return key[:6] + "***"

def tail_log_lines(n):
    """service.log 最后 N 行（默认200，最大1000）。"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        n = 200
    n = max(1, min(n, 1000))
    try:
        with open(os.path.join(BASE_DIR, "service.log"), "r",
                  encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return []
    return [l.rstrip("\r\n") for l in lines[-n:]]

def _append(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

def _log(msg):
    """worker 任务日志：追加写 service.log。worker 单线程串行，直接写即可。"""
    try:
        with open(os.path.join(BASE_DIR, "service.log"), "a",
                  encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass

def _load_jsonl(path, sink):
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if isinstance(obj, dict) and obj.get("task_id"):
                sink[obj["task_id"]] = obj

def persist_tasks():
    """tasks.jsonl 全量重写（队列快照），保证重启可恢复。"""
    tmp = TASKS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for t in TASKS.values():
            f.write(json.dumps(t, ensure_ascii=False) + "\n")
    os.replace(tmp, TASKS_FILE)

def new_task(command, customer, priority="quick"):
    tid = uuid.uuid4().hex[:12]
    task = {
        "task_id": tid,
        "command": command,
        "customer": customer or "anonymous",
        "priority": priority,   # quick=短任务（可插队）/ long=长任务（拟人化浏览）
        "status": "queued",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "done_at": None,
    }
    with LOCK:
        TASKS[tid] = task
        QUEUE.append(tid)
    persist_tasks()
    return task

def write_result(tid, status, result, error):
    rec = {
        "task_id": tid,
        "status": status,
        "result": result,
        "error": error,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    with LOCK:
        RESULTS[tid] = rec
        if tid in TASKS:
            TASKS[tid]["status"] = status
            TASKS[tid]["finished_at"] = rec["finished_at"]
            TASKS[tid]["done_at"] = rec["finished_at"]
    _append(RESULTS_FILE, rec)
    persist_tasks()

# ------------------------------------------------------------- worker

def pick_next_task():
    """取下一个任务：quick 优先（长任务运行中靠插队机制，不在此抢）。"""
    with LOCK:
        for i, t in enumerate(QUEUE):
            if TASKS.get(t, {}).get("priority", "quick") == "quick":
                return QUEUE.pop(i)
        return QUEUE.pop(0) if QUEUE else None

def worker_loop(cfg):
    global WORKER_RUNNING
    WORKER_RUNNING = True
    while True:
        # 热生效：每个任务实时重读 config.json（POST /v1/config 改动无需重启）
        cfg = load_config()
        tid = pick_next_task()
        if tid is None:
            time.sleep(0.4)
            continue
        with LOCK:
            if tid in TASKS:
                TASKS[tid]["status"] = "running"
            persist_tasks()
        run_task(cfg, tid)

def preempt_quick(cfg):
    """长任务 op 边界插队：有 quick 任务在排队且过防抖窗口 ->
    取出来完整执行完，再回到长任务。只在 op 边界调用，绝不打断 op 中途。"""
    global _last_preempt
    now = time.time()
    if now - _last_preempt < PREEMPT_MIN_INTERVAL:
        return
    picked = None
    with LOCK:
        for i, t in enumerate(QUEUE):
            if TASKS.get(t, {}).get("priority", "quick") == "quick":
                picked = QUEUE.pop(i)
                break
    if not picked:
        return
    _last_preempt = now
    _log("[chief] preempting long task with quick task %s" % picked)
    run_task(cfg, picked)

def run_task(cfg, tid):
    with LOCK:
        task = TASKS.get(tid)
    command = task["command"] if task else ""
    customer = (task.get("customer") or "anonymous") if task else "anonymous"
    _log("[task] %s START customer=%s command=%s" % (tid, customer, command))
    try:
        # AI 解析（api_key 为空时兜底直执行 screenshot）
        try:
            plan = brain.parse(command, cfg)
            source = "ai"
        except brain.BrainError:
            if (cfg.get("api_key") or "").strip():
                raise
            plan = brain_fallback(command)
            source = "fallback"
        steps = []
        for op in plan["ops"]:
            _log("[task] %s op=%s" % (tid, (op or {}).get("type")))
            try:
                r = adbops.execute_op(cfg, op, tid)
            except adbops.CircuitBreak as e:
                err = "circuit break: %s" % e
                write_result(tid, "failed", steps, err)
                _log("[task] %s FAILED %s" % (tid, err[:200]))
                return
            except adbops.RefuseOp as e:
                err = "refused: %s" % e
                write_result(tid, "failed", steps, err)
                _log("[task] %s FAILED %s" % (tid, err[:200]))
                return
            except adbops.AdbError as e:
                err = "adb error: %s" % e
                write_result(tid, "failed", steps, err)
                _log("[task] %s FAILED %s" % (tid, err[:200]))
                return
            steps.append({"op": op.get("type"), "result": r})
            # 长任务 op 边界：短任务插队（quick 任务不检查，秒级完成无需插队）
            if task.get("priority") == "long":
                preempt_quick(cfg)
        write_result(tid, "done", steps, None)
        try:
            summary = json.dumps(steps, ensure_ascii=False)
        except Exception:
            summary = str(steps)
        _log("[task] %s DONE %s" % (tid, summary[:120]))
    except Exception as e:
        err = "internal error: %s" % e
        write_result(tid, "failed", None, err)
        _log("[task] %s FAILED %s" % (tid, err[:200]))

def brain_fallback(command):
    """api_key 为空时的兜底：只识别最简单的截图意图，不依赖 AI。"""
    c = (command or "").lower()
    if any(k in c for k in ("截图", "截屏", "屏幕", "screenshot", "截一张")):
        return {"ops": [{"type": "screenshot"}]}
    if any(k in c for k in ("前台", "foreground", "当前应用")):
        return {"ops": [{"type": "get_foreground"}]}
    if any(k in c for k in ("体检", "健康", "checkup")):
        return {"ops": [{"type": "checkup"}]}
    if "spawnprobe" in c:
        return {"ops": [{"type": "spawn_probe"}]}
    return {"ops": [{"type": "checkup"}, {"type": "get_foreground"}]}

# ------------------------------------------------------------- health 缓存
#
# dashboard 每 5 秒轮询 /v1/health，多个并发 health 会触发多个并发
# adb subprocess，Windows 上 adb 并发会死锁/串行堆积导致端点挂死。
# 修复：checkup 结果加 TTL 缓存，TTL 内直接返回缓存，不调 adb。

HEALTH_TTL_S = 30.0        # checkup 正常结果缓存秒数
HEALTH_ERR_TTL_S = 10.0    # checkup 异常结果缓存秒数（防异常风暴反复打 adb）
HEALTH_CACHE = {"ts": 0.0, "phone": None, "err": False}
HEALTH_CACHE_LOCK = threading.Lock()   # 保护 HEALTH_CACHE 读写
HEALTH_REFRESH_LOCK = threading.Lock() # 串行化 checkup 执行，避免并发 adb

def get_health_checkup(cfg):
    """返回 (phone, checkup_cached, cache_age_s)。"""
    now = time.time()
    with HEALTH_CACHE_LOCK:
        ts = HEALTH_CACHE["ts"]
        if ts > 0:
            ttl = HEALTH_ERR_TTL_S if HEALTH_CACHE["err"] else HEALTH_TTL_S
            if now - ts < ttl:
                return HEALTH_CACHE["phone"], True, now - ts
    # 缓存失效/首次：执行 checkup（串行化，多个并发请求只跑一次 adb）
    with HEALTH_REFRESH_LOCK:
        # double-check：等锁期间可能已被其他请求刷新
        now = time.time()
        with HEALTH_CACHE_LOCK:
            ts = HEALTH_CACHE["ts"]
            if ts > 0:
                ttl = HEALTH_ERR_TTL_S if HEALTH_CACHE["err"] else HEALTH_TTL_S
                if now - ts < ttl:
                    return HEALTH_CACHE["phone"], True, now - ts
        try:
            phone = adbops.checkup(cfg)
            err = False
        except Exception as e:
            phone = {"ok": False, "fails": ["checkup exception: %s" % e]}
            err = True
        with HEALTH_CACHE_LOCK:
            HEALTH_CACHE["ts"] = time.time()
            HEALTH_CACHE["phone"] = phone
            HEALTH_CACHE["err"] = err
        return phone, False, 0.0

# ------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[http] %s - %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n > 0 else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _send_html(self, code, body):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # scrcpy 开关：电源键切换实时镜像窗口（进程状态落盘 scrcpy.pid）
    SCRCPY = r"D:/03_Test03_db/android_scrcpy/scrcpy-win64-v5.0.1/scrcpy.exe"
    SCRCPY_PID = os.path.join(BASE_DIR, "scrcpy.pid")

    def _scrcpy_running(self):
        try:
            with open(self.SCRCPY_PID, "r") as f:
                pid = int(f.read().strip())
            import ctypes
            k32 = ctypes.windll.kernel32
            if k32.OpenProcess(0x1000, False, pid) != 0:
                k32.CloseHandle(k32.OpenProcess(0x1000, False, pid))
                return pid
        except Exception:
            pass
        return None

    def _toggle_scrcpy(self):
        pid = self._scrcpy_running()
        if pid:
            try:
                import subprocess
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                              capture_output=True, timeout=10,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                _log("[chief] scrcpy stopped (pid %s)" % pid)
                self._send(200, {"running": False, "pid": pid})
                return
            except Exception as e:
                _log("[chief] scrcpy stop failed: %r" % e)
        try:
            import subprocess
            proc = subprocess.Popen(
                [self.SCRCPY, "-s", self.server.cfg.get("serial", ""),
                 "--stay-awake", "--window-title", "103 Phone scrcpy"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with open(self.SCRCPY_PID, "w") as f:
                f.write(str(proc.pid))
            _log("[chief] scrcpy started (pid %s)" % proc.pid)
            self._send(200, {"running": True, "pid": proc.pid})
        except Exception as e:
            _log("[chief] scrcpy start failed: %r" % e)
            self._send(500, {"error": "scrcpy start failed: %r" % e})

    def do_GET(self):
        path = urlparse(self.path).path
        query = parse_qs(urlparse(self.path).query)
        if path in ("/", "/dashboard"):
            try:
                with open(os.path.join(BASE_DIR, "dashboard.html"), "r",
                          encoding="utf-8") as f:
                    self._send_html(200, f.read())
            except FileNotFoundError:
                self._send(404, {"error": "dashboard.html not found"})
            return
        if path == "/v1/config":
            cfg = load_config()
            raw_key = cfg.get("api_key", "")
            cfg["api_key"] = mask_api_key(raw_key)
            saved_keys = []
            for k in cfg.get("api_keys", []):
                is_active = (
                    (k.get("api_key") or "") == raw_key
                    and (k.get("base_url") or "") == (cfg.get("base_url") or "")
                    and (k.get("model") or "") == (cfg.get("model") or "")
                )
                saved_keys.append({
                    "id": k.get("id", ""),
                    "label": k.get("label", ""),
                    "api_key_masked": mask_api_key(k.get("api_key", "")),
                    "base_url": k.get("base_url", ""),
                    "model": k.get("model", ""),
                    "created_at": k.get("created_at", ""),
                    "is_active": is_active,
                })
            cfg["saved_keys"] = saved_keys
            self._send(200, cfg)
            return
        if path.startswith("/v1/keys/"):
            key_id = path[len("/v1/keys/"):].strip("/")
            cfg = load_config()
            for k in cfg.get("api_keys", []):
                if k.get("id") == key_id:
                    self._send(200, k)
                    return
            self._send(404, {"error": "key not found", "id": key_id})
            return
        if path == "/v1/logs":
            n = query.get("lines", ["200"])[0]
            self._send(200, {"lines": tail_log_lines(n)})
            return
        if path.startswith("/v1/screenshot/"):
            import re as _re
            name = path[len("/v1/screenshot/"):].strip("/")
            cfg = self.server.cfg
            if name == "latest":
                d = cfg.get("screenshot_dir", "")
                png = None
                if os.path.isdir(d):
                    cands = [os.path.join(d, f) for f in os.listdir(d)
                             if f.endswith(".png")]
                    if cands:
                        png = max(cands, key=os.path.getmtime)
                if not png or not os.path.isfile(png):
                    self._send(404, {"error": "no screenshot yet"})
                    return
            else:
                if not _re.fullmatch(r"[a-f0-9]{12}", name or ""):
                    self._send(400, {"error": "bad task_id"})
                    return
                png = os.path.join(cfg.get("screenshot_dir", ""), name + ".png")
                if not os.path.isfile(png):
                    self._send(404, {"error": "screenshot not found", "task_id": name})
                    return
            with open(png, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/v1/health":
            cfg = self.server.cfg
            phone, cached, age = get_health_checkup(cfg)
            self._send(200, {
                "service": "ok",
                "phone_checkup": phone,
                "checkup_cached": cached,
                "cache_age_s": round(age, 2),
                "queue_len": len(QUEUE),
                "tasks_total": len(TASKS),
                "adb_path": cfg["adb_path"],
                "serial": cfg["serial"],
            })
            return
        if path == "/v1/tasks":
            with LOCK:
                tasks = []
                for t in TASKS.values():
                    row = dict(t)
                    res = dict(RESULTS.get(t["task_id"]) or {})
                    row["result"] = res.get("result")
                    row["error"] = res.get("error")
                    row["done_at"] = t.get("done_at") or res.get("finished_at")
                    tasks.append(row)
            self._send(200, {"tasks": tasks})
            return
        if path.startswith("/v1/tasks/"):
            tid = path[len("/v1/tasks/"):].strip("/")
            with LOCK:
                task = dict(TASKS.get(tid) or {})
                res = dict(RESULTS.get(tid) or {})
            if not task:
                self._send(404, {"error": "task not found", "task_id": tid})
                return
            self._send(200, {
                "task_id": tid,
                "status": task.get("status"),
                "command": task.get("command"),
                "customer": task.get("customer"),
                "result": res.get("result"),
                "error": res.get("error"),
            })
            return
        self._send(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/v1/config":
            try:
                body = self._body()
            except Exception as e:
                self._send(400, {"error": "bad json: %s" % e})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            cfg = load_config()
            for k in ("api_key", "base_url", "model"):
                if k in body:
                    v = body[k]
                    cfg[k] = v.strip() if isinstance(v, str) else v
            try:
                save_config(cfg)
            except Exception as e:
                self._send(500, {"error": "save config failed: %s" % e})
                return
            cfg["api_key"] = mask_api_key(cfg.get("api_key", ""))
            self._send(200, cfg)
            return
        # ---- 多 Key 管理 ----
        if path == "/v1/keys":
            try:
                body = self._body()
            except Exception as e:
                self._send(400, {"error": "bad json: %s" % e})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            cfg = load_config()
            entry = {
                "id": uuid.uuid4().hex[:8],
                "label": (body.get("label") or "").strip() or ("Key_" + time.strftime("%Y%m%d")),
                "api_key": (body.get("api_key") or "").strip(),
                "base_url": (body.get("base_url") or "").strip(),
                "model": (body.get("model") or "").strip(),
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            }
            cfg.setdefault("api_keys", []).append(entry)
            try:
                save_config(cfg)
            except Exception as e:
                self._send(500, {"error": "save failed: %s" % e})
                return
            self._send(200, entry)
            return
        if path.startswith("/v1/keys/") and path.endswith("/activate"):
            key_id = path[len("/v1/keys/"):-len("/activate")]
            cfg = load_config()
            for k in cfg.get("api_keys", []):
                if k.get("id") == key_id:
                    cfg["api_key"] = k.get("api_key", "")
                    cfg["base_url"] = k.get("base_url", "")
                    cfg["model"] = k.get("model", "")
                    try:
                        save_config(cfg)
                    except Exception as e:
                        self._send(500, {"error": "save failed: %s" % e})
                        return
                    self._send(200, {"ok": True, "activated": key_id})
                    return
            self._send(404, {"error": "key not found", "id": key_id})
            return
        if path.startswith("/v1/keys/") and path.endswith("/update"):
            key_id = path[len("/v1/keys/"):-len("/update")]
            try:
                body = self._body()
            except Exception as e:
                self._send(400, {"error": "bad json: %s" % e})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "body must be a JSON object"})
                return
            cfg = load_config()
            for k in cfg.get("api_keys", []):
                if k.get("id") == key_id:
                    if "label" in body and body["label"] is not None:
                        k["label"] = str(body["label"]).strip()
                    if "api_key" in body and body["api_key"]:
                        k["api_key"] = str(body["api_key"]).strip()
                    if "base_url" in body and body["base_url"] is not None:
                        k["base_url"] = str(body["base_url"]).strip()
                    if "model" in body and body["model"] is not None:
                        k["model"] = str(body["model"]).strip()
                    try:
                        save_config(cfg)
                    except Exception as e:
                        self._send(500, {"error": "save failed: %s" % e})
                        return
                    self._send(200, k)
                    return
            self._send(404, {"error": "key not found", "id": key_id})
            return
        if path.startswith("/v1/keys/") and path.endswith("/delete"):
            key_id = path[len("/v1/keys/"):-len("/delete")]
            cfg = load_config()
            if not any(k.get("id") == key_id for k in cfg.get("api_keys", [])):
                self._send(404, {"error": "key not found", "id": key_id})
                return
            cfg["api_keys"] = [k for k in cfg.get("api_keys", []) if k.get("id") != key_id]
            try:
                save_config(cfg)
            except Exception as e:
                self._send(500, {"error": "save failed: %s" % e})
                return
            self._send(200, {"ok": True, "deleted": key_id})
            return
        if path == "/v1/tasks/clear":
            with LOCK:
                TASKS.clear()
                RESULTS.clear()
                QUEUE.clear()
            for p in (TASKS_FILE, RESULTS_FILE):
                try:
                    open(p, "w").close()
                except Exception:
                    pass
            _log("[chief] task history cleared via dashboard")
            self._send(200, {"ok": True, "cleared": True})
            return
        if path == "/v1/scrcpy/toggle":
            self._toggle_scrcpy()
            return
        if path != "/v1/tasks":
            self._send(404, {"error": "not found", "path": path})
            return
        try:
            body = self._body()
        except Exception as e:
            self._send(400, {"error": "bad json: %s" % e})
            return
        command = (body.get("command") or "").strip()
        if not command:
            self._send(400, {"error": "field 'command' is required"})
            return
        customer = (body.get("customer") or "anonymous").strip() or "anonymous"
        priority = (body.get("priority") or "quick").strip().lower()
        if priority not in ("quick", "long"):
            self._send(400, {"error": "priority must be 'quick' or 'long'"})
            return
        task = new_task(command, customer, priority)
        self._send(200, {"task_id": task["task_id"], "status": task["status"],
                        "priority": task["priority"]})

def main():
    cfg = load_config()
    port = int(cfg.get("port", 8765))
    _load_jsonl(TASKS_FILE, TASKS)
    _load_jsonl(RESULTS_FILE, RESULTS)
    # 重启恢复：未跑完的 queued 任务重新入队
    with LOCK:
        for tid, t in TASKS.items():
            if t.get("status") == "queued":
                QUEUE.append(tid)
        for tid in list(QUEUE):
            if TASKS.get(tid, {}).get("status") != "queued":
                QUEUE.remove(tid)
    w = threading.Thread(target=worker_loop, args=(cfg,), daemon=True)
    w.start()
    try:
        httpd = ChiefServer(("127.0.0.1", port), Handler)
    except OSError as e:
        _log("[chief] FATAL bind failed: %s" % e)
        raise
    httpd.cfg = cfg
    _log("[chief] phone-chief-service listening on http://127.0.0.1:%d" % port)
    _log("[chief] adb=%s serial=%s" % (cfg["adb_path"], cfg["serial"]))
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        _log("[chief] shutting down")

if __name__ == "__main__":
    main()
