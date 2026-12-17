#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「连接测试覆盖备用模型」门禁。

背景（2026-12-16）：v0.0.8 给小萌加了模型主备链，但设置页的「测试连接」只测主模型。
  主模型能连、备用模型名写错/没开通 —— 界面上一切正常，等于**没有备用**；
  而这种错只会在主模型真正挂掉那一刻才暴露，那是最不希望发现的时刻。

判据：
  A. 静态接线：探测逻辑在模块级可单测；端点真的把它用上；401/403 不做无意义重复探测
  B. 单模型探测：成功 / HTTP 错误 / 连接不上 三种结果都如实返回，不吞成"成功"
  C. 备用链探测：主模型被排除、最多 3 个、逐项结果齐全
  D. 坏的备用模型必须让整体提示变差（不能只报主模型成功就完事）
  E. 没有备用模型时，测试结果与改动前完全一致（不多出字段）
  F. 前端：测试请求带 fallback_models，并把备用模型失败渲染成警告
"""
import io
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "app", "backend")
FRONTEND = os.path.join(ROOT, "app", "frontend")

TMP = tempfile.mkdtemp(prefix="babycare_llm_testfb_")
os.environ.setdefault("BABYCARE_DATA_DIR", TMP)
os.environ.setdefault("BABYCARE_DB_PATH", os.path.join(TMP, "babycare.db"))
os.environ.setdefault("BABYCARE_LOG_DIR", os.path.join(TMP, "logs"))
os.environ.setdefault("BABYCARE_DEV_AUTH", "1")
sys.path.insert(0, BACKEND)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


# ---------- A 静态 ----------
bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))
chk("A1 探测函数在模块级（可被单测）",
    "\ndef _probe_chat_model(" in bp_src and "\ndef _attach_fallback_probe(" in bp_src)
chk("A2 端点真的调用了备用链探测", "_attach_fallback_probe(" in bp_src.split("@bp.route('/api/ai/llm/test'", 1)[-1])
chk("A3 401/403 不重复探测（凭据错对整条链一样）",
    "if e.code in (401, 403):" in bp_src)

# ---------- 假 HTTP：按 payload 里的 model 决定行为 ----------
GOOD = {"ok-model", "backup-ok"}
BAD404 = {"backup-404"}
DEAD = {"backup-dead"}


class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    try:
        payload = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
    except Exception:
        payload = {}
    m = payload.get("model", "")
    if m in DEAD:
        raise urllib.error.URLError("timed out")
    if m == "reasoning-model":
        # 模拟 OpenAI 推理系模型：拒绝 max_tokens 与非默认 temperature
        bad = ("max_tokens" in payload) or ("temperature" in payload)
        if bad:
            raise urllib.error.HTTPError(
                req.full_url, 400, "Bad Request", {},
                io.BytesIO(b'{"error":{"message":"Unsupported parameter: max_tokens. '
                           b'Use max_completion_tokens instead. temperature does not support 0.7"}}'))
        return _Resp(json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode())
    if m in BAD404:
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {},
                                     io.BytesIO(b'{"error":"model not found"}'))
    if m in GOOD or not m:
        return _Resp(json.dumps({"choices": [{"message": {"content": "Connected"}}]}).encode())
    return _Resp(json.dumps({"choices": []}).encode())


urllib.request.urlopen = fake_urlopen

from blueprints.ai import _probe_chat_model, _attach_fallback_probe  # noqa: E402

API = "https://api.example.com/v1/chat/completions"
H = {"Content-Type": "application/json"}

# ---------- B 单模型 ----------
ok, msg = _probe_chat_model(API, H, "ok-model", 5)
chk("B1 可用模型 → 成功", ok and msg == "连接成功", (ok, msg))
ok, msg = _probe_chat_model(API, H, "backup-404", 5)
chk("B2 HTTP 404 → 失败且带状态码（不当成功）", (not ok) and "404" in msg, (ok, msg))
ok, msg = _probe_chat_model(API, H, "backup-dead", 5)
chk("B3 连不上 → 失败且说明原因", (not ok) and "连接失败" in msg, (ok, msg))
ok, msg = _probe_chat_model(API, H, "unknown-model", 5)
chk("B4 choices 为空 → 判失败（不冒充可用）", not ok, (ok, msg))

# 新一代 OpenAI 推理模型（o 系列 / gpt-5）拒收 max_tokens 与非默认 temperature：
# 连接测试必须按 400 提示自动换 max_completion_tokens 并去掉 temperature 重试（学 magpie）。
ok, msg = _probe_chat_model(API, H, "reasoning-model", 5)
chk("B5 400 提示换 max_completion_tokens：连接测试自动改字段重试并成功", ok, (ok, msg))

from ai_engine import _adjust_chat_payload_for_provider, _post_chat_json, _utils  # noqa: E402
adj = _adjust_chat_payload_for_provider(
    {"model": "m", "max_tokens": 100, "temperature": 0.7},
    "Unsupported parameter: max_tokens. Use max_completion_tokens instead; temperature does not support 0.7")
chk("B6 字段调整函数：max_tokens→max_completion_tokens 且去掉 temperature",
    adj == {"model": "m", "max_completion_tokens": 100}, adj)
chk("B7 不相关 400 提示不盲目改请求体",
    _adjust_chat_payload_for_provider({"model": "m", "max_tokens": 100}, "bad model name") is None)

_seen_payloads = []
_orig_bound = _utils.urlopen_bound


def _fake_bound(req, timeout=None):
    body = json.loads(req.data.decode("utf-8"))
    _seen_payloads.append(body)
    if "max_tokens" in body or "temperature" in body:
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", {},
            io.BytesIO(b'{"error":{"message":"Unsupported parameter: max_tokens; '
                       b'Use max_completion_tokens instead. temperature does not support 0.7"}}'))
    return _Resp(json.dumps({"choices": [{"message": {"content": "OK"}}]}).encode())


_utils.urlopen_bound = _fake_bound
try:
    ok2, res2 = _post_chat_json(API, {"model": "m", "temperature": 0.7, "max_tokens": 100,
                                      "messages": [{"role": "user", "content": "hi"}]}, H)
finally:
    _utils.urlopen_bound = _orig_bound
chk("B8 共用 _post_chat_json 也自动重试（聊天与工具分支同源生效）",
    ok2 and bool(res2 and res2.get("choices")) and len(_seen_payloads) == 2
    and "max_tokens" not in _seen_payloads[-1] and "temperature" not in _seen_payloads[-1]
    and _seen_payloads[-1].get("max_completion_tokens") == 100,
    (ok2, _seen_payloads))

# ---------- C/D 备用链 ----------
obj = {"success": True, "message": "连接成功！"}
out = _attach_fallback_probe(obj, "ok-model",
                             ["ok-model", "backup-ok", "backup-404", "backup-dead", "第4个"],
                             API, H, 5)
fbs = [r["model"] for r in out.get("fallback_results", [])]
chk("C1 主模型从备用链里排除", "ok-model" not in fbs, fbs)
chk("C2 最多只测 3 个备用模型", len(fbs) == 3, fbs)
chk("C3 逐项结果与真实状态一致",
    [(r["model"], r["ok"]) for r in out["fallback_results"]] ==
    [("backup-ok", True), ("backup-404", False), ("backup-dead", False)],
    out["fallback_results"])
chk("D1 有坏的备用模型时，整体提示必须点出来",
    "备用模型不可用" in out.get("message", "") and "backup-404" in out["message"],
    out.get("message"))
chk("D2 成功的那一项不会被说成坏的",
    "backup-ok（" not in out.get("message", ""), out.get("message"))

obj2 = {"success": True, "message": "连接成功！"}
out2 = _attach_fallback_probe(obj2, "ok-model", ["backup-ok"], API, H, 5)
chk("C4 全部可连时给出正面结论",
    out2.get("fallback_message") == "备用模型 1 个均可连接", out2.get("fallback_message"))

# ---------- E 无备用模型 ----------
obj3 = {"success": True, "message": "连接成功！"}
out3 = _attach_fallback_probe(obj3, "ok-model", [], API, H, 5)
chk("E1 没有备用模型时结果不多出任何字段", out3 == {"success": True, "message": "连接成功！"}, out3)

# ---------- F 前端 ----------
appjs = read(os.path.join(FRONTEND, "js", "app.js"))
chk("F1 测试请求会带上 fallback_models",
    "fallback_models: (document.getElementById('llmFallbackModels')" in appjs)
chk("F2 备用模型失败会渲染成警告",
    "备用模型不可用" in appjs and "fbBad" in appjs)

print("\n==== 测试连接覆盖备用链门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
