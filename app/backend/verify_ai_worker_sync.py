#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多 worker 冷启动同步门禁（2026-12-18）。

生产用多 worker 跑 Flask，每个 worker 的内存 LLM 配置要等 `_ensure_llm_applied()`
才从磁盘回灌。若接口没先调用它，就会出现“状态接口说已配置，但从厂商获取 /
测试连接却说请填写 API Key”，更糟的是保存设置时留空 Key 会被误当成“换了厂商”
把已存 Key 清掉。本门禁每个场景都起**全新进程**模拟冷 worker：

  A. 新进程：保存带 Key 的豆包配置
  B. 新进程：不先查 status，直接 POST /api/ai/llm/models（留空 Key）→ 能用已存 Key
  C. 新进程：不先查 status，直接 POST /api/ai/llm/configure（留空 Key）→ 不清空 Key
  D. 新进程：/api/ai/llm/status 仍显示 api_key_configured=true
  E. 新进程：不先查 status，直接 POST /api/ai/llm/test（留空 Key）→ 能用已存 Key
  F. 新进程：切到别的厂商测试连接且留空 Key → 不把旧厂商 Key 发到新厂商，提示重填
  G. 新进程：切到别的厂商且没传备用链 → 不拿旧厂商备用模型名去打新厂商
  H. 前端切换厂商会清空明文 Key 输入并隐藏旧厂商的 Key 状态
  I. 前端「测试连接」单独放宽超时到 120s（后端逐个实测模型可能超过默认 30s）
  J. 冷 worker 同步到新配置时，同时清掉旧回答缓存与旧模型的熔断器
  K. 配置写入数据库失败时明确返回保存失败，不谎报「配置已更新」
  L. 冷 worker 打开设置页拉厂商列表也能看到用户自定义模型（先同步磁盘配置）
"""
import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "app", "backend")
PY = sys.executable
KEY = "sk-worker-sync-gate-0123456789"
MODEL = "doubao-seed-2-2-turbo-261215"
OLD_FB = "doubao-seed-2-1-pro-260915"

TMP = tempfile.mkdtemp(prefix="babycare_worker_sync_")
ENV = dict(os.environ)
ENV.update({
    "BABYCARE_DATA_DIR": TMP,
    "BABYCARE_DB_PATH": os.path.join(TMP, "babycare.db"),
    "BABYCARE_LOG_DIR": os.path.join(TMP, "logs"),
    "BABYCARE_DEV_AUTH": "1",
})

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


BOOT = r'''
import os, sys, json
sys.path.insert(0, %r)
import server
server.init_db()
app = server.app
app.config["PROPAGATE_EXCEPTIONS"] = False
c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True; s["is_admin"] = True; s["user_id"] = 1
''' % BACKEND


def run_case(title, body):
    r = subprocess.run([PY, "-c", BOOT + body], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=ENV, timeout=120)
    out = r.stdout or ""
    print("=== %s ===" % title)
    print(out.strip() or (r.stderr or "")[-500:])
    return dict(re.findall(r"^([A-Z_]+)=(.*)$", out, re.M))


# A. 新进程保存初始配置（带明文 Key）
a = run_case("A 保存配置", r'''
r = c.post("/api/ai/llm/configure", json={
    "provider": "doubao", "api_key": %r, "model": %r,
    "fallback_models": [%r],
    "custom_models": ["my-custom-model"],
    "consent_cloud": True, "timeout": 15,
}).get_json() or {}
print("CFG_OK=" + str(bool(r.get("success"))))
''' % (KEY, MODEL, OLD_FB))
chk("A 新进程保存带 Key 配置成功", a.get("CFG_OK") == "True", a.get("CFG_OK"))

# B. 新进程直接「从厂商获取」，留空 Key
b = run_case("B 冷 worker 获取模型（留空 Key）", r'''
import blueprints.ai as bai
bai._is_safe_url = lambda u: True
bai._list_remote_models = lambda *a, **k: [%r]
bai._probe_chat_model_availability = lambda *a, **k: ([%r], [], [])
r = c.post("/api/ai/llm/models", json={"provider": "doubao"}).get_json() or {}
print("M_SUCCESS=" + str(bool(r.get("success"))))
print("M_SOURCE=" + str(r.get("source")))
print("M_MODELS=" + ",".join(r.get("models") or []))
print("M_MSG=" + str(r.get("message") or ""))
''' % (MODEL, MODEL))
chk("B 冷 worker 获取模型能用已保存 Key",
    b.get("M_SUCCESS") == "True" and MODEL in (b.get("M_MODELS") or ""),
    {k: b.get(k) for k in ("M_SUCCESS", "M_MSG")})

# L. 冷 worker 打开设置页拉厂商列表：必须看得到已保存的自定义模型
l = run_case("L 冷 worker 厂商模板含已保存自定义模型", r'''
r = c.get("/api/ai/llm/providers").get_json() or {}
tpl = (r.get("providers") or {}).get("doubao") or {}
print("L_HAS_CUSTOM=" + str("my-custom-model" in (tpl.get("models") or [])))
''')
chk("L 冷 worker 未先查状态也能在厂商模板里看到自定义模型",
    l.get("L_HAS_CUSTOM") == "True", l.get("L_HAS_CUSTOM"))
try:
    _ai_src = open(os.path.join(BACKEND, "blueprints", "ai.py"), encoding="utf-8").read()
except Exception:
    _ai_src = ""
chk("L2 本地模型列表接口（Ollama/LM Studio）也先同步已保存配置",
    "def ai_ollama_models():" in _ai_src and "def ai_lmstudio_models():" in _ai_src
    and _ai_src.find("_ensure_llm_applied()", _ai_src.find("def ai_ollama_models():")) != -1
    and _ai_src.find("_ensure_llm_applied()", _ai_src.find("def ai_lmstudio_models():")) != -1,
    None)

# C. 新进程直接保存设置，api_key 留空（前端固定发空串）
c_out = run_case("C 冷 worker 保存设置（留空 Key）", r'''
import blueprints.ai as bai
bai._is_safe_url = lambda u: True
r = c.post("/api/ai/llm/configure", json={
    "provider": "doubao", "api_key": "", "model": %r,
    "consent_cloud": True, "timeout": 20,
}).get_json() or {}
print("C_OK=" + str(bool(r.get("success"))))
import ai_engine
mem = ai_engine.LLM.get("api_key") or ""
print("C_PLAIN=" + (ai_engine.decrypt_api_key(mem) if mem else ""))
''' % MODEL)
chk("C 冷 worker 留空 Key 保存不丢 Key", c_out.get("C_PLAIN") == KEY, c_out.get("C_PLAIN"))

# D. 新进程查状态确认 Key 仍在
d = run_case("D 新进程确认状态", r'''
st = (c.get("/api/ai/llm/status").get_json() or {}).get("status") or {}
print("D_CONFIGURED=" + str(bool(st.get("api_key_configured"))))
print("D_PROVIDER=" + str(st.get("provider")))
''')
chk("D 配置仍为已配置且厂商正确",
    d.get("D_CONFIGURED") == "True" and d.get("D_PROVIDER") == "doubao",
    {k: d.get(k) for k in ("D_CONFIGURED", "D_PROVIDER")})

# E. 新进程直接「测试连接」，留空 Key（网络请求打桩）
e = run_case("E 冷 worker 测试连接（留空 Key）", r'''
import io, urllib.request
import blueprints.ai as bai
bai._is_safe_url = lambda u: True
bai._list_remote_models = lambda *a, **k: [%r]
bai._probe_chat_model_availability = lambda *a, **k: ([%r], [], [])
bai._probe_chat_model = lambda *a, **k: (True, "ok")
class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False
def _fake_urlopen(req, timeout=None):
    return _Resp(json.dumps({"choices": [{"message": {"content": "Connected"}}]}).encode("utf-8"))
urllib.request.urlopen = _fake_urlopen
r = c.post("/api/ai/llm/test", json={
    "provider": "doubao", "api_key": "", "model": %r, "timeout": 15,
}).get_json() or {}
print("T_SUCCESS=" + str(bool(r.get("success"))))
print("T_MSG=" + str(r.get("message") or ""))
''' % (MODEL, MODEL, MODEL))
chk("E 冷 worker 测试连接能用已保存 Key",
    e.get("T_SUCCESS") == "True", {k: e.get(k) for k in ("T_SUCCESS", "T_MSG")})

# F. 冷 worker 切到别的厂商测试连接且留空 Key：绝不能复用旧厂商 Key
f = run_case("F 冷 worker 换厂商测试（留空 Key）", r'''
import io, urllib.request
import blueprints.ai as bai
bai._is_safe_url = lambda u: True
_CALLS = []
class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False
def _fake_urlopen(req, timeout=None):
    _CALLS.append(getattr(req, "full_url", "") or "")
    return _Resp(json.dumps({"choices": [{"message": {"content": "Connected"}}]}).encode("utf-8"))
urllib.request.urlopen = _fake_urlopen
r = c.post("/api/ai/llm/test", json={
    "provider": "deepseek", "api_key": "", "model": "deepseek-v4-flash", "timeout": 15,
}).get_json() or {}
print("F_SUCCESS=" + str(bool(r.get("success"))))
print("F_MSG=" + str(r.get("message") or ""))
print("F_CALLS=" + str(len(_CALLS)))
''')
chk("F 换厂商留空 Key 不沿用旧厂商 Key、也不发请求",
    f.get("F_SUCCESS") == "False" and f.get("F_MSG") == "请填写 API Key" and f.get("F_CALLS") == "0",
    {k: f.get(k) for k in ("F_SUCCESS", "F_MSG", "F_CALLS")})

# G. 冷 worker 换厂商测试、带新 Key 且未传备用链：不能拿旧厂商备用模型去打新厂商
g = run_case("G 冷 worker 换厂商测试（不沿用旧备用链）", r'''
import io, urllib.request
import blueprints.ai as bai
bai._is_safe_url = lambda u: True
bai._list_remote_models = lambda *a, **k: ["deepseek-v4-flash"]
_FB_CALLS = []
def _fake_probe(api_url, headers, m, timeout=None):
    _FB_CALLS.append(str(m))
    return (True, "ok")
bai._probe_chat_model = _fake_probe
class _Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False
def _fake_urlopen(req, timeout=None):
    return _Resp(json.dumps({"choices": [{"message": {"content": "Connected"}}]}).encode("utf-8"))
urllib.request.urlopen = _fake_urlopen
r = c.post("/api/ai/llm/test", json={
    "provider": "deepseek", "api_key": "sk-new-provider-key", "model": "deepseek-v4-flash", "timeout": 15,
}).get_json() or {}
print("G_SUCCESS=" + str(bool(r.get("success"))))
print("G_FB_CALLS=" + ",".join(_FB_CALLS))
''')
chk("G 换厂商不沿用旧厂商备用模型链",
    g.get("G_SUCCESS") == "True" and (g.get("G_FB_CALLS") or "") == "",
    {k: g.get(k) for k in ("G_SUCCESS", "G_FB_CALLS")})

# H/I. 前端静态契约
try:
    with open(os.path.join(ROOT, "app", "frontend", "js", "app.js"), encoding="utf-8") as _f:
        _js = _f.read()
except Exception:
    _js = ""
chk("H 前端切换厂商清空明文 Key 并隐藏旧厂商 Key 状态（同厂商预设保留已输入 Key）",
    "function applyLLMApiKeyState(providerId, clearInput)" in _js
    and "const providerActuallyChanged = providerId !== llmFormProvider;" in _js
    and "applyLLMApiKeyState(providerId, providerActuallyChanged);" in _js
    and "if (clearInput !== false) apiKeyInput.value = '';" in _js
    and "if (_llmKeyInput) _llmKeyInput.value = '';" in _js
    and "status.provider === providerId" in _js,
    None)
_js_test_block = _js[_js.find("function testLLMConnection"):] if "function testLLMConnection" in _js else ""
chk("I 前端测试连接超时已放宽到 120s",
    "timeout: 120000" in _js_test_block.split("function loadLMStudioLocalModels")[0],
    None)

# J. 冷 worker 同步到新配置时清掉旧缓存/旧熔断器
j = run_case("J 冷 worker 配置变化后清缓存与熔断器", r'''
import ai_engine, ai_client
import blueprints.ai as bai
import server
# 模拟本 worker 里残留着上一份旧配置、旧缓存和已经打满 5 次的旧熔断器
ai_engine.LLM["provider"] = "doubao"
ai_engine.LLM["model"] = "old-retired-model"
ai_engine.LLM["api_key"] = ai_engine.encrypt_api_key("sk-old-key")
ai_client._llm_cache.put("stale-cache-key", "old answer")
b = ai_client._breaker_for("doubao", "old-retired-model")
for _ in range(5):
    b.record_failure()
print("J_CACHE_BEFORE=" + str(ai_client._llm_cache.stats["size"]))
print("J_BREAKERS_BEFORE=" + str(len(ai_client._breakers)))
with app.test_request_context("/"):
    bai._ensure_llm_applied()
print("J_CACHE_AFTER=" + str(ai_client._llm_cache.stats["size"]))
print("J_BREAKERS_AFTER=" + str(len(ai_client._breakers)))
print("J_PLAIN=" + ai_engine.decrypt_api_key(ai_engine.LLM.get("api_key") or ""))
''')
chk("J 冷 worker 同步新配置同时清空旧缓存和旧熔断器",
    j.get("J_CACHE_BEFORE") == "1" and j.get("J_BREAKERS_BEFORE") == "1"
    and j.get("J_CACHE_AFTER") == "0" and j.get("J_BREAKERS_AFTER") == "0"
    and j.get("J_PLAIN") == KEY,
    {k: j.get(k) for k in ("J_CACHE_BEFORE", "J_BREAKERS_BEFORE", "J_CACHE_AFTER", "J_BREAKERS_AFTER", "J_PLAIN")})

# K. 配置落盘失败时不能谎报成功
k = run_case("K 配置落盘失败明确报错", r'''
import blueprints.ai as bai
bai._save_llm_config = lambda cfg: False
resp = c.post("/api/ai/llm/configure", json={
    "provider": "doubao", "api_key": "", "model": %r,
    "consent_cloud": True, "timeout": 15,
})
r = resp.get_json() or {}
print("K_STATUS=" + str(resp.status_code))
print("K_SUCCESS=" + str(bool(r.get("success"))))
print("K_MSG=" + str(r.get("message") or ""))
''' % MODEL)
chk("K 配置写入数据库失败时返回 500 且提示保存失败",
    k.get("K_STATUS") == "500" and k.get("K_SUCCESS") == "False"
    and "保存失败" in (k.get("K_MSG") or ""),
    {x: k.get(x) for x in ("K_STATUS", "K_SUCCESS", "K_MSG")})

print("\nRESULTS: %d passed, %d failed" % (len(PASSED), len(FAILED)))
sys.exit(0 if not FAILED else 1)