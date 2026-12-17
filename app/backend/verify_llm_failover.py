#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模型主备链（failover）门禁。

背景（2026-12-16，用户要求「API 配置参考 magpie」）：
  小萌原来的韧性层只有「同一个模型重试 1 次 + 一个全局熔断器」。
  主模型一旦额度用完 / 模型下线 / 网络抽风，就只有两条路：
  ① 同一模型重试（同一个坑再踩一次）；② 全局熔断（连一次都没试过的备用模型一起拦掉）。
  参照 magpie 的 routing=order 改成「有序候选链」：
  主模型答不上来 → 按配置顺序问下一个；熔断器按 provider|model 各自一个，谁坏谁躺。

判据：
  A. 静态接线：候选链、按模型熔断器真的在调用路径上；没有残留全局熔断单例
  B. 备用模型链归一：字符串/列表/脏值 → 去空、去重、限 3、保持顺序
  C. 配置收口：主模型不能同时是自己的备用；get_llm_status 能读到备用链
  D. 正向切换：主模型失败 → 自动用备用模型答，返回的是备用模型的答案
  E. 来源标注：切换后 last_used 记的是**真正答话**的模型，fallback_used=True
  F. 缓存：切到备用模型后同一问题再问不会重复打厂商
  G. 负向：候选链全部失败 → (False, None)，不伪造答案
  H. 熔断隔离：主模型连续失败熔断后，备用模型仍然可用（不被连坐）
  I. 前端接线：设置页有备用模型输入、保存与回填都带上这个字段
"""
import io
import os
import re
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "app", "backend")
FRONTEND = os.path.join(ROOT, "app", "frontend")

TMP = tempfile.mkdtemp(prefix="babycare_llm_failover_")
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


# 重试退避会真睡 0.5s，门禁里跳过（只关心逻辑，不关心等多久）
_orig_sleep = time.sleep
time.sleep = lambda *_a, **_k: None

import ai_engine  # noqa: E402
import ai_client  # noqa: E402

# ==================== A 静态接线 ====================

client_src = read(os.path.join(BACKEND, "ai_client.py"))
engine_src = read(os.path.join(BACKEND, "ai_engine.py"))
bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))

chk("A1 ai_client 定义了候选链与按模型熔断器",
    "def _candidate_models(" in client_src and "def _breaker_for(" in client_src)
_body = client_src.split("def call_llm_with_resilience(", 1)[-1]
chk("A2 调用路径真的遍历候选链并取各自的熔断器",
    "_candidate_models(model)" in _body and "_breaker_for(provider, cand)" in _body)
chk("A3 没有残留的全局熔断单例（_circuit_breaker = CircuitBreaker(...)）",
    "_circuit_breaker = CircuitBreaker(" not in client_src)
chk("A4 ai_engine 的 LLM 配置里有 fallback_models",
    "'fallback_models': []" in engine_src)
chk("A5 配置同步指纹包含 fallback_models（否则改完不生效）",
    "'fallback_models')" in bp_src)
chk("A6 问答结论里的模型名会取真实答话的模型",
    "get_last_used_model" in bp_src)

# ==================== B 归一 ====================

norm = ai_engine._normalize_fallback_models
v, changed, _ = norm("b, a ,,b\n c")
chk("B1 字符串按逗号/换行拆、去空去重且保持顺序", v == ["b", "a", "c"], v)
v, changed, _ = norm(["m1", "m2", "m3", "m4", "m5"])
chk("B2 超过 3 个截断为 3", v == ["m1", "m2", "m3"], v)
v, changed, _ = norm(None)
chk("B3 None → 空列表", v == [], v)
v, changed, _ = norm(123)
chk("B4 脏类型 → 空列表且标记已改", v == [] and changed, (v, changed))
v, changed, _ = norm(["x" * 200, "ok"])
chk("B5 超长模型名被丢掉", v == ["ok"], v)

# ==================== C 配置收口 ====================

ai_engine.configure_llm({
    "provider": "deepseek", "api_key": "sk-gate-failover-0123456789",
    "model": "deepseek-v4-flash", "consent_cloud": True, "timeout": 5,
    "fallback_models": ["deepseek-v4-flash", "deepseek-reasoner", "deepseek-reasoner"],
})
fb = ai_engine.LLM.get("fallback_models")
chk("C1 主模型不会同时是自己的备用（且去重）", fb == ["deepseek-reasoner"], fb)
st = ai_engine.get_llm_status()
chk("C2 状态接口能读到备用链（设置页回填靠它）",
    st.get("fallback_models") == ["deepseek-reasoner"], st.get("fallback_models"))

# ==================== D–H 运行时 ====================

calls = []


def fake_call_llm(question, baby_context=None, history=None, model_override=None,
                  trace_id=None, max_tokens=None):
    calls.append(model_override)
    if model_override == "m-primary":
        ai_engine._set_last_llm_error("HTTPError: HTTP Error 503")
        return False, None
    if model_override == "m-backup":
        ai_engine._set_last_llm_error("")
        return True, "backup-answer"
    return False, None


ai_engine.call_llm = fake_call_llm
ai_client.reset_circuit_breaker()
ai_client.clear_ai_cache()


def set_chain(primary, fallbacks):
    ai_engine.LLM["provider"] = "deepseek"
    ai_engine.LLM["consent_cloud"] = True
    ai_engine.LLM["model"] = primary
    ai_engine.LLM["fallback_models"] = list(fallbacks)


def uniq_seq(seq):
    """去掉连续重复：失败候选本来就会被重试装饰器再打一次，那不是"顺序错"。"""
    out = []
    for m in seq:
        if not out or out[-1] != m:
            out.append(m)
    return out


set_chain("m-primary", ["m-backup"])
calls.clear()
ok, ans = ai_client.call_llm_with_resilience("门禁问题-正向", use_cache=True)
chk("D1 主模型失败后由备用模型给出答案", ok and ans == "backup-answer", (ok, ans))
chk("D2 确实按「主 → 备用」的顺序问过",
    uniq_seq(calls) == ["m-primary", "m-backup"], calls)
used, fb_used = ai_client.get_last_used_model()
chk("E1 last_used 记的是真正答话的备用模型",
    used == "deepseek|m-backup" and fb_used is True, (used, fb_used))

calls.clear()
ok2, ans2 = ai_client.call_llm_with_resilience("门禁问题-正向", use_cache=True)
chk("F1 同一问题命中缓存，不再打厂商", ok2 and ans2 == "backup-answer" and calls == [], calls)

set_chain("m-primary", ["m-dead", "m-backup"])
calls.clear()
ok3, ans3 = ai_client.call_llm_with_resilience("门禁问题-链尾成功", use_cache=False)
chk("D3 链中间那个也不行时，会继续往后问", ok3 and ans3 == "backup-answer", (ok3, ans3))
chk("D4 三个候选都被试过（顺序不乱）",
    uniq_seq(calls) == ["m-primary", "m-dead", "m-backup"], calls)

set_chain("m-primary", ["m-dead"])
calls.clear()
ok4, ans4 = ai_client.call_llm_with_resilience("门禁问题-全失败", use_cache=False)
chk("G1 候选链全失败 → 返回失败且不伪造答案", (not ok4) and ans4 is None, (ok4, ans4))

# H 熔断隔离：主模型连失败 5 次熔断，备用模型不该被连坐
ai_client.reset_circuit_breaker()
ai_client.clear_ai_cache()
set_chain("m-primary", ["m-backup"])
for i in range(5):
    ai_client.call_llm_with_resilience("门禁问题-熔断-%d" % i, use_cache=False)
p_breaker = ai_client._breaker_for("deepseek", "m-primary")
b_breaker = ai_client._breaker_for("deepseek", "m-backup")
chk("H1 主模型连续失败后自身熔断", p_breaker.state == ai_client.CircuitBreaker.OPEN, p_breaker.state)
chk("H2 备用模型的熔断器保持闭合（没被连坐）",
    b_breaker.state == ai_client.CircuitBreaker.CLOSED, b_breaker.state)
calls.clear()
ok5, ans5 = ai_client.call_llm_with_resilience("门禁问题-熔断后", use_cache=False)
chk("H3 熔断后仍能靠备用模型答出来", ok5 and ans5 == "backup-answer", (ok5, ans5))
chk("H4 熔断中的主模型被直接跳过，没有白打一次",
    "m-primary" not in calls and "m-backup" in calls, calls)

# ==================== I 前端接线 ====================

html = read(os.path.join(FRONTEND, "index.html"))
appjs = read(os.path.join(FRONTEND, "js", "app.js"))
chk("I1 设置页高级配置里有备用模型输入框", 'id="llmFallbackModels"' in html)
chk("I2 保存时会带上 fallback_models", "fallback_models: (document.getElementById('llmFallbackModels')" in appjs)
chk("I3 加载时回填备用模型",
    "status.fallback_models" in appjs and "llmFallbackModels" in appjs)

# 收尾：把全局配置恢复成"未启用"，避免影响同进程后续判据
ai_engine.configure_llm({"provider": "", "fallback_models": []})
chk("C3 关闭大模型时备用链一起清空", ai_engine.LLM.get("fallback_models") == [],
    ai_engine.LLM.get("fallback_models"))

time.sleep = _orig_sleep

total = len(PASSED) + len(FAILED)
print("\n==== 模型主备链门禁：%d/%d 通过 ====" % (len(PASSED), total))
if FAILED:
    print("失败项：")
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
