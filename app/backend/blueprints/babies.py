#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
宝宝管理路由 Blueprint。
提供宝宝信息的增删查改功能。
"""

import datetime
import csv
import io

from flask import Blueprint, request, jsonify, Response
from urllib.parse import quote
from utils import get_db, get_baby_age, get_baby_age_months, row_to_dict, rows_to_list, json_body
from user_context import require_admin, require_not_integration
from constants import BABY_SCOPED_TABLES
from validators import validate_date
# 照护类型中文标签（CSV 导出用）：真值源在 care_events，别在这里抄第二份
from blueprints.care_events import CARE_EVENT_TYPE_LABEL
# 尿布颜色标签：真值源在 analytics，别抄第二份（analytics 不反向导入 babies，单向安全）
from blueprints.analytics import DIAPER_COLOR_LABEL
import safety_code

# 尿布皮肤状况中文标签：后端此前无真值源，前端有一份同值的 DIAPER_SKIN_LABELS，
# 由 verify_table_export.py 守住两边一致（值走岔会导出成裸英文键）。
DIAPER_SKIN_LABEL = {
    'normal': '正常', 'slight_red': '轻微发红', 'rash': '红臀', 'severe_rash': '重度红臀',
}

bp = Blueprint("babies", __name__, url_prefix="/api/babies")

# 预产期与生日的合理间隔上限（天）。
# 为什么不是「预产期不能晚于生日」：早产儿的预产期本就晚于实际生日，
# 而 growth_utils.effective_age_basis 正是用预产期起算**纠正月龄**的
# （见该函数文档：早产儿才真正受影响）——旧规则把预产期卡在生日之前，
# 等于把最需要填预产期的早产儿家庭直接拒之门外，且它从前只作用于 PUT、
# POST 完全没校验，所以同一个门禁里「建早产儿成功」和「预产期晚于生日被拒」
# 才能长期共存不打架。现在改成相差不超过 120 天（约 4 个月）：
# 覆盖极端早产（≤15 周）与过期产，年份看串、把生日填进预产期这类仍会被拒。
DUE_DATE_MAX_GAP_DAYS = 120


@bp.route("", methods=["GET"])
def get_babies():
    """获取宝宝列表"""
    db = get_db()
    babies = db.execute("SELECT * FROM babies ORDER BY birthday DESC").fetchall()
    result = []
    for b in babies:
        baby = dict(b)
        baby["age"] = get_baby_age(baby.get("birthday", ""))
        baby["age_months"] = get_baby_age_months(
            baby.get("birthday", ""), baby.get("due_date")
        )
        result.append(baby)
    return jsonify({"success": True, "data": result})


@bp.route("/<int:baby_id>", methods=["GET"])
def get_baby(baby_id):
    """获取单个宝宝信息

    前端「参考」页读 res.data.birthday 判断生日是否已设置，此前该 URL 只有
    DELETE 没有 GET，请求直接 405，页面永远显示"请设置宝宝生日后查看参考"。
    """
    db = get_db()
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404
    result = row_to_dict(baby)
    result["age"] = get_baby_age(result.get("birthday", ""))
    result["age_months"] = get_baby_age_months(
        result.get("birthday", ""), result.get("due_date")
    )
    return jsonify({"success": True, "data": result})


@bp.route("", methods=["POST"])
@require_not_integration
def add_baby():
    """添加宝宝

    集成 Token（Home Assistant 等）按对外承诺只能读数据 + 写记录类
    （喂养/睡眠/尿布/生长/计时），不能增改宝宝档案。此前这里没挂守卫，
    与 ha-integration/README 的承诺不符。

    这里刻意用 require_not_integration 而不是 require_admin：
    家庭里的非管理员成员也是真人，本就该能添加宝宝，不该被机器凭证的规则误伤。
    """
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "请求格式错误"}), 400

    # POST 此前完全绕过 _validate_baby_payload（只判了非空）：脏生日「8月20号」
    # 能直接入库，之后 clinic-summary 的 strptime 每月都 500，昵称传 1MB 也收。
    # 新建与更新必须过同一道闸，否则「新建松、更新严」迟早漂移。
    err = _validate_baby_payload(data)
    if err:
        return jsonify({"success": False, "message": err}), 400

    db = get_db()
    cursor = db.execute(
        "INSERT INTO babies (name, birthday, gender, due_date, birth_weight) "
        "VALUES (?, ?, ?, ?, ?)",
        (data["name"].strip(), data["birthday"], data.get("gender", "other"),
         data.get("due_date"), data.get("birth_weight")),
    )
    db.commit()

    baby_id = cursor.lastrowid
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    result = row_to_dict(baby)
    result["age"] = get_baby_age(result["birthday"])
    return jsonify({"success": True, "data": result})


def _validate_baby_payload(data, partial=False, current=None):
    """校验宝宝资料。partial=True 时只校验传入了的字段；current 为库中现值。"""
    if not isinstance(data, dict):
        return "请求格式错误"
    if not partial and (not data.get("name") or not data.get("birthday")):
        return "请填写宝宝昵称和生日"
    if "name" in data:
        name = data.get("name")
        if not isinstance(name, str):
            return "昵称必须为文字"
        name = name.strip()
        if not name:
            return "请填写宝宝昵称"
        if len(name) > 50:
            return "昵称不超过 50 字"
    if "birthday" in data:
        birthday = data.get("birthday")
        if not isinstance(birthday, str) or not birthday.strip():
            return "请填写生日"
        ok, birthday_norm, berr = validate_date(birthday, "生日")
        if not ok:
            return berr
        # 归一化回写：'2024-6-1' 这类能解析但不规范的值，落库一律 'YYYY-MM-DD'，
        # 否则以后按 substr(t,1,10) 取日期、ORDER BY 排序还是会错位
        data["birthday"] = birthday_norm
    else:
        birthday_norm = (current or {}).get("birthday")
    if "gender" in data and data.get("gender") not in ("boy", "girl", "other"):
        return "性别取值不正确"
    if "due_date" in data and data.get("due_date"):
        due = data["due_date"]
        if not isinstance(due, str):
            return "预产期格式不正确"
        ok, due_norm, derr = validate_date(due, "预产期")
        if not ok:
            return derr
        data["due_date"] = due_norm
        if birthday_norm:
            try:
                gap = abs(
                    (datetime.date.fromisoformat(due_norm)
                     - datetime.date.fromisoformat(str(birthday_norm)[:10])).days
                )
            except ValueError:
                # 生日本身是历史脏数据（本次请求没带 birthday 时会发生）：
                # 不拿它当判据，避免把「旧数据脏」误报成「这次填错」
                gap = 0
            if gap > DUE_DATE_MAX_GAP_DAYS:
                return "预产期与生日相差过大，请确认是否填写正确"
    if "is_premature" in data:
        # 早产儿标记：健康随访规划按它决定是否展示「高危早产儿增加的随访」档
        flag = data.get("is_premature")
        if flag not in (0, 1, True, False, "0", "1", "true", "false"):
            return "早产标记取值不正确"
        data["is_premature"] = 1 if flag in (1, True, "1", "true") else 0
    if "birth_weight" in data:
        # 出生体重（kg）：新生儿「是否回到出生体重」的唯一可靠起点。
        # 0.4~8.0kg 覆盖极早产儿到巨大儿；空 / None = 未填（清除）。
        bw = data.get("birth_weight")
        if bw in (None, "", "null"):
            data["birth_weight"] = None
        else:
            try:
                bw = float(bw)
            except (ValueError, TypeError):
                return "出生体重必须是数字"
            if not (0.4 <= bw <= 8.0):
                return "出生体重应在 0.4-8.0kg 之间"
            data["birth_weight"] = round(bw, 3)
    if "custom_milk_target" in data:
        # 宝宝级自定义每日奶量目标：空/None = 清除，回到自动估算
        mt = data.get("custom_milk_target")
        if mt in (None, "", "null"):
            data["custom_milk_target"] = None
        else:
            try:
                mt = float(mt)
            except (ValueError, TypeError):
                return "奶量目标必须是数字"
            if not (30 <= mt <= 3000):
                return "奶量目标应在 30-3000ml 之间"
            data["custom_milk_target"] = mt
    return None


@bp.route("/<int:baby_id>", methods=["PUT"])
@require_not_integration
def update_baby(baby_id):
    """修改宝宝信息（昵称 / 生日 / 性别 / 预产期）

    宝宝档案属于资料变更，集成 Token 不该能改（同 add_baby）。
    同样用 require_not_integration：非管理员的家庭成员仍可改。
    """
    data = request.get_json()
    db = get_db()
    existing = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not existing:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    err = _validate_baby_payload(data, partial=True, current=row_to_dict(existing))
    if err:
        return jsonify({"success": False, "message": err}), 400
    if not any(k in data for k in ("name", "birthday", "gender", "due_date",
                                   "is_premature", "custom_milk_target", "birth_weight")):
        return jsonify({"success": False, "message": "没有需要更新的字段"}), 400

    fields = []
    values = []
    for key in ("name", "birthday", "gender", "due_date", "is_premature",
                "custom_milk_target", "birth_weight"):
        if key in data:
            fields.append(f"{key} = ?")
            if key == "name":
                values.append(data[key].strip())
            elif key == "due_date":
                values.append(data.get("due_date") or None)
            elif key == "is_premature":
                values.append(1 if data[key] in (1, True, "1", "true") else 0)
            else:
                values.append(data[key])
    values.append(baby_id)

    db.execute(
        f"UPDATE babies SET {', '.join(fields)}, updated_at = datetime('now', 'localtime') WHERE id = ?",
        tuple(values),
    )
    db.commit()

    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    result = row_to_dict(baby)
    result["age"] = get_baby_age(result.get("birthday", ""))
    result["age_months"] = get_baby_age_months(
        result.get("birthday", ""), result.get("due_date")
    )
    return jsonify({"success": True, "data": result})


@bp.route("/<int:baby_id>", methods=["DELETE"])
@require_admin
def delete_baby(baby_id):
    """删除宝宝及其所有记录（危险操作，仅管理员，且必须通过安全码）"""
    data = json_body()
    ok, msg = safety_code.verify(get_db(), data.get("safety_code", ""))
    if not ok:
        return jsonify({"success": False, "message": msg, "needSafetyCode": True}), 403

    db = get_db()
    # 先查存在，避免「假成功」：删不存在的 id 也回 success
    existing = db.execute("SELECT id, name FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not existing:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404
    cur = db.execute("DELETE FROM babies WHERE id = ?", (baby_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/<int:baby_id>/export", methods=["GET"])
@require_admin
def export_baby_data(baby_id):
    """导出指定宝宝的所有数据（仅管理员）"""
    db = get_db()
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    # 统一用 constants.BABY_SCOPED_TABLES（此前手写清单漏了 vaccine_details、
    # allergy_history、health_indicators 等，单宝宝导出会静默丢数据）
    baby_scoped_tables = sorted(BABY_SCOPED_TABLES)

    existing_tables = set(
        row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    )

    baby_data = {'baby': row_to_dict(baby)}
    for table in baby_scoped_tables:
        if table not in existing_tables:
            continue
        try:
            baby_data[table] = rows_to_list(
                db.execute(f'SELECT * FROM {table} WHERE baby_id = ?', (baby_id,)).fetchall()
            )
        except Exception:
            pass

    return jsonify({'success': True, 'data': baby_data})


# ==================== 表格导出（给家长带给医生 / 自己存档分析）====================
# 为什么单做一张「导出成表格」：全量 JSON 是给程序看的、疫苗 CSV 只覆盖疫苗，
# 家长带去医院、用 Excel 拉趋势、做时间轴对比，都需要把某一类记录导成规整的表格。
#
# 🔴 列清单写死在这里（白名单），绝不拿前端传来的列名拼 SQL——
#    表名也只从 TABLE_EXPORTS 的 key 取，杜绝任意表/任意列注入。
# 每项: (中文标题, [(列名, 中文表头), ...], 排序列, {列: {值: 中文}})
TABLE_EXPORTS = {
    'growth': ('身高体重', [
        ('record_date', '记录日期'), ('height', '身高(cm)'), ('weight', '体重(kg)'),
        ('head_circumference', '头围(cm)'), ('bmi', 'BMI'), ('note', '备注'),
        ('author', '记录人'),
    ], 'record_date', {}),
    'feeding': ('喂养', [
        ('start_time', '开始时间'), ('end_time', '结束时间'),
        ('feeding_type', '喂养类型'), ('amount', '奶量(ml/g)'), ('side', '哺乳侧'),
        ('left_duration', '左侧时长(秒)'), ('right_duration', '右侧时长(秒)'),
        ('note', '备注'), ('author', '记录人'),
    ], 'start_time', {
        # 真实取值来自 validators.VALID_FEEDING_TYPES：breast/bottle/bottle_breast/solid/mixed。
        # 旧版这里写了个不存在的 'formula'（真实是 bottle），那个键永远命中不了。
        'feeding_type': {
            'breast': '母乳', 'bottle': '配方奶', 'bottle_breast': '瓶喂母乳',
            'mixed': '混合喂养', 'solid': '辅食',
        },
        'side': {'left': '左侧', 'right': '右侧', 'both': '双侧'},
    }),
    'sleep': ('睡眠', [
        ('start_time', '开始时间'), ('end_time', '结束时间'),
        ('duration_minutes', '时长(分钟)'), ('sleep_quality', '质量'),
        ('is_nap', '是否小睡'), ('note', '备注'), ('author', '记录人'),
    ], 'start_time', {
        'sleep_quality': {'good': '好', 'normal': '一般', 'poor': '差'},
        # 🔴 is_nap 存的是 0/1 整数（写入端 1 if ... else 0），不是 bool——
        #    isinstance(1, bool) 为 False，不映射就会导出成裸「1/0」。
        'is_nap': {'0': '否', '1': '是'},
    }),
    'diaper': ('尿布', [
        ('change_time', '更换时间'), ('diaper_type', '类型'), ('color', '颜色'),
        ('stool_texture', '大便性状'), ('stool_amount', '大便量'),
        ('skin_condition', '皮肤状况'), ('brand', '品牌'), ('note', '备注'),
        ('author', '记录人'),
    ], 'change_time', {
        # 🔴 真实取值是 validators.VALID_DIAPER_TYPES = wet/dirty/both/dry。
        # 旧版写了不存在的 'mixed'（真实是 both），both/dry 会导出成裸英文。
        'diaper_type': {'wet': '小便', 'dirty': '大便', 'both': '大小便', 'dry': '干爽'},
        'color': DIAPER_COLOR_LABEL,
        'skin_condition': DIAPER_SKIN_LABEL,
    }),
    'temperature': ('体温', [
        ('measure_time', '测量时间'), ('temperature', '体温(°C)'),
        ('measure_method', '测量方式'), ('is_fever', '是否发烧'), ('note', '备注'),
        ('author', '记录人'),
    ], 'measure_time', {
        # 真实取值以写入端为准：health.py 默认 'ear'，webhook 默认 'armpit'，
        # 前端下拉是 ear/armpit/oral/rectal（别写 axillary——那不是项目用的值）
        'measure_method': {'ear': '耳温', 'armpit': '腋下', 'oral': '口腔', 'rectal': '肛温'},
        # 同 is_nap：is_fever 是 0/1 整数，导出要显示「是/否」
        'is_fever': {'0': '否', '1': '是'},
    }),
    'medication': ('用药', [
        ('measure_time', '用药时间'), ('medication_name', '药品'),
        ('dosage', '剂量'), ('dosage_unit', '单位'),
        ('next_dose_time', '下次用药'), ('note', '备注'),
    ], 'measure_time', {}),
    'vaccine': ('疫苗', [
        ('vaccine_name', '疫苗名称'), ('vaccine_type', '类型'), ('dose_number', '剂次'),
        ('scheduled_date', '计划日期'), ('actual_date', '实际接种'),
        ('status', '状态'), ('manufacturer', '厂家'), ('batch_number', '批号'),
        ('hospital', '接种单位'), ('note', '备注'),
    ], 'scheduled_date', {
        'vaccine_type': {'free': '一类(免费)', 'paid': '二类(自费)'},
        'status': {'pending': '待接种', 'completed': '已完成', 'delayed': '延期', 'skipped': '跳过'},
    }),
    'care': ('日常照护', [
        ('start_time', '时间'), ('event_type', '照护类型'),
        ('duration_minutes', '时长(分钟)'), ('amount', '剂量'), ('unit', '单位'),
        ('substance', '补剂种类'),
        ('note', '备注'), ('author', '记录人'),
    ], 'start_time', {
        # 标签真值源在 care_events.CARE_EVENT_TYPE_LABEL（蓝图里已导入），这里不另抄
        'event_type': CARE_EVENT_TYPE_LABEL,
    }),
}
# key -> 真实表名（只允许这里出现，杜绝拼任意表）
_TABLE_KEY_TO_NAME = {
    'growth': 'growth_records', 'feeding': 'feeding_records', 'sleep': 'sleep_records',
    'diaper': 'diaper_records', 'temperature': 'temperature_records',
    'medication': 'medication_records', 'vaccine': 'vaccine_details',
    'care': 'care_events',
}


@bp.route('/<int:baby_id>/export-tables', methods=['GET'])
@require_admin
def list_export_tables(baby_id):
    """列出该宝宝可导出成表格的记录类型（供前端下拉，单一真值源在后端）。"""
    db = get_db()
    baby = db.execute('SELECT id FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404
    items = [{'key': k, 'title': v[0]} for k, v in TABLE_EXPORTS.items()]
    return jsonify({'success': True, 'tables': items})


@bp.route('/<int:baby_id>/export-table', methods=['GET'])
@require_admin
def export_table(baby_id):
    """把某一类记录导出成 CSV（Excel 可直接打开，中文不乱码）。"""
    key = request.args.get('table', '')
    if key not in TABLE_EXPORTS or key not in _TABLE_KEY_TO_NAME:
        return jsonify({'success': False, 'message': '不支持的导出类型'}), 400
    db = get_db()
    baby = db.execute('SELECT name FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return jsonify({'success': False, 'message': '宝宝不存在'}), 404

    title, columns, order_col, value_maps = TABLE_EXPORTS[key]
    table = _TABLE_KEY_TO_NAME[key]
    # 列名全部来自白名单配置；order_col 也在配置里，不接收前端输入
    col_names = [c[0] for c in columns]
    select_sql = ', '.join(col_names)
    rows = db.execute(
        f'SELECT {select_sql} FROM {table} WHERE baby_id = ? ORDER BY {order_col}',
        (baby_id,)
    ).fetchall()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([c[1] for c in columns])
    for r in rows:
        d = dict(r)
        line = []
        for col, _ in columns:
            v = d.get(col)
            if v is None:
                v = ''
            elif col in value_maps and str(v) in value_maps[col]:
                v = value_maps[col][str(v)]
            elif isinstance(v, bool):
                v = '是' if v else '否'
            # 🔴 CSV 公式注入：备注等用户可控字段若以 = + - @ 开头，
            #    Excel 打开会把单元格当公式执行（带给医生的文件里执行公式是真实风险）。
            #    前置单引号强制按文本处理，=str 这类仍能原样读出。
            if isinstance(v, str) and v[:1] in ('=', '+', '-', '@'):
                v = "'" + v
            line.append(v)
        writer.writerow(line)
    content = output.getvalue()
    output.close()

    baby_name = (baby['name'] or '宝宝').replace('/', '_').replace('\\', '_')
    filename = f'{baby_name}_{title}记录_{datetime.date.today().isoformat()}.csv'
    encoded = quote(filename)
    return Response(
        content.encode('utf-8-sig'),  # BOM: Excel 直接打开中文不乱码
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': f"attachment; filename*=UTF-8''{encoded}"},
    )
