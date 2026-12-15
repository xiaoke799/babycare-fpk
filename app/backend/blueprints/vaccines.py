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

def _get_standard_vaccine_schedule():
    """按出生后天数返回标准接种计划（**派生自权威常量**，勿在此再抄一份）。

    ⚠ 疫苗表只有一个真值源：blueprints/health_records.py 的 VACCINE_SCHEDULE。
    本文件此前在三个地方各存了一份（本函数、另一个内联函数、一个已删的死 helper），
    三份已漂移 —— 脊灰在副本里拆成「灭活/减毒」而权威表统一叫「脊灰疫苗」；
    日期若按「月龄 × 30.44」近似，3 岁会落成出生+1096 天，而权威表是精确的 1080 天。
    本函数是**写路径**（/api/babies/<id>/vaccines/init 会把结果写进 vaccine_details），
    漂移的直接后果是：点「生成疫苗计划」写进库的日期，与读接口显示的对不上。

    返回键与旧实现保持一致（vaccine_name / vaccine_type / dose_number /
    scheduled_days / note）。旧实现还带一个 category，但全仓无人消费、
    vaccine_details 表也没有该列，故不再产出。
    """
    from blueprints.health_records import VACCINE_SCHEDULE
    return [
        {
            'vaccine_name': v['name'],
            'vaccine_type': v['type'],
            'dose_number': v['dose'],
            'scheduled_days': v['scheduled_days'],
            'note': v.get('note', ''),
        }
        for v in VACCINE_SCHEDULE
    ]


def _format_age_display(age_months):
    """格式化月龄显示"""
    if age_months < 1:
        return f"{int(age_months * 30.44)}天"
    years = int(age_months // 12)
    months = int(age_months % 12)
    if years == 0:
        return f"{months}月龄"
    elif months == 0:
        return f"{years}岁"
    return f"{years}岁{months}月"


def _compute_age_months(baby):
    """根据宝宝生日计算当前月龄"""
    if not baby or not baby.get('birthday'):
        return 0
    try:
        birthday = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d').date()
        today = datetime.date.today()
        delta = (today - birthday).days
        return delta / 30.44
    except (ValueError, TypeError):
        return 0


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

    birthday = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d').date()
    schedule = _get_standard_vaccine_schedule()
    db = get_db()

    for v in schedule:
        scheduled = (birthday + datetime.timedelta(days=v['scheduled_days'])).strftime('%Y-%m-%d')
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

    # 统计
    total_scheduled = len(user_vaccines_list)
    completed = sum(1 for v in user_vaccines_list if v.get('status') == 'completed')
    pending = sum(1 for v in user_vaccines_list if v.get('status') == 'pending')
    delayed = sum(1 for v in user_vaccines_list if v.get('status') == 'delayed')
    overdue = sum(1 for v in user_vaccines_list
                  if v.get('status') in ('pending', 'delayed')
                  and v.get('scheduled_date', '') < today_str)

    # 即将接种（未来30天内）
    upcoming_deadline = (today + datetime.timedelta(days=30)).strftime('%Y-%m-%d')
    upcoming = [v for v in user_vaccines_list
                if v.get('status') in ('pending', 'delayed')
                and today_str <= v.get('scheduled_date', '') <= upcoming_deadline]

    # 计算月龄
    age_months = _compute_age_months(baby)

    return jsonify({
        'success': True,
        'data': {
            'total': total_scheduled,
            'completed': completed,
            'pending': pending,
            'delayed': delayed,
            'overdue': overdue,
            'completion_rate': round(completed / total_scheduled * 100, 1) if total_scheduled > 0 else 0,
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
            age_days = (record_date - birthday).days
            age_m = age_days / 30.44
            age_display = _format_age_display(age_m)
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

    ⚠ 这里**不再自带一份表**。原先本函数内联抄了一份国家免疫规划表，
    与 health_records.VACCINE_SCHEDULE / PAID_VACCINES 并存，两份已经漂移：
      - 副本缺「白破疫苗（6岁）」（权威表有）；
      - 脊灰在副本里拆成「脊灰灭活/脊灰减毒」，权威表统一叫「脊灰疫苗」；
      - 副本用「月龄 × 30.44」近似算日期，权威表用精确天数偏移
        （3 岁：副本 1096 天 vs 权威 1080 天）。
    同一件事的医学数据存在第二份副本，改一边不改另一边就是**静默给出错数据**。
    现在统一从权威常量派生：两个疫苗接口的清单从此必然一致。
    """
    from blueprints.health_records import VACCINE_SCHEDULE, PAID_VACCINES

    def _months_of(days):
        return round(days / 30.44, 1)

    standard_schedule = [
        {'vaccine_name': v['name'], 'dose': v['dose'],
         'scheduled_age_months': _months_of(v['scheduled_days']),
         'scheduled_days': v['scheduled_days'],
         'type': v['type'], 'note': v['note']}
        for v in VACCINE_SCHEDULE
    ]
    recommended = [
        {'vaccine_name': p['name'], 'dose': i + 1,
         'scheduled_age_months': _months_of(d),
         'scheduled_days': d,
         'type': p['type'], 'note': p['note']}
        for p in PAID_VACCINES
        for i, d in enumerate(p['doses'])
    ]

    db = get_db()
    baby = db.execute('SELECT birthday FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if baby and baby['birthday']:
        try:
            birth = datetime.datetime.strptime(baby['birthday'], '%Y-%m-%d')
            # 日期按**精确天数**推进（与 health_records 的疫苗计划同口径）
            for v in standard_schedule:
                v['scheduled_date'] = (birth + datetime.timedelta(days=v['scheduled_days'])).strftime('%Y-%m-%d')
                v['scheduled_age_display'] = _format_age_display(v['scheduled_age_months'])
            for v in recommended:
                v['scheduled_date'] = (birth + datetime.timedelta(days=v['scheduled_days'])).strftime('%Y-%m-%d')
                v['scheduled_age_display'] = _format_age_display(v['scheduled_age_months'])
        except (ValueError, TypeError, OverflowError):
            return jsonify({'success': False, 'message': '宝宝出生日期无效或超出可计算范围'}), 400

    return jsonify({'success': True, 'standard': standard_schedule, 'recommended': recommended})
