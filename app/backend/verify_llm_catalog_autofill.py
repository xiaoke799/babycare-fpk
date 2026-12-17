#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「测试连接发现清单过期 → 自动采用厂商清单」门禁。

背景（2026-12-17）：
  用户在豆包（火山方舟）上点「测试连接」，连接成功却红字报
  「内置模型清单可能已过期：本应用内置的 6 个模型名在厂商当前清单里一个都找不到 …
   请到 ai_engine.PROVIDER_TEMPLATES 更新该厂商的 models」：
    ① 那句「请到 ai_engine.PROVIDER_TEMPLATES 更新 …」是写给开发者的，家长看不懂也没法照做；
    ② 厂商当前清单其实已经拿到了（就在响应的 available_models 里），但下拉框还是旧的 6 个，
       用户还得自己再点一次「从厂商获取」才知道该选哪个；
    ③ 清单里混着生图/生视频/3D 等非聊天模型（方舟 /models 共 50 个，大半不能聊天）；
    ④ 顺手把拿到的清单记进 discovered_models 时是**整体替换**，会抹掉别家已取到的清单。

判据：
  A. 静态：测试端点用 filter_chat_models 收口可用清单；写 discovered 走 remember_discovered_models；
     文案不再提 PROVIDER_TEMPLATES；前端测试成功后会灌下拉框（不用再点「从厂商获取」）
  B. 行为（Flask test client + 假 HTTP）：
     - 内置清单整体过期时：catalog_stale=True、available_models 只含聊天模型、
       message 说人话（「已自动获取 … 填入下拉框」）；
     - 测试成功时 discovered_models 落盘，且**按厂商合并**（别家的不丢）；
     - 清单没过期时不误报 catalog_stale。
  C. 前端源码：自动回填 + 清单过期时改选厂商可用模型。

跑法：
  python verify_llm_catalog_autofill.py
"""
import io
import json
import os
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
FRONTEND = os.path.join(ROOT, "app", "frontend")
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_catalog_autofill_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP_DIR, "logs")

# Windows 没有 fcntl，先打桩再 import server（与其他 ai 门禁一致）
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import blueprints.ai as ai_bp  # noqa: E402
from ai_engine import (  # noqa: E402
    PROVIDER_TEMPLATES, LLM, configure_llm, remember_discovered_models,
)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


# ==================== A 静态 ====================
bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))
test_src = bp_src.split("@bp.route('/api/ai/llm/test'", 1)[-1].split("@bp.route", 1)[0]
engine_src = read(os.path.join(BACKEND, "ai_engine.py"))
appjs = read(os.path.join(FRONTEND, "js", "app.js"))

chk("A1 测试端点用 filter_chat_models 收口「可用模型」",
    "filter_chat_models" in test_src and "raw_available" in test_src)
chk("A2 测试端点用 remember_discovered_models 记清单（按厂商合并）",
    "remember_discovered_models(provider, available)" in test_src)
chk("A3 文案不再让家长去改 ai_engine.PROVIDER_TEMPLATES",
    "PROVIDER_TEMPLATES 更新" not in bp_src and "已自动获取" in test_src)
chk("A4 remember_discovered_models 在 ai_engine 里（可单测）",
    "def remember_discovered_models(" in engine_src)
chk("A5 「从厂商获取」端点也走合并 helper",
    "remember_discovered_models(provider, chat_models)" in bp_src)
chk("A6 前端测试成功后自动灌下拉框（不用再点一次「从厂商获取」）",
    "llmDiscoveredModels = avail.slice();" in appjs
    and "rebuildModelOptions(provider, pick);" in appjs)

# ==================== 行为：假 HTTP ====================
# 厂商 /models 返回：聊天模型 + 非聊天模型（生图/向量/语音混在一起，模拟方舟真实形状）
REMOTE_MODELS = {
    "data": [
        {"id": "gpt-5.5"},
        {"id": "gpt-5.4-mini"},
        {"id": "text-embedding-3-large"},
        {"id": "whisper-1"},
        {"id": "doubao-seedream-5-5-261028"},
        {"id": "doubao-seedance-2-5-flash-261115"},
    ]
}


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
    url = getattr(req, "full_url", str(req))
    data = getattr(req, "data", None)
    if data is None:          # GET → 模型清单
        return _Resp(json.dumps(REMOTE_MODELS).encode())
    # POST → 对话测试
    return _Resp(json.dumps({"choices": [{"message": {"content": "Hi!"}}]}).encode())


_orig_urlopen = urllib.request.urlopen
_orig_safe = ai_bp._is_safe_url
urllib.request.urlopen = fake_urlopen
ai_bp._is_safe_url = lambda u: True        # 离线环境不解析 DNS

server.init_db()
client = server.app.test_client()


def post_test(payload):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client.post("/api/ai/llm/test", json=payload)


def saved_discovered():
    conn = sqlite3.connect(TMP_DB)
    row = conn.execute("SELECT value FROM app_settings WHERE key='llm_config'").fetchone()
    conn.close()
    return (json.loads(row[0]).get("discovered_models") if row else {}) or {}


# ---------- B1 单测 helper：按厂商合并 + 归一 ----------
LLM["discovered_models"] = {"kimi": ["kimi-k3"]}
merged, changed = remember_discovered_models("openai", ["gpt-5.5", "gpt-5.5", "tts-1-hd", "gpt-5.4-mini"])
chk("B1 remember 合并别家不丢、重复与语音被归一掉",
    merged == {"kimi": ["kimi-k3"], "openai": ["gpt-5.5", "gpt-5.4-mini"]} and changed is True, merged)
merged2, changed2 = remember_discovered_models("不存在的厂商", ["x"])
chk("B2 remember 未知厂商不改动", merged2 == merged and changed2 is False, (merged2, changed2))

# ---------- B3 清单整体过期 → 自愈 ----------
configure_llm({"provider": "openai", "api_key": "sk-test-key", "model": "gpt-5.4-mini",
               "consent_cloud": True})
LLM["discovered_models"] = {"kimi": ["kimi-k3"]}

_orig_models = list(PROVIDER_TEMPLATES["openai"]["models"])
PROVIDER_TEMPLATES["openai"]["models"] = ["gpt-0-retired-a", "gpt-0-retired-b"]   # 模拟整份过期
try:
    r = post_test({"provider": "openai", "api_key": "sk-test-key", "model": "gpt-5.5",
                   "api_url": "https://api.example.com/v1/chat/completions", "timeout": 5})
    d = r.get_json()
finally:
    PROVIDER_TEMPLATES["openai"]["models"] = _orig_models

chk("B3 连接成功但内置清单过期 → catalog_stale=True", r.status_code == 200 and d.get("success")
    and d.get("catalog_stale") is True, d)
chk("B4 可用模型只留聊天模型（生图/生视频/向量/语音被剔）",
    d.get("available_models") == ["gpt-5.5", "gpt-5.4-mini"], d.get("available_models"))
chk("B5 文案是人话：说已自动获取并填入下拉框（不再点名源码常量）",
    "已自动获取" in (d.get("message") or "") and "下拉框" in (d.get("message") or "")
    and "PROVIDER_TEMPLATES" not in (d.get("message") or ""), d.get("message"))
chk("B6 失配的内置模型仍被点出来（stale_models）",
    sorted(d.get("stale_models") or []) == ["gpt-0-retired-a", "gpt-0-retired-b"], d.get("stale_models"))
chk("B7 清单落进 LLM 内存且按厂商合并（kimi 那份还在）",
    (LLM.get("discovered_models") or {}).get("openai") == ["gpt-5.5", "gpt-5.4-mini"]
    and (LLM.get("discovered_models") or {}).get("kimi") == ["kimi-k3"],
    LLM.get("discovered_models"))
sd = saved_discovered()
chk("B8 清单落盘（重启/多 worker 后还在）",
    sd.get("openai") == ["gpt-5.5", "gpt-5.4-mini"] and sd.get("kimi") == ["kimi-k3"], sd)

# ---------- B9 清单没过期 → 不误报 ----------
LLM["discovered_models"] = {}
r2 = post_test({"provider": "openai", "api_key": "sk-test-key", "model": "gpt-5.4-mini",
                "api_url": "https://api.example.com/v1/chat/completions", "timeout": 5})
d2 = r2.get_json()
chk("B9 内置清单有命中时不算过期（catalog_stale 不出现）",
    d2.get("success") is True and not d2.get("catalog_stale"), d2)
chk("B10 清单没过期时也会把厂商清单记下来（下次打开就能选到新上的模型）",
    (LLM.get("discovered_models") or {}).get("openai") == ["gpt-5.5", "gpt-5.4-mini"],
    LLM.get("discovered_models"))

# ---------- B11 所选模型不在清单里 → modelWarn，但仍记清单 ----------
LLM["discovered_models"] = {}
r3 = post_test({"provider": "openai", "api_key": "sk-test-key", "model": "ep-custom-123",
                "api_url": "https://api.example.com/v1/chat/completions", "timeout": 5})
d3 = r3.get_json()
chk("B11 所选模型不在厂商清单：model_ok=False 且不误判整份过期",
    d3.get("success") is True and d3.get("model_ok") is False and not d3.get("catalog_stale"), d3)

urllib.request.urlopen = _orig_urlopen
ai_bp._is_safe_url = _orig_safe

# ==================== C 前端 ====================
chk("C1 清单整体过期时自动改选厂商清单里的模型（优先默认模型，否则第一个）",
    "avail.indexOf(providerTpl.default_model) >= 0" in appjs and ": avail[0];" in appjs)
chk("C2 刷新下拉框后给出提示文案",
    "已按厂商清单刷新下拉框" in appjs)

print("\n==== 测试连接自动采用厂商清单门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)