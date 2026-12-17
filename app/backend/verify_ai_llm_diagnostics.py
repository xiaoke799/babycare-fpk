#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""大模型诊断文案 / 撤下厂商 / 测试地址口径 门禁（迭代 31）。

三件事，每件都能说清「改前错在哪」：

A 模型名错 vs 鉴权错：DeepSeek 的模型名错误是
  400 {"error":{"type":"invalid_request_error","message":"Model Not Exist"}}，
  旧代码的鉴权分支匹配裸 'invalid' ⇒ 把「模型名写错」说成「Key 无效」。
  家长按提示换 Key，换几把都没用。
B 撤下厂商：配置里存着跑不通的厂商（anthropic）时，判定层直接说「暂不支持」，
  不再显示「能用」然后每次提问都笼统失败。
C 测试地址：改过 Base URL（走代理）后，点「测试连接」测的必须也是代理，
  不能测厂商直连、实际对话走代理 —— 那样「测通了」不代表能用。

跑法（必须在 app\\backend 下）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe verify_ai_llm_diagnostics.py
"""
import io
import json
import os
import sys
import tempfile
import urllib.request

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

TMP = tempfile.mkdtemp(prefix="bc_diag_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = os.path.join(TMP, "config")
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")
for _d in (TMP, os.path.join(TMP, "config"), os.path.join(TMP, "logs")):
    os.makedirs(_d, exist_ok=True)

_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import blueprints.ai as ai_bp  # noqa: E402
from ai_engine import (  # noqa: E402
    PROVIDER_TEMPLATES, LLM, llm_usability, encrypt_api_key,
)

PASS, FAIL = [], []


def ok(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  ✅ %s" % name)
    else:
        FAIL.append(name)
        print("  ❌ %s %s" % (name, detail))


def main():
    print("=" * 68)
    print("大模型诊断文案门禁 verify_ai_llm_diagnostics.py")
    print("=" * 68)
    bp_src = io.open(os.path.join(BACKEND, "blueprints", "ai.py"), encoding="utf-8").read()
    engine_src = io.open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()

    # ---------------- A 静态 ----------------
    print("\nA 静态接线")
    ok("A1 _llm_fail_reason 收 model_now", "model_now=''" in bp_src)
    ok("A2 _resolve_endpoint 存在", "def _resolve_endpoint(" in bp_src)
    fn = bp_src.split("def _llm_fail_reason(", 1)[-1].split("def ", 1)[0]
    ok("A3 模型名分支排在鉴权分支之前",
       fn.find("_model_errs") < fn.find("_auth_errs"),
       "model_idx=%d auth_idx=%d" % (fn.find("_model_errs"), fn.find("_auth_errs")))
    ok("A4 鉴权分支不再用裸 'invalid'（会误伤 invalid_request_error）",
       "'invalid' in err_low" not in fn)
    ok("A5 调用点把当前模型名传进去了",
       "model_now=(LLM.get('model') or '')" in bp_src)
    ok("A6 /test 与 /models 都用 _resolve_endpoint",
       bp_src.count("api_url = _resolve_endpoint(data, template, provider)") == 2,
       bp_src.count("api_url = _resolve_endpoint(data, template, provider)"))
    ok("A7 llm_usability 认「已撤下厂商」",
       "get('selectable') is False" in engine_src.split("def llm_usability(", 1)[-1][:1500])

    # ---------------- B 文案 ----------------
    print("\nB 失败文案")
    R = ai_bp._llm_fail_reason
    base_args = ("deepseek", True, True, "")

    m = R(*base_args, last_error='HTTP 400: {"error":{"type":"invalid_request_error",'
                                 '"message":"Model Not Exist"}}', model_now="deepseek-v4-flash")
    ok("B1 DeepSeek「Model Not Exist」→ 模型名提示（不再说 Key 无效）",
       "模型" in m and "从厂商获取" in m and "API Key 无效" not in m, m)
    ok("B2 提示里带上具体模型名（家长才知道改哪个）", "deepseek-v4-flash" in m, m)
    m2 = R(*base_args, last_error='HTTP 404: {"error":{"code":"model_not_found"}}',
           model_now="gpt-9")
    ok("B3 OpenAI「model_not_found」→ 同样走模型名提示",
       "模型" in m2 and "API Key 无效" not in m2, m2)
    m3 = R(*base_args, last_error="HTTPError: HTTP Error 401: Unauthorized")
    ok("B4 回归：401 仍走 Key 提示", "API Key 无效或已过期" in m3, m3)
    m4 = R(*base_args, last_error="HTTP 400: invalid_request_error: messages 不能为空")
    ok("B5 负向：普通 invalid_request_error 不再被读成 Key 无效（回到通用文案）",
       "API Key 无效" not in m4 and m4.startswith("调用失败"), m4)
    m5 = R(*base_args, last_error="URLError: [Errno -3] Temporary failure in name resolution")
    ok("B6 断网仍是通用文案 + 最近一次错误", "最近一次错误" in m5, m5)
    m6 = R(*base_args, last_error="HTTP 400 Model Not Exist", detail="主模型：HTTP 400；备用：HTTP 401")
    ok("B7 多候选逐项摘要优先于两条专用文案（不把链路问题说成单点）",
       "主模型" in m6 and "从厂商获取" not in m6, m6)
    m7 = R(*base_args, last_error="HTTP 400 Model Not Exist", model_now="")
    ok("B8 模型名未知时文案不出现「None」", "None" not in m7 and "当前模型" in m7, m7)

    # ---------------- C 撤下厂商 ----------------
    print("\nC 已撤下厂商")
    LLM.update({"provider": "anthropic", "model": "claude-sonnet-4-6",
                "api_key": encrypt_api_key("sk-x"), "consent_cloud": True,
                "api_url": "https://api.anthropic.com/v1/messages",
                "base_url": "https://api.anthropic.com/v1"})
    usable, why, need = llm_usability()
    ok("C1 anthropic 被判为不可用", usable is False, why)
    ok("C2 理由说清「暂不支持」而不是笼统失败", "暂不支持" in why, why)
    ok("C3 属于「去设置能解决」", need is True)
    ok("C4 提示里带上了厂商名", "Anthropic" in why, why)
    LLM.update({"provider": "deepseek", "model": "deepseek-flash",
                "api_key": encrypt_api_key("sk-y"), "consent_cloud": True,
                "api_url": "https://api.deepseek.com/v1/chat/completions",
                "base_url": "https://api.deepseek.com/v1"})
    usable2, why2, _ = llm_usability()
    ok("C5 负向对照：正常厂商照旧判为可用", usable2 is True, why2)

    # ---------------- D 地址口径 ----------------
    print("\nD 测试连接用的地址")
    tpl_ds = PROVIDER_TEMPLATES["deepseek"]
    tpl_custom = PROVIDER_TEMPLATES["custom"]
    ok("D1 自定义厂商只给 base_url → 推导出对话端点",
       ai_bp._resolve_endpoint({"base_url": "https://relay.example.com/v1"}, tpl_custom,
                               "custom") == "https://relay.example.com/v1/chat/completions")
    ok("D2 api_url 还是模板默认值、base_url 改过 → 以 base_url 为准",
       ai_bp._resolve_endpoint({"api_url": tpl_ds["api_url"],
                                "base_url": "https://my-proxy.example.com/v1"}, tpl_ds,
                               "deepseek") == "https://my-proxy.example.com/v1/chat/completions")
    ok("D3 负向对照：旧逻辑会用模板直连地址",
       ai_bp._resolve_endpoint({"api_url": tpl_ds["api_url"],
                                "base_url": "https://my-proxy.example.com/v1"}, tpl_ds,
                               "deepseek") != tpl_ds["api_url"])
    ok("D4 用户自己写的完整端点不被覆盖",
       ai_bp._resolve_endpoint({"api_url": "https://custom-endpoint.example.com/v1/chat/completions",
                                "base_url": "https://ignored.example.com/v1"}, tpl_ds,
                               "deepseek") == "https://custom-endpoint.example.com/v1/chat/completions")

    # ---------------- E 端到端：/test 真的打到代理 ----------------
    print("\nE /api/ai/llm/test 端到端")
    seen = []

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
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen.append(url)
        if url.endswith("/models"):
            return _Resp(json.dumps({"data": [{"id": "deepseek-flash"}]}).encode())
        return _Resp(json.dumps({"choices": [{"message": {"content": "Hi"}}]}).encode())

    _orig_open, _orig_safe = urllib.request.urlopen, ai_bp._is_safe_url
    urllib.request.urlopen = fake_urlopen
    ai_bp._is_safe_url = lambda u: True
    try:
        server.init_db()
        client = server.app.test_client()
        with client.session_transaction() as sess:
            sess["authenticated"] = True

        r = client.post("/api/ai/llm/test", json={
            "provider": "deepseek",
            "api_url": tpl_ds["api_url"],
            "base_url": "https://my-proxy.example.com/v1",
            "model": "deepseek-flash",
            "api_key": "sk-test",
            "consent_cloud": True,
        })
        body = r.get_json() or {}
        ok("E1 测试成功", body.get("success") is True, body.get("message"))
        ok("E2 测试请求打在代理地址上",
           "https://my-proxy.example.com/v1/chat/completions" in seen, seen)
        ok("E3 负向对照：没有打到厂商直连",
           tpl_ds["api_url"] not in seen, seen)
        ok("E4 顺带取模型清单时也走代理",
           "https://my-proxy.example.com/v1/models" in seen, seen)
    finally:
        urllib.request.urlopen, ai_bp._is_safe_url = _orig_open, _orig_safe

    # ---------------- F 落库脏地址修复 ----------------
    print("\nF 历史脏地址（版本段重复）")
    from ai_engine import _collapse_dup_version_segment, _coerce_llm_config_value  # noqa: E402
    dirty = "https://api.deepseek.com/v1/v1/chat/completions"
    ok("F1 真机那份脏值被折叠成正确地址",
       _collapse_dup_version_segment(dirty) == "https://api.deepseek.com/v1/chat/completions",
       _collapse_dup_version_segment(dirty))
    ok("F2 三重重复也能一次收敛",
       _collapse_dup_version_segment("https://h/v1/v1/v1/chat/completions")
       == "https://h/v1/chat/completions")
    ok("F3 负向：正常地址一个字都不改",
       _collapse_dup_version_segment("https://api.deepseek.com/v1/chat/completions")
       == "https://api.deepseek.com/v1/chat/completions")
    ok("F4 负向：路径里冒出的 v1 不误伤",
       _collapse_dup_version_segment("https://h/proxy/v1/models") == "https://h/proxy/v1/models")
    v, changed, why = _coerce_llm_config_value("api_url", dirty)
    ok("F5 收口函数认它，并留下收口说明（写日志用）",
       changed is True and v.endswith("/v1/chat/completions") and "折叠" in why, (v, why))
    v2, changed2, _ = _coerce_llm_config_value("base_url", "https://api.deepseek.com/v1/v1")
    ok("F6 base_url 同样修复", changed2 is True and v2 == "https://api.deepseek.com/v1", v2)
    v3, changed3, _ = _coerce_llm_config_value("api_url", "https://api.deepseek.com/v1/chat/completions")
    ok("F7 负向对照：正常地址不触发收口（不会每次启动都写库）",
       changed3 is False and v3 == "https://api.deepseek.com/v1/chat/completions")
    ok("F8 回灌时会把脏地址当成「该修正」并落盘",
       "'api_url', 'base_url'" in bp_src.split("def _disk_needs_coercion", 1)[-1][:800])
    # 收口落盘只能改「地址类/数值类」字段，绝不能重写 api_key：
    # 实测在 cryptography 不可用的进程里，回写会把 AES 密文换成 `bcob1:` 混淆格式，
    # 正常进程再读回来就是解不出的密文 —— 用户的 Key 被写坏。
    apply_src = bp_src.split("if persist:", 1)[-1][:900]
    ok("F9 落盘时 api_key 用磁盘原值（不把 Key 换成别的加密形态）",
       "to_save['api_key'] = cfg.get('api_key')" in apply_src
       and "to_save['api_key'] = LLM.get('api_key')" not in bp_src,
       apply_src[:120])

    print("\n" + "=" * 68)
    print("通过 %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("失败 %d 项：" % len(FAIL))
        for f in FAIL:
            print("  - " + f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
