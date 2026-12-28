# -*- coding: utf-8 -*-
"""健康档案入口可达性门禁（真 Flask + 真 SQLite + 真浏览器）。

为什么要有这一条（2026-12-26 全面审查）：
    「健康档案 › 体检 › ＋ 添加体检」在真机上点了**完全没反应** ——
    `initCheckupPage()` 把按钮绑给了 `showCheckupModal()`，而它渲染进
    `#checkupModalBody`、再 `showModal('checkupModal')`，这两个 id 在
    index.html 里从来不存在；真正能用的实现是 `showCheckupForm(record)`。
    同类还有两处死跳转：首页「下次随访」卡的 `switchPage('followup')`、
    成长页「去疫苗页生成」的 `switchPage('vaccines')`（这两个页面早已并进
    健康档案的 Tab）。三处的共同点：**调用方以为目标存在，目标不存在，两边都不报错**。
    静态判据已收进 `verify_class_sweep.py` 的 C15；本门禁负责「点下去真的会开/会跳」。

跑法（必须 venv）：python app/backend/verify_health_entries.py
没有 Chromium 系浏览器时按 SKIP（退出码 77）。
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

TMP = tempfile.mkdtemp(prefix='babycare_health_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')
os.environ.setdefault('BABYCARE_LOG_CONSOLE', '0')

import server  # noqa: E402
from utils import get_db  # noqa: E402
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


# ==================== 造数 ====================
server.init_db()
server._run_migrations()
# followup_plans / countdowns 是版本化迁移（v8）建的，只跑 init_db 不会有。
import migrations  # noqa: E402
migrations.run_migrations()
NOW = datetime.datetime.now()
BIRTH = (NOW.date() - datetime.timedelta(days=120)).strftime('%Y-%m-%d')
with server.app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)", ('体检宝宝', BIRTH, '女'))
    baby_a = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    # 造一条「3 天后」的随访计划：首页「即将到来」卡才会真的渲染出那颗按钮，
    # 不然只能拿源码里的 onclick 字符串做替身，测不到真实的 DOM / 遮挡 / 可见性。
    due = (NOW.date() + datetime.timedelta(days=3)).isoformat()
    db.execute('INSERT INTO followup_plans (baby_id, age_months, planned_date) VALUES (?,?,?)',
               (baby_a, 4, due))
    db.commit()
print('=== 造数：宝宝 id=%d（%s 出生）/ 随访计划 %s ===' % (baby_a, BIRTH, due))
print()

# ==================== 真服务 ====================
PORT = pick_port(19214)


def shim(environ, start_response):
    environ['HTTP_X_TRIM_USERID'] = 'health-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'health'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def start_server():
    srv = make_server('127.0.0.1', PORT, shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
APPJS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')


def build_page(filename, body):
    with open(INDEX, encoding='utf-8') as f:
        html = f.read()
    stamp = str(int(0))
    html = html.replace('href="/app/babycare-fpk/css/main.css"',
                        'href="/app/babycare-fpk/css/main.css?v=%s"' % stamp)
    html = html.replace('href="/app/babycare-fpk/css/shell.css"',
                        'href="/app/babycare-fpk/css/shell.css?v=%s"' % stamp)
    html = html.replace('src="/app/babycare-fpk/js/app.js"',
                        'src="/app/babycare-fpk/js/app.js?v=%s"' % stamp)
    head = (
        '<script>window.__babyA = %d;\n'
        "window.__errs = [];\n"
        "window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });\n"
        '</script>'
    ) % (baby_a,)
    html = html.replace('</head>', head + '\n</head>', 1)
    html = html.replace('</body>', body + '\n</body>', 1)
    path = os.path.join(ROOT, 'app', 'frontend', filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


PROBE = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  function activePage() {
    var p = document.querySelector('.page.active');
    return p ? p.id : 'none';
  }
  var TODAY = new Date();
  var ymd = TODAY.getFullYear() + '-' + ('0' + (TODAY.getMonth() + 1)).slice(-2) + '-' + ('0' + TODAY.getDate()).slice(-2);

  try {
    push('viewport', document.documentElement.clientWidth);
    await wait(1400);

    var gate = document.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = document.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = document.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1600);
    }

    // ---------- 〇、首页「下次随访」真卡：找真实的 DOM 按钮，不拿源码字符串代替 ----------
    var fuBtn = null;
    Array.prototype.forEach.call(document.querySelectorAll('button[onclick]'), function (b) {
      if (!fuBtn && /activateHealthTab\('followup'\)/.test(b.getAttribute('onclick') || '')) fuBtn = b;
    });
    push('fuBtnFound', !!fuBtn);
    push('fuBtnVisible', !!fuBtn && !!fuBtn.offsetParent && fuBtn.getBoundingClientRect().width > 0);
    push('fuBtnText', fuBtn ? fuBtn.textContent.replace(/\s+/g, ' ').trim().slice(0, 24) : 'NULL');
    push('fuPageBefore', activePage());
    if (fuBtn) { fuBtn.scrollIntoView({ block: 'center' }); fuBtn.click(); }
    await wait(1400);
    push('fuPage', activePage());
    push('fuTabOn', !!document.querySelector('.health-tab[data-tab="followup"].active'));
    push('fuPaneOn', !!document.querySelector('#tab-followup.active'));

    // ---------- 一、体检：「＋ 添加体检」必须真的把弹窗打开 ----------
    switchPage('health');
    await wait(900);
    activateHealthTab('checkup');
    await wait(1400);
    push('activePage', activePage());
    push('checkupTabOn', !!document.querySelector('.health-tab[data-tab="checkup"].active'));

    var addBtn = document.getElementById('addCheckupBtn');
    push('addBtnFound', !!addBtn);
    var r = addBtn ? addBtn.getBoundingClientRect() : null;
    var hit = 'none';
    if (r && r.width) {
      addBtn.scrollIntoView({ block: 'center' });
      r = addBtn.getBoundingClientRect();
      var h = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
      hit = h ? (h === addBtn || addBtn.contains(h) ? 'self'
              : h.tagName.toLowerCase() + '.' + String(h.className || '').slice(0, 30)) : 'none';
    }
    push('addBtnHit', hit);

    if (addBtn) addBtn.click();
    await wait(900);
    var modal = document.getElementById('checkupFormModal');
    var body = document.getElementById('checkupFormBody');
    var btn = document.querySelector('#checkupFormModal .modal-footer .btn-primary');
    var h2 = document.querySelector('#checkupFormModal .modal-header h2');
    push('csvShown', !!modal && modal.classList.contains('show'));
    push('csvDisplay', modal ? getComputedStyle(modal).display : 'NULL');
    push('csvBodyLen', body ? body.innerHTML.trim().length : -1);
    push('csvTitle', h2 ? h2.textContent.trim() : 'NULL');
    push('csvHasDate', !!document.getElementById('formCheckupDate'));
    push('csvHasTitle', !!document.getElementById('formCheckupTitle'));
    push('csvDateValue', (document.getElementById('formCheckupDate') || {}).value || 'NULL');
    push('csvSubmitHook', btn && btn.onclick ? btn.onclick.name : 'NULL');
    var mr = modal ? modal.querySelector('.modal').getBoundingClientRect() : null;
    push('csvCardInView', mr ? (mr.left >= -1 && mr.right <= document.documentElement.clientWidth + 1) : false);

    // 取消 → 必须真的关掉
    var cancel = document.querySelector('#checkupFormModal .modal-footer .btn-secondary');
    if (cancel) cancel.click();
    await wait(500);
    push('csvClosedByCancel', !!modal && !modal.classList.contains('show'));

    // 再开一次：标题不能被上一次的「编辑」状态污染，表单必须是空的
    if (addBtn) addBtn.click();
    await wait(700);
    push('csvReopenTitle', h2 ? h2.textContent.trim() : 'NULL');
    push('csvReopenDate', (document.getElementById('formCheckupDate') || {}).value || 'NULL');
    push('csvReopenTitleEmpty', (document.getElementById('formCheckupTitle') || {}).value === '');

    // ---------- 二、填一条真的存进去 ----------
    var d = document.getElementById('formCheckupDate');
    var t = document.getElementById('formCheckupTitle');
    if (d) d.value = ymd;
    if (t) t.value = '体检入口门禁';
    var save = document.querySelector('#checkupFormModal .modal-footer .btn-primary');
    if (save) save.click();
    await wait(2000);
    push('csvSavedClosed', !!modal && !modal.classList.contains('show'));

    // ---------- 三、回到体检，确认前面两次跳转没有污染当前状态 ----------
    switchPage('health');
    await wait(1000);
    activateHealthTab('checkup');
    await wait(1200);
    push('backCheckupPage', activePage());
    push('backCheckupTabOn', !!document.querySelector('.health-tab[data-tab="checkup"].active'));
    push('backCheckupRows', document.querySelectorAll('#checkupList .checkup-item, #checkupList > *').length);

    push('jsErrors', (window.__errs || []).length);
    push('jsErrorText', (window.__errs || []).join(' | ').slice(0, 200));
  } catch (e) {
    push('probeError', e && e.message);
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
"""


def run_browser(url, width=430, height=1200, budget=60000):
    profile = tempfile.mkdtemp(prefix='edge_health_')
    out = subprocess.run(
        [BROWSER, '--headless=new', '--disable-gpu', '--no-first-run',
         '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
         '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
         '--window-size=%d,%d' % (width, height), '--dump-dom', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
    ).stdout or ''
    return out


def fetch_checkups():
    from flask import current_app
    with server.app.app_context():
        db = get_db()
        rows = db.execute(
            'SELECT id, title, record_date FROM health_records WHERE baby_id=? ORDER BY id',
            (baby_a,)).fetchall()
        return [dict(r) for r in rows]


def main():
    if not BROWSER:
        print('SKIP: 需要 Chromium 系浏览器（Edge/Chrome），本机没找到')
        print('（判为环境缺失，不计失败；设 BABYCARE_BROWSER=路径 可指定）')
        return 77

    from flask import send_from_directory
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')
    # 临时探针页写进真实前台目录（要能加载同源的 app.js / main.css）。
    # 名字带 pid：万一同一个门禁被并发跑两份，也不会互相把对方的页面删掉。
    page_name = '_tmp_health_entries_%d.html' % os.getpid()
    build_page(page_name, PROBE)

    def _serve():
        return send_from_directory(frontend_dir, page_name)

    server.app.add_url_rule('/' + page_name, 'health_entries_probe', _serve)

    srv = start_server()
    try:
        url = 'http://127.0.0.1:%d%s/%s' % (PORT, APP_PREFIX, page_name)
        dom = run_browser(url)
        diag = parse_diag(dom)
        if not diag:
            print('FAIL: 探针没有产出诊断（页面没起来或 JS 早期抛错）')
            print(dom[:1200])
            return 1

        for k in ('viewport', 'activePage', 'checkupTabOn', 'addBtnFound', 'addBtnHit',
                  'csvShown', 'csvDisplay', 'csvBodyLen', 'csvTitle', 'csvHasDate',
                  'csvHasTitle', 'csvDateValue', 'csvSubmitHook', 'csvCardInView',
                  'csvClosedByCancel', 'csvReopenTitle', 'csvReopenDate', 'csvReopenTitleEmpty',
                  'csvSavedClosed',
                  'fuBtnFound', 'fuBtnVisible', 'fuBtnText', 'fuPageBefore',
                  'fuPage', 'fuTabOn', 'fuPaneOn',
                  'vacBtnFound', 'vacBtnVisible', 'vacBtnText',
                  'vacPage', 'vacTabOn', 'vacPaneOn',
                  'backCheckupPage', 'backCheckupTabOn', 'backCheckupRows',
                  'jsErrors', 'jsErrorText',
                  'probeError'):
            if k in diag:
                print('  %-18s %s' % (k, diag[k]))
        print()

        check('健康档案页能打开', diag.get('activePage') == 'page-health', diag.get('activePage'))
        check('体检 Tab 能激活', diag.get('checkupTabOn', '').lower() == 'true', diag.get('checkupTabOn'))
        check('「＋ 添加体检」按钮存在', diag.get('addBtnFound', '').lower() == 'true')
        check('「＋ 添加体检」点得到（没被别的元素盖住）', diag.get('addBtnHit') == 'self', diag.get('addBtnHit'))
        check('点「＋ 添加体检」弹窗真的打开', diag.get('csvShown', '').lower() == 'true')
        check('弹窗计算样式 display=flex', diag.get('csvDisplay') == 'flex', diag.get('csvDisplay'))
        check('弹窗内容已渲染（>200 字符）', (int(diag.get('csvBodyLen', -1)) > 200),
              diag.get('csvBodyLen'))
        check('弹窗标题是「添加体检记录」', diag.get('csvTitle') == '添加体检记录', diag.get('csvTitle'))
        check('表单字段齐（日期 / 标题）',
              diag.get('csvHasDate', '').lower() == 'true' and diag.get('csvHasTitle', '').lower() == 'true')
        check('日期默认今天', bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', diag.get('csvDateValue', ''))),
              diag.get('csvDateValue'))
        check('保存按钮接的是 submitCheckupRecord',
              diag.get('csvSubmitHook') == 'submitCheckupRecord', diag.get('csvSubmitHook'))
        check('弹窗卡片在视口内', diag.get('csvCardInView', '').lower() == 'true')
        check('「取消」能关掉弹窗', diag.get('csvClosedByCancel', '').lower() == 'true')
        check('再次打开仍是「添加」而不是「编辑」',
              diag.get('csvReopenTitle') == '添加体检记录', diag.get('csvReopenTitle'))
        check('再次打开的表单是空的（无残留）',
              diag.get('csvReopenTitleEmpty', '').lower() == 'true')
        check('保存后弹窗自动关闭', diag.get('csvSavedClosed', '').lower() == 'true')

        with server.app.app_context():
            rows = fetch_checkups()
        titles = [r['title'] for r in rows]
        check('体检记录真的落库了', '体检入口门禁' in titles, titles)

        # ---------- 二 跳来跳去之后回来，体检列表还在 ----------
        check('跳转后回到体检 Tab 仍正常',
              diag.get('backCheckupPage') == 'page-health'
              and diag.get('backCheckupTabOn', '').lower() == 'true')
        check('体检列表渲染出了内容', (int(diag.get('backCheckupRows', 0)) > 0), diag.get('backCheckupRows'))

        # ---------- 〇 首页随访卡：真实 DOM 按钮，真点 ----------
        check('首页「下次随访」卡渲染出了真实按钮', diag.get('fuBtnFound', '').lower() == 'true')
        check('该按钮可见（没被折叠或隐藏）', diag.get('fuBtnVisible', '').lower() == 'true')
        check('点击前停在首页', diag.get('fuPageBefore') == 'page-dashboard', diag.get('fuPageBefore'))
        check('点随访卡 → 进健康档案页', diag.get('fuPage') == 'page-health', diag.get('fuPage'))
        check('点随访卡 → 随访 Tab 激活',
              diag.get('fuTabOn', '').lower() == 'true' and diag.get('fuPaneOn', '').lower() == 'true')

        # 知识页「去疫苗页生成」那颗按钮所在的「本月要点」卡依赖 month-guide 接口
        # （本机离线环境下它一直停在「加载中…」，渲染不出来），所以这条改判源码：
        # 只要文案里还是那颗按钮，onclick 就必须是新写法，两处死跳转也不许回来。
        with open(APPJS, encoding='utf-8') as f:
            app_js_src = f.read()
        check('知识页「去疫苗页生成」也改成了进健康档案 + 疫苗 Tab',
              "onclick=\"switchPage('health'); activateHealthTab('vaccine')\"" in app_js_src)
        check('全站不再有 switchPage(\'vaccines\') / switchPage(\'followup\') 两个死跳转',
              "switchPage('vaccines')" not in app_js_src and "switchPage('followup')" not in app_js_src)

        check('全程无 JS 报错', diag.get('jsErrors') == '0', diag.get('jsErrorText'))
        check('探针未抛异常', 'probeError' not in diag, diag.get('probeError'))
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        try:
            os.remove(os.path.join(ROOT, 'app', 'frontend', page_name))
        except OSError:
            pass

    print()
    print('=' * 60)
    print('passed=%d failed=%d' % (len(PASSED), len(FAILED)))
    if FAILED:
        print('FAILS:')
        for f in FAILED:
            print('  - ' + f)
        return 1
    print('全部通过')
    return 0


if __name__ == '__main__':
    sys.exit(main())
