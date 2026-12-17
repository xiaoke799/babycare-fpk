#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能答提醒清单」门禁（query_reminders）。

背景（2026-12-16，0.0.6 迭代 11）：
  medication_reminders / health_reminders 是两张独立表，query_records 一张也不覆盖。
  家长问「今天要吃什么药」「下次吃药几点」「有没有到期的体检提醒」，
  小萌只能答「查不到」，或者拿 medication 记录（已经吃过的）硬凑一行。
  更危险的是把「提醒」当成「已经吃过」——提醒只是「该吃了」的清单。

判据：
  A 静态：工具定义 + 调度表 + 中文类型映射都在
  B 用药提醒：只列启用中的、带剂量频次、下次吃药时间给出「今天/明天」相对说法
  C 健康提醒：今天到期单独一组、窗口内 upcoming、过期的单列、已完成默认隐藏
  D 选项：include_completed / include_inactive / days 窗口生效
  E 负向：空库不声称「没有要吃的药」；别的宝宝的提醒不混进来；提醒不等于已服用（note 必须有这句）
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
chk("A1 工具定义存在", '"name": "query_reminders"' in src)
chk("A2 已挂调度表", '"query_reminders": _run_query_reminders' in src)
chk("A3 提醒类型有中文映射",
    '_REMINDER_TYPE_TEXT = {"checkup": "体检", "vaccine": "疫苗", "medication": "用药", "custom": "自定义"}' in src)
chk("A4 工具说明点明「提醒≠已服用」", "不代表已经吃过" in src)

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY, baby_id INTEGER,
    medication_name TEXT NOT NULL, dosage TEXT, reminder_time TEXT NOT NULL,
    repeat_interval INTEGER, is_active INTEGER, note TEXT, frequency TEXT, next_dose_time TEXT);
CREATE TABLE health_reminders (id INTEGER PRIMARY KEY, baby_id INTEGER, reminder_type TEXT NOT NULL,
    title TEXT NOT NULL, description TEXT, due_date TEXT NOT NULL, is_completed INTEGER,
    completed_date TEXT, note TEXT);
""")

from ai_tools import _run_query_reminders  # noqa: E402

TODAY = datetime.date.today()
def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")

# 用药：一条启用（下次今天 08:00）、一条停用
conn.execute("INSERT INTO medication_reminders (id,baby_id,medication_name,dosage,reminder_time,"
             "is_active,frequency,next_dose_time) VALUES (1,1,'维生素D','1 滴','08:00',1,'每日',?)",
             (TODAY.strftime("%Y-%m-%d") + " 08:00:00",))
conn.execute("INSERT INTO medication_reminders (id,baby_id,medication_name,dosage,reminder_time,"
             "is_active,frequency,next_dose_time) VALUES (2,1,'退热药','5ml','20:00',0,'按需',?)",
             ((TODAY + datetime.timedelta(days=1)).strftime("%Y-%m-%d") + " 20:00:00",))
# 健康提醒：今天到期、3 天后到期、已过期、已完成、窗口外
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (1,1,'checkup','六个月体检',?,0)", (d(0),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (2,1,'vaccine','百白破第二针',?,0)", (d(3),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (3,1,'custom','买奶粉',?,0)", (d(-5),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (4,1,'custom','称体重',?,1)", (d(-9),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (5,1,'custom','九个月体检',?,0)", (d(40),))
# 别的宝宝的提醒
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (9,2,'vaccine','别人的疫苗',?,0)", (d(1),))

# ---------- B 用药 ----------
r = _run_query_reminders({}, conn, 1)
chk("B1 返回成功且只列启用中的用药（停用的那条默认不出现）",
    r.get("success") is True and r["medication_count"] == 1
    and r["medications"][0]["medication_name"] == "维生素D", r.get("medications"))
med = r["medications"][0]
chk("B2 带剂量与频次", med["dosage"] == "1 滴" and med["frequency"] == "每日", med)
chk("B3 下次吃药时间给出「今天」相对说法", med["next_dose_day_phrase"] == "今天", med)
chk("B4 启用状态说人话", med["active_text"] == "启用中", med)

# ---------- C 健康提醒 ----------
chk("C1 今天到期的单列一组", r["due_today_count"] == 1
    and r["due_today"][0]["title"] == "六个月体检", r.get("due_today"))
chk("C2 今天到期的说「今天」", r["due_today"][0]["day_phrase"] == "今天", r["due_today"][0])
chk("C3 窗口内的进 upcoming（3 天后那针）",
    any(x["title"] == "百白破第二针" for x in r["upcoming"]), r.get("upcoming"))
chk("C4 3 天后说成「3 天后」",
    [x for x in r["upcoming"] if x["title"] == "百白破第二针"][0]["day_phrase"] == "3 天后", r["upcoming"])
chk("C5 过期的单列且不受 days 窗口限制", r["overdue_count"] == 1
    and r["overdue"][0]["title"] == "买奶粉", r.get("overdue"))
chk("C6 已完成默认隐藏，但计数还在", r["completed_count"] == 1
    and not any(x["title"] == "称体重" for x in r["upcoming"] + r["due_today"]), r.get("upcoming"))
chk("C7 窗口外的（40 天后）不进 upcoming",
    not any(x["title"] == "九个月体检" for x in r["upcoming"]), r.get("upcoming"))
chk("C8 提醒类型翻中文", r["due_today"][0]["reminder_type_text"] == "体检", r["due_today"][0])

# ---------- D 选项 ----------
chk("D1 include_inactive 能把停用的用药也带出来",
    _run_query_reminders({"include_inactive": True}, conn, 1)["medication_count"] == 2)
chk("D2 include_completed 能把已完成的带出来（迭代 17 起放在 completed 里）",
    any(x["title"] == "称体重" for x in _run_query_reminders({"include_completed": True}, conn, 1)["completed"]))
r2 = _run_query_reminders({"days": 60}, conn, 1)
chk("D3 days=60 时 40 天后的提醒会进来",
    any(x["title"] == "九个月体检" for x in r2["upcoming"]), r2.get("upcoming"))
chk("D4 days 非法值回落默认 7 天", _run_query_reminders({"days": -3}, conn, 1)["window_days"] == 7)
chk("D5 include_completed 传字符串 'false' 仍按 False 处理（不误当真）",
    not any(x["title"] == "称体重"
            for x in _run_query_reminders({"include_completed": "false"}, conn, 1)["completed"]))

# ---------- E 负向 ----------
chk("E1 note 明确「提醒只是清单、不等于已服用」", "不要把提醒当成已服用" in (r.get("note") or ""), r.get("note"))
chk("E2 过期提醒的 note 是「可能忘了打卡」而不是断言耽误",
    "可能只是忘了打卡" in (r.get("note") or "") and "不要直接说" in (r.get("note") or ""), r.get("note"))
chk("E3 别的宝宝的提醒不混进来",
    all("别人" not in x["title"] for x in r["upcoming"] + r["due_today"] + r["overdue"]))
empty = _run_query_reminders({}, conn, 77)
chk("E4 空库不声称「没有要吃的药」",
    empty.get("success") is True and empty["medication_count"] == 0
    and "不能据此说" in (empty.get("note") or ""), empty.get("note"))
chk("E5 两个开关传非法值明确报错（不静默当 False）",
    _run_query_reminders({"include_completed": {"x": 1}}, conn, 1).get("success") is False)

# 提醒 ≠ 记录：本工具不该从 medication_records 里捞数据
chk("E6 工具不读已服药记录表（避免把已完成当提醒）",
    "medication_records" not in src[src.index("def _run_query_reminders("):src.index("def _run_create_feeding_record(")])

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
