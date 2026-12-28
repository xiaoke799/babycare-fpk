#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
健康记录路由 Blueprint。
提供看诊摘要、体温、用药记录、趴睡训练、宝宝健康百科、发烧/就医/用药记录、
辅食过敏测试、纸尿裤价格对比、用药提醒、出牙追踪等健康相关功能。
"""

import datetime
import json
import math
import sqlite3
from flask import Blueprint, request, jsonify

from utils import get_db, row_to_dict, rows_to_list, json_body, normalize_author
from notifier.event_outbox import emit_record_event
from validators import (validate_datetime, validate_record_time, validate_date, validate_text_length,
                        validate_enum, validate_duration, as_text, as_flag,
                        NOTE_MAX_LENGTH, NAME_MAX_LENGTH)
import vaccine_utils

bp = Blueprint("health", __name__)

# 用药间隔上限（小时）：超过 30 天的「下次用药」没有意义。
# 此前只挡了负数，99999999 会让下面 timedelta 相加溢出年份 >9999 直接 500，
# 用户的手误被伪装成服务端故障，还会被记进 error_logs 当 CRITICAL。
MAX_DOSE_INTERVAL_HOURS = 720


def _safe_query(db, sql, params=()):
    """查历史库可能缺表（vaccine_details / medication_records 都是后加的），
    缺表不能让整个看诊摘要 500——医生面前打不开报告才是真尴尬。"""
    try:
        return [dict(r) for r in db.execute(sql, params).fetchall()]
    except sqlite3.Error:
        return []


# ==================== API: 看诊摘要 ====================

@bp.route('/api/babies/<int:baby_id>/clinic-summary', methods=['GET'])
def get_clinic_summary(baby_id):
    """生成看诊摘要报告"""
    db = get_db()
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    # 历史脏数据（生日不是 YYYY-MM-DD）不能让整页 500：医生面前打不开报告
    # 才是真尴尬。解析不了就按「未知月龄」降级，页面照常出。
    try:
        birthday = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d').date()
    except (ValueError, TypeError):
        birthday = None
    today = datetime.date.today()
    age_days = (today - birthday).days if birthday else None

    # 最近成长记录
    growth_history = db.execute(
        'SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 6',
        (baby_id,)
    ).fetchall()

    # 最近7天统计
    week_ago = (today - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
    feeding_count = db.execute(
        'SELECT COUNT(*) FROM feeding_records WHERE baby_id = ? AND date(start_time) >= ?',
        (baby_id, week_ago)
    ).fetchone()[0]

    # 睡眠汇总用醒来日口径，并加明天上界：误填成未来醒来的记录不算进「近 7 天」
    _sleep_tomorrow = (today + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
    sleep_total = db.execute(
        'SELECT COALESCE(SUM(duration_minutes), 0) FROM sleep_records'
        ' WHERE baby_id = ? AND date(COALESCE(end_time, start_time)) >= ?'
        ' AND date(COALESCE(end_time, start_time)) < ?',
        (baby_id, week_ago, _sleep_tomorrow)
    ).fetchone()[0]

    diaper_count = db.execute(
        'SELECT COUNT(*) FROM diaper_records WHERE baby_id = ? AND date(change_time) >= ?',
        (baby_id, week_ago)
    ).fetchone()[0]

    # 里程碑
    milestones = db.execute(
        'SELECT * FROM milestones WHERE baby_id = ? ORDER BY achieved_date DESC LIMIT 5',
        (baby_id,)
    ).fetchall()

    # ---- 医生常问的四项：近期体温、用药史、过敏史、疫苗接种 ----
    # 时间列格式由写入端统一（启动清洗兜底），这里直接按列排序：
    # 再套 replace(measure_time,'T',' ') 会让 (baby_id, measure_time) 索引失效，
    # 排序键变成表达式就只能全表扫再临时排序。
    recent_temperatures = _safe_query(
        db,
        'SELECT temperature, measure_time, measure_method, is_fever, note '
        'FROM temperature_records WHERE baby_id = ? '
        'ORDER BY measure_time DESC LIMIT 10',
        (baby_id,),
    )

    recent_medications = _safe_query(
        db,
        'SELECT medication_name, dosage, dosage_unit, measure_time, note '
        'FROM medication_records WHERE baby_id = ? '
        'ORDER BY measure_time DESC LIMIT 10',
        (baby_id,),
    )

    # 过敏史：在效的（active）排最前，其次观察中（monitoring）
    allergies = _safe_query(
        db,
        'SELECT allergen_type, allergen_name, reaction_detail, severity_level, '
        'first_occurrence_date, status FROM allergy_history WHERE baby_id = ? '
        'ORDER BY CASE status WHEN \'active\' THEN 0 WHEN \'monitoring\' THEN 1 ELSE 2 END, id DESC '
        'LIMIT 10',
        (baby_id,),
    )

    # 疫苗：vaccine_details 字段全（含批号、不良反应），vaccines 是早期表，
    # 两个表都可能只有一边有数据。合并去重的口径统一收敛在 vaccine_utils
    #（AI 疫苗问答、首页仪表盘也走它），这里只取最近 8 条。
    vaccinations = vaccine_utils.merged_vaccinations(db, baby_id, limit=8)

    summary = {
        'baby': row_to_dict(baby),
        'age_days': age_days,
        'growth_history': rows_to_list(growth_history),
        'week_feeding_count': feeding_count,
        'week_sleep_total_minutes': sleep_total,
        'week_diaper_count': diaper_count,
        'recent_milestones': rows_to_list(milestones),
        'recent_temperatures': recent_temperatures,
        'recent_medications': recent_medications,
        'allergies': allergies,
        'vaccinations': vaccinations,
    }

    return jsonify({'success': True, 'data': summary})


# 各测量部位的发热界值（℃）。依据 2016《中国 0-5 岁儿童病因不明急性发热
# 诊断和处理若干问题循证指南》：腋温 37.5 / 口温 37.8 / 耳温 38.0 / 肛温 38.0。
FEVER_THRESHOLDS = {'armpit': 37.5, 'ear': 38.0, 'oral': 37.8, 'rectal': 38.0}
# 口径定调（第三十三轮）：不改成 37.6。37.5 有上面这份循证指南的明确出处，而
# 37.6 与 37.5 只差 0.1℃，落在腋温测量的重复性误差（约 ±0.1~0.5℃）之内 ——
# 换个数不改变任何处置建议，却让「发热」这条判据失去可引用的指南依据。

# 发热分级（按腋温口径，与临床分度一致）：低热 37.5~38.0、中等热 38.1~38.9、
# 高热 39.0~40.9、超高热 ≥41.0。分级只用于提示处置强度，不做诊断。
_FEVER_LEVELS = (
    (41.0, 'super_high', '超高热', '立即就医'),
    (39.0, 'high', '高热', '尽快就医，退热药按医嘱或体重计量'),
    (38.1, 'moderate', '中等热', '多饮水、少包裹、注意休息，观察精神状态，必要时就医'),
    (37.5, 'low', '低热', '多饮水、少包裹，重点观察精神与进食'),
)


def classify_fever(temp):
    """按体温给出发热分级。返回 {'code','label','advice'}；正常时 code='normal'。

    ⚠ 分级不是诊断：新生儿/小婴儿只要 ≥38.0 就属急诊指征，
    这一条不放进通用分级（否则会被"低热"二字淡化），改由 urgent_referral() 单独判。
    """
    try:
        t = float(temp)
    except (TypeError, ValueError):
        return {'code': 'normal', 'label': '正常', 'advice': ''}
    for threshold, code, label, advice in _FEVER_LEVELS:
        if t >= threshold:
            return {'code': code, 'label': label, 'advice': advice}
    return {'code': 'normal', 'label': '正常', 'advice': ''}


# 月龄分层的"必须就医"阈值。依据 AAP《Febrile Infants 8–60 Days》(2021) 与
# NICE NG143：≤28 天 ≥38.0 属高危、29–90 天 ≥38.0 需评估、3–6 月龄 ≥39.0 就医。
# 单列成规则而不是并进发热分级：分级只说"烧多高"，这里说"这个月龄必须去医院"，
# 两件事不能混——3 月龄以下 38.2°C 在通用分级里只是"低热"，但它是急诊指征。
_URGENT_RULES = (
    (0, 90, 38.0, '3 月龄以下体温 ≥38.0°C 属必须就医指征，请立即前往儿科或急诊'),
    (90, 180, 39.0, '3–6 月龄体温 ≥39.0°C，建议当日就医评估'),
)


def urgent_referral(age_days, temp):
    """是否属"必须就医"指征。返回 (bool, 说明)。月龄未知时只按超高热判。

    月龄未知不猜：宁可只给通用分级，也不能凭默认月龄把婴儿往"不用去"或
    "必须去"任一侧推。
    """
    try:
        t = float(temp)
    except (TypeError, ValueError):
        return False, ''
    if t >= 41.0:
        return True, '超高热（≥41.0°C）请立即急诊'
    if age_days is None:
        return False, ''
    for lo, hi, threshold, reason in _URGENT_RULES:
        if lo <= age_days < hi and t >= threshold:
            return True, reason
    return False, ''


# ==================== API: 体温记录 ====================

@bp.route('/api/babies/<int:baby_id>/temperatures', methods=['POST'])
def add_temperature(baby_id):
    """添加体温记录"""
    data = json_body()
    if not data or 'temperature' not in data:
        return jsonify({'success': False, 'message': '请填写体温'}), 400

    try:
        temp = float(data['temperature'])
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '请填写有效的体温数值'}), 400
    if not (30.0 <= temp <= 45.0):   # NaN 比较恒 False，not(False) 会把它拦下
        return jsonify({'success': False, 'message': '温度数值不合理'}), 400

    # 自动判断发热。阈值按测量部位区分，依据《中国 0 至 5 岁儿童病因不明急性发热
    # 诊断和处理若干问题循证指南（2016）》：腋温 ≥37.5、口温 ≥37.8、耳温 ≥38.0、
    # 肛温 ≥38.0 ℃ 为发热。
    #
    # ⚠ 原值（腋温 37.3 / 耳温 37.5）偏低 0.2~0.5℃：37.3 是"正常体温上限"，
    # 不是发热界值。按 37.3 判，一个 37.4℃ 的腋温会被标红成"发热"，
    # 家长据此喂退热药 —— 这是过度干预，而且退热药有肝肾负担。
    # 测量方式必须走白名单：野字符串以前原样入库，发热阈值却悄悄按耳温算。
    ok_m, method, merr = validate_enum(data.get('measure_method') or 'ear',
                                       {'armpit', 'ear', 'oral', 'rectal'}, '测量方式')
    if not ok_m:
        return jsonify({'success': False, 'message': merr}), 400
    ok_n, note, nerr = validate_text_length(data.get('note'), NOTE_MAX_LENGTH, '备注')
    if not ok_n:
        return jsonify({'success': False, 'message': nerr}), 400
    threshold = FEVER_THRESHOLDS.get(method, FEVER_THRESHOLDS['ear'])
    is_fever = 1 if temp >= threshold else 0

    # measure_time 以前是原样入库：前端 datetime-local 给的 '2026-09-16T14:30' 会带着 T 写进去，
    # 于是 ORDER BY measure_time 时同一天记录被排到半天之后（'T'(0x54) > ' '(0x20)），
    # 按日期区间查也会漏掉整行 —— 上面给 AI 的摘要里不得不用 replace(...,'T',' ') 绕开。
    # 这里从写入端收口，以后不必再绕。
    ok, measure_time, terr = validate_record_time(data.get('measure_time'), '测量时间', default_now=True)
    if not ok:
        return jsonify({'success': False, 'message': terr}), 400

    db = get_db()
    # 月龄用于「必须就医」分层判定；取不到就不判（见 urgent_referral 的说明）
    age_days = None
    try:
        _baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
        _birthday = row_to_dict(_baby).get('birthday') if _baby else None
        if _birthday:
            _b = datetime.datetime.strptime(str(_birthday)[:10], '%Y-%m-%d').date()
            age_days = (datetime.date.today() - _b).days
    except (ValueError, TypeError, sqlite3.Error):
        age_days = None

    cur = db.execute(
        '''INSERT INTO temperature_records (baby_id, temperature, measure_time, measure_method, is_fever, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (baby_id, temp, measure_time, method, is_fever, note or '', normalize_author(data))
    )
    db.commit()
    emit_record_event("temperature_records", cur.lastrowid)

    msg = '体温记录已保存'
    level = classify_fever(temp)
    urgent, urgent_reason = urgent_referral(age_days, temp)
    if is_fever:
        msg += (f' [!] {level["label"]}：{temp}°C 已达发热界值'
                f'（该测量方式 {threshold}°C）。{level["advice"]}')
    if urgent:
        # 放在最前面：3 月龄以下 38.2°C 在分级里只是"低热"，但它是急诊指征，
        # 不能让"低热"这两个字把它压到句末。
        msg = f'[!] {urgent_reason}。' + msg

    # 同时返回分级与就医指征，前端不必再自己维护一份温度/月龄对照表
    return jsonify({'success': True, 'message': msg, 'is_fever': is_fever,
                    'fever_level': level, 'age_days': age_days,
                    'urgent_referral': urgent, 'urgent_reason': urgent_reason})


@bp.route('/api/temperatures/<int:temp_id>', methods=['DELETE'])
def delete_temperature(temp_id):
    """删除体温记录"""
    db = get_db()
    cur = db.execute('DELETE FROM temperature_records WHERE id = ?', (temp_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '体温记录不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})


@bp.route('/api/babies/<int:baby_id>/temperatures/<int:temp_id>', methods=['GET'])
def get_temperature_record(baby_id, temp_id):
    """按 ID 获取单条体温记录（编辑回显用）"""
    db = get_db()
    row = db.execute(
        'SELECT * FROM temperature_records WHERE id = ? AND baby_id = ?',
        (temp_id, baby_id)
    ).fetchone()
    if row is None:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    return jsonify({'success': True, 'data': dict(row)})


@bp.route('/api/babies/<int:baby_id>/temperatures/<int:temp_id>', methods=['PUT'])
def update_temperature(baby_id, temp_id):
    """更新体温记录（自动重算是否发热）"""
    data = json_body()
    if not data or 'temperature' not in data:
        return jsonify({'success': False, 'message': '请填写体温'}), 400

    try:
        temp = float(data['temperature'])
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': '请填写有效的体温数值'}), 400
    if not (30.0 <= temp <= 45.0):
        return jsonify({'success': False, 'message': '温度数值不合理'}), 400

    ok_m, method, merr = validate_enum(data.get('measure_method') or 'ear',
                                       {'armpit', 'ear', 'oral', 'rectal'}, '测量方式')
    if not ok_m:
        return jsonify({'success': False, 'message': merr}), 400
    ok_n, note, nerr = validate_text_length(data.get('note'), NOTE_MAX_LENGTH, '备注')
    if not ok_n:
        return jsonify({'success': False, 'message': nerr}), 400
    # 阈值必须与新增接口共用 FEVER_THRESHOLDS：这里以前留着一份自己的旧表
    # （腋温 37.3 / 耳温 37.5 / 口温 37.6 / 肛温 38.0，是"正常体温上限"而不是
    # 发热界值）。结果是同一条 37.4℃ 的腋温：记的时候判「不发烧」，改一下
    # 备注就变成「发热警报」。一份数据两条路两个结论，家长只会按响的那个走。
    threshold = FEVER_THRESHOLDS.get(method, FEVER_THRESHOLDS['ear'])
    is_fever = 1 if temp >= threshold else 0

    ok, measure_time, terr = validate_record_time(data.get('measure_time'), '测量时间', default_now=True)
    if not ok:
        return jsonify({'success': False, 'message': terr}), 400

    db = get_db()
    cur = db.execute(
        '''UPDATE temperature_records
           SET temperature = ?, measure_time = ?, measure_method = ?, is_fever = ?, note = ?
           WHERE id = ? AND baby_id = ?''',
        (temp, measure_time, method, is_fever, note or '',
         temp_id, baby_id)
    )
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    db.commit()

    msg = '体温记录已更新'
    if is_fever:
        msg += f' [!] 发热警报！{temp}°C 超过 {threshold}°C 阈值'
    return jsonify({'success': True, 'message': msg, 'is_fever': is_fever})


@bp.route('/api/babies/<int:baby_id>/temperatures', methods=['GET'])
def get_temperature_records(baby_id):
    """获取体温记录列表"""
    db = get_db()
    rows = db.execute('SELECT * FROM temperature_records WHERE baby_id = ? ORDER BY measure_time DESC', (baby_id,)).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


# ==================== API: 用药记录 ====================

@bp.route('/api/babies/<int:baby_id>/medications', methods=['POST'])
def add_medication(baby_id):
    """添加用药记录"""
    data = json_body()
    if not data.get('medication_name'):
        return jsonify({'success': False, 'message': '请填写药品名称'}), 400

    # 计算下次用药时间
    interval = data.get('next_dose_interval', 0)
    try:
        interval = int(interval)
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'message': '间隔时间必须为整数'}), 400
    if interval < 0:
        return jsonify({'success': False, 'message': '间隔时间不能为负数'}), 400
    if interval > MAX_DOSE_INTERVAL_HOURS:
        return jsonify({'success': False,
                        'message': f'间隔时间不能超过 {MAX_DOSE_INTERVAL_HOURS} 小时（30 天）'}), 400

    ok, med_name, err = validate_text_length(data.get('medication_name'), NAME_MAX_LENGTH, '药品名称')
    if not ok:
        return jsonify({'success': False, 'message': err}), 400
    ok, med_note, err = validate_text_length(data.get('note'), NOTE_MAX_LENGTH, '备注')
    if not ok:
        return jsonify({'success': False, 'message': err}), 400
    ok, dosage, err = as_text(data.get('dosage'), '剂量', max_length=100)
    if not ok:
        return jsonify({'success': False, 'message': err}), 400
    ok, dosage_unit, err = as_text(data.get('dosage_unit'), '剂量单位', max_length=20,
                                   default='mg')
    if not ok:
        return jsonify({'success': False, 'message': err}), 400

    ok, measure_time, terr = validate_record_time(data.get('measure_time'), '用药时间', default_now=True)
    if not ok:
        return jsonify({'success': False, 'message': terr}), 400

    next_dose_time = ''
    if interval > 0:
        t = datetime.datetime.strptime(measure_time, '%Y-%m-%d %H:%M:%S')
        try:
            next_dose_time = (t + datetime.timedelta(hours=interval)).strftime('%Y-%m-%d %H:%M:%S')
        except (OverflowError, ValueError):
            # measure_time=9999-12-31 + 间隔 → 年份溢出 10000，datetime 直接抛 OverflowError（500）
            return jsonify({'success': False, 'message': '用药时间与间隔超出可计算范围'}), 400

    db = get_db()
    cur = db.execute(
        '''INSERT INTO medication_records (baby_id, medication_name, dosage, dosage_unit, measure_time, next_dose_interval, next_dose_time, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (baby_id, med_name, dosage or '', dosage_unit or 'mg',
         measure_time, interval, next_dose_time, med_note or '')
    )
    db.commit()
    emit_record_event("medication_records", cur.lastrowid)
    return jsonify({'success': True, 'message': '用药记录已保存', 'next_dose_time': next_dose_time})


@bp.route('/api/medications/<int:med_id>', methods=['DELETE'])
def delete_medication(med_id):
    """删除用药记录"""
    db = get_db()
    cur = db.execute('DELETE FROM medication_records WHERE id = ?', (med_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '用药记录不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})


@bp.route('/api/babies/<int:baby_id>/medications', methods=['GET'])
def get_medication_list(baby_id):
    """获取用药记录列表"""
    db = get_db()
    rows = db.execute('SELECT * FROM medication_records WHERE baby_id = ? ORDER BY measure_time DESC', (baby_id,)).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


# ==================== API: 趴卧训练（tummytime / tummy-time 同一套实现） ====================
# 历史上这一功能有两套路由（/tummytime 与 /tummy-time），写同一张 tummy_time_records 表，
# 但两套的校验与支持的方法并不一致：旧的一套能列表和统计却没校验，新的一套能编辑却不校验时长。
# 现已合并为一份实现 —— 同一个视图函数挂两条 URL 规则，两个前缀都继续可用（兼容旧客户端
# 与浏览器里缓存的老前端）；编辑能力（GET 回显 / PUT 更新）同时挂到两个前缀上。

def _parse_tummytime_payload(data):
    """把提交数据规整成入库用的字段字典，返回 (payload, error)。"""
    # 文本字段先过 as_text：start_time 传 list 时 `or ''` 仍得 list，再 .strip()
    # 直接 AttributeError 500；note/milestone 传 list 也绑不进 sqlite。
    ok_s, start, serr0 = as_text(data.get('start_time'), '开始时间', max_length=64)
    if not ok_s:
        return None, serr0
    start = start.strip()
    if not start:
        return None, '请填写开始时间'
    ok_e, end, eerr0 = as_text(data.get('end_time'), '结束时间', max_length=64)
    if not ok_e:
        return None, eerr0
    end = end.strip()
    # 以前 start/end 是先把原值存下来、算时长时才 strptime('%Y-%m-%d %H:%M:%S') 解析：
    # 前端给 '2026-09-16T14:30' 时解析失败 ⇒ 整条记不了（报「日期格式错误」）；
    # 而用户不填时长就会走到这条分支，等于「填了开始和结束时间反而保存不了」。
    ok, start, serr = validate_record_time(start, '开始时间')
    if not ok:
        return None, serr
    ok, end, eerr = validate_record_time(end, '结束时间')
    if not ok:
        return None, eerr

    raw = data.get('duration_minutes', data.get('duration', 0))
    duration = 0
    if raw not in (None, ''):
        # 显式填了时长就必须是 0-1440 的整数：以前 int(float('abc')) 被 except 吞成 0
        # ⇒ 悄悄按起止时间重算（或记成 0 分钟），用户填的错值被静默改写。
        ok_dur, duration, derr = validate_duration(raw, '训练时长')
        if not ok_dur:
            return None, derr
        duration = duration or 0

    if not duration and end:
        t1 = datetime.datetime.strptime(start, '%Y-%m-%d %H:%M:%S')
        t2 = datetime.datetime.strptime(end, '%Y-%m-%d %H:%M:%S')
        if t2 < t1:
            return None, '结束时间不能早于开始时间'
        duration = int((t2 - t1).total_seconds() / 60)

    ok_m, milestone, merr = as_text(data.get('milestone'), '里程碑', max_length=200)
    if not ok_m:
        return None, merr
    ok_n, note, nerr = as_text(data.get('note'), '备注', max_length=NOTE_MAX_LENGTH)
    if not ok_n:
        return None, nerr

    return {
        'start_time': start,
        'end_time': end,
        'duration_minutes': duration,
        'milestone': milestone,
        'note': note,
    }, None


def _delete_tummytime_row(record_id, baby_id=None):
    """删除一条趴卧训练记录；给了 baby_id 就顺带校验归属。返回受影响行数。"""
    db = get_db()
    if baby_id is None:
        cur = db.execute('DELETE FROM tummy_time_records WHERE id = ?', (record_id,))
    else:
        cur = db.execute('DELETE FROM tummy_time_records WHERE id = ? AND baby_id = ?',
                         (record_id, baby_id))
    db.commit()
    return cur.rowcount


@bp.route('/api/babies/<int:baby_id>/tummytime', methods=['POST'])
@bp.route('/api/babies/<int:baby_id>/tummy-time', methods=['POST'])
def add_tummytime_record(baby_id):
    """新增趴卧训练记录（未填时长时按起止时间自动计算）"""
    payload, err = _parse_tummytime_payload(json_body())
    if err:
        return jsonify({'success': False, 'message': err}), 400

    db = get_db()
    cur = db.execute(
        '''INSERT INTO tummy_time_records (baby_id, start_time, end_time, duration_minutes, milestone, note)
           VALUES (?, ?, ?, ?, ?, ?)''',
        (baby_id, payload['start_time'], payload['end_time'],
         payload['duration_minutes'], payload['milestone'], payload['note'])
    )
    db.commit()
    emit_record_event("tummy_time_records", cur.lastrowid)
    return jsonify({'success': True, 'message': '趴睡训练已记录'})


@bp.route('/api/babies/<int:baby_id>/tummytime', methods=['GET'])
@bp.route('/api/babies/<int:baby_id>/tummy-time', methods=['GET'])
def get_tummytime_records(baby_id):
    """趴卧训练记录列表"""
    db = get_db()
    rows = db.execute('SELECT * FROM tummy_time_records WHERE baby_id = ? ORDER BY start_time DESC',
                      (baby_id,)).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/babies/<int:baby_id>/tummytime/stats', methods=['GET'])
def get_tummytime_stats(baby_id):
    """趴卧训练统计（近 N 天按日聚合）"""
    days = request.args.get('days', 7, type=int)
    db = get_db()
    rows = db.execute('''SELECT DATE(start_time) as date, SUM(duration_minutes) as total_duration, COUNT(*) as count
                          FROM tummy_time_records
                          WHERE baby_id = ? AND start_time >= date('now', ? || ' days')
                          GROUP BY DATE(start_time) ORDER BY date''',
                     (baby_id, f'-{days}')).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/babies/<int:baby_id>/tummytime/<int:record_id>', methods=['GET'])
@bp.route('/api/babies/<int:baby_id>/tummy-time/<int:record_id>', methods=['GET'])
def get_tummytime_record(baby_id, record_id):
    """按 ID 获取单条趴卧训练记录（编辑回显用）"""
    db = get_db()
    row = db.execute('SELECT * FROM tummy_time_records WHERE id = ? AND baby_id = ?',
                     (record_id, baby_id)).fetchone()
    if row is None:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    return jsonify({'success': True, 'data': dict(row)})


@bp.route('/api/babies/<int:baby_id>/tummytime/<int:record_id>', methods=['PUT'])
@bp.route('/api/babies/<int:baby_id>/tummy-time/<int:record_id>', methods=['PUT'])
def update_tummytime_record(baby_id, record_id):
    """更新趴卧训练记录（未填时长时按起止时间自动计算）"""
    payload, err = _parse_tummytime_payload(json_body())
    if err:
        return jsonify({'success': False, 'message': err}), 400

    db = get_db()
    cur = db.execute(
        '''UPDATE tummy_time_records
           SET start_time = ?, end_time = ?, duration_minutes = ?, milestone = ?, note = ?
           WHERE id = ? AND baby_id = ?''',
        (payload['start_time'], payload['end_time'], payload['duration_minutes'],
         payload['milestone'], payload['note'], record_id, baby_id)
    )
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '趴睡训练已更新'})


@bp.route('/api/babies/<int:baby_id>/tummytime/<int:record_id>', methods=['DELETE'])
@bp.route('/api/babies/<int:baby_id>/tummy-time/<int:record_id>', methods=['DELETE'])
def delete_tummytime_record(baby_id, record_id):
    """删除趴卧训练记录"""
    if _delete_tummytime_row(record_id, baby_id) == 0:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})


@bp.route('/api/tummy-time/<int:record_id>', methods=['DELETE'])
def delete_tummy_time(record_id):
    """删除趴卧训练记录（旧版无 baby_id 的地址，保留兼容）"""
    if _delete_tummytime_row(record_id) == 0:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})



# 宝宝健康百科路由已迁移到 blueprints/knowledge.py


# ==================== API: 发烧/就医/用药记录 ====================

@bp.route('/api/babies/<int:baby_id>/health-records', methods=['GET'])
def get_health_records(baby_id):
    """获取健康记录（发烧/就医/用药）"""
    record_type = request.args.get('type', '')
    db = get_db()
    query = 'SELECT * FROM health_records WHERE baby_id = ?'
    params = [baby_id]
    if record_type:
        query += ' AND record_type = ?'
        params.append(record_type)
    query += ' ORDER BY record_date DESC'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/babies/<int:baby_id>/health-records', methods=['POST'])
def add_health_record(baby_id):
    """新增健康记录（发烧/就医/用药）

    前端「健康档案 · 健康记录」页提交的是 temperature/symptom/diagnosis/
    medication/doctor/note，而该 URL 此前只有 GET 和 DELETE，提交直接 405。
    表里 title 是 NOT NULL，故由「记录类型 + 症状」推导出来。
    """
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效数据'}), 400

    type_names = {'fever': '发烧', 'doctor': '就医', 'medication': '用药'}
    record_type = str(data.get('record_type') or '').strip()
    if record_type not in type_names:
        return jsonify({'success': False, 'message': '记录类型无效'}), 400

    record_date = str(data.get('record_date') or '').strip()[:10]
    try:
        datetime.datetime.strptime(record_date, '%Y-%m-%d')
    except ValueError:
        return jsonify({'success': False, 'message': '请选择有效日期'}), 400

    temperature = data.get('temperature')
    if temperature in (None, ''):
        temperature = None
    else:
        try:
            temperature = float(temperature)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': '体温必须是数字'}), 400
        if not 30 < temperature <= 45:
            return jsonify({'success': False, 'message': '体温应在 30-45 °C 之间'}), 400

    def _txt(key, limit=500):
        # 以前 str(v) 会把 list/dict 变成 "['x']" / "{'x': 1}" 静默入库：
        # 体检/看诊摘要里冒出一段 Python 字面量。容器类型必须 400。
        ok_t, v, _ = as_text(data.get(key), key, max_length=limit)
        if not ok_t:
            return None
        return v.strip()

    symptom = _txt('symptom', 200)
    diagnosis = _txt('diagnosis')
    medication = _txt('medication', 200)
    doctor = _txt('doctor', 100)
    note = _txt('note', 2000)
    if None in (symptom, diagnosis, medication, doctor, note):
        return jsonify({'success': False, 'message': '文本字段格式无效'}), 400
    # 标题：体检记录页与本页共用 health_records 表，给个体面且可检索的标题
    title = type_names[record_type] + (f' · {symptom[:40]}' if symptom else '')

    db = get_db()
    cursor = db.execute(
        """INSERT INTO health_records
           (baby_id, record_date, record_type, title, temperature, symptom,
            diagnosis, medication, doctor, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, record_date, record_type, title, temperature, symptom,
         diagnosis, medication, doctor, note),
    )
    db.commit()
    return jsonify({'success': True, 'message': '记录已保存', 'id': cursor.lastrowid})


@bp.route('/api/babies/<int:baby_id>/health-records/<int:record_id>', methods=['DELETE'])
def delete_health_record(baby_id, record_id):
    """删除健康记录"""
    db = get_db()
    cur = db.execute('DELETE FROM health_records WHERE id = ? AND baby_id = ?', (record_id, baby_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '健康记录不存在'}), 404
    return jsonify({'success': True})


# ==================== API: 辅食过敏测试 ====================
# 使用 allergy_tests 表（含 day_number, has_reaction, reaction_detail, status 字段）

_ALLERGY_STATUS = {'testing', 'passed', 'failed'}


def _clean_allergy_payload(data, partial=False):
    """校验过敏测试写入入参，返回 (clean, error)。POST 必填、PUT 只认传了的字段。

    此前裸绑定 data.get(...)：food_name 传 list 直接 500；day_number='abc'、
    status='香蕉'、has_reaction='x' 全 200 入库 —— 而列表按 status 分类、
    day_number 参与「第几天」展示。
    """
    clean = {}
    if not partial or 'food_name' in data:
        ok, food, err = as_text(data.get('food_name'), '食物名称', max_length=NAME_MAX_LENGTH)
        if not ok:
            return None, err
        food = food.strip()
        if not food:
            return None, '食物名称不能为空'
        clean['food_name'] = food
    if not partial or 'test_date' in data:
        raw = data.get('test_date')
        if partial and raw in (None, ''):
            return None, '测试日期不能为空'
        ok, test_date, terr = validate_date(raw, '测试日期', default_today=not partial)
        if not ok:
            return None, terr
        clean['test_date'] = test_date
    if not partial or 'day_number' in data:
        raw = data.get('day_number', 1)
        if raw in (None, ''):
            raw = 1
        try:
            day_f = float(raw)
        except (TypeError, ValueError):
            return None, '测试天数必须为整数'
        if not math.isfinite(day_f) or day_f != int(day_f):
            return None, '测试天数必须为整数'
        day = int(day_f)
        if day < 1 or day > 3:
            return None, '测试天数需在 1-3 之间'
        clean['day_number'] = day
    if not partial or 'has_reaction' in data:
        # 旧写法 1 if data.get(...) else 0 会把字符串 'false' / ['x'] 当成「有反应」，
        # 而 has_reaction 决定过敏测试结论方向，反转比报错危险得多。
        ok, flag, ferr = as_flag(data.get('has_reaction'), '是否有反应')
        if not ok:
            return None, ferr
        clean['has_reaction'] = flag
    if not partial or 'status' in data:
        ok, status, serr = validate_enum(data.get('status', 'testing'), _ALLERGY_STATUS, '测试状态')
        if not ok:
            return None, serr
        clean['status'] = status or 'testing'
    for key, limit, label in (('reaction_detail', 500, '反应详情'), ('note', NOTE_MAX_LENGTH, '备注')):
        if not partial or key in data:
            ok, txt, err = as_text(data.get(key), label, max_length=limit)
            if not ok:
                return None, err
            clean[key] = txt
    return clean, None


@bp.route('/api/babies/<int:baby_id>/allergy-tests', methods=['POST'])
def add_allergy_test(baby_id):
    """添加过敏测试记录"""
    data = json_body()
    clean, err = _clean_allergy_payload(data)
    if err:
        return jsonify({'success': False, 'message': err}), 400

    db = get_db()
    db.execute(
        '''INSERT INTO allergy_tests (baby_id, food_name, test_date, day_number, has_reaction, reaction_detail, status, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
        (baby_id, clean['food_name'], clean['test_date'], clean['day_number'],
         clean['has_reaction'], clean['reaction_detail'], clean['status'], clean['note'])
    )
    db.commit()
    return jsonify({'success': True})


@bp.route('/api/babies/<int:baby_id>/allergy-tests/<int:record_id>', methods=['DELETE'])
def delete_allergy_test(baby_id, record_id):
    """删除过敏测试记录"""
    db = get_db()
    cur = db.execute('DELETE FROM allergy_tests WHERE id = ? AND baby_id = ?', (record_id, baby_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '过敏测试记录不存在'}), 404
    return jsonify({'success': True})


@bp.route('/api/babies/<int:baby_id>/allergy-tests', methods=['GET'])
def get_allergy_tests(baby_id):
    """获取过敏测试记录列表"""
    db = get_db()
    rows = db.execute('SELECT * FROM allergy_tests WHERE baby_id = ? ORDER BY test_date DESC', (baby_id,)).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/allergy-tests/<int:test_id>', methods=['PUT'])
def update_allergy_test(test_id):
    """更新过敏测试记录"""
    db = get_db()
    data = json_body()
    if not data:
        return jsonify({'success': False, 'message': '无效数据'}), 400
    # 先判存在再校验字段：与疫苗/用药提醒 PUT 一致。此前先校验后 UPDATE，
    # 不存在的 id 若带了非法字段会先返回 400 而不是 404，前端分不清「记录没了」还是「填错了」。
    exists = db.execute('SELECT id FROM allergy_tests WHERE id = ?', (test_id,)).fetchone()
    if not exists:
        return jsonify({'success': False, 'message': '过敏测试记录不存在'}), 404
    clean, err = _clean_allergy_payload(data, partial=True)
    if err:
        return jsonify({'success': False, 'message': err}), 400
    if not clean:
        return jsonify({'success': False, 'message': '无更新字段'}), 400
    fields = [f'{key} = ?' for key in clean]
    values = list(clean.values()) + [test_id]
    db.execute(f'UPDATE allergy_tests SET {", ".join(fields)} WHERE id = ?', values)
    db.commit()
    return jsonify({'success': True, 'message': '过敏测试已更新'})


# ==================== API: 纸尿裤价格对比 ====================
# 已被「购物比价」模块取代（product_prices 表，见 blueprints/shopping.py）：
# 迁移脚本会把旧 diaper_prices 数据搬到 product_prices（category='diaper'）。
# 原来的 /api/diaper-prices 增/查/删三个接口没有任何前端入口，属重复实现，已移除；
# diaper_prices 表本身保留（历史备份/导出里可能包含它）。


# ==================== API: 用药提醒 ====================

@bp.route('/api/babies/<int:baby_id>/medication-reminders', methods=['POST'])
def add_medication_reminder(baby_id):
    """添加用药提醒"""
    data = json_body()
    # 必填校验（走 as_text：传 list/dict 判 400 而不是绑定 sqlite 时 500）
    ok, medication_name, merr = as_text(data.get('medication_name'), '药品名称',
                                        max_length=NAME_MAX_LENGTH)
    if not ok:
        return jsonify({'success': False, 'message': merr}), 400
    medication_name = medication_name.strip()
    if not medication_name:
        return jsonify({'success': False, 'message': '药品名称不能为空'}), 400
    ok, dosage, derr = as_text(data.get('dosage'), '剂量', max_length=100)
    if not ok:
        return jsonify({'success': False, 'message': derr}), 400
    ok, frequency, ferr = as_text(data.get('frequency'), '频次', max_length=100)
    if not ok:
        return jsonify({'success': False, 'message': ferr}), 400
    ok, note, nerr = as_text(data.get('note'), '备注', max_length=NOTE_MAX_LENGTH)
    if not ok:
        return jsonify({'success': False, 'message': nerr}), 400
    # ⚠ 前端只提交 next_dose_time（submitMedReminder），reminder_time 是我们自己补的。
    # 两个都没填要保留原来的空串默认：validate_datetime 对空值返回的是 None，
    # 而 reminder_time 列是 NOT NULL，写 None 会被数据库拒掉
    # ⇒ 用户「不填时间反而保存不了」（2026-10-04 加归一化时踩过一次）。
    raw_reminder = data.get('reminder_time') or data.get('next_dose_time') or ''
    if not isinstance(raw_reminder, (str, int, float)):
        return jsonify({'success': False, 'message': '提醒时间格式无效'}), 400
    reminder_time = ''
    if raw_reminder:
        ok, reminder_time, terr = validate_datetime(raw_reminder, '提醒时间')
        if not ok:
            return jsonify({'success': False, 'message': terr}), 400

    raw_next = data.get('next_dose_time') or ''
    next_dose_time = ''
    if raw_next:
        ok, next_dose_time, terr2 = validate_datetime(raw_next, '下次用药时间')
        if not ok:
            return jsonify({'success': False, 'message': terr2}), 400

    db = get_db()
    db.execute(
        '''INSERT INTO medication_reminders (baby_id, medication_name, dosage, reminder_time, next_dose_time, frequency, note)
           VALUES (?, ?, ?, ?, ?, ?, ?)''',
        (baby_id, medication_name, dosage, reminder_time, next_dose_time, frequency, note)
    )
    db.commit()
    return jsonify({'success': True})


@bp.route('/api/babies/<int:baby_id>/medication-reminders/<int:record_id>', methods=['PUT'])
def update_medication_reminder(baby_id, record_id):
    """更新用药提醒"""
    data = json_body()
    db = get_db()
    # 先取出原记录：① 不存在就 404（此前 UPDATE 命中 0 行也回 200「成功」）；
    # ② 本次没传的字段沿用原值——medication_name 是 NOT NULL，直接写 None
    #    会撞「数据冲突」400，用户只想改个备注却被拒。
    row = db.execute('SELECT * FROM medication_reminders WHERE id=? AND baby_id=?',
                     (record_id, baby_id)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '用药提醒不存在'}), 404
    existing = dict(row)

    ok, medication_name, merr = as_text(data.get('medication_name') or existing['medication_name'],
                                        '药品名称', max_length=NAME_MAX_LENGTH)
    if not ok:
        return jsonify({'success': False, 'message': merr}), 400
    medication_name = medication_name.strip()
    if not medication_name:
        return jsonify({'success': False, 'message': '药品名称不能为空'}), 400
    dosage = data.get('dosage', existing['dosage'])
    frequency = data.get('frequency', existing['frequency'])
    next_dose_time = data.get('next_dose_time', existing['next_dose_time'])
    ok, dosage, derr = as_text(dosage, '剂量', max_length=100)
    if not ok:
        return jsonify({'success': False, 'message': derr}), 400
    ok, frequency, ferr = as_text(frequency, '频次', max_length=100)
    if not ok:
        return jsonify({'success': False, 'message': ferr}), 400
    if next_dose_time not in (None, ''):
        ok, next_dose_time, terr = validate_datetime(next_dose_time, '下次用药时间')
        if not ok:
            return jsonify({'success': False, 'message': terr}), 400
    note = data.get('note', existing['note'])
    ok, note, nerr = validate_text_length(note, NOTE_MAX_LENGTH, '备注')
    if not ok:
        return jsonify({'success': False, 'message': nerr}), 400
    # is_active 以前裸绑：传字符串 'false' 会把 TEXT 写进 INTEGER 列，
    # 前端 `if (!r.is_active)` 见非空字符串仍判为启用，停用开关肉眼失效；
    # 传 list/dict 则在 SQLite 绑参阶段抛 InterfaceError。统一走 as_flag。
    if 'is_active' in data and data.get('is_active') is not None:
        ok_a, is_active, aerr = as_flag(data.get('is_active'), '启用状态')
        if not ok_a:
            return jsonify({'success': False, 'message': aerr}), 400
    else:
        is_active = 1

    db.execute(
        '''UPDATE medication_reminders
           SET medication_name=?, dosage=?, frequency=?, next_dose_time=?, note=?, is_active=?
           WHERE id=? AND baby_id=?''',
        (medication_name, dosage, frequency, next_dose_time, note,
         is_active, record_id, baby_id)
    )
    db.commit()
    return jsonify({'success': True})


@bp.route('/api/babies/<int:baby_id>/medication-reminders/<int:record_id>', methods=['DELETE'])
def delete_medication_reminder(baby_id, record_id):
    """删除用药提醒"""
    db = get_db()
    cur = db.execute('DELETE FROM medication_reminders WHERE id = ? AND baby_id = ?', (record_id, baby_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '用药提醒不存在'}), 404
    return jsonify({'success': True})


@bp.route('/api/babies/<int:baby_id>/medication-reminders', methods=['GET'])
def get_medication_reminders(baby_id):
    """获取用药提醒列表"""
    db = get_db()
    rows = db.execute('SELECT * FROM medication_reminders WHERE baby_id = ? ORDER BY COALESCE(next_dose_time, reminder_time)', (baby_id,)).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/babies/<int:baby_id>/medication-reminders/<int:record_id>', methods=['GET'])
def get_medication_reminder(baby_id, record_id):
    """获取单条用药提醒"""
    db = get_db()
    row = db.execute('SELECT * FROM medication_reminders WHERE id = ? AND baby_id = ?', (record_id, baby_id)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    return jsonify({'success': True, 'data': row_to_dict(row)})


# ==================== API: 出牙追踪 ====================
# 出牙记录统一到 teething_records 表，接口是 blueprints/development.py 的
# /api/babies/<id>/teething（出牙页 page-teeth 在用）。
#
# ⚠ 这里原本还有一套写 baby_teeth 表的实现（/api/babies/<id>/teeth 增/查/删），
# 7e2ba58 以「前端从未接入」为由把它删了 —— 这个判断是错的：出牙页当时调的正是
# /api/babies/<id>/teeth，被删掉的是页面唯一在用的数据层，出牙页从那以后整页失效
# （列表空、点牙位图静默无反应、删除假装成功）。2026-10-05 已把出牙页改接
# /teething，并给 teething_records 补了 tooth_code（migrations v7）供牙位图定位。
# baby_teeth 表本身保留（历史备份/导出里可能包含它，删表会影响旧备份恢复）。
