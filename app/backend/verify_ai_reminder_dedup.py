#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提醒写入去重门禁（迭代 15）。

背景（2026-12-16，0.0.6 迭代 15）：
  迭代 13 给了 create_reminder，迭代 14 把用药提醒的去重改成「药名 + 每天几点」。
  还剩两个洞：

  ① `create_reminder` 没进 `_WRITE_TOOLS`（那张表是给确认卡时代的五个 create_*_record
     配的）。模型在一次回答里把同一个工具调用发两遍是常见毛病（先输出一段又被截断重来），
     而迭代 14 之前用药提醒只有 DB 层去重、健康提醒连 DB 层都没有 ⇒ 一次对话建出两条。
  ② 健康提醒（体检 / 疫苗 / 自定义）根本没有去重：同标题同到期日说两遍就是两条，
     提醒页上并排两个「六个月体检」，做完一个另一个还挂着。

判据：
  A 静态：create_reminder 在 _WRITE_TOOLS；健康提醒去重 SQL 在位；用药仍按时刻去重（防回退）
  B 工具层：同参数重复调用只写一次（deduplicated 标记 + 库里只有一条）；
            负向——改日期是真新记录、失败调用不进缓存
  C 健康提醒 DB 去重：同标题同日期拦下回 existing_id；负向——不同日期照建、
            原条已完成照建（「上个月打完了，这次建下个月的」）、另一个宝宝照建、标题带空格仍判重
  D 用药提醒回归：隔天同一句仍拦、同药不同刻仍照建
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

# ---------- A 静态 ----------
chk("A1 create_reminder 已进 _WRITE_TOOLS", '"create_reminder",\n    "update_record"' in src)
chk("A2 健康提醒去重 SQL 在位",
    "FROM health_reminders " in src
    and "WHERE baby_id = ? AND TRIM(title) = ? AND due_date = ?" in src
    and "COALESCE(is_completed, 0) = 0" in src)
chk("A2b 健康提醒去重纳入 description（同名不同事不误拦，迭代 29）",
    'new_desc != _old_desc' in src and 'new_desc = str(values.get("description")' in src)
chk("A3 用药提醒仍按时刻去重（防回退到整串比较）",
    'c_clock = _clock_hhmm(c["reminder_time"])' in src
    and "if c_clock == new_clock" in src and "AND reminder_time = ?" not in src)

from ai_tools import (  # noqa: E402
    _run_create_reminder, execute_tool, reset_write_dedup,
)

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    medication_name TEXT NOT NULL, dosage TEXT DEFAULT '', reminder_time TEXT NOT NULL,
    repeat_interval INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1, note TEXT DEFAULT '',
    frequency TEXT DEFAULT '', next_dose_time TEXT DEFAULT '');
CREATE TABLE health_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    reminder_type TEXT NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '',
    due_date TEXT NOT NULL, is_completed INTEGER DEFAULT 0, completed_date TEXT DEFAULT NULL,
    note TEXT DEFAULT '');
""")
TODAY = datetime.date.today()


def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")


def hcount(title="六个月体检"):
    return conn.execute("SELECT COUNT(*) FROM health_reminders WHERE TRIM(title)=?",
                        (title,)).fetchone()[0]


# ---------- B 工具层去重（execute_tool）----------
reset_write_dedup()
args = {"record_type": "health_reminder", "title": "六个月体检", "due_date": d(20)}
r1 = execute_tool("create_reminder", dict(args), conn, 1)
chk("B1 第一次调用真写入", r1.get("success") is True, r1)
r2 = execute_tool("create_reminder", dict(args), conn, 1)
chk("B2 8 秒内同参数再调被去重（回 deduplicated）",
    r2.get("success") is True and r2.get("deduplicated") is True, r2)
chk("B3 去重提示写清楚「已跳过重复写入」", "已跳过重复写入" in (r2.get("message") or ""), r2.get("message"))
chk("B4 库里只有一条", hcount() == 1, hcount())

# 负向：换个日期就是另一条真记录，不能被当成重复
r3 = execute_tool("create_reminder", {"record_type": "health_reminder",
                                      "title": "六个月体检", "due_date": d(21)}, conn, 1)
chk("B5 负向：改日期照建（不是同一条）",
    r3.get("success") is True and not r3.get("deduplicated"), r3)
chk("B6 库里变成两条", hcount() == 2, hcount())

# 负向：失败调用不进缓存，模型补参数重试必须真执行
reset_write_dedup()
bad = {"record_type": "health_reminder", "title": "流感疫苗第二针"}
f1 = execute_tool("create_reminder", dict(bad), conn, 1)
f2 = execute_tool("create_reminder", dict(bad), conn, 1)
chk("B7 负向：缺到期日的调用两次都报错，不被去重短路",
    f1.get("success") is False and f2.get("success") is False
    and not f2.get("deduplicated"), (f1, f2))
f3 = execute_tool("create_reminder", {"record_type": "health_reminder",
                                      "title": "流感疫苗第二针", "due_date": d(40)}, conn, 1)
chk("B8 补齐到期日后真写入", f3.get("success") is True, f3)

# ---------- C 健康提醒 DB 级去重（跨轮/跨请求）----------
r4 = _run_create_reminder({"record_type": "health_reminder", "title": "一岁体检",
                           "due_date": d(60)}, conn, 1)
chk("C1 首次建「一岁体检」成功", r4.get("success") is True, r4)
r5 = _run_create_reminder({"record_type": "health_reminder", "title": "一岁体检",
                           "due_date": d(60)}, conn, 1)
chk("C2 同标题同到期日被拦（改前会建出两条）",
    r5.get("success") is False and r5.get("duplicate") is True
    and r5.get("existing_id") == r4.get("id"), r5)
chk("C3 库里仍只有一条", hcount("一岁体检") == 1, hcount("一岁体检"))

r6 = _run_create_reminder({"record_type": "health_reminder", "title": "一岁体检",
                           "due_date": d(61)}, conn, 2)
chk("C4 负向：另一个宝宝同标题同日可建", r6.get("success") is True, r6)

conn.execute("UPDATE health_reminders SET is_completed=1, completed_date=? WHERE id=?",
             (d(-1), r4.get("id")))
r7 = _run_create_reminder({"record_type": "health_reminder", "title": "一岁体检",
                           "due_date": d(60)}, conn, 1)
chk("C5 负向：原条已完成时同标题同日可再建（下一轮复查）", r7.get("success") is True, r7)

r8 = _run_create_reminder({"record_type": "health_reminder", "title": " 疫苗  ",
                           "due_date": d(70)}, conn, 1)
r9 = _run_create_reminder({"record_type": "health_reminder", "title": "疫苗",
                           "due_date": d(70)}, conn, 1)
chk("C6 标题两头带空格仍判重（title 归一化 + TRIM）",
    r8.get("success") is True and r9.get("success") is False and r9.get("duplicate") is True,
    (r8, r9))

# ---------- D 用药提醒回归 ----------
r10 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                            "reminder_time": "08:00"}, conn, 1)
r11 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                            "reminder_time": d(1) + " 08:00"}, conn, 1)
chk("D1 用药：隔一天说同一句仍判重",
    r10.get("success") is True and r11.get("success") is False and r11.get("duplicate") is True,
    (r10, r11))
r12 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                            "reminder_time": "20:00"}, conn, 1)
chk("D2 用药：同药不同刻仍照建", r12.get("success") is True, r12)

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + " | ".join(FAILED))
sys.exit(1 if FAILED else 0)
