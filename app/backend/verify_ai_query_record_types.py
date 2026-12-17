#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌查询记录类型覆盖体温/用药/疫苗/吸奶」门禁。

背景（2026-12-16）：query_records 的 schema 把 health 写成「健康/体温」，
  但它查的是 health_records（健康档案/看诊类记录，体温只是其中手填的一个文本列），
  家长在「体温」页记的 38.2℃ 存在 temperature_records —— 小萌一条都看不到，
  还会照着健康记录答得理直气壮。用药、疫苗、吸奶三类更是直接查不到
  （回「不支持的记录类型」，模型只能含糊其辞）。

判据：
  A. 静态：schema 枚举含四类新类型；health 不再自称体温；体温有独立类型
  B. 运行时：体温/用药/疫苗/吸奶都能查出来，条数与内容正确
  C. 负向对照：health 查不到体温页的记录（旧口径正是把两者混为一谈）
  D. 疫苗只算「已接种」（actual_date 为空的不算打过）
  E. 时间窗口与条数上限仍然生效（days 过滤掉更早的记录）
  F. 不认识的类型照旧明确报错，不静默返回空列表
"""
import datetime
import io
import json
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BACKEND = os.path.join(ROOT, "app", "backend")

TMP = tempfile.mkdtemp(prefix="babycare_ai_qtypes_")
os.environ.setdefault("BABYCARE_DATA_DIR", TMP)
os.environ.setdefault("BABYCARE_DB_PATH", os.path.join(TMP, "babycare.db"))
os.environ.setdefault("BABYCARE_LOG_DIR", os.path.join(TMP, "logs"))
os.environ.setdefault("BABYCARE_DEV_AUTH", "1")
sys.path.insert(0, BACKEND)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


src = read(os.path.join(BACKEND, "ai_tools.py"))

# ---------- A 静态 ----------
for t in ("temperature", "medication", "vaccine", "pumping"):
    chk("A1 schema 枚举含 %s" % t,
        '"%s", "pumping"]' % t in src or '"temperature", "medication", "vaccine", "pumping"]' in src.replace("\n", " ")
        or ('"%s"' % t) in src.split('"enum": ["feeding"', 1)[-1].split("]", 1)[0])
chk("A2 health 不再自称「健康/体温」", "health(健康/体温)" not in src)
chk("A3 体温有独立类型说明（引导模型去查体温页的记录）",
    "temperature(体温计测温记录" in src)
chk("A4 查询结果带回时间字段名（模型据此回答日期）", '"time_field": time_col' in src)

# ---------- 造库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE temperature_records (id INTEGER PRIMARY KEY, baby_id INTEGER, temperature REAL,
    measure_time TEXT, measure_method TEXT, is_fever INTEGER, note TEXT);
CREATE TABLE medication_records (id INTEGER PRIMARY KEY, baby_id INTEGER, medication_name TEXT,
    dosage TEXT, dosage_unit TEXT, measure_time TEXT, note TEXT);
CREATE TABLE vaccine_details (id INTEGER PRIMARY KEY, baby_id INTEGER, vaccine_name TEXT,
    dose_number INTEGER, scheduled_date TEXT, actual_date TEXT, status TEXT);
CREATE TABLE pumping_records (id INTEGER PRIMARY KEY, baby_id INTEGER, pump_time TEXT,
    duration_minutes INTEGER, left_amount REAL, right_amount REAL, total_amount REAL, note TEXT);
CREATE TABLE health_records (id INTEGER PRIMARY KEY, baby_id INTEGER, record_date TEXT,
    record_type TEXT, title TEXT, temperature REAL, medication TEXT, note TEXT);
""")
now = datetime.datetime.now()
d = lambda n, hh=10, mm=0: (now - datetime.timedelta(days=n)).replace(
    hour=hh, minute=mm, second=0, microsecond=0).strftime("%Y-%m-%d %H:%M:%S")

conn.execute("INSERT INTO temperature_records (id,baby_id,temperature,measure_time,measure_method,is_fever,note)"
             " VALUES (1,1,38.2,?, 'ear', 1, '第一次发热'), (2,1,36.8,?, 'ear', 0, '正常')",
             (d(0, 16), d(1, 9)))
conn.execute("INSERT INTO temperature_records (id,baby_id,temperature,measure_time,measure_method,is_fever,note)"
             " VALUES (3,1,37.1,?, 'armpit', 0, '很久以前')", (d(40),))
conn.execute("INSERT INTO medication_records (id,baby_id,medication_name,dosage,dosage_unit,measure_time,note)"
             " VALUES (1,1,'布洛芬混悬液','2.5','ml',?, '发热用')", (d(0, 16, 30),))
conn.execute("INSERT INTO vaccine_details (id,baby_id,vaccine_name,dose_number,scheduled_date,actual_date,status)"
             " VALUES (1,1,'百白破',2,?,?, 'completed'), (2,1,'麻腮风',1,?,NULL, 'pending')",
             (d(3)[:10], d(2)[:10], d(9)[:10]))
conn.execute("INSERT INTO pumping_records (id,baby_id,pump_time,duration_minutes,left_amount,right_amount,total_amount,note)"
             " VALUES (1,1,?,15,60,40,100,'早上吸奶')", (d(0, 7),))
conn.execute("INSERT INTO health_records (id,baby_id,record_date,record_type,title,temperature,medication,note)"
             " VALUES (1,1,?,'routine','常规体检',36.6,'维生素D','社区医院')", (d(5)[:10],))
conn.commit()

import ai_tools  # noqa: E402
from ai_tools import _run_query_records  # noqa: E402


def q(t, days=7, limit=20):
    return _run_query_records({"record_type": t, "days": days, "limit": limit}, conn, 1)


# ---------- B 四类新类型 ----------
r = q("temperature")
chk("B1 体温能查出来（两天内两条）", r.get("success") and r.get("count") == 2, r)
chk("B2 体温按时间倒序，最近那条是 38.2",
    r["records"][0]["temperature"] == 38.2 and r["records"][0]["note"] == "第一次发热",
    r["records"])
chk("B3 体温结果标明时间字段", r.get("time_field") == "measure_time", r.get("time_field"))

r = q("medication")
chk("B4 用药能查出来（药名+剂量）",
    r.get("success") and r.get("count") == 1
    and r["records"][0]["medication_name"] == "布洛芬混悬液"
    and r["records"][0]["dosage"] == "2.5", r)

r = q("pumping")
chk("B5 吸奶能查出来（总量 100ml）",
    r.get("success") and r.get("count") == 1 and r["records"][0]["total_amount"] == 100, r)

r = q("vaccine")
chk("B6 疫苗只算已接种（计划中的那针不出现）",
    r.get("success") and r.get("count") == 1
    and r["records"][0]["vaccine_name"] == "百白破", r)

# ---------- C 负向对照 ----------
r_health = q("health")
blob = json.dumps(r_health.get("records"), ensure_ascii=False)
chk("C1 health 查的是健康档案（能看到体检那条）", r_health.get("success") and r_health.get("count") == 1, r_health)
chk("C2 负向对照：health 查不到体温页的 38.2（旧口径把两者混为一谈）",
    "38.2" not in blob and "第一次发热" not in blob, blob)
chk("C3 体温页的记录只能通过 temperature 查到",
    any(x["temperature"] == 38.2 for x in q("temperature")["records"]))

# ---------- D/E 窗口与上限 ----------
r = q("temperature", days=7)
chk("D1 40 天前那条不进 7 天窗口", all(x["id"] != 3 for x in r["records"]), r["records"])
r = q("temperature", days=60)
chk("D2 放宽到 60 天就能看到它", any(x["id"] == 3 for x in r["records"]), r["records"])
r = q("temperature", limit=1)
chk("D3 limit 生效（只要一条）", r.get("count") == 1, r)

# ---------- F 未知类型 ----------
r = q("expense")
chk("F1 不认识的类型明确报错（不静默返回空列表）",
    r.get("success") is False and "不支持" in str(r.get("error")), r)

# ---------- G 工具定义真的把新类型交给模型 ----------
tools = ai_tools.get_tool_definitions(baby_id=1, include_create_records=False)
enum = []
for t in tools:
    if t.get("name") == "query_records":
        enum = t["parameters"]["properties"]["record_type"]["enum"]
chk("G1 模型看到的枚举里有体温/用药/疫苗/吸奶",
    all(x in enum for x in ("temperature", "medication", "vaccine", "pumping")), enum)
chk("G2 旧类型一个都没丢",
    all(x in enum for x in ("feeding", "sleep", "diaper", "growth", "health", "care")), enum)

print("\n==== 小萌查询记录类型门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
