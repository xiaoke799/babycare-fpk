#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
换尿布记录路由 Blueprint。
提供换尿布记录增删、间隔分析、皮肤状况追踪、报表统计等功能。
"""

import datetime
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, normalize_author, add_local_iso
from notifier.event_outbox import emit_record_event
from blueprints.analytics import _parse_datetime
from validators import (validate_enum, validate_text_length, validate_datetime, validate_record_time, validate_date,
                        VALID_DIAPER_TYPES, NOTE_MAX_LENGTH, NAME_MAX_LENGTH,
                        VALID_STOOL_TEXTURES, VALID_STOOL_AMOUNTS)
from report_utils import (ReportWindowError, resolve_report_window,
                          previous_window, ratio_change)

bp = Blueprint("diaper", __name__)

VALID_SKIN_CONDITIONS = ["normal", "slight_red", "rash", "severe_rash"]
# 便便颜色（与前端下拉、AI 工具的白名单保持一致）
VALID_DIAPER_COLORS = {"black", "brown", "green", "yellow", "other"}


def _validate_diaper_payload(data):
    """校验并归一化换尿布记录的公共字段，返回 (values, error_response)。

    抽出来是因为 POST 与 PUT 的校验完全一样，早期是各写一遍（改一处漏一处的重灾区）。
    """
    ok, diaper_type, err = validate_enum(data["diaper_type"], VALID_DIAPER_TYPES, "尿布类型")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    skin_condition = data.get("skin_condition")
    if skin_condition:
        ok, skin_condition, err = validate_enum(skin_condition, VALID_SKIN_CONDITIONS, "皮肤状况")
        if not ok:
            return None, (jsonify({"success": False, "message": err}), 400)

    # 便便颜色此前没校验，随手传个 "purple" 也会入库，前端只能显示成原文
    color = data.get("color")
    if color:
        ok, color, err = validate_enum(color, VALID_DIAPER_COLORS, "便便颜色")
        if not ok:
            return None, (jsonify({"success": False, "message": err}), 400)

    # 时间归一化：前端 datetime-local 给的是 '2026-09-16T08:00'，
    # 与库里的 'YYYY-MM-DD HH:MM:SS' 混存会让按时间范围筛选与排序出问题
    ok, change_time, err = validate_record_time(data.get("change_time"), "换尿布时间")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    # 大便性状/量：只对 dirty/both 有意义（只有大便才有性状），别类型归一化清空
    texture = data.get("stool_texture")
    if texture and diaper_type in ("dirty", "both"):
        ok, texture, err = validate_enum(texture, VALID_STOOL_TEXTURES, "大便性状")
        if not ok:
            return None, (jsonify({"success": False, "message": err}), 400)
    else:
        texture = None
    amount = data.get("stool_amount")
    if amount and diaper_type in ("dirty", "both"):
        ok, amount, err = validate_enum(amount, VALID_STOOL_AMOUNTS, "大便量")
        if not ok:
            return None, (jsonify({"success": False, "message": err}), 400)
    else:
        amount = None

    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)
    ok, brand, err = validate_text_length(data.get("brand"), NAME_MAX_LENGTH, "尿布品牌")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    return (change_time, diaper_type, color, skin_condition, texture, amount,
            brand, note), None


@bp.route("/api/babies/<int:baby_id>/diaper", methods=["POST"])
def add_diaper_record(baby_id):
    """添加换尿布记录"""
    data = json_body()
    if not data.get("change_time") or not data.get("diaper_type"):
        return jsonify({"success": False, "message": "请填写时间和类型"}), 400

    values, err_resp = _validate_diaper_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    cur = db.execute(
        """INSERT INTO diaper_records
           (baby_id, change_time, diaper_type, color, skin_condition,
            stool_texture, stool_amount, brand, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id,) + tuple(values) + (normalize_author(data),),
    )
    db.commit()
    emit_record_event("diaper_records", cur.lastrowid)
    return jsonify({"success": True, "message": "记录已添加"})


@bp.route("/api/babies/<int:baby_id>/diaper", methods=["GET"])
def list_diaper_records(baby_id):
    """获取换尿布记录列表"""
    db = get_db()
    # 非法日期参数必须 400（否则 200 空数组像「记录没了」）
    ok, start, err = validate_date(request.args.get("start"), "开始日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, end, err = validate_date(request.args.get("end"), "结束日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    query = "SELECT * FROM diaper_records WHERE baby_id = ?"
    params = [baby_id]
    if start:
        query += " AND change_time >= ?"
        params.append(start)
    if end:
        # end 已归一化成纯日期；上界用次日零点（兼容历史带 T 的时间，且不破索引）
        query += " AND change_time < ?"
        params.append((datetime.date.fromisoformat(end) + datetime.timedelta(days=1)).isoformat())
    # 分页：早期死写 LIMIT 100 —— 换尿布一天好几次，一周多就把列表占满，
    # 更早的记录在页面上直接"消失"，统计也跟着偏。现在默认取最近 500 条并返回 total，
    # 需要更早的可传 limit/offset 翻页。
    query += " ORDER BY change_time DESC"
    total = db.execute(
        "SELECT COUNT(*) FROM diaper_records WHERE baby_id = ?"
        + (" AND change_time >= ?" if start else "")
        + (" AND change_time <= ?" if end else ""),
        params,
    ).fetchone()[0]
    try:
        limit = int(request.args.get("limit", 500))
    except (TypeError, ValueError):
        limit = 500
    limit = max(1, min(limit, 2000))
    # 超大 offset（如 999999999999999999999）超过 SQLite INTEGER 上限，绑定即抛
    # OverflowError/InterfaceError ⇒ 500。翻页偏移封顶（超过总量本来也只会返回空页）。
    offset = min(max(request.args.get("offset", type=int) or 0, 0), 1_000_000)
    query += " LIMIT ? OFFSET ?"
    rows = db.execute(query, params + [limit, offset]).fetchall()
    return jsonify({
        "success": True,
        # `*_iso`：带时区 ISO8601（HA TIMESTAMP 传感器消费），原始 naive 列原样保留
        "data": add_local_iso([dict(r) for r in rows], "change_time"),
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < total,
    })


@bp.route("/api/babies/<int:baby_id>/diapers", methods=["GET"])
def list_diaper_records_plural(baby_id):
    """获取换尿布记录列表（复数形式，兼容前端）"""
    return list_diaper_records(baby_id)


@bp.route("/api/diaper/<int:record_id>", methods=["DELETE"])
def delete_diaper_record(record_id):
    """删除换尿布记录（不存在的 id 返回 404，不再「提示已删除但什么都没删」）"""
    db = get_db()
    cur = db.execute("DELETE FROM diaper_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/diaper/<int:record_id>", methods=["GET"])
def get_diaper_record(baby_id, record_id):
    """按 ID 获取单条换尿布记录（编辑回显用）"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM diaper_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id),
    ).fetchone()
    if row is None:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/diaper/<int:record_id>", methods=["PUT"])
def update_diaper_record(baby_id, record_id):
    """更新换尿布记录"""
    data = json_body()
    if not data.get("change_time") or not data.get("diaper_type"):
        return jsonify({"success": False, "message": "请填写时间和类型"}), 400

    values, err_resp = _validate_diaper_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    cur = db.execute(
        """UPDATE diaper_records
           SET change_time = ?, diaper_type = ?, color = ?, skin_condition = ?,
               stool_texture = ?, stool_amount = ?, brand = ?, note = ?
           WHERE id = ? AND baby_id = ?""",
        tuple(values) + (record_id, baby_id),
    )
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    db.commit()
    return jsonify({"success": True, "message": "已更新"})


@bp.route("/api/babies/<int:baby_id>/diaper/interval-analysis", methods=["GET"])
def get_diaper_interval_analysis(baby_id):
    """分析换尿布间隔规律"""
    db = get_db()
    # 获取最近7天的换尿布记录
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    records = db.execute(
        """SELECT * FROM diaper_records
           WHERE baby_id = ? AND date(change_time) >= ?
           ORDER BY change_time ASC""",
        (baby_id, week_ago),
    ).fetchall()

    if len(records) < 2:
        return jsonify({"success": True, "data": None, "message": "需要至少2条记录才能分析"})

    # 计算间隔
    intervals = []
    wet_intervals = []
    dirty_intervals = []

    for i in range(1, len(records)):
        prev_time = _parse_datetime(records[i - 1]["change_time"])
        curr_time = _parse_datetime(records[i]["change_time"])
        if prev_time is None or curr_time is None:
            continue
        interval_minutes = (curr_time - prev_time).total_seconds() / 60

        # 只统计合理间隔（排除睡眠时段超过4小时的情况）
        if interval_minutes < 240:
            intervals.append(interval_minutes)
            if records[i]["diaper_type"] == "wet":
                wet_intervals.append(interval_minutes)
            elif records[i]["diaper_type"] in ("dirty", "both"):
                dirty_intervals.append(interval_minutes)

    if not intervals:
        return jsonify({"success": True, "data": None, "message": "暂无有效间隔数据"})

    avg_interval = sum(intervals) / len(intervals)
    min_interval = min(intervals)
    max_interval = max(intervals)

    # 今日统计
    today = datetime.date.today().strftime("%Y-%m-%d")
    today_count = db.execute(
        "SELECT COUNT(*) FROM diaper_records WHERE baby_id = ? AND date(change_time) = ?",
        (baby_id, today),
    ).fetchone()[0]

    # 预测下次换尿布时间
    last_record = records[-1]
    last_time = _parse_datetime(last_record["change_time"])
    if last_time is None:
        last_time = datetime.datetime.now()
    predicted_next = last_time + datetime.timedelta(minutes=avg_interval)

    return jsonify({"success": True, "data": {
        "avg_interval_minutes": round(avg_interval, 1),
        "min_interval_minutes": round(min_interval, 1),
        "max_interval_minutes": round(max_interval, 1),
        "total_records": len(records),
        "today_count": today_count,
        "predicted_next": predicted_next.strftime("%H:%M"),
        "predicted_in_minutes": round((predicted_next - datetime.datetime.now()).total_seconds() / 60),
        "wet_avg": round(sum(wet_intervals) / len(wet_intervals), 1) if wet_intervals else None,
        "dirty_avg": round(sum(dirty_intervals) / len(dirty_intervals), 1) if dirty_intervals else None,
    }})


# ==================== API: 报表统计 ====================

@bp.route("/api/babies/<int:baby_id>/diaper/report", methods=["GET"])
def get_diaper_report(baby_id):
    """获取换尿布报表统计。

    时间窗口与喂养 / 睡眠报表统一走 report_utils（默认最近 30 天，闭区间），
    不再各自写一份「today - 30 天」——三处口径不同步时，报表页三个 tab
    会统计三个不同区间，而页面上看不出差别。
    """
    db = get_db()

    try:
        start_d, end_d = resolve_report_window(
            request.args.get("start"), request.args.get("end"))
    except ReportWindowError as err:
        return jsonify({"success": False, "message": str(err)}), 400
    lo = start_d.isoformat()
    hi = (end_d + datetime.timedelta(days=1)).isoformat()

    # 上期（紧邻、等长）对比：喂养 / 睡眠报表都有「环比上期」，排泄此前没有 ——
    # 同一页三个 tab 两个能看趋势、一个只能看绝对值，家长会以为排泄那页算漏了。
    # 这里只取次数与有记录天数（日均的分母就是它），不必把上期整张报表重算一遍。
    prev_start_d, prev_end_d = previous_window(start_d, end_d)
    prev_row = db.execute(
        """SELECT COUNT(*) AS c, COUNT(DISTINCT substr(change_time, 1, 10)) AS d
           FROM diaper_records
           WHERE baby_id = ? AND change_time >= ? AND change_time < ?""",
        (baby_id, prev_start_d.isoformat(),
         (prev_end_d + datetime.timedelta(days=1)).isoformat()),
    ).fetchone()
    prev_total = int((prev_row["c"] if prev_row else 0) or 0)
    prev_days = int((prev_row["d"] if prev_row else 0) or 0)
    prev_avg = round(prev_total / prev_days, 1) if prev_days else 0
    previous = {
        "start": prev_start_d.isoformat(),
        "end": prev_end_d.isoformat(),
        "total_changes": prev_total,
        "days_counted": prev_days,
        "avg_per_day": prev_avg,
    }


    records = db.execute(
        """SELECT * FROM diaper_records
           WHERE baby_id = ? AND change_time >= ? AND change_time < ?
           ORDER BY change_time ASC""",
        (baby_id, lo, hi),
    ).fetchall()

    if not records:
        return jsonify({"success": True, "data": {
            "start": lo,
            "end": end_d.isoformat(),
            "days": (end_d - start_d).days + 1,
            "total_changes": 0,
            "avg_per_day": 0,
            "days_counted": 0,
            "wet_count": 0,
            "dirty_count": 0,
            "both_count": 0,
            "dry_count": 0,
            "skin_issues": 0,
            "daily_stats": [],
            "color_distribution": {},
            "skin_trend": [],
            "stool_texture_distribution": {},
            "stool_amount_distribution": {},
            "previous": previous,
            "change": {
                "total_pct": ratio_change(0, prev_total),
                "avg_per_day_pct": ratio_change(0, prev_avg),
            },
        }})

    # 基础统计
    total = len(records)
    wet_count = sum(1 for r in records if r["diaper_type"] == "wet")
    dirty_count = sum(1 for r in records if r["diaper_type"] == "dirty")
    both_count = sum(1 for r in records if r["diaper_type"] == "both")
    dry_count = sum(1 for r in records if r["diaper_type"] == "dry")

    # 皮肤问题统计
    skin_issues = sum(1 for r in records if r["skin_condition"] in ("rash", "severe_rash", "slight_red"))

    # 每日统计
    daily_stats = {}
    for r in records:
        date = r["change_time"][:10]
        if date not in daily_stats:
            daily_stats[date] = {"date": date, "wet": 0, "dirty": 0, "both": 0, "dry": 0, "total": 0}
        daily_stats[date][r["diaper_type"] if r["diaper_type"] in daily_stats[date] else "wet"] += 1
        daily_stats[date]["total"] += 1

    daily_list = sorted(daily_stats.values(), key=lambda x: x["date"])

    # 大便颜色分布
    color_dist = {}
    for r in records:
        if r["color"]:
            color_dist[r["color"]] = color_dist.get(r["color"], 0) + 1

    # 皮肤状况趋势
    skin_trend = []
    for r in records:
        if r["skin_condition"]:
            skin_trend.append({"date": r["change_time"][:10], "condition": r["skin_condition"]})

    # 大便性状/量分布（纸质记录本新增列）：家长记性状是为了看趋势，
    # 报表不汇总就白记了。只统计真填了值的记录。
    texture_dist = {}
    amount_dist = {}
    for r in records:
        if r["stool_texture"]:
            texture_dist[r["stool_texture"]] = texture_dist.get(r["stool_texture"], 0) + 1
        if r["stool_amount"]:
            amount_dist[r["stool_amount"]] = amount_dist.get(r["stool_amount"], 0) + 1

    # 计算日均：分母＝「有记录的天数」，不是「首末记录间隔 + 1」。
    # 旧写法 max(span, 1) + 1 在只记一天的宝宝身上最小是 2 —— 8 次记录会被报成日均 4 次；
    # 记录有断档时（记 5 天、空 20 天）也会把没记过的日子算进分母，日均被腰斩。
    # 与 ai_engine 的「有记录天数」口径（第十三轮 _sum_by_active_day）保持一致。
    active_days = len(daily_stats)
    avg_per_day = round(total / active_days, 1) if active_days else 0

    return jsonify({"success": True, "data": {
        "start": lo,
        "end": end_d.isoformat(),
        "days": (end_d - start_d).days + 1,
        "total_changes": total,
        "avg_per_day": avg_per_day,
        "days_counted": active_days,
        "wet_count": wet_count,
        "dirty_count": dirty_count,
        "both_count": both_count,
        "dry_count": dry_count,
        "skin_issues": skin_issues,
        "daily_stats": daily_list,
        "color_distribution": color_dist,
        "skin_trend": skin_trend,
        "stool_texture_distribution": texture_dist,
        "stool_amount_distribution": amount_dist,
        "previous": previous,
        "change": {
            "total_pct": ratio_change(total, prev_total),
            "avg_per_day_pct": ratio_change(avg_per_day, prev_avg),
        },
    }})


# ==================== API: 批量添加 ====================

@bp.route("/api/babies/<int:baby_id>/diaper/batch", methods=["POST"])
def batch_add_diaper_records(baby_id):
    """批量添加换尿布记录。

    ⚠ 本路由与统一批量接口 /api/babies/<id>/batch-records（settings.py）是**同一件事的两个入口**。
    前端已改走统一接口，本路由保留是为兼容外部集成；因此行为必须与统一接口对齐，
    否则从旧入口进来的数据会走一套更松的校验：
      - item 必须是对象（否则 rec.get 直接 AttributeError → 500）；
      - 时间走 validate_datetime 收口（历史写法 'YYYY-MM-DD HH:MM' 无秒也能收，
        且统一归一化成库里约定的 'YYYY-MM-DD HH:MM:SS'）；
      - **一条都没进去不许回 success=True** —— 那会变成"成功添加 0 条记录"的假成功，
        调用方以为存好了，真原因（errors）却永远看不到。
    """
    data = json_body()
    if not data or not isinstance(data.get("records"), list) or not data["records"]:
        return jsonify({"success": False, "message": "请提供记录数据"}), 400

    db = get_db()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    new_ids = []   # 批量新增成功的行 id，commit 后统一 emit 事件（C18）
    errors = []

    for idx, rec in enumerate(data["records"]):
        try:
            if not isinstance(rec, dict):
                raise ValueError("记录格式不正确（每条必须是对象）")
            diaper_type = rec.get("diaper_type")
            if not diaper_type:
                raise ValueError("缺少 diaper_type")
            # 与单条路由同一套校验（_validate_diaper_payload）：此前这里
            # color/skin_condition 裸放行，"purple" 也能入库，前端按颜色
            # 筛选永远查不到；note 无长度上限。批量入口不许比单条松。
            values, err_resp = _validate_diaper_payload({
                "diaper_type": diaper_type,
                "change_time": rec.get("change_time") or now,
                "color": rec.get("color"),
                "skin_condition": rec.get("skin_condition"),
                "stool_texture": rec.get("stool_texture"),
                "stool_amount": rec.get("stool_amount"),
                "brand": rec.get("brand"),
                "note": rec.get("note", ""),
            })
            if err_resp:
                raise ValueError(err_resp[0].get_json().get("message", "参数无效"))
            cur = db.execute(
                """INSERT INTO diaper_records
                   (baby_id, change_time, diaper_type, color, skin_condition,
                    stool_texture, stool_amount, brand, note, author)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (baby_id,) + tuple(values) + (normalize_author(rec),),
            )
            # C18：批量入口同样要 emit（成功一条记一条）；emit 必须在 commit 之后，
            # 它用独立连接回读该行。先攒 id，循环外统一发。
            new_ids.append(cur.lastrowid)
            inserted += 1
        except Exception as e:
            errors.append({"row": idx, "message": str(e)})

    db.commit()
    for _nid in new_ids:
        emit_record_event("diaper_records", _nid)

    if inserted == 0 and errors:
        return jsonify({
            "success": False,
            "message": f"一条都没保存成功：{errors[0]['message']}",
            "count": 0,
            "errors": errors,
        }), 400

    result = {"success": True, "message": f"成功添加 {inserted} 条记录", "count": inserted}
    if errors:
        # 部分失败要说清楚，别让失败行淹没在"成功"里
        result["message"] = f"成功添加 {inserted} 条记录，{len(errors)} 条失败"
        result["errors"] = errors
    return jsonify(result)


# ==================== API: 获取常用品牌 ====================

@bp.route("/api/babies/<int:baby_id>/diaper/brands", methods=["GET"])
def get_diaper_brands(baby_id):
    """获取用户常用的尿布品牌列表"""
    db = get_db()
    rows = db.execute(
        """SELECT brand, COUNT(*) as count FROM diaper_records
           WHERE baby_id = ? AND brand IS NOT NULL AND brand != ''
           GROUP BY brand
           ORDER BY count DESC
           LIMIT 10""",
        (baby_id,),
    ).fetchall()

    return jsonify({
        "success": True,
        "data": [{"brand": r["brand"], "count": r["count"]} for r in rows]
    })
