#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能查辅食添加史 / 体检 / 囟门 / 过敏史 / ASQ / 飞跃期」+「各象限还差几颗牙」门禁。

背景（2026-12-16，0.0.6 迭代 10）：
  A. query_records 的 table_map 只有 13 类，发育/健康那一侧还剩 6 张有数据的表没接：
     solid_food_records（辅食添加史）、checkup_records（体检）、fontanelle_records（囟门）、
     allergy_history（已确认过敏史）、asq_screenings（ASQ 发育筛查）、leap_records（飞跃期）。
     家长问「第一次吃鸡蛋是什么时候」「上次体检医生怎么说」「上次 ASQ 多少分」只能听
     「不支持的记录类型」。
  B. 这 6 类同样不是「近期活动」，套 days=7 会答「近 7 天没有」。
  C. 库值依旧是界面编码：food_category=vegetable、reaction=mild、
     severity_level=anaphylaxis、result=refer、anterior_status=closed，
     直接给模型会被念错或翻错（refer 会被说成「推荐」）。
  D. query_teeth_summary 已有 by_quadrant，但「上牙还差几颗」要模型自己从名单里按象限数，
     容易数错，补 missing_by_quadrant。

判据：
  A 静态：6 类都在 enum / table_map / history_types，且有 row 适配器接线
  B 功能：6 类都能查，几百天前的档案照样返回，time_scope 标「全部历史」
  C 口径：分类/反应/结论/状态都翻成中文；未知取值原样透出而不是丢掉
  D 负向：普通类型仍受 days 限制；limit 生效；跨宝宝隔离；不认识的类型仍报错
  E 出牙：missing_by_quadrant 与 missing_teeth 能对上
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

NEW_TYPES = {
    "solid_food": ("solid_food_records", "first_try_date"),
    "checkup": ("checkup_records", "checkup_date"),
    "fontanelle": ("fontanelle_records", "check_date"),
    "allergy_history": ("allergy_history", "first_occurrence_date"),
    "asq": ("asq_screenings", "screening_date"),
    "leap": ("leap_records", "start_date"),
}

# ---------- A 静态 ----------
schema = src[src.index('"name": "query_records"'):src.index('"name": "query_vaccine_summary"')]
impl = src[src.index("def _run_query_records("):src.index("def _run_query_vaccine_summary(")]
for t, (tbl, col) in NEW_TYPES.items():
    chk("A1 enum 含 %s" % t, '"%s"' % t in schema, t)
    chk("A2 table_map 指向 %s.%s" % (tbl, col), '"%s": ("%s", "%s")' % (t, tbl, col) in impl, t)
    chk("A3 %s 在 history_types（长期档案）" % t, t in impl.split("history_types = ")[1].split("}")[0], t)
for fn in ("_solid_food_row_for_ai", "_checkup_row_for_ai", "_fontanelle_row_for_ai",
           "_allergy_history_row_for_ai", "_asq_row_for_ai", "_leap_row_for_ai"):
    chk("A4 适配器 %s 已接线" % fn, ("elif record_type ==" in impl and fn in impl))

# ---------- 造内存库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE feeding_records (id INTEGER PRIMARY KEY, baby_id INTEGER, start_time TEXT, feeding_type TEXT);
CREATE TABLE solid_food_records (id INTEGER PRIMARY KEY, baby_id INTEGER, food_name TEXT,
    food_category TEXT, first_try_date TEXT, amount TEXT, reaction TEXT, reaction_detail TEXT,
    is_favorite INTEGER, note TEXT);
CREATE TABLE checkup_records (id INTEGER PRIMARY KEY, baby_id INTEGER, checkup_date TEXT,
    age_months INTEGER, height REAL, weight REAL, head_circumference REAL, doctor TEXT,
    hospital TEXT, result TEXT, advice TEXT, next_checkup_date TEXT, note TEXT);
CREATE TABLE fontanelle_records (id INTEGER PRIMARY KEY, baby_id INTEGER, check_date TEXT,
    anterior_size REAL, anterior_status TEXT, posterior_status TEXT, note TEXT);
CREATE TABLE allergy_history (id INTEGER PRIMARY KEY, baby_id INTEGER, allergen_type TEXT,
    allergen_name TEXT, reaction_detail TEXT, severity_level TEXT, first_occurrence_date TEXT,
    last_occurrence_date TEXT, diagnosis_method TEXT, diagnosed_by TEXT, management TEXT,
    status TEXT, note TEXT);
CREATE TABLE asq_screenings (id INTEGER PRIMARY KEY, baby_id INTEGER, screening_date TEXT,
    age_months INTEGER, communication_score INTEGER, gross_motor_score INTEGER,
    fine_motor_score INTEGER, problem_solving_score INTEGER, personal_social_score INTEGER,
    total_score INTEGER, result TEXT, note TEXT);
CREATE TABLE leap_records (id INTEGER PRIMARY KEY, baby_id INTEGER, leap_number INTEGER,
    start_date TEXT, end_date TEXT, is_completed INTEGER, note TEXT);
CREATE TABLE teething_records (id INTEGER PRIMARY KEY, baby_id INTEGER, tooth_name TEXT,
    erupt_date TEXT, position TEXT, side TEXT, note TEXT, tooth_code TEXT);
""")

from ai_tools import _run_query_records, _run_query_teeth_summary  # noqa: E402

NOW = datetime.datetime.now().replace(microsecond=0)
old = (NOW - datetime.timedelta(days=400)).strftime("%Y-%m-%d")
recent = (NOW - datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")

conn.execute("INSERT INTO feeding_records (id,baby_id,start_time,feeding_type) VALUES (1,1,?,'bottle')", (old + " 09:00:00",))
conn.execute("INSERT INTO feeding_records (id,baby_id,start_time,feeding_type) VALUES (2,1,?,'bottle')", (recent,))
conn.execute("INSERT INTO solid_food_records (id,baby_id,food_name,food_category,first_try_date,amount,"
             "reaction,reaction_detail,is_favorite,note) VALUES (1,1,'蛋黄','vegetable',?,'半个','mild','嘴边红',1,'')", (old,))
conn.execute("INSERT INTO solid_food_records (id,baby_id,food_name,food_category,first_try_date,amount,"
             "reaction,reaction_detail,is_favorite,note) VALUES (2,2,'南瓜','fruit',?,'','none','',0,'别的宝宝')", (old,))
conn.execute("INSERT INTO checkup_records (id,baby_id,checkup_date,age_months,height,weight,result,advice)"
             " VALUES (1,1,?,6,68.5,8.2,'abnormal','补铁')", (old,))
conn.execute("INSERT INTO fontanelle_records (id,baby_id,check_date,anterior_size,anterior_status,"
             "posterior_status) VALUES (1,1,?,1.5,'closing','closed')", (old,))
conn.execute("INSERT INTO allergy_history (id,baby_id,allergen_type,allergen_name,reaction_detail,"
             "severity_level,first_occurrence_date,status) VALUES (1,1,'food','鸡蛋','全身荨麻疹',"
             "'anaphylaxis',?,'active')", (old,))
conn.execute("INSERT INTO asq_screenings (id,baby_id,screening_date,age_months,communication_score,"
             "gross_motor_score,fine_motor_score,problem_solving_score,personal_social_score,"
             "total_score,result) VALUES (1,1,?,6,40,45,50,35,55,225,'refer')", (old,))
conn.execute("INSERT INTO leap_records (id,baby_id,leap_number,start_date,end_date,is_completed)"
             " VALUES (1,1,5,?,NULL,0)", (old,))
for code in ("51", "61", "71", "81"):
    conn.execute("INSERT INTO teething_records (baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
                 " VALUES (1,'中切牙',?,'','','',?)", (old, code))

# ---------- B 功能 ----------
for t in NEW_TYPES:
    r = _run_query_records({"record_type": t, "days": 7}, conn, 1)
    chk("B1 %s 能查且不受 days 限制" % t, r.get("success") is True and r.get("count") == 1, r)
    chk("B2 %s 标「全部历史」" % t, "全部历史" in (r.get("time_scope") or ""), r.get("time_scope"))

# ---------- C 口径 ----------
sf = _run_query_records({"record_type": "solid_food"}, conn, 1)["records"][0]
chk("C1 辅食分类翻中文（vegetable → 蔬菜）", sf["food_category_text"] == "蔬菜", sf["food_category_text"])
chk("C2 辅食反应翻中文（mild → 轻微反应）", sf["reaction_text"] == "轻微反应", sf["reaction_text"])
chk("C3 是否常吃说人话", sf["favorite_text"] == "常吃", sf["favorite_text"])
ck = _run_query_records({"record_type": "checkup"}, conn, 1)["records"][0]
chk("C4 体检结论翻中文（abnormal → 异常）", ck["result_text"] == "异常", ck["result_text"])
fn = _run_query_records({"record_type": "fontanelle"}, conn, 1)["records"][0]
chk("C5 囟门状态翻中文", fn["anterior_status_text"] == "正在闭合" and fn["posterior_status_text"] == "已闭合", fn)
ah = _run_query_records({"record_type": "allergy_history"}, conn, 1)["records"][0]
chk("C6 过敏原类型翻中文（food → 食物）", ah["allergen_type_text"] == "食物", ah["allergen_type_text"])
chk("C7 严重程度翻中文（anaphylaxis → 过敏性休克）",
    ah["severity_level_text"] == "过敏性休克", ah["severity_level_text"])
chk("C8 过敏史状态翻中文（active → 仍存在）", ah["status_text"] == "仍存在", ah["status_text"])
asq = _run_query_records({"record_type": "asq"}, conn, 1)["records"][0]
chk("C9 ASQ 结论翻中文（refer → 建议转诊）", asq["result_text"] == "建议转诊", asq["result_text"])
chk("C10 ASQ 五个能区收成中文键",
    asq["areas"].get("大运动") == 45 and asq["areas"].get("沟通") == 40, asq["areas"])
lp = _run_query_records({"record_type": "leap"}, conn, 1)["records"][0]
chk("C11 飞跃次数说成「第 5 次飞跃」", lp["leap_text"] == "第 5 次飞跃", lp["leap_text"])
chk("C12 没记结束日期时说「进行中」", "进行中" in lp["state_text"], lp["state_text"])

# 未知取值要原样透出，不能变成空串（老库/新枚举不该让模型什么都看不到）
conn.execute("INSERT INTO solid_food_records (id,baby_id,food_name,food_category,first_try_date,"
             "reaction) VALUES (9,1,'奇特食物','weird_category',?,'unknown')", (old,))
weird = [x for x in _run_query_records({"record_type": "solid_food", "limit": 100}, conn, 1)["records"]
         if x["id"] == 9][0]
chk("C13 未知分类原样透出（不吞成空串）", weird["food_category_text"] == "weird_category", weird)

# ---------- D 负向 ----------
r_f = _run_query_records({"record_type": "feeding", "days": 7}, conn, 1)
chk("D1 普通类型仍按 days 过滤（400 天前的喂养查不到）", r_f.get("count") == 1, r_f.get("count"))
chk("D2 普通类型 time_scope 带自然日区间（迭代 29）", "近 7 个日历日" in (r_f.get("time_scope") or ""), r_f.get("time_scope"))
chk("D3 档案类 limit 仍生效",
    _run_query_records({"record_type": "solid_food", "limit": 1}, conn, 1).get("count") == 1)
chk("D4 跨宝宝查不到别人的辅食", _run_query_records({"record_type": "solid_food"}, conn, 3).get("count") == 0)
chk("D5 不认识的类型仍明确报错",
    _run_query_records({"record_type": "expense"}, conn, 1).get("success") is False)

# ---------- E 出牙按象限 ----------
summ = _run_query_teeth_summary({}, conn, 1)
chk("E1 missing_by_quadrant 存在且总数与名单一致",
    sum(summ["missing_by_quadrant"].values()) == len(summ["missing_teeth"]),
    (summ["missing_by_quadrant"], len(summ["missing_teeth"])))
chk("E2 已长的中切牙不计入缺口（右上还差 3 颗：52/53/54/55 减去已长的 51 → 4 缺）",
    summ["missing_by_quadrant"].get("右上") == 4, summ["missing_by_quadrant"])

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
