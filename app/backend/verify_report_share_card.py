#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""周报 / 月报分享长图门禁（真 Flask + 真浏览器 + 真 app.js 源码）。

为什么必须真跑：分享图是「画得出」和「画得对」两层 —— JSON 数据齐不等于
canvas 绘制不炸（字体、roundRect、toDataURL 在 headless 里都各有各的坑）；
另外图片必须落成 <img>（dataURL）而不是裸 canvas，手机上才能长按保存，
这个 DOM 结构只有真浏览器断言得了。

跑法说明（为什么不用全站 app.js）：
    探针页如果加载整个 app.js（1.2MB、全站初始化 + 图表 + 实时重算定时器），
    --dump-dom 的虚拟时间会被页面持续的 RAF/定时器烧挂，浏览器 300s 不退出。
    所以本门禁**从 app.js 源码里按平衡括号真实抽取** renderReportShareCard /
    downloadReportCard / roundRect / getToday 四个函数执行 —— 绘制逻辑是
    仓库里那份真源码（改了必红），只是绕开了全站初始化。按钮绑定、弹窗
    结构、与页面数据同源这三件事用源码级负向断言锁住。

断言：
  A. 数据链路真：绘制用真 Flask 周报接口的数据（真库、真统计）
  B. 图片真实生成：data:image/png 且字节量超阈值（空白画布骗不过）
  C. 生成过程零网络请求（离线绘制）
  D. 深色模式下再生成不抛错；空数据走占位版不画全零图
  E. 下载路径可调用（a[download] 不抛错）
  F. 负向对照（源码级）：按钮已绑定 / 弹窗结构在 / 与页面数据同源 /
     空数据文案 / 长按降级提示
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

TMP = tempfile.mkdtemp(prefix='babycare_sharecard_')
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
    """网关信任头注入：模拟 fnOS 网关后的登录态（本门禁不测鉴权）。"""
    environ['HTTP_X_TRIM_USERID'] = 'share-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'share'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def start_server():
    srv = make_server('127.0.0.1', pick_port(19241), shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


PORT = None
INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
APPJS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')


def extract_fn(js, name):
    """按平衡大括号从 app.js 抽取 `function NAME(...) {...}` 的完整源码。

    门禁锁的是仓库里这份真源码 —— app.js 里改了绘制逻辑，这里抽出来的
    就是改后的版本（不存在「测试里另抄一份」的漂移）。
    """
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
    assert depth == 0, f'{name} 大括号不平衡（抽取器坏了）'
    return js[start:k + 1]


def _share_card_uses_tt():
    """绘制函数里 ctx.fillText 的文案是否都经过 tt()（英文界面 canvas 才不会留中文）。"""
    with open(APPJS, encoding="utf-8") as f:
        js = f.read()
    body = extract_fn(js, 'renderReportShareCard')
    calls = re.findall(r"fillText\(\s*([^,]+),", body)
    if not calls:
        return False
    # 只有带中文的文案才必须走 tt()；纯数字/变量的 fillText 不需要翻译
    zh = [c for c in calls if re.search(r'[\u4e00-\u9fff]', c)]
    if not zh:
        return False
    return all('tt(' in c for c in zh)


def build_probe_page(path):
    with open(APPJS, encoding='utf-8') as f:
        js = f.read()
    # getToday() 内部调 formatDate()：少抽一个依赖，绘制就在最后画「生成于 …」时
    # 抛 formatDate is not defined，而图片已经画好一半——症状是 img 空白 + 一堆
    # 看似无关的断言一起红，所以依赖要连同抽出来
    # tt(): 0.0.17 起 canvas 文案走 i18n（ctx.fillText(tt('...'))），
    # 不抽进来沙箱里就 tt is not defined，整张图生成失败。
    fns = [extract_fn(js, n) for n in
           ('renderReportShareCard', 'downloadReportCard', 'roundRect', 'formatDate',
            'getToday', 'tt')]
    # 探针里用到的全局符号最小替身：showToast 在 app.js 里的真身依赖 toast DOM，
    # 绘制路径不关心它的样式，只关心「被调用时不抛」
    html = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<!-- 空 favicon：否则浏览器会在页面加载后自己去抓 /favicon.ico，
     被「绘制过程零网络请求」那条断言算成绘制时联网（实测就是这么红的） -->
<link rel="icon" href="data:,"></head><body>
<img id="reportShareImg" alt="报告分享图" style="display:none">
<p id="reportShareTip">正在生成...</p>
<div id="DIAG" style="display:none"></div>
<script>
window.showToast = function (msg) { window.__toast = String(msg); };
showToast.warning = showToast.error = showToast.success = showToast;
// 下载走 a[download].click()：headless 里点了会真的起下载、把 --dump-dom 卡死 120s
// （症状是「浏览器未退出」，看起来像页面 JS 死循环）。这里拦下 click，
// 只记录文件名——门禁要验证的是「能调通、文件名对」，不是真落盘。
window.__dl = '';
HTMLAnchorElement.prototype.click = function () { window.__dl = this.download || ''; };
window.App = { currentBaby: 1, babies: [{ id: 1, name: '小禾' }] };
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
""" + '\n\n'.join(fns) + """
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  var img = document.getElementById('reportShareImg');
  var tip = document.getElementById('reportShareTip');

  try {
    // A. 数据链路真：拉真 Flask 周报接口（同源，网关头由 WSGI 层注入）
    var res = await fetch(window.location.origin + '/app/babycare-fpk/api/babies/1/periodic-report?period=week');
    var json = await res.json();
    push('apiOk', json && json.success ? 'yes' : 'no');
    if (!json || !json.success) throw new Error('periodic-report 失败');
    window._periodicReportData = json.data;
    window._periodicPeriod = 'week';

    // B+C. 生成 + 零网络
    // 只数 http(s) 资源：img.src = dataURL 本身也会在 resource timing 里留一条，
    // 那是本地绘制不是联网，算进去会误判「绘制过程偷偷发请求」
    function netCount() {
      return window.performance.getEntriesByType('resource').filter(function (e) {
        return /^https?:/i.test(e.name);
      }).length;
    }
    var resBefore = netCount();
    renderReportShareCard();
    await wait(150);
    var resAfter = netCount();
    push('netNames', window.performance.getEntriesByType('resource').filter(function (e) {
      return /^https?:/i.test(e.name); }).map(function (e) { return e.name.split('?')[0].slice(-28); }).join(','));
    push('netRequests', resAfter - resBefore);
    push('imgDataPng', img.src.indexOf('data:image/png') === 0 ? 'yes' : 'no');
    push('imgBytes', img.src.length);
    push('imgShown', img.style.display === '' ? 'yes' : 'no');
    push('tipHidden', tip.style.display === 'none' ? 'yes' : 'no');
    // 失败时 tip 里就是原因（renderReportShareCard 的 fail() 会写进去），
    // 不打出来只能看到「imgBytes=0」，排查全靠猜
    push('tipText', (tip.textContent || '').slice(0, 160));

    // D1. 深色模式再生成
    var darkOk = 'yes', darkErr = '';
    try {
      document.documentElement.setAttribute('data-theme', 'dark');
      renderReportShareCard();
      await wait(100);
      if (img.src.indexOf('data:image/png') !== 0) darkOk = 'no';
      document.documentElement.setAttribute('data-theme', '');
    } catch (e) { darkOk = 'no'; darkErr = e && e.message; }
    push('darkOk', darkOk);
    push('darkErr', darkErr);

    // D2. 空数据 → 占位版（不画全零图）：整周期零记录的数据
    var empty = JSON.parse(JSON.stringify(window._periodicReportData));
    empty.current = {}; empty.milestone_count = 0; empty.daily = empty.daily.map(function (r) {
        return { date: r.date, feeding_ml: 0, sleep_minutes: 0 }; });
    window._periodicReportData = empty;
    renderReportShareCard();
    await wait(100);
    push('emptyPng', img.src.indexOf('data:image/png') === 0 ? 'yes' : 'no');
    push('emptyBytes', img.src.length);
    // 空版应比有数据版小很多（没有指标网格和趋势图）
    push('emptySmaller', img.src.length < Math.floor(parseInt(log.filter(function (l) {
        return l.indexOf('imgBytes=') === 0; })[0].split('=')[1], 10)) ? 'yes' : 'no');

    // E. 下载路径可调用
    var dlOk = 'yes', dlErr = '';
    try { downloadReportCard(); } catch (e) { dlOk = 'no'; dlErr = e && e.message; }
    push('downloadOk', dlOk);
    push('downloadErr', dlErr);
    push('downloadName', window.__dl || '');
    push('jsErrors', (window.__errs || []).length);
    push('jsErrorText', (window.__errs || []).join(' | ').slice(0, 200));
  } catch (e) {
    push('probeError', e && e.message);
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script></body></html>"""
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


def run_browser(url, width=800, height=1000, budget=15000):
    profile = tempfile.mkdtemp(prefix='edge_sharecard_')
    try:
        out = subprocess.run(
            [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
             '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
             '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
             '--window-size=%d,%d' % (width, height), '--dump-dom', url],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
        ).stdout or ''
    except subprocess.TimeoutExpired:
        print('WARN: 浏览器 120s 未退出，按空诊断处理')
        return ''
    return out


def run_browser_with_retry(url_for_port, max_tries=2):
    """同一探针跑两次：本机 headless Edge 偶发挂死（同一探针页时而秒出、时而
    120s 不退出，规律不可复现），失败换端口重来一次。两次都空才判失败。"""
    global PORT
    dom = ''
    for attempt in range(1, max_tries + 1):
        srv = start_server()
        PORT = srv.server_port
        url = 'http://127.0.0.1:%d%s/%s' % (PORT, APP_PREFIX, url_for_port)
        print('探针地址（第 %d 次）：%s' % (attempt, url))
        try:
            dom = run_browser(url)
        finally:
            try:
                srv.shutdown()
            except Exception:
                pass
        diag = parse_diag(dom)
        if diag:
            return diag
        print('WARN: 第 %d 次没拿到诊断（dom=%d bytes），重试' % (attempt, len(dom)))
    return {}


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
        print('（判为环境缺失，不计失败；设 BABYCARE_BROWSER=路径 可指定）')
        return 77

    server.init_db()
    server._run_migrations()

    # 种数据：宝宝 + 本周几笔记录，让周报有非零数字可画
    from utils import get_db
    with server.app.app_context():
        db = get_db()
        db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
                   ("小禾", str(datetime.date.today() - datetime.timedelta(days=120)), "girl"))
        bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
        today = datetime.date.today()
        monday = today - datetime.timedelta(days=today.weekday())
        for i, amt in enumerate((120, 150, 130)):
            day = monday + datetime.timedelta(days=min(i, (today - monday).days))
            db.execute(
                "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                " VALUES (?,?,?,?)", (bid, f"{day.isoformat()} 10:00:00", "bottle", amt))
        for i, mins in enumerate((45, 90)):
            day = monday + datetime.timedelta(days=min(i, (today - monday).days))
            end_h = 12 + mins // 60
            db.execute(
                "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes)"
                " VALUES (?,?,?,?)",
                (bid, f"{day.isoformat()} 12:00:00",
                 f"{day.isoformat()} {end_h:02d}:{mins % 60:02d}:00", mins))
        db.commit()

    # 绘制函数真源码先抽一次（抽不出来就别跑浏览器了，直接红）
    with open(APPJS, encoding='utf-8') as f:
        js_src = f.read()
    try:
        for n in ('renderReportShareCard', 'downloadReportCard', 'roundRect', 'getToday'):
            extract_fn(js_src, n)
    except AssertionError as e:
        print('FAIL:', e)
        return 1

    page_name = '_tmp_sharecard_%d.html' % os.getpid()
    probe_path = build_probe_page(os.path.join(ROOT, 'app', 'frontend', page_name))

    from flask import send_from_directory
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')

    def _serve():
        return send_from_directory(frontend_dir, page_name)

    server.app.add_url_rule('/' + page_name, 'sharecard_probe', _serve)

    diag = run_browser_with_retry(page_name)
    try:
        if not diag:
            print('FAIL: 探针没有产出诊断（页面没起来或 JS 早期抛错）')
            return 1

        for k in sorted(diag):
            if k == 'jsErrorText':
                continue
            print('  %-16s %s' % (k, diag[k]))
        print()

        check('周报接口真数据可用', diag.get('apiOk') == 'yes', diag.get('probeError'))
        check('图片是 data:image/png', diag.get('imgDataPng') == 'yes')
        try:
            nbytes = int(diag.get('imgBytes') or 0)
        except ValueError:
            nbytes = 0
        check('图片字节量超阈值（不是空白画布）', nbytes > 20000, f'{nbytes} bytes')
        check('img 已显示（不是藏着的）', diag.get('imgShown') == 'yes')
        check('生成提示已隐藏（不是「正在生成...」卡死）', diag.get('tipHidden') == 'yes')
        check('绘制过程零网络请求（离线绘制）', diag.get('netRequests') == '0', diag.get('netRequests'))
        check('深色模式再生成不抛错', diag.get('darkOk') == 'yes', diag.get('darkErr'))
        check('空数据画占位版且是合法 PNG', diag.get('emptyPng') == 'yes')
        check('空占位版明显小于有数据版（没画全零图冒充）', diag.get('emptySmaller') == 'yes')
        check('下载路径可调用', diag.get('downloadOk') == 'yes', diag.get('downloadErr'))
        check('无未捕获 JS 错误', diag.get('jsErrors') == '0', diag.get('jsErrorText'))

        # ---- F. 负向对照（源码级） ----
        print()
        check('[负向] 分享图 canvas 文案走 tt()（英文界面不退回中文）',
              _share_card_uses_tt())
        check('[负向] 绘制函数与页面数据同源（读 _periodicReportData）',
              '_periodicReportData' in js_src)
        check('[负向] 空数据画占位版而不是全零图（isEmpty 分支在源码里）',
              '这个周期还没有记录' in js_src)
        check('[负向] 报表页分享按钮已绑定到弹窗链路（shareReportBtn → showModal）',
              "showModal('reportShareModal')" in js_src and 'shareReportBtn' in js_src)
        with open(INDEX, encoding='utf-8') as f:
            html = f.read()
        check('[负向] 弹窗带长按保存降级提示（iOS a[download] 不稳）',
              '长按上方图片' in html)
        check('[负向] 图片落在 <img> 上（canvas 长按无菜单）',
              '<img id="reportShareImg"' in html)
        check('[负向] 弹窗结构是遮罩在外、卡片在内（C14 判据）',
              re.search(r'id="reportShareModal">\s*<div class="modal', html) is not None)
    finally:
        try:
            os.remove(probe_path)
        except OSError:
            pass

    print()
    print(f'通过 {len(PASSED)} 项，失败 {len(FAILED)} 项')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
