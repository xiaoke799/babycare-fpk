#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""换尿布报表「日均次数」分母门禁。

缺陷（2026-12-16 第十九轮）：`blueprints/diaper.get_diaper_report` 的日均分母是
`max(首末记录间隔天数, 1) + 1`，既不是窗口天数也不是有记录天数：

  · 只记一天的宝宝，分母最小是 2 —— 8 次记录被报成「日均 4 次」；
  · 记录有断档时（记 5 天、空 20 天）把没记过的日子也算进分母，日均被腰斩到 1.9。

改为 `active_days = len(daily_stats)`（真正有记录的天数），与 ai_engine 第十三轮
`_sum_by_active_day` 的口径统一，并回传 `days_counted` 让前端标注天数。

用法：python app/backend/verify_diaper_report.py
退出码 0=通过，1=不通过，2=跑不起来（环境/建表问题）。
"""

import os
import sys
import tempfile
import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return ok


def main():
    tmpdir = tempfile.mkdtemp(prefix="verify_diaper_")
    os.environ["BABYCARE_DATA_DIR"] = tmpdir
    os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "verify.db")
    os.environ["BABYCARE_LOG_DIR"] = os.path.join(tmpdir, "logs")

    import server  # noqa: E402
    from utils import get_db  # noqa: E402
    import constants  # noqa: E402

    if not os.path.abspath(constants.DB_PATH).startswith(os.path.abspath(tmpdir) + os.sep):
        print("隔离失效：DB_PATH=%s 不在临时目录 %s 下" % (constants.DB_PATH, tmpdir))
        return 2

    server.app.config["TESTING"] = True
    with server.app.app_context():
        server.init_db()

    client = server.app.test_client()
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["user_id"] = 1
        sess["username"] = "verify"
        sess["is_admin"] = True

    print("\n=== A. 静态：分母必须取自 daily_stats ===")
    src_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "blueprints", "diaper.py")
    with open(src_path, encoding="utf-8") as f:
        src = f.read()
    check("不再出现 total / days_span", "total / days_span" not in src)
    check("出现 active_days = len(daily_stats)", "active_days = len(daily_stats)" in src)
    check("返回体带 days_counted", '"days_counted": active_days' in src)

    resp = client.post("/api/babies", json={
        "name": "尿布宝宝", "gender": "boy", "birthday": "2025-06-01",
    })
    body = resp.get_json() or {}
    baby = ((body.get("data") or {}).get("id")
            or (body.get("baby") or {}).get("id") or body.get("id"))
    if not baby:
        print("无法创建测试宝宝：", resp.status_code, body)
        return 2

    today = datetime.date.today()

    def add(day_offset, count):
        """往第 -day_offset 天写 count 条湿尿布记录（时间错开，避免同秒）。"""
        d = (today - datetime.timedelta(days=day_offset)).strftime("%Y-%m-%d")
        with server.app.app_context():
            db = get_db()
            for i in range(count):
                db.execute(
                    "INSERT INTO diaper_records (baby_id, change_time, diaper_type) "
                    "VALUES (?, ?, 'wet')",
                    (baby, "%s %02d:%02d:00" % (d, 7 + i, (i * 7) % 60)),
                )
            db.commit()

    def report():
        r = client.get(f"/api/babies/{baby}/diaper/report")
        assert r.status_code == 200, r.status_code
        return (r.get_json() or {}).get("data") or {}

    def old_formula(total, span_days):
        """旧口径：分母 = max(首末记录间隔, 1) + 1。"""
        return round(total / (max(span_days, 1) + 1), 1)

    print("\n=== B. 空库不炸，字段齐全 ===")
    d = report()
    check("空库 avg_per_day=0", d.get("avg_per_day") == 0, d.get("avg_per_day"))
    check("空库 days_counted=0", d.get("days_counted") == 0, d.get("days_counted"))

    print("\n=== C. 只记一天 8 次 → 日均必须是 8 次（旧口径报 4 次） ===")
    add(0, 8)
    d = report()
    check("total_changes=8", d.get("total_changes") == 8, d.get("total_changes"))
    check("days_counted=1", d.get("days_counted") == 1, d.get("days_counted"))
    check("avg_per_day=8.0", d.get("avg_per_day") == 8.0, d.get("avg_per_day"))
    check("旧口径确实会报 4.0（反向对照）", old_formula(8, 0) == 4.0, old_formula(8, 0))

    print("\n=== D. 5 天有记录、跨 20 天 → 日均仍 8 次（旧口径 1.9） ===")
    for off in (3, 7, 14, 20):
        add(off, 8)
    d = report()
    check("total_changes=40", d.get("total_changes") == 40, d.get("total_changes"))
    check("days_counted=5", d.get("days_counted") == 5, d.get("days_counted"))
    check("avg_per_day=8.0", d.get("avg_per_day") == 8.0, d.get("avg_per_day"))
    check("旧口径会报 1.9（反向对照）", old_formula(40, 20) == 1.9, old_formula(40, 20))

    print("\n=== E. 30 天窗口外的记录不进统计 ===")
    add(35, 8)
    d = report()
    check("窗口外 8 条不计入 total", d.get("total_changes") == 40, d.get("total_changes"))
    check("days_counted 仍为 5", d.get("days_counted") == 5, d.get("days_counted"))
    check("avg_per_day 仍为 8.0", d.get("avg_per_day") == 8.0, d.get("avg_per_day"))

    print("\n=== F. daily_stats 与 days_counted 同步 ===")
    check("len(daily_stats) == days_counted",
          len(d.get("daily_stats") or []) == d.get("days_counted"),
          (len(d.get("daily_stats") or []), d.get("days_counted")))
    check("avg_per_day == round(total/days_counted, 1)",
          d.get("avg_per_day") == round(d.get("total_changes", 0) / d.get("days_counted", 1), 1),
          d.get("avg_per_day"))

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"diaper_report: total={total} pass={passed} fail={total - passed}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
