#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询口径门禁（迭代 16）：条数上限不是总数 + 「有数据但查错表」。

背景（2026-12-16，0.0.6 迭代 16）：
  ① `_run_query_records` 返回的 `count` 只是「本次返回了几条」。limit 默认 20，
     近 7 天换了 30 次尿布时，家长问「这几天换了几次」听到的是「20 次」，少报的
     10 次一声不响——结果里有 count、有记录、有日期，看上去完全可信。
     现在同一窗口单发一条 COUNT(*) 给 `total_count`，被截断时 `truncated=true`
     并附 note 明说「别把 count 当总数」。
  ② 查空会指路（_EMPTY_HINT_BY_TYPE），但「有数据却查错了表」一句话都不说：
     家长问「上次体检怎么样」，模型查 health（就诊）照样拿到几条感冒记录，
     于是把感冒当体检答了。现在 health / checkup / temperature 带回数据时
     附 `scope_note` 说明本表装什么、该换哪张表。
     空结果时不附（那句指路交给 hint，别一次回两段同样的话）。

判据：
  A 静态：_SCOPE_NOTE_BY_TYPE 在位且只在有数据时挂；COUNT(*) 与 truncated 在位；
          count 字段保留兼容；SYSTEM_PROMPT 里两条口径都写进去了
  B 计数：截断给 total_count + note；负向——limit 够大不截断、窗口外不计、
          另一个宝宝不计、历史类型不受 days 限制、空结果 total_count=0
  C 表域：health / checkup / temperature 有数据时各带 scope_note；
          负向——diaper 不带、health 查空只给 hint 不给 scope_note
"""
import datetime
import io
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


src = io.open(os.path.join(HERE, "ai_tools.py"), encoding="utf-8").read()
engine = io.open(os.path.join(HERE, "ai_engine.py"), encoding="utf-8").read()

# ---------- A 静态 ----------
chk("A1 _SCOPE_NOTE_BY_TYPE 已定义", "_SCOPE_NOTE_BY_TYPE: Dict[str, str] = {" in src)
chk("A2 scope_note 只在有数据时挂",
    "if records:\n            scope_note = _SCOPE_NOTE_BY_TYPE.get(record_type)" in src)
chk("A3 真实总数与截断标记在位",
    'result["total_count"] = total' in src
    and "SELECT COUNT(*) FROM {table}" in src
    and 'result["truncated"] = total > len(records)' in src)
chk("A4 count 字段保留（旧调用方不受影响）", '"count": len(records),' in src)
chk("A5 SYSTEM_PROMPT 写了 total_count 口径", "total_count" in engine and "truncated" in engine)
chk("A6 SYSTEM_PROMPT 写了 scope_note 口径", "scope_note" in engine)

from ai_tools import _run_query_records  # noqa: E402

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE diaper_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    change_time TEXT, diaper_type TEXT DEFAULT 'wet', note TEXT DEFAULT '');
CREATE TABLE health_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    record_date TEXT NOT NULL, record_type TEXT DEFAULT 'routine', title TEXT NOT NULL,
    temperature REAL DEFAULT NULL, symptom TEXT DEFAULT '', medication TEXT DEFAULT '',
    diagnosis TEXT DEFAULT '', note TEXT DEFAULT '');
CREATE TABLE checkup_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    checkup_date TEXT NOT NULL, height REAL DEFAULT NULL, weight REAL DEFAULT NULL,
    result TEXT DEFAULT 'normal', next_checkup_date TEXT DEFAULT '', note TEXT DEFAULT '');
CREATE TABLE temperature_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    temperature REAL NOT NULL, measure_time TEXT, measure_method TEXT DEFAULT 'ear',
    is_fever INTEGER DEFAULT 0, note TEXT DEFAULT '');
CREATE TABLE milestones (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    title TEXT NOT NULL, description TEXT DEFAULT '', achieved_date TEXT NOT NULL,
    category TEXT DEFAULT 'other', is_first INTEGER DEFAULT 0, photo_path TEXT DEFAULT '');
""")

NOW = datetime.datetime.now()
TODAY = datetime.date.today()


def ts(hours_ago):
    return (NOW - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


# 宝宝 1：近 7 天 30 条尿布 + 5 条 30 天前（窗口外）；宝宝 2：10 条（另一个宝宝）
for i in range(30):
    conn.execute("INSERT INTO diaper_records (baby_id, change_time) VALUES (1, ?)", (ts(2 * i),))
for i in range(5):
    conn.execute("INSERT INTO diaper_records (baby_id, change_time) VALUES (1, ?)",
                 (ts(24 * 30 + i),))
for i in range(10):
    conn.execute("INSERT INTO diaper_records (baby_id, change_time) VALUES (2, ?)", (ts(2 * i),))
conn.execute("INSERT INTO health_records (baby_id, record_date, title, temperature, symptom) "
             "VALUES (1, ?, '发烧看诊', 38.6, '咳嗽')", (TODAY.strftime("%Y-%m-%d"),))
conn.execute("INSERT INTO checkup_records (baby_id, checkup_date, height, weight) "
             "VALUES (1, ?, 68.5, 8.2)", (TODAY.strftime("%Y-%m-%d"),))
conn.execute("INSERT INTO temperature_records (baby_id, temperature, measure_time, is_fever) "
             "VALUES (1, 38.2, ?, 1)", ((NOW - datetime.timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),))
for i in range(3):
    conn.execute("INSERT INTO milestones (baby_id, title, achieved_date, category, is_first) "
                 "VALUES (1, ?, ?, 'motor', 1)",
                 ("第一次翻身%d" % i, (TODAY - datetime.timedelta(days=200 + i)).strftime("%Y-%m-%d")))
conn.commit()

# ---------- B 计数口径 ----------
r = _run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, conn, 1)
chk("B1 截断时 count=20 / total_count=30 / truncated=true",
    r.get("count") == 20 and r.get("total_count") == 30 and r.get("truncated") is True, r)
chk("B2 截断提示点名 total_count 且劝阻把 count 当总数",
    "total_count" in (r.get("note") or "") and "不要把 count 当总数" in (r.get("note") or ""),
    r.get("note"))

r = _run_query_records({"record_type": "diaper", "days": 7, "limit": 100}, conn, 1)
chk("B3 负向：limit 够大时不截断、不给 note",
    r.get("count") == 30 and r.get("total_count") == 30 and r.get("truncated") is False
    and not r.get("note"), r)

r = _run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, conn, 1)
chk("B4 负向：窗口外的 5 条不计入 total_count", r.get("total_count") == 30, r.get("total_count"))

r = _run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, conn, 1)
chk("B5 负向：另一个宝宝的 10 条不计入", r.get("total_count") == 30, r.get("total_count"))

r = _run_query_records({"record_type": "milestone", "days": 1, "limit": 20}, conn, 1)
chk("B6 历史类型不受 days 限制（200 天前 3 条照样算总数）",
    r.get("count") == 3 and r.get("total_count") == 3 and r.get("truncated") is False, r)

r = _run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, conn, 9)
chk("B7 空结果：count=0 / total_count=0 / 不截断",
    r.get("count") == 0 and r.get("total_count") == 0 and r.get("truncated") is False, r)

# ---------- C 表域提示 ----------
r = _run_query_records({"record_type": "health", "days": 7}, conn, 1)
chk("C1 health 有数据时带 scope_note 且指出换 checkup",
    r.get("count") == 1 and "checkup" in (r.get("scope_note") or ""), r)

r = _run_query_records({"record_type": "checkup", "days": 7}, conn, 1)
chk("C2 checkup 有数据时带 scope_note 且指出换 health",
    r.get("count") == 1 and "health" in (r.get("scope_note") or ""), r)

r = _run_query_records({"record_type": "temperature", "days": 7}, conn, 1)
chk("C3 temperature 有数据时带 scope_note（区分体温页与健康档案）",
    r.get("count") == 1 and "health" in (r.get("scope_note") or ""), r)

r = _run_query_records({"record_type": "diaper", "days": 7}, conn, 1)
chk("C4 负向：不需要区分的表（diaper）不带 scope_note", not r.get("scope_note"), r.get("scope_note"))

r = _run_query_records({"record_type": "health", "days": 7}, conn, 2)
chk("C5 负向：查空只给 hint、不重复给 scope_note",
    r.get("count") == 0 and "hint" in r and not r.get("scope_note"), r)

print()
print("通过 %d / 共 %d" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("失败：" + "；".join(FAILED))
    sys.exit(1)
