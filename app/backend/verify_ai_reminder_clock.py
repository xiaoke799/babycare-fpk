#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用药提醒「每天几点」口径门禁（迭代 14）。

背景（2026-12-16，0.0.6 迭代 14）：
  medication_reminders.reminder_time 落库是 'YYYY-MM-DD HH:MM:SS'（写入口统一口径），
  但「每天八点吃维生素 D」里的日期部分只是「从哪天开始」，没有语义。迭代 13 用
  整串等值比较做去重，于是**只有当天重说才拦得住**：隔一天再说一遍，日期变了，
  就去重不上，库里两条 ⇒ 一天响两次。同一句「每天八点」还有第二个毛病：
  复述时把 '2026-12-16 08:00:00' 原样念给家长，听着像「只在今天八点提醒」。

判据：
  A 静态：_clock_hhmm 存在、去重不再按整串比较、建完的 message 用「每天 HH:MM」
  B 时刻提取：整串 / 短形态 / 单位数小时 / 空值 / 垃圾 / 24:00 越界
  C 去重：隔一天说同一句要拦（改前漏）、库里短形态也要拦、同药不同刻不拦、
        不同药同刻不拦、已停用同药同刻不拦
  D 复述：新建返回用「每天 08:00」且不出现完整日期、query_reminders 带
        reminder_clock / reminder_time_text、原始 reminder_time 仍保留
"""
import datetime
import io
import os
import re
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
chk("A1 _clock_hhmm 已抽出", "def _clock_hhmm(value: Any)" in src)
chk("A2 去重不再按整串 reminder_time 等值比较（负向：旧写法已消失）",
    "AND reminder_time = ?" not in src,
    "仍存在 AND reminder_time = ?")
chk("A3 去重按 _clock_hhmm 比时刻",
    '_clock_hhmm(c["reminder_time"])' in src and "if c_clock == new_clock" in src)
chk("A4 建完按「每天 HH:MM」复述",
    '每天 {clock} 提醒' in src)
chk("A5 工具说明点明「语义是每天这个时刻」",
    "语义是「每天这个时刻」" in src)

from ai_tools import (  # noqa: E402
    _clock_hhmm, _run_create_reminder, _run_query_reminders,
)

# ---------- B 时刻提取 ----------
cases = [
    ("B1 整串 datetime 取时刻", "2026-12-16 08:00:00", "08:00"),
    ("B2 无秒整串", "2026-12-16 20:30", "20:30"),
    ("B3 短形态 HH:MM", "08:00", "08:00"),
    ("B4 单位数小时补零", "8:05", "08:05"),
    ("B5 空值回 None", "", None),
    ("B6 None 回 None", None, None),
    ("B7 垃圾串回 None", "每天八点", None),
    ("B8 小时越界回 None", "2026-12-16 24:00:00", None),
    ("B9 分钟越界回 None", "2026-12-16 08:75:00", None),
]
for name, raw, want in cases:
    got = _clock_hhmm(raw)
    chk(name, got == want, (raw, got, want))

# ---------- 库 ----------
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
TODAY_S = TODAY.strftime("%Y-%m-%d")


def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")


def count(name):
    return conn.execute("SELECT COUNT(*) FROM medication_reminders WHERE medication_name=?",
                        (name,)).fetchone()[0]


# ---------- C 去重 ----------
r1 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "frequency": "每天一次", "reminder_time": "08:00"}, conn, 1)
chk("C1 首次建「每天 08:00」成功", r1.get("success") is True, r1)
first_id = r1.get("id")

# 核心回归：隔一天说同一句（日期变了，时刻没变）必须拦住。
r2 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "frequency": "每天一次", "reminder_time": d(1) + " 08:00"}, conn, 1)
chk("C2 隔一天说同一句被判重复（改前会建出第二条 ⇒ 一天响两次）",
    r2.get("success") is False and r2.get("duplicate") is True and r2.get("existing_id") == first_id,
    r2)
chk("C3 库里仍然只有一条", count("维生素D") == 1, count("维生素D"))

# 库里可能是 REST 侧写进来的短形态 'HH:MM'，整串比较永远匹配不上。
conn.execute("INSERT INTO medication_reminders (baby_id, medication_name, reminder_time) "
             "VALUES (1, '维生素D滴剂', '09:30')")
r3 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D滴剂",
                           "reminder_time": "09:30"}, conn, 1)
chk("C4 库里是短形态 '09:30' 时也能判重", r3.get("success") is False and r3.get("duplicate") is True, r3)

# 负向：同药不同刻、不同药同刻、已停用的同药同刻，都不该拦。
r4 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "reminder_time": "20:00"}, conn, 1)
chk("C5 负向：同药不同刻（20:00）可以建", r4.get("success") is True, r4)
r5 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D2",
                           "reminder_time": "08:00"}, conn, 1)
chk("C6 负向：不同药同刻可以建", r5.get("success") is True, r5)

conn.execute("UPDATE medication_reminders SET is_active=0 WHERE id=?", (first_id,))
r6 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "reminder_time": "08:00"}, conn, 1)
chk("C7 负向：同药同刻但旧的那条已停用，可以重新建", r6.get("success") is True, r6)
conn.execute("UPDATE medication_reminders SET is_active=1 WHERE id=?", (first_id,))

# 跨宝宝不互相干扰
r7 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "reminder_time": "08:00"}, conn, 2)
chk("C8 负向：另一个宝宝的同药同刻照建", r7.get("success") is True, r7)

# ---------- D 复述口径 ----------
r8 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "布洛芬",
                           "dosage": "5ml", "reminder_time": "07:15"}, conn, 1)
msg = r8.get("message") or ""
chk("D1 复述含「每天 07:15」", "每天 07:15" in msg, msg)
chk("D2 复述不出现完整日期（念出来像「只在今天」）",
    re.search(r"\d{4}-\d{2}-\d{2}", msg) is None, msg)
chk("D3 返回里带 reminder_clock=07:15", r8.get("reminder_clock") == "07:15", r8.get("reminder_clock"))
chk("D4 note 说明「复述时不用念日期」", "复述时不用念日期" in (r8.get("note") or ""), r8.get("note"))

q = _run_query_reminders({"days": 7}, conn, 1)
meds = q.get("medications") or []
target = next((m for m in meds if m.get("medication_name") == "布洛芬"), None)
chk("D5 query_reminders 每条用药提醒带 reminder_clock",
    target is not None and target.get("reminder_clock") == "07:15", target)
chk("D6 文本口径是「每天 07:15」", target is not None and target.get("reminder_time_text") == "每天 07:15",
    target.get("reminder_time_text") if target else None)
chk("D7 原始 reminder_time 仍保留（向后兼容）",
    target is not None and (target.get("reminder_time") or "").endswith("07:15:00"),
    target.get("reminder_time") if target else None)

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + " | ".join(FAILED))
sys.exit(1 if FAILED else 0)
