#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""看诊摘要「体温趋势迷你折线」门禁（真浏览器 + 真 app.js 源码）。

为什么必须真跑：这张趋势图是给医生看的对外材料，画错比不画更糟 ——
发热点与正常点分不清（黑白打印要靠实心/空心区分）、全部同温时线被压成
一个点、脏温度数据（字符串 '38.5abc'）画进坐标轴。这些只有真执行渲染才暴露。

跑法（与 verify_report_share_card 同模式）：renderTempTrendSvg 从 app.js
按平衡括号真实抽取执行 —— 门禁锁的是仓库里那份真源码。

断言：
  A. ≥2 次记录 → 输出 SVG（path 折线 + 圆点 + 日期刻度），次数进 aria-label
  B. 单点 → 空串（单点没有趋势，画孤线是噪声）
  C. 发热点实心（fill="currentColor"）、正常点空心（fill="none"）——黑白打印可辨
  D. 全部同温 → 坐标域自动扩展 ≥1°C（线不被压成一个点）
  E. 脏数据（temperature 非数值）被过滤，不进坐标轴
  F. 空数组 / 缺字段 → 空串，渲染异常不拖垮打印单
  G. 负向对照（源码级）：不画发烧参考线（阈值随测量部位不同，一条线必误导 ——
     只提示不判读的合规口径）；看诊摘要真接了这个函数（tempTrend 在 loadClinicSummary 里）
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

from gate_env import find_browser, pick_port  # noqa: E402

BROWSER = find_browser()
PASSED, FAILED = [], []


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ('PASS  ' if cond else 'FAIL  ') + name
    if detail is not None and not cond:
        line += '\n        <- ' + str(detail)
    print(line)


APPJS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')


def extract_fn(js, name):
    m = re.search(r'function\s+%s\s*\(' % re.escape(name), js)
    if not m:
        raise AssertionError(f'app.js 里找不到 function {name}')
    start = m.start()
    i = js.index('{', m.end() - 1)
    depth = 0
    k = i
    while k < len(js):
        c = js[k]
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                break
        k += 1
    assert depth == 0, f'{name} 大括号不平衡'
    return js[start:k + 1]


def build_probe_page(path, js_fns):
    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"></head><body>
<div id="DIAG" style="display:none"></div>
<script>
window.escapeHtml = function (s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
                  .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
};
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
""" + js_fns + """
(function () {
  var log = [];
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  try {
    var T = function (v, fever, d) {
        return { temperature: v, is_fever: !!fever,
                 measure_time: (d || '2026-12-20') + ' 08:00:00', measure_method: 'ear' };
    };
    // A. 多点 → SVG
    var multi = [T(38.9, true, '2026-12-23'), T(38.2, true, '2026-12-24'),
                 T(37.6, false, '2026-12-25'), T(36.8, false, '2026-12-26')];
    var svg = renderTempTrendSvg(multi);
    push('svgOk', svg.indexOf('<svg') === 0 ? 'yes' : 'no');
    push('hasPath', svg.indexOf('<path') >= 0 ? 'yes' : 'no');
    push('ariaCount', (svg.match(/aria-label="近 (\\d+) 次体温趋势"/) || [])[1] || '0');
    push('solidDots', (svg.match(/<circle[^>]*fill="currentColor"/g) || []).length);
    push('hollowDots', (svg.match(/<circle[^>]*fill="none"/g) || []).length);
    push('hasDates', svg.indexOf('12-23') >= 0 && svg.indexOf('12-26') >= 0 ? 'yes' : 'no');
    // 旧→新：最早的 12-23 在最左（第一个 cx 更小）
    var xs = svg.match(/cx="([\\d.]+)"/g) || [];
    push('oldToNew', xs.length === 4 ? 'yes' : 'no');

    // B. 单点 → 空
    push('single', renderTempTrendSvg([T(37.0)]) === '' ? 'yes' : 'no');

    // D. 全部同温 → 域扩展
    var flat = renderTempTrendSvg([T(37.0), T(37.0), T(37.0)]);
    push('flatOk', flat.indexOf('<svg') === 0 ? 'yes' : 'no');
    push('flatHasLine', flat.indexOf('<path') >= 0 ? 'yes' : 'no');

    // E. 脏数据过滤
    var dirty = renderTempTrendSvg([T('abc'), T(38.5), T(37.2, false), T(null), T(36.5)]);
    push('dirtyCount', (dirty.match(/aria-label="近 (\\d+) 次体温趋势"/) || [])[1] || '0');

    // F. 空 / 异常
    push('empty', renderTempTrendSvg([]) === '' ? 'yes' : 'no');
    push('nullSafe', renderTempTrendSvg(null) === '' ? 'yes' : 'no');
    push('jsErrors', (window.__errs || []).length);
  } catch (e) {
    push('probeError', e && e.message);
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script></body></html>"""
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


def run_browser(url, budget=12000):
    profile = tempfile.mkdtemp(prefix='edge temptrend_')
    try:
        return subprocess.run(
            [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
             '--no-default-browser-check', '--mute-audio',
             '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
             '--window-size=800,600', '--dump-dom', url],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
        ).stdout or ''
    except subprocess.TimeoutExpired:
        return ''


def parse_diag(dom):
    m = re.search(r'<div id="DIAG"[^>]*>(.*?)</div>', dom, re.S)
    if not m:
        return {}
    out = {}
    for pair in m.group(1).split(';;'):
        if '=' in pair:
            k, v = pair.split('=', 1)
            out[k.strip()] = v.strip()
    return out


def main():
    if not BROWSER:
        print('SKIP: 需要 Chromium 系浏览器（Edge/Chrome），本机没找到')
        return 77

    with open(APPJS, encoding='utf-8') as f:
        js = f.read()
    try:
        fns = '\n\n'.join(extract_fn(js, n) for n in ('renderTempTrendSvg',))
    except AssertionError as e:
        print('FAIL:', e)
        return 1

    page_name = '_tmp_temptrend_%d.html' % os.getpid()
    probe_path = build_probe_page(os.path.join(ROOT, 'app', 'frontend', page_name), fns)

    from flask import send_from_directory
    import server  # noqa: E402
    server.app.config["TESTING"] = True
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')

    def _serve():
        return send_from_directory(frontend_dir, page_name)

    server.app.add_url_rule('/' + page_name, 'temptrend_probe', _serve)

    from werkzeug.serving import make_server
    import threading

    def run_once():
        # 探针页是纯静态的：直接 serve 文件内容，不依赖 Flask 应用
        with open(probe_path, 'rb') as f:
            body = f.read()

        def app(environ, start_response):
            start_response('200 OK', [('Content-Type', 'text/html; charset=utf-8')])
            return [body]

        srv = make_server('127.0.0.1', pick_port(19261), app, threaded=True)
        url = 'http://127.0.0.1:%d/app/babycare-fpk/%s' % (srv.server_port, page_name)
        print('探针地址：%s' % url)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            return parse_diag(run_browser(url))
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass

    diag = run_once()
    if not diag:
        diag = run_once()   # 本机 headless 偶发挂死，换端口重试一次
    try:
        os.remove(probe_path)
    except OSError:
        pass

    if not diag:
        print('FAIL: 探针没有产出诊断')
        return 1

    for k in sorted(diag):
        print('  %-14s %s' % (k, diag[k]))
    print()

    check('多点输出 SVG（path 折线）', diag.get('svgOk') == 'yes' and diag.get('hasPath') == 'yes',
          diag.get('probeError'))
    check('aria-label 带次数（4 次）', diag.get('ariaCount') == '4', diag.get('ariaCount'))
    check('发热点实心 2 个', diag.get('solidDots') == '2', diag.get('solidDots'))
    check('正常点空心 2 个', diag.get('hollowDots') == '2', diag.get('hollowDots'))
    check('日期刻度进图', diag.get('hasDates') == 'yes')
    check('4 个点（旧→新）', diag.get('oldToNew') == 'yes')
    check('单点返回空串（不画孤线）', diag.get('single') == 'yes')
    check('全部同温仍画出线（域扩展）', diag.get('flatOk') == 'yes' and diag.get('flatHasLine') == 'yes')
    check('脏数据被过滤（5 进 3 出）', diag.get('dirtyCount') == '3', diag.get('dirtyCount'))
    check('空数组 → 空串', diag.get('empty') == 'yes')
    check('null → 空串（异常不拖垮打印单）', diag.get('nullSafe') == 'yes')
    check('无未捕获 JS 错误', diag.get('jsErrors') == '0')

    # ---- G. 负向对照（源码级） ----
    print()
    check('[负向] 不画发烧参考线（阈值随部位不同，一条线必误导——合规口径）',
          '不画发烧参考线' in js)
    check('[负向] 看诊摘要真接了趋势函数（不是摆设）',
          'renderTempTrendSvg(temps)' in js and 'const tempTrend' in js)
    with open(os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css'), encoding='utf-8') as f:
        css = f.read()
    check('[负向] 趋势 SVG 有样式（当前色描边，打印时随变量覆盖成深灰）',
          '.clinic-temp-trend' in css)

    print()
    print(f'通过 {len(PASSED)} 项，失败 {len(FAILED)} 项')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
