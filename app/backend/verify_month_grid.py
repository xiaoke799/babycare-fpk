#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证首页「记录月历」的聚合接口（month-grid）。

为什么必须真跑：月历是首页常驻组件，它的数字直接被家长当「这个月带娃
密度」看。两类错误静态检查测不出来：
  1) 逐表漏算 —— 只聚合了喂奶、漏了照护/尿布，格子颜色整体偏浅；
  2) 补零逻辑坏了 —— 定长数组改成「有记录才给」，前端画出来格子错位、
     下半个月全空，看起来像「这个月后半没记」。

断言：
  A. 定长数组：返回当月每天一项（31/30/28 天），无记录补零
  B. 各表计数与库对账：喂奶次数 / 奶量 / 尿布 / 睡眠（按睡眠日）/ 照护
  C. 跨月边界：上月末与下月初的记录不串进本月（半开区间）
  D. 参数：month 非法 400；缺省 = 当前月
  E. 负向对照（源码级）：五张表都必须参与聚合（漏一张必红）
"""
from __future__ import annotations

import datetime
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_monthgrid_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir
os.environ["BABYCARE_DISABLE_EVENT_DISPATCHER"] = "1"

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


from utils import get_db  # noqa: E402

today = datetime.date.today()
# 用一个**过去**的完整月份（2026-11）：不依赖「今天是几号」，月末边界可精确断言
MONTH = "2026-11"
first = datetime.date(2026, 11, 1)
next_month = datetime.date(2026, 12, 1)
prev_month_last = datetime.date(2026, 10, 31)

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", "2026-05-01", "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    # 11-03：喂奶 2 次（240ml）+ 尿布 3 次 + 照护 1 次
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount) VALUES"
               " (?, '2026-11-03 09:00:00', 'bottle', 120)", (bid,))
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount) VALUES"
               " (?, '2026-11-03 13:00:00', 'breast', 120)", (bid,))
    for h in ("08:00:00", "12:00:00", "17:00:00"):
        db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type) VALUES"
                   f" (?, '2026-11-03 {h}', 'wet')", (bid,))
    db.execute("INSERT INTO care_events (baby_id, event_type, start_time) VALUES"
               " (?, 'bath', '2026-11-03 19:00:00')", (bid,))
    # 11-05：跨夜睡眠 23:00 → 次日 06:00（420 分钟，按醒来日 11-06 归属）
    db.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes)"
               " VALUES (?, '2026-11-05 23:00:00', '2026-11-06 06:00:00', 420)", (bid,))
    # 10-31（上月末）与 12-01（下月初）的喂奶：不许串进 11 月
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type) VALUES"
               " (?, '2026-10-31 23:59:00', 'bottle')", (bid,))
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type) VALUES"
               " (?, '2026-12-01 00:00:00', 'bottle')", (bid,))
    db.commit()

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

r = c.get(f"/api/babies/{bid}/month-grid?month={MONTH}").get_json()
chk(r["success"], "接口返回成功")
d = r["data"]
days = d["days"]

# ============ A. 定长数组 ============
print("=== A. 定长补零 ===")
chk(d["month"] == MONTH, "month 回显", d["month"])
chk(len(days) == 30, "11 月 30 天每天一项（定长）", f"实际 {len(days)}")
chk(days[0]["date"] == "2026-11-01" and days[-1]["date"] == "2026-11-30",
    "首尾日期正确", f"{days[0]['date']}..{days[-1]['date']}")
empty = [x for x in days if x["date"] == "2026-11-10"][0]
chk(all(empty[k] == 0 for k in ("feeding_count", "feeding_ml", "sleep_minutes",
                                "diaper_count", "care_count")),
    "无记录日全零补齐（不是缺项）", str(empty))

# ============ B. 计数对账 ============
print("=== B. 与库对账 ===")
m = {x["date"]: x for x in days}
chk(m["2026-11-03"]["feeding_count"] == 2, "喂奶 2 次", str(m["2026-11-03"]["feeding_count"]))
chk(m["2026-11-03"]["feeding_ml"] == 240, "奶量 240ml（breast 也可计奶量）",
    str(m["2026-11-03"]["feeding_ml"]))
chk(m["2026-11-03"]["diaper_count"] == 3, "尿布 3 次")
chk(m["2026-11-03"]["care_count"] == 1, "照护 1 次（漏了照护格子整体偏浅）")
chk(m["2026-11-06"]["sleep_minutes"] == 420 and m["2026-11-05"]["sleep_minutes"] == 0,
    "跨夜睡眠按醒来日（11-06）归属，入睡日不计", f"11-05={m['2026-11-05']['sleep_minutes']}")

# ============ C. 跨月边界 ============
print("=== C. 跨月边界 ===")
chk(m["2026-11-30"]["feeding_count"] == 0 and m["2026-11-01"]["feeding_count"] == 0,
    "上月末 / 下月初的记录不串进本月（半开区间）")

# ============ D. 参数 ====
print("=== D. 参数校验 ===")
chk(c.get(f"/api/babies/{bid}/month-grid?month=zz").status_code == 400,
    "month 非法 → 400")
r2 = c.get(f"/api/babies/{bid}/month-grid").get_json()
chk(r2["data"]["month"] == today.strftime("%Y-%m"), "缺省 = 当前月", r2["data"]["month"])

# ============ E. 负向对照（源码级） ============
print("=== E. 负向对照 ===")
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "blueprints", "analytics.py"), encoding="utf-8") as f:
    src = f.read()
mg = src[src.index("def get_month_grid"):src.index("def get_memories_today")]
for table, col in (("feeding_records", "start_time"), ("sleep_records", "SLEEP_DAY_EXPR"),
                   ("diaper_records", "change_time"), ("care_events", "start_time")):
    chk(table in mg, f"{table} 参与月历聚合（漏一张格子整体偏浅）")
chk("GROUP BY" in mg, "一次 GROUP BY（不逐天循环查库）")
chk('datetime.timedelta(days=32)' in mg, "月末用 +32 天取下月 1 号（右开边界）")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
