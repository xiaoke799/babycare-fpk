#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能给小萌设提醒」门禁（create_reminder + 查空的跨表指路）。

背景（2026-12-16，0.0.6 迭代 13）：
  迭代 11 让小萌能查提醒、迭代 12 能改能删，但「新建提醒」一直是断的：
  extract-auto 的十一类事件记录里没有「提醒」（确认卡没有这种卡），
  update/delete 又只作用于已存在的行，所以家长说「帮我设个每天八点吃维生素 D 的提醒」
  只能回「你去提醒页加」。本轮补 create_reminder。

  另一处：家长嘴里的「体检」既可能指儿保体检（checkup_records），也可能指看病
  （health_records）。模型选错表时拿到的是 0 条，很容易直接回「没有记录」——
  这比报错更糟，家长会以为自己记漏了。现在空结果会带一句指路。

判据：
  A 静态：工具定义、调度表、include_create_records=False 时的注入特例（含负向：
        五个 create_*_record 仍然不注入）、字段校验复用 _UPDATE_FIELDS
  B 用药提醒：药名+时间落库、只给 next_dose_time 时补 reminder_time、
        缺时间报错、药名空白报错、is_active=false 落 0、同药同时间去重（fail+existing_id）、
        同药不同时间不算重复、跨类型字段被忽略并回报
  C 健康提醒：默认 custom、将来日期可填、过期日期也给相对说法、缺标题/缺到期日报错、
        十年外手算日期被拦、格式垃圾被拦、非法分类报中文候选、record_type 传错报错
  D 联动：新建归到当前宝宝（跨宝宝查不到）、新建后 query_reminders 读得到、
        新建后 update_record 改得动（同一套口径）
  E 查空指路：health 空 → 指向 checkup；checkup 空 → 指向 health；temperature 空 →
        指向 health；有数据时不出 hint；feeding 这类不该有的类型不塞 hint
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
chk("A1 create_reminder 工具定义存在", '"name": "create_reminder"' in src)
chk("A2 已挂调度表", '"create_reminder": _run_create_reminder' in src)
chk("A3 字段校验复用 _UPDATE_FIELDS（不另抄一套）",
    "spec = _UPDATE_FIELDS.get(record_type) or {}" in src
    and "_convert_update_value(kind, raw, key)" in src)
chk("A4 说明里点明「提醒≠已吃过」", "不代表已经吃过" in src)

from ai_tools import (  # noqa: E402
    _run_create_reminder, _run_query_reminders, _run_update_record,
    _run_query_records, get_tool_definitions,
)

tools = get_tool_definitions(baby_id=1, include_create_records=False)
names = {t["name"] for t in tools}
chk("A5 include_create_records=False 时 create_reminder 仍在（提醒没有确认卡通道）",
    "create_reminder" in names, sorted(names))
chk("A6 负向：五个 create_*_record 仍然不注入（记录必须走确认卡）",
    not any(n.startswith("create_") and n != "create_reminder" for n in names),
    sorted(n for n in names if n.startswith("create_")))
cr_tool = next((t for t in tools if t["name"] == "create_reminder"), {})
cr_props = (cr_tool.get("parameters") or {}).get("properties") or {}
chk("A7 参数表含两类必需字段",
    {"record_type", "medication_name", "reminder_time", "title", "due_date"} <= set(cr_props),
    sorted(cr_props))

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
CREATE TABLE health_records (id INTEGER PRIMARY KEY, baby_id INTEGER, record_date TEXT);
CREATE TABLE checkup_records (id INTEGER PRIMARY KEY, baby_id INTEGER, checkup_date TEXT);
CREATE TABLE temperature_records (id INTEGER PRIMARY KEY, baby_id INTEGER, measure_time TEXT,
    temperature REAL, is_fever INTEGER);
CREATE TABLE feeding_records (id INTEGER PRIMARY KEY, baby_id INTEGER, start_time TEXT);
""")

TODAY = datetime.date.today()
TODAY_S = TODAY.strftime("%Y-%m-%d")


def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")


def med_row(i):
    return dict(conn.execute("SELECT * FROM medication_reminders WHERE id=?", (i,)).fetchone())


def hr_row(i):
    return dict(conn.execute("SELECT * FROM health_reminders WHERE id=?", (i,)).fetchone())


# ---------- B 用药提醒 ----------
r = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                          "dosage": "400IU", "frequency": "每天一次", "reminder_time": "08:00"}, conn, 1)
chk("B1 药名+08:00 建成功", r.get("success") is True, r)
row = med_row(r.get("id"))
chk("B2 纯时刻落到今天 08:00:00", row["reminder_time"] == TODAY_S + " 08:00:00", row["reminder_time"])
chk("B3 剂量/频次入库", row["dosage"] == "400IU" and row["frequency"] == "每天一次", row)
chk("B4 默认启用", row["is_active"] == 1, row["is_active"])
chk("B5 返回里带「这只是一个提醒」的 note", "不代表已经吃过" in (r.get("note") or ""), r.get("note"))

# 只给 next_dose_time
r2 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "退热药",
                           "next_dose_time": d(1) + " 20:00"}, conn, 1)
chk("B6 只给 next_dose_time 时用它在补 reminder_time",
    r2.get("success") is True and med_row(r2["id"])["reminder_time"] == d(1) + " 20:00:00",
    (r2, r2.get("id") and med_row(r2["id"])))
chk("B7 next_dose_time 给相对说法", r2.get("next_dose_day_phrase") == "明天", r2.get("next_dose_day_phrase"))

# 缺时间
r3 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "益生菌"}, conn, 1)
chk("B8 缺提醒时间必须报错（空提醒到点不响）",
    r3.get("success") is False and "提醒时间" in (r3.get("error") or ""), r3)

# 药名空白
r4 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "   ",
                           "reminder_time": "09:00"}, conn, 1)
chk("B9 药名空白被拦", r4.get("success") is False and "不能为空" in (r4.get("error") or ""), r4)

# is_active=false 落 0
r5 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "钙剂",
                           "reminder_time": "10:00", "is_active": "false"}, conn, 1)
chk("B10 is_active='false' 落 0（建出来就是停用）",
    r5.get("success") is True and med_row(r5["id"])["is_active"] == 0, (r5, r5.get("id") and med_row(r5["id"])))
r5b = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "钙剂2",
                            "reminder_time": "10:00", "is_active": "yes"}, conn, 1)
chk("B11 is_active='yes' 被拒（不是布尔值）", r5b.get("success") is False, r5b)

# 去重：同药同时间
r6 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                           "reminder_time": "08:00"}, conn, 1)
chk("B12 同药同时间重复创建被拦，并回已有 ID",
    r6.get("success") is False and r6.get("duplicate") is True and r6.get("existing_id") == r.get("id"), r6)
chk("B13 负向：同药不同时间不算重复",
    _run_create_reminder({"record_type": "medication_reminder", "medication_name": "维生素D",
                          "reminder_time": "12:00"}, conn, 1).get("success") is True)

# 跨类型字段被忽略并回报
r7 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "铁剂",
                           "reminder_time": "14:00", "title": "不该出现在这里", "due_date": d(1)}, conn, 1)
chk("B14 用药提醒里传 title/due_date 不报错但被忽略并回报",
    r7.get("success") is True and "title" in (r7.get("note") or "")
    and "due_date" in (r7.get("note") or ""), r7)

# 建的时候传 is_completed=true 不算数
r8 = _run_create_reminder({"record_type": "health_reminder", "title": "打疫苗",
                           "due_date": d(3), "is_completed": True}, conn, 1)
chk("B15 新建健康提醒不会被 is_completed=true 造成已完成",
    r8.get("success") is True and hr_row(r8["id"])["is_completed"] in (0, None),
    r8.get("id") and hr_row(r8.get("id")))

# ---------- C 健康提醒 ----------
c1 = _run_create_reminder({"record_type": "health_reminder", "title": "九个月体检", "due_date": d(30)}, conn, 1)
c1row = hr_row(c1["id"])
chk("C1 将来日期可建（30 天后）", c1.get("success") is True and c1row["due_date"] == d(30), (c1, c1row))
chk("C2 分类缺省 custom", c1row["reminder_type"] == "custom", c1row["reminder_type"])
chk("C3 相对说法给出「30 天后」", c1.get("day_phrase") == "30 天后", c1.get("day_phrase"))

c4 = _run_create_reminder({"record_type": "health_reminder", "title": "流感疫苗", "due_date": d(-1),
                           "reminder_type": "vaccine", "description": "带接种本"}, conn, 1)
chk("C5 过期日期也能建（补录待办），相对说法「昨天」",
    c4.get("success") is True and c4.get("day_phrase") == "昨天", c4)
chk("C6 分类与说明入库",
    hr_row(c4["id"])["reminder_type"] == "vaccine" and hr_row(c4["id"])["description"] == "带接种本")

c7 = _run_create_reminder({"record_type": "health_reminder", "title": "缺日期"}, conn, 1)
chk("C8 缺到期日必须报错", c7.get("success") is False and "到期日" in (c7.get("error") or ""), c7)

c9 = _run_create_reminder({"record_type": "health_reminder", "due_date": d(5)}, conn, 1)
chk("C9 缺标题必须报错", c9.get("success") is False and "标题" in (c9.get("error") or ""), c9)

c10 = _run_create_reminder({"record_type": "health_reminder", "title": "十年后",
                            "due_date": d(4000)}, conn, 1)
chk("C10 十年外的日期被拦（年份手误）", c10.get("success") is False and "合理范围" in (c10.get("error") or ""), c10)

c11 = _run_create_reminder({"record_type": "health_reminder", "title": "乱码日期",
                            "due_date": "下个月吧"}, conn, 1)
chk("C11 日期格式垃圾被拦", c11.get("success") is False and "格式" in (c11.get("error") or ""), c11)

c12 = _run_create_reminder({"record_type": "health_reminder", "title": "分类错",
                            "due_date": d(2), "reminder_type": "weird"}, conn, 1)
chk("C12 非法分类被拦且报中文候选",
    c12.get("success") is False and "体检" in (c12.get("error") or ""), c12)

c13 = _run_create_reminder({"record_type": "health", "title": "用错类型", "due_date": d(2)}, conn, 1)
chk("C13 record_type 传成记录类型 health 被拦",
    c13.get("success") is False and "record_type" in (c13.get("error") or ""), c13)

# ---------- D 联动 ----------
q_other = _run_query_reminders({"include_completed": True, "include_inactive": True}, conn, 2)
chk("D1 跨宝宝查不到（提醒归当前宝宝）",
    (q_other.get("medication_count") or 0) == 0
    and (q_other.get("due_today_count") or 0) == 0
    and (q_other.get("upcoming_count") or 0) == 0, q_other)

q = _run_query_reminders({"include_completed": True, "days": 40}, conn, 1)
chk("D2 建完 query_reminders 立刻读得到（九个月体检在 upcoming 里）",
    any(x["title"] == "九个月体检" for x in (q.get("upcoming") or []) + (q.get("due_today") or [])), q)

u = _run_update_record({"record_type": "medication_reminder", "record_id": r["id"],
                        "fields": {"reminder_time": "07:30", "dosage": "800IU"}}, conn, 1)
chk("D3 刚建好的提醒改得动（新建/修改同一套口径）",
    u.get("success") is True and med_row(r["id"])["dosage"] == "800IU"
    and med_row(r["id"])["reminder_time"] == TODAY_S + " 07:30:00", (u, med_row(r["id"])))

# 迭代 12 的真 bug（本轮门禁撞出来）：next_dose_time 用了「已发生的事」的口径，
# 「下次吃药改到明天 8 点」被判成未来时间拦掉——而这列本来就该是将来。
u2 = _run_update_record({"record_type": "medication_reminder", "record_id": r["id"],
                         "fields": {"next_dose_time": d(1) + " 08:00"}}, conn, 1)
chk("D4 update_record 能把 next_dose_time 改成明天（迭代 12 的 bug 回归）",
    u2.get("success") is True and med_row(r["id"])["next_dose_time"] == d(1) + " 08:00:00",
    (u2, med_row(r["id"])["next_dose_time"]))
u3 = _run_update_record({"record_type": "medication_reminder", "record_id": r["id"],
                         "fields": {"next_dose_time": ""}}, conn, 1)
chk("D5 负向：next_dose_time 仍然可以清空（放宽将来不等于不能清）",
    u3.get("success") is True and med_row(r["id"])["next_dose_time"] == "",
    (u3, med_row(r["id"])["next_dose_time"]))
u4 = _run_update_record({"record_type": "medication_reminder", "record_id": r["id"],
                         "fields": {"next_dose_time": d(4000)}}, conn, 1)
chk("D6 负向：十年外的时间仍然被拦（放宽不是放任意远）",
    u4.get("success") is False and "合理范围" in (u4.get("error") or ""), u4)

# 提醒时间也要能是将来（「明天八点提醒我吃退烧药」）
r9 = _run_create_reminder({"record_type": "medication_reminder", "medication_name": "退烧药",
                           "reminder_time": d(1) + " 08:00"}, conn, 1)
chk("D7 reminder_time 允许给将来的具体时间（明天八点）",
    r9.get("success") is True and med_row(r9["id"])["reminder_time"] == d(1) + " 08:00:00",
    (r9, r9.get("id") and med_row(r9.get("id"))))

# ---------- E 查空的跨表指路 ----------
e1 = _run_query_records({"record_type": "health", "days": 7}, conn, 1)
chk("E1 health 查空时指向 checkup",
    e1.get("success") is True and e1.get("count") == 0 and "checkup" in (e1.get("hint") or ""), e1)

conn.execute("INSERT INTO health_records (id, baby_id, record_date) VALUES (1, 1, ?)", (TODAY_S,))
e2 = _run_query_records({"record_type": "health", "days": 7}, conn, 1)
chk("E2 负向：health 有数据时不出 hint（不搅局）", e2.get("count") == 1 and not e2.get("hint"), e2)

e3 = _run_query_records({"record_type": "checkup"}, conn, 1)
chk("E3 checkup 查空时指向 health",
    e3.get("success") is True and e3.get("count") == 0 and "health" in (e3.get("hint") or ""), e3)

e4 = _run_query_records({"record_type": "temperature", "days": 7}, conn, 1)
chk("E4 temperature 查空时指向健康档案",
    e4.get("success") is True and "health" in (e4.get("hint") or ""), e4)

e5 = _run_query_records({"record_type": "feeding", "days": 7}, conn, 1)
chk("E5 负向：feeding 查空不塞 hint", e5.get("success") is True and not e5.get("hint"), e5)

# ---------- 汇总 ----------
print("\n%d/%d 通过" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("失败：" + "；".join(FAILED))
    sys.exit(1)
