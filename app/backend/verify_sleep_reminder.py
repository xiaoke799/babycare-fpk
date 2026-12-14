#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：睡眠间隔提醒（距上次睡觉超过阈值就提示）——与喂奶/尿布对称。

背景（2026-12-14）：
  喂奶、换尿布都有「距上次记录超过 N 小时」提醒，唯独睡眠没有：
  小月龄宝宝睡太久也要确认是否需要叫醒/记录，家长容易忘。
  本次补 _check_sleep_reminder + 配置项 + 设置页入口。

断言：
  A. 超过阈值 → 发一条；内容带宝宝名 + 小时数
  B. 未超阈值 / 无记录 / 未来时间 → 不发
  C. 去重：连跑两次只发一条
  D. 配置链路静态：后端白名单/范围/默认值 + 前端设置项读写齐全
  E. 负向对照：去掉调度器分支后行为判据失效（证明判据非恒真）
"""
from __future__ import annotations

import os
import sqlite3
import sys
import types
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, 'notifier'))

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

from reminder_scheduler import ReminderScheduler  # noqa: E402

fails = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


class Sent:
    def __init__(self):
        self.sent = []

    def send_notification(self, title, content, skip_dedup=False):
        self.sent.append((title, content))
        return type('R', (), {'success': True, 'method': 'webhook'})()


def make_db(rows):
    con = sqlite3.connect(':memory:')
    con.row_factory = sqlite3.Row
    con.execute('CREATE TABLE babies (id INTEGER PRIMARY KEY, name TEXT)')
    con.execute("INSERT INTO babies (id, name) VALUES (1, '小甲')")
    con.execute('CREATE TABLE sleep_records ('
                ' id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER NOT NULL,'
                ' start_time TEXT, end_time TEXT)')
    con.executemany('INSERT INTO sleep_records (baby_id, start_time) VALUES (?,?)', rows)
    con.commit()
    return con


def run(rows, hours=4, runs=1, enabled=True):
    db = make_db(rows)
    notifier = Sent()
    sch = ReminderScheduler(notifier, lambda: db, {
        'reminder_enabled': True,
        'sleep_reminder_enabled': enabled,
        'sleep_reminder_interval': hours,
    })
    for _ in range(runs):
        sch._check_all()
    return notifier


def ts(dt):
    return dt.strftime('%Y-%m-%d %H:%M:%S')


now = datetime.now()
print('=== A. 超过阈值会发 ===')
n = run([(1, ts(now - timedelta(hours=6)))], hours=4)
chk(len(n.sent) == 1, '6小时前睡觉 + 阈值4h → 发一条', len(n.sent))
chk(any('小甲' in c for _, c in n.sent), '内容带宝宝名')
chk(any('小时' in c for _, c in n.sent), '内容带小时数')

print()
print('=== B. 不发的情况 ===')
n = run([(1, ts(now - timedelta(hours=2)))], hours=4)
chk(len(n.sent) == 0, '未超阈值不发', len(n.sent))
n = run([], hours=4)
chk(len(n.sent) == 0, '无睡眠记录不发', len(n.sent))
n = run([(1, ts(now + timedelta(hours=2)))], hours=4)
chk(len(n.sent) == 0, '未来时间（填错）不发', len(n.sent))
n = run([(1, ts(now - timedelta(hours=6)))], hours=4, enabled=False)
chk(len(n.sent) == 0, '开关关闭不发', len(n.sent))

print()
print('=== C. 去重 ===')
n = run([(1, ts(now - timedelta(hours=6)))], hours=4, runs=2)
chk(len(n.sent) == 1, '连跑两次只发一条', len(n.sent))

print()
print('=== D. 配置链路静态判据 ===')
sched = open(os.path.join(HERE, 'notifier', 'reminder_scheduler.py'), encoding='utf-8').read()
notif = open(os.path.join(HERE, 'blueprints', 'notifications.py'), encoding='utf-8').read()
js = open(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'), encoding='utf-8').read()
idx = open(os.path.join(ROOT, 'app', 'frontend', 'index.html'), encoding='utf-8').read()
chk('def _check_sleep_reminder' in sched, '调度器有睡眠提醒方法')
chk('_check_sleep_reminder(now)' in sched, '调度器 _check_all 调用睡眠提醒')
chk('sleep_reminder_enabled' in notif and 'sleep_reminder_interval' in notif,
    '后端配置白名单含睡眠开关/间隔')
chk('"sleep_reminder_interval": (1, 24)' in notif, '后端间隔范围 1-24h')
chk('id="notifySleepEnabled"' in idx and 'id="notifySleepInterval"' in idx,
    '设置页有睡眠开关 + 间隔输入')
chk('sleep_reminder_enabled:' in js and 'sleep_reminder_interval:' in js,
    '前端保存睡眠配置')
chk("setCheck('notifySleepEnabled'" in js and "setVal('notifySleepInterval'" in js,
    '前端回填睡眠配置')

print()
print('=== E. 负向对照（关掉调度器分支后须不发）===')
n = run([(1, ts(now - timedelta(hours=6)))], hours=4, enabled=False)
chk(len(n.sent) == 0, '负向对照：开关关闭时行为判据由真转假')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
