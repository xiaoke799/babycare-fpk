#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
喂奶与吸奶记录路由 Blueprint。
提供喂奶记录增删、吸奶记录管理、统计等功能。

时间格式约定：库里一律存 'YYYY-MM-DD HH:MM:SS'。
前端 datetime-local 给 'YYYY-MM-DDTHH:MM'，快捷按钮给 'YYYY-MM-DD HH:MM:SS'，
两种混存会让按日期范围筛选漏记录（'T' 比 ' ' 大，带 T 的下午记录会被
'当天 23:59:59' 挡在门外）。所以入参统一走 validate_datetime 归一化，
查询统一用 substr(start_time,1,10) 比日期，不依赖具体分隔符。
"""

import datetime
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, normalize_author, add_local_iso
from notifier.event_outbox import emit_record_event
from validators import (
    validate_amount, validate_duration, validate_enum,
    validate_text_length, validate_datetime, validate_record_time, validate_seconds, parse_datetime,
    validate_date,
    VALID_FEEDING_TYPES, VALID_FEEDING_SIDES, NOTE_MAX_LENGTH,
    MILK_FEEDING_TYPES,
)
from report_utils import (
    ReportWindowError, resolve_report_window, iter_days, previous_window,
    ratio_change,
)

bp = Blueprint("feeding", __name__)

# 吸奶方式：与前端吸奶编辑弹窗的 option value 对齐（manual / electric / double）
VALID_PUMP_TYPES = {"manual", "electric", "double"}

# 平均间隔只统计 12 小时内的相邻记录，隔夜的空档不算进「喂奶节奏」
_MAX_GAP_MINUTES = 12 * 60


def _parse_dt(value):
    """解析库里的时间字符串，兼容 'YYYY-MM-DD HH:MM:SS' / '... HH:MM' / 带 T 的格式"""
    if not value:
        return None
    text = str(value).replace("T", " ").strip()[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _clean_feeding_payload(data, existing=None):
    """归一化喂奶入参。返回 (clean_dict, error_message)。

    existing 非空时表示「编辑」：本次没传的字段沿用原值。
    这一点很关键——之前编辑只改 5 个字段，左右侧计时时长被静默清空。
    """
    src = existing or {}
    out = {}

    def pick(key, default=None):
        """取值：本次显式传了就算数（传空 = 清空），没传才沿用原值。

        注意别写成 `data.get(key) or src.get(key)`：那样「把奶量清空成 null」
        会被当成没传，编辑时清不掉旧值。
        """
        if key in data:
            v = data[key]
            return None if v in (None, "") else v
        return src.get(key, default)

    ok, start_time, err = validate_record_time(pick("start_time"), "开始时间")
    if not ok:
        return None, err
    if not start_time:
        return None, "请填写开始时间"
    out["start_time"] = start_time

    ok, end_time, err = validate_record_time(pick("end_time"), "结束时间")
    if not ok:
        return None, err
    if end_time and end_time < start_time:
        return None, f"结束时间（{end_time}）早于开始时间（{start_time}），请确认。"
    out["end_time"] = end_time

    ok, feeding_type, err = validate_enum(pick("feeding_type"), VALID_FEEDING_TYPES, "喂养类型")
    if not ok:
        return None, err
    if not feeding_type:
        return None, "请选择喂养类型"
    out["feeding_type"] = feeding_type

    ok, amount, err = validate_amount(pick("amount"), "奶量")
    if not ok:
        return None, err
    out["amount"] = amount if amount else None          # 0ml 当成「没填」，不写脏 0

    ok, side, err = validate_enum(pick("side"), VALID_FEEDING_SIDES, "哺乳侧")
    if not ok:
        return None, err

    # 备注允许主动清空，所以不能用 pick（空串会被当成「没传」）
    ok, note, err = validate_text_length(data.get("note", src.get("note")), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return None, err
    out["note"] = note if note is not None else ""

    ok, left_dur, err = validate_seconds(pick("left_duration"), "左侧哺乳时长")
    if not ok:
        return None, err
    ok, right_dur, err = validate_seconds(pick("right_duration"), "右侧哺乳时长")
    if not ok:
        return None, err
    # 哺乳侧与左右侧时长只属于亲喂（breast/mixed）。编辑表单是整份回传的：
    # 把「母乳（左 5 分钟）」改成「配方奶」后，隐藏掉的旧侧别/旧计时值仍会提交上来；
    # 不按新类型归一化，列表会显示「配方奶（左 5分钟）」，前端统计还会把这段
    # 算进「亲喂时长」。与照护改类型同一条规则：类型决定字段，残留清空。
    # （bottle_breast 按约定也「无哺乳侧/亲喂时长」，同样清）
    if feeding_type not in ("breast", "mixed"):
        side = None
        left_dur = None
        right_dur = None
    out["side"] = side or None                          # 空串 → NULL
    out["left_duration"] = left_dur
    out["right_duration"] = right_dur

    # 只计了左右侧时长、没填结束时间 → 补一个结束时间，这样单次总时长不会丢
    if not out["end_time"] and (left_dur or right_dur):
        total_sec = (left_dur or 0) + (right_dur or 0)
        start_dt = datetime.datetime.strptime(start_time, "%Y-%m-%d %H:%M:%S")
        out["end_time"] = (start_dt + datetime.timedelta(seconds=total_sec)).strftime("%Y-%m-%d %H:%M:%S")

    return out, None


@bp.route("/api/babies/<int:baby_id>/feeding", methods=["POST"])
def add_feeding_record(baby_id):
    """添加喂奶记录"""
    data = json_body()
    clean, err = _clean_feeding_payload(data)
    if err:
        return jsonify({"success": False, "message": err}), 400

    db = get_db()
    cur = db.execute(
        """INSERT INTO feeding_records (baby_id, start_time, end_time, feeding_type, amount, side, note, left_duration, right_duration, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, clean["start_time"], clean["end_time"], clean["feeding_type"], clean["amount"],
         clean["side"], clean["note"], clean["left_duration"], clean["right_duration"],
         normalize_author(data)),
    )
    db.commit()
    emit_record_event("feeding_records", cur.lastrowid)
    return jsonify({"success": True, "message": "记录已添加", "id": cur.lastrowid, "data": clean})


@bp.route("/api/babies/<int:baby_id>/feeding", methods=["GET"])
def list_feeding_records(baby_id):
    """获取喂奶记录列表（支持 start/end 按日期筛选，limit 控制条数）"""
    db = get_db()
    # start/end 是日期过滤：必须过 validate_date 归一化。
    # 以前直接 start[:10] 字符串比较：传 start=zzz 不报错，只是「什么都比不过」
    # → 200 + 空数组，界面显示「暂无记录」——家长会以为自己记的东西丢了。
    ok, start, err = validate_date(request.args.get("start"), "开始日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, end, err = validate_date(request.args.get("end"), "结束日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    query = "SELECT * FROM feeding_records WHERE baby_id = ?"
    params = [baby_id]
    if start:
        # 直接按时间列比较（走 (baby_id, start_time) 索引）：start 是纯日期，
        # 字符串上 'YYYY-MM-DD' <= 'YYYY-MM-DD HH:MM:SS' 恒成立，当天不会漏
        query += " AND start_time >= ?"
        params.append(start)
    if end:
        # 上界用「次日零点」而不是 'YYYY-MM-DD 23:59:59'：历史脏数据里带 T 的
        # 当天下午记录（'2026-06-01T15:30'）按字符串比 '2026-06-01 23:59:59' 更大，
        # 会被上界漏掉（verify_feeding_fixes 第 7 节真踩过）。
        # '< 次日' 同时对空格/带 T 两种写法成立，且仍可走 (baby_id, start_time) 索引。
        query += " AND start_time < ?"
        params.append((datetime.date.fromisoformat(end) + datetime.timedelta(days=1)).isoformat())

    # 排序直接按时间列：库内格式由写入端统一成 'YYYY-MM-DD HH:MM:SS'
    # （启动清洗 + verify_time_normalization 门禁盯着），再套 replace() 会让
    # SQLite 用不上 (baby_id, 时间列) 索引，首屏每次都要全表扫再排序。
    query += " ORDER BY start_time DESC"

    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 500))
    query += " LIMIT ?"
    params.append(limit)

    rows = db.execute(query, params).fetchall()
    # `*_iso`：带时区 ISO8601（Home Assistant 的 TIMESTAMP 传感器消费），
    # 原始 naive 列原样保留，前端不受影响
    return jsonify({"success": True, "data": add_local_iso([dict(r) for r in rows], "start_time", "end_time")})


@bp.route("/api/babies/<int:baby_id>/feedings", methods=["GET"])
def list_feeding_records_plural(baby_id):
    """获取喂奶记录列表（复数形式，兼容前端）"""
    return list_feeding_records(baby_id)


@bp.route("/api/feeding/<int:record_id>", methods=["DELETE"])
def delete_feeding_record(record_id):
    """删除喂奶记录"""
    db = get_db()
    cur = db.execute("DELETE FROM feeding_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/feeding/<int:record_id>", methods=["GET"])
def get_feeding_record(baby_id, record_id):
    """获取单条喂奶记录"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM feeding_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/feeding/<int:record_id>", methods=["PUT"])
def update_feeding_record(baby_id, record_id):
    """更新喂奶记录（部分更新：没传的字段保持原值）"""
    data = json_body()
    db = get_db()
    row = db.execute(
        "SELECT * FROM feeding_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404

    clean, err = _clean_feeding_payload(data, existing=dict(row))
    if err:
        return jsonify({"success": False, "message": err}), 400

    db.execute(
        """UPDATE feeding_records
           SET start_time=?, end_time=?, feeding_type=?, amount=?, side=?, note=?,
               left_duration=?, right_duration=?
           WHERE id=? AND baby_id=?""",
        (clean["start_time"], clean["end_time"], clean["feeding_type"], clean["amount"],
         clean["side"], clean["note"], clean["left_duration"], clean["right_duration"],
         record_id, baby_id),
    )
    db.commit()
    return jsonify({"success": True, "message": "已更新", "data": clean})


@bp.route("/api/babies/<int:baby_id>/feeding/stats", methods=["GET"])
def get_feeding_stats(baby_id):
    """获取喂奶统计。

    兼容约定：today / week 仍是「按类型分组」的字典（老前端按 Object.keys 遍历），
    汇总值放在 today_total / week_total，避免把汇总 key 混进类型字典里。
    """
    db = get_db()
    today = datetime.date.today().strftime("%Y-%m-%d")
    week_start = (datetime.date.today() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")

    def _aggregate(since_date):
        rows = db.execute(
            """SELECT feeding_type,
                      COUNT(*) AS count,
                      COALESCE(SUM(amount), 0) AS amount,
                      COALESCE(SUM(COALESCE(left_duration, 0) + COALESCE(right_duration, 0)), 0) AS seconds
               FROM feeding_records
               WHERE baby_id = ? AND substr(start_time, 1, 10) >= ?
               GROUP BY feeding_type""",
            (baby_id, since_date),
        ).fetchall()
        by_type = {
            r["feeding_type"]: {"count": r["count"], "amount": r["amount"], "seconds": r["seconds"]}
            for r in rows
        }
        # bottle_ml 只统计「能按毫升理解」的瓶喂/混合/瓶喂母乳，别把辅食克数混进 ml。
        # bottle_breast（瓶喂母乳）也是真奶量，必须计入。
        bottle_ml = (
            by_type.get("bottle", {}).get("amount", 0)
            + by_type.get("bottle_breast", {}).get("amount", 0)
            + by_type.get("mixed", {}).get("amount", 0)
        )
        solid_g = by_type.get("solid", {}).get("amount", 0)
        total = {
            "count": sum(v["count"] for v in by_type.values()),
            # amount 保留：兼容老前端「总量」；新前端请用 bottle_ml / solid_g
            "amount": round(sum(v["amount"] for v in by_type.values()), 1),
            "bottle_ml": round(bottle_ml, 1),
            "solid_g": round(solid_g, 1),
            "breast_seconds": by_type.get("breast", {}).get("seconds", 0)
            + by_type.get("mixed", {}).get("seconds", 0),
        }
        return by_type, total

    today_by_type, today_total = _aggregate(today)
    week_by_type, week_total = _aggregate(week_start)

    # 上次喂奶 + 距今天数
    last_row = db.execute(
        "SELECT start_time FROM feeding_records WHERE baby_id = ? "
        "ORDER BY start_time DESC LIMIT 1",
        (baby_id,),
    ).fetchone()
    last_time = last_row["start_time"] if last_row else None
    minutes_since_last = None
    if last_time:
        last_dt = _parse_dt(last_time)
        if last_dt:
            # 负数 = 记了未来的时间，前端会显示成 '--'，不在这里偷偷抹平
            minutes_since_last = int((datetime.datetime.now() - last_dt).total_seconds() // 60)

    # 平均喂奶间隔（近 7 天，只算 12 小时内的相邻间隔）
    recent = db.execute(
        "SELECT start_time FROM feeding_records WHERE baby_id = ? AND substr(start_time, 1, 10) >= ? "
        "ORDER BY start_time",
        (baby_id, week_start),
    ).fetchall()
    stamps = []
    for r in recent:
        dt = _parse_dt(r["start_time"])
        if dt:
            stamps.append(dt)
    gaps = []
    for prev, nxt in zip(stamps, stamps[1:]):
        gap = (nxt - prev).total_seconds() / 60
        if 0 < gap <= _MAX_GAP_MINUTES:
            gaps.append(gap)
    avg_interval = int(round(sum(gaps) / len(gaps))) if gaps else None

    # 预计下次喂奶时间（有平均间隔才给，避免拿一个拍脑袋的数误导人）
    next_expected = None
    if last_time and avg_interval:
        last_dt = _parse_dt(last_time)
        if last_dt:
            next_expected = (last_dt + datetime.timedelta(minutes=avg_interval)).strftime("%Y-%m-%d %H:%M:%S")

    return jsonify({"success": True, "data": {
        "today": today_by_type,
        "today_total": today_total,
        "week": week_by_type,
        "week_total": week_total,
        "last_time": last_time,
        "minutes_since_last": minutes_since_last,
        "avg_interval_minutes": avg_interval,
        "next_expected": next_expected,
    }})


@bp.route("/api/babies/<int:baby_id>/feeding/report", methods=["GET"])
def get_feeding_report(baby_id):
    """喂养报表（服务端聚合，不依赖明细列表）。

    ⚠ 为什么不能在前端用 /feedings 自己算：
      列表接口默认 limit=100（上限 500），30 天按每天 8~12 次就是 240~360 条，
      报表会被悄悄截成「最近 100 条」——次数、奶量、日均、图表全部偏小，
      而界面看不出任何异常（这正是家长的「我这周喂得少？」误判来源）。
      聚合放服务端：一次 GROUP BY 拿全区间，条数不影响正确性。

    口径（与首页 / 周期报告 / 月汇总一致）：
      · 奶量 milk_ml 只取 MILK_FEEDING_TYPES（奶量白名单单一真值源）；
        solid 是**克**，单独进 solid_g，任何 ml 数字里都不得混入；
      · 次数 / 活跃天数统计全部喂养记录（含辅食）；
      · 日均分母 = 有记录的天数（days_counted），不是窗口天数 ——
        「记了 5 天、空 25 天」按 30 除会把日均压成 1/6，看着像宝宝吃得少；
      · 环比取紧邻的**等长**上期，上期为 0 时返回 None（前端显示「上期无记录」）。
    """
    db = get_db()
    try:
        start_d, end_d = resolve_report_window(
            request.args.get("start"), request.args.get("end"))
    except ReportWindowError as err:
        return jsonify({"success": False, "message": str(err)}), 400

    span = (end_d - start_d).days + 1
    prev_start_d, prev_end_d = previous_window(start_d, end_d)

    # 奶量白名单从 validators 派生，不在这里另抄一份（见 verify_milk_amount_units）
    milk_sql = "(" + ",".join("'%s'" % t for t in sorted(MILK_FEEDING_TYPES)) + ")"

    def _window(s_d, e_d):
        """一个闭区间的喂养汇总。"""
        lo = s_d.isoformat()
        hi = (e_d + datetime.timedelta(days=1)).isoformat()

        rows = db.execute(
            f"""SELECT feeding_type,
                       COUNT(*) AS count,
                       COALESCE(SUM(amount), 0) AS amount,
                       COALESCE(SUM(COALESCE(left_duration, 0) + COALESCE(right_duration, 0)), 0) AS seconds,
                       COALESCE(SUM(CASE WHEN amount > 0 THEN 1 ELSE 0 END), 0) AS amount_count
                FROM feeding_records
                WHERE baby_id = ? AND start_time >= ? AND start_time < ?
                GROUP BY feeding_type""",
            (baby_id, lo, hi),
        ).fetchall()

        by_type = {}
        for r in rows:
            by_type[r["feeding_type"]] = {
                "count": int(r["count"] or 0),
                "amount": round(float(r["amount"] or 0), 1),
                "seconds": int(r["seconds"] or 0),
                "amount_count": int(r["amount_count"] or 0),
            }

        milk = {t: v for t, v in by_type.items() if t in MILK_FEEDING_TYPES}
        milk_ml = round(sum(v["amount"] for v in milk.values()), 1)
        milk_feed_count = sum(v["amount_count"] for v in milk.values())
        solid_g = round(by_type.get("solid", {}).get("amount", 0), 1)
        breast_seconds = (
            by_type.get("breast", {}).get("seconds", 0)
            + by_type.get("mixed", {}).get("seconds", 0)
        )
        total_count = sum(v["count"] for v in by_type.values())

        daily_rows = db.execute(
            f"""SELECT substr(start_time, 1, 10) AS d,
                       COUNT(*) AS c,
                       COALESCE(SUM(CASE WHEN feeding_type IN {milk_sql} THEN amount END), 0) AS ml,
                       COALESCE(SUM(CASE WHEN feeding_type = 'solid' THEN amount END), 0) AS g,
                       COALESCE(SUM(CASE WHEN feeding_type IN ('breast', 'mixed') THEN
                            COALESCE(left_duration, 0) + COALESCE(right_duration, 0) END), 0) AS sec
                FROM feeding_records
                WHERE baby_id = ? AND start_time >= ? AND start_time < ?
                GROUP BY d""",
            (baby_id, lo, hi),
        ).fetchall()
        daily_map = {r["d"]: r for r in daily_rows}

        # 逐日序列定长：没有记录的那天补 0（前端靠「全 0」判无数据）
        daily = []
        active_days = 0
        for day in iter_days(s_d, e_d):
            key = day.isoformat()
            r = daily_map.get(key)
            if r and int(r["c"] or 0) > 0:
                active_days += 1
                daily.append({
                    "date": key,
                    "count": int(r["c"] or 0),
                    "milk_ml": round(float(r["ml"] or 0), 1),
                    "solid_g": round(float(r["g"] or 0), 1),
                    "breast_seconds": int(r["sec"] or 0),
                })
            else:
                daily.append({"date": key, "count": 0,
                              "milk_ml": 0.0, "solid_g": 0.0, "breast_seconds": 0})

        # 平均喂奶间隔：与 /feeding/stats 同一条规则，只算 12h 内的相邻间隔
        #（隔夜空档不是「喂养节奏」，算进去会把间隔翻几倍）
        stamps = []
        for r in db.execute(
            "SELECT start_time FROM feeding_records WHERE baby_id = ?"
            " AND start_time >= ? AND start_time < ? ORDER BY start_time",
            (baby_id, lo, hi),
        ).fetchall():
            dt = _parse_dt(r["start_time"])
            if dt:
                stamps.append(dt)
        gaps = []
        for prev, nxt in zip(stamps, stamps[1:]):
            gap = (nxt - prev).total_seconds() / 60
            if 0 < gap <= _MAX_GAP_MINUTES:
                gaps.append(gap)
        avg_interval = int(round(sum(gaps) / len(gaps))) if gaps else None

        return {
            "start": s_d.isoformat(),
            "end": e_d.isoformat(),
            "days": (e_d - s_d).days + 1,
            "count": total_count,
            "days_counted": active_days,
            "by_type": by_type,
            "milk_ml": milk_ml,
            "solid_g": solid_g,
            "breast_seconds": int(breast_seconds),
            "milk_feed_count": milk_feed_count,
            "avg_bottle_ml": round(milk_ml / milk_feed_count, 1) if milk_feed_count else None,
            "avg_count_per_day": round(total_count / active_days, 1) if active_days else 0,
            "avg_ml_per_day": round(milk_ml / active_days, 1) if active_days else 0,
            "avg_interval_minutes": avg_interval,
            "last_time": stamps[-1].strftime("%Y-%m-%d %H:%M:%S") if stamps else None,
            "daily": daily,
        }

    current = _window(start_d, end_d)
    previous = _window(prev_start_d, prev_end_d)

    current["previous"] = {
        "start": previous["start"],
        "end": previous["end"],
        "count": previous["count"],
        "days_counted": previous["days_counted"],
        "milk_ml": previous["milk_ml"],
        "solid_g": previous["solid_g"],
        "avg_ml_per_day": previous["avg_ml_per_day"],
        "avg_count_per_day": previous["avg_count_per_day"],
    }
    # 环比：ml 与次数各一条；上期无记录 → None（前端写「上期无记录」，不能写 0%）
    current["change"] = {
        "milk_ml_pct": ratio_change(current["milk_ml"], previous["milk_ml"]),
        "count_pct": ratio_change(current["count"], previous["count"]),
    }
    current["window_days"] = span
    return jsonify({"success": True, "data": current})


@bp.route("/api/babies/<int:baby_id>/pumping", methods=["POST"])
def add_pumping_record(baby_id):
    """添加吸奶记录"""
    data = json_body()
    if not data.get("pump_time"):
        return jsonify({"success": False, "message": "请填写吸奶时间"}), 400

    ok, pump_time, err = validate_record_time(data.get("pump_time"), "吸奶时间")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 校验数值字段
    ok, left, err = validate_amount(data.get("left_amount"), "左侧奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    ok, right, err = validate_amount(data.get("right_amount"), "右侧奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    ok, total, err = validate_amount(data.get("total_amount"), "总奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    ok, duration, err = validate_duration(data.get("duration_minutes"), "吸奶时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 左右侧计时时长（秒），由前端计时器提供，可独立/双侧同时
    ok, left_dur, err = validate_seconds(data.get("left_duration"), "左侧时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, right_dur, err = validate_seconds(data.get("right_duration"), "右侧时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 计算总奶量
    if total is None and (left is not None or right is not None):
        total = (left or 0) + (right or 0)

    # 仅计时未填总时长时，用左右侧秒数之和折算总分钟数
    if duration is None and (left_dur or right_dur):
        duration = round(((left_dur or 0) + (right_dur or 0)) / 60)

    # 校验文本长度
    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 侧别/吸奶方式走枚举：传 list 直接绑 sqlite 会 500，野串会让统计分组出现新类型
    ok, side, err = validate_enum(data.get("side"), VALID_FEEDING_SIDES, "吸奶侧别")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, pump_type, err = validate_enum(data.get("pump_type"), VALID_PUMP_TYPES, "吸奶方式")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    db = get_db()
    cur = db.execute(
        """INSERT INTO pumping_records (baby_id, pump_time, duration_minutes, left_amount, right_amount, total_amount, pump_type, side, left_duration, right_duration, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, pump_time, duration,
         left, right, total, pump_type, side,
         left_dur, right_dur, note),
    )
    db.commit()
    emit_record_event("pumping_records", cur.lastrowid)
    return jsonify({"success": True, "message": "记录已添加"})


@bp.route("/api/babies/<int:baby_id>/pumping", methods=["GET"])
def list_pumping_records(baby_id):
    """获取吸奶记录列表"""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM pumping_records WHERE baby_id = ? "
        "ORDER BY pump_time DESC LIMIT 100",
        (baby_id,)
    ).fetchall()
    return jsonify({"success": True, "data": [dict(r) for r in rows]})


@bp.route("/api/pumping/<int:record_id>", methods=["DELETE"])
def delete_pumping_record(record_id):
    """删除吸奶记录"""
    db = get_db()
    cur = db.execute("DELETE FROM pumping_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/pumping/<int:record_id>", methods=["GET"])
def get_pumping_record(baby_id, record_id):
    """获取单条吸奶记录（供编辑回显）"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM pumping_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id),
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/pumping/<int:record_id>", methods=["PUT"])
def update_pumping_record(baby_id, record_id):
    """更新吸奶记录"""
    data = json_body()
    db = get_db()
    row = db.execute(
        "SELECT * FROM pumping_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id),
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    old = dict(row)

    ok, pump_time, err = validate_record_time(data.get("pump_time", old.get("pump_time")), "吸奶时间")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    ok, left, err = validate_amount(data.get("left_amount", old.get("left_amount")), "左侧奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, right, err = validate_amount(data.get("right_amount", old.get("right_amount")), "右侧奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, total, err = validate_amount(data.get("total_amount", old.get("total_amount")), "总奶量")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, duration, err = validate_duration(data.get("duration_minutes", old.get("duration_minutes")), "吸奶时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, left_dur, err = validate_seconds(data.get("left_duration", old.get("left_duration")), "左侧时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, right_dur, err = validate_seconds(data.get("right_duration", old.get("right_duration")), "右侧时长")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    if total is None and (left is not None or right is not None):
        total = (left or 0) + (right or 0)
    if duration is None and (left_dur or right_dur):
        duration = round(((left_dur or 0) + (right_dur or 0)) / 60)

    ok, note, err = validate_text_length(data.get("note", old.get("note")), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, side, err = validate_enum(data.get("side", old.get("side")), VALID_FEEDING_SIDES, "吸奶侧别")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, pump_type, err = validate_enum(data.get("pump_type", old.get("pump_type")),
                                       VALID_PUMP_TYPES, "吸奶方式")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    db.execute(
        """UPDATE pumping_records
           SET pump_time=?, pump_type=?, side=?, duration_minutes=?, left_amount=?, right_amount=?,
               total_amount=?, left_duration=?, right_duration=?, note=?
           WHERE id=? AND baby_id=?""",
        (pump_time, pump_type, side or None, duration,
         left, right, total, left_dur, right_dur, note, record_id, baby_id),
    )
    db.commit()
    return jsonify({"success": True, "message": "已更新"})


@bp.route("/api/babies/<int:baby_id>/pumping/stats", methods=["GET"])
def get_pumping_stats(baby_id):
    """获取吸奶统计"""
    db = get_db()
    today = datetime.date.today().strftime("%Y-%m-%d")

    # 今日统计
    today_stat = db.execute(
        """SELECT COUNT(*) as count, COALESCE(SUM(total_amount), 0) as total,
                  COALESCE(SUM(duration_minutes), 0) as duration
           FROM pumping_records WHERE baby_id = ? AND substr(pump_time, 1, 10) = ?""",
        (baby_id, today),
    ).fetchone()

    # 近7天统计
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    week_stat = db.execute(
        """SELECT COUNT(*) as count, COALESCE(SUM(total_amount), 0) as total,
                  COALESCE(SUM(duration_minutes), 0) as duration
           FROM pumping_records WHERE baby_id = ? AND substr(pump_time, 1, 10) >= ?""",
        (baby_id, week_ago),
    ).fetchone()

    return jsonify({"success": True, "data": {
        "today": {"count": today_stat["count"], "amount": today_stat["total"], "duration": today_stat["duration"]},
        "week": {"count": week_stat["count"], "amount": week_stat["total"], "duration": week_stat["duration"]},
    }})
