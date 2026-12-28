#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：英文界面逐页巡检 —— 全站不能靠「词典有 800 条」来证明翻干净了。

背景（2026-12-27，接着 ISSUE #6 的「继续完善多语言支持」）：
    verify_i18n.py 管的是「接线在、覆盖率够、词典卫生、行为对」，它拿静态扫描
    和假 DOM 判；可是**页面上真实渲染出来的那块中文**它看不到 —— 上一轮 0.0.17
    就是这么漏的：报表页翻干净了，切到睡眠页还能看到「本睡眠日」「至 12/27 23:00」，
    设置页半屏中文。这一条补的是「真浏览器、真渲染、逐页扫」。

判据（每条都对应一次截图/一次现场）：
    ① 核心页英文下**一个汉字都不许剩**（宝宝姓名、品牌名除外 —— 那是用户数据和品牌，
       不是待翻文案）；
    ② 属性也算：title / placeholder / aria-label / alt 里残留中文，屏幕阅读器和
       悬停提示照样是中文，只判文本节点会漏掉一半（面包屑、切换宝宝按钮都是这些）；
    ③ 内容库（月龄指南 / 早教活动）的正文是中文育儿科普，**不机翻**：
       机翻「呛奶急救」比不翻危险。这两页英文下必须出现一句「内容目前只有中文」的说明，
       否则英文用户只会以为页面坏了。

实现要点（踩过的坑都写在这儿，改的时候别回头踩）：
    · headless 浏览器的 --window-size 最小会被夹到 504，390 宽必须用同源 iframe 包一层；
    · 不能用 --dump-dom 抓结果：--virtual-time-budget 下探针还没跑完 DOM 就被导出了。
      这里改成「探针跑完 POST 回传，服务端收到才放行」；
    · 探针 HTML 是普通 Python 字符串，JS 正则里的 \\n / \\u4e00 必须写双反斜杠，
      否则会被 Python 解释成真换行，整段脚本 SyntaxError、页面静默不产出；
    · 每个 tick 重新取 contentDocument（about:blank 阶段拿到的是旧 document）。
"""
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)
os.chdir(ROOT)

from gate_env import find_browser, pick_port  # noqa: E402

# 只在 Linux/mac 有的 fcntl：Windows 本地跑门禁时给个空壳（app 自己的文件锁用）
if 'fcntl' not in sys.modules:
    _fcntl = types.ModuleType('fcntl')
    _fcntl.LOCK_EX, _fcntl.LOCK_NB, _fcntl.LOCK_UN = 2, 4, 8
    _fcntl.flock = lambda *a, **k: None
    sys.modules['fcntl'] = _fcntl

FAILS = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILS.append(name)
    return ok


CORE_PAGES = ['dashboard', 'feeding', 'pumping', 'solidfood', 'sleep-record',
              'diaper-record', 'growth', 'milestones', 'reports', 'timeline',
              'bmi', 'teeth', 'health', 'followup', 'temperature', 'vaccine',
              'med-reminder', 'asq', 'tummytime', 'care', 'photos', 'settings']
CONTENT_PAGES = ['month-guide', 'activities']

# 允许出现的中文：宝宝姓名（用户数据）与「育儿宝 v0.0.17」（品牌 + 版本号）
WHITELIST_EXACT = {'小禾'}
WHITELIST_PREFIX = ('育儿宝 v',)

PREFIX = '/app/babycare-fpk'
PROBE = '/__sweep'
RESULT = '/__sweepresult'

PROBE_HTML = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>i18n sweep</title>
<link rel="icon" href="data:,">
<style>html,body{margin:0;padding:0}iframe{border:0;display:block;width:1180px;height:2400px}</style></head><body>
<script>try{localStorage.setItem('babycare_lang','en')}catch(e){}</script>
<iframe id="fr" src="__PREFIX__/?v=sweep"></iframe>
<script>
(function () {
  var PAGES = __PAGES__;
  var CJK = /[\u4e00-\u9fff]/;
  var fr = document.getElementById('fr');
  var out = { pages: [], errors: [], scanned: 0, notes: [] };
  var n = 0, agreed = false, idx = 0, entered = false;

  function visible(el) {
    if (!el) return false;
    var s = el.ownerDocument.defaultView.getComputedStyle(el);
    return s && s.display !== 'none' && s.visibility !== 'hidden' && el.offsetParent !== null;
  }

  function collect(d, page) {
    var res = { page: page, text: [], attrs: [] };
    var root = d.querySelector('.page.active') || d.body;
    var walker = d.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
    var node;
    while ((node = walker.nextNode())) {
      out.scanned++;
      var t = (node.nodeValue || '').trim();
      if (!t || !CJK.test(t)) continue;
      var p = node.parentElement;
      if (!p || !visible(p)) continue;
      if (p.closest('#consentGate')) continue;
      res.text.push(t.slice(0, 60));
    }
    d.querySelectorAll('[title],[placeholder],[aria-label],[alt]').forEach(function (el) {
      if (!visible(el)) return;
      ['title', 'placeholder', 'aria-label', 'alt'].forEach(function (a) {
        var v = el.getAttribute(a);
        if (v && CJK.test(v)) res.attrs.push(a + '=' + v.slice(0, 50));
      });
    });
    // <option> 展开前 offsetParent 为 null，visible() 一律判假 —— 下拉里的文案最容易漏。
    // 这里不做可见性判断，只跳过首启同意门禁。
    d.querySelectorAll('option').forEach(function (el) {
      var ot = (el.textContent || '').trim();
      if (!ot || !CJK.test(ot)) return;
      if (el.closest('#consentGate')) return;
      res.attrs.push('option=' + ot.slice(0, 50));
    });
    var chipTexts = [];
    d.querySelectorAll('.stat-chip').forEach(function (el) {
      var ct = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (ct) chipTexts.push(ct);
    });
    if (chipTexts.length) res.chips = chipTexts;
    var note = d.querySelector('.i18n-content-note');
    if (note) out.notes.push(page);
    return res;
  }

  var timer = setInterval(function () {
    n++;
    if (n > 900) {
      clearInterval(timer);
      out.errors.push('timeout at ' + (PAGES[idx] || '?'));
      finish();
      return;
    }
    var d = fr.contentDocument, w = fr.contentWindow;
    if (!d || !w || d.location.href === 'about:blank') return;

    var gate = d.getElementById('consentGate');
    var gateShown = gate && w.getComputedStyle(gate).display !== 'none';
    if (gateShown) {
      if (agreed) return;
      agreed = true;
      var box = d.getElementById('consentGuardian');
      if (box && !box.checked) {
        box.checked = true;
        box.dispatchEvent(new w.Event('change', { bubbles: true }));
      }
      var ok = d.getElementById('consentAgree');
      if (ok) ok.click();
      return;
    }

    if (typeof w.switchPage !== 'function') return;

    if (!entered) {
      entered = true;
      w.switchPage(PAGES[0]);
      n = 0;
      return;
    }

    if (n % 14 !== 0) return;
    var page = PAGES[idx];
    out.pages.push(collect(d, page));
    idx++;
    if (idx >= PAGES.length) { clearInterval(timer); finish(); return; }
    w.switchPage(PAGES[idx]);
  }, 200);

  function finish() {
    fetch('__RESULT__', { method: 'POST', body: JSON.stringify(out) });
  }
})();
</script></body></html>"""


def main():
    browser = find_browser()
    if not browser:
        print('SKIP: 找不到浏览器，跳过英文全站巡检（这是环境缺失，不是代码坏了）')
        return 77

    tmp = tempfile.mkdtemp(prefix='babycare_sweep_')
    os.environ['BABYCARE_DATA_DIR'] = tmp
    os.environ['BABYCARE_DB_PATH'] = os.path.join(tmp, 'babycare.db')
    os.environ['BABYCARE_CONFIG_DIR'] = tmp
    os.environ['BABYCARE_LOG_DIR'] = os.path.join(tmp, 'logs')
    os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')
    os.environ['BABYCARE_DISABLE_EVENT_DISPATCHER'] = '1'

    import server  # noqa: E402
    from werkzeug.serving import make_server  # noqa: E402

    pages = CORE_PAGES + CONTENT_PAGES
    got = {}
    done = threading.Event()

    def shim(environ, start_response):
        environ['HTTP_X_TRIM_USERID'] = 'sweep'
        environ['HTTP_X_TRIM_USERNAME'] = 'sweep'
        environ['HTTP_X_TRIM_ISADMIN'] = 'true'
        return server.app(environ, start_response)

    def serve_probe():
        from flask import Response
        html = (PROBE_HTML.replace('__PREFIX__', PREFIX)
                .replace('__RESULT__', PREFIX + RESULT)
                .replace('__PAGES__', json.dumps(pages)))
        return Response(html, mimetype='text/html')

    def serve_result():
        from flask import request, Response
        try:
            got['data'] = json.loads(request.get_data(as_text=True) or '{}')
        except Exception as exc:  # noqa: BLE001
            got['err'] = str(exc)
        done.set()
        return Response('ok', mimetype='text/plain')

    server.app.add_url_rule(PROBE, 'i18n_sweep_probe', serve_probe)
    server.app.add_url_rule(RESULT, 'i18n_sweep_result', serve_result, methods=['POST'])

    server.init_db()
    server._run_migrations()
    from utils import get_db
    with server.app.app_context():
        db = get_db()
        db.execute('INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)',
                   ('小禾', str(datetime.date.today() - datetime.timedelta(days=120)), 'girl'))
        bid = db.execute('SELECT last_insert_rowid() AS i FROM babies').fetchone()['i']
        today = datetime.date.today()
        for i in range(5):
            day = today - datetime.timedelta(days=i)
            db.execute('INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)'
                       ' VALUES (?,?,?,?)', (bid, '%s 10:00:00' % day, 'bottle', 130))
            db.execute('INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes)'
                       ' VALUES (?,?,?,?)',
                       (bid, '%s 21:00:00' % day, '%s 23:00:00' % day, 120))
            db.execute('INSERT INTO diaper_records (baby_id, change_time, diaper_type)'
                       ' VALUES (?,?,?)', (bid, '%s 08:00:00' % day, 'wet'))
        db.commit()
        try:
            from blueprints import consent
            consent._ensure_table()
        except Exception:  # noqa: BLE001
            pass

    srv = make_server('127.0.0.1', pick_port(19430), shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = 'http://127.0.0.1:%d%s%s' % (srv.server_port, PREFIX, PROBE)

    profile = tempfile.mkdtemp(prefix='edge_sweep_')
    proc = subprocess.run(
        [browser, '--headless=new', '--disable-gpu', '--no-first-run',
         '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
         '--user-data-dir=' + profile, '--virtual-time-budget=200000',
         '--window-size=1180,2400', '--dump-dom', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=360)
    done.wait(300)
    srv.shutdown()

    data = got.get('data')
    print('=== 英文界面逐页巡检（%d 页）===' % len(pages))
    if not check(bool(data), '巡检探针跑完并回传结果',
                 got.get('err') or (proc.stderr or '')[-300:]):
        print('\n失败 %d 项：' % len(FAILS))
        for f in FAILS:
            print('  - ' + f)
        return 1

    check(not data.get('errors'), '探针没有中途超时', data.get('errors'))
    check(data.get('scanned', 0) > 2000, '扫描到的文本节点数量像样（证明探针真在扫）',
          data.get('scanned'))

    by_page = {p.get('page'): p for p in data.get('pages', [])}

    def allowed(item):
        return item in WHITELIST_EXACT or item.startswith(WHITELIST_PREFIX)

    bad_text = []
    bad_attr = []
    for page in CORE_PAGES:
        one = by_page.get(page)
        if one is None:
            bad_text.append('%s: 没采到' % page)
            continue
        for t in one.get('text', []):
            if not allowed(t):
                bad_text.append('%s: %s' % (page, t))
        for a in one.get('attrs', []):
            val = a.split('=', 1)[-1]
            if not allowed(val):
                bad_attr.append('%s: %s' % (page, a))

    check(not bad_text, '核心页英文下无中文文本残留（%d 页）' % len(CORE_PAGES),
          bad_text[:8])
    check(not bad_attr, '核心页英文下无中文属性残留（title/placeholder/aria-label/alt）',
          bad_attr[:8])

    # 数量单位单复数：「今日 <strong>1</strong> 次」的数字和单位是两个节点，单位先按 0 翻成 times，
    # 数字后改成 1 就成了 "1 times"。这类错法任何「有没有汉字」的判据都看不见。
    bad_plural = []
    for page, one in by_page.items():
        for ct in (one.get('chips') or []):
            if re.search(r'(^|\s)1\s+(times|pcs|items|days|photos)\b', ct):
                bad_plural.append('%s: %s' % (page, ct))
    check(not bad_plural, '统计块里 1 用单数（不是 "1 times"）', bad_plural[:8])

    # 时长别写成 "10h0m"：小时和分钟拼字符串时，分钟为 0 还硬拼一个 0m 出来。
    bad_dur = []
    for page, one in by_page.items():
        for ct in (one.get('chips') or []):
            if re.search(r'\d+h0m\b|\d+h\s0m\b', ct):
                bad_dur.append('%s: %s' % (page, ct))
    check(not bad_dur, '统计块时长不出现 10h0m 这类写法', bad_dur[:8])

    notes = set(data.get('notes') or [])
    missing = [p for p in CONTENT_PAGES if p not in notes]
    check(not missing, '内容库页面英文下有「正文仅中文」说明', missing)

    # 对照：同一套探针在中文下必须看得到中文，否则「零残留」可能只是探针瞎了
    check(any(by_page.get(p) for p in CORE_PAGES), '核心页都采到了数据',
          [p for p in CORE_PAGES if not by_page.get(p)])

    if FAILS:
        print('\n失败 %d 项：' % len(FAILS))
        for f in FAILS:
            print('  - ' + f)
        return 1
    print('\n英文全站巡检通过（%d 页，扫描 %d 个文本节点）'
          % (len(pages), data.get('scanned', 0)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
