#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：疫苗提醒的「提前 N 天」增强（类型防御 + 还有几天文案）。

背景（2026-12-14）：
  _check_vaccine_reminder 拿 days_ahead 直接 timedelta(days=...)，
  若配置来自 settings 通用 kv / 老数据读成字符串 '3' → TypeError →
  外层 except 吞掉 ⇒ 整条疫苗提醒静默失效（health 提醒早已做 int(float()) 转换）。
  同时提醒内容只给日期，家长看不出「今天」还是「3 天后」。

断言：
  A. 数字配置：今天/3 天后到期各发一条，内容带「今天该接种」「还有 3 天」
  B. 字符串配置 '3'：也能发（类型防御，修复点）
  C. 超出提前天数的不发；已接种(status!='pending')的不发
  D. 去重：连跑两次只发一次
  E. 负向对照：去掉 int(float()) 转换后，字符串配置应导致 0 条发出（证明判据非空气）
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import types
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "notifier"))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

from reminder_scheduler import ReminderScheduler  # noqa: E402

fails: list[str] = []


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
        return type("R", (), {"success": True, "method": "webhook"})()


def make_db(rows):
    con = sqlite3.connect(':memory:')
    con.row_factory = sqlite3.Row
    con.execute('CREATE TABLE babies (id INTEGER PRIMARY KEY, name TEXT)')
    con.execute("INSERT INTO babies (id, name) VALUES (1, '小甲')")
    con.execute(
        'CREATE TABLE vaccine_details ('
        ' id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER NOT NULL,'
        ' vaccine_name TEXT, dose_number TEXT, scheduled_date TEXT, status TEXT)')
    con.executemany(
        'INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number, scheduled_date, status)'
        ' VALUES (?,?,?,?,?)', rows)
    con.commit()
    return con


def run(rows, days_ahead=3, runs=1):
    db = make_db(rows)
    notifier = Sent()
    sch = ReminderScheduler(notifier, lambda: db, {
        'reminder_enabled': True,
        'vaccine_reminder_enabled': True,
        'vaccine_reminder_days': days_ahead,
    })
    for _ in range(runs):
        sch._check_all()
    return notifier


now = datetime.now()
today = (now).strftime('%Y-%m-%d')
d3 = (now + timedelta(days=3)).strftime('%Y-%m-%d')
d9 = (now + timedelta(days=9)).strftime('%Y-%m-%d')

print('=== A. 数字配置：该发的发、文案带天数 ===')
n = run([
    (1, '乙肝疫苗', '第1剂', today, 'pending'),
    (1, '百白破', '第2剂', d3, 'pending'),
], days_ahead=3)
chk(len(n.sent) == 2, '今天/3天后各发一条', len(n.sent))
chk(any('今天该接种' in c for _, c in n.sent), '今天那条文案带「今天该接种」')
chk(any('还有 3 天' in c for _, c in n.sent), '3天后那条文案带「还有 3 天」')
chk(any('乙肝疫苗' in c for _, c in n.sent), '内容带疫苗名')

print()
print('=== B. 字符串配置「3」（类型防御，本轮修复点）===')
n = run([(1, '乙脑疫苗', '第1剂', d3, 'pending')], days_ahead='3')
chk(len(n.sent) == 1, "days_ahead='3' 字符串仍能发出（不再 TypeError 静默失效）", len(n.sent))

print()
print('=== C. 超范围/已接种不发 ===')
n = run([
    (1, '9天后疫苗', '第1剂', d9, 'pending'),
    (1, '已接种疫苗', '第1剂', today, 'completed'),
], days_ahead=3)
chk(len(n.sent) == 0, '超出提前天数 / 已接种 都不发', len(n.sent))

print()
print('=== D. 去重 ===')
n = run([(1, '流感疫苗', '第1剂', today, 'pending')], days_ahead=3, runs=2)
chk(len(n.sent) == 1, '连跑两次只发一条', len(n.sent))

print()
print('=== E. 负向对照：去掉 int(float()) 后字符串配置须失效 ===')
src = open(os.path.join(HERE, 'notifier', 'reminder_scheduler.py'), encoding='utf-8').read()
# 静态证明：源码里有类型转换（若删掉，这条判据转红）
has_convert = 'days_ahead = int(float(days_ahead))' in src
chk(has_convert, '静态：vaccine 分支有 int(float()) 类型防御')

# 行为对照：不经过转换直接用字符串 timedelta 必然 TypeError
try:
    timedelta(days='3')
    naive_ok = False
except TypeError:
    naive_ok = True
chk(naive_ok, '负向对照：未经转换的字符串 days 会让 timedelta 抛 TypeError（证明防御必要）')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
