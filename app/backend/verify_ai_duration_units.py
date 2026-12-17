#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：小萌读哺乳时长不许把「秒」当「分钟」。

背景（2026-12-15）：
    喂养记录里 left_duration / right_duration 在库里存「秒」（server.py 建表注释、
    前端计时器都按秒），AI 写入侧 schema 又按「分钟」收值并换算。于是查询侧
    SELECT * 把裸的 608 直接丢给模型时，模型按 schema 里「单位分钟」的说法理解，
    答成「左侧喝了 608 分钟」，家长在界面上看到的是 10:08，两边对不上，模型还
    反过来跟家长争「数据没错，是单位显示方式不一样」。
    修法：查询侧把哺乳时长改成 left_duration_seconds + left_duration_text
    （「10分8秒」），schema 里写清写入用分钟、读回是秒，读回路径不再有裸字段名。

判据：
  ① 静态接线：_seconds_text / _feeding_row_for_ai 存在，_run_query_records 对
     feeding 做了转换，query_records 的 description 说明秒与 *_text，
     写入侧字段说明不再是「单位分钟」的单一说法。
  ② 动态正向：播种 608 秒 / 260 秒 → 读回 *_seconds 原样、*_text 为中文说法、
     裸 left_duration/right_duration 不存在；NULL 不炸；写入 10.13 分钟入库 608 秒。
  ③ 动态负向：把 _feeding_row_for_ai 换成恒等函数（模拟回退），裸字段必须重新
     出现——证明判据真的挂在实现上，不是恒真。
  ④ 静态负向对照：喂改坏的源码，静态判据必须转红。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_ai_duration_units.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

# DB 隔离必须在 import server 之前设
TMP = tempfile.mkdtemp(prefix="babycare_aidur_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()

import ai_tools  # noqa: E402
from utils import get_db  # noqa: E402

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


AI = read('app/backend/ai_tools.py')

# ---------------------------------------------------------------------------
# ① 静态接线（判据写成可复用的裸表达式，负向对照时直接喂改坏的源码）
# ---------------------------------------------------------------------------
print('=== ① 静态接线 ===')


def static_checks(src):
    return {
        '有 _seconds_text 中文说法': 'def _seconds_text(' in src and '分{sec}秒' in src,
        '有 _feeding_row_for_ai 转换函数': 'def _feeding_row_for_ai(' in src,
        '转换后带 *_seconds 单位': '{col}_seconds' in src,
        'query_records 对 feeding 做转换': 'records = [_feeding_row_for_ai(r) for r in records]' in src,
        'query 描述说明秒与 *_text': 'left_duration_seconds' in src and '禁止把秒数当分钟' in src,
        '写入侧说明改了单位口径': '写入用分钟，可带小数如 12.5；库里按秒存' in src,
    }


for name, ok in static_checks(AI).items():
    chk(ok, name)

# ---------------------------------------------------------------------------
# ② 动态正向：播种秒数，读回必须带单位
# ---------------------------------------------------------------------------
print()
print('=== ② 动态正向 ===')
from datetime import datetime  # noqa: E402

today = datetime.now().strftime('%Y-%m-%d')

with app.app_context():
    db = get_db()
    baby_id = db.execute(
        "INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
        ("时长口径宝", "2026-06-01", "other"),
    ).lastrowid
    id_38 = db.execute(
        "INSERT INTO feeding_records "
        "(baby_id, start_time, feeding_type, amount, side, note, left_duration, right_duration) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (baby_id, f'{today} 15:01:00', 'breast', 0, 'both', '', 608, None),
    ).lastrowid
    id_40 = db.execute(
        "INSERT INTO feeding_records "
        "(baby_id, start_time, feeding_type, amount, side, note, left_duration, right_duration) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (baby_id, f'{today} 18:50:00', 'breast', 0, 'right', '', None, 260),
    ).lastrowid
    db.commit()

with app.app_context():
    db = get_db()
    qr = ai_tools.execute_tool('query_records',
                               {'record_type': 'feeding', 'days': 7, 'limit': 20}, db, baby_id)
    chk(qr.get('success') is True and qr.get('count') == 2, 'query_records(feeding) 命中 2 条', qr)
    rows = {r['id']: r for r in qr.get('records', [])}
    r38, r40 = rows.get(id_38, {}), rows.get(id_40, {})

    chk(r38.get('left_duration_seconds') == 608, '608 秒原样返回（不是 608 分钟）',
        r38.get('left_duration_seconds'))
    chk(r38.get('left_duration_text') == '10分8秒', '608 秒翻成「10分8秒」',
        r38.get('left_duration_text'))
    chk(r40.get('right_duration_seconds') == 260, '260 秒原样返回',
        r40.get('right_duration_seconds'))
    chk(r40.get('right_duration_text') == '4分20秒', '260 秒翻成「4分20秒」',
        r40.get('right_duration_text'))

    bare = [k for r in (r38, r40) for k in ('left_duration', 'right_duration') if k in r]
    chk(not bare, '读回路径没有裸 left_duration/right_duration（模型无从按分钟误读）', bare)

    chk(r38.get('right_duration_seconds') is None and r38.get('right_duration_text') is None,
        'NULL 时长不炸、返回 None', (r38.get('right_duration_seconds'), r38.get('right_duration_text')))

    # 写入往返：模型按分钟给 10.13，入库 608 秒，读回还是 10分8秒
    cr = ai_tools.execute_tool('create_feeding_record',
                               {'feeding_type': 'breast', 'left_duration': 10.13, 'side': 'left'},
                               db, baby_id)
    chk(cr.get('success') is True, 'create_feeding_record 按分钟写入成功', cr)
    stored = db.execute("SELECT left_duration FROM feeding_records WHERE id = ?",
                        (cr.get('id'),)).fetchone()[0]
    chk(stored == 608, '写入 10.13 分钟入库为 608 秒', stored)
    back = ai_tools.execute_tool('query_records',
                                 {'record_type': 'feeding', 'days': 7, 'limit': 20}, db, baby_id)
    new_row = [r for r in back.get('records', []) if r['id'] == cr.get('id')][0]
    chk(new_row.get('left_duration_text') == '10分8秒',
        '往返一致：写 10.13 分钟读回「10分8秒」', new_row.get('left_duration_text'))

    # 其它类型不被打扰：睡眠记录仍然是 duration_minutes
    db.execute("INSERT INTO sleep_records (baby_id, start_time, duration_minutes, sleep_quality, is_nap, note) "
               "VALUES (?,?,?,?,?,?)", (baby_id, f'{today} 13:00:00', 60, 'good', 1, ''))
    db.commit()
    sl = ai_tools.execute_tool('query_records', {'record_type': 'sleep', 'days': 7}, db, baby_id)
    chk(sl.get('count') == 1 and sl['records'][0].get('duration_minutes') == 60,
        '睡眠记录不受影响（duration_minutes 保持分钟）', sl.get('records'))

# ---------------------------------------------------------------------------
# ③ 动态负向：把转换函数换成恒等函数，裸字段必须重新出现
# ---------------------------------------------------------------------------
print()
print('=== ③ 动态负向（模拟回退） ===')
_orig = ai_tools._feeding_row_for_ai
try:
    ai_tools._feeding_row_for_ai = lambda row: dict(row)
    with app.app_context():
        db = get_db()
        qr2 = ai_tools.execute_tool('query_records',
                                    {'record_type': 'feeding', 'days': 7, 'limit': 20}, db, baby_id)
    leaked = [k for r in qr2.get('records', []) for k in ('left_duration', 'right_duration') if k in r]
    chk(bool(leaked), '回退后裸字段重新出现（判据非恒真）', qr2.get('records'))
finally:
    ai_tools._feeding_row_for_ai = _orig

# ---------------------------------------------------------------------------
# ④ 静态负向对照：喂改坏的源码，判据必须转红
# ---------------------------------------------------------------------------
print()
print('=== ④ 静态负向对照 ===')
broken = AI.replace('records = [_feeding_row_for_ai(r) for r in records]', '')
red = static_checks(broken)
chk(red['query_records 对 feeding 做转换'] is False, '抹掉转换调用后静态判据转红')
broken2 = AI.replace('def _seconds_text(', 'def _seconds_text_disabled(')
red2 = static_checks(broken2)
chk(red2['有 _seconds_text 中文说法'] is False, '抹掉 _seconds_text 后静态判据转红')

print()
if fails:
    print('FAIL: %d 项门禁未通过' % len(fails))
    for f in fails:
        print('  - ' + f)
    sys.exit(1)
print('PASS: 小萌哺乳时长单位口径门禁全部通过')
