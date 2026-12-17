#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提醒窗口门禁（迭代 17）：窗口外的提醒不许静默消失 + 做完的不算待办。

背景（2026-12-16，0.0.6 迭代 17）：
  ① `_run_query_reminders` 只把「0 ≤ 到期日 ≤ window_end」的未完成提醒放进
     upcoming，窗口外（默认 7 天以后）的直接丢掉，返回里一个字都没有。
     家长问「有没有体检提醒」「下次体检是哪天」时，模型只看见窗口内那部分，
     很自然答「没有提醒」——库里明明有一条下个月的体检。有记录、查得到、答得
     很确定，家长无从察觉，和迭代 16 修掉的「20 条当 20 次」是同一类错。
     现在窗口外的未完成提醒进 beyond_window / beyond_window_count，并附一句
     「不要只看窗口内就回没有」的 note。
  ② 已完成的提醒（done）以前被塞进 upcoming：include_completed=true 时连
     upcoming_count 都跟着涨，家长听到「窗口内还有 5 件要办」，其中 3 件早就
     打完了。现在完成项单独进 completed，待办只数没做的。

判据：
  A 静态：beyond_window / completed 字段在位；done 分支不再进 upcoming；
          工具描述与 SYSTEM_PROMPT 都写了这条口径
  B 窗口：默认 7 天时 30 天后的未完成提醒进 beyond_window 且 note 点名；
          days 调大后它进 upcoming、beyond_window 清空；
          负向——已完成的不进 beyond_window、别的宝宝的不进、days=365 时不给补助说明
  C 完成：默认不返回完成项；include_completed=true 时进 completed 而不进 upcoming；
          upcoming_count 不因 include_completed 变化；completed_count 恒为库里完成条数
  D 回归：过期不受窗口限制、用药提醒照旧、空库只说「还没设过提醒」、
          今天到期进 due_today、days=0 回落 7 天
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
chk("A1 beyond_window 两个字段都在返回里",
    '"beyond_window": later[:5],' in src and '"beyond_window_count": len(later),' in src)
chk("A2 有「窗口外单独收集」的分支（不是直接丢掉）",
    "later.append(item)" in src and "静默" in src)
chk("A3 已完成分支改为进 completed 并 continue（不再落进 upcoming）",
    "completed.append(item)" in src
    and "if done:\n            # 已完成不是「待办」" in src)
chk("A4 工具描述写了 beyond_window 口径",
    "beyond_window" in src.split('"name": "query_reminders"')[1].split('"name": "create_reminder"')[0])
chk("A5 SYSTEM_PROMPT 第 11 条写了 beyond_window 与「不要答没有提醒」",
    "beyond_window" in engine and "不要因为窗口内没有就答「没有提醒」" in engine)

from ai_tools import _run_query_reminders  # noqa: E402

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    medication_name TEXT NOT NULL, dosage TEXT DEFAULT '', reminder_time TEXT NOT NULL,
    repeat_interval TEXT DEFAULT '', frequency TEXT DEFAULT '', next_dose_time TEXT DEFAULT '',
    is_active INTEGER DEFAULT 1, note TEXT DEFAULT '', created_at TEXT DEFAULT '');
CREATE TABLE health_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    reminder_type TEXT NOT NULL, title TEXT NOT NULL, description TEXT DEFAULT '',
    due_date TEXT NOT NULL, is_completed INTEGER DEFAULT 0, completed_date TEXT DEFAULT '',
    note TEXT DEFAULT '', created_at TEXT DEFAULT '');
""")

TODAY = datetime.date.today()


def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")


ROWS = [
    # baby, type, title, due_offset, done
    (1, "checkup", "六个月体检", 30, 0),
    (1, "vaccine", "乙肝第三针", 3, 0),
    (1, "checkup", "三个月体检", -20, 0),
    (1, "custom", "疫苗加强针", 100, 0),
    (1, "custom", "补打水痘", 30, 1),
    (1, "custom", "涂氟", 2, 1),
    (1, "custom", "今天打卡", 0, 0),
    (2, "checkup", "别人家的体检", 4, 0),
]
for b, t, title, off, done in ROWS:
    conn.execute("INSERT INTO health_reminders (baby_id, reminder_type, title, due_date, is_completed) "
                 "VALUES (?,?,?,?,?)", (b, t, title, d(off), done))
conn.execute("INSERT INTO medication_reminders (baby_id, medication_name, dosage, reminder_time, "
             "frequency, is_active) VALUES (1, '维生素 D', '400IU', ?, '每天一次', 1)",
             (TODAY.strftime("%Y-%m-%d") + " 08:00:00",))
conn.commit()

BASE = {"window_days": 7, "window_end": d(7), "medication_count": 1,
        "due_today_count": 1, "overdue_count": 1, "upcoming_count": 2}

r = _run_query_reminders({}, conn, 1)
chk("B1 默认 7 天：窗口内 1 条待办 + 今天 1 条，窗口外 2 条单列",
    r.get("upcoming_count") == 1 and r.get("due_today_count") == 1
    and r.get("beyond_window_count") == 2, r)
titles = [x["title"] for x in r.get("beyond_window") or []]
chk("B2 30 天后的体检在 beyond_window 里，带「30 天后」与标题",
    "六个月体检" in titles
    and any(x.get("day_phrase") == "30 天后" for x in r["beyond_window"]), r.get("beyond_window"))
note = r.get("note") or ""
chk("B3 note 明说窗口外还有几条、点名最近一条、劝不要答「没有」",
    "窗口之外" in note and "六个月体检" in note and "不要只看窗口内就回「没有」" in note, note)

r = _run_query_reminders({"days": 60}, conn, 1)
chk("B4 days=60：六个体检进窗口内待办，beyond_window 只剩 100 天那条",
    r.get("upcoming_count") == 2 and r.get("beyond_window_count") == 1
    and [x["title"] for x in r["beyond_window"]] == ["疫苗加强针"], r)

r = _run_query_reminders({"days": 365}, conn, 1)
chk("B5 负向：窗口够大时 beyond_window 为空、不再给那段补助说明",
    r.get("beyond_window_count") == 0 and "窗口之外" not in (r.get("note") or ""), r.get("note"))

r = _run_query_reminders({}, conn, 1)
all_titles = [x["title"] for k in ("due_today", "overdue", "upcoming", "beyond_window", "completed")
              for x in (r.get(k) or [])]
chk("B6 负向：已完成的「补打水痘」（30 天后）不进 beyond_window",
    "补打水痘" not in [x["title"] for x in r["beyond_window"]], r.get("beyond_window"))
chk("B7 负向：另一个宝宝的提醒不出现在任何分组",
    "别人家的体检" not in all_titles, all_titles)

# ---------- C 完成项不是待办 ----------
r = _run_query_reminders({}, conn, 1)
chk("C1 默认不返回完成项，completed 为空、completed_count 仍是 2",
    (r.get("completed") or []) == [] and r.get("completed_count") == 2, r.get("completed"))

r_c = _run_query_reminders({"include_completed": True}, conn, 1)
comp_titles = [x["title"] for x in r_c.get("completed") or []]
up_titles = [x["title"] for x in r_c.get("upcoming") or []]
chk("C2 include_completed=true：完成项在 completed 里",
    set(comp_titles) == {"补打水痘", "涂氟"}, comp_titles)
chk("C3 负向：完成项不混进 upcoming（旧写法会混进来）",
    not ({"补打水痘", "涂氟"} & set(up_titles)), up_titles)
chk("C4 负向：upcoming_count 不因 include_completed 变多",
    r_c.get("upcoming_count") == 1, r_c.get("upcoming_count"))

# ---------- D 回归 ----------
r = _run_query_reminders({"days": 1}, conn, 1)
chk("D1 过期提醒不受窗口限制（days=1 时 20 天前那条仍在 overdue）",
    r.get("overdue_count") == 1 and r["overdue"][0]["title"] == "三个月体检", r.get("overdue"))
chk("D2 今天到期的进 due_today", r.get("due_today_count") == 1
    and r["due_today"][0]["title"] == "今天打卡"
    and r["due_today"][0]["day_phrase"] == "今天", r.get("due_today"))
chk("D3 用药提醒照旧（药名 / 每天几点）",
    r.get("medication_count") == 1
    and r["medications"][0]["reminder_time_text"] == "每天 08:00", r.get("medications"))

r = _run_query_reminders({"days": 0}, conn, 1)
chk("D4 days=0 回落 7 天（窗口与 beyond_window 都按 7 算）",
    r.get("window_days") == 7 and r.get("beyond_window_count") == 2, r.get("window_days"))

empty = sqlite3.connect(":memory:")
empty.row_factory = sqlite3.Row
empty.executescript("""
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    medication_name TEXT NOT NULL, reminder_time TEXT NOT NULL, is_active INTEGER DEFAULT 1);
CREATE TABLE health_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    reminder_type TEXT NOT NULL, title TEXT NOT NULL, due_date TEXT NOT NULL, is_completed INTEGER DEFAULT 0);
""")
r = _run_query_reminders({}, empty, 1)
chk("D5 空库：只说「还没设过提醒」，不给 beyond_window 说明、不声称没有事要办",
    r.get("beyond_window_count") == 0 and "库里还没有任何提醒记录" in (r.get("note") or "")
    and "窗口之外" not in (r.get("note") or ""), r)

print()
print("通过 %d / 共 %d" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("失败：" + "；".join(FAILED))
    sys.exit(1)
