#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
成长记录路由 Blueprint。
提供生长记录增删、生长速度计算等功能。
"""

import datetime
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, row_to_dict, normalize_author, add_local_iso
from notifier.event_outbox import emit_record_event
from validators import (validate_height, validate_weight, validate_bmi,
                        validate_head_circumference, validate_text_length,
                        validate_date, NOTE_MAX_LENGTH)
import growth_utils

bp = Blueprint("growth", __name__)


def _clean_growth_payload(data, existing=None):
    """归一化成长写入入参。返回 (clean_dict, error_message)。

    existing 非空表示「编辑」：本次没传的字段沿用原值——PUT 只改一个备注时，
    原来的写法会把 height/weight 一起抹成 NULL 撞 NOT NULL，报「数据冲突」。
    日期必须过 validate_date：这是纯日期列，「8月20号」原样入库会让
    ORDER BY record_date、WHO 百分位查询全部错位（铁律：写入端必须过闸，含 PUT）。
    """
    src = existing or {}
    out = {}

    if 'record_date' in data or not existing:
        ok, record_date, err = validate_date(data.get('record_date'), '记录日期')
        if not ok:
            return None, err
        if not record_date:
            return None, '请填写记录日期'
        out['record_date'] = record_date
    else:
        out['record_date'] = src.get('record_date')

    def num(key, fn, label):
        if key in data or not existing:
            ok, v, err = fn(data.get(key), label)
            if not ok:
                return None, err
            return v, None
        return src.get(key), None

    height, err = num('height', validate_height, '身高')
    if err:
        return None, err
    out['height'] = height

    weight, err = num('weight', validate_weight, '体重')
    if err:
        return None, err
    out['weight'] = weight

    head_circ, err = num('head_circumference', validate_head_circumference, '头围')
    if err:
        return None, err
    out['head_circumference'] = head_circ

    if 'bmi' in data or not existing:
        bmi = data.get('bmi')
        if bmi is None and out['height'] and out['weight']:
            try:
                h_m = float(out['height']) / 100.0
                bmi = round(float(out['weight']) / (h_m * h_m), 1)
            except (ValueError, ZeroDivisionError):
                bmi = None
        else:
            ok, bmi, err = validate_bmi(bmi, 'BMI')
            if not ok:
                return None, err
        out['bmi'] = bmi
    else:
        out['bmi'] = src.get('bmi')

    if 'note' in data or not existing:
        ok, note, err = validate_text_length(data.get('note'), NOTE_MAX_LENGTH, '备注')
        if not ok:
            return None, err
        out['note'] = note if note is not None else ''
    else:
        out['note'] = src.get('note')

    return out, None


@bp.route("/api/babies/<int:baby_id>/growth", methods=["POST"])
def add_growth_record(baby_id):
    """添加成长记录"""
    data = json_body()
    db = get_db()
    baby = db.execute('SELECT id FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    clean, err = _clean_growth_payload(data)
    if err:
        return jsonify({"success": False, "message": err}), 400

    cur = db.execute(
        """INSERT INTO growth_records (baby_id, record_date, height, weight, head_circumference, bmi, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, clean['record_date'], clean['height'], clean['weight'],
         clean['head_circumference'], clean['bmi'], clean['note'], normalize_author(data)),
    )
    db.commit()
    emit_record_event("growth_records", cur.lastrowid)
    return jsonify({"success": True, "message": "记录已添加"})


@bp.route("/api/babies/<int:baby_id>/growth", methods=["GET"])
def list_growth_records(baby_id):
    """获取成长记录列表"""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 100",
        (baby_id,)
    ).fetchall()
    # `record_date_iso`：带时区 ISO8601（HA TIMESTAMP 传感器消费）；
    # record_date 是纯日期，按当地零点转，原列原样保留
    return jsonify({"success": True, "data": add_local_iso([dict(r) for r in rows], "record_date")})


@bp.route("/api/growth/<int:record_id>", methods=["DELETE"])
def delete_growth_record(record_id):
    """删除成长记录"""
    db = get_db()
    cur = db.execute("DELETE FROM growth_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "成长记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/growth/<int:record_id>", methods=["GET"])
def get_growth_record(baby_id, record_id):
    """获取单条成长记录"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM growth_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/growth/<int:record_id>", methods=["PUT"])
def update_growth_record(baby_id, record_id):
    """更新成长记录"""
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400

    db = get_db()
    # 记录不存在就 404（UPDATE 命中 0 行还回 200 是假成功）
    row = db.execute("SELECT * FROM growth_records WHERE id=? AND baby_id=?",
                     (record_id, baby_id)).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404

    clean, err = _clean_growth_payload(data, existing=dict(row))
    if err:
        return jsonify({"success": False, "message": err}), 400

    db.execute(
        """UPDATE growth_records SET record_date=?, height=?, weight=?, head_circumference=?, bmi=?, note=?
           WHERE id=? AND baby_id=?""",
        (clean['record_date'], clean['height'], clean['weight'], clean['head_circumference'],
         clean['bmi'], clean['note'], record_id, baby_id)
    )
    db.commit()
    return jsonify({"success": True, "message": "已更新"})


@bp.route("/api/babies/<int:baby_id>/growth-velocity", methods=["GET"])
def get_growth_velocity(baby_id):
    """计算生长速度"""
    db = get_db()
    records = db.execute(
        "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date ASC",
        (baby_id,),
    ).fetchall()

    if len(records) < 2:
        return jsonify({"success": True, "data": None, "message": "需要至少2条记录才能计算生长速度"})

    latest = records[-1]
    previous = records[-2]

    # 取宝宝信息以获得分龄评估所需的（纠正）月龄
    baby_row = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    age_months_latest = None
    if baby_row:
        baby_d = row_to_dict(baby_row)
        age_months_latest, _ = growth_utils.corrected_age_months(
            baby_d.get("birthday"), baby_d.get("due_date"), latest["record_date"]
        )

    days_diff = 0
    try:
        latest_date = datetime.datetime.strptime(latest["record_date"], "%Y-%m-%d")
        previous_date = datetime.datetime.strptime(previous["record_date"], "%Y-%m-%d")
        days_diff = (latest_date - previous_date).days
    except (ValueError, TypeError):
        return jsonify({"success": True, "data": None, "message": "记录日期格式错误"})

    if days_diff == 0:
        return jsonify({"success": True, "data": None, "message": "两次记录日期相同"})

    result = {"days_diff": days_diff}

    # 速度一律用**多时点最小二乘**，不再用"末两条相减"。
    # 末两条往往只隔 1~3 天（家长连着量），除出来的是秤的噪声：
    # 家用秤 ±50g，两点差 100g / 2 天 = 50g/天，而婴儿真实速度是 20~35g/天，
    # 于是"增重偏快"和"增重偏慢"会在相邻两天互相翻转。
    # 跨度不足 14 天时只给数值、不给结论（reliable=False）。
    # 各指标的日速与"末两条差"都从这里算；返回片段，由调用处显式写字段。
    # ⚠ 字段名必须是字面量：前端读的是 weight_/height_/head_ 三套前缀，
    #   先前用 f"{metric_key}_velocity" 拼串，既让 head 落成 head_circumference_*
    #   （前端 v.head_velocity 恒 undefined，卡片永不显示），也让字段名静态判据
    #   （verify_field_names 门禁）扫不到、只能报假阳性。
    def _velocity_core(col, scale, assess_fn):
        pts = [(r["record_date"], r[col]) for r in records if r[col]]
        vel = growth_utils.velocity_from_points(pts)
        if not vel:
            return None
        payload = {
            "velocity": round(vel["daily"], 4),                        # kg/天 或 cm/天
            "diff": round(vel["daily"] * vel["span_days"], 2),
            "basis": {
                "n": vel["n"],
                "span_days": vel["span_days"],
                "reliable": vel["reliable"],
            },
            "assessment": "记录跨度不足 14 天，暂不评估",
        }
        if vel["reliable"] and age_months_latest is not None:
            payload["assessment"] = assess_fn(vel["daily"] * scale, age_months_latest)
        return payload

    w = _velocity_core("weight", 1000.0, growth_utils.assess_weight_velocity)
    if w:
        result["weight_velocity"] = w["velocity"]
        result["weight_diff"] = w["diff"]
        result["weight_basis"] = w["basis"]
        result["weight_assessment"] = w["assessment"]

    h = _velocity_core("height", 1.0, growth_utils.assess_height_velocity)
    if h:
        result["height_velocity"] = h["velocity"]
        result["height_diff"] = h["diff"]
        result["height_basis"] = h["basis"]
        result["height_assessment"] = h["assessment"]

    hc = _velocity_core("head_circumference", 1.0, lambda d, m: "正常")
    if hc:
        result["head_velocity"] = hc["velocity"]
        result["head_diff"] = hc["diff"]
        result["head_basis"] = hc["basis"]

    # 总增长（从第一条记录开始）
    if len(records) > 2:
        first = records[0]
        try:
            total_days = (
                datetime.datetime.strptime(latest["record_date"], "%Y-%m-%d")
                - datetime.datetime.strptime(first["record_date"], "%Y-%m-%d")
            ).days
        except (ValueError, TypeError):
            total_days = 0
        if total_days > 0:
            result["total_days"] = total_days
            if latest["weight"] and first["weight"]:
                result["total_weight_gain"] = round(latest["weight"] - first["weight"], 2)
            if latest["height"] and first["height"]:
                result["total_height_gain"] = round(latest["height"] - first["height"], 1)

    return jsonify({"success": True, "data": result})


@bp.route("/api/babies/<int:baby_id>/record-growth-correlation", methods=["GET"])
def get_record_growth_correlation(baby_id):
    """获取记录与成长的关联统计数据（喂养/睡眠与体重增长的关系）

    ⚠ 这个卡片过去在前端写死了三组阈值，全部忽略年龄，会给出**错误警告**：

      1) 体重增速：`weight_velocity >= 15 / >= 10 / else 偏慢`，单位是 g/天。
         那是 0–3 月龄的口径；1–2 岁真实增速只有 4~12g/天、2 岁以上 3~9g/天，
         于是**任何一个幼儿正常的增重都会被判「体重增长偏慢，建议增加喂养量或咨询医生」**。
         且原值来自「末两条相减 / 间隔」：家长连量两天，家用秤 ±50g 的误差
         会放大成 ±25g/天 的"速度"，相邻两天结论互相翻转。
         现在一律走 growth_utils.velocity_from_points（多时点最小二乘 + 14 天跨度门槛）
         + assess_weight_velocity（分龄正常带），与 /growth-velocity、AI 同源。

      2) 睡眠：前端拿「30 天总睡眠 / 30」比固定 14/12 小时。没记满 30 天的家庭
         被除小（记 10 天也除以 30），且 14/12 是 1–2 岁的口径：3 岁睡 11 小时
         （WHO 2019 3–4 岁 10–13h）会被报「睡眠偏少，可能影响生长发育」。
         现在分母是「有睡眠记录的天数」，区间由 sleep_utils.sleep_judge_band 分龄给
         （0-59 月龄 WHO 2019，60 月龄起 AASM 2016）。

      3) 喂养：前端写死 600/400ml/天。6 岁孩子按《中国学龄儿童平衡膳食宝塔（2022）》
         「每天至少 300g 奶及奶制品」本就达标，300ml 会被判「日均喂养量偏低」。
         现在 ≥12 月龄走 ai_engine.milk_band（12–17 月 600–700、18–24 月 400–600、
         2–5 岁 350~500、≥6 岁至少 300），1–11 月龄走 INFANT_MILK_BANDS 月龄参考区间
         （与首页/AI 同源），只有出生首月保留旧兜底；
         分母是「有喝奶记录的天数」，只记饭的那几天不算"喝了 0ml"；有未记量亲喂时
         标「记录不完整」，不直接判低于参考。
    """
    import sleep_utils

    db = get_db()
    today = datetime.date.today()
    month_ago = (today - datetime.timedelta(days=30)).strftime("%Y-%m-%d")

    # 近30天喂养统计
    # 🔴 total_amount/avg_amount 展示单位是 ml，必须只算按毫升记录的类型；
    #    solid 是克，混进来会把奶量算虚高。count/active_days 仍统计所有喂养记录。
    feeding_stats = db.execute(
        """SELECT COUNT(*) as total_count,
                  COALESCE(SUM(CASE WHEN feeding_type IN ('breast','bottle','bottle_breast','mixed')
                                    THEN amount ELSE 0 END), 0) as total_amount,
                  COALESCE(AVG(CASE WHEN feeding_type IN ('breast','bottle','bottle_breast','mixed')
                                         AND COALESCE(amount, 0) > 0
                                    THEN amount END), 0) as avg_amount,
                  COALESCE(SUM(CASE WHEN feeding_type IN ('breast','bottle','bottle_breast','mixed')
                                         AND COALESCE(amount, 0) <= 0
                                    THEN 1 ELSE 0 END), 0) as unmeasured_count,
                  COUNT(DISTINCT date(start_time)) as active_days,
                  COUNT(DISTINCT CASE WHEN feeding_type IN ('breast','bottle','bottle_breast','mixed')
                                      THEN date(start_time) END) as milk_days
           FROM feeding_records
           WHERE baby_id = ? AND date(start_time) >= ?""",
        (baby_id, month_ago),
    ).fetchone()

    # 近30天睡眠统计（多一列 active_days：日均睡眠的分母）
    # 睡眠日按醒来日归：23:00→次日 03:00 的整觉属于今天，不能因 start_time
    # 早于 30 天窗口就被整段漏掉，也不能落到昨天拉低/抬高日均。
    # 加明天上界：误填成未来醒来的记录不能算进「近 30 天」。
    _sleep_tomorrow = (today + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    sleep_stats = db.execute(
        f"""SELECT COALESCE(SUM(duration_minutes), 0) as total_minutes,
                  COALESCE(AVG(duration_minutes), 0) as avg_session,
                  COUNT(*) as total_sessions,
                  COUNT(DISTINCT {sleep_utils.SLEEP_DAY_EXPR}) as active_days
           FROM sleep_records
           WHERE baby_id = ? AND {sleep_utils.SLEEP_DAY_EXPR} >= ? AND {sleep_utils.SLEEP_DAY_EXPR} < ?""",
        (baby_id, month_ago, _sleep_tomorrow),
    ).fetchone()

    # 最近两次成长记录（用于算「变化量」）与全部记录（用于算速度）
    growth_records = db.execute(
        """SELECT * FROM growth_records
           WHERE baby_id = ? ORDER BY record_date DESC LIMIT 2""",
        (baby_id,),
    ).fetchall()
    all_growth = db.execute(
        """SELECT record_date, weight, height FROM growth_records
           WHERE baby_id = ? ORDER BY record_date ASC""",
        (baby_id,),
    ).fetchall()

    # 月龄：以最新成长记录当天为准（早产儿走纠正月龄，与成长页同一口径）；
    # 算不出月龄就不下任何分龄结论 —— 宁可不说，也不能拿错档去判。
    age_months = None
    baby_row = db.execute('SELECT birthday, due_date, custom_milk_target FROM babies WHERE id = ?',
                          (baby_id,)).fetchone()
    if baby_row and baby_row['birthday']:
        _ref = growth_records[0]['record_date'] if growth_records else None
        try:
            age_months, _ = growth_utils.corrected_age_months(
                baby_row['birthday'], baby_row['due_date'], _ref)
        except Exception:
            age_months = None

    # 体重增速：多时点最小二乘（g/天）+ 分龄正常带
    weight_velocity = None
    weight_assessment = None
    weight_basis = None
    _pts = [(r['record_date'], r['weight']) for r in all_growth if r['weight']]
    _vel = growth_utils.velocity_from_points(_pts)
    if _vel:
        weight_velocity = round(_vel['daily'] * 1000, 1)
        weight_basis = {'n': _vel['n'], 'span_days': _vel['span_days'],
                        'reliable': _vel['reliable']}
        if not _vel['reliable']:
            weight_assessment = ('记录跨度不足 %d 天，暂不评估增重速度'
                                 % growth_utils.VELOCITY_MIN_SPAN_DAYS)
        elif age_months is None:
            weight_assessment = '月龄未知，暂不评估增重速度'
        else:
            weight_assessment = growth_utils.assess_weight_velocity(
                _vel['daily'] * 1000, age_months)

    growth_data = None
    if len(growth_records) >= 2:
        latest = growth_records[0]
        previous = growth_records[1]
        try:
            latest_date = datetime.datetime.strptime(latest["record_date"], "%Y-%m-%d")
            previous_date = datetime.datetime.strptime(previous["record_date"], "%Y-%m-%d")
            days_diff = (latest_date - previous_date).days
        except (ValueError, TypeError):
            days_diff = 0

        if days_diff > 0:
            growth_data = {
                "latest_date": latest["record_date"],
                "previous_date": previous["record_date"],
                "days_diff": days_diff,
                "latest_weight": latest["weight"],
                "previous_weight": previous["weight"],
                "weight_diff": round((latest["weight"] or 0) - (previous["weight"] or 0), 2) if latest["weight"] and previous["weight"] else None,
                "latest_height": latest["height"],
                "previous_height": previous["height"],
                "height_diff": round((latest["height"] or 0) - (previous["height"] or 0), 1) if latest["height"] and previous["height"] else None,
                "weight_velocity": weight_velocity,
                "weight_basis": weight_basis,
                "weight_assessment": weight_assessment,
            }

    # 睡眠：日均值分母是「有睡眠记录的天数」
    _sleep_days = sleep_stats["active_days"] or 0
    daily_sleep = (sleep_stats["total_minutes"] / 60.0 / _sleep_days) if _sleep_days else None
    sleep_assessment = None
    sleep_reference = None
    _sband = sleep_utils.sleep_judge_band(age_months)
    if daily_sleep is not None:
        if _sband is None:
            sleep_assessment = '月龄超出参考范围，暂不评估'
        elif not sleep_utils.sleep_judgment_applicable(age_months):
            # 0–3 月龄：AASM 2016 不对 4 月龄以下给推荐时长，睡眠页达标卡已置
            # not_applicable「不判定」。成长页关联卡不能还拿 WHO 14–17h 报
            # 「偏少 / 偏多」—— 同一份记录两个页面结论打架，新生儿还会被误报异常。
            _lo, _hi, _src = _sband
            sleep_reference = '%g-%g 小时/天（%s，仅作参考）' % (_lo, _hi, _src)
            sleep_assessment = '0–3 月龄睡眠个体差异大，不做达标判定'
        else:
            _lo, _hi, _src = _sband
            sleep_reference = '%g-%g 小时/天（%s）' % (_lo, _hi, _src)
            if daily_sleep < _lo:
                sleep_assessment = '偏少'
            elif daily_sleep > _hi:
                sleep_assessment = '偏多'
            else:
                sleep_assessment = '正常'

    # 喂养：奶量分龄档，分母是「有喝奶记录的天数」
    _milk_days = feeding_stats["milk_days"] or 0
    daily_milk = (feeding_stats["total_amount"] / _milk_days) if _milk_days else None
    feeding_assessment = None
    feeding_reference = None
    if daily_milk is not None and age_months is not None:
        from ai_engine import (FEEDING_GUIDELINES, milk_band_for_age, milk_ref_phrase,
                               custom_milk_target_ml)
        _custom_mt = custom_milk_target_ml(dict(baby_row) if baby_row else None)
        if _custom_mt:
            # 医生/营养师给的自定义目标优先：不再拿标准月龄区间判高低
            feeding_reference = '自定义目标 %g ml/日' % _custom_mt
            feeding_assessment = '自定义目标'
        else:
            # 与首页奶量卡、AI 分析同一入口：1–11 月龄走 INFANT_MILK_BANDS，
            # ≥12 月龄走 MILK_BANDS；只有 0 月龄（未满月）才退回出生首月旧兜底。
            _band = milk_band_for_age(int(age_months))
            if _band:
                _low, _high = _band['low'], _band['high']
                feeding_reference = '%s%s' % (_band['label'], milk_ref_phrase(_band))
            else:
                _per, _times, _note = FEEDING_GUIDELINES[min(int(age_months), 12)]
                _target = _per * _times
                _low, _high = _target * 0.7, _target * 1.3
                feeding_reference = '出生首月参考约 %dml（应用内估算）' % _target
            _unmeasured_30d = feeding_stats["unmeasured_count"] or 0
            if daily_milk < _low:
                # 有未记量的奶类/亲喂时，已记 ml 低于下限不代表真的不足
                feeding_assessment = '记录不完整' if _unmeasured_30d > 0 else '低于参考'
            elif _high is not None and daily_milk > _high:
                feeding_assessment = '高于参考'
            elif _unmeasured_30d > 0 and _high is not None:
                feeding_assessment = '记录不完整'
            else:
                feeding_assessment = '参考范围内'

    latest_growth = growth_records[0] if growth_records else None

    return jsonify({
        "success": True,
        "data": {
            "age_months": round(age_months, 1) if age_months is not None else None,
            "feeding_30d": {
                "total_count": feeding_stats["total_count"],
                "total_amount": feeding_stats["total_amount"],
                "avg_amount": round(feeding_stats["avg_amount"], 1),
                "active_days": feeding_stats["active_days"],
                "milk_days": _milk_days,
                "unmeasured_count": int(feeding_stats["unmeasured_count"] or 0),
                "daily_milk": round(daily_milk, 0) if daily_milk is not None else None,
                "reference": feeding_reference,
                "assessment": feeding_assessment,
            },
            "sleep_30d": {
                "total_hours": round(sleep_stats["total_minutes"] / 60, 1),
                "avg_session_minutes": round(sleep_stats["avg_session"], 1),
                "total_sessions": sleep_stats["total_sessions"],
                "active_days": _sleep_days,
                "daily_hours": round(daily_sleep, 1) if daily_sleep is not None else None,
                "reference": sleep_reference,
                "assessment": sleep_assessment,
            },
            "growth_trend": growth_data,
            "latest": {
                "weight": latest_growth["weight"] if latest_growth else None,
                "height": latest_growth["height"] if latest_growth else None,
                "bmi": latest_growth["bmi"] if latest_growth else None,
                "head_circumference": latest_growth["head_circumference"] if latest_growth else None,
                "record_date": latest_growth["record_date"] if latest_growth else None,
            },
        },
    })
