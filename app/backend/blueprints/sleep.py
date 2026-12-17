#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
睡眠记录路由 Blueprint。

时间格式约定与喂奶一致：库里一律 'YYYY-MM-DD HH:MM:SS'。
前端 datetime-local 给 'YYYY-MM-DDTHH:MM'，快捷按钮给 'YYYY-MM-DD HH:MM:SS'，
混存会让按日期范围筛选漏记录（'T' > ' '）。入参走 validate_datetime 归一化，
查询用 substr(start_time,1,10) 比日期、排序直接按 start_time
（库里格式既已统一，排序键再套 replace() 只会让索引失效、首屏全表扫）。
"""

import datetime
import math
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, normalize_author
from validators import (
    validate_enum, validate_text_length, validate_datetime, parse_datetime,
    validate_date,
    as_flag, VALID_SLEEP_QUALITY, NOTE_MAX_LENGTH,
)
from sleep_utils import SLEEP_DAY_EXPR

bp = Blueprint("sleep", __name__)

# 记录里"结束早于开始"时，用来区分「跨夜」与「白天填反」的窗口。
# 只防 10:00→09:00 这种明显填反；不拿来判小睡（见下方 nap_window）。
FILL_ERROR_START_HOUR = 6
FILL_ERROR_END_HOUR = 18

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
    """算睡眠时长（分钟），正确处理跨夜。

    夜里 22:00 睡到次日 06:00，直接相减是 -960 分钟，会把"今日总睡眠"统计拉成负数。
    这里发现 end <= start 就按跨天算（与 ai_tools._sleep_minutes 同一口径）。
    """
    if not start_dt or not end_dt:
        return None
    try:
        s = datetime.datetime.strptime(start_dt[:19], "%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.strptime(end_dt[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    if e == s:
        return 0
    if e < s:
        # 仅晚间入睡允许跨夜 +1 天。白天记录「结束早于开始」多半是填反了，
        # 若一律 +1 天会把 10:00–09:00 静默记成 23 小时睡眠。
        if FILL_ERROR_START_HOUR <= s.hour < FILL_ERROR_END_HOUR:
            return None
        e += datetime.timedelta(days=1)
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

    ok, start_time, err = validate_datetime(pick("start_time"), "开始时间")
    if not ok:
        return None, err
    if not start_time:
        return None, "请填写开始时间"
    out["start_time"] = start_time

    ok, end_time, err = validate_datetime(pick("end_time"), "结束时间")
    if not ok:
        return None, err
    out["end_time"] = end_time

    # 时长：传了就用传的；没传、或改了起止时间，就按新的起止重算（含跨夜）。
    # 编辑场景只改结束时间却不重算，会让时长停留在旧值。
    duration = pick("duration_minutes")
    times_changed = ("start_time" in data) or ("end_time" in data)
    if (duration is None or times_changed) and end_time:
        computed = _calc_duration(start_time, end_time)
        if computed is not None:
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

    query = "SELECT * FROM sleep_records WHERE baby_id = ?"
    params = [baby_id]
    if start:
        query += " AND start_time >= ?"
        params.append(start)
    if end:
        # 同 feeding：用「次日零点」上界，兼容历史带 T 的脏时间且不破索引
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
    return jsonify({"success": True, "data": [dict(r) for r in rows]})


@bp.route("/api/sleep/<int:record_id>", methods=["DELETE"])
def delete_sleep_record(record_id):
    """删除睡眠记录"""
    db = get_db()
    cur = db.execute("DELETE FROM sleep_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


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
    days_with_record = db.execute(
        f"SELECT COUNT(DISTINCT {SLEEP_DAY_EXPR}) FROM sleep_records "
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
