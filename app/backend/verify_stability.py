#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
前端/后端「稳定性」门禁：连点写重复、旧响应覆盖、未来时间污染。

背景（2026-12-27 破坏性实测，工装 bc_break2.py 复现）：
  1. 连点：`quickAddFeeding/quickAddSleep/quickAddDiaper` 点一下就直接 POST，
     headless 里 dblclick → 库里多一条，spam 5 次 → 多 10 条，重复记录全靠手速。
  2. 旧响应覆盖：加载函数只按「谁先回来谁渲染」，连点保存后连发两次列表/统计，
     先发后到就把「13 次」盖回「12 次」——历史上「统计数字对不上」的根因。
  3. 未来时间：`validate_datetime` 只校验格式，一条 2026-12-29 的喂奶记录能入库，
     之后「上次喂奶 / 距上次 / 预计下次」全按 MAX(time) 算，提醒条再也不响。

修复：`submitOnce()`（在途闸门）、`latestSeq()`（旧响应防护）、`validate_record_time()`
（记录时间不许晚于 now+10 分钟）。本门禁把这三件事钉住：
  A. 后端语义（不连服务，纯函数 + 临时库喂奶蓝图）
  B. 前端静态断言（闸门/守卫是否还在，且写入口真的等请求结束才释放闸门）

跑法：
  python verify_stability.py
"""

import datetime
import os
import re
import sqlite3
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

_vendor_dir = os.path.join(BACKEND, "vendor")
if os.path.isdir(_vendor_dir) and _vendor_dir not in sys.path:
    sys.path.insert(0, _vendor_dir)

import validators  # noqa: E402

APP_JS = os.path.join(os.path.dirname(BACKEND), "frontend", "js", "app.js")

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


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


print("\n=== A1. validate_record_time：未来拒绝 / 过去放行 / 容差内放行 ===")
now = datetime.datetime.now()
ok, val, err = validators.validate_record_time(fmt(now - datetime.timedelta(days=3)), "开始时间")
check("过去时间放行", ok and val == fmt(now - datetime.timedelta(days=3)), err)

ok, val, err = validators.validate_record_time(fmt(now + datetime.timedelta(days=2)), "开始时间")
check("未来 2 天被拒", (not ok) and "晚于当前时间" in (err or ""), err)

ok, val, err = validators.validate_record_time(fmt(now + datetime.timedelta(minutes=5)), "开始时间")
check("未来 5 分钟（容差内）放行", ok, err)

ok, val, err = validators.validate_record_time(fmt(now + datetime.timedelta(minutes=31)), "开始时间")
check("未来 31 分钟（超容差）被拒", not ok, err)

check("容差常量为 10 分钟", getattr(validators, "FUTURE_TOLERANCE_MIN", None) == 10,
      str(getattr(validators, "FUTURE_TOLERANCE_MIN", None)))

ok, val, err = validators.validate_record_time("", "开始时间")
check("空值放行（交给后续默认值逻辑）", ok and val is None, err)

ok, val, err = validators.validate_record_time("not-a-date", "开始时间")
check("非法格式仍按格式错误拒绝", (not ok) and "晚于当前时间" not in (err or ""), err)

print("\n=== A2. 喂奶蓝图：未来时间真被 400 挡住，且库里没多记录 ===")
TMP_DB = os.path.join(tempfile.gettempdir(), "verify_stability.db")
if os.path.exists(TMP_DB):
    os.remove(TMP_DB)

conn = sqlite3.connect(TMP_DB)
conn.executescript(
    """
    CREATE TABLE babies (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, active INTEGER DEFAULT 1);
    CREATE TABLE feeding_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        baby_id INTEGER NOT NULL,
        start_time TEXT NOT NULL,
        end_time TEXT DEFAULT NULL,
        feeding_type TEXT NOT NULL,
        amount REAL DEFAULT NULL,
        side TEXT DEFAULT NULL,
        note TEXT DEFAULT '',
        left_duration INTEGER DEFAULT NULL,
        right_duration INTEGER DEFAULT NULL,
        author TEXT,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    INSERT INTO babies (id, name) VALUES (1, '测试宝宝');
    """
)
conn.commit()
conn.close()

from flask import Flask  # noqa: E402
import utils  # noqa: E402
from blueprints.feeding import bp  # noqa: E402

utils.DB_PATH = TMP_DB
_app = Flask(__name__)
_app.config["TESTING"] = True
_app.register_blueprint(bp)
_client = _app.test_client()


def row_count():
    c = sqlite3.connect(TMP_DB)
    try:
        return c.execute("SELECT COUNT(*) FROM feeding_records").fetchone()[0]
    finally:
        c.close()


r = _client.post("/api/babies/1/feeding", json={
    "feeding_type": "bottle", "amount": 120,
    "start_time": fmt(now + datetime.timedelta(days=2)),
})
check("未来 start_time 返回 400", r.status_code == 400, f"实际 {r.status_code}")
check("未来记录没入库", row_count() == 0, f"库内 {row_count()} 条")

r = _client.post("/api/babies/1/feeding", json={
    "feeding_type": "bottle", "amount": 120,
    "start_time": fmt(now - datetime.timedelta(minutes=30)),
})
check("30 分钟前的正常记录 200", r.status_code == 200, f"实际 {r.status_code} {r.get_json()}")
check("正常记录入库 1 条", row_count() == 1, f"库内 {row_count()} 条")

r = _client.post("/api/babies/1/feeding", json={
    "feeding_type": "bottle", "amount": 90,
    "start_time": fmt(now - datetime.timedelta(minutes=10)),
    "end_time": fmt(now + datetime.timedelta(days=1)),
})
check("end_time 未来同样被拒", r.status_code == 400, f"实际 {r.status_code}")

print("\n=== A3. 健康记录也走记录时间校验（提醒类不拦） ===")
HEALTH_PY = os.path.join(BACKEND, "blueprints", "health.py")
health_src = ""
if os.path.exists(HEALTH_PY):
    with open(HEALTH_PY, encoding="utf-8") as f:
        health_src = f.read()
_measure_hits = health_src.count("validate_record_time(data.get('measure_time')")
check("体温两处 + 用药一处的 measure_time 都用 validate_record_time", _measure_hits == 3,
      f"实际 {_measure_hits} 处")
check("护理窗口 start/end 用 validate_record_time",
      "validate_record_time(start, '开始时间')" in health_src
      and "validate_record_time(end, '结束时间')" in health_src)
check("用药提醒 / 下次用药时间仍是普通校验（未来时间是正常的）",
      "validate_datetime(raw_reminder, '提醒时间')" in health_src
      and "validate_datetime(next_dose_time, '下次用药时间')" in health_src)

print("\n=== B. 前端静态断言：闸门与旧响应防护还在 ===")
if not os.path.exists(APP_JS):
    check("能找到 app.js", False, APP_JS)
    js = ""
else:
    with open(APP_JS, encoding="utf-8") as f:
        js = f.read()
    check("能找到 app.js", True, f"{len(js)} 字节")

check("定义了 submitOnce（在途闸门）", "function submitOnce(" in js)
check("定义了 latestSeq（旧响应防护）", "function latestSeq(" in js)
check("在途闸门用 Set 记录", re.search(r"_submitGates\s*=\s*new Set\(", js) is not None)
check("旧响应防护用 Map 递增序号", re.search(r"_latestSeq\s*=\s*new Map\(", js) is not None)

for entry in ("quickAddFeeding", "quickAddSleep", "quickAddDiaper", "deleteRecord"):
    shell = re.search(r"function %s\s*\([^)]*\)\s*\{(.{0,400}?)\n\}" % entry, js, re.S)
    check(f"{entry} 走了 submitOnce 闸门",
          bool(shell) and "submitOnce(" in shell.group(1),
          "薄壳里没看到 submitOnce")
    work = re.search(r"function %sWork\s*\([^)]*\)\s*\{(.{0,4000}?)\n\}" % entry, js, re.S)
    body = work.group(1) if work else ""
    check(f"{entry}Work 里请求以 return 交回（闸门等请求结束才松）",
          bool(work) and re.search(r"return\s+api\(", body) is not None,
          "没找到 return api(")

# 关键加载器：每个都要在回调开头判一次 __fresh，否则先发后到就会覆盖新数据
LOADERS = ["loadFeedingPage", "loadFeedingStats", "loadSleepPage", "loadSleepStats",
           "loadPumpingPage", "loadDiaperPage", "loadDashboard", "loadTimeline",
           "loadHomeDayView"]
for name in LOADERS:
    found = False
    ordered = False
    for m in re.finditer(r"function %s\s*\(" % name, js):
        seg = js[m.start(): m.start() + 6000]
        if "latestSeq(" in seg and "__fresh" in seg:
            found = True
            # 关键顺序：序号必须登记在「发请求之前」。写在回调里就退化成「谁最后回来谁赢」，
            # 旧响应照样盖新数据（原始实现就是这个错法，被 stalerace 用例抓出来）。
            seq_at = seg.find("latestSeq('")
            api_at = seg.find("api(`")
            ordered = seq_at != -1 and api_at != -1 and seq_at < api_at
            break
    check(f"{name} 有旧响应守卫（latestSeq + __fresh）", found)
    check(f"{name} 序号登记在发请求之前", ordered)

print("\n" + "=" * 62)
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 62)
sys.exit(1 if _failed else 0)
