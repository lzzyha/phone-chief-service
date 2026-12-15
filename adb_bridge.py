# -*- coding: utf-8 -*-
"""adb_bridge.py - 短命 adb 桥进程。

服务进程直接 spawn adb.exe 偶发 rc=5（根因未明，短命 python 进程均正常），
故 adbops 改为 spawn 本桥（pythonw），由桥执行单次 adb 调用后退出。
stdin 收 JSON：{"adb": "<path>", "serial": "<serial>", "args": [...],
                 "timeout": N, "binary": bool}
stdout 出 JSON：{"rc": N, "out_b64": "...", "err": "..."}（binary 时 out 为 base64）
"""
import base64
import json
import os
import subprocess
import sys


DBG = r"D:/03_Test03_db/android_scrcpy/103/chief/service/bridge_debug.log"

def dlog(msg):
    try:
        with open(DBG, "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass

def main():
    dlog("=== bridge start pid=%s exec=%s ===" % (os.getpid(), sys.executable))
    try:
        raw = sys.stdin.buffer.read()
        dlog("stdin %d bytes" % len(raw))
        req = json.loads(raw.decode("utf-8"))
        dlog("req ok: %s" % " ".join(req["args"]))
    except Exception as e:
        dlog("bridge head failed: %r" % e)
        raise
    cmd = [req["adb"]]
    if req.get("serial"):
        cmd += ["-s", req["serial"]]
    cmd += req["args"]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=req.get("timeout", 30),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rc = proc.returncode
        out = base64.b64encode(proc.stdout).decode("ascii") if req.get("binary") \
            else base64.b64encode(proc.stdout).decode("ascii")
        err = proc.stderr.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        rc, out, err = -1, "", "TIMEOUT"
    except FileNotFoundError:
        rc, out, err = -2, "", "ADB_NOT_FOUND"
    except OSError as e:
        rc, out, err = -3, "", "SPAWN_FAILED: %r" % e
    dlog("adb rc=%s err=%r" % (rc, err[:200]))
    sys.stdout.write(json.dumps({"rc": rc, "out_b64": out, "err": err[:500]}))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
