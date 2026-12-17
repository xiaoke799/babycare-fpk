#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「火山方舟未开通模型提示」门禁（2026-12-18，0.0.8）。

背景：火山方舟的 /models 会把本账号没开通的模型也列出来；用户选了没开通的模型
点「测试连接」或直接聊天，厂商回的是：

    HTTP 404: {"error":{"code":"ModelNotOpen","message":"Your account 2133144739
    has not activated the model deepseek-v4-1-flash-261214. Please activate the
    model service in the Ark Console..."}}

一大段英文 JSON 直接摊在界面里，家长会以为应用/开发坏了。实际是账号在火山方舟
控制台「开通管理」没开通该模型，属于账号配置问题，不是应用故障。

判据：
  A. 错误翻译函数：ModelNotOpen / InvalidEndpointOrModel.NotFound / 401 / 429 / 5xx
     都翻成人话并保留 HTTP 状态码；认不出的错误返回 None（保留原文不瞎猜）
  B. 对话链路的 last_error 也是人话（_sanitize_llm_error 兜底 + _post_chat_json 接线）
  C. _llm_fail_reason 对 ModelNotOpen 给出「开通管理 / 从厂商获取」路径，不说成 Key 错
  D. /api/ai/llm/test 端到端（假方舟）：
     未开通模型 → success=False + model_error=True + error_code=model_not_open +
     人话 message + 只回实测已开通的 available_models + 原始串放 technical_detail；
     已开通模型 → 成功；备用模型未开通 → 备用结果也是人话
  E. 前端：失败分支认 model_error，用提醒样式 + 自动把已开通模型灌进下拉框
  F. 方舟模板 model_hint 告诉用户先开通/可从厂商获取

跑法：python verify_ai_ark_error_ux.py
"""
import io
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
FRONTEND = os.path.join(ROOT, "app", "frontend")
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_ark_ux_")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP_DIR, "logs")

# Windows 没有 fcntl，先打桩再 import server
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import blueprints.ai as ai_bp  # noqa: E402
import ai_engine  # noqa: E402
from ai_engine import (  # noqa: E402
    PROVIDER_TEMPLATES, configure_llm, format_llm_http_error, _sanitize_llm_error,
)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


ARK_API = "https://ark.cn-beijing.volces.com/api/v3/chat/completions"
ARK_ACCOUNT = "2133144739"
ARK_UNOPEN_MODEL = "deepseek-v4-1-flash-261214"
ARK_NOT_OPEN_BODY = json.dumps({
    "error": {
        "code": "ModelNotOpen",
        "message": ("Your account %s has not activated the model %s. "
                    "Please activate the model service in the Ark Console. "
                    "Request id: 02179752085" % (ARK_ACCOUNT, ARK_UNOPEN_MODEL)),
    }
}, ensure_ascii=False)
ARK_NOT_FOUND_BODY = json.dumps({
    "error": {"code": "InvalidEndpointOrModel.NotFound",
              "message": "The requested model does not exist."}
}, ensure_ascii=False)

# ---------- A 翻译函数 ----------
info = format_llm_http_error(404, ARK_NOT_OPEN_BODY, model=ARK_UNOPEN_MODEL,
                             provider="doubao", api_url=ARK_API)
chk("A1 方舟 ModelNotOpen → 识别为 model_not_open / model_error",
    isinstance(info, dict) and info.get("code") == "model_not_open"
    and info.get("model_error") is True, info)
msg = (info or {}).get("message", "")
chk("A2 文案是人话：点明火山方舟账号未开通 + 开通管理 + 不是应用故障",
    all(k in msg for k in ("火山方舟", "开通", "开通管理", "不是应用")) and "未开通" in msg, msg)
chk("A3 保留 HTTP 404 / ModelNotOpen 便于用户对客服搜",
    "HTTP 404" in msg and "ModelNotOpen" in msg, msg)
chk("A4 不把原始英文 JSON/账号信息摊出来",
    "Your account" not in msg and '"error"' not in msg and ARK_ACCOUNT not in msg, msg)
chk("A5 标题明确是账号未开通（不是笼统连接失败）",
    (info or {}).get("title") == "该模型未在账号开通", (info or {}).get("title"))

info_auto = format_llm_http_error(404, ARK_NOT_OPEN_BODY, provider="doubao", api_url=ARK_API)
chk("A6 未显式传 model 时能从英文 body 里解析出模型名",
    isinstance(info_auto, dict) and ARK_UNOPEN_MODEL in info_auto.get("message", "")
    and info_auto.get("model") == ARK_UNOPEN_MODEL, info_auto)

info_nf = format_llm_http_error(404, ARK_NOT_FOUND_BODY, model="glm-not-exist",
                                provider="doubao", api_url=ARK_API)
chk("A7 方舟 InvalidEndpointOrModel.NotFound → 提示模型名写错/已下线 + 从厂商获取",
    isinstance(info_nf, dict) and info_nf.get("code") == "model_not_found"
    and info_nf.get("model_error") is True
    and "找不到模型" in info_nf.get("message", "")
    and "从厂商获取" in info_nf.get("message", ""), info_nf)

info_401 = format_llm_http_error(401, '{"error":{"code":"AuthenticationError","message":"bad key"}}',
                                 provider="doubao", api_url=ARK_API)
chk("A8 401 翻成 API Key 无效（保留 HTTP 401）",
    isinstance(info_401, dict) and info_401.get("code") == "auth_error"
    and "API Key 无效" in info_401.get("message", "")
    and "HTTP 401" in info_401.get("message", ""), info_401)

info_429 = format_llm_http_error(429, '{"error":{"message":"rate limit"}}', model="m")
chk("A9 429 翻成限流/额度不足（保留 HTTP 429）",
    isinstance(info_429, dict) and info_429.get("code") == "rate_limit"
    and "HTTP 429" in info_429.get("message", ""), info_429)

info_500 = format_llm_http_error(502, "<html>Bad Gateway</html>", provider="doubao")
chk("A10 5xx 说明是厂商侧波动（保留 HTTP 502）",
    isinstance(info_500, dict) and info_500.get("code") == "provider_error"
    and "HTTP 502" in info_500.get("message", ""), info_500)

chk("A11 认不出的 400 返回 None（保留原文，不瞎猜）",
    format_llm_http_error(400, '{"error":{"message":"messages is required"}}') is None)

# ---------- B 对话链路 last_error / _sanitize 兜底 ----------
raw_last = "HTTP 404: " + ARK_NOT_OPEN_BODY
clean = _sanitize_llm_error(raw_last)
chk("B1 _sanitize_llm_error 兜底：只拿到原始 HTTP 串也会翻成人话",
    "火山方舟" in clean and "开通管理" in clean and "Your account" not in clean, clean)

configure_llm({"provider": "doubao", "api_key": "sk-ark-gate-key", "model": ARK_UNOPEN_MODEL,
               "consent_cloud": True})
_orig_bound = ai_engine._utils.urlopen_bound


def _fake_bound(req, timeout=None):
    raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {},
                                 io.BytesIO(ARK_NOT_OPEN_BODY.encode("utf-8")))


ai_engine._utils.urlopen_bound = _fake_bound
try:
    ok_chat, parsed = ai_engine._post_chat_json(
        ARK_API, {"model": ARK_UNOPEN_MODEL, "messages": [{"role": "user", "content": "hi"}]},
        {"Authorization": "Bearer sk-ark-gate-key", "Content-Type": "application/json"})
    last = ai_engine.get_last_llm_error()
finally:
    ai_engine._utils.urlopen_bound = _orig_bound
chk("B2 共用聊天链路 _post_chat_json 失败时的 last_error 是人话",
    ok_chat is False and "火山方舟" in last and "开通管理" in last
    and "Your account" not in last, last)

# ---------- C _llm_fail_reason ----------
R = ai_bp._llm_fail_reason
reason = R("doubao", True, True, "", last_error=last, model_now=ARK_UNOPEN_MODEL)
chk("C1 对话失败原因：方舟未开通 → 给出开通管理/从厂商获取路径",
    "火山方舟" in reason and "开通管理" in reason and "从厂商获取" in reason
    and "不是应用故障" in reason, reason)
chk("C2 不误判成 API Key 错或笼统调用失败",
    "API Key 无效" not in reason and "调用失败（检查" not in reason, reason)
reason_other = R("deepseek", True, True, "",
                 last_error="HTTP 404: " + ARK_NOT_OPEN_BODY, model_now=ARK_UNOPEN_MODEL)
chk("C3 非方舟厂商的 ModelNotOpen 也翻成「当前账号未开通」",
    "还没有在当前账号开通" in reason_other and "API Key 无效" not in reason_other, reason_other)

# ---------- D /api/ai/llm/test 端到端（假方舟） ----------
ARK_LIST = {
    "data": [
        {"id": "doubao-seed-2-2-turbo-261215"},
        {"id": "coze-2-2-turbo-261215"},
        {"id": "deepseek-v4-flash-ga-260731"},
        {"id": "glm-5-4-261123"},
        {"id": ARK_UNOPEN_MODEL},
    ]
}
ARK_ACTIVE = ["doubao-seed-2-2-turbo-261215", "deepseek-v4-flash-ga-260731"]


class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_seen_test_models = []


def fake_urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if url.rstrip("/").endswith("/models"):
        return _Resp(json.dumps(ARK_LIST).encode("utf-8"))
    body = json.loads((req.data or b"{}").decode("utf-8"))
    m = body.get("model")
    _seen_test_models.append(m)
    if m in ARK_ACTIVE:
        return _Resp(json.dumps({"choices": [{"message": {"content": "Hi"}}]}).encode("utf-8"))
    raise urllib.error.HTTPError(
        url, 404, "Not Found", {},
        io.BytesIO(ARK_NOT_OPEN_BODY.replace(ARK_UNOPEN_MODEL, m or ARK_UNOPEN_MODEL)
                   .encode("utf-8")))


_orig_urlopen = urllib.request.urlopen
_orig_safe = ai_bp._is_safe_url
urllib.request.urlopen = fake_urlopen
ai_bp._is_safe_url = lambda u: True
server.init_db()
client = server.app.test_client()


def post_test(payload):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client.post("/api/ai/llm/test", json=payload)


try:
    r_bad = post_test({"provider": "doubao", "api_key": "sk-ark-gate-key",
                       "model": "coze-2-2-turbo-261215", "timeout": 5})
    d_bad = r_bad.get_json() or {}
    chk("D1 测试未开通模型：success=False 且标出 model_error / error_code",
        r_bad.status_code == 200 and d_bad.get("success") is False
        and d_bad.get("model_error") is True
        and d_bad.get("error_code") == "model_not_open", d_bad)
    chk("D2 测试失败文案是人话（含开通管理，不含原始英文 JSON）",
        "开通管理" in (d_bad.get("message") or "")
        and "Your account" not in (d_bad.get("message") or "")
        and '"error"' not in (d_bad.get("message") or ""), d_bad.get("message"))
    chk("D3 可用模型只回实测已开通的（没开通的 coze/glm/deepseek-v4-1 不冒充可用）",
        d_bad.get("available_models") == ARK_ACTIVE, d_bad.get("available_models"))
    chk("D4 原始技术串留在 technical_detail（只在需要排查时看）",
        "ModelNotOpen" in (d_bad.get("technical_detail") or "")
        and "HTTP 404" in (d_bad.get("technical_detail") or ""),
        d_bad.get("technical_detail"))
    chk("D5 标题是「该模型未在账号开通」",
        d_bad.get("error_title") == "该模型未在账号开通", d_bad.get("error_title"))

    r_ok = post_test({"provider": "doubao", "api_key": "sk-ark-gate-key",
                      "model": "doubao-seed-2-2-turbo-261215", "timeout": 5})
    d_ok = r_ok.get_json() or {}
    chk("D6 测试已开通模型：成功且可用清单仍是实测已开通的 2 个",
        d_ok.get("success") is True and d_ok.get("model_ok") is True
        and d_ok.get("available_models") == ARK_ACTIVE, d_ok)

    # D8：账号只开通了非内置模型时，raw 厂商清单里仍有内置名，不算「内置清单过期」
    _old_active = list(ARK_ACTIVE)
    ARK_ACTIVE[:] = ["deepseek-v4-flash-ga-260731"]
    try:
        r_alt = post_test({"provider": "doubao", "api_key": "sk-ark-gate-key",
                           "model": "deepseek-v4-flash-ga-260731", "timeout": 5})
        d_alt = r_alt.get_json() or {}
        chk("D8 方舟内置模型仅未开通（厂商清单仍存在）不误报「内置清单已过期」",
            d_alt.get("success") is True and d_alt.get("catalog_stale") is not True
            and "coze-2-2-turbo-261215" not in (d_alt.get("stale_models") or []), d_alt)
    finally:
        ARK_ACTIVE[:] = _old_active

    r_fb = post_test({"provider": "doubao", "api_key": "sk-ark-gate-key",
                      "model": "doubao-seed-2-2-turbo-261215",
                      "fallback_models": ["coze-2-2-turbo-261215"], "timeout": 5})
    d_fb = r_fb.get_json() or {}
    fb = (d_fb.get("fallback_results") or [{}])[0]
    chk("D7 备用模型未开通：备用结果也是人话（不再甩英文 404 JSON）",
        d_fb.get("success") is True and fb.get("ok") is False
        and "开通管理" in (fb.get("message") or "")
        and "Your account" not in (fb.get("message") or ""), fb)
finally:
    urllib.request.urlopen = _orig_urlopen
    ai_bp._is_safe_url = _orig_safe

# ---------- E 前端渲染 ----------
appjs = read(os.path.join(FRONTEND, "js", "app.js"))
test_branch = appjs.split("api('/api/ai/llm/test'", 1)[-1].split("function", 1)[0]
chk("E1 失败分支识别 model_error 并用提醒样式（不是红色故障）",
    "res.model_error === true" in test_branch
    and "(modelErr ? 'warning' : 'error')" in test_branch, test_branch[:300])
chk("E2 失败分支把已开通模型灌进下拉框并自动改选一个可用模型",
    "llmDiscoveredModels = failAvail.slice()" in test_branch
    and "rebuildModelOptions(provider, failAvail[0])" in test_branch)
chk("E3 标题用后端给的 error_title（如「该模型未在账号开通」）",
    "res.error_title" in test_branch)
chk("E4 展示可用模型清单（本账号已开通可用）",
    "本账号已开通可用" in test_branch)
chk("E5 后端 message 已带「备用模型不可用」时前端不再重复拼一遍",
    "msgHasFbBad" in test_branch and "res.message || '').includes('备用模型不可用')" in test_branch)

# ---------- F 方舟模板提示 ----------
hint = PROVIDER_TEMPLATES["doubao"].get("model_hint", "")
chk("F1 方舟模板提示：先开通、从厂商获取会实测已开通模型",
    "开通管理" in hint and "从厂商获取" in hint and "实测" in hint, hint)

print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
if FAILED:
    print("FAILED: " + "; ".join(FAILED))
    sys.exit(1)