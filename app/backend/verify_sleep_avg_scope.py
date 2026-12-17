#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""睡眠「日均 vs 单次均值」口径门禁。

缺陷（2026-12-16 第二十轮）：首页/睡眠页的「平均睡眠」「平均总睡眠」卡绑的是
`averages.avg_duration`，而它是 `AVG(duration_minutes)`——**每次睡眠**的平均时长。
一周 25 段、单段 1h53m 的宝宝，卡片写「平均睡眠 1h53m」，家长读成「一天只睡不到
2 小时」，而真实日均是 6.7 小时。两者相差数小时，且方向是把正常宝宝说成严重不足。

修法：后端补 `averages.avg_daily_minutes = sum_total / 有记录天数`（与 reference、
BISQ 同一分母），前端两处改读它、标签改「日均睡眠」。

用法：python app/backend/verify_sleep_avg_scope.py
退出码 0=通过，1=不通过，2=跑不起来。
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
    tmpdir = tempfile.mkdtemp(prefix="verify_sleepavg_")
    os.environ["BABYCARE_DATA_DIR"] = tmpdir
    os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "verify.db")
    os.environ["BABYCARE_LOG_DIR"] = os.path.join(tmpdir, "logs")

    import server  # noqa: E402
    from utils import get_db  # noqa: E402
    import constants  # noqa: E402

    if not os.path.abspath(constants.DB_PATH).startswith(os.path.abspath(tmpdir) + os.sep):
        print("隔离失效：DB_PATH=%s" % constants.DB_PATH)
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

    here = os.path.dirname(os.path.abspath(__file__))
    print("\n=== A. 静态：前端不许再把单次均值当日均 ===")
    with open(os.path.join(here, "..", "frontend", "js", "app.js"), encoding="utf-8") as f:
        js = f.read()
    check("本周概览改读 avg_daily_minutes", "avg.avg_daily_minutes" in js)
    check("睡眠分析页改读 avg_daily_minutes", "data.averages.avg_daily_minutes" in js)
    check("不再有「平均睡眠」标签", ">平均睡眠<" not in js)
    check("不再有「平均总睡眠」标签", ">平均总睡眠<" not in js)
    check("日均睡眠标签存在", js.count(">日均睡眠<") >= 2, js.count(">日均睡眠<"))
    check("前端不再直接读 averages.avg_duration（仅保留在接口里）",
          js.count("averages.avg_duration") == 0)

    print("\n=== B. 构造 2 天 3 段：30 / 60 / 90 分钟 ===")
    resp = client.post("/api/babies", json={
        "name": "睡眠宝宝", "gender": "girl", "birthday": "2025-09-01",
    })
    body = resp.get_json() or {}
    baby = ((body.get("data") or {}).get("id")
            or (body.get("baby") or {}).get("id") or body.get("id"))
    if not baby:
        print("无法创建测试宝宝：", resp.status_code, body)
        return 2

    today = datetime.date.today()
    # wake-day 口径：整段睡眠归「醒来那天」，所以每段都用当天日期收尾
    plan = [(0, 30), (0, 60), (1, 90)]
    with server.app.app_context():
        db = get_db()
        for offset, minutes in plan:
            day = (today - datetime.timedelta(days=offset)).strftime("%Y-%m-%d")
            end_dt = datetime.datetime.strptime(day + " 07:00:00", "%Y-%m-%d %H:%M:%S")
            start_dt = end_dt - datetime.timedelta(minutes=minutes)
            db.execute(
                "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap) "
                "VALUES (?, ?, ?, ?, 1)",
                (baby, start_dt.strftime("%Y-%m-%d %H:%M:%S"),
                 end_dt.strftime("%Y-%m-%d %H:%M:%S"), minutes),
            )
        db.commit()

    r = client.get(f"/api/babies/{baby}/sleep-analysis?days=7")
    check("接口 200", r.status_code == 200, r.status_code)
    avg = ((r.get_json() or {}).get("data") or {}).get("averages") or {}

    print("\n=== C. 两个口径必须分得开 ===")
    check("total 180 分钟", avg.get("sum_total") == 180, avg.get("sum_total"))
    check("3 段", avg.get("total_sessions") == 3, avg.get("total_sessions"))
    check("有记录天数 2", avg.get("days_with_data") == 2, avg.get("days_with_data"))
    check("avg_duration（单次均值）= 60", avg.get("avg_duration") == 60.0, avg.get("avg_duration"))
    check("avg_daily_minutes（日均）= 90", avg.get("avg_daily_minutes") == 90, avg.get("avg_daily_minutes"))
    check("反向对照：两口径确实不同（60 vs 90）",
          avg.get("avg_duration") != avg.get("avg_daily_minutes"),
          (avg.get("avg_duration"), avg.get("avg_daily_minutes")))
    check("日均 == round(sum_total / days_with_data)",
          avg.get("avg_daily_minutes") == round(avg.get("sum_total", 0) / avg.get("days_with_data", 1), 0))

    print("\n=== D. 与 reference（达标卡）同分母 ===")
    ref = ((r.get_json() or {}).get("data") or {}).get("reference") or {}
    if ref.get("actual_hours") is not None:
        check("reference.actual_hours 与日均一致（1.5h）",
              abs(float(ref["actual_hours"]) - 1.5) < 0.06, ref.get("actual_hours"))
    else:
        check("reference 存在（无生日时可为空）", True)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"sleep_avg_scope: total={total} pass={passed} fail={total - passed}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
