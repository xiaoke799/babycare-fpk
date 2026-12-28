#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
设置、数据导入导出、批量记录、计时器、日志管理路由 Blueprint。
"""

import datetime
import json
import math
import os
from flask import Blueprint, request, jsonify, current_app

from utils import get_db, row_to_dict, rows_to_list, json_body, normalize_author
from notifier.event_outbox import emit_record_event
from logger import get_logger, get_recent_logs, get_log_stats, clear_logs
from user_context import require_admin
# 写入端一律过收口函数：前端 datetime-local 给的是不带秒/带 T 的写法，
# 直接 strptime('%Y-%m-%d %H:%M:%S') 会让批量记录整条静默失败（2026-10-06 实测）
from validators import validate_datetime, validate_date, parse_datetime, as_text, as_flag
import safety_code
# 导出表清单与备份蓝图共用一份（constants.py），避免两处各写一份走岔
from constants import EXPORT_TABLES, BABY_SCOPED_TABLES as _BABY_SCOPED_TABLES

logger = get_logger("settings")

bp = Blueprint("settings", __name__)

# 计时器类型单一真值源：stop_timer 的四个写入分支按它走，start_timer 也只收这些值。
# 之前 /timers 什么串都收（'foo'），停下时什么都不写、也不提示，用户白计一场。
VALID_TIMER_TYPES = {"feeding", "sleep", "pumping", "solid", "tummy"}


# ==================== API: 计时器 ====================

@bp.route('/api/babies/<int:baby_id>/timers', methods=['GET'])
def get_timers(baby_id):
    """获取计时器列表（活跃 + 最近历史）"""
    db = get_db()
    # 优先返回活跃计时器，若无则返回最近5个
    active = db.execute(
        'SELECT * FROM timers WHERE baby_id = ? AND is_active = 1 ORDER BY start_time DESC', (baby_id,)
    ).fetchall()
    if active:
        return jsonify({'success': True, 'data': rows_to_list(active)})
    recent = db.execute(
        'SELECT * FROM timers WHERE baby_id = ? ORDER BY start_time DESC LIMIT 5', (baby_id,)
    ).fetchall()
    return jsonify({'success': True, 'data': rows_to_list(recent)})


@bp.route('/api/babies/<int:baby_id>/timers', methods=['POST'])
def start_timer(baby_id):
    """启动计时器"""
    data = json_body()
    # 类型与名称都走白名单/文本归一化：传 list 时 sqlite 绑定直接 500；
    # 野类型（'foo'）停下时既不会生成记录也不会提示，用户白计一场。
    ok_t, timer_type, terr = as_text(data.get('timer_type'), '计时器类型', max_length=30,
                                     default='feeding')
    if not ok_t:
        return jsonify({'success': False, 'message': terr}), 400
    timer_type = (timer_type or 'feeding').strip().lower()
    if timer_type not in VALID_TIMER_TYPES:
        return jsonify({'success': False, 'message': '计时器类型无效'}), 400
    ok_n, name, nerr = as_text(data.get('name'), '计时器名称', max_length=100)
    if not ok_n:
        return jsonify({'success': False, 'message': nerr}), 400
    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

    db = get_db()
    cursor = db.execute(
        'INSERT INTO timers (baby_id, timer_type, start_time, name) VALUES (?, ?, ?, ?)',
        (baby_id, timer_type, now, name)
    )
    db.commit()

    timer = db.execute('SELECT * FROM timers WHERE id = ?', (cursor.lastrowid,)).fetchone()
    return jsonify({'success': True, 'data': row_to_dict(timer)})


@bp.route('/api/timers/<int:timer_id>/stop', methods=['POST'])
def stop_timer(timer_id):
    """停止计时器；可选 body.create_record=true 时按 timer_type 写入喂奶/睡眠记录。"""
    now = datetime.datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    db = get_db()
    timer = db.execute('SELECT * FROM timers WHERE id = ?', (timer_id,)).fetchone()
    if not timer:
        return jsonify({'success': False, 'message': '计时器不存在'}), 404
    db.execute('UPDATE timers SET end_time = ?, is_active = 0 WHERE id = ?', (now, timer_id))

    created = None
    skipped = ''
    data = json_body()
    if data.get('create_record') and timer['is_active'] in (1, True, '1'):
        start = (timer['start_time'] or now)[:19].replace('T', ' ')
        end = now[:19].replace('T', ' ')
        baby_id = timer['baby_id']
        ttype = (timer['timer_type'] or '').lower()
        note = f'计时器#{timer_id}'

        def _span_minutes(s_txt, e_txt):
            """起止（本地字符串）→ 分钟数；解析失败或结束早于开始返回 None。

            跨零点时 end 的自然日已经是次日，直接相减即可；同一天里结束早于开始
            只可能是系统时钟回拨/数据异常，不再 +1 天伪造 23 小时睡眠。
            """
            try:
                s0 = datetime.datetime.strptime(s_txt[:19], '%Y-%m-%d %H:%M:%S')
                e0 = datetime.datetime.strptime(e_txt[:19], '%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                return None
            if e0 < s0:
                return None
            return int((e0 - s0).total_seconds() // 60)

        try:
            if ttype == 'sleep':
                duration = _span_minutes(start, end)
                # 忘了关的计时器可能挂一两天：写睡眠记录前必须守与手填同一条上限
                #（单次 <= 24 小时，verify 也把 sleep 的 1440 上限钉死了），
                # 否则「忘了关」会静默塞进一条 2 天睡眠，把日均直接拉爆。
                if duration is None or duration < 0 or duration > 24 * 60:
                    skipped = '计时超过 24 小时或时间异常，未自动生成睡眠记录'
                else:
                    # is_nap 按入睡钟点猜（与手填路径 _guess_is_nap 同一口径）：
                    # 旧代码不写这一列（NULL），前端节律图把它算夜间、统计又不计，
                    # 两边对不上，得等下次重启回填才一致。
                    from blueprints.sleep import _guess_is_nap, _baby_age_months
                    cur = db.execute(
                        '''INSERT INTO sleep_records
                           (baby_id, start_time, end_time, duration_minutes, is_nap, note)
                           VALUES (?, ?, ?, ?, ?, ?)''',
                        # 传月龄：_guess_is_nap 的午睡窗口按 <6 月 (6,19)、≥6 月 (8,18) 分档，
                        # 不传月龄会落到默认档，0–5 月宝宝傍晚 18:30 入睡被猜成「夜觉」。
                        (baby_id, start, end, duration,
                         _guess_is_nap(start, _baby_age_months(db, baby_id)), note),
                    )
                    created = {'table': 'sleep_records', 'id': cur.lastrowid}
            elif ttype == 'pumping':
                # 吸奶有独立表 pumping_records。旧代码把 pumping 直接当成 feeding_type
                # 写进 feeding_records —— 'pumping' 不在 VALID_FEEDING_TYPES 里，
                # 喂奶次数与「按类型分组」会多出一个野类型，奶量/间隔统计也被带歪。
                duration = _span_minutes(start, end)
                cur = db.execute(
                    '''INSERT INTO pumping_records
                       (baby_id, pump_time, duration_minutes, note)
                       VALUES (?, ?, ?, ?)''',
                    (baby_id, start, duration, note),
                )
                created = {'table': 'pumping_records', 'id': cur.lastrowid}
            elif ttype in ('feeding', 'solid'):
                feed_type = 'bottle' if ttype == 'feeding' else 'solid'
                cur = db.execute(
                    '''INSERT INTO feeding_records
                       (baby_id, start_time, end_time, feeding_type, note)
                       VALUES (?, ?, ?, ?, ?)''',
                    (baby_id, start, end, feed_type, note),
                )
                created = {'table': 'feeding_records', 'id': cur.lastrowid}
            elif ttype == 'tummy':
                # 俯卧计时此前 stop 后什么都不写：/timers 接受 tummy 类型、
                # 前端也把它当计时器显示，停下却「记录已生成」都没有 —— 静默丢记录
                duration = _span_minutes(start, end)
                cur = db.execute(
                    '''INSERT INTO tummy_time_records
                       (baby_id, start_time, end_time, duration_minutes, note)
                       VALUES (?, ?, ?, ?, ?)''',
                    (baby_id, start, end, duration or 0, note),
                )
                created = {'table': 'tummy_time_records', 'id': cur.lastrowid}
        except Exception as e:
            db.rollback()
            return jsonify({'success': False, 'message': f'计时器已停止，但写入记录失败: {e}'}), 500

    db.commit()
    if created:
        # 计时器自动生成的记录与手填同权，也要发出站事件（C18）
        emit_record_event(created['table'], created['id'])
        msg = '计时器已停止，记录已生成'
    elif skipped:
        msg = '计时器已停止，' + skipped
    else:
        msg = '计时器已停止'
    return jsonify({
        'success': True,
        'message': msg,
        'record': created,
    })


# ==================== API: 设置 ====================

@bp.route('/api/settings', methods=['GET'])
def get_settings():
    """获取应用设置"""
    db = get_db()
    rows = db.execute('SELECT key, value FROM settings').fetchall()
    settings = {}
    for row in rows:
        settings[row['key']] = row['value']
    # 「家庭成员访问」档位可能只落在 app_settings 里（早期只有一个读 app_settings 的
    # 钩子，或用户用接口单独设过）。只回 settings 表会让下拉永远显示「可读写」，
    # 明明拦着却像没生效 —— settings 表没有该键时回落读一次 app_settings。
    if 'family_member_mode' not in settings:
        try:
            row = db.execute(
                "SELECT value FROM app_settings WHERE key = ?", ('family_member_mode',)
            ).fetchone()
            if row is not None and row['value'] in ('full', 'readonly'):
                settings['family_member_mode'] = row['value']
        except Exception:  # noqa: BLE001 — 读不到就不给这一项，前端按默认 full 显示
            pass
    return jsonify({'success': True, 'data': settings})


@bp.route('/api/settings', methods=['PUT'])
@require_admin
def update_settings():
    """更新应用设置（仅管理员）"""
    data = json_body()
    db = get_db()

    for key, value in data.items():
        db.execute(
            'INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, datetime("now", "localtime"))',
            (key, json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value)
        )
    db.commit()
    return jsonify({'success': True, 'message': '设置已更新'})


# ==================== API: 删除安全码 ====================

@bp.route('/api/settings/safety-code', methods=['GET'])
@require_admin
def get_safety_code_status():
    """查询是否已设置删除安全码（不返回码本身）

    与同组的 PUT/DELETE 保持一致：集成 Token（HA 等）已认证但非管理员，
    不该知道本机有没有设安全码。
    """
    db = get_db()
    return jsonify({'success': True, 'data': {'enabled': safety_code.is_set(db)}})


@bp.route('/api/settings/safety-code', methods=['PUT'])
@require_admin
def set_safety_code():
    """设置/修改删除安全码（仅管理员）"""
    data = json_body()
    code = data.get('code', '')
    ok, msg = safety_code.set_code(get_db(), code)
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400
    get_db().commit()
    return jsonify({'success': True, 'message': msg, 'data': {'enabled': True}})


@bp.route('/api/settings/integration-token', methods=['GET', 'POST', 'DELETE'])
@require_admin
def integration_token():
    """智能家居集成 API Token：GET 状态 / POST 重新生成 / DELETE 吊销。

    明文 Token 只在 POST 时返回一次，之后仅能查是否已配置。
    """
    from api_token import generate_api_token, has_api_token, revoke_api_token

    if request.method == 'GET':
        return jsonify({'success': True, 'data': {'configured': has_api_token()}})
    if request.method == 'DELETE':
        revoke_api_token()
        return jsonify({'success': True, 'message': 'Token 已吊销'})
    token = generate_api_token()
    return jsonify({
        'success': True,
        'message': 'Token 已生成，请立即保存，不会再次显示',
        'token': token,
    })


@bp.route('/api/settings/safety-code', methods=['DELETE'])
@require_admin
def clear_safety_code():
    """清除删除安全码（清除后无法删除宝宝）"""
    ok, msg = safety_code.clear_code(get_db())
    if not ok:
        return jsonify({'success': False, 'message': msg}), 400
    get_db().commit()
    return jsonify({'success': True, 'message': msg, 'data': {'enabled': False}})


# ==================== API: 家庭成员（谁在记录） ====================
# 一家子共用一个 NAS 入口，回看时想知道「这条是谁记的」。
# 这里只是称呼标签，不是账号：不做密码、不做数据隔离。
# 记在记录上的是 author 文本（冗余一份称呼），成员删掉后老记录上的名字仍在，
# 避免出现「这条记录的人不见了」的空引用。

FAMILY_MEMBER_NAME_MAX = 20


def _member_rows():
    db = get_db()
    return db.execute(
        "SELECT * FROM family_members ORDER BY sort_order ASC, id ASC"
    ).fetchall()


@bp.route('/api/settings/family-members', methods=['GET'])
def list_family_members():
    """家庭成员列表（录入表单的「谁记的」下拉直接用这个）"""
    return jsonify({'success': True, 'data': rows_to_list(_member_rows())})


@bp.route('/api/settings/family-members', methods=['POST'])
@require_admin
def add_family_member():
    data = json_body()
    ok_n, name, nerr = as_text(data.get('name'), '称呼', max_length=FAMILY_MEMBER_NAME_MAX + 20)
    if not ok_n:
        return jsonify({'success': False, 'message': nerr}), 400
    name = name.strip()
    if not name:
        return jsonify({'success': False, 'message': '请输入称呼'}), 400
    if len(name) > FAMILY_MEMBER_NAME_MAX:
        return jsonify({'success': False,
                        'message': '称呼最多 %d 个字' % FAMILY_MEMBER_NAME_MAX}), 400
    raw_sort = data.get('sort_order', 0)
    try:
        sort_order = int(raw_sort or 0)
    except (TypeError, ValueError, OverflowError):
        return jsonify({'success': False, 'message': '排序值必须为整数'}), 400

    db = get_db()
    dup = db.execute(
        "SELECT id FROM family_members WHERE name = ?", (name,)).fetchone()
    if dup:
        return jsonify({'success': False, 'message': '已经有这个称呼了'}), 400

    cur = db.execute(
        "INSERT INTO family_members (name, sort_order) VALUES (?, ?)",
        (name, sort_order),
    )
    db.commit()
    row = db.execute(
        "SELECT * FROM family_members WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({'success': True, 'data': row_to_dict(row)})


@bp.route('/api/settings/family-members/<int:member_id>', methods=['PUT'])
@require_admin
def update_family_member(member_id):
    data = json_body()
    db = get_db()
    row = db.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)).fetchone()
    if not row:
        return jsonify({'success': False, 'message': '成员不存在'}), 404

    name = data.get('name')
    if name is not None:
        ok_n, name, nerr = as_text(name, '称呼', max_length=FAMILY_MEMBER_NAME_MAX + 20)
        if not ok_n:
            return jsonify({'success': False, 'message': nerr}), 400
        name = name.strip()
        if not name or len(name) > FAMILY_MEMBER_NAME_MAX:
            return jsonify({'success': False,
                            'message': '称呼为空或超过 %d 个字' % FAMILY_MEMBER_NAME_MAX}), 400
        dup = db.execute(
            "SELECT id FROM family_members WHERE name = ? AND id != ?",
            (name, member_id)).fetchone()
        if dup:
            return jsonify({'success': False, 'message': '已经有这个称呼了'}), 400

    # 部分更新：传了才算数（别用 `data.get(k) or 原值`，那样清不掉 0/False）
    name = name if name is not None else row['name']
    raw_active = data.get('is_active')
    if raw_active is None:
        is_active = 1
    else:
        ok_f, is_active, ferr = as_flag(raw_active, '启用状态')
        if not ok_f:
            return jsonify({'success': False, 'message': ferr}), 400
    raw_sort = data.get('sort_order')
    if raw_sort is None:
        sort_order = row['sort_order']
    else:
        try:
            sort_order = int(raw_sort or 0)
        except (TypeError, ValueError, OverflowError):
            return jsonify({'success': False, 'message': '排序值必须为整数'}), 400

    db.execute(
        "UPDATE family_members SET name = ?, is_active = ?, sort_order = ? WHERE id = ?",
        (name, is_active, sort_order, member_id),
    )
    db.commit()
    row = db.execute(
        "SELECT * FROM family_members WHERE id = ?", (member_id,)).fetchone()
    return jsonify({'success': True, 'data': row_to_dict(row)})


@bp.route('/api/settings/family-members/<int:member_id>', methods=['DELETE'])
@require_admin
def delete_family_member(member_id):
    db = get_db()
    cur = db.execute("DELETE FROM family_members WHERE id = ?", (member_id,))
    db.commit()
    if cur.rowcount == 0:
        # 删不存在的 id 必须 404 —— 否则前端以为删成功了（假成功）
        return jsonify({'success': False, 'message': '成员不存在'}), 404
    return jsonify({'success': True, 'message': '已删除'})


# ==================== API: 数据导入导出 ====================

@bp.route('/api/babies/<int:baby_id>/import', methods=['POST'])
@require_admin
def import_baby_data(baby_id):
    """导入宝宝数据（JSON，仅管理员）"""
    data = json_body()
    if not data or 'baby' not in data:
        return jsonify({'success': False, 'message': '无效的数据格式'}), 400

    db = get_db()
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    # 各表允许导入的列名白名单（防 SQL 注入：拒绝非法列名）
    # 注意：字段名必须与数据库表实际列名一致
    TABLE_COLUMN_WHITELIST = {
        'growth_records': {'record_date', 'height', 'weight', 'head_circumference', 'bmi', 'note'},
        'feeding_records': {'start_time', 'end_time', 'feeding_type', 'amount', 'side', 'note', 'left_duration', 'right_duration'},
        'sleep_records': {'start_time', 'end_time', 'duration_minutes', 'sleep_quality', 'is_nap', 'note'},
        'diaper_records': {'change_time', 'diaper_type', 'color', 'note'},
        'milestones': {'title', 'description', 'achieved_date', 'category', 'note', 'is_first'},
        'diary_entries': {'entry_date', 'title', 'content', 'mood'},
        'vaccines': {'vaccine_name', 'vaccine_type', 'dose_number', 'scheduled_date', 'actual_date', 'status', 'note'},
    }

    # 导入各表数据（跳过已存在的记录）
    tables = [
        ('growth_records', 'record_date'),
        ('feeding_records', 'start_time'),
        ('sleep_records', 'start_time'),
        ('diaper_records', 'change_time'),
        ('milestones', 'achieved_date'),
        ('diary_entries', 'entry_date'),
        ('vaccines', 'scheduled_date'),
    ]

    # 结构先校验再进循环：此前 xxx_records 传成字符串/数字时 `for row in rows`
    # 对字符逐个弹属性，或 row 不是对象时 .pop() 抛 AttributeError —— 都是 400
    # 就能说清楚的事，旧代码一律 500「服务器内部错误」。
    for table, _ in tables:
        rows = data.get(table, [])
        if not rows:
            continue
        if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
            return jsonify({'success': False,
                            'message': f'导入数据格式错误：{table} 应为对象数组'}), 400
        # NaN / Infinity 不是合法 JSON 数值（Python json 默认放行）。放进来会
        # 在导出/读取接口里吐字面量 Infinity，整页 JSON.parse 失败，先挡在门外。
        for row in rows:
            for col, val in row.items():
                if isinstance(val, float) and not math.isfinite(val):
                    return jsonify({'success': False,
                                    'message': f'导入数据含无效数值（NaN/Infinity）：{table}.{col}'}), 400

    imported = {}
    import_failed = {}
    for table, _ in tables:
        rows = data.get(table, [])
        if not rows:
            continue
        # 获取该表的合法列名白名单
        allowed_cols = TABLE_COLUMN_WHITELIST.get(table, set())
        count = 0
        failed = 0
        for row in rows:
            # 移除 id 让数据库自动生成
            row.pop('id', None)
            row['baby_id'] = baby_id
            # 过滤掉白名单之外的列名（防注入）
            safe_row = {k: v for k, v in row.items() if k in allowed_cols}
            if not safe_row:
                continue
            # baby_id 是关联字段，不在业务字段白名单里，过滤时必须补回来。
            # 少了这一步，INSERT 会撞 NOT NULL 约束，异常又被下面的 except 吞掉，
            # 结果是「提示导入成功，实际一条都没进去」。
            safe_row['baby_id'] = baby_id
            # 兜底：老备份里没有 is_first 字段，按标题前缀推断，
            # 否则这些记录导入后会从「第一次」页里消失。
            if table == 'milestones' and 'is_first' not in safe_row:
                title = str(safe_row.get('title') or '')
                safe_row['is_first'] = 1 if (title.startswith('第一次') or title.startswith('首次')) else 0
            cols = ', '.join(safe_row.keys())
            placeholders = ', '.join(['?' for _ in safe_row])
            try:
                db.execute(f'INSERT INTO {table} ({cols}) VALUES ({placeholders})', list(safe_row.values()))
                count += 1
            except Exception as e:
                failed += 1
                current_app.logger.error(f'导入 {table} 记录失败: {e}')
        imported[table] = count
        if failed:
            # 失败数必须让用户看见，否则会以为全部导入成功
            import_failed[table] = failed

    db.commit()
    message = '数据导入成功' if not import_failed else \
        f'数据导入完成，但 {sum(import_failed.values())} 条记录导入失败'
    return jsonify({
        'success': True,
        'message': message,
        'imported': imported,
        'failed': import_failed
    })


# 导出表清单 EXPORT_TABLES 与 _BABY_SCOPED_TABLES 已集中到 constants.py，
# 与 blueprints/backup.py 的备份/恢复共用同一份（此前此处只有 27 张表，
# 比备份清单少 16 张，「导出全部数据」导出的是残缺数据）。

@bp.route('/api/export-all', methods=['GET'])
@require_admin
def export_all_data():
    """导出所有宝宝数据（覆盖全部业务表）"""
    db = get_db()

    # 获取当前数据库中实际存在的表名集合
    existing_tables = set(
        row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    )

    babies = db.execute('SELECT * FROM babies').fetchall() if 'babies' in existing_tables else []

    all_data = {
        'version': '1.0',
        'exported_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'babies': []
    }
    # 🔴 导出缺表必须可见：此前某张表 SELECT 抛异常时被静默写成 []，
    #    用户 window.open 下载到的「全量备份」实际缺数据却毫无提示。
    #    顶层 warnings 是新增字段，不改 babies[].{table} 结构，向后兼容。
    export_warnings = []

    for baby in babies:
        baby_id = baby['id']
        baby_data = {'baby': row_to_dict(baby)}
        for table in EXPORT_TABLES:
            if table == 'babies':
                continue
            if table not in existing_tables:
                continue
            try:
                if table in _BABY_SCOPED_TABLES:
                    baby_data[table] = rows_to_list(
                        db.execute(f'SELECT * FROM {table} WHERE baby_id = ?', (baby_id,)).fetchall()
                    )
                else:
                    items = rows_to_list(db.execute(f'SELECT * FROM {table}').fetchall())
                    # 剥离凭据：app_settings 内含 llm api_key / notify webhook
                    if table == 'app_settings':
                        from utils import scrub_secrets_from_settings_rows
                        items = scrub_secrets_from_settings_rows(items)
                    baby_data[table] = items
            except Exception as exc:
                # 不再静默吞：异常记日志 + 进 warnings，用户下载文件/selftest 都能看见
                current_app.logger.error('导出表 %s 失败（宝宝 %s）: %s', table, baby_id, exc)
                baby_data[table] = []
                export_warnings.append({
                    'baby_id': baby_id, 'table': table, 'error': str(exc)
                })
        all_data['babies'].append(baby_data)

    all_data['warnings'] = export_warnings
    response = jsonify({'success': True, 'data': all_data})
    response.headers['Content-Disposition'] = 'attachment; filename=babycare-export.json'
    if export_warnings:
        # HTTP 层也给个信号：前端/运维脚本不解析 JSON 也能发现导出不完整
        response.headers['X-Export-Warnings'] = str(len(export_warnings))
    return response


# 注意：/api/babies/<id>/export 单宝宝导出统一由 blueprints/babies.py 提供
# （此处旧实现与 babies.py 路由重复，且 babies 先注册导致本函数为死代码，已移除）。


# ==================== API: 批量记录 ====================

@bp.route('/api/babies/<int:baby_id>/batch-records', methods=['POST'])
def add_batch_records(baby_id):
    """批量添加记录

    🔴 校验必须与单条路由同一套 helper（P0 级教训）：本端点此前各类型只校验了
    时间，枚举/范围/长度全放行——单条路由同参数必 400 的脏数据，走批量全部
    200 入库（尿布颜色 "purple"、奶量 -999、note 十万字、sleep 时长 "abc"）。
    单条与批量校验不对称，用户从批量入口录进的脏数据会让筛选/统计/WHO 曲线
    全部错位，而界面显示"成功添加"。现在四种类型都直接调用单条路由的
    _clean_*_payload / _validate_*_payload，从根上杜绝"各写一套、迟早漂移"。
    """
    from blueprints.feeding import _clean_feeding_payload
    from blueprints.sleep import _clean_sleep_payload, _baby_age_months
    from blueprints.diaper import _validate_diaper_payload
    from blueprints.growth import _clean_growth_payload

    data = json_body()
    if not isinstance(data, dict) or 'records' not in data:
        return jsonify({'success': False, 'message': '无效的数据格式'}), 400

    records = data['records']
    # records 必须是 list[dict]：非 list 时下面 enumerate 直接 TypeError 500；
    # 元素非 dict 时 .get  AttributeError。批量入口的 500 全是用户手误触发的。
    if not isinstance(records, list):
        return jsonify({'success': False, 'message': 'records 必须为数组'}), 400
    for idx, rec in enumerate(records):
        if not isinstance(rec, dict):
            return jsonify({'success': False,
                            'message': f'第 {idx + 1} 条记录格式错误（应为对象）'}), 400

    db = get_db()
    added = 0
    errors = []
    new_events = []   # (表名, id)：批量导入的每条也要发出站事件（C18），commit 后统一发

    for idx, record in enumerate(records):
        record_type = record.get('type')
        try:
            if record_type == 'feeding':
                clean, err = _clean_feeding_payload(record)
                if err:
                    raise ValueError(err)
                cur = db.execute(
                    '''INSERT INTO feeding_records
                       (baby_id, start_time, end_time, feeding_type, amount, side, note,
                        left_duration, right_duration, author)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (baby_id, clean['start_time'], clean.get('end_time'),
                     clean['feeding_type'], clean.get('amount'), clean.get('side'),
                     clean.get('note', ''), clean.get('left_duration'),
                     clean.get('right_duration'), normalize_author(record))
                )
                new_events.append(('feeding_records', cur.lastrowid))
            elif record_type == 'sleep':
                # 传月龄：批量导入的记录里没带 is_nap 时按宝宝月龄的午睡窗口推断
                clean, err = _clean_sleep_payload(record, age_months=_baby_age_months(db, baby_id))
                if err:
                    raise ValueError(err)
                cur = db.execute(
                    '''INSERT INTO sleep_records
                       (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note, author)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (baby_id, clean['start_time'], clean.get('end_time'),
                     clean.get('duration_minutes'), clean.get('sleep_quality'),
                     clean.get('is_nap'), clean.get('note', ''), normalize_author(record))
                )
                new_events.append(('sleep_records', cur.lastrowid))
            elif record_type == 'diaper':
                if not record.get('change_time') or not record.get('diaper_type'):
                    raise ValueError('请填写更换时间和尿布类型')
                values, err_resp = _validate_diaper_payload(record)
                if err_resp:
                    raise ValueError(err_resp[0].get_json().get('message', '参数无效'))
                cur = db.execute(
                    '''INSERT INTO diaper_records
                       (baby_id, change_time, diaper_type, color, skin_condition,
                        stool_texture, stool_amount, brand, note, author)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (baby_id,) + tuple(values) + (normalize_author(record),)
                )
                new_events.append(('diaper_records', cur.lastrowid))
            elif record_type == 'growth':
                clean, err = _clean_growth_payload(record)
                if err:
                    raise ValueError(err)
                cur = db.execute(
                    '''INSERT INTO growth_records
                       (baby_id, record_date, height, weight, head_circumference, bmi, note, author)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (baby_id, clean['record_date'], clean.get('height'),
                     clean.get('weight'), clean.get('head_circumference'),
                     clean.get('bmi'), clean.get('note', ''), normalize_author(record))
                )
                new_events.append(('growth_records', cur.lastrowid))
            else:
                # 未知类型：以前这里不 raise，added 照样 +1 ⇒ 用户提交一条
                # 不认识的类型也会被算成"成功添加 1 条"，实际什么都没写库。
                raise ValueError(f'未知的记录类型：{record_type}')
            added += 1
        except Exception as e:
            errors.append({'row': idx, 'message': str(e)})

    db.commit()
    for _table, _rid in new_events:
        emit_record_event(_table, _rid)

    # 一条都没进去却回 success=True 是最坏的一种"假成功"：
    # 前端只看 res.success，于是弹「成功添加 0 条记录」然后关弹窗，
    # 用户以为存好了，实际 errors 里躺着真原因而他永远看不到。
    if added == 0 and errors:
        first = errors[0].get('message', '')
        return jsonify({
            'success': False,
            'message': f'一条都没保存成功：{first}' if len(errors) == 1
                       else f'一条都没保存成功（{len(errors)} 条全部失败）：{first}',
            'count': 0,
            'imported': 0,
            'errors': errors,
        })

    if errors:
        # 部分失败：明确说出成功几条、失败几条，别让它淹没在"成功"里
        msg = f'成功添加 {added} 条记录，{len(errors)} 条失败'
    else:
        msg = f'成功添加 {added} 条记录'

    return jsonify({
        'success': True,
        'message': msg,
        'count': added,
        'imported': added,
        'errors': errors
    })


# ==================== API: 日志管理 ====================

@bp.route('/api/logs', methods=['GET'])
@require_admin
def get_logs():
    """获取日志内容（用于前端/CLI 查看，可能含敏感信息，仅管理员）"""
    log_type = request.args.get('type', 'main')  # main/error/access/sql
    try:
        lines = int(request.args.get('lines', 100))
    except (TypeError, ValueError):
        lines = 100
    lines = max(1, min(lines, 1000))  # 限制在 1~1000 行

    valid_types = {'main', 'error', 'access', 'sql'}
    if log_type not in valid_types:
        return jsonify({'success': False, 'message': f'无效类型，可选: {valid_types}'}), 400

    content = get_recent_logs(lines=lines, log_type=log_type)
    return jsonify({
        'success': True,
        'type': log_type,
        'lines': lines,
        'content': content,
    })


@bp.route('/api/logs/stats', methods=['GET'])
@require_admin
def get_logs_stats():
    """获取日志文件统计信息（仅管理员）"""
    stats = get_log_stats()
    return jsonify({'success': True, 'stats': stats})


@bp.route('/api/logs/clear', methods=['POST'])
@require_admin
def clear_logs_api():
    """清空日志文件"""
    raw = request.get_json(silent=True)
    data = raw if isinstance(raw, dict) else {}
    log_type = data.get('type', 'all')  # main/error/access/sql/all

    valid_types = {'main', 'error', 'access', 'sql', 'all'}
    # log_type 要进集合判等：list/dict 传进来是 unhashable → TypeError 500
    if not isinstance(log_type, str) or log_type not in valid_types:
        return jsonify({'success': False, 'message': f'无效类型，可选: {valid_types}'}), 400

    results = clear_logs(log_type=log_type)
    logger.info("日志已清空: %s", log_type)
    return jsonify({'success': True, 'results': results})


# ==================== API: 数据库迁移管理 ====================

@bp.route('/api/migrations', methods=['GET'])
@require_admin
def get_migration_history():
    """获取数据库迁移历史（仅管理员）"""
    from migrations import get_migration_history
    history = get_migration_history()
    return jsonify({'success': True, 'migrations': history})


@bp.route('/api/migrations/run', methods=['POST'])
@require_admin
def run_migrations_api():
    """手动触发数据库迁移（通常不需要，启动时自动执行）"""
    from migrations import run_migrations
    result = run_migrations()
    return jsonify({
        'success': len(result['errors']) == 0,
        'result': result,
    })


# ==================== API: 数据备份与恢复 ====================
# 注意：备份/恢复功能统一由 blueprints/backup.py 提供
# （/api/backup/create|list|download|delete|restore|upload-restore）。
# 此处旧的 /api/backup、/api/backup/list、/api/backup/restore、/api/backup/delete
# 已移除——它们与 backup.py 存在路由冲突，且先注册会遮蔽新接口（P0 修复）。


@bp.route('/api/settings/webhook-token', methods=['GET', 'POST', 'DELETE'])
@require_admin
def webhook_token():
    """入站 Webhook Token：状态查询 / 重新生成 / 吊销。

    与集成 Token 分开：webhook 是对外开放的网络入口，泄露面更大，
    必须能单独吊销而不影响 Home Assistant 集成。
    """
    from api_token import (generate_webhook_token, has_webhook_token,
                           revoke_webhook_token)

    if request.method == 'GET':
        return jsonify({'success': True, 'data': {'configured': has_webhook_token()}})
    if request.method == 'DELETE':
        revoke_webhook_token()
        return jsonify({'success': True, 'message': 'Webhook Token 已吊销'})
    token = generate_webhook_token()
    return jsonify({
        'success': True,
        'message': 'Token 已生成，请立即保存，不会再次显示',
        'token': token,
    })
