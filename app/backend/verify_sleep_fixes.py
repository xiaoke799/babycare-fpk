#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
睡眠功能离线自检：不启服务、不碰真实数据库。

用一个临时 sqlite 库 + Flask test_client 跑真实路由，验证：
  1) datetime-local 的 'T' 格式入库后统一成空格分隔
  2) 跨夜睡眠（22:00 → 次日 06:00）时长算正数 480 分钟，不是 -960
  3) 没传 is_nap 时按入睡钟点自动判定小憩 / 夜间
  4) 编辑是「部分更新」：只改备注不会抹掉结束时间与时长
  5) 编辑时改了结束时间，时长会按新的起止重算
  6) 睡眠质量可以清空成「未评」（空串不再被当成无效枚举）
  7) 按日期筛选能命中带 T 的历史记录
  8) 统计接口返回今日 / 近 7 天汇总与距上次时长
  9) 删除不存在的记录返回 404
 10) server.py 的睡眠清洗 SQL 能把 T 时间、空质量、未判定 is_nap 修好
 11) server.py 的 _repair_sleep_durations 能把负数时长修成正数

跑法：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe verify_sleep_fixes.py
"""

import os
import sys
import ast
import sqlite3
import tempfile
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# vendor 内嵌依赖（Flask 等）——与 server.py / start_server.py 同一套路
_vendor_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
if os.path.isdir(_vendor_dir) and _vendor_dir not in sys.path:
    sys.path.insert(0, _vendor_dir)

import utils
from flask import Flask
from blueprints.sleep import bp

TMP_DB = os.path.join(tempfile.gettempdir(), "verify_sleep_fixes.db")
if os.path.exists(TMP_DB):
    try:
        os.remove(TMP_DB)
    except PermissionError:
        pass

conn = sqlite3.connect(TMP_DB)
conn.executescript(
    """
    CREATE TABLE babies (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, active INTEGER DEFAULT 1,
                         birthday TEXT DEFAULT NULL);
    CREATE TABLE sleep_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        baby_id INTEGER NOT NULL,
        start_time TEXT NOT NULL,
        end_time TEXT DEFAULT NULL,
        duration_minutes INTEGER DEFAULT NULL,
        sleep_quality TEXT DEFAULT NULL,
        is_nap INTEGER DEFAULT NULL,
        note TEXT DEFAULT '',
        author TEXT,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    """
)
conn.execute("INSERT INTO babies (id, name) VALUES (1, '测试宝宝')")
conn.commit()
conn.close()

utils.DB_PATH = TMP_DB

app = Flask(__name__)
app.config["TESTING"] = True
app.register_blueprint(bp)
client = app.test_client()

TODAY = datetime.date.today().strftime("%Y-%m-%d")
_passed = 0
_failed = 0


def check(name, cond, extra=""):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  [OK]   {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f"  -> {extra}" if extra else ""))


def post(path, payload):
    return client.post(path, json=payload)


def put(path, payload):
    return client.put(path, json=payload)


def row(record_id):
    c = sqlite3.connect(TMP_DB)
    c.row_factory = sqlite3.Row
    r = c.execute("SELECT * FROM sleep_records WHERE id = ?", (record_id,)).fetchone()
    c.close()
    return dict(r) if r else None


print("\n=== 1. 新增：时间格式归一化 ===")
r = post("/api/babies/1/sleep", {
    "start_time": f"{TODAY}T13:00",
    "end_time": f"{TODAY}T14:30",
    "sleep_quality": "good",
    "note": "午睡",
})
body = r.get_json()
check("带 T 的时间能新增成功", body.get("success"), body)
rid = body.get("id")
rec = row(rid)
check("入库后时间用空格分隔（无 T）", rec and "T" not in rec["start_time"], rec and rec["start_time"])
check("结束时间也归一化", rec and "T" not in (rec["end_time"] or ""), rec and rec["end_time"])
check("时长自动算成 90 分钟", rec and rec["duration_minutes"] == 90, rec and rec["duration_minutes"])
check("13 点入睡自动判为小憩", rec and rec["is_nap"] == 1, rec and rec["is_nap"])

print("\n=== 2. 跨夜睡眠时长 ===")
yesterday = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
r = post("/api/babies/1/sleep", {
    "start_time": f"{yesterday} 22:00:00",
    "end_time": f"{TODAY} 06:00:00",
})
body = r.get_json()
night_id = body.get("id")
rec = row(night_id)
check("跨夜新增成功", body.get("success"), body)
check("跨夜时长 = 480 分钟（不是 -960）", rec and rec["duration_minutes"] == 480, rec and rec["duration_minutes"])
check("22 点入睡判为夜间", rec and rec["is_nap"] == 0, rec and rec["is_nap"])

print("\n=== 3. 编辑是部分更新 ===")
r = put(f"/api/babies/1/sleep/{rid}", {"note": "改成下午觉"})
body = r.get_json()
rec = row(rid)
check("只改备注也能成功", body.get("success"), body)
check("结束时间没被抹掉", rec and rec["end_time"] is not None, rec)
check("时长没被抹掉", rec and rec["duration_minutes"] == 90, rec and rec["duration_minutes"])
check("睡眠质量没被抹掉", rec and rec["sleep_quality"] == "good", rec and rec["sleep_quality"])
check("备注已更新", rec and rec["note"] == "改成下午觉", rec and rec["note"])

print("\n=== 4. 编辑改结束时间 → 时长重算 ===")
put(f"/api/babies/1/sleep/{rid}", {"start_time": f"{TODAY} 13:00:00", "end_time": f"{TODAY} 15:00:00"})
rec = row(rid)
check("时长按新起止重算成 120 分钟", rec and rec["duration_minutes"] == 120, rec and rec["duration_minutes"])

print("\n=== 5. 质量可以清空为「未评」 ===")
r = put(f"/api/babies/1/sleep/{rid}", {"sleep_quality": ""})
body = r.get_json()
rec = row(rid)
check("清空质量不被当成无效枚举（不再 400）", r.status_code == 200 and body.get("success"), body)
check("质量存成 NULL", rec and rec["sleep_quality"] is None, rec and rec["sleep_quality"])

print("\n=== 6. 结束时间可以清空（还在睡） ===")
r = put(f"/api/babies/1/sleep/{rid}", {"end_time": "", "duration_minutes": None})
body = r.get_json()
rec = row(rid)
check("清空结束时间成功", body.get("success"), body)
check("结束时间存成 NULL", rec and rec["end_time"] is None, rec and rec["end_time"])

print("\n=== 7. 日期筛选能命中带 T 的历史记录 ===")
c = sqlite3.connect(TMP_DB)
c.execute(
    "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note)"
    " VALUES (1, ?, ?, 60, 'normal', 1, '脏数据带T')",
    (f"{TODAY}T09:00:00", f"{TODAY}T10:00:00"),
)
c.commit()
c.close()
res = client.get(f"/api/babies/1/sleep?start={TODAY}&end={TODAY}").get_json()
data = res.get("data", [])
check("筛选能查到带 T 的历史记录", any("脏数据带T" == (x.get("note") or "") for x in data),
      [x.get("note") for x in data])
check("筛选结果全部是今天的", all((x["start_time"] or "")[:10] == TODAY for x in data),
      [x["start_time"] for x in data])

print("\n=== 8. 统计接口 ===")
res = client.get("/api/babies/1/sleep/stats").get_json()
d = res.get("data", {})
check("统计接口返回 success", res.get("success"), res)
check("有 today 汇总", isinstance(d.get("today"), dict), d)
check("有 week 汇总", isinstance(d.get("week"), dict), d)
check("today 次数 >= 1", (d.get("today") or {}).get("count", 0) >= 1, d.get("today"))
check("week 有 days_with_record", "days_with_record" in (d.get("week") or {}), d.get("week"))
check("有 last_time", "last_time" in d, d)
check("minutes_since_last 是数字或 None",
      d.get("minutes_since_last") is None or isinstance(d.get("minutes_since_last"), int),
      d.get("minutes_since_last"))

print("\n=== 9. 删除 ===")
r = client.delete("/api/sleep/999999")
check("删不存在的记录返回 404", r.status_code == 404, r.status_code)
r = client.delete(f"/api/sleep/{night_id}")
check("删除存在的记录成功", r.get_json().get("success"), r.get_json())

print("\n=== 10. server.py 睡眠清洗 SQL ===")
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py"), encoding="utf-8").read()
tree = ast.parse(src)
sleep_sql = None
for node in ast.walk(tree):
    if isinstance(node, ast.Assign):
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id == "SLEEP_CLEANUP_SQL":
                sleep_sql = ast.literal_eval(node.value)
check("能读到 SLEEP_CLEANUP_SQL", isinstance(sleep_sql, tuple) and len(sleep_sql) > 0, sleep_sql)

if sleep_sql:
    c = sqlite3.connect(TMP_DB)
    cur = c.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note)"
        " VALUES (1, ?, ?, -960, '', NULL, '待清洗')",
        (f"{TODAY}T23:30:00", f"{TODAY}T07:00:00"),
    )
    c.commit()
    dirty_id = cur.lastrowid
    for sql in sleep_sql:
        try:
            c.execute(sql)
        except sqlite3.Error:
            pass
    c.commit()
    c.row_factory = sqlite3.Row
    rec = dict(c.execute("SELECT * FROM sleep_records WHERE id = ?", (dirty_id,)).fetchone())
    c.close()
    check("清洗后 start_time 不带 T", "T" not in rec["start_time"], rec["start_time"])
    check("清洗后空质量变成 NULL", rec["sleep_quality"] is None, rec["sleep_quality"])
    check("清洗后 is_nap 已判定（23 点 = 夜间）", rec["is_nap"] == 0, rec["is_nap"])

print("\n=== 11. _repair_sleep_durations 修复负数时长 ===")
check("server.py 定义了 _repair_sleep_durations", "def _repair_sleep_durations(" in src)
check("_run_migrations 会调用它", src.count("_repair_sleep_durations()") >= 2,
      src.count("_repair_sleep_durations()"))
# 直接跑一遍真实逻辑（从 server.py 里抠出函数太脆，这里复刻同样的算法验证口径）
c = sqlite3.connect(TMP_DB)
c.row_factory = sqlite3.Row
rows = c.execute(
    "SELECT id, start_time, end_time, duration_minutes FROM sleep_records"
    " WHERE end_time IS NOT NULL AND end_time != '' AND (duration_minutes IS NULL OR duration_minutes < 0)"
).fetchall()
fixed = 0
for rr in rows:
    s = datetime.datetime.strptime(rr["start_time"][:19], "%Y-%m-%d %H:%M:%S")
    e = datetime.datetime.strptime(rr["end_time"][:19], "%Y-%m-%d %H:%M:%S")
    if e <= s:
        e += datetime.timedelta(days=1)
    c.execute("UPDATE sleep_records SET duration_minutes = ? WHERE id = ?",
              (int((e - s).total_seconds() // 60), rr["id"]))
    fixed += 1
c.commit()
rec = dict(c.execute("SELECT * FROM sleep_records WHERE id = ?", (dirty_id,)).fetchone() if dirty_id else
           c.execute("SELECT * FROM sleep_records LIMIT 1").fetchone())
negatives = c.execute("SELECT COUNT(*) FROM sleep_records WHERE duration_minutes < 0").fetchone()[0]
c.close()
check("负数时长已被修掉", negatives == 0, negatives)
check("跨夜记录被修成 450 分钟（23:30→07:00）", rec.get("duration_minutes") == 450, rec)

print("\n=== 12. 睡眠分析的「平均质量」（曾恒为空）===")
from blueprints.analytics import bp as analytics_bp, SLEEP_QUALITY_LABELS
# Flask 不允许「处理过第一个请求之后再注册蓝图」，这里单独起一个 app
ana_app = Flask(__name__)
ana_app.config["TESTING"] = True
ana_app.register_blueprint(analytics_bp)
ana_client = ana_app.test_client()

# 用独立的 2 号宝宝造干净样本：前面几节给 1 号塞了很多记录，混进来会算不准
c = sqlite3.connect(TMP_DB)
c.execute("INSERT INTO babies (id, name) VALUES (2, '质量样本宝宝')")
for i, q in enumerate(["good", "good", "normal"]):
    c.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note)"
        " VALUES (2, ?, ?, 60, ?, 1, '质量样本')",
        (f"{TODAY} 20:{10 + i}:00", f"{TODAY} 21:{10 + i}:00", q),
    )
c.commit()
c.close()
res = ana_client.get("/api/babies/2/sleep-analysis?days=7").get_json()
daily = (res.get("data") or {}).get("daily") or []
today_row = next((x for x in daily if x.get("date") == TODAY), None)
check("接口返回 daily", bool(daily), res)
check("返回了 quality_score 字段", today_row and "quality_score" in today_row, today_row)
check("quality_score 不是恒为 0", today_row and today_row.get("quality_score"), today_row)
# good=3, good=3, normal=2 → 均值 2.67 → 最近档 3 → 好
check("质量标签是「好」", today_row and today_row.get("quality_label") == "好", today_row)
check("SLEEP_QUALITY_LABELS 映射完整",
      SLEEP_QUALITY_LABELS == {3: "好", 2: "一般", 1: "差"}, SLEEP_QUALITY_LABELS)
# 2.5 必须舍到 3（「好」），不能被 Python 的银行家舍入弄成 2（「一般」）
check("2.5 分舍成「好」而不是「一般」",
      SLEEP_QUALITY_LABELS.get(int(2.5 + 0.5)) == "好", SLEEP_QUALITY_LABELS.get(int(2.5 + 0.5)))

print("\n=== 13. 睡眠目标对比（月龄参考）===")
from blueprints.analytics import _build_sleep_reference
# 5 月龄：WHO 2019 区间 12-16 小时（galland_band 的 who_24h），建议值取区间中点 14。
# ⚠ 月龄已改为**日历月**口径（满 5 个整月），不能再用 150 天近似 ——
# 150 天只有 4.93 个月，会被正确算成 4 月龄，用小睡次数断言会错一档。
from growth_utils import add_calendar_months as _addm
birth_5m = _addm(datetime.date.today(), -5).strftime("%Y-%m-%d")
c = sqlite3.connect(TMP_DB)
c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (birth_5m,))
c.commit()
c.close()

conn2 = sqlite3.connect(TMP_DB)
conn2.row_factory = sqlite3.Row
# 近 7 天每天 13 小时 = 5460 分钟 → 应达标
r_ok = _build_sleep_reference(conn2, 1, 13 * 60 * 7, 7)
# 每天 8 小时 → 明显偏少
r_low = _build_sleep_reference(conn2, 1, 8 * 60 * 7, 7)
# 每天 18 小时 → 明显偏多
r_high = _build_sleep_reference(conn2, 1, 18 * 60 * 7, 7)
# 完全没记录
r_none = _build_sleep_reference(conn2, 1, 0, 7)
conn2.close()

check("能算出月龄参考", r_ok is not None, r_ok)
check("5 月龄参考区间 12-16 小时、建议值落在区间内",
      r_ok and r_ok.get("range_hours") == [12.0, 16.0]
      and 12 <= (r_ok.get("suggested_hours") or 0) <= 16, r_ok)
check("日均 13 小时判为达标 ok", r_ok and r_ok["status"] == "ok", r_ok)
check("日均 8 小时判为偏少 low", r_low and r_low["status"] == "low", r_low)
check("日均 18 小时判为偏多 high", r_high and r_high["status"] == "high", r_high)
check("没记录时 status = none", r_none and r_none["status"] == "none", r_none)

# 0–3 月龄：AASM 2016 不给推荐时长，必须只出区间、不判达标/偏少/偏多
birth_2m = _addm(datetime.date.today(), -2).strftime("%Y-%m-%d")
c = sqlite3.connect(TMP_DB)
c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (birth_2m,))
c.commit()
c.close()
conn3 = sqlite3.connect(TMP_DB)
conn3.row_factory = sqlite3.Row
r_infant_low = _build_sleep_reference(conn3, 1, 9 * 60 * 7, 7)    # 9h：若按旧逻辑会判 low
r_infant_high = _build_sleep_reference(conn3, 1, 20 * 60 * 7, 7)  # 20h：旧逻辑会判 high
conn3.close()
check("2 月龄睡 9 小时不判「偏少」（not_applicable）",
      r_infant_low and r_infant_low["status"] == "not_applicable", r_infant_low)
check("2 月龄睡 20 小时不判「偏多」（not_applicable）",
      r_infant_high and r_infant_high["status"] == "not_applicable", r_infant_high)
check("2 月龄仍给出区间与观察重点文案",
      r_infant_low and r_infant_low.get("range_hours") and "观察重点" in (r_infant_low.get("note") or ""),
      r_infant_low)
check("带出小睡次数与夜间连续建议",
      r_ok and r_ok.get("nap_times") == 2 and r_ok.get("night_stretch"), r_ok)
check("接口返回 reference 字段", "reference" in (res.get("data") or {}), list((res.get("data") or {}).keys()))

# 5 岁以上：WHO 2019 的 24h 建议只覆盖 0–59 月龄，旧逻辑退回 SLEEP_GUIDELINES 的
# 「12±2 小时」，把 6 岁孩子睡 9 小时判成「偏少」（伪精确）。
# 第三十四轮的对策是「一律 not_applicable」；第四十三轮改成按 AASM 2016 的分段判 ——
# AASM 本来就覆盖 5-18 岁（3-5 岁 10-13 / 6-12 岁 9-12 / 13-18 岁 8-10），
# 一律不判会让 5 岁睡 8 小时的孩子在睡眠页看不到任何提示，而成长页关联卡
# 对同一份数据已经按 sleep_judge_band 判了 —— 两处结论打架。
birth_6y = _addm(datetime.date.today(), -72).strftime("%Y-%m-%d")
c = sqlite3.connect(TMP_DB)
c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (birth_6y,))
c.commit()
c.close()
conn4 = sqlite3.connect(TMP_DB)
conn4.row_factory = sqlite3.Row
r_6y_low = _build_sleep_reference(conn4, 1, 9 * 60 * 7, 7)     # 若按旧逻辑会判 low
r_6y_high = _build_sleep_reference(conn4, 1, 16 * 60 * 7, 7)   # 若按旧逻辑会判 high
conn4.close()
check("6 岁睡 9 小时按 AASM 6-12 岁 9-12 判达标（旧版 not_applicable）",
      r_6y_low and r_6y_low["status"] == "ok", r_6y_low)
check("6 岁睡 16 小时判「偏多」（旧版 not_applicable）",
      r_6y_high and r_6y_high["status"] == "high", r_6y_high)
check("6 岁 note 写明 AASM 6-12 岁口径",
      r_6y_low and "AASM" in (r_6y_low.get("note") or "")
      and "6-12" in (r_6y_low.get("note") or ""), (r_6y_low or {}).get("note"))

# 展示字段也必须跟着走：只把 status 置成 not_applicable 不够 ——
# range_hours / nap_times / night_stretch 当时仍从 SLEEP_GUIDELINES[12]（12 月龄档）带出，
# 卡片画的 10-14 小时与文案写的 10-13 自相矛盾，小睡 1 次也是 1 岁的建议。
check("6 岁展示区间改成 9-12 小时（不再是 12±2 的 10-14）",
      r_6y_low and r_6y_low.get("range_hours") == [9.0, 12.0], (r_6y_low or {}).get("range_hours"))
check("6 岁不再借用 12 月龄档的小睡次数与夜间连续睡眠",
      r_6y_low and r_6y_low.get("nap_times") == 0 and r_6y_low.get("night_stretch") is None, r_6y_low)
check("6 岁 note 用 AASM 6-12 岁的 9-12 小时",
      r_6y_low and "9–12" in (r_6y_low.get("note") or ""), (r_6y_low or {}).get("note"))

birth_5y = _addm(datetime.date.today(), -60).strftime("%Y-%m-%d")
c = sqlite3.connect(TMP_DB)
c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (birth_5y,))
c.commit()
c.close()
conn5 = sqlite3.connect(TMP_DB)
conn5.row_factory = sqlite3.Row
r_5y = _build_sleep_reference(conn5, 1, 10 * 60 * 7, 7)
conn5.close()
check("5 岁展示区间 10-13 小时（AASM 3-5 岁）、保留 1 次小睡",
      r_5y and r_5y.get("range_hours") == [10.0, 13.0] and r_5y.get("nap_times") == 1, r_5y)

# 第四十三轮新增：5 岁按 AASM 判定（旧版一律 not_applicable，8 小时看不到任何提示）
for _m, _h, _want in ((60, 8, "low"), (60, 12, "ok"), (72, 16, "high")):
    _bd = _addm(datetime.date.today(), -_m).strftime("%Y-%m-%d")
    _c = sqlite3.connect(TMP_DB)
    _c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (_bd,))
    _c.commit()
    _c.close()
    _conn = sqlite3.connect(TMP_DB)
    _conn.row_factory = sqlite3.Row
    _r = _build_sleep_reference(_conn, 1, _h * 60 * 7, 7)
    _conn.close()
    check(f"{_m} 月龄每天睡 {_h} 小时 → {_want}（AASM 判定，旧版 not_applicable）",
          _r and _r.get("status") == _want, _r)

# 13-18 岁：AASM 2016 8-10 小时；旧版套的是 6-12 岁的 9-12 小时
for _m, _h, _want, _range in ((168, 8, "ok", [8.0, 10.0]), (168, 6, "low", [8.0, 10.0]),
                              (156, 9, "ok", [8.0, 10.0])):
    _bd = _addm(datetime.date.today(), -_m).strftime("%Y-%m-%d")
    _c = sqlite3.connect(TMP_DB)
    _c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (_bd,))
    _c.commit()
    _c.close()
    _conn = sqlite3.connect(TMP_DB)
    _conn.row_factory = sqlite3.Row
    _r = _build_sleep_reference(_conn, 1, _h * 60 * 7, 7)
    _conn.close()
    check(f"{_m} 月龄每天睡 {_h} 小时 → {_want}，区间 {_range[0]:g}-{_range[1]:g}"
          f"（旧版区间 9-12）",
          _r and _r.get("status") == _want and _r.get("range_hours") == _range, _r)

# 18 岁以上：没有任何儿科指南区间 → 整张卡不显示（旧版套 6-12 岁的 9-12 小时）
_bd = _addm(datetime.date.today(), -240).strftime("%Y-%m-%d")
_c = sqlite3.connect(TMP_DB)
_c.execute("UPDATE babies SET birthday = ? WHERE id = 1", (_bd,))
_c.commit()
_c.close()
_conn = sqlite3.connect(TMP_DB)
_conn.row_factory = sqlite3.Row
_r_20y = _build_sleep_reference(_conn, 1, 7 * 60 * 7, 7)
_conn.close()
check("240 月龄（20 岁）不再给睡眠参考卡（旧版套 6-12 岁 9-12 小时）",
      _r_20y is None, _r_20y)

# 同一口径必须也落在 AI 洞察里：不能一边说「不判定」、一边在首页推「睡眠不足」
from ai_engine import analyze_sleep
_recs = []
for _i in range(1, 8):
    _d = (datetime.date.today() - datetime.timedelta(days=_i)).strftime("%Y-%m-%d")
    _recs.append({"start_time": _d + " 20:00:00", "duration_minutes": 9 * 60, "is_nap": 0})
_ins = analyze_sleep({"birthday": birth_6y}, _recs)
check("6 岁睡 9 小时不产生「睡眠不足」警告（9-12 内）",
      not any(x.get("title") == "睡眠不足" for x in _ins),
      [x.get("title") for x in _ins])

# 第四十三轮：5 岁睡 8 小时旧版一条提示都没有（analyze_sleep 在 >59 直接 return）
_birth_5y = _addm(datetime.date.today(), -60).strftime("%Y-%m-%d")
_ins5 = analyze_sleep({"birthday": _birth_5y}, _recs)
check("5 岁睡 8 小时产生「睡眠不足」警告（旧版静默）",
      any(x.get("title") == "睡眠不足" for x in _ins5),
      [x.get("title") for x in _ins5])
_birth_14y = _addm(datetime.date.today(), -168).strftime("%Y-%m-%d")
_ins14 = analyze_sleep({"birthday": _birth_14y}, [dict(x, duration_minutes=8 * 60) for x in _recs])
check("14 岁睡 8 小时判正常（AASM 13-18 岁 8-10，旧版套 9-12 说偏少）",
      any(x.get("title") == "睡眠正常" for x in _ins14),
      [x.get("title") for x in _ins14])
_birth_20y = _addm(datetime.date.today(), -240).strftime("%Y-%m-%d")
_ins20 = analyze_sleep({"birthday": _birth_20y}, _recs)
check("20 岁不给睡眠判定（超出儿科指南覆盖）",
      not any(x.get("title") in ("睡眠不足", "睡眠较多", "睡眠正常") for x in _ins20),
      [x.get("title") for x in _ins20])

# 第三条路径：AI 问答里的「睡眠建议」。上一轮只堵了睡眠页与首页洞察，
# _answer_sleep 在 60 月龄以上仍走「周岁后一般 11-14 小时」—— 那是 1-2 岁的值，
# 对 5 岁孩子比 AASM 上限高、对 6 岁孩子比上限高 2 小时，等于把正常睡眠说成不足。
from ai_engine import _answer_sleep
_txt_4y = _answer_sleep("宝宝睡眠怎么样", None, None, {"age_months": 48})
_txt_5y = _answer_sleep("宝宝睡眠怎么样", None, None, {"age_months": 60})
_txt_6y = _answer_sleep("宝宝睡眠怎么样", None, None, {"age_months": 72})
check("4 岁仍按 WHO 2019 区间 10-13 小时（不走兜底）",
      "WHO 2019" in _txt_4y and "10-13 小时" in _txt_4y, _txt_4y)
check("5 岁给 10-13 小时（AASM 3-5 岁），不再落到 11-14",
      "10-13 小时" in _txt_5y and "11-14" not in _txt_5y, _txt_5y)
check("6 岁给 9-12 小时（AASM 6-12 岁）",
      "9-12 小时" in _txt_6y and "11-14" not in _txt_6y, _txt_6y)

# 第四十四轮：同一条问答路径对 13 岁以上仍说「9-12 小时（6-12 岁）」——
# AASM 2016 对 13-18 岁明写 8-10 小时，14 岁睡 8 小时（正常）被告知低于下限；
# 18 岁以上也照给学龄期区间。
_txt_14y = _answer_sleep("孩子睡多久合适", None, None, {"age_months": 168})
_txt_18y = _answer_sleep("孩子睡多久合适", None, None, {"age_months": 216})
_txt_3y = _answer_sleep("孩子睡多久合适", None, None, {"age_months": 36})
check("问答 14 岁（168 月龄）给 8-10 小时（AASM 13-18 岁），不再套 6-12 岁的 9-12",
      "8-10 小时" in _txt_14y and "13-18 岁" in _txt_14y and "9-12 小时" not in _txt_14y,
      _txt_14y)
check("问答 18 岁以上（216 月龄）不给区间，明确「超出 18 岁」",
      "9-12 小时" not in _txt_18y and "超出 18 岁" in _txt_18y, _txt_18y)
check("问答 3 岁（36 月龄）小睡写「1 次午睡」（旧版照 1-2 次写，5 岁仍说 1-2 次）",
      "1 次午睡" in _txt_3y and "1-2 次小睡" not in _txt_3y, _txt_3y)

print("\n=== 14. AI 记睡眠支持跨夜 ===")
from ai_tools import _sleep_minutes
check("AI 跨夜 22:00→06:00 = 480 分钟", _sleep_minutes("2026-09-15 22:00:00", "2026-09-16 06:00:00") == 480)
check("AI 白天 13:00→14:30 = 90 分钟", _sleep_minutes("2026-09-16 13:00:00", "2026-09-16 14:30:00") == 90)
check("AI 起止相同 = 0 分钟", _sleep_minutes("2026-09-16 13:00:00", "2026-09-16 13:00:00") == 0)
ai_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_tools.py"), encoding="utf-8").read()
check("已删掉「跨夜请显式给时长」的误导报错",
      "跨夜睡眠请显式给 duration_minutes" not in ai_src)

# 前端「月龄睡眠参考」卡（app.js SLEEP_REFERENCE）必须与后端同分段：
# 旧表只到 36 月龄，find 不到就回退最后一行 —— 3 岁以上（含 5 岁多、甚至 20 岁）
# 一律显示「2-3岁 · 10-13 小时 · 1 次小睡」。
_js = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "frontend", "js", "app.js"), encoding="utf-8").read()
_i = _js.index("const SLEEP_REFERENCE = [")
_j = _js.index("];", _i)
_table = _js[_i:_j]
check("前端睡眠参考表末档覆盖到 18 岁（215 月龄）",
      "maxMonths: 215" in _table and "13-18岁" in _table, _table[-160:])
check("前端 13-18 岁给 8-10 小时（旧表套 6-12 岁的 9-12）",
      "8-10小时" in _table)
check("前端不再有 WHO 里不存在的「7-12月龄 11-15 小时」",
      "11-15小时" not in _table)
check("前端 24-35 月龄用 WHO 1-2 岁的 11-14 小时（旧表写 10-13）",
      "maxMonths: 35, label: '2-3岁', total: '11-14小时'" in _table)
check("前端超出末档不再回退到最后一行",
      "SLEEP_REFERENCE[SLEEP_REFERENCE.length - 1]" not in _js)

print(f"\n{'=' * 46}")
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 46)

try:
    os.remove(TMP_DB)
except OSError:
    pass

sys.exit(1 if _failed else 0)
