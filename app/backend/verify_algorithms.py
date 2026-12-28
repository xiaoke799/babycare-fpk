#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
算法回归：把 6 个 P0 与关键 P1 的**具体数值**钉成断言。

与 verify_health_archive.py 的分工：
- 那个脚本验「接口不 5xx、字段不丢」；
- 这个脚本验「有数据时算得对不对」，每条对应审查报告里的一个缺陷编号。

跑法：
  python verify_algorithms.py
"""

import os
import sys
import tempfile
import datetime as dt
from statistics import NormalDist  # A2 用：验证 z 与百分位同源（Φ(z) 应对上百分位）

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_algo_verify_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB

# Windows 没有 fcntl，先打桩再 import server
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server
import growth_utils as gu

_passed = 0
_failed = 0


def check(name, cond, extra=""):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  [OK]   {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + ("  -> " + str(extra) if extra != "" else ""))


# ==================== A. 纯函数 ====================

print("\n=== A1. 日历月加算：计划日不得早于满月龄 ===")
check("1/31 + 1 月 → 2/29（闰年月末对齐）",
      gu.add_calendar_months("2024-01-31", 1) == dt.date(2024, 2, 29),
      gu.add_calendar_months("2024-01-31", 1))
check("2023/01/31 + 1 月 → 2/28",
      gu.add_calendar_months("2023-01-31", 1) == dt.date(2023, 2, 28),
      gu.add_calendar_months("2023-01-31", 1))
check("8/31 + 6 月 → 次年 2/28",
      gu.add_calendar_months("2025-08-31", 6) == dt.date(2026, 2, 28),
      gu.add_calendar_months("2025-08-31", 6))
check("+0 月返回原日、非法输入返回 None",
      gu.add_calendar_months("2026-03-01", 0) == dt.date(2026, 3, 1)
      and gu.add_calendar_months("not-a-date", 3) is None)

print("\n=== A1b. 月龄天数：月末出生必须按锚点判定（不能比较「日」）===")
from blueprints.development import _asq_match  # noqa: E402  (server 已导入完)
check("1/31 出生、2/28 → 满 1 个月 0 天（旧写法给 0 个月 28 天）",
      gu.age_months_days("2026-01-31", "2026-02-28") == (1, 0),
      gu.age_months_days("2026-01-31", "2026-02-28"))
check("1/31 出生、2/27 → 尚未满月 (0,27)",
      gu.age_months_days("2026-01-31", "2026-02-27") == (0, 27),
      gu.age_months_days("2026-01-31", "2026-02-27"))
check("闰年 1/31 出生、2/29 → (1,0)",
      gu.age_months_days("2024-01-31", "2024-02-29") == (1, 0),
      gu.age_months_days("2024-01-31", "2024-02-29"))
check("3/31 出生、4/30 → (1,0)；8/31 出生、9/30 → (1,0)",
      gu.age_months_days("2026-03-31", "2026-04-30") == (1, 0)
      and gu.age_months_days("2026-08-31", "2026-09-30") == (1, 0))
check("普通日期口径不变：6/15 出生、12/15 → 满 6 个月",
      gu.age_months_floor("2026-06-15", "2026-12-15") == 6,
      gu.age_months_floor("2026-06-15", "2026-12-15"))
check("未出生 / 非法生日 → None",
      gu.age_months_days("2026-12-15", "2026-12-14") is None
      and gu.age_months_floor("bad-date") is None)
check("1/31 出生的宝宝在 2/28 命中 ASQ 2 月龄问卷窗口",
      _asq_match(gu.age_months_days("2026-01-31", "2026-02-28"))[0] == 2
      and _asq_match(gu.age_months_days("2026-01-31", "2026-02-28"))[2] is True,
      _asq_match(gu.age_months_days("2026-01-31", "2026-02-28")))

print("\n=== A2. 百分位：z 空间插值 + 边界 + z 与百分位同源 ===")
REF = {"p3": 46.3, "p15": 48.5, "p50": 50.0, "p85": 51.5, "p97": 53.7}
check("中位数处百分位≈50",
      49.0 <= gu.percentile_from_ref(50.0, REF) <= 51.0,
      gu.percentile_from_ref(50.0, REF))
check("P15 处百分位≈15",
      14.0 <= gu.percentile_from_ref(48.5, REF) <= 16.0,
      gu.percentile_from_ref(48.5, REF))
check("P85 处百分位≈85",
      84.0 <= gu.percentile_from_ref(51.5, REF) <= 86.0,
      gu.percentile_from_ref(51.5, REF))
check("恰好等于 P3 归入 P3-P15（边界不再下沉一档）",
      gu.classify_percentile(46.3, REF) == "P3-P15",
      gu.classify_percentile(46.3, REF))
check("恰好等于 P97 归入 P85-P97（边界不再升一档，与 P3 侧对称）",
      gu.classify_percentile(53.7, REF) == "P85-P97",
      gu.classify_percentile(53.7, REF))
check("P97 略下方（四舍五入到 97.0）也不跳 >P97",
      gu.classify_percentile(53.69, REF) == "P85-P97",
      gu.classify_percentile(53.69, REF))
check("z_score_approx 在 P85 处≈+1.0364（锚点精确）",
      abs(gu.z_score_approx(51.5, REF) - 1.0364) < 0.01,
      gu.z_score_approx(51.5, REF))
check("z_score_approx 在 P97 处≈+1.8808（不再失真成 +2.56）",
      abs(gu.z_score_approx(53.7, REF) - 1.8808) < 0.01,
      gu.z_score_approx(53.7, REF))
check("z_score_approx 在 P3 处≈-1.8808",
      abs(gu.z_score_approx(46.3, REF) + 1.8808) < 0.01,
      gu.z_score_approx(46.3, REF))
_dz = max(abs(round(NormalDist().cdf(gu.z_score_approx(v, REF)) * 100, 1)
              - gu.percentile_from_ref(v, REF))
          for v in (46.3, 47.0, 48.5, 49.0, 50.0, 51.5, 52.5, 53.7, 60.0))
check("z 与百分位同源：Φ(z) 与 percentile_from_ref 偏差 ≤0.2 个百分点（z 保留 2 位的舍入）",
      _dz <= 0.2, f"最大偏差 {_dz}")
check("越界（>P97）不返回 None 而是 >P97",
      gu.classify_percentile(60.0, REF) == ">P97",
      gu.classify_percentile(60.0, REF))
check("参考表越界时 interpolate 返回 None（clamp=False）",
      gu.interpolate_reference(
          [{"age_in_days": 0, "p3": 1, "p15": 2, "p50": 3, "p85": 4, "p97": 5}],
          9999, clamp=False) is None)

print("\n=== A3. 生长速度：多点回归 + 跨度门槛 ===")
_pts = [("2026-01-01", 5.0), ("2026-01-15", 5.3), ("2026-02-01", 5.6), ("2026-02-15", 5.9)]
_v = gu.velocity_from_points(_pts)
check("45 天 +0.9kg → 约 20g/天",
      _v and abs(_v["daily"] * 1000 - 20) < 1.0, _v)
check("跨度 ≥14 天标记 reliable",
      bool(_v and _v["reliable"]))
_v2 = gu.velocity_from_points([("2026-01-01", 5.0), ("2026-01-03", 5.1)])
check("跨度仅 2 天 → reliable=False（不据此下结论）",
      _v2 and _v2["reliable"] is False, _v2)
_v3 = gu.velocity_from_points([("2026-01-01", 5.0), ("2026-01-01", 5.2)])
check("同日两点 → 返回 None（不能除 0）", _v3 is None, _v3)

print("\n=== A4. 入睡钟点：圆周均值/离散度 ===")
from blueprints import analytics as _an  # noqa: E402  (需要 server 先导入完)
_mins = [23 * 60 + 20, 23 * 60 + 50, 10, 40]
_m = _an._circular_mean_minutes(_mins)
_sd = _an._circular_sd_minutes(_mins, _m)
check("23:20/23:50/00:10/00:40 的均值 = 00:00（旧实现算成 12:00）",
      _m == 0, _m)
check("离散度约 29 分钟（旧实现 695 分钟）",
      _sd is not None and 26 <= _sd <= 31, _sd)

print("\n=== A5. 发热阈值与分级 ===")
from blueprints.health import classify_fever, FEVER_THRESHOLDS  # noqa: E402
check("腋温界值 37.5、耳温 38.0",
      FEVER_THRESHOLDS["armpit"] == 37.5 and FEVER_THRESHOLDS["ear"] == 38.0,
      FEVER_THRESHOLDS)
check("37.4 不算发热（旧实现按 37.3 会报警）",
      classify_fever(37.4)["code"] == "normal")
check("37.5 低热 / 38.5 中等热",
      classify_fever(37.5)["code"] == "low" and classify_fever(38.5)["code"] == "moderate")
check("39.2 高热 / 41.0 超高热",
      classify_fever(39.2)["code"] == "high" and classify_fever(41.0)["code"] == "super_high")

print("\n=== A6. 小睡窗口按月龄分档 ===")
from blueprints.sleep import nap_window  # noqa: E402
check("0-6 月龄放宽到 6:00–19:00", nap_window(3) == (6, 19), nap_window(3))
check("6 月龄以上收紧到 8:00–18:00", nap_window(9) == (8, 18), nap_window(9))

print("\n=== A7. 预产期合法性（错误预产期不得污染矫正月龄）===")
_b1, _c1 = gu.effective_age_basis("2026-01-01", "2026-09-01", 30)
check("预产期晚于生日 240 天 → 忽略，不纠正",
      _c1 is False and _b1 == dt.date(2026, 1, 1))
_b2, _c2 = gu.effective_age_basis("2026-01-01", "2025-12-01", 30)
check("预产期早于生日 → 忽略", _c2 is False)
_b3, _c3 = gu.effective_age_basis("2026-01-01", "2026-02-15", 45)
check("合法预产期（+45 天）→ 按预产期纠正",
      _c3 is True and _b3 == dt.date(2026, 2, 15))

print("\n=== A8. 逻辑月龄按日历月锚点取整（不能 days/30.4375）===")
# 背景：utils.get_baby_age_months 原实现是 int(days/30.4375)。
# 1/1 出生、次年 1/1（整 1 岁）只有 365 天，365/30.4375=11.99 → 11 月龄，
# 于是 stage_of / 发育特点 / 辅食 / 活动全部按 11 月龄给，规规矩矩地错一档。
import utils as _u  # noqa: E402
check("整 12 月龄生日当天判 12（旧口径 11）",
      _u.age_months_logical("2025-01-01", None, "2026-01-01") == 12,
      _u.age_months_logical("2025-01-01", None, "2026-01-01"))
check("满 12 月龄前一天仍判 11",
      _u.age_months_logical("2025-01-01", None, "2025-12-31") == 11)
check("月末出生按锚点：1/31 出生、2/28 已满 1 个月",
      _u.age_months_logical("2026-01-31", None, "2026-02-28") == 1
      and _u.age_months_logical("2026-01-31", None, "2026-02-27") == 0)
check("早产儿未满 24 月龄用预产期基线（2026-06-01 判 4 月龄而非 5）",
      _u.age_months_logical("2026-01-01", "2026-02-01", "2026-06-01") == 4)
check("满 24 月龄后停止纠正（回到实际生日）",
      _u.age_months_logical("2024-01-01", "2024-02-01", "2026-06-01") == 29)
check("生日在未来 / 非法日期都归 0，不抛异常",
      _u.age_months_logical("2026-12-31", None, "2026-12-15") == 0
      and _u.age_months_logical("garbage", None, "2026-12-15") == 0)
check("对外函数 get_baby_age_months 与 age_months_logical 同一口径",
      _u.get_baby_age_months("2025-01-01") == _u.age_months_logical("2025-01-01", None))

# ==================== B. 接口级（临时库）====================

print("\n=== B0. 建库 ===")
server.init_db()
try:
    server._run_migrations()
except Exception as _e:  # 迁移告警不阻断
    print(f"  [警告] 迁移抛异常（继续）：{_e}")

TODAY = dt.date.today()
BIRTH = (TODAY - dt.timedelta(days=240)).strftime("%Y-%m-%d")  # 约 7.9 月龄


def _ts(d, hh, mi):
    return f"{d.strftime('%Y-%m-%d')} {hh:02d}:{mi:02d}:00"


import sqlite3  # noqa: E402

conn = sqlite3.connect(TMP_DB)
conn.execute(
    "INSERT INTO babies (id, name, birthday, gender) VALUES (1, '达标宝宝', ?, 'boy')",
    (BIRTH,),
)
conn.execute(
    "INSERT INTO babies (id, name, birthday, gender) VALUES (2, '预测宝宝', ?, 'girl')",
    (BIRTH,),
)

# --- baby 1：7 天窗口里只记 3 天，每天真实睡 13 小时（510 + 90*3 = 780 分钟）
for k in (3, 2, 1):  # 夜觉：D 21:30 → D+1 06:00
    d = TODAY - dt.timedelta(days=k)
    conn.execute(
        "INSERT INTO sleep_records (baby_id,start_time,end_time,duration_minutes,sleep_quality,is_nap,note)"
        " VALUES (?,?,?,?,?,?,?)",
        (1, _ts(d, 21, 30), _ts(d + dt.timedelta(days=1), 6, 0), 510, "good", 0, ""),
    )
for k in (2, 1, 0):  # 三段小睡
    d = TODAY - dt.timedelta(days=k)
    for (h1, m1, h2, m2) in ((9, 0, 10, 30), (13, 0, 14, 30), (16, 30, 18, 0)):
        conn.execute(
            "INSERT INTO sleep_records (baby_id,start_time,end_time,duration_minutes,sleep_quality,is_nap,note)"
            " VALUES (?,?,?,?,?,?,?)",
            (1, _ts(d, h1, m1), _ts(d, h2, m2), 90, "normal", 1, ""),
        )

# --- baby 2：每天固定 09:00/12:00/15:00 各睡 60 分钟（间隔恒为 3 小时）
for k in (2, 1, 0):
    d = TODAY - dt.timedelta(days=k)
    for h in (9, 12, 15):
        conn.execute(
            "INSERT INTO sleep_records (baby_id,start_time,end_time,duration_minutes,sleep_quality,is_nap,note)"
            " VALUES (?,?,?,?,?,?,?)",
            (2, _ts(d, h, 0), _ts(d, h + 1, 0), 60, "good", 1, ""),
        )

# --- 生长：3 个时点，60 天 +2.0kg → 约 33g/天
for k, w in ((60, 6.5), (30, 7.4), (0, 8.5)):
    conn.execute(
        "INSERT INTO growth_records (baby_id, record_date, weight, height) VALUES (1, ?, ?, ?)",
        ((TODAY - dt.timedelta(days=k)).strftime("%Y-%m-%d"), w, 65 + (60 - k) * 0.12),
    )

# --- 体检：只写 record_date + 身高体重，**故意不写 age_months**（复现 P0-5 前提）
conn.execute(
    "INSERT INTO health_records (baby_id, record_date, record_type, title, height, weight)"
    " VALUES (1, ?, 'routine', '常规体检', 70.0, 8.5)",
    ((TODAY - dt.timedelta(days=10)).strftime("%Y-%m-%d"),),
)

# --- 疫苗：一条 scheduled_date 为 NULL 的历史脏行（复现 P0-4 的 500）
conn.execute(
    "INSERT INTO vaccine_details (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date, status)"
    " VALUES (1, '乙肝疫苗', 'free', 1, NULL, 'pending')"
)
conn.commit()
conn.close()

app = server.app
client = app.test_client()
# 会话登录恒为管理员，与生产同权限（否则全部接口 needAuth → 401）
with client.session_transaction() as sess:
    sess["authenticated"] = True

print("\n=== B1. 睡眠达标：日均按「有记录的天数」摊 ===")
_r = client.get("/api/babies/1/sleep-analysis").get_json() or {}
_ref = (_r.get("data") or {}).get("reference") or {}
check("接口成功", _r.get("success") is True, _r)
check("日均 ≈13.0 小时（旧实现按 /7 会算成 5.6）",
      abs((_ref.get("actual_hours") or 0) - 13.0) <= 0.2,
      _ref.get("actual_hours"))
check("data_days=3（分母是记录天数，不是窗口天数）",
      _ref.get("data_days") == 3, _ref.get("data_days"))
check("判定为达标（13 小时落在 7-11 月龄 12-16 区间内）",
      _ref.get("status") == "ok", _ref.get("status"))
check("返回区间而非单值", isinstance(_ref.get("range_hours"), list), _ref.get("range_hours"))

print("\n=== B1b. WHO 24h 睡眠区间按 WHO 自己的月龄分段（不迁就 Galland 档）===")
from sleep_utils import galland_band as _gb  # noqa: E402
check("3 月龄 → 14–17h（旧实现给 12–16，把 0-3 月的下限抹掉 2 小时）",
      (_gb(3) or {}).get("who_24h") == (14.0, 17.0), (_gb(3) or {}).get("who_24h"))
check("4 月龄 → 12–16h（4-11 月段）",
      (_gb(4) or {}).get("who_24h") == (12.0, 16.0), (_gb(4) or {}).get("who_24h"))
check("11 月龄 → 12–16h、12 月龄 → 11–14h（分界在 11/12）",
      (_gb(11) or {}).get("who_24h") == (12.0, 16.0)
      and (_gb(12) or {}).get("who_24h") == (11.0, 14.0))
check("35 月龄 → 11–14h、36 月龄 → 10–13h（分界在 35/36）",
      (_gb(35) or {}).get("who_24h") == (11.0, 14.0)
      and (_gb(36) or {}).get("who_24h") == (10.0, 13.0))
check("Galland 段与 WHO 段可以落在不同档（3 月龄：Galland ≤3 月，WHO 0-3 月）",
      (_gb(3) or {}).get("age_band") == "3m"
      and (_gb(3) or {}).get("total_h") == (13.6, 9.4, 17.8))

print("\n=== B2. 睡眠预测：只加一次间隔 ===")
_p = client.get("/api/babies/2/sleep-prediction").get_json() or {}
_pred = _p.get("data") or {}
check("接口成功", _p.get("success") is True, _p)
check("平均间隔 = 3.0 小时",
      abs((_pred.get("avg_interval_hours") or 0) - 3.0) < 0.05,
      _pred.get("avg_interval_hours"))
check("下次入睡 = 15:00 + 3h = 18:00（旧实现会得 19:00）",
      _pred.get("next_sleep_time") == "18:00", _pred.get("next_sleep_time"))
check("置信度随样本量上升（6 个间隔 → 70%）",
      _pred.get("confidence") == 70, _pred.get("confidence"))

print("\n=== B3. 疫苗状态：scheduled_date 为 NULL 不得 500 ===")
_s = client.get("/api/babies/1/vaccines/status")
check("HTTP 200（旧实现在 None < str 处抛 TypeError → 500）", _s.status_code == 200, _s.status_code)
_sd = (_s.get_json() or {}).get("data") or {}
check("overdue 是数字而不是报错", isinstance(_sd.get("overdue"), int), _sd.get("overdue"))
check("完成率分母是「已到月龄的剂次数」（due_total > 0）",
      isinstance(_sd.get("due_total"), int) and _sd.get("due_total") > 0, _sd.get("due_total"))
check("完成率在 0-100 之间", 0 <= (_sd.get("completion_rate") or 0) <= 100, _sd.get("completion_rate"))

print("\n=== B4. 生长百分位曲线：不再恒空 ===")
_g = client.get("/api/health/growth/percentile/1").get_json() or {}
check("接口成功", _g.get("success") is True, _g)
check("height_data 非空（旧实现因 age_months 恒 NULL 全被 continue）",
      len(_g.get("height_data") or []) > 0, len(_g.get("height_data") or []))
check("weight_data 非空", len(_g.get("weight_data") or []) > 0, len(_g.get("weight_data") or []))
_hp = [x.get("percentile") for x in (_g.get("height_data") or [])]
check("百分位是 0-100 的数值",
      bool(_hp) and all(p is not None and 0 <= p <= 100 for p in _hp), _hp)

print("\n=== B5. 生长速度：回归口径 ===")
_vr = client.get("/api/babies/1/growth-velocity").get_json() or {}
_vd = _vr.get("data") or {}
check("接口成功", _vr.get("success") is True, _vr)
check("weight_velocity 存在", _vd.get("weight_velocity") is not None, _vd)
check("速度基准标了 reliable",
      ((_vd.get("weight_basis") or {}).get("reliable")) is True, _vd.get("weight_basis"))
check("日均增重约 33g（2kg / 60 天）",
      abs((_vd.get("weight_velocity") or 0) * 1000 - 33.3) < 2.0,
      (_vd.get("weight_velocity") or 0) * 1000)

print("\n=== B6. ASQ 问卷档位：按施测窗口定位，而不是按月龄就近 ===")
from blueprints.development import _asq_match, _asq_age_md

iv, note, matched = _asq_match((25, 0))
check("25 个月 0 天 → 24 月龄问卷（旧实现就近匹配给 27，题项超前两个月）",
      iv == 24 and matched is True, (iv, note))
iv, note, matched = _asq_match((25, 20))
check("25 个月 20 天 → 27 月龄问卷（跨过 25 个月 15 天 的分界）",
      iv == 27 and matched is True, (iv, note))
iv, note, matched = _asq_match((39, 0))
check("39 个月 0 天 → 42 月龄问卷（窗口起点，不是 36）",
      iv == 42 and matched is True, (iv, note))
iv, note, matched = _asq_match((1, 0))
check("1 个月 0 天 → 2 月龄问卷", iv == 2 and matched is True, (iv, note))
iv, note, matched = _asq_match((70, 0))
check("70 个月 → 超出全部窗口，matched=False 且说明里点明超范围",
      matched is False and "超出" in note, (iv, note))
md = _asq_age_md("2025-01-31", "2025-03-01")
check("1/31 出生、3/1 施测 = 1 个月 1 天（2/28 即满月，不能用 30.44 天折算）",
      md == (1, 1), md)

print("\n=== B7. 发热分级 vs 必须就医指征（两件事分开判）===")
from blueprints.health import classify_fever, urgent_referral

_lev = classify_fever(38.0)
check("38.0°C 在通用分级里只是「低热」", _lev["code"] == "low", _lev)
check("但 2 月龄 38.0°C 必须就医（旧实现只在文案里提，没有结构化字段）",
      urgent_referral(60, 38.0)[0] is True, urgent_referral(60, 38.0))
check("2 月龄 37.9°C 不触发就医", urgent_referral(60, 37.9)[0] is False, urgent_referral(60, 37.9))
check("满 90 天切到 39.0 档：38.5°C 不再强制就医",
      urgent_referral(90, 38.5)[0] is False, urgent_referral(90, 38.5))
check("4 月龄 39.2°C 触发当日就医", urgent_referral(120, 39.2)[0] is True, urgent_referral(120, 39.2))
check("月龄未知时不猜：38.5°C 不判就医", urgent_referral(None, 38.5)[0] is False, urgent_referral(None, 38.5))
check("41.2°C 任何月龄都判急诊", urgent_referral(900, 41.2)[0] is True, urgent_referral(900, 41.2))

print("\n=== B8. 奶量：新生儿按天连续、6 月龄以上与 AI 同一份月龄档 ===")
from blueprints.analytics import _estimate_milk_target

_b5 = {"birthday": (dt.date.today() - dt.timedelta(days=5)).strftime("%Y-%m-%d"),
       "custom_milk_target": None}
_e5 = _estimate_milk_target(_b5, None) or {}
check("出生第 5 天无体重 → 约 510ml（旧实现除锚点日外一律回落到 800）",
      480 <= (_e5.get("target_ml") or 0) <= 540, _e5)

_b8 = {"birthday": (dt.date.today() - dt.timedelta(days=250)).strftime("%Y-%m-%d"),
       "custom_milk_target": None}
_e8 = _estimate_milk_target(_b8, None) or {}
check("8 月龄无体重 → 750ml（700–800 中值，落在指南区间内）",
      _e8.get("target_ml") == 750 and _e8.get("min_ml") == 700 and _e8.get("max_ml") == 800, _e8)

_b12 = {"birthday": (dt.date.today() - dt.timedelta(days=370)).strftime("%Y-%m-%d"),
        "custom_milk_target": None}
_e12 = _estimate_milk_target(_b12, None) or {}
check("满 12 月龄 → 650ml（12–17 月龄参考 600–700 中值）",
      _e12.get("target_ml") == 650 and _e12.get("min_ml") == 600 and _e12.get("max_ml") == 700, _e12)

print("\n=== B9. 奶量档位按满月龄，不按天数折算 ===")
_b6 = {"birthday": gu.add_calendar_months(dt.date.today(), -6).strftime("%Y-%m-%d"),
       "custom_milk_target": None}
_e6 = _estimate_milk_target(_b6, None) or {}
check("满 6 月龄无体重 → 900ml（800–1000 中值，与区间同一真值源）",
      _e6.get("target_ml") == 900 and _e6.get("min_ml") == 800 and _e6.get("max_ml") == 1000, _e6)

_b7 = {"birthday": gu.add_calendar_months(dt.date.today(), -7).strftime("%Y-%m-%d"),
       "custom_milk_target": None}
_e7 = _estimate_milk_target(_b7, None) or {}
check("满 7 月龄 → 825ml（750–900 中值，不高于 6 月龄，单调不升）",
      _e7.get("target_ml") == 825 and _e7.get("min_ml") == 750 and _e7.get("max_ml") == 900, _e7)

print("\n=== B10. 囟门闭合提示位（只提示不诊断）===")
from blueprints.development import _fontanelle_hint

check("前囟 10 月龄已闭合 → 提示偏早",
      "偏早" in (_fontanelle_hint("anterior", "closed", 10) or ""),
      _fontanelle_hint("anterior", "closed", 10))
check("前囟 15 月龄未闭合 → 不提示（正常区间 12–18）",
      _fontanelle_hint("anterior", "open", 15) is None,
      _fontanelle_hint("anterior", "open", 15))
check("前囟 20 月龄仍未闭合 → 提示评估",
      "未闭合" in (_fontanelle_hint("anterior", "open", 20) or ""),
      _fontanelle_hint("anterior", "open", 20))
check("后囟 4 月龄仍未闭合 → 提示评估",
      "未闭合" in (_fontanelle_hint("posterior", "open", 4) or ""),
      _fontanelle_hint("posterior", "open", 4))

print("\n=== B11. 预警信号按 min_months 过滤：没到月龄的里程碑不算落后 ===")
import guidance_data as gd

_rf25 = gd.red_flags(25)
check("25 月龄不再出现「3 岁后仍不会说简单句子」（36 个月才成立）",
      not any("36" in x["sign"] for x in _rf25), [x["sign"] for x in _rf25])
check("25 月龄不再出现「双脚跳」（CDC 30 月龄）",
      not any("双脚" in x["sign"] for x in _rf25), [x["sign"] for x in _rf25])
check("30 月龄出现双脚离地跳与两步指令两条",
      sum(1 for x in gd.red_flags(30) if "30" in x["sign"]) == 2,
      [x["sign"] for x in gd.red_flags(30)])
check("36 月龄出现短句与上下楼一脚一阶两条",
      sum(1 for x in gd.red_flags(36) if "36" in x["sign"]) == 2,
      [x["sign"] for x in gd.red_flags(36)])
check("0 月龄不看「满 3 个月不能抬头」，满 3 月龄才看",
      not any("3 个月" in x["sign"] for x in gd.red_flags(0))
      and any("3 个月" in x["sign"] for x in gd.red_flags(3)),
      [x["sign"] for x in gd.red_flags(0)])
check("月龄取不到时按 0 月龄返回、不抛异常",
      len(gd.red_flags(None)) == len(gd.red_flags(0)) > 0, len(gd.red_flags(None)))
check("返回条目只有 sign + action，min_months 不下发",
      all(set(x) == {"sign", "action"} for m in range(0, 73) for x in gd.red_flags(m)), None)
_min_n = min(len(gd.red_flags(m)) for m in range(0, 73))
check(f"0-72 月龄每月至少 3 条预警（实测最少 {_min_n} 条）", _min_n >= 3, _min_n)

print("\n=== B12. 发育里程碑取桶：不许把 12 月龄的表当成「本月」塞给三岁孩子 ===")
import ai_engine
_bucket, _items = ai_engine.milestone_for(30)
check("30 月龄取 30 月龄那一档（原实现 min(月龄,12) 会给 12 月龄的「扶物站立」）",
      _bucket == 30 and "双脚" in "".join(_items), (_bucket, _items))
check("13 月龄取 12 月龄档（最新检查点），且明确标成「最近检查点」",
      ai_engine.milestone_for(13)[0] == 12, ai_engine.milestone_for(13)[0])
check("36 月龄取 36 月龄档", ai_engine.milestone_for(36)[0] == 36, ai_engine.milestone_for(36)[0])
check("0 月龄与月龄缺失都返回空，不硬凑一条", 
      ai_engine.milestone_for(0) == (None, []) and ai_engine.milestone_for(None) == (None, []),
      (ai_engine.milestone_for(0), ai_engine.milestone_for(None)))
_sug = ai_engine.get_milestone_suggestions(
    {"birthday": gu.add_calendar_months(dt.date.today(), -30).strftime("%Y-%m-%d")}) or {}
check("30 月龄建议卡写的是「本月（30 月龄）」而不是 12 月龄内容",
      "30 月龄" in (_sug.get("content") or ""), _sug.get("content"))
check("12 月龄档改回 CDC 口径（扶站/叫爸妈/放进容器），不再写「会自己吃饭」",
      "自己吃饭" not in "".join(ai_engine.MILESTONES[12])
      and "容器" in "".join(ai_engine.MILESTONES[12]), ai_engine.MILESTONES[12])
check("9 月龄档不再写「扶物走几步」「会指物」（那是 12-15 月龄）",
      "走几步" not in "".join(ai_engine.MILESTONES[9])
      and "指物" not in "".join(ai_engine.MILESTONES[9]), ai_engine.MILESTONES[9])

print("\n=== B13. Galland 2012 分龄总睡眠：分档要忠于原文 Table 2 ===")
_gb0 = _gb(0) or {}
_gb12 = _gb(12) or {}
check("0 月龄取 0–2 月那一段（14.6，9.3–20.0）",
      _gb0.get("total_h") == (14.6, 9.3, 20.0) and _gb0.get("age_band") == "0-2m", _gb0.get("total_h"))
check("1/2 月龄仍在 0–2 月段内同值，不被当成 0↔3 月之间的插值",
      (_gb(1) or {}).get("total_h") == (14.6, 9.3, 20.0)
      and (_gb(2) or {}).get("total_h") == (14.6, 9.3, 20.0),
      ((_gb(1) or {}).get("total_h"), (_gb(2) or {}).get("total_h")))
check("12 月龄取原文 ≤12 月那一行（12.9，10.1–15.8）；旧实现整行丢失，会落到 1–2 岁的 12.6",
      _gb12.get("total_h") == (12.9, 10.1, 15.8) and _gb12.get("age_band") == "12m",
      _gb12.get("total_h"))
check("4 月龄按 ≤3 月↔≤6 月插值得 13.4，不再直接套 ≤3 月的 13.6",
      (_gb(4) or {}).get("total_h", (None,))[0] == 13.4, (_gb(4) or {}).get("total_h"))
check("5 月龄插值得 13.1", (_gb(5) or {}).get("total_h", (None,))[0] == 13.1,
      (_gb(5) or {}).get("total_h"))
check("10/11 月龄按 ≤9 月↔≤12 月插值得 12.7 / 12.8（旧实现一律 12.6）",
      (_gb(10) or {}).get("total_h", (None,))[0] == 12.7
      and (_gb(11) or {}).get("total_h", (None,))[0] == 12.8,
      ((_gb(10) or {}).get("total_h"), (_gb(11) or {}).get("total_h")))
check("36 月龄按原文 2–3 岁档 12.0，不再套 4–5 岁的 11.5",
      (_gb(36) or {}).get("total_h", (None,))[0] == 12.0
      and (_gb(36) or {}).get("age_band") == "2-3y", (_gb(36) or {}).get("total_h"))
check("48 月龄才进 4–5 岁档 11.5", (_gb(48) or {}).get("total_h", (None,))[0] == 11.5
      and (_gb(48) or {}).get("age_band") == "4-5y", (_gb(48) or {}).get("total_h"))
check("每月都是 lo < mean < hi，且 0–59 月龄无缺口",
      all((_gb(m) or {}).get("total_h") and
          _gb(m)["total_h"][1] < _gb(m)["total_h"][0] < _gb(m)["total_h"][2]
          for m in range(0, 60)),
      [m for m in range(0, 60) if not _gb(m)])
check("跨过 5 岁返回 None，留白不编", _gb(60) is None, _gb(60))
check("band_label 标明是插值还是原文档（4 月龄带「插值」，12 月龄不带）",
      "插值" in ((_gb(4) or {}).get("band_label") or "")
      and "插值" not in ((_gb(12) or {}).get("band_label") or ""),
      ((_gb(4) or {}).get("band_label"), (_gb(12) or {}).get("band_label")))
check("最长连续睡眠按原文粗档：0–5 月 5.7h、6–24 月 8.3h、>24 月留白",
      (_gb(5) or {}).get("lsp_h", (None,))[0] == 5.7
      and (_gb(23) or {}).get("lsp_h", (None,))[0] == 8.3
      and (_gb(30) or {}).get("lsp_h") is None)
check("夜醒次数按原文分档：3–6 月 0.8、7–11 月 1.1、1–2 岁 0.7",
      (_gb(6) or {}).get("wakes", (None,))[0] == 0.8
      and (_gb(11) or {}).get("wakes", (None,))[0] == 1.1
      and (_gb(18) or {}).get("wakes", (None,))[0] == 0.7)

print("\n=== B14. 近7天日均的分母：按「有记录的天数」，不按固定 7 天 ===")
import re as _re
import sqlite3 as _sq
import ai_engine as _ai

# 1) 纯函数：3 条记录落在 2 天
_t_total, _t_days = _ai._sum_by_active_day(
    [{'end_time': '2026-12-01 07:00'}, {'end_time': '2026-12-01 07:00'},
     {'end_time': '2026-12-03 07:00'}],
    lambda r: 60, _ai._sleep_wake_day)
check("_sum_by_active_day：3 条记录落在 2 天 → 合计 180、天数 2",
      (_t_total, _t_days) == (180, 2), (_t_total, _t_days))

# 2) 端到端：只记 3 天、每天实睡 13 小时的 9 月龄宝宝
_ai_db = _sq.connect(":memory:")
_ai_db.row_factory = _sq.Row
_ai_db.execute(
    "CREATE TABLE sleep_records (id INTEGER PRIMARY KEY, baby_id INTEGER, start_time TEXT,"
    " end_time TEXT, duration_minutes INTEGER, sleep_type TEXT, quality TEXT, note TEXT)")
# 日期按运行当天动态生成，避免写死的 2026-12-xx 过期后滑出 7 天窗口导致假红
_ai_today = dt.date.today()
for _off in (6, 4, 2):
    _day = (_ai_today - dt.timedelta(days=_off)).strftime('%Y-%m-%d')
    _ai_db.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes) VALUES (1, ?, ?, ?)",
        (_day + ' 21:00', _day + ' 23:00', 780))
_ans = _ai._answer_sleep("睡眠怎么样", _ai_db, 1, {'age_months': 9, 'name': '测试'})
check("只记 3 天 × 13 小时 → 日均 13.0 小时（旧实现按 /7 会报成 5.6）",
      "13.0" in _ans, _ans[:200])
check("文案里写明分母是「3 天有记录」", "3 天有记录" in _ans, _ans[:200])
check("参考区间取 WHO 2019（9 月龄 12-16 小时），不用旧表 12 小时单值",
      "12-16 小时" in _ans and "（建议 12 小时）" not in _ans, _ans[:200])

# 3) 同一条口径在「查询」路径上也要生效（此前两处仍是 /7）
_ans2 = _ai._answer_query_sleep(_ai_db, 1, {'name': '测试'})
check("查询睡眠：日均同样按 3 天算 13.0 小时", "13.0" in _ans2, _ans2[:200])

# 4) 源码守卫：不许再出现固定 /7 的日均写法
_src_ai = open('ai_engine.py', encoding='utf-8').read()
_bad = _re.findall(r"len\(\w+\)\s*/\s*7|total_minutes\s*/\s*7|/ 7 / 60", _src_ai)
check("ai_engine 源码里不再有固定 /7 的日均写法", not _bad, _bad[:5])

print("\n" + "-" * 46)
print("B15 辅食指南口径（《中国居民膳食指南（2022）》7-24 月龄）")
print("-" * 46)

# 旧表的四个毛病：6 月龄推米汤（几乎不含铁）、蛋黄拖到 8 月龄且限「1/4 个」、
# 11 月龄才「尝试全蛋」、12 月龄把鲜奶写成过渡选项。逐条钉住。
_g = _ai.SOLID_FOOD_GUIDE
_all_tips = " ".join(v["tips"] for v in _g.values())
_all_foods = " ".join(" ".join(v["foods"]) for v in _g.values())

check("辅食表覆盖 6~12 月龄每月一档，且补上 24 / 36（2~3 岁、4~5 岁）",
      set(range(6, 13)) <= set(_g.keys()) and {24, 36} <= set(_g.keys()), sorted(_g.keys()))
check("每档都有食物与提示", all(v["foods"] and v["tips"] for v in _g.values()),
      [k for k, v in _g.items() if not (v["foods"] and v["tips"])])

check("6 月龄首推富铁泥糊（强化铁米粉 / 肉泥 / 肝泥）",
      any("强化铁" in f for f in _g[6]["foods"]) and
      any(("肉泥" in f or "肝泥" in f) for f in _g[6]["foods"]), _g[6]["foods"])
check("全表不再把米汤当辅食（米汤几乎不含铁）", "米汤" not in _all_foods, _all_foods)
check("6 月龄说明写明 1 岁内不加盐、糖、蜂蜜",
      all(k in _g[6]["tips"] for k in ("盐", "糖", "蜂蜜")), _g[6]["tips"])

check("蛋黄在 9 月龄前就出现（不盲目回避易过敏食物）",
      any("蛋" in f for f in _g[7]["foods"]) or any("蛋" in f for f in _g[8]["foods"]),
      (_g[7]["foods"], _g[8]["foods"]))
check("全表不再出现「1/4 个」这种压缩蛋黄的固定量", "1/4个" not in _all_tips, _all_tips[:120])
check("蛋类给出膳食宝塔的分量（15~50g 或 25~50g）",
      ("15~50g" in _all_tips or "15-50g" in _all_tips) and ("25~50g" in _all_tips or "25-50g" in _all_tips),
      _all_tips[:200])

check("12 月龄写明 12~17 月龄 600~700ml、18~24 月龄 400~600ml",
      "600~700ml" in _g[12]["tips"] and "400~600ml" in _g[12]["tips"], _g[12]["tips"])
check("12 月龄不再把鲜奶写成「逐步过渡」的唯一选择",
      "母乳" in _g[12]["tips"] or "配方奶" in _g[12]["tips"], _g[12]["tips"])

# 端到端：7 月龄宝宝拿到的是「有蛋黄、没有米汤」的一档
# （生日按**日历月**回退，别用 213 天这种近似——213 天在某些月份只算满 6 个月）
def _birthday_months_ago(n):
    import datetime as _dt
    t = _dt.date.today()
    y, m = t.year, t.month - n
    while m <= 0:
        y, m = y - 1, m + 12
    return _dt.date(y, m, min(t.day, 28)).isoformat()


_baby7 = {'birthday': _birthday_months_ago(7), 'name': '测试'}
_adv7 = _ai.get_solid_food_advice(_baby7)
check("7 月龄建议里出现蛋黄、且没有米汤",
      _adv7 and "蛋黄" in _adv7["content"] and "米汤" not in _adv7["content"],
      _adv7["content"][:160] if _adv7 else None)

# 14 月龄走 12 档，仍要看到 12~17 月龄 600~700ml 与「母乳可以继续」的表述（不是「必须换鲜奶」）
_baby14 = {'birthday': _birthday_months_ago(14), 'name': '测试'}
_adv14 = _ai.get_solid_food_advice(_baby14)
check("14 月龄建议走 12 档并含 12~17 月龄 600~700ml",
      _adv14 and "600~700ml" in _adv14["content"], _adv14["content"][:160] if _adv14 else None)

# ---- 第三十八轮：2 岁以上不再借用「13~24 月龄」那一条 ----
# 旧取表是 SOLID_FOOD_GUIDE.get(min(age, 12))：3 岁、5 岁的孩子都收到
# 「13~24 月龄每天奶量约 500ml」。与第三十六轮睡眠卡借 12 月龄档同源。
check("2~3 岁档按学龄前宝塔：谷 75~125g / 奶 350~500ml / 盐少于 2g",
      all(k in _g[24]["tips"] for k in ("75~125g", "350~500ml", "2g")), _g[24]["tips"])
check("4~5 岁档按学龄前宝塔：谷 100~150g / 蔬菜 150~300g / 油 20~25g / 盐少于 3g",
      all(k in _g[36]["tips"] for k in ("100~150g", "150~300g", "20~25g", "3g")), _g[36]["tips"])
check("两档的年龄标注与宝塔列一致（2~3 岁 / 4~5 岁）",
      "2~3 岁" in _g[24]["tips"] and "4~5 岁" in _g[36]["tips"], (_g[24]["tips"], _g[36]["tips"]))
# 第四十二轮：37~47 月龄（3 岁）曾被送到 36 档（4~5 岁那列）。宝塔的「2~3 岁」是
# 周岁列，覆盖 24~47 月龄；「4~5 岁」是 48~71 月龄。旧映射让 3 岁孩子多吃 25g 谷类、
# 3g 油，盐上限也从 2g 放宽到 3g。
check("分档：6~12 逐月、13~23→12、24~47→24、48~71→36、<6 与 ≥72→空",
      [_ai.solid_food_bucket(m) for m in (5, 6, 12, 13, 23, 24, 36, 37, 47, 48, 71, 72, 96)]
      == [None, 6, 12, 12, 12, 24, 24, 24, 24, 36, 36, None, None],
      [_ai.solid_food_bucket(m) for m in (5, 6, 12, 13, 23, 24, 36, 37, 47, 48, 71, 72, 96)])
_baby40 = {'birthday': _birthday_months_ago(40), 'name': '测试'}
_adv40 = _ai.get_solid_food_advice(_baby40) or {}
_c40 = _adv40.get("content") or ""
check("3 岁（40 月龄）走 2~3 岁档：谷 75~125g / 油 10~20g / 盐少于 2g",
      all(k in _c40 for k in ("2~3 岁", "75~125g", "10~20g", "少于 2g")), _c40[:200])
check("3 岁（40 月龄）不再出现 4~5 岁的量与盐上限",
      "4~5 岁" not in _c40 and "150~300g" not in _c40 and "少于 3g" not in _c40, _c40[:200])
_ans40 = _ai._answer_solid_food("吃什么", None, None, {'age_months': 40}) or ""
check("3 岁对话回答同样走 2~3 岁档",
      "2~3 岁" in _ans40 and "4~5 岁" not in _ans40, _ans40[:200])

_baby48 = {'birthday': _birthday_months_ago(48), 'name': '测试'}
_adv48 = _ai.get_solid_food_advice(_baby48)
check("4 岁建议走 4~5 岁档，不再出现「13~24 月龄」",
      _adv48 and "4~5 岁" in _adv48["content"] and "13~24 月龄" not in _adv48["content"],
      _adv48["content"][:200] if _adv48 else None)
check("4 岁建议卡标题是「学龄前膳食建议」而不是「辅食添加」",
      _adv48 and "辅食" not in (_adv48.get("title") or ""), _adv48.get("title") if _adv48 else None)
_baby30 = {'birthday': _birthday_months_ago(30), 'name': '测试'}
_adv30 = _ai.get_solid_food_advice(_baby30)
check("2 岁半建议走 2~3 岁档", _adv30 and "2~3 岁" in _adv30["content"],
      _adv30["content"][:160] if _adv30 else None)
check("6 岁不再给学龄前档（返回 None，不拿 4~5 岁冒充学龄儿童）",
      _ai.get_solid_food_advice({'birthday': _birthday_months_ago(72), 'name': '测试'}) is None,
      _ai.get_solid_food_advice({'birthday': _birthday_months_ago(72), 'name': '测试'}))
_ans48 = _ai._answer_solid_food("吃什么", None, None, {'age_months': 48}) or ""
check("4 岁对话回答走 4~5 岁档，且不再叮嘱「观察3天过敏」",
      "4~5 岁" in _ans48 and "13~24 月龄" not in _ans48 and "观察3天" not in _ans48, _ans48[:200])
_ans72 = _ai._answer_solid_food("吃什么", None, None, {'age_months': 72}) or ""
check("6 岁对话回答不给学龄前宝塔数值，也不再讲「6 个月起添加辅食」",
      "6 个月起添加辅食" not in _ans72 and "350~500ml" not in _ans72, _ans72[:200])

# ---- 第五十三轮：辅食/膳食档位标题、喂养收尾建议必须与年龄段同档 ----
# 旧实现两处各写 `'辅食添加建议' if bucket <= 12 else ...`，12 档（13~23 月龄）
# 顶着「辅食添加」标题还叮嘱「观察3天无过敏」；喂养收尾一律「拍嗝防吐奶」。
_sfstage = _ai.solid_food_stage
check("档位标题：6~11 月龄 = 辅食添加建议",
      _sfstage(6)["title"] == "辅食添加建议" and _sfstage(11)["title"] == "辅食添加建议",
      (_sfstage(6)["title"], _sfstage(11)["title"]))
check("档位标题：12 档不再叫「辅食添加」，并按满 12 月龄起覆盖 12~24 月龄",
      "辅食" not in _sfstage(12)["title"] and "12~24" in _sfstage(12)["title"],
      _sfstage(12)["title"])
check("档位标题：24 档与 36 档分别标明 2~3 岁 / 4~5 岁，不再共用「学龄前」",
      "2~3 岁" in _sfstage(24)["title"] and "4~5 岁" in _sfstage(36)["title"]
      and _sfstage(24)["title"] != _sfstage(36)["title"],
      (_sfstage(24)["title"], _sfstage(36)["title"]))
check("档位标题：bucket 为 None / <6 / >36 时返回 None（不硬造标签）",
      _sfstage(None) is None and _sfstage(5) is None and _sfstage(72) is None,
      (_sfstage(None), _sfstage(5), _sfstage(72)))
_adv14b = _ai.get_solid_food_advice({'birthday': _birthday_months_ago(14), 'name': '测试'}) or {}
check("14 月龄洞察卡标题不含「辅食」且写明 1 岁后口径",
      "辅食" not in (_adv14b.get("title") or "") and "1 岁后" in (_adv14b.get("title") or ""),
      _adv14b.get("title"))
_ans14b = _ai._answer_solid_food("吃什么", None, None, {'age_months': 14}) or ""
check("14 月龄问答走「1 岁后膳食建议」，不再出现「辅食添加建议 / 观察3天」",
      "1 岁后" in _ans14b and "辅食添加建议" not in _ans14b and "观察3天" not in _ans14b,
      _ans14b[:160])
_ans8b = _ai._answer_solid_food("吃什么", None, None, {'age_months': 8}) or ""
check("8 月龄问答仍是「辅食添加建议」，并保留「适应 2~3 天」的新食物提醒",
      "辅食添加建议" in _ans8b and "2~3 天" in _ans8b, _ans8b[:160])
check("喂养收尾：<12 月龄提拍嗝、≥12 月龄不提拍嗝改三餐、≥72 月龄给家庭餐",
      "拍嗝" in _ai.feeding_tail(3) and "拍嗝" not in _ai.feeding_tail(14)
      and "三餐" in _ai.feeding_tail(14) and "家庭餐" in _ai.feeding_tail(84)
      and "拍嗝" not in _ai.feeding_tail(84),
      (_ai.feeding_tail(3), _ai.feeding_tail(14), _ai.feeding_tail(84)))
check("喂养收尾：月龄未知按低龄口径（与 3 月龄同一句）",
      _ai.feeding_tail(None) == _ai.feeding_tail(3), _ai.feeding_tail(None))
_f14 = _ai._answer_feeding("喂养", None, None, {'age_months': 14}) or ""
_f84 = _ai._answer_feeding("喂养", None, None, {'age_months': 84}) or ""
check("喂养问答：14 月龄不再出现「拍嗝」、84 月龄改说家庭餐",
      "拍嗝" not in _f14 and "家庭餐" in _f84 and "拍嗝" not in _f84,
      (_f14[-100:], _f84[-100:]))
_f3 = _ai._answer_feeding("喂养", None, None, {'age_months': 3}) or ""
check("喂养问答：3 月龄仍给按需喂养 + 拍嗝", "拍嗝" in _f3 and "按需喂养" in _f3, _f3[-100:])

# ---- 第五十四轮：健康问答与尿布建议必须有月龄门槛 ----
_h = _ai._answer_health
_j2 = _h("宝宝黄疸怎么办", None, None, {'age_months': 2}) or ""
_j4 = _h("宝宝黄疸怎么办", None, None, {'age_months': 4}) or ""
check("黄疸：2 月龄走新生儿条目（含「出生 2 周后」测胆红素）",
      "出生 2 周后" in _j2 and "查肝胆" not in _j2, _j2[:120])
check("黄疸：4 月龄改走「皮肤/眼白发黄」，要查肝胆而不是晒太阳退黄",
      "查肝胆" in _j4 and "出生 2 周后" not in _j4 and "新生儿黄疸" in _j4, _j4[:160])
check("黄疸：月龄未填写时补「按 X 月龄口径」提示",
      "月龄未填写" in _h("黄疸", None, None, None), _h("黄疸", None, None, None)[:120])
_sp8 = _h("吐奶怎么办", None, None, {'age_months': 8}) or ""
_sp24 = _h("吐奶怎么办", None, None, {'age_months': 24}) or ""
check("吐奶：8 月龄讲拍嗝，24 月龄不再讲拍嗝、改走呕吐口径",
      "拍嗝 10~15 分钟" in _sp8 and "拍嗝 10~15 分钟" not in _sp24 and "补液" in _sp24,
      (_sp8[:80], _sp24[:120]))
_c3 = _h("肠绞痛怎么安抚", None, None, {'age_months': 3}) or ""
_c40 = _h("肠绞痛怎么安抚", None, None, {'age_months': 40}) or ""
check("肠绞痛：3 月龄讲飞机抱/2~6 周，40 月龄不再给婴儿安抚法",
      "2~6 周" in _c3 and "飞机抱" not in _c40, (_c3[:80], _c40[:120]))
_cry40 = _h("孩子晚上哭闹", None, None, {'age_months': 40}) or ""
check("哭闹：40 月龄走泛化安抚条目，不再混入肠绞痛说法",
      "肠绞痛" not in _cry40 and "分离焦虑" in _cry40, _cry40[:140])
_c40b = _h("肠绞痛怎么安抚", None, None, {'age_months': 40}) or ""
check("超出条目月龄范围时明说「只适用于 X」，不硬套也不沉默",
      "只适用于 0~6 月龄" in _c40b and "40 月龄" in _c40b, _c40b[:200])
check("月龄门槛：HEALTH_ADVICE 每条 kw 都非空且 title 唯一",
      len({i["title"] for i in _ai.HEALTH_ADVICE}) == len(_ai.HEALTH_ADVICE)
      and all(i["kw"] for i in _ai.HEALTH_ADVICE), len(_ai.HEALTH_ADVICE))
_d24 = _ai._answer_diaper("尿布怎么护理", None, None, {'age_months': 24, 'birthday': _birthday_months_ago(24)}) or ""
_d12 = _ai._answer_diaper("尿布怎么护理", None, None, {'age_months': 12, 'birthday': _birthday_months_ago(12)}) or ""
check("尿布：24 月龄走如厕训练口径，不再「每2-3小时检查一次尿布」",
      "如厕训练" in _d24 and "每2-3小时检查一次尿布" not in _d24, _d24[:160])
check("尿布：12 月龄仍给婴儿期尿布护理",
      "每2-3小时检查一次尿布" in _d12 and "如厕训练" not in _d12, _d12[:160])
_r_vomit = _ai.chat_response("宝宝呕吐了怎么办", None, None) or ""
check("路由：呕吐进健康问答（不是通用回答）", "呕吐" in _r_vomit and "补液" in _r_vomit, _r_vomit[:120])

# ---- 第五十五轮：疫苗问答必须落到该月龄的针次（不许再是通用话术） ----
_v6 = _ai._answer_vaccine("打什么疫苗", None, None, {'age_months': 6}) or ""
check("6 月龄列出该档三针：百白破第3 / 乙肝第3 / A群流脑第1",
      all(k in _v6 for k in ("百白破疫苗 第 3 剂", "乙肝疫苗 第 3 剂", "A群流脑多糖疫苗 第 1 剂")), _v6[:260])
_v7 = _ai._answer_vaccine("打什么疫苗", None, None, {'age_months': 7}) or ""
check("7 月龄明说「没有固定针次」并给下一针（8 月龄 麻腮风/乙脑）",
      "没有免疫规划的固定针次" in _v7 and "下一针：满 8 月龄" in _v7
      and ("麻腮风疫苗" in _v7), _v7[:220])
_v18 = _ai._answer_vaccine("疫苗", None, None, {'age_months': 18}) or ""
check("18 月龄列出甲肝第1 / 百白破第4 / 麻腮风第2",
      all(k in _v18 for k in ("甲肝灭活疫苗 第 1 剂", "百白破疫苗 第 4 剂", "麻腮风疫苗 第 2 剂")), _v18[:260])
_v72 = _ai._answer_vaccine("疫苗", None, None, {'age_months': 72}) or ""
check("6 岁按 2025 版给百白破第5剂（不是旧程序的「白破」）",
      "百白破疫苗 第 5 剂" in _v72 and "· 白破疫苗" not in _v72, _v72[:220])
_vnone = _ai._answer_vaccine("疫苗", None, None, None) or ""
check("月龄未知不编具体针次，指向疫苗页", "请在「疫苗」页" in _vnone and "第 1 剂" not in _vnone, _vnone[:160])
check("自费提示落在 6 月龄档（手足口/流感）",
      "可选二类疫苗" in _v6 and ("手足口" in _v6 or "流感" in _v6), _v6[:300])
_sched_ai = _ai._immunization_schedule(None)
check("排程与疫苗蓝图同源（条数、首条 name/months 一致）",
      len(_sched_ai) > 0 and _sched_ai[0]["name"] == "乙肝疫苗" and _sched_ai[0]["months"] == 0,
      len(_sched_ai))
check("2021 版双轨：2024 年出生的宝宝按旧程序（百白破 3/4/5 月龄）",
      any(v["name"] == "百白破疫苗" and v["months"] == 5 for v in _ai._immunization_schedule("2024-06-01"))
      and not any(v["name"] == "百白破疫苗" and v["months"] == 2
                  for v in _ai._immunization_schedule("2024-06-01")),
      [v["months"] for v in _ai._immunization_schedule("2024-06-01") if v["name"] == "百白破疫苗"])

# ---- 第五十六轮：发烧「必须就医」线必须按月龄分档（阈值与 health.py 同源） ----
_f1 = _ai._answer_health("宝宝发烧怎么办", None, None, {"age_months": 1}) or ""
_f4 = _ai._answer_health("宝宝发烧怎么办", None, None, {"age_months": 4}) or ""
_f24 = _ai._answer_health("宝宝发烧怎么办", None, None, {"age_months": 24}) or ""
_fn = _ai._answer_health("宝宝发烧怎么办", None, None, None) or ""
check("1 月龄给「3 月龄以下 ≥38.0 就要去医院」，不给 3~6 月龄那一档",
      "3 月龄以下体温 ≥38.0°C 就要去医院" in _f1 and "3~6 月龄体温" not in _f1, _f1[:240])
check("4 月龄给「3~6 月龄 ≥39.0 当日就医」并说明 38.0 那条不适用",
      "3~6 月龄体温 ≥39.0°C 建议当日就医评估" in _f4 and "不适用" in _f4, _f4[:260])
check("24 月龄不再搬婴儿阈值，改「发热高低不是就医标准 + 看精神状态 + 3 天不退就医」",
      "不是就医标准" in _f24 and "发热超过 3 天" in _f24 and "3 月龄以下体温" not in _f24, _f24[:260])
check("月龄未知时两档阈值都给出（不替用户猜年龄段）",
      "3 月龄以下体温 ≥38.0°C" in _fn and "3~6 月龄 ≥39.0°C" in _fn and "6 月龄以上" in _fn, _fn[:240])
import blueprints.health as _bh
_t0 = next(r[2] for r in _bh._URGENT_RULES if r[0] == 0)
_t1 = next(r[2] for r in _bh._URGENT_RULES if r[0] == 90)
check("阈值与 blueprints.health._URGENT_RULES 同源（不重抄数字）",
      ("≥%.1f°C" % _t0) in _ai._fever_urgent_lines(0)[0]
      and ("≥%.1f°C" % _t1) in _ai._fever_urgent_lines(4)[0], (_t0, _t1))
check("动态行只挂在发烧条目上（咳嗽问答不被污染）",
      "就医标准" not in (_ai._answer_health("宝宝咳嗽怎么办", None, None, {"age_months": 24}) or ""))
check("旧的「一条阈值套所有月龄」写法已从源码删除",
      "立即就医：3 月龄以下体温 ≥38.0°C；抽搐" not in open(_ai.__file__, encoding="utf-8").read().replace("\r\n", "\n"))
check("通用兜底提示也补上 3~6 月龄 ≥39.0 这一档",
      "3~6 月龄 ≥39.0°C" in (_ai._answer_health("宝宝精神不太好", None, None, {"age_months": 24}) or ""))

print("\n=== A9. AI 工具链 / 展示的月龄必须是日历月（不许再 //30）===")
import ai_tools as _at
import utils as _u
from blueprints import analytics as _an

# 2 月 1 日出生到 5 月 1 日只有 89 天，//30 得 2 月龄，实际已满 3 个月。
# 这个值会原样进 AI 上下文（query_baby_info / analyze_baby_data 的 age_months），
# 模型据此决定按几个月龄给建议，差一档就是整段建议错位。
_b3 = _birthday_months_ago(3)
check("ai_tools._age_months：3 个月前的生日 = 3 月龄（不是 89//30 = 2）",
      _at._age_months(_b3) == 3, _at._age_months(_b3))
check("ai_tools._age_months 与 growth_utils.age_months_floor 同值（3/6/12 月龄）",
      all(_at._age_months(_birthday_months_ago(n)) == gu.age_months_floor(_birthday_months_ago(n))
          for n in (3, 6, 12)))
check("get_baby_age 1/31 → 2/28 = 满 1 个月（月末回退，旧写法「28天」）",
      _u.get_baby_age("2026-01-31", "2026-02-28") == "1个月",
      _u.get_baby_age("2026-01-31", "2026-02-28"))
check("get_baby_age 1/1 → 3/1 = 2 个月（旧写法「1个月29天」）",
      _u.get_baby_age("2026-01-01", "2026-03-01") == "2个月",
      _u.get_baby_age("2026-01-01", "2026-03-01"))
check("get_baby_age 未满月仍按天（2/1 → 2/10 = 9天）",
      _u.get_baby_age("2026-02-01", "2026-02-10") == "9天",
      _u.get_baby_age("2026-02-01", "2026-02-10"))
check("get_baby_age 满 1 岁按「X岁Y个月」（2025-01-01 → 2026-03-01）",
      _u.get_baby_age("2025-01-01", "2026-03-01") == "1岁2个月",
      _u.get_baby_age("2025-01-01", "2026-03-01"))
check("_stage_label 无生日时按平均月长四舍五入（59 天 = 2 月龄，不是 1）",
      _an._stage_label(59) == "2 月龄", _an._stage_label(59))
check("_stage_label 有生日时以生日为准（11 月前的生日 = 11 月龄）",
      _an._stage_label(59, _birthday_months_ago(11)) == "11 月龄",
      _an._stage_label(59, _birthday_months_ago(11)))

_src_at = open(os.path.join(BACKEND, "ai_tools.py"), encoding="utf-8").read()
_src_u = open(os.path.join(BACKEND, "utils.py"), encoding="utf-8").read()
_src_an = open(os.path.join(BACKEND, "blueprints", "analytics.py"), encoding="utf-8").read()
check("源码级：三处不再用「天数 // 30 / % 30」折算月龄",
      "return max(0, (today - bd).days // 30)" not in _src_at
      and "months = days // 30" not in _src_u
      and "remaining_days = days % 30" not in _src_u
      and "(days % 365) // 30" not in _src_u
      and "int(age_days // 30)" not in _src_an)

print("\n=== B16. 喂养洞察的奶量口径（只算奶 / 13 月龄以上判每日总量）===")


def _feed_rec(ftype, amount, day_offset=0):
    t = (dt.datetime.now() - dt.timedelta(days=day_offset)).strftime('%Y-%m-%d 12:00:00')
    return {'feeding_type': ftype, 'amount': amount, 'start_time': t}


_baby18 = {'birthday': _birthday_months_ago(18), 'name': '测试'}
# 18 月龄：三餐（amount 单位克）+ 两次奶（250×2 = 500ml），落在国家指南 18–24 月龄 400–600ml 内
_r18 = [_feed_rec('solid', 100), _feed_rec('solid', 100), _feed_rec('solid', 100),
        _feed_rec('bottle', 250), _feed_rec('bottle', 250)]
_t18 = [i['title'] for i in _ai.analyze_feeding(_baby18, _r18)]
check("18 月龄 500ml/日 + 三餐：不判「喂养频率」（次数不适用于 18 月龄以上）",
      not any('频率' in t for t in _t18), _t18)
check("18 月龄 500ml/日：既不报低于参考也不报高于参考",
      '奶量低于参考' not in _t18 and '奶量高于参考' not in _t18, _t18)

_t18b = [i['title'] for i in _ai.analyze_feeding(
    _baby18, [_feed_rec('bottle', 100), _feed_rec('bottle', 100)])]
check("18 月龄每日 200ml：报「奶量低于参考」", '奶量低于参考' in _t18b, _t18b)
check("18 月龄每日 200ml：不复用「单次奶量偏少」（12 月龄以上不判单次量）",
      '单次奶量偏少' not in _t18b, _t18b)

_t18c = [i['title'] for i in _ai.analyze_feeding(
    _baby18, [_feed_rec('bottle', 300) for _ in range(5)])]
check("18 月龄每日 1500ml：报「奶量高于参考」", '奶量高于参考' in _t18c, _t18c)

# 10 月龄：150ml×3 是正常奶量；辅食 100g×4 若按「所有 amount 一起平均」
# 会得到 (450+400)/7 = 121ml，被判成「单次奶量偏少」。
_baby10 = {'birthday': _birthday_months_ago(10), 'name': '测试'}
_r10 = [_feed_rec('bottle', 150) for _ in range(3)] + [_feed_rec('solid', 100) for _ in range(4)]
_t10 = [i['title'] for i in _ai.analyze_feeding(_baby10, _r10)]
check("10 月龄：辅食克数不参与「单次奶量」平均（150ml 不判偏少）",
      '单次奶量偏少' not in _t10, _t10)

check("TODDLER_MILK_ML = 650（12–17 月龄 600–700 中值；18–24 另走 500 档）",
      _ai.TODDLER_MILK_ML == 650 and _ai.TODDLER_MILK_LOW_ML == 600 and _ai.TODDLER_MILK_HIGH_ML == 700,
      _ai.TODDLER_MILK_ML)
_ans20 = _ai._answer_feeding("奶量够吗", None, None, {'age_months': 20})
check("_answer_feeding 20 月龄写「18–24 月龄 400–600ml」，不再写旧约 500ml",
      "400–600ml" in _ans20 and "18–24 月龄" in _ans20 and "约 500ml" not in _ans20, _ans20[:180])
check("_answer_feeding 末尾附「记录参考，不构成医疗建议」",
      "不构成医疗建议" in _ans20, _ans20[-120:])

print("\n=== B17. 喂奶间隔只算奶：辅食不参与间隔与「上次喂奶」===")

# 静态：SQL 必须带奶类白名单（与奶量聚合同一个 MILK_TYPES_SQL）
with open(os.path.join(BACKEND, "blueprints", "analytics.py"), encoding="utf-8") as _fh:
    _ana_src = _fh.read()
_i0 = _ana_src.find("def _calc_feeding_interval(")
_i1 = _ana_src.find("def _calc_diaper_interval(")
_fi_src = _ana_src[_i0:_i1] if (_i0 >= 0 and _i1 > _i0) else ""
check("_calc_feeding_interval 存在于 analytics", bool(_fi_src), (_i0, _i1))
check("间隔查询按 MILK_TYPES_SQL 过滤（辅食克数不进奶间隔）",
      "feeding_type IN {MILK_TYPES_SQL}" in _fi_src, _fi_src[:200])

# 动态：8 月龄典型一天 —— 奶 07:00/11:00/15:00 各 150ml，辅食 08:00/12:00/16:10
conn = sqlite3.connect(TMP_DB)
conn.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (3, '辅食宝宝', ?, 'boy')",
             (_birthday_months_ago(8),))
_rows = [(3, _ts(TODAY, 7, 0), "bottle", 150.0),
         (3, _ts(TODAY, 8, 0), "solid", 100.0),
         (3, _ts(TODAY, 11, 0), "bottle", 150.0),
         (3, _ts(TODAY, 12, 0), "solid", 100.0),
         (3, _ts(TODAY, 15, 0), "bottle", 150.0),
         (3, _ts(TODAY, 16, 10), "solid", 100.0)]
for r in _rows:
    conn.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                 " VALUES (?, ?, ?, ?)", r)
# 只记辅食、一口奶都没记的宝宝：必须老实报「数据不足」，不能拿辅食间隔冒充奶间隔
conn.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (4, '只吃辅食', ?, 'girl')",
             (_birthday_months_ago(8),))
for h in (8, 12, 16):
    conn.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                 " VALUES (4, ?, 'solid', 100.0)", (_ts(TODAY, h, 0),))
conn.commit()
conn.close()

_fi = (client.get("/api/babies/3/feeding-interval").get_json() or {}).get("data") or {}
check("奶间隔 = 4 小时（07:00→11:00→15:00）", _fi.get("avg_interval_minutes") == 240,
      _fi.get("avg_interval_minutes"))
check("样本数 = 2（三顿奶只有两个间隔，6 条记录不参与）",
      _fi.get("interval_samples") == 2, _fi.get("interval_samples"))
check("下次喂奶 = 15:00 + 4h = 19:00", _fi.get("next_feeding") == "19:00", _fi.get("next_feeding"))
check("上次喂奶是奶（16:10 的辅食不算）", _fi.get("last_feeding_type") == "bottle",
      _fi.get("last_feeding_type"))
check("上次奶量 150ml（不把 100g 米糊当毫升）", _fi.get("last_amount") == 150.0,
      _fi.get("last_amount"))

# 对照：同一份数据不分类型的旧口径 —— 间隔 60/180/60/180/70 → 均价 110 分钟
_conn = sqlite3.connect(TMP_DB)
_ts_all = [r[1] for r in _conn.execute(
    "SELECT start_time, start_time FROM feeding_records WHERE baby_id = 3 ORDER BY start_time"
).fetchall()]
_conn.close()
_pts = [dt.datetime.strptime(t, "%Y-%m-%d %H:%M:%S") for t in _ts_all]
_gaps = [(b - a).total_seconds() / 60 for a, b in zip(_pts, _pts[1:])]
_old_avg = sum(g for g in _gaps if 10 <= g < 600) / len([g for g in _gaps if 10 <= g < 600])
check("旧口径（不分类型）得 110 分钟 —— 差值真实存在，判据非空转",
      abs(_old_avg - 110) < 0.5, _old_avg)

_fi4 = (client.get("/api/babies/4/feeding-interval").get_json() or {}).get("data") or {}
check("只有辅食的宝宝：pattern=数据不足", _fi4.get("pattern") == "数据不足", _fi4.get("pattern"))
check("只有辅食的宝宝：不给下次喂奶时间", _fi4.get("next_feeding") is None, _fi4.get("next_feeding"))
check("稀疏分支字段形状齐备（不缺 key，前端不会渲染 undefined）",
      all(k in _fi4 for k in ("median_interval_minutes", "interval_samples",
                              "avg_interval_text", "next_feeding_minutes",
                              "last_feeding_type", "last_amount")), sorted(_fi4))

print("\n=== B18. 满 12 月龄（1 周岁）统一走 13–24 月龄的 500ml 口径 ===")

# 静态：三处门槛必须都是 12。曾为 12 / 13 / 12 —— 刚过 1 岁生日的宝宝，
# 首页奶量卡写 500ml，AI 回答却按 12 月龄档说 600ml（200×3）。
_src_ai18 = open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()
check("analyze_feeding 的 is_toddler 门槛 = 满 12 月龄（不是 13）",
      "is_toddler = age_months is not None and age_months >= 12" in _src_ai18)
check("源码里不再有「>= 13」的 toddler 门槛",
      "is_toddler = age_months is not None and age_months >= 13" not in _src_ai18)
check("_answer_feeding 1–11 月龄走 INFANT_MILK_BANDS（12 月龄起走 MILK_BANDS）",
      "elif band and int(age_months) <= 11:" in _src_ai18
      and "band = milk_band_for_age(age_months)" in _src_ai18)
_src_ana18 = open(os.path.join(BACKEND, "blueprints", "analytics.py"), encoding="utf-8").read()
check("奶量卡 _estimate_milk_target 同样以 12 月龄为界",
      "if age_months >= 12:" in _src_ana18)

_baby12 = {'birthday': _birthday_months_ago(12), 'name': '测试'}
_r12ok = [_feed_rec('solid', 100), _feed_rec('solid', 100), _feed_rec('solid', 100),
          _feed_rec('bottle', 300), _feed_rec('bottle', 300)]
_t12ok = [i['title'] for i in _ai.analyze_feeding(_baby12, _r12ok)]
check("满 12 月龄 600ml/日 + 三餐：不判「喂养频率」（1 岁后次数不适用）",
      not any('频率' in t for t in _t12ok), _t12ok)
check("满 12 月龄 600ml/日（参考下界）：既不报低于参考也不报高于参考",
      '奶量低于参考' not in _t12ok and '奶量高于参考' not in _t12ok, _t12ok)

_t12b = [i['title'] for i in _ai.analyze_feeding(
    _baby12, [_feed_rec('bottle', 100) for _ in range(2)])]
check("满 12 月龄每日 200ml：报「奶量低于参考」", '奶量低于参考' in _t12b, _t12b)
check("满 12 月龄每日 200ml：不判「单次奶量偏少」", '单次奶量偏少' not in _t12b, _t12b)

# 反向对照：11 月龄按 10–11 月龄参考 650–750ml 判，600ml 已低于下限
_baby11 = {'birthday': _birthday_months_ago(11), 'name': '测试'}
_t11 = [i['title'] for i in _ai.analyze_feeding(
    _baby11, [_feed_rec('bottle', 200) for _ in range(3)])]
check("11 月龄 600ml/日：低于 10–11 月龄参考 650–750ml → 报「奶量低于参考」",
      '奶量低于参考' in _t11, _t11)
check("11 月龄 600ml/日 3 次：报「喂养频率正常」", '喂养频率正常' in _t11, _t11)

_ans12 = _ai._answer_feeding("奶量够吗", None, None, {'age_months': 12})
check("_answer_feeding 12 月龄写「12–17 月龄 600–700ml」，不再给 600ml 档",
      "600–700ml" in _ans12 and "12–17 月龄" in _ans12 and "每次奶量约 200ml" not in _ans12, _ans12[:180])
_e12b = _estimate_milk_target(
    {'birthday': _birthday_months_ago(12), 'custom_milk_target': None}, None) or {}
check("奶量卡 12 月龄：目标 650ml、参考区间 600–700（与 AI 回答同一口径）",
      _e12b.get('target_ml') == 650 and _e12b.get('min_ml') == 600 and _e12b.get('max_ml') == 700, _e12b)
_e11b = _estimate_milk_target(
    {'birthday': _birthday_months_ago(11), 'custom_milk_target': None}, None) or {}
check("反向对照：11 月龄奶量卡 target=700ml（650–750 中值，旧实现 600 低于下限）",
      _e11b.get('target_ml') == 700 and _e11b.get('min_ml') == 650 and _e11b.get('max_ml') == 750, _e11b)

print("\n=== B19. 每日奶量：分子只算奶，分母也数「有喝奶记录的天数」 ===")

_src_ai19 = open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()
check("toddler 每日奶量不再用 feed_days（全部喂养记录的天数）作分母",
      "sum(milk_amounts) / feed_days" not in _src_ai19)
check("toddler 每日奶量走 _sum_by_active_day(milk_records…)",
      "milk_total, milk_days = _sum_by_active_day(" in _src_ai19
      and "daily_milk = milk_total / milk_days" in _src_ai19)

# 12 月龄：4 天每天 700ml，另外 3 天只记了三餐（奶没记，不等于喝了 0ml）
_r19 = []
for _d in range(4):
    _r19 += [_feed_rec('bottle', 350, _d), _feed_rec('bottle', 350, _d)]
for _d in range(4, 7):
    _r19 += [_feed_rec('solid', 100, _d), _feed_rec('solid', 100, _d)]
_t19t = [i['title'] for i in _ai.analyze_feeding(_baby12, _r19)]
check("12 月龄 4 天各 700ml + 3 天只记饭：不报「奶量低于参考」",
      '奶量低于参考' not in _t19t, _t19t)
check("同上：不报「奶量高于参考」", '奶量高于参考' not in _t19t, _t19t)
check("反向对照：旧口径 2800/7 = 400ml 会跌破 600 阈值（判据非空转）",
      abs(2800 / 7 - 400) < 0.2 and 2800 / 7 < _ai.TODDLER_MILK_LOW_ML, 2800 / 7)

# 12 月龄只记了 2 天、每天 100ml：仍要报低于参考，并写清按几天统计
_t19b = _ai.analyze_feeding(_baby12, [_feed_rec('bottle', 100, 0),
                                     _feed_rec('bottle', 100, 1)])
_t19bt = [i['title'] for i in _t19b]
check("12 月龄 2 天各 100ml：报「奶量低于参考」", '奶量低于参考' in _t19bt, _t19bt)
_note19 = [i['content'] for i in _t19b if i['title'] == '奶量低于参考']
check("文案标明「按 2 天有喝奶记录统计」",
      bool(_note19) and "按 2 天有喝奶记录统计" in _note19[0], _note19)
check("奶量低于参考文案带「不构成医疗建议」而非处方式措辞",
      bool(_note19) and "不构成医疗建议" in _note19[0], _note19)

# 18 月龄 7 天每天 200ml：仍判低于参考，满 7 天不加注
_t19c = _ai.analyze_feeding(_baby18, [_feed_rec('bottle', 200, _d) for _d in range(7)])
_c19c = [i['content'] for i in _t19c if i['title'] == '奶量低于参考']
check("18 月龄 7 天每天 200ml：仍报「奶量低于参考」",
      bool(_c19c), [i['title'] for i in _t19c])
check("满 7 天有记录不加「按 N 天统计」的注",
      bool(_c19c) and "有喝奶记录" not in _c19c[0], _c19c)

# 对话回答（_answer_feeding）同样不许把辅食克数算进「平均每次 ml」
check("_answer_feeding 不再对全部 amount 求平均",
      "amounts = [r.get('amount') or 0 for r in records]" not in _src_ai19)


def _day_str(days_ago, hour):
    d = dt.datetime.now() - dt.timedelta(days=days_ago)
    return d.strftime('%Y-%m-%d') + (' %02d:00:00' % hour)


_conn19 = sqlite3.connect(TMP_DB)
_conn19.row_factory = sqlite3.Row
_conn19.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (5, '满岁宝宝', ?, 'girl')",
                (_birthday_months_ago(12),))
# 两天：每天奶 250×2 = 500ml，泥糊 100×2 = 200g（克，不是毫升）
for _d in range(2):
    for _h in (7, 19):
        _conn19.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                        " VALUES (5, ?, 'bottle', 250.0)", (_day_str(_d, _h),))
        _conn19.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                        " VALUES (5, ?, 'solid', 100.0)", (_day_str(_d, _h + 1),))
_conn19.commit()

_ans19 = _ai._answer_feeding("奶量够吗", _conn19, 5, {'age_months': 12})
check("12 月龄对话回答按「日均喝奶」给：实记 500ml，并附 12–17 月龄 600–700ml 参考",
      "日均喝奶约 500ml" in _ans19 and "600–700ml" in _ans19, _ans19[:280])
check("12 月龄对话回答不再出现「平均每次」",
      "平均每次" not in _ans19, _ans19[:260])
check("反向对照：同数据按旧口径算 175ml（克当毫升），差值真实存在",
      abs((250 * 4 + 100 * 4) / 8 - 175) < 0.01, (250 * 4 + 100 * 4) / 8)

_ans19b = _ai._answer_feeding("奶量够吗", _conn19, 3, {'age_months': 8})
_conn19.close()
check("8 月龄对话回答按「日均喝奶」给：当日 450ml/1天=450ml，并附 8 月龄 700–800ml 参考",
      "日均喝奶约 450ml" in _ans19b and "700–800ml" in _ans19b
      and "平均每次" not in _ans19b, _ans19b[:260])
check("8 月龄对话回答不把泥糊算进奶量，也不再给单次硬指标",
      "125ml" not in _ans19b and "150ml" not in _ans19b, _ans19b[:260])

print("\n=== B20. 里程碑表只放 CDC 2022 真正的检查点月龄 ===")
_cdc_months = [2, 4, 6, 9, 12, 15, 18, 24, 30, 36, 48, 60]
check("里程碑键就是 CDC 检查点 2/4/6/9/12/15/18/24/30/36/48/60，一个不多",
      _ai.MILESTONE_MONTHS == _cdc_months, _ai.MILESTONE_MONTHS)
_fake_months = [m for m in (1, 3, 5, 7, 8, 10, 11) if m in _ai.MILESTONES]
check("不再有 1/3/5/7/8/10/11 这些自造档（CDC 没有这些检查点）",
      _fake_months == [], _fake_months)
check("每一档都正好 3 条、无空串",
      all(len(v) == 3 and all(str(x).strip() for x in v) for v in _ai.MILESTONES.values()),
      {k: v for k, v in _ai.MILESTONES.items() if len(v) != 3})

_b6 = "".join(_ai.MILESTONES[6])
check("6 月龄档不再写「能独坐」（CDC「sits without support」是 9 月龄）",
      "独坐" not in _b6 and "坐稳" not in _b6, _ai.MILESTONES[6])
check("6 月龄档不再写出牙/名字反应（都不在 CDC 6 月龄清单里）",
      "出牙" not in _b6 and "名字" not in _b6, _ai.MILESTONES[6])
check("6 月龄档换成 CDC 原文条目：笑出声 / 抓玩具 / 翻身",
      "笑" in _b6 and "抓玩具" in _b6 and "翻" in _b6, _ai.MILESTONES[6])

_b9 = "".join(_ai.MILESTONES[9])
check("9 月龄档写「能自己坐稳」（CDC 9 月龄才要求独坐）",
      "坐稳" in _b9, _ai.MILESTONES[9])
check("9 月龄档不再写「扶着站起来」「拇指食指捏」（CDC 都是 12 月龄）",
      "扶着站" not in _b9 and "捏" not in _b9, _ai.MILESTONES[9])
check("全文不再出现 CDC 清单里没有的「爬行」「拍手」「出牙」",
      all(k not in "".join(v) for v in _ai.MILESTONES.values() for k in ("爬行", "拍手", "出牙")),
      {k: v for k, v in _ai.MILESTONES.items() if any(x in "".join(v) for x in ("爬行", "拍手", "出牙"))})

check("10 月龄取 9 月龄检查点（没有 10 月龄这一档）", _ai.milestone_for(10)[0] == 9,
      _ai.milestone_for(10)[0])
check("11 月龄取 9 月龄检查点", _ai.milestone_for(11)[0] == 9, _ai.milestone_for(11)[0])
check("1 月龄（CDC 首个检查点是 2 月龄）返回空，不硬凑一条",
      _ai.milestone_for(1) == (None, []) and _ai.milestone_for(2)[0] == 2,
      (_ai.milestone_for(1), _ai.milestone_for(2)))

_sug10 = _ai.get_milestone_suggestions(
    {"birthday": gu.add_calendar_months(dt.date.today(), -10).strftime("%Y-%m-%d")}) or {}
check("10 月龄建议卡写明「最近的一个检查点是 9 月龄」，不当成本月",
      "9 月龄" in (_sug10.get("content") or "") and "本月" not in (_sug10.get("content") or ""),
      _sug10.get("content"))
_b30 = "".join(_ai.MILESTONES[30])
check("30 月龄档不再写「两步指令」（CDC 30 月龄清单里没有，一步指令在 18 月龄）",
      "两步" not in _b30, _ai.MILESTONES[30])
check("30 月龄档保留 CDC 条目：约 50 个词 / 双脚跳",
      "50 个词" in _b30 and "双脚" in _b30, _ai.MILESTONES[30])
_b12 = "".join(_ai.MILESTONES[12])
check("12 月龄档是 CDC 原文：扶物站起来 / 叫爸妈 / 放进容器",
      "扶着东西站起来" in _b12 and "容器" in _b12, _ai.MILESTONES[12])

# ---- B20b：4 岁 / 5 岁两档（第三十七轮按 CDC 原文补）----
# 旧版以「应用主体是 0–42 月龄」为由只收到 36 月龄，3 岁以上家长拿到空。
# 这两档逐条取自 cdc.gov/act-early/milestones/{4,5}-years.html，不掺清单外说法。
_c48 = "".join(_ai.MILESTONES[48])
check("4 岁档是 CDC 原文：假装扮演 / 四个词以上的句子 / 大部分时候接住大球",
      "假装" in _c48 and "四个词" in _c48 and "接住大球" in _c48, _ai.MILESTONES[48])
_c60 = "".join(_ai.MILESTONES[60])
check("5 岁档是 CDC 原文：遵守规则轮流 / 至少两件事的故事 / 单脚跳",
      "轮流" in _c60 and "两件事" in _c60 and "单脚跳" in _c60, _ai.MILESTONES[60])
check("4 岁/5 岁两档不掺 CDC 清单外说法（写字、数到 100、认字、背诗）",
      all(k not in _c48 + _c60 for k in ("写字", "数到 100", "认字", "背诗")), _c48 + _c60)
check("上限常量：最后检查点 60 月龄、覆盖到 71 月龄",
      _ai.MILESTONE_MAX_MONTHS == 60 and _ai.MILESTONE_APPLY_UNTIL == 71,
      (_ai.MILESTONE_MAX_MONTHS, _ai.MILESTONE_APPLY_UNTIL))
check("47 月龄仍取 36 月龄档（4 岁的检查点是 48）", _ai.milestone_for(47)[0] == 36,
      _ai.milestone_for(47)[0])
check("48 月龄正好命中 48 档（可以写「本月」）", _ai.milestone_for(48)[0] == 48,
      _ai.milestone_for(48)[0])
check("59 月龄取 48 档", _ai.milestone_for(59)[0] == 48, _ai.milestone_for(59)[0])
check("60 月龄正好命中 60 档", _ai.milestone_for(60)[0] == 60, _ai.milestone_for(60)[0])
check("71 月龄仍取 60 档（最后一档管到 6 岁前）", _ai.milestone_for(71)[0] == 60,
      _ai.milestone_for(71)[0])
check("72 月龄起返回空：不拿 5 岁清单冒充 6 岁（旧实现会返回 36 档）",
      _ai.milestone_for(72) == (None, []) and _ai.milestone_for(96) == (None, []),
      (_ai.milestone_for(72), _ai.milestone_for(96)))
_sug48 = _ai.get_milestone_suggestions(
    {"birthday": gu.add_calendar_months(dt.date.today(), -48).strftime("%Y-%m-%d")}) or {}
check("48 月龄建议卡真的给出 4 岁档条目（不再是 None）",
      all(x in (_sug48.get("content") or "") for x in ("假装", "接住大球")), _sug48.get("content"))
_sug60 = _ai.get_milestone_suggestions(
    {"birthday": gu.add_calendar_months(dt.date.today(), -60).strftime("%Y-%m-%d")}) or {}
check("60 月龄建议卡真的给出 5 岁档条目", "单脚跳" in (_sug60.get("content") or ""),
      _sug60.get("content"))
_sug72 = _ai.get_milestone_suggestions(
    {"birthday": gu.add_calendar_months(dt.date.today(), -72).strftime("%Y-%m-%d")})
check("72 月龄建议卡返回 None（没有检查点就不出卡）", _sug72 is None, _sug72)

# 依据来源写错，模型就会顺着编：WHO 只发布生长标准与身体活动/睡眠指南，没有里程碑清单。
_writer_src = None
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_writer.py"),
          encoding="utf-8") as _fh:
    _writer_src = _fh.read()
check("里程碑建议 prompt 不再把 WHO 当里程碑依据（旧文案「参考 WHO 发育里程碑标准」已删）",
      "参考 WHO 发育里程碑" not in _writer_src and "WHO 里程碑标准" not in _writer_src,
      [ln for ln in _writer_src.splitlines() if "WHO" in ln][:3])
check("prompt 写明 WHO 没有里程碑清单，并指向 CDC/AAP 2022 检查点、禁自造月龄",
      "CDC/AAP 2022" in _writer_src and "Learn the Signs" in _writer_src
      and "没有里程碑清单" in _writer_src and "非检查点" in _writer_src)

# ---- B21：月龄未知时的里程碑兜底（第二十六轮）----
# 旧兜底自己手写了一份月龄表：4-6 个月写「坐稳」（CDC 9 月龄）、7-9 个月写
# 「扶站」（CDC 12 月龄）、还留着 CDC 2022 已删除的「爬行」。宝宝没填生日时
# 走兜底，正常孩子被写成「该会了」。
_fb = _ai._answer_milestone("发育里程碑", None, None, None) or ""
check("兜底不再手写旧月龄表（不出现 4-6个月/7-9个月 这种区间）",
      "4-6个月" not in _fb and "7-9个月" not in _fb, _fb[:80])
check("兜底不再出现 CDC 2022 已删除的「爬行」", "爬行" not in _fb, _fb[:80])
check("兜底标明依据 CDC 2022 检查点", "CDC" in _fb, _fb[:60])
for _m in _ai.MILESTONE_MONTHS:
    check(f"兜底含 {_m} 月龄这一档",
          f"{_m} 月龄：" in _fb and _ai.MILESTONES[_m][0] in _fb)
check("兜底不再把「坐稳」写成 4-6 月龄能力",
      "坐稳" not in _fb.split("9 月龄")[0], _fb[:200])
check("兜底保留「发育明显落后建议就医」",
      "发育明显落后" in _fb and "医生" in _fb)

print("\n=== B22. 奶量档位按年龄分（12–17 / 18–24 / 25–71 / ≥72），不再一律 500ml ===")

# 第三十九轮：与第三十八轮「学龄前膳食」同一类病 —— 取表/判定的年龄被截断。
# 旧实现 analyze_feeding / _answer_feeding / analytics 奶量卡对 12 月龄以上一律用
# 500ml 且标签写死「13–24 月龄」：4 岁孩子被按 13–24 月龄口径说，6 岁孩子喝 400ml
# 被报「每日奶量偏少」—— 学龄期口径是「至少 300g」，400ml 完全达标，纯误报。

check("MILK_BANDS 四档起点 = 12 / 18 / 25 / 72 月龄",
      [b[0] for b in _ai.MILK_BANDS] == [12, 18, 25, 72], [b[0] for b in _ai.MILK_BANDS])
check("milk_band(11) 返回 None（≤11 月龄仍走逐月档）", _ai.milk_band(11) is None, _ai.milk_band(11))
check("milk_band(None) 返回 None（没生日不硬给档）", _ai.milk_band(None) is None)
_b14 = _ai.milk_band(14) or {}
check("14 月龄 = 12–17 月龄档，参考 600–700ml、下限 600、上限 700",
      _b14.get('target') == 650 and _b14.get('low') == 600 and _b14.get('high') == 700
      and _b14.get('label') == '12–17 月龄' and _b14.get('ref_text') == '600–700ml', _b14)
_b24 = _ai.milk_band(24) or {}
check("24 月龄在 18–24 月龄档（区间含右端）：参考 400–600ml",
      _b24.get('label') == '18–24 月龄' and _b24.get('low') == 400 and _b24.get('high') == 600, _b24)
check("17 月龄仍属 12–17 月龄档",
      (_ai.milk_band(17) or {}).get('label') == '12–17 月龄', _ai.milk_band(17))
check("18 月龄切到 18–24 月龄档",
      (_ai.milk_band(18) or {}).get('label') == '18–24 月龄', _ai.milk_band(18))
_b25 = _ai.milk_band(25) or {}
check("25 月龄进入学龄前档：350~500ml、目标 500、下限 350、上限 500",
      _b25.get('label') == '2~5 岁（学龄前）' and _b25.get('ref_text') == '350~500ml'
      and _b25.get('target') == 500 and _b25.get('low') == 350
      and _b25.get('high') == 500, _b25)
check("学龄前档上限与首页/成长关联一致（500，不再是分裂的 800）",
      (_ai.milk_band(48) or {}).get('high') == 500, _ai.milk_band(48))
check("48 月龄属学龄前档", (_ai.milk_band(48) or {}).get('label') == '2~5 岁（学龄前）',
      _ai.milk_band(48))
check("71 月龄仍是学龄前档（6 岁之前）",
      (_ai.milk_band(71) or {}).get('label') == '2~5 岁（学龄前）', _ai.milk_band(71))
_b72 = _ai.milk_band(72) or {}
check("72 月龄换学龄期档：至少 300ml、不判偏多（high=None）",
      _b72.get('target') == 300 and _b72.get('high') is None
      and _b72.get('ref_text') == '至少 300ml' and '学龄' in (_b72.get('label') or ''), _b72)
check("学龄期档的上限是 None 而不是 800（「至少」口径没有上限）",
      (_ai.milk_band(96) or {}).get('high') is None, _ai.milk_band(96))

_src_ai39 = open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()
check("analyze_feeding 的奶量判定走 milk_band_for_age（全月龄统一入口）",
      "band = milk_band_for_age(age_months) if age_months is not None else None" in _src_ai39)
check("不再有 daily_milk < TODDLER_MILK_ML * 0.7 这类对全年龄段同一阈值",
      "daily_milk < TODDLER_MILK_ML * 0.7" not in _src_ai39
      and "daily_milk > TODDLER_MILK_ML * 1.6" not in _src_ai39)
check("_answer_feeding 也改成 milk_band_for_age，不再写死「已过周岁…500ml」",
      "band = milk_band_for_age(age_months)" in _src_ai39
      and "已过周岁：以一日三餐家庭饮食为主" not in _src_ai39)
_src_ana39 = open(os.path.join(BACKEND, "blueprints", "analytics.py"), encoding="utf-8").read()
check("奶量卡 _estimate_milk_target 同样走 milk_band，不再写死「1 岁以上：辅食为主」",
      "band = milk_band(age_months)" in _src_ana39 and "1 岁以上：辅食为主" not in _src_ana39)

_b48 = {'birthday': _birthday_months_ago(48), 'name': '测试'}
_t48a = _ai.analyze_feeding(_b48, [_feed_rec('bottle', 300, _d) for _d in range(7)])
_t48at = [i['title'] for i in _t48a]
_c48a = [i['content'] for i in _t48a if i['title'] == '奶量低于参考']
check("4 岁 300ml/日（低于宝塔下限 350）：报「奶量低于参考」", '奶量低于参考' in _t48at, _t48at)
check("4 岁低位文案写「低于2~5 岁（学龄前）参考区间：每天奶量参考 350~500ml」，不再写「13–24 月龄」",
      bool(_c48a) and '低于2~5 岁（学龄前）参考区间：每天奶量参考 350~500ml' in _c48a[0]
      and '13–24' not in _c48a[0], _c48a)

_t48b = [i['title'] for i in _ai.analyze_feeding(
    _b48, [_feed_rec('bottle', 300, _d) for _d in range(7) for _ in (0, 1)])]      # 600ml/日
check("4 岁 600ml/日：报「奶量高于参考」（500 上限与首页一致，不再静默放行）",
      '奶量高于参考' in _t48b and '奶量低于参考' not in _t48b, _t48b)
_t48bound = [i['title'] for i in _ai.analyze_feeding(
    _b48, [_feed_rec('bottle', 250, _d) for _d in range(7) for _ in (0, 1)])]      # 500ml/日
check("4 岁 500ml/日（恰好上限）：不报低于/高于参考",
      '奶量高于参考' not in _t48bound and '奶量低于参考' not in _t48bound, _t48bound)
_t48c = [i['title'] for i in _ai.analyze_feeding(
    _b48, [_feed_rec('bottle', 300, _d) for _d in range(7) for _ in (0, 1, 2)])]   # 900ml/日
check("4 岁 900ml/日：报「奶量高于参考」（500 上限起作用）", '奶量高于参考' in _t48c, _t48c)

# Round 11：自定义奶量目标优先于标准月龄区间，避免与首页/医嘱冲突
_b48c = {'birthday': _birthday_months_ago(48), 'name': '测试', 'custom_milk_target': 700}
_t48custom = _ai.analyze_feeding(_b48c, [_feed_rec('bottle', 300, _d) for _d in range(7)])
_t48ct = [i['title'] for i in _t48custom]
_t48cc = [i['content'] for i in _t48custom if i['title'] == '已设置自定义奶量目标']
check("自定义目标 700ml：AI 分析不按标准区间报低于/高于参考，改说明自定义目标",
      '已设置自定义奶量目标' in _t48ct
      and '奶量低于参考' not in _t48ct and '奶量高于参考' not in _t48ct
      and bool(_t48cc) and '700ml' in _t48cc[0] and '不按标准月龄参考区间判高低' in _t48cc[0],
      _t48ct)
check("custom_milk_target_ml 只接受 30–3000 的合法值",
      _ai.custom_milk_target_ml({'custom_milk_target': 30}) == 30
      and _ai.custom_milk_target_ml({'custom_milk_target': 3000}) == 3000
      and _ai.custom_milk_target_ml({'custom_milk_target': 29}) is None
      and _ai.custom_milk_target_ml({'custom_milk_target': 3001}) is None
      and _ai.custom_milk_target_ml({'custom_milk_target': None}) is None)
_ans_custom = _ai._answer_feeding("奶量够吗", None, None,
                                  {'age_months': 2, 'custom_milk_target': 750})
check("对话设置有自定义目标时优先说明自定义目标、仍给出参考区间文案不判高低",
      '已设置自定义每日奶量目标 750ml/日' in _ans_custom
      and '不按标准月龄参考区间判高低' in _ans_custom, _ans_custom[:240])
_badcustom = {'birthday': _birthday_months_ago(48), 'name': '测试', 'custom_milk_target': 5}
_tbad = [i['title'] for i in _ai.analyze_feeding(
    _badcustom, [_feed_rec('bottle', 300, _d) for _d in range(7)])]
check("非法自定义目标（<30）被忽略，仍按标准区间判「奶量低于参考」",
      '奶量低于参考' in _tbad and '已设置自定义奶量目标' not in _tbad, _tbad)

_b78 = {'birthday': _birthday_months_ago(78), 'name': '测试'}
_t78b = [i['title'] for i in _ai.analyze_feeding(_b78, [_feed_rec('bottle', 300, _d) for _d in range(7)])]
_t78a = [i['title'] for i in _ai.analyze_feeding(_b78, [_feed_rec('bottle', 200, _d) for _d in range(7)])]
# 300ml 正是学龄儿童宝塔的下限：旧口径按 500×0.7=350 判，300ml 会被报成「偏少」。
check("6.5 岁 300ml/日（学龄期下限）：不报低于参考（旧口径 350 会把 300 判成低位）",
      '奶量低于参考' not in _t78b, _t78b)
check("6.5 岁 200ml/日：仍报「奶量低于参考」（至少 300g 的下限在起作用）", '奶量低于参考' in _t78a, _t78a)
_c78a = [i['content'] for i in _ai.analyze_feeding(_b78, [_feed_rec('bottle', 200, _d) for _d in range(7)])
         if i['title'] == '奶量低于参考']
check("6.5 岁低位文案写「6 岁以上（学龄期）至少 300ml」",
      bool(_c78a) and '学龄' in _c78a[0] and '至少 300ml' in _c78a[0], _c78a)
check("学龄期只判低于参考、不判高于参考（high=None 生效）",
      '奶量高于参考' not in [i['title'] for i in
                        _ai.analyze_feeding(_b78, [_feed_rec('bottle', 700, _d) for _d in range(7)])])

_b14b = {'birthday': _birthday_months_ago(14), 'name': '测试'}
_c14 = [i['content'] for i in _ai.analyze_feeding(_b14b, [_feed_rec('bottle', 100, _d) for _d in range(7)])
        if i['title'] == '奶量低于参考']
check("14 月龄低位文案写 12–17 月龄 600–700ml，并带免责声明",
      bool(_c14) and _c14[0] == ('近7天平均每天喝奶约 100ml，'
                                 '低于12–17 月龄参考区间：每天奶量参考 600–700ml（母乳、配方奶都可以）。'
                                 '仅作记录参考，不构成医疗建议；如体重增长、尿量或精神状态异常，请咨询儿科医生。'),
      _c14)

_ans48 = _ai._answer_feeding("奶量够吗", None, None, {'age_months': 48})
check("对话 48 月龄写「2~5 岁（学龄前）350~500ml」，不再说「已过周岁」",
      '2~5 岁（学龄前）' in _ans48 and '350~500ml' in _ans48 and '已过周岁' not in _ans48,
      _ans48[:160])
check("对话 48 月龄不再出现「13–24 月龄」", '13–24 月龄' not in _ans48, _ans48[:160])
_ans78 = _ai._answer_feeding("奶量够吗", None, None, {'age_months': 78})
check("对话 78 月龄写「6 岁以上（学龄期）至少 300ml」",
      '学龄' in _ans78 and '至少 300ml' in _ans78, _ans78[:160])
_ans14 = _ai._answer_feeding("奶量够吗", None, None, {'age_months': 14})
check("对话 14 月龄写「12–17 月龄 600–700ml」，不再写旧约 500ml",
      '600–700ml' in _ans14 and '12–17 月龄' in _ans14 and '约 500ml' not in _ans14, _ans14[:180])

_e12c = _estimate_milk_target({'birthday': _birthday_months_ago(12),
                               'custom_milk_target': None}, None) or {}
check("奶量卡 12 月龄：target 650ml 为区间中值，参考区间 600–700（12–17 月龄）",
      _e12c.get('target_ml') == 650 and '12–17 月龄' in (_e12c.get('detail') or '')
      and _e12c.get('min_ml') == 600 and _e12c.get('max_ml') == 700, _e12c)

# 合规：参考依据 / 计算口径 / 免责声明由后端统一提供，前端只渲染
from blueprints.analytics import (
    _milk_target_payload, MILK_REFERENCE_BASIS, MILK_REFERENCE_METHOD_NOTE,
    MILK_REFERENCE_DISCLAIMER, MILK_REFERENCE_URL,
)
_auto_payload = _milk_target_payload(
    None, {'birthday': _birthday_months_ago(14), 'custom_milk_target': None}, None,
    {'total': 300, 'count': 2}) or {}
check("奶量 payload 带 basis / method_note / disclaimer / source_url",
      all(k in _auto_payload for k in ('basis', 'method_note', 'disclaimer', 'source_url')),
      sorted(_auto_payload.keys()))
check("依据写明「国家卫健委…评估服务指南」和文号，不误称「国标」",
      '国家卫生健康委' in _auto_payload.get('basis', '')
      and '国卫办妇幼函〔2024〕452号' in _auto_payload.get('basis', '')
      and '国标' not in (_auto_payload.get('basis', '') + _auto_payload.get('detail', '')),
      _auto_payload.get('basis'))
check("依据区分 2–5 岁与 6 岁以上两份膳食指南",
      '学龄前儿童平衡膳食宝塔' in _auto_payload.get('basis', '')
      and '中国学龄儿童膳食指南（2022）' in _auto_payload.get('basis', ''),
      _auto_payload.get('basis'))
check("计算口径声明出生首月/非关键月龄为估算或衔接值、纯母乳不按毫升评估",
      '不是指南原文固定区间' in _auto_payload.get('method_note', '')
      and '纯母乳喂养按需' in _auto_payload.get('method_note', ''),
      _auto_payload.get('method_note'))
check("免责声明含不构成医疗建议、不能替代医生、特殊宝宝遵医嘱、异常及时就医",
      all(k in _auto_payload.get('disclaimer', '') for k in
          ('不构成医疗建议', '不能替代医生', '早产', '及时就医')),
      _auto_payload.get('disclaimer'))
check("来源链接指向国家卫健委官网原文",
      (_auto_payload.get('source_url') or '') == MILK_REFERENCE_URL
      and 'nhc.gov.cn' in (_auto_payload.get('source_url') or ''),
      _auto_payload.get('source_url'))
_custom_payload = _milk_target_payload(
    None, {'birthday': _birthday_months_ago(14), 'custom_milk_target': 750}, None,
    {'total': 500, 'count': 2}) or {}
check("自定义目标 status=custom，口径说明写明首页/AI/成长关联均按自定义目标且不构成医嘱",
      _custom_payload.get('status') == 'custom'
      and '首页、AI 分析与成长关联' in _custom_payload.get('method_note', '')
      and '不按标准月龄区间判高低' in _custom_payload.get('method_note', '')
      and '不构成医生处方或医嘱' in _custom_payload.get('method_note', ''),
      _custom_payload.get('method_note'))
_prem_payload = _milk_target_payload(
    None, {'birthday': _birthday_months_ago(2), 'custom_milk_target': None,
           'is_premature': 1, 'birth_weight': 2.2}, None,
    {'total': 300, 'count': 2}) or {}
check("早产/低出生体重自动估算时下发特别提示，自定义目标时不重复提示",
      '早产' in _prem_payload.get('caution', '')
      and '医生' in _prem_payload.get('caution', '')
      and _custom_payload.get('caution') == '', _prem_payload.get('caution'))
_normal_payload = _milk_target_payload(
    None, {'birthday': _birthday_months_ago(2), 'custom_milk_target': None,
           'is_premature': 0, 'birth_weight': 3.3}, None,
    {'total': 300, 'count': 2}) or {}
check("普通宝宝无早产/低出生体重特别提示",
      _normal_payload.get('caution') == '', _normal_payload.get('caution'))
_src_idx0 = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'index.html'), encoding='utf-8').read()
_src_appjs0 = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'js', 'app.js'), encoding='utf-8').read()
check("首页说明弹窗新增今日统计与特别提示块，前端按 caution 动态显隐",
      'id="milkInfoTodayNote"' in _src_idx0 and 'id="milkInfoCautionBlock"' in _src_idx0
      and "setText('milkInfoCaution', cur.caution" in _src_appjs0)
_approx_payload = _milk_target_payload(
    None, {'birthday': _birthday_months_ago(0),
           'custom_milk_target': None}, None,
    {'total': 0, 'count': 0}) or {}
check("0 月龄无体重且今日无记录：status=empty（待记录）而非 approx",
      _approx_payload.get('range_type') == 'approx'
      and _approx_payload.get('status') == 'empty', _approx_payload.get('status'))
check("全仓奶量相关文案不再出现「国标」",
      '国标' not in open(os.path.join(BACKEND, 'blueprints', 'analytics.py'), encoding='utf-8').read()
      and '国标' not in _src_ai39)
_src_idx = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'index.html'), encoding='utf-8').read()
_src_appjs = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'js', 'app.js'), encoding='utf-8').read()
check("首页奶量卡有「参考依据/免责声明」入口与说明弹窗",
      'id="milkInfoBtn"' in _src_idx and 'id="milkInfoModal"' in _src_idx
      and 'id="milkInfoBasis"' in _src_idx and 'id="milkInfoDisclaimer"' in _src_idx)
check("前端说明弹窗文案由 payload 下发，不写死医学结论",
      "setText('milkInfoBasis', cur.basis" in _src_appjs
      and "setText('milkInfoDisclaimer', cur.disclaimer" in _src_appjs)
check("关联统计奶量判定改用参考性措辞，不再比对旧「偏低/正常/偏高」",
      "feeding.assessment === '偏低'" not in _src_appjs
      and "feeding.assessment === '低于参考'" in _src_appjs
      and "feeding.assessment === '参考范围内'" in _src_appjs)
_e48c = _estimate_milk_target({'birthday': _birthday_months_ago(48),
                               'custom_milk_target': None}, None) or {}
check("奶量卡 48 月龄：目标 500ml、说明写学龄前 350~500ml，不再写「辅食为主」",
      _e48c.get('target_ml') == 500 and '2~5 岁（学龄前）' in (_e48c.get('detail') or '')
      and '300~500' not in (_e48c.get('detail') or ''), _e48c)
_e78c = _estimate_milk_target({'birthday': _birthday_months_ago(78),
                               'custom_milk_target': None}, None) or {}
check("奶量卡 78 月龄：目标 300ml（学龄儿童宝塔），不再按 500 算进度",
      _e78c.get('target_ml') == 300 and '学龄' in (_e78c.get('detail') or ''), _e78c)

print("\n=== B23. 关联分析卡：睡眠/奶量/体重增速三处判定分龄（旧版全年龄写死阈值）===")
from sleep_utils import sleep_judge_band
_sb = sleep_judge_band
check("0 月龄 → WHO 2019 0-3 月 14-17 小时", _sb(0)[:2] == (14.0, 17.0), _sb(0))
check("35 月龄 → WHO 2019 1-2 岁 11-14 小时", _sb(35)[:2] == (11.0, 14.0), _sb(35))
check("59 月龄仍是 WHO 3-4 岁 10-13 小时", _sb(59)[:2] == (10.0, 13.0), _sb(59))
check("60 月龄起切到 AASM 2016 3-5 岁 10-13 小时（WHO 表到 59 为止）",
      _sb(60)[:2] == (10.0, 13.0) and "AASM" in _sb(60)[2], _sb(60))
check("72 月龄 → AASM 2016 6-12 岁 9-12 小时", _sb(72)[:2] == (9.0, 12.0), _sb(72))
check("月龄未知 → None（不得硬判）", _sb(None) is None, _sb(None))
# 第四十三轮：AASM 2016 原文还有第四段（13-18 岁 8-10 小时），此前表到 6-12 岁为止，
# 156 月龄起返回 None —— 睡眠页于是把「6-12 岁 9-12 小时」继续套在 13 岁以上。
check("156 月龄（13 岁）→ AASM 2016 13-18 岁 8-10 小时（旧版 None）",
      _sb(156) is not None and _sb(156)[:2] == (8.0, 10.0) and "13-18" in _sb(156)[2], _sb(156))
check("215 月龄（17 岁 11 月）仍 8-10 小时", _sb(215)[:2] == (8.0, 10.0), _sb(215))
check("超出 AASM 覆盖（216 月龄 / 18 岁以上）→ None", _sb(216) is None, _sb(216))
# 第四十四轮：问答路径（_answer_sleep）是同一个 band 的第四个消费方，此前自带
# 「60-71 → 10-13 / ≥72 → 9-12（6-12 岁）」手写兜底且无上界，14 岁会被按 9 小时下限
# 说成偏少（AASM 2016 13-18 岁是 8-10 小时）。
_ans14 = ai_engine._answer_sleep("孩子睡多久合适", None, None, {"age_months": 168})
check("问答 168 月龄（14 岁）给 8-10 小时（AASM 13-18 岁），不再 9-12",
      "8-10 小时" in _ans14 and "9-12 小时" not in _ans14, _ans14[:80])
_ans216 = ai_engine._answer_sleep("孩子睡多久合适", None, None, {"age_months": 216})
check("问答 216 月龄（18 岁以上）不给时长区间，明确超出参考范围",
      "9-12 小时" not in _ans216 and "超出 18 岁" in _ans216, _ans216[:80])

print("\n=== B26. 疫苗月龄展示：接种时间线走日历月，0 月龄=出生时 ===")
# 旧实现：时间线 age_display = _format_age_display((record_date - birthday).days / 30.44)。
#   · 2 月出生的宝宝满 6 月龄是第 181 天，181/30.44 = 5.95 → 「5月龄」
#   · 4 岁整是第 1461 天，1461/30.44 = 47.99 → 「3岁11月」（家长以为漏了一针）
#   · 0 月龄（乙肝第 1 剂、卡介苗）走 <1 分支 → 「0天」
from blueprints.vaccines import _format_age_display as _fad, _format_age_md as _famd
from growth_utils import age_months_days as _amd
check("0 月龄显示「出生时」（旧版「0天」）", _fad(0) == "出生时", _fad(0))
check("18 月龄仍显示 1岁6月（整数月龄不受影响）", _fad(18) == "1岁6月", _fad(18))
check("4 岁整（2022-12-17 → 2026-12-17）显示「4岁」（旧「3岁11月」）",
      _famd(*_amd("2022-12-17", "2026-12-17")) == "4岁",
      _famd(*_amd("2022-12-17", "2026-12-17")))
check("2/28 出生满 6 月龄（2025-02-28 → 2025-08-28）显示「6月龄」（旧「5月龄」）",
      _famd(*_amd("2025-02-28", "2025-08-28")) == "6月龄",
      _famd(*_amd("2025-02-28", "2025-08-28")))
check("出生当天接种显示「出生当天」、出生 3 天显示「3天」",
      _famd(*_amd("2026-12-17", "2026-12-17")) == "出生当天"
      and _famd(*_amd("2026-12-14", "2026-12-17")) == "3天",
      (_famd(*_amd("2026-12-17", "2026-12-17")), _famd(*_amd("2026-12-14", "2026-12-17"))))
_vac_src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "blueprints", "vaccines.py"), encoding="utf-8").read()
check("vaccines.py 不再用「天数 / 30.44」折算月龄（全仓日历月口径）",
      "delta / 30.44" not in _vac_src and "age_days / 30.44" not in _vac_src,
      [ln.strip() for ln in _vac_src.splitlines() if "30.44" in ln])

print("\n=== B27. 7~12 月龄辅食分量：用 7-12 月龄那一列，不借 13-24 月龄列 ===")
# 《中国 7~24 月龄婴幼儿平衡膳食宝塔》（中国营养学会 2022，依据《中国居民膳食指南（2022）》）：
#   7-12 月龄 谷 20~75g / 蔬果各 25~100g / 蛋 15~50g / 畜禽肉鱼 25~75g / 油 0~10g / 不额外加盐；
#   13-24 月龄 谷 50~100g / 蔬果各 50~150g / 蛋 25~50g / 畜禽肉鱼 50~75g / 油 5~15g / 盐 0~1.5g。
# WS/T 678—2020《婴幼儿辅食添加营养指南》附录 C、上海市《0~6 岁儿童营养指导技术规范》
# （10~12 月龄：蛋 15~50g、肉禽鱼 25~75g）与宝塔一致。
# 旧 11 月龄文案写「蛋类 25~50g、肉禽鱼 50~75g」= 13-24 列，把 1 岁后的量给了 11 个月的孩子。
_t = _ai.SOLID_FOOD_TARGETS
check("7-12 列分量与宝塔一致（谷 20~75g / 蔬果 25~100g / 蛋 15~50g / 肉 25~75g / 油 0~10g）",
      _t["7-12m"]["grain"] == "20~75g" and _t["7-12m"]["veg"] == "25~100g"
      and _t["7-12m"]["egg"] == "15~50g" and _t["7-12m"]["meat"] == "25~75g"
      and _t["7-12m"]["oil"] == "0~10g", _t["7-12m"])
check("13-24 列分量与宝塔一致（谷 50~100g / 蛋 25~50g / 肉 50~75g / 油 5~15g / 盐 0~1.5g）",
      _t["13-24m"]["grain"] == "50~100g" and _t["13-24m"]["egg"] == "25~50g"
      and _t["13-24m"]["meat"] == "50~75g" and _t["13-24m"]["oil"] == "5~15g"
      and _t["13-24m"]["salt"] == "0~1.5g", _t["13-24m"])
check("11 月龄蛋类用 15~50g（旧版是 13-24 列的 25~50g）",
      "15~50g" in _g[11]["tips"] and "25~50g" not in _g[11]["tips"], _g[11]["tips"])
check("11 月龄畜禽肉鱼用 25~75g（旧版是 13-24 列的 50~75g）",
      "25~75g" in _g[11]["tips"] and "50~75g" not in _g[11]["tips"], _g[11]["tips"])
check("6~11 月龄全部不出现 13-24 列专属分量（25~50g / 50~75g / 5~15g）",
      all("25~50g" not in _g[m]["tips"] and "50~75g" not in _g[m]["tips"]
          and "5~15g" not in _g[m]["tips"] for m in range(6, 12)),
      {m: _g[m]["tips"] for m in range(6, 12)})
check("8 / 9 / 11 月龄补上谷类 20~75g 与油 0~10g（7-12 列原来缺这两项）",
      "20~75g" in _g[8]["tips"] and "0~10g" in _g[9]["tips"] and "0~10g" in _g[11]["tips"],
      (_g[8]["tips"], _g[9]["tips"], _g[11]["tips"]))
check("12 档（13-24 列）写全分量：谷 50~100g / 蛋 25~50g / 肉 50~75g / 盐 0~1.5g",
      all(k in _g[12]["tips"] for k in ("50~100g", "25~50g", "50~75g", "0~1.5g")), _g[12]["tips"])
_adv11 = _ai.get_solid_food_advice({'birthday': _birthday_months_ago(11), 'name': '测试'}) or {}
_c11 = _adv11.get("content") or ""
check("端到端：11 月龄建议卡是 15~50g / 25~75g，不再出现 25~50g / 50~75g",
      "15~50g" in _c11 and "25~75g" in _c11
      and "25~50g" not in _c11 and "50~75g" not in _c11, _c11[:220])

print("\n=== B28. 发育里程碑问答：套不到检查点的月龄不倒整张婴儿清单 ===")
# CDC/AAP《Learn the Signs. Act Early.》(2022) 的检查点序列是 2/4/6/9/12/15/18/24/30/36/48/60
# 月龄，清单到 5 岁为止；<2 月龄没有条目。第三十七轮让 milestone_for 遵守这个上限
# （>71 月龄返回空），第四十七轮前对话回答仍会把整张表倒给 6 岁以上 —— 标题还写
# 「多数同龄宝宝能做到」。下面是四类答法的边界。
_ms72 = _ai._answer_milestone("发育", None, None, {"age_months": 72}) or ""
check("72 月龄不再列婴儿检查点清单（不出现「2 月龄：趴着」这类条目）",
      "2 月龄：" not in _ms72 and "60 月龄：" not in _ms72, _ms72[:200])
check("72 月龄不再自称「同龄」（6 岁不能拿 2 月龄的能力当同龄水平）",
      "同龄宝宝能做到" not in _ms72, _ms72[:200])
check("72 月龄明确写出清单只到 60 月龄（5 岁）、没有 6 岁以后的条目",
      "60 月龄（5 岁）" in _ms72 and "没有 6 岁以后的条目" in _ms72, _ms72[:300])
_ms156 = _ai._answer_milestone("发育", None, None, {"age_months": 156}) or ""
check("156 月龄（13 岁）同样不列清单，给出学龄期评估路径",
      "2 月龄：" not in _ms156 and "学龄儿童的儿保" in _ms156, _ms156[:200])
_ms1 = _ai._answer_milestone("发育", None, None, {"age_months": 1}) or ""
check("1 月龄（不满最早检查点）不比对、不列整表，说明最早检查点是 2 月龄",
      "最早的检查点是 2 月龄" in _ms1 and "2 月龄：" not in _ms1, _ms1[:200])
_ms_none = _ai._answer_milestone("发育", None, None, None) or ""
check("月龄未知时仍给整张参考表（12 档齐全）",
      all(f"{m} 月龄：" in _ms_none for m in _ai.MILESTONE_MONTHS), len(_ms_none))
check("月龄未知时标题改为「75% 儿童能完成」，不再说「同龄」",
      "75% 儿童能完成" in _ms_none and "同龄宝宝能做到" not in _ms_none, _ms_none[:80])
check("回归：47 月龄仍给「最近检查点是 36 月龄」那一档",
      "最近检查点是 36 月龄" in (_ai._answer_milestone("发育", None, None, {"age_months": 47}) or ""),
      _ai._answer_milestone("发育", None, None, {"age_months": 47}))
check("回归：60 月龄仍是「本月（60月龄）」三条，不因上限改动而丢档",
      "本月（60月龄）" in (_ai._answer_milestone("发育", None, None, {"age_months": 60}) or ""),
      _ai._answer_milestone("发育", None, None, {"age_months": 60}))
check("回归：get_milestone_suggestions 对 72 月龄仍返回 None（报告卡不出现婴儿条目）",
      _ai.get_milestone_suggestions({"birthday": _birthday_months_ago(72)}) is None,
      _ai.get_milestone_suggestions({"birthday": _birthday_months_ago(72)}))
_ai_src47 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"), encoding="utf-8").read()
check("_answer_milestone 内真的用了 MILESTONE_APPLY_UNTIL 这个上限（不是只写在注释里）",
      "if age_months > MILESTONE_APPLY_UNTIL:" in _ai_src47)

print("\n=== B29. 新生儿奶量：按出生天数给总量（0 月龄不再固定 60ml×8） ===")
# 依据：中国营养学会《0~6 月龄婴儿母乳喂养指南（2022）》按需哺乳；
# 卫健委《婴幼儿营养喂养评估服务指南（试行）》1~3 月龄 150ml/kg·d；
# AAP 新生儿「第 1 天每次 5~7ml、第 2 天 20~30ml 起按需递增」。
# 旧实现：FEEDING_GUIDELINES[0]=60×8=480 在 0~30 天全用，首页奶量卡却按天数插值。
_nb = _ai.newborn_daily_ml
check("锚点：第 0 天 60ml、第 1 天 240、第 3 天 420、第 7 天 600、第 14 天 700、第 28 天 800",
      [_nb(d) for d in (0, 1, 3, 7, 14, 28)] == [60.0, 240.0, 420.0, 600.0, 700.0, 800.0],
      [_nb(d) for d in (0, 1, 3, 7, 14, 28)])
check("锚点之间是折线插值（第 5 天 = 420 + 180×2/4 = 510）",
      abs(_nb(5) - 510.0) < 0.01, _nb(5))
check("越界钳到端点、缺失/负数返回 None（不硬给数）",
      _nb(45) == 800.0 and _nb(None) is None and _nb(-1) is None,
      (_nb(45), _nb(None), _nb(-1)))
_today48 = dt.date.today()
def _bd_days(n):
    return (_today48 - dt.timedelta(days=n)).isoformat()
_a3 = _ai._answer_feeding("奶量够吗", None, None,
                          {"age_months": 0, "birthday": _bd_days(3)})
check("出生 3 天（=出生第 4 天）回答给的是「出生第 4 天 / 420ml」，不再说「每次 60ml、每天 8 次」",
      "出生第 4 天" in _a3 and "420" in _a3 and "每次奶量约 60ml" not in _a3, _a3)
check("第 3 天单次按 420/8≈52ml 起步（旧文案 60ml 是第 7 天之后的量）",
      "约 52ml" in _a3, _a3)
_a20 = _ai._answer_feeding("奶量够吗", None, None,
                           {"age_months": 0, "birthday": _bd_days(20)})
check("第 20 天给 743ml/日，与首页奶量卡同一个数（旧回答是 480）",
      "743" in _a20 and "每次奶量约 60ml" not in _a20, _a20)
_m20 = _an._estimate_milk_target({"birthday": _bd_days(20)}, None) or {}
check("首页奶量卡与对话回答同源（target_ml 都来自 newborn_daily_ml）",
      _m20.get("target_ml") == round(_nb(20)), (_m20.get("target_ml"), _nb(20)))
check("analytics 的锚点表就是 ai_engine 那一份（不再各存一份）",
      _an._NEONATAL_DAILY_ML is _ai.NEWBORN_DAILY_ML)
_a0n = _ai._answer_feeding("奶量够吗", None, None, {"age_months": 0})
check("生日缺失时不硬给单个毫升数，改说「出生首月 60→800ml，不按固定毫升硬灌」",
      "出生首月" in _a0n and "不按固定毫升硬灌" in _a0n
      and "每次奶量约 60ml" not in _a0n, _a0n)
_a1m = _ai._answer_feeding("奶量够吗", None, None, {"age_months": 1})
check("1 月龄走指南满月参考：每天奶量参考 600–700ml，不再给「每次 90ml、每天 7 次」",
      "600–700ml" in _a1m and "满月" in _a1m and "按需喂养" in _a1m
      and "90ml" not in _a1m and "7 次" not in _a1m, _a1m)
_a11m = _ai._answer_feeding("奶量够吗", None, None, {"age_months": 11})
check("11 月龄走 10–11 月龄参考 650–750ml，不再给「200ml×3」逐月处方",
      "650–750ml" in _a11m and "10–11 月龄" in _a11m
      and "200ml" not in _a11m and "3 次" not in _a11m, _a11m)
_rows3 = []
for _i in range(3):
    _day = (dt.date.today() - dt.timedelta(days=_i)).isoformat()
    for _t in range(10):
        _rows3.append({"start_time": f"{_day} {8 + _t // 2:02d}:{(_t % 2) * 30:02d}:00",
                       "amount": 25, "feeding_type": "bottle"})
_ins3 = _ai.analyze_feeding({"birthday": _bd_days(3)}, list(_rows3))
_titles3 = [i["title"] for i in _ins3]
check("第 3 天每次 25ml：不再报「单次奶量偏少 / 建议 60ml」假警报",
      "单次奶量偏少" not in _titles3, _ins3)
check("第 3 天改为给「新生儿奶量参考」：日均 vs 出生天数参考，明说按需喂养不判好坏",
      "新生儿奶量参考" in _titles3
      and any("420" in i["content"] and "按需喂养" in i["content"] for i in _ins3), _ins3)
check("3 月龄备注不再写「可开始考虑添加辅食准备」（满 6 月龄起添加）",
      "添加辅食准备" not in _ai.FEEDING_GUIDELINES[3][2]
      and "满 6 月龄" in _ai.FEEDING_GUIDELINES[3][2], _ai.FEEDING_GUIDELINES[3][2])
check("6 月龄档仍写「建议开始添加辅食」（该加的时候还是要加）",
      "建议开始添加辅食" in _ai.FEEDING_GUIDELINES[6][2], _ai.FEEDING_GUIDELINES[6][2])
_src48 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"),
              encoding="utf-8").read()
check("_answer_feeding 真的调了 newborn_daily_ml（不是只写在注释里）",
      "newborn_total = newborn_daily_ml(newborn_days)" in _src48, "missing")
check("analyze_feeding 里也有 0 月龄分支（同族两处消费方都改）",
      "elif milk_amounts and age_months is not None and 0 <= age_months < 1:" in _src48, "missing")

print("\n=== B30. 新生儿摄入监测：次数滚动24h / 尿布日龄阶梯 / 体重两查 / 交叉验证 ===")
# 依据：AAP《How Often and How Much Should Your Baby Eat?》新生儿每 24 小时 8~12 次；
# CDC「多数日子每天 8 次以上」与新生儿尿布日龄表（第 1 天 ≥1、第 2 天 ≥2、
# 第 3 天 ≥3、第 4 天起 ≥6 片湿尿布）；中国营养学会《0~6 月龄婴儿母乳喂养指南
# （2022）》按需哺乳、不限制次数和时间；AAP/CDC 出生后 10~14 天回到出生体重、
# 0~3 月每天约增 26~30g。
_src50 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"),
              encoding="utf-8").read()
check("源码：新生儿次数下界 = 8 次/24h", "NEWBORN_FEED_MIN_PER_DAY = 8" in _src50)
check("源码：湿尿布日龄阶梯 (1,1)(2,2)(3,3)(4,6)",
      "WET_DIAPER_FLOOR = ((1, 1), (2, 2), (3, 3), (4, 6))" in _src50)
check("源码：次数只数奶（feeding_type in MILK_FEEDING_TYPES），不再数全部记录条数",
      "feed_records = [r for r in recent\n                        if (r.get('feeding_type') or '') in MILK_FEEDING_TYPES]"
      in _src50)
check("源码：「喂养频率较高」这段上界告警已删除（上界永不报警）",
      "'喂养频率较高'" not in _src50)
check("源码：次数改滚动 24h 计数，不再用 7 天日均",
      "c0, c1 = _window_counts(feed_records, 'start_time')" in _src50)

check("日龄阈值：出生第 1 天 1 片、第 2 天 2 片、第 3 天 3 片、第 4 天起 6 片、日龄未知 None",
      [_ai.wet_diaper_floor(d) for d in (0, 1, 2, 3, 4, 28)] == [1, 2, 3, 6, 6, 6]
      and _ai.wet_diaper_floor(None) is None,
      [_ai.wet_diaper_floor(d) for d in (0, 1, 2, 3, 4, 28)])


def _feed_h(ftype, amount, hours_ago):
    t = (dt.datetime.now() - dt.timedelta(hours=hours_ago)).strftime('%Y-%m-%d %H:%M:%S')
    return {'feeding_type': ftype, 'amount': amount, 'start_time': t}


def _diaper_h(dtype, hours_ago):
    t = (dt.datetime.now() - dt.timedelta(hours=hours_ago)).strftime('%Y-%m-%d %H:%M:%S')
    return {'diaper_type': dtype, 'change_time': t}


# ① 次数只数奶：10 月龄「一日三餐 + 3 次奶」= 指南推荐的进餐模式，不是「喂养频率较高」
_b10n = {'birthday': _birthday_months_ago(10), 'name': '测试'}
_r10n = [_feed_h('bottle', 200, h) for h in (20, 12, 3)] + \
        [_feed_h('solid', 100, h) for h in (18, 9, 1)]
_i10n = _ai.analyze_feeding(_b10n, _r10n)
_t10n = [i['title'] for i in _i10n]
check("10 月龄 3 奶 + 3 辅食：不再报「喂养频率较高」（旧口径 6 条 > 3+2 就报）",
      '喂养频率较高' not in _t10n and '喂养频率正常' in _t10n, _t10n)

# ② 新生儿次数：8~12 正常 / <8 软提示 / 两窗都低升级文案 / >12 中性说明
_b3n = {'birthday': _bd_days(3), 'name': '测试'}
_t3ok = [i['title'] for i in _ai.analyze_feeding(
    _b3n, [_feed_h('bottle', 25, h) for h in (20, 18, 16, 14, 12, 10, 8, 6, 4, 2)])]
check("第 3 天 24h 内 10 次：报「喂奶次数正常」", '喂奶次数正常' in _t3ok, _t3ok)

_i3low = _ai.analyze_feeding(_b3n, [_feed_h('breast', None, h) for h in (20, 17, 14, 11, 8, 5)])
_t3low = [(i['type'], i['title']) for i in _i3low]
check("第 3 天 24h 内 6 次亲喂：只给「今日喂奶次数偏少」信息提示，不告警",
      ('info', '今日喂奶次数偏少') in _t3low
      and not any(t == 'warning' for t, _ in _t3low), _t3low)
check("次数偏少文案指向按需哺乳（不写「建议 8 次」这种配额）",
      any('按需哺乳' in i['content'] for i in _i3low), [i['content'][:40] for i in _i3low])

_b6n = {'birthday': _bd_days(6), 'name': '测试'}
_t6low = [i['title'] for i in _ai.analyze_feeding(
    _b6n, [_feed_h('bottle', 90, h) for h in range(2, 48, 6)])]
check("第 6 天两个 24h 窗口都 7 次：升级为「近期多数日子喂奶次数偏少」",
      '近期多数日子喂奶次数偏少' in _t6low, _t6low)

_t6high = [i['title'] for i in _ai.analyze_feeding(
    {'birthday': _bd_days(10), 'name': '测试'},
    [_feed_h('bottle', 50, h * 1.5 + 0.5) for h in range(14)])]
check("14 次/24h：只给「喂奶次数较多（按需喂养属正常）」中性说明，不报警",
      '喂奶次数较多（按需喂养属正常）' in _t6high
      and not any('偏多' in t for t in _t6high), _t6high)

# ③ 交叉验证：次数低 + 尿布少 → 升级；次数低 + 尿布正常 → 降级
_r6low = [_feed_h('bottle', 90, h) for h in (20, 15, 10, 5, 1)]
_i6x = _ai.analyze_feeding(_b6n, _r6low, [_diaper_h('wet', 20), _diaper_h('wet', 14)])
_t6x = [(i['type'], i['title']) for i in _i6x]
check("第 6 天 5 次 + 湿尿布 2 片：升级为「摄入可能不足：建议尽快咨询儿科」",
      ('warning', '摄入可能不足：建议尽快咨询儿科') in _t6x, _t6x)
check("升级文案同时写出次数与尿布两个证据",
      any('同时发现' in i['content'] and '湿尿布' in i['content'] and '8~12 次' in i['content']
          for i in _i6x), [i['content'][:60] for i in _i6x])

_t6y = [(i['type'], i['title']) for i in _ai.analyze_feeding(
    _b6n, _r6low, [_diaper_h('wet', h) for h in (23, 20, 17, 13, 9, 5, 1)])]
check("同上但湿尿布 7 片：不升级（次数偏低降级为信息提示）",
      not any('摄入可能不足' in t for _, t in _t6y), _t6y)

_t6z = [i['title'] for i in _ai.analyze_feeding(
    _b6n, _r6low, [_diaper_h('dirty', 6), _diaper_h('dirty', 18)])]
check("只记大便不记小便：不判「湿尿布偏少」（不把「没记」当「尿少」）",
      '湿尿布偏少' not in _t6z, _t6z)
_c6w = [i['content'] for i in _ai.analyze_feeding(
    {'birthday': _bd_days(5), 'name': '测试'}, _r6low,
    [_diaper_h('wet', 20), _diaper_h('wet', 14)])
        if i['title'] == '湿尿布偏少']
check("出生第 6 天：湿尿布文案带 CDC 日龄表（第 1 天≥1 … 第 4 天起≥6）",
      bool(_c6w) and 'CDC 尿布日龄表' in _c6w[0] and '第 4 天起≥6' in _c6w[0], _c6w)
_c7w = [i['content'] for i in _ai.analyze_feeding(
    _b6n, _r6low, [_diaper_h('wet', 20), _diaper_h('wet', 14)])
        if i['title'] == '湿尿布偏少']
check("出生第 7 天（出生 6 天后）：改说「直到开始加辅食，每天 6 片以上」，不再列日龄表",
      bool(_c7w) and '直到开始加辅食' in _c7w[0] and 'CDC 尿布日龄表' not in _c7w[0], _c7w)

# ④ 体重：未回出生体重 / 增重偏慢 / 不拿「最早一次测量」冒充出生体重
_g12a = [{'record_date': _bd_days(12), 'weight': 3.2},
         {'record_date': _bd_days(0), 'weight': 3.1}]
_t12a = [i['title'] for i in _ai.analyze_feeding(
    {'birthday': _bd_days(12)}, [_feed_h('bottle', 90, h) for h in range(1, 24, 3)],
    None, _g12a)]
check("出生 3.2kg、第 12 天 3.1kg：报「体重尚未回到出生体重」+「出生以来增重偏慢」",
      '体重尚未回到出生体重' in _t12a and '出生以来增重偏慢' in _t12a, _t12a)

_g12b = [{'record_date': _bd_days(12), 'weight': 3.2},
         {'record_date': _bd_days(0), 'weight': 3.6}]
_t12b = [i['title'] for i in _ai.analyze_feeding(
    {'birthday': _bd_days(12)}, [_feed_h('bottle', 90, h) for h in range(1, 24, 3)],
    None, _g12b)]
check("出生 3.2kg、第 12 天 3.6kg（日均 33g）：两条体重结论都不出",
      not any('体重' in t or '增重' in t for t in _t12b), _t12b)

_g12c = [{'record_date': _bd_days(5), 'weight': 3.3},
         {'record_date': _bd_days(0), 'weight': 3.4}]
_t12c = [i['title'] for i in _ai.analyze_feeding(
    {'birthday': _bd_days(12)}, [_feed_h('bottle', 90, h) for h in range(1, 24, 3)],
    None, _g12c)]
check("没记生日当天体重：不下体重结论（不拿最早一次测量冒充出生体重）",
      not any('体重' in t or '增重' in t for t in _t12c), _t12c)

# 跨百分位带：掉 2 档才算（打桩 _band_label，只验判定，不重复验 WHO 数学）
_gb = [{'record_date': _bd_days(28), 'weight': 4.6},
       {'record_date': _bd_days(2), 'weight': 3.4}]
_babyn = {'birthday': _bd_days(28), 'name': '测试'}
_orig_band_label = _ai._band_label
try:
    _ai._band_label = lambda db, b, v, d: 'P85-P97' if v > 4.0 else 'P3-P15'
    _drop2 = _ai.newborn_weight_flags(_babyn, _gb, db=object())['drop_bands']
    _ai._band_label = lambda db, b, v, d: 'P85-P97' if v > 4.0 else 'P50-P85'
    _drop1 = _ai.newborn_weight_flags(_babyn, _gb, db=object())['drop_bands']
    _ai._band_label = lambda db, b, v, d: 'P50-P85' if v > 4.0 else 'P85-P97'
    _rise = _ai.newborn_weight_flags(_babyn, _gb, db=object())['drop_bands']
    _ai._band_label = lambda db, b, v, d: 'unknown'
    _unk = _ai.newborn_weight_flags(_babyn, _gb, db=object())['drop_bands']
finally:
    _ai._band_label = _orig_band_label
check("跨两条百分位带（P85-P97 → P3-P15）：drop_bands=True", _drop2 is True, _drop2)
check("只掉一档 / 上升 / 档位未知：都不算下滑",
      _drop1 is False and _rise is False and _unk is False, (_drop1, _rise, _unk))
check("没有 db 时不做跨档判定（不瞎判）",
      _ai.newborn_weight_flags(_babyn, _gb)['drop_bands'] is False)
check("百分位档顺序与 classify_percentile 一致（>P97 最大、<P3 最小）",
      _ai._pct_band_index('<P3') == 0 and _ai._pct_band_index('>P97') == 5,
      (_ai._pct_band_index('<P3'), _ai._pct_band_index('>P97')))

# ⑤ 增速口径同源：0~3 月下界 26g/天（旧 20 会让 22g/天 判「正常」）
_src_gu = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "growth_utils.py"),
               encoding="utf-8").read()
check("growth_utils 0~3 月体重增速下界 = 26g/天", "(0, 3, 26, 35)" in _src_gu)
check("实测：22g/天（1 月龄）判「偏慢」，28g/天 判「正常」",
      gu.assess_weight_velocity(22, 1) == '偏慢'
      and gu.assess_weight_velocity(28, 1) == '正常',
      (gu.assess_weight_velocity(22, 1), gu.assess_weight_velocity(28, 1)))
check("实测：1 月龄正常带下限就是 26（与 NEWBORN_MIN_GAIN_G_PER_DAY 同数）",
      gu.velocity_band('weight', 1)['low'] == _ai.NEWBORN_MIN_GAIN_G_PER_DAY,
      (gu.velocity_band('weight', 1)['low'], _ai.NEWBORN_MIN_GAIN_G_PER_DAY))

print("\n=== B31. 摄入监测泛化到辅食前 0~5 月龄 + babies.birth_weight 档案字段 ===")
# 依据：湿尿布 ≥6 片/天 是 CDC「出生 6 天后直到开始加辅食」的口径，不只新生儿；
# AAP《How Often and How Much Should Your Baby Eat?》8~12 次仅针对新生儿；
# 出生体重缺失时旧实现只能靠「生日当天那条生长记录」，多数家庭当天不称重 →
# 「未回到出生体重」这条警示长期发不出。故补 babies.birth_weight 档案字段。
_src50b = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"),
               encoding="utf-8").read()
check("源码：分析函数已改名为 analyze_intake（旧 analyze_newborn_intake 不再存在，避免两套口径）",
      "def analyze_intake(" in _src50b and "def analyze_newborn_intake(" not in _src50b)
check("源码：辅食前边界是 6 月龄（0 <= age_months < 6），不是 1 月龄",
      "is_pre_solid = age_months is not None and 0 <= age_months < 6" in _src50b)
check("源码：出生体重优先读 babies.birth_weight（profile），其次生日当天生长记录",
      "bw = float(baby.get('birth_weight') or 0) or None" in _src50b
      and "out['birth_source'] = 'profile'" in _src50b)
check("源码：未回出生体重/出生以来增重只看出生 90 天内（更大交给两点速度），窗口按出生第 N 天",
      "BIRTH_WEIGHT_REGAIN_DAYS <= (out['day_at_latest'] or 0) <= 90" in _src50b)

_g4 = _ai.FEEDING_GUIDELINES[4][1]
_floor4 = max(_g4 - 1, 1)
_b4m = {'birthday': _birthday_months_ago(4), 'name': '测试'}

def _feeds_n(n, ftype='bottle', amount=150):
    span = 22.0 / max(n, 1)
    return [_feed_h(ftype, amount, round(1 + i * span, 2)) for i in range(n)]

_i4low = _ai.analyze_feeding(_b4m, _feeds_n(_floor4 - 1))
_t4low = [(i['type'], i['title']) for i in _i4low]
check(f"4 月龄 {_floor4 - 1} 次奶（低于该档下界 {_floor4}）：只给信息提示、不告警",
      ('info', '今日喂奶次数偏少') in _t4low and not any(t == 'warning' for t, _ in _t4low),
      _t4low)
check("4 月龄次数文案用「4 月龄建议每天 N 次」，不再套新生儿 8~12 次",
      any('4 月龄建议每天' in i['content'] for i in _i4low)
      and not any('8~12 次' in i['content'] for i in _i4low),
      [i['content'][:50] for i in _i4low])

_t4ok = [i['title'] for i in _ai.analyze_feeding(_b4m, _feeds_n(_floor4 + 1))]
check(f"4 月龄 {_floor4 + 1} 次奶：报「喂奶次数正常」", '喂奶次数正常' in _t4ok, _t4ok)

_i4x = [(i['type'], i['title']) for i in _ai.analyze_feeding(
    _b4m, _feeds_n(_floor4 - 1), [_diaper_h('wet', h) for h in (20, 12, 4)])]
check("4 月龄 次数偏低 + 湿尿布 3 片（<6）：升级为「摄入可能不足：建议尽快咨询儿科」"
      "（旧实现 1~5 月龄完全没有尿布维度）",
      ('warning', '摄入可能不足：建议尽快咨询儿科') in _i4x, _i4x)

_i4w = [(i['type'], i['title'], i['content']) for i in _ai.analyze_feeding(
    _b4m, _feeds_n(_floor4 + 1), [_diaper_h('wet', h) for h in (20, 12, 4)])]
check("4 月龄 次数正常 + 湿尿布 3 片：仍单独报「湿尿布偏少」（尿量比次数客观）",
      any(t == 'warning' and n == '湿尿布偏少' for t, n, _ in _i4w), [(t, n) for t, n, _ in _i4w])
check("4 月龄湿尿布文案用「出生 6 天后直到开始加辅食，每天 6 片以上」",
      any('直到开始加辅食' in c for _, n, c in _i4w if n == '湿尿布偏少'),
      [c[:60] for _, n, c in _i4w if n == '湿尿布偏少'])

_b6m = {'birthday': _birthday_months_ago(6), 'name': '测试'}
_t6m = [i['title'] for i in _ai.analyze_feeding(
    _b6m, _feeds_n(_floor4 + 1), [_diaper_h('wet', h) for h in (20, 12, 4)])]
check("6 月龄起（已加辅食）：不再按「≥6 片湿尿布」判 —— 边界不漏也不越界",
      '湿尿布偏少' not in _t6m, _t6m)

_t4h = [(i['type'], i['title']) for i in _ai.analyze_feeding(_b4m, _feeds_n(14))]
check("4 月龄 14 次/24h：不判偏多、也不出「次数较多」中性说明（上界永不报警）",
      not any('偏多' in n or '较多' in n for _, n in _t4h)
      and not any(t == 'warning' for t, _ in _t4h), _t4h)

# 出生体重档案字段：profile 优先于生长记录，且能在「没记生日当天体重」时下结论
_b12p = {'birthday': _bd_days(12), 'birth_weight': 3.2, 'name': '测试'}
_wp = _ai.newborn_weight_flags(_b12p, [{'record_date': _bd_days(0), 'weight': 3.1}])
check("档案出生体重 3.2kg + 第 12 天 3.1kg：判「未回出生体重」，来源标 profile",
      _wp['not_regained'] is True and _wp['birth_source'] == 'profile'
      and abs((_wp['birth_weight'] or 0) - 3.2) < 1e-9, _wp)
_wp2 = _ai.newborn_weight_flags(_b12p, [{'record_date': _bd_days(2), 'weight': 3.15}])
check("档案出生体重 + 只有第 5 天记录（没有生日当天）：仍判「未回出生体重」"
      "（旧实现此场景一条都出不来）",
      _wp2['not_regained'] is True, _wp2)
_wp3 = _ai.newborn_weight_flags({'birthday': _bd_days(120), 'birth_weight': 3.2,
                                 'name': '测试'},
                                [{'record_date': _bd_days(1), 'weight': 3.0}])
check("出生 120 天仍低于出生体重：不按新生儿口径报（交给两点速度/百分位带）",
      _wp3['not_regained'] is False and _wp3['slow_gain'] is False, _wp3)
_wp4 = _ai.newborn_weight_flags({'birthday': _bd_days(12), 'birth_weight': 3.2,
                                 'name': '测试'},
                                [{'record_date': _bd_days(12), 'weight': 3.6}])
check("档案出生体重 3.2kg + 第 12 天 3.6kg（33g/天）：不出体重结论",
      _wp4['not_regained'] is False and _wp4['slow_gain'] is False, _wp4)

# 库与接口：babies.birth_weight 真实存在、可写可读、有范围校验
_conn3 = sqlite3.connect(TMP_DB)
_cols = [r[1] for r in _conn3.execute("PRAGMA table_info(babies)").fetchall()]
_conn3.close()
check("库结构：babies 表已有 birth_weight 列（新库 DDL + 老库 _ensure_column 双路径）",
      'birth_weight' in _cols, _cols)
_srv = open(os.path.join(BACKEND, "server.py"), encoding="utf-8").read()
check("源码：server.py 的 babies DDL 与迁移都带 birth_weight",
      'birth_weight REAL DEFAULT NULL' in _srv
      and "_ensure_column('babies', 'birth_weight REAL DEFAULT NULL')" in _srv)
_put = client.put("/api/babies/1", json={"birth_weight": 3.4}).get_json() or {}
check("PUT /api/babies/1 写入 birth_weight=3.4 成功",
      _put.get("success") is True
      and abs((((_put.get("data") or {}).get("birth_weight")) or 0) - 3.4) < 1e-9, _put)
_bad1 = client.put("/api/babies/1", json={"birth_weight": 0.1}).get_json() or {}
_bad2 = client.put("/api/babies/1", json={"birth_weight": 9}).get_json() or {}
_bad3 = client.put("/api/babies/1", json={"birth_weight": "abc"}).get_json() or {}
check("范围校验：0.1kg / 9kg / 非数字 都被拒（0.4~8.0 之间才收）",
      _bad1.get("success") is False and _bad2.get("success") is False
      and _bad3.get("success") is False,
      (_bad1.get("message"), _bad2.get("message"), _bad3.get("message")))
_clr = client.put("/api/babies/1", json={"birth_weight": None}).get_json() or {}
check("传 null 可清除出生体重（回到未填状态，不影响老数据）",
      _clr.get("success") is True
      and (_clr.get("data") or {}).get("birth_weight") is None, _clr)

_js50 = open(os.path.join(BACKEND, "..", "frontend", "js", "app.js"), encoding="utf-8").read()
_html50 = open(os.path.join(BACKEND, "..", "frontend", "index.html"), encoding="utf-8").read()
check("前端：宝宝表单有出生体重输入框（id=babyBirthWeight）",
      'id="babyBirthWeight"' in _html50)
check("前端：提交带上 birth_weight，编辑时回填",
      'birth_weight: birthWeight' in _js50 and "bw.value = (baby.birth_weight" in _js50)

print("\n=== B32. 尿布问答按月龄给湿尿布参照：24h 口径 + CDC 日龄阈值 + 红旗 ===")
# 依据：CDC 尿布日龄表（第 1 天 ≥1、第 2 天 ≥2、第 3 天 ≥3、第 4 天起 ≥6 片湿尿布/天），
# 适用到开始加辅食（6 月龄）；口径必须与 analyze_intake 同源（wet_diaper_floor /
# _window_counts），不允许问答里另写一套阈值。


class _FakeDiaperDB:
    def __init__(self, rows):
        self._rows = rows

    def execute(self, *a, **k):
        return self

    def fetchall(self):
        return self._rows


def _drow(dtype, hours_ago):
    t = (dt.datetime.now() - dt.timedelta(hours=hours_ago)).strftime('%Y-%m-%d %H:%M:%S')
    return {'diaper_type': dtype, 'change_time': t, 'skin_condition': None}


def _ask_diaper(rows, dol, q='宝宝尿量够不够'):
    """dol = 出生第 N 天（出生当天=1），内部换算成生日偏移 N-1 天。"""
    return _ai._answer_diaper(q, _FakeDiaperDB(rows), 1,
                              {'birthday': _bd_days(dol - 1), 'age_months': 0})


_a3ok = _ask_diaper([_drow('wet', h) for h in (20, 17, 14, 11, 8, 5, 2)] + [_drow('dirty', 9)], 3)
check("第 3 天 24h 内 7 片：给 24 小时口径 + 该日龄阈值（≥3 片）+ CDC 出处",
      '最近 24 小时湿尿布 7 片' in _a3ok and '≥3 片' in _a3ok and 'CDC 尿布日龄表' in _a3ok,
      [ln for ln in _a3ok.split('\n') if '湿尿布' in ln])

_a3low = _ask_diaper([_drow('wet', 20), _drow('wet', 6), _drow('dirty', 9)], 3)
check("第 3 天 24h 内 2 片：判「低于」该日龄阈值 ≥3 片",
      '低于该日龄每天≥3 片的参考' in _a3low, [ln for ln in _a3low.split('\n') if '湿尿布' in ln])
check("偏少时给脱水红旗（精神差 / 口唇干 / 前囟凹陷 / 6 小时无尿 → 就医），不只是数字",
      all(k in _a3low for k in ('精神是否差', '口唇', '前囟', '6 小时以上无小便', '尽快就医')),
      [ln for ln in _a3low.split('\n') if '就医' in ln][:2])

_a2ok = _ask_diaper([_drow('wet', 20), _drow('wet', 6)], 2)
check("第 2 天 2 片：按该日龄阈值 ≥2 判达标（不是一律 6 片）",
      '达到每天≥2 片的参考' in _a2ok and '低于' not in _a2ok, _a2ok[-200:])

_a4low = _ask_diaper([_drow('wet', h) for h in (20, 12, 4, 2, 1)], 4)
check("第 4 天 5 片：阈值已升到 ≥6，判偏低（第 4 天是分界点）",
      '低于该日龄每天≥6 片的参考' in _a4low, [ln for ln in _a4low.split('\n') if '湿尿布' in ln])

_a8m = _ask_diaper([_drow('wet', h) for h in (20, 12, 4)], 240)
check("8 月龄（已加辅食）：不再套「≥6 片」硬阈值，也不出 24 小时湿尿布判定",
      '24 小时湿尿布' not in _a8m and '低于该日龄' not in _a8m, _a8m[-160:])

_amiss = _ask_diaper([_drow('dirty', 20), _drow('dirty', 6)], 3)
check("只记大便不记小便：写明「无法判断尿量」，不判偏低（不把「没记」当「尿少」）",
      '无法判断尿量' in _amiss and '低于该日龄' not in _amiss,
      [ln for ln in _amiss.split('\n') if '小便' in ln])

_arash = _ai._answer_diaper('红屁股怎么护理', _FakeDiaperDB([_drow('wet', 3)]), 1,
                            {'birthday': _bd_days(20), 'age_months': 0})
check("红屁股分支仍在（护理五步 + 破皮/渗液就医指征），没被新逻辑挤掉",
      '氧化锌' in _arash and '晾屁股' in _arash and '破皮' in _arash, _arash[-200:])

_src51 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"),
              encoding="utf-8").read()
check("源码：问答复用 wet_diaper_floor 且只用到 6 月龄前（与 analyze_intake 同源，不另写阈值）",
      "wet_diaper_floor(age_days) if (age_days is not None and age_days < 180) else None" in _src51
      and "_window_counts(wet_rows, 'change_time')" in _src51)

print("\n=== B33. 日龄口径统一为「出生第 N 天」（出生当天=1）===")
# 依据：CDC《How to tell if your baby is getting enough》尿布日龄表、AAP
# 《How Often and How Much Should Your Baby Eat?》均按 day of life 从 1 数；
# 而 growth_utils.calc_age_days() 是日期差（当天=0）。第五十二轮之前两者混用：
# 出生第 2 天按「第 1 天 ≥1 片」判、第 4 天按「第 3 天 ≥3 片」判（CDC 第 4 天起 ≥6），
# 回生窗口晚一天，文案还出现「出生第 0 天」。
_src52 = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "ai_engine.py"),
              encoding="utf-8").read()
check("源码：day_of_life() 是唯一天数换算（经过天数 +1）",
      "def day_of_life(age_days):" in _src52
      and "return d + 1" in _src52, "missing")
check("源码：奶量锚点与尿布日龄表都按出生第 N 天键控",
      "NEWBORN_DAILY_ML = ((1, 60), (2, 240), (4, 420), (8, 600), (15, 700), (29, 800))" in _src52
      and "WET_DIAPER_FLOOR = ((1, 1), (2, 2), (3, 3), (4, 6))" in _src52, "missing")
check("换算：经过 0/1/3/30 天 = 出生第 1/2/4/31 天；None 与负数 → None",
      [_ai.day_of_life(d) for d in (0, 1, 3, 30)] == [1, 2, 4, 31]
      and _ai.day_of_life(None) is None and _ai.day_of_life(-1) is None,
      [_ai.day_of_life(d) for d in (0, 1, 3, 30)])
check("源码：文案不再把经过天数当日龄直出（出生第 {age_days}/{_nb_days} 已清零）",
      "出生第 {age_days}" not in _src52 and "出生第 {_nb_days}" not in _src52
      and '出生第 {w["age_at_latest"]}' not in _src52, "still leaking")

_feeds6 = [_feed_h('bottle', 60, h) for h in (20, 16, 12, 8, 4, 1)]
_t2d = [(i['type'], i['title'], i['content']) for i in _ai.analyze_feeding(
    {'birthday': _bd_days(1), 'name': '测试'}, _feeds6, [_diaper_h('wet', 20)])]
check("出生第 2 天只有 1 片湿尿布：按 ≥2 判「湿尿布偏少」（旧实现按 ≥1 放过一天）",
      any(t == 'warning' and n == '湿尿布偏少' for t, n, _ in _t2d),
      [(t, n) for t, n, _ in _t2d])
check("同一文案写「出生第 2 天」「≥2 片」（日龄与阈值同源）",
      any('出生第 2 天' in c and '≥2 片' in c for t, n, c in _t2d if n == '湿尿布偏少'),
      [c[:70] for t, n, c in _t2d if n == '湿尿布偏少'])
check("出生第 4 天 3 片湿尿布：按 ≥6 判偏低（旧实现按 ≥3 判达标 —— 分界点错一天）",
      any(n == '湿尿布偏少' and '≥6 片' in c for t, n, c in
          [(i['type'], i['title'], i['content']) for i in _ai.analyze_feeding(
              {'birthday': _bd_days(3), 'name': '测试'}, _feeds6,
              [_diaper_h('wet', h) for h in (20, 12, 4)])]),
      [i['content'][:60] for i in _ai.analyze_feeding(
          {'birthday': _bd_days(3), 'name': '测试'}, _feeds6,
          [_diaper_h('wet', h) for h in (20, 12, 4)])])
check("出生第 1 天 1 片湿尿布：按 ≥1 达标，不出「湿尿布偏少」（下界不误报）",
      '湿尿布偏少' not in [i['title'] for i in _ai.analyze_feeding(
          {'birthday': _bd_days(0), 'name': '测试'},
          [_feed_h('bottle', 15, h) for h in (20, 18, 16, 14, 12, 10, 8, 6, 4, 2)],
          [_diaper_h('wet', 3)])])

_w9 = _ai.newborn_weight_flags({'birthday': _bd_days(9), 'birth_weight': 3.2},
                               [{'record_date': _bd_days(0), 'weight': 3.1}])
_w8 = _ai.newborn_weight_flags({'birthday': _bd_days(8), 'birth_weight': 3.2},
                               [{'record_date': _bd_days(0), 'weight': 3.1}])
check("回生窗口从出生第 10 天起算：经过 9 天（=第 10 天）→ 判「未回出生体重」",
      _w9['not_regained'] is True and _w9['day_at_latest'] == 10,
      (_w9['not_regained'], _w9['day_at_latest']))
check("经过 8 天（=第 9 天）：生理性下降窗口内，不判",
      _w8['not_regained'] is False and _w8['day_at_latest'] == 9,
      (_w8['not_regained'], _w8['day_at_latest']))

_a3d = _ask_diaper([_drow('wet', h) for h in (20, 12, 4)], 3)
check("问答：出生第 3 天写「出生第 3 天档」，全文不出现「出生第 0 天」",
      '出生第 3 天档' in _a3d and '出生第 0 天' not in _a3d,
      [ln for ln in _a3d.split('\n') if '湿尿布' in ln])
_f0d = _ai._answer_feeding("奶量够吗", None, None,
                           {"age_months": 0, "birthday": _bd_days(0)})
check("出生当天回答写「出生第 1 天」（旧文案是「出生第 0 天」）",
      '出生第 1 天' in _f0d and '出生第 0 天' not in _f0d, _f0d.split('\n')[0])

_corr = client.get("/api/babies/1/record-growth-correlation").get_json() or {}
_cd = _corr.get("data") or {}
check("关联统计接口成功", _corr.get("success") is True, _corr)
check("返回 age_months（分龄判定的前提）", _cd.get("age_months") is not None, _cd.get("age_months"))
_s30 = _cd.get("sleep_30d") or {}
check("睡眠判定带区间出处（WHO 2019 / AASM 2016）",
      bool(_s30.get("reference")) and ("WHO" in (_s30.get("reference") or "")
                                       or "AASM" in (_s30.get("reference") or "")),
      _s30.get("reference"))
check("睡眠日均分母是「有记录的天数」（不是固定 30 天）",
      _s30.get("daily_hours") is None
      or abs((_s30.get("daily_hours") or 0)
             - (_s30.get("total_hours") or 0) / max(_s30.get("active_days") or 1, 1)) < 0.11,
      (_s30.get("daily_hours"), _s30.get("total_hours"), _s30.get("active_days")))
_f30 = _cd.get("feeding_30d") or {}
if (_f30.get("milk_days") or 0) == 0:
    check("无喝奶记录 → 不给奶量结论（reference/assessment 均为空，不硬判偏低）",
          _f30.get("reference") is None and _f30.get("assessment") is None, _f30)
else:
    check("喂养判定给分龄参考文案（不再是固定 600/400）",
          bool(_f30.get("reference")), _f30.get("reference"))
check("奶量日均分母字段 milk_days 存在", "milk_days" in _f30, list(_f30))
_gt = _cd.get("growth_trend") or {}
_wa = _gt.get("weight_assessment")
check("体重增速带分龄结论 weight_assessment", _wa is not None, _wa)
check("weight_assessment 取值合法（正常/偏慢/偏快/跨度不足/月龄未知）",
      _wa in ("正常", "偏慢", "偏快") or "跨度" in str(_wa) or "月龄未知" in str(_wa), _wa)
check("体重速度标了 basis.reliable（与 /growth-velocity 同口径）",
      isinstance((_gt.get("weight_basis") or {}).get("reliable"), bool)
      or _gt.get("weight_basis") is None, _gt.get("weight_basis"))

_js = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "..", "frontend", "js", "app.js"), encoding="utf-8").read()
check("app.js 不再有 weight_velocity >= 15 的写死阈值", "trend.weight_velocity >= 15" not in _js)
check("app.js 不再有 total_hours / 30 >= 14 的写死阈值", "sleep.total_hours / 30 >= 14" not in _js)
check("app.js 不再有 dailyAvg >= 600 的写死阈值", "dailyAvg >= 600" not in _js)
check("app.js 三处都改成读后端分龄结论",
      "trend.weight_assessment" in _js and "sleep.assessment" in _js and "feeding.assessment" in _js)

print("\n=== B24. 生长速度端点：分指标取点 + 分龄带 + 14 天跨度门槛（旧版末两条相减 + 写死阈值）===")
_vb = gu.velocity_band
check("0 月龄体重带 26-35 g/天（WHO 0-3 月龄档；第四十九轮下界 20→26）",
      (_vb("weight", 0) or {}).get("low") == 26 and _vb("weight", 0)["high"] == 35,
      _vb("weight", 0))
check("24 月龄体重带 3-9 g/天（旧代码此档完全不判）",
      (_vb("weight", 24) or {}).get("low") == 3 and _vb("weight", 24)["high"] == 9,
      _vb("weight", 24))
check("0 月龄身高带 0.07-0.13 cm/天（≈2.1-3.9 cm/月）",
      (_vb("height", 0) or {}).get("low") == 0.07 and _vb("height", 0)["high"] == 0.13,
      _vb("height", 0))
check("月龄未知 → 不给带（不得硬判）",
      _vb("weight", None) is None and _vb("height", None) is None)
check("未知指标 → None", _vb("length", 12) is None, _vb("length", 12))
check("带同时给每月换算值（文案与判定同源；26g/天 ≈ 780g/月）",
      _vb("weight", 0)["low_per_month"] == 780 and _vb("weight", 0)["high_per_month"] == 1050,
      _vb("weight", 0))

_p3 = gu.velocity_from_points([(TODAY - dt.timedelta(days=3), 4.20), (TODAY, 4.25)])
check("3 天两点 → reliable=False（旧实现照样算 375g/月并报「偏慢」）",
      bool(_p3) and _p3["reliable"] is False, _p3)
_p60 = gu.velocity_from_points([(TODAY - dt.timedelta(days=60), 4.20),
                                (TODAY - dt.timedelta(days=30), 4.30),
                                (TODAY, 4.40)])
check("60 天跨度 → reliable=True", bool(_p60) and _p60["reliable"] is True, _p60)

# baby 2 造 3 条跨 60 天的体检（age_months 写 24-26，模拟 2 岁档）
_conn2 = sqlite3.connect(TMP_DB)
for _d, _h, _w, _am in ((90, 80.0, 11.0, 24), (60, 80.6, 11.35, 25), (30, 81.2, 11.7, 26)):
    _conn2.execute(
        "INSERT INTO health_records (baby_id, record_date, record_type, title, height, weight, age_months)"
        " VALUES (2, ?, 'routine', '常规体检', ?, ?, ?)",
        ((TODAY - dt.timedelta(days=_d)).strftime("%Y-%m-%d"), _h, _w, _am),
    )
_conn2.commit()
_conn2.close()

_rv = client.get("/api/health/growth/velocity/2").get_json() or {}
check("端点成功且不是「需要至少2条」(身高体重分别取点)", _rv.get("success") is True
      and _rv.get("velocity") is not None, _rv.get("message"))
check("n_points 显示身高/体重各 3 点",
      ((_rv.get("velocity") or {}).get("n_points") or {}).get("weight") == 3
      and ((_rv.get("velocity") or {}).get("n_points") or {}).get("height") == 3,
      (_rv.get("velocity") or {}).get("n_points"))
check("月龄取自记录（24-26）", _rv.get("age_months") in (24, 25, 26), _rv.get("age_months"))
check("身高判定 正常（0.02cm/天 落在 24 月龄带 0.014-0.035）",
      _rv.get("height_assessment") == "正常", _rv.get("height_assessment"))
check("体重判定 偏快（11.7g/天 > 9；旧代码 24 月龄直接不判、静默放过）",
      _rv.get("weight_assessment") == "偏快", _rv.get("weight_assessment"))
check("参考带来自 growth_utils（3-9 g/天），不是写死文案",
      ((_rv.get("reference") or {}).get("weight") or {}).get("low") == 3,
      _rv.get("reference"))
check("偏快给出 warning 且写明「高于同期正常带」",
      any(a.get("type") == "warning" and "高于同期正常带" in (a.get("message") or "")
          for a in (_rv.get("alerts") or [])), _rv.get("alerts"))
check("basis 标了 reliable 与 min_span_days=14",
      ((_rv.get("basis") or {}).get("weight") or {}).get("reliable") is True
      and (_rv.get("basis") or {}).get("min_span_days") == 14, _rv.get("basis"))
check("旧兼容字段仍是每月口径且不为 null",
      _rv["velocity"].get("height_cm_per_month") is not None
      and _rv["velocity"].get("weight_g_per_month") is not None, _rv.get("velocity"))

_hr = open(os.path.join(BACKEND, "blueprints", "health_records.py"), encoding="utf-8").read()
for _pat in ("height_velocity < 2", "height_velocity < 1", "weight_velocity < 400",
             "weight_velocity > 1500", "height_velocity > 5", "0-3月龄身高增长偏慢"):
    check("旧写死阈值已移除：" + _pat, _pat not in _hr)
check("端点走 velocity_from_points + velocity_band 同源判定",
      "velocity_from_points" in _hr and "velocity_band" in _hr)

print("\n=== B80. 1–11 月龄奶量参考单一真值源 + 记录不完整/弹窗无障碍 ===")
# 旧实现两套口径：首页 _infant_milk_range vs AI/成长页「每次量×次数」。
# 10–11 月龄 AI 目标 600 低于首页参考下限 650；6m/7m/8m 也不一致。
# 现统一到 ai_engine.INFANT_MILK_BANDS / milk_band_for_age。
_inf_covered = []
for _b in _ai.INFANT_MILK_BANDS:
    _lo_m, _hi_m, _tgt, _low, _high, _lbl, _ref, _src = _b
    _inf_covered.extend(range(_lo_m, _hi_m + 1))
    check(f"1–11 月龄档 {_lbl}：target 为区间中值且 low<=target<=high",
          _low <= _tgt <= _high and abs(_tgt - (_low + _high) / 2) <= 1,
          _b)
check("INFANT_MILK_BANDS 恰好连续覆盖 1–11 月龄、无重叠无空洞",
      sorted(_inf_covered) == list(range(1, 12)), sorted(_inf_covered))
check("6 月龄 800–1000 / 8 月龄 700–800 / 10–11 月龄 650–750 与 2024 评估指南及衔接一致",
      (_ai.infant_milk_band(6) or {}).get('low') == 800
      and (_ai.infant_milk_band(6) or {}).get('high') == 1000
      and (_ai.infant_milk_band(8) or {}).get('low') == 700
      and (_ai.infant_milk_band(8) or {}).get('high') == 800
      and (_ai.infant_milk_band(10) or {}).get('low') == 650
      and (_ai.infant_milk_band(11) or {}).get('high') == 750,
      (_ai.infant_milk_band(6), _ai.infant_milk_band(8), _ai.infant_milk_band(11)))
check("milk_band_for_age 覆盖 1–11 月龄与 ≥12 月龄；0 月龄/None 返回 None",
      all(_ai.milk_band_for_age(m) for m in range(1, 13))
      and (_ai.milk_band_for_age(11) or {}).get('label') == '10–11 月龄'
      and (_ai.milk_band_for_age(12) or {}).get('label') == '12–17 月龄'
      and _ai.milk_band_for_age(0) is None and _ai.milk_band_for_age(None) is None,
      (_ai.milk_band_for_age(11), _ai.milk_band_for_age(12)))
for _m in range(1, 12):
    _band_m = _ai.infant_milk_band(_m)
    _card_m = _estimate_milk_target({'birthday': _birthday_months_ago(_m),
                                     'custom_milk_target': None}, None) or {}
    check(f"{_m} 月龄首页奶量卡与 INFANT_MILK_BANDS 同源（target/上下限/detail）",
          _card_m.get('target_ml') == _band_m['target']
          and _card_m.get('min_ml') == _band_m['low']
          and _card_m.get('max_ml') == _band_m['high']
          and _band_m['label'] in (_card_m.get('detail') or '')
          and _band_m['ref_text'] in (_card_m.get('detail') or ''),
          (_card_m, _band_m))

_baby10 = {'birthday': _birthday_months_ago(10), 'name': '测试'}
_t10_600 = [i['title'] for i in _ai.analyze_feeding(
    _baby10, [_feed_rec('bottle', 200) for _ in range(3)])]
check("10 月龄 600ml/日 → 低于 650–750 参考，报「奶量低于参考」",
      '奶量低于参考' in _t10_600, _t10_600)
_t10_750 = [i['title'] for i in _ai.analyze_feeding(
    _baby10, [_feed_rec('bottle', 250) for _ in range(3)])]
check("10 月龄 750ml 落在区间上界（含）→ 不报低于/高于参考",
      '奶量低于参考' not in _t10_750 and '奶量高于参考' not in _t10_750, _t10_750)
_t10_1040 = [i['title'] for i in _ai.analyze_feeding(
    _baby10, [_feed_rec('bottle', 260) for _ in range(4)])]
check("10 月龄 1040ml/日 → 高于上限 750，报「奶量高于参考」",
      '奶量高于参考' in _t10_1040, _t10_1040)
_baby6 = {'birthday': _birthday_months_ago(6), 'name': '测试'}
_t6_800 = [i['title'] for i in _ai.analyze_feeding(
    _baby6, [_feed_rec('bottle', 200) for _ in range(4)])]
check("6 月龄 800ml/日（旧目标）落在 800–1000 下界（含）→ 不报低于参考",
      '奶量低于参考' not in _t6_800, _t6_800)

_baby8 = {'birthday': _birthday_months_ago(8), 'name': '测试'}
_baby12d = {'birthday': _bd_days(12), 'name': '测试'}
_t_nb_unm = [i['title'] for i in _ai.analyze_feeding(_baby12d, [_feed_rec('breast', None)])]
check("出生 12 天纯亲喂未记量：给「未记量亲喂，暂不按毫升评估」，不误报奶量低于参考",
      '未记量亲喂，暂不按毫升评估' in _t_nb_unm and '奶量低于参考' not in _t_nb_unm,
      _t_nb_unm)
_b20w = _estimate_milk_target({'birthday': _bd_days(20), 'custom_milk_target': None},
                              {'weight': 4.0}) or {}
check("出生首月有体重时按日龄×体重估算，detail 明确标「应用内估算」",
      '4kg ×' in (_b20w.get('detail') or '') and '应用内估算' in (_b20w.get('detail') or ''),
      _b20w)
_t8_unm = _ai.analyze_feeding(_baby8, [_feed_rec('bottle', 100), _feed_rec('breast', None)])
_t8_unm_titles = [i['title'] for i in _t8_unm]
check("8 月龄 100ml + 1 次未记量亲喂：标「记录不完整」，不直接判「奶量低于参考」",
      '奶量记录不完整' in _t8_unm_titles and '奶量低于参考' not in _t8_unm_titles,
      _t8_unm_titles)
check("记录不完整文案写明未记量次数与实际可能更高",
      any('1 次' in (i.get('content') or '') and '可能高于' in (i.get('content') or '')
          for i in _t8_unm), _t8_unm)
_src_ai80 = open(os.path.join(BACKEND, 'ai_engine.py'), encoding='utf-8').read()
check("单次奶量『偏少』警告分支已移除（不再给单次量硬指标）",
      "'title': '单次奶量偏少'" not in _src_ai80 and 'suggested_amount * 0.7' not in _src_ai80)
_src_grow80 = open(os.path.join(BACKEND, 'blueprints', 'growth.py'), encoding='utf-8').read()
_src_ana80 = open(os.path.join(BACKEND, 'blueprints', 'analytics.py'), encoding='utf-8').read()
check("成长关联统计改用 milk_band_for_age（1–11 月龄不再用旧 target×0.7/1.3）",
      "_band = milk_band_for_age(int(age_months))" in _src_grow80
      and "_band = milk_band(int(age_months))" not in _src_grow80
      and "出生首月参考约" in _src_grow80)
check("成长关联统计：平均每次只算已记 ml，并输出 unmeasured_count 与「记录不完整」",
      "COALESCE(amount, 0) > 0" in _src_grow80
      and "as unmeasured_count" in _src_grow80
      and "_unmeasured_30d > 0" in _src_grow80
      and "'记录不完整'" in _src_grow80)
check("首页奶量估算不再按 FEEDING_GUIDELINES 的每次量×次数另算 target",
      'per_feed * times' not in _src_ana80 and 'per_feed, times' not in _src_ana80)
check("10 月龄辅食建议的奶量改为 650–750ml，不再写「600ml 左右」",
      '650–750ml' in _ai.SOLID_FOOD_GUIDE[10]['tips']
      and '600ml 左右' not in _ai.SOLID_FOOD_GUIDE[10]['tips'],
      _ai.SOLID_FOOD_GUIDE[10]['tips'])

# 首页 payload：未记量亲喂 → partial；同数据无未记量 → below
_pay8_below = _milk_target_payload(
    None, _baby8, None, {'total': 300, 'count': 3, 'unmeasured_count': 0}) or {}
_pay8_part = _milk_target_payload(
    None, _baby8, None, {'total': 300, 'count': 4, 'unmeasured_count': 1}) or {}
_pay8_zero = _milk_target_payload(
    None, _baby8, None, {'total': 0, 'count': 1, 'unmeasured_count': 1}) or {}
check("首页 payload 无未记量时 300ml 仍判 below（判据非空转）",
      _pay8_below.get('status') == 'below' and _pay8_below.get('unmeasured_count') == 0,
      _pay8_below.get('status'))
check("首页 payload 有 1 次未记量亲喂且已记 300ml → status=partial，note 写明 1 次",
      _pay8_part.get('status') == 'partial' and _pay8_part.get('unmeasured_count') == 1
      and '1 次' in (_pay8_part.get('note') or '')
      and '可能更高' in (_pay8_part.get('note') or ''), _pay8_part)
check("首页 payload 只有 1 次未记量亲喂、0ml → partial（不是「待记录」）",
      _pay8_zero.get('status') == 'partial', _pay8_zero.get('status'))
_t8_in_unm = _ai.analyze_feeding(
    _baby8, [_feed_rec('bottle', 250) for _ in range(3)] + [_feed_rec('breast', None)])
_t8_in_titles = [i['title'] for i in _t8_in_unm]
check("8 月龄已记 750ml（区间内）+ 1 次未记量亲喂：仍标「记录不完整」，不判区间内",
      '奶量记录不完整' in _t8_in_titles and '奶量低于参考' not in _t8_in_titles
      and '奶量高于参考' not in _t8_in_titles
      and any('不能仅凭已记 ml' in (i.get('content') or '') for i in _t8_in_unm),
      _t8_in_unm)
_t8_pure = _ai.analyze_feeding(_baby8, [_feed_rec('breast', None)])
_t8_pure_titles = [i['title'] for i in _t8_pure]
check("8 月龄纯亲喂未记量：给出「暂不按毫升评估」，不硬判低于参考",
      '未记量亲喂，暂不按毫升评估' in _t8_pure_titles
      and '奶量低于参考' not in _t8_pure_titles, _t8_pure_titles)
# 查询喂养记录：只按有 ml 的记录求平均，未记量亲喂单独说明（不再 0 当分母）
_conn80 = sqlite3.connect(TMP_DB)
_conn80.row_factory = sqlite3.Row
_conn80.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (80, '混合宝宝', ?, 'girl')",
                (_birthday_months_ago(8),))
for _dt80, _ft80, _am80 in ((0, 'bottle', 120), (0, 'breast', None), (0, 'breast', None),
                             (1, 'bottle', 120)):
    _ts80 = (dt.datetime.now() - dt.timedelta(days=_dt80)).strftime('%Y-%m-%d 09:00:00')
    _conn80.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                    " VALUES (80, ?, ?, ?)", (_ts80, _ft80, _am80))
_conn80.commit()
_ans_q80 = _ai._answer_query_feeding(_conn80, 80, {'name': '混合宝宝'}) or ''
_conn80.close()
check("查询喂养记录：2 次记 ml 合计 240ml、已记量次均 120ml（不再按 4 条算出 60ml）",
      "有 2 次记了毫升数" in _ans_q80 and "合计约 240ml" in _ans_q80
      and "平均每次（已记量）约 120ml" in _ans_q80 and "60ml" not in _ans_q80,
      _ans_q80[:260])
check("查询喂养记录：另说明 2 次未记量亲喂、实际可能更高",
      "另有 2 次奶类/亲喂未记量" in _ans_q80 and "实际摄入可能更高" in _ans_q80,
      _ans_q80[:260])
_pay8_in = _milk_target_payload(
    None, _baby8, None, {'total': 750, 'count': 4, 'unmeasured_count': 1}) or {}
check("首页 payload 已记 750ml 在区间内但仍有 1 次未记量 → partial（不轻易断言参考范围内）",
      _pay8_in.get('status') == 'partial', _pay8_in.get('status'))
check("计算口径说明补充「未记量 → 记录不完整，不直接判低于参考」",
      '记录不完整' in MILK_REFERENCE_METHOD_NOTE
      and '不直接判低于参考' in MILK_REFERENCE_METHOD_NOTE, MILK_REFERENCE_METHOD_NOTE)

_src_idx80 = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'index.html'),
                  encoding='utf-8').read()
_src_app80 = open(os.path.join(os.path.dirname(BACKEND), 'frontend', 'js', 'app.js'),
                  encoding='utf-8').read()
check("首页奶量两弹窗补齐 role=dialog / aria-modal / aria-labelledby / aria-hidden",
      _src_idx80.count('role="dialog"') >= 2
      and 'id="milkInfoTitle"' in _src_idx80 and 'id="milkTargetTitle"' in _src_idx80
      and _src_idx80.count('aria-modal="true"') >= 2
      and 'id="milkInfoModal" aria-hidden="true"' in _src_idx80
      and 'id="milkTargetModal" aria-hidden="true"' in _src_idx80)
check("弹窗支持 Esc 关闭 + 焦点恢复 + 关闭后 aria-hidden 复位",
      "e.key !== 'Escape'" in _src_app80 and '_milkModalRestoreFocus' in _src_app80
      and "setAttribute('aria-hidden', on ? 'false' : 'true')" in _src_app80)
check("奶量弹窗补齐 Tab 焦点循环（不逃到背景页面）",
      "if (e.key === 'Tab')" in _src_app80 and "focus({ preventScroll: true })" in _src_app80
      and "e.shiftKey && (active === first" in _src_app80)
check("保存/恢复按钮有防重复提交（disabled 门闩）",
      'if (saveBtn.disabled) return;' in _src_app80
      and 'if (clearBtn.disabled) return;' in _src_app80
      and '_setMilkTargetBusy(true)' in _src_app80)
check("非自定义目标时隐藏「恢复自动估算」按钮",
      "clearBtn.style.display = cur && cur.method === 'custom' ? '' : 'none'" in _src_app80)
check("前端新增 partial「记录不完整」徽标与 is-partial 样式类",
      "partial: '记录不完整'" in _src_app80
      and "card.classList.toggle('is-partial', status === 'partial')" in _src_app80)
check("成长关联前端：有未记量时标「平均每次（已记量）」并说明记录不完整",
      "平均每次（已记量）" in _src_app80
      and "奶量记录不完整，暂不判断" in _src_app80)

print("\n" + "=" * 46)
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 46)

try:
    os.remove(TMP_DB)
except OSError:
    pass

sys.exit(1 if _failed else 0)
