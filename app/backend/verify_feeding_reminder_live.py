#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：喂奶页「上次多久前 / 预计几点再喂」必须跟着当前时间走，且同一句话只用一把尺子。

背景（2026-12-25 真机反馈「时间不对」）：
    手机 00:51 的截图里写着
        「上次喂奶在 2小时45分前，距离 3 小时还有约 15 分钟，预计 00:39 左右再喂」
    这三个数只有 00:24 那一刻才同时成立 —— 页面从取数那一刻起就再没算过时间，
    挂了 27 分钟，「预计 00:39」早已过去，文案还在说「还有约 15 分钟」。
    另一处毛病是三个数用了两把尺子：「距离 3 小时」用设置里的提醒间隔，
    「预计 00:39」用近 7 天平均间隔，各算各的必然自相矛盾。
    同类问题：睡眠页「上次」也是取数时算一次就写死，跨零点「今日 N 次」不会归零。

判据：
  ① 静态：两个「上次」小卡都是「绝对时间 + 相对时间」两个节点（长文本会被省略号吃掉），
     且落在 stat-chip--last 上（不再 nowrap 截断）；
     app.js 有 minutesSinceTime / hhmmAfter / syncLiveAgo / startLiveAgo，
     startLiveAgo 注册了定时器与回前台补算，并在 mainInit 里被调用；
     loadFeedingStats / loadSleepStats 只缓存数据后交给实时渲染，不许自己算 ago。
  ② 行为：把 app.js 里的真函数抽到 Node 里跑（假时钟控制在分钟级），验证
     「还有约 N 分钟」与「预计 HH:MM」互相对得上、过了点翻成「已过 N 分钟」、
     平均间隔长于提醒间隔时不出现「还有约 + 已超过」同时喊、跨零点带日期、
     未来时间戳不显示、相对时间随当前时钟推进。
  ③ 负向对照：把预期的实时渲染拆掉（reminder 不再用现算分钟 / 定时器不注册），
     静态审计与行为必须转红，证明判据不是恒真。

跑法（必须 venv）：python app/backend/verify_feeding_reminder_live.py
没装 Node 时按 SKIP 处理（退出码 77）——但静态部分仍然会先跑完。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
FRONTEND = os.path.join(ROOT, 'app', 'frontend')
sys.path.insert(0, HERE)
try:
    from gate_env import SKIP_CODE
except Exception:      # 单跑本文件时也别因为 import 就崩
    SKIP_CODE = 77

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


# ==================== ① 静态审计 ====================
def audit_static(idx: str, js: str) -> list[str]:
    """返回问题列表（空 = 通过）。只认调用语句，不认注释里出现过某个词。"""
    bad = []

    # --- index.html：两个「上次」小卡拆成绝对时间 + 相对时间 ---
    for cid, ago in (('feedingLastTime', 'feedingLastAgo'), ('sleepLastTime', 'sleepLastAgo')):
        if 'id="%s"' % cid not in idx:
            bad.append('index.html: 找不到 #%s' % cid)
        if 'id="%s"' % ago not in idx:
            bad.append('index.html: #%s 没有配 #%s（相对时间只能塞进强标签里，窄屏会被省略号吃掉）'
                       % (cid, ago))
    if len(re.findall(r'class="stat-chip stat-chip--last"', idx)) < 2:
        bad.append('index.html: 两个「上次」小卡没挂 stat-chip--last（CSS 里还按 nowrap 截断）')

    # --- app.js：现算时间的三个基础件 ---
    for fn, sig in (
        ('minutesSinceTime', r'function\s+minutesSinceTime\s*\(\s*value\s*\)'),
        ('hhmmAfter', r'function\s+hhmmAfter\s*\(\s*minutesFromNow\s*\)'),
        ('syncLiveAgo', r'function\s+syncLiveAgo\s*\(\s*\)'),
        ('startLiveAgo', r'function\s+startLiveAgo\s*\(\s*\)'),
        ('renderFeedingLive', r'function\s+renderFeedingLive\s*\(\s*\)'),
        ('renderSleepLastChip', r'function\s+renderSleepLastChip\s*\(\s*\)'),
    ):
        if not re.search(sig, js):
            bad.append('app.js: 缺 %s()' % fn)

    # 相对时间必须用「绝对时间 + 当前时钟」现算
    if not re.search(r'minutesSinceTime\(\s*stats\.last_time\s*\)', js):
        bad.append('app.js: 没有用 minutesSinceTime(stats.last_time) 现算「多久前」（还在用接口快照）')
    # 取数函数不许自己算 ago（那是「算一次就写死」的老写法）
    for loader, cache in (('loadFeedingStats', 'feedingStatsCache'), ('loadSleepStats', 'sleepStatsCache')):
        m = re.search(r'function\s+%s\s*\(\s*\)\s*\{(.*?)\n\}' % loader, js, re.S)
        body = m.group(1) if m else ''
        if not body:
            bad.append('app.js: 找不到 %s() 函数体，审计失效' % loader)
            continue
        if cache + ' = d' not in body:
            bad.append('app.js: %s 没把响应存进 %s，实时刷新没数据可用' % (loader, cache))
        if 'formatAgoCN(' in body:
            bad.append('app.js: %s 里还在直接算 ago（取数时算一次就写死，页面放着不动就停在原地）' % loader)

    # 定时器 + 回前台补算 + 初始化里启动
    if not re.search(r"setInterval\(\s*syncLiveAgo\s*,\s*LIVE_AGO_TICK_MS\s*\)", js):
        bad.append('app.js: 没有把 syncLiveAgo 挂到定时器上')
    if not re.search(r'LIVE_AGO_TICK_MS\s*=\s*\d{4,5}\b', js):
        bad.append('app.js: LIVE_AGO_TICK_MS 未定义或不在 10–60 秒量级')
    if not re.search(r"registerWallTimer\(\s*'liveAgo'\s*,\s*syncLiveAgo\s*\)", js):
        bad.append('app.js: 没有注册回前台补算（灭屏/切走后回来还是旧数字）')
    if not re.search(r"safeCall\(\s*startLiveAgo\s*,", js):
        bad.append('app.js: mainInit 里没有启动 startLiveAgo（定时器永远不跑）')
    # 跨零点要重拉统计，否则「今日 N 次」停在昨天
    if not re.search(r'getToday\(\)\s*!==\s*feedingStatsDay', js):
        bad.append('app.js: 喂奶统计没有跨零点重拉（getToday() !== feedingStatsDay）')
    if not re.search(r'getToday\(\)\s*!==\s*sleepStatsDay', js):
        bad.append('app.js: 睡眠统计没有跨零点重拉（getToday() !== sleepStatsDay）')
    if not re.search(r'today\s*!==\s*liveAgoDay', js):
        bad.append('app.js: 没有跨零点重拉首页（「今日 N 次」/「N 天后」会停在昨天）')
    # 换尿布「上次」也必须走统一渲染 + 实时重算（2026-12-25 同类问题）
    if "renderLastChipAt('diaperLastTime'" not in js:
        bad.append('app.js: 换尿布「上次」没走 renderLastChipAt（会算一次就写死）')
    if 'diaperLastBaby' not in js or not re.search(r'diaperLastBaby\s*!==\s*baby', js):
        bad.append('app.js: 换尿布没接进 syncLiveAgo（换宝宝/放着不动都不会更新）')

    # --- 提醒条：一把尺子 + 过了点必须翻文案 ---
    rm = re.search(r'function\s+renderFeedingReminder\s*\(([^)]*)\)\s*\{(.*?)\n\}', js, re.S)
    if not rm:
        bad.append('app.js: 找不到 renderFeedingReminder()，审计失效')
    else:
        body = rm.group(2)
        if 'hhmmAfter(left)' not in body:
            bad.append('app.js: 提醒条没有用 hhmmAfter(left) 推「预计 HH:MM」（钟点会和分钟数打架）')
        if '已过' not in body:
            bad.append('app.js: 过了预计时间没有「已过 N 分钟」的文案（还会继续喊「还有约」）')
        if re.search(r'距离\s*\$\{hours\}\s*小时还有约|nextHint', body):
            bad.append('app.js: 提醒条还在用「距离 N 小时还有约」/ nextHint 双基准写法')
        if 'avg_interval_minutes' not in body:
            bad.append('app.js: 提醒条没读 avg_interval_minutes，预计时间没有节奏依据')
    return bad


print('=== ① 静态：两个「上次」卡 + 实时刷新 + 提醒条一把尺子 ===')
idx_src = read(os.path.join(FRONTEND, 'index.html'))
js_src = read(os.path.join(FRONTEND, 'js', 'app.js'))
css_main = read(os.path.join(FRONTEND, 'css', 'main.css'))
css_shell = read(os.path.join(FRONTEND, 'css', 'shell.css'))
problems = audit_static(idx_src, js_src)
chk(not problems, '前端实时刷新结构完整', problems[:5])
chk('.stat-chip--last' in css_main and '.stat-chip-ago' in css_main,
    'main.css 有 .stat-chip--last / .stat-chip-ago（不再被省略号截断）')
chk('.stat-chip--last' in css_shell and 'white-space: normal' in css_shell,
    'shell.css 让「上次」卡允许换行')

# ==================== ② 行为：把真函数抽到 Node 里跑假时钟 ====================
print()
print('=== ② 行为：假时钟推进，文案必须跟着变 ===')


def extract_fn(src: str, name: str) -> str:
    """按函数名切出完整源码（花括号配平；模板串里的 ${} 是配对的，不影响计数）。"""
    m = re.search(r'(?m)^function\s+' + re.escape(name) + r'\s*\(', src)
    if not m:
        raise RuntimeError('找不到函数 %s' % name)
    i = src.index('{', m.end())
    depth, j = 0, i
    while j < len(src):
        c = src[j]
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return src[m.start():j + 1]
        j += 1
    raise RuntimeError('函数 %s 花括号不配平' % name)


NODE = shutil.which('node')
if not NODE:
    print('  没找到 node，行为部分跳过')
    if fails:
        print()
        print('FAIL: %d 项（静态）' % len(fails))
        for f in fails:
            print('  -', f)
        sys.exit(1)
    print('SKIP: 未安装 Node，行为验证未跑')
    sys.exit(SKIP_CODE)

WANTED = ['isEnUI', 'parseDateSafe', 'formatAgoCN', 'minutesSinceTime', 'hhmmAfter',
          'renderLastChipAt', 'renderFeedingReminder', 'renderFeedingLastChip']
pieces = []
for name in WANTED:
    try:
        pieces.append(extract_fn(js_src, name))
    except RuntimeError as exc:
        chk(False, '抽函数 %s' % name, exc)
        print()
        print('FAIL: 无法组装行为测试')
        sys.exit(1)

HARNESS = r"""
// 假时钟：只覆盖 Date.now 不够 —— hhmmAfter / parseDateSafe 都用 new Date()。
var NOW = 0;
class FakeDate extends Date {
  constructor(...a) { if (a.length === 0) super(NOW); else super(...a); }
  static now() { return NOW; }
}
Date = FakeDate;

function mkEl(id) {
  return {
    id: id, textContent: '', innerHTML: '', style: {},
    _cls: {},
    classList: {
      toggle: function (c, on) { if (on) this._cls[c] = 1; else delete this._cls[c]; },
      contains: function (c) { return !!this._cls[c]; },
      _cls: {}
    }
  };
}
var ELS = {
  feedingReminder: mkEl('feedingReminder'),
  feedingReminderText: mkEl('feedingReminderText'),
  feedingLastTime: mkEl('feedingLastTime'),
  feedingLastAgo: mkEl('feedingLastAgo')
};
var document = { getElementById: function (id) { return ELS[id] || null; } };

var REMINDER_HOURS = 3;
function getFeedingReminderHours() { return REMINDER_HOURS; }

var results = [];
function report(name, ok, detail) {
  results.push({name: name, ok: !!ok, detail: String(detail == null ? '' : detail)});
}
function pad(n) { return String(n).padStart(2, '0'); }
function hhmm(d) { return pad(d.getHours()) + ':' + pad(d.getMinutes()); }

function reset() {
  ELS.feedingReminder.style = {};
  ELS.feedingReminder.classList._cls = {};
  ELS.feedingReminderText.textContent = '';
  ELS.feedingLastTime.textContent = '';
  ELS.feedingLastAgo.textContent = '';
}

// 基准：现在 00:51，上次 21:39（= 165 分钟前），近 7 天平均间隔 180 分钟
function lastTimeStr(nowMs, minutesAgo) {
  var d = new Date(nowMs - minutesAgo * 60000);
  return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' '
       + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':00';
}

// ---- 场景 1：还没到点 ----
NOW = new Date(2026, 11, 25, 0, 51, 0).getTime();
reset();
var s1 = {last_time: lastTimeStr(NOW, 165), minutes_since_last: 165, avg_interval_minutes: 180};
renderFeedingReminder(s1, minutesSinceTime(s1.last_time));
var t1 = ELS.feedingReminderText.textContent;
report('waiting-copy', t1.indexOf('还有约 15 分钟') >= 0, t1);
report('waiting-clock', t1.indexOf('预计 ' + hhmm(new Date(NOW + 15 * 60000)) + ' 左右再喂') >= 0, t1);
report('waiting-ago', t1.indexOf('2小时45分前') >= 0, t1);
report('waiting-not-red', !ELS.feedingReminder.classList.contains('overdue'), t1);

// ---- 场景 2：页面放着不动 20 分钟，同一份 stats 再渲染一次 ----
NOW = NOW + 20 * 60000;
reset();
renderFeedingReminder(s1, minutesSinceTime(s1.last_time));
var t2 = ELS.feedingReminderText.textContent;
report('stale-turns-past', t2.indexOf('已过 5 分钟') >= 0, t2);
report('stale-no-waiting', t2.indexOf('还有约') < 0, t2);
report('stale-red', ELS.feedingReminder.classList.contains('overdue'), t2);
report('stale-clock-past', t2.indexOf('预计 ' + hhmm(new Date(NOW - 5 * 60000))) >= 0, t2);

// ---- 场景 3：「上次」小卡同步推进（同一份 stats，20 分钟后应该是 3小时5分前）----
renderFeedingLastChip(s1, minutesSinceTime(s1.last_time));
report('chip-ago-live', ELS.feedingLastAgo.textContent === '3小时5分前', ELS.feedingLastAgo.textContent);
report('chip-abs-time', /^\d{2}:\d{2}$/.test(ELS.feedingLastTime.textContent), ELS.feedingLastTime.textContent);

// ---- 场景 4：平均间隔比提醒间隔长（4h vs 3h）：不许同时喊「已超过」和「还有约」----
NOW = new Date(2026, 11, 25, 0, 51, 0).getTime();
reset();
var s4 = {last_time: lastTimeStr(NOW, 200), minutes_since_last: 200, avg_interval_minutes: 240};
renderFeedingReminder(s4, minutesSinceTime(s4.last_time));
var t4 = ELS.feedingReminderText.textContent;
report('long-interval-copy', t4.indexOf('按平时节奏预计') >= 0, t4);
report('long-interval-no-waiting', t4.indexOf('还有约') < 0, t4);
report('long-interval-red', ELS.feedingReminder.classList.contains('overdue'), t4);

// ---- 场景 5：没有平均间隔 → 退回提醒间隔；过点要翻成「已过」----
reset();
var s5 = {last_time: lastTimeStr(NOW, 200), minutes_since_last: 200, avg_interval_minutes: null};
renderFeedingReminder(s5, minutesSinceTime(s5.last_time));
var t5 = ELS.feedingReminderText.textContent;
report('fallback-interval', t5.indexOf('已过 20 分钟') >= 0 && t5.indexOf('该喂啦') >= 0, t5);

// ---- 场景 6：跨零点带日期，别只写「预计 00:20」----
NOW = new Date(2026, 11, 25, 23, 50, 0).getTime();
reset();
var s6 = {last_time: lastTimeStr(NOW, 10), minutes_since_last: 10, avg_interval_minutes: 30};
renderFeedingReminder(s6, minutesSinceTime(s6.last_time));
var t6 = ELS.feedingReminderText.textContent;
report('cross-day-date', t6.indexOf('12月26日 00:10') >= 0, t6);

// ---- 场景 7：记录时间在未来（时区/时钟错）→ 整块收起，不写「-3小时前」----
NOW = new Date(2026, 11, 25, 0, 51, 0).getTime();
reset();
var s7 = {last_time: lastTimeStr(NOW, -30), minutes_since_last: -30, avg_interval_minutes: 180};
renderFeedingReminder(s7, minutesSinceTime(s7.last_time));
report('future-hidden', ELS.feedingReminder.style.display === 'none', JSON.stringify(ELS.feedingReminder.style));
renderFeedingLastChip(s7, minutesSinceTime(s7.last_time));
report('future-ago-empty', ELS.feedingLastAgo.textContent === '', ELS.feedingLastAgo.textContent);

console.log('__RESULTS__' + JSON.stringify(results));
"""

harness_src = (
    "\n".join(pieces) + "\n" + HARNESS
)
tmp_js = os.path.join(tempfile.mkdtemp(prefix='babycare_live_'), 'probe.js')
with open(tmp_js, 'w', encoding='utf-8') as f:
    f.write("'use strict';\n" + harness_src)

proc = subprocess.run([NODE, tmp_js], capture_output=True, text=True, encoding='utf-8')
if '__RESULTS__' not in (proc.stdout or ''):
    chk(False, 'Node 探针跑起来', (proc.stdout or '')[-800:] + (proc.stderr or '')[-800:])
    print()
    print('FAIL: 行为测试没跑起来')
    sys.exit(1)

raw = proc.stdout.split('__RESULTS__', 1)[1].strip()
for item in json.loads(raw):
    chk(item['ok'], item['name'], item['detail'])

# ==================== ③ 负向对照 ====================
print()
print('=== ③ 负向对照：把实时渲染拆掉后必须转红 ===')
mut_a = js_src.replace('hhmmAfter(left)', "'00:39'", 1)          # 钟点不再从「现在」推
chk(audit_static(idx_src, mut_a), '抹掉 hhmmAfter(left) 后静态审计转红', audit_static(idx_src, mut_a)[:3])
mut_b = js_src.replace("safeCall(startLiveAgo, 'startLiveAgo');", '')   # 定时器永不启动
chk(audit_static(idx_src, mut_b), '拿掉 startLiveAgo 启动后静态审计转红', audit_static(idx_src, mut_b)[:3])
mut_c = js_src.replace('，已过 ${late} 分钟', '，还有约 ${late} 分钟', 1)   # 过了点不许再喊「还有约」
chk(audit_static(idx_src, mut_c), '抹掉「已过 N 分钟」后静态审计转红', audit_static(idx_src, mut_c)[:3])

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
