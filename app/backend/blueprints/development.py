#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
发育记录路由 Blueprint。
提供里程碑、ASQ筛查、出牙、体检、辅食、飞跃期、囟门、成长照片、日记等记录管理功能。
"""

import datetime
import math
import json
from flask import Blueprint, request, jsonify

from utils import get_db, row_to_dict, rows_to_list, json_body, normalize_author
from notifier.event_outbox import emit_record_event
from logger import get_logger
from user_context import require_not_integration
from validators import (validate_enum, validate_date, validate_text_length, as_text, as_flag,
                        validate_height, validate_weight, validate_head_circumference,
                        NOTE_MAX_LENGTH, NAME_MAX_LENGTH,
                        TITLE_MAX_LENGTH, CONTENT_MAX_LENGTH)
import growth_utils

bp = Blueprint("development", __name__)
logger = get_logger("development")

# ---- 各记录模块的可选值（逐个与前端下拉的 option value 对齐过，别凭空猜）----
VALID_TEETH_POSITIONS = {"upper", "lower"}
VALID_TEETH_SIDES = {"left", "right", "center"}
# 牙位编码 = 前端 TEETH_DATA 的 20 个乳牙 code（FDI 记法：5x 右上 / 6x 左上 / 7x 左下 / 8x 右下）。
# 必须与 app/frontend/js/app.js 的 TEETH_DATA 保持一致，改一边就得改另一边。
VALID_TOOTH_CODES = {
    "51", "52", "53", "54", "55",
    "61", "62", "63", "64", "65",
    "71", "72", "73", "74", "75",
    "81", "82", "83", "84", "85",
}
VALID_FOOD_CATEGORIES = {"vegetable", "fruit", "meat", "grain", "dairy", "other"}
VALID_FOOD_REACTIONS = {"none", "mild", "severe"}
VALID_FONTANELLE_STATUS = {"open", "closing", "closed"}
VALID_MILESTONE_CATEGORIES = {"motor", "language", "social", "cognitive", "other"}
LEAP_NUMBER_MIN, LEAP_NUMBER_MAX = 1, 10        # Wonder Weeks 共 10 次飞跃


# ==================== API: 里程碑 ====================

@bp.route("/api/babies/<int:baby_id>/milestones", methods=["GET"])
def list_milestones(baby_id):
    """获取里程碑列表。

    里程碑与「第一次」共用同一张表 milestones，靠 is_first 区分。
    2026-09-19 起「第一次」不再是一个独立页面，已被并进「成长成就」页
    当作一个分类筛选（前端拉全量后本地按 is_first 过滤，不再传 first）；
    这里的 first=1 仅作向后兼容保留（老备份恢复 / 老调用方）。
    """
    db = get_db()
    only_first = request.args.get("first", "")
    sql = "SELECT * FROM milestones WHERE baby_id = ?"
    params = [baby_id]
    if only_first == "1":
        sql += " AND is_first = 1"
    sql += " ORDER BY achieved_date DESC"
    rows = db.execute(sql, params).fetchall()
    return jsonify({"success": True, "data": [dict(r) for r in rows]})


@bp.route("/api/babies/<int:baby_id>/milestones", methods=["POST"])
def add_milestone(baby_id):
    """添加里程碑"""
    data = json_body()
    # 非空 list 也会让 `not data` 为 False，接着 data.get 直接 AttributeError → 500
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400
    if not data.get("title") or not data.get("achieved_date"):
        return jsonify({"success": False, "message": "请填写标题和达成日期"}), 400

    ok, achieved_date, derr = validate_date(data.get("achieved_date"), "达成日期")
    if not ok:
        return jsonify({"success": False, "message": derr}), 400

    ok, title, terr = validate_text_length(data.get("title"), TITLE_MAX_LENGTH, "标题")
    if not ok:
        return jsonify({"success": False, "message": terr}), 400
    ok, desc, derr2 = validate_text_length(data.get("description"), CONTENT_MAX_LENGTH, "描述")
    if not ok:
        return jsonify({"success": False, "message": derr2}), 400
    ok, category, cerr = validate_enum(data.get("category", "other"),
                                       VALID_MILESTONE_CATEGORIES, "分类")
    if not ok:
        return jsonify({"success": False, "message": cerr}), 400
    ok, is_first, ferr = as_flag(data.get("is_first"), "首次标记")
    if not ok:
        return jsonify({"success": False, "message": ferr}), 400

    db = get_db()
    db.execute(
        """INSERT INTO milestones (baby_id, title, description, achieved_date, category, is_first, author)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, title, desc or "",
         achieved_date, category or "other",
         is_first, normalize_author(data))
    )
    db.commit()
    return jsonify({"success": True, "message": "里程碑已添加"})


@bp.route("/api/babies/<int:baby_id>/milestones/<int:record_id>", methods=["PUT"])
def update_milestone(baby_id, record_id):
    """更新里程碑"""
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400
    db = get_db()
    row = db.execute("SELECT id FROM milestones WHERE id = ? AND baby_id = ?",
                     (record_id, baby_id)).fetchone()
    if not row:
        return jsonify({"success": False, "message": "里程碑不存在"}), 404
    fields = []
    values = []
    for key in ("title", "description", "achieved_date", "category"):
        if key not in data:
            continue
        value = data[key]
        if key == "achieved_date" and value not in (None, ""):
            ok, value, derr = validate_date(value, "达成日期")
            if not ok:
                return jsonify({"success": False, "message": derr}), 400
        elif key in ("title", "description"):
            max_len = TITLE_MAX_LENGTH if key == "title" else CONTENT_MAX_LENGTH
            ok, value, terr = validate_text_length(value, max_len, "标题" if key == "title" else "描述")
            if not ok:
                return jsonify({"success": False, "message": terr}), 400
        elif key == "category":
            ok, value, cerr = validate_enum(value, VALID_MILESTONE_CATEGORIES, "分类")
            if not ok:
                return jsonify({"success": False, "message": cerr}), 400
        fields.append(f"{key} = ?")
        values.append(value)
    if "is_first" in data:
        ok, is_first, ferr = as_flag(data["is_first"], "首次标记")
        if not ok:
            return jsonify({"success": False, "message": ferr}), 400
        fields.append("is_first = ?")
        values.append(is_first)
    if not fields:
        return jsonify({"success": False, "message": "无更新字段"}), 400
    values.extend([record_id, baby_id])
    db.execute(f'UPDATE milestones SET {", ".join(fields)} WHERE id = ? AND baby_id = ?', values)
    db.commit()
    return jsonify({"success": True, "message": "里程碑已更新"})


@bp.route("/api/babies/<int:baby_id>/milestones/<int:record_id>", methods=["DELETE"])
def delete_milestone(baby_id, record_id):
    """删除里程碑"""
    db = get_db()
    cur = db.execute("DELETE FROM milestones WHERE id = ? AND baby_id = ?", (record_id, baby_id))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "里程碑不存在"}), 404
    return jsonify({"success": True, "message": "里程碑已删除"})


# ==================== API: ASQ筛查 ====================
# 定位先说清楚：这里是**记录分数**的地方，不是判读工具。
# ASQ-3 的判读要按月龄区间、对照授权量表上的观察区上下限（cutoff），
# 那是版权常量且必须由受过训练的专业人员来做，本工具一律不做。
# 所以下面只有「该用哪一份问卷」这一层公开信息，不内置任何界值。

# ASQ-3 问卷月份表（21 份，覆盖 1~66 月龄无缺口）
# 来源：ASQ-3 Technical Report 的 Administration chart，与官方培训材料一致：
#   2~24 月每 2 个月一份（2/4/6/8/9/10/12/14/16/18/20/22/24）
#   27/30/33/36 月每 3 个月一份
#   42/48/54/60 月每 6 个月一份
# 每条：(问卷月龄, 施测下限, 施测上限)
ASQ_INTERVALS = [
    (2, "1个月0天", "2个月30天"),
    (4, "3个月0天", "4个月30天"),
    (6, "5个月0天", "6个月30天"),
    (8, "7个月0天", "8个月30天"),
    (9, "9个月0天", "9个月30天"),
    (10, "10个月0天", "10个月30天"),
    (12, "11个月0天", "12个月30天"),
    (14, "13个月0天", "14个月30天"),
    (16, "15个月0天", "16个月30天"),
    (18, "17个月0天", "18个月30天"),
    (20, "19个月0天", "20个月30天"),
    (22, "21个月0天", "22个月30天"),
    (24, "23个月0天", "25个月15天"),
    (27, "25个月16天", "28个月15天"),
    (30, "28个月16天", "31个月15天"),
    (33, "31个月16天", "34个月15天"),
    (36, "34个月16天", "38个月30天"),
    (42, "39个月0天", "44个月30天"),
    (48, "45个月0天", "50个月30天"),
    (54, "51个月0天", "56个月30天"),
    (60, "57个月0天", "66个月0天"),
]

# 五个领域：入库列名 → 中文名
ASQ_AREAS = [
    ("communication_score", "沟通"),
    ("gross_motor_score", "大运动"),
    ("fine_motor_score", "精细运动"),
    ("problem_solving_score", "解决问题"),
    ("personal_social_score", "个人社交"),
]

# 每个领域 6 题、每题 0/5/10 分 ⇒ 满分 60
ASQ_MAX_AREA_SCORE = 60
ASQ_MAX_TOTAL = ASQ_MAX_AREA_SCORE * len(ASQ_AREAS)

ASQ_DISCLAIMER = (
    "本工具只帮你记录 ASQ 问卷的分数，**不能代替专业筛查**。"
    "结果仅供参考，不构成任何医疗诊断或发育评估结论。"
    "早产宝宝请用矫正月龄（早产满 3 周以上，矫正到 2 岁）选择问卷。"
    "如对发育有任何担心，请前往正规医院的儿童保健科/儿科做标准筛查。"
)

ASQ_MIN_MONTHS = 1
ASQ_MAX_MONTHS = 66


def _asq_md(text):
    """'23个月0天' -> (23, 0)。窗口端点统一写成「整月 + 余天」。"""
    parts = str(text).replace("个月", " ").replace("天", " ").split()
    try:
        return (int(parts[0]), int(parts[1]))
    except (IndexError, ValueError):
        return (0, 0)


# 预解析窗口表：(问卷月龄, 下限原文, 上限原文, 下限(m,d), 上限(m,d))
ASQ_WINDOWS = [(iv, lo, hi, _asq_md(lo), _asq_md(hi)) for iv, lo, hi in ASQ_INTERVALS]


def _asq_match(md):
    """按「满 N 个月 + D 天」定位该用哪份问卷，返回 (问卷月龄, 说明, 是否落在窗口内)。

    为什么不能只按月龄整数就近匹配：窗口不是按问卷月龄等宽切分的。
    24 月龄那档窗口到「25 个月 15 天」，27 月龄那档从「25 个月 16 天」起；
    用 `months <= iv` 就近匹配会把 25 个月 0 天的孩子判成 27 月龄问卷，
    量表题项超前两个月，而正确答案是 24 月龄问卷。同理 39 月龄要落到
    42 月龄问卷的窗口起点（39 个月 0 天），也不能靠整数就近推。
    """
    md = (max(0, int(md[0])), max(0, int(md[1])))
    for iv, lo, hi, lo_md, hi_md in ASQ_WINDOWS:
        if lo_md <= md <= hi_md:
            return iv, "%d 月龄问卷（施测窗口 %s ~ %s）" % (iv, lo, hi), True

    # 落在所有窗口之外：给最接近的一档，但明确说"不在窗口内"，不假装命中
    cur = md[0] + md[1] / 30.0
    best = None
    for iv, lo, hi, lo_md, hi_md in ASQ_WINDOWS:
        mid = (lo_md[0] + lo_md[1] / 30.0 + hi_md[0] + hi_md[1] / 30.0) / 2
        dist = abs(cur - mid)
        if best is None or dist < best[0]:
            best = (dist, iv, lo, hi)
    _, iv, lo, hi = best
    if cur > ASQ_MAX_MONTHS:
        return iv, "已超出 %d 月龄问卷的施测窗口（%s ~ %s），更大月龄建议按机构安排" % (iv, lo, hi), False
    return iv, "不在 %d 月龄问卷的施测窗口（%s ~ %s）内，建议改用最接近的这一份" % (iv, lo, hi), False


def _asq_age_md(birthday, on_date):
    """生日 + 施测日 → (满几个月, 余几天)；算不出返回 None。

    余天必须用日历月锚点算：1/31 出生、3/1 施测时，2/28 就满 1 个月（2 月没有
    31 日，退到月末），所以是「1 个月 1 天」。按 30.44 天折算会得到「0 个月 29 天」，
    在窗口边界上正好错一档。

    ⚠ 这里原本自己写了一遍「d.day < b.day 就减一个月」。它在月末出生、
    次月月末这几天会少算一个月：1/31 出生、2/28 施测，2/28 已经是满 1 个月
    的那天（锚点就是 2/28），但 28 < 31，被算成「0 个月 28 天」，
    于是 2 月龄问卷（窗口 1 个月 0 天 ~ 2 个月 30 天）本该命中却没命中。
    现在统一走 growth_utils.age_months_days。
    """
    return growth_utils.age_months_days(birthday, on_date)


def _asq_pick_interval(months, days=0):
    """兼容旧调用：按「满 N 月 + D 天」给问卷号，返回 (问卷月龄, 说明)。"""
    interval, note, _matched = _asq_match((months, days))
    return interval, note


def _asq_int(data, key, lo, hi, default=None):
    """严格取整数：bool、字符串、浮点、超范围一律判非法。

    这里必须严：旧写法 data.get(key, 0) 直接参与求和，传字符串会 TypeError → 500，
    而家长看到的只是「保存失败」，不知道是自己填错了。

    缺字段 vs 显式空值是两回事：
      - 缺字段（没传这个 key）→ 用 default（分数可以只填一部分）
      - 显式传 null / 空串 → 判非法（客户端发了脏数据，不能悄悄当成 0）
    """
    if key not in data:
        if default is not None:
            return default
        raise ValueError("请填写%s" % key)
    v = data[key]
    if v is None or v == "":
        raise ValueError("%s 不能为空" % key)
    if isinstance(v, bool):
        raise ValueError("%s 必须是数字" % key)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError("%s 必须是数字" % key)
    # 注释说「字符串、浮点一律判非法」，旧代码却 int("5")/int(5.7) 都放行；
    # 且 int(float("inf")) 是 OverflowError（不在捕获列表里）→ 500
    if not math.isfinite(f) or f != int(f):
        raise ValueError("%s 必须是整数" % key)
    n = int(f)
    if n < lo or n > hi:
        raise ValueError("%s 应在 %d~%d 之间" % (key, lo, hi))
    return n


def _validate_asq_payload(data):
    """校验并归一化 ASQ 提交数据，非法就抛 ValueError（由调用方转 400）。"""
    months = _asq_int(data, "age_months", ASQ_MIN_MONTHS, ASQ_MAX_MONTHS)
    scores = []
    for col, label in ASQ_AREAS:
        scores.append(_asq_int(data, col, 0, ASQ_MAX_AREA_SCORE, default=0))

    ok, screening_date, derr = validate_date(data.get("screening_date"), "筛查日期",
                                             default_today=True)
    if not ok:
        raise ValueError(derr)
    date_str = screening_date

    ok, note, nerr = as_text(data.get("note"), "备注", max_length=500)
    if not ok:
        raise ValueError(nerr)
    return months, scores, sum(scores), date_str, note


@bp.route("/api/asq/info", methods=["GET"])
def get_asq_info():
    """ASQ 问卷月份表 / 领域 / 免责说明（前端渲染下拉与提示用）"""
    return jsonify({
        "success": True,
        "data": {
            "intervals": [
                {"months": iv, "from": lo, "to": hi} for iv, lo, hi in ASQ_INTERVALS
            ],
            "areas": [{"key": col, "label": label} for col, label in ASQ_AREAS],
            "max_area_score": ASQ_MAX_AREA_SCORE,
            "max_total": ASQ_MAX_TOTAL,
            "min_months": ASQ_MIN_MONTHS,
            "max_months": ASQ_MAX_MONTHS,
            "disclaimer": ASQ_DISCLAIMER,
        },
    })


@bp.route("/api/babies/<int:baby_id>/asq", methods=["POST"])
def add_asq_screening(baby_id):
    """添加 ASQ 筛查记录

    只存原始分，不做临床判读：标准 ASQ-3 要按月龄区间对照常模观察区上下限，
    绝不是五维求和卡 150/100——那会误导家长。所以 result 固定 score_only。
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({"success": False, "message": "请填写筛查内容"}), 400

    baby_row = get_db().execute(
        "SELECT id, birthday FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby_row:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    try:
        months, scores, total, date_str, note = _validate_asq_payload(data)
    except ValueError as e:
        return jsonify({"success": False, "message": str(e)}), 400

    comm, gross, fine, prob, pers = scores
    result = "score_only"

    # 问卷档位：**以家长填的 age_months 为准**（它是入库值，代表做问卷时的月龄，
    # 补录历史问卷时必须尊重它）；生日只用来把月龄细化到"月+天"，这样窗口边界
    # 那一档才判得准。生日算出的整月数与填写值不一致时不动结论，只在说明里讲清楚
    # —— 记录工具不该替家长改写月龄。
    interval, interval_note, interval_matched = _asq_match((months, 0))
    age_md_text = None
    if baby_row["birthday"]:
        calc = _asq_age_md(baby_row["birthday"], date_str)
        if calc:
            if calc[0] == months:
                age_md_text = "%d 个月 %d 天" % calc
                interval, interval_note, interval_matched = _asq_match(calc)
            else:
                interval_note += ("；按生日计算施测时为 %d 个月 %d 天，与填写的 %d 月龄不一致，"
                                  "已按填写月龄定位问卷（如需精确到天请核对生日或筛查日期）"
                                  % (calc[0], calc[1], months))

    db = get_db()
    db.execute(
        """INSERT INTO asq_screenings (baby_id, screening_date, age_months,
           communication_score, gross_motor_score, fine_motor_score,
           problem_solving_score, personal_social_score, total_score, result, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, date_str, months, comm, gross, fine, prob, pers, total, result, note)
    )
    db.commit()
    return jsonify({
        "success": True,
        "message": "筛查记录已添加",
        "data": {
            "total_score": total,
            "max_total": ASQ_MAX_TOTAL,
            "result": result,
            "interval": interval,
            "interval_note": interval_note,
            "interval_matched": interval_matched,
            "age_month_day": age_md_text,
            "disclaimer": ASQ_DISCLAIMER,
        },
    })


@bp.route("/api/asq/<int:record_id>", methods=["DELETE"])
def delete_asq_screening(record_id):
    """删除ASQ筛查记录"""
    db = get_db()
    cur = db.execute("DELETE FROM asq_screenings WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "筛查记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/asq", methods=["GET"])
def get_asq_screenings(baby_id):
    """获取ASQ筛查记录列表"""
    try:
        db = get_db()
        rows = db.execute("SELECT * FROM asq_screenings WHERE baby_id = ? ORDER BY screening_date DESC", (baby_id,)).fetchall()
        screenings = rows_to_list(rows)
        # 附上「每条记录对应哪一份问卷」，方便回看时知道当时做的是哪个月的量表
        for r in screenings:
            try:
                iv, _note, _matched = _asq_match((int(r.get("age_months") or 0), 0))
                r["interval"] = iv
                r["interval_matched"] = _matched
            except (TypeError, ValueError):
                r["interval"] = None
                r["interval_matched"] = None
        return jsonify({
            "success": True,
            "screenings": screenings,
            "disclaimer": ASQ_DISCLAIMER,
            "max_total": ASQ_MAX_TOTAL,
            "max_area_score": ASQ_MAX_AREA_SCORE,
        })
    except Exception as e:
        logger.error("get_asq_screenings error: %s", e, exc_info=True)
        return jsonify({
            "success": True,
            "screenings": [],
            "disclaimer": ASQ_DISCLAIMER,
        })


# ==================== API: 出牙记录 ====================

def _validate_teething_payload(data):
    """校验出牙记录公共字段，返回 (values, error_response)。

    此前这个模块**没有任何校验**：日期可以填 "8月20号"、牙位可以填任意字符串，
    都会原样入库；而 erupt_date 是 DATE 语义（列表按它排序、前端按天分组），
    格式一乱整个时间线就错位。
    """
    # tooth_code 可选（老记录/手填记录可能没有）；空串经 validate_enum 归一成 None
    ok, tooth_code, err = validate_enum(data.get("tooth_code"), VALID_TOOTH_CODES, "牙位编码")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, tooth_name, err = validate_text_length(data.get("tooth_name"), NAME_MAX_LENGTH, "牙齿名称")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, erupt_date, err = validate_date(data.get("erupt_date"), "萌出日期")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, position, err = validate_enum(data.get("position"), VALID_TEETH_POSITIONS, "牙位（上/下颌）")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, side, err = validate_enum(data.get("side"), VALID_TEETH_SIDES, "左右位置")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    return (tooth_code or "", tooth_name, erupt_date, position or "", side or "", note or ""), None


@bp.route("/api/babies/<int:baby_id>/teething", methods=["POST"])
def add_teething_record(baby_id):
    """添加出牙记录

    出牙页（page-teeth）的牙位图靠 tooth_code 判断哪颗牙已萌出 —— 只存中文牙名
    无法定位（「中切牙」有 4 颗）。返回体带上新建记录本身，前端可直接拿真实 id
    更新牙位图，不必像以前那样用 Date.now() 造一个假 id。
    """
    data = json_body()
    if not data.get("tooth_name") or not data.get("erupt_date"):
        return jsonify({"success": False, "message": "请填写牙齿名称和萌出日期"}), 400

    values, err_resp = _validate_teething_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    # ⚠ 列清单与 values 元组必须逐位对齐（values = tooth_code, tooth_name, erupt_date, position, side, note）
    cur = db.execute(
        """INSERT INTO teething_records (baby_id, tooth_code, tooth_name, erupt_date, position, side, note)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (baby_id,) + tuple(values),
    )
    db.commit()

    row = db.execute("SELECT * FROM teething_records WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({"success": True, "message": "出牙记录已添加", "data": row_to_dict(row)})


@bp.route("/api/babies/<int:baby_id>/teething/<int:record_id>", methods=["GET"])
def get_teething_record(baby_id, record_id):
    """按 ID 获取单条出牙记录（编辑回显用）"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM teething_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id),
    ).fetchone()
    if row is None:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/teething/<int:record_id>", methods=["PUT"])
def update_teething_record(baby_id, record_id):
    """更新出牙记录"""
    data = json_body()
    if not data.get("tooth_name") or not data.get("erupt_date"):
        return jsonify({"success": False, "message": "请填写牙齿名称和萌出日期"}), 400

    values, err_resp = _validate_teething_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    # ⚠ 列清单与 values 元组逐位对齐（values = tooth_code, tooth_name, erupt_date, position, side, note）
    cur = db.execute(
        """UPDATE teething_records
           SET tooth_code = ?, tooth_name = ?, erupt_date = ?, position = ?, side = ?, note = ?
           WHERE id = ? AND baby_id = ?""",
        tuple(values) + (record_id, baby_id),
    )
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    db.commit()
    return jsonify({"success": True, "message": "出牙记录已更新"})


@bp.route("/api/teething/<int:record_id>", methods=["DELETE"])
def delete_teething_record(record_id):
    """删除出牙记录（不存在的 id 返回 404）"""
    db = get_db()
    cur = db.execute("DELETE FROM teething_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/teething", methods=["GET"])
def get_teething_records(baby_id):
    """获取出牙记录列表"""
    db = get_db()
    rows = db.execute("SELECT * FROM teething_records WHERE baby_id = ? ORDER BY erupt_date DESC", (baby_id,)).fetchall()
    return jsonify({"success": True, "data": rows_to_list(rows)})


# ==================== API: 体检记录 ====================

@bp.route("/api/babies/<int:baby_id>/checkups", methods=["POST"])
def add_checkup_record(baby_id):
    """添加体检记录（自动同步生成成长记录）"""
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400
    if not data.get("checkup_date"):
        return jsonify({"success": False, "message": "请填写体检日期"}), 400

    ok, checkup_date, derr = validate_date(data.get("checkup_date"), "体检日期")
    if not ok:
        return jsonify({"success": False, "message": derr}), 400
    ok, next_checkup_date, nerr = validate_date(data.get("next_checkup_date"), "下次体检日期")
    if not ok:
        return jsonify({"success": False, "message": nerr}), 400

    # 数值必须过闸：此前 height/weight/head_circumference/age_months 裸入库，
    # 「-5 / abc / 9999」也能存，而下面会把身高体重**自动同步进 growth_records**——
    # 脏值直接进 WHO 百分位曲线。新建体检与新建成长必须是同一套校验。
    ok, height, herr = validate_height(data.get("height"), "身高")
    if not ok:
        return jsonify({"success": False, "message": herr}), 400
    ok, weight, werr = validate_weight(data.get("weight"), "体重")
    if not ok:
        return jsonify({"success": False, "message": werr}), 400
    ok, head_circumference, cerr = validate_head_circumference(data.get("head_circumference"), "头围")
    if not ok:
        return jsonify({"success": False, "message": cerr}), 400

    age_months = data.get("age_months")
    if age_months not in (None, ""):
        try:
            age_months = float(age_months)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "月龄必须为数字"}), 400
        if not math.isfinite(age_months):
            return jsonify({"success": False, "message": "月龄必须为数字"}), 400
        if age_months < 0 or age_months > 72:
            return jsonify({"success": False, "message": "月龄需在 0-72 之间"}), 400
    else:
        age_months = None

    ok, doctor, derr2 = validate_text_length(data.get("doctor"), NAME_MAX_LENGTH, "医生")
    if not ok:
        return jsonify({"success": False, "message": derr2}), 400
    ok, hospital, herr2 = validate_text_length(data.get("hospital"), NAME_MAX_LENGTH, "医院")
    if not ok:
        return jsonify({"success": False, "message": herr2}), 400
    ok, advice, aerr = validate_text_length(data.get("advice"), CONTENT_MAX_LENGTH, "医嘱")
    if not ok:
        return jsonify({"success": False, "message": aerr}), 400
    ok, note, nerr2 = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return jsonify({"success": False, "message": nerr2}), 400

    ok, result_txt, rerr = as_text(data.get("result"), "体检结果", max_length=50, default="normal")
    if not ok:
        return jsonify({"success": False, "message": rerr}), 400

    db = get_db()

    # 保存体检记录
    db.execute(
        """INSERT INTO checkup_records (baby_id, checkup_date, age_months, height, weight,
           head_circumference, doctor, hospital, result, advice, next_checkup_date, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (baby_id, checkup_date, age_months,
         height, weight, head_circumference,
         doctor or "", hospital or "", result_txt,
         advice or "", next_checkup_date, note or "",
         normalize_author(data))
    )

    # 自动同步：如果体检包含身高/体重/头围，自动创建成长记录（避免重复）
    if height is not None or weight is not None or head_circumference is not None:
        # 检查同一天是否已有成长记录
        existing = db.execute(
            "SELECT id FROM growth_records WHERE baby_id = ? AND record_date = ?",
            (baby_id, checkup_date)
        ).fetchone()

        if not existing:
            # 计算 BMI
            bmi = None
            if height and weight:
                try:
                    h_m = float(height) / 100.0
                    bmi = round(float(weight) / (h_m * h_m), 1)
                except (ValueError, ZeroDivisionError):
                    pass

            growth_cur = db.execute(
                """INSERT INTO growth_records (baby_id, record_date, height, weight, head_circumference, bmi, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (baby_id, checkup_date, height, weight, head_circumference, bmi,
                 f"体检自动同步: {hospital or ''}")
            )
        else:
            growth_cur = None
    else:
        growth_cur = None

    db.commit()
    # 体检自动同步出的成长记录同样要 emit（C18）；checkup_records 本身不在
    # 出站事件范围（低频、可编辑，消费方关心的是日常记录）。
    if growth_cur is not None:
        emit_record_event("growth_records", growth_cur.lastrowid)
    return jsonify({"success": True, "message": "体检记录已添加（已自动同步到成长记录）"})


@bp.route("/api/checkups/<int:record_id>", methods=["DELETE"])
def delete_checkup_record(record_id):
    """删除体检记录"""
    db = get_db()
    cur = db.execute("DELETE FROM checkup_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "体检记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/checkups", methods=["GET"])
def get_checkup_list(baby_id):
    """获取体检记录列表"""
    db = get_db()
    rows = db.execute("SELECT * FROM checkup_records WHERE baby_id = ? ORDER BY checkup_date DESC", (baby_id,)).fetchall()
    return jsonify({"success": True, "data": rows_to_list(rows)})


# ==================== API: 辅食添加记录 ====================

# 辅食观察期（天）：新食材首次尝试后，观察 3 天无不良反应即视为耐受。
# 这是「读取时实时派生」的规则（solid_food/overview），不落第二份状态表 ——
# 落了表就会出现「记录改成严重过敏、观察状态还是安全」的两份真相漂移。
FOOD_OBSERVE_DAYS = 3


def _norm_food_name(name):
    """食材名归一：去首尾空白 + 英文统一小写（中文无大小写）。"""
    return str(name or "").strip().lower()


def derive_food_watch_status(db, baby_id, today=None):
    """派生每个食材的观察状态。返回 (foods dict, allergens list)，纯函数。

    数据源两张表合并：
      solid_food_records —— 家长的喂养记录（reaction: none/mild/severe）
      allergy_tests      —— 过敏测试（status: testing/passed/failed）
    状态判定（谁严听谁的）：
      allergy —— 辅食记录里出现过 mild/severe，或过敏测试 failed
      testing —— 观察期内（首次尝试 + FOOD_OBSERVE_DAYS 天没到）；
                 过敏测试 status='passed' 可以提前确认（正向证据）
      safe    —— 观察期满且从未出现不良反应（自动确认）
    """
    today = today or datetime.date.today()
    foods = {}
    rows = db.execute(
        "SELECT food_name, food_category, first_try_date, reaction FROM solid_food_records"
        " WHERE baby_id = ? ORDER BY first_try_date ASC, id ASC",
        (baby_id,),
    ).fetchall()
    for r in rows:
        name = _norm_food_name(r["food_name"])
        if not name:
            continue
        f = foods.setdefault(name, {
            "food_name": r["food_name"],
            "first_try_date": r["first_try_date"],
            "tries": 0,
            "worst_reaction": "none",
            "test_failed": False,
            "test_passed": False,
        })
        f["tries"] += 1
        # first_try 取最早（观察期从「第一次入口」起算）
        try:
            if r["first_try_date"] and r["first_try_date"] < f["first_try_date"]:
                f["first_try_date"] = r["first_try_date"]
        except TypeError:
            pass
        if r["reaction"] in ("mild", "severe"):
            # severe 比 mild 严重，状态只升不降
            if r["reaction"] == "severe" or f["worst_reaction"] != "severe":
                f["worst_reaction"] = r["reaction"]

    tests = db.execute(
        "SELECT food_name, status FROM allergy_tests WHERE baby_id = ?"
        " ORDER BY test_date ASC, id ASC",
        (baby_id,),
    ).fetchall()
    for t in tests:
        name = _norm_food_name(t["food_name"])
        if not name or name not in foods:
            continue
        if t["status"] == "failed":
            foods[name]["test_failed"] = True
        elif t["status"] == "passed":
            foods[name]["test_passed"] = True

    allergens = []
    for name, f in foods.items():
        if f["worst_reaction"] in ("mild", "severe") or f["test_failed"]:
            f["status"] = "allergy"
            f["days_left"] = None
            allergens.append(name)
        else:
            try:
                first = datetime.date.fromisoformat(str(f["first_try_date"])[:10])
            except (ValueError, TypeError):
                first = None
            days_left = (first + datetime.timedelta(days=FOOD_OBSERVE_DAYS) - today).days if first else None
            if days_left is not None and days_left > 0 and not f["test_passed"]:
                f["status"] = "testing"
                f["days_left"] = days_left
            else:
                f["status"] = "safe"
                f["days_left"] = 0
    return foods, sorted(allergens)


@bp.route("/api/babies/<int:baby_id>/solid-food/overview", methods=["GET"])
def solid_food_overview(baby_id):
    """食材观察状态总览：观察中 / 已确认安全 / 已过敏 三态 + 剩余天数。

    ⚠ 状态在这里**实时派生**，不建第二份状态表（derive_food_watch_status 的
    docstring 说了为什么）。前端辅食页的「食材状态」区、食谱页的过敏警示
    都吃这个接口。
    """
    db = get_db()
    baby = db.execute("SELECT id FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    foods, allergens = derive_food_watch_status(db, baby_id)
    items = []
    for name, f in foods.items():
        items.append({
            "food_name": f["food_name"],
            "status": f["status"],
            "days_left": f["days_left"],
            "first_try_date": f["first_try_date"],
            "tries": f["tries"],
            "worst_reaction": f["worst_reaction"],
        })
    # 观察中的排最前（家长眼下要盯的），其后过敏（要避开的），安全垫底；
    # 同状态内按首试日期倒序（最近尝的在前面）。Python 排序稳定：先按日期排，
    # 再按状态排，两次即得「状态优先级 + 日期倒序」。
    rank = {"testing": 0, "allergy": 1, "safe": 2}
    items.sort(key=lambda x: str(x["first_try_date"]), reverse=True)
    items.sort(key=lambda x: rank.get(x["status"], 3))
    watchlist = [i for i in items if i["status"] == "testing"]
    return jsonify({
        "success": True,
        "data": {
            "observe_days": FOOD_OBSERVE_DAYS,
            "foods": items,
            "watchlist": watchlist,
            "allergens": allergens,
        },
    })


def _ensure_food_watch_countdown(db, baby_id, food_name, first_try_date):
    """新食材首次记录时自动建一条「观察 N 天」倒计时（幂等）。

    同名食材 + 同目标日期已存在就不重复建 —— 同一天记两次或编辑重存不该
    产生两条一样的倒计时。失败不抛：倒计时只是提醒，不该挡住辅食记录。
    """
    try:
        first = datetime.date.fromisoformat(str(first_try_date)[:10])
    except (ValueError, TypeError):
        return False
    target = (first + datetime.timedelta(days=FOOD_OBSERVE_DAYS)).isoformat()
    title = f"辅食观察：{food_name}"
    exists = db.execute(
        "SELECT 1 FROM countdowns WHERE baby_id = ? AND title = ? AND target_date = ?",
        (baby_id, title, target),
    ).fetchone()
    if exists:
        return False
    db.execute(
        "INSERT INTO countdowns (baby_id, title, target_date, note) VALUES (?, ?, ?, ?)",
        (baby_id, title, target,
         f"{food_name} 首次尝试于 {first_try_date[:10]}；观察到 {target}，无不良反应即可放心"),
    )
    return True


@bp.route("/api/babies/<int:baby_id>/solid-food", methods=["GET"])
def list_solid_food_records(baby_id):
    """获取辅食记录列表"""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM solid_food_records WHERE baby_id = ? ORDER BY first_try_date DESC",
        (baby_id,)
    ).fetchall()
    return jsonify({"success": True, "data": [dict(r) for r in rows]})


def _validate_solid_food_payload(data):
    """校验辅食记录公共字段，返回 (values, error_response)。

    分类与过敏反应以前完全不校验：填错分类会让筛选（前端按 food_category 过滤）
    查不到这条，过敏反应写错则可能把"严重反应"漏判成普通值 —— 这两项是排查
    食物过敏的关键字段，值必须收敛到白名单。
    """
    ok, food_name, err = validate_text_length(data.get("food_name"), NAME_MAX_LENGTH, "食物名称")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, first_try_date, err = validate_date(data.get("first_try_date"), "首次尝试日期")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, food_category, err = validate_enum(data.get("food_category"), VALID_FOOD_CATEGORIES, "食物分类")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, reaction, err = validate_enum(data.get("reaction"), VALID_FOOD_REACTIONS, "过敏反应")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)
    ok, amount_txt, err = as_text(data.get("amount"), "食用量", max_length=50)
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)
    ok, reaction_detail, err = as_text(data.get("reaction_detail"), "过敏反应详情",
                                       max_length=200)
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)
    ok, is_favorite, err = as_flag(data.get("is_favorite"), "喜爱标记")
    if not ok:
        return None, (jsonify({"success": False, "message": err}), 400)

    return (
        food_name,
        food_category or "vegetable",
        first_try_date,
        amount_txt,
        reaction or "none",
        reaction_detail,
        is_favorite,
        note or "",
    ), None


@bp.route("/api/babies/<int:baby_id>/solid-food", methods=["POST"])
def add_solid_food_record(baby_id):
    """添加辅食记录"""
    data = json_body()
    if not data.get("food_name") or not data.get("first_try_date"):
        return jsonify({"success": False, "message": "请填写食物名称和首次尝试日期"}), 400

    values, err_resp = _validate_solid_food_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    author = normalize_author(data)
    db.execute(
        """INSERT INTO solid_food_records (baby_id, food_name, food_category,
           first_try_date, amount, reaction, reaction_detail, is_favorite, note, author)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        # ⚠ author 必须排在最后：values 的顺序就是上面列清单去掉 baby_id/author 之后
        # 的顺序。曾经写成 (baby_id, author) + tuple(values)，于是 author(None) 落进了
        # NOT NULL 的 food_name 列 ⇒ 每条新增都被数据库拒掉（回 400「数据冲突」），
        # 而前端只提示「添加失败」，看不出是这里的问题。
        (baby_id,) + tuple(values) + (author,)
    )
    # 观察倒计时：新食材首次记录时自动建「观察 3 天」的倒计时（幂等）。
    # 必须在 commit **之前**：与辅食记录同一事务，要么都进要么都不进 ——
    # 记录进去了倒计时没建，家长就少了一层提醒（正是这个功能存在的意义）。
    # 已经记了不良反应（mild/severe）的不再建：都过敏了还倒计时三天没有意义，
    # 过敏状态由 solid-food/overview 实时给出。
    watch_created = False
    if values[4] == "none":
        try:
            watch_created = _ensure_food_watch_countdown(db, baby_id, values[0], values[2])
        except Exception as e:  # noqa: BLE001
            logger.warning("辅食观察倒计时创建失败（不影响记录）: %s", e)
    db.commit()
    emit_record_event("solid_food_records", db.execute(
        "SELECT last_insert_rowid()").fetchone()[0])
    msg = "辅食记录已添加"
    if watch_created:
        msg += f"；已创建观察倒计时（{FOOD_OBSERVE_DAYS} 天后到期，无不良反应即可放心）"
    return jsonify({"success": True, "message": msg})


@bp.route("/api/solid-food/<int:record_id>", methods=["DELETE"])
def delete_solid_food_record(record_id):
    """删除辅食记录（不存在的 id 返回 404）"""
    db = get_db()
    cur = db.execute("DELETE FROM solid_food_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/solid-food/<int:record_id>", methods=["GET"])
def get_solid_food_record(baby_id, record_id):
    """按 ID 获取单条辅食记录（编辑回显用）"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM solid_food_records WHERE id = ? AND baby_id = ?",
        (record_id, baby_id),
    ).fetchone()
    if row is None:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/solid-food/<int:record_id>", methods=["PUT"])
def update_solid_food_record(baby_id, record_id):
    """更新辅食记录"""
    data = json_body()
    if not data.get("food_name") or not data.get("first_try_date"):
        return jsonify({"success": False, "message": "请填写食物名称和首次尝试日期"}), 400

    values, err_resp = _validate_solid_food_payload(data)
    if err_resp:
        return err_resp

    db = get_db()
    cur = db.execute(
        """UPDATE solid_food_records
           SET food_name = ?, food_category = ?, first_try_date = ?,
               amount = ?, reaction = ?, reaction_detail = ?, is_favorite = ?, note = ?
           WHERE id = ? AND baby_id = ?""",
        tuple(values) + (record_id, baby_id),
    )
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    db.commit()
    return jsonify({"success": True, "message": "辅食记录已更新"})


@bp.route("/api/babies/<int:baby_id>/solid-food/stats", methods=["GET"])
def get_solid_food_stats(baby_id):
    """获取辅食统计"""
    db = get_db()
    total = db.execute(
        "SELECT COUNT(*) FROM solid_food_records WHERE baby_id = ?", (baby_id,)
    ).fetchone()[0]
    favorites = db.execute(
        "SELECT COUNT(*) FROM solid_food_records WHERE baby_id = ? AND is_favorite = 1", (baby_id,)
    ).fetchone()[0]
    reactions = db.execute(
        "SELECT COUNT(*) FROM solid_food_records WHERE baby_id = ? AND reaction != 'none'", (baby_id,)
    ).fetchone()[0]
    categories = db.execute(
        """SELECT food_category, COUNT(*) as count FROM solid_food_records
           WHERE baby_id = ? GROUP BY food_category""", (baby_id,)
    ).fetchall()

    return jsonify({"success": True, "data": {
        "total": total,
        "favorites": favorites,
        "reactions": reactions,
        "categories": {row["food_category"]: row["count"] for row in categories}
    }})


# ==================== API: 发育飞跃期 ====================

@bp.route("/api/leaps/<int:record_id>", methods=["DELETE"])
def delete_leap_record(record_id):
    """删除飞跃期记录（不存在的 id 返回 404）"""
    db = get_db()
    cur = db.execute("DELETE FROM leap_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/leaps", methods=["GET"])
def get_leap_records(baby_id):
    """获取飞跃期记录列表"""
    db = get_db()
    rows = db.execute(
        "SELECT * FROM leap_records WHERE baby_id = ? ORDER BY start_date DESC",
        (baby_id,)
    ).fetchall()
    return jsonify({"success": True, "data": rows_to_list(rows)})


@bp.route("/api/babies/<int:baby_id>/leaps", methods=["POST"])
def add_leap_record(baby_id):
    """添加飞跃期记录"""
    data = json_body()
    if not data.get("leap_number") or not data.get("start_date"):
        return jsonify({"success": False, "message": "请填写飞跃期数和开始日期"}), 400

    # 飞跃期数限定在 Wonder Weeks 的 1~10：早期不校验，填 99 也能入库，
    # 前端「第 N 次飞跃」和预测表就对不上了
    try:
        leap_f = float(data["leap_number"])
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "飞跃期数需要是数字"}), 400
    if not math.isfinite(leap_f) or leap_f != int(leap_f):
        return jsonify({"success": False, "message": "飞跃期数需要是数字"}), 400
    leap_number = int(leap_f)
    if not (LEAP_NUMBER_MIN <= leap_number <= LEAP_NUMBER_MAX):
        return jsonify({"success": False,
                        "message": "飞跃期数需在 %d~%d 之间" % (LEAP_NUMBER_MIN, LEAP_NUMBER_MAX)}), 400

    ok, start_date, err = validate_date(data.get("start_date"), "开始日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    end_date = None
    if data.get("end_date"):
        ok, end_date, err = validate_date(data.get("end_date"), "结束日期")
        if not ok:
            return jsonify({"success": False, "message": err}), 400
        if end_date < start_date:
            return jsonify({"success": False, "message": "结束日期不能早于开始日期"}), 400

    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, is_completed, err = as_flag(data.get("is_completed"), "完成标记")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    db = get_db()
    db.execute(
        """INSERT INTO leap_records (baby_id, leap_number, start_date, end_date, is_completed, note)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (baby_id, leap_number, start_date, end_date,
         is_completed, note or "")
    )
    db.commit()
    return jsonify({"success": True, "message": "记录已添加"})


@bp.route("/api/babies/<int:baby_id>/leaps/predict", methods=["GET"])
def predict_leaps(baby_id):
    """预测飞跃期时间（Wonder Weeks：以预产期为基准，未填则退回生日）"""
    db = get_db()
    baby = db.execute("SELECT birthday FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "未找到宝宝信息"})

    # 需要预产期时取完整行（仅在有 due_date 列时）
    baby_all = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    baby_d = row_to_dict(baby_all) if baby_all else {}
    schedule = growth_utils.build_leap_schedule(baby["birthday"], baby_d.get("due_date"))
    if schedule is None:
        return jsonify({"success": False, "message": "宝宝生日无效"})

    return jsonify({
        "success": True,
        "data": schedule,
        "base_on_due_date": bool(baby_d.get("due_date"))
    })


# ==================== API: 囟门记录 ====================

# 囟门闭合的正常月龄区间。前囟多数 12–18 月龄闭合（9–24 月龄都在变异范围内），
# 后囟 6–8 周（约 2 月龄）。这里只给「偏早/偏晚」提示位，不下诊断 ——
# 闭合本身要结合头围增速看，单看闭合时间既不能确诊也不能排除问题。
_FONTANELLE_RULES = {
    "anterior": (12, 18, "前囟"),
    "posterior": (2, 3, "后囟"),
}


def _age_months_on(birthday, on_date):
    """指定日期的**已满**月龄（日历月）。生日或日期不可解析时返回 None。"""
    return growth_utils.age_months_floor(birthday, on_date)


def _fontanelle_hint(part, status, age_months):
    """闭合偏早/偏晚提示。正常范围内返回 None。"""
    rule = _FONTANELLE_RULES.get(part)
    if not rule or age_months is None or not status:
        return None
    lo, hi, name = rule
    if status == "closed" and age_months < lo:
        return "%s在 %d 月龄前闭合，偏早，建议儿保时请医生确认" % (name, lo)
    if status != "closed" and age_months > hi:
        return "%s超过 %d 月龄仍未闭合，建议儿保时请医生评估" % (name, hi)
    return None


@bp.route("/api/babies/<int:baby_id>/fontanelle", methods=["POST"])
def add_fontanelle_record(baby_id):
    """添加囟门检查记录"""
    data = json_body()
    if not data.get("check_date"):
        return jsonify({"success": False, "message": "请填写检查日期"}), 400

    ok, check_date, err = validate_date(data.get("check_date"), "检查日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    ok, anterior_status, err = validate_enum(data.get("anterior_status"), VALID_FONTANELLE_STATUS, "前囟状态")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, posterior_status, err = validate_enum(data.get("posterior_status"), VALID_FONTANELLE_STATUS, "后囟状态")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    # 前囟大小（cm）：此前不校验，能存进 "很大" 或负数，
    # 前端画的闭合趋势图就直接被一个脏点带偏
    anterior_size = data.get("anterior_size")
    if anterior_size not in (None, ""):
        try:
            anterior_size = float(anterior_size)
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "前囟大小需要是数字（cm）"}), 400
        if not (0 <= anterior_size <= 10):
            return jsonify({"success": False, "message": "前囟大小应在 0~10cm 之间"}), 400
    else:
        anterior_size = None

    ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    db = get_db()
    db.execute(
        """INSERT INTO fontanelle_records (baby_id, check_date, anterior_size,
           anterior_status, posterior_status, note)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (baby_id, check_date, anterior_size,
         anterior_status or "open", posterior_status or "open", note or "")
    )
    db.commit()
    return jsonify({"success": True, "message": "囟门记录已添加"})


@bp.route("/api/fontanelle/<int:record_id>", methods=["DELETE"])
def delete_fontanelle_record(record_id):
    """删除囟门记录（不存在的 id 返回 404）"""
    db = get_db()
    cur = db.execute("DELETE FROM fontanelle_records WHERE id = ?", (record_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "记录不存在"}), 404
    return jsonify({"success": True, "message": "已删除"})


@bp.route("/api/babies/<int:baby_id>/fontanelle", methods=["GET"])
def get_fontanelle_records(baby_id):
    """获取囟门记录列表（附每条记录当时的月龄与闭合偏早/偏晚提示）"""
    db = get_db()
    rows = db.execute("SELECT * FROM fontanelle_records WHERE baby_id = ? ORDER BY check_date DESC", (baby_id,)).fetchall()
    data = rows_to_list(rows)
    birthday = None
    try:
        b = db.execute("SELECT birthday FROM babies WHERE id = ?", (baby_id,)).fetchone()
        birthday = row_to_dict(b).get("birthday") if b else None
    except Exception:
        # 生日缺失只是拿不到提示，不能把整个列表拖成 500
        birthday = None
    for r in data:
        am = _age_months_on(birthday, r.get("check_date"))
        r["age_months"] = am
        r["anterior_hint"] = _fontanelle_hint("anterior", r.get("anterior_status"), am)
        r["posterior_hint"] = _fontanelle_hint("posterior", r.get("posterior_status"), am)
    return jsonify({"success": True, "data": data})


# 成长对比照片/日记路由已迁移到 blueprints/photos.py


# ==================== 自定义倒计时（通用事件倒数） ====================

@bp.route("/api/babies/<int:baby_id>/countdowns", methods=["GET"])
def countdowns_list(baby_id):
    """倒计时清单：未来事件按日期升序，今天到期与已过期的排后面（前端区分渲染）。

    ⚠ 排序不能只写 target_date ASC —— 那样日期最小的「已过期」反而排最前面，
    跟本 docstring 的说法正好相反（前端把它们标成灰色 past，却顶在清单最上方，
    用户第一眼看到的是已经过去的事）。先按「是否到期」分组，再各自按日期升序。
    """
    try:
        db = get_db()
        today = datetime.date.today().strftime("%Y-%m-%d")
        rows = db.execute(
            """SELECT * FROM countdowns WHERE baby_id = ?
               ORDER BY CASE WHEN target_date >= ? THEN 0 ELSE 1 END,
                        target_date ASC, id ASC""",
            (baby_id, today),
        ).fetchall()
        return jsonify({"success": True, "data": rows_to_list(rows)})
    except Exception as e:
        logger.error("countdowns_list error: %s", e, exc_info=True)
        return jsonify({"success": False, "message": "数据加载失败"}), 500


@bp.route("/api/babies/<int:baby_id>/countdowns", methods=["POST"])
@require_not_integration
def countdowns_create(baby_id):
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400
    ok, raw_title, terr = as_text(data.get("title"), "事件名称", max_length=200)
    if not ok:
        return jsonify({"success": False, "message": terr}), 400
    title = raw_title.strip()
    if not title or len(title) > 40:
        return jsonify({"success": False, "message": "请填写 40 字以内的事件名称"}), 400
    target = data.get("target_date") or ""
    # validate_date 返回 (ok, 归一化值, 错误)——归一化回写，脏格式不落库
    ok_d, target_norm, derr = validate_date(target, "目标日期")
    if not ok_d:
        return jsonify({"success": False, "message": derr}), 400
    target = target_norm
    ok_n, raw_note, nerr = as_text(data.get("note"), "备注", max_length=200)
    if not ok_n:
        return jsonify({"success": False, "message": nerr}), 400
    note = raw_note.strip()[:200]

    db = get_db()
    if not db.execute("SELECT 1 FROM babies WHERE id = ?", (baby_id,)).fetchone():
        return jsonify({"success": False, "message": "宝宝不存在"}), 404
    cur = db.execute(
        """INSERT INTO countdowns (baby_id, title, target_date, note)
           VALUES (?, ?, ?, ?)""",
        (baby_id, title, target[:10], note),
    )
    db.commit()
    row = db.execute("SELECT * FROM countdowns WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({"success": True, "data": row_to_dict(row), "message": "倒计时已创建"}), 201


@bp.route("/api/babies/<int:baby_id>/countdowns/<int:item_id>", methods=["PUT"])
@require_not_integration
def countdowns_update(baby_id, item_id):
    data = json_body()
    if not isinstance(data, dict):
        return jsonify({"success": False, "message": "无效数据"}), 400
    db = get_db()
    existing = db.execute(
        "SELECT * FROM countdowns WHERE id = ? AND baby_id = ?", (item_id, baby_id)
    ).fetchone()
    if not existing:
        return jsonify({"success": False, "message": "倒计时不存在"}), 404

    ok_t, raw_title, terr = as_text(data.get("title"), "事件名称", max_length=200)
    if not ok_t:
        return jsonify({"success": False, "message": terr}), 400
    title = raw_title.strip() or existing["title"]
    if len(title) > 40:
        return jsonify({"success": False, "message": "事件名称 40 字以内"}), 400
    raw_target = data.get("target_date") or existing["target_date"]
    if not isinstance(raw_target, str):
        return jsonify({"success": False, "message": "目标日期格式应为 YYYY-MM-DD"}), 400
    target = raw_target[:10]
    # validate_date 返回 (ok, 归一化值, 错误)
    ok_d, target_norm, derr = validate_date(target, "目标日期")
    if not ok_d:
        return jsonify({"success": False, "message": derr}), 400
    target = target_norm
    note = (data.get("note") if data.get("note") is not None else existing["note"])
    ok_n, note, nerr = as_text(note, "备注", max_length=200)
    if not ok_n:
        return jsonify({"success": False, "message": nerr}), 400
    note = (note or "").strip()[:200]

    db.execute(
        """UPDATE countdowns SET title = ?, target_date = ?, note = ?,
           updated_at = datetime('now', 'localtime') WHERE id = ?""",
        (title, target, note, item_id),
    )
    db.commit()
    row = db.execute("SELECT * FROM countdowns WHERE id = ?", (item_id,)).fetchone()
    return jsonify({"success": True, "data": row_to_dict(row)})


@bp.route("/api/babies/<int:baby_id>/countdowns/<int:item_id>", methods=["DELETE"])
@require_not_integration
def countdowns_delete(baby_id, item_id):
    db = get_db()
    cur = db.execute(
        "DELETE FROM countdowns WHERE id = ? AND baby_id = ?", (item_id, baby_id)
    )
    db.commit()
    # 假成功守卫：rowcount=0 必须如实报 404，不许返回「已删除」
    if cur.rowcount == 0:
        return jsonify({"success": False, "message": "倒计时不存在"}), 404
    return jsonify({"success": True, "deleted": cur.rowcount})
