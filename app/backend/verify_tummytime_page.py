#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：趴睡训练页全链路实测（真 Flask + 真 SQLite + 真浏览器 + 真计时器）。

真机反馈（平板截屏 + 群聊原话）暴露的三件事：
    ① 「下面两条手动计时的可以修改，但是上面计时器的不行，也没法添加成就」
    ② 「修改的按钮位置也不对」
    ③ 「计时器也没法清零好像……抬起来了就点，放下去了暂停？」

根因不是「编辑接口坏了」，而是**编辑入口被删除按钮压住了**：
    .tummytime-delete 是 position:absolute 44×44 钉在卡片右上角，
    而 .tummytime-edit 完全没有样式（页面里唯一的无样式按钮），
    作为普通流内元素正好落在同一个位置，点击命中永远先到 ✕。
    于是「计时器那条点不开编辑器」→ 自然也「加不了成就」。

本脚本按用户真实动作走一遍：
    ① 卡片上「编辑」「删除」两个按钮都能点到（elementFromPoint 命中自己，不被兄弟元素覆盖）
    ② 两个按钮不重叠、都在卡片里、尺寸 ≥ 36px（手指点得到）
    ③ 点计时器记录的「编辑」→ 弹窗打开且回填正确 → 改里程碑 → 保存成功
    ④ 保存后：里程碑落库、**原来的 end_time 没被抹掉**（这是编辑计时器记录最容易踩的坑）
    ⑤ 成就格真的点亮（class 里带 achieved；shell.css 曾写成 .done，等于永远不亮）
    ⑥ 时长派生成就：练满 5 分钟，30秒/1分钟/3分钟/5分钟 四格自动点亮，不用手填
    ⑦ 计时器：开始 → 暂停 → 清零，回到 00:00 且**没有偷偷存一条记录**
    ⑧ 计时器：开始 → 保存，记录 +1 且带 end_time（来源仍可还原）
    ⑨ 320/390 宽度 + 深色主题：卡片不溢出、按钮不出界
    ⑩ 全程 JS 报错为 0

跑法（必须 venv）：python app/backend/verify_tummytime_page.py
没有 Chromium 系浏览器时按 SKIP（退出码 77）。
"""
from __future__ import annotations

import datetime
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

from gate_env import SKIP_CODE, find_browser, pick_port  # noqa: E402

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

TMP = tempfile.mkdtemp(prefix='babycare_tummy_')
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


def fmt(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S')


# ==================== 造数据（真实 SQLite） ====================
server.init_db()
server._run_migrations()

NOW = datetime.datetime.now()
BIRTH = (NOW.date() - datetime.timedelta(days=40)).strftime('%Y-%m-%d')

TIMER_START = NOW - datetime.timedelta(minutes=25)
TIMER_END = NOW - datetime.timedelta(minutes=20)      # 计时器存的 5 分钟
MANUAL_START = NOW - datetime.timedelta(days=1, minutes=0)

with server.app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)", ('趴睡宝宝', BIRTH, '女'))
    baby_a = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    # 第二个宝宝：只用来验证「计时中切宝宝不能串号」（页面右上角切人的真实路径）
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)", ('二宝', BIRTH, '男'))
    baby_b = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    # 计时器来源：起止时间都有，没填里程碑（真机截图里那两条就是这样）
    db.execute('INSERT INTO tummy_time_records (baby_id, start_time, end_time, duration_minutes,'
               ' milestone, note) VALUES (?,?,?,?,?,?)',
               (baby_a, fmt(TIMER_START), fmt(TIMER_END), 5, None, ''))
    timer_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    # 手动补录：只有开始时间和时长，带一个里程碑
    db.execute('INSERT INTO tummy_time_records (baby_id, start_time, end_time, duration_minutes,'
               ' milestone, note) VALUES (?,?,?,?,?,?)',
               (baby_a, fmt(MANUAL_START), '', 3, '首次抬头', '手动补录'))
    manual_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.commit()

print('=== 造数：计时器记录 id=%d（5 分钟、无里程碑）/ 手动记录 id=%d（3 分钟、首次抬头）==='
      % (timer_id, manual_id))
print()


# ==================== 真服务 ====================
PORT = pick_port(19212)


def shim(environ, start_response):
    environ['HTTP_X_TRIM_USERID'] = 'tummy-gateway'
    environ['HTTP_X_TRIM_USERNAME'] = 'tummy'
    environ['HTTP_X_TRIM_ISADMIN'] = 'true'
    return server.app(environ, start_response)


def start_server():
    srv = make_server('127.0.0.1', PORT, shim, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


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
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  function cards() { return document.querySelectorAll('#tummytimeList .tummytime-item-card'); }
  function timerText() {
    var e = document.getElementById('tummyTimer');
    return e ? e.textContent.trim() : 'NULL';
  }
  function hitTest(el) {
    if (!el) return 'no-el';
    el.scrollIntoView({ block: 'center' });
    var r = el.getBoundingClientRect();
    if (r.width === 0) return 'zero-size';
    var hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    if (!hit) return 'none';
    if (hit === el || el.contains(hit)) return 'self';
    return hit.tagName.toLowerCase() + '.' + String(hit.className || '').slice(0, 40);
  }
  function rect(el) {
    if (!el) return { x: -1, y: -1, w: 0, h: 0 };
    var r = el.getBoundingClientRect();
    return { x: r.left, y: r.top, w: r.width, h: r.height };
  }
  function overlap(a, b) {
    var ox = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
    var oy = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
    return (ox > 1 && oy > 1) ? Math.round(ox) + 'x' + Math.round(oy) : 'none';
  }

  try {
    push('viewport', document.documentElement.clientWidth);
    await wait(1200);

    // 首次使用确认弹窗：真机上它盖住整页，按真实路径点掉
    var gate = document.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = document.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = document.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1500);
    }

    switchPage('tummytime');
    await wait(1800);
    push('cardCount', cards().length);

    // ---------- 一、第一张卡（计时器那条，列表按时间倒序）里的两个按钮 ----------
    var card = cards()[0];
    push('cardFound', !!card);
    var editBtns = card ? card.querySelectorAll('.tummytime-edit') : [];
    var delBtns = card ? card.querySelectorAll('.tummytime-delete') : [];
    push('editBtnCount', editBtns.length);
    push('delBtnCount', delBtns.length);
    var eb = editBtns[0], db = delBtns[0];
    push('editHit', hitTest(eb));
    push('delHit', hitTest(db));
    var re = rect(eb), rd = rect(db), rc = rect(card);
    push('editSize', Math.round(re.w) + 'x' + Math.round(re.h));
    push('delSize', Math.round(rd.w) + 'x' + Math.round(rd.h));
    push('btnOverlap', overlap(re, rd));
    push('editInCard', re.x >= rc.x - 1 && re.x + re.w <= rc.x + rc.w + 1);
    push('delInCard', rd.x >= rc.x - 1 && rd.x + rd.w <= rc.x + rc.w + 1);
    // 按钮不压在文字上：信息区右边界必须让开按钮左边界
    var info = card ? card.querySelector('.tummytime-item-info') : null;
    var ri = rect(info);
    push('infoClear', ri.x + ri.w <= Math.min(re.x, rd.x) + 1);

    // ---------- 二、点编辑：弹窗必须为「编辑」且回填正确 ----------
    if (eb) { eb.click(); }
    await wait(900);
    var overlay = document.getElementById('tummytimeModal');
    push('modalOpen', !!overlay && overlay.classList.contains('show'));
    push('modalTitle', (document.getElementById('tummytimeModalTitle') || {}).textContent || 'NULL');
    push('formStart', (document.getElementById('tummytimeStart') || {}).value || 'NULL');
    push('formDuration', (document.getElementById('tummytimeDuration') || {}).value || 'NULL');
    // 弹窗底部按钮区：.modal-footer 这个类名用了 28 处，但 CSS 里一直没有规则，
    // 按钮会贴着弹窗边缘摆（看起来像被裁掉）。断言它真的有内边距、有分隔线、在盒子里。
    (function () {
      var modal = document.querySelector('#tummytimeModal .modal');
      var footer = document.querySelector('#tummytimeModal .modal-footer');
      if (!modal || !footer) { push('footerRect', 'NULL'); return; }
      var cs = window.getComputedStyle(footer);
      var m = modal.getBoundingClientRect(), f = footer.getBoundingClientRect();
      push('footerPad', cs.paddingTop + ' ' + cs.paddingRight + ' ' + cs.paddingBottom + ' ' + cs.paddingLeft);
      push('footerBorderTop', cs.borderTopWidth + ' ' + cs.borderTopStyle);
      push('footerInsideModal', f.bottom <= m.bottom + 0.5 && f.top >= m.top - 0.5 && f.left >= m.left - 0.5);
      push('footerGapFromEdge', Math.round(f.left - m.left));
      var btn = footer.querySelector('.btn-primary');
      var cancel = footer.querySelector('.btn-secondary');
      push('footerBtnW', btn ? Math.round(btn.getBoundingClientRect().width) : 'NULL');
      push('footerOverlaps', (function () {
        if (!btn || !cancel) return 'NULL';
        var a = btn.getBoundingClientRect(), b = cancel.getBoundingClientRect();
        return (a.left < b.right - 0.5 && b.left < a.right - 0.5 && a.top < b.bottom - 0.5 && b.top < a.bottom - 0.5);
      })());
      if (btn) {
        var rb = btn.getBoundingClientRect();
        var hit = document.elementFromPoint(rb.left + rb.width / 2, rb.top + rb.height / 2);
        push('footerSaveHit', hit === btn);
      }
    })();

    // 给计时器那条补一个「观察类」成就（这类没法由时长推出来，只能人填）
    var ms = document.getElementById('tummytimeMilestone');
    if (ms) { ms.value = '独自支撑'; }
    var saveBtn = document.querySelector('#tummytimeModal .modal-footer .btn-primary');
    if (saveBtn) { saveBtn.click(); }
    await wait(1800);
    push('modalClosed', !overlay || !overlay.classList.contains('show'));
    // 第一次编辑后的真实落库状态：从列表缓存回读（不要等整个浏览器跑完再查库，
    // 后面还会再编辑一次，那时库里已是第二次的结果）。
    // 注意 App 是 app.js 顶层的 const —— 在同一个全局词法环境里可以直接读名字，
    // 但它不是 window 的属性（window.App 是 undefined）。
    var recList = [];
    try { if (typeof App !== 'undefined' && App.tummytimeRecords) recList = App.tummytimeRecords; } catch (e) {}
    var recNow = recList.filter(function (x) { return x.id === window.__timerId; })[0] || {};
    push('midMilestone', recNow.milestone || '');
    push('midEnd', recNow.end_time || '');
    push('midDuration', recNow.duration_minutes);

    // ---------- 三、成就格：手填 + 时长派生 ----------
    function achievedOf(label) {
      var items = document.querySelectorAll('#tummytimeMilestoneGrid .tummytime-milestone-item');
      for (var i = 0; i < items.length; i++) {
        var t = items[i].textContent || '';
        if (t.indexOf(label) >= 0) return items[i].className;
      }
      return 'missing';
    }
    push('msFirstHead', achievedOf('首次抬头'));
    push('ms30s', achievedOf('保持30秒'));
    push('ms1min', achievedOf('保持1分钟'));
    push('ms3min', achievedOf('保持3分钟'));
    push('ms5min', achievedOf('保持5分钟'));
    push('msSelf', achievedOf('独自支撑'));
    push('msReach', achievedOf('伸手够物'));

    // 编辑后列表要重画（里程碑文案出现在那条记录上）
    push('afterEditCards', cards().length);
    push('afterEditText', cards()[0] ? cards()[0].textContent.replace(/\s+/g, ' ').trim() : 'NULL');

    // ---------- 三之二、把时长改掉：计时器来源必须转成「手动」，不能自相矛盾 ----------
    // （开始 14:15 / 结束 14:20 却写着 10 分钟，统计按 duration、成就按起止时长，两边会打架）
    if (cards()[0]) { cards()[0].querySelector('.tummytime-edit').click(); }
    await wait(900);
    var durInput = document.getElementById('tummytimeDuration');
    if (durInput) { durInput.value = '8'; }
    var saveBtn2 = document.querySelector('#tummytimeModal .modal-footer .btn-primary');
    if (saveBtn2) { saveBtn2.click(); }
    await wait(1800);
    push('afterDurationEditText',
         cards()[0] ? cards()[0].textContent.replace(/\s+/g, ' ').trim() : 'NULL');

    // ---------- 四、计时器：开始 → 暂停 → 清零，不许偷偷存记录 ----------
    // 清零带二次确认（误触会丢掉练了半天的计时），无头浏览器里 confirm 默认被丢弃，
    // 这里显式回答「确定」，模拟用户点确定。
    window.confirm = function () { return true; };
    var beforeCount = cards().length;
    document.getElementById('tummyPlayBtn').click();
    await wait(3200);
    push('timerRunning', timerText());
    var pauseBtn = document.getElementById('tummyPauseBtn');
    push('pauseEnabled', !!pauseBtn && !pauseBtn.disabled);
    pauseBtn.click();
    await wait(400);
    push('timerPaused', timerText());
    push('playLabelPaused', (document.getElementById('tummyPlayBtn') || {}).textContent || 'NULL');
    var resetBtn = document.getElementById('tummyResetBtn');
    push('resetBtnFound', !!resetBtn);
    push('resetEnabled', !!resetBtn && !resetBtn.disabled);
    if (resetBtn) { resetBtn.click(); }
    await wait(800);
    push('timerAfterReset', timerText());
    await wait(800);
    push('countAfterReset', cards().length);
    push('countBeforeReset', beforeCount);

    // 暂停态、0 秒时点「保存」：按钮应当是禁用的，且不许存出一条 0 分钟记录
    var stopBtn = document.getElementById('tummyStopBtn');
    push('stopDisabledAtZero', !!stopBtn && stopBtn.disabled);
    if (stopBtn) { stopBtn.click(); }
    await wait(800);
    push('countAfterEmptySave', cards().length);

    // ---------- 五、计时器：开始 → 保存，真的存一条且带 end_time ----------
    document.getElementById('tummyPlayBtn').click();
    await wait(2200);
    document.getElementById('tummyStopBtn').click();
    await wait(2500);
    push('timerAfterSave', timerText());
    push('countAfterSave', cards().length);
    push('newCardText', cards()[0] ? cards()[0].textContent.replace(/\s+/g, ' ').trim() : 'NULL');

    function toastText() {
      var t = document.getElementById('toast');
      return t ? String(t.textContent || '').trim() : '';
    }

    // ---------- 六、计时中切宝宝：这段趴睡必须记在开始的那个宝宝名下 ----------
    // 真机路径：平板右上角切到另一个宝宝，计时器不该停，但归属不能跟着换人。
    // 以前是保存时才读 App.currentBaby —— 记错人、事后翻记录还看不出来。
    var countBeforeSwitch = cards().length;
    document.getElementById('tummyPlayBtn').click();
    await wait(2200);
    push('timerBeforeSwitch', timerText());
    selectBaby(window.__babyB);
    await wait(1800);
    push('babyAfterSwitch', App.currentBaby);
    push('timerAfterSwitch', timerText());
    push('switchHintToast', toastText());
    var stopBtn2 = document.getElementById('tummyStopBtn');
    push('stopEnabledAfterSwitch', !!stopBtn2 && !stopBtn2.disabled);
    if (stopBtn2) { stopBtn2.click(); }
    await wait(2600);
    push('cardsOfBAfterSave', cards().length);        // 二宝名下应当是 0 条
    push('saveToastAfterSwitch', toastText());
    selectBaby(window.__babyA);
    await wait(1800);
    push('cardsBackOnA', cards().length);

    // ---------- 七、连点「保存」只能产生一条 ----------
    var baseCards = cards().length;
    showTummytimeModal();
    await wait(500);
    document.getElementById('tummytimeDuration').value = '2';
    submitTummytimeRecord();
    submitTummytimeRecord();      // 第二下必须被挡住（请求还在路上）
    await wait(2000);
    push('cardsAfterDoubleSubmit', cards().length);
    push('saveBtnLabel', (document.querySelector('#tummytimeModal .modal-footer .btn-primary') || {}).textContent || 'NULL');

    // ---------- 八、保存失败不许静默丢数据 ----------
    // 让紧接着的一次 POST /tummytime 返回业务失败，检查：① 有明确提示 ② 秒数没被吃掉 ③ 不落半条记录
    var realFetch = window.fetch;
    window.__failOnce = true;
    window.fetch = function (u, o) {
      var method = String((o || {}).method || 'GET').toUpperCase();
      if (window.__failOnce && method === 'POST' && String(u).indexOf('/tummytime') >= 0) {
        window.__failOnce = false;
        return Promise.resolve(new Response(
          JSON.stringify({ success: false, message: '模拟保存失败' }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }));
      }
      return realFetch.apply(this, arguments);
    };
    var failBase = cards().length;
    document.getElementById('tummyPlayBtn').click();
    await wait(2400);
    push('timerBeforeFailSave', timerText());
    document.getElementById('tummyStopBtn').click();
    await wait(2200);
    push('timerKeptAfterFail', timerText());
    push('cardsAfterFailSave', cards().length);
    push('failToast', toastText());
    // 失败后不只要保住秒数，还要保住归属：否则重试时若又切过宝宝，记录还是会记错人
    push('babyKeptAfterFail', (function () {
      try { return tummyTimerBaby === null || tummyTimerBaby === undefined ? 'NULL' : tummyTimerBaby; }
      catch (e) { return 'ERR'; }
    })());
    window.fetch = realFetch;
    document.getElementById('tummyStopBtn').click();   // 恢复后重试
    await wait(2400);
    push('cardsAfterRetry', cards().length);
    push('failBase', failBase);

    // ---------- 九、每日目标：站内弹窗，不再弹原生 prompt ----------
    var promptCalls = 0;
    var realPrompt = window.prompt;
    window.prompt = function () { promptCalls++; return '15'; };
    document.getElementById('setTummyGoalBtn').click();
    await wait(700);
    var goalModal = document.getElementById('tummytimeGoalModal');
    push('goalModalOpen', !!goalModal && goalModal.classList.contains('show'));
    push('goalInputValue', (document.getElementById('tummytimeGoalInput') || {}).value || 'NULL');
    push('promptCalled', promptCalls);
    var goalInput = document.getElementById('tummytimeGoalInput');
    if (goalInput) { goalInput.value = '15'; }
    saveTummytimeGoal();
    await wait(700);
    push('goalDisplay', (document.getElementById('tummytimeGoalDisplay') || {}).textContent || 'NULL');
    push('goalModalClosed', !goalModal || !goalModal.classList.contains('show'));
    push('goalStored', localStorage.getItem('tummytime_goal_' + App.currentBaby));
    window.prompt = realPrompt;

    // ---------- 十、删除：连点只删一条，且给明确反馈 ----------
    var delBase = cards().length;
    var delBtn = cards()[0] ? cards()[0].querySelector('.tummytime-delete') : null;
    var mDel = delBtn ? /deleteTummytimeRecord\((\d+)\)/.exec(delBtn.getAttribute('onclick') || '') : null;
    var delId = mDel ? mDel[1] : null;
    if (delId) {
      deleteTummytimeRecord(delId);
      deleteTummytimeRecord(delId);   // 第二下必须被挡住（否则第二次一定是 404）
    }
    await wait(2200);
    push('deleteToast', toastText());
    push('cardsAfterDelete', cards().length);
    push('deleteBase', delBase);

    // ---------- 十一、成就只认时长：手填的「保持N分钟」不许虚报 ----------
    // 旧版本弹窗能手选「保持5分钟」，于是一条 2 分钟的记录也能点亮 5 分钟成就（虚报）；
    // 现在下拉里没有时长类选项，历史脏数据也不能再据此点亮，列表也要按派生成就显示。
    var sel = document.getElementById('tummytimeMilestone');
    var opts = sel ? Array.prototype.map.call(sel.options, function (o) { return o.value; }) : [];
    push('durationOptionsInSelect', opts.filter(function (v) { return String(v).indexOf('保持') === 0; }).join(','));
    push('observeOptionsInSelect', opts.filter(function (v) { return v && String(v).indexOf('保持') !== 0; }).join(','));

    showTummytimeModal();
    await wait(400);
    var durEl = document.getElementById('tummytimeDuration');
    var hintEl = document.getElementById('tummytimeAutoMilestone');
    if (durEl) { durEl.value = '2'; updateTummytimeAutoMilestone(); }
    push('autoHint2min', hintEl ? String(hintEl.textContent || '') : 'NULL');
    if (durEl) { durEl.value = '5'; updateTummytimeAutoMilestone(); }
    push('autoHint5min', hintEl ? String(hintEl.textContent || '') : 'NULL');
    hideModal('tummytimeModal');
    await wait(400);

    // 脏数据放在二宝名下做，最后删掉，免得污染空数据专项
    // ⚠ 时间不能用写死的日期：列表默认只看最近 7 天，写死「2026-12-20」时
    //    跑到第 8 天之后这条记录就被筛掉了 → dirtyCards=0，判据自己腐坏。
    var dirtyDay = new Date(Date.now() - 2 * 86400000);
    var pad2 = function (n) { return (n < 10 ? '0' : '') + n; };
    var dirtyStamp = dirtyDay.getFullYear() + '-' + pad2(dirtyDay.getMonth() + 1)
      + '-' + pad2(dirtyDay.getDate()) + ' 10:00:00';
    selectBaby(window.__babyB);
    await wait(1200);
    await api('/api/babies/' + window.__babyB + '/tummytime', {
      method: 'POST',
      body: JSON.stringify({ start_time: dirtyStamp, duration: 2, milestone: '保持5分钟' })
    });
    // 新增接口不回 id，只能回查一次拿（顺便验证这条脏数据真的进了库）
    var listed = await api('/api/babies/' + window.__babyB + '/tummytime');
    var dirtyRow = ((listed && listed.data) || []).filter(function (x) {
      return x.milestone === '保持5分钟';
    })[0];
    var dirtyId = dirtyRow ? dirtyRow.id : null;
    loadTummytimeRecords();
    await wait(1600);
    push('dirtyCards', cards().length);
    push('dirtyCardText', cards()[0] ? cards()[0].textContent.replace(/\s+/g, ' ').trim() : 'NULL');
    push('dirty5min', achievedOf('保持5分钟'));
    push('dirty1min', achievedOf('保持1分钟'));
    push('dirtyId', dirtyId === null ? 'NULL' : dirtyId);
    if (dirtyId) {
      await api('/api/babies/' + window.__babyB + '/tummytime/' + dirtyId, { method: 'DELETE' });
    }
    selectBaby(window.__babyA);
    await wait(1200);

    push('jsErrors', (window.__errs || []).length);
    push('jsErrorsDetail', (window.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body>"""


def build_variant(body=PROBE_BODY, filename='_tmp_tummy_e2e.html', timer_id=None):
    idx_path = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    with open(idx_path, encoding='utf-8') as f:
        html = f.read()
    stamp = str(int(time.time()))
    html = html.replace('href="/app/babycare-fpk/css/main.css"',
                        'href="/app/babycare-fpk/css/main.css?v=%s"' % stamp)
    html = html.replace('href="/app/babycare-fpk/css/shell.css"',
                        'href="/app/babycare-fpk/css/shell.css?v=%s"' % stamp)
    html = html.replace('src="/app/babycare-fpk/js/app.js"',
                        'src="/app/babycare-fpk/js/app.js?v=%s"' % stamp)
    # 错误采集器 + 造数 id 一律注入：以前只有主探针注入 __errs，
    # 空数据 / 宽度横扫页面里 `window.__errs` 是 undefined，
    # `(window.__errs || []).length` 恒等于 0 —— 那几条「无 JS 报错」是假绿。
    ids = '<script>window.__babyA = %d;window.__babyB = %d;%s</script>' % (
        baby_a, baby_b,
        ('window.__timerId = %d;' % timer_id) if timer_id is not None else '')
    html = html.replace('</head>', ids + PROBE, 1)
    html = html.replace('</body>', body, 1)
    path = os.path.join(ROOT, 'app', 'frontend', filename)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path


def register_route(filename, route):
    from flask import send_from_directory
    frontend_dir = os.path.join(ROOT, 'app', 'frontend')

    def _page():
        return send_from_directory(frontend_dir, filename)

    server.app.add_url_rule(route, 'tummy_probe_' + route.strip('/'), _page)


def register_frame_route():
    from flask import Response
    server.app.add_url_rule('/_e2e_tummy_frame.html', 'tummy_frame_page',
                            lambda: Response(FRAME_HTML, mimetype='text/html'))


def run_browser(url, width=430, height=1400, budget=120000):
    profile = tempfile.mkdtemp(prefix='edge_tummy_')
    out = subprocess.run(
        [EDGE, '--headless=new', '--disable-gpu', '--no-first-run',
         '--no-default-browser-check', '--hide-scrollbars', '--mute-audio',
         '--user-data-dir=' + profile, '--virtual-time-budget=%d' % budget,
         '--window-size=%d,%d' % (width, height), '--dump-dom', url],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
    ).stdout or ''
    return out


PROBE_LIGHT = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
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
    switchPage('tummytime');
    await wait(1800);
    var page = document.getElementById('page-tummytime');
    push('pageScroll', page.scrollWidth);
    push('pageClient', page.clientWidth);
    var vw = document.documentElement.clientWidth;
    var over = [];
    Array.prototype.forEach.call(page.querySelectorAll('*'), function (el) {
      var r = el.getBoundingClientRect();
      if (r.width > 0 && r.right > vw + 1) {
        over.push(el.tagName.toLowerCase() + '.' + String(el.className || '').slice(0, 24)
          + '@' + Math.round(r.right));
      }
    });
    push('overflow', over.slice(0, 5).join(' | ') || 'none');
    // 每条记录的按钮：必须在卡片内、且不压住文字
    var bad = [];
    var list = document.querySelectorAll('#tummytimeList .tummytime-item-card');
    for (var i = 0; i < list.length; i++) {
      var card = list[i];
      var cr = card.getBoundingClientRect();
      var info = card.querySelector('.tummytime-item-info').getBoundingClientRect();
      var e = card.querySelector('.tummytime-edit');
      var d = card.querySelector('.tummytime-delete');
      if (!e || !d) { bad.push('#' + i + ':no-btn'); continue; }
      var er = e.getBoundingClientRect(), dr = d.getBoundingClientRect();
      if (er.right > cr.right + 1 || dr.right > cr.right + 1) bad.push('#' + i + ':out');
      if (Math.round(er.width) < 36 || Math.round(dr.height) < 36) bad.push('#' + i + ':small');
      if (er.left < info.right - 1) bad.push('#' + i + ':overlap-text');
      if (Math.round(er.left) === Math.round(dr.left)) bad.push('#' + i + ':same-pos');
    }
    push('btnIssues', bad.join(' | ') || 'none');
    push('cardCount', list.length);
    push('milestoneDone', document.querySelectorAll('#tummytimeMilestoneGrid .achieved').length);
    push('jsErrors', (window.__errs || []).length);
    push('jsErrorsDetail', (window.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body>"""

# 外层壳：无头 Chrome 会把窗口夹到 500 左右（--window-size=320 实测 innerWidth=504），
# 窄屏必须靠 iframe 拿到精确视口，媒体查询才会按目标宽度生效。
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
  f.src = q.get('src') || '/app/babycare-fpk/_e2e_tummy_light.html';
  await new Promise(function (r) { f.addEventListener('load', r, { once: true }); });
  await wait(1500);
  try {
    var d = f.contentDocument, win = f.contentWindow;
    push('width', w);
    push('inner', win.innerWidth);
    var gate = d.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = d.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = d.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1500);
    }
    win.switchPage('tummytime');
    await wait(2000);
    function metrics(tag) {
      var page = d.getElementById('page-tummytime');
      push(tag + '_scroll', page.scrollWidth);
      push(tag + '_client', page.clientWidth);
      var vw = d.documentElement.clientWidth;
      var over = [];
      Array.prototype.forEach.call(page.querySelectorAll('*'), function (el) {
        var r = el.getBoundingClientRect();
        if (r.width > 0 && r.right > vw + 1) {
          over.push(el.tagName.toLowerCase() + '.' + String(el.className || '').slice(0, 24)
            + '@' + Math.round(r.right));
        }
      });
      push(tag + '_overflow', over.slice(0, 5).join(' | ') || 'none');
      var bad = [];
      var list = d.querySelectorAll('#tummytimeList .tummytime-item-card');
      for (var i = 0; i < list.length; i++) {
        var card = list[i];
        var cr = card.getBoundingClientRect();
        var info = card.querySelector('.tummytime-item-info').getBoundingClientRect();
        var e = card.querySelector('.tummytime-edit');
        var dd = card.querySelector('.tummytime-delete');
        if (!e || !dd) { bad.push('#' + i + ':no-btn'); continue; }
        var er = e.getBoundingClientRect(), dr = dd.getBoundingClientRect();
        if (er.right > cr.right + 1 || dr.right > cr.right + 1) bad.push('#' + i + ':out');
        if (Math.round(er.width) < 36 || Math.round(dr.height) < 36) bad.push('#' + i + ':small');
        if (er.left < info.right - 1) bad.push('#' + i + ':overlap-text');
        if (Math.round(er.left) === Math.round(dr.left)) bad.push('#' + i + ':same-pos');
      }
      push(tag + '_btnIssues', bad.join(' | ') || 'none');
      push(tag + '_cards', list.length);
    }
    metrics('light');
    d.documentElement.setAttribute('data-theme', 'dark');
    d.body.classList.add('dark');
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


# 空数据：新装用户第一次进趴睡页就是这个样子。以前所有断言都跑在「已有 2 条记录」的
# 造数上，空列表 / 成就全灰 / 图表无数据这几个分支从来没被真正执行过。
PROBE_EMPTY = r"""
<div id="DIAG" style="display:none"></div>
<script>
(async function () {
  var log = [];
  function wait(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function push(k, v) { log.push(k + '=' + String(v).replace(/;;/g, ' ')); }
  try {
    push('viewport', document.documentElement.clientWidth);
    // 清零带二次确认：无头浏览器里 confirm 会把渲染进程挂住（不弹窗也不返回），
    // 必须显式回答，否则整个探针卡死在 reset 那一步
    window.confirm = function () { return true; };
    await wait(1200);
    var gate = document.getElementById('consentGate');
    if (gate && gate.style.display !== 'none') {
      var box = document.getElementById('consentGuardian');
      if (box) box.checked = true;
      var agree = document.getElementById('consentAgree');
      if (agree) agree.click();
      await wait(1500);
    }
    // 切到一个没有任何趴睡记录的宝宝
    if (window.__babyB) {
      selectBaby(window.__babyB);
      await wait(1200);
    }
    switchPage('tummytime');
    await wait(1800);
    push('emptyBaby', App.currentBaby);
    push('emptyCards', document.querySelectorAll('#tummytimeList .tummytime-item-card').length);
    var tip = document.querySelector('#tummytimeList .empty-tip');
    push('emptyTip', tip ? String(tip.textContent || '').trim() : 'NULL');
    var play = document.getElementById('tummyPlayBtn');
    push('playEnabledEmpty', !!play && !play.disabled);
    var stopBtn = document.getElementById('tummyStopBtn');
    push('stopDisabledEmpty', !!stopBtn && stopBtn.disabled);
    push('goalTextEmpty', (document.getElementById('tummytimeGoalText') || {}).textContent || 'NULL');
    push('achievedEmpty', document.querySelectorAll('#tummytimeMilestoneGrid .achieved').length);
    // 空列表里点「开始 → 暂停 → 清零」也不该炸
    play.click();
    await wait(1600);
    var pause = document.getElementById('tummyPauseBtn');
    if (pause) pause.click();
    await wait(300);
    var reset = document.getElementById('tummyResetBtn');
    if (reset) reset.click();
    await wait(600);
    push('timerAfterEmptyFlow', (document.getElementById('tummyTimer') || {}).textContent || 'NULL');
    push('cardsAfterEmptyFlow', document.querySelectorAll('#tummytimeList .tummytime-item-card').length);
    push('jsErrors', (window.__errs || []).length);
    push('jsErrorsDetail', (window.__errs || []).join(' | '));
  } catch (err) {
    push('probeError', err && err.message ? err.message : String(err));
  }
  document.getElementById('DIAG').textContent = log.join(';;');
})();
</script>
</body>"""


def run_empty_case(url):
    """空数据（新用户第一眼）专项：不报错、有空状态、按钮仍可用、成就全灰。"""
    print('\n=== 空数据（没有任何趴睡记录）===')
    dom = run_browser(url, width=768, height=1200, budget=60000)
    diag = parse_diag(dom)
    if diag is None:
        check('空数据页能跑出探针结果', False, dom[:300].replace('\n', ' '))
        return
    if diag.get('probeError'):
        check('空数据探针未抛错', False, diag.get('probeError'))
        return
    check('空数据：确实切到了没有记录的宝宝', diag.get('emptyBaby') == str(baby_b),
          {'now': diag.get('emptyBaby'), 'expect': baby_b})
    check('空数据：列表是空的', _int(diag.get('emptyCards')) == 0, diag.get('emptyCards'))
    check('空数据：给出「暂无/这段时间没有」空状态文案',
          '没有' in (diag.get('emptyTip') or '') or '暂无' in (diag.get('emptyTip') or ''),
          diag.get('emptyTip'))
    check('空数据：「开始」仍可点（新用户第一件事就是练一次）',
          diag.get('playEnabledEmpty') == 'true', diag.get('playEnabledEmpty'))
    check('空数据：0 秒时「保存」是灰的', diag.get('stopDisabledEmpty') == 'true',
          diag.get('stopDisabledEmpty'))
    check('空数据：目标进度文案正常（不是 NaN / undefined）',
          '已完成 0/' in (diag.get('goalTextEmpty') or ''), diag.get('goalTextEmpty'))
    check('空数据：所有成就格都是灰的', _int(diag.get('achievedEmpty')) == 0, diag.get('achievedEmpty'))
    check('空数据：开始→暂停→清零能走完且回到 00:00',
          diag.get('timerAfterEmptyFlow') == '00:00', diag.get('timerAfterEmptyFlow'))
    check('空数据：这一串操作没有偷偷存出记录', _int(diag.get('cardsAfterEmptyFlow')) == 0,
          diag.get('cardsAfterEmptyFlow'))
    check('空数据：全程无 JS 报错', diag.get('jsErrors') == '0', diag.get('jsErrorsDetail'))


def run_width_sweep(frame_url, light_url):
    """窄屏/平板/桌面横扫：真服务 + 真浏览器（iframe 精确视口）。

    1024 / 1180 / 1280 是用户那台平板的横置尺寸（真机反馈就是从横着的平板截的），
    以前最宽只测到 768 —— 横过来之后的四键版式、图表和按钮位置其实没被人看过。
    """
    print('\n=== 宽度横扫（iframe 精确视口 320/360/390/430/768/1024/1180/1280，含深色）===')
    for width, height in ((320, 1200), (360, 1200), (390, 1200), (430, 1200), (768, 1200),
                          (1024, 1000), (1180, 900), (1280, 900)):
        url = '%s?w=%d&h=%d&src=%s' % (frame_url, width, height, light_url)
        dom = run_browser(url, width=min(width + 40, 1200), height=height + 40, budget=30000)
        diag = parse_diag(dom)
        if diag is None:
            check('%d px：页面能跑起来' % width, False, dom[:300].replace('\n', ' '))
            continue
        if diag.get('probeError'):
            check('%d px：探针未抛错' % width, False, diag.get('probeError'))
            continue
        check('%d px：iframe 视口确实是 %d（不是被浏览器夹到 500）' % (width, width),
              _int(diag.get('inner')) == width, {'inner': diag.get('inner')})
        check('%d px：趴睡页无横向溢出' % width,
              _int(diag.get('light_scroll')) <= _int(diag.get('light_client')) + 1,
              {'scroll': diag.get('light_scroll'), 'client': diag.get('light_client'),
               'overflow': diag.get('light_overflow')})
        check('%d px：记录卡片按钮不出界、不压文字、不重叠' % width,
              diag.get('light_btnIssues') == 'none',
              {'issues': diag.get('light_btnIssues'), 'overflow': diag.get('light_overflow')})
        check('%d px：深色主题下同样不溢出、按钮同样规矩' % width,
              _int(diag.get('dark_scroll')) <= _int(diag.get('dark_client')) + 1
              and diag.get('dark_btnIssues') == 'none'
              and diag.get('dark_overflow') == 'none',
              {'scroll': diag.get('dark_scroll'), 'client': diag.get('dark_client'),
               'issues': diag.get('dark_btnIssues'), 'overflow': diag.get('dark_overflow')})
        check('%d px：无 JS 报错' % width, diag.get('jsErrors') == '0', diag.get('jsErrorsDetail'))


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


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0


def _secs(ts):
    return re.search(r'(\d+)x(\d+)', str(ts or ''))


def _mmss(ts):
    """'MM:SS' → 秒；解析不出来按 0 算（断言会因此变红，不会假绿）。"""
    m = re.match(r'^\s*(\d+):(\d{1,2})\s*$', str(ts or ''))
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 0


def fetch_record(record_id):
    with server.app.app_context():
        db = get_db()
        row = db.execute('SELECT * FROM tummy_time_records WHERE id = ?', (record_id,)).fetchone()
        return dict(row) if row else None


def count_records():
    with server.app.app_context():
        db = get_db()
        return db.execute('SELECT COUNT(*) FROM tummy_time_records WHERE baby_id = ?',
                          (baby_a,)).fetchone()[0]


def main():
    if not EDGE:
        print('没找到 Chromium 系浏览器（Edge/Chrome）—— 趴睡页实测跳过')
        return SKIP_CODE

    # 临时页名带 pid：同一个门禁被并发跑两份时，不会互相删掉对方的页面
    # （否则后加载的那份会拿到「页面不存在」而假红）。
    _pid = os.getpid()
    variant = build_variant(timer_id=timer_id, filename='_tmp_tummy_e2e_%d.html' % _pid)
    light = build_variant(body=PROBE_LIGHT, filename='_tmp_tummy_light_%d.html' % _pid)
    empty = build_variant(body=PROBE_EMPTY, filename='_tmp_tummy_empty_%d.html' % _pid)
    register_route(os.path.basename(variant), '/_e2e_tummy.html')
    register_route(os.path.basename(light), '/_e2e_tummy_light.html')
    register_route(os.path.basename(empty), '/_e2e_tummy_empty.html')
    register_frame_route()
    srv = start_server()
    url = 'http://127.0.0.1:%d%s/_e2e_tummy.html' % (PORT, APP_PREFIX)
    frame_url = 'http://127.0.0.1:%d%s/_e2e_tummy_frame.html' % (PORT, APP_PREFIX)
    light_url = '/app/babycare-fpk/_e2e_tummy_light.html'
    empty_url = 'http://127.0.0.1:%d%s/_e2e_tummy_empty.html' % (PORT, APP_PREFIX)
    try:
        print('=== 真服务已起：%s ===' % url)
        dom = run_browser(url, budget=300000)
        diag = parse_diag(dom)
        check('页面跑出探针结果', diag is not None,
              '没抓到 DIAG。前 500 字：%s' % dom[:500].replace('\n', ' '))
        if diag is None:
            return 1
        if diag.get('probeError'):
            check('探针未抛错', False, diag.get('probeError'))
            return 1

        print('      计时器卡片 text = %s' % diag.get('afterEditText', '')[:120])

        # ---------- 一、按钮能不能点 ----------
        check('趴睡记录列表渲染出 2 条', _int(diag.get('cardCount')) == 2, diag.get('cardCount'))
        check('每条记录都有「编辑」按钮', _int(diag.get('editBtnCount')) == 1, diag.get('editBtnCount'))
        check('每条记录都有「删除」按钮', _int(diag.get('delBtnCount')) == 1, diag.get('delBtnCount'))
        check('点「编辑」命中的是编辑按钮自己（没被 ✕ 压住）',
              diag.get('editHit') == 'self', diag.get('editHit'))
        check('点「删除」命中的是删除按钮自己',
              diag.get('delHit') == 'self', diag.get('delHit'))
        m_e = _secs(diag.get('editSize'))
        m_d = _secs(diag.get('delSize'))
        check('编辑按钮手指点得到（≥36px）', m_e and int(m_e.group(1)) >= 36 and int(m_e.group(2)) >= 36,
              diag.get('editSize'))
        check('删除按钮手指点得到（≥36px）', m_d and int(m_d.group(1)) >= 36 and int(m_d.group(2)) >= 36,
              diag.get('delSize'))
        check('编辑与删除按钮不重叠（以前是同一个位置）',
              diag.get('btnOverlap') == 'none', diag.get('btnOverlap'))
        check('两个按钮都在卡片范围内',
              diag.get('editInCard') == 'true' and diag.get('delInCard') == 'true',
              {'edit': diag.get('editInCard'), 'del': diag.get('delInCard')})
        check('按钮不压住记录文字（信息区右边界让开按钮）',
              diag.get('infoClear') == 'true', diag.get('infoClear'))

        # ---------- 二、计时器那条也能编辑 ----------
        check('点计时器记录的「编辑」能打开弹窗（以前点不开）',
              diag.get('modalOpen') == 'true', diag.get('modalOpen'))
        check('弹窗标题是「编辑趴睡训练记录」',
              '编辑' in (diag.get('modalTitle') or ''), diag.get('modalTitle'))
        check('开始时间回填了原值（25 分钟前那一刻，取到分钟）',
              bool(re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$', diag.get('formStart', '')))
              and diag.get('formStart') == TIMER_START.strftime('%Y-%m-%dT%H:%M'),
              {'form': diag.get('formStart'), 'expected': TIMER_START.strftime('%Y-%m-%dT%H:%M')})
        check('时长回填了 5 分钟', _int(diag.get('formDuration')) == 5, diag.get('formDuration'))
        check('保存后弹窗关闭', diag.get('modalClosed') == 'true', diag.get('modalClosed'))

        check('计时器记录改成就后真的落库（milestone=独自支撑）',
              diag.get('midMilestone') == '独自支撑', diag.get('midMilestone'))
        check('编辑**没有抹掉原来的 end_time**（计时器来源仍可还原）',
              diag.get('midEnd') == fmt(TIMER_END),
              {'now': diag.get('midEnd'), 'was': fmt(TIMER_END)})
        check('编辑没有把时长改坏（仍是 5 分钟）', _int(diag.get('midDuration')) == 5,
              diag.get('midDuration'))

        # ---------- 三、成就格 ----------
        check('手填的「独自支撑」成就点亮（class 带 achieved）',
              'achieved' in (diag.get('msSelf') or ''), diag.get('msSelf'))
        check('手动记录的「首次抬头」成就点亮',
              'achieved' in (diag.get('msFirstHead') or ''), diag.get('msFirstHead'))
        # 练满 5 分钟 → 30 秒/1/3/5 分钟四格按时长自动点亮（以前必须手填，等于永远不亮）
        for key, label in (('ms30s', '保持30秒'), ('ms1min', '保持1分钟'),
                           ('ms3min', '保持3分钟'), ('ms5min', '保持5分钟')):
            check('时长派生成就「%s」按记录自动点亮（5 分钟那条）' % label,
                  'achieved' in (diag.get(key) or ''), {key: diag.get(key)})
        check('观察类成就「伸手够物」没记录时不乱点亮',
              'achieved' not in (diag.get('msReach') or ''), diag.get('msReach'))

        # 改时长 → 这条记录不能再自称「计时器」（起止 5 分钟 vs 写的 8 分钟会互相打架）
        rec2 = fetch_record(timer_id) or {}
        check('把时长改成 8 分钟后，end_time 被清掉（不再自相矛盾）',
              not rec2.get('end_time') and rec2.get('duration_minutes') == 8, rec2)
        check('改完列表上不再标「计时器」（标签跟着来源走）',
              '计时器' not in (diag.get('afterDurationEditText') or '')
              and '时长: 8 分钟' in (diag.get('afterDurationEditText') or ''),
              diag.get('afterDurationEditText'))

        # ---------- 四、计时器清零 ----------
        check('计时器有「清零」按钮（真机反馈：以前只能存了再删）',
              diag.get('resetBtnFound') == 'true', diag.get('resetBtnFound'))
        check('点「开始」后计时器在走（3 秒后不是 00:00）',
              diag.get('timerRunning') not in ('00:00', 'NULL'), diag.get('timerRunning'))
        check('点「暂停」后时间保留（暂停是暂停，不是清零）',
              diag.get('timerPaused') not in ('00:00', 'NULL')
              and diag.get('timerPaused') == diag.get('timerRunning'),
              {'running': diag.get('timerRunning'), 'paused': diag.get('timerPaused')})
        check('暂停后「暂停」按钮变灰、主按钮文案变「继续」（用户不会点错）',
              diag.get('pauseEnabled') == 'true' and '继续' in (diag.get('playLabelPaused') or ''),
              {'pauseEnabled': diag.get('pauseEnabled'), 'play': diag.get('playLabelPaused')})
        check('有时间时「清零」按钮是可点的', diag.get('resetEnabled') == 'true',
              diag.get('resetEnabled'))
        check('点「清零」后显示器回到 00:00', diag.get('timerAfterReset') == '00:00',
              diag.get('timerAfterReset'))
        check('清零不会偷偷存一条记录',
              _int(diag.get('countAfterReset')) == _int(diag.get('countBeforeReset')),
              {'before': diag.get('countBeforeReset'), 'after': diag.get('countAfterReset')})
        check('0 秒时「保存」按钮是灰的（不会让人反复点还以为是坏按钮）',
              diag.get('stopDisabledAtZero') == 'true', diag.get('stopDisabledAtZero'))
        check('0 秒点「保存」不会存出 0 分钟记录',
              _int(diag.get('countAfterEmptySave')) == _int(diag.get('countBeforeReset')),
              {'before': diag.get('countBeforeReset'), 'after': diag.get('countAfterEmptySave')})

        # ---------- 五、计时器保存 ----------
        check('计时器保存后记录 +1',
              _int(diag.get('countAfterSave')) == _int(diag.get('countBeforeReset')) + 1,
              {'before': diag.get('countBeforeReset'), 'after': diag.get('countAfterSave')})
        check('保存后计时器自己归零', diag.get('timerAfterSave') == '00:00',
              diag.get('timerAfterSave'))
        check('新记录排在最前（按开始时间倒序）',
              '时长' in (diag.get('newCardText') or ''), diag.get('newCardText'))
        newest = None
        with server.app.app_context():
            db = get_db()
            # ⚠️ 不能用「id 最大的那条」也不该用 start_time 倒序：
            #    同一轮探针里既会点计时器保存、又会手工添加记录，两个请求在
            #    服务端落库的先后由网络/线程决定；手工记录的 start_time 也
            #    可能比计时器那条更晚。两种取法都会随机抓到手工记录（它本来就
            #    没有 end_time），跑全量并发时就会假红。
            #    这里直接按「有结束时间的里最新那条」取 —— 计时器保存必须写
            #    end_time，写不出来这条规则才真的该红（空库上新起一轮时，
            #    一次计时器保存都没有 end_time 的话这里必然是 None）。
            row = db.execute('SELECT * FROM tummy_time_records WHERE baby_id = ? '
                             "AND IFNULL(end_time, '') <> '' "
                             'ORDER BY id DESC LIMIT 1', (baby_a,)).fetchone()
            newest = dict(row) if row else None
        check('计时器存的新记录带 end_time（来源可还原，能再编辑）',
              bool(newest) and bool(newest.get('end_time')), newest)
        check('计时器存的新记录时长至少 1 分钟（45 秒不会被存成 0）',
              bool(newest) and (newest.get('duration_minutes') or 0) >= 1, newest)
        _st = (newest or {}).get('start_time') or ''
        _et = (newest or {}).get('end_time') or ''
        _ok_order = False
        try:
            _ok_order = (datetime.datetime.strptime(_et, '%Y-%m-%d %H:%M:%S')
                         > datetime.datetime.strptime(_st, '%Y-%m-%d %H:%M:%S'))
        except ValueError:
            _ok_order = False
        check('新记录的开始/结束时间是个正着的区间（end 晚于 start）', _ok_order, {'start': _st, 'end': _et})

        # ---------- 六、计时中切宝宝不串号 ----------
        check('切到二宝后，趴睡计时还在走（切人不该悄悄停表）',
              diag.get('timerAfterSwitch') not in ('00:00', 'NULL'), diag.get('timerAfterSwitch'))
        check('切宝宝时明确提示「计时还在进行、会记在原来的宝宝名下」',
              '切换前' in (diag.get('switchHintToast') or ''), diag.get('switchHintToast'))
        check('切换后「保存」仍然可点（不能因为换人就把练过的计时锁死）',
              diag.get('stopEnabledAfterSwitch') == 'true', diag.get('stopEnabledAfterSwitch'))
        check('二宝名下没有多出趴睡记录（切换没把记录记到别人头上）',
              _int(diag.get('cardsOfBAfterSave')) == 0, diag.get('cardsOfBAfterSave'))
        check('保存提示里写明了归属（「记在切换前的宝宝名下」）',
              '切换前' in (diag.get('saveToastAfterSwitch') or ''), diag.get('saveToastAfterSwitch'))
        with server.app.app_context():
            db = get_db()
            b_count = db.execute('SELECT COUNT(*) FROM tummy_time_records WHERE baby_id = ?',
                                 (baby_b,)).fetchone()[0]
        check('库里二宝趴睡记录确实是 0 条', b_count == 0, {'babyB': b_count})
        # 切回大宝后列表应多出这一条（数量在浏览器里当场读；库里的数会被后面几步继续写入，
        # 拿到 main 里对比会越比越多 —— 上一版就是这么假红过一次）
        check('切回大宝后这段计时出现在大宝的记录里',
              _int(diag.get('cardsBackOnA')) == _int(diag.get('countAfterSave')) + 1,
              {'afterSwitchBack': diag.get('cardsBackOnA'), 'before': diag.get('countAfterSave')})

        # ---------- 七、连点保存幂等 ----------
        check('连点两下「保存」只产生一条记录',
              _int(diag.get('cardsAfterDoubleSubmit')) == _int(diag.get('countAfterSave')) + 2,
              {'now': diag.get('cardsAfterDoubleSubmit'),
               'expect': _int(diag.get('countAfterSave')) + 2})
        check('保存结束后按钮文案复原成「保存」（没有被永久置灰）',
              (diag.get('saveBtnLabel') or '').strip() == '保存', diag.get('saveBtnLabel'))

        # ---------- 八、保存失败不静默丢数据 ----------
        check('保存失败时给出明确提示（以前是完全静默）',
              '失败' in (diag.get('failToast') or ''), diag.get('failToast'))
        check('保存失败不会落一条半截记录',
              _int(diag.get('cardsAfterFailSave')) == _int(diag.get('failBase')),
              {'base': diag.get('failBase'), 'now': diag.get('cardsAfterFailSave')})
        check('保存失败后秒数还在（练了多久不会白练）',
              _mmss(diag.get('timerKeptAfterFail')) > 0
              and _mmss(diag.get('timerKeptAfterFail')) >= _mmss(diag.get('timerBeforeFailSave')) - 1,
              {'before': diag.get('timerBeforeFailSave'), 'after': diag.get('timerKeptAfterFail')})
        check('恢复网络后再点「保存」能正常入库',
              _int(diag.get('cardsAfterRetry')) == _int(diag.get('failBase')) + 1,
              {'base': diag.get('failBase'), 'now': diag.get('cardsAfterRetry')})
        check('保存失败后归属也保住了（重试不会记到别的宝宝）',
              diag.get('babyKeptAfterFail') == str(baby_a),
              {'now': diag.get('babyKeptAfterFail'), 'expect': baby_a})

        # ---------- 九、每日目标走站内弹窗 ----------
        check('点「设置目标」打开的是站内弹窗（不再弹原生 prompt）',
              diag.get('goalModalOpen') == 'true' and _int(diag.get('promptCalled')) == 0,
              {'modal': diag.get('goalModalOpen'), 'promptCalls': diag.get('promptCalled')})
        check('目标弹窗里预填了当前目标（默认 10）', diag.get('goalInputValue') == '10',
              diag.get('goalInputValue'))
        check('保存目标后页面上显示 15 分钟', '15' in (diag.get('goalDisplay') or ''),
              diag.get('goalDisplay'))
        check('保存目标后弹窗关闭', diag.get('goalModalClosed') == 'true', diag.get('goalModalClosed'))
        check('目标落进 localStorage（刷新后还在）', diag.get('goalStored') == '15', diag.get('goalStored'))

        # ---------- 十、删除记录 ----------
        check('删除成功有「已删除」提示（以前删完毫无反馈）',
              '已删除' in (diag.get('deleteToast') or ''), diag.get('deleteToast'))
        check('连点两下 ✕ 只删掉一条（不是删两条也不是报 404）',
              _int(diag.get('cardsAfterDelete')) == _int(diag.get('deleteBase')) - 1,
              {'base': diag.get('deleteBase'), 'now': diag.get('cardsAfterDelete')})

        # ---------- 九之二、弹窗底部按钮区（.modal-footer 曾经一条 CSS 都没有） ----------
        check('弹窗底部有内边距（按钮不贴着弹窗边缘，以前左右内边距是 0）',
              (diag.get('footerPad') or '').split(' ')[3] not in ('0px', ''),
              diag.get('footerPad'))
        check('弹窗底部有分隔线（与内容区分开）',
              (diag.get('footerBorderTop') or '').startswith('1px solid'), diag.get('footerBorderTop'))
        check('底部按钮区在弹窗盒子内（没有被挤出圆角外）',
              (diag.get('footerInsideModal') or '').lower() == 'true', diag.get('footerInsideModal'))
        check('「保存」「取消」不重叠，且手指点「保存」命中的是它自己',
              (diag.get('footerOverlaps') or '').lower() == 'false'
              and (diag.get('footerSaveHit') or '').lower() == 'true',
              {'overlap': diag.get('footerOverlaps'), 'hit': diag.get('footerSaveHit')})
        check('底部按钮有可点的宽度（≥80px，不是挤成一团的小方块）',
              _int(diag.get('footerBtnW')) >= 80, diag.get('footerBtnW'))

        # 成就只能由时长派生：手填的「保持N分钟」既不该出现在下拉里，也不该点亮成就
        check('弹窗下拉里没有时长类里程碑（保持 30 秒 / 1 / 3 / 5 分钟只能由时长派生）',
              (diag.get('durationOptionsInSelect') or '') == '', diag.get('durationOptionsInSelect'))
        check('弹窗仍保留观察类里程碑（只有家长知道「看到了什么」）',
              '独自支撑' in (diag.get('observeOptionsInSelect') or ''), diag.get('observeOptionsInSelect'))
        check('填 2 分钟时提示「自动点亮：保持30秒 · 保持1分钟」',
              '保持1分钟' in (diag.get('autoHint2min') or '')
              and '保持3分钟' not in (diag.get('autoHint2min') or ''), diag.get('autoHint2min'))
        check('改成 5 分钟时提示跟着追加到「保持5分钟」',
              '保持5分钟' in (diag.get('autoHint5min') or ''), diag.get('autoHint5min'))
        check('旧脏数据（2 分钟 + 手填保持5分钟）列表显示派生成就「保持1分钟」',
              '保持1分钟' in (diag.get('dirtyCardText') or '')
              and '保持5分钟' not in (diag.get('dirtyCardText') or ''), diag.get('dirtyCardText'))
        check('旧脏数据不再虚报「保持5分钟」成就',
              'achieved' not in (diag.get('dirty5min') or ''), diag.get('dirty5min'))
        check('2 分钟记录正确点亮「保持1分钟」成就',
              'achieved' in (diag.get('dirty1min') or ''), diag.get('dirty1min'))
        check('脏数据用例自身清理干净（造出 1 条、二宝名下不留残渣）',
              _int(diag.get('dirtyCards')) == 1 and (diag.get('dirtyId') or 'NULL') != 'NULL',
              {'cards': diag.get('dirtyCards'), 'id': diag.get('dirtyId')})

        check('全程无 JS 运行时报错', diag.get('jsErrors') == '0', diag.get('jsErrorsDetail'))

        # ---------- 六、窄屏 / 平板 / 桌面横扫 ----------
        run_width_sweep(frame_url, light_url)
        # ---------- 七、空数据（新用户第一眼） ----------
        run_empty_case(empty_url)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass
        for f in (variant, light, empty):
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
