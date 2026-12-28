#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：所有秒表必须按「墙钟时间差」计时，灭屏 / 切后台回来不能停。

背景（2026-12-17）：
    手机灭屏或切到后台时，WebView 会暂停（或把回调降频到 1 分钟一次）setInterval。
    以前各计时器都在 setInterval 回调里 `seconds++` 自增，灭屏期间一步不走——
    用户反馈「灭屏计时器就停了」。现在统一改为：
      - 起跑时记一个墙钟锚点：`wallClockAnchor(已累计秒数) = Date.now() - 已累计秒数 * 1000`
      - 每次刷新用 `wallClockSeconds(anchor) = max(0, floor((Date.now() - anchor) / 1000))`
        重算秒数（暂停后再继续 = 用已累计秒数反推新锚点，暂停期间不计时）
      - `visibilitychange` / `pageshow` / `focus` 立即调用 `refreshWallTimers()` 刷新所有运行中的表
    音效定时关闭是倒计时：记结束时刻 `soundsTimerEndAt`，按 `ceil((endAt - now)/1000)` 算剩余。

    本门禁钉住：
      ① 静态：不存在任何 `xxxSeconds++` / `--` 自增式计时；各 sync 函数存在且走墙钟差；
         registerWallTimer 覆盖全部 11 个计时器；setInterval 回调不再是自增箭头函数。
      ② Node 真执行：抽出计时器函数在 vm 里跑，mock Date.now / DOM / interval——
         模拟“灭屏 65 秒期间 interval 一次都没回调”，亮屏触发 visibilitychange
         后必须一次补齐；暂停后不计时、继续后接着走。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
APP_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')

FAILURES = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILURES.append(name)
    return ok


with open(APP_JS, encoding='utf-8') as f:
    js = f.read()


def extract_function(src, name):
    idx = src.find('function ' + name + '(')
    if idx < 0:
        return ''
    end = src.find('\n}', idx)
    if end < 0:
        return ''
    return src[idx:end + 2]


def slice_between(src, start_marker, end_marker):
    i = src.find(start_marker)
    if i < 0:
        return ''
    j = src.find(end_marker, i)
    if j < 0:
        return ''
    return src[i:j]


print('=== ① 静态判据 ===')

# 1. 墙钟工具与回前台刷新监听
for fn_name in ('wallClockAnchor', 'wallClockSeconds', 'refreshWallTimers', 'registerWallTimer'):
    check(('function %s(' % fn_name) in js, '存在墙钟工具函数 %s' % fn_name)

check("document.addEventListener('visibilitychange'" in js and 'refreshWallTimers' in js[js.find("document.addEventListener('visibilitychange'"):][:200],
      'visibilitychange（亮屏）触发 refreshWallTimers')
check("window.addEventListener('pageshow', refreshWallTimers)" in js, 'pageshow 触发 refreshWallTimers')
check("window.addEventListener('focus', refreshWallTimers)" in js, 'focus 触发 refreshWallTimers')

# 2. 任何计时秒数都不能再靠 ++ / -- 自增
inc_re = re.compile(r'\b(leftTimerSeconds|rightTimerSeconds|pumpSeconds|simSeconds|pumpLeftSeconds|pumpRightSeconds|tummyTimerSeconds)\s*(\+\+|--|\+=|-=)')
hits = [(js.count('\n', 0, m.start()) + 1, m.group(0)) for m in inc_re.finditer(js)]
check(not hits, '无秒表变量 ++/-- 自增（全部改为墙钟差）', hits)
check(not re.search(r'cookingModeState\.seconds\s*(\+\+|--|\+=|-=)', js), '烹饪计时 seconds 不再 ++ 自增')
check(not re.search(r'soundsTimerSeconds\s*(\+\+|--|\+=|-=)', js), '音效定时 soundsTimerSeconds 不再 -- 自减')

# 3. 各 sync 函数走墙钟差
wall_syncs = [
    'syncSleepTimerDisplay', 'syncLeftTimer', 'syncRightTimer',
    'syncSingleTimer', 'syncSimTimer', 'syncPumpLeftTimer', 'syncPumpRightTimer',
    'syncTummyTimer', 'syncCookingTimer',
]
for fn_name in wall_syncs:
    body = extract_function(js, fn_name)
    check(bool(body) and 'wallClockSeconds(' in body, '%s 使用 wallClockSeconds 按墙钟算秒' % fn_name)

sounds_body = extract_function(js, 'syncSoundsTimer')
check(bool(sounds_body) and 'soundsTimerEndAt - Date.now()' in sounds_body,
      'syncSoundsTimer 按结束时刻反算剩余秒数')

# 4. setInterval 的 tick 回调必须是 sync 函数（不再是自增箭头函数）
for fn_name in ('syncSleepTimerDisplay', 'syncLeftTimer', 'syncRightTimer', 'syncSingleTimer',
                'syncSimTimer', 'syncPumpLeftTimer', 'syncPumpRightTimer', 'syncTummyTimer',
                'syncCookingTimer', 'syncSoundsTimer'):
    check(('setInterval(%s, 1000)' % fn_name) in js, 'setInterval 回调指向 %s' % fn_name)

# 5. 所有运行中的计时器都注册了回前台刷新
keys = ['sideLeft', 'sideRight', 'pumpLeft', 'pumpRight', 'pumpSingle', 'pumpSim',
        'sleep', 'cooking', 'tummy', 'sounds', 'activeTimer']
registered = set(re.findall(r"registerWallTimer\(\s*'([^']+)'", js))
missing = [k for k in keys if k not in registered]
check(not missing, '11 个计时器全部注册到 refreshWallTimers', 'missing=%s' % missing)

# 6. 烹饪模式切步骤重绘时不能把显示打回 00:00
rcv = extract_function(js, 'renderCookingModeView')
check('wallClockSeconds(state.anchor)' in rcv, 'renderCookingModeView 重绘前先按墙钟补算秒数')
check('formatTime(shownSeconds)' in rcv, 'renderCookingModeView 计时显示用当前秒数')
check("state.timer ? '暂停计时' : '开始计时'" in rcv, 'renderCookingModeView 按钮文案跟随运行状态')

print()
print('=== ② Node 真执行（vm + mock 时钟 / DOM / interval） ===')

node = shutil.which('node')
if not node:
    check(False, '找到 node 可执行文件')
else:
    helper_block = slice_between(js, '// ==================== 墙钟计时工具', '\nfunction showModal(')
    side_block = slice_between(js, '// ==================== 母乳左右侧计时器', '// ==================== 吸奶计时器')
    pump_block = slice_between(js, '// ==================== 吸奶计时器', '// ==================== 生长记录页修改')
    sleep_block = slice_between(js, '// ==================== 睡眠计时器 ====================', '// ==================== 月龄睡眠参考')
    cooking_block = slice_between(js, '// ==================== 烹饪模式 ====================', '// ==================== 智能推荐')
    tummy_code = '\n'.join([
        extract_function(js, 'syncTummyTimer'),
        extract_function(js, 'startTummyTimer'),
        extract_function(js, 'pauseTummyTimer'),
        extract_function(js, 'stopTummyTimer'),
        extract_function(js, 'updateTummyTimerDisplay'),
        # 显示函数现在收尾会调按钮态同步（开始/暂停/保存/清零四键亮灭），
        # 少抽这一个函数，Node 里跑起来就是 ReferenceError
        extract_function(js, 'updateTummyControls'),
    ])
    sounds_code = '\n'.join([
        extract_function(js, 'syncSoundsTimer'),
        extract_function(js, 'startSoundsTimer'),
        extract_function(js, 'updatePlayerTimer'),
    ])
    missing_blocks = [n for n, b in [('helper', helper_block), ('side', side_block), ('pump', pump_block),
                                     ('sleep', sleep_block), ('cooking', cooking_block),
                                     ('tummy', tummy_code), ('sounds', sounds_code)] if not b]
    check(not missing_blocks, '能抽取全部代码块', missing_blocks)

    harness = r'''// generated by verify_wall_clock_timers.py
const vm = require('vm');
const fs = require('fs');

let fakeNow = 1700000000000;
const RealDate = Date;
class FakeDate extends RealDate {
  constructor(...args) { if (args.length === 0) super(fakeNow); else super(...args); }
  static now() { return fakeNow; }
}

const els = {};
const docHandlers = {};
function makeEl(id) {
  const el = {
    id: id, style: {}, textContent: '', value: '', disabled: false,
    parentElement: null,
    _html: '',
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v == null ? '' : v);
      this.textContent = this._html.replace(/<[^>]*>/g, '');
    },
    classList: { add() {}, remove() {}, contains() { return false; } },
    addEventListener() {}, scrollIntoView() {}, querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  return el;
}
function el(id) {
  if (!els[id]) {
    els[id] = makeEl(id);
    els[id].parentElement = makeEl(id + '__p');
    els[id].parentElement.parentElement = makeEl(id + '__gp');
  }
  return els[id];
}

let intervalSeq = 0;
const intervals = new Map();
globalThis.Date = FakeDate;
globalThis.document = {
  hidden: false,
  addEventListener(type, fn) { docHandlers[type] = fn; },
  getElementById(id) { return el(id); },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  createElement() { return makeEl('tmp'); },
};
globalThis.window = { addEventListener() {} };
globalThis.setInterval = (fn, ms) => { const id = ++intervalSeq; intervals.set(id, fn); return id; };
globalThis.clearInterval = (id) => { intervals.delete(id); };
globalThis.setTimeout = (fn) => { fn(); return 1; };
globalThis.escapeHtml = (s) => String(s);
globalThis.toLocalStr = (d) => '2026-12-17 18:00:00';
globalThis.nowLocalStr = () => '2026-12-17 18:10:00';
globalThis.App = { currentBaby: 1, tummyRecords: [] };
globalThis.showToast = Object.assign(function () {}, { success() {}, error() {} });
let apiCalls = [];
globalThis.api = function (url, opts) {
  apiCalls.push({ url: url, opts: opts });
  return { then() { return this; }, catch() { return this; } };
};
let soundsStopped = false;
globalThis.stopSound = function () {
  soundsStopped = true;
  if (soundsTimerInterval) { clearInterval(soundsTimerInterval); soundsTimerInterval = null; }
};

__CODE__

// 音效计时器的全局声明（原文件在 16220 行附近声明）
let soundsTimerSeconds = 0;
let soundsTimerInterval = null;
let soundsTimerEndAt = 0;
let tummyTimerInterval = null;
let tummyTimerSeconds = 0;
let tummyTimerRunning = false;
let tummyTimerAnchor = 0;

const out = [];
function chk(name, cond, detail) { out.push((cond ? '[OK] ' : '[FAIL] ') + name + (cond ? '' : ' :: ' + detail)); }
function advance(ms) { fakeNow += ms; }
function wake() { document.hidden = false; docHandlers['visibilitychange'](); }

// 初始化左右侧 / 吸奶计时器（注册回前台刷新）
initSideTimers();
initPumpSideTimers();

// ---- 1. 母乳左右侧：灭屏 65 秒 interval 一次都没回调 ----
startLeftTimer();
advance(65000);
wake();
chk('左奶：灭屏 65s 后亮屏补到 65 秒', leftTimerSeconds === 65, 'got ' + leftTimerSeconds);
chk('左奶：显示 01:05', el('leftTimerDisplay').textContent === '01:05', el('leftTimerDisplay').textContent);
chk('左奶：合计 01:05', el('sideTimerTotal').textContent === '01:05', el('sideTimerTotal').textContent);
stopLeftTimer();
chk('左奶：停止后 running=false 且保持 65 秒', !leftTimerRunning && leftTimerSeconds === 65, leftTimerSeconds);
startLeftTimer();
advance(10000);
wake();
chk('左奶：暂停后继续累计到 75 秒', leftTimerSeconds === 75, 'got ' + leftTimerSeconds);
stopLeftTimer();

// ---- 2. 吸奶单侧 ----
startSingleTimer();
advance(125000);
wake();
chk('吸奶单侧：灭屏 125s 补到 125 秒', pumpSeconds === 125, 'got ' + pumpSeconds);
chk('吸奶单侧：显示 02:05', el('singleTimerDisplay').textContent === '02:05', el('singleTimerDisplay').textContent);
stopSingleTimer();

// ---- 3. 吸奶左右独立 ----
resetPumpSideTimers();
startPumpLeftTimer();
startPumpRightTimer();
advance(20000);
wake();
chk('吸奶左右：各补到 20 秒', pumpLeftSeconds === 20 && pumpRightSeconds === 20, pumpLeftSeconds + '/' + pumpRightSeconds);
stopPumpLeftTimer();
advance(5000);
wake();
chk('吸奶左停后不再走，右继续到 25 秒', pumpLeftSeconds === 20 && pumpRightSeconds === 25, pumpLeftSeconds + '/' + pumpRightSeconds);
stopPumpRightTimer();

// ---- 4. 吸奶双侧同时 ----
resetPumpSideTimers();
startSimTimer();
advance(30000);
wake();
chk('吸奶双侧：灭屏 30s 补到 30 秒', simSeconds === 30, 'got ' + simSeconds);
stopSimLeft();
stopSimRight();
chk('吸奶双侧：两边都停后主计时停止且保持 30 秒', !simRunning && simSeconds === 30, 'running=' + simRunning + ' sec=' + simSeconds);

// ---- 5. 趴睡训练：暂停不计时，继续接着走 ----
startTummyTimer();
advance(45000);
wake();
chk('趴睡：灭屏 45s 补到 45 秒', tummyTimerSeconds === 45, 'got ' + tummyTimerSeconds);
pauseTummyTimer();
advance(30000);
wake();
chk('趴睡：暂停期间不计时（仍 45 秒）', tummyTimerSeconds === 45, 'got ' + tummyTimerSeconds);
startTummyTimer();
advance(10000);
wake();
chk('趴睡：继续后走到 55 秒', tummyTimerSeconds === 55, 'got ' + tummyTimerSeconds);
stopTummyTimer();
chk('趴睡：停止后清零并刷新显示 00:00', tummyTimerSeconds === 0 && !tummyTimerRunning && el('tummyTimer').textContent === '00:00', tummyTimerSeconds);

// ---- 6. 辅食烹饪模式：暂停/继续 + 切步骤重绘不归零 ----
cookingModeState = { active: true, currentStep: 0, totalSteps: 2, timer: null, seconds: 0, anchor: 0 };
toggleCookingTimer();
advance(70000);
wake();
chk('烹饪：灭屏 70s 补到 70 秒', cookingModeState.seconds === 70, 'got ' + cookingModeState.seconds);
chk('烹饪：显示 01:10', el('cookingTimerDisplay').textContent === '01:10', el('cookingTimerDisplay').textContent);
const box = makeEl('recipeModalBody');
renderCookingModeView(box, ['第一步', '第二步']);
chk('烹饪：切步骤重绘后显示当前计时 01:10',
    box.textContent.indexOf('01:10') >= 0, box.textContent.slice(0, 200));
chk('烹饪：切步骤重绘后按钮仍是暂停计时', box.innerHTML.indexOf('暂停计时') >= 0, 'no button text');
toggleCookingTimer();
advance(20000);
wake();
chk('烹饪：暂停期间不计时（仍 70 秒）', cookingModeState.seconds === 70 && !cookingModeState.timer, 'got ' + cookingModeState.seconds);
toggleCookingTimer();
advance(5000);
wake();
chk('烹饪：继续后走到 75 秒', cookingModeState.seconds === 75, 'got ' + cookingModeState.seconds);
toggleCookingTimer();

// ---- 7. 睡眠计时器 ----
startSleepTimer();
advance(3725000);
wake();
chk('睡眠：灭屏 62 分 05 秒后显示 01:02:05', el('sleepTimerDisplay').textContent === '01:02:05', el('sleepTimerDisplay').textContent);
stopSleepTimer();
chk('睡眠：停止后保存接口被调用', apiCalls.some(c => /\/api\/babies\/.*\/sleep$/.test(c.url)), JSON.stringify(apiCalls.map(c => c.url)));

// 计时中切宝宝：睡眠记录必须落到开始那一刻的宝宝（1），不能落到切换后的（2）
apiCalls = [];
startSleepTimer();
App.currentBaby = 2;
stopSleepTimer();
chk('睡眠：计时中切宝宝，记录仍记在开始时的宝宝名下',
    apiCalls.some(c => /\/api\/babies\/1\/sleep$/.test(c.url)),
    JSON.stringify(apiCalls.map(c => c.url)));
App.currentBaby = 1;

// ---- 8. 安抚音效定时关闭 ----
soundsStopped = false;
soundsTimerSeconds = 5;
startSoundsTimer();
advance(3000);
wake();
chk('音效：5 秒定时灭屏 3 秒后剩 2 秒', soundsTimerSeconds === 2, 'got ' + soundsTimerSeconds);
advance(4000);
wake();
chk('音效：超过结束时刻自动停止并显示 ∞', soundsStopped === true && soundsTimerSeconds === 0 && el('playerTimer').textContent === '剩余: ∞',
    'stopped=' + soundsStopped + ' sec=' + soundsTimerSeconds + ' text=' + el('playerTimer').textContent);

console.log(out.join('\n'));
'''

    code = '\n'.join([
        helper_block,
        side_block,
        pump_block,
        sleep_block,
        cooking_block,
        tummy_code,
        sounds_code,
    ])
    # 原文件里音效计时器的变量在上面 harness 预声明，这里只执行函数块，避免重复声明
    harness = harness.replace('__CODE__', code)
    tmpdir = tempfile.mkdtemp(prefix='wallclock_gate_')
    script_path = os.path.join(tmpdir, 'run_timers.js')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(harness)
    p = subprocess.run([node, script_path], capture_output=True, text=True, timeout=60)
    out_text = (p.stdout or '') + (p.stderr or '')
    print(out_text.strip())
    check('FAIL' not in out_text and 'Error' not in out_text, 'Node 计时器用例全部通过', out_text[-400:])
    if '[FAIL]' in out_text or 'Error' in out_text:
        FAILURES.append('Node E2E: 存在失败用例')

print()
if FAILURES:
    print('FAIL: %d 项' % len(FAILURES))
    for f in FAILURES:
        print('  - ' + f)
    sys.exit(1)
print('全部通过')