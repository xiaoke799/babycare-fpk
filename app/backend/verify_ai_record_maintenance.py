#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能改能删体温/用药/吸奶」+「体温是否发烧口径统一」门禁。

背景（2026-12-16）：
  A. 上一轮让小萌能**查**体温/用药/疫苗/吸奶，但 update_record / delete_record
     的枚举仍是原来 6 类。家长说「刚才那条体温记错了，改成 38.5」时，小萌只能回
     「不支持修改的类型」——查得到、改不了，只能让家长自己去页面点。删同理。
  B. blueprints/health.py 的「编辑体温」接口自带一份旧阈值表
     （腋温 37.3 / 耳温 37.5 / 口温 37.6 / 肛温 38.0），而「新增体温」用的是
     FEVER_THRESHOLDS（37.5 / 38.0 / 37.8 / 38.0，2016 循证指南口径）。
     同一条 37.4℃ 腋温：记的时候判「不发烧」，改一下备注就变成「发热警报」。

判据：
  A. 静态：类型→表清单只有一份、三处共用；两个工具的枚举都含新三类；旧阈值表已删
  B. 体温：改数值/部位后 is_fever 跟着重算（含 37.6 耳温 vs 腋温的阈值负向对照）
  C. 用药：改用药时间或间隔后 next_dose_time 跟着重算，间隔 0 时清空
  D. 吸奶：只改单侧奶量时总量重算；显式给总量时以家长的数为准
  E. 删除：必须 confirm=True；跨宝宝删不到；不认识的类型明确报错
  F. 接口层：POST 与 PUT 对同一条 37.4℃ 腋温给出同一个结论（旧代码 PUT 会判发烧）
"""
import datetime
import io
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
BACKEND = HERE
sys.path.insert(0, BACKEND)

# 数据目录必须在 import server / utils 之前定好：
# constants.py 默认指向 /var/apps/...，Windows 上不存在，且再改环境变量也来不及。
TMP_DIR = tempfile.mkdtemp(prefix="babycare_ai_maint_")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP_DIR, "logs")
os.environ["BABYCARE_DEV_AUTH"] = "1"

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


src = io.open(os.path.join(BACKEND, "ai_tools.py"), encoding="utf-8").read()
src_health = io.open(os.path.join(BACKEND, "blueprints", "health.py"), encoding="utf-8").read()

# ---------- A 静态 ----------
chk("A1 类型→表清单集中成一份 _RECORD_TABLES",
    "_RECORD_TABLES: Dict[str, str] = {" in src)
for t in ("temperature", "medication", "pumping"):
    chk("A2 _RECORD_TABLES 含 %s" % t,
        '"%s": "%s_records"' % (t, t) in src, t)
chk("A3 修改路径用共用清单取表（不再手抄一份）", "table = _WRITE_TABLES[record_type]" in src)
chk("A4 删除路径用共用清单取表", "table_map = _WRITE_TABLES" in src)
chk("A4b 改/删共用清单 = 日常记录表 + 提醒表",
    "_WRITE_TABLES: Dict[str, str] = {**_RECORD_TABLES, **_REMINDER_TABLES}" in src)
chk("A5 旧阈值表已从编辑体温接口删掉", "'armpit': 37.3" not in src_health)
chk("A6 编辑体温接口改用 FEVER_THRESHOLDS",
    "threshold = FEVER_THRESHOLDS.get(method, FEVER_THRESHOLDS['ear'])" in src_health)

# ---------- 造内存库 ----------
import sqlite3  # noqa: E402

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE temperature_records (id INTEGER PRIMARY KEY, baby_id INTEGER, temperature REAL,
    measure_time TEXT, measure_method TEXT, is_fever INTEGER, note TEXT, author TEXT);
CREATE TABLE medication_records (id INTEGER PRIMARY KEY, baby_id INTEGER, medication_name TEXT,
    dosage TEXT, dosage_unit TEXT, measure_time TEXT, next_dose_interval INTEGER,
    next_dose_time TEXT, note TEXT, author TEXT);
CREATE TABLE pumping_records (id INTEGER PRIMARY KEY, baby_id INTEGER, pump_time TEXT,
    duration_minutes INTEGER, left_amount REAL, right_amount REAL, total_amount REAL,
    pump_type TEXT, side TEXT, left_duration INTEGER, right_duration INTEGER, note TEXT, author TEXT);
""")

from ai_tools import (  # noqa: E402
    _run_update_record, _run_delete_record, _RECORD_TABLES, _UPDATE_FIELDS, _WRITE_TABLES,
    get_tool_definitions,
)

NOW = datetime.datetime.now().replace(microsecond=0)
ts = lambda **kw: (NOW + datetime.timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")

conn.execute("INSERT INTO temperature_records (id,baby_id,temperature,measure_time,measure_method,is_fever,note)"
             " VALUES (1,1,38.2,?, 'ear', 1, '第一次发热')", (ts(hours=-2),))
conn.execute("INSERT INTO temperature_records (id,baby_id,temperature,measure_time,measure_method,is_fever,note)"
             " VALUES (2,2,37.4,?, 'armpit', 0, '别的宝宝')", (ts(hours=-3),))
conn.execute("INSERT INTO medication_records (id,baby_id,medication_name,dosage,dosage_unit,measure_time,"
             "next_dose_interval,next_dose_time,note) VALUES (1,1,'布洛芬混悬液','2.5','ml',?,6,?,'发热用')",
             (ts(hours=-1), ts(hours=5)))
conn.execute("INSERT INTO pumping_records (id,baby_id,pump_time,duration_minutes,left_amount,right_amount,"
             "total_amount,note) VALUES (1,1,?,15,60,40,100,'早上吸奶')", (ts(hours=-4),))
conn.commit()


def row(table, rid):
    return dict(conn.execute("SELECT * FROM %s WHERE id = ?" % table, (rid,)).fetchone())


def upd(t, rid, fields, baby=1):
    return _run_update_record({"record_type": t, "record_id": rid, "fields": fields}, conn, baby)


# ---------- B 体温 ----------
r = upd("temperature", 1, {"temperature": 36.9})
chk("B1 改体温不改 note 也成功", r.get("success"), r)
chk("B2 38.2→36.9 后 is_fever 自动变 0（旧代码会留着 1）", row("temperature_records", 1)["is_fever"] == 0,
    row("temperature_records", 1))

r = upd("temperature", 1, {"temperature": 37.6, "measure_method": "armpit"})
chk("B3 37.6℃ 腋温判发烧（阈值 37.5）", row("temperature_records", 1)["is_fever"] == 1, row("temperature_records", 1))
r = upd("temperature", 1, {"measure_method": "ear"})
chk("B4 负向对照：同一条 37.6℃ 改成耳温就不算发烧（阈值 38.0）",
    row("temperature_records", 1)["is_fever"] == 0, row("temperature_records", 1))
chk("B5 改部位也算「改了记录」，不是静默跳过", r.get("success"), r)

r = upd("temperature", 1, {"note": "只是补个备注"})
chk("B6 只改备注不影响 is_fever", r.get("success") and row("temperature_records", 1)["is_fever"] == 0, r)

r = upd("temperature", 1, {"temperature": 99})
chk("B7 体温超范围被拦（99℃ 不进库）",
    r.get("success") is False and "30-45" in str(r.get("error")), r)

# ---------- C 用药 ----------
r = upd("medication", 1, {"measure_time": ts(hours=-1).replace(":", ":")})
chk("C1 改用药时间是合法操作", r.get("success"), r)
base = row("medication_records", 1)["measure_time"]
expect = (datetime.datetime.strptime(base, "%Y-%m-%d %H:%M:%S")
          + datetime.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
chk("C2 改用药时间后 next_dose_time = 用药时间+6h", row("medication_records", 1)["next_dose_time"] == expect,
    (row("medication_records", 1)["next_dose_time"], expect))

r = upd("medication", 1, {"next_dose_interval": 0})
chk("C3 间隔改 0 后清空下次用药时间（不再按旧时间提醒）",
    r.get("success") and row("medication_records", 1)["next_dose_time"] == "",
    row("medication_records", 1))

r = upd("medication", 1, {"medication_name": "  "})
chk("C4 药名不能改成空白（改了等于把记录废掉）", r.get("success") is False, r)

r = upd("medication", 1, {"next_dose_interval": 9999})
chk("C5 间隔超 720 小时被拦", r.get("success") is False and "720" in str(r.get("error")), r)

# ---------- D 吸奶 ----------
r = upd("pumping", 1, {"left_amount": 80})
chk("D1 只改左侧奶量，总量跟着算成 120",
    r.get("success") and row("pumping_records", 1)["total_amount"] == 120,
    row("pumping_records", 1))
r = upd("pumping", 1, {"left_amount": 80, "total_amount": 150})
chk("D2 显式给总量时以家长填的为准（不强行改成左右相加）",
    row("pumping_records", 1)["total_amount"] == 150, row("pumping_records", 1))
r = upd("pumping", 1, {})
chk("D3 空 fields 明确报错，不当作成功", r.get("success") is False, r)

# ---------- E 删除 ----------
r = _run_delete_record({"record_type": "temperature", "record_id": 2}, conn, 1)
chk("E1 不传 confirm 就不删", r.get("success") is False and row("temperature_records", 2) is not None, r)
r = _run_delete_record({"record_type": "temperature"}, conn, 1)
chk("E2 缺 record_id 报错", r.get("success") is False, r)
conn.execute("INSERT INTO temperature_records (id,baby_id,temperature,measure_time,measure_method,is_fever,note)"
             " VALUES (3,1,37.0,?, 'ear', 0, '要删的')", (ts(hours=-1),))
conn.commit()
r = _run_delete_record({"record_type": "temperature", "record_id": 3, "confirm": True}, conn, 1)
chk("E3 confirm=True 才真删掉体温记录",
    r.get("success") and conn.execute("SELECT COUNT(*) FROM temperature_records WHERE id=3").fetchone()[0] == 0, r)
r = _run_delete_record({"record_type": "temperature", "record_id": 2, "confirm": True}, conn, 1)
chk("E4 负向对照：别的宝宝的记录删不到（baby_id 隔离）",
    r.get("success") is False and row("temperature_records", 2) is not None, r)
conn.execute("INSERT INTO pumping_records (id,baby_id,pump_time,total_amount,note) VALUES (2,1,?,70,'')",
             (ts(hours=-2),))
conn.commit()
r = _run_delete_record({"record_type": "pumping", "record_id": 2, "confirm": True}, conn, 1)
chk("E5 吸奶记录也能删", r.get("success"), r)
r = _run_delete_record({"record_type": "expense", "record_id": 1, "confirm": True}, conn, 1)
chk("E6 未支持的类型明确报错并列出可选类型",
    r.get("success") is False and "不支持" in str(r.get("error")) and "temperature" in str(r.get("error")), r)

# ---------- G 模型真的看到新类型 ----------
tools = get_tool_definitions(baby_id=1, include_create_records=False)
enums = {}
for t in tools:
    if t.get("name") in ("update_record", "delete_record"):
        enums[t["name"]] = t["parameters"]["properties"]["record_type"]["enum"]
chk("G1 update_record 枚举含体温/用药/吸奶",
    all(x in enums.get("update_record", []) for x in ("temperature", "medication", "pumping")),
    enums.get("update_record"))
chk("G2 delete_record 枚举含体温/用药/吸奶",
    all(x in enums.get("delete_record", []) for x in ("temperature", "medication", "pumping")),
    enums.get("delete_record"))
chk("G3 旧 6 类一个都没丢",
    all(x in enums.get("update_record", []) for x in ("feeding", "sleep", "diaper", "growth", "health", "care")),
    enums.get("update_record"))
chk("G4 可改字段说明里带了三个新类型",
    all(k in src for k in ("temperature（体温页）", "medication（用药页）", "pumping（吸奶页）")))
chk("G5 字段表覆盖的类型都在可写清单里（迭代 12 起改/删用 _WRITE_TABLES，含提醒）",
    set(_UPDATE_FIELDS) <= set(_WRITE_TABLES), (sorted(_UPDATE_FIELDS), sorted(_WRITE_TABLES)))

# ---------- F 接口层：POST 与 PUT 结论一致 ----------
_fcntl = types.ModuleType("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402

server.init_db()
sconn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
sconn.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (1, '测试宝宝', '2026-01-05', 'other')")
sconn.commit()
sconn.close()

client = server.app.test_client()
# 接口都要登录：测试里直接写 session（与 verify_diag_endpoints.py 同一做法）
with client.session_transaction() as sess:
    sess["authenticated"] = True
r1 = client.post("/api/babies/1/temperatures", json={"temperature": 37.4, "measure_method": "armpit"})
j1 = r1.get_json() or {}
chk("F1 新增 37.4℃ 腋温判「不发烧」", j1.get("is_fever") == 0, j1)
tid = j1.get("id")
if tid is None:
    s = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
    tid = s.execute("SELECT id FROM temperature_records ORDER BY id DESC").fetchone()[0]
    s.close()
r2 = client.put("/api/babies/1/temperatures/%d" % tid,
                json={"temperature": 37.4, "measure_method": "armpit", "note": "补个备注"})
j2 = r2.get_json() or {}
chk("F2 改同一条 37.4℃ 腋温仍判「不发烧」（旧代码这里会翻成发烧）", j2.get("is_fever") == 0, j2)
chk("F3 不再弹「发热警报」（阈值错了才会弹）", "发热警报" not in str(j2.get("message")), j2)
r3 = client.put("/api/babies/1/temperatures/%d" % tid,
                json={"temperature": 38.1, "measure_method": "armpit"})
j3 = r3.get_json() or {}
chk("F4 38.1℃ 腋温确实判发烧（阈值没被放宽到不报警）", j3.get("is_fever") == 1
    and "发热警报" in str(j3.get("message")), j3)

print("\n==== 小萌记录维护门禁：%d/%d 通过 ====" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    for f in FAILED:
        print("  - " + f)
    sys.exit(1)
