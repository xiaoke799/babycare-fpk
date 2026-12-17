#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能改能删体检/囟门/过敏史/ASQ/飞跃期」门禁。

背景（2026-12-16，0.0.6 迭代 11）：
  迭代 10 让这五类能查，但 update_record / delete_record 仍停在原来十四类。
  家长说「上次体检身高抄错了」「这个过敏已经好了」「ASQ 大运动分填反了」
  「飞跃期结束日忘了填」，小萌只能回「我改不了，你去页面改」——能查不能改，
  等于每类都要家长自己回去找。本轮补上，并且要处理两个真实坑：

  A. ASQ 的 total_score 是派生列（写入端 total = 五能区之和）。只改某一能区
     不重算，详情页会出现「五能区加起来 210、总分还写 225」。
     而 result 在写入端固定存 score_only（标准 ASQ-3 要按月龄常模判读，
     不该由记录工具下结论），所以 result 必须**不可改**，改它等于让模型替家长判读。
  B. allergy_history 的 allergen_type / allergen_name 都是 NOT NULL，
     清空会撞约束；fontanelle 状态是老库最容易写错的枚举。

判据：
  A 静态：五类都在 delete 枚举、update 字段表、且共用 _RECORD_TABLES
  B 体检：改身高体重头围，not null 日期；清空下次体检日落空串；非法 result 被拦
  C 囟门：改状态与尺寸；非法状态被拦；尺寸越界被拦
  D 过敏史：改成已缓解；过敏原名不能改空；非法类型/严重度被拦
  E ASQ：改能区后总分重算；显式传总分以传入为准；result 不可改；分数/月龄越界被拦
  F 飞跃期：改次数与结束日；次数越界被拦；删除生效
  G 负向：无 confirm 删不掉；跨宝宝改/删不到；未支持类型仍报错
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

NEW = ("checkup", "fontanelle", "allergy_history", "asq", "leap")

# ---------- A 静态 ----------
del_start = src.index('"name": "delete_record"')
del_seg = src[del_start:src.index('"name": "analyze_baby_data"', del_start)]
upd_seg = src[src.index('"name": "update_record"'):del_start]
for t in NEW:
    chk("A1 delete 枚举含 %s" % t, '"%s"' % t in del_seg, t)
    chk("A2 update 枚举含 %s" % t, '"%s"' % t in upd_seg, t)
    chk("A3 _RECORD_TABLES 有 %s" % t, '"%s": "' % t in src, t)
chk("A4 ASQ 字段表不含 result（不做临床判读）",
    "asq_result" not in src and '"result": ("result", "asq_result")' not in src)
chk("A5 ASQ 总分重算代码在位", 'record_type == "asq" and "total_score" not in changed' in src)

# ---------- 造内存库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE checkup_records (id INTEGER PRIMARY KEY, baby_id INTEGER, checkup_date TEXT NOT NULL,
    age_months INTEGER, height REAL, weight REAL, head_circumference REAL, doctor TEXT,
    hospital TEXT, result TEXT, advice TEXT, next_checkup_date TEXT, note TEXT);
CREATE TABLE fontanelle_records (id INTEGER PRIMARY KEY, baby_id INTEGER, check_date TEXT NOT NULL,
    anterior_size REAL, anterior_status TEXT, posterior_status TEXT, note TEXT);
CREATE TABLE allergy_history (id INTEGER PRIMARY KEY, baby_id INTEGER, allergen_type TEXT NOT NULL,
    allergen_name TEXT NOT NULL, reaction_detail TEXT, severity_level TEXT,
    first_occurrence_date TEXT, last_occurrence_date TEXT, diagnosis_method TEXT,
    diagnosed_by TEXT, management TEXT, status TEXT, note TEXT);
CREATE TABLE asq_screenings (id INTEGER PRIMARY KEY, baby_id INTEGER, screening_date TEXT NOT NULL,
    age_months INTEGER NOT NULL, communication_score INTEGER, gross_motor_score INTEGER,
    fine_motor_score INTEGER, problem_solving_score INTEGER, personal_social_score INTEGER,
    total_score INTEGER, result TEXT, note TEXT);
CREATE TABLE leap_records (id INTEGER PRIMARY KEY, baby_id INTEGER, leap_number INTEGER NOT NULL,
    start_date TEXT NOT NULL, end_date TEXT, is_completed INTEGER, note TEXT);
""")

from ai_tools import _run_update_record, _run_delete_record, _run_query_records  # noqa: E402

D = "2026-09-01"
conn.execute("INSERT INTO checkup_records (id,baby_id,checkup_date,age_months,height,weight,"
             "head_circumference,result,advice,next_checkup_date) VALUES (1,1,?,6,68.5,8.2,43.0,"
             "'normal','','')", (D,))
conn.execute("INSERT INTO fontanelle_records (id,baby_id,check_date,anterior_size,anterior_status,"
             "posterior_status) VALUES (1,1,?,1.5,'open','open')", (D,))
conn.execute("INSERT INTO allergy_history (id,baby_id,allergen_type,allergen_name,reaction_detail,"
             "severity_level,first_occurrence_date,status) VALUES (1,1,'food','鸡蛋','起疹',"
             "'moderate',?,'active')", (D,))
conn.execute("INSERT INTO asq_screenings (id,baby_id,screening_date,age_months,communication_score,"
             "gross_motor_score,fine_motor_score,problem_solving_score,personal_social_score,"
             "total_score,result) VALUES (1,1,?,6,40,45,50,35,55,225,'score_only')", (D,))
conn.execute("INSERT INTO leap_records (id,baby_id,leap_number,start_date,end_date,is_completed)"
             " VALUES (1,1,5,?,NULL,0)", (D,))
# 别的宝宝的体检
conn.execute("INSERT INTO checkup_records (id,baby_id,checkup_date,result) VALUES (9,2,?,'normal')", (D,))

# ---------- B 体检 ----------
r = _run_update_record({"record_type": "checkup", "record_id": 1,
                        "fields": {"height_cm": 70.2, "weight_kg": 8.6, "head_cm": 44.0}}, conn, 1)
row = dict(conn.execute("SELECT * FROM checkup_records WHERE id=1").fetchone())
chk("B1 改身高体重头围生效", r.get("success") is True and abs(row["height"] - 70.2) < 1e-6
    and abs(row["weight"] - 8.6) < 1e-6 and abs(row["head_circumference"] - 44.0) < 1e-6, row)
chk("B2 changed 里报出旧值与新值", r["changed"].get("height", {}).get("旧") == 68.5, r.get("changed"))
r2 = _run_update_record({"record_type": "checkup", "record_id": 1,
                         "fields": {"next_checkup_date": ""}}, conn, 1)
chk("B3 下次体检日可以清空（落空串不是 NULL）",
    r2.get("success") is True
    and conn.execute("SELECT next_checkup_date FROM checkup_records WHERE id=1").fetchone()[0] == "", r2)
# 迭代 12 修：下次体检日必然是**将来**的日期，之前的 date_optional 会把未来日期
# 一律判成「记录的是已发生的事」拦掉 —— 「下次体检约在明年 3 月」根本填不进去。
FUTURE = (datetime.date.today() + datetime.timedelta(days=100)).strftime("%Y-%m-%d")
r2b = _run_update_record({"record_type": "checkup", "record_id": 1,
                          "fields": {"next_checkup_date": FUTURE}}, conn, 1)
chk("B3b 下次体检日可以填将来的日期（它是预约，不是已发生的事）",
    r2b.get("success") is True
    and conn.execute("SELECT next_checkup_date FROM checkup_records WHERE id=1").fetchone()[0] == FUTURE, r2b)
chk("B3c 下次体检日给到十年以后被拦（手误年份）",
    _run_update_record({"record_type": "checkup", "record_id": 1,
                        "fields": {"next_checkup_date": "2062-01-01"}}, conn, 1).get("success") is False)
chk("B3d 体检日期本身仍不能填未来（那是已发生的事，负向对照）",
    _run_update_record({"record_type": "checkup", "record_id": 1,
                        "fields": {"checkup_date": FUTURE}}, conn, 1).get("success") is False)
chk("B4 体检结论翻中文（与查询口径一致）",
    _run_query_records({"record_type": "checkup"}, conn, 1)["records"][0]["result_text"] == "正常")
chk("B5 非法体检结论被拦",
    _run_update_record({"record_type": "checkup", "record_id": 1,
                        "fields": {"result": "great"}}, conn, 1).get("success") is False)
chk("B6 体检日期不能清空（NOT NULL）",
    _run_update_record({"record_type": "checkup", "record_id": 1,
                        "fields": {"checkup_date": ""}}, conn, 1).get("success") is False)

# ---------- C 囟门 ----------
r3 = _run_update_record({"record_type": "fontanelle", "record_id": 1,
                         "fields": {"anterior_status": "closed", "anterior_size": 0.2}}, conn, 1)
frow = dict(conn.execute("SELECT * FROM fontanelle_records WHERE id=1").fetchone())
chk("C1 改囟门状态与尺寸生效", r3.get("success") is True and frow["anterior_status"] == "closed"
    and abs(frow["anterior_size"] - 0.2) < 1e-6, frow)
chk("C2 查询里状态是中文（已闭合）",
    "已闭合" in _run_query_records({"record_type": "fontanelle"}, conn, 1)["records"][0]["anterior_status_text"])
chk("C3 非法囟门状态被拦",
    _run_update_record({"record_type": "fontanelle", "record_id": 1,
                        "fields": {"posterior_status": "shut"}}, conn, 1).get("success") is False)
chk("C4 囟门尺寸越界被拦（12cm 明显手误）",
    _run_update_record({"record_type": "fontanelle", "record_id": 1,
                        "fields": {"anterior_size": 12}}, conn, 1).get("success") is False)

# ---------- D 过敏史 ----------
r4 = _run_update_record({"record_type": "allergy_history", "record_id": 1,
                         "fields": {"status": "resolved", "severity_level": "mild",
                                    "last_occurrence_date": "2026-10-01"}}, conn, 1)
arow = dict(conn.execute("SELECT * FROM allergy_history WHERE id=1").fetchone())
chk("D1 改成已缓解 + 降级严重度 + 补最近发生日", r4.get("success") is True
    and arow["status"] == "resolved" and arow["severity_level"] == "mild"
    and arow["last_occurrence_date"] == "2026-10-01", arow)
rec = _run_query_records({"record_type": "allergy_history"}, conn, 1)["records"][0]
chk("D2 查询口径跟着变（已缓解 / 轻微）",
    rec["status_text"] == "已缓解" and rec["severity_level_text"] == "轻微", rec)
chk("D3 过敏原名不能改空（NOT NULL）",
    _run_update_record({"record_type": "allergy_history", "record_id": 1,
                        "fields": {"allergen_name": "  "}}, conn, 1).get("success") is False)
chk("D4 非法过敏原类型被拦",
    _run_update_record({"record_type": "allergy_history", "record_id": 1,
                        "fields": {"allergen_type": "cosmic"}}, conn, 1).get("success") is False)
chk("D5 非法严重程度被拦",
    _run_update_record({"record_type": "allergy_history", "record_id": 1,
                        "fields": {"severity_level": "fatal"}}, conn, 1).get("success") is False)

# ---------- E ASQ ----------
r5 = _run_update_record({"record_type": "asq", "record_id": 1,
                         "fields": {"gross_motor_score": 55}}, conn, 1)
arow = dict(conn.execute("SELECT * FROM asq_screenings WHERE id=1").fetchone())
chk("E1 改大运动分后总分重算（225-45+55=235）", r5.get("success") is True and arow["total_score"] == 235,
    arow)
chk("E2 changed 里能看到总分变化", r5["changed"].get("total_score", {}).get("旧") == 225, r5.get("changed"))
_run_update_record({"record_type": "asq", "record_id": 1,
                    "fields": {"communication_score": 20, "total_score": 200}}, conn, 1)
arow = dict(conn.execute("SELECT * FROM asq_screenings WHERE id=1").fetchone())
chk("E3 显式传总分时以传入为准（不被自动覆盖）",
    arow["total_score"] == 200 and arow["communication_score"] == 20, arow)
chk("E4 result 不可改（不在字段表里，改它被忽略并告知）",
    _run_update_record({"record_type": "asq", "record_id": 1,
                        "fields": {"result": "refer"}}, conn, 1).get("success") is False)
chk("E5 能区分数超上限被拦（61 > 60）",
    _run_update_record({"record_type": "asq", "record_id": 1,
                        "fields": {"fine_motor_score": 61}}, conn, 1).get("success") is False)
chk("E6 月龄越界被拦（67 > 66）",
    _run_update_record({"record_type": "asq", "record_id": 1,
                        "fields": {"age_months": 67}}, conn, 1).get("success") is False)
chk("E7 score_only 会翻成中文（不是原样透出编码）",
    _run_query_records({"record_type": "asq"}, conn, 1)["records"][0]["result_text"]
    == "仅记录原始分（未做临床判读）",
    _run_query_records({"record_type": "asq"}, conn, 1)["records"][0]["result_text"])

# ---------- F 飞跃期 ----------
r6 = _run_update_record({"record_type": "leap", "record_id": 1,
                         "fields": {"leap_number": 6, "end_date": "2026-10-05",
                                    "is_completed": True}}, conn, 1)
lrow = dict(conn.execute("SELECT * FROM leap_records WHERE id=1").fetchone())
chk("F1 改飞跃次数/结束日/完成状态", r6.get("success") is True and lrow["leap_number"] == 6
    and lrow["end_date"] == "2026-10-05" and lrow["is_completed"] == 1, lrow)
chk("F2 飞跃次数越界被拦（11）",
    _run_update_record({"record_type": "leap", "record_id": 1,
                        "fields": {"leap_number": 11}}, conn, 1).get("success") is False)
chk("F3 结束日清空回空串",
    _run_update_record({"record_type": "leap", "record_id": 1,
                        "fields": {"end_date": ""}}, conn, 1).get("success") is True
    and conn.execute("SELECT end_date FROM leap_records WHERE id=1").fetchone()[0] == "")

# ---------- G 负向 ----------
chk("G1 跨宝宝改不到（体检 id=9 属于宝宝 2）",
    _run_update_record({"record_type": "checkup", "record_id": 9,
                        "fields": {"height_cm": 60}}, conn, 1).get("success") is False)
chk("G2 跨宝宝删不到",
    _run_delete_record({"record_type": "checkup", "record_id": 9, "confirm": True}, conn, 1)
    .get("success") is False and conn.execute("SELECT COUNT(*) FROM checkup_records WHERE id=9").fetchone()[0] == 1)
chk("G3 无 confirm 删不掉",
    _run_delete_record({"record_type": "leap", "record_id": 1, "confirm": False}, conn, 1)
    .get("success") is False
    and conn.execute("SELECT COUNT(*) FROM leap_records WHERE id=1").fetchone()[0] == 1)
chk("G4 当前宝宝能删掉自己的体检记录",
    _run_delete_record({"record_type": "checkup", "record_id": 1, "confirm": True}, conn, 1)
    .get("success") is True
    and conn.execute("SELECT COUNT(*) FROM checkup_records WHERE id=1").fetchone()[0] == 0)
chk("G5 未支持的类型仍明确报错",
    _run_update_record({"record_type": "expense", "record_id": 1,
                        "fields": {"amount": 1}}, conn, 1).get("success") is False)

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
