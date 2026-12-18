#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「从厂商获取模型清单」门禁。

背景（2026-12-16，参照 magpie）：
  magpie 的取向是「清单以厂商为准」—— 有 Key 就直接问厂商它服务哪些模型，
  只有厂商没有清单接口时才用目录兜底。我们这边相反：模型下拉框是**写死的内置名单**，
  厂商上新模型、给旧模型改名，用户既看不到也没处选（2026-10-05 DeepSeek 改名事件
  就是整份清单过期，改完还得靠用户手填）。
  更糟的是手填也存不住：`_resolve_model_choice` 的注释写着「查的是合并后的清单
  （内置 + 自定义）」，实现却只查内置清单 —— 用户挑的模型一点保存就被**静默**
  换成默认模型，界面还显示他选的那个。

判据：
  A. 静态接线：过滤函数在 ai_engine（可单测）、端点挂 require_admin 且走 SSRF 白名单、
     discovered_models 在「模型存在性收口」之前落进内存
  B. 过滤：厂商清单里的向量/语音/生图模型不混进「模型名称」下拉
  C. 模型名收口：自定义/厂商发现清单里的模型不再被回落（含负向对照）
  D. 端点行为：取到→remote；取不到→内置兜底且说明原因；坏地址/坏厂商被拦；
     取到的清单要落盘（下次打开设置页还在）
  E. 状态回填：get_llm_status 带上 discovered_models
  F. 前端：有「从厂商获取」按钮、拼接下拉时保留当前选中值、模型被回落时提示

跑法：
  python verify_llm_model_discovery.py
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

TMP_DIR = tempfile.mkdtemp(prefix="babycare_model_disc_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP_DIR, "logs")

# Windows 没有 fcntl，先打桩再 import server（与 verify_diag_endpoints 一致）
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import blueprints.ai as ai_bp  # noqa: E402
from ai_engine import (  # noqa: E402
    PROVIDER_TEMPLATES, LLM, configure_llm, filter_chat_models,
    get_llm_status, _normalize_discovered_models, _resolve_model_choice,
)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


# ==================== A 静态接线 ====================
engine_src = read(os.path.join(BACKEND, "ai_engine.py"))
bp_src = read(os.path.join(BACKEND, "blueprints", "ai.py"))
impl = bp_src.split("@bp.route('/api/ai/llm/models'", 1)

chk("A1 过滤函数在 ai_engine（不依赖 Flask，可单测）",
    "def filter_chat_models(" in engine_src and "def _normalize_discovered_models(" in engine_src)
chk("A2 端点存在且挂 require_admin", len(impl) == 2 and "@require_admin" in impl[1][:200])
chk("A3 端点走同一套 SSRF 白名单（不新开口子）",
    len(impl) == 2 and "if not _is_safe_url(api_url):" in impl[1][:2600])
chk("A4 端点真的向厂商取清单并过滤",
    len(impl) == 2 and "_list_remote_models(" in impl[1] and "filter_chat_models(" in impl[1])
chk("A5 取到的清单会写进 LLM 并落盘（下次打开还在）",
    len(impl) == 2 and "remember_discovered_models(provider, chat_models)" in impl[1]
    and "_save_llm_config(cfg)" in impl[1])
# 顺序很关键：清单要在「模型名存在性收口」之前进内存，否则刚获取的模型一保存就被回落
cfg_fn = engine_src.split("def configure_llm(", 1)[-1]
chk("A6 discovered_models 在模型存在性收口之前落内存",
    0 <= cfg_fn.find("LLM['discovered_models'] = dm") < cfg_fn.find("_resolve_model_choice(cur_provider"))
chk("A7 前端有「从厂商获取」入口与备用模型候选",
    'id="llmFetchModelsBtn"' in read(os.path.join(FRONTEND, "index.html"))
    and 'id="llmFallbackOptions"' in read(os.path.join(FRONTEND, "index.html")))

# ==================== B 过滤 ====================
raw = ["gpt-5.4-mini", "gpt-5.5", "text-embedding-3-large", "whisper-1",
       "tts-1-hd", "dall-e-3", "gpt-5.4-mini"]
out = filter_chat_models(raw)
chk("B1 只留能聊天的模型（向量/语音/生图被剔）",
    out == ["gpt-5.4-mini", "gpt-5.5"], out)
chk("B2 去重且保序（顺序就是厂商给的顺序）", out == list(dict.fromkeys(out)), out)
pure = ["kimi-k3", "kimi-k2", "moonshot-v1-8k"]
chk("B3 负向对照：全是聊天模型时一个都不许被剔",
    filter_chat_models(pure) == pure, filter_chat_models(pure))
chk("B4 清单上限 80（不能让几百个名字进配置文件）",
    len(filter_chat_models(["m%d" % i for i in range(300)])) == 80)
chk("B5 空/脏输入不炸", filter_chat_models([None, "", "  ", 3]) == ["3"],
    filter_chat_models([None, "", "  ", 3]))
# 2026-12-17：方舟 /models 实际返回（用户手机截图里 50 个的头部）混着生图/生视频/3D/翻译，
# 「从厂商获取」的下拉框必须只留能聊天的（否则家长要在一屏 seedream/seedance 里找模型）。
ark_raw = ["deepseek-v4-1-flash-economy-261214", "deepseek-v4-1-flash-261214",
           "coze-2-2-turbo-261215", "doubao-seed-2-2-turbo-261215", "glm-5-4-261123",
           "doubao-seed-audio-1-5-261128", "doubao-seedance-2-5-flash-261115",
           "kimi-k3-1-pro-261024", "doubao-seedream-5-5-261028",
           "deepseek-v4-1-flash-economy-261017", "doubao-seed3d-2-0-260328",
           "doubao-seed-world-1-0-preview-261215", "doubao-embedding-vision-251215",
           "doubao-seed-translation-250915"]
ark_chat = filter_chat_models(ark_raw)
chk("B8 方舟清单只留聊天模型（生图/生视频/3D/世界/向量/翻译被剔）",
    ark_chat == ["deepseek-v4-1-flash-economy-261214", "deepseek-v4-1-flash-261214",
                 "coze-2-2-turbo-261215", "doubao-seed-2-2-turbo-261215", "glm-5-4-261123",
                 "kimi-k3-1-pro-261024", "deepseek-v4-1-flash-economy-261017"], ark_chat)
norm, changed, _why = _normalize_discovered_models({"openai": raw, "不存在的厂商": ["x"]})
chk("B6 归一：未知厂商被丢掉、当前厂商被过滤保存",
    list(norm.keys()) == ["openai"] and "text-embedding-3-large" not in norm["openai"], norm)
chk("B7 归一后类型非法一律清空（不把脏值写进配置）",
    _normalize_discovered_models("oops")[0] == {})

# ==================== C 模型名收口（本轮修的 bug） ====================
configure_llm({"provider": "openai", "model": "gpt-5.4-mini", "consent_cloud": True})
LLM["custom_models"] = {"openai": ["my-house-model"]}
LLM["discovered_models"] = {"openai": ["gpt-6-fresh"]}

m, ch, _ = _resolve_model_choice("openai", "gpt-5.4-mini")
chk("C1 内置模型照旧通过", (m, ch) == ("gpt-5.4-mini", False), (m, ch))
m, ch, why = _resolve_model_choice("openai", "my-house-model")
chk("C2 用户自填的自定义模型不再被回落", (m, ch) == ("my-house-model", False), (m, ch, why))
m, ch, why = _resolve_model_choice("openai", "gpt-6-fresh")
chk("C3 从厂商获取到的模型不再被回落", (m, ch) == ("gpt-6-fresh", False), (m, ch, why))
m, ch, why = _resolve_model_choice("openai", "完全不存在的模型")
chk("C4 真不存在的模型仍然回落默认（负向：不能什么都放行）",
    m == PROVIDER_TEMPLATES["openai"]["default_model"] and ch, (m, ch, why))
# 负向对照：把两个来源清空后，同一个自定义模型必须被判"不在清单里"
LLM["custom_models"], LLM["discovered_models"] = {}, {}
m2, ch2, _ = _resolve_model_choice("openai", "my-house-model")
chk("C5 负向对照：清空自定义清单后同一个模型会被回落（证明 C2 靠的是这次改动）",
    ch2 and m2 == PROVIDER_TEMPLATES["openai"]["default_model"], (m2, ch2))
LLM["custom_models"] = {"openai": ["my-house-model"]}
LLM["discovered_models"] = {"openai": ["gpt-6-fresh"]}

# ==================== 假 HTTP ====================
class _Resp:
    def __init__(self, body):
        self._b = body

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


OPENAI_LIST = {
    "data": [
        {"id": "gpt-5.5"},
        {"id": "gpt-5.4-mini"},
        {"id": "text-embedding-3-large"},
        {"id": "whisper-1"},
    ]
}


ARK_LIST = {
    "data": [
        {"id": "doubao-seed-2-2-turbo-261215"},
        {"id": "coze-2-2-turbo-261215"},
        {"id": "deepseek-v4-flash-ga-260731"},
        {"id": "glm-5-4-261123"},
        {"id": "doubao-seedream-5-5-261028"},
    ]
}
ARK_ACTIVE = {"doubao-seed-2-2-turbo-261215", "deepseek-v4-flash-ga-260731"}


def fake_urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    if "/bad/" in url:
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {},
                                     io.BytesIO(b'{"error":"invalid api key"}'))
    if "/moonshot/" in url:
        return _Resp(json.dumps({"models": [{"name": "kimi-k3"}, {"name": "kimi-k2"}]}).encode())
    if "/empty/" in url:
        return _Resp(json.dumps({}).encode())
    if "/alltimeout/" in url:
        if url.rstrip("/").endswith("/models"):
            return _Resp(json.dumps({"data": [{"id": "slow-a"}, {"id": "slow-b"}]}).encode())
        raise urllib.error.URLError("timed out")
    if "/html200/" in url:
        if url.rstrip("/").endswith("/models"):
            return _Resp(json.dumps({"data": [{"id": "html-login-model"}]}).encode())
        # 网关/captive 门户返回 HTTP 200 的登录页：不能误判成模型可用
        return _Resp(b"<html><body>Please login</body></html>")
    if "/flaky/" in url:
        if url.rstrip("/").endswith("/models"):
            return _Resp(json.dumps({"data": [{"id": "fast-ok"}, {"id": "dead-404"},
                                              {"id": "body-err"}, {"id": "slow-timeout"}]}).encode())
        body = json.loads((req.data or b"{}").decode("utf-8"))
        m = body.get("model")
        if m == "fast-ok":
            return _Resp(json.dumps({"choices": [{"message": {"content": "Hi"}}]}).encode())
        if m == "body-err":
            # HTTP 200 但正文是 error（网关常见假成功），必须判不可用而不是 active
            return _Resp(json.dumps({"error": {"code": "ModelNotOpen", "message": "not activated"}}).encode())
        if m == "slow-timeout":
            raise urllib.error.URLError("timed out")
        raise urllib.error.HTTPError(
            url, 404, "Not Found", {},
            io.BytesIO(json.dumps({"error": {"code": "ModelNotOpen"}}).encode()))
    if "ark.cn-beijing.volces.com" in url:
        if url.rstrip("/").endswith("/models"):
            return _Resp(json.dumps(ARK_LIST).encode())
        body = json.loads((req.data or b"{}").decode("utf-8"))
        if body.get("model") in ARK_ACTIVE:
            return _Resp(json.dumps({"choices": [{"message": {"content": "Hi"}}]}).encode())
        raise urllib.error.HTTPError(
            url, 404, "Not Found", {},
            io.BytesIO(json.dumps({"error": {"code": "ModelNotOpen",
                                             "message": "not activated"}}).encode()))
    return _Resp(json.dumps(OPENAI_LIST).encode())


_orig_urlopen = urllib.request.urlopen
_orig_safe = ai_bp._is_safe_url
urllib.request.urlopen = fake_urlopen
ai_bp._is_safe_url = lambda u: True   # 离线环境不解析 DNS

server.init_db()
client = server.app.test_client()


def post_models(payload):
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client.post("/api/ai/llm/models", json=payload)


# ==================== D 端点行为 ====================
configure_llm({"provider": "openai", "api_key": "sk-test-key", "model": "gpt-5.4-mini",
               "consent_cloud": True})
LLM["discovered_models"] = {}

r = post_models({"provider": "openai", "api_url": "https://api.example.com/v1/chat/completions"})
d = r.get_json()
chk("D1 取到清单：success/source=models 齐全",
    r.status_code == 200 and d.get("success") and d.get("source") == "remote", d)
chk("D2 返回的正是厂商现在提供的聊天模型",
    d.get("models") == ["gpt-5.5", "gpt-5.4-mini"], d.get("models"))
chk("D3 非聊天模型不混进下拉（向量/语音被剔掉）",
    "text-embedding-3-large" not in (d.get("models") or [])
    and "whisper-1" not in (d.get("models") or []), d.get("models"))
chk("D4 不传 api_key 时用已保存的那把（不逼用户再粘一次）",
    d.get("success") is True, d)

conn = sqlite3.connect(TMP_DB)
row = conn.execute("SELECT value FROM app_settings WHERE key='llm_config'").fetchone()
saved = json.loads(row[0]) if row else {}
chk("D5 清单落盘（重启/多 worker 后设置页还认得这个模型）",
    (saved.get("discovered_models") or {}).get("openai") == ["gpt-5.5", "gpt-5.4-mini"], saved)
conn.close()

d401 = post_models({"provider": "openai", "api_url": "https://api.example.com/bad/v1/chat/completions"}).get_json()
chk("D6 401：明确判失败，不冒充成功", d401.get("success") is False, d401)
chk("D7 401：仍返回内置推荐（界面不至于空着没得选）",
    d401.get("source") == "builtin" and d401.get("models") == PROVIDER_TEMPLATES["openai"]["models"],
    d401.get("source"))
chk("D8 401：提示里说明为什么取不到（不要只说「失败」）",
    "401" in (d401.get("message") or "") or "/models" in (d401.get("message") or ""),
    d401.get("message"))

d_moon = post_models({"provider": "kimi", "api_url": "https://api.example.com/moonshot/v1/chat/completions",
                      "api_key": "sk-x"}).get_json()
chk("D9 另一种清单形状（models[].name）也认得",
    d_moon.get("models") == ["kimi-k3", "kimi-k2"], d_moon.get("models"))
# 2026-12-17：取别家清单是「按厂商合并」，不能把之前 openai 那份抹掉（以前是整体替换）
chk("D9b 取 kimi 的清单不会抹掉 openai 已记住的清单（按厂商合并）",
    (LLM.get("discovered_models") or {}).get("openai") == ["gpt-5.5", "gpt-5.4-mini"]
    and (LLM.get("discovered_models") or {}).get("kimi") == ["kimi-k3", "kimi-k2"],
    LLM.get("discovered_models"))

d_empty = post_models({"provider": "openai", "api_url": "https://api.example.com/empty/v1/chat/completions"}).get_json()
chk("D10 厂商返回空结构：退回内置推荐并说明",
    d_empty.get("success") is False and d_empty.get("models"), d_empty)

chk("D11 不支持的厂商 → 400",
    post_models({"provider": "nope"}).status_code == 400)
chk("D12 本地厂商不在这里取（交给各自的检测入口）",
    post_models({"provider": "ollama"}).get_json().get("source") == "builtin")

# 2026-12-17：方舟 /models 会把没开通的模型一起列出来；从厂商获取时必须实测并只留已开通的
d_ark = post_models({"provider": "doubao",
                     "api_url": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
                     "api_key": "sk-x"}).get_json()
chk("D14 方舟清单只保留账号已开通的聊天模型",
    d_ark.get("models") == ["doubao-seed-2-2-turbo-261215", "deepseek-v4-flash-ga-260731"],
    d_ark.get("models"))
chk("D15 返回已开通筛选标记与隐藏数量",
    d_ark.get("availability_filtered") is True
    and d_ark.get("hidden_unavailable_count") == 2
    and d_ark.get("all_models") == ["doubao-seed-2-2-turbo-261215", "coze-2-2-turbo-261215",
                                    "deepseek-v4-flash-ga-260731", "glm-5-4-261123"],
    d_ark)
chk("D16 只把已开通的模型写进 discovered_models",
    (LLM.get("discovered_models") or {}).get("doubao")
    == ["doubao-seed-2-2-turbo-261215", "deepseek-v4-flash-ga-260731"],
    LLM.get("discovered_models"))

# 账号一个模型都没开通：active 为空时不能把整份未开通清单当成功返回
_old_ark_active = set(ARK_ACTIVE)
ARK_ACTIVE.clear()
try:
    d_ark_none = post_models({
        "provider": "doubao",
        "api_url": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        "api_key": "sk-x"}).get_json()
finally:
    ARK_ACTIVE.update(_old_ark_active)
chk("D18 方舟账号一个模型都没开通：不冒充成功、不返回未开通清单，并提示去开通管理",
    d_ark_none.get("success") is False and d_ark_none.get("source") == "remote"
    and d_ark_none.get("models") == []
    and d_ark_none.get("availability_filtered") is True
    and "开通管理" in (d_ark_none.get("message") or ""), d_ark_none)

# 实测只隐藏「明确不可用」的；超时等未知结果必须保留，不能因为同批有可用模型就把慢模型误删
d_flaky = post_models({"provider": "custom", "api_url": "https://api.example.com/flaky/v1/chat/completions",
                       "api_key": "sk-x"}).get_json()
chk("D17 探测超时/未知的模型保留；HTTP 404 与 200 正文 error 的明确不可用都隐藏",
    d_flaky.get("models") == ["fast-ok", "slow-timeout"]
    and d_flaky.get("hidden_unavailable_count") == 2
    and d_flaky.get("all_models") == ["fast-ok", "dead-404", "body-err", "slow-timeout"],
    d_flaky)

# 整批探测都是超时/网络异常：没有任何可用性结论，不能冒充“已实测”或隐藏任何模型
d_to = post_models({"provider": "custom", "api_url": "https://api.example.com/alltimeout/v1/chat/completions",
                    "api_key": "sk-x"}).get_json()
chk("D19 全部探测超时：原样保留清单、不标已实测、不隐藏，并说明可用性未确认",
    d_to.get("success") is True
    and d_to.get("models") == ["slow-a", "slow-b"]
    and d_to.get("availability_filtered") is False
    and d_to.get("probe_inconclusive") is True
    and d_to.get("hidden_unavailable_count") == 0
    and "未逐个确认" in (d_to.get("message") or ""), d_to)

# 网关返回 200 HTML 登录页：不是有效模型响应，必须按「探测无结论」处理而不是标已实测可用
d_html = post_models({"provider": "custom", "api_url": "https://api.example.com/html200/v1/chat/completions",
                      "api_key": "sk-x"}).get_json()
chk("D20 探测返回 HTTP 200 网页/无 choices JSON：不冒充可用，按未确认处理并保留清单",
    d_html.get("success") is True
    and d_html.get("models") == ["html-login-model"]
    and d_html.get("availability_filtered") is False
    and d_html.get("probe_inconclusive") is True
    and "未逐个确认" in (d_html.get("message") or ""), d_html)

# SSRF：恢复真实白名单再打一次元数据地址
ai_bp._is_safe_url = _orig_safe
r_ssrf = post_models({"provider": "openai", "api_url": "http://169.254.169.254/v1/chat/completions"})
chk("D13 内网/元数据地址被拦（SSRF 白名单没有被新端点绕过）",
    r_ssrf.status_code == 400, r_ssrf.status_code)
ai_bp._is_safe_url = lambda u: True

# ==================== E 状态回填 ====================
st = get_llm_status()
chk("E1 状态接口带出 discovered_models（设置页回填的唯一来源）",
    st.get("discovered_models") == ["gpt-5.5", "gpt-5.4-mini"], st.get("discovered_models"))
chk("E2 已保存的模型不会因为回填而变成默认模型",
    st.get("model") == "gpt-5.4-mini", st.get("model"))

# ==================== F 前端 ====================
appjs = read(os.path.join(FRONTEND, "js", "app.js"))
chk("F1 下拉框统一由 rebuildModelOptions 拼（三个来源合并）",
    "function rebuildModelOptions(" in appjs
    and "(llmDiscoveredModels || []).forEach(push)" in appjs)
chk("F2 当前选中的模型一定留在下拉里（否则保存会把它换掉）",
    "push(prev);   // 兜底：选中值必须留得住" in appjs)
chk("F3 「从厂商获取」按钮接上了请求与回填",
    "function fetchLLMModels(" in appjs and "'/api/ai/llm/models'" in appjs
    and "fetchModelsBtn.addEventListener('click', fetchLLMModels)" in appjs)
chk("F4 模型被后端回落时必须提示（不能静默换模型）",
    "不在厂商清单里，已改为" in appjs)
chk("F5 获取到厂商清单后下拉以厂商清单为准（不混入内置未开通模型）",
    "if (!(llmDiscoveredModels || []).length)" in appjs)
chk("F6 「从厂商获取」单独延长请求超时（实测几十个模型时不被前端 30s 默认超时打断）",
    "timeout: 120000" in appjs and "timeout: requestTimeout" in appjs
    and "fetchWithTimeout(fullUrl, mergedOpts, timeoutMs)" in appjs)
chk("F7 提示语对通用厂商说「实测可用」而不是「已开通」",
    "已实测可用 " in appjs)
chk("F8 自定义模型标签渲染前转义（模型名来自用户/厂商，防 XSS）",
    "const safeModel = escapeHtml(model);" in appjs
    and '<span class="llm-custom-model-name">${safeModel}</span>' in appjs)
chk("F9 实测全不可用时不退回内置未开通模型，清空下拉并保留去开通管理的提示",
    "const filteredEmpty = res.source === 'remote'" in appjs
    and "暂无可用模型（请到厂商控制台开通后重试）" in appjs
    and "(res.message || '该账号暂无已开通可用模型')" in appjs
    and "hint.textContent = filteredEmpty" in appjs)
chk("F10 获取清单成功但原选中模型不在可用清单时自动改选并提示",
    "if (!models.includes(prevModel))" in appjs
    and "const switchedFrom = (prevModel && pick && prevModel !== pick) ? prevModel : '';" in appjs
    and "原模型 ' + switchedFrom + ' 不在可用清单，已改选" in appjs)
chk("F11 移除自定义模型兼容特殊字符（不用 querySelector 拼 value）",
    "Array.from(modelSelect.options).find(o => o.value === modelName)" in appjs
    and 'modelSelect.querySelector(`option[value="${modelName}"]`)' not in appjs)
chk("F12 全部探测未确认时前端不写「已实测」，而是说明可用性未确认",
    "const probeUnconfirmed = res.probe_inconclusive === true;" in appjs
    and "可用性未确认（探测超时，已保留全部） " in appjs)

urllib.request.urlopen = _orig_urlopen
ai_bp._is_safe_url = _orig_safe

print("\n==== 从厂商获取模型清单门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
