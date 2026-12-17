#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：记录时间支持应用内 12/24 小时制设置（不随设备系统设置变化）。

背景（2026-12-13）：
    用户在 Android 平板把系统时间设成 12 小时后，录入框弹出的原生滚轮也是 12 小时制
    （AM/PM）。实测 lang 属性无效——原生 <input type=datetime-local> 的时制由设备系统决定，
    网页无法覆盖。方案：自定义元素 <time-field> 保持与原生一致的 value 接口
    （'YYYY-MM-DDTHH:MM'），内部用日期框 + 时/分下拉 + 上午/下午自绘。

本门禁做两类验证（都必要）：
  ① 静态判据：控件定义、设置项接线（前端下拉 / loadSettings / 保存 / 广播）、
     显示层 formatClock、CSS 存在。防止"写了控件但没接进设置页"这种半吊子修复。
  ② 真浏览器 E2E：抽取 app.js 的控件代码，用 Edge 无头加载，断言升级/时制切换/
     12↔24 换算/value 往返/动态插入回填。静态判据证明不了这些行为真的能跑。

⚠ Edge 无头 --dump-dom 在 Windows 上 stdout 要靠重定向到文件才拿得到。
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
INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
MAIN_CSS = os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css')
SETTINGS_PY = os.path.join(ROOT, 'app', 'backend', 'blueprints', 'settings.py')
README = os.path.join(ROOT, 'README.md')
README_EN = os.path.join(ROOT, 'README_EN.md')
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


# ---------- ① 静态判据 ----------
print('=== ① 静态接线判据 ===')
js = read(APP_JS)
idx = read(INDEX)
css = read(MAIN_CSS)
setpy = read(SETTINGS_PY)

# ⚠ check 签名是 check(ok, name, detail)——条件在前，判据名在后。
#   曾经这里全写成 check('判据名', 条件)，非空字符串恒为 truthy，导致静态判据全假绿
#   （负向注入后仍"全部通过"才暴露）。修参数顺序是假绿类缺陷的标准修法。
check("customElements.define('time-field'" in js, "定义 customElements 'time-field'")
check("padStart(2, '0')}:${m[3]}" in js, 'value 接口归一成 T 格式')
check('old.type = \'hidden\'' in js and 'data-field' in js, '升级函数保留 data-field')
check('new MutationObserver(() => window.upgradeTimeFields(document))' in js,
      'MutationObserver 自动升级动态弹窗')
check("new Event('time-format-changed')" in js, '时制事件广播')
check('id="settingsTimeFormat"' in idx, '设置页有时间格式下拉')
check('settings.time_format' in js, 'loadSettings 读取 time_format')
check('time_format: document.getElementById' in js, '保存设置写入 time_format')
check('function formatClock(v)' in js, 'formatClock 显示格式化已定义')
check('formatClock(event.time)' in js, '时间线显示走 formatClock')
check('INSERT OR REPLACE INTO settings' in setpy,
      '后端 settings 通用 kv 可存 time_format（无需白名单）')
check('time-field .tf-root' in css and '.batch-record-row time-field' in css,
      'CSS 有 time-field 布局')

# 文档可发现性：功能加好但 README 不提，用户照样找不到设置入口（最初的痛点）。
readme = read(README)
readme_en = read(README_EN)
check('时间格式' in readme and '通用偏好' in readme, 'README 中文记录时间格式设置入口')
check('12/24-hour' in readme_en and 'Time format' in readme_en,
      'README_EN 记录 12/24-hour 设置入口')

# 判据负向对照：证明「loadSettings 读取 time_format」这条判据不是恒真。
# ⚠ 不能只 check('settings.time_format' not in mutated)——那验证的是字符串替换生效，
#   永远为真，是假判据。必须把注入后的文本喂回「同一条正向判据的判定式」，断言它变 False。
mutated = js.replace('settings.time_format', 'settings._not_time_format')
original_check = 'settings.time_format' in js
mutated_check = 'settings.time_format' in mutated
check(original_check and not mutated_check,
      '负向对照：删掉 time_format 读取后正向判据由真转假',
      f'original={original_check} mutated={mutated_check}')

# ---------- ② 真浏览器 E2E ----------
print()
print('=== ② 真浏览器 E2E（Edge 无头） ===')
if not EDGE:
    BROWSER_SKIPPED = True
    print('SKIP  没找到 Chromium 系浏览器（Edge/Chrome），② 层跳过')
else:
    # 抽取 App 定义 + defineTimeField IIFE + formatClock（app.js 第 6..235 行区间）
    lines = js.splitlines()
    start = next((i for i, l in enumerate(lines) if l.startswith('const App = {')), None)
    end = next((i for i, l in enumerate(lines) if l.startswith('// ==================== 工具函数')), None)
    if start is None or end is None or end <= start:
        check(False, '能定位控件代码区间', f'start={start} end={end}')
    else:
        control_code = '\n'.join(lines[start:end])
        probe_html = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8"></head><body>
<input type="datetime-local" id="fStart" value="2026-12-13T14:30" data-field="start_time">
<input type="datetime-local" id="fEnd" value="2026-12-13T09:05">
<div id="dyn"></div>
<pre id="result">RUNNING</pre>
<script>
__CONTROL__
</script>
<script>
(function(){
  var out=[];
  function chk(n,c,d){out.push((c?'[OK] ':'[FAIL] ')+n+(c?'':' :: '+d));}
  try{
    var tfs=document.querySelectorAll('time-field');
    chk('原生框全部升级', tfs.length===2, 'count='+tfs.length);
    var tf=document.getElementById('fStart');
    chk('time-field 接管 id', !!tf && tf.tagName==='TIME-FIELD', tf&&tf.tagName);
    var hidden=document.querySelector('input[type=hidden][data-field=start_time]');
    chk('data-field 承载到 hidden', !!hidden, hidden?hidden.value:'missing');
    chk('24h 下拉 00-23', tf._hour.options.length===24, 'opts='+tf._hour.options.length);
    chk('24h 隐藏上午下午', tf._ampm.style.display==='none', tf._ampm.style.display);
    chk('value 往返 14:30', tf.value==='2026-12-13T14:30', tf.value);
    chk('hidden 与 value 同步', hidden.value===tf.value, hidden.value);
    tf._hour.value='09'; tf._hour.dispatchEvent(new Event('change',{bubbles:true}));
    chk('改小时写回 value', tf.value==='2026-12-13T09:30', tf.value);
    App.timeFormat='12h'; window.dispatchEvent(new Event('time-format-changed'));
    chk('12h 下拉 1-12', tf._hour.options.length===12, 'opts='+tf._hour.options.length);
    chk('12h 显示上午下午', tf._ampm.style.display!=='none', tf._ampm.style.display);
    chk('12h 09:30 显示上午9', tf._hour.value==='9'&&tf._ampm.value==='AM', tf._hour.value+' '+tf._ampm.value);
    tf._hour.value='3'; tf._ampm.value='PM'; tf._hour.dispatchEvent(new Event('change',{bubbles:true}));
    chk('12h 下午3点存 15:30', tf.value==='2026-12-13T15:30', tf.value);
    tf.value='2026-12-13T00:10'; tf.refresh();
    chk('午夜 00:10 显示上午12', tf._hour.value==='12'&&tf._ampm.value==='AM', tf._hour.value+' '+tf._ampm.value);
    var f24=(App.timeFormat='24h', formatClock('2026-12-13 14:30:00'));
    chk('formatClock 24h', f24==='14:30', f24);
    App.timeFormat='12h';
    var f12=formatClock('2026-12-13 14:30:00');
    chk('formatClock 12h', f12==='下午 2:30', f12);
    // 动态插入 + 后置回填（编辑弹窗时序）
    document.getElementById('dyn').innerHTML='<input type="datetime-local" id="dyn1" value="2026-06-01T20:15" data-field="start_time">';
    setTimeout(function(){
      var d=document.getElementById('dyn1');
      chk('动态插入自动升级', !!d&&d.tagName==='TIME-FIELD', d?d.tagName:'missing');
      if(d&&d.tagName==='TIME-FIELD'){
        d.value='2026-07-02T08:45';
        chk('后置 value 回填生效', d.value==='2026-07-02T08:45', d.value);
        // 此时 App.timeFormat 已被前面的用例切到 12h：hour 下拉是 8（非 08），min 仍是 45
        chk('回填同步下拉(12h)', d._hour.value==='8'&&d._min.value==='45'&&d._ampm.value==='AM',
            d._hour.value+':'+d._min.value+' '+d._ampm.value);
      }
      document.getElementById('result').textContent=out.join('\\n')+'\\nDONE';
    },120);
  }catch(e){
    out.push('[EXCEPTION] '+e.message);
    document.getElementById('result').textContent=out.join('\\n')+'\\nDONE';
  }
  document.getElementById('result').textContent=out.join('\\n');
})();
</script></body></html>'''.replace('__CONTROL__', control_code)

        tmpdir = tempfile.mkdtemp(prefix='tf_gate_')
        page = os.path.join(tmpdir, 'tf.html')
        outf = os.path.join(tmpdir, 'dom.html')
        with open(page, 'w', encoding='utf-8') as f:
            f.write(probe_html)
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
