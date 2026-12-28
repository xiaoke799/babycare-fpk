#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""报表页窄屏布局门禁（真 Flask + 真浏览器 + 仓库里那份真 CSS）。

为什么要有这条：
    「周报卡片在手机上是一排四张、每张只剩 82px」这个坑已经踩过一次 ——
    `10010 ml`、`上期无数据` 都被挤成两行，卡面像坏了。当时的修法是在
    `shell.css` 里加一条 ≤520px 改两列的媒体查询，但只有一条**读 CSS 文本**
    的断言（verify_periodic_report）在看着它：文本在、选择器被后面的规则
    覆盖了、或者以后有人把 `repeat(4)` 挪到媒体查询后面，文本断言照样绿，
    真机却仍是四列。所以这里用真浏览器量 computed style 与真实盒宽 ——
    改的是渲染结果，不是字符串。

    ⚠ 390 CSS px 必须走同源 iframe：Chromium 无头模式的 --window-size 最小被
    夹到 504，直接开 390 的窗口根本开不出来（只会得到一张 504 宽的图，
    看着像「弹窗溢出」，其实是截图假象）。

断言：
  A. 390 宽下报表页真渲染出 8 张周报卡（不是空壳）
  B. 卡片是两列（computed grid 轨道数 = 2）
  C. 每张卡宽 ≥ 120px（四列时约 82px）
  D. 卡片数值不横向溢出（nowrap 被裁就是这里红）
  E. 「较上期 / 上期无数据」是单行（不折成两行）
  F. 页面无横向溢出（scrollWidth == 视口宽）
  G. 区间行与 7/30/90 分段控件在位（两列没把它们挤没）
  H. 桌面 1200 宽仍是四列（窄屏规则不许连累桌面）
  I. [负向] CSS 里 ≤520px 两列规则在位
  J. 390 宽 / 英文：8 卡、两列、卡宽、数值不溢出、tab 不被切（换行两排）、
     报表页无中文残留（英文文案更长，中文版式刚好放得下不等于英文也放得下）
"""
from __future__ import annotations

import datetime
import io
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

TMP = tempfile.mkdtemp(prefix='babycare_report_layout_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')
os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')
os.environ['BABYCARE_DISABLE_EVENT_DISPATCHER'] = '1'

import server  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

APP_PREFIX = '/app/babycare-fpk'
PROBE_PATH = '/__layoutprobe'
BROWSER = find_browser()
PASSED, FAILED = [], []

PROBE_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>layout probe</title>
<link rel="icon" href="data:,">
<style>html,body{margin:0;padding:0;background:#fff}
iframe{border:0;display:block;width:100%;height:2400px}</style></head><body>
<div id="DIAG" style="display:none"></div>
<!-- 解析即请求：服务端挂住不返回，顶页 load 事件就被顶到探针跑完之后，
     dump/screenshot 才不会在应用还没起来时就落地。 -->
<img id="hold" src="__APP__/__hold" alt="" style="display:none">
<script>
// 探针页与 iframe 同源（都在 __APP__ 前缀下），localStorage 天然共享 ——
// 先写语言偏好，iframe 一加载就是目标语言；每档用独立 profile，互不污染。
try { localStorage.setItem('babycare_lang', '__LANG__'); } catch (e) {}
</script>
<iframe id="fr" src="__APP__/"></iframe>
<script>
(function () {
  var DIAG = document.getElementById('DIAG');
  var log = [];
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  function finish() {
    if (log.indexOf('__done') >= 0) return;
    log.push('__done=1');
    DIAG.textContent = log.join(';;');
    document.title = 'PROBE done';
    try {
      // 回传给服务端：dump-dom 的时机与「探针跑完」不挂钩，靠回传才稳
      fetch('__APP__/__layoutresult?d=' + encodeURIComponent(log.join(';;')),
            { cache: 'no-store' });
    } catch (e) { /* 回传失败时 Python 侧会报「没产出诊断」 */ }
  }

  var fr = document.getElementById('fr');
  fr.style.width = '__W__px';
  var d = null, w = null, phase = 'boot', tries = 0;
  var cardBoxSeen = 0;

  function measure() {
      var cardsBox = d.querySelector('.periodic-cards');
      var cs = w.getComputedStyle(cardsBox);
      var tracks = (cs.gridTemplateColumns || '').trim().split(/\\s+/).filter(Boolean);
      var cards = cardsBox.querySelectorAll('.periodic-card');
      var first = cards[0];
      var vals = cardsBox.querySelectorAll('.periodic-card-value');
      var deltas = cardsBox.querySelectorAll('.periodic-delta');

      // 数值 nowrap 溢出：scrollWidth 比 clientWidth 大就是被裁了
      var maxOver = 0;
      for (var k = 0; k < vals.length; k++) {
        var o = vals[k].scrollWidth - vals[k].clientWidth;
        if (o > maxOver) maxOver = o;
      }
      // 对照文字：单行高度约等于 line-height，折行会翻倍
      var dH = 0, dFs = 0;
      if (deltas.length) {
        var dcs = w.getComputedStyle(deltas[0]);
        dFs = parseFloat(dcs.fontSize) || 0;
        var dlh = dcs.lineHeight === 'normal' ? dFs * 1.4 : parseFloat(dcs.lineHeight);
        for (var n = 0; n < deltas.length; n++) {
          var h = deltas[n].getBoundingClientRect().height;
          if (h > dlh * 1.45 && h > dH) dH = h;
        }
        push('deltaLineH', Math.round(dlh * 10) / 10);
      }

      // 报表 tab 的区间行是 #reportRange（周报那块另有一个 .periodic-range）
      var rangeEl = d.getElementById('reportRange');
      push('viewport', w.innerWidth);
      push('docScrollW', d.documentElement.scrollWidth);
      push('bodyScrollW', d.body ? d.body.scrollWidth : 0);
      push('tracks', tracks.length);
      push('tracksRaw', tracks.join('|'));
      push('cards', cards.length);
      push('cardW', first ? Math.round(first.getBoundingClientRect().width) : 0);
      push('valueOverflow', maxOver);
      push('deltaWrappedH', Math.round(dH * 10) / 10);
      push('deltaFontSize', dFs);
      push('deltas', deltas.length);
      push('rangeText', rangeEl ? rangeEl.textContent.trim().slice(0, 40) : '');
      push('dayBtns', d.querySelectorAll('.report-day').length);

      // tab 条：英文文案更长时容易被横向滚动切掉半截（看得出被切，但没有滚动提示）
      var tabs = d.querySelector('.reports-tabs');
      push('tabOverflow', tabs ? Math.max(0, tabs.scrollWidth - tabs.clientWidth) : -1);
      var rows = 0;
      if (tabs) {
        var tops = [];
        var tabEls = tabs.querySelectorAll('.report-tab');
        for (var t = 0; t < tabEls.length; t++) {
          var top = Math.round(tabEls[t].getBoundingClientRect().top);
          if (tops.indexOf(top) < 0) tops.push(top);
        }
        rows = tops.length;
      }
      push('tabRows', rows);

      // 报表页里还剩几个汉字：英文界面下这块应该一个都不剩（宝宝名在页头，不在这个 section）
      var page = d.getElementById('page-reports');
      var txt = page ? (page.innerText || page.textContent || '') : '';
      push('zhLeft', (txt.match(/[\u4e00-\u9fff]/g) || []).length);
      push('zhSample', (txt.match(/[\\u4e00-\\u9fff][^\\n]{0,14}/) || [''])[0]);
  }

  function tick() {
    tries++;
    if (tries > 900) { push('probeError', '探针超时（900 次轮询）'); push('pageFound', 'no'); finish(); return; }
    try {
      // 每 tick 重新取：iframe 初次加载时 contentDocument 可能还是 about:blank，
      // 缓存下来就会一直指向那份被替换掉的旧文档（症状：navFound=no、探针超时）
      d = fr.contentDocument; w = fr.contentWindow;
      if (!d || !d.body || !d.documentElement) return;
      if (d.URL === 'about:blank') return;
      if (phase === 'boot') {
        // 首启同意门禁会盖住全屏；自动勾选同意，才能量到正常页面
        var gate = d.getElementById('consentGate');
        var shown = gate && gate.style.display !== 'none' &&
                    w.getComputedStyle(gate).display !== 'none';
        if (shown) {
          if (log.indexOf('consentGate=shown') < 0) push('consentGate', 'shown');
          var box = d.getElementById('consentGuardian');
          if (box && !box.checked) {
            box.checked = true;
            box.dispatchEvent(new w.Event('change', { bubbles: true }));
          }
          var ok = d.getElementById('consentAgree');
          if (ok) ok.click();
          return;
        }
        var nav = d.querySelector('.nav-item[data-page="reports"]');
        if (nav) { push('navFound', 'yes'); nav.click(); phase = 'cards'; }
        else if (tries > 60) { push('navFound', 'no'); }
        return;
      }
      if (phase === 'cards') {
        var cb = d.querySelector('.periodic-cards');
        var n = cb ? cb.querySelectorAll('.periodic-card').length : 0;
        if (n >= 8) { push('pageFound', 'yes'); phase = 'measure'; return; }
        if (n > 0) cardBoxSeen = n;
        if (tries > 180) { push('pageFound', 'no'); push('probeError', '周报卡片只到 ' + cardBoxSeen + ' 张'); finish(); }
        return;
      }
      if (phase === 'measure') { measure(); push('jsErr', 0); finish(); }
    } catch (e) {
      push('probeError', (e && e.message) || String(e));
      push('pageFound', 'no');
      finish();
    }
  }

  setInterval(tick, 150);
})();
</script></body></html>"""

RESULT_PATH = '/__layoutresult'
HOLD_PATH = '/__hold'
RESULT_PATH_RAW = RESULT_PATH
_LAST_RESULT = {}
_RESULT_EVENT = threading.Event()


def record_result(payload):
    _LAST_RESULT['raw'] = payload or ''
    _RESULT_EVENT.set()


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ('PASS  ' if cond else 'FAIL  ') + name
    if detail is not None and not cond:
        line += '\n        <- ' + str(detail)
    print(line)


def shim(environ, start_response):
    """网关信任头注入：模拟 fnOS 网关后的登录态（本门禁不测鉴权）。"""
    environ['HTTP_X_TRIM_USERID'] = 'layout-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'layout'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def build_probe():
    def serve():
        from flask import request, Response
        width = request.args.get('w', '390')
        lang = request.args.get('lang', 'zh')
        html = (PROBE_HTML.replace('__W__', width).replace('__APP__', APP_PREFIX)
                .replace('__LANG__', lang)
                .replace('__PREFIX__', APP_PREFIX).replace('__RESULT__', RESULT_PATH_RAW))
        return Response(html, mimetype='text/html')

    def collect():
        from flask import request, Response
        record_result(request.args.get('d', ''))
        return Response('ok', mimetype='text/plain')

    def hold():
        # 挂到探针回传为止（最多 90s 真实时间），然后回一张 1x1 透明 GIF
        from flask import Response
        _RESULT_EVENT.wait(timeout=150)
        gif = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff'
               b'!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01'
               b'\x00\x00\x02\x02D\x01\x00;')
        return Response(gif, mimetype='image/gif')

    server.app.add_url_rule(PROBE_PATH, 'report_layout_probe', serve)
    server.app.add_url_rule(RESULT_PATH, 'report_layout_result', collect)
    server.app.add_url_rule(HOLD_PATH, 'report_layout_hold', hold)


# 预算给足 60s 虚拟时间：i18n 词典（2700+ 条）在建表前要跑一遍，
# 25s 时探针的轮询还没走完就超时，诊断直接是空的。
def run_width(width, budget=180000, lang='zh'):
    srv = make_server('127.0.0.1', pick_port(19245), shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_port
    # 探针页必须挂在网关前缀下：只有带前缀的请求才会被中间件标成
    # BABYCARE_GATEWAY_TRUSTED=1，直连根路径的身份头不被采信（会 401）。
    url = 'http://127.0.0.1:%d%s%s?w=%d&lang=%s' % (port, APP_PREFIX, PROBE_PATH, width, lang)
    profile = tempfile.mkdtemp(prefix='edge_layout_')
    shot = os.path.join(profile, 'probe.png')
    _LAST_RESULT.clear()
    _RESULT_EVENT.clear()
    try:
        # 用 --screenshot 而不是 --dump-dom：dump-dom 在顶页 load 时就吐 HTML，
        # 探针的 async 轮询还没走完；screenshot 会一直跑到虚拟时间预算结束。
        subprocess.run(
            [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
             '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
             '--user-data-dir=' + profile,
             '--window-size=520,2500', '--dump-dom', url],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=budget // 1000 + 120,
        )
    except subprocess.TimeoutExpired:
        print('WARN: 浏览器 240s 未退出（%d 宽），按空诊断处理' % width)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
    payload = _LAST_RESULT.get('raw', '')
    if not payload:
        print('WARN: %d 宽 / %s 没等到探针回传（浏览器可能提前退出）' % (width, lang))
    return parse_payload(payload)


def parse_payload(raw):
    out = {}
    for pair in (raw or '').split(';;'):
        if '=' in pair:
            k, v = pair.split('=', 1)
            out[k.strip()] = v.strip()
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


def to_int(v, default=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def to_float(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _appjs_has_age_en():
    """app.js 里有没有英文月龄模板（3mo 28d）；没有说明英文界面还会显示「3个月28天」。"""
    with open(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'), encoding='utf-8') as f:
        return '${m}mo ${d}d' in f.read()


def main():
    if not BROWSER:
        print('SKIP: 需要 Chromium 系浏览器（Edge/Chrome），本机没找到')
        print('（判为环境缺失，不计失败；设 BABYCARE_BROWSER=路径 可指定）')
        return 77

    server.init_db()
    server._run_migrations()

    # 种数据：宝宝 + 本周几笔喂养/睡眠，让周报有非零数字与「较上期」文案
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
        # 首启同意门禁会全屏盖住页面，门禁量版式不该被它搅和 —— 直接落一条同意记录。
        # （同意流程本身由 verify_consent_gate 管，那条门禁才点按钮。）
        try:
            from blueprints import consent as _consent
            _consent._ensure_table()
            TERMS_VERSION = _consent.TERMS_VERSION
            PRIVACY_VERSION = _consent.PRIVACY_VERSION
        except Exception as e:
            print('WARN: 同意表建不出来，探针会走「点同意」兜底', e)
            TERMS_VERSION, PRIVACY_VERSION = '1.2', '1.2'
        try:
            db.execute(
            "INSERT INTO consent_records (agreed_at, terms_version, privacy_version,"
            " is_guardian, app_version) VALUES (?,?,?,?,?)",
                (datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                 TERMS_VERSION, PRIVACY_VERSION, 1, '0.0.17'))
            db.commit()
        except Exception as e:
            print('WARN: 同意记录写不进去', e)

    build_probe()

    print('===== 390 宽（手机）=====')
    narrow = run_width(390)
    if not narrow:
        print('FAIL: 390 宽探针没有产出诊断')
        return 1
    for k in sorted(narrow):
        print('  %-16s %s' % (k, narrow[k]))
    print()

    check('报表页在 390 宽下真渲染出来（导航 + 周报卡都在）',
          narrow.get('pageFound') == 'yes', narrow.get('probeError'))
    check('周报八张卡都在', to_int(narrow.get('cards')) == 8, narrow.get('cards'))
    check('卡片是两列（不是一排四张挤成 82px）',
          to_int(narrow.get('tracks')) == 2, narrow.get('tracksRaw'))
    check('每张卡宽 ≥ 120px', to_int(narrow.get('cardW')) >= 120, narrow.get('cardW'))
    check('卡片数值不横向溢出（nowrap 没被裁）',
          to_int(narrow.get('valueOverflow')) <= 1, narrow.get('valueOverflow'))
    check('「较上期 / 上期无数据」是单行（没折成两行）',
          to_float(narrow.get('deltaWrappedH')) == 0,
          f"折行高度 {narrow.get('deltaWrappedH')} > 行高 {narrow.get('deltaLineH')}")
    check('页面无横向溢出（390 视口不出现横向滚动）',
          to_int(narrow.get('docScrollW')) <= to_int(narrow.get('viewport'), 390) and
          to_int(narrow.get('bodyScrollW')) <= to_int(narrow.get('viewport'), 390),
          f"doc={narrow.get('docScrollW')} body={narrow.get('bodyScrollW')} vp={narrow.get('viewport')}")
    check('区间行在位（「统计区间 …」文案在）',
          '统计区间' in (narrow.get('rangeText') or ''), narrow.get('rangeText'))
    check('7 / 30 / 90 分段控件三颗都在',
          to_int(narrow.get('dayBtns')) == 3, narrow.get('dayBtns'))

    print()
    print('===== 390 宽 / 英文（语言切换后同样不能挤坏）=====')
    en = run_width(390, lang='en')
    if not en:
        print('FAIL: 英文 390 宽探针没有产出诊断')
        return 1
    for k in sorted(en):
        print('  %-16s %s' % (k, en[k]))
    print()
    check('英文界面报表页同样真渲染出来', en.get('pageFound') == 'yes', en.get('probeError'))
    check('英文界面周报八张卡都在', to_int(en.get('cards')) == 8, en.get('cards'))
    check('英文界面仍是两列（英文卡面更高但列数不变）',
          to_int(en.get('tracks')) == 2, en.get('tracksRaw'))
    check('英文界面每张卡宽 ≥ 120px', to_int(en.get('cardW')) >= 120, en.get('cardW'))
    check('英文界面卡片数值不横向溢出',
          to_int(en.get('valueOverflow')) <= 1, en.get('valueOverflow'))
    check('英文界面无横向溢出',
          to_int(en.get('docScrollW')) <= to_int(en.get('viewport'), 390),
          f"doc={en.get('docScrollW')} vp={en.get('viewport')}")
    check('英文界面 tab 不被横向切掉（换行成两排）',
          to_int(en.get('tabOverflow')) == 0 and to_int(en.get('tabRows')) >= 2,
          f"overflow={en.get('tabOverflow')} rows={en.get('tabRows')}")
    check('英文界面区间行也翻成英文（Period … days）',
          (en.get('rangeText') or '').startswith('Period '), en.get('rangeText'))
    check('英文界面报表页无中文残留',
          to_int(en.get('zhLeft')) == 0, f"剩 {en.get('zhLeft')} 字，如「{en.get('zhSample')}」")

    print()
    print('===== 1200 宽（桌面）=====')
    wide = run_width(1200)
    if not wide:
        print('FAIL: 1200 宽探针没有产出诊断')
        return 1
    for k in ('viewport', 'tracks', 'tracksRaw', 'cards', 'cardW', 'docScrollW'):
        print('  %-16s %s' % (k, wide.get(k)))
    print()
    check('桌面 1200 宽仍是四列（窄屏规则不连累桌面）',
          to_int(wide.get('tracks')) == 4, wide.get('tracksRaw'))
    check('桌面每张卡宽 ≥ 160px', to_int(wide.get('cardW')) >= 160, wide.get('cardW'))

    # ---- 负向对照：CSS 规则本身在位（渲染红了但 CSS 没了 = 有人改错方向）----
    shell = os.path.join(ROOT, 'app', 'frontend', 'css', 'shell.css')
    with open(shell, encoding='utf-8') as f:
        css = f.read()
    check('[负向] shell.css 里 ≤520px 两列规则在位',
          re.search(r'@media \(max-width: 520px\) \{\s*\.page \.periodic-cards \{ grid-template-columns: repeat\(2,',
                    css) is not None)
    main_css = os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css')
    with open(main_css, encoding='utf-8') as f:
        css_main = f.read()
    check('[负向] main.css 里英文 tab 换行规则在位',
          re.search(r'html\[lang="en"\]\s+\.page\s+\.reports-tabs\s*\{[^}]*flex-wrap:\s*wrap', css_main)
          is not None)
    check('[负向] 英文月龄写法在 app.js 里（3mo 28d 而不是 3个月28天）',
          _appjs_has_age_en())
    check('[负向] 桌面四列规则仍在（不是把 repeat(4) 删了了事）',
          '.page .periodic-cards {\n    display: grid;\n    grid-template-columns: repeat(4, minmax(0, 1fr));'
          in css or 'grid-template-columns: repeat(4, minmax(0, 1fr));' in css)

    print()
    print(f'通过 {len(PASSED)} 项，失败 {len(FAILED)} 项')
    return 1 if FAILED else 0


if __name__ == '__main__':
    sys.exit(main())
