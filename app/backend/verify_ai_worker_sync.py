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
    "consent_cloud": True, "timeout": 15,
}).get_json() or {}
print("CFG_OK=" + str(bool(r.get("success"))))
''' % (KEY, MODEL))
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

print("\nRESULTS: %d passed, %d failed" % (len(PASSED), len(FAILED)))
sys.exit(0 if not FAILED else 1)