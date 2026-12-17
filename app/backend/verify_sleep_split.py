#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""睡眠日归属（wake-day）门禁：整觉归醒来日，不按午夜 0 点切。

背景：用户核实过「23 点睡到第二天 3 点，4 个小时都计入了前一天」——
  旧口径 date(start_time) 把整觉挂在入睡日，与专业睡眠日记（WS/T 579、
  Galland 2012、BISQ）相反。本门禁卡死 wake-day：
    睡眠日 = date(COALESCE(end_time, start_time))

正向：
  A. 昨夜 23:00→今 03:00 的 240 分钟挂在「今天」，不挂昨天
  B. 今日汇总 / 仪表盘 / 睡眠分析 / sleep/stats 一致
  C. 昨夜长觉 LSP = 240（longest_night_minutes）
  D. 小憩照旧按醒来日；今日合计 = 昨夜 + 小憩
  E. 周期报告逐日趋势：睡眠日柱子落在醒来日

负向：
  F. 把 SLEEP_DAY_EXPR 换成 date(start_time)（退回旧口径）后 A 必须转红
  G. 源码里睡眠聚合不许再出现 date(start_time) / substr(start_time,1,10) 归日
  H. 无记录时 stats 的 avg 不许编非 0「日均」

跑法（venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe verify_sleep_split.py
"""
from __future__ import annotations

import datetime
import os
import re
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_sleep_split_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir
os.environ["BABYCARE_LOG_DIR"] = tmpdir
os.environ["BABYCARE_DEV_AUTH"] = "1"

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()

from utils import get_db  # noqa: E402
import sleep_utils  # noqa: E402

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


today = datetime.date.today()
yesterday = today - datetime.timedelta(days=1)
Y, T = yesterday.isoformat(), today.isoformat()

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("分割测试", str(today - datetime.timedelta(days=300)), "boy"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]

    def nap(day, start_h, end_h, minutes, is_nap=1):
        db.execute(
            "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
            " VALUES (?,?,?,?,?)",
            (bid, f"{day} {start_h:02d}:00:00", f"{day} {end_h:02d}:00:00", minutes, is_nap))

    # 昨夜长觉：昨天 23:00 → 今天 03:00 = 240 分钟（整觉，不拆午夜）
    db.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
        " VALUES (?,?,?,?,?)",
        (bid, f"{Y} 23:00:00", f"{T} 03:00:00", 240, 0))
    # 今日小憩：今天 12:00 → 13:00 = 60 分钟
    nap(T, 12, 13, 60, is_nap=1)
    # 昨天白天小憩 30 分钟（应仍属昨天，不被 wake-day 抢走）
    nap(Y, 10, 10, 30, is_nap=1)  # 10:00→10:00 会被 _calc_duration… 直插库 duration=30
    db.execute(
        "UPDATE sleep_records SET end_time = ? WHERE baby_id = ? AND start_time = ?",
        (f"{Y} 10:30:00", bid, f"{Y} 10:00:00"))
    db.commit()

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

print("=== A. 跨夜整觉归醒来日（wake-day） ===")
r = c.get(f"/api/babies/{bid}/sleep/stats").get_json()
data = (r or {}).get("data") or {}
today_agg = data.get("today") or {}
week_agg = data.get("week") or {}
chk(today_agg.get("night_minutes") == 240, "今日 night=240（昨夜长觉归今天）",
    f"实际 {today_agg.get('night_minutes')}")
chk(today_agg.get("nap_minutes") == 60, "今日 nap=60", f"实际 {today_agg.get('nap_minutes')}")
chk(today_agg.get("total_minutes") == 300, "今日 total=300（昨夜+小憩）",
    f"实际 {today_agg.get('total_minutes')}")
chk(today_agg.get("longest_night_minutes") == 240, "今日 LSP=240",
    f"实际 {today_agg.get('longest_night_minutes')}")
chk(data.get("day_convention") == "wake-day", "stats 声明 day_convention=wake-day",
    str(data.get("day_convention")))

print("=== B. 各读端一致 ===")
r = c.get(f"/api/babies/{bid}/today-summary").get_json()
sm = ((r or {}).get("data") or {}).get("sleep_minutes")
chk(sm == 300, "today-summary.sleep_minutes=300", f"实际 {sm}")

r = c.get(f"/api/babies/{bid}/dashboard").get_json()
dash = (r or {}).get("data") or {}
dash_sleep = ((dash.get("today_sleep") or {}).get("total_minutes"))
chk(dash_sleep == 300, "dashboard.today_sleep=300", f"实际 {dash_sleep}")

r = c.get(f"/api/babies/{bid}/sleep-analysis?days=7").get_json()
daily = (r or {}).get("data", {}).get("daily") or []
today_row = next((d for d in daily if d.get("date") == T), None)
yday_row = next((d for d in daily if d.get("date") == Y), None)
chk(today_row is not None and today_row.get("night_total") == 240,
    "sleep-analysis 今日 night_total=240", str(today_row))
chk(today_row is not None and today_row.get("nap_total") == 60,
    "sleep-analysis 今日 nap_total=60", str(today_row))
chk(today_row is not None and (today_row.get("longest_night") or 0) == 240,
    "sleep-analysis 今日 longest_night=240", str(today_row))
chk(yday_row is not None and yday_row.get("total") == 30,
    "sleep-analysis 昨日 total=30（只含昨日小憩，不含跨夜）", str(yday_row))

print("=== C. 周期报告逐日柱子 ===")
r = c.get(f"/api/babies/{bid}/periodic-report?period=week&date={T}").get_json()
pr_daily = ((r or {}).get("data") or {}).get("daily") or []
pr_today = next((x for x in pr_daily if x.get("date") == T), None)
pr_yday = next((x for x in pr_daily if x.get("date") == Y), None)
chk(pr_today is not None and pr_today.get("sleep_minutes") == 300,
    "periodic daily 今日 sleep=300", str(pr_today))
chk(pr_yday is not None and pr_yday.get("sleep_minutes") == 30,
    "periodic daily 昨日 sleep=30", str(pr_yday))

print("=== F. 负向：退回 date(start_time) 必须转红 ===")
# 临时把表达式打回旧口径，重跑 A 的关键断言
orig = sleep_utils.SLEEP_DAY_EXPR
try:
    sleep_utils.SLEEP_DAY_EXPR = "date(start_time)"
    # 各模块 from import 已绑定，直接改各处引用
    import blueprints.sleep as sp
    import blueprints.analytics as an
    import ai_engine as ae
    old_sp, old_an, old_ae = sp.SLEEP_DAY_EXPR, an.SLEEP_DAY_EXPR, ae.SLEEP_DAY_EXPR
    sp.SLEEP_DAY_EXPR = an.SLEEP_DAY_EXPR = ae.SLEEP_DAY_EXPR = "date(start_time)"
    r = c.get(f"/api/babies/{bid}/sleep/stats").get_json()
    t2 = ((r or {}).get("data") or {}).get("today") or {}
    red_ok = t2.get("night_minutes") != 240  # 旧口径下今夜=0（240 挂昨天）
    chk(red_ok, "旧口径下今日 night 不再是 240（对照转红）",
        f"实际 {t2.get('night_minutes')}")
    r = c.get(f"/api/babies/{bid}/sleep-analysis?days=7").get_json()
    daily2 = (r or {}).get("data", {}).get("daily") or []
    ty = next((d for d in daily2 if d.get("date") == T), None)
    red_ok2 = (ty is None) or (ty.get("night_total") != 240)
    chk(red_ok2, "旧口径下 sleep-analysis 今日 night≠240（对照转红）", str(ty))
    sp.SLEEP_DAY_EXPR, an.SLEEP_DAY_EXPR, ae.SLEEP_DAY_EXPR = old_sp, old_an, old_ae
finally:
    sleep_utils.SLEEP_DAY_EXPR = orig

print("=== G. 源码不许再用入睡日做睡眠聚合 ===")
root = os.path.dirname(os.path.abspath(__file__))
bad_hits = []
for fn in ("blueprints/sleep.py", "blueprints/analytics.py", "ai_engine.py",
           "blueprints/health.py"):
    path = os.path.join(root, fn)
    src = open(path, encoding="utf-8").read()
    # 睡眠聚合里出现 date(start_time) / substr(start_time,1,10) 且附近有 sleep/duration
    for i, line in enumerate(src.splitlines(), 1):
        if re.search(r"date\(start_time\)|substr\(start_time\s*,\s*1\s*,\s*10\)", line):
            window = "\n".join(src.splitlines()[max(0, i - 4):i + 3])
            if re.search(r"sleep_records|duration_minutes|is_nap|SLEEP_DAY", window, re.I):
                # 例外：注释里解释历史口径
                if line.strip().startswith("#"):
                    continue
                bad_hits.append(f"{fn}:{i}: {line.strip()[:80]}")
chk(not bad_hits, "睡眠聚合不再按 date(start_time) 归日", "; ".join(bad_hits[:5]))
chk("date(COALESCE(end_time, start_time))" in open(
    os.path.join(root, "sleep_utils.py"), encoding="utf-8").read(),
    "sleep_utils 定义 wake-day 表达式")

print("=== H. 无记录不编造日均 ===")
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("空宝宝", str(today - datetime.timedelta(days=300)), "boy"))
    bid2 = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
r = c.get(f"/api/babies/{bid2}/sleep/stats").get_json()
d2 = (r or {}).get("data") or {}
w2 = d2.get("week") or {}
chk((w2.get("avg_minutes") or 0) == 0 and (w2.get("days_with_record") or 0) == 0,
    "无记录时 avg=0 且 days_with_record=0", str(w2))

print("=== I. 夜醒推导 + BISQ 筛查 + 分龄参考带 ===")
# 新宝宝：昨晚被拆成 4 段短夜觉（夜醒 3 次）+ 24h 总睡眠偏短 → 应触发 BISQ
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("筛宝宝", str(today - datetime.timedelta(days=300)), "boy"))  # ~10 月龄
    bid3 = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    # 5 段夜觉落在同一睡眠日（醒来日=今天）：段间 20 分钟清醒 → wakes=4 > 3，BISQ 夜醒命中
    segs = [(f"{T} 00:00:00", f"{T} 01:00:00", 60),
            (f"{T} 01:20:00", f"{T} 02:00:00", 40),
            (f"{T} 02:20:00", f"{T} 03:00:00", 40),
            (f"{T} 03:20:00", f"{T} 04:00:00", 40),
            (f"{T} 04:20:00", f"{T} 05:00:00", 40)]
    for s, e, m in segs:
        db.execute(
            "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
            " VALUES (?,?,?,?,0)", (bid3, s, e, m))
    db.commit()
r = c.get(f"/api/babies/{bid3}/sleep-analysis?days=7").get_json()
dd = (r or {}).get("data") or {}
day_row = next((x for x in (dd.get("daily") or []) if x.get("date") == T), None)
chk(day_row is not None and day_row.get("night_wakes") == 4,
    "夜醒推导 = 夜觉段数-1 = 4", str(day_row))
chk(day_row is not None and (day_row.get("night_wakeful_min") or 0) >= 50,
    "段间清醒 ≈ WASO ≥50min", str(day_row and day_row.get("night_wakeful_min")))
sc = dd.get("screening") or {}
chk("night_wakes" in (sc.get("flags") or []), "BISQ 夜醒>3 命中", str(sc))
chk("night_wakefulness" in (sc.get("flags") or []), "BISQ 夜醒清醒>1h 命中", str(sc))
chk(sc.get("should_consult") is True, "BISQ should_consult=True", str(sc))
chk("不是诊断" in (sc.get("note") or ""), "BISQ 文案声明不是诊断", sc.get("note"))
bands = dd.get("bands") or {}
chk(bands.get("total_h") and bands.get("who_24h"), "10 月龄有 Galland/WHO 参考带", str(bands.get("age_band")))
# 300 天＝9~10 月龄，落在 Galland 的 ≤9 月与 ≤12 月两点之间（原文没有 7-11 月这一档，
# 旧的 "7-11m" 是自造档名，已废）。这里只断言「取的是这两点之间的档」。
chk(bands.get("age_band") in ("9m", "10m", "11m"),
    "300 天宝宝取 ≤9↔≤12 月之间的档（不再有自造的 7-11m）", bands.get("age_band"))
chk(12.6 <= (bands.get("total_h") or [0])[0] <= 12.9,
    "总睡眠均值落在 ≤9 月 12.6 与 ≤12 月 12.9 之间", bands.get("total_h"))

# 负向：单段长夜觉 + 充足小睡 → 不触发 BISQ
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("好宝宝", str(today - datetime.timedelta(days=300)), "boy"))
    bid4 = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
        " VALUES (?,?,?,?,0)", (bid4, f"{Y} 20:00:00", f"{T} 06:00:00", 600))
    db.execute(
        "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
        " VALUES (?,?,?,?,1)", (bid4, f"{T} 09:00:00", f"{T} 11:00:00", 120))
    db.commit()
r = c.get(f"/api/babies/{bid4}/sleep-analysis?days=7").get_json()
sc2 = ((r or {}).get("data") or {}).get("screening") or {}
chk(not (sc2.get("flags") or []), "充足睡眠不触发 BISQ", str(sc2))
chk(sc2.get("should_consult") is False, "should_consult=False", str(sc2))

print()
if fails:
    print(f"FAIL {len(fails)} 项：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("verify_sleep_split 全部通过")
sys.exit(0)
