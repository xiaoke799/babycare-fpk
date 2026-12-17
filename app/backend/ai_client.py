#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
AI 客户端韧性层。
为 LLM 调用提供：重试、熔断、缓存、超时控制。
与 ai_engine.py 的规则引擎互补：本模块负责"怎么调"，ai_engine.py 负责"怎么答"。
"""

import json
import re
import logging
import time
import hashlib
import threading
import functools
from collections import OrderedDict
from typing import Optional, Tuple, Dict, Any

logger = logging.getLogger(__name__)


def _trace(step, msg, trace_id=None) -> None:
    """链路日志（复用 ai_engine 的脱敏 + 一行化规则）。

    ai_client 是 ai_engine 的"外层"（重试/熔断/缓存都在这层），
    以前这层的两个前置拦截是完全静默的，是"配置看着没问题却不生效"的
    头号藏身处。这里把每一步都记下来，和 ai_engine 里那些 trace 拼成一条链。

    trace_id 由 call_llm_with_resilience 生成后往下传，**重试也复用同一个**，
    所以 `grep 'llm#<id>'` 能一次捞全这趟调用的所有日志。
    """
    try:
        from ai_engine import llm_trace, _new_trace_id
        llm_trace(trace_id or _new_trace_id(), step, msg)
    except Exception:
        try:
            logger.info('[llm] %s %s', step, msg)
        except Exception:
            pass


# ==================== LRU 缓存 ====================

class LRUCache:
    """线程安全的 LRU 缓存，用于缓存 LLM 回复"""

    def __init__(self, max_size: int = 100, ttl_seconds: int = 3600):
        self._cache: OrderedDict = OrderedDict()
        self._max_size = max_size
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key not in self._cache:
                self._misses += 1
                return None
            value, expire_at = self._cache[key]
            if time.time() > expire_at:
                del self._cache[key]
                self._misses += 1
                return None
            # 移到末尾（最近使用）
            self._cache.move_to_end(key)
            self._hits += 1
            return value

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            if key in self._cache:
                del self._cache[key]
            elif len(self._cache) >= self._max_size:
                self._cache.popitem(last=False)  # 淘汰最久未用
            self._cache[key] = (value, time.time() + self._ttl)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    @property
    def stats(self) -> dict:
        with self._lock:
            total = self._hits + self._misses
            return {
                "size": len(self._cache),
                "max_size": self._max_size,
                "hits": self._hits,
                "misses": self._misses,
                "hit_rate": round(self._hits / total, 3) if total > 0 else 0,
            }


# ==================== 熔断器 ====================

class CircuitBreaker:
    """
    熔断器（三态：闭合 → 断开 → 半开）
    
    - 闭合态：正常调用，失败计数达阈值转断开
    - 断开态：快速失败，超时后半开试探
    - 半开态：允许一次试探调用，成功转闭合，失败回断开
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
        success_threshold: int = 2,
    ):
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._success_threshold = success_threshold
        self._state = self.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time = 0.0
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            # 检查是否该从断开转半开
            if self._state == self.OPEN:
                if time.time() - self._last_failure_time >= self._recovery_timeout:
                    self._state = self.HALF_OPEN
                    self._success_count = 0
            return self._state

    def record_success(self) -> None:
        with self._lock:
            if self._state == self.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self._success_threshold:
                    self._state = self.CLOSED
                    self._failure_count = 0
            else:
                self._failure_count = 0

    def record_failure(self) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.time()
            if self._state == self.HALF_OPEN:
                self._state = self.OPEN
            elif self._failure_count >= self._failure_threshold:
                self._state = self.OPEN

    def can_execute(self) -> bool:
        s = self.state  # 触发状态检查
        return s != self.OPEN

    @property
    def stats(self) -> dict:
        return {
            "state": self.state,
            "failure_count": self._failure_count,
            "success_count": self._success_count,
        }


# ==================== 重试装饰器 ====================

def retry_with_backoff(
    max_retries: int = 2,
    base_delay: float = 1.0,
    max_delay: float = 10.0,
    retryable_exceptions: tuple = (Exception,),
):
    """
    指数退避重试装饰器。
    
    Args:
        max_retries: 最大重试次数
        base_delay: 基础延迟（秒）
        max_delay: 最大延迟（秒）
        retryable_exceptions: 触发重试的异常类型
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            last_exception = None
            for attempt in range(max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except retryable_exceptions as e:
                    last_exception = e
                    if attempt < max_retries:
                        delay = min(base_delay * (2 ** attempt), max_delay)
                        logger.warning(
                            "%s 第 %d/%d 次重试 (%.1fs): %s",
                            func.__name__, attempt + 1, max_retries, delay, e,
                        )
                        time.sleep(delay)
            raise last_exception
        return wrapper
    return decorator


# ==================== 重试异常 ====================

class LLMCallError(Exception):
    """LLM 调用失败（可重试）。

    ai_engine.call_llm 不会抛异常（内部捕获后返回 (False, None)），
    所以用它把"返回值层面的失败"转成异常，交给退避重试装饰器处理。
    """


# ==================== 缓存键生成 ====================

def _make_cache_key(question: str, baby_context: Optional[str] = None, history: Optional[list] = None, model: Optional[str] = None, provider: Optional[str] = None, max_tokens: Optional[int] = None) -> str:
    """生成缓存键（厂商 + 模型 + 问题 + 上下文 + 最近历史哈希 + 长度上限）

    必须带上 provider：不同厂商可能存在同名模型（如 qwen 与自定义），
    否则切换厂商后会命中上一家厂商留下的答案。
    也必须带上 max_tokens：同一提示词用 500 与 2000 的预算问，答案长度本就不同，
    复用了就相当于把短答当成满足长请求的结果返回。
    """
    # 包含最近2条历史消息的哈希（避免对话上下文中返回过时答案）
    hist_hash = ""
    if history:
        recent = history[-2:] if len(history) >= 2 else history
        hist_str = json.dumps(recent, ensure_ascii=False, sort_keys=True)
        hist_hash = hashlib.md5(hist_str.encode("utf-8")).hexdigest()[:8]
    raw = (f"{provider or ''}|{model or ''}|{question}|{baby_context or ''}|{hist_hash}"
           f"|mt={max_tokens or 0}")
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# ==================== 全局实例 ====================

_llm_cache = LRUCache(max_size=200, ttl_seconds=7200)  # 2小时TTL

# 熔断器**按 provider|model 隔离**（2026-12-16，参照 magpie 的 routing=order 改造）：
# 以前全局只有一个熔断器 —— 主模型 401/超时连续 5 次之后，连"还从没试过的备用模型"
# 也被一起拦掉，等于把唯一的退路和故障点绑在了同一根线上。现在谁失败谁自己熔断。
_breakers: Dict[str, CircuitBreaker] = {}
_breakers_lock = threading.Lock()

# 最近一次真实调用最终落在哪个模型上：主模型挂了切到备用时，界面要能说清"这答案是谁答的"
_LAST_USED_MODEL = ''
_LAST_FALLBACK_USED = False


def _breaker_key(provider, model) -> str:
    return '%s|%s' % (provider or '', model or '')


def _breaker_for(provider, model) -> CircuitBreaker:
    """取（或首次创建）某个 provider+model 的熔断器"""
    key = _breaker_key(provider, model)
    with _breakers_lock:
        b = _breakers.get(key)
        if b is None:
            b = CircuitBreaker(failure_threshold=5, recovery_timeout=120.0)
            _breakers[key] = b
        return b


def _candidate_models(model: Optional[str]) -> list:
    """本次调用的候选模型链：主模型在前，备用模型按配置顺序排后（去重、去空）。

    语义参照 magpie 的 routing=order：先问第一个，答不上来再问下一个。
    一个候选都没有（未选模型 = 用厂商默认模型）时返回 [None]，仍然要试一次。
    """
    chain = []
    try:
        from ai_engine import LLM
        primary = (model or LLM.get('model') or '').strip()
        fallbacks = LLM.get('fallback_models') or []
    except Exception:
        primary = (model or '').strip()
        fallbacks = []
    if primary:
        chain.append(primary)
    if isinstance(fallbacks, str):
        fallbacks = re.split(r'[,，;；\n]+', fallbacks)
    if isinstance(fallbacks, (list, tuple)):
        for m in fallbacks:
            name = str(m or '').strip()
            if name and name not in chain:
                chain.append(name)
    return chain or [None]


def _set_last_used(provider, model, fallback_used) -> None:
    global _LAST_USED_MODEL, _LAST_FALLBACK_USED
    _LAST_USED_MODEL = '%s|%s' % (provider or '', model or '')
    _LAST_FALLBACK_USED = bool(fallback_used)


def get_last_used_model() -> Tuple[str, bool]:
    """最近一次成功调用用的模型（provider|model）与"是否切换到了备用模型" """
    return _LAST_USED_MODEL, _LAST_FALLBACK_USED


# ==================== 候选链失败留痕 ====================
# 背景（2026-12-16）：主备链上线后，失败提示只剩「最后一个模型的最后一次错误」。
#   主模型超时、备用模型名写错时，家长看到的是 404 model not found —— 他去查主模型
#   怎么查都对，因为那个 404 根本不是主模型报的；反过来主模型的错也会被最后一跳盖掉。
#   参照 magpie「每次尝试都留痕」，这里把每个候选模型各自的结局都记下来，
#   失败提示能逐条说清是谁的错、错在哪。
_LAST_CHAIN_FAILURES: list = []
_MAX_CHAIN_FAILURES = 5


def _last_error_text() -> str:
    """取 ai_engine 记下的本次真实报错（已脱敏、一行化、160 字上限）"""
    try:
        from ai_engine import get_last_llm_error
        return (get_last_llm_error() or '').strip()[:160]
    except Exception:
        return ''


def reset_chain_failures() -> None:
    del _LAST_CHAIN_FAILURES[:]


def _record_chain_failure(model, index, kind, error='') -> None:
    """记一个候选模型的结局：kind ∈ error / exception / breaker"""
    if len(_LAST_CHAIN_FAILURES) >= _MAX_CHAIN_FAILURES:
        return
    text = str(error or '')[:160]
    try:
        from ai_engine import _sanitize_llm_error
        text = _sanitize_llm_error(text)
    except Exception:
        pass
    _LAST_CHAIN_FAILURES.append({
        'model': str(model or ''),
        'index': int(index or 0),
        'kind': str(kind or 'error'),
        'error': text,
    })


def get_last_chain_failures() -> list:
    """最近一次调用里各候选模型的失败明细（成功返回时也保留，用于排查「为什么切过去了」）"""
    return [dict(x) for x in _LAST_CHAIN_FAILURES]


def summarize_chain_failures(failures=None, limit: int = 3) -> str:
    """把候选链的逐模型失败拼成一句人能直接照着排查的话。

    返回值约定（调用方据此决定要不要用）：
      ''            → 没什么可补充的：单模型的一次失败交给 get_last_llm_error() 的旧文案，
                      逐字不变（避免为了多模型把单模型的老提示改坏）
      '所有候选…'    → 每个候选都在熔断中、一个请求都没发出去
      '主模型…；备用1…' → 多候选各自的错，按链上顺序
    """
    items = get_last_chain_failures() if failures is None else list(failures or [])
    if not items:
        return ''
    if all(str(i.get('kind') or '') == 'breaker' for i in items):
        return '所有候选模型都在熔断中，本次未发起任何请求（约 2 分钟后自动恢复）'
    if len(items) == 1:
        return ''
    parts = []
    for it in items[:limit]:
        idx = int(it.get('index') or 0)
        name = str(it.get('model') or '') or '(厂商默认模型)'
        label = '主模型' if idx == 0 else '备用%d' % idx
        if str(it.get('kind') or '') == 'breaker':
            parts.append('%s %s：熔断中，本次跳过' % (label, name))
        else:
            parts.append('%s %s：%s' % (label, name,
                                        str(it.get('error') or '') or '调用失败（未给出原因）'))
    text = '；'.join(parts)
    if len(items) > limit:
        text += '；另有 %d 个候选略' % (len(items) - limit)
    return text


def _attempt_once(question, baby_context, history, model, tools, execute_tool_fn,
                  max_tool_rounds, max_tokens, trace_id):
    """按候选模型真正打一次（工具调用 / 普通对话两条路）"""
    if tools:
        from ai_engine_tooling import call_llm_with_tools
        from ai_engine import LLM, SYSTEM_PROMPT

        messages = [{'role': 'system', 'content': LLM.get('system_prompt') or SYSTEM_PROMPT}]
        if baby_context:
            messages.append({'role': 'system', 'content': f'宝宝数据：{baby_context}'})
        if history:
            messages.extend(history)
        messages.append({'role': 'user', 'content': question})
        return call_llm_with_tools(
            messages,
            tools,
            model_override=model,
            execute_tool_fn=execute_tool_fn,
            max_rounds=max_tool_rounds,
            trace_id=trace_id,
        )
    return _call_llm_with_retry(question, baby_context, history, model,
                                max_tokens=max_tokens, trace_id=trace_id)


# ==================== 带韧性的 LLM 调用 ====================

def call_llm_with_resilience(
    question: str,
    baby_context: Optional[str] = None,
    history: Optional[list] = None,
    use_cache: bool = True,
    model: Optional[str] = None,
    tools: Optional[list] = None,
    execute_tool_fn=None,
    max_tool_rounds: int = 5,
    max_tokens: Optional[int] = None,
    trace_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """
    带完整韧性保护的 LLM 调用（支持工具调用 / Function Calling）。

    流程：候选链（主模型 → 备用模型）逐个试，每个候选内部：
          缓存查询 → 该模型自己的熔断检查 → 重试调用 → 结果缓存

    Args:
        model: 临时指定本次调用的模型（如 AI 对话页选择），不同模型缓存互不命中
        tools: 工具定义列表（OpenAI function calling 格式）
        execute_tool_fn: (tool_name, args_dict) -> dict 的执行回调
        max_tool_rounds: 工具调用最大循环次数
        trace_id: 本次调用的链路 id；不传就自动生成。**切换备用模型与重试都复用它**，
                  这样一个 trace id 就能 grep 出同一趟调用的全部日志。

    Returns:
        (success, answer)
    """
    # 本趟调用的链路 id：往下贯穿到重试、备用切换与底层 HTTP，日志可用 grep 'llm#<id>' 一次捞全
    if not trace_id:
        try:
            from ai_engine import _new_trace_id
            trace_id = _new_trace_id()
        except Exception:
            trace_id = None

    try:
        from ai_engine import LLM
        provider = LLM.get('provider') or ''
    except Exception:
        provider = ''

    candidates = _candidate_models(model)
    # 每趟调用重置留痕：上一趟的失败不能算到这一趟头上
    reset_chain_failures()
    if len(candidates) > 1:
        _trace('②', '模型主备链：%s（按顺序切换，前一个答不上来才问下一个）'
               % ' → '.join(str(c or '(厂商默认)') for c in candidates), trace_id)

    # 1. 缓存预检：整条候选链一起查（仅当无工具调用时）
    #    ⚠ 必须"先全查再开打"：主模型已经坏了的时候，如果逐个边打边查，
    #      每次都要先白打一遍主模型（连重试 + 退避）才轮到备用模型的缓存。
    #    ⚠ 缓存键带候选模型：切到备用模型后不会命中主模型留下的答案。
    if use_cache and not tools:
        for idx, cand in enumerate(candidates):
            cached = _llm_cache.get(_make_cache_key(question, baby_context, history, cand,
                                                    provider, max_tokens))
            if cached is not None:
                logger.debug("LLM 缓存命中: %s...", question[:30])
                _trace('⓪', '缓存命中（provider=%s model=%s）→ 直接返回旧答案，未发起真实调用'
                       % (provider or '(空)', cand or '(默认)'), trace_id)
                _set_last_used(provider, cand, idx > 0)
                return True, cached

    for idx, cand in enumerate(candidates):
        # 2. 该候选模型自己的熔断检查（别的模型挂了不该连累它）
        breaker = _breaker_for(provider, cand)
        if not breaker.can_execute():
            logger.warning("模型 %s 熔断中，跳过", cand or '(默认)')
            _trace('②', '模型 %s 熔断中（连续失败达阈值，约 %ss 后自动半开试探）→ 跳过，试下一个'
                   % (cand or '(厂商默认)', getattr(breaker, '_recovery_timeout', '?')), trace_id)
            _record_chain_failure(cand, idx, 'breaker')
            continue

        # 3. 实际调用（带重试）
        try:
            ok, answer = _attempt_once(question, baby_context, history, cand, tools,
                                       execute_tool_fn, max_tool_rounds, max_tokens, trace_id)
        except Exception as e:
            breaker.record_failure()
            logger.error("LLM 调用异常(model=%s): %s", cand, e)
            _trace('✗', '模型 %s 韧性层异常中止 %s: %s → 熔断失败计数 %s，试下一个'
                   % (cand or '(默认)', type(e).__name__, e, breaker.state), trace_id)
            # 重试装饰器抛的只是「LLM 调用未成功」这类壳子异常，真实原因在 ai_engine
            # 记下的 _LAST_LLM_ERROR 里，优先用它
            _record_chain_failure(cand, idx, 'exception',
                                  _last_error_text() or ('%s: %s' % (type(e).__name__, e)))
            continue

        if ok and answer:
            breaker.record_success()
            if use_cache:
                _llm_cache.put(_make_cache_key(question, baby_context, history, cand,
                                               provider, max_tokens), answer)
            _set_last_used(provider, cand, idx > 0)
            if idx > 0:
                _trace('⑦', '✓ 主模型没答上来，已切到备用模型 %s 并成功（第 %d 个候选）'
                       % (cand, idx + 1), trace_id)
            return True, answer

        breaker.record_failure()
        _record_chain_failure(cand, idx, 'error',
                              _last_error_text() or '厂商没有返回可用内容')
        _trace('⑦', '模型 %s 未成功 → 熔断失败计数（当前状态=%s）%s'
               % (cand or '(默认)', breaker.state,
                  '，试下一个候选' if idx + 1 < len(candidates) else '，候选链已到头'),
               trace_id)

    _trace('⑦', '候选链全部失败（共试 %d 个模型）→ 交给上层回退规则引擎' % len(candidates), trace_id)
    return False, None


@retry_with_backoff(max_retries=1, base_delay=0.5, max_delay=2.0,
                    retryable_exceptions=(LLMCallError,))
def _call_llm_with_retry(
    question: str,
    baby_context: Optional[str] = None,
    history: Optional[list] = None,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    trace_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """内部：带重试的 LLM 调用（使用 ai_engine 的 call_llm）

    说明：call_llm 内部会自行捕获异常并返回 (False, None)，不会向外抛，
    因此这里在"未成功"时主动抛 LLMCallError，退避重试才真正生效。
    配置类失败（未选厂商 / 云端未同意外发）重试也没有意义，直接返回。

    ⚠ 这两个"直接返回"以前是**完全静默**的（连一行日志都没有），
    排查"配置看着没问题却不生效"时最容易卡在这里 —— 会话里的 LLM 配置
    若没同步上（multiprocess 下各 worker 各有一份内存配置），
    表现就是这里 provider 为空、悄无声息地退回规则引擎。
    """
    from ai_engine import call_llm, LLM

    provider = LLM.get('provider') or ''
    if not provider:
        _trace('②', '重试层拦截：内存配置里 provider 为空 —— 本 worker 的 LLM 配置未同步'
                     '（多进程下各 worker 各持一份内存配置，请确认已保存并成功应用）',
               trace_id)
        return False, None
    if provider not in ('ollama', 'lmstudio') and not LLM.get('consent_cloud'):
        _trace('②', '重试层拦截：provider=%s 云端厂商但 consent_cloud=False，不发无效调用' % provider,
               trace_id)
        return False, None

    _trace('③', '重试层放行 → 进入 ai_engine.call_llm provider=%s model=%s'
           % (provider, model or LLM.get('model') or '(默认)'), trace_id)
    ok, answer = call_llm(question, baby_context, history, model_override=model,
                          trace_id=trace_id, max_tokens=max_tokens)
    if not ok:
        raise LLMCallError('LLM 调用未成功')
    return True, answer


# ==================== 管理接口 ====================

def get_ai_client_stats() -> dict:
    """获取 AI 客户端运行统计

    `circuit_breaker` 保持旧字段语义：**当前主模型**那一个熔断器的状态
    （界面上的"熔断中"说的就是主模型）；`breakers` 给出每个模型的明细。
    """
    try:
        from ai_engine import LLM
        provider, model = LLM.get('provider') or '', LLM.get('model') or ''
    except Exception:
        provider, model = '', ''
    with _breakers_lock:
        detail = {k: b.stats for k, b in _breakers.items()}
        primary = _breakers.get(_breaker_key(provider, model))
    return {
        "cache": _llm_cache.stats,
        "circuit_breaker": primary.stats if primary else
        {"state": CircuitBreaker.CLOSED, "failure_count": 0, "success_count": 0},
        "breakers": detail,
        "last_used_model": _LAST_USED_MODEL,
        "fallback_used": _LAST_FALLBACK_USED,
    }


def clear_ai_cache() -> None:
    """清空 LLM 缓存"""
    _llm_cache.clear()
    logger.info("LLM 缓存已清空")


def reset_circuit_breaker() -> None:
    """手动重置所有模型的熔断器（改配置后必须调，否则"改完像没生效"）"""
    global _breakers
    with _breakers_lock:
        _breakers = {}
    logger.info("熔断器已重置（全部模型）")
