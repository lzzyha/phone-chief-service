# -*- coding: utf-8 -*-
"""brain.py - AI 大脑：把自然语言 command 解析成操作计划 JSON。

OpenAI 兼容格式（urllib 调用），API 调用清代理（ProxyHandler({})）。
解析失败或 AI 不可用 -> 抛 BrainError，由 server 写 failed 回执。

输出格式：{"ops":[{"type":"checkup|screenshot|open_app|get_foreground|run_adb|custom", ...}]}
"""

import json
import re
import urllib.request
import urllib.error

VALID_OPS = ("checkup", "screenshot", "open_app", "get_foreground", "run_adb", "custom")

class BrainError(Exception):
    """AI 解析失败 / 不可用。"""

SYSTEM_PROMPT = (
    "You are the planning brain of a phone-chief service that operates an Android phone via adb. "
    "Convert the user's natural language command into a serial operation plan and reply with ONLY a "
    "JSON object: {\"ops\":[{\"type\":\"...\",\"package\":\"...\",\"command\":\"...\"}]}. "
    "Allowed op types: checkup (device health check), screenshot (take screenshot), "
    "open_app (launch app by package, resolved via resolve-activity + am start -n), "
    "get_foreground (report mCurrentFocus), run_adb (run a whitelisted read-only adb shell command), "
    "custom (same constraints as run_adb). Rules: never plan monkey/input keyevents; "
    "never plan am broadcast, force-stop, clear data, or any destructive op; "
    "xiaohongshu (com.xingin.xhs) automation must not be planned; "
    "keep the plan short (1-4 ops), put checkup first if the task touches the device; "
    "reply in JSON only, no markdown fences."
)

def _clean_proxy_opener():
    """清代理：ProxyHandler({}) 直连。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))

def _extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()
    start = text.find("{")
    if start >= 0:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
    return text

def parse(command, cfg):
    """解析自然语言 -> {"ops":[...]}。失败抛 BrainError。"""
    api_key = (cfg.get("api_key") or "").strip()
    if not api_key:
        raise BrainError("api_key not configured")
    base = (cfg.get("base_url") or "").rstrip("/")
    url = base + "/chat/completions"
    payload = json.dumps({
        "model": cfg.get("model", "gpt-4o-mini"),
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": command},
        ],
        "temperature": 0,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key,
        },
        method="POST",
    )
    try:
        with _clean_proxy_opener().open(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        # AI 瞬时抽风：重试一次再放弃
        try:
            with _clean_proxy_opener().open(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e2:
            raise BrainError("AI unreachable: %s / %s" % (e, e2))
    try:
        content = data["choices"][0]["message"]["content"]
        plan = json.loads(_extract_json(content))
    except Exception as e:
        raise BrainError("AI response unparsable: %s" % e)
    ops = plan.get("ops") if isinstance(plan, dict) else None
    if not isinstance(ops, list) or not ops:
        raise BrainError("AI plan has no ops")
    for op in ops:
        if not isinstance(op, dict) or op.get("type") not in VALID_OPS:
            raise BrainError("AI plan has invalid op: %r" % (op,))
    return {"ops": ops}
