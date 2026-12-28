#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：前端所有接口调用「路由存在 + 方法匹配 + 网关前缀只拼一次」。

背景（2026-12-17 v0.0.8 真机）：
    ① 照护记录保存报 404：submitCareForm 把 URL 写成 `${App.apiBase}/api/...`，
       而 api() 内部还会再拼一次 App.apiBase，经 fnOS 网关（/app/babycare-fpk）
       变成 /app/babycare-fpk/app/babycare-fpk/api/... → 404。
    ② 疫苗导出按钮 `window.open('/api/.../vaccines/export?format=csv')` 绕过
       api()，自己又没带网关前缀，经网关打开 /api/... → 404。

同类问题以后再犯就是「某个按钮悄悄 404」，普通冒烟看不出来，所以钉成全站门禁：
    ① api(...) 第一个参数（静态可判部分）绝不能自带 App.apiBase / GATEWAY_PREFIX；
    ② 绕过 api() 的裸入口（fetch / window.open / location.href / .src= / .href= /
       sendBeacon / EventSource / WebSocket / XMLHttpRequest / <img src="/api/...">）
       只要地址是 /api/，必须带 App.apiBase 或 GATEWAY_PREFIX；
    ③ api(...) 的路径必须命中 server.app.url_map 的真实路由；第二参数能静态解析
       出 method 时，还必须在允许的方法里（HEAD/OPTIONS 视为放行）；
    ④ 扫描条数下限 + 负向对照，防止解析器写废后「0 条失败」假绿。

跑法（用项目自己的 python）：
    python app/backend/verify_api_gateway_contract.py
"""
import os
import re
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
BACKEND = os.path.join(ROOT, 'app', 'backend')
APP_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
INDEX_HTML = os.path.join(ROOT, 'app', 'frontend', 'index.html')

sys.path.insert(0, BACKEND)

# 只拿 url_map，不碰真实数据目录
_TMP = tempfile.mkdtemp(prefix='babycare_api_gate_')
os.environ.setdefault('BABYCARE_DATA_DIR', _TMP)
os.environ.setdefault('BABYCARE_DB_PATH', os.path.join(_TMP, 'babycare.db'))
os.environ.setdefault('BABYCARE_LOG_DIR', os.path.join(_TMP, 'logs'))
os.environ.setdefault('BABYCARE_DEV_AUTH', '1')

_fcntl = type(sys)('fcntl')
for _n in ('LOCK_EX', 'LOCK_SH', 'LOCK_NB', 'LOCK_UN'):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules['fcntl'] = _fcntl

import server  # noqa: E402

MIN_API_CALLS = 250      # 实测 305 条（含 2 条 pending.url 动态重放）
MIN_BARE_CALLS = 20      # 实测 fetch 27 条（26 处带前缀 + api() 内部 1 处）

FAILURES = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILURES.append(name)
    return ok


def args_of_call(src, open_paren):
    """从 '(' 后一位扫到配对的 ')'（跳过字符串/注释），返回括号内原文。"""
    i = open_paren + 1
    depth = 1
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in "'\"`":
            q = ch
            i += 1
            while i < n:
                if src[i] == '\\':
                    i += 2
                    continue
                if src[i] == q:
                    break
                i += 1
            i += 1
            continue
        if ch == '/' and i + 1 < n and src[i + 1] == '/':
            while i < n and src[i] != '\n':
                i += 1
            continue
        if ch == '/' and i + 1 < n and src[i + 1] == '*':
            end = src.find('*/', i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
            if depth == 0:
                return src[open_paren + 1:i]
        i += 1
    return None


def split_top_args(args):
    """按顶层逗号切参数列表（字符串/模板/括号内部逗号不算）。"""
    out = []
    depth = 0
    start = 0
    i = 0
    n = len(args)
    while i < n:
        ch = args[i]
        if ch in "'\"`":
            q = ch
            i += 1
            while i < n:
                if args[i] == '\\':
                    i += 2
                    continue
                if args[i] == q:
                    break
                i += 1
            i += 1
            continue
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth -= 1
        elif ch == ',' and depth == 0:
            out.append(args[start:i].strip())
            start = i + 1
        i += 1
    tail = args[start:].strip()
    if tail:
        out.append(tail)
    return out


def url_of_arg(arg):
    """把参数原文压成归一化路径：模板变量 -> *，引号外拼接 -> *。"""
    out = []
    i = 0
    n = len(arg)
    while i < n:
        ch = arg[i]
        if ch in "'\"`":
            q = ch
            i += 1
            while i < n:
                if arg[i] == '\\':
                    out.append(arg[i:i + 2])
                    i += 2
                    continue
                if arg[i] == q:
                    break
                if q == '`' and arg[i] == '$' and arg[i + 1:i + 2] == '{':
                    depth = 1
                    i += 2
                    while i < n and depth:
                        if arg[i] == '{':
                            depth += 1
                        elif arg[i] == '}':
                            depth -= 1
                        i += 1
                    out.append('*')
                    continue
                out.append(arg[i])
                i += 1
            i += 1
            continue
        out.append('*')
        i += 1
    joined = ''.join(out)
    idx = joined.find('/api/')
    if idx < 0:
        return None
    path = joined[idx:]
    path = path.split('?')[0].split('#')[0]
    path = re.sub(r'/\d+(?=/|$)', '/*', path)
    path = re.sub(r'\*+', '*', path)
    path = re.sub(r'/+', '/', path)
    if len(path) > 1 and path.endswith('/'):
        path = path[:-1]
    return path


def norm_rule(rule):
    rule = re.sub(r'<[^>]+>', '*', rule)
    rule = re.sub(r'/\d+(?=/|$)', '/*', rule)
    if len(rule) > 1 and rule.endswith('/'):
        rule = rule[:-1]
    return rule


def path_matches(rule_segs, path_segs):
    if len(rule_segs) != len(path_segs):
        return False
    return all(a == '*' or a == b for a, b in zip(rule_segs, path_segs))


def method_of(second_arg):
    """静态推断 api() 的 HTTP 方法；推断不出（变量/shorthand）返回 '?'。"""
    if not second_arg:
        return 'GET'
    m = re.search(r'\bmethod\s*:\s*([\'"])([A-Za-z]+)\1', second_arg)
    if m:
        return m.group(2).upper()
    if re.search(r'\bmethod\s*:', second_arg) or re.search(r'(?:^|[{,\s])method\s*(?:,|\})', second_arg):
        return '?'
    return 'GET'


def has_gateway_prefix(text):
    return ('apiBase' in text) or ('GATEWAY_PREFIX' in text)


def api_arg_self_prefixed(arg):
    """api() 第一参数是否自己拼了网关前缀（重复拼接风险）。"""
    return has_gateway_prefix(arg)


def bare_call_has_prefix(line):
    return has_gateway_prefix(line)


with open(APP_JS, encoding='utf-8') as f:
    js = f.read()
js_lines = js.splitlines()
with open(INDEX_HTML, encoding='utf-8') as f:
    html = f.read()

# ---------- 后端路由表 ----------
rules = []
seen_rules = set()
for r in server.app.url_map.iter_rules():
    rule = norm_rule(str(r.rule))
    if not rule.startswith('/api'):
        continue
    methods = set(r.methods or [])
    rules.append((tuple(rule.split('/')), methods, str(r.rule)))
    for meth in methods:
        if meth in ('OPTIONS', 'HEAD'):
            continue  # Flask 给每条规则自动加 OPTIONS/HEAD，多条规则同路径会重复出现，属正常
        key = (rule, meth)
        if key in seen_rules:
            check(False, '后端路由无重复注册', '%s %s' % (meth, r.rule))
        seen_rules.add(key)

print('=== ① 后端路由表 ===')
print('  后端 /api 路由规则: %d 条' % len(rules))
check(len(rules) >= 200, '后端路由数正常（≥200）', len(rules))

# ---------- 静态扫描：api() 调用 ----------
print()
print('=== ② api() 调用：无重复前缀 + 路由存在 + 方法匹配 ===')
api_calls = []
api_unresolved = []
double_prefixed = []
for m in re.finditer(r'(?<![\w.])api\s*\(', js):
    line_start = js.rfind('\n', 0, m.start()) + 1
    prefix = js[line_start:m.start()]
    if prefix.strip().startswith('//') or prefix.strip().startswith('*'):
        continue
    # 跳过函数定义本身 function api(...)
    if re.search(r'function\s+$', prefix):
        continue
    op = js.index('(', m.start())
    args_str = args_of_call(js, op)
    if args_str is None:
        continue
    parts = split_top_args(args_str)
    if not parts:
        continue
    first = parts[0]
    second = parts[1] if len(parts) > 1 else ''
    line_no = js[:m.start()].count('\n') + 1
    if api_arg_self_prefixed(first):
        double_prefixed.append((line_no, first[:140]))
    path = url_of_arg(first)
    if path is None or all(s == '*' for s in path.split('/')[2:]):
        api_unresolved.append((line_no, first[:100]))
        continue
    api_calls.append((line_no, path, method_of(second)))

print('  api() 调用可解析路径: %d 条；路径全动态/变量跳过: %d 条' % (len(api_calls), len(api_unresolved)))
for ln, raw in api_unresolved:
    print('    (跳过) L%d: %s' % (ln, raw))
check(len(api_calls) >= MIN_API_CALLS, 'api() 可解析调用数 ≥ %d' % MIN_API_CALLS, len(api_calls))
check(not double_prefixed, 'api() 第一参数没有自带 App.apiBase/GATEWAY_PREFIX', double_prefixed[:5])
check(not re.search(r'\bapi\(\s*[`\']\$\{App\.apiBase\}|\bapi\(\s*App\.apiBase', js),
      '全文件不存在 api(`${App.apiBase}...`) 重复前缀写法')

missing_routes = []
method_mismatch = []
for ln, path, method in api_calls:
    segs = tuple(path.split('/'))
    matched = [r for r in rules if path_matches(r[0], segs)]
    if not matched:
        missing_routes.append((ln, path, method, js_lines[ln - 1].strip()[:130]))
        continue
    if method == '?':
        continue
    allowed = set()
    for _, meths, _raw in matched:
        allowed |= meths
    if method == 'GET':
        allowed.add('HEAD')
    if method not in allowed:
        # 路径是通配形态时可能同时命中 list 与 detail 规则；只要有一条允许即可
        method_mismatch.append((ln, path, method, sorted(allowed), js_lines[ln - 1].strip()[:130]))

check(len(missing_routes) == 0, 'api() 调用的路由后端全部存在', missing_routes[:8])
for item in missing_routes[:8]:
    print('    [缺失] L%d %s %s || %s' % item)
check(len(method_mismatch) == 0, 'api() 调用的 HTTP 方法与后端路由匹配', method_mismatch[:8])
for item in method_mismatch[:8]:
    print('    [方法] L%d %s %s allowed=%s || %s' % item)

# ---------- 静态扫描：绕过 api() 的裸入口 ----------
print()
print('=== ③ 绕过 api() 的裸调用：/api/ 必须自带网关前缀 ===')
bare_prefix_missing = []
bare_calls = 0
direct_re = re.compile(
    r"window\.open\s*\(|location\.href\s*=|\.href\s*=|\.src\s*=|\.action\s*=|"
    r"sendBeacon\s*\(|new\s+EventSource\s*\(|new\s+WebSocket\s*\(|XMLHttpRequest|\.open\s*\("
)
attr_api_re = re.compile(r"""(?:src|href|action)\s*=\s*["']/api/""")

for lineno, line in enumerate(js_lines, 1):
    s = line.strip()
    if s.startswith('//') or s.startswith('*') or s.startswith('/*'):
        continue
    if '/api/' not in line:
        continue
    if has_gateway_prefix(line):
        continue
    if re.search(r'(?<![\w.])api\s*\(', line):
        continue  # 交给 api() 统一拼前缀，②已查过不自带前缀
    if re.search(r'(?<![\w.])fetch\s*\(', line):
        bare_calls += 1
        bare_prefix_missing.append((lineno, 'fetch 未带前缀', s[:150]))
        continue
    if direct_re.search(line):
        bare_calls += 1
        bare_prefix_missing.append((lineno, '裸入口未带前缀', s[:150]))
        continue
    if attr_api_re.search(line):
        bare_calls += 1
        bare_prefix_missing.append((lineno, '<img>/<a> 硬编码 /api/', s[:150]))

# HTML 里也不允许硬编码 /api/ 或 src="/api/"
for lineno, line in enumerate(html.splitlines(), 1):
    if '/api/' not in line or has_gateway_prefix(line):
        continue
    s = line.strip()
    if s.startswith('<!--'):
        continue
    if 'fetch(' in line or 'window.open(' in line or attr_api_re.search(line):
        bare_prefix_missing.append((lineno, 'index.html 裸入口未带前缀', s[:150]))

# 裸调用全文件统计：所有 fetch( 行（不含 api() 内部 fetch(fetchUrl)）
fetch_lines = [l for l in js_lines if re.search(r'(?<![\w.])fetch\s*\(', l) and '/api/' in l]
prefixed_fetch_lines = [l for l in fetch_lines if has_gateway_prefix(l)]
print('  含 /api/ 的 fetch 行: %d，其中带前缀: %d' % (len(fetch_lines), len(prefixed_fetch_lines)))
check(len(prefixed_fetch_lines) >= MIN_BARE_CALLS, '带网关前缀的 fetch 调用数 ≥ %d' % MIN_BARE_CALLS, len(prefixed_fetch_lines))

# window.open 专项：只允许空窗口（打印）或带前缀的地址
bad_opens = []
for m in re.finditer(r'window\.open\s*\(', js):
    line_no = js[:m.start()].count('\n') + 1
    line_s = js_lines[line_no - 1].strip()
    if line_s.startswith('//'):
        continue
    op = js.index('(', m.start())
    args_str = args_of_call(js, op)
    if args_str is None:
        continue
    first = split_top_args(args_str)[0] if split_top_args(args_str) else ''
    if first in ("''", '""', '``'):
        continue
    if not has_gateway_prefix(first):
        bad_opens.append((line_no, first[:120], line_s[:150]))
check(not bad_opens, 'window.open 打开接口地址时自带网关前缀（空窗口打印除外）', bad_opens)
check(not bare_prefix_missing, '全站没有绕过 api() 又不带前缀的 /api/ 裸调用', bare_prefix_missing[:8])
for item in bare_prefix_missing[:8]:
    print('    [裸调用缺前缀] L%s %s || %s' % item)

# 疫苗导出按钮专项钉死（本次实修点）
vaccine_export = [l.strip() for l in js_lines if 'vaccines/export?format=csv' in l and not l.strip().startswith('//')]
check(any('window.open(' in l and 'apiBase' in l for l in vaccine_export),
      '疫苗导出 window.open 使用 `${App.apiBase}/api/...`', vaccine_export)

# 全量核对 App.apiBase / GATEWAY_PREFIX 的每一处使用：
# 只能出现在「自己知道要拼前缀」的直连出口（fetch/window.open/img.src/a.href/
# location.href）或 api() 内部；绝不允许先拼进一个变量再交给 api()（照护 404 老写法）。
SINK_RE = re.compile(
    r"(?<![\w.])fetch\s*\(|window\.open\s*\(|<img\b|\.src\s*=|\.href\s*=|"
    r"location\.href\s*=|console\.log\s*\("
)


def is_prefix_sink(line):
    """这一行是不是「自己知道要拼前缀」的直连出口。

    `new Audio(...)` 与 <img src> / .src= 同类：参数就是完整 URL，浏览器不会
    再帮忙补应用前缀，所以调用方必须自己带网关前缀（2026-12-26 安抚音效 12 首
    音乐全 401 就是漏了这一步）。它不是接口调用，不算「先拼进变量再交 api()」。
    """
    if SINK_RE.search(line):
        return True
    return re.search(r"new\s+(?:Audio|Image)\s*\(", line) is not None
prefix_suspicious = []
prefix_sink_count = 0
for lineno, line in enumerate(js_lines, 1):
    if 'apiBase' not in line and 'GATEWAY_PREFIX' not in line:
        continue
    s = line.strip()
    if s.startswith('//') or s.startswith('*') or s.startswith('/*'):
        continue
    if 'fullUrl =' in line or 'apiBase:' in line:
        continue  # api() 自身实现 / App 定义
    if is_prefix_sink(line):
        prefix_sink_count += 1
        continue
    # 允许上一行是 window.location.href = 的跨行模板串
    prev = js_lines[lineno - 2].strip() if lineno >= 2 else ''
    if 'location.href' in prev or ('window.open' in prev) or 'fetch(' in prev:
        prefix_sink_count += 1
        continue
    prefix_suspicious.append((lineno, s[:150]))
check(not prefix_suspicious,
      'App.apiBase/GATEWAY_PREFIX 只用于直连出口或 api() 内部，没有先拼进变量再交 api()',
      prefix_suspicious[:8])
for item in prefix_suspicious[:8]:
    print('    [前缀可疑用法] L%d: %s' % item)
print('  App.apiBase/GATEWAY_PREFIX 直连出口使用: %d 处' % prefix_sink_count)

# 硬编码双前缀兜底
code_lines = [l for l in js_lines if not l.strip().startswith(('//', '*', '/*'))]
check(not any('/app/babycare-fpk/app/babycare-fpk' in l for l in code_lines),
      'app.js 可执行代码不含硬编码双前缀（注释里的反面示例不算）')

print()
print('=== ④ 负向对照（判据必须能抓到老写法）===')
check(api_arg_self_prefixed('`${App.apiBase}/api/babies/${id}/care-events`'),
      '负向对照：api(`${App.apiBase}/api/...`) 会被判为重复前缀')
check(api_arg_self_prefixed('App.apiBase + "/api/export-all"'),
      '负向对照：api(App.apiBase + "/api/...") 会被判为重复前缀')
check(not api_arg_self_prefixed("'/api/babies/1/care-events'"),
      '正向对照：api(相对路径) 不会被误报')
check(not bare_call_has_prefix("window.open(`/api/babies/${App.currentBaby}/vaccines/export?format=csv`, '_blank');"),
      '负向对照：未带前缀的 window.open(/api/...) 会被裸调用扫描拦下')
check(bare_call_has_prefix("window.open(`${App.apiBase}/api/babies/${App.currentBaby}/vaccines/export?format=csv`, '_blank');"),
      '正向对照：带 ${App.apiBase} 的 window.open 通过')
check(is_prefix_sink("const audio = new Audio((window.GATEWAY_PREFIX || '') + '/audio/x.mp3');"),
      '正向对照：new Audio(带前缀的静态资源地址) 算直连出口，不算「先拼进变量」')
check(not is_prefix_sink("const u = window.GATEWAY_PREFIX + '/audio/x.mp3';"),
      '负向对照：把前缀先拼进普通变量仍会被判为可疑（挡回「拼进变量再交 api()」老写法）')
check(method_of("{ method, body: JSON.stringify(data) }") == '?',
      '负向对照：method 是变量时判为未知（不误报成 GET）')
check(method_of("{ method: 'PUT', body: '{}' }") == 'PUT' and method_of('') == 'GET',
      '正向对照：字面量 method/缺省 GET 识别正确')

print()
if FAILURES:
    print('FAIL: %d 项' % len(FAILURES))
    for f in FAILURES:
        print('  - ' + f)
    sys.exit(1)
print('全部通过：%d 条 api() + %d 条带前缀 fetch/裸调用，路由/方法/前缀全对得上'
      % (len(api_calls), len(prefixed_fetch_lines)))