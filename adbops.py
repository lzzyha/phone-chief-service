# -*- coding: utf-8 -*-
"""adbops.py - 103 手机主理人服务：具体 adb 操作执行层。

纪律内建：
- 小红书（com.xingin.xhs）自动化默认拒绝；
- AttendPeer 禁 force-stop / clear data（黑名单拦截）；
- 启动 App 只用 resolve-activity + am start -n，禁 monkey；
- 二进制传输一律 base64 中转；
- 每步校验 mCurrentFocus，丢失即熔断；
- 熔断：锁屏/密码锁/前台异常/AttendPeer stopped=true -> 停止并写 failed 回执。
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time

BRIDGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adb_bridge.py")

# 服务进程老化后 spawn 子进程会成片死亡（实测：启动后数分钟内 spawn
# 由正常退化为全灭，前台短命进程不受影响）。连续失败超阈值 -> 自退，
# 由启动器（startup_launcher.vbs 循环）拉起全新进程自愈。
_spawn_fail_streak = 0
SPAWN_FAIL_EXIT_THRESHOLD = 10

# ---------------------------------------------------------------- 基础工具

class AdbError(Exception):
    """adb 操作失败。"""

class CircuitBreak(AdbError):
    """熔断：锁屏/密码锁/前台异常/AttendPeer 停止。"""

class RefuseOp(AdbError):
    """铁律拒绝：黑名单操作。"""

def _adb_cmd(cfg, args):
    adb = cfg["adb_path"]
    serial = cfg.get("serial", "")
    cmd = [adb]
    if serial:
        cmd += ["-s", serial]
    return cmd + args

def _adb_log(args, rc, err, elapsed):
    """逐调用诊断日志：定位 adb 在服务进程内的失败模式。"""
    try:
        with open(r"D:/03_Test03_db/android_scrcpy/103/chief/service/adb_calls.log", "a",
                  encoding="utf-8") as f:
            f.write("[adb] %-42s rc=%d %.2fs err=%r\n"
                    % (" ".join(args), rc, elapsed, err[:200]))
    except Exception:
        pass

def _note_spawn_result(ok):
    """spawn 成败计数：连续失败达阈值 -> 自退，由启动器拉起新进程自愈。"""
    global _spawn_fail_streak
    if ok:
        _spawn_fail_streak = 0
        return
    _spawn_fail_streak += 1
    if _spawn_fail_streak >= SPAWN_FAIL_EXIT_THRESHOLD:
        try:
            with open(r"D:/03_Test03_db/android_scrcpy/103/chief/service/service.log",
                      "a", encoding="utf-8") as f:
                f.write("[chief] spawn degraded (%d consecutive failures) -> self-restart\n"
                        % _spawn_fail_streak)
        except Exception:
            pass
        os._exit(42)

def _run(cfg, args, timeout=30, binary=False, retries=3):
    """执行 adb 调用（经 adb_bridge 短命桥进程）。

    背景：服务进程 spawn 子进程（adb.exe 或桥）呈间歇性秒死（子进程 0.01s
    退出、无任何输出，与 adb rc=5 同签名；同参数短命进程内 spawn 均正常）。
    桥接 + 密重试：服务 spawn pythonw adb_bridge.py（单次调用即退），
    由桥 spawn adb.exe；失败退避 0.5/1/2/3s 再试，最多 retries 次。
    """
    payload = json.dumps({
        "adb": cfg["adb_path"],
        "serial": cfg.get("serial", ""),
        "args": args,
        "timeout": timeout,
        "binary": binary,
    }).encode("utf-8")
    last_err = ""
    global _spawn_fail_streak
    for attempt in range(retries + 1):
        t0 = time.time()
        try:
            proc = subprocess.run(
                [sys.executable, BRIDGE],
                input=payload,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout + 45,
            )
        except subprocess.TimeoutExpired:
            last_err = "adb bridge timeout: %s" % " ".join(args)
            _note_spawn_result(False)
        except OSError as e:
            last_err = "adb bridge spawn failed: %r" % e
            _note_spawn_result(False)
        else:
            try:
                resp = json.loads(proc.stdout.decode("utf-8", "replace"))
            except Exception as e:
                resp = {"rc": -4,
                        "err": "bridge bad response: %r | bridge stderr: %s" % (
                            e,
                            proc.stderr.decode("utf-8", "replace").strip()[:300])}
            err = (resp.get("err") or "").strip()
            if resp.get("rc") != 0:
                _adb_log(args, resp.get("rc"), err, time.time() - t0)
                _note_spawn_result(False)
            if resp.get("rc") == 0:
                _note_spawn_result(True)
                out = base64.b64decode(resp.get("out_b64") or "")
                return out if binary else out.decode("utf-8", "replace")
            last_err = "adb rc=%s: %s" % (resp.get("rc"), err[:300])
        if attempt < retries:
            time.sleep((0.5, 1.0, 2.0, 3.0, 5.0, 8.0)[min(attempt, 5)])
    raise AdbError(last_err)

def _shell(cfg, cmd, timeout=30):
    """adb shell <cmd>，返回文本。"""
    return _run(cfg, ["shell", cmd], timeout=timeout)

def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%S")

# ---------------------------------------------------------------- 前台/熔断

def get_foreground(cfg):
    """dumpsys window grep mCurrentFocus，返回前台组件或 None（null 视为无前台）。"""
    try:
        out = _shell(cfg, "dumpsys window | grep mCurrentFocus")
    except AdbError:
        return None
    m = re.search(r"mCurrentFocus=([^\s{]+)", out)
    if not m or m.group(1) == "null":
        return None
    return m.group(1)

def _screen_asleep(cfg):
    try:
        power = _shell(cfg, "dumpsys power | grep mWakefulness=")
        return "Asleep" in power
    except AdbError:
        return False

def _is_locked(cfg):
    """锁屏/密码锁判定：mCurrentFocus 含 keyguard，或 asleep 且 keyguard 显示。"""
    focus = get_foreground(cfg) or ""
    if "keyguard" in focus.lower():
        return True
    if _screen_asleep(cfg):
        try:
            locks = _shell(cfg, "dumpsys window policy | grep mShowingLockscreen=")
        except AdbError:
            locks = ""
        if "mShowingLockscreen=true" in locks:
            return True
    return False

def check_circuit(cfg, context=""):
    """每步校验：锁屏/前台丢失 -> CircuitBreak（屏幕熄灭时 null 属正常）。"""
    if _is_locked(cfg):
        raise CircuitBreak("locked screen / keyguard (%s)" % context)
    focus = get_foreground(cfg)
    if focus is None:
        if _screen_asleep(cfg):
            return "(screen asleep)"
        raise CircuitBreak("mCurrentFocus lost (%s)" % context)
    return focus

# ---------------------------------------------------------------- 体检

def checkup(cfg):
    """操作前体检：连接 / AttendPeer 版本 / 闹钟数 / mCurrentFocus / 进程。"""
    result = {"ok": False, "items": {}, "fails": []}

    # 1) 连接（失败时自愈：disconnect -> connect 重试一次）
    ok_conn = False
    state = ""
    detail = ""
    try:
        state = _run(cfg, ["get-state"], timeout=10).strip()
        ok_conn = (state == "device")
    except AdbError as e:
        state = str(e)
    if not ok_conn:
        # 自愈：adb 连接瞬时断开/超时 -> disconnect 再 connect，等 2 秒重检一次
        try:
            _run(cfg, ["disconnect"], timeout=15)
            _run(cfg, ["connect", cfg.get("serial", "")], timeout=20)
            time.sleep(2)
            state = _run(cfg, ["get-state"], timeout=10).strip()
            ok_conn = (state == "device")
        except AdbError as e:
            state = "%s（已尝试重连失败）" % state
            detail = "已尝试重连失败"
    conn_item = {"value": state, "ok": ok_conn}
    if detail:
        conn_item["detail"] = detail
    result["items"]["connection"] = conn_item
    if not ok_conn:
        result["fails"].append("connection")

    # 2) AttendPeer 版本
    pkg = cfg.get("attendpeer_package", "cn.workbuddy.attendpeer")
    try:
        out = _shell(cfg, "dumpsys package %s" % pkg)
        m = re.search(r"versionName=([^\s]+)", out)
        ver = m.group(1) if m else None
        ok_ver = bool(ver)
        result["items"]["attendpeer_version"] = {"value": ver or "not found", "ok": ok_ver}
    except AdbError as e:
        ver = None
        result["items"]["attendpeer_version"] = {"value": str(e), "ok": False}
    if not result["items"]["attendpeer_version"]["ok"]:
        result["fails"].append("attendpeer_version")

    # 3) 闹钟数（attendpeer/.AlarmReceiver 计数，预期 >= min_alarm_count）
    min_alarms = int(cfg.get("min_alarm_count", 8))
    try:
        out = _shell(cfg, "dumpsys alarm")
        n = out.count("attendpeer/.AlarmReceiver")
        ok_alarm = n >= min_alarms
        result["items"]["alarms"] = {"value": "%d (expect >=%d)" % (n, min_alarms), "ok": ok_alarm}
    except AdbError as e:
        n = 0
        result["items"]["alarms"] = {"value": str(e), "ok": False}
    if not result["items"]["alarms"]["ok"]:
        result["fails"].append("alarms")

    # 4) mCurrentFocus（屏幕熄灭时 null 属正常）
    focus = get_foreground(cfg)
    focus_ok = focus is not None or _screen_asleep(cfg)
    result["items"]["mCurrentFocus"] = {"value": focus or "(null)", "ok": focus_ok}

    # 5) AttendPeer 进程（stopped=true 视为停止）
    stopped = False
    try:
        out = _shell(cfg, "dumpsys activity services %s" % pkg)
        stopped = bool(re.search(r"\bstopped=true\b", out))
    except AdbError:
        stopped = True
    ok_proc = not stopped
    result["items"]["attendpeer_process"] = {"value": "stopped" if stopped else "running", "ok": ok_proc}
    if stopped:
        result["fails"].append("attendpeer_stopped")

    result["ok"] = not result["fails"]
    return result

# ---------------------------------------------------------------- 截图（base64 中转）

def screenshot(cfg, task_id):
    """截屏：先唤醒休眠屏幕（否则截到黑图）-> exec-out screencap -> 落盘 PNG。

    重试：_run 内置瞬态重试（rc=5/超时退避再试，最多 retries 次）。
    不再 kill-server：daemon 为共享资源，杀掉会连累其它 adb 客户端。
    """
    out_dir = cfg.get("screenshot_dir", "D:/03_Test03_db/android_scrcpy/103/screenshots")
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "%s.png" % task_id)

    # 唤醒休眠屏幕：休眠时 screencap 出来是黑图，先发 WAKEUP 键再截
    try:
        wake = _shell(cfg, "dumpsys power | grep mWakefulness=")
        if "Asleep" in wake:
            _run(cfg, ["shell", "input keyevent KEYCODE_WAKEUP"], timeout=15)
            time.sleep(1.2)  # 等屏幕点亮渲染
    except AdbError:
        pass  # 唤醒失败不阻断截图（锁屏/密码锁时仍能截到锁屏画面）

    args = ["exec-out", "screencap", "-p"]
    raw = _run(cfg, args, timeout=60, binary=True, retries=6)
    # 二进制一律 base64 中转防损坏
    b64 = base64.b64encode(raw).decode("ascii")
    data = base64.b64decode(b64)
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AdbError("screenshot is not a valid PNG (header mismatch)")
    with open(path, "wb") as f:
        f.write(data)
    return {
        "path": path,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "base64_length": len(b64),
    }

# ---------------------------------------------------------------- 启动 App

_XHS = "com.xingin.xhs"

def open_app(cfg, package):
    """resolve-activity + am start -n。禁 monkey；小红书默认拒绝。"""
    if package == _XHS:
        raise RefuseOp("refused: xiaohongshu automation is denied by policy")
    try:
        out = _shell(cfg, "cmd package resolve-activity --brief %s" % package)
    except AdbError as e:
        raise AdbError("resolve-activity failed: %s" % e)
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    if not lines or "/" not in lines[-1]:
        raise AdbError("resolve-activity no component for %s: %r" % (package, out[:200]))
    component = lines[-1]
    try:
        start = _shell(cfg, "am start -n %s" % component)
    except AdbError as e:
        raise AdbError("am start failed: %s" % e)
    return {"package": package, "component": component, "am_start": start.strip()[:300]}

# ---------------------------------------------------------------- run_adb 白名单

_WHITE_FIRST = {
    "dumpsys", "settings", "pm", "appops", "run-as", "cat", "base64",
    "ls", "getprop", "cmd", "am",
}
_WHITE_PM = ("grant", "list", "path", "dump")
_WHITE_CMD = ("package",)
_WHITE_AM = ("start",)  # 仅 am start（open_app 用），禁 broadcast
_BLACKLIST = ("force-stop", "clear", "monkey", "broadcast", "input",
              "kill", "reboot", "su", "rm ", "mkfs", "wipe")

def _validate_adb_command(cmd):
    """白名单 + 黑名单双重校验。返回 None 表示拒绝。"""
    cmd = (cmd or "").strip()
    if not cmd:
        return "empty command"
    low = cmd.lower()
    for bad in _BLACKLIST:
        if bad in low:
            return "blacklisted token: %s" % bad
    parts = cmd.split()
    first = parts[0]
    if first == "pm":
        if len(parts) < 2 or parts[1] not in _WHITE_PM:
            return "pm subcommand not allowed: %s" % parts[1]
    elif first == "cmd":
        if len(parts) < 2 or parts[1] not in _WHITE_CMD:
            return "cmd subcommand not allowed: %s" % parts[1]
    elif first == "am":
        if len(parts) < 2 or parts[1] != "start":
            return "am subcommand not allowed: %s" % parts[1]
    elif first not in _WHITE_FIRST:
        return "command not in whitelist: %s" % first
    return None

def run_adb(cfg, cmd, timeout=30):
    """白名单命令执行。"""
    err = _validate_adb_command(cmd)
    if err:
        raise RefuseOp("run_adb refused: %s" % err)
    out = _shell(cfg, cmd, timeout=timeout)
    return {"command": cmd, "output": out[:4000]}

# ---------------------------------------------------------------- op 分发

def execute_op(cfg, op, task_id):
    """执行单个 op；执行后校验 mCurrentFocus。"""
    op = op or {}
    op_type = op.get("type")
    if op_type == "checkup":
        r = checkup(cfg)
        if not r["ok"]:
            raise AdbError("checkup failed: %s" % ", ".join(r["fails"]))
        return r
    if op_type == "screenshot":
        r = screenshot(cfg, task_id)
        focus = check_circuit(cfg, "after screenshot")
        r["mCurrentFocus"] = focus
        return r
    if op_type == "open_app":
        r = open_app(cfg, op.get("package", ""))
        focus = check_circuit(cfg, "after open_app")
        r["mCurrentFocus"] = focus
        return r
    if op_type == "get_foreground":
        focus = get_foreground(cfg)
        if not focus:
            raise CircuitBreak("mCurrentFocus lost (get_foreground)")
        return {"mCurrentFocus": focus}
    if op_type == "spawn_probe":
        # 诊断：worker 线程 spawn 能力（原始子进程 vs 桥，各 5 次）
        import subprocess as _sp
        raw_ok = 0
        for i in range(5):
            try:
                r = _sp.run([sys.executable, "-c", "print(42)"],
                            stdout=_sp.PIPE, stderr=_sp.PIPE, timeout=15)
                if r.returncode == 0 and b"42" in r.stdout:
                    raw_ok += 1
            except Exception:
                pass
            time.sleep(0.5)
        br_ok = 0
        for i in range(5):
            try:
                _run(cfg, ["get-state"], timeout=15, retries=0)
                br_ok += 1
            except AdbError:
                pass
            time.sleep(1.0)
        # 对照：全新临时线程内 spawn
        fresh = {"ok": 0}
        def _fresh_spawn():
            import subprocess as _sp2
            for i in range(3):
                try:
                    r = _sp2.run([sys.executable, "-c", "print(7)"],
                                 stdout=_sp2.PIPE, stderr=_sp2.PIPE, timeout=15)
                    if r.returncode == 0 and b"7" in r.stdout:
                        fresh["ok"] += 1
                except Exception:
                    pass
        ft = threading.Thread(target=_fresh_spawn)
        ft.start()
        ft.join()
        return {"raw_spawn_ok": raw_ok, "bridge_ok": br_ok,
                "fresh_thread_ok": fresh["ok"], "of": 5}
    if op_type == "run_adb":
        r = run_adb(cfg, op.get("command", ""))
        focus = check_circuit(cfg, "after run_adb")
        r["mCurrentFocus"] = focus
        return r
    if op_type == "custom":
        # custom 复用 run_adb 白名单，仍受约束
        r = run_adb(cfg, op.get("command", ""))
        focus = check_circuit(cfg, "after custom")
        r["mCurrentFocus"] = focus
        return r
    raise AdbError("unknown op type: %s" % op_type)
