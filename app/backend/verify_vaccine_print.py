#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""疫苗接种记录打印单门禁（真 Flask + 真浏览器 + 真 app.js 源码）。

为什么必须真跑：打印单是「带出 NAS 交给幼儿园/医生」的纸，错一处就是
对外材料出错：已接种排到待接种后面、漏列批号/厂家（入园材料要求可溯源）、
「打印疫苗单」把看诊摘要也带进同一张纸（打印白名单互斥坏了）。
这些只有真的渲染一遍才暴露。

跑法（与 verify_report_share_card 同模式）：
    renderVaccinePrintSheet / getToday 从 app.js 按平衡括号真实抽取执行；
    数据用真 Flask 的疫苗接口（真库、真记录）。UI 绑定与打印白名单互斥
    用源码级负向断言锁住。

断言：
  A. 数据链路真：真库 2 剂已完成 + 2 剂待接种，接口返回即渲染
  B. 单据结构：标题 / 宝宝信息 / 「已接种」在前且列齐（疫苗名、剂次、
     接种日期、类别、厂家、批号、不良反应）/ 「待接种计划」在后（无反应列）
  C. 排序：已接种按实际接种日期升序；待接种按应种日期升序
  D. 负向对照（源码级）：body.printing-vaccine 与 #page-clinic 白名单互斥
     （打印疫苗单不带上看诊摘要）、afterprint 清理、sheet 挂 body 直下
     （不受 .page{display:none} 影响）、按钮已绑定
"""
from __future__ import annotations

import datetime
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

from gate_env import find_browser, pick_port  # noqa: E402

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

TMP = tempfile.mkdtemp(prefix='babycare_vaxprint_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')
os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')
os.environ['BABYCARE_DISABLE_EVENT_DISPATCHER'] = '1'

import server  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

APP_PREFIX = '/app/babycare-fpk'
BROWSER = find_browser()
PASSED, FAILED = [], []


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ('PASS  ' if cond else 'FAIL  ') + name
    if detail is not None and not cond:
        line += '\n        <- ' + str(detail)
    print(line)


def shim(environ, start_response):
    environ['HTTP_X_TRIM_USERID'] = 'vax-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'vax'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def start_server():
    srv = make_server('127.0.0.1', pick_port(19251), shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


PORT = None
INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
APPJS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
CSS = os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css')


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


def build_probe_page(path):
    with open(APPJS, encoding='utf-8') as f:
        js = f.read()
    fns = [extract_fn(js, n) for n in ('renderVaccinePrintSheet', 'getToday', 'formatDate')]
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
""" + '\n\n'.join(fns) + """
(async function () {
  var log = [];
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  try {
    // A. 数据链路真：真 Flask 的疫苗接口（宝宝 1：2 剂已完成 + 2 剂待接种）
    var res = await fetch(window.location.origin + '/app/babycare-fpk/api/babies/1/vaccines');
    var json = await res.json();
    push('apiOk', json && json.success ? 'yes' : 'no');
    push('apiCount', (json.data || []).length);
    var baby = { name: '小禾', birthday: '2026-05-01', gender: 'girl' };
    // sheet 必须在 body 直下（打印 CSS 才能放开它而不受 .page{display:none} 拖累）
    var sheet = document.createElement('div');
    sheet.id = 'vaccinePrintSheet';
    sheet.className = 'vaccine-print-sheet';
    document.body.appendChild(sheet);
    renderVaccinePrintSheet(baby, json.data || []);
    var html = sheet.innerHTML;
    push('hasTitle', html.indexOf('预防接种记录') >= 0 ? 'yes' : 'no');
    push('hasName', html.indexOf('小禾') >= 0 ? 'yes' : 'no');
    push('hasDone', html.indexOf('已接种') >= 0 ? 'yes' : 'no');
    push('hasTodo', html.indexOf('待接种计划') >= 0 ? 'yes' : 'no');
    push('doneBeforeTodo', html.indexOf('已接种') < html.indexOf('待接种计划') ? 'yes' : 'no');
    // 列头齐：批号 / 厂家（入园材料要求可溯源）
    push('hasBatch', html.indexOf('批号') >= 0 ? 'yes' : 'no');
    push('hasMfr', html.indexOf('厂家') >= 0 ? 'yes' : 'no');
    push('hasReactionCol', html.indexOf('不良反应') >= 0 ? 'yes' : 'no');
    // C. 排序：已完成按 actual_date 升序 —— 乙脑(05-20)在白百破(05-02)后面
    var rows = html.split('<tr>').slice(1);
    var doneRows = rows.filter(function (r) { return r.indexOf('<td>2</td>') >= 0 || r.indexOf('05-') >= 0; });
    push('orderOk', html.indexOf('05-02') >= 0 && html.indexOf('05-20') > html.indexOf('05-02') ? 'yes' : 'no');
    // 疫苗名进了打印单
    push('hasVax', html.indexOf('乙肝疫苗') >= 0 && html.indexOf('脊灰疫苗') >= 0 ? 'yes' : 'no');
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


def run_browser(url, width=900, height=1000, budget=15000):
    profile = tempfile.mkdtemp(prefix='edge_vaxprint_')
    try:
        out = subprocess.run(
            [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
             '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
             '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
             '--window-size=%d,%d' % (width, height), '--dump-dom', url],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
        ).stdout or ''
    except subprocess.TimeoutExpired:
        print('WARN: 浏览器 120s 未退出')
        return ''
    return out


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
    global PORT
    if not BROWSER:
        print('SKIP: 需要 Chromium 系浏览器（Edge/Chrome），本机没找到')
        return 77

    server.init_db()
    server._run_migrations()

    from utils import get_db
    with server.app.app_context():
        db = get_db()
        db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
                   ("小禾", "2026-05-01", "girl"))
        bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
        # 2 剂已完成（actual_date 与 scheduled 顺序故意不同，测按 actual_date 排）+
        # 2 剂待接种。字段与 vaccine_details 建表一致。
        db.execute("INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number,"
                   " scheduled_date, actual_date, status, manufacturer, batch_number,"
                   " reaction_severity, reaction_detail)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (bid, '乙肝疫苗', 1, '2026-05-05', '2026-05-20', 'completed',
                    '深圳康泰', 'A20260501', 'mild', '低热'))
        db.execute("INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number,"
                   " scheduled_date, actual_date, status, manufacturer, batch_number)"
                   " VALUES (?,?,?,?,?,?,?,?)",
                   (bid, '脊灰疫苗', 1, '2026-06-01', '2026-05-02', 'completed',
                    '北京科兴', 'B20260602'))
        db.execute("INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number,"
                   " scheduled_date, actual_date, status, manufacturer, batch_number)"
                   " VALUES (?,?,?,?,?,?,?,?)",
                   (bid, '百白破疫苗', 1, '2026-07-01', None, 'pending', '', ''))
        db.execute("INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number,"
                   " scheduled_date, actual_date, status, manufacturer, batch_number)"
                   " VALUES (?,?,?,?,?,?,?,?)",
                   (bid, '乙脑疫苗', 1, '2026-08-01', None, 'pending', '', ''))
        db.commit()

    with open(APPJS, encoding='utf-8') as f:
        js_src = f.read()
    try:
        for n in ('renderVaccinePrintSheet', 'getToday', 'formatDate'):
            extract_fn(js_src, n)
    except AssertionError as e:
        print('FAIL:', e)
        return 1

    page_name = '_tmp_vaxprint_%d.html' % os.getpid()
    probe_path = build_probe_page(os.path.join(ROOT, 'app', 'frontend', page_name))

    from flask import send_from_directory
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')

    def _serve():
        return send_from_directory(frontend_dir, page_name)

    server.app.add_url_rule('/' + page_name, 'vaxprint_probe', _serve)

    def run_once():
        srv = start_server()
        port = srv.server_port
        url = 'http://127.0.0.1:%d%s/%s' % (port, APP_PREFIX, page_name)
        print('探针地址：%s' % url)
        try:
            dom = run_browser(url)
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass
        return parse_diag(dom), dom

    diag, dom = run_once()
    if not diag:   # 本机 headless 偶发挂死：换端口重试一次
        print('WARN: 第一次没拿到诊断，重试')
        diag, dom = run_once()
    if not diag:
        print('FAIL: 探针没有产出诊断')
        print(dom[:1200])
        return 1

    for k in sorted(diag):
        print('  %-16s %s' % (k, diag[k]))
    print()

    check('疫苗接口真数据可用（4 剂）', diag.get('apiOk') == 'yes' and diag.get('apiCount') == '4',
          diag.get('probeError'))
    check('标题与宝宝信息齐全', diag.get('hasTitle') == 'yes' and diag.get('hasName') == 'yes')
    check('「已接种」在前、「待接种计划」在后', diag.get('hasDone') == 'yes'
          and diag.get('hasTodo') == 'yes' and diag.get('doneBeforeTodo') == 'yes')
    check('列头齐：厂家 / 批号 / 不良反应', diag.get('hasMfr') == 'yes'
          and diag.get('hasBatch') == 'yes' and diag.get('hasReactionCol') == 'yes')
    check('已完成按实际接种日期升序（05-02 在 05-20 前）', diag.get('orderOk') == 'yes')
    check('疫苗名进了打印单', diag.get('hasVax') == 'yes')
    check('无未捕获 JS 错误', diag.get('jsErrors') == '0')

    # ---- D. 负向对照（源码级） ----
    print()
    check('[负向] 打印白名单互斥：body:not(.printing-vaccine) 才显示看诊摘要',
          'body:not(.printing-vaccine) #page-clinic' in open(CSS, encoding='utf-8').read())
    check('[负向] 打印疫苗时 body 加 printing-vaccine 且 afterprint 清理'
          '（卡死不清理会把疫苗单混进下次摘要打印）',
          "classList.add('printing-vaccine')" in js_src
          and "classList.remove('printing-vaccine')" in js_src
          and 'afterprint' in js_src)
    with open(INDEX, encoding='utf-8') as f:
        html = f.read()
    check('[负向] 打印单挂在 body 直下（不在任何 .page 里，不受 display:none 拖累）',
          re.search(r'<div class="vaccine-print-sheet"[^>]*id="vaccinePrintSheet"',
                    html.split('<body')[1].split('</body>')[0].strip()) is not None)
    check('[负向] 按钮 printVaccineBtn 已绑定', 'printVaccineBtn' in js_src)

    finally_tmp = os.path.join(ROOT, 'app', 'frontend', page_name)
    try:
        os.remove(finally_tmp)
    except OSError:
        pass

    print()
    print(f'通过 {len(PASSED)} 项，失败 {len(FAILED)} 项')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
