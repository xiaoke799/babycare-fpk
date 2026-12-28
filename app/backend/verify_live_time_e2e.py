#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：时间口径全链路实测（真 Flask + 真 SQLite + 真浏览器 + 真定时器）。

为什么还要这一条：
    verify_feeding_reminder_live.py 把函数抽到 Node 里跑假时钟，验的是「算法对不对」；
    它证明不了「页面上真的会自己走」。真机反馈的那个 bug（00:51 还写着「预计 00:39 再喂」）
    正是「算法对、但页面不动」——只有真跑一遍页面才看得出来。

本脚本起一个真服务（用 werkzeug 起应用本体，SQLite 落在临时目录），
用真 Edge 以手机宽度打开喂奶页，然后按用户实际动作走一遍：
    ① 横幅文案自洽：多久前 + 还剩几分钟 == 平均间隔；预计钟点 == 现在 + 还剩几分钟
    ② 页面放着不管 65 秒：文案必须自己从「还有约」翻成「已过」（定时器真的在跑）
    ③ 点「60ml」快捷按钮：走真实 POST，横幅变「刚刚」、今日 1 次 / 瓶喂 60ml
    ④ 切宝宝：横幅立刻换成另一个宝宝的（不许挂着上一个宝宝的旧数）
    ⑤ 睡眠页「上次」显示时刻 + 多久前；睡眠预测卡带「还有约 / 已过」
    ⑥「上次」小卡在手机宽度下不被省略号截断（scrollWidth <= clientWidth）
    ⑦ 全程 JS 报错为 0

跑法（必须 venv）：python app/backend/verify_live_time_e2e.py
没有 Chromium 系浏览器时按 SKIP（退出码 77）；CI 里 GitHub 侧强制真跑。
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

from gate_env import SKIP_CODE, find_browser, pick_port  # noqa: E402

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

TMP = tempfile.mkdtemp(prefix='babycare_e2e_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')
os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')

import server  # noqa: E402
from utils import get_db  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

APP_PREFIX = '/app/babycare-fpk'
EDGE = find_browser()
PASSED, FAILED = [], []


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ('PASS  ' if cond else 'FAIL  ') + name
    if detail is not None and not cond:
        line += '\n        <- ' + str(detail)
    print(line)


def now_str(dt=None):
    return (dt or datetime.datetime.now()).strftime('%Y-%m-%d %H:%M:%S')


# ==================== 造数据（真实 SQLite） ====================
server.init_db()
server._run_migrations()

NOW = datetime.datetime.now()
A_BIRTH = (NOW.date() - datetime.timedelta(days=17)).strftime('%Y-%m-%d')
B_BIRTH = (NOW.date() - datetime.timedelta(days=400)).strftime('%Y-%m-%d')

with server.app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)", ('真机宝宝', A_BIRTH, '女'))
    baby_a = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)", ('对照宝宝', B_BIRTH, '男'))
    baby_b = db.execute('SELECT last_insert_rowid()').fetchone()[0]

    # 喂奶：上次 179 分钟前 + 更早一次，两者间隔正好 180 → 平均间隔 180，
    # 于是「还有约 1 分钟」；页面挂 65 秒后必须翻成「已过」。
    feed_rows = [
        (now_str(NOW - datetime.timedelta(minutes=179)), 'bottle', 120),
        (now_str(NOW - datetime.timedelta(minutes=359)), 'bottle', 100),
    ]
    for st, ft, amt in feed_rows:
        db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                   " VALUES (?,?,?,?)", (baby_a, st, ft, amt))

    # 睡眠：4 段，间隔 3 小时左右 → 既给「上次睡」也有预测样本
    for i in range(4):
        st = NOW - datetime.timedelta(hours=3 * i + 2)
        en = st + datetime.timedelta(minutes=80)
        db.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
                   " VALUES (?,?,?,?,?)", (baby_a, now_str(st), now_str(en), 80, 1))
    # 换尿布：最近一次 95 分钟前 —— 这张卡以前也是「进页面算一次就写死」
    db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type)"
               " VALUES (?,?,?)", (baby_a, now_str(NOW - datetime.timedelta(minutes=95)), 'wet'))
    db.commit()

LAST_FEED = now_str(NOW - datetime.timedelta(minutes=179))

print('=== 造数：宝宝 A（17 天）上次喂奶 179 分钟前，平均间隔 180；宝宝 B 无记录 ===')
print()


# ==================== 真服务 ====================
PORT = pick_port(19112)


def shim(environ, start_response):
    """模拟 fnOS 网关注入的身份头（生产就是网关把 X-Trim-* 传给应用）。"""
    environ['HTTP_X_TRIM_USERID'] = 'e2e-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'e2e'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def start_server():
    srv = make_server('127.0.0.1', PORT, shim, threaded=True)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv


def register_probe_route(filename, route='/_e2e.html'):
    """把探针页挂到真服务上（生产只暴露 /，这里给门禁加临时路由，不进产品代码）。"""
    from flask import send_from_directory

    frontend_dir = os.path.join(ROOT, 'app', 'frontend')

    def _probe_page():
        return send_from_directory(frontend_dir, filename)

    server.app.add_url_rule(route, 'e2e_probe_' + route.strip('/'), _probe_page)


def register_frame_route():
    """外层 iframe 壳（用于精确窄屏视口测量，不需要落盘成文件）。"""
    from flask import Response

    server.app.add_url_rule('/_e2e_frame.html', 'e2e_frame_page',
                            lambda: Response(FRAME_HTML, mimetype='text/html'))


PROBE = r"""
<script>
(function () {
  window.__errs = [];
  window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
})();
</script>
</head>"""

PROBE_BODY = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function txt(id) { var e = document.getElementById(id); return e ? e.textContent.trim() : 'NULL'; }
  function disp(id) { var e = document.getElementById(id); return e ? getComputedStyle(e).display : 'NULL'; }
  function clock() {
    var d = new Date();
    return d.getHours() * 60 + d.getMinutes();
  }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }

  try {
    push('viewport', document.documentElement.clientWidth);
    await wait(1200);

    // ---------- 〇、首次使用确认弹窗：真机上它整屏盖住页面，按真实路径「勾选 + 同意并继续」 ----------
    var firstRun = false;
    (function () {
      var gate = document.getElementById('consentGate');
      if (!gate || gate.style.display === 'none') return;
      firstRun = true;
      var box = document.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = document.getElementById('consentAgree');
      if (agree) agree.click();
    })();
    push('firstRunHandled', firstRun);
    await wait(1500);
    var gateNow = document.getElementById('consentGate');
    push('modalGone', !gateNow || gateNow.style.display === 'none');

    // ---------- 一、喂奶页：文案自洽 ----------
    switchPage('feeding');
    await wait(1200);
    push('banner1', txt('feedingReminderText'));
    push('chipTime1', txt('feedingLastTime'));
    push('chipAgo1', txt('feedingLastAgo'));
    push('clock1', clock());
    var chip = document.getElementById('feedingLastTime').parentElement;
    push('chipScroll', chip.scrollWidth);
    push('chipClient', chip.clientWidth);
    push('todayCount1', txt('feedingTodayCount'));
    push('todayMl1', txt('feedingTodayAmount'));

    // ---------- 二、页面挂着不动，定时器必须自己走 ----------
    await wait(65000);
    push('banner2', txt('feedingReminderText'));
    push('chipAgo2', txt('feedingLastAgo'));
    push('clock2', clock());

    // ---------- 三、点「60ml」：真实 POST + 真实刷新 ----------
    var quick = document.querySelector('#feedingQuickActions .quick-btn[data-amount="60"]');
    push('quickFound', !!quick);
    if (quick) {
      quick.scrollIntoView({ block: 'center' });
      await wait(300);
      var rb = quick.getBoundingClientRect();
      var hit = document.elementFromPoint(rb.left + rb.width / 2, rb.top + rb.height / 2);
      push('quickHittable', !!hit && (hit === quick || quick.contains(hit)));
      push('quickHitTag', hit ? (hit.tagName + '.' + hit.className) : 'NULL');
      quick.click();
    }
    await wait(1500);
    push('banner3', txt('feedingReminderText'));
    push('todayCount3', txt('feedingTodayCount'));
    push('todayMl3', txt('feedingTodayAmount'));
    push('chipAgo3', txt('feedingLastAgo'));

    // ---------- 四、切宝宝：不许挂着上一个宝宝的数 ----------
    var otherId = window.__otherBabyId;
    selectBaby(otherId);
    await wait(1500);
    push('bannerB', txt('feedingReminderText'));
    push('bannerBDisplay', disp('feedingReminder'));
    push('chipTimeB', txt('feedingLastTime'));
    push('chipAgoB', txt('feedingLastAgo'));
    push('todayCountB', txt('feedingTodayCount'));

    selectBaby(window.__babyId);
    await wait(1500);
    push('bannerBack', txt('feedingReminderText'));

    // ---------- 五、睡眠页「上次」+ 睡眠预测卡 ----------
    switchPage('sleep-record');
    await wait(1500);
    push('sleepChipTime', txt('sleepLastTime'));
    push('sleepChipAgo', txt('sleepLastAgo'));

    // ---------- 五之二、换尿布页「上次」：同类问题（以前也是算一次就写死）----------
    switchPage('diaper-record');
    await wait(1500);
    push('diaperChipTime', txt('diaperLastTime'));
    push('diaperChipAgo', txt('diaperLastAgo'));
    await wait(65000);
    push('diaperChipAgo2', txt('diaperLastAgo'));
    selectBaby(window.__otherBabyId);
    await wait(1500);
    push('diaperChipB', txt('diaperLastTime') + '|' + txt('diaperLastAgo'));
    selectBaby(window.__babyId);
    await wait(1500);
    push('diaperChipBack', txt('diaperLastTime') + '|' + txt('diaperLastAgo'));

    // 真实点一次「小便」：记完「上次」必须立刻变成刚刚，不能等下次进页面
    var dq = document.querySelector('#diaperQuickActions .quick-btn[data-type="wet"]');
    push('diaperQuickFound', !!dq);
    if (dq) {
      dq.click();
      await wait(2000);
      push('diaperChipAfter', txt('diaperLastTime') + '|' + txt('diaperLastAgo'));
      push('diaperTodayCount', txt('diaperTodayCount'));
    }

    switchPage('growth');
    await wait(800);
    var tab = document.querySelector('[data-growth-tab="sleep-analysis"]');
    push('predTabFound', !!tab);
    if (tab) tab.click();
    await wait(2000);
    push('prediction', txt('sleepPredictionResult'));

    push('jsErrors', (window.__errs || []).length);
    push('jsErrorsDetail', (window.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body>"""


PROBE_BODY_LIGHT = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  function metrics(tag) {
    var de = document.documentElement;
    var page = document.querySelector('.page.active') || document.body;
    var chip = document.getElementById('feedingLastTime');
    chip = chip ? chip.parentElement : null;
    push(tag + '_page', page ? (page.id || 'body') : 'NULL');
    push(tag + '_scroll', Math.max(de.scrollWidth, document.body.scrollWidth));
    push(tag + '_pageScroll', page ? page.scrollWidth : 0);
    push(tag + '_pageClient', page ? page.clientWidth : 0);
    if (chip) {
      push(tag + '_chipScroll', chip.scrollWidth);
      push(tag + '_chipClient', chip.clientWidth);
      push(tag + '_chipText', chip.textContent.trim());
    }
    // 谁越过了右边界（第一屏就看不见的东西，手机上是真缺陷）
    var over = [];
    var vw = document.documentElement.clientWidth;
    Array.prototype.forEach.call((page || document.body).querySelectorAll('*'), function (el) {
      var r = el.getBoundingClientRect();
      if (r.width > 0 && r.right > vw + 1) {
        over.push(el.tagName.toLowerCase() + '.' + String(el.className || '').slice(0, 24)
          + '@' + Math.round(r.right));
      }
    });
    push(tag + '_overflow', over.slice(0, 5).join(' | ') || 'none');
  }
  try {
    push('viewport', document.documentElement.clientWidth);
    await wait(1200);
    var gate = document.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = document.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = document.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1500);
    }
    switchPage('feeding');
    await wait(1200);
    metrics('feed');
    switchPage('sleep-record');
    await wait(1000);
    metrics('sleep');
    switchPage('home');
    await wait(1000);
    metrics('home');
    // 深色主题下再量一遍（配色不同，避免只有亮色下不溢出）
    document.documentElement.setAttribute('data-theme', 'dark');
    document.body.classList.add('dark');
    switchPage('feeding');
    await wait(800);
    metrics('dark');
    push('jsErrors', (window.__errs || []).length);
    push('jsErrorsDetail', (window.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body>"""

# 外层壳：把改好的页面装进固定宽度的 iframe。
# 无头 Chrome 会把窗口宽度夹到 500 左右（--window-size=390 实测 innerWidth=504），
# 直接在窗口上量窄屏等于自己骗自己；iframe 的视口宽度是精确的，媒体查询也按它生效。
FRAME_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>frame</title>
<style>html,body{margin:0;padding:0;background:#efece7}
iframe{border:0;display:block;background:#fff}</style></head>
<body>
<iframe id="f"></iframe>
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  var q = new URLSearchParams(location.search);
  var w = parseInt(q.get('w') || '390', 10);
  var h = parseInt(q.get('h') || '1200', 10);
  var f = document.getElementById('f');
  f.width = w; f.height = h;
  f.src = q.get('src') || '/app/babycare-fpk/_e2e_light.html';
  await new Promise(function (r) { f.addEventListener('load', r, { once: true }); });
  await wait(1500);
  try {
    var d = f.contentDocument;
    var win = f.contentWindow;
    push('width', w);
    push('inner', win.innerWidth);
    // 首次使用确认：iframe 同源，可以按真实路径点掉
    var gate = d.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = d.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = d.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1500);
    }
    function metrics(tag) {
      var de = d.documentElement;
      var page = d.querySelector('.page.active') || d.body;
      var chip = d.getElementById('feedingLastTime');
      chip = chip ? chip.parentElement : null;
      push(tag + '_page', page ? (page.id || 'body') : 'NULL');
      push(tag + '_scroll', Math.max(de.scrollWidth, d.body.scrollWidth));
      push(tag + '_pageScroll', page ? page.scrollWidth : 0);
      push(tag + '_pageClient', page ? page.clientWidth : 0);
      if (chip) {
        push(tag + '_chipScroll', chip.scrollWidth);
        push(tag + '_chipClient', chip.clientWidth);
        push(tag + '_chipText', chip.textContent.trim());
      }
      var over = [];
      var vw = de.clientWidth;
      Array.prototype.forEach.call((page || d.body).querySelectorAll('*'), function (el) {
        var r = el.getBoundingClientRect();
        if (r.width > 0 && r.right > vw + 1) {
          over.push(el.tagName.toLowerCase() + '.' + String(el.className || '').slice(0, 24)
            + '@' + Math.round(r.right));
        }
      });
      push(tag + '_overflow', over.slice(0, 5).join(' | ') || 'none');
    }
    win.switchPage('feeding');
    await wait(2000);
    metrics('feed');
    win.switchPage('sleep-record');
    await wait(1000);
    metrics('sleep');
    win.switchPage('diaper-record');
    await wait(1200);
    metrics('diaper');
    win.switchPage('home');
    await wait(1000);
    metrics('home');
    d.documentElement.setAttribute('data-theme', 'dark');
    d.body.classList.add('dark');
    win.switchPage('feeding');
    await wait(800);
    metrics('dark');
    push('jsErrors', (win.__errs || []).length);
    push('jsErrorsDetail', (win.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body></html>"""


def build_variant(baby_id, other_id, body=PROBE_BODY, filename='_tmp_live_e2e.html'):
    idx_path = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    with open(idx_path, encoding='utf-8') as f:
        html = f.read()
    stamp = str(int(time.time()))
    html = html.replace('href="/app/babycare-fpk/css/main.css"',
                        'href="/app/babycare-fpk/css/main.css?v=%s"' % stamp)
    html = html.replace('src="/app/babycare-fpk/js/app.js"',
                        'src="/app/babycare-fpk/js/app.js?v=%s"' % stamp)
    html = html.replace(
        '</head>',
        '<script>window.__babyId = %d; window.__otherBabyId = %d;</script>%s</head>'
        % (baby_id, other_id, PROBE), 1)
    html = html.replace('</body>', body, 1)
    path = os.path.join(ROOT, 'app', 'frontend', filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


def run_browser(url, width=430, height=1400, budget=120000):
    profile = tempfile.mkdtemp(prefix='edge_e2e_')
    out = subprocess.run(
        [EDGE, '--headless=new', '--disable-gpu', '--no-first-run',
         '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
         '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
         '--window-size=%d,%d' % (width, height), '--dump-dom', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
    ).stdout or ''
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def run_width_sweep(frame_url, light_url):
    """窄屏/平板横扫：真服务 + 真浏览器（iframe 精确视口），查横向溢出与「上次」小卡截断。

    为什么用 iframe：无头 Chrome 把窗口宽度夹在 500 左右，`--window-size=390` 实测
    innerWidth 仍是 504，直接在窗口上量 320/360/390 全是假的。iframe 的视口宽度精确，
    媒体查询也按它生效，才能真的量出手机窄屏下的排版。
    """
    print('\n=== 二、宽度横扫（iframe 精确视口 320/360/390/400/412/430/768，含深色）===')
    for width, height in ((320, 1100), (360, 1100), (390, 1100), (400, 1100),
                          (412, 1100), (430, 1100), (768, 1100)):
        url = '%s?w=%d&h=%d&src=%s' % (frame_url, width, height, light_url)
        dom = run_browser(url, width=min(width + 40, 1200), height=height + 40, budget=25000)
        diag = parse_diag(dom)
        if diag is None:
            check('%d px：页面能跑起来' % width, False, dom[:300].replace('\n', ' '))
            continue
        if diag.get('probeError'):
            check('%d px：探针未抛错' % width, False, diag.get('probeError'))
            continue
        cw = _int(diag.get('inner'))
        check('%d px：iframe 视口确实是 %d（不是被浏览器夹到 500）' % (width, width),
              cw == width, {'inner': cw})
        for tag, label in (('feed', '喂奶页'), ('sleep', '睡眠页'),
                           ('diaper', '换尿布页'), ('home', '首页')):
            over = diag.get(tag + '_overflow')
            check('%d px：%s无横向溢出、无元素越出右边界' % (width, label),
                  _int(diag.get(tag + '_pageScroll')) <= _int(diag.get(tag + '_pageClient')) + 1
                  and over == 'none',
                  {tag: diag.get(tag + '_page'),
                   'page': '%s/%s' % (diag.get(tag + '_pageScroll'), diag.get(tag + '_pageClient')),
                   'overflow': over})
        check('%d px：「上次」小卡不截断' % width,
              _int(diag.get('feed_chipClient')) > 0
              and _int(diag.get('feed_chipScroll')) <= _int(diag.get('feed_chipClient')) + 1,
              {k: v for k, v in diag.items() if k.startswith('feed_chip')})
        check('%d px：深色主题下也不溢出' % width,
              _int(diag.get('dark_pageScroll')) <= _int(diag.get('dark_pageClient')) + 1
              and diag.get('dark_overflow') == 'none'
              and _int(diag.get('dark_chipScroll')) <= _int(diag.get('dark_chipClient')) + 1,
              {'page': '%s/%s' % (diag.get('dark_pageScroll'), diag.get('dark_pageClient')),
               'overflow': diag.get('dark_overflow'),
               'chip': '%s/%s' % (diag.get('dark_chipScroll'), diag.get('dark_chipClient'))})
        check('%d px：无 JS 报错' % width,
              diag.get('jsErrors') == '0', diag.get('jsErrorsDetail'))


def parse_diag(dom):
    m = re.search(r'<div id="DIAG"[^>]*>(.*?)</div>', dom, re.S)
    if not m:
        return None
    diag = {}
    for part in m.group(1).split(';;'):
        if '=' in part:
            k, v = part.split('=', 1)
            diag[k.strip()] = v.strip()
    return diag


def ago_minutes(text):
    """把 formatAgoCN 的中文文案换回分钟数；解析不了返回 None。"""
    s = str(text or '')
    if '刚刚' in s:
        return 0
    m = re.search(r'(\d+)天前', s)
    if m:
        return int(m.group(1)) * 1440
    m = re.search(r'(\d+)小时(\d+)?分?前', s)
    if m:
        return int(m.group(1)) * 60 + (int(m.group(2)) if m.group(2) else 0)
    m = re.search(r'(\d+)分钟前', s)
    if m:
        return int(m.group(1))
    return None


def hhmm_of(text, key='预计'):
    m = re.search(key + r'\s*(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})', text)
    if m:
        return int(m.group(3)) * 60 + int(m.group(4))
    m = re.search(key + r'\s*(\d{1,2}):(\d{2})', text)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None


def main():
    if not EDGE:
        print('没找到 Chromium 系浏览器（Edge/Chrome）—— 全链路实测跳过')
        return SKIP_CODE

    variant = build_variant(baby_a, baby_b)
    light = build_variant(baby_a, baby_b, body=PROBE_BODY_LIGHT, filename='_tmp_live_e2e_light.html')
    plain = build_variant(baby_a, baby_b, body='', filename='_tmp_live_e2e_plain.html')
    register_probe_route(os.path.basename(variant))
    register_probe_route(os.path.basename(light), route='/_e2e_light.html')
    register_probe_route(os.path.basename(plain), route='/_e2e_plain.html')
    register_frame_route()
    srv = start_server()
    url = 'http://127.0.0.1:%d%s/_e2e.html' % (PORT, APP_PREFIX)
    light_url = '/app/babycare-fpk/_e2e_plain.html'
    frame_url = 'http://127.0.0.1:%d%s/_e2e_frame.html' % (PORT, APP_PREFIX)
    try:
        print('=== 真服务已起：%s（宝宝 A=%d / B=%d）===' % (url, baby_a, baby_b))
        dom = run_browser(url, budget=300000)
        diag = parse_diag(dom)
        check('页面跑出探针结果', diag is not None,
              '没抓到 DIAG。前 500 字：%s' % dom[:500].replace('\n', ' '))
        if diag is None:
            return 1
        if diag.get('probeError'):
            check('探针未抛错', False, diag.get('probeError'))

        # ---------- ① 手机宽度 ----------
        check('以手机宽度打开（≤560 CSS px）',
              (diag.get('viewport') or '').isdigit() and int(diag['viewport']) <= 560,
              diag.get('viewport'))

        # ---------- ② 横幅自洽 ----------
        b1 = diag.get('banner1', '')
        ago1 = ago_minutes(b1)
        left1 = re.search(r'还有约 (\d+) 分钟', b1)
        left1 = int(left1.group(1)) if left1 else None
        clock1 = int(diag.get('clock1') or 0)
        pred1 = hhmm_of(b1)
        print('      banner1 = %s' % b1)
        check('喂奶页横幅渲染出「还有约 N 分钟」', left1 is not None, b1)
        check('「多久前」与库里的上次喂奶时间一致（179 分钟，±2）',
              ago1 is not None and abs(ago1 - 179) <= 2, {'ago': ago1, 'banner': b1})
        check('「多久前 + 还有约」== 平均间隔（180，±1）',
              ago1 is not None and left1 is not None and abs(ago1 + left1 - 180) <= 1,
              {'ago': ago1, 'left': left1})
        check('「预计 HH:MM」== 现在 + 还有约（±2 分钟）',
              pred1 is not None and left1 is not None
              and min((pred1 - clock1 - left1) % 1440, (clock1 + left1 - pred1) % 1440) <= 2,
              {'pred': pred1, 'clock': clock1, 'left': left1})
        check('「上次」小卡显示具体时刻 HH:MM', bool(re.match(r'^\d{2}:\d{2}$', diag.get('chipTime1', ''))),
              diag.get('chipTime1'))
        check('「上次」小卡同时显示多久前', (ago_minutes(diag.get('chipAgo1', '')) is not None),
              diag.get('chipAgo1'))

        # ---------- ③ 放着不动必须自己走 ----------
        b2 = diag.get('banner2', '')
        print('      banner2 = %s' % b2)
        check('页面挂着 65 秒后文案自己翻了（还有约 → 已到点）',
              '还有约' not in b2 and ('已过' in b2 or '刚到点' in b2), b2)
        check('「上次」小卡的分钟数也跟着涨',
              (ago_minutes(diag.get('chipAgo2', '')) or 0) > (ago_minutes(diag.get('chipAgo1', '')) or 0),
              {'ago1': diag.get('chipAgo1'), 'ago2': diag.get('chipAgo2')})

        # ---------- ④ 真实点按钮记一笔 ----------
        b3 = diag.get('banner3', '')
        print('      banner3 = %s' % b3)
        check('首次使用确认弹窗：勾选 + 同意后真的关掉了（真机上不挡操作）',
              diag.get('modalGone') == 'true',
              {'firstRun': diag.get('firstRunHandled'), 'gone': diag.get('modalGone')})
        check('「60ml」按钮真的能点到（命中测试不是被别的层盖住）',
              diag.get('quickHittable') == 'true',
              {'hittable': diag.get('quickHittable'), 'hit': diag.get('quickHitTag')})
        check('「60ml」快捷按钮真的记上了（今日次数 +1、瓶喂 +60ml）',
              _int(diag.get('todayCount3')) == _int(diag.get('todayCount1')) + 1
              and _int(diag.get('todayMl3')) == _int(diag.get('todayMl1')) + 60,
              {'before': (diag.get('todayCount1'), diag.get('todayMl1')),
               'after': (diag.get('todayCount3'), diag.get('todayMl3'))})
        check('记完立刻变「刚刚」并重新给出预计时间',
              ('刚刚' in b3 or '分钟前' in b3) and '预计' in b3, b3)

        # ---------- ⑤ 切宝宝 ----------
        check('切到没有记录的宝宝：提醒条收起',
              diag.get('bannerBDisplay') == 'none', diag.get('bannerBDisplay'))
        check('切到没有记录的宝宝：「上次」显示 --',
              diag.get('chipTimeB') == '--' and diag.get('chipAgoB') == '',
              {'time': diag.get('chipTimeB'), 'ago': diag.get('chipAgoB')})
        check('切回原宝宝：横幅恢复显示',
              diag.get('bannerBack') not in ('', 'NULL') and '预计' in (diag.get('bannerBack') or ''),
              diag.get('bannerBack'))

        # ---------- ⑥ 睡眠页 + 预测卡 ----------
        check('睡眠页「上次」显示时刻', bool(re.match(r'^\d{2}:\d{2}$', diag.get('sleepChipTime', ''))),
              diag.get('sleepChipTime'))
        check('睡眠页「上次」显示多久前', ago_minutes(diag.get('sleepChipAgo', '')) is not None,
              diag.get('sleepChipAgo'))
        pred = diag.get('prediction', '')
        print('      prediction = %s' % re.sub(r'\s+', ' ', pred)[:160])
        check('睡眠预测卡带「还有约 / 已过」相对时间', ('还有约' in pred or '已过' in pred), pred[:200])

        # ---------- ⑥ 之二、换尿布「上次」：同类问题必须一起修 ----------
        d_time = diag.get('diaperChipTime', '')
        d_ago = ago_minutes(diag.get('diaperChipAgo', ''))
        print('      diaper = %s %s' % (d_time, diag.get('diaperChipAgo')))
        check('换尿布「上次」显示具体时刻 HH:MM', bool(re.match(r'^\d{2}:\d{2}$', d_time)), d_time)
        check('换尿布「上次」的多久前与库里一致（95 分钟，±2）',
              d_ago is not None and abs(d_ago - 95) <= 2, {'ago': d_ago})
        check('换尿布「上次」挂着不动也会自己涨',
              (ago_minutes(diag.get('diaperChipAgo2', '')) or 0) > (d_ago or 0),
              {'before': diag.get('diaperChipAgo'), 'after': diag.get('diaperChipAgo2')})
        check('切到无记录宝宝：换尿布「上次」清空',
              diag.get('diaperChipB') == '--|', diag.get('diaperChipB'))
        check('切回来：换尿布「上次」恢复',
              bool(re.match(r'^\d{2}:\d{2}\|\d', diag.get('diaperChipBack', ''))),
              diag.get('diaperChipBack'))
        check('点「小便」记一笔后，「上次」立刻变「刚刚」并换时刻',
              '刚刚' in (diag.get('diaperChipAfter') or '')
              and diag.get('diaperChipAfter') != diag.get('diaperChipBack'),
              {'before': diag.get('diaperChipBack'), 'after': diag.get('diaperChipAfter')})

        # ---------- ⑦ 小卡不被截断 ----------
        try:
            scroll_w = int(diag.get('chipScroll') or 0)
            client_w = int(diag.get('chipClient') or 0)
        except ValueError:
            scroll_w = client_w = 0
        check('「上次」小卡在手机宽度下没有被省略号截断（scrollWidth ≤ clientWidth+1）',
              client_w > 0 and scroll_w <= client_w + 1, {'scroll': scroll_w, 'client': client_w})

        # ---------- ⑧ JS 报错 ----------
        check('全程无 JS 运行时报错', diag.get('jsErrors') == '0',
              diag.get('jsErrorsDetail'))

        # ---------- ⑨ 宽度横扫 ----------
        run_width_sweep(frame_url, light_url)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        for f in (variant, light, plain):
            try:
                os.remove(f)
            except OSError:
                pass

    print()
    if FAILED:
        print('FAIL: %d 项 / 共 %d 项' % (len(FAILED), len(PASSED) + len(FAILED)))
        for f in FAILED:
            print('  -', f)
        return 1
    print('全部通过（%d 项）' % len(PASSED))
    return 0


if __name__ == '__main__':
    sys.exit(main())


