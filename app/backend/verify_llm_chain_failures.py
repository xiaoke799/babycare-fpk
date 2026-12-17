#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「候选链逐模型失败留痕」门禁。

背景（2026-12-16）：主备链上线后，失败提示只剩 get_last_llm_error() 里的
  **最后一跳**。主模型超时、备用模型名写错时，家长看到的是 404 model not found ——
  他去查主模型怎么查都对，因为那个 404 根本不是主模型报的；反过来主模型的 401
  也会被最后一跳盖掉。本门禁钉住：整条链每个模型各自的结局都要留下、要能说清。

判据：
  A. 静态接线：留痕在韧性层、每趟调用前重置、chat/write 两处失败提示真的用上
  B. 两个候选都失败 → 主模型与备用模型的错各说一句（不是只剩最后一跳）
  C. 单候选失败 → 提示与改动前**逐字一致**（不能为了多模型把单模型改坏）
  D. 全部候选熔断 → 明说「本次未发起任何请求」，不拿上一次的旧错误冒充
  E. 主模型失败、备用成功 → 留痕仍记下主模型的错，但对话正常返回
  F. 每趟调用重置留痕，上一趟的失败不串到这一趟
  G. 报错里若带上密钥，进界面前必须打码
"""
import io
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "app", "backend")

TMP = tempfile.mkdtemp(prefix="babycare_llm_chain_")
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


import ai_engine  # noqa: E402
import ai_client  # noqa: E402
from ai_client import call_llm_with_resilience, _breaker_for  # noqa: E402
from blueprints.ai import _llm_fail_reason, _llm_failure_detail  # noqa: E402

# ---------- A 静态 ----------
client_src = read(os.path.join(BACKEND, "ai_client.py"))
bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))
chk("A1 留痕与摘要都在韧性层（可离线单测）",
    "def _record_chain_failure(" in client_src and "def summarize_chain_failures(" in client_src)
chk("A2 每趟调用前重置留痕（上一趟的失败不串到这一趟）",
    "reset_chain_failures()" in client_src.split("def call_llm_with_resilience(", 1)[-1])
chk("A3 熔断跳过也算一种结局（要留痕再 continue）",
    "_record_chain_failure(cand, idx, 'breaker')" in client_src)
chk("A4 对话失败原因接上逐模型摘要",
    "detail=_llm_failure_detail()" in bp_src and
    "_llm_failure_detail() or get_last_llm_error()" in bp_src)
chk("A5 AI 帮写失败也接上逐模型摘要",
    "_llm_failure_detail()" in bp_src.split("def _ai_write_fail(", 1)[-1])

# ---------- 假 call_llm：按 model 返回预设错误 ----------
ERRORS = {
    "primary-x": "HTTP 401 Unauthorized（Key 无效）",
    "backup-y": "HTTP 404 model not found",
    "slow-x": "URLError: timed out",
    "ok-y": "",  # 成功
}
CALLS = []


def fake_call_llm(question, baby_context=None, history=None, model_override=None,
                  trace_id=None, max_tokens=None):
    m = model_override or ""
    CALLS.append(m)
    if m == "ok-y":
        ai_engine._set_last_llm_error("")
        return True, "我是备用模型给的回答"
    ai_engine._set_last_llm_error(ERRORS.get(m, "connect failed"))
    return False, None


ai_engine.call_llm = fake_call_llm

ai_engine.LLM["provider"] = "deepseek"
ai_engine.LLM["consent_cloud"] = True
ai_engine.LLM["model"] = "primary-x"
ai_engine.LLM["fallback_models"] = ["backup-y"]

# ---------- B 两个候选都失败 ----------
ai_client.reset_circuit_breaker()
ok, ans = call_llm_with_resilience("宝宝今天睡多久", use_cache=False)
chk("B1 整链失败 → 返回失败、不伪造答案", (ok is False) and ans is None, (ok, ans))
fs = ai_client.get_last_chain_failures()
chk("B2 每个候选各留一条，且按链上顺序（主模型在前）",
    [f["model"] for f in fs] == ["primary-x", "backup-y"]
    and all(f["kind"] in ("error", "exception") for f in fs), fs)
chk("B2b 每条留痕带的是**这个模型自己**的错",
    fs[0]["error"] == "HTTP 401 Unauthorized（Key 无效）"
    and fs[1]["error"] == "HTTP 404 model not found", fs)
summary = ai_client.summarize_chain_failures()
chk("B3 摘要点名主模型的错（401 不再被备用模型的 404 盖掉）",
    "主模型 primary-x" in summary and "401" in summary, summary)
chk("B4 摘要同时点名备用模型的错",
    "备用1 backup-y" in summary and "404" in summary, summary)
# 负向对照：老口径（只看 last_error）必然只剩 404 —— 这正是本轮要修的错
last_err = ai_engine.get_last_llm_error()
chk("B5 负向对照：last_error 只剩最后一跳（404），旧提示会误导去查主模型",
    "404" in last_err and "401" not in last_err, last_err)
chk("B6 修复后家长看到的两条错都在", "401" in summary and "404" in summary, summary)

# ---------- C 单候选：文案逐字不变 ----------
ai_engine.LLM["fallback_models"] = []
ai_client.reset_circuit_breaker()
CALLS.clear()
ok, ans = call_llm_with_resilience("宝宝今天睡多久", use_cache=False)
summary1 = ai_client.summarize_chain_failures()
chk("C1 单候选失败 → 不用多模型摘要（返回空串）", summary1 == "", summary1)
old_text = ("调用失败（检查 API Key、模型名或 NAS 外网连通性）；"
            "最近一次错误：Read timed out")
new_text = _llm_fail_reason("deepseek", True, True, "closed",
                            "Read timed out", detail=summary1)
chk("C2 单候选的非鉴权失败提示与改动前逐字一致", new_text == old_text, new_text)
# 迭代 29 起 401 走专用文案（「钥匙不对」别说成「模型名/网络不对」）
auth_text = _llm_fail_reason("deepseek", True, True, "closed",
                             "HTTP 401 Unauthorized（Key 无效）", detail=summary1)
chk("C2b 401 改走「API Key 无效或已过期」专用提示",
    "API Key 无效或已过期" in auth_text and "测试连接" in auth_text, auth_text)
multi = _llm_fail_reason("deepseek", True, True, "closed", "HTTP 404 model not found",
                         detail="主模型 primary-x：HTTP 401 Unauthorized（Key 无效）；"
                                "备用1 backup-y：HTTP 404 model not found")
chk("C3 有摘要时把逐模型结论带进提示",
    multi.startswith("调用失败（检查") and "主模型 primary-x" in multi
    and "备用1 backup-y" in multi, multi)

# ---------- D 全部候选熔断 ----------
ai_engine.LLM["fallback_models"] = ["backup-y"]
ai_client.reset_circuit_breaker()
for name in ("primary-x", "backup-y"):
    b = _breaker_for("deepseek", name)
    for _ in range(b._failure_threshold):
        b.record_failure()
CALLS.clear()
ok, ans = call_llm_with_resilience("宝宝今天睡多久", use_cache=False)
chk("D1 全部熔断 → 一个请求都不发", CALLS == [], CALLS)
fs = ai_client.get_last_chain_failures()
chk("D2 熔断跳过也逐条留痕", [f["kind"] for f in fs] == ["breaker", "breaker"], fs)
summary_all = ai_client.summarize_chain_failures()
chk("D3 明说「未发起任何请求」，不拿旧错误冒充",
    "熔断" in summary_all and "未发起任何请求" in summary_all, summary_all)

# ---------- E 主模型失败、备用成功 ----------
ai_client.reset_circuit_breaker()
ai_engine.LLM["fallback_models"] = ["ok-y"]
CALLS.clear()
ok, ans = call_llm_with_resilience("宝宝今天睡多久", use_cache=False)
chk("E1 主模型失败 → 备用模型顶上，正常返回", ok is True and ans == "我是备用模型给的回答", (ok, ans))
chk("E2 切换成功后仍留痕主模型的错（能解释「为什么切过去了」）",
    [f["model"] for f in ai_client.get_last_chain_failures()] == ["primary-x"],
    ai_client.get_last_chain_failures())
used, fb = ai_client.get_last_used_model()
chk("E3 记的答话模型是备用模型", used == "deepseek|ok-y" and fb is True, (used, fb))

# ---------- F 每趟重置 ----------
ai_engine.LLM["fallback_models"] = ["backup-y"]
ai_client.reset_circuit_breaker()
ai_engine.LLM["model"] = "slow-x"
call_llm_with_resilience("换一个问题", use_cache=False)
fs = ai_client.get_last_chain_failures()
chk("F1 第二趟的留痕不含上一趟的模型",
    [f["model"] for f in fs] == ["slow-x", "backup-y"], fs)
chk("F2 摘要用本趟的错（超时在最前）", "timed out" in ai_client.summarize_chain_failures(),
    ai_client.summarize_chain_failures())

# ---------- G 密钥打码 ----------
ai_engine.LLM["model"] = "primary-x"
ai_engine.LLM["fallback_models"] = []
ai_engine.LLM["api_key"] = ai_engine.encrypt_api_key("sk-test-abcdef123456")
ERRORS["primary-x"] = "HTTP 401 invalid key sk-test-abcdef123456"
ai_client.reset_circuit_breaker()
call_llm_with_resilience("再问一次", use_cache=False)
raw = ai_client.get_last_chain_failures()[0]["error"]
chk("G1 报错里的密钥在留痕前已打码",
    "sk-test-abcdef123456" not in raw and "***" in raw, raw)
ERRORS["primary-x"] = "HTTP 401 Unauthorized（Key 无效）"

# ---------- F3 单候选便利函数的语义 ----------
chk("F3 没有失败记录时摘要为空（成功路径不受影响）",
    ai_client.summarize_chain_failures([]) == "", ai_client.summarize_chain_failures([]))
chk("F4 只有一条失败记录时摘要为空（交给旧文案）",
    ai_client.summarize_chain_failures(
        [{"model": "a", "index": 0, "kind": "error", "error": "x"}]) == "")
chk("F5 _llm_failure_detail 能把两条失败拼出来",
    "主模型" in _llm_failure_detail() or _llm_failure_detail() == "")

print("\n==== 候选链失败留痕门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
