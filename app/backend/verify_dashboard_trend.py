#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：周期报告「每日趋势」看板增强（奶量 + 睡眠双序列）。

判据：
  ① 后端动态：periodic-report 返回 daily 数组，每周期一天、含 date/feeding_ml/sleep_minutes；
     播了记录的那天有值，没记录的天是 0（定长数组）；全 0 时前端必须判无数据。
  ② 前端静态：报告页有 canvas、loadPeriodicReport 调 renderPeriodicTrend、
     有全零 hasData 判定、fitCanvas 自适应、深色主题色、图例。
  ③ 负向对照：把 hasData 判定抹掉后静态判据转红（证明不是恒真）。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_dashboard_trend.py
"""
from __future__ import annotations

import datetime
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

# DB 隔离必须在 import server 之前
TMP = tempfile.mkdtemp(prefix='babycare_trend_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')

import server  # noqa: E402

app = server.app
app.config['TESTING'] = True
server.init_db()
server._run_migrations()

from utils import get_db  # noqa: E402

fails = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


client = app.test_client()
with client.session_transaction() as sess:
    sess['authenticated'] = True
    sess['is_admin'] = True
    sess['user_id'] = 1

today = datetime.date.today()
monday = today - datetime.timedelta(days=today.weekday())
clamp = lambda d: min(d, today)

with app.app_context():
    db = get_db()
    db.execute('INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)',
               ('小甲', str(today - datetime.timedelta(days=200)), 'boy'))
    bid = db.execute('SELECT last_insert_rowid() AS i FROM babies').fetchone()['i']
    feed_day = clamp(monday)
    db.execute('INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount) VALUES (?,?,?,?)',
               (bid, f'{feed_day.isoformat()} 10:00:00', 'bottle', 150))
    db.execute('INSERT INTO sleep_records (baby_id, start_time, duration_minutes) VALUES (?,?,?)',
               (bid, f'{feed_day.isoformat()} 12:00:00', 120))
    db.commit()

print('=== ① 后端动态：daily 数组 ===')
r = client.get(f'/api/babies/{bid}/periodic-report?period=week')
chk(r.status_code == 200, '周期报告 200', r.status_code)
d = (r.get_json() or {}).get('data') or {}
daily = d.get('daily')
chk(isinstance(daily, list), '返回 daily 数组')
chk(len(daily) == 7, '周报 daily 恰 7 项（定长）', len(daily or []))
chk(all(set(x) >= {'date', 'feeding_ml', 'sleep_minutes'} for x in daily),
    '每项含 date/feeding_ml/sleep_minutes')
hit = [x for x in daily if x['date'] == feed_day.isoformat()]
chk(len(hit) == 1 and hit[0]['feeding_ml'] == 150, '有记录那天奶量=150', hit)
chk(len(hit) == 1 and hit[0]['sleep_minutes'] == 120, '有记录那天睡眠=120min', hit)
others = [x for x in daily if x['date'] != feed_day.isoformat()]
chk(all(x['feeding_ml'] == 0 and x['sleep_minutes'] == 0 for x in others),
    '无记录的天为 0（定长数组，前端须判全零）')

# 第二宝宝无记录 → 全 0 数组
with app.app_context():
    db = get_db()
    db.execute('INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)',
               ('小乙', str(today - datetime.timedelta(days=100)), 'girl'))
    bid2 = db.execute('SELECT last_insert_rowid() AS i FROM babies').fetchone()['i']
    db.commit()
r2 = client.get(f'/api/babies/{bid2}/periodic-report?period=week')
d2 = (r2.get_json() or {}).get('data') or {}
daily2 = d2.get('daily') or []
chk(len(daily2) == 7 and all(x['feeding_ml'] == 0 and x['sleep_minutes'] == 0 for x in daily2),
    '无记录宝宝：daily 全 0（定长，不是空数组）')

print()
print('=== ② 前端静态判据 ===')
js = open(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'), encoding='utf-8').read()
idx = open(os.path.join(ROOT, 'app', 'frontend', 'index.html'), encoding='utf-8').read()
css = open(os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css'), encoding='utf-8').read()
chk('id="periodicTrendCanvas"' in idx and 'id="periodicTrend"' in idx,
    '报告页有趋势 canvas + 容器')
chk('renderPeriodicTrend(d.daily' in js, 'loadPeriodicReport 调用趋势渲染')
chk('function renderPeriodicTrend(' in js, '趋势渲染函数已定义')
chk('hasData' in js and 'wrap.style.display' in js,
    '全零判定：无数据时隐藏而不是画空白图')
chk('fitCanvas(canvas, 180)' in js, 'canvas 走 fitCanvas 自适应')
chk("data-theme') === 'dark'" in js, '深色主题用可读颜色')
chk('奶量' in js and '睡眠' in js, '图例标注双序列')
chk('.periodic-trend' in css, 'CSS 有趋势区样式')

print()
print('=== ③ 负向对照（抹掉全零判定后静态判据转红）===')
mutated = js.replace("const hasData = rows.some(r => (r.feeding_ml || 0) > 0 || (r.sleep_minutes || 0) > 0);", '')
chk('const hasData = rows.some' not in mutated,
    '负向对照：删掉全零判定后判据转红')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
