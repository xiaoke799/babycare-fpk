#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
疫苗管理路由 Blueprint。
提供疫苗记录增删改查、标准接种计划、疫苗详情、统计时间线等功能。

统一使用 vaccine_details 表作为数据源，支持完整的不良反应追踪、
接种单位记录、批号管理、统计分析和导出功能。
"""

import datetime
import csv
import io
import math
from flask import Blueprint, request, jsonify, Response

from utils import get_db, row_to_dict, rows_to_list, normalize_author, json_body
from validators import (validate_date, validate_enum, validate_text_length, as_text, as_flag,
                        NOTE_MAX_LENGTH, NAME_MAX_LENGTH)

bp = Blueprint("vaccines", __name__)

# 枚举与前端下拉逐值对齐（app.js: formVaccineStatus / formVaccineType /
# formVaccineReactionSeverity 三个 select 的 option value）。
VALID_VACCINE_TYPES = {"free", "paid"}
VALID_VACCINE_STATUS = {"pending", "completed", "delayed", "skipped"}
VALID_REACTION_SEVERITY = {"none", "mild", "moderate", "severe"}

# 疫苗日期列（纯日期语义，走 validate_date 而不是 validate_datetime）
_VACCINE_DATE_FIELDS = ('scheduled_date', 'actual_date', 'next_dose_date',
                        'antibody_test_date')
# 短文本列（名称/厂家/批号/医院/医生/部位/抗体结果）
_VACCINE_SHORT_FIELDS = ('manufacturer', 'batch_number', 'hospital', 'doctor',
                         'injection_site', 'antibody_result')
# 长文本列（反应详情/备注）
_VACCINE_LONG_FIELDS = ('reaction_detail', 'note')


def _validate_vaccine_payload(data, require_name=True):
    """校验并归一化疫苗写入入参。返回 (clean_dict, error_message)。

    POST 与 PUT 共用：PUT 只校验「本次传了的字段」（key in data 才算），
    没传的字段不碰——编辑时改个备注不该把别的字段判空。
    此前四个端点（两条 POST + 两条 PUT）零校验：日期可存「8月20号」、
    剂量可存 -5、状态可存「香蕉」、note 可存 10 万字，全部 200 入库，
    而 ORDER BY scheduled_date、按月龄分组、status 统计全靠这些列。
    """
    if not isinstance(data, dict):
        return None, '无效数据'

    clean = {}

    if 'vaccine_name' in data or require_name:
        # 旧代码 `(data.get('vaccine_name') or '').strip()` 遇 list 直接 AttributeError 500
        ok, name, nerr = as_text(data.get('vaccine_name'), '疫苗名称', max_length=NAME_MAX_LENGTH)
        if not ok:
            return None, nerr
        name = name.strip()
        if not name:
            return None, '请填写疫苗名称'
        if 'vaccine_name' in data:
            clean['vaccine_name'] = name

    if 'vaccine_type' in data or require_name:
        ok, v, err = validate_enum(data.get('vaccine_type', 'free'), VALID_VACCINE_TYPES, '疫苗类型')
        if not ok:
            return None, err
        clean['vaccine_type'] = v or 'free'

    if 'dose_number' in data:
        raw_dose = data.get('dose_number')
        # float("inf") 走 int() 抛的是 OverflowError 而不是 ValueError；
        # 2.5 之类的小数以前被 int() 静默截成 2 —— 「第 2.5 剂」不该变成第 2 剂
        try:
            dose_f = float(raw_dose)
        except (TypeError, ValueError):
            return None, '剂次必须为整数'
        if not math.isfinite(dose_f) or dose_f != int(dose_f):
            return None, '剂次必须为整数'
        dose = int(dose_f)
        if dose < 1 or dose > 20:
            return None, '剂次需在 1-20 之间'
        clean['dose_number'] = dose
    elif require_name:
        clean['dose_number'] = 1

    for f in _VACCINE_DATE_FIELDS:
        if f in data or (require_name and f in ('scheduled_date', 'actual_date')):
            ok, v, err = validate_date(data.get(f), _DATE_LABELS[f])
            if not ok:
                return None, err
            clean[f] = v

    if 'status' in data or require_name:
        ok, v, err = validate_enum(data.get('status', 'pending'), VALID_VACCINE_STATUS, '接种状态')
        if not ok:
            return None, err
        clean['status'] = v or 'pending'

    if 'reaction_severity' in data or require_name:
        ok, v, err = validate_enum(data.get('reaction_severity', 'none'),
                                   VALID_REACTION_SEVERITY, '反应严重度')
        if not ok:
            return None, err
        clean['reaction_severity'] = v or 'none'

    if 'has_reaction' in data or require_name:
        ok, has_reaction, herr = as_flag(data.get('has_reaction'), '不良反应标记')
        if not ok:
            return None, herr
        clean['has_reaction'] = has_reaction

    for f in _VACCINE_SHORT_FIELDS:
        if f in data or require_name:
            ok, v, err = validate_text_length(data.get(f), NAME_MAX_LENGTH, _DATE_LABELS.get(f, f))
            if not ok:
                return None, err
            clean[f] = v if v is not None else ''

    for f in _VACCINE_LONG_FIELDS:
        if f in data or require_name:
            ok, v, err = validate_text_length(data.get(f), NOTE_MAX_LENGTH, '备注')
            if not ok:
                return None, err
            clean[f] = v if v is not None else ''

    return clean, None


_DATE_LABELS = {
    'scheduled_date': '计划接种日期',
    'actual_date': '实际接种日期',
    'next_dose_date': '下次接种日期',
    'antibody_test_date': '抗体检测日期',
    'manufacturer': '生产厂家',
    'batch_number': '批号',
    'hospital': '接种单位',
    'doctor': '医生',
    'injection_site': '接种部位',
    'antibody_result': '抗体检测结果',
}


# ==================== 国家标准接种程序 ====================

def _get_standard_vaccine_schedule(birthday=None):
    """按出生日期取标准接种计划（**派生自权威常量**，勿在此再抄一份）。

    ⚠ 疫苗表只有一个真值源：blueprints/health_records.py 的
    VACCINE_SCHEDULE_2025 / VACCINE_SCHEDULE_2021（经 vaccine_schedule_for 选版本）。
    本文件此前在三个地方各存了一份，三份已漂移 —— 脊灰在副本里拆成「灭活/减毒」
    而权威表统一叫「脊灰疫苗」；日期按「月龄 × 30.44」近似会把 3 岁落成 +1096 天。
    本函数是**写路径**（把结果写进 vaccine_details），漂移的后果是：
    点「生成疫苗计划」写进库的日期，与读接口显示的对不上。

    返回键与旧实现保持一致（vaccine_name / vaccine_type / dose_number /
    months / scheduled_days / scheduled_date / note），另外：
    - `months` 是权威月龄时点；
    - `scheduled_date` 是已按**日历月**算好的计划日（可能为 None，见下）。

    birthday 为 None 时按当前最新程序（2025 版）返回，scheduled_date 为 None。
    调用方若拿不到生日，必须自行判断 scheduled_date 为空并拒绝写入，
    不要退回到 `birthday + timedelta(days=scheduled_days)` —— 那正是要废弃的旧口径。
    """
    from blueprints.health_records import vaccine_schedule_for
    return [
        {
            'vaccine_name': v['name'],
            'vaccine_type': v['type'],
            'dose_number': v['dose'],
            'months': v['months'],
            'scheduled_days': v['scheduled_days'],
            'scheduled_date': v['scheduled_date'],
            'note': v.get('note', ''),
        }
        for v in vaccine_schedule_for(birthday)
    ]


def _format_age_display(age_months):
    """接种程序里的月龄展示（**只接受整数日历月**，如 months=0/1/2/18/48）。

    ⚠ 不要再传「天数 / 30.44」这类折算小数（全仓第一轮已统一为日历月锚点）：
      2 月出生的宝宝满 6 月龄是第 181 天，181/30.44 = 5.95 → 显示成「5月龄」；
      4 岁整是第 1461 天，1461/30.44 = 47.99 → 显示成「3岁11月」。
      接种记录对应的月龄一律用 growth_utils.age_months_days() 取
      「已满 N 月 + D 天」，再交给 _format_age_md()。
    ⚠ 0 月龄是「出生时」（乙肝第 1 剂、卡介苗），旧写法输出「0天」。
    """
    if age_months is None:
        return ''
    if age_months <= 0:
        return '出生时'
    years = int(age_months // 12)
    months = int(age_months % 12)
    if years == 0:
        return f"{months}月龄"
    elif months == 0:
        return f"{years}岁"
    return f"{years}岁{months}月"


def _format_age_md(months, days):
    """「已满 N 月 + D 天」的展示（时间线用）。

    数据来自 growth_utils.age_months_days()—— 全仓唯一的月龄口径：
    按日历月锚点比较，而不是天数 / 30.44（后者对月末出生、闰年都会偏）。
    """
    if months is None:
        return ''
    if months <= 0:
        return '出生当天' if not days else f"{days}天"
    return _format_age_display(months)


def _compute_age_months(baby):
    """当前月龄（连续值，**仅供展示**：整数部分 = 已满日历月，小数 = 满月后的余天）。

    ⚠ 任何判定一律用 growth_utils.age_months_floor()（整数日历月）；
      这里的小数只给前端「x.x 月龄」用。旧实现是 (today-birthday)/30.44，
      与日历月在月末出生时最多差近 1 个月。
    """
    if not baby or not baby.get('birthday'):
        return 0
    from growth_utils import age_months_days
    md = age_months_days(baby['birthday'])
    if not md:
        return 0
    months, days = md
    return months + days / 30.4375


# ==================== API: 疫苗记录 CRUD ====================

@bp.route('/api/babies/<int:baby_id>/vaccines', methods=['POST'])
def add_vaccine(baby_id):
    """添加疫苗记录（写入 vaccine_details 表）"""
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    db = get_db()
    baby = db.execute('SELECT id FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    clean, err = _validate_vaccine_payload(data, require_name=True)
    if err:
        return jsonify({'success': False, 'message': err}), 400

    db.execute(
        '''INSERT INTO vaccine_details
           (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date, actual_date,
            status, manufacturer, batch_number, hospital, doctor, injection_site,
            has_reaction, reaction_detail, reaction_severity, next_dose_date,
            antibody_test_date, antibody_result, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
        (baby_id, clean['vaccine_name'], clean.get('vaccine_type', 'free'),
         clean.get('dose_number', 1), clean.get('scheduled_date'),
         clean.get('actual_date'), clean.get('status', 'pending'),
         clean.get('manufacturer', ''), clean.get('batch_number', ''),
         clean.get('hospital', ''), clean.get('doctor', ''),
         clean.get('injection_site', ''), clean.get('has_reaction', 0),
         clean.get('reaction_detail', ''), clean.get('reaction_severity', 'none'),
         clean.get('next_dose_date'), clean.get('antibody_test_date', ''),
         clean.get('antibody_result', ''), clean.get('note', ''), normalize_author(data))
    )
    db.commit()
    return jsonify({'success': True, 'message': '疫苗记录已添加'})


@bp.route('/api/vaccines/<int:vaccine_id>', methods=['DELETE'])
def delete_vaccine(vaccine_id):
    """删除疫苗记录"""
    db = get_db()
    cur = db.execute('DELETE FROM vaccine_details WHERE id = ?', (vaccine_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '疫苗记录不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})


@bp.route('/api/babies/<int:baby_id>/vaccines/init', methods=['POST'])
def init_vaccine_schedule(baby_id):
    """根据宝宝生日自动生成疫苗接种计划（写入 vaccine_details 表）"""
    baby = get_db().execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    # 检查是否已有疫苗记录（两个表都检查）
    existing = get_db().execute('SELECT COUNT(*) FROM vaccine_details WHERE baby_id = ?', (baby_id,)).fetchone()[0]
    if existing > 0:
        return jsonify({'success': False, 'message': '已存在疫苗记录，不会覆盖'}), 400

    try:
        birthday = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return jsonify({'success': False, 'message': '宝宝出生日期无效'}), 400
    # 程序版本与计划日都由 health_records.vaccine_schedule_for 统一给出
    schedule = _get_standard_vaccine_schedule(baby['birthday'])
    db = get_db()

    for v in schedule:
        scheduled = v['scheduled_date']
        if not scheduled:
            db.rollback()
            return jsonify({'success': False, 'message': '宝宝出生日期超出可计算范围'}), 400
        db.execute(
            '''INSERT INTO vaccine_details
               (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date, status, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (baby_id, v['vaccine_name'], v['vaccine_type'], v['dose_number'],
             scheduled, 'pending', v.get('note', ''))
        )

    db.commit()
    return jsonify({'success': True, 'message': f'已生成 {len(schedule)} 条疫苗接种计划'})


@bp.route('/api/babies/<int:baby_id>/vaccines', methods=['GET'])
def get_vaccine_list(baby_id):
    """获取疫苗记录列表（从 vaccine_details 表读取）"""
    db = get_db()
    rows = db.execute(
        'SELECT * FROM vaccine_details WHERE baby_id = ? ORDER BY scheduled_date',
        (baby_id,)
    ).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows)})


@bp.route('/api/babies/<int:baby_id>/vaccines/status', methods=['GET'])
def get_vaccine_status(baby_id):
    """获取疫苗接种完成状态（合并用户记录和标准计划）"""
    db = get_db()
    baby_row = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby_row:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404
    # sqlite3.Row 没有 .get()，后面算月龄要按字段取值，这里先转成 dict
    baby = dict(baby_row)

    today = datetime.date.today()
    today_str = today.strftime('%Y-%m-%d')

    # 获取用户实际接种记录（从 vaccine_details 表）
    user_vaccines = db.execute(
        'SELECT * FROM vaccine_details WHERE baby_id = ? ORDER BY scheduled_date',
        (baby_id,)
    ).fetchall()
    user_vaccines_list = rows_to_list(user_vaccines)

    # ⚠ scheduled_date 建表时是 DEFAULT NULL（早期 init 路径没写日期），
    # 直接 `v.get('scheduled_date', '') < today_str` 会得到 None < str
    # → TypeError: '<' not supported between instances of 'NoneType' and 'str' → 500。
    # 一个"日期没填"的历史记录能把整个疫苗状态接口打成错误页。
    def _sdate(v):
        return (v.get('scheduled_date') or '')[:10]

    # 统计
    total_scheduled = len(user_vaccines_list)
    completed = sum(1 for v in user_vaccines_list if v.get('status') == 'completed')
    pending = sum(1 for v in user_vaccines_list if v.get('status') == 'pending')
    delayed = sum(1 for v in user_vaccines_list if v.get('status') == 'delayed')
    overdue = sum(1 for v in user_vaccines_list
                  if v.get('status') in ('pending', 'delayed')
                  and _sdate(v) and _sdate(v) < today_str)

    # 即将接种（未来30天内）
    upcoming_deadline = (today + datetime.timedelta(days=30)).strftime('%Y-%m-%d')
    upcoming = [v for v in user_vaccines_list
                if v.get('status') in ('pending', 'delayed')
                and _sdate(v) and today_str <= _sdate(v) <= upcoming_deadline]

    # 计算月龄
    age_months = _compute_age_months(baby)

    # 完成率的分母必须是「按免疫程序**已到接种时点**的剂次数」，不是「用户库里已录的条数」。
    # 用已录条数当分母，只要用户没点过「生成疫苗计划」，分母就只有几条甚至 0，
    # 完成率会显示 100% / 0% 这类和事实无关的数字；而按时点算，
    # 一个 7 月龄宝宝该打 11 剂，实际打了 8 剂 → 72.7%，这才是家长想看的。
    due = [
        x for x in _get_standard_vaccine_schedule(baby.get('birthday'))
        if x['scheduled_date'] and x['scheduled_date'][:10] <= today_str
    ]
    due_keys = {(x['vaccine_name'], x['dose_number']) for x in due}
    completed_due = sum(
        1 for v in user_vaccines_list
        if v.get('status') == 'completed'
        and (v.get('vaccine_name'), v.get('dose_number')) in due_keys
    )
    if due:
        completion_rate = round(completed_due / len(due) * 100, 1)
    elif total_scheduled:
        completion_rate = round(completed / total_scheduled * 100, 1)
    else:
        completion_rate = 0

    return jsonify({
        'success': True,
        'data': {
            'total': total_scheduled,
            'completed': completed,
            'pending': pending,
            'delayed': delayed,
            'overdue': overdue,
            'due_total': len(due),
            'completed_due': completed_due,
            'completion_rate': completion_rate,
            'upcoming': upcoming,
            'age_months': round(age_months, 1),
            'all_records': user_vaccines_list
        }
    })


@bp.route('/api/vaccines/<int:vaccine_id>', methods=['PUT'])
def update_vaccine(vaccine_id):
    """更新疫苗记录"""
    db = get_db()
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    # 记录不存在就别往下走：此前 UPDATE 命中 0 行也返回 200「疫苗记录已更新」，
    # 前端弹「已更新」但库里什么都没变——与 DELETE 侧的 404 语义直接矛盾。
    row = db.execute('SELECT id FROM vaccine_details WHERE id = ?', (vaccine_id,)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '疫苗记录不存在'}), 404

    clean, err = _validate_vaccine_payload(data, require_name=False)
    if err:
        return jsonify({'success': False, 'message': err}), 400

    fields = []
    values = []
    for key in ('vaccine_name', 'vaccine_type', 'dose_number', 'scheduled_date', 'actual_date',
                'status', 'manufacturer', 'batch_number', 'hospital', 'doctor',
                'injection_site', 'has_reaction', 'reaction_detail', 'reaction_severity',
                'next_dose_date', 'antibody_test_date', 'antibody_result', 'note'):
        if key in clean:
            fields.append(f'{key} = ?')
            values.append(clean[key])
    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400
    values.append(vaccine_id)
    db.execute(f'UPDATE vaccine_details SET {", ".join(fields)} WHERE id = ?', values)
    db.commit()
    return jsonify({'success': True, 'message': '疫苗记录已更新'})


# ==================== API: 疫苗统计与时间线 ====================

@bp.route('/api/babies/<int:baby_id>/vaccines/timeline', methods=['GET'])
def vaccine_timeline(baby_id):
    """获取疫苗接种时间线（按月龄分组）"""
    db = get_db()
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    birthday = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d').date()
    today = datetime.date.today()

    records = db.execute(
        '''SELECT * FROM vaccine_details WHERE baby_id = ?
           ORDER BY COALESCE(actual_date, scheduled_date)''',
        (baby_id,)
    ).fetchall()
    records_list = rows_to_list(records)

    # 按接种日期分组构建时间线
    timeline = []
    for r in records_list:
        date_str = r.get('actual_date') or r.get('scheduled_date')
        if not date_str:
            continue
        try:
            record_date = datetime.datetime.strptime(date_str[:10], '%Y-%m-%d').date()
            # 接种日期 → 月龄必须走日历月锚点（growth_utils.age_months_days），
            # 不是 (record_date - birthday)/30.44：后者把「4 岁整」显示成「3岁11月」、
            # 把「满 6 月龄」显示成「5月龄」，家长对着时间线会以为少打了一针。
            from growth_utils import age_months_days
            _md = age_months_days(birthday, record_date)
            age_display = _format_age_md(_md[0], _md[1]) if _md else ''
        except (ValueError, TypeError):
            age_display = ''

        timeline.append({
            'id': r['id'],
            'vaccine_name': r['vaccine_name'],
            'dose_number': r['dose_number'],
            'vaccine_type': r['vaccine_type'],
            'date': date_str,
            'age_display': age_display,
            'status': r['status'],
            'hospital': r.get('hospital', ''),
            'manufacturer': r.get('manufacturer', ''),
            'batch_number': r.get('batch_number', ''),
            'has_reaction': bool(r.get('has_reaction')),
            'reaction_detail': r.get('reaction_detail', ''),
            'injection_site': r.get('injection_site', ''),
        })

    return jsonify({'success': True, 'data': timeline})


@bp.route('/api/babies/<int:baby_id>/vaccines/stats', methods=['GET'])
def vaccine_stats(baby_id):
    """获取疫苗接种统计（按类别分组）"""
    db = get_db()
    records = db.execute(
        'SELECT * FROM vaccine_details WHERE baby_id = ?', (baby_id,)
    ).fetchall()
    records_list = rows_to_list(records)

    # 按疫苗名称分组统计
    by_vaccine = {}
    for r in records_list:
        name = r['vaccine_name']
        if name not in by_vaccine:
            by_vaccine[name] = {'name': name, 'type': r.get('vaccine_type', 'free'), 'doses': []}
        by_vaccine[name]['doses'].append(r)

    # 计算每种的完成度
    vaccine_summary = []
    for name, info in by_vaccine.items():
        doses = sorted(info['doses'], key=lambda x: x.get('dose_number', 0))
        completed_doses = sum(1 for d in doses if d.get('status') == 'completed')
        total_doses = len(doses)
        vaccine_summary.append({
            'name': name,
            'type': info['type'],
            'total_doses': total_doses,
            'completed_doses': completed_doses,
            'completion_rate': round(completed_doses / total_doses * 100, 1) if total_doses > 0 else 0,
            'last_dose_date': doses[-1].get('actual_date', '') if doses else '',
            'has_reaction': any(d.get('has_reaction') for d in doses),
        })

    # 按类型统计
    free_vaccines = [v for v in vaccine_summary if v['type'] == 'free']
    paid_vaccines = [v for v in vaccine_summary if v['type'] == 'paid']

    return jsonify({
        'success': True,
        'data': {
            'by_vaccine': vaccine_summary,
            'free': {
                'total': len(free_vaccines),
                'completed': sum(1 for v in free_vaccines if v['completion_rate'] >= 100),
                'with_reaction': sum(1 for v in free_vaccines if v['has_reaction']),
            },
            'paid': {
                'total': len(paid_vaccines),
                'completed': sum(1 for v in paid_vaccines if v['completion_rate'] >= 100),
                'with_reaction': sum(1 for v in paid_vaccines if v['has_reaction']),
            },
            'total_doses': len(records_list),
            'total_completed': sum(1 for r in records_list if r.get('status') == 'completed'),
        }
    })


# ==================== API: 疫苗记录导出 ====================

@bp.route('/api/babies/<int:baby_id>/vaccines/export', methods=['GET'])
def export_vaccines(baby_id):
    """导出疫苗记录（CSV 或 JSON 格式）"""
    fmt = request.args.get('format', 'csv')
    db = get_db()
    baby_row = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby_row:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404
    # 同上：Row 没有 .get()，下面要取 baby.get('name')
    baby = dict(baby_row)

    records = db.execute(
        '''SELECT vaccine_name, vaccine_type, dose_number, scheduled_date, actual_date,
                  status, manufacturer, batch_number, hospital, doctor, injection_site,
                  has_reaction, reaction_detail, reaction_severity, note
           FROM vaccine_details WHERE baby_id = ?
           ORDER BY scheduled_date''',
        (baby_id,)
    ).fetchall()
    records_list = rows_to_list(records)

    baby_name = baby.get('name', '宝宝')

    if fmt == 'json':
        return jsonify({
            'success': True,
            'baby_name': baby_name,
            'export_date': datetime.date.today().isoformat(),
            'records': records_list
        })

    # CSV 格式
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        '疫苗名称', '类型', '剂次', '计划日期', '实际接种日期', '状态',
        '生产厂家', '批号', '接种单位', '接种医生', '接种部位',
        '不良反应', '反应详情', '反应程度', '备注'
    ])
    type_map = {'free': '一类(免费)', 'paid': '二类(自费)'}
    status_map = {'pending': '待接种', 'completed': '已完成', 'delayed': '延期', 'skipped': '跳过'}
    severity_map = {'none': '无', 'mild': '轻度', 'moderate': '中度', 'severe': '重度'}

    for r in records_list:
        writer.writerow([
            r.get('vaccine_name', ''),
            type_map.get(r.get('vaccine_type', ''), r.get('vaccine_type', '')),
            r.get('dose_number', ''),
            r.get('scheduled_date', ''),
            r.get('actual_date', ''),
            status_map.get(r.get('status', ''), r.get('status', '')),
            r.get('manufacturer', ''),
            r.get('batch_number', ''),
            r.get('hospital', ''),
            r.get('doctor', ''),
            r.get('injection_site', ''),
            '是' if r.get('has_reaction') else '否',
            r.get('reaction_detail', ''),
            severity_map.get(r.get('reaction_severity', ''), ''),
            r.get('note', ''),
        ])

    csv_content = output.getvalue()
    output.close()

    filename = f"{baby_name}_疫苗记录_{datetime.date.today().isoformat()}.csv"
    # 处理中文文件名
    from urllib.parse import quote
    encoded_filename = quote(filename)

    return Response(
        csv_content.encode('utf-8-sig'),  # UTF-8 BOM for Excel compatibility
        mimetype='text/csv; charset=utf-8',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
        }
    )


# ==================== API: 疫苗详细记录 ====================

@bp.route('/api/health/vaccines/<int:baby_id>', methods=['POST'])
def vaccine_detail_create(baby_id):
    """创建疫苗详细记录"""
    db = get_db()
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    baby = db.execute('SELECT id FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    clean, err = _validate_vaccine_payload(data, require_name=True)
    if err:
        return jsonify({'success': False, 'message': err}), 400

    db.execute(
        """INSERT INTO vaccine_details
           (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date, actual_date,
            status, manufacturer, batch_number, hospital, doctor, injection_site,
            has_reaction, reaction_detail, reaction_severity, next_dose_date,
            antibody_test_date, antibody_result, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, clean['vaccine_name'], clean.get('vaccine_type', 'free'),
         clean.get('dose_number', 1), clean.get('scheduled_date'), clean.get('actual_date'),
         clean.get('status', 'pending'), clean.get('manufacturer', ''), clean.get('batch_number', ''),
         clean.get('hospital', ''), clean.get('doctor', ''), clean.get('injection_site', ''),
         clean.get('has_reaction', 0), clean.get('reaction_detail', ''), clean.get('reaction_severity', 'none'),
         clean.get('next_dose_date', ''), clean.get('antibody_test_date', ''),
         clean.get('antibody_result', ''), clean.get('note', ''))
    )
    db.commit()
    return jsonify({'success': True, 'message': '疫苗详细记录已添加'})


@bp.route('/api/health/vaccines/detail/<int:vaccine_id>', methods=['DELETE'])
def vaccine_detail_delete(vaccine_id):
    """删除疫苗记录"""
    db = get_db()
    cur = db.execute('DELETE FROM vaccine_details WHERE id = ?', (vaccine_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({'success': False, 'message': '疫苗记录不存在'}), 404
    return jsonify({'success': True, 'message': '疫苗记录已删除'})


@bp.route('/api/health/vaccines/<int:baby_id>', methods=['GET'])
def vaccine_detail_list(baby_id):
    """获取疫苗详细记录列表"""
    db = get_db()
    status_filter = request.args.get('status', '')
    query = 'SELECT * FROM vaccine_details WHERE baby_id = ?'
    params = [baby_id]
    if status_filter:
        query += ' AND status = ?'
        params.append(status_filter)
    query += ' ORDER BY scheduled_date ASC'
    rows = db.execute(query, params).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(rows), 'vaccines': rows_to_list(rows)})


@bp.route('/api/health/vaccines/detail/<int:vaccine_id>', methods=['PUT'])
def vaccine_detail_update(vaccine_id):
    """更新疫苗详细记录"""
    db = get_db()
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({'success': False, 'message': '无效数据'}), 400

    row = db.execute('SELECT id FROM vaccine_details WHERE id = ?', (vaccine_id,)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '疫苗记录不存在'}), 404

    clean, err = _validate_vaccine_payload(data, require_name=False)
    if err:
        return jsonify({'success': False, 'message': err}), 400

    fields = []
    values = []
    for key in ('vaccine_name', 'vaccine_type', 'dose_number', 'scheduled_date', 'actual_date',
                'status', 'manufacturer', 'batch_number', 'hospital', 'doctor',
                'injection_site', 'has_reaction', 'reaction_detail', 'reaction_severity',
                'next_dose_date', 'antibody_test_date', 'antibody_result', 'note'):
        if key in clean:
            fields.append(f'{key} = ?')
            values.append(clean[key])
    if not fields:
        return jsonify({'success': False, 'message': '无更新字段'}), 400
    values.append(vaccine_id)
    db.execute(f'UPDATE vaccine_details SET {", ".join(fields)} WHERE id = ?', values)
    db.commit()
    return jsonify({'success': True, 'message': '疫苗记录已更新'})


# ==================== API: 标准疫苗接种计划 ====================

@bp.route('/api/health/vaccines/schedule/<int:baby_id>', methods=['GET'])
def vaccine_schedule(baby_id):
    """获取标准疫苗接种计划（免费 standard + 自费 recommended）。

    ⚠ 这里**不再自带一份表**，也不再自己算日期。清单来自
    health_records.vaccine_schedule_for(生日)（按生日选 2025/2021 程序），
    日期由它用日历月算好；本函数只做字段重命名与自费苗折算。
    理由是历史教训：副本与权威表漂移过三次（漏白破、脊灰拆名、月龄×30.44 算日期），
    同一件医学数据存在第二份副本，改一边不改另一边就是**静默给出错数据**。
    """
    import growth_utils
    from blueprints.health_records import vaccine_schedule_for, PAID_VACCINES

    db = get_db()
    baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
    birthday = (baby['birthday'] if baby else None) or None

    standard_schedule = [
        {
            'vaccine_name': v['name'],
            'dose': v['dose'],
            'scheduled_age_months': v['months'],
            'scheduled_days': v['scheduled_days'],
            'scheduled_date': v['scheduled_date'],
            'scheduled_age_display': _format_age_display(v['months']),
            'type': v['type'],
            'note': v['note'],
        }
        for v in vaccine_schedule_for(birthday)
    ]

    # 自费苗的时点以 `months`（月龄）为准，日期按日历月推；`doses` 只是兼容派生值。
    # 旧写法是 round(days / 30) 折回月龄 —— 天数本身是 ×30 凑出来的，等于走一圈回头，
    # 一旦有人手改 doses 为 100 天，round 就给出 3 月龄，错得没有痕迹。
    # 保留 days 分支只为兜住外部传入的旧结构。
    recommended = []
    for p in PAID_VACCINES:
        months_list = p.get('months')
        if not months_list:
            months_list = [round(d / 30) for d in p['doses']]
        days_list = p.get('doses') or [m * 30 for m in months_list]
        for i, months in enumerate(months_list):
            d = growth_utils.add_calendar_months(birthday, months) if birthday else None
            recommended.append({
                'vaccine_name': p['name'],
                'dose': i + 1,
                'scheduled_age_months': months,
                'scheduled_days': days_list[i] if i < len(days_list) else months * 30,
                'scheduled_date': d.strftime('%Y-%m-%d') if d else None,
                'scheduled_age_display': _format_age_display(months),
                'type': p['type'],
                'note': p['note'],
            })

    return jsonify({'success': True, 'standard': standard_schedule, 'recommended': recommended})
