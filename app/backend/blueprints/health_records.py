#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
健康档案综合路由 Blueprint。
提供体检记录、生长曲线、指标追踪、健康提醒、发育里程碑、
视力听力筛查、过敏史、喂养摘要、疫苗计划等健康管理功能。

增强功能：
- 完整的错误处理和数据验证
- WHO 生长标准百分位计算
- 疫苗计划管理和自动提醒
- 健康时间线统一视图
- 生长速度分析和异常检测
"""

import datetime
import json
import math
import re
from flask import Blueprint, request, jsonify

from utils import get_db, row_to_dict, rows_to_list, normalize_author, json_body
from validators import validate_enum as _validate_enum, as_text, NOTE_MAX_LENGTH
from user_context import require_not_integration
import growth_utils

bp = Blueprint("health_records", __name__)


# ==================== 数据验证工具 ====================

def _validate_date(date_str, field_name="日期"):
    """验证日期格式"""
    if not date_str:
        return None, f"{field_name}不能为空"
    try:
        datetime.datetime.strptime(str(date_str)[:10], "%Y-%m-%d")
        return str(date_str)[:10], None
    except (ValueError, TypeError):
        return None, f"{field_name}格式无效，应为 YYYY-MM-DD"


def _validate_number(value, min_val=None, max_val=None, field_name="数值"):
    """验证数值范围"""
    if value is None or value == '':
        return None, None
    try:
        num = float(value)
    except (ValueError, TypeError):
        return None, f"{field_name}格式无效"
    # NaN 与任何数比较都是 False，不显式判会被区间判断放行（落库成 NULL）；inf 同
    if not math.isfinite(num):
        return None, f"{field_name}格式无效"
    if min_val is not None and num < min_val:
        return None, f"{field_name}不能小于 {min_val}"
    if max_val is not None and num > max_val:
        return None, f"{field_name}不能大于 {max_val}"
    return num, None


def _safe_execute(db, query, params=()):
    """安全执行 SQL，返回 (success, result_or_error)"""
    try:
        result = db.execute(query, params)
        return True, result
    except Exception as e:
        return False, str(e)


# ==================== 写入端校验（模块内唯一收口）====================
# 体检 / 指标 / 提醒 / 里程碑 / 筛查 / 过敏 / 喂养摘要 七类写入此前各写各的，
# 结果是这些脏数据能直接落库：体温填 999、筛查日期写成 2026-13-40、
# 结果判定存成前端 statusMap 认不出的野串、baby_id 瞎填也照样 201。
# 现在统一走下面这几个函数，每条写入路由都过一遍。

# 医学数值的合理区间：防手误，也防 WHO 百分位换算在极端值上算出无意义的曲线。
_HEALTH_RANGES = {
    "temperature": (25.0, 45.0),           # 摄氏度
    "height": (30.0, 130.0),               # cm
    "weight": (0.5, 45.0),                 # kg
    "head_circumference": (28.0, 60.0),    # cm
    "bmi": (2.0, 40.0),
    "heart_rate": (20.0, 250.0),           # 次/分
    "respiratory_rate": (5.0, 90.0),       # 次/分
    "oxygen_saturation": (40.0, 100.0),    # %
    "age_months": (0, 240),                # 月龄（0-20 岁）
    "actual_age_months": (0, 240),
    "expected_age_months": (0, 240),
    "avg_daily_ml": (0, 5000),             # 日均奶量
    "feeding_frequency": (0, 60),          # 日均次数
    "solid_food_count": (0, 100),          # 辅食种类数
    "weight_gain_month": (-2000, 5000),    # 月增重 g
    "height_gain_month": (-30, 30),        # 月增高 cm
    "summary_value": (0, 10000),
}

_E_RECORD_TYPES = ("routine", "vaccine", "dental", "eye", "blood", "other")
_E_REMINDER_TYPES = ("checkup", "vaccine", "medication", "custom")
_E_MILESTONE_STATUS = ("pending", "achieved", "delayed", "concerned")
_E_MILESTONE_CATEGORIES = ("motor", "fine_motor", "language", "cognitive", "social", "self_care")
_E_SCREENING_TYPES = ("vision_筛查", "hearing_筛查", "vision_诊断", "hearing_诊断")
_E_SCREENING_STATUS = ("normal", "abnormal", "borderline", "pending")
_E_ALLERGY_TYPES = ("food", "drug", "environmental", "other")
_E_ALLERGY_SEVERITY = ("mild", "moderate", "severe", "anaphylaxis")
_E_ALLERGY_STATUS = ("active", "resolved", "monitoring")
_E_FEEDING_TYPES = ("breastmilk", "formula", "mixed", "solid", "")
_E_INDICATOR_STATUS = ("normal", "high", "low", "abnormal")


def _check_baby_exists(db, baby_id):
    """宝宝不存在直接 404。

    少了这一步，任何人拿一个不存在的 baby_id 都能往库里塞记录：
    Overview 统计、导出备份、恢复导入全都按 baby_id 走，孤儿数据会一路污染到换机恢复。
    """
    row = db.execute('SELECT id FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not row:
        return False, f"宝宝不存在（id={baby_id}）"
    return True, None


def _validate_month(month_str, field_name="月份"):
    """喂养摘要按月记。格式必须是 YYYY-MM，否则 UNIQUE(baby_id, record_month) 拦不住「2026/10」这种写法。"""
    if not month_str:
        return None, None
    text = str(month_str).strip()
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", text):
        return None, f"{field_name}格式无效，应为 YYYY-MM"
    return text, None


def _check_field(data, key, errs, label=None, kind="date", enum_values=None):
    """体检一个写入字段：通过就把归一化值写回 data，失败记一条错误并把该字段摘掉（不再写库）。

    kind: date（YYYY-MM-DD）/ month（YYYY-MM）/ number（按 _HEALTH_RANGES 区间）
    空值一律放过——可空列跟 validate_* 的既有口径一致，NOT NULL 的列由调用方单独判。
    """
    if key not in data:
        return
    label = label or key
    raw = data.get(key)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return
    if kind == "month":
        val, err = _validate_month(raw, label)
    elif kind == "number":
        lo, hi = _HEALTH_RANGES.get(key, (None, None))
        val, err = _validate_number(raw, lo, hi, label)
    elif enum_values is not None:
        ok_enum, val, err = _validate_enum(raw, set(enum_values), label)
        if not ok_enum:
            errs.append(err)
            data.pop(key, None)
    else:
        val, err = _validate_date(raw, label)
    if err:
        errs.append(err)
        data.pop(key, None)
    else:
        data[key] = val


def _check_dates(data, keys, errs):
    """批量日期校验"""
    for k in keys:
        _check_field(data, k, errs, kind="date")


def _check_numbers(data, keys, errs):
    """批量数值校验"""
    for k in keys:
        _check_field(data, k, errs, kind="number")


def _check_enum(data, key, errs, enum_values, label=None):
    """批量枚举校验"""
    _check_field(data, key, errs, label=label, kind="enum", enum_values=enum_values)


def _errs_to_response(errs):
    return jsonify({'success': False, 'message': '；'.join(errs)}), 400


def _reject_container_fields(data, allowed=()):
    """请求体标量字段收到 list/dict 时返回错误文案，否则 None。

    这些字段最终都会直接绑 sqlite；对象/数组绑不进去 → InterfaceError → 500。
    白名单只放该接口本来就收数组的字段（如 indicators）。
    """
    for key, val in data.items():
        if key in allowed:
            continue
        if isinstance(val, (list, dict, tuple, set)):
            return f'{key} 格式不正确'
    return None


def _check_texts(data, keys, errs, max_len=NOTE_MAX_LENGTH):
    """文本字段必须为标量（list/dict 判 400 并将该字段摘掉）、不超长，校验后写回归一化字符串。"""
    for key in keys:
        if key not in data:
            continue
        raw = data.get(key)
        if raw is None:
            continue
        if isinstance(raw, (list, dict, tuple, set)):
            errs.append(f'{key} 格式不正确')
            data.pop(key, None)
            continue
        txt = str(raw)
        if len(txt) > max_len:
            errs.append(f'{key} 超出最大长度 {max_len} 字符（当前 {len(txt)}）')
            data.pop(key, None)
            continue
        data[key] = txt


def _check_flag(data, key, errs):
    """0/1 标志位归一化：bool / 0 / 1 / '0' / '1' / 'true' / 'false' 都收；
    传 list/dict 或乱串记错误并摘掉字段（直接绑 sqlite 会 500；"false" 当 1 会反转语义）。
    """
    if key not in data:
        return
    raw = data.get(key)
    if raw is None or raw == '':
        data[key] = 0
        return
    if isinstance(raw, bool):
        data[key] = 1 if raw else 0
        return
    if isinstance(raw, (int, float)) and raw in (0, 1):
        data[key] = int(raw)
        return
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ('0', '1', 'true', 'false'):
            data[key] = 1 if low in ('1', 'true') else 0
            return
    errs.append(f'{key} 格式不正确')
    data.pop(key, None)


# 健康档案的医疗免责提示。前端不写死医学文案（跟 guidance_data.py / ASQ 一个规矩），
# 由这里出、由 /api/health/notice 发，前端只负责渲染。
HEALTH_NOTICE = {
    "title": "健康档案只作家庭记录，不能代替医生诊断",
    "body": (
        "这里保存的是你在医院和家里的观察记录（体检、筛查、过敏、用药、发育里程碑），"
        "仅供日常回顾和跟医生沟通时参考，不能代替医生的专业判断。"
    ),
    "advice": (
        "看到异常指标、发育落后或孩子有明显不适，请尽快到正规医院儿科或儿童保健科就诊；"
        "呼吸困难、抽搐、意识不清、全身皮疹伴腹痛等紧急情况请立即拨打 120。"
    ),
    "scopes": ("体检", "筛查", "过敏", "用药", "里程碑", "ASQ"),
}


# ==================== WHO 生长标准 ====================

# WHO 参考值统一取自 who_data.py 装载进库的 who_*_percentiles 表
# （与 analytics.py / ai_tools.py 同口径），这里只保留"指标 → 表名"的映射。
#
# 历史坑：此前这里有一套硬编码的 WHO_GROWTH_BOYS / WHO_GROWTH_GIRLS 简化表，但内容
# 是坏的——p3 列被写成了和 p50 一样（如身高出生 p3 记成 49.9，实际应为 46.3），
# 于是 `value <= p3` 直接吃掉了「低于中位数」的全部区间，**任何低于中位数的宝宝
# 都会被报成第 3 百分位**；而且 0 月龄身高那行键写成了 {50:...,50:...,97:...}，
# 取 .get(3) 恒为 None，导致 0 月龄身高百分位永远算不出来。
WHO_METRIC_TABLE = {
    'height': 'who_height_percentiles',
    'weight': 'who_weight_percentiles',
    'bmi': 'who_bmi_percentiles',
    'head_circumference': 'who_head_percentiles',
}

# 参考点 → 百分位数值，用于在相邻锚点之间线性插值
_WHO_ANCHORS = (('p3', 3.0), ('p15', 15.0), ('p50', 50.0), ('p85', 85.0), ('p97', 97.0))


def _calc_percentile(value, age_months, metric='height', gender='boy'):
    """按 WHO 参考表估算百分位（0-100 的数值，前端直接展示成"N 分位"）。

    流程：
      1. WHO 表取该性别逐日参考点（0~1856 天全覆盖，无需外推）；
      2. `interpolate_reference` 按日龄线性插值出 p3/p15/p50/p85/p97；
      3. `percentile_from_ref` 在 **z 空间**插值出精确百分位。

    ⚠ 第 3 步不能改成"数值空间线性插值"：p3/p15/p50/p85/p97 对应的 z 依次是
    -1.88/-1.04/0/+1.04/+1.88，数值轴上间距不等，直接连直线会把中段压平，
    实测中位附近偏差 2 个百分点以上（详见 growth_utils.percentile_from_ref）。

    ⚠ 性别映射统一走 growth_utils.resolve_who_sex：'other'/未填不再静默当女童
    而不留痕迹，is_unknown 为真时上层应标注「性别未填，按女童曲线估算」。
    """
    if value is None or age_months is None:
        return None
    table = WHO_METRIC_TABLE.get(metric)
    if not table:
        return None

    sex, _unknown = growth_utils.resolve_who_sex(gender)
    # 参考表以"天"为键，这里用平均月长换算，避免 //30 的累计误差
    age_in_days = float(age_months) * 30.4375

    db = get_db()
    rows = db.execute(
        f'SELECT age_in_days, p3, p15, p50, p85, p97 FROM {table} '
        'WHERE sex = ? ORDER BY age_in_days',
        (sex,)
    ).fetchall()
    # clamp=False：超出 0~1856 天（约 5 岁）不给结论，而不是拿端点曲线硬套
    ref = growth_utils.interpolate_reference(rows, age_in_days, clamp=False)
    if not ref:
        return None
    return growth_utils.percentile_from_ref(float(value), ref)


# ==================== 综合概览 ====================

@bp.route('/api/health/summary/<int:baby_id>', methods=['GET'])
def health_summary(baby_id):
    """获取健康模块综合概览数据"""
    try:
        db = get_db()

        # 体检统计
        checkup_count = db.execute(
            'SELECT COUNT(*) FROM health_records WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]

        latest_record = db.execute(
            'SELECT * FROM health_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1',
            (baby_id,)
        ).fetchone()

        # 待办提醒
        pending_reminders = db.execute(
            'SELECT COUNT(*) FROM health_reminders WHERE baby_id = ? AND is_completed = 0',
            (baby_id,)
        ).fetchone()[0]

        # 疫苗统计
        vaccine_total = db.execute(
            'SELECT COUNT(*) FROM vaccine_details WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]
        vaccine_completed = db.execute(
            "SELECT COUNT(*) FROM vaccine_details WHERE baby_id = ? AND status = 'completed'",
            (baby_id,)
        ).fetchone()[0]
        vaccine_pending = db.execute(
            "SELECT COUNT(*) FROM vaccine_details WHERE baby_id = ? AND status = 'pending'",
            (baby_id,)
        ).fetchone()[0]

        # 里程碑统计
        milestone_total = db.execute(
            'SELECT COUNT(*) FROM milestone_details WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]
        milestone_achieved = db.execute(
            "SELECT COUNT(*) FROM milestone_details WHERE baby_id = ? AND status = 'achieved'",
            (baby_id,)
        ).fetchone()[0]

        # 筛查统计
        screening_count = db.execute(
            'SELECT COUNT(*) FROM screenings WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]
        screening_abnormal = db.execute(
            "SELECT COUNT(*) FROM screenings WHERE baby_id = ? AND result_status IN ('abnormal', 'borderline')",
            (baby_id,)
        ).fetchone()[0]

        # 过敏统计
        allergy_count = db.execute(
            "SELECT COUNT(*) FROM allergy_history WHERE baby_id = ? AND status = 'active'",
            (baby_id,)
        ).fetchone()[0]

        # ASQ 筛查
        asq_count = db.execute(
            'SELECT COUNT(*) FROM asq_screenings WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]
        latest_asq = db.execute(
            'SELECT * FROM asq_screenings WHERE baby_id = ? ORDER BY screening_date DESC LIMIT 1',
            (baby_id,)
        ).fetchone()

        # 喂养摘要月份数
        feeding_months = db.execute(
            'SELECT COUNT(*) FROM feeding_summary WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]

        # 最近疫苗
        latest_vaccine = db.execute(
            "SELECT * FROM vaccine_details WHERE baby_id = ? AND status = 'completed' ORDER BY actual_date DESC LIMIT 1",
            (baby_id,)
        ).fetchone()

        # 即将到期疫苗（30天内）
        today = datetime.date.today()
        upcoming_date = (today + datetime.timedelta(days=30)).strftime('%Y-%m-%d')
        upcoming_vaccines = db.execute(
            """SELECT * FROM vaccine_details 
               WHERE baby_id = ? AND status = 'pending' 
               AND scheduled_date <= ? AND scheduled_date >= ?
               ORDER BY scheduled_date ASC LIMIT 5""",
            (baby_id, upcoming_date, today.strftime('%Y-%m-%d'))
        ).fetchall()

        # 获取宝宝性别用于百分位计算
        baby = db.execute('SELECT gender FROM babies WHERE id = ?', (baby_id,)).fetchone()
        gender = baby['gender'] if baby else 'boy'

        # 计算最新生长百分位
        # 注意：连接设了 row_factory = sqlite3.Row，Row 没有 .get()，
        # 这里必须先转 dict 再判空，否则只要存在体检记录就会 AttributeError → 500。
        latest = dict(latest_record) if latest_record else {}
        latest_height = latest.get('height')
        latest_weight = latest.get('weight')
        height_percentile = None
        weight_percentile = None
        age_m = latest.get('age_months')
        if latest and age_m:
            if latest_height:
                height_percentile = round(_calc_percentile(latest_height, age_m, 'height', gender), 1)
            if latest_weight:
                weight_percentile = round(_calc_percentile(latest_weight, age_m, 'weight', gender), 1)

        # 最近体温 / 是否发热（按该条记录的测量部位阈值判，概览一眼能看到）
        # 表名是 temperature_records（不是 temperatures）
        latest_temp = db.execute(
            "SELECT temperature, measure_time, measure_method, is_fever FROM temperature_records "
            "WHERE baby_id = ? ORDER BY measure_time DESC LIMIT 1",
            (baby_id,),
        ).fetchone()
        latest_temperature = (
            float(latest_temp["temperature"])
            if latest_temp and latest_temp["temperature"] is not None else None
        )
        temperature_time = latest_temp["measure_time"] if latest_temp else None
        # 优先信库里的 is_fever 标记；没有（历史行 / 外部导入）就按**该条记录的测量部位**
        # 阈值现算。原来这里写死 38.0：写入侧用的是 FEVER_THRESHOLDS（腋温 37.5 /
        # 口温 37.8 / 耳温 38.0 / 肛温 38.0），于是 is_fever 为空时一条 37.6℃ 腋温
        # 记录（已经算发烧）在概览里被判成「不发热」，与录入页的结论自相矛盾。
        if latest_temp is not None and latest_temp["is_fever"] is not None:
            has_fever = bool(int(latest_temp["is_fever"]))
        else:
            from blueprints.health import FEVER_THRESHOLDS  # 延迟导入，避免 Blueprint 循环依赖
            _method = (latest_temp["measure_method"] if latest_temp else None) or "ear"
            _threshold = FEVER_THRESHOLDS.get(_method, FEVER_THRESHOLDS["ear"])
            has_fever = bool(latest_temperature is not None and latest_temperature >= _threshold)

        return jsonify({
            'success': True,
            'summary': {
                'checkup_count': checkup_count,
                'latest_height': latest_height,
                'latest_weight': latest_weight,
                'height_percentile': height_percentile,
                'weight_percentile': weight_percentile,
                'latest_record_date': latest_record['record_date'] if latest_record else None,
                'pending_reminders': pending_reminders,
                'vaccine_total': vaccine_total,
                'vaccine_completed': vaccine_completed,
                'vaccine_pending': vaccine_pending,
                'milestone_total': milestone_total,
                'milestone_achieved': milestone_achieved,
                'screening_count': screening_count,
                'screening_abnormal': screening_abnormal,
                'allergy_count': allergy_count,
                'asq_count': asq_count,
                'latest_asq_date': latest_asq['screening_date'] if latest_asq else None,
                'latest_asq_result': latest_asq['result'] if latest_asq else None,
                'feeding_months': feeding_months,
                'latest_vaccine_date': latest_vaccine['actual_date'] if latest_vaccine else None,
                'latest_vaccine_name': latest_vaccine['vaccine_name'] if latest_vaccine else None,
                'latest_temperature': latest_temperature,
                'temperature_time': temperature_time,
                'has_fever': has_fever,
                'upcoming_vaccines': rows_to_list(upcoming_vaccines),
            }
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("health_summary error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '数据加载失败'}), 500


# ==================== 体检记录 ====================

@bp.route('/api/health/records/<int:baby_id>', methods=['GET'])
def health_records_list(baby_id):
    """获取体检记录列表"""
    try:
        db = get_db()
        record_type = request.args.get('type', '')
        query = 'SELECT * FROM health_records WHERE baby_id = ?'
        params = [baby_id]
        if record_type:
            query += ' AND record_type = ?'
            params.append(record_type)
        query += ' ORDER BY record_date DESC'
        rows = db.execute(query, params).fetchall()
        records = rows_to_list(rows)

        # 为每条记录附加 indicators
        for r in records:
            indicators = db.execute(
                'SELECT * FROM health_indicators WHERE record_id = ? ORDER BY indicator_name',
                (r['id'],)
            ).fetchall()
            r['indicators'] = rows_to_list(indicators)

        return jsonify({'success': True, 'data': records, 'records': records})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("health_records_list error: %s", e)
        return jsonify({'success': False, 'message': '数据加载失败'}), 500


@bp.route('/api/health/records/<int:baby_id>', methods=['POST'])
def health_record_create(baby_id):
    """创建体检记录"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400
    bad = _reject_container_fields(data, allowed=('indicators',))
    if bad:
        return jsonify({'success': False, 'message': bad}), 400
    if not data.get('record_date') or not data.get('title'):
        return jsonify({'success': False, 'message': '请填写日期和标题'}), 400

    db = get_db()
    # 体检日期是 NOT NULL 列：缺失会让 sqlite 抛 IntegrityError（前端拿到的是 500 而不是人话）。
    # 顺带给 baby_id 和全部数值/枚举字段过一遍校验，脏数据不落库。
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    errs = []
    _check_field(data, 'record_date', errs, '体检日期')
    _check_dates(data, ('next_visit_date',), errs)
    _check_numbers(data, ('temperature', 'height', 'weight',
                          'head_circumference', 'bmi', 'age_months'), errs)
    _check_enum(data, 'record_type', errs, _E_RECORD_TYPES, '记录类型')
    _check_texts(data, ('title', 'hospital', 'doctor', 'heart_result', 'lung_result',
                        'abdomen_result', 'skin_result', 'bone_result', 'hearing_result',
                        'vision_result', 'blood_result', 'urine_result', 'other_exam',
                        'diagnosis', 'advice', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    cursor = db.execute(
        """INSERT INTO health_records
           (baby_id, record_date, record_type, title, hospital, doctor,
            height, weight, head_circumference, bmi,
            heart_result, lung_result, abdomen_result, skin_result,
            bone_result, hearing_result, vision_result, blood_result,
            urine_result, other_exam, diagnosis, advice, next_visit_date, note, author)
           VALUES (?, ?, ?, ?, ?, ?,  -- baby_id, record_date, record_type, title, hospital, doctor
                   ?, ?, ?, ?,        -- height, weight, head_circumference, bmi
                   ?, ?, ?, ?,        -- heart_result, lung_result, abdomen_result, skin_result
                   ?, ?, ?, ?,        -- bone_result, hearing_result, vision_result, blood_result
                   ?, ?, ?, ?,        -- urine_result, other_exam, diagnosis, advice
                   ?, ?, ?)           -- next_visit_date, note, author""",
        (baby_id, data['record_date'], data.get('record_type', 'routine'),
         data['title'], data.get('hospital', ''), data.get('doctor', ''),
         data.get('height'), data.get('weight'), data.get('head_circumference'),
         data.get('bmi'), data.get('heart_result', ''), data.get('lung_result', ''),
         data.get('abdomen_result', ''), data.get('skin_result', ''),
         data.get('bone_result', ''), data.get('hearing_result', ''),
         data.get('vision_result', ''), data.get('blood_result', ''),
         data.get('urine_result', ''), data.get('other_exam', ''),
         data.get('diagnosis', ''), data.get('advice', ''),
         data.get('next_visit_date'), data.get('note', ''), normalize_author(data))
    )
    record_id = cursor.lastrowid

    # 处理关联指标：指标值必须是数字、判定必须在白名单里（否则整条体检存进去也是脏数据）
    indicators = []
    raw_inds = data.get('indicators', []) or []
    if not isinstance(raw_inds, list):
        return jsonify({'success': False, 'message': '指标列表格式无效'}), 400
    for ind in raw_inds:
        # 每条指标都必须是带名称的对象：以前非 dict / 缺名的元素被静默 continue，
        # 用户录的指标「看起来保存了」却整条消失。不合格一律 400。
        if not isinstance(ind, dict) or not str(ind.get('indicator_name') or '').strip():
            return jsonify({'success': False, 'message': '指标列表格式无效（每条需含指标名称）'}), 400
        if any(isinstance(ind.get(k), (list, dict, tuple, set))
               for k in ('indicator_name', 'indicator_code', 'unit',
                         'reference_text', 'note')):
            return jsonify({'success': False, 'message': '指标字段格式不正确'}), 400
        ind_val, ind_err = _validate_number(ind.get('value'), None, None, '指标值')
        if ind_err:
            return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ind_err}"}), 400
        ref_low, ref_err = _validate_number(ind.get('reference_low'), None, None, '参考下限')
        if ref_err:
            return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ref_err}"}), 400
        ref_high, ref_err = _validate_number(ind.get('reference_high'), None, None, '参考上限')
        if ref_err:
            return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ref_err}"}), 400
        ok_enum, _, ind_status_err = _validate_enum(
            ind.get('result_status') or 'normal', _E_INDICATOR_STATUS, '结果判定')
        if not ok_enum:
            return jsonify({'success': False, 'message':
                            f"{ind['indicator_name']}：{ind_status_err}"}), 400
        indicators.append((ind, ind_val, ref_low, ref_high))
    for ind, ind_val, ref_low, ref_high in indicators:
        db.execute(
            """INSERT INTO health_indicators
               (record_id, baby_id, indicator_name, indicator_code, value, unit,
                reference_low, reference_high, reference_text, result_status, record_date, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (record_id, baby_id, ind['indicator_name'], ind.get('indicator_code', ''),
             ind_val, ind.get('unit', ''), ref_low,
             ref_high, ind.get('reference_text', ''),
             ind.get('result_status') or 'normal', data['record_date'], ind.get('note', ''))
        )

    db.commit()
    return jsonify({'success': True, 'message': '记录已保存', 'id': record_id})


@bp.route('/api/health/records/detail/<int:record_id>', methods=['GET'])
def health_record_detail(record_id):
    """获取体检记录详情（含 indicators）"""
    db = get_db()
    record = db.execute('SELECT * FROM health_records WHERE id = ?', (record_id,)).fetchone()
    if not record:
        return jsonify({'success': False, 'message': '记录不存在'}), 404

    result = row_to_dict(record)
    indicators = db.execute(
        'SELECT * FROM health_indicators WHERE record_id = ? ORDER BY indicator_name',
        (record_id,)
    ).fetchall()
    result['indicators'] = rows_to_list(indicators)
    return jsonify({'success': True, 'record': result})


@bp.route('/api/health/records/detail/<int:record_id>', methods=['PUT'])
def health_record_update(record_id):
    """更新体检记录"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    # 记录不存在就别往下走：此前 UPDATE 命中 0 行也返回 200「记录已更新」，
    # 前端以为改成功了、一刷新还是原样 —— 跟 DELETE 那边同一类假成功。
    # 顺带把记录的 baby_id 取出来：下面是重写 indicators 用的，必须认「记录自己属于谁」，
    # 不能认请求体里那个 baby_id（客户端不传就是 None，指标会从此在按 baby_id 过滤的
    # 指标列表里查不到；传别的宝宝的 id 更是把指标挂到别人名下）。
    row = db.execute('SELECT baby_id FROM health_records WHERE id = ?', (record_id,)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    rec_baby_id = row['baby_id']

    # 改体检同样要过闸：此前 PUT 分支完全裸奔，把「2026-13-40」也能原样 UPDATE 进去，
    # 而且 record_date 改成空串会直接踩 NOT NULL 报 500。
    bad = _reject_container_fields(data, allowed=('indicators',))
    if bad:
        return jsonify({'success': False, 'message': bad}), 400
    if 'indicators' in data and data['indicators'] is not None \
            and not isinstance(data['indicators'], list):
        return jsonify({'success': False, 'message': '指标列表格式无效'}), 400
    errs = []
    if data.get('record_date') is not None:
        _check_field(data, 'record_date', errs, '体检日期')
    _check_dates(data, ('next_visit_date',), errs)
    _check_numbers(data, ('temperature', 'height', 'weight',
                          'head_circumference', 'bmi', 'age_months'), errs)
    _check_enum(data, 'record_type', errs, _E_RECORD_TYPES, '记录类型')
    _check_texts(data, ('title', 'hospital', 'doctor', 'heart_result', 'lung_result',
                        'abdomen_result', 'skin_result', 'bone_result', 'hearing_result',
                        'vision_result', 'blood_result', 'urine_result', 'other_exam',
                        'diagnosis', 'advice', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    fields = []
    values = []
    field_map = [
        'record_date', 'record_type', 'title', 'hospital', 'doctor',
        'height', 'weight', 'head_circumference', 'bmi',
        'heart_result', 'lung_result', 'abdomen_result', 'skin_result',
        'bone_result', 'hearing_result', 'vision_result', 'blood_result',
        'urine_result', 'other_exam', 'diagnosis', 'advice', 'next_visit_date', 'note'
    ]
    for key in field_map:
        if key in data:
            fields.append(f'{key} = ?')
            values.append(data[key])

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(record_id)
    db.execute(f'UPDATE health_records SET {", ".join(fields)} WHERE id = ?', values)

    # 如果提供了 indicators，先删除旧的再插入新的。
    # 删除与重插必须在一个事务里：中途出错要整体回滚，否则旧指标已经被删、新指标没插上，
    # 等于「改一下指标反而把原有指标弄丢了」。
    if 'indicators' in data:
        # 改指标同样校验，否则「指标值填abc」会在这里被 float() 顶出一个 500
        ind_records = []
        for ind in data['indicators'] or []:
            if not isinstance(ind, dict) or not str(ind.get('indicator_name') or '').strip():
                return jsonify({'success': False, 'message': '指标列表格式无效（每条需含指标名称）'}), 400
            if any(isinstance(ind.get(k), (list, dict, tuple, set))
                   for k in ('indicator_name', 'indicator_code', 'unit',
                             'reference_text', 'note')):
                return jsonify({'success': False, 'message': '指标字段格式不正确'}), 400
            ind_val, ind_err = _validate_number(ind.get('value'), None, None, '指标值')
            if ind_err:
                return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ind_err}"}), 400
            ref_low, ref_err = _validate_number(ind.get('reference_low'), None, None, '参考下限')
            if ref_err:
                return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ref_err}"}), 400
            ref_high, ref_err = _validate_number(ind.get('reference_high'), None, None, '参考上限')
            if ref_err:
                return jsonify({'success': False, 'message': f"{ind['indicator_name']}：{ref_err}"}), 400
            ok_enum, _, ind_status_err = _validate_enum(
                ind.get('result_status') or 'normal', _E_INDICATOR_STATUS, '结果判定')
            if not ok_enum:
                return jsonify({'success': False, 'message':
                                f"{ind['indicator_name']}：{ind_status_err}"}), 400
            ind_records.append((ind, ind_val, ref_low, ref_high))
        try:
            db.execute('DELETE FROM health_indicators WHERE record_id = ?', (record_id,))
            for ind, ind_val, ref_low, ref_high in ind_records:
                db.execute(
                    """INSERT INTO health_indicators
                       (record_id, baby_id, indicator_name, indicator_code, value, unit,
                        reference_low, reference_high, reference_text, result_status, record_date, note)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (record_id, rec_baby_id, ind['indicator_name'],
                     ind.get('indicator_code', ''), ind_val,
                     ind.get('unit', ''), ref_low,
                     ref_high, ind.get('reference_text', ''),
                     ind.get('result_status') or 'normal',
                     data.get('record_date', datetime.date.today().strftime('%Y-%m-%d')),
                     ind.get('note', ''))
                )
        except Exception as e:
            db.rollback()
            import logging
            logging.getLogger(__name__).error(
                "health_record_update indicators error: %s", e, exc_info=True)
            return jsonify({'success': False, 'message': '更新指标失败'}), 500

    db.commit()
    return jsonify({'success': True, 'message': '记录已更新'})


@bp.route('/api/health/records/detail/<int:record_id>', methods=['DELETE'])
def health_record_delete(record_id):
    """删除体检记录（级联删除关联指标）"""
    db = get_db()
    # 先删主记录并确认它真的存在：删不到就返回 404，
    # 不能假成功——前端会以为删掉了、列表却还在，这种不一致最难排查。
    cur = db.execute('DELETE FROM health_records WHERE id = ?', (record_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '记录不存在'}), 404
    db.execute('DELETE FROM health_indicators WHERE record_id = ?', (record_id,))
    db.commit()
    return jsonify({'success': True, 'message': '记录已删除'})


# ==================== 生长曲线 ====================

@bp.route('/api/health/trend/<int:baby_id>', methods=['GET'])
def growth_trend(baby_id):
    """获取生长曲线数据（体重/身高/头围/BMI的时间序列）"""
    metric = request.args.get('metric', 'weight')
    metric_field_map = {
        'weight': 'weight',
        'height': 'height',
        'head_circumference': 'head_circumference',
        'bmi': 'bmi'
    }
    field = metric_field_map.get(metric, 'weight')

    db = get_db()
    # 从 growth_records 表读取数据（与成长记录页面数据源一致）
    rows = db.execute(
        f"""SELECT record_date as date, {field} as value
        FROM growth_records
        WHERE baby_id = ? AND {field} IS NOT NULL
        ORDER BY record_date ASC""",
        (baby_id,)
    ).fetchall()

    data = [{'date': r['date'], 'value': r['value']} for r in rows]
    return jsonify({'success': True, 'data': data})


# ==================== 指标追踪 ====================

@bp.route('/api/health/indicators/<int:baby_id>', methods=['GET'])
def health_indicators_list(baby_id):
    """获取健康指标列表"""
    db = get_db()
    name_filter = request.args.get('name', '')
    query = 'SELECT * FROM health_indicators WHERE baby_id = ?'
    params = [baby_id]
    if name_filter:
        query += ' AND indicator_name = ?'
        params.append(name_filter)
    query += ' ORDER BY record_date DESC, indicator_name'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'indicators': rows_to_list(rows)})


# ==================== 健康提醒 ====================

@bp.route('/api/health/reminders/<int:baby_id>', methods=['GET'])
def health_reminders_list(baby_id):
    """获取健康提醒列表"""
    db = get_db()
    show_completed = request.args.get('completed', '')
    query = 'SELECT * FROM health_reminders WHERE baby_id = ?'
    params = [baby_id]
    if show_completed != 'true':
        query += ' AND is_completed = 0'
    query += ' ORDER BY due_date ASC'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'reminders': rows_to_list(rows)})


@bp.route('/api/health/reminders/<int:baby_id>', methods=['POST'])
def health_reminder_create(baby_id):
    """创建健康提醒"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get('title'):
        return jsonify({'success': False, 'message': '请填写标题'}), 400
    ok, title, terr = as_text(data.get('title'), '标题', max_length=200)
    if not ok:
        return jsonify({'success': False, 'message': terr}), 400
    title = title.strip()
    if not title:
        return jsonify({'success': False, 'message': '请填写标题'}), 400
    ok, description, derr = as_text(data.get('description'), '描述', max_length=500)
    if not ok:
        return jsonify({'success': False, 'message': derr}), 400
    ok, note, nerr = as_text(data.get('note'), '备注', max_length=NOTE_MAX_LENGTH)
    if not ok:
        return jsonify({'success': False, 'message': nerr}), 400

    db = get_db()
    # due_date 是 NOT NULL 列：不校验的话，前端空着提交就是 IntegrityError（500）
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    errs = []
    _check_field(data, 'due_date', errs, '到期日期')
    _check_enum(data, 'reminder_type', errs, _E_REMINDER_TYPES, '提醒类型')
    if errs:
        return _errs_to_response(errs)
    if not data.get('due_date'):
        return jsonify({'success': False, 'message': '请填写到期日期'}), 400

    db.execute(
        """INSERT INTO health_reminders
           (baby_id, reminder_type, title, description, due_date, note)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (baby_id, data.get('reminder_type', 'custom'), title,
         description, data.get('due_date'), note)
    )
    db.commit()
    return jsonify({'success': True, 'message': '提醒已添加'})


@bp.route('/api/health/reminders/detail/<int:reminder_id>', methods=['PUT'])
def health_reminder_update(reminder_id):
    """更新健康提醒（含标记完成）"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    errs = []
    _check_field(data, 'due_date', errs, '到期日期')
    _check_enum(data, 'reminder_type', errs, _E_REMINDER_TYPES, '提醒类型')
    _check_flag(data, 'is_completed', errs)
    if errs:
        return _errs_to_response(errs)

    clean = {}
    for key, limit, label in (('title', 200, '标题'), ('description', 500, '描述'),
                              ('note', NOTE_MAX_LENGTH, '备注')):
        if key in data:
            ok, txt, terr = as_text(data[key], label, max_length=limit)
            if not ok:
                return jsonify({'success': False, 'message': terr}), 400
            if key == 'title':
                txt = txt.strip()
                if not txt:
                    return jsonify({'success': False, 'message': '请填写标题'}), 400
            clean[key] = txt
    if 'due_date' in data:
        if not data.get('due_date'):
            return jsonify({'success': False, 'message': '请填写到期日期'}), 400
        clean['due_date'] = data['due_date']
    if 'reminder_type' in data:
        clean['reminder_type'] = data['reminder_type']

    fields = []
    values = []
    for key, val in clean.items():
        fields.append(f'{key} = ?')
        values.append(val)

    if 'is_completed' in data:
        fields.append('is_completed = ?')
        values.append(1 if data['is_completed'] else 0)
        # 取消完成时把完成日期一起清掉：旧代码只在不分叉里写 completed_date，
        # 撤回完成状态后 completed_date 还留着旧日期，导出/时间线仍当「已完成」
        fields.append('completed_date = ?')
        values.append(datetime.date.today().strftime('%Y-%m-%d')
                      if data['is_completed'] else None)

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(reminder_id)
    cur = db.execute(f'UPDATE health_reminders SET {", ".join(fields)} WHERE id = ?', values)
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '提醒不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '提醒已更新'})


@bp.route('/api/health/reminders/detail/<int:reminder_id>', methods=['DELETE'])
def health_reminder_delete(reminder_id):
    """删除健康提醒"""
    db = get_db()
    cur = db.execute('DELETE FROM health_reminders WHERE id = ?', (reminder_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '提醒不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '提醒已删除'})


# ==================== 发育里程碑 ====================

@bp.route('/api/health/milestones/<int:baby_id>', methods=['GET'])
def milestones_list(baby_id):
    """获取发育里程碑列表"""
    db = get_db()
    category = request.args.get('category', '')
    status = request.args.get('status', '')
    query = 'SELECT * FROM milestone_details WHERE baby_id = ?'
    params = [baby_id]
    if category:
        query += ' AND category = ?'
        params.append(category)
    if status:
        query += ' AND status = ?'
        params.append(status)
    query += ' ORDER BY category, expected_age_months ASC'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'milestones': rows_to_list(rows)})


@bp.route('/api/health/milestones/<int:baby_id>', methods=['POST'])
def milestone_create(baby_id):
    """创建发育里程碑"""
    data = json_body()
    if not data or not data.get('milestone_name'):
        return jsonify({'success': False, 'message': '请填写里程碑名称'}), 400
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400

    db = get_db()
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    errs = []
    _check_dates(data, ('achieved_date', 'expected_date'), errs)
    _check_numbers(data, ('expected_age_months', 'actual_age_months'), errs)
    _check_enum(data, 'category', errs, _E_MILESTONE_CATEGORIES, '里程碑分类')
    _check_enum(data, 'status', errs, _E_MILESTONE_STATUS, '里程碑状态')
    _check_texts(data, ('milestone_name', 'milestone_code', 'note'), errs)
    if errs:
        return _errs_to_response(errs)
    if not str(data.get('milestone_name') or '').strip():
        return jsonify({'success': False, 'message': '请填写里程碑名称'}), 400
    db.execute(
        """INSERT INTO milestone_details
           (baby_id, milestone_code, milestone_name, category, expected_age_months,
            achieved_date, actual_age_months, status, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, data.get('milestone_code', ''), data['milestone_name'],
         data.get('category', 'motor'), data.get('expected_age_months'),
         data.get('achieved_date'), data.get('actual_age_months'),
         data.get('status', 'pending'), data.get('note', ''))
    )
    db.commit()
    return jsonify({'success': True, 'message': '里程碑已添加'})


@bp.route('/api/health/milestones/detail/<int:milestone_id>', methods=['PUT'])
def milestone_update(milestone_id):
    """更新发育里程碑"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    errs = []
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400
    _check_dates(data, ('achieved_date', 'expected_date'), errs)
    _check_numbers(data, ('expected_age_months', 'actual_age_months'), errs)
    _check_enum(data, 'category', errs, _E_MILESTONE_CATEGORIES, '里程碑分类')
    _check_enum(data, 'status', errs, _E_MILESTONE_STATUS, '里程碑状态')
    _check_texts(data, ('milestone_name', 'milestone_code', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    fields = []
    values = []
    for key in ('milestone_name', 'milestone_code', 'category', 'expected_age_months',
                'achieved_date', 'actual_age_months', 'status', 'note'):
        if key in data:
            fields.append(f'{key} = ?')
            values.append(data[key])

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(milestone_id)
    cur = db.execute(f'UPDATE milestone_details SET {", ".join(fields)} WHERE id = ?', values)
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '里程碑不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '里程碑已更新'})


@bp.route('/api/health/milestones/detail/<int:milestone_id>', methods=['DELETE'])
def milestone_delete(milestone_id):
    """删除发育里程碑"""
    db = get_db()
    cur = db.execute('DELETE FROM milestone_details WHERE id = ?', (milestone_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '里程碑不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '里程碑已删除'})


@bp.route('/api/health/milestones/template/<int:baby_id>', methods=['POST'])
def milestones_template_init(baby_id):
    """批量生成标准发育里程碑模板（43条）"""
    db = get_db()

    # 检查是否已有记录
    existing = db.execute(
        'SELECT COUNT(*) FROM milestone_details WHERE baby_id = ?', (baby_id,)
    ).fetchone()[0]
    if existing > 0:
        return jsonify({'success': False, 'message': '已存在里程碑记录，不会覆盖'}), 400

    templates = [
        # 大运动 (motor)
        ('motor_roll_over', '翻身', 'motor', 4),
        ('motor_sit_support', '扶坐', 'motor', 4),
        ('motor_sit_alone', '独坐', 'motor', 6),
        ('motor_crawl', '爬行', 'motor', 8),
        ('motor_stand_support', '扶站', 'motor', 9),
        ('motor_stand_alone', '独站', 'motor', 12),
        # 独走按 CDC/AAP 2022「walks alone = 18 月龄（75% 儿童能完成）」定档。
        # 原写 12 月龄，与本项目红黄旗数据「满 18 个月还不会独走」(guidance_data.py)
        # 自相矛盾：12 月龄就暗示"该会走了"，真正该转诊的 18 月龄反而被淹没。
        ('motor_walk', '独走', 'motor', 18),
        ('motor_run', '跑', 'motor', 24),
        ('motor_jump', '双脚跳', 'motor', 24),
        ('motor_climb', '上下楼梯', 'motor', 24),
        # 精细运动 (fine_motor)
        ('fine_grasp', '抓握', 'fine_motor', 3),
        ('fine_transfer', '双手传递', 'fine_motor', 6),
        ('fine_pincer', '钳指抓', 'fine_motor', 9),
        ('fine_stack2', '叠2块积木', 'fine_motor', 12),
        ('fine_stack4', '叠4块积木', 'fine_motor', 15),
        ('fine_stack6', '叠6块积木', 'fine_motor', 18),
        ('fine_draw', '乱画', 'fine_motor', 18),
        ('fine_circle', '画圆形', 'fine_motor', 30),
        ('fine_cross', '画十字', 'fine_motor', 36),
        # 语言 (language)
        ('lang_coo', '咿呀发音', 'language', 2),
        ('lang_ba', '发ba/da音', 'language', 6),
        ('lang_mama', '有意识叫爸妈', 'language', 10),
        ('lang_1word', '说1个词', 'language', 12),
        ('lang_2words', '说2词短语', 'language', 18),
        ('lang_10words', '说10个词', 'language', 18),
        ('lang_sentence', '说简单句', 'language', 24),
        ('lang_sing', '唱短歌', 'language', 30),
        ('lang_tell_story', '讲故事', 'language', 36),
        # 认知 (cognitive)
        ('cog_track', '追视移动物', 'cognitive', 2),
        ('cog_find_hidden', '找隐藏物品', 'cognitive', 9),
        ('cog_pretend', '假扮游戏', 'cognitive', 18),
        ('cog_sort', '分类形状/颜色', 'cognitive', 24),
        ('cog_count', '数数', 'cognitive', 30),
        ('cog_letters', '认识字母', 'cognitive', 36),
        # 社交 (social)
        ('soc_smile', '社会性微笑', 'social', 1),
        ('soc_laugh', '大笑', 'social', 3),
        ('soc_stranger', '认生', 'social', 6),
        ('soc_wave', '挥手再见', 'social', 9),
        ('soc_play', '平行游戏', 'social', 24),
        ('soc_share', '分享', 'social', 30),
        ('soc_cooperate', '合作游戏', 'social', 36),
        # 自理 (self_care)
        ('self_drink', '自己用杯喝', 'self_care', 12),
        ('self_spoon', '自己用勺', 'self_care', 18),
        ('self_undress', '脱衣服', 'self_care', 24),
        ('self_toilet', '示意如厕', 'self_care', 24),
        ('self_dress', '穿简单衣服', 'self_care', 30),
    ]

    for code, name, cat, age_months in templates:
        db.execute(
            """INSERT INTO milestone_details
               (baby_id, milestone_code, milestone_name, category, expected_age_months, status)
               VALUES (?, ?, ?, ?, ?, 'pending')""",
            (baby_id, code, name, cat, age_months)
        )

    db.commit()
    return jsonify({'success': True, 'message': f'已生成 {len(templates)} 条标准发育里程碑'})


# ==================== 视力听力筛查 ====================

@bp.route('/api/health/screenings/<int:baby_id>', methods=['GET'])
def screenings_list(baby_id):
    """获取视力听力筛查列表"""
    db = get_db()
    stype = request.args.get('type', '')
    query = 'SELECT * FROM screenings WHERE baby_id = ?'
    params = [baby_id]
    if stype:
        query += ' AND screening_type = ?'
        params.append(stype)
    query += ' ORDER BY screening_date DESC'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'screenings': rows_to_list(rows)})


@bp.route('/api/health/screenings/<int:baby_id>', methods=['POST'])
def screening_create(baby_id):
    """创建筛查记录"""
    data = json_body()
    if not data or not data.get('screening_type'):
        return jsonify({'success': False, 'message': '请选择筛查类型'}), 400
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400

    db = get_db()
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    # screening_date 是 NOT NULL 列：不校验就是 IntegrityError（500），
    # 而且「2026/10/01」这种写法能原样落进库，列表按日期排序时全部沉底。
    errs = []
    _check_field(data, 'screening_date', errs, '筛查日期')
    _check_dates(data, ('next_screening_date',), errs)
    _check_numbers(data, ('age_months',), errs)
    _check_enum(data, 'screening_type', errs, _E_SCREENING_TYPES, '筛查类型')
    _check_enum(data, 'result_status', errs, _E_SCREENING_STATUS, '结果判定')
    _check_flag(data, 'referral_needed', errs)
    _check_flag(data, 'referral_done', errs)
    _check_texts(data, ('screening_type', 'screening_method', 'hospital', 'doctor',
                        'result_summary', 'detail_left', 'detail_right', 'note'), errs)
    if errs:
        return _errs_to_response(errs)
    if not data.get('screening_date'):
        return jsonify({'success': False, 'message': '请填写筛查日期'}), 400
    db.execute(
        """INSERT INTO screenings
           (baby_id, screening_type, screening_date, age_months, screening_method,
            hospital, doctor, result_summary, result_status, detail_left, detail_right,
            referral_needed, referral_done, next_screening_date, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, data['screening_type'],
         data.get('screening_date'),
         data.get('age_months'), data.get('screening_method', ''),
         data.get('hospital', ''), data.get('doctor', ''),
         data.get('result_summary', ''), data.get('result_status', 'normal'),
         data.get('detail_left', ''), data.get('detail_right', ''),
         data.get('referral_needed', 0), data.get('referral_done', 0),
         data.get('next_screening_date'), data.get('note', ''))
    )
    db.commit()
    return jsonify({'success': True, 'message': '筛查记录已添加'})


@bp.route('/api/health/screenings/detail/<int:screening_id>', methods=['PUT'])
def screening_update(screening_id):
    """更新筛查记录"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400

    errs = []
    _check_field(data, 'screening_date', errs, '筛查日期')
    _check_dates(data, ('next_screening_date',), errs)
    _check_numbers(data, ('age_months',), errs)
    _check_enum(data, 'screening_type', errs, _E_SCREENING_TYPES, '筛查类型')
    _check_enum(data, 'result_status', errs, _E_SCREENING_STATUS, '结果判定')
    _check_flag(data, 'referral_needed', errs)
    _check_flag(data, 'referral_done', errs)
    _check_texts(data, ('screening_type', 'screening_method', 'hospital', 'doctor',
                        'result_summary', 'detail_left', 'detail_right', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    fields = []
    values = []
    for key in ('screening_type', 'screening_date', 'age_months', 'screening_method',
                'hospital', 'doctor', 'result_summary', 'result_status',
                'detail_left', 'detail_right', 'referral_needed', 'referral_done',
                'next_screening_date', 'note'):
        if key in data:
            fields.append(f'{key} = ?')
            values.append(data[key])

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(screening_id)
    cur = db.execute(f'UPDATE screenings SET {", ".join(fields)} WHERE id = ?', values)
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '筛查记录不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '筛查记录已更新'})


@bp.route('/api/health/screenings/detail/<int:screening_id>', methods=['DELETE'])
def screening_delete(screening_id):
    """删除筛查记录"""
    db = get_db()
    cur = db.execute('DELETE FROM screenings WHERE id = ?', (screening_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '筛查记录不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '筛查记录已删除'})


# ==================== 过敏史 ====================

@bp.route('/api/health/allergies/<int:baby_id>', methods=['GET'])
def allergies_list(baby_id):
    """获取过敏史列表"""
    db = get_db()
    atype = request.args.get('type', '')
    status = request.args.get('status', '')
    query = 'SELECT * FROM allergy_history WHERE baby_id = ?'
    params = [baby_id]
    if atype:
        query += ' AND allergen_type = ?'
        params.append(atype)
    if status:
        query += ' AND status = ?'
        params.append(status)
    query += ' ORDER BY severity_level DESC, allergen_name'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'allergies': rows_to_list(rows)})


@bp.route('/api/health/allergies/<int:baby_id>', methods=['POST'])
def allergy_create(baby_id):
    """创建过敏记录"""
    data = json_body()
    if not data or not data.get('allergen_name'):
        return jsonify({'success': False, 'message': '请填写过敏原名称'}), 400
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400

    db = get_db()
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    errs = []
    _check_dates(data, ('first_occurrence_date', 'last_occurrence_date'), errs)
    _check_enum(data, 'allergen_type', errs, _E_ALLERGY_TYPES, '过敏原类型')
    _check_enum(data, 'severity_level', errs, _E_ALLERGY_SEVERITY, '严重程度')
    _check_enum(data, 'status', errs, _E_ALLERGY_STATUS, '过敏状态')
    _check_texts(data, ('allergen_name', 'reaction_detail', 'diagnosis_method',
                        'diagnosed_by', 'management', 'note'), errs)
    if errs:
        return _errs_to_response(errs)
    if not str(data.get('allergen_name') or '').strip():
        return jsonify({'success': False, 'message': '请填写过敏原名称'}), 400
    db.execute(
        """INSERT INTO allergy_history
           (baby_id, allergen_type, allergen_name, reaction_detail, severity_level,
            first_occurrence_date, last_occurrence_date, diagnosis_method,
            diagnosed_by, management, status, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, data.get('allergen_type', 'food'), data['allergen_name'],
         data.get('reaction_detail', ''), data.get('severity_level', 'mild'),
         data.get('first_occurrence_date'), data.get('last_occurrence_date'),
         data.get('diagnosis_method', ''), data.get('diagnosed_by', ''),
         data.get('management', ''), data.get('status', 'active'), data.get('note', ''))
    )
    db.commit()
    return jsonify({'success': True, 'message': '过敏记录已添加'})


@bp.route('/api/health/allergies/detail/<int:allergy_id>', methods=['PUT'])
def allergy_update(allergy_id):
    """更新过敏记录"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    errs = []
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400
    _check_dates(data, ('first_occurrence_date', 'last_occurrence_date'), errs)
    _check_enum(data, 'allergen_type', errs, _E_ALLERGY_TYPES, '过敏原类型')
    _check_enum(data, 'severity_level', errs, _E_ALLERGY_SEVERITY, '严重程度')
    _check_enum(data, 'status', errs, _E_ALLERGY_STATUS, '过敏状态')
    _check_texts(data, ('allergen_name', 'reaction_detail', 'diagnosis_method',
                        'diagnosed_by', 'management', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    fields = []
    values = []
    for key in ('allergen_type', 'allergen_name', 'reaction_detail', 'severity_level',
                'first_occurrence_date', 'last_occurrence_date', 'diagnosis_method',
                'diagnosed_by', 'management', 'status', 'note'):
        if key in data:
            fields.append(f'{key} = ?')
            values.append(data[key])

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(allergy_id)
    cur = db.execute(f'UPDATE allergy_history SET {", ".join(fields)} WHERE id = ?', values)
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '过敏记录不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '过敏记录已更新'})


@bp.route('/api/health/allergies/detail/<int:allergy_id>', methods=['DELETE'])
def allergy_delete(allergy_id):
    """删除过敏记录"""
    db = get_db()
    cur = db.execute('DELETE FROM allergy_history WHERE id = ?', (allergy_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '过敏记录不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '过敏记录已删除'})


# ==================== 喂养摘要 ====================

@bp.route('/api/health/feeding_summary/<int:baby_id>', methods=['GET'])
def feeding_summary_list(baby_id):
    """获取喂养摘要列表"""
    db = get_db()
    rows = db.execute(
        'SELECT * FROM feeding_summary WHERE baby_id = ? ORDER BY record_month DESC',
        (baby_id,)
    ).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'feeding_summary': rows_to_list(rows)})


@bp.route('/api/health/feeding_summary/<int:baby_id>', methods=['POST'])
def feeding_summary_create(baby_id):
    """创建喂养摘要"""
    data = json_body()
    if not data or not data.get('record_month'):
        return jsonify({'success': False, 'message': '请选择月份'}), 400
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400

    db = get_db()
    ok, msg = _check_baby_exists(db, baby_id)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 404
    # record_month 是 NOT NULL 且参与 UNIQUE(baby_id, record_month)：
    # 「2026/10」这种写法会当成另一个月份插进去，同一个月变两条，列表和统计全对不上。
    errs = []
    _check_field(data, 'record_month', errs, '月份', kind='month')
    _check_numbers(data, ('avg_daily_ml', 'feeding_frequency', 'solid_food_count',
                          'weight_gain_month', 'height_gain_month'), errs)
    _check_enum(data, 'feeding_type', errs, _E_FEEDING_TYPES, '喂养方式')
    _check_texts(data, ('feeding_type', 'concerns', 'note'), errs)
    if errs:
        return _errs_to_response(errs)
    db.execute(
        """INSERT INTO feeding_summary
           (baby_id, record_month, feeding_type, avg_daily_ml, feeding_frequency,
            solid_food_count, weight_gain_month, height_gain_month, concerns, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, data['record_month'], data.get('feeding_type', ''),
         data.get('avg_daily_ml'), data.get('feeding_frequency'),
         data.get('solid_food_count'), data.get('weight_gain_month'),
         data.get('height_gain_month'), data.get('concerns', ''), data.get('note', ''))
    )
    db.commit()
    return jsonify({'success': True, 'message': '喂养摘要已添加'})


@bp.route('/api/health/feeding_summary/detail/<int:summary_id>', methods=['PUT'])
def feeding_summary_update(summary_id):
    """更新喂养摘要"""
    db = get_db()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    errs = []
    bad = _reject_container_fields(data)
    if bad:
        return jsonify({'success': False, 'message': bad}), 400
    _check_field(data, 'record_month', errs, '月份', kind='month')
    _check_numbers(data, ('avg_daily_ml', 'feeding_frequency', 'solid_food_count',
                          'weight_gain_month', 'height_gain_month'), errs)
    _check_enum(data, 'feeding_type', errs, _E_FEEDING_TYPES, '喂养方式')
    _check_texts(data, ('feeding_type', 'concerns', 'note'), errs)
    if errs:
        return _errs_to_response(errs)

    fields = []
    values = []
    for key in ('record_month', 'feeding_type', 'avg_daily_ml', 'feeding_frequency',
                'solid_food_count', 'weight_gain_month', 'height_gain_month',
                'concerns', 'note'):
        if key in data:
            fields.append(f'{key} = ?')
            values.append(data[key])

    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400

    values.append(summary_id)
    cur = db.execute(f'UPDATE feeding_summary SET {", ".join(fields)} WHERE id = ?', values)
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '喂养摘要不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '喂养摘要已更新'})


@bp.route('/api/health/feeding_summary/detail/<int:summary_id>', methods=['DELETE'])
def feeding_summary_delete(summary_id):
    """删除喂养摘要"""
    db = get_db()
    cur = db.execute('DELETE FROM feeding_summary WHERE id = ?', (summary_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({'success': False, 'message': '喂养摘要不存在'}), 404
    db.commit()
    return jsonify({'success': True, 'message': '喂养摘要已删除'})


@bp.route('/api/health/feeding_summary/generate/<int:baby_id>', methods=['POST'])
def feeding_summary_generate(baby_id):
    """根据最近6个月的喂养记录自动生成月度摘要"""
    db = get_db()
    today = datetime.date.today()

    # 检查是否已有记录
    existing_months = set(
        row[0] for row in db.execute(
            'SELECT record_month FROM feeding_summary WHERE baby_id = ?', (baby_id,)
        ).fetchall()
    )

    generated_count = 0
    for i in range(6):
        month_date = today - datetime.timedelta(days=i * 30)
        month_str = month_date.strftime('%Y-%m')
        if month_str in existing_months:
            continue

        month_start = f'{month_str}-01'
        month_end_date = (month_date.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)
        month_end = month_end_date.strftime('%Y-%m-%d')

        # 统计当月喂养
        # 🔴 total 会写进 feeding_summary.avg_daily_ml（单位 ml），只能算按毫升记录的类型；
        #    solid 是克，混进来会让月汇总「日均奶量」虚高。count 仍统计所有喂养记录（频次）。
        feeding_stats = db.execute(
            """SELECT COUNT(*) as count,
                      COALESCE(SUM(CASE WHEN feeding_type IN ('breast','bottle','bottle_breast','mixed')
                                        THEN amount ELSE 0 END), 0) as total
               FROM feeding_records
               WHERE baby_id = ? AND date(start_time) >= ? AND date(start_time) <= ?""",
            (baby_id, month_start, month_end)
        ).fetchone()

        if feeding_stats['count'] > 0:
            days_in_month = month_end_date.day
            avg_daily = round(feeding_stats['total'] / days_in_month, 1) if days_in_month > 0 else 0
            avg_freq = round(feeding_stats['count'] / days_in_month, 1) if days_in_month > 0 else 0

            # 判断喂养类型
            feeding_type_row = db.execute(
                """SELECT feeding_type, COUNT(*) as cnt
                   FROM feeding_records
                   WHERE baby_id = ? AND date(start_time) >= ? AND date(start_time) <= ?
                   GROUP BY feeding_type ORDER BY cnt DESC LIMIT 1""",
                (baby_id, month_start, month_end)
            ).fetchone()
            feeding_type = feeding_type_row['feeding_type'] if feeding_type_row else ''

            db.execute(
                """INSERT INTO feeding_summary
                   (baby_id, record_month, feeding_type, avg_daily_ml, feeding_frequency)
                   VALUES (?, ?, ?, ?, ?)""",
                (baby_id, month_str, feeding_type, avg_daily, avg_freq)
            )
            generated_count += 1

    db.commit()
    return jsonify({
        'success': True,
        'message': f'已生成 {generated_count} 个月的喂养摘要'
    })


# ==================== 疫苗计划管理 ====================

# 国家免疫规划疫苗程序表（一类疫苗）
#
# ⚠ 两个硬约束，改表前务必读完：
#
# 1) **版本必须双轨**。2025-01-01 起全国执行新百白破程序（国疾控卫免发〔2024〕20 号）：
#    百白破由 3/4/5 月龄 + 18 月龄（4 剂）改为 **2/4/6 月龄 + 18 月龄 + 6 周岁（5 剂）**，
#    原 6 周岁白破被百白破替代。但对 2025 年前出生的孩子，其已接种的 3/4/5 月龄剂次
#    是按旧程序打的，若统一按新表展示，会把"已完成"判成"漏种 2 月龄那针"。
#    因此按生日分版本：出生日期 >= 2025-01-01 用新版，之前用 2021 版。
#
# 2) **日期必须按日历月算，不能用"N × 30 天"**。月长 28~31 天不等，
#    +30×6=180 天，而"满 6 月龄"在 8 月出生时是 184 天、2 月出生是 181 天，
#    于是 2 月出生的孩子会在还差 1 天满 6 月龄时被提示"今天该打第 3 针乙肝"。
#    本表只存 `months`（月龄），实际日期一律由 growth_utils.add_calendar_months 推。
#    `scheduled_days` 仅为兼容旧字段保留（= months×30），**不得用于算日期**。
#
# 3) **6 周岁那一针不是"老程序就打白破"**。同一份通知的技术方案写明衔接规则：
#    「2025-01-01 起，未满 7 周岁儿童，如 6 周岁尚未接种白破疫苗，应在 6 周岁接种 1 剂
#     百白破疫苗，不再接种白破疫苗；如 6 周岁已接种白破疫苗，不再接种百白破疫苗。」
#    也就是说按生日一刀切（<2025-01-01 全走白破）会算错：2024 年出生的孩子 2030 年才满 6 岁，
#    那时早该打百白破第 5 剂，标成"白破"会让家长照着错名字去打针，
#    且完成判定按（名称+剂次）配对，真种了百白破第 5 剂也匹配不上、反被判漏种。
#    所以老程序的 6 周岁针再按"满 6 周岁是否落在 2025-01-01 之后"细分一次：
#    生日 >= 2019-01-01 的，6 周岁针改为百白破第 5 剂。
VACCINE_SWITCH_DATE = datetime.date(2025, 1, 1)

# 6 周岁针的衔接分界（见上面第 3 条）：生日在这天及以后，6 周岁必然在 2025-01-01 之后。
# 2019-01-01 之前出生的孩子，6 周岁已在旧程序下完成，仍是白破。
DT_SIX_YEAR_SWITCH_BIRTH = datetime.date(2019, 1, 1)


def _vax(name, dose, months, note, type_='free'):
    """构造一条免疫程序条目。months 是唯一权威时点，scheduled_days 只是兼容值。"""
    return {
        'name': name,
        'dose': dose,
        'months': months,
        'scheduled_days': months * 30,
        'type': type_,
        'note': note,
    }


# 2025 版（2025-01-01 及以后出生）
VACCINE_SCHEDULE_2025 = [
    _vax('乙肝疫苗', 1, 0, '出生24小时内'),
    _vax('卡介苗', 1, 0, '出生时'),
    _vax('乙肝疫苗', 2, 1, '1月龄'),
    _vax('脊灰疫苗', 1, 2, '2月龄（灭活）'),
    _vax('百白破疫苗', 1, 2, '2月龄'),
    _vax('脊灰疫苗', 2, 3, '3月龄（灭活）'),
    _vax('脊灰疫苗', 3, 4, '4月龄（减毒活）'),
    _vax('百白破疫苗', 2, 4, '4月龄'),
    _vax('百白破疫苗', 3, 6, '6月龄'),
    _vax('乙肝疫苗', 3, 6, '6月龄'),
    _vax('A群流脑多糖疫苗', 1, 6, '6月龄'),
    _vax('麻腮风疫苗', 1, 8, '8月龄'),
    _vax('乙脑减毒活疫苗', 1, 8, '8月龄'),
    _vax('A群流脑多糖疫苗', 2, 9, '9月龄'),
    _vax('甲肝灭活疫苗', 1, 18, '18月龄'),
    _vax('百白破疫苗', 4, 18, '18月龄'),
    _vax('麻腮风疫苗', 2, 18, '18月龄'),
    _vax('甲肝灭活疫苗', 2, 24, '2岁'),
    _vax('乙脑减毒活疫苗', 2, 24, '2岁'),
    _vax('A群C群流脑多糖疫苗', 1, 36, '3岁'),
    _vax('脊灰疫苗', 4, 48, '4岁（减毒活）'),
    _vax('百白破疫苗', 5, 72, '6周岁'),
    _vax('A群C群流脑多糖疫苗', 2, 72, '6岁'),
]

# 2021 版（2024-12-31 及以前出生）：百白破 3/4/5 月龄 + 18 月龄，6 周岁为白破
VACCINE_SCHEDULE_2021 = [
    _vax('乙肝疫苗', 1, 0, '出生24小时内'),
    _vax('卡介苗', 1, 0, '出生时'),
    _vax('乙肝疫苗', 2, 1, '1月龄'),
    _vax('脊灰疫苗', 1, 2, '2月龄（灭活）'),
    _vax('脊灰疫苗', 2, 3, '3月龄（灭活）'),
    _vax('百白破疫苗', 1, 3, '3月龄'),
    _vax('脊灰疫苗', 3, 4, '4月龄（减毒活）'),
    _vax('百白破疫苗', 2, 4, '4月龄'),
    _vax('百白破疫苗', 3, 5, '5月龄'),
    _vax('乙肝疫苗', 3, 6, '6月龄'),
    _vax('A群流脑多糖疫苗', 1, 6, '6月龄'),
    _vax('麻腮风疫苗', 1, 8, '8月龄'),
    _vax('乙脑减毒活疫苗', 1, 8, '8月龄'),
    _vax('A群流脑多糖疫苗', 2, 9, '9月龄'),
    _vax('甲肝灭活疫苗', 1, 18, '18月龄'),
    _vax('百白破疫苗', 4, 18, '18月龄'),
    _vax('麻腮风疫苗', 2, 18, '18月龄'),
    _vax('甲肝灭活疫苗', 2, 24, '2岁'),
    _vax('乙脑减毒活疫苗', 2, 24, '2岁'),
    _vax('A群C群流脑多糖疫苗', 1, 36, '3岁'),
    _vax('脊灰疫苗', 4, 48, '4岁（减毒活）'),
    _vax('白破疫苗', 1, 72, '6岁'),
    _vax('A群C群流脑多糖疫苗', 2, 72, '6岁'),
]

# 兼容旧引用：默认给"当前适用"的新版。判断某宝宝该用哪版，用 vaccine_schedule_for()
VACCINE_SCHEDULE = VACCINE_SCHEDULE_2025


def vaccine_schedule_for(birthday):
    """返回某出生日期适用的免疫程序，并为每剂算出**实际计划日**。

    返回 list[dict]，键含 name/dose/months/scheduled_days/type/note/scheduled_date。
    scheduled_date 由日历月加算得出（保证"计划日 >= 满月龄当天"），生日不可解析时为 None。
    """
    b = growth_utils.parse_date(birthday)
    table = VACCINE_SCHEDULE_2021 if (b is not None and b < VACCINE_SWITCH_DATE) else VACCINE_SCHEDULE_2025
    # 老程序的 6 周岁针按衔接规则细分（见文件头第 3 条硬约束）
    dt5_at_six = (b is not None and table is VACCINE_SCHEDULE_2021
                  and b >= DT_SIX_YEAR_SWITCH_BIRTH)
    out = []
    for v in table:
        item = dict(v)
        if dt5_at_six and item['name'] == '白破疫苗' and item['months'] == 72:
            item = _vax('百白破疫苗', 5, 72,
                        '6周岁（国疾控卫免发〔2024〕20号衔接：改种百白破第5剂；'
                        '若已按旧程序种过白破，以接种证为准、忽略本项）')
        d = growth_utils.add_calendar_months(b, item['months']) if b is not None else None
        item['scheduled_date'] = d.strftime('%Y-%m-%d') if d else None
        out.append(item)
    return out

# 常见自费疫苗推荐
#
# ⚠ 时点一律用 `months`（月龄）表达，`doses` 只是 `months × 30` 的兼容派生值，
#   和上面免费表同一条规矩：**日期只能由日历月推，N×30 天不是月龄**。
#   此前这里只存天数（60/90/120…），入口再 round(days/30) 折回月龄，
#   看着不出错，但只要有人拿 `doses` 直接加天数，2 月出生的孩子就会早 1~3 天。
#
# ⚠ 每条 note 必须与本条 months 自洽。改表时先看下面三处曾经的矛盾：
#   1) 十三价肺炎：months 原为 90/120/150 天（=3/4/5 月龄），note 却写「2/4/6月龄」。
#      说明书（沛儿13、康泰 13 价）常规程序是 **2、4、6 月龄基础免疫 3 剂 + 12~15 月龄加强 1 剂**，
#      3/4/5 是 7 价时代的对照程序，现行 13 价说明书里没有。已改为 2/4/6 + 12 月龄。
#   2) 水痘：months 为 12/36 月龄（=3 周岁）与中国疾控现行程序一致
#      （12 月龄第 1 剂、3 周岁第 2 剂），note 却写「1岁+4岁」，家长会以为要等到 4 岁。
#   3) Hib：months 为 2/3/4 月龄，note 写「2/4/6月龄」。已按说明书改为 2/4/6 + 18 月龄。
PAID_VACCINES = [
    {'name': '五联疫苗', 'months': [2, 3, 4, 18], 'type': 'paid',
     'note': '替代百白破+脊灰+Hib；2/3/4 月龄基础 3 剂，18 月龄加强'},
    {'name': '十三价肺炎疫苗', 'months': [2, 4, 6, 12], 'type': 'paid',
     'note': '2/4/6 月龄基础 3 剂 + 12~15 月龄加强 1 剂（说明书程序）'},
    {'name': '五价轮状病毒疫苗', 'months': [2, 3, 4], 'type': 'paid',
     'note': '口服；6~12 周龄首剂，每剂间隔 4~10 周，第 3 剂不晚于 32 周龄'},
    {'name': '手足口疫苗(EV71)', 'months': [6, 7], 'type': 'paid',
     'note': '6 月龄~5 岁，2 剂，间隔 1 个月'},
    {'name': '水痘疫苗', 'months': [12, 36], 'type': 'paid',
     'note': '12 月龄第 1 剂、3 周岁第 2 剂（部分地区按 4 岁，两剂至少间隔 3 个月）'},
    {'name': '流感疫苗', 'months': [6], 'type': 'paid',
     'note': '6 月龄起每年接种；6 月龄~8 岁首次接种需 2 剂，间隔≥4 周'},
    {'name': 'AC结合流脑疫苗', 'months': [3, 4, 5], 'type': 'paid',
     'note': '替代 A 群流脑；3 月龄起 3 剂，间隔 1 个月'},
    {'name': 'Hib疫苗', 'months': [2, 4, 6, 18], 'type': 'paid',
     'note': '2/4/6 月龄基础 3 剂 + 18 月龄加强'},
]

# 兼容派生：`doses` = months × 30。只作旧字段残留，**不得用于算日期**。
for _p in PAID_VACCINES:
    _p.setdefault('doses', [m * 30 for m in _p['months']])


@bp.route('/api/health/vaccine/schedule/<int:baby_id>', methods=['GET'])
def vaccine_schedule_get(baby_id):
    """获取宝宝疫苗计划（含已完成和待接种）"""
    try:
        db = get_db()
        baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
        if not baby:
            return jsonify({'success': False, 'message': '宝宝不存在'}), 404

        birth_date = baby['birthday']
        try:
            birth = datetime.datetime.strptime(birth_date[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': '宝宝出生日期无效'}), 400

        # 获取已接种记录
        completed = db.execute(
            "SELECT * FROM vaccine_details WHERE baby_id = ? AND status = 'completed' ORDER BY actual_date",
            (baby_id,)
        ).fetchall()
        completed_map = {}
        for v in completed:
            key = f"{v['vaccine_name']}_{v['dose_number']}"
            completed_map[key] = row_to_dict(v)

        # 生成疫苗计划：程序版本按生日选（2025-01-01 前后百白破程序不同），
        # 计划日由 vaccine_schedule_for 用日历月算，保证不早于满月龄当天
        today = datetime.date.today()
        schedule = []
        for v in vaccine_schedule_for(birth_date):
            sdate = growth_utils.parse_date(v['scheduled_date'])
            if sdate is None:
                return jsonify({'success': False, 'message': '宝宝出生日期超出可计算范围'}), 400
            key = f"{v['name']}_{v['dose']}"
            completed_record = completed_map.get(key)
            status = 'completed' if completed_record else ('overdue' if sdate < today else 'pending')
            schedule.append({
                'vaccine_name': v['name'],
                'dose': v['dose'],
                'months': v['months'],
                'scheduled_date': v['scheduled_date'],
                'type': v['type'],
                'note': v['note'],
                'status': status,
                'actual_date': completed_record.get('actual_date') if completed_record else None,
                'record_id': completed_record.get('id') if completed_record else None,
            })

        return jsonify({
            'success': True,
            'birthday': birth_date,
            'schedule': schedule,
            'completed_count': len(completed),
            'total_count': len(schedule),
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("vaccine_schedule_get error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '加载疫苗计划失败'}), 500


@bp.route('/api/health/vaccine/schedule/init/<int:baby_id>', methods=['POST'])
def vaccine_schedule_init(baby_id):
    """根据出生日期自动生成疫苗计划到 vaccine_details 表"""
    try:
        db = get_db()
        baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
        if not baby:
            return jsonify({'success': False, 'message': '宝宝不存在'}), 404

        birth_date = baby['birthday']
        try:
            birth = datetime.datetime.strptime(birth_date[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return jsonify({'success': False, 'message': '宝宝出生日期无效'}), 400

        # 检查是否已有记录
        existing = db.execute(
            'SELECT COUNT(*) FROM vaccine_details WHERE baby_id = ?', (baby_id,)
        ).fetchone()[0]
        if existing > 0:
            return jsonify({'success': False, 'message': '已存在疫苗记录，不会覆盖'}), 400

        count = 0
        for v in vaccine_schedule_for(birth_date):
            if not v['scheduled_date']:
                db.rollback()
                return jsonify({'success': False, 'message': '宝宝出生日期超出可计算范围'}), 400
            db.execute(
                """INSERT INTO vaccine_details 
                   (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date, status)
                   VALUES (?, ?, ?, ?, ?, 'pending')""",
                (baby_id, v['name'], v['type'], v['dose'], v['scheduled_date'])
            )
            count += 1

        db.commit()
        return jsonify({'success': True, 'message': f'已生成 {count} 条疫苗计划'})
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("vaccine_schedule_init error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '生成疫苗计划失败'}), 500


@bp.route('/api/health/vaccine/paid', methods=['GET'])
def vaccine_paid_list():
    """获取常见自费疫苗推荐列表"""
    return jsonify({'success': True, 'data': PAID_VACCINES, 'vaccines': PAID_VACCINES})


# ==================== 生长曲线增强（含百分位） ====================

@bp.route('/api/health/growth/percentile/<int:baby_id>', methods=['GET'])
def growth_percentile(baby_id):
    """获取生长百分位数据（身高/体重/BMI）"""
    try:
        db = get_db()
        baby = db.execute('SELECT gender, birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
        if not baby:
            return jsonify({'success': False, 'message': '宝宝不存在'}), 404

        sex, sex_unknown = growth_utils.resolve_who_sex(baby['gender'])
        birth = growth_utils.parse_date(baby['birthday'])

        # 获取所有生长记录
        rows = db.execute(
            """SELECT record_date, age_months, height, weight, head_circumference, bmi
               FROM health_records 
               WHERE baby_id = ? AND (height IS NOT NULL OR weight IS NOT NULL)
               ORDER BY record_date ASC""",
            (baby_id,)
        ).fetchall()

        height_data = []
        weight_data = []
        bmi_data = []

        for r in rows:
            # 日龄由 record_date − 生日 现算。
            # ⚠ 不能读 health_records.age_months：这张表的所有写入路径
            # （health_records.py / ai_tools.py / health.py 的 INSERT）都不写该列，
            # 建表默认 NULL，于是 age 恒为 None → 每行 continue → 本接口永远返回
            # 三个空数组，「生长曲线百分位」整块功能实际是死的。
            # 仅当生日缺失时才退回到 age_months（老库兼容）。
            age_days = None
            if birth is not None:
                rd = growth_utils.parse_date(r['record_date'])
                if rd is not None:
                    age_days = max((rd - birth).days, 0)
            if age_days is None:
                if r['age_months'] is None:
                    continue
                age_days = float(r['age_months']) * 30.4375

            age = round(age_days / 30.4375, 1)
            if r['height']:
                pct = _calc_percentile(r['height'], age, 'height', sex)
                height_data.append({
                    'date': r['record_date'],
                    'age_months': age,
                    'value': r['height'],
                    'percentile': pct,
                })
            if r['weight']:
                pct = _calc_percentile(r['weight'], age, 'weight', sex)
                weight_data.append({
                    'date': r['record_date'],
                    'age_months': age,
                    'value': r['weight'],
                    'percentile': pct,
                })
            if r['bmi']:
                pct = _calc_percentile(r['bmi'], age, 'bmi', sex)
                bmi_data.append({
                    'date': r['record_date'],
                    'age_months': age,
                    'value': r['bmi'],
                    'percentile': pct,
                })

        return jsonify({
            'success': True,
            'gender': sex,
            'gender_unknown': sex_unknown,
            'height_data': height_data,
            'weight_data': weight_data,
            'bmi_data': bmi_data,
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("growth_percentile error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '加载生长百分位数据失败'}), 500


# ==================== 生长速度分析 ====================

# 口径与真值源（本轮统一，勿再在调用方写阈值）：
#   · 体重速度正常带 growth_utils._WEIGHT_BANDS（g/天）：0-3 月 20-35、3-6 月 10-25、
#     6-12 月 6-18、12-24 月 4-12、24 月+ 3-9；
#   · 身高速度正常带 growth_utils._HEIGHT_BANDS（cm/天）：0-3 月 0.07-0.13、
#     3-6 月 0.045-0.09、6-12 月 0.030-0.065、12-24 月 0.020-0.045、24 月+ 0.014-0.035。
#   分档与数值依据 WHO Child Growth Standards（WHO, 2006）的月龄分档及 WHO 生长速度
#   参考（0-3 月龄约 20-35 g/天、2-4 cm/月，随月龄逐档递减）。
#   本端点与 blueprints/growth.py::get_record_growth_correlation 调用同一批函数，
#   防止「同一份数据、两个页面两个结论」。
#
# 旧实现的两个致命问题（本轮修掉）：
#   1) 速度 = 末两条相减 / 间隔 × 30。家长连量两天，家用秤 ±50g、身长 ±0.5cm 的测量
#      误差被放大成「±50g/天」「0.5cm/天」，结论逐次翻转，还会触发「增长偏慢，建议
#      咨询医生」这种让家长半夜睡不着的话。现在一律走
#      growth_utils.velocity_from_points（多时点最小二乘），且总跨度 <
#      VELOCITY_MIN_SPAN_DAYS（14 天）不出结论，只回「跨度不足，暂不评估」。
#   2) 阈值写死且只覆盖 0-12 月龄：身高 <2 / <1 cm/月、体重 <400 / <200 g/月，
#      13 月龄以上完全不判（2 岁真正常 90~270 g/月，涨 900 g/月也不提示）；
#      而「>5cm/月」「>1500g/月」这类上界又不分年龄。现在上下界都来自
#      growth_utils.velocity_band(kind, age_months) 同一张分档表。

@bp.route('/api/health/growth/velocity/<int:baby_id>', methods=['GET'])
def growth_velocity(baby_id):
    """分析生长速度（身高/体重分别取点，按实际月龄分档判定）"""
    try:
        db = get_db()
        rows = db.execute(
            """SELECT record_date, age_months, height, weight
               FROM health_records
               WHERE baby_id = ?
               ORDER BY record_date ASC""",
            (baby_id,)
        ).fetchall()

        # 身高、体重分别取点。旧 SQL 要求 height 和 weight 同时非空，
        # 只记体重的家庭会被判「需要至少2条生长记录」，明明已有几十条体重数据。
        height_points = [(r['record_date'], r['height']) for r in rows if r['height'] is not None]
        weight_points = [(r['record_date'], r['weight']) for r in rows if r['weight'] is not None]
        h_vel = growth_utils.velocity_from_points(height_points)
        w_vel = growth_utils.velocity_from_points(weight_points)
        if not h_vel and not w_vel:
            return jsonify({
                'success': True,
                'message': '需要至少2条生长记录才能分析速度',
                'velocity': None,
            })

        # 月龄：先取最近一条有数据记录里填的 age_months；没填就按生日+该记录日期
        # 推算（早产儿走纠正月龄）。算不出月龄只给数值，不下分龄结论 ——
        # 旧代码 `or 0` 把「没填」当 0 月龄，2 岁孩子的 0.5cm/月 会被套进
        # 「0-3 月龄 <2cm/月」误报增长偏慢。
        age_months = None
        last_date = None
        for r in reversed(rows):
            if r['height'] is None and r['weight'] is None:
                continue
            if last_date is None:
                last_date = r['record_date']
            if r['age_months'] is not None:
                age_months = r['age_months']
                break
        if age_months is None:
            try:
                baby = db.execute('SELECT birthday, due_date FROM babies WHERE id = ?',
                                  (baby_id,)).fetchone()
                if baby and baby['birthday']:
                    age_months, _ = growth_utils.corrected_age_months(
                        baby['birthday'], baby['due_date'], last_date)
            except Exception:
                age_months = None

        def _assess(vel, kind):
            """返回 (结论, 参考带)。结论取值：正常/偏慢/偏快/跨度不足…/月龄未知…"""
            if not vel:
                return None, None
            band = growth_utils.velocity_band(kind, age_months)
            if not vel['reliable']:
                return ('记录跨度不足 %d 天，暂不评估'
                        % growth_utils.VELOCITY_MIN_SPAN_DAYS), band
            if age_months is None or band is None:
                return '月龄未知，暂不评估', band
            daily = vel['daily'] * 1000 if kind == 'weight' else vel['daily']
            fn = (growth_utils.assess_weight_velocity if kind == 'weight'
                  else growth_utils.assess_height_velocity)
            return fn(daily, age_months), band

        height_assessment, height_band = _assess(h_vel, 'height')
        weight_assessment, weight_band = _assess(w_vel, 'weight')

        alerts = []
        if height_assessment == '偏慢':
            alerts.append({'type': 'warning',
                           'message': '身高增长低于同期正常带，建议咨询儿科医生评估'})
        elif height_assessment == '偏快':
            alerts.append({'type': 'info',
                           'message': '身高增长较快；身长测量误差较大，建议 1~3 个月复测确认'})
        if weight_assessment == '偏慢':
            alerts.append({'type': 'warning',
                           'message': '体重增长低于同期正常带，建议咨询儿科医生'})
        elif weight_assessment == '偏快':
            alerts.append({'type': 'warning',
                           'message': '体重增长高于同期正常带，注意喂养量与活动量，必要时咨询医生'})

        # 兼容旧字段：height_cm_per_month / weight_g_per_month 仍按「每月」给值，
        # 但值改为多时点最小二乘斜率 ×30（比末两条相减稳），period_days 是整个序列跨度。
        _span = max([v['span_days'] for v in (h_vel, w_vel) if v] or [0])
        _series = height_points if (h_vel and h_vel['span_days'] == _span) else weight_points
        return jsonify({
            'success': True,
            'velocity': {
                # 用 `is not None`：体重刚好没变（0.0）是有效结论，
                # 旧写法 `if height_velocity` 会把 0.0 当成「没算出来」返回 null
                'height_cm_per_month': round(h_vel['daily'] * 30, 2) if h_vel else None,
                'weight_g_per_month': round(w_vel['daily'] * 30 * 1000, 0) if w_vel else None,
                'period_days': _span,
                'from_date': _series[0][0] if _series else None,
                'to_date': _series[-1][0] if _series else None,
                'n_points': {'height': len(height_points), 'weight': len(weight_points)},
            },
            'age_months': age_months,
            'height_assessment': height_assessment,
            'weight_assessment': weight_assessment,
            'basis': {
                'height': h_vel,
                'weight': w_vel,
                'min_span_days': growth_utils.VELOCITY_MIN_SPAN_DAYS,
            },
            'reference': {'height': height_band, 'weight': weight_band},
            'alerts': alerts,
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("growth_velocity error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '分析生长速度失败'}), 500


# ==================== 健康时间线 ====================

@bp.route('/api/health/timeline/<int:baby_id>', methods=['GET'])
def health_timeline(baby_id):
    """获取宝宝健康时间线（所有健康事件按日期排序）"""
    try:
        db = get_db()
        baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
        if not baby:
            return jsonify({'success': False, 'message': '宝宝不存在'}), 404

        birth_date = baby['birthday']
        try:
            birth = datetime.datetime.strptime(birth_date[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            birth = datetime.date.today()

        timeline = []

        # 体检记录
        records = db.execute(
            "SELECT id, record_date, record_type, title, height, weight FROM health_records WHERE baby_id = ?",
            (baby_id,)
        ).fetchall()
        for r in records:
            timeline.append({
                'date': r['record_date'],
                'type': 'checkup',
                'category': '体检',
                'title': r['title'],
                'detail': f"类型: {r['record_type']}" + (f" | 身高: {r['height']}cm" if r['height'] else '') + (f" | 体重: {r['weight']}kg" if r['weight'] else ''),
                'record_id': r['id'],
            })

        # 疫苗记录
        vaccines = db.execute(
            "SELECT id, vaccine_name, dose_number, actual_date, scheduled_date, status FROM vaccine_details WHERE baby_id = ?",
            (baby_id,)
        ).fetchall()
        for v in vaccines:
            event_date = v['actual_date'] or v['scheduled_date']
            if event_date:
                timeline.append({
                    'date': event_date,
                    'type': 'vaccine',
                    'category': '疫苗',
                    'title': f"{v['vaccine_name']} (第{v['dose_number']}针)",
                    'detail': f"状态: {v['status']}",
                    'record_id': v['id'],
                })

        # 里程碑
        milestones = db.execute(
            "SELECT id, milestone_name, achieved_date, status, category FROM milestone_details WHERE baby_id = ? AND achieved_date IS NOT NULL",
            (baby_id,)
        ).fetchall()
        for m in milestones:
            timeline.append({
                'date': m['achieved_date'],
                'type': 'milestone',
                'category': '里程碑',
                'title': m['milestone_name'],
                'detail': f"类别: {m['category']}",
                'record_id': m['id'],
            })

        # 筛查记录
        screenings = db.execute(
            "SELECT id, screening_type, screening_date, result_status FROM screenings WHERE baby_id = ?",
            (baby_id,)
        ).fetchall()
        for s in screenings:
            timeline.append({
                'date': s['screening_date'],
                'type': 'screening',
                'category': '筛查',
                'title': s['screening_type'],
                'detail': f"结果: {s['result_status']}",
                'record_id': s['id'],
            })

        # 过敏记录
        allergies = db.execute(
            "SELECT id, allergen_name, first_occurrence_date, severity_level FROM allergy_history WHERE baby_id = ?",
            (baby_id,)
        ).fetchall()
        for a in allergies:
            if a['first_occurrence_date']:
                timeline.append({
                    'date': a['first_occurrence_date'],
                    'type': 'allergy',
                    'category': '过敏',
                    'title': a['allergen_name'],
                    'detail': f"严重程度: {a['severity_level']}",
                    'record_id': a['id'],
                })

        # 按日期倒序排列
        timeline.sort(key=lambda x: x['date'], reverse=True)

        # 限制返回数量
        limit = request.args.get('limit', 50, type=int)
        timeline = timeline[:limit]

        return jsonify({
            'success': True,
            'birthday': birth_date,
            'total_events': len(timeline),
            'timeline': timeline,
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("health_timeline error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '加载健康时间线失败'}), 500


# ==================== 医疗免责提示 ====================

@bp.route('/api/health/notice')
def health_notice():
    """健康档案的统一免责提示。

    体检、筛查、过敏、用药这几类进来的是医院真实结果，APP 只做记录不做判读。
    界面上必须常驻一句「不能代替医生诊断 / 异常请就医」，否则家长会把自己记的数字
    当成结论。文案由后端出（跟 guidance_data.py 一个规矩），前端只负责渲染。
    """
    return jsonify({'success': True, 'notice': HEALTH_NOTICE})


# 注意：曾有一个重复注册的 POST /api/health/records/<baby_id>「增强版」实现，
# 与上方 health_record_create 路由冲突且使用错误列名 birth_date（实际为 birthday），
# 属于永不可达的死代码，已移除（路由冲突修复）。


# ==================== 健康随访规划（0-6 岁儿童健康随访预约卡） ====================
# 既有的体检记录是「回顾」（去过哪），这里补「规划」（该什么时候去）。
# 数据基于《0-6 岁儿童健康随访预约卡》的常规安排，
# 只提示不判读：建议日期 = 出生 + 月龄 × 30.44 天，实际以社区/妇幼安排为准。
# premature_only=True 的是「高危早产儿增加的随访」，仅 is_premature=1 的宝宝可见。
FOLLOWUP_SCHEDULE = [
    # 常规随访（所有儿童）
    {'label': '1月龄', 'age_months': 1, 'premature_only': False, 'location': '社区（儿童健康管理建档）'},
    {'label': '3月龄', 'age_months': 3, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '6月龄', 'age_months': 6, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '8月龄', 'age_months': 8, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '12月龄', 'age_months': 12, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '18月龄', 'age_months': 18, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '24月龄', 'age_months': 24, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '30月龄', 'age_months': 30, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '36月龄', 'age_months': 36, 'premature_only': False, 'location': '社区、区妇幼、市妇幼'},
    {'label': '4岁', 'age_months': 48, 'premature_only': False, 'location': '社区'},
    {'label': '5岁', 'age_months': 60, 'premature_only': False, 'location': '社区'},
    {'label': '6岁', 'age_months': 72, 'premature_only': False, 'location': '社区'},
    # 高危早产儿增加的随访（灰色行，仅早产宝宝展示）
    {'label': '42天-2月龄(早产)', 'age_months': 1.4, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
    {'label': '4月龄(早产)', 'age_months': 4, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
    {'label': '5月龄(早产)', 'age_months': 5, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
    {'label': '10月龄(早产)', 'age_months': 10, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
    {'label': '15月龄(早产)', 'age_months': 15, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
    {'label': '21月龄(早产)', 'age_months': 21, 'premature_only': True, 'location': '社区、区妇幼、市妇幼'},
]


# 随访对账窗口：允许提前 15 天 / 延后 30 天。
# 上限不宜再大：档位最小间隔是 3 个月（6→9 月龄），窗口超过 ±45 天就会开始互相抢记录。
FOLLOWUP_MATCH_EARLY = 15
FOLLOWUP_MATCH_LATE = 30


def _followup_suggested_date(birthday, age_months):
    """建议日期 = 满 age_months 月龄当天（日历月加算），生日无效返回 None。

    ⚠ 不再用 "出生 + 月龄×30.44 天"：随访档位是按**满月龄**定的，
    +30.44×18 = +548 天，而满 18 月龄在 8 月出生是 +549 天，
    差了 1 天就足够让「今天该去体检」提前一天弹出来。
    档位里的 1.4 月龄（42 天早产随访）这种小数月，整数部分走日历月、
    小数部分按 30.4375 天折算（1.4 → 满 1 月龄 + 12 天 = 42 天，正好对上）。
    """
    birth = growth_utils.parse_date(birthday)
    if birth is None:
        return None
    try:
        whole = int(float(age_months))
        frac = float(age_months) - whole
    except (TypeError, ValueError):
        return None
    base = growth_utils.add_calendar_months(birth, whole)
    if base is None:
        return None
    try:
        return base + datetime.timedelta(days=round(frac * 30.4375))
    except (OverflowError, ValueError):
        # 历史脏生日 9999-12-31 + 偏移超出 date 上限
        return None


def build_followup_items(db, baby):
    """
    构建随访清单（schedule 路由与 dashboard 共用，改口径两处一起变）。
    baby: babies 行（需 birthday / is_premature）。

    对账规则：把体检记录「归给日期最接近的那一档」，窗口为 [建议-15天, 建议+30天]；
    某档分到记录 → done。一条记录只算一档，避免同一次体检把相邻档一起点亮。
    体检通常允许前后浮动，所以不自作主张要求"恰好当天"，但也拒绝一次体检顶多档。
    """
    birthday = (baby['birthday'] or '') if 'birthday' in baby.keys() else ''
    is_premature = bool(baby['is_premature']) if 'is_premature' in baby.keys() else False

    plans = {
        r['age_months']: row_to_dict(r)
        for r in db.execute(
            'SELECT * FROM followup_plans WHERE baby_id = ?', (baby['id'],)
        ).fetchall()
    }
    # 一次拉全部体检日期，Python 内比对（体检记录量级很小，不值得按档查库）
    checkup_dates = []
    try:
        checkup_dates = [
            r[0][:10] for r in db.execute(
                'SELECT record_date FROM health_records WHERE baby_id = ? '
                "AND record_type IN ('routine','vaccine','other') ORDER BY record_date",
                (baby['id'],),
            ).fetchall()
        ]
    except Exception:
        pass  # 表不可用时退化为「不对账」，清单照出

    today = datetime.date.today()

    # 对账预分配：**一条体检记录只能算一档**，归给日期距离最近的那一档。
    # 窗口 [-15, +30] 天：体检允许略早（社区常提前约）和略晚，但超出这个范围的
    # 多半是"另一档"的体检 —— 原来每档各自用 [-15, +60] 去找，同一条记录
    # 会把相邻几档一起点亮（0/1/2 月龄这种密集档尤其明显），随访清单一夜全绿。
    slots = [
        s for s in FOLLOWUP_SCHEDULE
        if not (s['premature_only'] and not is_premature)
    ]
    suggested_map = {
        i: _followup_suggested_date(birthday, slot['age_months'])
        for i, slot in enumerate(slots)
    }
    assigned = {i: [] for i in range(len(slots))}
    for d in checkup_dates:
        rd = growth_utils.parse_date(d)
        if rd is None:
            continue
        best = None  # (index, 距离天数)，取绝对距离最小者
        for i, sug in suggested_map.items():
            if sug is None:
                continue
            dist = (rd - sug).days
            if -FOLLOWUP_MATCH_EARLY <= dist <= FOLLOWUP_MATCH_LATE:
                if best is None or abs(dist) < abs(best[1]):
                    best = (i, dist)
        if best is not None:
            assigned[best[0]].append(d)

    items = []
    for idx, slot in enumerate(slots):
        suggested = suggested_map[idx]
        plan = plans.get(slot['age_months']) or {}
        planned = plan.get('planned_date') or ''
        anchor = planned[:10] if planned else (suggested.isoformat() if suggested else '')
        days_left = None
        if anchor:
            try:
                days_left = (
                    datetime.datetime.strptime(anchor[:10], '%Y-%m-%d').date() - today
                ).days
            except (ValueError, TypeError):
                days_left = None

        # 对账：本档分到了体检记录 → 已完成
        status = plan.get('status') or 'planned'
        if assigned.get(idx):
            status = 'done'

        items.append({
            'label': slot['label'],
            'age_months': slot['age_months'],
            'location': slot['location'],
            'premature_only': slot['premature_only'],
            'suggested_date': suggested.isoformat() if suggested else None,
            'planned_date': planned[:10] if planned else None,
            'note': plan.get('note') or '',
            'days_left': days_left,
            'status': status,
        })

    items.sort(key=lambda x: (x['age_months']))
    return is_premature, items


@bp.route('/api/health/followup/schedule/<int:baby_id>', methods=['GET'])
def followup_schedule_get(baby_id):
    """获取宝宝的随访清单：每档的建议日期 + 已设预约日期 + 距今天数 + 对账状态。"""
    try:
        db = get_db()
        baby = db.execute(
            'SELECT id, birthday, is_premature FROM babies WHERE id = ?', (baby_id,)
        ).fetchone()
        if not baby:
            return jsonify({'success': False, 'message': '宝宝不存在'}), 404

        is_premature, items = build_followup_items(db, baby)
        upcoming = [i for i in items if i['status'] != 'done' and i['days_left'] is not None and i['days_left'] >= 0]
        return jsonify({
            'success': True,
            'data': {
                'is_premature': is_premature,
                'items': items,
                'next': upcoming[0] if upcoming else None,
            },
        })
    except Exception as e:
        import logging
        logging.getLogger(__name__).error("followup_schedule_get error: %s", e, exc_info=True)
        return jsonify({'success': False, 'message': '数据加载失败'}), 500


@bp.route('/api/health/followup/plan/<int:baby_id>', methods=['PUT'])
@require_not_integration
def followup_plan_put(baby_id):
    """设置/修改某档随访的预约日期（upsert）。"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400
    age_months = data.get('age_months')
    if isinstance(age_months, bool) or not isinstance(age_months, (int, float)) \
            or not math.isfinite(age_months) or age_months < 0 or age_months > 84:
        return jsonify({'success': False, 'message': '月龄档无效'}), 400
    known = {s['age_months'] for s in FOLLOWUP_SCHEDULE}
    if float(age_months) not in {float(k) for k in known}:
        return jsonify({'success': False, 'message': '不是预约卡内的随访档'}), 400

    planned = data.get('planned_date') or ''
    if planned:
        # _validate_date 返回 (归一化值, 错误)——归一化回写，脏格式不落库
        planned_norm, derr = _validate_date(planned, '预约日期')
        if derr or not planned_norm:
            return jsonify({'success': False, 'message': derr or '预约日期无效'}), 400
        planned = planned_norm

    db = get_db()
    ok_baby, baby_msg = _check_baby_exists(db, baby_id)
    if not ok_baby:
        return jsonify({'success': False, 'message': baby_msg}), 404
    ok_note, note, nerr = as_text(data.get('note'), '备注', max_length=200)
    if not ok_note:
        return jsonify({'success': False, 'message': nerr}), 400
    note = note.strip()[:200]
    db.execute(
        """INSERT INTO followup_plans (baby_id, age_months, planned_date, status, note)
           VALUES (?, ?, ?, 'planned', ?)
           ON CONFLICT(baby_id, age_months)
           DO UPDATE SET planned_date = excluded.planned_date,
                         note = excluded.note,
                         updated_at = datetime('now', 'localtime')""",
        (baby_id, float(age_months), planned, note),
    )
    db.commit()
    return jsonify({'success': True, 'message': '预约已保存'})


@bp.route('/api/health/followup/plan/<int:baby_id>', methods=['DELETE'])
@require_not_integration
def followup_plan_delete(baby_id):
    """取消某档随访的预约。"""
    age_months = request.args.get('age_months', type=float)
    if age_months is None:
        return jsonify({'success': False, 'message': '缺少月龄参数'}), 400
    db = get_db()
    # ⚠ _check_baby_exists 返回 (ok, msg) 元组；元组恒为真，"if not _check_baby_exists(...)"
    # 永远进不去 404 分支（已踩过：幽灵 baby_id 照样写入 followup_plans）。
    ok_baby, baby_msg = _check_baby_exists(db, baby_id)
    if not ok_baby:
        return jsonify({'success': False, 'message': baby_msg}), 404
    cur = db.execute(
        'DELETE FROM followup_plans WHERE baby_id = ? AND age_months = ?',
        (baby_id, age_months),
    )
    db.commit()
    return jsonify({'success': True, 'deleted': cur.rowcount})
