#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
AI 相关路由 Blueprint。
提供 AI 分析、聊天、LLM 配置、周报/月报、聊天历史等功能。
"""

import datetime
import json
import re
from flask import Blueprint, request, jsonify

from utils import get_db, row_to_dict, _get_app_setting, _set_app_setting, json_body
from validators import as_flag
from logger import get_logger
from user_context import require_admin

bp = Blueprint("ai", __name__)
logger = get_logger("ai")


# ==================== LLM 配置持久化（多 worker 一致性） ====================

def _load_llm_config():
    """从 app_settings 读取持久化的 LLM 配置"""
    try:
        raw = _get_app_setting('llm_config')
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _save_llm_config(cfg):
    """持久化 LLM 配置到 app_settings（gunicorn 多进程下内存配置互不可见）。

    返回是否写入成功：以前异常被静默吞掉，接口仍回「配置已更新」，但重启/换
    worker 后配置又变回旧的（等于白保存）。保存接口必须能感知失败并告诉用户。
    """
    try:
        _set_app_setting('llm_config', json.dumps(cfg, ensure_ascii=False))
        return True
    except Exception as e:
        logger.error('LLM 配置持久化失败: %s', e)
        return False


def _disk_needs_coercion(cfg):
    """磁盘上的配置是否**含会被收口改掉的脏值**。

    2026-10-05：老版本 configure_llm 落库时值不校验，磁盘上可能躺着
    temperature='abc' / max_tokens=-5 / timeout=99999，甚至 model 指向
    厂商已退役的名字。这类值必须在回灌时顺手修好并**落盘**，否则：
      ① 每次重启、每个 worker 都要重收一遍；
      ② 用户在设置页读到的还是当初填的垃圾。

    判据刻意做成**纯函数、不碰内存**（调用点在灌配置之前）：
      对每个受管字段拿磁盘值过一遍收口函数，看结果是否与原值不同。
    ⚠ 不比对 `api_key`（它要按明文/密文比，语义不同，见调用处注释）。
    ⚠ 不把「值相等但类型不同」（如 1 vs 1.0）算成脏 —— 那不是问题。
    """
    try:
        from ai_engine import _coerce_llm_config_value, _resolve_model_choice
    except Exception:
        return False
    for key in ('temperature', 'max_tokens', 'timeout', 'fallback_models',
                'api_url', 'base_url'):
        if key not in cfg:
            continue
        v, changed, _why = _coerce_llm_config_value(key, cfg.get(key))
        if changed:
            return True
    # 模型名存在性：老库可能存着已退役的模型名
    provider = cfg.get('provider') or ''
    if provider:
        m, ch_m, _ = _resolve_model_choice(provider, cfg.get('model') or '', 'models')
        if ch_m:
            return True
        vm, ch_v, _ = _resolve_model_choice(provider, cfg.get('vision_model') or '', 'vision_models')
        if ch_v:
            return True
    return False


def _ensure_llm_applied():
    """确保当前 worker 进程的内存 LLM 配置与持久化配置一致（每次 AI 请求前调用）

    ⚠ 两个坑（2026-10-05 实测复现；用户症状是「配置好了、测试连接也成功，
    但小萌一直用规则引擎回答」）：

      1) 磁盘上存的 api_key 是**密文**，而 configure_llm 会对 api_key 再加密一次。
         把磁盘值直接喂回去 = 「密文当明文又加密一遍」⇒ decrypt 回来得到的是
         **上一次的密文本身** ⇒ 真实对话带着坏 key 打厂商接口必然 401
         （连续 5 次后还会熔断，整段时间全走规则引擎）。
         而设置页「测试连接」用的是前端刚输入的**明文**，所以照样显示"连接成功" ——
         这正是症状的来源：测试过、但对话永远不生效。
      2) custom_models 在磁盘上是 {provider: [models]} 的 dict，而 configure_llm 的
         自定义模型分支只认 list ⇒ 重启后自定义模型静默消失（下拉框里没了）。

    修法：api_key 一律**还原成明文**再比较、再下发；custom_models 单独补回。
    """
    try:
        from ai_engine import LLM, configure_llm, decrypt_api_key
        cfg = _load_llm_config()
        if not cfg:
            return

        disk_key = cfg.get('api_key') or ''
        disk_plain = decrypt_api_key(disk_key) if disk_key else ''
        mem_key = LLM.get('api_key') or ''
        mem_plain = decrypt_api_key(mem_key) if mem_key else ''
        disk_custom = cfg.get('custom_models')
        if not isinstance(disk_custom, dict):
            disk_custom = {}

        def _apply(persist=False):
            """把磁盘配置灌进本 worker。

            ⚠ persist=True 时会把**收口后**的配置写回磁盘（2026-10-05）：
              老版本落库时值是**不校验**的（temperature 可能是 'abc'、
              max_tokens 可能是 -5、timeout 可能 99999），并且厂商把模型退役后
              default_model 也可能指向一个已不存在的名字。
              configure_llm 会把内存里那些值收口成安全值，但**磁盘不跟**：
                ① 每次重启、每个 worker 都要重新收口一遍（纯浪费）；
                ② 用户在设置页读到的还是他当初填的垃圾，改不了。
              所以回灌后必须落盘，让修正**只发生一次**。
              ⚠ api_key 一律用内存里那份**密文**回写（LLM['api_key'] 已被
                configure_llm 加密过）—— 把明文写盘会立刻变成下一次启动的
                「密文当明文再加密」事故。
            """
            new_cfg = dict(cfg)
            new_cfg['api_key'] = disk_plain          # 明文进去，由 configure_llm 负责加密
            # ⚠ 自定义模型要先落进内存、再 configure_llm：configure_llm 里的
            #   「模型名存在性收口」查的正是内存里的 custom_models。晚一步补，
            #   用户选中的自定义模型就会被判成"不在清单里"→ 回落默认模型，
            #   于是重启（多 worker 各自回灌）后配置看着还是他选的，跑起来却是另一个。
            if disk_custom and LLM.get('custom_models') != disk_custom:
                LLM['custom_models'] = dict(disk_custom)
            configure_llm(new_cfg)
            # configure_llm 认不了 dict 形态的自定义模型，这里单独补
            if disk_custom and LLM.get('custom_models') != disk_custom:
                LLM['custom_models'] = dict(disk_custom)
            # 多 worker：别的 worker 保存了新配置（换 Key / 改地址 / 换模型）后，
            # 本 worker 此前缓存的旧答案和按旧配置累计的熔断计数都不能再算数，
            # 否则会出现"改好了还返回旧答案 / 还显示熔断中"。
            _reset_breaker_silently()
            _clear_ai_cache_silently()
            try:
                from ai_engine import llm_trace, _new_trace_id
                llm_trace(_new_trace_id(), '①',
                          '配置已同步到本 worker：provider=%s model=%s key明文=%d字符'
                          % (LLM.get('provider'), LLM.get('model'),
                             len(decrypt_api_key(LLM.get('api_key') or ''))))
            except Exception:
                pass
            if persist:
                # 落盘时把 api_key 换回**磁盘原值**（见下方说明）
                to_save = dict(LLM)
                # 🔴 只回写「收口改过的字段」，api_key 必须是磁盘上那一份**原样**。
                #   改前写的是 LLM['api_key']（本进程刚加密过的）：只要本进程的
                #   cryptography 不可用（实测某些运行方式就是不可用，会退化成
                #   `bcob1:` 混淆格式），key 就被**换成了另一种加密形态**，
                #   下一次正常进程读回来是一串解不出的密文 —— 等于把用户的 Key 写坏。
                #   收口逻辑根本没打算改 Key，就不该碰它。
                to_save['api_key'] = cfg.get('api_key') or ''
                if to_save != cfg:
                    try:
                        if not _save_llm_config(to_save):
                            raise RuntimeError('返回写入失败')
                        logger.info('LLM 配置已回写磁盘（收口后的安全值，原始值是脏的）')
                    except Exception as e:
                        logger.warning('LLM 配置回写磁盘失败（不影响本次生效）: %s', e)

        # 🔴 轻量指纹不一致时，**要分清是「该同步」还是「被收口修正过」**：
        #   磁盘上可能存着老版本无校验落库的脏值（temperature='abc'、timeout=99999、
        #   max_tokens=-5，或指向已退役模型的 model）。回灌后内存里是收口后的安全值，
        #   与磁盘不一致 —— 但这不是「需要同步」，而是「磁盘该被修正」。
        #   不落盘的后果：① 每次重启每个 worker 都重收一遍（纯浪费）；
        #                ② 用户在设置页读到的还是当初填的垃圾，改不掉。
        #   ⚠ 只在**确实被收口改过**时才落盘，正常重启不写（避免无谓的写库）。
        _dirty = _disk_needs_coercion(cfg)
        if _dirty:
            _apply(persist=True)
            return

        # api_key 按明文比对（比密文没意义：每次加密的 IV 都不同，永远"不相等"）
        if mem_plain != disk_plain:
            _apply()
            return
        if disk_custom and LLM.get('custom_models') != disk_custom:
            _apply()
            return
        if isinstance(cfg.get('discovered_models'), dict) and \
                LLM.get('discovered_models') != cfg.get('discovered_models'):
            _apply()
            return
        # 轻量指纹比较，不一致才重新应用
        for key in ('provider', 'model', 'api_url', 'consent_cloud', 'temperature',
                    'max_tokens', 'timeout', 'system_prompt', 'vision_enabled', 'vision_model',
                    'fallback_models', 'discovered_models'):
            if LLM.get(key) != cfg.get(key):
                _apply()
                return
    except Exception as e:
        logger.warning("_ensure_llm_applied 失败: %s", e)
        # 以前这里只写日志、调用方毫无察觉：配置同步失败会直接导致
        # "明明配好了却一直走规则引擎"，且失败原因藏在日志深处。
        try:
            from ai_engine import _set_last_llm_error
            _set_last_llm_error('配置同步失败: %s: %s' % (type(e).__name__, e))
        except Exception:
            pass


# ==================== AI 分析 API ====================

@bp.route('/api/ai/analyze/<int:baby_id>', methods=['GET'])
def ai_analyze(baby_id):
    """AI 分析宝宝数据（结果保存到聊天历史）"""
    try:
        # 多 worker 冷启动：先同步磁盘里的 LLM 配置，避免首次请求误判为未配置
        _ensure_llm_applied()
        db = get_db()
        from ai_engine import generate_full_report
        result = generate_full_report(db, baby_id)

        # 保存分析结果到聊天历史（便于回顾）
        if result.get('success'):
            try:
                from ai_engine import save_chat_message
                insights = result.get('insights', [])
                if insights:
                    # 构建分析摘要文本
                    summary_lines = [f"📊 AI分析报告（{result.get('age_months', '?')}月龄）"]
                    for insight in insights:
                        icon = '[OK]' if insight.get('type') == 'success' else '[!]' if insight.get('type') == 'warning' else '[i]'
                        summary_lines.append(f"{icon} {insight.get('title', '')}: {insight.get('content', '')}")
                    analysis_text = '\n'.join(summary_lines)
                    save_chat_message(db, baby_id, 'analysis', analysis_text)
            except Exception as e:
                # 保存失败不影响主功能，但需记录
                logger.warning("保存分析历史失败: %s", e)

        return jsonify(result)
    except Exception as e:
        logger.error("ai_analyze error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '分析失败，请稍后重试'})


# ==================== AI 聊天 API ====================

@bp.route('/api/ai/chat', methods=['POST'])
@require_admin
def ai_chat():
    """AI 聊天问答（支持多轮对话 + 工具调用 + 历史保存）。

    请求体额外字段：
    - enable_tools (bool): 是否启用 AI 工具调用，默认 true（需要同时有 baby_id）
    - max_tool_rounds (int): 工具最大循环轮次，默认 5
    响应额外字段：
    - tool_events (list): 本次对话中 AI 调用的工具列表，前端可渲染卡片
    """
    try:
        # ⚠ 必须用 json_body() 而不是 request.get_json()：
        # 没带 Content-Type 的请求会让 get_json() 抛 415，被下面的兜底 except 接住后
        # 变成 **500**（冒烟门禁就是这么抓到的）。json_body() 用 silent=True + 只认 dict，
        # 「没带 Content-Type / body 是 null / body 是数组」统一退化成空 dict → 干净的 400。
        data = json_body()
        if not data or 'message' not in data:
            return jsonify({'success': False, 'message': '请输入问题'}), 400

        # message 必须是字符串：前端传了对象/数组时，后面拼进对话历史会在深处炸成 500
        question = data['message']
        if not isinstance(question, str):
            question = str(question or '')
        question = question.strip()
        if not question:
            return jsonify({'success': False, 'message': '请输入问题'}), 400
        baby_id = data.get('baby_id')
        # 对话内选择的回答模型：''=跟随全局设置；其他=临时指定模型
        # 2026-10-11：不再支持「强制规则引擎」这个选项 —— 规则引擎已独立成
        # /api/ai/quick-answer（专供点击回复），聊天输入只走大模型，两者不混。
        # 老前端若还传 '__rule__'，这里当成"跟随全局设置"，不再让规则引擎冒充回答。
        model_sel = str(data.get('model') or '').strip()
        if model_sel == '__rule__':
            model_sel = ''
        # bool("false")/bool(["x"]) == True ⇒ 前端想关工具却越开越多。
        # 缺省/空 = 开；显式传值必须是真布尔语义，乱值报错。
        raw_tools = data.get('enable_tools', True)
        if raw_tools in (None, ''):
            raw_tools = True
        ok_et, enable_tools, et_err = as_flag(raw_tools, 'enable_tools')
        if not ok_et:
            return jsonify({'success': False, 'message': et_err}), 400
        enable_tools = bool(enable_tools)
        max_tool_rounds = _safe_max_tool_rounds(data.get('max_tool_rounds', 5))
        _ensure_llm_applied()
        db = get_db() if baby_id else None

        # 有宝宝时：保存历史 + 多轮对话
        if db and baby_id:
            from ai_engine import (
                save_chat_message, get_chat_context,
                LLM, PROVIDER_TEMPLATES,
                _get_baby_context as _build_baby_ctx,
            )

            # 保存用户消息
            try:
                save_chat_message(db, baby_id, 'user', question)
            except Exception:
                pass  # 保存历史失败不影响主功能

            answer = None
            tool_events: list = []
            fallback_reason = ''
            llm_answered = False     # 这次回答是否**真的**来自大模型（回退时必须是 False）

            provider_now = (LLM.get('provider') or '').strip()

            def _reason_now():
                breaker_state = ''
                try:
                    from ai_client import get_ai_client_stats
                    breaker_state = (get_ai_client_stats().get('circuit_breaker') or {}).get('state', '')
                except Exception:
                    pass
                # 用**解密后**的 key 判断有没有配，别拿密文当"已配置"
                try:
                    from ai_engine import decrypt_api_key, get_last_llm_error
                    key_ok = bool(decrypt_api_key(LLM.get('api_key') or ''))
                    last_err = get_last_llm_error()
                except Exception:
                    key_ok = bool(LLM.get('api_key'))
                    last_err = ''
                return _llm_fail_reason(
                    provider_now,
                    bool(LLM.get('consent_cloud')),
                    key_ok,
                    breaker_state,
                    last_err,
                    detail=_llm_failure_detail(),
                    model_now=(LLM.get('model') or ''),
                )

            # 可用性判定：与前端「能不能用」共用同一个判据（ai_engine.llm_usability），
            # 免得出现「界面说能用、点了没反应」或者反过来。
            # 判据同时覆盖了 ai_client._call_llm_with_retry 的拦截条件（provider 为空 /
            # 云端未同意外发），所以到不了这里就白烧两次重试 + 熔断计数。
            from ai_engine import llm_usability
            llm_enabled, usable_reason, need_config = llm_usability()
            if not llm_enabled:
                fallback_reason = usable_reason

            if llm_enabled:
                from ai_client import call_llm_with_resilience
                from ai_tools import get_tool_definitions, execute_tool
                # 构建多轮上下文
                try:
                    history = get_chat_context(db, baby_id, limit=10)
                except Exception:
                    history = None
                # 上一行已把本次提问写入历史，取回后要把末尾这条剔掉，
                # 否则 call_llm 会再把当前问题追加一次，模型收到重复提问。
                if history and history[-1].get('role') == 'user' \
                        and history[-1].get('content') == question:
                    history = history[:-1] or None

                # 注入宝宝精简上下文：本地模型无隐私顾虑；
                # 云端厂商仅在用户已勾选数据外发同意时注入（与 call_llm 的门槛一致）。
                baby_context = None
                if LLM.get('provider') in ('ollama', 'lmstudio') or LLM.get('consent_cloud'):
                    try:
                        ctx = _build_baby_ctx(db, baby_id) or {}
                        parts = []
                        if ctx.get('age_months') is not None:
                            parts.append(f"月龄{ctx['age_months']}个月")
                        if ctx.get('weight'):
                            parts.append(f"体重{ctx['weight']}kg")
                        if ctx.get('height'):
                            parts.append(f"身高{ctx['height']}cm")
                        if ctx.get('head_circumference'):
                            parts.append(f"头围{ctx['head_circumference']}cm")
                        baby_context = '，'.join(parts) or None
                    except Exception:
                        baby_context = None

                # 定义工具执行回调，捕获调用过程
                def _exec_tool(name: str, args: dict) -> dict:
                    result = execute_tool(name, args, db, baby_id)
                    tool_events.append({'tool': name, 'arguments': args, 'result': result, 'success': bool(result.get('success'))})
                    return result

                # 调用 LLM（带韧性层：重试 + 熔断 + 缓存；支持对话内选择模型）
                # 当 enable_tools=True 且存在 baby_id 时注入工具。
                # 2026-10-17：不再注入 create_* 写工具——模型自主直写没有确认框，
                # 与「每次记录前都要弹框」冲突，还会和确认卡重复写入；记录统一走
                # extract-auto → 确认卡 → 用户点「记下来」。查询/分析照旧。
                tools = get_tool_definitions(baby_id, include_create_records=False) \
                    if enable_tools and baby_id else None
                try:
                    ok, answer = call_llm_with_resilience(
                        question,
                        baby_context=baby_context,
                        history=history,
                        model=model_sel or None,
                        tools=tools,
                        execute_tool_fn=_exec_tool if tools else None,
                        max_tool_rounds=max_tool_rounds,
                    )
                except Exception as e:
                    import logging
                    logging.getLogger(__name__).error("LLM调用异常: %s", e)
                    ok = False
                    answer = None
                llm_answered = bool(ok and answer)
                if not llm_answered:
                    answer = None

            # 🔴 不拿到大模型回答就**不回退规则引擎**（2026-10-11 用户要求把两者分开）：
            # 聊天输入是纯 AI 功能。以前用规则引擎顶上、再弹一条黄条解释，用户的感受是
            # 「AI 在装傻」—— 因为规则引擎只会死板地回那几句固定话术，读者分不出哪句是
            # 模型说的、哪句是本地模板。现在失败就如实说失败，答案留空由前端显示原因；
            # 想拿固定话术请用旁边的「点击回复」按钮（走 /api/ai/quick-answer）。
            if not llm_answered:
                answer = None
                if not fallback_reason:
                    fallback_reason = _reason_now()

            # 保存 AI 回复
            try:
                save_chat_message(db, baby_id, 'assistant', answer)
            except Exception:
                pass

            # 回答来源：**只有真的拿到大模型回答才标模型名**。
            # 以前只在 llm_enabled 上判断，于是"配置没问题但调用失败（key 坏/网络不通/
            # 熔断）"时，规则引擎的回答会被标成 deepseek-v4-flash —— 用户看到的就是
            # "配好了、AI 却在装傻"，而且前端据此判断要不要显示失败原因，
            # 结果那套提示在**最常见**的失败场景下永远不出现。
            if llm_answered:
                used_model = (model_sel or LLM.get('model')
                              or PROVIDER_TEMPLATES.get(LLM.get('provider', ''), {}).get('default_model', ''))
                # 主模型没答上来、由**备用模型**答的这次，必须标真正答话的那个：
                # 否则界面一直挂着主模型名，用户对比两次回答不一样时会以为是模型抽风。
                try:
                    from ai_client import get_last_used_model
                    _used_id, _fb_used = get_last_used_model()
                    if _fb_used and _used_id:
                        used_model = _used_id.split('|', 1)[1] or used_model
                except Exception:
                    pass
            else:
                # 不再标「规则引擎」：这次压根没用规则引擎回答问题。
                # 留空是诚实的 —— 前端据 llm_used / llm_available 决定提示。
                used_model = ''

            # ---- 本次 AI 问答的**结论行**：一次失败的所有关键事实汇总成一行 ----
            # 排查「配好了却一直走规则引擎」时，只要 grep 这一行就够，
            # 不用去把前面几跳的日志按 trace id 拼回来。
            try:
                from ai_engine import llm_trace, _new_trace_id
                llm_trace(
                    _new_trace_id(), '══ 本次问答结论',
                    'provider=%s model_sel=%s llm_enabled=%s 实际用=%s%s'
                    % (provider_now or '(空)', model_sel or '(跟随设置)',
                       llm_enabled, used_model,
                       ('｜回退原因：' + str(fallback_reason)[:200]) if fallback_reason else '')
                )
            except Exception:
                pass

            return jsonify(_ai_chat_payload(
                answer, used=llm_answered, available=llm_enabled,
                need_config=need_config, reason=fallback_reason,
                tool_events=tool_events, model=used_model))

        # ---- 没指定宝宝：也走大模型，只是不带宝宝数据当上下文 ----
        # 以前这里直接回规则引擎，等于「没选宝宝就自动降级成固定话术」。聊天输入
        # 既然定位成纯 AI，就不该留着这种暗门。
        from ai_engine import LLM, llm_usability, get_last_llm_error
        usable, why, need_cfg = llm_usability()
        if not usable:
            return jsonify(_ai_chat_payload(None, used=False, available=False,
                                            need_config=need_cfg, reason=why))
        try:
            from ai_client import call_llm_with_resilience
            ok, ans = call_llm_with_resilience(question, model=model_sel or None)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error("AI chat(no baby) error: %s", e)
            ok, ans = False, None
        if ok and ans:
            return jsonify(_ai_chat_payload(ans, used=True, available=True, need_config=False,
                                            reason='',
                                            model=model_sel or LLM.get('model') or ''))
        return jsonify(_ai_chat_payload(
            None, used=False, available=True, need_config=False,
            reason=_llm_failure_detail() or get_last_llm_error()
                   or '大模型调用失败（未给出具体原因）'))
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("AI chat error: %s", e, exc_info=True)
        # 🔴 不再拿规则引擎兜底：那会让「服务器出错」看起来像一次正常回答，
        # 用户永远不知道出了问题。如实报错，前端会把 message 显示出来。
        return jsonify({
            'success': False,
            'answer': None,
            'llm_used': False,
            'llm_available': False,
            'need_config': False,
            'llm_model': '',
            'message': '对话处理出错：%s。请稍后重试，或到 设置 → AI 大模型 检查配置。'
                       % type(e).__name__,
            'fallback_reason': '对话处理异常：%s: %s' % (type(e).__name__, str(e)[:160]),
            'tool_events': [],
            'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }), 500


# ==================== 点击回复（纯规则引擎，不需要大模型） ====================
# 2026-10-11：把「规则引擎」和「AI 对话」彻底拆开——
#   聊天输入（/api/ai/chat）        = 纯 AI，没配好就不给用
#   点击回复（本端点）              = 纯规则引擎，永远可用、不碰网络、不花钱
# 规则引擎只会按固定话术回答，所以它只适合"点一下就出固定内容"的场景；
# 让它在聊天里冒充 AI，用户分不出哪句是模型说的、哪句是本地模板。
@bp.route('/api/ai/quick-answer', methods=['POST'])
def ai_quick_answer():
    """点击回复：用本地规则引擎直接给答案（不调用大模型）。

    请求：{message, baby_id?}
    响应：{success, answer, source: 'rule'}
    """
    try:
        # 同 chat：用 json_body()，否则没带 Content-Type 会被 415 顶成 500
        data = json_body()
        question = str(data.get('message') or '').strip()
        if not question:
            return jsonify({'success': False, 'message': '缺少 message'}), 400
        baby_id = data.get('baby_id')
        db = get_db() if baby_id else None
        from ai_engine import chat_response
        answer = chat_response(question, db, baby_id)
        return jsonify({'success': True, 'answer': answer, 'source': 'rule'})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("ai_quick_answer error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '本地回复生成失败：%s' % type(e).__name__}), 500


def _ai_chat_payload(answer, *, used, available, need_config, reason, tool_events=None,
                     model=''):
    """AI 对话的统一响应体 —— 三条出口（有宝宝 / 无宝宝 / 异常）共用一份。

    抽出来是为了不让几处分支各自拼字段：以前它们各写一遍，加一个字段就要改三处，
    漏一处就出现「有的分支有 llm_available、有的没有」，前端只能靠猜。

    约定（前端据此渲染，别再靠模型名字符串判断）：
      llm_used=True            → answer 是模型答的，正常显示
      llm_used=False & available=True   → 配好了但这次调用失败，显示 reason 让人排查
      llm_used=False & available=False  → 还没配好，显示 reason + 「去设置」引导
      **任何时候 answer 都不会是规则引擎的话术**（规则引擎已独立到 quick-answer）
    """
    return {
        'success': True,
        'answer': answer,
        'llm_enabled': available,
        'llm_used': used,
        'llm_available': available,
        'need_config': bool(need_config),
        'llm_model': model if used else '',
        'fallback_reason': reason or '',
        'tool_events': tool_events or [],
        'timestamp': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def _ai_write_fail(default_msg='无法识别，请手动填写或换一种描述'):
    """AI 帮写失败时的统一响应 —— **必须把真实原因带上**。

    此前 11 个 /api/ai/write/* 端点在任何失败下都回同一句「无法识别，请手动填写」：
    密钥无效(401)、模型名不存在(404)、NAS 出不了网、以及"模型确实看不懂你这句话"，
    在用户眼里长得一模一样 —— 他会照着那句话反复改描述，改一百遍也没用，
    真正该做的是去设置页修 Key 或换个模型。

    注意语义：`get_last_llm_error()` 在**成功**时会清空，所以
    「调用成功但返回的 JSON 解析不了」时它为空 —— 那时确实就是"无法识别"，
    文案保持原样，不会把无关的旧错误塞进去。
    """
    try:
        from ai_engine import get_last_llm_error
        reason = (get_last_llm_error() or '').strip()
    except Exception:
        reason = ''

    # 多候选（主模型 + 备用模型）都失败时，逐条说清是谁的错：
    # 只说最后一跳的错，用户会去改那个根本没问题的模型。
    detail = _llm_failure_detail()
    if detail:
        return jsonify({
            'success': False,
            'message': default_msg + '（大模型调用失败：' + detail + '）',
            'llm_used': False,
            'fallback_reason': detail,
        }), 422

    # 熔断中要单独说，别把上一次的错误当成这次的原因：
    # 熔断打开时 call_llm_with_resilience 会**直接返回、根本不发请求**，
    # 于是 _LAST_LLM_ERROR 还是上一次的（例如 HTTP 500）—— 照着它去查，
    # 用户会以为"请求发出去了、被厂商 500 拒了"，其实一个包都没发。
    breaker_open = False
    try:
        from ai_client import get_ai_client_stats
        breaker_open = ((get_ai_client_stats().get('circuit_breaker') or {})
                        .get('state') == 'open')
    except Exception:
        breaker_open = False
    if breaker_open:
        return jsonify({
            'success': False,
            'message': default_msg + '（大模型连续失败已熔断，约 2 分钟后自动恢复，可先检查网络与密钥）',
            'llm_used': False,
            'fallback_reason': '连续调用失败已熔断，本次未发起请求',
        }), 422

    msg = default_msg + ('（大模型调用失败：%s）' % reason if reason else '')
    return jsonify({'success': False, 'message': msg,
                    'llm_used': False, 'fallback_reason': reason or None}), 422


def _llm_failure_detail():
    """多候选模型的逐模型失败摘要（没有可说的就返回 ''）。

    为什么需要：主备链上线后，`get_last_llm_error()` 只保留**最后一跳**的错。
    主模型超时、备用模型名写错时，家长看到的是 404 model not found —— 他去查主模型
    怎么查都对，因为那个 404 根本不是主模型报的。单候选时本函数返回 ''，
    调用方继续用 last_error 的旧文案（逐字不变，不给单模型用户改口径）。
    """
    try:
        from ai_client import summarize_chain_failures
        return summarize_chain_failures()
    except Exception:
        return ''


def _safe_max_tool_rounds(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 5
    return max(1, min(n, 10))


def _llm_fail_reason(provider_now, consent_cloud, api_key_set, breaker_state='', last_error='',
                     detail='', model_now=''):
    """推断「这次为什么没走大模型」，随响应带回前端展示。

    此前 LLM 失败会静默回退规则引擎：用户配了厂商却没勾「数据外发同意」
    （或密钥错/网络不通/熔断）时，界面毫无提示，看起来就像"接入了但 AI 装傻"。
    纯参数函数，方便离线单测。

    last_error：最近一次调用的真实报错（来自 get_last_llm_error()）。
    401 / 模型不存在 / 超时 是完全不同的处境，只回一句"调用失败"用户没法排查。

    detail：多候选（主模型 + 备用模型）时的逐模型失败摘要。只有这条链上**不止一个**
    候选失败时才有值 —— 那时 last_error 只剩最后一跳的错，主模型的错会被盖掉，
    照着它排查必然查错人。单候选时传空串，文案与改动前逐字一致。
    """
    provider_now = (provider_now or '').strip()
    if not provider_now:
        return '未配置大模型，请到 设置 → AI 大模型 选择厂商并填入 API Key'
    is_local = provider_now in ('ollama', 'lmstudio')
    if not is_local and not consent_cloud:
        return '云端厂商需先在 设置 → AI 大模型 勾选「同意数据发送至云端」'
    if not is_local and not api_key_set:
        return 'API Key 未配置，请到 设置 → AI 大模型 填写'
    if breaker_state == 'open':
        return '连续调用失败已熔断，约 2 分钟后自动恢复，可先检查网络与密钥'
    base = '调用失败（检查 API Key、模型名或 NAS 外网连通性）'
    err_low = (last_error or '').lower()
    # 状态码必须留给用户：只说「Key 无效」而不带 401，家长拿这句话去搜或找客服时
    # 对不上号，也分不清是厂商拒了还是 NAS 出网被拦。文案仍以人话为主，码放括号里。
    _m_code = re.search(r'http\s*(\d{3})', last_error or '', re.IGNORECASE)
    code = _m_code.group(1) if _m_code else ''
    # ---- 模型名不对，排在鉴权前面判（2026-12-17，上线前补）----
    # 改前错在哪：鉴权分支匹配裸 'invalid'，而 DeepSeek 这类厂商模型名错的报错是
    # 400 {"error":{"type":"invalid_request_error","message":"Model Not Exist"}} ——
    # 于是「模型名写错」被读成「Key 无效」，家长按提示去换 Key，换几把都没用。
    # 真机就是这么配的（库里存的是已退役的 deepseek-v4-flash），这条几乎必然会撞上。
    # 2026-12-18：方舟 ModelNotOpen 是「账号没开通这个模型」，不是 Key/网络/开发故障。
    # 单列在普通模型名错误之前，文案直接给出「开通管理」和「从厂商获取」两条可走的路。
    _not_open_keys = ('modelnotopen', 'not activated the model', 'has not activated',
                      'activate the model service', 'model_not_open', '未开通', '模型未开通',
                      '没有在你这个火山方舟账号开通', '还没有在当前账号开通')
    if not detail and any(h in err_low for h in _not_open_keys):
        name = ('「%s」' % model_now) if (model_now or '').strip() else '当前所选模型'
        is_ark = (provider_now == 'doubao' or '火山方舟' in (last_error or '')
                  or 'volces' in err_low)
        if is_ark:
            return ('火山方舟提示：模型 %s 还没有在你这个火山方舟账号开通（%s）：'
                    '请到火山方舟控制台 →「开通管理」开通该模型，或到 设置 → AI 大模型 '
                    '点「从厂商获取」改选本账号已开通的模型；这不是应用故障。'
                    % (name, ('HTTP %s ModelNotOpen' % code) if code else '账号未开通'))
        return ('模型 %s 还没有在当前账号开通（%s）：请到厂商控制台开通该模型，'
                '或到 设置 → AI 大模型 改选已开通的模型；这不是应用故障。'
                % (name, ('HTTP %s' % code) if code else '账号未开通'))
    _model_errs = ('model_not_found', 'model not exist', 'model does not exist',
                   'no such model', 'invalid model', 'unsupported model', 'unknown model',
                   'invalidendpointormodel',
                   '模型不存在', '模型未找到', '无效的模型', '找不到模型')
    if not detail and any(h in err_low for h in _model_errs):
        name = ('「%s」' % model_now) if (model_now or '').strip() else '当前模型'
        tag = ('HTTP %s 模型名错误' % code) if code else '厂商回的是模型名错误'
        return ('模型 %s 在该厂商用不了（%s）：请到 设置 → AI 大模型 '
                '点「从厂商获取」从清单里挑一个，保存后点「测试连接」确认；'
                '这跟 Key 和网络无关。' % (name, tag))
    # 401/403 是「钥匙不对」，不是「模型名不对」也不是「网络不通」（迭代 29，真机实测）：
    # 家长配了别人的 Key 副本、Key 被撤销、复制时带空格，厂商回的就是 401。
    # 只说「调用失败」他会去查网络和模型名，方向全错。
    # ⚠ 这里只认**明确的鉴权字样**：裸 'invalid' 会误伤 400 invalid_request_error。
    _auth_errs = ('401', '403', 'invalid_api_key', 'invalid api key', 'incorrect api key',
                  'authentication', 'unauthorized', '鉴权', 'api key')
    if not detail and any(h in err_low for h in _auth_errs):
        tag = ('HTTP %s 鉴权失败' % code) if code else '厂商返回鉴权失败'
        return ('API Key 无效或已过期（%s）：请到 设置 → AI 大模型 重新粘贴一把有效的 Key，'
                '保存后点「测试连接」确认；这跟模型名和网络无关。' % tag)
    if detail:
        return base + '；' + detail
    tail = (last_error or '').strip()
    return base + ('；最近一次错误：' + tail if tail else '')


# ==================== LLM 状态与配置 API ====================

@bp.route('/api/ai/llm/status', methods=['GET'])
@require_admin
def ai_llm_status():
    """获取 LLM 状态（含 api_url / system_prompt 等配置细节，仅管理员）"""
    try:
        _ensure_llm_applied()
        from ai_engine import get_llm_status
        from ai_client import get_ai_client_stats
        status = get_llm_status()
        status['client_stats'] = get_ai_client_stats()
        # 「聊天输入能不能用」的唯一判据，前端据此禁用/启用输入框。
        # 放在状态接口里，前端只需问一处，不用自己拼 provider/consent/key 三个条件
        # （自己拼就会和 backend 慢慢漂移，出现"界面说能用、点了没反应"）。
        from ai_engine import llm_usability
        usable, why, need_cfg = llm_usability()
        status['chat_usable'] = usable
        status['chat_unusable_reason'] = why
        status['chat_need_config'] = need_cfg
        return jsonify({
            'success': True,
            'status': status
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("ai_llm_status error: %s", e)
        return jsonify({'success': True, 'status': {'enabled': False, 'provider': '', 'model': ''}})


@bp.route('/api/ai/llm/providers', methods=['GET'])
def ai_llm_providers():
    """获取内置厂商模板列表（含分组信息）"""
    try:
        # 多 worker 冷启动：厂商下拉里的自定义模型来自内存 LLM 配置，先同步磁盘配置
        _ensure_llm_applied()
        from ai_engine import get_provider_templates, get_provider_groups
        return jsonify({
            'success': True,
            'providers': get_provider_templates(),
            'groups': get_provider_groups(),
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("ai_llm_providers error: %s", e)
        return jsonify({'success': False, 'message': '加载提供商列表失败'}), 500


@bp.route('/api/ai/llm/models', methods=['POST'])
@require_admin
def ai_llm_models():
    """向厂商**现取**模型清单（学 magpie：清单以厂商为准，不靠写死的名单猜）。

    为什么单独开一个端点，而不是继续搭在「测试连接」上：
      以前厂商的真清单只在 /api/ai/llm/test 的响应里顺带返回，用户想换模型得
      ① 先点一次「测试连接」、② 从提示文字里那串逗号分隔的名字里挑、③ 回下拉框
      找（找不到再手填）。厂商上新模型或给旧模型改名时，用户根本不知道有这回事。
      现在设置页有一个「从厂商获取」按钮：拿到清单 → 直接填进下拉框。

    返回语义（**失败也返回可用清单**，界面永远有东西可选）：
      success=True  source='remote'   models=厂商给的聊天模型
      success=False source='builtin'  models=内置推荐 + message 说明为什么没取到
    """
    # 多 worker 冷启动：新 worker 内存里 LLM 还是默认空配置，先同步磁盘里的已保存配置，
    # 否则用户留空 Key 输入框点「从厂商获取」会被误判成「请先填写 API Key」。
    _ensure_llm_applied()
    from ai_engine import (PROVIDER_TEMPLATES, LLM as _LLM_now, decrypt_api_key,
                           configure_llm, filter_chat_models, remember_discovered_models)

    data = json_body() or {}
    provider = (data.get('provider') or '').strip()
    template = PROVIDER_TEMPLATES.get(provider)
    if not template:
        return jsonify({'success': False, 'message': '不支持的提供商'}), 400

    builtin = [str(m) for m in (template.get('models') or [])]

    def _fallback(msg):
        return jsonify({
            'success': False,
            'source': 'builtin',
            'models': builtin,
            'builtin_models': builtin,
            'message': msg,
        })

    if provider in ('ollama', 'lmstudio'):
        return _fallback('本地厂商的模型由「检测本地模型」自动获取')

    # 地址推导与保存口径一致：自定义/中转只填 Base URL 也能取；改过 Base URL 的以它为准。
    api_url = _resolve_endpoint(data, template, provider)
    if not api_url:
        return _fallback('请先填写 API 地址')
    # SSRF 防护：与 /api/ai/llm/test、/configure 同一套白名单，禁止内网探测
    if not _is_safe_url(api_url):
        return jsonify({'success': False, 'message': 'API 地址不安全或格式错误'}), 400

    api_key = str(data.get('api_key') or '').strip()
    if not api_key and provider == (_LLM_now.get('provider') or ''):
        # 输入框在"已配置"时是空的 ⇒ 用库里存的那份，别逼用户再粘一遍 Key
        try:
            api_key = decrypt_api_key(_LLM_now.get('api_key') or '')
        except Exception:
            api_key = ''
    if not api_key:
        return _fallback('请先填写 API Key')

    try:
        timeout_val = int(data.get('timeout', 15))
    except (TypeError, ValueError, OverflowError):
        timeout_val = 15
    timeout_val = max(3, min(timeout_val, 20))

    auth_header = template.get('auth_header', 'Authorization')
    auth_format = template.get('auth_format', 'Bearer {api_key}')
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json'}
    if auth_header and auth_format:
        headers[auth_header] = auth_format.format(api_key=api_key)
    headers.update(template.get('extra_headers', {}))

    raw_models = _list_remote_models(api_url, headers, timeout_val)
    chat_models = filter_chat_models(raw_models)
    if not chat_models:
        return _fallback('厂商没有返回模型清单（可能不支持 /models，或这把 Key 没有该权限），'
                         '已列出内置推荐')

    # /models 只列目录、不区分账号能否真用（方舟列未开通模型；其他厂商也可能列
    # 无权限/不同协议模型）。参照 magpie TestModels：对每个模型发最小请求实测，
    # 隐藏明确不可用的（超时等未知结果保留）；超大清单（如 OpenRouter 470+）不逐个烧额度。
    all_chat_models = list(chat_models)
    availability_filtered = False
    hidden_unavailable_count = 0
    probe_inconclusive = False
    if chat_models and len(chat_models) <= 60:
        public_models = set()
        if provider == 'opencode-zen':
            public_models = {m for m in chat_models if m == 'big-pickle' or m.endswith('-free')}
        active, inactive, unknown = _probe_chat_model_availability(
            api_url, headers, chat_models, timeout=min(timeout_val, 8),
            public_models=public_models)
        # 不能只在 active 非空时才过滤：整批模型都未开通/无权限时 active 为空，
        # 旧逻辑会把整份不可用清单原样返回，界面仍显示「获取到 N 个可用模型」。
        if active or inactive:
            # 只隐藏「明确被判不可用」的；超时/网络异常等 unknown 仍保留，避免误伤慢模型
            keep_set = set(active) | set(unknown)
            filtered = [m for m in all_chat_models if m in keep_set]
            hidden_unavailable_count = len(all_chat_models) - len(filtered)
            if filtered or inactive:
                chat_models = filtered
                availability_filtered = True
            if not filtered:
                # 明确不可用占满整份清单（方舟账号一个都没开通 / Key 无模型权限）
                if provider == 'doubao' or _is_ark_endpoint(provider, api_url):
                    msg = ('火山方舟账号当前没有已开通可用的聊天模型：已实测 %d 个聊天模型均未开通。'
                           '请先到火山方舟控制台 →「开通管理」开通模型，再回来点「从厂商获取」。'
                           % len(all_chat_models))
                else:
                    msg = ('从厂商获取到 %d 个聊天模型，但实测当前账号没有可用的模型'
                           '（可能均未开通或无权限）。请先到厂商控制台开通或检查 Key 权限后重试。'
                           % len(all_chat_models))
                return jsonify({
                    'success': False,
                    'source': 'remote',
                    'models': [],
                    'all_models': all_chat_models,
                    'availability_filtered': True,
                    'hidden_unavailable_count': len(all_chat_models),
                    'builtin_models': builtin,
                    'message': msg,
                })
        elif unknown:
            # 整批探测都是超时/网络异常：没有任何结论，不能标成「已实测」，
            # 原样保留清单并明确告知可用性尚未确认。
            probe_inconclusive = True

    # 记住这份清单：否则用户挑完保存成功，下次打开设置页下拉框里没有它 → 选不中 →
    # 再点一次保存就被换成了第一个选项（`_resolve_model_choice` 已认这份清单）。
    # 2026-12-17：① 不再限定「只有当前已保存的厂商」才记 —— 在表单里先试新厂商（还没点保存）
    # 也要能留住；② 按厂商**合并**（remember_discovered_models），不把别家已取到的清单抹掉。
    try:
        merged, _ch = remember_discovered_models(provider, chat_models)
        if merged:
            cfg = configure_llm({'discovered_models': merged})
            _save_llm_config(cfg)
    except Exception as e:
        logger.warning('记住厂商模型清单失败（不影响本次选择）: %s', e)

    if availability_filtered:
        _msg = '从厂商获取到 %d 个聊天模型（已实测）' % len(chat_models)
        if hidden_unavailable_count:
            _msg += '，已隐藏 %d 个不可用/未开通' % hidden_unavailable_count
    elif probe_inconclusive:
        _msg = '从厂商获取到 %d 个模型（可用性探测超时/异常，已全部保留、未逐个确认）' % len(chat_models)
    elif len(all_chat_models) > 60:
        _msg = '从厂商获取到 %d 个模型（清单较大，未逐个实测可用性）' % len(chat_models)
    else:
        _msg = '从厂商获取到 %d 个可用模型' % len(chat_models)
    return jsonify({
        'success': True,
        'source': 'remote',
        'models': chat_models,
        'all_models': all_chat_models,
        'availability_filtered': availability_filtered,
        'probe_inconclusive': probe_inconclusive,
        'hidden_unavailable_count': hidden_unavailable_count,
        'builtin_models': builtin,
        'count': len(chat_models),
        'filtered_count': max(0, len(raw_models) - len(all_chat_models)),
        'message': _msg,
    })


def _reset_breaker_silently():
    """把熔断器清零（失败静默）。

    用户改完配置 / 测试通了之后，上一次的连续失败不该再拦着他 ——
    否则"改好了还要再等 2 分钟才生效"，用户只会以为改动没用。
    """
    try:
        from ai_client import reset_circuit_breaker
        reset_circuit_breaker()
    except Exception:
        pass


def _clear_ai_cache_silently():
    """清掉回答缓存（失败静默）。

    配置一变（换厂商 / 换模型 / 换 Key），旧缓存必须作废：缓存键只带
    provider+model，TTL 又是 1 小时 ⇒ 不清理的话，换完厂商后同样的提问
    还会拿到**上一个厂商**的回答，看起来像"改了没生效"。
    （clear_ai_cache 一直没人调过，2026-10-05 补上。）
    """
    try:
        from ai_client import clear_ai_cache
        clear_ai_cache()
    except Exception:
        pass


def _resolve_endpoint(data, template, provider):
    """设置页/脚本给的地址 → 实际请求地址，口径与 configure_llm 保存后**完全一致**。

    规则（2026-12-17，上线前补）：
      ① 没传 api_url（自定义/中转厂商常见，只填了 Base URL）→ 用 Base URL 推导；
      ② 传的 api_url 恰好等于该厂商模板默认值（= 用户没改过）而 Base URL 改过
         → 以 Base URL 推导为准。

    改前错在哪：测试连接与「从厂商获取」直接吃 api_url。用户把 Base URL 改成代理后，
    点「测试连接」测的仍是厂商直连（代理不通也会显示成功），而实际对话走的是代理 ——
    **测的和用的不是同一个地址**，等于没测。
    """
    from ai_engine import _derive_api_url

    raw_api = (data.get('api_url') or '').strip()
    base_url = (data.get('base_url') or '').strip()
    api_url = raw_api or template.get('api_url', '')
    if base_url and (not raw_api or api_url == template.get('api_url', '')):
        derived = _derive_api_url(base_url, provider)
        if derived:
            api_url = derived
    return api_url


def _models_url_from(api_url):
    """从「对话端点」推同源的「模型清单地址」。

    改前错在哪（2026-12-17，上线前审计）：
      旧实现只剥 /chat/completions 和 /completions。Anthropic 的对话端点是
      /v1/messages，剥不掉 ⇒ 请求打到 https://api.anthropic.com/v1/messages/models（404），
      「从厂商获取」在它身上永远取不到东西。现在 /messages 也剥。
    返回 '' 表示没有可用地址（调用方按「取不到」处理，不报错）。
    """
    u = (api_url or '').strip().rstrip('/')
    for suffix in ('/chat/completions', '/completions', '/messages'):
        if u.endswith(suffix):
            u = u[: -len(suffix)]
            break
    if not u:
        return ''
    return u + '/models'


def _list_remote_models(api_url, headers, timeout_val):
    """尽力取厂商的可用模型列表（OpenAI 兼容的 /models）。

    取不到一律返回 []：这是**加分项**，不能因为厂商没实现 /models 就把测试判失败。
    安全：只从已经过 _is_safe_url 校验的 api_url 推同源地址，推导结果再校验一次。
    """
    import json as _json2
    import urllib.request as _ur

    models_url = _models_url_from(api_url)
    if not models_url:
        return []
    if not _is_safe_url(models_url):
        return []
    try:
        req = _ur.Request(models_url, headers=headers)
        with _ur.urlopen(req, timeout=min(int(timeout_val or 10), 10)) as resp:
            data = _json2.loads(resp.read().decode('utf-8'))
    except Exception:
        return []
    if isinstance(data, dict) and isinstance(data.get('data'), list):        # OpenAI 兼容
        out = []
        for m in data['data']:
            if not isinstance(m, dict) or not m.get('id'):
                continue
            # OpenCode Zen / Go 的 /models 会带回 api 元数据（chat-completions / responses /
            # messages / generate-content ...）。本应用只走 chat/completions，别把只能走
            # Anthropic Messages / Responses 的模型选进来（选了必失败）。
            apis = m.get('api')
            if isinstance(apis, dict) and apis and 'chat-completions' not in apis:
                continue
            out.append(str(m.get('id')))
        return out
    if isinstance(data, dict) and isinstance(data.get('models'), list):      # 少数厂商用 models
        out = []
        for m in data['models']:
            if isinstance(m, dict):
                name = m.get('name') or m.get('id')
                if name:
                    out.append(str(name))
        return out
    return []


def _probe_chat_model(api_url, headers, model, timeout):
    """发一个最小对话请求，判断**某一个模型**能不能用。返回 (ok, message)。

    2026-12-16：从 /api/ai/llm/test 里提出来成模块级函数，
    这样"备用模型逐项探测"既能被端点复用，也能被门禁直接喂假响应测。
    """
    import json as _json3
    import urllib.error as _ue
    import urllib.request as _ur
    from ai_engine import _adjust_chat_payload_for_provider, format_llm_http_error

    payload = {
        'model': model,
        'messages': [{'role': 'user', 'content': 'Hi'}],
        'max_tokens': 10,
        'temperature': 0,
    }
    for attempt in range(3):
        req = _ur.Request(api_url, data=_json3.dumps(payload).encode('utf-8'), headers=headers)
        try:
            with _ur.urlopen(req, timeout=timeout) as resp:
                r = _json3.loads(resp.read().decode('utf-8'))
            if r.get('choices'):
                return True, '连接成功'
            return False, '响应格式异常（choices 为空）'
        except _ue.HTTPError as e:
            b = e.read().decode('utf-8', errors='replace')[:300] if hasattr(e, 'read') else ''
            if e.code == 400 and attempt < 2:
                adjusted = _adjust_chat_payload_for_provider(payload, b)
                if adjusted is not None:
                    payload = adjusted
                    continue
            _friendly = format_llm_http_error(e.code, b, model=model, api_url=api_url)
            if _friendly:
                return False, _friendly['message']
            return False, 'HTTP %s: %s' % (e.code, b[:120])
        except _ue.URLError as e:
            return False, '连接失败: %s' % (e.reason,)
        except Exception as e:
            return False, '测试失败: %s' % (str(e)[:120],)
    return False, '测试失败: 字段重试次数用尽'


def _attach_fallback_probe(resp_obj, primary_model, fallbacks, api_url, headers, timeout):
    """在主模型测试结果上补一段备用模型逐项结果（没有备用模型就原样返回）。

    为什么要测：主模型能连、备用模型名写错/没开通，等于**没有备用** ——
    而这种错误只会在主模型真正挂掉那一刻才暴露，那是最不希望发现的时刻。
    `fallbacks` 传 None 表示"用当前已保存的配置"。
    """
    try:
        from ai_engine import _normalize_fallback_models, LLM as _LLM_fb
        raw = _LLM_fb.get('fallback_models') if fallbacks is None else fallbacks
    except Exception:
        return resp_obj
    # ⚠ 先把主模型剔掉再归一下限长：否则"主模型也写在链里"会白占一个名额，
    #   用户填了 3 个备用、实际只测到 2 个。
    if isinstance(raw, str):
        items = re.split(r'[,，;；\n]+', raw)
    elif isinstance(raw, (list, tuple)):
        items = list(raw)
    else:
        items = []
    items = [str(m).strip() for m in items
             if str(m or '').strip() and str(m).strip() != primary_model]
    fbs, _c, _w = _normalize_fallback_models(items)
    fbs = fbs[:3]
    if not fbs:
        return resp_obj
    results = []
    for m in fbs:
        ok_fb, msg_fb = _probe_chat_model(api_url, headers, m, min(timeout or 15, 15))
        results.append({'model': m, 'ok': ok_fb, 'message': msg_fb})
    resp_obj['fallback_results'] = results
    bad = [r for r in results if not r['ok']]
    if bad:
        resp_obj['fallback_message'] = '备用模型不可用：' + '；'.join(
            '%s（%s）' % (r['model'], r['message']) for r in bad)
    else:
        resp_obj['fallback_message'] = '备用模型 %d 个均可连接' % len(results)
    base = resp_obj.get('message') or ''
    resp_obj['message'] = (base + '｜' + resp_obj['fallback_message']).strip('｜')
    return resp_obj


def _is_ark_endpoint(provider, api_url):
    """是否火山方舟（豆包）端点：其 /models 会把未开通的模型也全列出来。"""
    try:
        import urllib.parse
        host = (urllib.parse.urlparse(str(api_url or '')).hostname or '').lower()
    except Exception:
        host = ''
    return provider == 'doubao' or host == 'volces.com' or host.endswith('.volces.com')


def _probe_chat_model_availability(api_url, headers, models, timeout=8, max_workers=6,
                                   public_models=None):
    """并发探测每个聊天模型是否**真的可用**（参照 magpie provider/test.go 的 TestModels）。

    /models 往往只列模型目录（方舟不区分账号开通；OpenCode 还混不同协议），
    真选了不可用的模型保存后一聊就 404/401。这里给每个模型发一个最小对话请求
    （max_tokens=16，流式不需要；OpenAI 推理模型 400 要求 max_completion_tokens
    时自动换字段重试一次，同 magpie WithTokenField）：
      2xx / 429(限流) -> 可用；404 ModelNotOpen / NotFound / 400 Model is unavailable -> 不可用。
    返回 (active, inactive, unknown) 三个列表。
    """
    import json as _jsonp
    import urllib.error as _ue
    import urllib.request as _ur
    from concurrent.futures import ThreadPoolExecutor

    active, inactive, unknown = [], [], []
    public_models = set(public_models or ())

    def probe_once(model, token_field):
        hdrs = dict(headers)
        # OpenCode Zen 的免费模型（-free / big-pickle）对公开 Key public 开放
        if model in public_models:
            hdrs['Authorization'] = 'Bearer public'
        payload = {
            'model': model,
            'messages': [{'role': 'user', 'content': 'hi'}],
            token_field: 16,
        }
        req = _ur.Request(api_url, data=_jsonp.dumps(payload).encode('utf-8'), headers=hdrs)
        with _ur.urlopen(req, timeout=max(3, int(timeout or 8))) as resp:
            raw = resp.read()
        # 部分网关 HTTP 200 但正文是 {"error": ...}（与 magpie 防「200 但流内报错」同类）
        try:
            data = _jsonp.loads(raw.decode('utf-8'))
        except Exception:
            # 200 却返回 HTML（网关登录页/错误页）不能当成模型可用：没有 JSON 结论 → unknown
            return '__invalid_json__'
        if isinstance(data, dict):
            err = data.get('error')
            if err and not data.get('choices'):
                return _jsonp.dumps(err, ensure_ascii=False)[:400]
            if 'choices' not in data:
                return '__no_choices__'
        else:
            return '__invalid_json__'
        return None

    def probe(model):
        token_field = 'max_tokens'
        for attempt in range(2):
            try:
                err_body = probe_once(model, token_field)
                if err_body:
                    low = err_body.lower()
                    if attempt == 0 and 'max_completion_tokens' in low:
                        token_field = 'max_completion_tokens'
                        continue
                    if ('modelnotopen' in low or 'invalidendpointormodel' in low
                            or 'model is unavailable' in low or 'model_not_found' in low
                            or 'does not exist' in low or 'not exist' in low or 'not found' in low):
                        return model, 'inactive'
                    return model, 'unknown'
                return model, 'active'
            except _ue.HTTPError as e:
                body = e.read().decode('utf-8', errors='replace')[:400] if hasattr(e, 'read') else ''
                low = body.lower()
                if e.code == 429:
                    return model, 'active'      # 限流说明模型可用，只是请求太密
                if e.code == 400 and attempt == 0 and 'max_completion_tokens' in low:
                    token_field = 'max_completion_tokens'
                    continue
                if e.code in (404, 400) and (
                        'modelnotopen' in low or 'invalidendpointormodel' in low
                        or 'model is unavailable' in low or 'model_not_found' in low
                        or 'does not exist' in low or 'not exist' in low or 'not found' in low):
                    return model, 'inactive'
                return model, 'unknown'
            except Exception:
                return model, 'unknown'
        return model, 'unknown'

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(models) or 1))) as ex:
        for model, state in ex.map(probe, models):
            {'active': active, 'inactive': inactive}.get(state, unknown).append(model)
    return active, inactive, unknown


def _is_safe_url(url):
    """检查 URL 是否安全（防止 SSRF）。

    禁止链路本地/元数据/私有网段；仅放行 localhost 给 Ollama/LM Studio。
    此前 172.* 会误伤 172.16–172.31 以外的公网 172.x，同时又漏掉
    169.254.169.254（云元数据）、0.0.0.0、IPv6 ULA/link-local。
    """
    if not url:
        return True
    import ipaddress
    import socket
    import urllib.parse
    try:
        parsed = urllib.parse.urlparse(str(url))
        if parsed.scheme not in ('http', 'https'):
            return False
        hostname = (parsed.hostname or '').lower()
        if not hostname:
            return False
        # 本地服务（ollama/lmstudio）允许 localhost
        if hostname in ('localhost', '127.0.0.1', '::1'):
            return True
        # 解析为 IP 后按网段判定（覆盖十进制/编码 IP 与多数直接 IP）
        try:
            infos = socket.getaddrinfo(hostname, None)
            addrs = {item[4][0] for item in infos}
        except socket.gaierror:
            addrs = set()
        if not addrs:
            # 无法解析则退回字面量规则
            addrs = {hostname}
        for addr in addrs:
            try:
                ip = ipaddress.ip_address(addr.split('%')[0])
            except ValueError:
                return False
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
            if ip.version == 6 and (ip.is_site_local or ip.ipv4_mapped):
                mapped = ip.ipv4_mapped
                if mapped and (mapped.is_private or mapped.is_link_local or mapped.is_loopback):
                    return False
                if ip.is_site_local:
                    return False
        return True
    except Exception:
        return False


@bp.route('/api/ai/llm/test', methods=['POST'])
@require_admin
def ai_llm_test():
    """测试 LLM 连接是否正常"""
    import json as _json
    import urllib.request
    import urllib.parse
    import urllib.error
    import logging

    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的配置'}), 400

    # 多 worker 冷启动：输入框留空时要复用磁盘里已保存的 Key，必须先把配置同步进内存。
    _ensure_llm_applied()

    provider = data.get('provider', '')
    if not provider:
        return jsonify({'success': False, 'message': '请选择提供商'}), 400

    from ai_engine import (PROVIDER_TEMPLATES, filter_chat_models,
                           remember_discovered_models, configure_llm as _configure_llm,
                           format_llm_http_error, LLM as _LLM_test_now,
                           decrypt_api_key as _decrypt_api_key)
    if provider not in PROVIDER_TEMPLATES:
        return jsonify({'success': False, 'message': '不支持的提供商'}), 400

    template = PROVIDER_TEMPLATES[provider]
    # 与 /api/ai/llm/models 共用同一套地址口径（改过 Base URL 的以它为准）。
    api_url = _resolve_endpoint(data, template, provider)
    model = data.get('model') or template.get('default_model', '')
    api_key = str(data.get('api_key') or '').strip()
    _saved_provider = (_LLM_test_now.get('provider') or '').strip()
    try:
        timeout_val = int(data.get('timeout', 15))
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'message': '超时时间必须为数字（秒）'}), 400
    timeout_val = max(1, min(timeout_val, 60))

    if not api_url:
        return jsonify({'success': False, 'message': '请填写 API 地址'})

    # SSRF 防护：与 /api/ai/llm/configure 同一套白名单，禁止内网探测
    if not _is_safe_url(api_url):
        return jsonify({'success': False, 'message': 'API 地址不安全或格式错误'}), 400

    # 检查本地服务
    if provider in ('ollama', 'lmstudio'):
        try:
            parsed_url = api_url.rstrip('/')
            if provider == 'ollama':
                check_url = f"{parsed_url.replace('/api/chat', '')}/api/tags"
            else:
                check_url = f"{parsed_url.replace('/v1/chat/completions', '')}/v1/models"
            req = urllib.request.Request(check_url, headers={'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=5) as resp:
                result = _json.loads(resp.read().decode('utf-8'))
                models = []
                if provider == 'ollama' and 'models' in result:
                    models = [m.get('name', '') for m in result['models']]
                elif 'data' in result:
                    models = [m.get('id', '') for m in result['data']]
                _reset_breaker_silently()      # 测通了：旧失败不该再拦着
                return jsonify({
                    'success': True,
                    'message': f'连接成功！发现 {len(models)} 个模型',
                    'models': models,
                })
        except Exception as e:
            return jsonify({'success': False, 'message': f'连接失败: {str(e)}'})

    # 云端服务 - 发送测试请求
    if not api_key:
        # 输入框在"已配置"时是空的 ⇒ 用**库里存的那份**来测。
        # 否则会出现"明明配好了，点测试却提示请填写 API Key"，
        # 逼用户为了测试再把 Key 翻出来粘一遍（还可能粘错）。
        # ⚠ 只允许同厂商复用：用户切到别的厂商但还没填新 Key 时，绝不能把旧厂商的
        #   Key 发到新厂商（或自定义中转）地址上 —— 既会 401，也是一次凭据外泄。
        if provider == _saved_provider:
            try:
                api_key = _decrypt_api_key(_LLM_test_now.get('api_key') or '')
            except Exception:
                api_key = ''
    if not api_key:
        return jsonify({'success': False, 'message': '请填写 API Key'})

    try:
        # 构建测试消息
        messages = [{'role': 'user', 'content': 'Hi'}]
        payload = {
            'model': model,
            'messages': messages,
            'max_tokens': 10,
            'temperature': 0,
        }

        # 构建请求头
        auth_header = template.get('auth_header', 'Authorization')
        auth_format = template.get('auth_format', 'Bearer {api_key}')
        headers = {'Content-Type': 'application/json'}
        if auth_header and auth_format:
            headers[auth_header] = auth_format.format(api_key=api_key)

        extra_headers = template.get('extra_headers', {})
        headers.update(extra_headers)

        # ---- 备用模型链也一起测（2026-12-16，见 _attach_fallback_probe）----
        def _with_fallbacks(resp_obj):
            # 没传 fallback_models 时：同厂商才沿用已保存的备用链；换了厂商还沿用
            # 旧厂商的模型名，只会把新 Key 拿去打一堆不存在的模型。
            if 'fallback_models' in data:
                _fb_arg = data['fallback_models']
            elif provider == _saved_provider:
                _fb_arg = None
            else:
                _fb_arg = []
            return _attach_fallback_probe(resp_obj, model, _fb_arg, api_url, headers, timeout_val)

        # 顺手问一下「这个账号到底能用哪些模型」——失败不影响主流程。
        # 用途：① 选了不存在/没开通的模型时，错误信息能直接给出可用清单；
        #       ② 成功时也能校验所选模型是否真的在列表里（推荐项漂移的兜底）。
        # 2026-12-17：方舟等厂商的 /models 会把生图/生视频/3D 一起列出来（用户截图里
        # 50 个大半不是聊天模型）。给用户看的「可用模型」以及要写进 discovered_models 的，
        # 都只留能聊天的 —— 与「从厂商获取」端点同一把 filter_chat_models。
        raw_available = _list_remote_models(api_url, headers, timeout_val)
        catalog_models = filter_chat_models(raw_available) if raw_available else []
        available = list(catalog_models)
        # 方舟 /models 不区分账号是否开通：测试连接里展示/回灌的「可用模型」也只留已开通的，
        # 否则提示里会给出 30 个未开通的模型，用户照着选还是 404 ModelNotOpen。
        # 注意：判断「内置清单是否过期」要对照 catalog_models（厂商清单），
        # 不能对照账号已开通的 available，否则没开通内置默认模型会被误报成「厂商已无」。
        if available and _is_ark_endpoint(provider, api_url):
            _ark_active, _ark_inactive, _ark_unknown = _probe_chat_model_availability(
                api_url, headers, available, timeout=min(timeout_val, 8))
            # 方舟 /models 含未开通模型：只把**确认已开通**的留给界面，
            # 未知（超时等）也不冒充可用，避免再把没开通的列成「该账号可用模型」。
            available = list(_ark_active)

        req = urllib.request.Request(
            api_url,
            data=_json.dumps(payload).encode('utf-8'),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_val) as resp:
                result = _json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')[:300] if hasattr(e, 'read') else ''
            technical = f'HTTP {e.code}: {body}'
            info = format_llm_http_error(
                e.code, body, model=model, provider=provider, api_url=api_url)
            if info:
                msg = info['message']
            else:
                msg = technical
                if available:
                    msg += '｜该账号可用模型：' + ', '.join(available[:12])
            # 401/403 是凭据问题，备用模型共用同一把 Key，再测一遍只是同一句错误×3
            fail_obj = {'success': False, 'message': msg,
                        'technical_detail': technical,
                        'available_models': available[:50]}
            if info:
                fail_obj.update({
                    'error_code': info.get('code', ''),
                    'error_title': info.get('title', ''),
                    'model_error': bool(info.get('model_error')),
                })
            if e.code in (401, 403):
                return jsonify(fail_obj)
            return jsonify(_with_fallbacks(fail_obj))

        if 'choices' in result and result['choices']:
            reply = result['choices'][0].get('message', {}).get('content', 'Connected')
            resp_obj = {
                'success': True,
                'message': '连接成功！',
                'reply': reply[:100],
            }
            if available:
                resp_obj['available_models'] = available[:50]
                resp_obj['model_ok'] = (not model) or (model in available)
                if model and model not in available:
                    resp_obj['message'] = (
                        '连接成功，但所选模型 %s 不在该账号的可用模型列表里（仍可能可用，'
                        '如自定义/别名模型）。该账号可用：%s' % (model, ', '.join(available[:10]))
                    )
            # ---- 内置清单是否可能整体过期（2026-10-05 对照 DeepSeek Harness 补）----
            # 为什么必须单独判：model_ok 只看**用户选中的那一个**模型。
            # 但真正的事故形态是「厂商把整份清单都换了名」——
            # 2026-10-05 DeepSeek 退役 deepseek-v4-flash 就是这种：
            # 用户没动任何设置，default_model 指向一个已不存在的名字，
            # 于是**每一次真实对话都 404**，而「测试连接」用的路径
            # （前端明文 key + 另一个端点）照样显示成功。
            # 判据：厂商清单里**一个内置模型名都对不上** ⇒ 清单整体过期（强信号）。
            # 部分对不上只提示、不判失败（厂商保留旧别名是常见做法）。
            builtin = [m for m in (template.get('models') or []) if isinstance(m, str) and m.strip()]
            # 用厂商原始聊天清单判断过期；方舟账号未开通的模型仍在厂商清单里，不算过期
            if catalog_models and builtin:
                hit = [m for m in builtin if m in catalog_models]
                stale = [m for m in builtin if m not in catalog_models]
                if not hit:
                    resp_obj['catalog_stale'] = True
                    resp_obj['stale_models'] = stale[:20]
                    resp_obj['message'] = (
                        '连接成功，但内置模型清单已过期：本应用内置的 %d 个模型名在厂商当前清单里'
                        '一个都找不到。已自动获取该厂商现在账号可用的 %d 个模型并填入下拉框：%s。'
                        '请重新选择模型后保存。'
                        % (len(builtin), len(available), ', '.join(available[:10]))
                    )
                elif stale:
                    resp_obj['stale_models'] = stale[:20]
            # 2026-12-17：测试成功且拿到了厂商清单 ⇒ 顺手记成 discovered_models（按厂商合并 + 落盘）。
            # 否则「在试新厂商、还没点保存」时，从下拉框里挑的厂商新模型会在保存那一刻被
            # _resolve_model_choice 当成不存在而回落默认值。
            if available:
                try:
                    merged, _ch = remember_discovered_models(provider, available)
                    if merged:
                        _save_llm_config(_configure_llm({'discovered_models': merged}))
                except Exception as e:
                    logger.warning('记住测试时取到的厂商模型清单失败（不影响本次测试）: %s', e)
            _reset_breaker_silently()          # 测通了：旧失败不该再拦着对话
            return jsonify(_with_fallbacks(resp_obj))
        else:
            return jsonify(_with_fallbacks({'success': False, 'message': '响应格式异常'}))
    except urllib.error.HTTPError as e:
        body = e.read().decode('utf-8', errors='replace')[:300] if hasattr(e, 'read') else ''
        info = format_llm_http_error(
            e.code, body, model=model, provider=provider, api_url=api_url)
        return jsonify({'success': False,
                        'message': info['message'] if info else f'HTTP {e.code}: {body}',
                        'technical_detail': f'HTTP {e.code}: {body}',
                        **({'error_code': info.get('code', ''),
                            'error_title': info.get('title', ''),
                            'model_error': bool(info.get('model_error'))} if info else {})})
    except urllib.error.URLError as e:
        return jsonify({'success': False, 'message': f'连接失败: {str(e.reason)}'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'测试失败: {str(e)}'})


@bp.route('/api/ai/ollama/models', methods=['GET'])
def ai_ollama_models():
    """获取 Ollama 本地已安装的模型列表"""
    # 多 worker 冷启动：地址来自已保存的 LLM 配置，先同步再读
    _ensure_llm_applied()
    from ai_engine import LLM, PROVIDER_TEMPLATES
    import urllib.request
    import urllib.parse
    import json as _json

    url = LLM.get('api_url') or PROVIDER_TEMPLATES['ollama']['api_url']
    parsed = urllib.parse.urlparse(url)

    # 安全：仅允许本地地址
    if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        return jsonify({'success': False, 'message': '仅支持本地 Ollama'}), 403

    try:
        api_url = url.rsplit('/api/chat', 1)[0] + '/api/tags'
        req = urllib.request.Request(api_url)
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = _json.loads(resp.read().decode('utf-8'))
            models = [m.get('name', '') for m in data.get('models', []) if m.get('name')]
            return jsonify({'success': True, 'models': models})
    except Exception as e:
        return jsonify({'success': False, 'message': f'无法连接 Ollama: {str(e)[:100]}'})


@bp.route('/api/ai/lmstudio/models', methods=['GET'])
def ai_lmstudio_models():
    """获取 LM Studio 本地已加载的模型列表"""
    # 多 worker 冷启动：地址来自已保存的 LLM 配置，先同步再读
    _ensure_llm_applied()
    from ai_engine import get_lmstudio_models
    ok, result = get_lmstudio_models()
    if ok:
        return jsonify({'success': True, 'models': result})
    else:
        return jsonify({'success': False, 'message': result})


@bp.route('/api/ai/llm/configure', methods=['POST'])
@require_admin
def ai_llm_configure():
    """配置 LLM（含同意门控与地址白名单校验）"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的配置'}), 400

    # 多 worker 冷启动：下面要拿内存里的 provider 判断「留空 Key 是否沿用旧配置」，
    # 没同步过时内存是空 provider，会把同一厂商误判成「换了厂商」从而清掉已存 Key。
    _ensure_llm_applied()

    from ai_engine import PROVIDER_TEMPLATES, configure_llm

    provider = data.get('provider', '')
    if provider != '' and provider not in PROVIDER_TEMPLATES:
        return jsonify({'success': False, 'message': '不支持的厂商'}), 400

    # 云端厂商必须取得用户明确同意（儿童健康数据外发合规要求）；本地服务无需同意。
    # bool("false") == True 会把「不同意」当成「同意」放行 —— 法律留痕语义绝不能反转。
    ok_cc, consent_cloud, cc_err = as_flag(data.get('consent_cloud'), 'consent_cloud')
    if not ok_cc:
        return jsonify({'success': False, 'message': cc_err}), 400
    consent_cloud = bool(consent_cloud)
    if provider not in ('', 'ollama', 'lmstudio') and not consent_cloud:
        return jsonify({'success': False, 'message': '需先同意数据外发条款'}), 403

    # 关闭大模型时连备用链一起清掉：留着只会在下次启用别的厂商时指向上一家的模型名。
    if provider == '' and 'fallback_models' not in data:
        data['fallback_models'] = []

    # SSRF 防护：验证 api_url 和 base_url（_is_safe_url 为模块级函数）
    # 验证 base_url
    base_url = data.get('base_url', '')
    if base_url and not _is_safe_url(base_url):
        return jsonify({'success': False, 'message': 'Base URL 地址不安全或格式错误'}), 400

    # 验证 api_url
    api_url = data.get('api_url', '')
    if api_url and not _is_safe_url(api_url):
        return jsonify({'success': False, 'message': 'API URL 地址不安全或格式错误'}), 400

    # 本地服务仅允许本机地址
    if provider in ('ollama', 'lmstudio') and api_url:
        if not (api_url.startswith('http://localhost') or api_url.startswith('http://127.')):
            data.pop('api_url')

    api_key = data.get('api_key')
    if api_key is not None and len(str(api_key)) > 200:
        return jsonify({'success': False, 'message': 'API Key 无效'}), 400

    # ⚠ 输入框在"已配置"时是空的（只显示占位提示「已配置 API Key（输入新值以替换）」），
    # 前端照样会把空串发过来（saveLLMConfig 恒定带 api_key 字段）。
    # 若把空串当成"清空"，用户改个温度再点保存，已存的 Key 就被抹掉了 ——
    # 之后一切调用 401、静默回退规则引擎，而界面看着"配置还在"。
    # 规则：留空 = 不修改；只有显式关闭 LLM（provider 为空）或**换了厂商**时才清掉，
    # 后者是因为把 A 厂商的 Key 拿去打 B 厂商接口必然 401，不如逼用户重填。
    if not str(api_key or '').strip():
        from ai_engine import LLM as _LLM_now
        provider_changed = (provider or '') != (_LLM_now.get('provider') or '')
        if provider and not provider_changed:
            data.pop('api_key', None)          # 保留已存 Key，本次不动它
        else:
            data['api_key'] = ''               # 关闭 / 换厂商：清掉旧凭据

    # 处理自定义模型列表
    custom_models = data.get('custom_models', [])
    if isinstance(custom_models, list):
        # 过滤空值和过长的模型名
        custom_models = [str(m).strip() for m in custom_models if m and len(str(m).strip()) < 100]
        data['custom_models'] = custom_models
    else:
        data['custom_models'] = []

    # 处理备用模型链（2026-12-16，参照 magpie 的 routing=order）：
    # 前端传数组，也容忍用户手填的 "a, b" 字符串；真正的去空/去重/去主模型/限长
    # 统一在 configure_llm 的收口里做（那里同时管着落盘与回灌两条路）。
    if 'fallback_models' in data:
        fb = data.get('fallback_models')
        if isinstance(fb, list):
            data['fallback_models'] = [str(m).strip() for m in fb
                                       if m and len(str(m).strip()) < 100][:5]
        elif isinstance(fb, str):
            data['fallback_models'] = fb
        else:
            data['fallback_models'] = []

    # 处理视觉模型字段
    if 'vision_enabled' in data:
        ok_ve, vision_enabled, ve_err = as_flag(data.get('vision_enabled'), 'vision_enabled')
        if not ok_ve:
            return jsonify({'success': False, 'message': ve_err}), 400
        data['vision_enabled'] = bool(vision_enabled)
    if 'vision_model' not in data:
        data['vision_model'] = ''

    data['consent_cloud'] = consent_cloud
    config = configure_llm(data)
    if not _save_llm_config(config):
        # 内存里 configure_llm 已改过，但磁盘没写成：明确告诉用户失败，别让
        # 界面弹「配置已更新」后下次重启又回到旧配置。
        return jsonify({'success': False, 'message': '保存失败：配置未能写入本地数据库，请稍后重试'}), 500
    # 配置变了 ⇒ 熔断器与回答缓存都要作废，否则"改完像没生效"
    _reset_breaker_silently()
    _clear_ai_cache_silently()

    return jsonify({
        'success': True,
        'message': '配置已更新',
        'config': {k: v for k, v in config.items() if k != 'api_key'}  # 不返回 api_key
    })


# ==================== AI 周报/月报 API ====================

@bp.route('/api/ai/report/weekly/<int:baby_id>', methods=['GET'])
def ai_weekly_report(baby_id):
    """生成周报"""
    _ensure_llm_applied()
    from ai_engine import generate_weekly_report
    db = get_db()
    result = generate_weekly_report(db, baby_id)
    return jsonify(result)


@bp.route('/api/ai/report/monthly/<int:baby_id>', methods=['GET'])
def ai_monthly_report(baby_id):
    """生成月报"""
    _ensure_llm_applied()
    from ai_engine import generate_monthly_report
    db = get_db()
    result = generate_monthly_report(db, baby_id)
    return jsonify(result)


# ==================== 聊天历史 API ====================

@bp.route('/api/ai/chat/history/<int:baby_id>', methods=['GET'])
def ai_get_history(baby_id):
    """获取聊天历史"""
    try:
        from ai_engine import get_chat_history
        db = get_db()
        history = get_chat_history(db, baby_id, limit=50)
        return jsonify({'success': True, 'history': history})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("get_chat_history error: %s", e)
        return jsonify({'success': True, 'history': []})


@bp.route('/api/ai/chat/history/<int:baby_id>', methods=['DELETE'])
@require_admin
def ai_clear_history(baby_id):
    """清除聊天历史"""
    try:
        from ai_engine import clear_chat_history
        db = get_db()
        clear_chat_history(db, baby_id)
        return jsonify({'success': True, 'message': '聊天历史已清除'})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("clear_chat_history error: %s", e)
        return jsonify({'success': False, 'message': '清除失败'})


# ==================== AI 数据写入 API ====================
# AI 生成草稿，用户确认后保存（不自动写入数据库）

def _get_baby_context(db, baby_id):
    """获取宝宝信息上下文（供 AI 生成使用）"""
    if not db or not baby_id:
        return {}
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return {}
    # 注意：连接开启了 row_factory = sqlite3.Row，Row 没有 .get()，
    # 必须先转成 dict，否则调用方（日记/完整日记生成）会 AttributeError 500。
    baby = dict(baby)
    from ai_engine import get_age_months
    return {
        'name': baby.get('name', '宝宝'),
        'birthday': baby.get('birthday', ''),
        'gender': baby.get('gender', ''),
        'age_months': get_age_months(baby.get('birthday', '')),
    }


@bp.route('/api/ai/write/diary', methods=['POST'])
def ai_write_diary():
    """AI 生成育儿日记草稿"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    user_input = data.get('input', '')
    baby_id = data.get('baby_id')
    db = get_db() if baby_id else None

    # 确保 LLM 配置已应用
    _ensure_llm_applied()

    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    baby_ctx = _get_baby_context(db, baby_id) if db else {}

    from ai_writer import generate_diary_entry
    ok, content = generate_diary_entry(baby_ctx, user_input)

    if ok:
        return jsonify({
            'success': True,
            'content': content,
            'message': '日记草稿已生成，请编辑后保存',
        })
    else:
        return jsonify({'success': False, 'message': '生成失败，请检查 AI 配置或稍后重试'}), 500


@bp.route('/api/ai/write/photo-description', methods=['POST'])
def ai_write_photo_description():
    """AI 生成照片描述"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    photo_context = {
        'baby_name': data.get('baby_name', ''),
        'age_months': data.get('age_months'),
        'photo_time': data.get('photo_time', ''),
        'location': data.get('location', ''),
        'notes': data.get('notes', ''),
    }

    from ai_writer import generate_photo_description
    ok, content = generate_photo_description(photo_context)

    if ok:
        return jsonify({
            'success': True,
            'content': content,
            'message': '照片描述已生成',
        })
    else:
        return jsonify({'success': False, 'message': '生成失败，请检查 AI 配置或稍后重试'}), 500


@bp.route('/api/ai/write/extract-feeding', methods=['POST'])
def ai_extract_feeding():
    """AI 从自然语言提取喂养记录"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    user_input = data.get('input', '')
    if not user_input:
        return jsonify({'success': False, 'message': '请输入描述'}), 400

    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_feeding_record
    ok, record = extract_feeding_record(user_input)

    if ok and record:
        return jsonify({
            'success': True,
            'record': record,
            'message': '已提取喂养记录，请确认后保存',
        })
    else:
        return _ai_write_fail('无法识别，请手动填写或换一种描述')


@bp.route('/api/ai/write/extract-sleep', methods=['POST'])
def ai_extract_sleep():
    """AI 从自然语言提取睡眠记录"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    user_input = data.get('input', '')
    if not user_input:
        return jsonify({'success': False, 'message': '请输入描述'}), 400

    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_sleep_record
    ok, record = extract_sleep_record(user_input)

    if ok and record:
        return jsonify({
            'success': True,
            'record': record,
            'message': '已提取睡眠记录，请确认后保存',
        })
    else:
        return _ai_write_fail('无法识别，请手动填写或换一种描述')


@bp.route('/api/ai/write/suggest-milestones', methods=['POST'])
def ai_suggest_milestones():
    """AI 建议发育里程碑"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    baby_context = {
        'age_months': data.get('age_months', 0),
        'gender': data.get('gender', ''),
    }
    recent = data.get('recent_performance', '')

    from ai_writer import suggest_milestones
    ok, suggestions = suggest_milestones(baby_context, recent)

    if ok:
        return jsonify({
            'success': True,
            'suggestions': suggestions,
            'message': f'找到 {len(suggestions)} 个建议里程碑',
        })
    else:
        return jsonify({'success': False, 'message': '生成失败，请检查 AI 配置或稍后重试'}), 500


@bp.route('/api/ai/write/weekly-summary', methods=['POST'])
def ai_write_weekly_summary():
    """AI 生成周报文字总结"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400

    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    baby_context = {
        'name': data.get('baby_name', '宝宝'),
        'age_months': data.get('age_months'),
    }
    weekly_data = data.get('weekly_data', {})

    from ai_writer import generate_weekly_summary
    ok, content = generate_weekly_summary(baby_context, weekly_data)

    if ok:
        return jsonify({
            'success': True,
            'content': content,
            'message': '周报总结已生成',
        })
    else:
        return jsonify({'success': False, 'message': '生成失败，请检查 AI 配置或稍后重试'}), 500


# ==================== 全记录类型 AI 提取 API ====================
# 所有记录类型均支持自然语言 → 结构化数据提取

def _check_llm_available():
    """检查 LLM 是否可用"""
    _ensure_llm_applied()
    from ai_engine import LLM
    if not LLM.get('provider'):
        return False
    return True


@bp.route('/api/ai/write/extract-diaper', methods=['POST'])
def ai_extract_diaper():
    """AI 提取换尿布记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_diaper_record
    ok, record = extract_diaper_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取换尿布记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-care', methods=['POST'])
def ai_extract_care():
    """AI 提取日常照护 / 早教打卡记录（洗澡/抚触/喝水/补剂/早教练习…）"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_care_record
    ok, record = extract_care_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取照护记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-growth', methods=['POST'])
def ai_extract_growth():
    """AI 提取成长记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_growth_record
    ok, record = extract_growth_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取成长记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-temperature', methods=['POST'])
def ai_extract_temperature():
    """AI 提取体温记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_temperature_record
    ok, record = extract_temperature_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取体温记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-medication', methods=['POST'])
def ai_extract_medication():
    """AI 提取用药记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_medication_record
    ok, record = extract_medication_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取用药记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-vaccine', methods=['POST'])
def ai_extract_vaccine():
    """AI 提取疫苗记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_vaccine_record
    ok, record = extract_vaccine_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取疫苗记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-pumping', methods=['POST'])
def ai_extract_pumping():
    """AI 提取吸奶记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_pumping_record
    ok, record = extract_pumping_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取吸奶记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-milestone', methods=['POST'])
def ai_extract_milestone():
    """AI 提取里程碑记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_milestone_record
    ok, record = extract_milestone_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取里程碑记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-teething', methods=['POST'])
def ai_extract_teething():
    """AI 提取出牙记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_teething_record
    ok, record = extract_teething_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取出牙记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-allergy-test', methods=['POST'])
def ai_extract_allergy_test():
    """AI 提取过敏测试记录"""
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_writer import extract_allergy_test_record
    ok, record = extract_allergy_test_record(data['input'])
    if ok:
        return jsonify({'success': True, 'record': record, 'message': '已提取过敏测试记录，请确认后保存'})
    return _ai_write_fail('无法识别，请手动填写')


@bp.route('/api/ai/write/extract-auto', methods=['POST'])
def ai_extract_auto():
    """小萌对话内直接记录：自动识别记录类型并提取字段（需用户授权）

    与 11 个 extract-* 的区别：用户没选类型——他在小萌对话框里随口说，
    类型也在这里一起认。授权由 LLM['ai_record_authorized'] 把关（默认开启），
    关掉时这里必须真的拒绝：只靠前端不弹框等于没有授权，
    前端状态是可以被绕过的（直接 POST 这个端点就行）。
    """
    data = json_body()
    if not data or not data.get('input'):
        return jsonify({'success': False, 'message': '请输入描述'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    from ai_engine import LLM
    if not LLM.get('ai_record_authorized', True):
        return jsonify({
            'success': False,
            'message': '对话内直接记录未授权，请到 设置 → AI 大模型 开启「允许在小萌对话里直接记录」',
            'not_authorized': True,
        }), 403

    from ai_writer import extract_auto_record
    ok, result = extract_auto_record(data['input'])
    if not ok or not result:
        return _ai_write_fail('无法识别，请手动填写或换一种描述')

    rtype = result.get('type')
    record = result.get('record')
    if rtype != 'none' and not record:
        return _ai_write_fail('无法识别，请手动填写或换一种描述')
    return jsonify({
        'success': True,
        'type': rtype,
        'record': record,
        'message': '识别到一条记录，请确认后保存' if rtype != 'none' else '这句话不像一条记录',
    })


@bp.route('/api/ai/write/full-diary', methods=['POST'])
def ai_write_full_diary():
    """AI 生成完整日记（含标题和正文）"""
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效的请求'}), 400
    if not _check_llm_available():
        return jsonify({'success': False, 'message': '请先配置 AI 大模型'}), 400

    baby_id = data.get('baby_id')
    db = get_db() if baby_id else None
    baby_ctx = _get_baby_context(db, baby_id) if db else {}

    from ai_writer import generate_full_diary
    ok, diary = generate_full_diary(baby_ctx, data.get('input', ''))
    if ok:
        return jsonify({'success': True, 'diary': diary, 'message': '日记已生成，请编辑后保存'})
    return jsonify({'success': False, 'message': '生成失败，请检查 AI 配置或稍后重试'}), 500
