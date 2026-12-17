#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：编辑弹窗的时间回填必须是 `YYYY-MM-DDTHH:MM`（T 分隔）格式。

背景（2026-12-17）：
    库里的时间统一是 `YYYY-MM-DD HH:MM:SS`（空格分隔）。多数 Chromium 浏览器对
    `<input type="datetime-local" value="2026-12-17 18:16">` 比较宽容，会自动归一成 T；
    但严格按 HTML 规范做 value 清洗的浏览器（iOS Safari / WebKit）遇到空格分隔会直接
    把 value 清成空串 —— 结果是：喂奶编辑弹窗（`toLocal()` 里做了 `.replace(' ','T')`）
    时间回填正常，而睡眠编辑弹窗（`r.start_time.slice(0, 16)` 原样空格）开始/结束时间
    两个框全空，看着像「时间不自动填入了」。

    本门禁钉住两件事：
      ① 静态：app.js 里所有带 `${...}` 回填的 datetime-local 模板，取值表达式必须做
         T 归一（`.replace(' ', 'T')` 或走 toLocal/toLocalDatetime/careToLocal 等归一函数）。
      ② 静态：upgradeTimeFields 升级控件时，若宿主浏览器已把 old.value 清空，要回退到
         原始 attribute 再 norm 一次（兜底，防以后新增模板漏写 replace）。
      ③ Edge 无头 E2E：抽真实 editSleep() 跑一遍（mock api），断言渲染出来的
         editSleepStart / editSleepEnd 的 value 是 T 分隔格式。

    ⚠ check 的参数顺序是 check(条件, 名称)：条件在前，别写反（写反恒真 = 假绿）。
"""
import os
import re
import sys
import html as htmlmod
import tempfile
import subprocess

from gate_env import SKIP_CODE, find_browser

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
APP_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
EDGE = find_browser()
BROWSER_SKIPPED = False

FAILURES = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILURES.append(name)
    return ok


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


# 表达式是否做了 T 格式归一：.replace(' ', 'T') 或已知归一函数
_T_HINT = re.compile(r"replace\(\s*['\"] ['\"]\s*,\s*['\"]T['\"]\s*\)|toLocal\s*\(|toLocalDatetime\s*\(|careToLocal\s*\(")
# datetime-local 的 value="${...}" 取值表达式（模板里的 ${...} 不含嵌套花括号）
_TMPL_RE = re.compile(r'type="datetime-local"[^>]*value="\$\{([^}]*)\}"')


def is_t_normalized(markup_line):
    """单行模板里所有 datetime-local 的 value 表达式都必须归一成 T 格式。"""
    m = _TMPL_RE.search(markup_line)
    if not m:
        return True
    expr = m.group(1)
    if _T_HINT.search(expr):
        return True
    # 允许直接引用已归一好的局部变量
    return expr.strip() in ('timeVal', 'dateTimeLocal')


print('=== ① 静态判据 ===')
js = read(APP_JS)
lines = js.splitlines()

# 1. 所有带 ${} 回填的 datetime-local 模板行都要通过 T 归一判据
bad = []
tmpl_lines = [(i + 1, l) for i, l in enumerate(lines)
              if 'type="datetime-local"' in l and '${' in l and 'value="' in l]
for ln, l in tmpl_lines:
    if not is_t_normalized(l):
        bad.append((ln, l.strip()[:120]))
check(len(tmpl_lines) >= 10, '扫描到 >=10 条 datetime-local 模板回填行', 'count=%d' % len(tmpl_lines))
check(not bad, '全部 datetime-local 模板的 value 都归一成 T 格式（无空格原样回填）', bad)

# 2. 曾经漏掉 T 归一的三处必须显式带 replace —— 逐条钉住，防止回退
must = {
    'editSleepStart': "id=\"editSleepStart\" value=\"${r.start_time ? r.start_time.slice(0, 16).replace(' ', 'T') : ''}\"",
    'editSleepEnd': "id=\"editSleepEnd\" value=\"${r.end_time ? r.end_time.slice(0, 16).replace(' ', 'T') : ''}\"",
    'editPumpTime': "id=\"editPumpTime\" value=\"${r.pump_time ? r.pump_time.slice(0, 16).replace(' ', 'T') : ''}\"",
    'editMedNextTime': "id=\"editMedNextTime\" value=\"${r.next_dose_time ? r.next_dose_time.slice(0, 16).replace(' ', 'T') : ''}\"",
}
for k, frag in must.items():
    check(frag in js, '%s 回填值做 .replace(\' \', \'T\') 归一' % k)

# 3. upgradeTimeFields 有 strict-browser 兜底：old.value 被清空时读原始 attribute
upg_start = js.find('window.upgradeTimeFields')
upg_block = js[upg_start:upg_start + 1500] if upg_start >= 0 else ''
check('norm(old.getAttribute(\'value\'))' in upg_block,
      'upgradeTimeFields 在 old.value 为空时回退原始 attribute 归一')

# 4. 负向对照：把 editSleepStart 的 replace 去掉，判据要由真转假（证明判据不是恒真）
good_line = next((l for l in lines if 'id="editSleepStart"' in l), '')
mut_line = good_line.replace(".replace(' ', 'T')", '')
ok_good = is_t_normalized(good_line)
ok_mut = is_t_normalized(mut_line)
check(ok_good and not ok_mut, '负向对照：去掉 replace 后判据由真转假', f'good={ok_good} mut={ok_mut}')

# ---------- ② Edge 无头 E2E：跑真实 editSleep() ----------
print()
print('=== ② 真浏览器 E2E（Edge 无头） ===')
if not EDGE:
    BROWSER_SKIPPED = True
    print('SKIP  没找到 Chromium 系浏览器（Edge/Chrome），② 层跳过')
else:
    # 抽控件代码段（App 定义 → 工具函数注释之前）
    start = next((i for i, l in enumerate(lines) if l.startswith('const App = {')), None)
    end = next((i for i, l in enumerate(lines) if l.startswith('// ==================== 工具函数')), None)
    # 抽 editSleep 函数原文
    es = next((i for i, l in enumerate(lines) if l.startswith('function editSleep(id) {')), None)
    ee = None
    if es is not None:
        for j in range(es + 1, len(lines)):
            if lines[j] == '}':
                ee = j
                break
    if start is None or end is None or es is None or ee is None:
        check(False, '能定位控件代码段与 editSleep 函数', f'start={start} end={end} es={es} ee={ee}')
    else:
        control_code = '\n'.join(lines[start:end])
        edit_sleep_fn = '\n'.join(lines[es:ee + 1])
        probe = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body>
<pre id="result">RUNNING</pre>
<script>
__CONTROL__
var __captured = '';
App.currentBaby = 1;
function escapeHtml(s){ return String(s == null ? '' : s); }
var showToast = { error: function(){} };
function showModal(html){ __captured = html; }
function closeModal(){}
function api(){ return Promise.resolve({ success: true, data: { id: 1, start_time: '2026-12-17 18:16:00', end_time: '2026-12-17 18:16:08', sleep_quality: null, note: '计时器记录', is_nap: 0 } }); }
__EDIT_SLEEP_FN__
var out = [];
function chk(n, c, d){ out.push((c ? '[OK] ' : '[FAIL] ') + n + (c ? '' : ' :: ' + d)); }
try {
  editSleep(1);
  setTimeout(function(){
    try {
      chk('editSleep 调起弹窗', __captured.indexOf('编辑睡眠记录') >= 0, __captured.slice(0, 80));
      var okStart = __captured.indexOf('id="editSleepStart" value="2026-12-17T18:16"') >= 0;
      var okEnd = __captured.indexOf('id="editSleepEnd" value="2026-12-17T18:16"') >= 0;
      chk('开始时间回填为 T 格式 2026-12-17T18:16', okStart, __captured.match(/editSleepStart[^>]*/));
      chk('结束时间回填为 T 格式 2026-12-17T18:16', okEnd, __captured.match(/editSleepEnd[^>]*/));
      chk('回填值里没有空格分隔的日期时间', !/value="\\d{4}-\\d{2}-\\d{2} \\d{2}:\\d{2}"/.test(__captured), 'found space-format');
    } catch (e) { out.push('[EXCEPTION] ' + e.message); }
    document.getElementById('result').textContent = out.join('\\n') + '\\nDONE';
  }, 50);
} catch (e) {
  out.push('[EXCEPTION] ' + e.message);
  document.getElementById('result').textContent = out.join('\\n') + '\\nDONE';
}
</script></body></html>'''
        probe = probe.replace('__CONTROL__', control_code).replace('__EDIT_SLEEP_FN__', edit_sleep_fn)
        tmpdir = tempfile.mkdtemp(prefix='dtpf_gate_')
        page = os.path.join(tmpdir, 'p.html')
        outf = os.path.join(tmpdir, 'dom.html')
        with open(page, 'w', encoding='utf-8') as f:
            f.write(probe)
        with open(outf, 'w', encoding='utf-8') as fout:
            subprocess.run([EDGE, '--headless=new', '--disable-gpu', '--no-sandbox',
                            '--virtual-time-budget=4000', '--dump-dom',
                            'file:///' + page.replace('\\', '/')],
                           stdout=fout, stderr=subprocess.DEVNULL, timeout=90)
        dom = read(outf)
        m = re.search(r'<pre id="result">(.*?)</pre>', dom, re.S)
        result = htmlmod.unescape(m.group(1)) if m else ''
        check('DONE' in result, 'E2E 探针跑完（DONE）', result[:200])
        for ln in result.splitlines():
            if ln.startswith('[FAIL]') or ln.startswith('[EXCEPTION]'):
                FAILURES.append('E2E: ' + ln)
            elif ln.startswith('[OK]'):
                print('        ' + ln)

print()
if FAILURES:
    print('FAIL: %d 项' % len(FAILURES))
    for f in FAILURES:
        print('  - ' + f)
    sys.exit(1)
if BROWSER_SKIPPED:
    # 静态部分全绿，但真浏览器那一层没跑：不能算「通过」，交给 run_gates 记成 SKIP
    print('SKIP: 真浏览器 E2E 未执行（本机没有 Chromium 系浏览器）')
    sys.exit(SKIP_CODE)
print('全部通过')