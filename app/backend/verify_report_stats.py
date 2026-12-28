#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""统计报表门禁：报表必须用「服务端聚合」，且口径（ml/g、日均分母、环比）正确。

缺陷（2026-12-27 用户「完善一下项目各种统计，比如喂养统计」）：

  1. 喂养 / 睡眠报表在前端拉明细自己算，而列表接口默认 `limit=100`（上限 500）。
     30 天按每天 8~12 次就是 240~360 条 —— 报表被悄悄截成「最近 100 条」，
     次数、奶量、日均、趋势图全部偏小，界面上却完全看不出来。
  2. 喂养报表按 `feeding_type === 'solids'` 数辅食，而后端枚举是 `solid`，
     辅食次数恒为 0；`bottle` 之外还有 `bottle_breast` / `mixed` 没算；
     「总喂养量」把辅食克数加进 ml，量纲污染（verify_milk_amount_units 管的是
     后端 SQL，这里管报表展示层）。
  3. 日均硬编码除以 30，记 5 天也按 30 天平均。
  4. 排泄报表放着后端 `/diaper/report` 不用，自己拉列表 + `/30`，与后端口径打架。

判据：
  A. 静态：报表函数必须调用 /report 聚合接口，且不再出现列表接口的 ?start= 写法；
     不再出现 'solids' 拼写与 records.length / 30。
  B. 动态正向：播 30 天 × 每天 12 次喂养（360 条）+ 每日辅食 + 母乳计时，
     报表次数 / 奶量 / 辅食克数 / 日均必须与手算一致（不被 limit 截断）。
  C. 动态负向对照：同一份数据走列表接口只返回 100 条 —— 证明截断真实存在，
     判据不是空转。
  D. 睡眠报表 150 段（>100）必须全算，脏时长（0/负数）单独计数且不进总时长。
  E. 环比：上期等长窗口的奶量必须对上；上期无记录时 change 必须是 None 而非 0。
  F. 参数：非法日期 / start > end / 超过 366 天都要 400，不许 200 + 空数组。
  G. 排泄报表窗口可传参，且与 /diaper/report 自身口径一致（有记录天数做分母）。

跑法（必须用带 flask 的解释器）：
  python app/backend/verify_report_stats.py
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
    print("  [%s] %s%s" % ('PASS' if ok else 'FAIL', name,
                           (" — %s" % (detail,)) if (detail and not ok) else ""))
    return ok


def main():
    tmpdir = tempfile.mkdtemp(prefix="verify_report_")
    os.environ["BABYCARE_DATA_DIR"] = tmpdir
    os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "verify.db")
    os.environ["BABYCARE_LOG_DIR"] = os.path.join(tmpdir, "logs")
    os.environ["BABYCARE_CONFIG_DIR"] = tmpdir

    import server  # noqa: E402
    from utils import get_db  # noqa: E402
    import constants  # noqa: E402

    if not os.path.abspath(constants.DB_PATH).startswith(os.path.abspath(tmpdir) + os.sep):
        print("隔离失效：DB_PATH=%s 不在临时目录 %s 下" % (constants.DB_PATH, tmpdir))
        return 2

    server.app.config["TESTING"] = True
    with server.app.app_context():
        server.init_db()
    server._run_migrations()  # 缺列时报表会 500，两步都要跑

    client = server.app.test_client()
    with client.session_transaction() as sess:
        sess["authenticated"] = True
        sess["user_id"] = 1
        sess["username"] = "verify"
        sess["is_admin"] = True

    backend = os.path.dirname(os.path.abspath(__file__))
    frontend = os.path.join(os.path.dirname(backend), "frontend", "js", "app.js")
    with open(os.path.join(backend, "blueprints", "feeding.py"), encoding="utf-8") as f:
        feeding_src = f.read()
    with open(os.path.join(backend, "blueprints", "sleep.py"), encoding="utf-8") as f:
        sleep_src = f.read()
    with open(frontend, encoding="utf-8") as f:
        js_src = f.read()

    print("\n=== A. 静态：报表走聚合接口，不再自己算 ===")
    # 只审报表函数体：首页/时间线另有「本周睡眠列表」这类合法用法，不能全库一刀切
    sleep_body = js_src[js_src.index("function loadSleepReport"):
                        js_src.index("function loadFeedingReport")]
    feeding_body = js_src[js_src.index("function loadFeedingReport"):
                          js_src.index("function loadDiaperReport")]
    diaper_body = js_src[js_src.index("function loadDiaperReport"):
                         js_src.index("/**\n * 照护 / 早教报表")]
    check("feeding.py 有 /feeding/report", '"/api/babies/<int:baby_id>/feeding/report"' in feeding_src)
    check("sleep.py 有 /sleep/report", '"/api/babies/<int:baby_id>/sleep/report"' in sleep_src)
    check("喂养报表调用聚合接口", "feeding/report?start=" in feeding_body)
    check("睡眠报表调用聚合接口", "sleep/report?start=" in sleep_body)
    check("排泄报表调用聚合接口", "diaper/report?start=" in diaper_body)
    check("报表不再按 'solids' 数辅食（应为 solid）", "'solids'" not in js_src)
    check("报表不再硬编码除以 30",
          all("records.length / 30" not in b for b in (sleep_body, feeding_body, diaper_body)))
    check("喂养报表不再自己拉明细 feedings?start=", "feedings?start=" not in feeding_body)
    check("睡眠报表不再自己拉明细 sleep?start=", "/sleep?start=" not in sleep_body)
    check("排泄报表不再自己拉明细 diapers?start=", "/diapers?start=" not in diaper_body)
    check("奶量白名单从 validators 派生", "MILK_FEEDING_TYPES" in feeding_src)
    # 真机实测（0.0.16，只记了两次母乳亲喂、没填 ml/g）暴露的两个「图上像坏了」的问题：
    # ① 奶量和辅食都为 0 时，原来固定退化成「每日辅食量（g）」，画出来全 0，
    #    而卡片同时写着「奶量合计 0ml」—— 标题与卡片互相矛盾；这里必须有第三档「次数」。
    check("喂养图三档：奶量→辅食→次数",
          "'每日奶量（ml）'" in feeding_body and "'每日辅食量（g）'" in feeding_body
          and "'每日喂养次数'" in feeding_body and "hasSolid" in feeding_body)
    # ② 切到无记录 tab（排泄 0 条）时图被擦了、标题还留着上一个 tab 的，
    #    clearReportChart 必须把标题也复位，否则「排泄页在画辅食量」。
    clear_body = js_src[js_src.index("function clearReportChart"):
                        js_src.index("function renderStats")]
    check("clearReportChart 同时复位图标题",
          "reportChartTitle" in clear_body and "textContent" in clear_body)
    # ③ 真机 390 截图暴露：喂养次数图最大值只有 1~2 时，按 1/2/2.5/3/4/5 取到 0.25 步长，
    #    再被四舍五入就印出「1,1,1,0,0」。次数类必须走整数步长，且刻度格式按步长自适应。
    chart_body = js_src[js_src.index("function drawReportBarChart"):
                        js_src.index("function niceReportStep")]
    check("次数图走整数步长（integer 开关）", "niceReportIntStep" in chart_body)
    check("喂养次数图开启 integer", "integer: true" in feeding_body)
    check("每日更换次数图开启 integer", "integer: true" in diaper_body)
    int_step_body = js_src[js_src.index("function niceReportIntStep"):
                           js_src.index("/**\n * 每日照护 / 早教次数")]
    check("整数步长下限 1 且只取整数", "s % 1 === 0" in int_step_body and "s >= 1" in int_step_body)
    check("刻度格式按步长自适应",
          "step % 1 === 0" in chart_body and "Math.round(shownVal * 10) / 10" in chart_body)
    # ④ 照护 tab 的空态文案曾写死「最近 30 天」，和页头「统计区间」自相矛盾（同类问题：
    #    排泄 tab 复用了上一个 tab 的图标题）。文案与区间都必须跟着实际窗口走。
    care_body = js_src[js_src.index("function loadCareReport"):
                       js_src.index("function loadGrowthReport")]
    check("照护空态文案跟随窗口（不写死 30 天）",
          "最近 30 天没有照护" not in care_body and "reportWindowDays(startStr, endStr)" in care_body)
    check("照护 tab 也写入统计区间", "setReportRange({ start: startStr" in care_body)
    check("有 reportWindowDays 窗口换算", "function reportWindowDays" in js_src)
    # ⑤ 空态只擦 canvas，会留下空白「趋势」白卡 + 一条空明细卡，真机上像页面没加载完。
    empty_body = js_src[js_src.index("function renderReportEmpty"):
                        js_src.index("/**\n * 报表页的加载失败提示")]
    error_body = js_src[js_src.index("function renderReportError"):
                        js_src.index("/** 擦掉报表趋势图")]
    check("空态收起图卡与明细卡", "toggleReportBlocks(false)" in empty_body)
    check("失败态也收起图卡与明细卡", "toggleReportBlocks(false)" in error_body)
    stats_body = js_src[js_src.index("function renderStats"):
                        js_src.index("function drawReportBarChart")]
    check("有数据时恢复图卡",
          "toggleReportBlocks(true)" in stats_body and "closest" in js_src)

    resp = client.post("/api/babies", json={
        "name": "报表宝宝", "gender": "girl", "birthday": "2025-06-01",
    })
    body = resp.get_json() or {}
    baby = ((body.get("data") or {}).get("id")
            or (body.get("baby") or {}).get("id") or body.get("id"))
    if not baby:
        print("无法创建测试宝宝：", resp.status_code, body)
        return 2

    today = datetime.date.today()
    end_d = today
    start_d = today - datetime.timedelta(days=29)
    start_s, end_s = start_d.isoformat(), end_d.isoformat()

    def d(offset):
        """相对今天的日期字符串（offset 为负数表示往前）。"""
        return (today + datetime.timedelta(days=offset)).isoformat()

    # ---------- 播种：30 天 × 12 次瓶喂 + 每日辅食 + 每日母乳 ----------
    with server.app.app_context():
        db = get_db()
        for i in range(30):
            day = d(-i)
            for h in range(12):
                db.execute(
                    "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                    " VALUES (?,?,?,?)",
                    (baby, "%s %02d:%02d:00" % (day, 7 + (h % 12), (h * 5) % 60), "bottle", 120))
            # 母乳亲喂：左右各 600 秒（合计 20 分钟），amount 为空
            db.execute(
                "INSERT INTO feeding_records (baby_id, start_time, feeding_type,"
                " left_duration, right_duration) VALUES (?,?,?,?,?)",
                (baby, "%s 20:00:00" % day, "breast", 600, 600))
            # 辅食：每天 50g（克数不得混进 ml）
            db.execute(
                "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                " VALUES (?,?,?,?)", (baby, "%s 12:00:00" % day, "solid", 50))
        # 瓶喂母乳 / 混合：各 2 条，验证没被漏数
        for ft, amt, day in (("bottle_breast", 80, d(-1)), ("bottle_breast", 80, d(-2)),
                             ("mixed", 60, d(-3)), ("mixed", 60, d(-4))):
            db.execute(
                "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                " VALUES (?,?,?,?)", (baby, "%s 09:30:00" % day, ft, amt))
        # 上期（等长窗口）只有 5 条 100ml
        for k in range(5):
            db.execute(
                "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
                " VALUES (?,?,?,?)",
                (baby, "%s 09:00:00" % d(-30 - k), "bottle", 100))
        db.commit()

    def feeding_report(query=""):
        r = client.get("/api/babies/%s/feeding/report%s" % (baby, query))
        return r, (r.get_json() or {}).get("data") or {}

    print("\n=== B. 喂养：360 次瓶喂必须全算（列表只给 100 条） ===")
    r, fd = feeding_report("?start=%s&end=%s" % (start_s, end_s))
    check("200", r.status_code == 200, r.status_code)
    # 30 天 ×（12 瓶喂 + 1 母乳 + 1 辅食）= 420，再加 4 条瓶喂母乳/混合
    check("count = 424（不是被截断的 100）", fd.get("count") == 424, fd.get("count"))
    # 43480 = 360×120 + 2×80（瓶喂母乳）+ 2×60（混合）；辅食 1500g 不得混入
    check("milk_ml = 43480（不含辅食 1500g）", fd.get("milk_ml") == 43480.0, fd.get("milk_ml"))
    check("solid_g = 1500（30 天×50g）", fd.get("solid_g") == 1500.0, fd.get("solid_g"))
    check("breast_seconds = 36000（30 天×600s×2）",
          fd.get("breast_seconds") == 36000, fd.get("breast_seconds"))
    by_type = fd.get("by_type") or {}
    check("bottle_breast 计 2 次", (by_type.get("bottle_breast") or {}).get("count") == 2,
          by_type.get("bottle_breast"))
    check("mixed 计 2 次", (by_type.get("mixed") or {}).get("count") == 2,
          by_type.get("mixed"))
    check("solid 计 30 次（不是 solids 的 0）",
          (by_type.get("solid") or {}).get("count") == 30, by_type.get("solid"))
    check("days_counted = 30", fd.get("days_counted") == 30, fd.get("days_counted"))
    check("daily 定长 30 项", len(fd.get("daily") or []) == 30,
          len(fd.get("daily") or []))
    check("日均次数 = 424/30 = 14.1", fd.get("avg_count_per_day") == 14.1,
          fd.get("avg_count_per_day"))
    check("日均奶量 = 43480/30 = 1449.3", fd.get("avg_ml_per_day") == 1449.3,
          fd.get("avg_ml_per_day"))
    # 平均每次奶量只按「填了 ml」的奶类记录：360×120 + 2×80 + 2×60 = 43480，共 364 条
    check("平均每次奶量 = 43480/364 = 119.5", fd.get("avg_bottle_ml") == 119.5,
          fd.get("avg_bottle_ml"))

    print("\n=== C. 负向对照：列表接口确实只给 100 条（截断真实存在） ===")
    lr = client.get("/api/babies/%s/feedings?start=%s&end=%s" % (baby, start_s, end_s))
    listed = (lr.get_json() or {}).get("data") or []
    check("列表只返回 100 条（印证报表不能用列表算）", len(listed) == 100, len(listed))
    check("列表条数 << 报表次数", len(listed) < fd.get("count", 0),
          (len(listed), fd.get("count")))

    print("\n=== D. 喂养环比：等长上期 ===")
    prev = fd.get("previous") or {}
    change = fd.get("change") or {}
    check("上期 start 紧邻本期", prev.get("start") == d(-59) and prev.get("end") == d(-30),
          (prev.get("start"), prev.get("end")))
    check("上期 milk_ml = 500", prev.get("milk_ml") == 500.0, prev.get("milk_ml"))
    check("上期 count = 5", prev.get("count") == 5, prev.get("count"))
    check("环比奶量 = +8596.0%（上期 500ml）", change.get("milk_ml_pct") == 8596.0,
          change.get("milk_ml_pct"))

    print("\n=== E. 喂养参数校验：不许 200 + 空数组 ===")
    r, _ = feeding_report("?start=zzz")
    check("非法 start → 400", r.status_code == 400, r.status_code)
    r, _ = feeding_report("?start=%s&end=%s" % (end_s, start_s))
    check("start > end → 400", r.status_code == 400, r.status_code)
    r, _ = feeding_report("?start=%s&end=%s" % (d(-800), end_s))
    check("区间 > 366 天 → 400", r.status_code == 400, r.status_code)

    # ---------- 播种睡眠：15 天 × 10 段 = 150 段（>100） ----------
    with server.app.app_context():
        db = get_db()
        for i in range(15):
            day = d(-i)
            for h in range(10):
                start_h = 8 + h
                end_time = "%s %02d:00:00" % (day, start_h + 1)
                db.execute(
                    "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
                    " VALUES (?,?,?,?,?)",
                    (baby, "%s %02d:00:00" % (day, start_h), end_time, 60,
                     1 if h < 4 else 0))
        # 脏数据：时长 0 与负数各一条，不得进总时长
        db.execute(
            "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
            " VALUES (?,?,?,?,?)", (baby, "%s 23:00:00" % d(0), "%s 23:00:00" % d(0), 0, 0))
        db.execute(
            "INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, is_nap)"
            " VALUES (?,?,?,?,?)", (baby, "%s 21:00:00" % d(-1), "%s 20:00:00" % d(-1), -60, 0))
        db.commit()

    print("\n=== F. 睡眠：150 段全算，脏时长不进总时长 ===")
    r = client.get("/api/babies/%s/sleep/report?start=%s&end=%s" % (baby, start_s, end_s))
    sd = (r.get_json() or {}).get("data") or {}
    check("200", r.status_code == 200, r.status_code)
    check("sessions = 150（不是 100）", sd.get("sessions") == 150, sd.get("sessions"))
    check("total_minutes = 9000（150×60）", sd.get("total_minutes") == 9000,
          sd.get("total_minutes"))
    check("invalid_sessions = 2", sd.get("invalid_sessions") == 2, sd.get("invalid_sessions"))
    check("days_counted = 15", sd.get("days_counted") == 15, sd.get("days_counted"))
    check("日均 = 600 分钟", sd.get("avg_minutes_per_day") == 600, sd.get("avg_minutes_per_day"))
    check("小憩 = 3600 / 夜间 = 5400",
          (sd.get("nap_minutes"), sd.get("night_minutes")) == (3600, 5400),
          (sd.get("nap_minutes"), sd.get("night_minutes")))
    check("daily 定长 30 项", len(sd.get("daily") or []) == 30, len(sd.get("daily") or []))
    slr = client.get("/api/babies/%s/sleep?start=%s&end=%s" % (baby, start_s, end_s))
    check("睡眠列表只返回 100 条（负向对照）",
          len((slr.get_json() or {}).get("data") or []) == 100)
    check("上期无记录 → 环比为 None（不能报 0%）",
          (sd.get("change") or {}).get("avg_minutes_per_day_pct") is None,
          sd.get("change"))

    # ---------- 播种排泄：5 天 × 12 次 ----------
    with server.app.app_context():
        db = get_db()
        for i in range(5):
            for h in range(12):
                db.execute(
                    "INSERT INTO diaper_records (baby_id, change_time, diaper_type)"
                    " VALUES (?,?,?)",
                    (baby, "%s %02d:%02d:00" % (d(-i), 6 + h, (h * 7) % 60),
                     "wet" if h % 3 else "both"))
        db.commit()

    print("\n=== G. 排泄：窗口可传参，日均按有记录天数 ===")
    r = client.get("/api/babies/%s/diaper/report?start=%s&end=%s" % (baby, start_s, end_s))
    dd = (r.get_json() or {}).get("data") or {}
    check("200 且带 start/end/days",
          r.status_code == 200 and dd.get("start") == start_s and dd.get("days") == 30,
          (r.status_code, dd.get("start"), dd.get("days")))
    check("total_changes = 60", dd.get("total_changes") == 60, dd.get("total_changes"))
    check("days_counted = 5", dd.get("days_counted") == 5, dd.get("days_counted"))
    check("avg_per_day = 12（60/5，不是 60/30=2）", dd.get("avg_per_day") == 12.0,
          dd.get("avg_per_day"))
    narrow = client.get("/api/babies/%s/diaper/report?start=%s&end=%s"
                        % (baby, d(-1), d(0))).get_json()["data"]
    check("窄窗口只统计 2 天 24 次",
          narrow.get("total_changes") == 24 and narrow.get("days_counted") == 2,
          (narrow.get("total_changes"), narrow.get("days_counted")))
    bad = client.get("/api/babies/%s/diaper/report?start=zzz" % baby)
    check("排泄报表非法日期 → 400", bad.status_code == 400, bad.status_code)

    # ---------- H. 区间天数可切 7 / 30 / 90 ----------
    # 缺陷（2026-12-27 真机 390 截图）：区间写死 30 天，家长想看「这周怎么样 / 这两个月怎么样」
    # 只能靠翻记录。切区间必须是「同一套服务端口径 + 换窗口」，不能又回到前端自己算。
    print("\n=== H. 区间天数 7 / 30 / 90 ===")
    with open(os.path.join(os.path.dirname(backend), "frontend", "index.html"),
              encoding="utf-8") as f:
        html_src = f.read()
    check("index.html 有 7 / 30 / 90 天切换按钮",
          all('data-days="%d"' % n in html_src for n in (7, 30, 90)))
    load_body = js_src[js_src.index("function initReportsPage"):
                       js_src.index("function setReportRange")]
    check("切天数后就地重拉当前 tab（不要求用户再点一次）",
          "App.reportTab" in load_body and "loadReportData(" in load_body)
    check("区间天数走 App.reportDays（不再写死 30）",
          "App.reportDays" in load_body and "const days = 30;" not in load_body)
    check("成长 tab 收起区间行（成长看全部记录，切天数没意义）",
          "reportRangeBar" in load_body and "'growth'" in load_body)
    check("有 syncReportDayButtons 统一选中态", "function syncReportDayButtons" in js_src)

    def db_feeding_count(s, e):
        """库里闭区间 [s, e] 的喂养条数（SQL 用右开，这里把 e 加一天）。"""
        e_next = (datetime.date.fromisoformat(e) + datetime.timedelta(days=1)).isoformat()
        with server.app.app_context():
            conn = get_db()
            return conn.execute(
                "SELECT COUNT(*) AS n FROM feeding_records"
                " WHERE baby_id=? AND start_time>=? AND start_time<?",
                (baby, s, e_next)).fetchone()["n"]

    for n in (7, 90):
        s_n = d(-(n - 1))
        r, fn = feeding_report("?start=%s&end=%s" % (s_n, end_s))
        want = db_feeding_count(s_n, end_s)
        check("%d 天窗口 200 且 days=%d" % (n, n),
              r.status_code == 200 and fn.get("days") == n,
              (r.status_code, fn.get("days")))
        check("%d 天窗口次数与库对账（%d 条）" % (n, want),
              fn.get("count") == want, (fn.get("count"), want))
        check("%d 天窗口 daily 定长 %d 项" % (n, n),
              len(fn.get("daily") or []) == n, len(fn.get("daily") or []))
    # 90 天必须比 7 天多出「上上期」的量：窗口真在变，不是换了个标签
    _, f7 = feeding_report("?start=%s&end=%s" % (d(-6), end_s))
    _, f90 = feeding_report("?start=%s&end=%s" % (d(-89), end_s))
    check("90 天窗口的奶量 > 7 天窗口（窗口真的在换）",
          (f90.get("milk_ml") or 0) > (f7.get("milk_ml") or 0),
          (f90.get("milk_ml"), f7.get("milk_ml")))
    check("7 天窗口日均仍按有记录天数（不缩水）",
          (f7.get("avg_count_per_day") or 0) > 0 and f7.get("days_counted") == 7,
          (f7.get("avg_count_per_day"), f7.get("days_counted")))

    # ---------- I. 环比与窗口记忆：三个 tab 口径要一致 ----------
    # 缺陷：喂养后端算好了 count_pct 却没显示；排泄连 previous/change 都不返回，
    # 同一页两个 tab 能看趋势、一个只能看绝对值。空敲一遍环比，家长会以为漏算。
    print("\n=== I. 环比一致性 + 窗口记忆 ===")
    check("喂养返回次数环比 count_pct（后端算了就要用）",
          "count_pct" in (fd.get("change") or {}),
          (fd.get("change") or {}).keys())
    check("喂养前端展示「次数环比」行", "次数环比" in js_src)

    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "blueprints", "diaper.py"),
              encoding="utf-8") as f:
        diaper_src = f.read()
    check("排泄报表返回 previous（上期等长窗口）", '"previous": previous' in diaper_src)
    check("排泄报表返回 change（次数/日均两条）",
          '"total_pct"' in diaper_src and '"avg_per_day_pct"' in diaper_src)
    check("排泄前端展示「环比上期」行", "环比上期" in js_src)

    dp = d(-10)
    ndp_r, ndp = feeding_report("?start=%s&end=%s" % (dp, end_s))
    check("10 天窗口喂养 200（环比段前置检查）", ndp_r.status_code == 200, ndp_r.status_code)
    r_dia = client.get("/api/babies/%s/diaper/report?start=%s&end=%s" % (baby, dp, end_s))
    dia_full = (r_dia.get_json() or {}).get("data") or {}
    check("排泄报表 200 且带 previous.start/end",
          r_dia.status_code == 200 and (dia_full.get("previous") or {}).get("start"),
          (r_dia.status_code, (dia_full.get("previous") or {}).get("start")))
    # 上期窗口必须紧贴、等长：上期 end = 本期 start - 1 天
    prev_end_want = (datetime.date.fromisoformat(dp) - datetime.timedelta(days=1)).isoformat()
    check("排泄上期窗口紧贴本期（end = 本期 start - 1 天）",
          (dia_full.get("previous") or {}).get("end") == prev_end_want,
          ((dia_full.get("previous") or {}).get("end"), prev_end_want))
    check("排泄上期窗口等长（11 天本期 → 11 天上期）",
          (datetime.date.fromisoformat((dia_full.get("previous") or {}).get("end"))
           - datetime.date.fromisoformat((dia_full.get("previous") or {}).get("start"))
           ).days + 1 == 11,
          ((dia_full.get("previous") or {}).get("start"),
           (dia_full.get("previous") or {}).get("end")))

    # 上期无记录时必须给 None（不是 0%）：前端要写「上期无记录」
    with server.app.app_context():
        conn = get_db()
        conn.execute("DELETE FROM diaper_records WHERE baby_id=?", (baby,))
        conn.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type)"
                     " VALUES (?, ?, 'wet')",
                     (baby, datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
        conn.commit()
    r_one = client.get("/api/babies/%s/diaper/report" % baby)
    one = (r_one.get_json() or {}).get("data") or {}
    check("只有本期数据时 change.avg_per_day_pct 为 None（不写 0%）",
          one.get("change", {}).get("avg_per_day_pct") is None,
          one.get("change"))
    check("previous.total_changes=0 时前端能显示「上期无记录」",
          "上期无记录" in js_src)

    check("报表页记住所选区间天数（localStorage，只认 7/30/90）",
          "REPORT_DAYS_KEY" in js_src and "REPORT_DAYS_CHOICES" in js_src
          and "saveReportDays" in js_src)
    check("localStorage 异常不得挡住报表（try/catch 兜底）",
          "localStorage.getItem" in js_src and "catch" in js_src)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    total = len(RESULTS)
    print("\n" + "=" * 70)
    print("report_stats: total=%d pass=%d fail=%d" % (total, passed, total - passed))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
