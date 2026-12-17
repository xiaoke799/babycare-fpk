#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""厂商预置 / 协议与中转配置门禁（迭代 30，上线前，参照 magpie）。

这一轮解决的是「厂商配置」这一类问题，全部围绕**选了就一定能跑通**：

A 预置结构：每家厂商都标注了协议；跑不通的不许出现在选择列表里
B 地址推导：端点段由协议决定（Anthropic 是 /messages，不是 /chat/completions）
C 模板自洽：每家模板的 api_url 必须等于「按自己的 base_url 推导出来的结果」
D 换厂商：地址跟着新厂商走，不把上一个厂商的地址带过去
E 模型清单：从 /messages 也能推回 /v1/models；自定义厂商只填 Base URL 就能取
F 入口守卫：自定义厂商没填地址时给出「填地址」而不是「HTTPS」的提示

每条关键断言都带负向对照（旧写法在同一输入上会错），避免「改了个看着对的」。
跑法（必须在 app\\backend 下）：
  python verify_ai_provider_presets.py
"""
import io
import json
import os
import sys
import tempfile
import urllib.request

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
FRONTEND = os.path.join(ROOT, "app", "frontend")
JS = os.path.join(FRONTEND, "js", "app.js")
sys.path.insert(0, BACKEND)

TMP = tempfile.mkdtemp(prefix="bc_presets_")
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
    PROVIDER_TEMPLATES, LLM, configure_llm, get_provider_templates,
    get_provider_groups, get_llm_status, llm_usability, encrypt_api_key,
    _derive_api_url,
)

PASS, FAIL = [], []


def ok(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  ✅ %s" % name)
    else:
        FAIL.append(name)
        print("  ❌ %s %s" % (name, detail))


def read(p):
    return io.open(p, encoding="utf-8").read()


def main():
    print("=" * 68)
    print("厂商预置 / 协议与中转配置门禁 verify_ai_provider_presets.py")
    print("=" * 68)
    engine_src = read(os.path.join(BACKEND, "ai_engine.py"))
    bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))
    js_src = read(JS)

    # ---------------- A 预置结构 ----------------
    print("\nA 预置结构")
    protos = {pid: t.get("protocol") for pid, t in PROVIDER_TEMPLATES.items()}
    ok("A1 每家厂商都标注了协议", all(v in ("openai", "anthropic") for v in protos.values()),
       protos)
    ok("A2 Anthropic 标记为不可选（跑不通就不摆在列表里）",
       PROVIDER_TEMPLATES["anthropic"].get("selectable") is False)
    ok("A3 模板里写清了撤下原因与恢复条件",
       "恢复条件" in engine_src and "从来没跑通过" in engine_src)
    tpls = get_provider_templates()
    ok("A4 可选厂商里没有 anthropic", "anthropic" not in tpls, sorted(tpls))
    groups = {g["id"]: g["providers"] for g in get_provider_groups()}
    ok("A5 分组里也不含 anthropic", all("anthropic" not in v for v in groups.values()), groups)
    ok("A6 新增聚合平台分组，OpenRouter 在其中",
       "openrouter" in groups.get("relay", []) and "custom" in groups.get("relay", []), groups)
    ok("A7 本地部署组只剩本地服务",
       groups.get("local") == ["ollama", "lmstudio"], groups.get("local"))
    or_t = PROVIDER_TEMPLATES["openrouter"]
    ok("A8 OpenRouter 默认模型真的在自己的清单里",
       or_t["default_model"] in or_t["models"], or_t["models"])
    ok("A9 OpenRouter 模型名是 vendor/model 形状（不是照抄直连厂商名）",
       all("/" in m for m in or_t["models"]), or_t["models"])
    ok("A10 选择列表里每家的 models 都非空（custom 例外，靠用户填/从厂商取）",
       all(tpls[p]["models"] for p in tpls if p != "custom"),
       {p: len(tpls[p]["models"]) for p in tpls})
    ok("A11 custom 的说明里点明「只填 Base URL」",
       "只填 Base URL" in PROVIDER_TEMPLATES["custom"]["model_hint"])
    ok("A12 前端有 OpenRouter 的取 Key 链接", "openrouter: 'https://openrouter.ai/keys'" in js_src)
    go_t = PROVIDER_TEMPLATES.get("opencode-go", {})
    zen_t = PROVIDER_TEMPLATES.get("opencode-zen", {})
    ok("A13 聚合平台组新增 OpenCode Go / Zen（参照 magpie relay 分组）",
       "opencode-go" in groups.get("relay", []) and "opencode-zen" in groups.get("relay", []),
       groups)
    ok("A14 OpenCode Go / Zen 地址与官方 /models 一致",
       go_t.get("base_url") == "https://opencode.ai/zen/go/v1"
       and go_t.get("api_url") == "https://opencode.ai/zen/go/v1/chat/completions"
       and zen_t.get("base_url") == "https://opencode.ai/zen/v1"
       and zen_t.get("api_url") == "https://opencode.ai/zen/v1/chat/completions",
       {"go": go_t.get("api_url"), "zen": zen_t.get("api_url")})
    ok("A15 OpenCode 默认模型都在自己的清单里",
       go_t.get("default_model") in go_t.get("models", [])
       and zen_t.get("default_model") in zen_t.get("models", []),
       {"go": go_t.get("models"), "zen": zen_t.get("models")})
    ok("A16 前端有 OpenCode 两家的取 Key 链接",
       "'opencode-go': 'https://opencode.ai/auth'" in js_src
       and "'opencode-zen': 'https://opencode.ai/auth'" in js_src)
    new_common = ["google", "xai", "mistral", "groq", "minimax", "stepfun",
                  "baidu-qianfan", "tencent-cloud", "xiaomi",
                  "siliconflow", "modelscope", "nvidia", "together", "fireworks"]
    ok("A17 常用国内外厂商已补齐（14 家）",
       all(p in PROVIDER_TEMPLATES and p in tpls for p in new_common),
       [p for p in new_common if p not in tpls])
    ok("A18 常用厂商已分到国际/国内/聚合三组",
       all(p in groups.get("international", []) for p in ("google", "xai", "mistral", "groq"))
       and all(p in groups.get("china", []) for p in ("minimax", "stepfun", "baidu-qianfan",
                                                      "tencent-cloud", "xiaomi"))
       and all(p in groups.get("relay", []) for p in ("siliconflow", "modelscope", "nvidia",
                                                      "together", "fireworks")),
       groups)
    ok("A19 常用厂商默认模型都在自己清单里",
       all(PROVIDER_TEMPLATES[p]["default_model"] in PROVIDER_TEMPLATES[p]["models"]
           for p in new_common))
    ok("A20 前端有常用厂商的取 Key 链接",
       all("%s: '" % p in js_src or "'%s': '" % p in js_src for p in new_common),
       [p for p in new_common if p not in js_src])

    # ---------------- B 地址推导（协议） ----------------
    print("\nB 地址推导")
    ok("B1 DeepSeek base_url 带 /v1 → 只出现一段 /v1",
       _derive_api_url("https://api.deepseek.com/v1", "deepseek")
       == "https://api.deepseek.com/v1/chat/completions")
    ok("B2 负向对照：旧 f-string 写法在同一输入上得到 /v1/v1",
       "https://api.deepseek.com/v1"
       + "/v1/chat/completions" != _derive_api_url("https://api.deepseek.com/v1", "deepseek"))
    ok("B3 Anthropic base_url 带 /v1 → /v1/messages（不是 chat/completions）",
       _derive_api_url("https://api.anthropic.com/v1", "anthropic")
       == "https://api.anthropic.com/v1/messages",
       _derive_api_url("https://api.anthropic.com/v1", "anthropic"))
    ok("B4 负向对照：旧规则对 Anthropic 会拼成 chat/completions",
       _derive_api_url("https://api.anthropic.com/v1", "anthropic")
       != "https://api.anthropic.com/v1/chat/completions")
    ok("B5 Anthropic 完整端点原样保留",
       _derive_api_url("https://api.anthropic.com/v1/messages", "anthropic")
       == "https://api.anthropic.com/v1/messages")
    ok("B6 显式传 protocol 也能覆盖厂商默认（中转可用）",
       _derive_api_url("https://relay.example.com/v1", "custom", protocol="anthropic")
       == "https://relay.example.com/v1/messages")
    ok("B7 裸域名补 /v1/chat/completions",
       _derive_api_url("https://relay.example.com", "custom")
       == "https://relay.example.com/v1/chat/completions")
    ok("B8 已带完整端点的不再拼第二段",
       _derive_api_url("https://x.com/v1/chat/completions", "custom")
       == "https://x.com/v1/chat/completions")
    ok("B9 Ollama 走 /api/chat",
       _derive_api_url("http://localhost:11434", "ollama") == "http://localhost:11434/api/chat")
    ok("B10 火山方舟 /api/v3 只补端点段",
       _derive_api_url("https://ark.cn-beijing.volces.com/api/v3", "doubao")
       == "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
    ok("B11 空地址不炸", _derive_api_url("", "custom") == "")
    ok("B12 OpenCode 两家 base_url 推导出 /chat/completions",
       _derive_api_url("https://opencode.ai/zen/go/v1", "opencode-go")
       == "https://opencode.ai/zen/go/v1/chat/completions"
       and _derive_api_url("https://opencode.ai/zen/v1", "opencode-zen")
       == "https://opencode.ai/zen/v1/chat/completions")
    ok("B13 Gemini 的 /v1beta/openai 端点不再多补一段 /v1",
       _derive_api_url("https://generativelanguage.googleapis.com/v1beta/openai", "google")
       == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
       _derive_api_url("https://generativelanguage.googleapis.com/v1beta/openai", "google"))

    # ---------------- C 模板自洽 ----------------
    print("\nC 模板自洽（derive(base_url) 必须等于模板 api_url）")
    bad = []
    for pid, t in PROVIDER_TEMPLATES.items():
        if not t.get("base_url"):
            continue
        got = _derive_api_url(t["base_url"], pid)
        if got != t.get("api_url"):
            bad.append("%s: derive=%s template=%s" % (pid, got, t.get("api_url")))
    ok("C1 全部 %d 家模板自洽" % len(PROVIDER_TEMPLATES), not bad, "；".join(bad))
    ok("C2 负向对照：Anthropic 在旧规则下不自洽（模板 /messages，推导 /chat/completions）",
       PROVIDER_TEMPLATES["anthropic"]["api_url"].endswith("/messages"))

    # ---------------- D 换厂商：地址跟随 ----------------
    print("\nD 换厂商时地址跟随")
    configure_llm({"provider": "deepseek",
                   "api_url": "https://api.deepseek.com/v1/chat/completions",
                   "base_url": "https://api.deepseek.com/v1",
                   "model": "deepseek-flash", "api_key": "k1", "consent_cloud": True})
    ok("D1 DeepSeek 配置落成", LLM["api_url"] == "https://api.deepseek.com/v1/chat/completions",
       LLM["api_url"])
    # 只换厂商、不带地址（脚本/旧前端/自定义厂商都可能这样）
    configure_llm({"provider": "kimi", "model": "kimi-k3"})
    ok("D2 只给 provider 时地址跟着换到新厂商",
       LLM["api_url"] == "https://api.moonshot.cn/v1/chat/completions", LLM["api_url"])
    ok("D3 负向对照：旧逻辑会把 deepseek 的地址留下来",
       LLM["api_url"] != "https://api.deepseek.com/v1/chat/completions")
    # 用户真填过自定义地址 → 不许被模板覆盖
    configure_llm({"provider": "qwen", "model": "qwen-turbo",
                   "api_url": "https://my-proxy.example.com/v1/chat/completions",
                   "base_url": "https://my-proxy.example.com/v1"})
    configure_llm({"provider": "qwen", "model": "qwen-turbo"})
    ok("D4 用户自填的代理地址不会被模板覆盖",
       LLM["api_url"] == "https://my-proxy.example.com/v1/chat/completions", LLM["api_url"])
    # 自定义厂商：只填 base_url
    configure_llm({"provider": "custom", "model": "relay-model",
                   "api_url": "", "base_url": "https://relay.example.com/v1", "api_key": "k2"})
    ok("D5 自定义厂商只填 Base URL 就能推出对话地址",
       LLM["api_url"] == "https://relay.example.com/v1/chat/completions", LLM["api_url"])

    # ---------------- E 模型清单地址 ----------------
    print("\nE 「从厂商获取」地址推导")
    ok("E1 chat/completions → /v1/models",
       ai_bp._models_url_from("https://api.deepseek.com/v1/chat/completions")
       == "https://api.deepseek.com/v1/models")
    ok("E2 /messages 也剥掉 → /v1/models（不再拼成 /v1/messages/models）",
       ai_bp._models_url_from("https://api.anthropic.com/v1/messages")
       == "https://api.anthropic.com/v1/models",
       ai_bp._models_url_from("https://api.anthropic.com/v1/messages"))
    ok("E3 负向对照：旧实现只剥 chat/completions，会得到 /v1/messages/models",
       "https://api.anthropic.com/v1/messages".rstrip("/") + "/models"
       != ai_bp._models_url_from("https://api.anthropic.com/v1/messages"))
    ok("E4 空地址返回空串（调用方按取不到处理）", ai_bp._models_url_from("") == "")

    # ---------------- F 端到端：自定义厂商只给 Base URL 取模型 ----------------
    print("\nF 端点行为（假 HTTP）")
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
        if "opencode.ai" in url:
            return _Resp(json.dumps({"data": [
                {"id": "deepseek-v4.1-flash", "api": {"chat-completions": {}}},
                {"id": "claude-opus-5", "api": {"messages": {}}},
                {"id": "gpt-6-luna", "api": {"responses": {}}},
                {"id": "text-embedding-3-small", "api": {"embeddings": {}}},
            ]}).encode())
        if url.endswith("/v1/models"):
            return _Resp(json.dumps({"data": [{"id": "relay-a"}, {"id": "relay-b"},
                                              {"id": "text-embedding-3-large"}]}).encode())
        return _Resp(b"{}")

    _orig_open, _orig_safe = urllib.request.urlopen, ai_bp._is_safe_url
    urllib.request.urlopen = fake_urlopen
    ai_bp._is_safe_url = lambda u: True
    try:
        server.init_db()
        client = server.app.test_client()
        with client.session_transaction() as sess:
            sess["authenticated"] = True

        r = client.post("/api/ai/llm/models", json={
            "provider": "custom",
            "api_url": "",
            "base_url": "https://relay.example.com/v1",
            "api_key": "sk-test",
        })
        body = r.get_json() or {}
        ok("F1 只填 Base URL 也能取到模型清单", body.get("success") is True, body)
        ok("F2 请求打到了推导出来的 /v1/models",
           any(u == "https://relay.example.com/v1/models" for u in seen), seen)
        ok("F3 取回的清单滤掉了向量模型",
           body.get("models") == ["relay-a", "relay-b"], body.get("models"))
        ok("F4 负向对照：不再回「请先填写 API 地址」",
           "请先填写 API 地址" not in str(body.get("message") or ""), body.get("message"))

        # 什么都没填时仍要老实报错，不能假装成功
        seen.clear()
        r2 = client.post("/api/ai/llm/models", json={"provider": "custom", "api_key": "sk-test"})
        b2 = r2.get_json() or {}
        ok("F5 地址真没填时明确要求填地址（不是静默成功）",
           b2.get("success") is False and "请先填写 API 地址" in str(b2.get("message")),
           b2.get("message"))
        ok("F6 没填地址时一个请求都不该发出去", seen == [], seen)

        # OpenCode Zen：/models 带 api 元数据，只留本应用能走的 chat-completions
        seen.clear()
        r_oc = client.post("/api/ai/llm/models", json={
            "provider": "opencode-zen", "api_key": "sk-test"})
        b_oc = r_oc.get_json() or {}
        ok("F7 OpenCode Zen 取模型清单支持 /zen/v1/models",
           any(u == "https://opencode.ai/zen/v1/models" for u in seen), seen)
        ok("F8 OpenCode Zen 只留 chat-completions 模型（滤掉 messages/responses/embeddings）",
           b_oc.get("models") == ["deepseek-v4.1-flash"], b_oc.get("models"))
    finally:
        urllib.request.urlopen, ai_bp._is_safe_url = _orig_open, _orig_safe

    # ---------------- G 入口守卫 ----------------
    print("\nG llm_usability 提示")
    LLM.update({"provider": "custom", "api_url": "", "base_url": "", "model": "m1",
                "api_key": encrypt_api_key("k3"), "consent_cloud": True})
    usable, reason, need = llm_usability()
    ok("G1 自定义厂商没填地址 → 明确让去填地址",
       usable is False and "API 地址" in reason, reason)
    ok("G2 负向对照：不再误报成 HTTPS 问题", "HTTPS" not in reason, reason)
    ok("G3 这类问题属于「去设置就能解决」", need is True)
    LLM["base_url"] = "https://relay.example.com/v1"
    LLM["api_url"] = "https://relay.example.com/v1/chat/completions"
    usable2, reason2, _ = llm_usability()
    ok("G4 填了 Base URL 后判为可用", usable2 is True, reason2)

    # ---------------- H 状态回填 ----------------
    print("\nH 设置页回填")
    st = get_llm_status()
    ok("H1 status 带上 base_url/api_url", st.get("base_url") == "https://relay.example.com/v1"
       and st.get("api_url", "").endswith("/chat/completions"), st.get("base_url"))
    ok("H2 status 仍能给出 provider_name", st.get("provider_name") == "自定义 (OpenAI 兼容)",
       st.get("provider_name"))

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
