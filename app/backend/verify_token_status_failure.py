#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：状态读取失败不得被伪装成正常状态（前端静默失败类）。

背景（2026-12-13）：
    loadIntegrationTokenStatus / loadWebhookTokenStatus 原本 catch(() => {}) 静默吞掉。
    接口失败（网络/权限）时界面照旧显示「未配置」，用户据此去「重新生成 Token」，
    把 Home Assistant / 床头按钮正在用的 Token 覆盖掉 —— 静默失败诱导了破坏性操作。
    loadAutoBackupConfig 同型：状态元素初始 HTML 就是「未启用」，读取失败时停在那里，
    让用户以为自动备份没开（实际可能开着）。
    修法：catch 内 console.error + 如实显示「状态读取失败」，绝不显示正常态文案。

判据（静态 + 负向对照）：
  1. 三个状态函数都存在，then 分支仍正确显示正常状态；
  2. 各自 catch 块含 console.error + 「状态读取失败」（Token 还要求「勿据此重新生成」）；
  3. catch 块内**不得**出现被伪装的正常态文案（未配置 / 未启用）；
  4. 负向对照：把 catch 块抹成空 catch，判据必须转红（证明不是恒真）。
"""
import os
import re

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
APP_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')

FAILURES = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILURES.append(name)
    return ok


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


def extract_function(js, name):
    """抽取 function name() {...} 的整段（按大括号配平）。"""
    m = re.search(r'function\s+' + re.escape(name) + r'\s*\(', js)
    if not m:
        return None
    start = m.start()
    brace = js.find('{', m.end())
    if brace < 0:
        return None
    depth = 0
    i = brace
    while i < len(js):
        if js[i] == '{':
            depth += 1
        elif js[i] == '}':
            depth -= 1
            if depth == 0:
                return js[start:i + 1]
        i += 1
    return None


def strip_comments(code):
    """剥掉 // 与 /* */ 注释——否则我自己写的注释里出现「未配置」会误伤判据。"""
    code = re.sub(r'/\*[\s\S]*?\*/', '', code)
    code = re.sub(r'//[^\n]*', '', code)
    return code


def extract_catch(fn, clean=True):
    """抽函数里 .catch(...) 的回调体（最后一个 catch）。
    clean=True 时剥注释（供判据用）；clean=False 保留原文（供负向替换用）。"""
    idx = fn.rfind('.catch(')
    if idx < 0:
        return None
    p = fn.find('(', idx)
    depth = 0
    i = p
    while i < len(fn):
        if fn[i] == '(':
            depth += 1
        elif fn[i] == ')':
            depth -= 1
            if depth == 0:
                break
        i += 1
    body = fn[p + 1:i]
    return strip_comments(body) if clean else body


print('=== ① 静态判据 ===')
js = read(APP_JS)
# (函数名, 标签, then 分支必含特征, catch 必含特征, catch 禁止的伪装文案)
FUNCS = [
    ('loadIntegrationTokenStatus', '集成 Token',
     ['智能家居 Token：已配置', '智能家居 Token：未配置'],
     ['console.error', '状态读取失败', '勿据此重新生成'], '未配置'),
    ('loadWebhookTokenStatus', 'Webhook Token',
     ['Webhook Token：已配置', 'Webhook Token：未配置'],
     ['console.error', '状态读取失败', '勿据此重新生成'], '未配置'),
    ('loadAutoBackupConfig', '自动备份配置',
     ['statusEl.textContent'],  # then 分支正常写状态
     ['console.error', '状态读取失败'], '未启用'),
]
for fname, label, must_have, catch_must, masked_text in FUNCS:
    fn = extract_function(js, fname)
    check(fn is not None, f'{label} 状态函数存在')
    if not fn:
        continue
    check(all(x in fn for x in must_have),
          f'{label} then 分支仍正确显示正常状态')
    catch = extract_catch(fn)
    check(catch is not None, f'{label} 有 catch 分支')
    if not catch:
        continue
    for token in catch_must:
        check(token in catch, f'{label} catch 含「{token}」', catch[:80])
    check(masked_text not in catch,
          f'{label} catch 不把失败伪装成「{masked_text}」', catch[:80])

# 负向对照：把三个 catch 回调体抹空后，判据必须转红。
print()
print('=== ② 负向对照（把 catch 抹空，判据须转红）===')
mutated = js
for fname, *_ in FUNCS:
    fn = extract_function(mutated, fname)
    if not fn:
        continue
    catch = extract_catch(fn, clean=False)   # 保留原文才能精确替换
    if not catch:
        continue
    mutated = mutated.replace(catch, '() => {}', 1)

neg_red = False
for fname, _, _, catch_must, _ in FUNCS:
    fn = extract_function(mutated, fname)
    catch = extract_catch(fn) if fn else None
    if catch is None:
        continue
    # 抹空后：catch 必含的特征应全部消失
    if any(token in catch for token in catch_must):
        neg_red = False
        break
    neg_red = True
check(neg_red, '负向对照：抹空 catch 后失败提示判据由真转假')

print()
if FAILURES:
    print('FAIL: %d 项' % len(FAILURES))
    for f in FAILURES:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
