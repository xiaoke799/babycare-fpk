#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
睡眠记录路由 Blueprint。

时间格式约定与喂奶一致：库里一律 'YYYY-MM-DD HH:MM:SS'。
前端 datetime-local 给 'YYYY-MM-DDTHH:MM'，快捷按钮给 'YYYY-MM-DD HH:MM:SS'，
混存会让按日期范围筛选漏记录（'T' > ' '）。入参走 validate_datetime 归一化。
日期筛选/分组一律按「睡眠日」SLEEP_DAY_EXPR（醒来日，见 sleep_utils）：
23:00→次日 03:00 的整觉归醒来那天，列表与统计同一口径；排序先按睡眠日、
同一天内再按入睡时间倒序（库里格式已统一，不套 replace()）。
"""

import datetime
import math
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, normalize_author, add_local_iso
from notifier.event_outbox import emit_record_event
from validators import (
    validate_enum, validate_text_length, validate_datetime, validate_record_time, parse_datetime,
    validate_date,
    as_flag, VALID_SLEEP_QUALITY, NOTE_MAX_LENGTH,
)
from sleep_utils import SLEEP_DAY_EXPR
from report_utils import (
    ReportWindowError, resolve_report_window, iter_days, previous_window,
    ratio_change,
)

bp = Blueprint("sleep", __name__)

# 小睡判定的默认窗口（拿不到月龄时使用）：6:00–18:00 之间入睡算白天小憩
NAP_START_HOUR = 6
NAP_END_HOUR = 18


def nap_window(age_months=None):
    """按年龄返回"睡着即小睡"的钟点窗口 (start_hour, end_hour)。

    ⚠ 固定 6:00–18:00 的问题：0-6 月龄宝宝白天睡眠占比高、作息未成型，
    18:30 的"黄昏觉"和 5:40 的"清晨觉"都会被判成夜觉 —— 于是"夜间睡眠"被虚增、
    "夜醒次数"被虚减，BISQ 筛查跟着失真。
    反过来，6 月龄以上已经收敛到 2 觉，18:30 之后入睡基本就是夜觉起点，
    窗口若放宽到 19:00，会把真正的夜觉记成小睡，夜间总时长直接少一整段。

    因此分两档，边界取 6 月龄（多数宝宝在 6-9 月龄完成 3 觉→2 觉的收敛）。
    """
    if age_months is None:
        return (NAP_START_HOUR, NAP_END_HOUR)
    if age_months < 6:
        return (6, 19)   # 允许傍晚觉与清晨觉
    return (8, 18)       # 夜间锁定 18:00 之后


def _calc_duration(start_dt, end_dt):
    """算睡眠时长（分钟）。

    起止时间都是完整的「日期 + 时刻」：真正的跨夜记录，结束日期本来就是次日
    （22:00 → 次日 06:00），直接相减即可。
    同一天结束时间早于或等于开始时间，是填反 / 误填：返回 None 由调用方报错，
    绝不自动 +1 天 —— 旧逻辑只看入睡钟点，18:50 → 18:45 会被静默算成
    23 小时 55 分，把当日总睡眠拉到 37 小时以上。
    """
    if not start_dt or not end_dt:
        return None
    try:
        s = datetime.datetime.strptime(start_dt[:19], "%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.strptime(end_dt[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    if e <= s:
        return None
    return int((e - s).total_seconds() // 60)


def _guess_is_nap(start_dt, age_months=None):
    """没显式给 is_nap 时按入睡钟点猜（窗口按月龄分档，见 nap_window）"""
    if not start_dt:
        return None
    try:
        hour = datetime.datetime.strptime(start_dt[:19], "%Y-%m-%d %H:%M:%S").hour
    except (ValueError, TypeError):
        return None
    lo, hi = nap_window(age_months)
    return 1 if lo <= hour < hi else 0


def _baby_age_months(db, baby_id):
    """宝宝当前**已满**月龄（整数，日历月口径）。取不到返回 None（nap_window 回默认窗口）。

    不能再用 days/30.44：小睡窗口的分界是"满 6 个月"，而折算天数在 2、3 月出生的
    孩子身上会差 1~3 天 —— 正好落在窗口分界那几天时，会把 17:30 的黄昏觉判成夜觉。
    """
    import growth_utils
    try:
        row = db.execute("SELECT birthday FROM babies WHERE id = ?", (baby_id,)).fetchone()
    except Exception:
        # 生日列缺失/表结构异常时不影响记录本身，只是退回默认小睡窗口
        return None
    if not row or not row["birthday"]:
        return None
    b = growth_utils.parse_date(row["birthday"])
    if b is None:
        return None
    today = datetime.date.today()
    if today < b:
        return 0
    months = growth_utils.age_months_floor(b, today)
    return 0 if months is None else months


def _clean_sleep_payload(data, existing=None, age_months=None):
    """归一化睡眠入参。返回 (clean_dict, error_message)。

    existing 非空表示「编辑」：本次没传的字段沿用原值，
    避免改个备注就把结束时间、时长、质量抹成 NULL。
    """
    src = existing or {}
    out = {}

    def pick(key, default=None):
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
    out["end_time"] = end_time

    # 时长：传了就用传的；没传、或改了起止时间，就按新的起止重算（含跨夜）。
    # 编辑场景只改结束时间却不重算，会让时长停留在旧值。
    # 结束时间存在时，必须先满足「结束晚于开始」：同一天 18:50→18:45 属于填反，
    # 旧实现静默按次日 +1 天算成 23h55m；这里直接 400，让用户改对时间（跨夜选次日）。
    duration = pick("duration_minutes")
    times_changed = ("start_time" in data) or ("end_time" in data)
    # 编辑时把结束时间清空（改成「进行中」）却没显式给时长：旧的 duration 不能留着 ——
    # 否则会出现「没有结束时间、却仍记着 8 小时」的记录，进行中的睡眠还在往统计里加时长。
    if existing and ("end_time" in data) and not end_time and ("duration_minutes" not in data):
        duration = None
    if end_time:
        computed = _calc_duration(start_time, end_time)
        if computed is None:
            return None, "结束时间必须晚于开始时间；若跨夜，请把结束日期选为次日"
        if duration is None or times_changed:
            duration = computed
    if duration is not None:
        # float("inf") 走 round()/int() 抛的是 OverflowError（不在旧捕获列表里）→ 500；
        # NaN/±inf 都必须当成非法数字拒掉，不能靠区间判断（NaN 比较恒 False 会漏过）
        try:
            duration_f = float(duration)
            if not math.isfinite(duration_f):
                return None, "睡眠时长必须为数字"
            duration = int(round(duration_f))
        except (TypeError, ValueError):
            return None, "睡眠时长必须为数字"
        if duration < 0:
            return None, "睡眠时长不能为负数，请检查结束时间是否早于开始时间"
        if duration > 24 * 60:
            return None, "单次睡眠时长不能超过 24 小时"
    out["duration_minutes"] = duration

    ok, quality, err = validate_enum(pick("sleep_quality"), VALID_SLEEP_QUALITY, "睡眠质量")
    if not ok:
        return None, err
    out["sleep_quality"] = quality

    # is_nap：显式给就用（0/1），没给按入睡时间猜。
    # 乱值必须拒绝而不是静默退回猜测：以前 int(['x']) 被 except 吞掉 ⇒ 用户显式
    # 标的「小憩/夜觉」被猜成另一个值，200 保存成功但统计口径变了。
    is_nap = pick("is_nap")
    if is_nap is None:
        is_nap = _guess_is_nap(start_time, age_months)
    else:
        ok, is_nap, err = as_flag(is_nap, "白天小憩标记")
        if not ok:
            return None, err
    out["is_nap"] = is_nap

    ok, note, err = validate_text_length(data.get("note", src.get("note")), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return None, err
    out["note"] = note if note is not None else ""

    return out, None


@bp.route("/api/babies/<int:baby_id>/sleep", methods=["POST"])
def add_sleep_record(baby_id):
    """添加睡眠记录"""
    data = json_body()
    db = get_db()
    clean, err = _clean_sleep_payload(data, age_months=_baby_age_months(db, baby_id))
    if err:
        return jsonify({"success": False, "message": err}), 400

    cur = db.execute(
        """INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, clean["start_time"], clean["end_time"], clean["duration_minutes"],
         clean["sleep_quality"], clean["is_nap"], clean["note"], normalize_author(data)),
    )
    db.commit()
    emit_record_event("sleep_records", cur.lastrowid)
    return jsonify({"success": True, "message": "记录已添加", "id": cur.lastrowid})


@bp.route("/api/babies/<int:baby_id>/sleep", methods=["GET"])
def list_sleep_records(baby_id):
    """获取睡眠记录列表（支持 start/end 按日期筛选）"""
    db = get_db()
    # 同 feeding：非法日期参数必须 400，不能 200 空数组冒充「没有记录」
    ok, start, err = validate_date(request.args.get("start"), "开始日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, end, err = validate_date(request.args.get("end"), "结束日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 列表与统计必须同一口径：日期筛选按「睡眠日」（醒来日）而不是 start_time。
    # 否则 23:00→次日 03:00 的整觉会出现在昨天列表里，却被统计算进今天，
    # 用户看到的就是「记录在前一天、时长计入第二天」。sleep_day 一并返回，
    # 前端按它分组，不再自己从 start_time 截日期。
    query = f"SELECT sleep_records.*, {SLEEP_DAY_EXPR} AS sleep_day FROM sleep_records WHERE baby_id = ?"
    params = [baby_id]
    if start:
        query += f" AND {SLEEP_DAY_EXPR} >= ?"
        params.append(start)
    if end:
        # 睡眠日是纯日期，结束日直接闭区间即可；无需再推到次日零点
        query += f" AND {SLEEP_DAY_EXPR} <= ?"
        params.append(end)

    # 排序：先按睡眠日倒序分组，同一天内再按入睡时间倒序。
    # 库内格式由写入端统一成 'YYYY-MM-DD HH:MM:SS'（启动清洗 +
    # verify_time_normalization 门禁盯着），不要套 replace()，否则用不上索引。
    query += " ORDER BY sleep_day DESC, start_time DESC"

    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, 500))
    query += " LIMIT ?"
    params.append(limit)

    rows = db.execute(query, params).fetchall()
    # `*_iso`：带时区 ISO8601（HA TIMESTAMP 传感器消费），原始 naive 列原样保留
    return jsonify({"success": True, "data": add_local_iso([dict(r) for r in rows], "start_time", "end_time")})


@bp.route("/api/sleep/<int:record_id>", methods=["DELETE"])
def delete_sleep_record(record_id):
    """删除睡眠记录"""
    db = get_db()
    cur = db.execute("DELETE FROM sleep_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/sleep/report", methods=["GET"])
def get_sleep_report(baby_id):
    """睡眠报表（服务端聚合，不依赖明细列表）。

    ⚠ 列表接口默认 limit=100：0-1 岁一天睡 8~12 段，30 天 240~360 段，
      报表只算最近 100 段 —— 总时长偏小、日均偏小、趋势图只剩十来天。

    口径：
      · 按「睡眠日」SLEEP_DAY_EXPR 归日（醒来日），与列表 / 首页 / 周期报告一致；
      · 只统计 duration_minutes > 0 的记录（负数/0 是脏数据，不能拉低平均，
        也不能把「总睡眠 -20h」这种结论画上页面）；异常条数单独回传，
        前端要能提示「N 条时长异常，未计入」；
      · 日均分母 = 有记录的天数（days_counted）；
      · is_nap=1 是白天小憩，其余按夜间睡眠统计（与记录页一致）。
    """
    db = get_db()
    try:
        start_d, end_d = resolve_report_window(
            request.args.get("start"), request.args.get("end"))
    except ReportWindowError as err:
        return jsonify({"success": False, "message": str(err)}), 400

    span = (end_d - start_d).days + 1
    prev_start_d, prev_end_d = previous_window(start_d, end_d)

    def _window(s_d, e_d):
        lo, hi = s_d.isoformat(), (e_d + datetime.timedelta(days=1)).isoformat()

        rows = db.execute(
            f"""SELECT {SLEEP_DAY_EXPR} AS d,
                       COUNT(*) AS sessions,
                       COALESCE(SUM(CASE WHEN duration_minutes > 0 THEN duration_minutes END), 0) AS minutes,
                       COALESCE(SUM(CASE WHEN duration_minutes > 0 AND is_nap = 1 THEN duration_minutes END), 0) AS nap_minutes,
                       COALESCE(SUM(CASE WHEN duration_minutes > 0 AND COALESCE(is_nap, 0) = 0 THEN duration_minutes END), 0) AS night_minutes,
                       COALESCE(SUM(CASE WHEN is_nap = 1 THEN 1 ELSE 0 END), 0) AS nap_sessions,
                       COALESCE(SUM(CASE WHEN duration_minutes > 0 THEN 1 ELSE 0 END), 0) AS valid_sessions,
                       COALESCE(SUM(CASE WHEN duration_minutes IS NULL OR duration_minutes <= 0 THEN 1 ELSE 0 END), 0) AS invalid_sessions
                FROM sleep_records
                WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?
                GROUP BY d""",
            (baby_id, lo, hi),
        ).fetchall()
        day_map = {r["d"]: r for r in rows}

        daily = []
        active_days = 0
        total_minutes = 0
        valid_sessions = 0
        invalid_sessions = 0
        nap_minutes = 0
        night_minutes = 0
        nap_sessions = 0
        for day in iter_days(s_d, e_d):
            key = day.isoformat()
            r = day_map.get(key)
            minutes = int(r["minutes"] or 0) if r else 0
            sessions = int(r["valid_sessions"] or 0) if r else 0
            if r and (int(r["sessions"] or 0) > 0):
                active_days += 1
                total_minutes += minutes
                valid_sessions += sessions
                invalid_sessions += int(r["invalid_sessions"] or 0)
                nap_minutes += int(r["nap_minutes"] or 0)
                night_minutes += int(r["night_minutes"] or 0)
                nap_sessions += int(r["nap_sessions"] or 0)
            daily.append({
                "date": key,
                "minutes": minutes,
                "sessions": sessions,
            })

        # 最长 / 最短只认有效时长（和列表里能看到的正常记录一致）
        stat = db.execute(
            f"""SELECT MAX(duration_minutes) AS longest, MIN(duration_minutes) AS shortest
                FROM sleep_records
                WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?
                  AND duration_minutes > 0""",
            (baby_id, lo, hi),
        ).fetchone()

        return {
            "start": s_d.isoformat(),
            "end": e_d.isoformat(),
            "days": (e_d - s_d).days + 1,
            "total_minutes": int(total_minutes),
            "sessions": int(valid_sessions),
            "days_counted": active_days,
            "invalid_sessions": int(invalid_sessions),
            "avg_session_minutes": int(round(total_minutes / valid_sessions)) if valid_sessions else 0,
            "avg_minutes_per_day": int(round(total_minutes / active_days)) if active_days else 0,
            "longest_minutes": int(stat["longest"]) if stat and stat["longest"] is not None else None,
            "shortest_minutes": int(stat["shortest"]) if stat and stat["shortest"] is not None else None,
            "night_minutes": int(night_minutes),
            "nap_minutes": int(nap_minutes),
            "nap_sessions": int(nap_sessions),
            "daily": daily,
        }

    current = _window(start_d, end_d)
    previous = _window(prev_start_d, prev_end_d)
    current["window_days"] = span
    current["previous"] = {
        "start": previous["start"],
        "end": previous["end"],
        "total_minutes": previous["total_minutes"],
        "sessions": previous["sessions"],
        "days_counted": previous["days_counted"],
        "avg_minutes_per_day": previous["avg_minutes_per_day"],
    }
    current["change"] = {
        "total_minutes_pct": ratio_change(current["total_minutes"], previous["total_minutes"]),
        "avg_minutes_per_day_pct": ratio_change(
            current["avg_minutes_per_day"], previous["avg_minutes_per_day"]),
    }
    return jsonify({"success": True, "data": current})


@bp.route("/api/babies/<int:baby_id>/sleep/<int:record_id>", methods=["GET"])
def get_sleep_record(baby_id, record_id):
    """获取单条睡眠记录"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM sleep_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/sleep/<int:record_id>", methods=["PUT"])
def update_sleep_record(baby_id, record_id):
    """更新睡眠记录（部分更新：没传的字段保持原值）"""
    data = json_body()
    db = get_db()
    row = db.execute(
        "SELECT * FROM sleep_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404

    clean, err = _clean_sleep_payload(
        data, existing=dict(row), age_months=_baby_age_months(db, baby_id)
    )
    if err:
        return jsonify({"success": False, "message": err}), 400

    db.execute(
        """UPDATE sleep_records SET start_time=?, end_time=?, duration_minutes=?, sleep_quality=?, is_nap=?, note=?
           WHERE id=? AND baby_id=?""",
        (clean["start_time"], clean["end_time"], clean["duration_minutes"],
         clean["sleep_quality"], clean["is_nap"], clean["note"], record_id, baby_id)
    )
    db.commit()
    return jsonify({"success": True, "message": "已更新", "data": clean})


@bp.route("/api/babies/<int:baby_id>/sleep/stats", methods=["GET"])
def get_sleep_stats(baby_id):
    """获取睡眠统计（今日 / 近 7 天），避免前端拉全量自己算。

    日归属走 wake-day（sleep_utils.SLEEP_DAY_EXPR）：夜间长觉归醒来日。
    「今日」= 昨夜长觉 + 今日小睡；23:00→次日 03:00 的 4 小时记在今天，不记昨天。
    """
    db = get_db()
    today = datetime.date.today().strftime("%Y-%m-%d")
    week_start = (datetime.date.today() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    day_after_today = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    day_after_week = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    def _agg(day_from, day_to_exclusive):
        """按睡眠日区间 [day_from, day_to_exclusive) 聚合。"""
        rows = db.execute(
            f"""SELECT COUNT(*) AS count,
                      COALESCE(SUM(duration_minutes), 0) AS total,
                      COALESCE(SUM(CASE WHEN is_nap = 1 THEN duration_minutes ELSE 0 END), 0) AS nap,
                      COALESCE(SUM(CASE WHEN COALESCE(is_nap, 0) = 0 THEN duration_minutes ELSE 0 END), 0) AS night,
                      COALESCE(MAX(CASE WHEN COALESCE(is_nap, 0) = 0 THEN duration_minutes ELSE 0 END), 0) AS longest_night
               FROM sleep_records
               WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?""",
            (baby_id, day_from, day_to_exclusive),
        ).fetchone()
        return {
            "count": rows["count"],
            "total_minutes": rows["total"],
            "nap_minutes": rows["nap"],
            "night_minutes": rows["night"],
            "longest_night_minutes": rows["longest_night"],
        }

    last_row = db.execute(
        "SELECT start_time FROM sleep_records WHERE baby_id = ? "
        "ORDER BY start_time DESC LIMIT 1",
        (baby_id,),
    ).fetchone()
    last_time = last_row["start_time"] if last_row else None
    minutes_since_last = None
    if last_time:
        last_dt = parse_datetime(last_time)
        if last_dt:
            # 负数 = 记了未来的时间，前端显示成 '--'，这里不偷偷抹平
            minutes_since_last = int((datetime.datetime.now() - last_dt).total_seconds() // 60)

    # 近 7 天平均：只统计有记录的天，没记录的天不算进去；「有记录的日子」= 睡眠日
    # 只算「记了时长」的睡眠日：一条刚点「夜间睡眠」还没结束的「进行中」记录
    # （duration 为 NULL）不算「这天有睡眠数据」，否则当天总量 0 却进分母，把日均拉低。
    days_with_record = db.execute(
        f"SELECT COUNT(DISTINCT CASE WHEN duration_minutes IS NOT NULL THEN {SLEEP_DAY_EXPR} END) FROM sleep_records "
        f"WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?",
        (baby_id, week_start, day_after_week),
    ).fetchone()[0]
    week = _agg(week_start, day_after_week)
    week["days_with_record"] = days_with_record
    week["avg_minutes"] = round(week["total_minutes"] / days_with_record) if days_with_record else 0

    return jsonify({"success": True, "data": {
        "today": _agg(today, day_after_today),
        "week": week,
        "last_time": last_time,
        "minutes_since_last": minutes_since_last,
        "day_convention": "wake-day",
    }})
