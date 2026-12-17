#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能答疫苗进度」+「疫苗/辅食记录能改能删」门禁。

背景（2026-12-16，0.0.6 迭代 10）：
  A. 疫苗问答此前只有 query_records 的 vaccine，它查的是 vaccine_details 的
     actual_date —— 只排了计划、还没打的针（actual_date 为空）压根不在结果里。
     家长问「下一针什么时候打」「是不是有针漏了」，小萌只能答「没查到」，
     等于把「还没打」当成「不存在」。而且历史上并存早期表 vaccines，
     自己写 SQL 选一张表还会漏数据。
     → 新增 query_vaccine_summary，走 vaccine_utils.merged_vaccinations 的统一合并口径。
  B. 疫苗和辅食添加史仍是「查得到改不了」：家长说「这针日期记错了」「鸡蛋其实严重过敏，
     不是轻微」，只能去页面改。→ update_record / delete_record 补 vaccine、solid_food。

判据：
  A 静态：工具定义 + 调度表 + 两个类型进 update/delete 枚举与字段表
  B 疫苗进度：两表合并去重、已接种/待接种分开、下一针取最早的未来一针、
    逾期单列且措辞是「可能漏记」而不是断言漏种、不良反应单列
  C 疫苗改删：改实际接种日/状态后进度跟着变、非法状态被拦、删除后 pending 消失
  D 辅食改删：改反应程度/分类后查询口径跟着变、非法分类被拦、删除生效
  E 负向：没有疫苗记录时不声称「一针没打」；跨宝宝改不到
"""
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
chk("A1 新增 query_vaccine_summary 工具定义", '"name": "query_vaccine_summary"' in src)
chk("A2 已挂到调度表", '"query_vaccine_summary": _run_query_vaccine_summary' in src)
chk("A3 走 vaccine_utils 合并口径（不自己写 SQL 选表）",
    "from vaccine_utils import merged_vaccinations" in src)
upd_start = src.index('"name": "update_record"')
upd_end = src.index('"name": "delete_record"', upd_start)
del_end = src.index('"name": "analyze_baby_data"', upd_end)
UPD, DEL = src[upd_start:upd_end], src[upd_end:del_end]
chk("A4 update_record 枚举含 vaccine/solid_food", '"vaccine"' in UPD and '"solid_food"' in UPD)
chk("A5 delete_record 枚举含 vaccine/solid_food", '"vaccine"' in DEL and '"solid_food"' in DEL)
chk("A6 疫苗只改现行表 vaccine_details", '"vaccine": "vaccine_details"' in src)
chk("A7 字段说明点名疫苗与辅食可改字段",
    "vaccine（疫苗）: vaccine_name" in UPD and "solid_food（辅食添加史）: food_name" in UPD)

# ---------- 造内存库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE vaccine_details (id INTEGER PRIMARY KEY, baby_id INTEGER, vaccine_name TEXT,
    vaccine_type TEXT, dose_number INTEGER, scheduled_date TEXT, actual_date TEXT, status TEXT,
    manufacturer TEXT, batch_number TEXT, hospital TEXT, doctor TEXT, injection_site TEXT,
    has_reaction INTEGER, reaction_detail TEXT, reaction_severity TEXT, next_dose_date TEXT,
    antibody_test_date TEXT, antibody_result TEXT, note TEXT);
CREATE TABLE vaccines (id INTEGER PRIMARY KEY, baby_id INTEGER, vaccine_name TEXT,
    vaccine_type TEXT, dose_number INTEGER, scheduled_date TEXT, actual_date TEXT,
    status TEXT, note TEXT);
CREATE TABLE solid_food_records (id INTEGER PRIMARY KEY, baby_id INTEGER, food_name TEXT,
    food_category TEXT, first_try_date TEXT, amount TEXT, reaction TEXT, reaction_detail TEXT,
    is_favorite INTEGER, note TEXT);
""")

from ai_tools import _run_query_vaccine_summary, _run_update_record, _run_delete_record, _run_query_records  # noqa: E402

TODAY = __import__("datetime").date.today()
def d(delta):
    return (TODAY + __import__("datetime").timedelta(days=delta)).strftime("%Y-%m-%d")

# details：已接种 2 针（其中 1 针有反应）、待接种 2 针（1 未来 1 逾期）
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status,has_reaction,reaction_detail)"
             " VALUES (1,1,'乙肝疫苗','free',1,?,?,'completed',0,'')", (d(-200), d(-200)))
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status,has_reaction,reaction_detail)"
             " VALUES (2,1,'百白破','free',1,?,?,'completed',1,'低烧一天')", (d(-100), d(-100)))
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status) VALUES (3,1,'百白破','free',2,?,NULL,'pending')", (d(20),))
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status) VALUES (4,1,'麻腮风','free',1,?,NULL,'pending')", (d(-15),))
# 早期表：只有这边有的一针（同名同剂次的那条要被 details 压掉）
conn.execute("INSERT INTO vaccines (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status) VALUES (1,1,'乙肝疫苗','free',2,?,?,'completed')",
             (d(-180), d(-180)))
conn.execute("INSERT INTO vaccines (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status) VALUES (2,1,'乙肝疫苗','free',1,?,'2020-01-01','completed')",
             (d(-999),))
# 别的宝宝的针
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,vaccine_type,dose_number,"
             "scheduled_date,actual_date,status) VALUES (9,2,'卡介苗','free',1,?,NULL,'pending')", (d(5),))

conn.execute("INSERT INTO solid_food_records (id,baby_id,food_name,food_category,first_try_date,"
             "reaction,reaction_detail,is_favorite,note) VALUES (1,1,'鸡蛋','other',?,'mild','嘴边红',0,'')", (d(-30),))

# ---------- B 疫苗进度 ----------
r = _run_query_vaccine_summary({}, conn, 1)
chk("B1 合并两表并去重（6 条 → 5 条，乙肝第 1 针以 details 为准）",
    r.get("success") is True and r["total_count"] == 5, r.get("total_count"))
chk("B2 已接种 3 针、待接种 2 针", r["vaccinated_count"] == 3 and r["pending_count"] == 2,
    (r["vaccinated_count"], r["pending_count"]))
chk("B3 下一针取最早的未来一针（百白破第 2 针，20 天后）",
    (r.get("next_dose") or {}).get("vaccine_name") == "百白破"
    and (r.get("next_dose") or {}).get("scheduled_date") == d(20), r.get("next_dose"))
chk("B4 下一针带剂次与类型中文",
    (r["next_dose"].get("dose_text") == "第 2 针" and "一类" in (r["next_dose"].get("type_text") or "")),
    r["next_dose"])
chk("B5 逾期单列（麻腮风，计划日已过且未记接种）",
    r["overdue_count"] == 1 and r["overdue"][0]["vaccine_name"] == "麻腮风", r["overdue"])
chk("B6 逾期措辞是「可能漏记」而不是断言漏种",
    "可能只是漏记" in (r.get("note") or "") and "不要直接断言" in (r.get("note") or ""), r.get("note"))
chk("B7 不良反应单列（百白破第 1 针低烧）",
    r["reaction_count"] == 1 and r["reactions"][0]["reaction_detail"] == "低烧一天", r.get("reactions"))
_pending_keys = {(p["vaccine_name"], p["dose_text"]) for p in r["upcoming"] + r["overdue"]}
chk("B8 待接种的针不出现在「已接种」里（负向）",
    all(v["actual_date"] for v in r["recent_vaccinated"])
    and not ({(v["vaccine_name"], v["dose_text"]) for v in r["recent_vaccinated"]} & _pending_keys),
    r["recent_vaccinated"])
chk("B9 别的宝宝的针不混进来",
    all(x["vaccine_name"] != "卡介苗" for x in r["upcoming"] + r["overdue"] + r["recent_vaccinated"]))

# ---------- C 疫苗改删 ----------
r2 = _run_update_record({"record_type": "vaccine", "record_id": 4,
                         "fields": {"actual_date": d(-14), "status": "completed"}}, conn, 1)
after = _run_query_vaccine_summary({}, conn, 1)
chk("C1 把逾期那针补记成已接种", r2.get("success") is True, r2)
chk("C2 补记后逾期清零、已接种变 4 针",
    after["overdue_count"] == 0 and after["vaccinated_count"] == 4,
    (after["overdue_count"], after["vaccinated_count"]))
chk("C3 非法接种状态被拦",
    _run_update_record({"record_type": "vaccine", "record_id": 3,
                        "fields": {"status": "done"}}, conn, 1).get("success") is False)
chk("C4 剂次必须是 1~20 的整数",
    _run_update_record({"record_type": "vaccine", "record_id": 3,
                        "fields": {"dose_number": 0}}, conn, 1).get("success") is False)
chk("C5 疫苗名不能改空",
    _run_update_record({"record_type": "vaccine", "record_id": 3,
                        "fields": {"vaccine_name": ""}}, conn, 1).get("success") is False)
chk("C6 跨宝宝改不到别的宝宝的针（id=9 属于宝宝 2）",
    _run_update_record({"record_type": "vaccine", "record_id": 9,
                        "fields": {"status": "completed"}}, conn, 1).get("success") is False)
r3 = _run_delete_record({"record_type": "vaccine", "record_id": 3, "confirm": True}, conn, 1)
after2 = _run_query_vaccine_summary({}, conn, 1)
chk("C7 删除待接种的针后 pending 少一条", r3.get("success") is True and after2["pending_count"] == 0,
    after2["pending_count"])
chk("C8 无 confirm 删不掉",
    _run_delete_record({"record_type": "vaccine", "record_id": 4, "confirm": False}, conn, 1).get("success") is False
    and conn.execute("SELECT COUNT(*) FROM vaccine_details WHERE id=4").fetchone()[0] == 1)

# ---------- D 辅食改删 ----------
r4 = _run_update_record({"record_type": "solid_food", "record_id": 1,
                         "fields": {"reaction": "severe", "reaction_detail": "全身起疹"}}, conn, 1)
sf = _run_query_records({"record_type": "solid_food"}, conn, 1)["records"][0]
chk("D1 改辅食反应后查询口径跟着变（明显反应）", r4.get("success") is True
    and sf["reaction_text"] == "明显反应", sf.get("reaction_text"))
chk("D2 非法辅食分类被拦",
    _run_update_record({"record_type": "solid_food", "record_id": 1,
                        "fields": {"food_category": "candy"}}, conn, 1).get("success") is False)
r5 = _run_delete_record({"record_type": "solid_food", "record_id": 1, "confirm": True}, conn, 1)
chk("D3 辅食记录能删", r5.get("success") is True
    and _run_query_records({"record_type": "solid_food"}, conn, 1)["count"] == 0, r5)

# ---------- E 负向 ----------
empty = _run_query_vaccine_summary({}, conn, 77)
chk("E1 没有任何疫苗记录时不声称「一针没打」",
    empty.get("success") is True and empty["total_count"] == 0
    and "不能据此说" in (empty.get("note") or ""), empty.get("note"))

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
