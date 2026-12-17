#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能改能删提醒」门禁（update_record / delete_record 支持提醒）。

背景（2026-12-16，0.0.6 迭代 12）：
  迭代 11 让小萌能查提醒（query_reminders），但改、删仍停在原十九类。
  「明天那针改到后天」「这个体检提醒我去了」「药吃完了把提醒停掉」「这条删掉」
  只能回「你去提醒页改」。

判据：
  A 静态：两张提醒表进了改/删的白名单；**没有**混进 query_records 的类型白名单
  B 用药提醒：改剂量/频次/下次吃药时间生效；停用写 0；药名改空被拦；is_active 传字符串被拦
  C 健康提醒：标记完成 → is_completed=1 且完成日期=今天；撤回 → 0 且完成日期清掉；
    到期日可以给将来的日期（提醒本来就是未来的事）；到期日/标题/类型非法被拦
  D 跨宝宝：别的宝宝的提醒改不到、删不掉
  E 删除：不传 confirm / confirm 传字符串都删不掉；confirm=true 才真删；删不存在的报错
  F 联动：改完 query_reminders 读到的值跟着变；标记完成后默认分组里不再出现但计数 +1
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
chk("A1 提醒表单独登记（不进日常记录表映射）",
    '_REMINDER_TABLES: Dict[str, str] = {' in src
    and '"medication_reminder": "medication_reminders"' in src
    and '"health_reminder": "health_reminders"' in src)
chk("A2 改/删共用 _WRITE_TABLES", "_WRITE_TABLES: Dict[str, str] = {**_RECORD_TABLES, **_REMINDER_TABLES}" in src
    and "table = _WRITE_TABLES[record_type]" in src
    and "table_map = _WRITE_TABLES" in src)
chk("A3 三个工具的 record_type 枚举都含提醒（update/delete/create_reminder）",
    src.count('"medication_reminder", "health_reminder"]') == 3,
    src.count('"medication_reminder", "health_reminder"]'))
chk("A4 完成日期派生写进注释/实现", 'if record_type == "health_reminder" and "is_completed" in changed' in src)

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

import ai_tools  # noqa: E402
from ai_tools import _run_query_reminders, _run_update_record, _run_delete_record  # noqa: E402

TODAY = datetime.date.today()
TODAY_S = TODAY.strftime("%Y-%m-%d")


def d(n):
    return (TODAY + datetime.timedelta(days=n)).strftime("%Y-%m-%d")


# 提醒没混进 query_records 的类型白名单（负向对照：日常查询不能被提醒污染）
chk("A5 _RECORD_TABLES 里没有提醒类型（日常查询白名单未污染）",
    "medication_reminder" not in ai_tools._RECORD_TABLES
    and "health_reminder" not in ai_tools._RECORD_TABLES,
    sorted(ai_tools._RECORD_TABLES))
chk("A6 _WRITE_TABLES 里两类都在", {"medication_reminder", "health_reminder"} <= set(ai_tools._WRITE_TABLES))

# 用药提醒：id=1 启用、id=2 停用；健康提醒：id=1 体检今天到期、id=2 疫苗 3 天后
conn.execute("INSERT INTO medication_reminders (id,baby_id,medication_name,dosage,reminder_time,"
             "is_active,frequency,next_dose_time) VALUES (1,1,'维生素D','1 滴','08:00',1,'每日',?)",
             (TODAY_S + " 08:00:00",))
conn.execute("INSERT INTO medication_reminders (id,baby_id,medication_name,dosage,reminder_time,"
             "is_active,frequency,next_dose_time) VALUES (2,1,'退热药','5ml','20:00',0,'按需','')")
conn.execute("INSERT INTO medication_reminders (id,baby_id,medication_name,dosage,reminder_time,"
             "is_active) VALUES (3,2,'别人的药','3ml','09:00',1)")
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (1,1,'checkup','六个月体检',?,0)", (d(0),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (2,1,'vaccine','百白破第二针',?,0)", (d(3),))
conn.execute("INSERT INTO health_reminders (id,baby_id,reminder_type,title,due_date,is_completed)"
             " VALUES (4,2,'vaccine','别人的疫苗',?,0)", (d(1),))


def med(i=1):
    return dict(conn.execute("SELECT * FROM medication_reminders WHERE id=?", (i,)).fetchone())


def hlt(i=1):
    return dict(conn.execute("SELECT * FROM health_reminders WHERE id=?", (i,)).fetchone())


# ---------- B 用药提醒 ----------
r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"dosage": "2 滴", "frequency": "隔日",
                                   "next_dose_time": TODAY_S + " 20:30"}}, conn, 1)
chk("B1 改剂量/频次/下次吃药时间生效",
    r.get("success") is True and med()["dosage"] == "2 滴"
    and med()["frequency"] == "隔日"
    and med()["next_dose_time"].startswith(TODAY_S + " 20:30"), (r, med()))
chk("B2 changed 里报旧值与新值", r["changed"].get("dosage", {}).get("旧") == "1 滴", r.get("changed"))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"reminder_time": "09:15"}}, conn, 1)
chk("B3 改提醒时间生效（只给 HH:MM 也认，落今天）",
    r.get("success") is True and med()["reminder_time"].startswith(TODAY_S + " 09:15"),
    (r, med()["reminder_time"]))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"is_active": False}}, conn, 1)
chk("B4 停用用药提醒写 0（不是删记录）",
    r.get("success") is True and med()["is_active"] == 0 and med()["medication_name"] == "维生素D", (r, med()))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"medication_name": ""}}, conn, 1)
chk("B5 药名改空被拦（NOT NULL 列，负向对照）",
    r.get("success") is False and med()["medication_name"] == "维生素D", (r, med()))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"is_active": True}}, conn, 1)
chk("B6a 重新启用写回 1", r.get("success") is True and med()["is_active"] == 1, (r, med()))

# 负向对照：模型有时把布尔写成字符串/容器。'false' 必须落 0，
# 不能被 `1 if value else 0` 那种旧写法判成「有值即 True」把停用反成启用。
r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"is_active": "false"}}, conn, 1)
chk("B6b is_active 传字符串 'false' 落 0 而不是 1",
    r.get("success") is True and med()["is_active"] == 0, (r, med()))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"is_active": "yes"}}, conn, 1)
chk("B6c is_active 传无法识别的字符串被拒",
    r.get("success") is False and med()["is_active"] == 0, (r, med()))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"is_active": [1]}}, conn, 1)
chk("B6d is_active 传容器被拒（不落 '['1']' 这种值）",
    r.get("success") is False and med()["is_active"] == 0, (r, med()))

r = _run_update_record({"record_type": "medication_reminder", "record_id": 1,
                        "fields": {"brand": "某品牌"}}, conn, 1)
chk("B7 不存在的字段被忽略并告知，不写进 SQL",
    r.get("success") is False and "brand" in str(r.get("error")), r)

# ---------- C 健康提醒 ----------
r = _run_update_record({"record_type": "health_reminder", "record_id": 1,
                        "fields": {"is_completed": True}}, conn, 1)
chk("C1 标记完成：is_completed=1 且完成日期记今天",
    r.get("success") is True and hlt()["is_completed"] == 1
    and hlt()["completed_date"] == TODAY_S, (r, hlt()))

r = _run_update_record({"record_type": "health_reminder", "record_id": 1,
                        "fields": {"is_completed": False}}, conn, 1)
chk("C2 撤回完成：is_completed=0 且完成日期清掉（不留旧日期）",
    r.get("success") is True and hlt()["is_completed"] == 0
    and not hlt()["completed_date"], (r, hlt()))

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"due_date": d(30)}}, conn, 1)
chk("C3 到期日可以给将来的日期（提醒本就是未来的事）",
    r.get("success") is True and hlt(2)["due_date"] == d(30), (r, hlt(2)))

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"due_date": d(4000)}}, conn, 1)
chk("C4 到期日给到十年以后被拦（手误年份）",
    r.get("success") is False and hlt(2)["due_date"] == d(30), (r, hlt(2)))

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"due_date": ""}}, conn, 1)
chk("C5 到期日改空被拦（NOT NULL）", r.get("success") is False and hlt(2)["due_date"] == d(30), r)

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"title": "  "}}, conn, 1)
chk("C6 标题改空白被拦", r.get("success") is False and hlt(2)["title"] == "百白破第二针", r)

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"reminder_type": "checkupp"}}, conn, 1)
chk("C7 非法提醒类型被拦，报错里给中文候选",
    r.get("success") is False and "checkup（体检）" in str(r.get("error"))
    and hlt(2)["reminder_type"] == "vaccine", r)

r = _run_update_record({"record_type": "health_reminder", "record_id": 2,
                        "fields": {"reminder_type": "checkup", "title": "八个月体检",
                                   "description": "带疫苗本"}}, conn, 1)
chk("C8 改类型/标题/描述生效",
    r.get("success") is True and hlt(2)["reminder_type"] == "checkup"
    and hlt(2)["title"] == "八个月体检" and hlt(2)["description"] == "带疫苗本", (r, hlt(2)))

# ---------- D 跨宝宝 ----------
r = _run_update_record({"record_type": "health_reminder", "record_id": 4,
                        "fields": {"title": "被改了"}}, conn, 1)
chk("D1 别的宝宝的提醒改不到", r.get("success") is False and hlt(4)["title"] == "别人的疫苗", r)
r = _run_update_record({"record_type": "medication_reminder", "record_id": 3,
                        "fields": {"dosage": "999ml"}}, conn, 1)
chk("D2 别的宝宝的用药提醒改不到", r.get("success") is False and med(3)["dosage"] == "3ml", r)
r = _run_delete_record({"record_type": "health_reminder", "record_id": 4, "confirm": True}, conn, 1)
chk("D3 别的宝宝的提醒删不掉",
    r.get("success") is False and conn.execute(
        "SELECT COUNT(*) FROM health_reminders WHERE id=4").fetchone()[0] == 1, r)

# ---------- E 删除 ----------
r = _run_delete_record({"record_type": "medication_reminder", "record_id": 2}, conn, 1)
chk("E1 不传 confirm 删不掉", r.get("success") is False
    and conn.execute("SELECT COUNT(*) FROM medication_reminders WHERE id=2").fetchone()[0] == 1, r)
r = _run_delete_record({"record_type": "medication_reminder", "record_id": 2, "confirm": "false"}, conn, 1)
chk("E2 confirm 传字符串删不掉（'false' 不是 False）", r.get("success") is False
    and conn.execute("SELECT COUNT(*) FROM medication_reminders WHERE id=2").fetchone()[0] == 1, r)
r = _run_delete_record({"record_type": "medication_reminder", "record_id": 2, "confirm": True}, conn, 1)
chk("E3 confirm=true 才真删", r.get("success") is True
    and conn.execute("SELECT COUNT(*) FROM medication_reminders WHERE id=2").fetchone()[0] == 0, r)
r = _run_delete_record({"record_type": "medication_reminder", "record_id": 999, "confirm": True}, conn, 1)
chk("E4 删不存在的提醒报错而不是假装成功", r.get("success") is False, r)

# ---------- F 联动 query_reminders ----------
q = _run_query_reminders({"include_inactive": True}, conn, 1)
chk("F1 改完 query_reminders 读到新剂量与停用状态",
    any(m["medication_name"] == "维生素D" and m["dosage"] == "2 滴" and m["active_text"] == "已停用"
        for m in q["medications"]), q.get("medications"))

_run_update_record({"record_type": "health_reminder", "record_id": 2,
                    "fields": {"is_completed": True}}, conn, 1)
q2 = _run_query_reminders({}, conn, 1)
chk("F2 标记完成后默认分组里不再出现，但完成计数 +1",
    not any(x["title"] == "八个月体检" for x in q2["due_today"] + q2["upcoming"] + q2["overdue"])
    and q2["completed_count"] == 1, (q2.get("upcoming"), q2.get("completed_count")))

q3 = _run_query_reminders({"include_completed": True}, conn, 1)
# 迭代 17：完成项不再混进 upcoming（那样会被算成「还要做几件」），单独放 completed。
done = [x for x in q3["completed"] if x["id"] == 2]
chk("F3 include_completed 带出来时标记「已完成」",
    done and done[0]["status_text"] == "已完成", (q3.get("completed"), q3.get("upcoming")))
chk("F3b 负向：完成项不出现在待办分组里",
    not any(x["id"] == 2 for x in q3["upcoming"] + q3["due_today"] + q3["overdue"]), q3.get("upcoming"))

print("\n通过 %d 项，失败 %d 项" % (len(PASSED), len(FAILED)))
if FAILED:
    print("失败项：" + "、".join(FAILED))
sys.exit(1 if FAILED else 0)
