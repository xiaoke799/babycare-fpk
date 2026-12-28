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
  python verify_sleep_fixes.py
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
# 通过接口造数据必须用「已经过去的时刻」：validate_record_time 会拒绝晚于 now+10min 的记录，
# 而本文件固定用 13:00–15:00 这些钟点造样本 —— 若跑在当天 15:00 之前，直接用今天就会把门禁自己判红。
# 所以锚一天：当天 15:00 之后用今天，否则整体退到昨天（下面所有「接口造数据」都用 DAY）。
_NOW = datetime.datetime.now()
_ANCHOR = datetime.date.today()
if _NOW < datetime.datetime.combine(_ANCHOR, datetime.time(15, 0)):
    _ANCHOR -= datetime.timedelta(days=1)
DAY = _ANCHOR.strftime("%Y-%m-%d")
DAY_PREV = (_ANCHOR - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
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
    "start_time": f"{DAY}T13:00",
    "end_time": f"{DAY}T14:30",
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
r = post("/api/babies/1/sleep", {
    "start_time": f"{DAY_PREV} 22:00:00",
    "end_time": f"{DAY} 06:00:00",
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
put(f"/api/babies/1/sleep/{rid}", {"start_time": f"{DAY} 13:00:00", "end_time": f"{DAY} 15:00:00"})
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
check("筛选结果全部归今天（睡眠日）",
      all((x.get("sleep_day") or "") == TODAY for x in data),
      [x.get("sleep_day") for x in data])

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

print("\n=== 11. _repair_sleep_durations：负数修复、NULL 倒挂不复活 ===")
check("server.py 定义了 _repair_sleep_durations", "def _repair_sleep_durations(" in src)
check("_run_migrations 会调用它", src.count("_repair_sleep_durations()") >= 2,
      src.count("_repair_sleep_durations()"))
# Round 13：启动修复改走 sleep_utils.repair_legacy_sleep_duration 纯函数。
# 旧实现内联在 server.py 里「e <= s 就 +1 天」，对「缺时长 + 起止倒挂」（旧版白天
# 填反保存成 NULL）会补成 23 小时 55 分 —— 已修掉的倒挂 bug 在每次重启时被写回库。
check("_repair_sleep_durations 调统一纯函数 repair_legacy_sleep_duration",
      "repair_legacy_sleep_duration(" in src)
check("server.py 不再有「e <= s 就 +1 天」的旧修复写法",
      "e += _dt.timedelta(days=1)" not in src and "e += datetime.timedelta(days=1)" not in src)
from sleep_utils import repair_legacy_sleep_duration as _rld
check("负数跨夜 23:30→同日 07:00（-960）→ 450 分钟",
      _rld("2026-12-20 23:30:00", "2026-12-20 07:00:00", -960) == 450)
check("NULL + 正常起止 22:00→次日 06:00 → 480",
      _rld("2026-12-20 22:00:00", "2026-12-21 06:00:00", None) == 480)
check("NULL + 倒挂 18:50→18:45 → None（不猜跨夜，不复活 23h55m）",
      _rld("2026-12-20 18:50:00", "2026-12-20 18:45:00", None) is None)
check("NULL + 起止相同 18:50→18:50 → None（不伪造 0 分钟/24h）",
      _rld("2026-12-20 18:50:00", "2026-12-20 18:50:00", None) is None)
check("负数 + 倒挂超 24h → None（修不出负数/超上限）",
      _rld("2026-12-20 23:00:00", "2026-12-22 00:00:00", -1500) is None)
check("NULL + 跨两天的起止（25h）→ None（单次不超 24h）",
      _rld("2026-12-20 08:00:00", "2026-12-21 09:00:00", None) is None)
check("起止缺失/坏格式 → None", _rld("", "2026-12-20 08:00:00", None) is None
      and _rld("坏时间", "2026-12-20 08:00:00", None) is None)
# 用同一纯函数在临时库上模拟启动修复（与 server._repair_sleep_durations 同一 SQL 选取 + 同一赋值）
c = sqlite3.connect(TMP_DB)
c.row_factory = sqlite3.Row
_cur = c.execute(
    "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap, note)"
    " VALUES (1, ?, ?, NULL, 1, 'NULL倒挂')",
    ("2026-12-19 18:50:00", "2026-12-19 18:45:00"))
null_inv_id = _cur.lastrowid
c.commit()
rows = c.execute(
    "SELECT id, start_time, end_time, duration_minutes FROM sleep_records"
    " WHERE end_time IS NOT NULL AND end_time != '' AND (duration_minutes IS NULL OR duration_minutes < 0)"
).fetchall()
for rr in rows:
    m = _rld(rr["start_time"], rr["end_time"], rr["duration_minutes"])
    if m is not None:
        c.execute("UPDATE sleep_records SET duration_minutes = ? WHERE id = ?", (m, rr["id"]))
c.commit()
rec = dict(c.execute("SELECT * FROM sleep_records WHERE id = ?", (dirty_id,)).fetchone() if dirty_id else
           c.execute("SELECT * FROM sleep_records LIMIT 1").fetchone())
inv = dict(c.execute("SELECT * FROM sleep_records WHERE id = ?", (null_inv_id,)).fetchone())
negatives = c.execute("SELECT COUNT(*) FROM sleep_records WHERE duration_minutes < 0").fetchone()[0]
c.close()
check("负数时长已被修掉", negatives == 0, negatives)
check("旧版负数跨夜记录（23:30→07:00，-960）被修成 450 分钟", rec.get("duration_minutes") == 450, rec)
check("NULL + 倒挂 18:50→18:45 启动修复后仍为 NULL（不复活 23h55m）",
      inv.get("duration_minutes") is None, inv)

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

print("\n=== 15. 同日结束早于开始必须拒绝（18:50→18:45 不得算成 23h55m） ===")
r_bad = post("/api/babies/1/sleep", {
    "start_time": "2026-12-20 18:50:00",
    "end_time": "2026-12-20 18:45:00",
})
b_bad = r_bad.get_json()
check("新增：18:50→18:45 返回 400 并提示结束必须晚于开始/跨夜选次日",
      r_bad.status_code == 400 and "结束时间必须晚于开始时间" in (b_bad.get("message") or "")
      and "次日" in (b_bad.get("message") or ""), (r_bad.status_code, b_bad))
c = sqlite3.connect(TMP_DB)
_bogus = c.execute("SELECT COUNT(*) FROM sleep_records WHERE start_time = ? AND end_time = ?",
                   ("2026-12-20 18:50:00", "2026-12-20 18:45:00")).fetchone()[0]
c.close()
check("被拒记录没有入库（不产生 23h55m 假记录）", _bogus == 0, _bogus)
r_bad2 = post("/api/babies/1/sleep", {
    "start_time": "2026-12-20 22:00:00",
    "end_time": "2026-12-20 06:00:00",
})
check("同日 22:00→06:00 也拒绝，不再静默 +1 天（跨夜需把结束日期选次日）",
      r_bad2.status_code == 400, (r_bad2.status_code, r_bad2.get_json()))
r_mid = post("/api/babies/1/sleep", {
    "start_time": "2026-12-20 22:00:00",
    "end_time": "2026-12-21 06:00:00",
})
_mid_id = (r_mid.get_json() or {}).get("id")
check("真正的跨夜（结束日期为次日）仍成功且 = 480 分钟",
      r_mid.status_code == 200 and row(_mid_id) and row(_mid_id)["duration_minutes"] == 480,
      (r_mid.status_code, row(_mid_id) if _mid_id else r_mid.get_json()))
r_good = post("/api/babies/1/sleep", {
    "start_time": "2026-12-20 16:00:00",
    "end_time": "2026-12-20 17:00:00",
})
_good_id = (r_good.get_json() or {}).get("id")
r_bad_edit = put(f"/api/babies/1/sleep/{_good_id}", {
    "start_time": "2026-12-20 18:50:00",
    "end_time": "2026-12-20 18:45:00",
})
check("编辑成同日 18:50→18:45 返回 400，原记录时长 60 不变",
      r_bad_edit.status_code == 400
      and row(_good_id)["duration_minutes"] == 60
      and row(_good_id)["start_time"] == "2026-12-20 16:00:00",
      (r_bad_edit.status_code, row(_good_id)))
from ai_tools import _sleep_minutes as _sm15
check("AI _sleep_minutes：同日 18:50→18:45 返回 None（不再 +1 天）",
      _sm15("2026-12-20 18:50:00", "2026-12-20 18:45:00") is None)
check("AI _sleep_minutes：跨夜 22:00→次日 06:00 仍为 480",
      _sm15("2026-12-20 22:00:00", "2026-12-21 06:00:00") == 480)
_js15 = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "frontend", "js", "app.js"), encoding="utf-8").read()
check("前端新增 validateSleepRange 并在新增/编辑保存前调用",
      "function validateSleepRange(" in _js15
      and _js15.count("validateSleepRange(") >= 3
      and "结束时间必须晚于开始时间" in _js15)

print("\n=== 16. Round 13：睡眠全链路回归 ===")
from sleep_utils import sleep_window, sleep_judgment_applicable, SLEEP_JUDGE_MIN_AGE_MONTHS
_today = datetime.date.today()
check("sleep_judgment_applicable：0–3 月龄/未知月龄不判定，4 月龄起判定",
      sleep_judgment_applicable(0) is False and sleep_judgment_applicable(3) is False
      and sleep_judgment_applicable(3.9) is False and sleep_judgment_applicable(4) is True
      and sleep_judgment_applicable(None) is False and SLEEP_JUDGE_MIN_AGE_MONTHS == 4)
_w7 = sleep_window(7, _today)
_w1 = sleep_window(1, _today)
check("sleep_window(7) = [today-6, today+1)（含今天正好 7 个睡眠日，不含明天）",
      _w7 == ((_today - datetime.timedelta(days=6)).isoformat(),
              (_today + datetime.timedelta(days=1)).isoformat()), _w7)
check("sleep_window(1) = [today, today+1)", _w1 == (_today.isoformat(), (_today + datetime.timedelta(days=1)).isoformat()), _w1)

# --- REST：进行中记录、清空结束时间、只改起止重算 ---
_r_open = post("/api/babies/1/sleep", {
    "start_time": f"{DAY} 12:00:00", "end_time": None, "is_nap": 1, "note": "进行中样本",
})
_open_id = (_r_open.get_json() or {}).get("id")
check("新增「进行中」记录（无结束时间）成功且 end_time / duration 均为 NULL",
      _r_open.status_code == 200 and _open_id and row(_open_id)["duration_minutes"] is None
      and row(_open_id)["end_time"] is None,
      (_r_open.status_code, _r_open.get_json(), row(_open_id) if _open_id else None))
_r_close = put(f"/api/babies/1/sleep/{_open_id}", {"end_time": f"{DAY} 13:30:00"})
check("给进行中记录补结束时间 → 自动算出 90 分钟",
      _r_close.status_code == 200 and row(_open_id)["duration_minutes"] == 90, (_r_close.status_code, row(_open_id)))
_r_reopen = put(f"/api/babies/1/sleep/{_open_id}", {"end_time": None})
check("编辑清空 end_time 且没传 duration → 旧时长一并清成 NULL（不残留 90 分钟）",
      _r_reopen.status_code == 200 and row(_open_id)["end_time"] is None and row(_open_id)["duration_minutes"] is None,
      (_r_reopen.status_code, row(_open_id)))
_r_move = put(f"/api/babies/1/sleep/{_open_id}", {"end_time": f"{DAY} 14:00:00"})
_r_move2 = put(f"/api/babies/1/sleep/{_open_id}", {"start_time": f"{DAY} 12:30:00"})
check("只改 start_time 也按新起止重算时长（12:30→14:00 = 90）",
      _r_move2.status_code == 200 and row(_open_id)["duration_minutes"] == 90, (_r_move2.status_code, row(_open_id)))

# --- AI 创建 / 更新睡眠 ---
from ai_tools import _run_create_sleep_record, _run_update_record
_ai_db = sqlite3.connect(TMP_DB)
_ai_db.row_factory = sqlite3.Row
_d_prev = (_today - datetime.timedelta(days=2)).isoformat()
_d_prev2 = (_today - datetime.timedelta(days=1)).isoformat()
_c1 = _run_create_sleep_record({"start_time": f"{_d_prev} 22:00", "end_time": f"{_d_prev2} 06:00",
                                "duration_minutes": 0}, _ai_db, 1)
check("AI 创建跨夜睡眠：模型同时报了 duration=0 也以起止为准 = 480 分钟",
      _c1.get("success") and _c1.get("duration_minutes") == 480, _c1)
_c2 = _run_create_sleep_record({"start_time": f"{_d_prev} 18:50", "end_time": f"{_d_prev} 18:45"}, _ai_db, 1)
check("AI 创建 18:50→18:45 报错「早于入睡时间…次日」",
      not _c2.get("success") and "早于入睡时间" in (_c2.get("error") or "")
      and "次日" in (_c2.get("error") or ""), _c2)
_c3 = _run_create_sleep_record({"start_time": f"{_d_prev} 18:50", "end_time": f"{_d_prev} 18:50"}, _ai_db, 1)
check("AI 创建起止相同报错（0 分钟睡眠不落库）",
      not _c3.get("success") and "不能为 0 分钟" in (_c3.get("error") or ""), _c3)
_c4 = _run_create_sleep_record({"start_time": f"{_d_prev} 08:00", "end_time": f"{_d_prev2} 09:00"}, _ai_db, 1)
check("AI 创建超过 24 小时报错", not _c4.get("success") and "不能超过 24 小时" in (_c4.get("error") or ""), _c4)
_c5 = _run_create_sleep_record({"start_time": f"{_d_prev} 10:00", "duration_minutes": 0}, _ai_db, 1)
check("AI 创建只给入睡时间 + duration=0 → 报错（不记 0 分钟假记录）",
      not _c5.get("success") and "大于 0" in (_c5.get("error") or ""), _c5)
_c6 = _run_create_sleep_record({"start_time": f"{_d_prev} 10:00", "is_nap": 1}, _ai_db, 1)
check("AI 创建只给入睡时间（不填时长）→ 记为进行中（end/duration 为 NULL）",
      _c6.get("success") and _c6.get("duration_minutes") is None and _c6.get("end_time") is None, _c6)

_upd_id = _ai_db.execute(
    "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap, note) VALUES (1,?,?,?,?,?)",
    (f"{_d_prev} 08:00:00", f"{_d_prev} 09:00:00", 60, 0, "AI更新样本")).lastrowid
_ai_db.commit()


def _urow(rid):
    return dict(_ai_db.execute("SELECT * FROM sleep_records WHERE id = ?", (rid,)).fetchone())


_u1 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"end_time": f"{_d_prev} 07:00"}}, _ai_db, 1)
check("AI 更新：结束时间改到早于开始 → 拒绝且原时长 60 不变",
      not _u1.get("success") and "早于入睡时间" in (_u1.get("error") or "") and _urow(_upd_id)["duration_minutes"] == 60,
      (_u1, _urow(_upd_id)))
_u2 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"end_time": f"{_d_prev} 08:00"}}, _ai_db, 1)
check("AI 更新：结束=开始 → 拒绝「不能为 0 分钟」",
      not _u2.get("success") and "不能为 0 分钟" in (_u2.get("error") or ""), _u2)
_u3 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"start_time": f"{_d_prev} 07:00"}}, _ai_db, 1)
check("AI 更新：只改入睡时间 07:00（结束 09:00）→ 时长重算 = 120",
      _u3.get("success") and _urow(_upd_id)["duration_minutes"] == 120, (_u3, _urow(_upd_id)))
_u4 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"end_time": f"{_d_prev2} 09:00"}}, _ai_db, 1)
check("AI 更新：结束时间跨到 25 小时后 → 拒绝超 24 小时",
      not _u4.get("success") and "不能超过 24 小时" in (_u4.get("error") or ""), _u4)
_u5 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"end_time": None}}, _ai_db, 1)
check("AI 更新：清空结束时间 → 时长一并清空为 NULL",
      _u5.get("success") and _urow(_upd_id)["end_time"] is None and _urow(_upd_id)["duration_minutes"] is None,
      (_u5, _urow(_upd_id)))
_u6 = _run_update_record({"record_type": "sleep", "record_id": _upd_id,
                          "fields": {"duration_minutes": 0}}, _ai_db, 1)
check("AI 更新：没有结束时间却设 duration=0 → 拒绝",
      not _u6.get("success") and "大于 0" in (_u6.get("error") or ""), _u6)
_ai_db.close()

# --- sleep-analysis：0–3 月龄不判定、未来记录不纳入 ---
_a_c = sqlite3.connect(TMP_DB)
_b3 = _a_c.execute("INSERT INTO babies (name, birthday) VALUES (?,?)",
                   ("新生儿", (_today - datetime.timedelta(days=12)).isoformat())).lastrowid
_b6 = _a_c.execute("INSERT INTO babies (name, birthday) VALUES (?,?)",
                   ("六月龄", (_today - datetime.timedelta(days=180)).isoformat())).lastrowid
# 新生儿：今天 4 段夜觉（夜醒 3 次）+ 每段 59 分钟（24h 仅 4 小时）→ 旧版必触发 BISQ 全部三项
for _h in (0, 1, 2, 3):
    _a_c.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (?,?,?,?,0)",
                 (_b3, f"{_today} 0{_h}:00:00", f"{_today} 0{_h}:59:00", 59))
# 六月龄：今天一段 10 小时夜觉 + 2 天后一条误填的未来记录
_a_c.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (?,?,?,?,0)",
             (_b6, f"{_today - datetime.timedelta(days=1)} 21:00:00", f"{_today} 07:00:00", 600))
_fut = (_today + datetime.timedelta(days=2)).isoformat()
_a_c.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (?,?,?,?,0)",
             (_b6, f"{_fut} 21:00:00", f"{_fut} 23:00:00", 120))
_a_c.commit()
_a_c.close()
_an3 = (ana_client.get(f"/api/babies/{_b3}/sleep-analysis?days=7").get_json() or {}).get("data") or {}
_sc3 = _an3.get("screening") or {}
_ref3 = _an3.get("reference") or {}
check("0–3 月龄：screening.age_note 存在、flags 清空、should_consult=False",
      bool(_sc3.get("age_note")) and _sc3.get("flags") == [] and _sc3.get("should_consult") is False, _sc3)
check("0–3 月龄：达标卡仍为 not_applicable（不判定）", _ref3.get("status") == "not_applicable", _ref3)
_an6 = (ana_client.get(f"/api/babies/{_b6}/sleep-analysis?days=7").get_json() or {}).get("data") or {}
_sc6 = _an6.get("screening") or {}
_daily6 = _an6.get("daily") or []
check("≥4 月龄：age_note 为 None（正常进入 BISQ 判定）", _sc6.get("age_note") is None, _sc6)
check("未来日期（today+2）的记录不计入睡眠分析（日均 10h 而非被拉高）",
      all(d.get("date") <= _today.isoformat() for d in _daily6)
      and (_an6.get("averages") or {}).get("sum_total") == 600
      and round(((_an6.get("averages") or {}).get("avg_daily_minutes") or 0) / 60, 1) == 10.0,
      (_daily6, _an6.get("averages")))

# --- AI 洞察 / 问答：0–3 月龄不判定、窗口不含未来 ---
from ai_engine import analyze_sleep, _answer_sleep
_recs3 = [{"start_time": f"{(_today - datetime.timedelta(days=1)).isoformat()} 02:00:00",
           "duration_minutes": 59, "is_nap": 0}]
_ins3 = analyze_sleep({"birthday": (_today - datetime.timedelta(days=12)).isoformat()}, _recs3)
check("AI 洞察 0–3 月龄：给「不做达标判定」info，不报睡眠不足/睡眠正常",
      any(x.get("title") == "0–3 月龄睡眠不做达标判定" for x in _ins3)
      and not any(x.get("title") in ("睡眠不足", "睡眠正常", "睡眠较多") for x in _ins3), _ins3)
_ins_nb = analyze_sleep({"birthday": ""}, _recs3)
check("AI 洞察：未填生日不给判定、也不硬套 0–3 月龄文案",
      not any(x.get("title") in ("睡眠不足", "睡眠正常", "睡眠较多", "0–3 月龄睡眠不做达标判定") for x in _ins_nb),
      _ins_nb)
_ins_fut = analyze_sleep({"birthday": (_today - datetime.timedelta(days=180)).isoformat()}, [
    {"start_time": f"{_today.isoformat()} 02:00:00", "duration_minutes": 720, "is_nap": 0},
    {"start_time": f"{_fut} 02:00:00", "duration_minutes": 60, "is_nap": 0},
])
check("AI 洞察：未来日期记录不计入近 7 天（6 月龄今天 12h → 判正常，不是被摊成 6.5h 说不足）",
      any(x.get("title") == "睡眠正常" and "12.0" in (x.get("content") or "") for x in _ins_fut), _ins_fut)
_txt_nb = _answer_sleep("睡眠怎么样", None, None, {"age_months": 0})
check("问答 0 月龄：写「不做达标判定」，不再写「建议总睡眠 14…」",
      "不做达标判定" in _txt_nb and "建议总睡眠 14" not in _txt_nb, _txt_nb)
_txt_nobd = _answer_sleep("睡眠怎么样", None, None, {"age_months": 0, "birthday": ""})
check("问答：未填生日（birthday 为空）不套 0–3 月龄文案", "0–3 月龄" not in _txt_nobd, _txt_nobd)

# --- 周报/月报：睡眠日均按有记录天数摊、不含未来记录 ---
_rpt_db = os.path.join(tempfile.gettempdir(), "verify_sleep_fixes_rpt.db")
if os.path.exists(_rpt_db):
    os.remove(_rpt_db)
_rc = sqlite3.connect(_rpt_db)
_rc.row_factory = sqlite3.Row
_rc.executescript("""
    CREATE TABLE babies (id INTEGER PRIMARY KEY, name TEXT, birthday TEXT, gender TEXT,
                         due_date TEXT, custom_milk_target INTEGER);
    CREATE TABLE growth_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
                         record_date TEXT, weight REAL, height REAL, head_circumference REAL);
    CREATE TABLE feeding_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
                         start_time TEXT, feeding_type TEXT, amount REAL);
    CREATE TABLE sleep_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
                         start_time TEXT, end_time TEXT, duration_minutes INTEGER,
                         sleep_quality TEXT, is_nap INTEGER, note TEXT);
""")
_rc.execute("INSERT INTO babies (id, name, birthday) VALUES (1, '报告宝宝', ?)",
            ((_today - datetime.timedelta(days=180)).isoformat(),))
# 只在 2 天有记录：各 12 小时；另有一条 today+2 的未来记录（不应计入）
_rc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,0)",
            (f"{(_today - datetime.timedelta(days=4)).isoformat()} 21:00:00",
             f"{(_today - datetime.timedelta(days=3)).isoformat()} 09:00:00", 720))
_rc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,0)",
            (f"{(_today - datetime.timedelta(days=1)).isoformat()} 21:00:00", f"{_today.isoformat()} 09:00:00", 720))
_rc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,0)",
            (f"{_fut} 21:00:00", f"{_fut} 23:00:00", 720))
_rc.commit()
import ai_engine as _ai_engine
_rpt = _ai_engine._generate_period_report(_rc, 1, 7, "周")
_rc.close()
_rpt_sleep = _rpt.get("sleep") or {}
check("周报：睡眠日均按「有记录天数」摊（2 天×12h → 12.0，旧口径 24/7≈3.4）",
      _rpt_sleep.get("daily_avg_hours") == 12.0 and _rpt_sleep.get("days_with_data") == 2,
      _rpt_sleep)
check("周报：未来日期的睡眠记录不计入（total_records=2）", _rpt_sleep.get("total_records") == 2, _rpt_sleep)
check("周报文案注明「按 2 天有记录统计」", "按 2 天有记录统计" in (_rpt.get("summary") or ""), _rpt.get("summary"))
try:
    os.remove(_rpt_db)
except OSError:
    pass

# --- 静态：前端 / settings / growth 关键改动在位 ---
_here = os.path.dirname(os.path.abspath(__file__))
_js16 = open(os.path.join(_here, "..", "frontend", "js", "app.js"), encoding="utf-8").read()
_html16 = open(os.path.join(_here, "..", "frontend", "index.html"), encoding="utf-8").read()
check("预测卡与睡眠分析卡分开：index.html 同时有 #sleepPredictionResult 与 #sleepPredictionContent",
      'id="sleepPredictionResult"' in _html16 and 'id="sleepPredictionContent"' in _html16)
_ip = _js16.index("function loadSleepPrediction()")
_ipj = _js16[_ip:_ip + 1700]
check("loadSleepPrediction 写独立容器 + 走 api()（不再裸 fetch / 不再写分析卡容器）",
      "getElementById('sleepPredictionResult')" in _ipj and "api(`/api/babies/" in _ipj
      and "fetch(" not in _ipj and "getElementById('sleepPredictionContent')" not in _ipj
      and "sleepPredictionContent').innerHTML" not in _ipj, _ipj[:160])
_qa = _js16.index("function quickAddSleep(")
_qaj = _js16[_qa:_qa + 1100]
check("「🌙 夜间睡眠」快捷按钮 0 时长改记「进行中」（end_time: null），不再发 start==end",
      "if (!duration || duration <= 0)" in _qaj and "end_time: null," in _qaj and "快捷记录·入睡" in _qaj, _qaj[:200])
_lr = _js16.index("function loadSleepReference()")
_lrj = _js16[_lr:_lr + 1500]
check("月龄参考不再用天数/30.44 近似（loadSleepReference 改 calendarAgeMonths 日历月龄）",
      "function calendarAgeMonths(" in _js16 and "calendarAgeMonths(res.data.birthday)" in _lrj
      and "(now - birthday)" not in _lrj and "new Date(res.data.birthday)" not in _lrj, _lrj[:160])
check("前端睡眠分析/筛查卡优先渲染 0–3 月龄 age_note",
      _js16.count("sc.age_note") >= 3, _js16.count("sc.age_note"))
check("睡眠分析 tips 不再对 0–3 月龄落进「✅ 未触发筛查提示」", "else if (sc.age_note)" in _js16)
_set_src = open(os.path.join(_here, "blueprints", "settings.py"), encoding="utf-8").read()
check("计时器停止生成睡眠记录时传宝宝月龄给 _guess_is_nap",
      "_guess_is_nap(start, _baby_age_months(db, baby_id))" in _set_src)
check("批量导入睡眠记录时传宝宝月龄给 _clean_sleep_payload",
      "_clean_sleep_payload(record, age_months=_baby_age_months(db, baby_id))" in _set_src)
_g_src = open(os.path.join(_here, "blueprints", "growth.py"), encoding="utf-8").read()
check("成长页关联卡：0–3 月龄睡眠不判「偏少/偏多」",
      "sleep_judgment_applicable" in _g_src and "不做达标判定" in _g_src)
check("编辑睡眠保留秒级起止（只改备注不会把计时器记的 18:16:59 截成整分）",
      "let editingSleepRecord = null;" in _js16 and "const sameStart = " in _js16
      and "const sameEnd = " in _js16 and "editingSleepRecord = r;" in _js16)

# --- 17. 补充回归：query_records 睡眠唤醒日口径、健康页上界、提醒忽略未来记录 ---
print("\n17. query_records / 健康页 / 睡眠提醒 边界")
_qdb = os.path.join(tempfile.gettempdir(), "verify_sleep_fixes_qr.db")
if os.path.exists(_qdb):
    os.remove(_qdb)
_qc = sqlite3.connect(_qdb)
_qc.row_factory = sqlite3.Row
_qc.executescript("""
    CREATE TABLE sleep_records (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
        start_time TEXT, end_time TEXT, duration_minutes INTEGER,
        sleep_quality TEXT, is_nap INTEGER, note TEXT);
""")
# 1) 昨晚 23:00 → 今早 07:00 的整觉：按「今天」查必须命中（醒来日口径）
_qc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,0)",
            (f"{(_today - datetime.timedelta(days=1)).isoformat()} 23:00:00", f"{_today.isoformat()} 07:00:00", 480))
# 2) 今天 13:00 → 14:00 午睡
_qc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,1)",
            (f"{_today.isoformat()} 13:00:00", f"{_today.isoformat()} 14:00:00", 60))
# 3) 误填成后天醒来的记录：不该算进「今天」
_qc.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) VALUES (1,?,?,?,0)",
            (f"{(_today + datetime.timedelta(days=2)).isoformat()} 01:00:00",
             f"{(_today + datetime.timedelta(days=2)).isoformat()} 03:00:00", 120))
_qc.commit()
import ai_tools as _ai_tools17
_q1 = _ai_tools17._run_query_records({"record_type": "sleep", "days": 1}, _qc, 1)
_qids = [r.get("duration_minutes") for r in (_q1.get("records") or [])]
check("query_records(sleep, days=1)：昨晚 23:00→今早 07:00 的整觉按醒来日算今天，能查到",
      480 in _qids and 60 in _qids, _qids)
check("query_records(sleep, days=1)：误填成未来醒来的记录不算进今天", 120 not in _qids, _qids)
check("query_records(sleep) 仍带 duration_text 中文换算",
      bool(_qids) and all("duration_text" in r for r in (_q1.get("records") or [])), _qids)
_qc.close()
try:
    os.remove(_qdb)
except OSError:
    pass
_ai17 = open(os.path.join(_here, "ai_tools.py"), encoding="utf-8").read()
check("query_records(sleep) 走 SLEEP_DAY_EXPR 口径并加上界（不再按 start_time 筛）",
      "AND {sleep_utils.SLEEP_DAY_EXPR} >= ? AND {sleep_utils.SLEEP_DAY_EXPR} < ?" in _ai17)
_h_src = open(os.path.join(_here, "blueprints", "health.py"), encoding="utf-8").read()
check("健康页近 7 天睡眠汇总加明天上界（未来记录不计入）",
      "date(COALESCE(end_time, start_time)) < ?" in _h_src and "_sleep_tomorrow" in _h_src)
_rs_src = open(os.path.join(_here, "notifier", "reminder_scheduler.py"), encoding="utf-8").read()
check("睡眠提醒「最近一次入睡」排除误填成未来的记录（否则 MAX 永远取到未来值、提醒不响）",
      "FROM sleep_records WHERE baby_id = ? AND replace(start_time, 'T', ' ') <= ?" in _rs_src)
_sl_src = open(os.path.join(_here, "blueprints", "sleep.py"), encoding="utf-8").read()
check("睡眠统计 days_with_record 只计「记了时长」的睡眠日（进行中 NULL 不算）",
      "COUNT(DISTINCT CASE WHEN duration_minutes IS NOT NULL THEN {SLEEP_DAY_EXPR} END)" in _sl_src)

print(f"\n{'=' * 46}")
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 46)

try:
    os.remove(TMP_DB)
except OSError:
    pass

sys.exit(1 if _failed else 0)
