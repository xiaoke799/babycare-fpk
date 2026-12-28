#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
日常照护记录路由 Blueprint。

为什么单独一张表（而不是塞进 feeding_records）：
    feeding_records.amount 一列同时存「奶量 ml」和「辅食 g」，dashboard 的今日奶量
    用 SUM(amount)，把喝水/补剂塞进去会直接把奶量算错。照护事件自带量纲语义
    （洗澡=时长、喝水=ml、补剂=剂量+单位），单独入库，统计口径互不干扰。

覆盖类型：
    bath 洗澡 / massage 抚触按摩 / play 玩耍 / swim 游泳 / outdoor 户外 /
    water 喝水 / supplement 营养补剂 / other 其他事件
"""
import datetime
from flask import Blueprint, request, jsonify

from utils import get_db, json_body, normalize_author
from notifier.event_outbox import emit_record_event
from validators import (validate_enum, validate_date, validate_text_length, validate_datetime, validate_record_time,
                        validate_duration, validate_amount,
                        VALID_CARE_EVENT_TYPES, VALID_DOSE_UNITS, NOTE_MAX_LENGTH,
                        VALID_SUPPLEMENT_SUBSTANCES)

bp = Blueprint("care_events", __name__)

# 中文标签单一真值源：CSV 导出、时间线、前端都对着它（前端有一份同序清单，
# 由 verify_care_events.py 守住两边一致）。
CARE_EVENT_TYPE_LABEL = {
    "bath": "洗澡",
    "massage": "抚触按摩",
    "play": "玩耍",
    "swim": "游泳",
    "outdoor": "户外活动",
    "water": "喝水",
    "supplement": "营养补剂",
    "other": "其他事件",
    # 卫生：洗脸（洗澡/游泳已在上面）
    "wash_face": "洗脸",
    # 锻炼早教：照纸质记录本 5 组 16 项（打卡=记一条 care_event，写进时间线）
    "touch": "抚触", "feel_ball": "触感球", "passive_exercise": "被动操", "gas_exercise": "排气操",
    "roll_over": "翻身练习", "pull_sit": "拉坐练习", "vestibular": "前庭训练",
    "track_card": "追视卡", "grasp": "抓握练习", "foot_piano": "脚踏琴",
    "language_eye": "语言对视", "reading": "亲子阅读", "music_bell": "音乐铃",
    "peekaboo": "躲猫猫", "mirror": "照镜子", "head_butt": "顶头",
}

# 需要填「剂量 + 单位」的类型；其余类型填时长
DOSE_EVENT_TYPES = {"water", "supplement"}


def validate_care_fields(data, require_type=True):
    """校验并归一化照护事件字段，返回 (values, error_message)。

    🔴 纯函数，不碰 Flask response：HTTP 端点（POST/PUT）与 AI 工具（create_care_record）
    共用同一套校验。两边各抄一套必然走岔 —— AI 放过一个后端会拒的值，用户从对话框
    记下的就是一条脏记录，且只在报表/统计里才暴露。

    POST 与 PUT 也共用（各写一遍是改一处漏一处的重灾区）。
    values 是 dict，PUT 只更新传了的字段；出错时返回 (None, 中文原因)。
    """
    values = {}

    event_type = data.get("event_type")
    if event_type or require_type:
        ok, event_type, err = validate_enum(event_type, VALID_CARE_EVENT_TYPES, "照护类型")
        if not ok:
            return None, err
        if not event_type:
            return None, "请选择照护类型"
        values["event_type"] = event_type

    if "start_time" in data or require_type:
        ok, start_time, err = validate_record_time(data.get("start_time"), "时间")
        if not ok:
            return None, err
        if not start_time:
            return None, "请填写时间"
        values["start_time"] = start_time

    # 有效类型（改后的）：剂量/时长/补剂种类都按它判，别用 data 里的旧值
    eff_type = values.get("event_type") or data.get("event_type")

    if "duration_minutes" in data:
        ok, duration, err = validate_duration(data.get("duration_minutes"), "时长")
        if not ok:
            return None, err
        # 喝水/补剂记的是剂量不是时长：页面在这两个类型下连时长输入框都不显示，
        # 留着旧值只会在列表里冒出「喝水 · 20分钟 · 150ml」这种没人填过的时长。
        values["duration_minutes"] = 0 if eff_type in DOSE_EVENT_TYPES else (duration or 0)

    # 剂量只对喝水/补剂有意义：别的类型即使传了也归一化成空，
    # 不报错 —— 「把 bath 改成 water 再改回来」时残留的旧剂量不该把用户卡在 400 上。
    if "amount" in data:
        ok, amount, err = validate_amount(data.get("amount"), "剂量")
        if not ok:
            return None, err
        values["amount"] = amount if eff_type in DOSE_EVENT_TYPES else None

    if "unit" in data:
        ok, unit, err = validate_enum(data.get("unit"), VALID_DOSE_UNITS, "单位")
        if not ok:
            return None, err
        if eff_type == "water":
            unit = "ml"          # 喝水量只有毫升，别让「滴」混进水量统计
        if eff_type not in DOSE_EVENT_TYPES:
            unit = ""
        values["unit"] = unit or ""

    # 补剂填了剂量却没选单位（1 粒？1 滴？1ml？）—— 这种记录以后没法汇总，直接问清楚
    if eff_type == "supplement" and values.get("amount") and not values.get("unit"):
        return None, "请选择剂量单位"

    # 补剂种类：只对 supplement 有意义。别类型传了归一化成空
    # （与 amount/unit 同款：改类型时残留的旧值不该把用户卡在 400）。
    # 🔴 这里不能用 validate_enum：它会 str(value).lower()，把 AD/D3/DHA 变成
    # ad/d3/dha，与大写白名单对不上，合法值反被 400；而缩写大小写是语义的一部分
    # （导给医生看的 CSV 显示 d3 很怪）。故对白名单做精确匹配，保留原值入库。
    if "substance" in data:
        raw_substance = str(data.get("substance") or "").strip()
        if raw_substance and raw_substance not in VALID_SUPPLEMENT_SUBSTANCES:
            return None, "补剂种类无效，有效值：%s" % ", ".join(sorted(VALID_SUPPLEMENT_SUBSTANCES))
        values["substance"] = raw_substance if eff_type == "supplement" else ''

    if "note" in data:
        ok, note, err = validate_text_length(data.get("note"), NOTE_MAX_LENGTH, "备注")
        if not ok:
            return None, err
        values["note"] = note or ""

    return values, None


def _validate_care_payload(data, require_type=True):
    """HTTP 端点用的包装：把纯校验的错误原因包成 (jsonify, 400)。"""
    values, err = validate_care_fields(data, require_type)
    if err:
        return None, (jsonify({"success": False, "message": err}), 400)
    return values, None


@bp.route("/api/babies/<int:baby_id>/care-events", methods=["POST"])
def add_care_event(baby_id):
    """新增一条照护记录"""
    data = json_body()
    if not data.get("event_type") or not data.get("start_time"):
        return jsonify({"success": False, "message": "请填写时间和类型"}), 400

    values, err_resp = _validate_care_payload(data)
    if err_resp:
        return err_resp

    # 宝宝必须存在：否则 SQLite 外键开关没开的库上会写进孤儿记录，时间线查不到、
    # 用户以为「存上了」
    db = get_db()
    if not db.execute("SELECT 1 FROM babies WHERE id = ?", (baby_id,)).fetchone():
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    cols = ["baby_id"] + list(values.keys()) + ["author"]
    vals = [baby_id] + list(values.values()) + [normalize_author(data)]
    db.execute(
        f"INSERT INTO care_events ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        tuple(vals),
    )
    db.commit()
    row = db.execute("SELECT * FROM care_events WHERE id = last_insert_rowid()").fetchone()
    emit_record_event("care_events", row["id"])
    return jsonify({"success": True, "message": "记录已添加", "data": dict(row)})


@bp.route("/api/babies/<int:baby_id>/care-events", methods=["GET"])
def list_care_events(baby_id):
    """照护记录列表（可按类型 / 类型组 / 日期范围筛，默认最近 500 条）

    `types` 是逗号分隔的多类型筛选，为「早教 16 项」这种前端分组准备的。
    为什么不能让前端拉 500 条再自己筛：家长记的洗澡/喝水多起来以后，
    500 条窗口里可能一条早教都没有，早教 tab 会显示「暂无记录」——而记录
    明明在库里。分页（has_more / total）也会跟着算错。
    """
    db = get_db()
    event_type = (request.args.get("type") or "").strip()
    types_raw = (request.args.get("types") or "").strip()
    # 日期过滤必须过闸：date(?) 遇到非法字符串返回 NULL，比较结果恒为假 →
    # 200 + 空数组（看着像「一条都没记过」）。现在非法就 400 说清楚。
    ok, start, err = validate_date(request.args.get("start"), "开始日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400
    ok, end, err = validate_date(request.args.get("end"), "结束日期")
    if not ok:
        return jsonify({"success": False, "message": err}), 400

    where = ["baby_id = ?"]
    params = [baby_id]
    # type 与 types 同时传的话会 AND 成「既是 A 又在 B 列表里」，通常直接空列表。
    # 与其静默返回空（看着像「没记过」），不如说清楚调用写错了。
    if event_type and types_raw:
        return jsonify({"success": False, "message": "type 与 types 不能同时使用"}), 400
    if event_type:
        if event_type not in VALID_CARE_EVENT_TYPES:
            return jsonify({"success": False, "message": "照护类型无效"}), 400
        where.append("event_type = ?")
        params.append(event_type)
    if types_raw:
        # 逐个校验 + 去重（保序）。
        # 去重不是洁癖：`?types=bath,bath,…` 重复 4 万次时，校验全部合法，
        # 拼出来的 `IN (?,?,…)` 会撞 SQLite 的变量上限，接口直接 500
        # 「数据库操作失败」——一个纯参数就能打出的 500。去重后最多 25 个占位符
        # （白名单本身就 25 个），顺带让 SQL 短下来。
        types = []
        seen = set()
        for raw in types_raw.split(","):
            item = raw.strip()
            if not item:
                continue
            if item not in VALID_CARE_EVENT_TYPES:
                # 只报第一个非法值：把 4 万个待校验值原样回显没有意义，还会放大响应体
                return jsonify({
                    "success": False,
                    "message": "照护类型无效：%s" % item[:32],
                }), 400
            if item not in seen:
                seen.add(item)
                types.append(item)
        if not types:
            return jsonify({"success": False, "message": "照护类型无效"}), 400
        where.append("event_type IN (%s)" % ",".join("?" * len(types)))
        params.extend(types)
    if start:
        # 直接按时间列比较（走 (baby_id, start_time) 索引）：写入端统一
        # 'YYYY-MM-DD HH:MM:SS'，纯日期 start 在字符串序上 ≤ 当天任意时刻
        where.append("start_time >= ?")
        params.append(start)
    if end:
        # 次日零点上界：兼容历史带 T 的时间，且仍能走 (baby_id, start_time) 索引
        where.append("start_time < ?")
        params.append((datetime.date.fromisoformat(end) + datetime.timedelta(days=1)).isoformat())

    cond = " AND ".join(where)
    total = db.execute(f"SELECT COUNT(*) FROM care_events WHERE {cond}", params).fetchone()[0]
    limit = max(1, min(request.args.get("limit", type=int) or 500, 2000))
    # 同 diaper：超大 offset 绑定 SQLite 会 500，封顶
    offset = min(max(request.args.get("offset", type=int) or 0, 0), 1_000_000)
    rows = db.execute(
        f"SELECT * FROM care_events WHERE {cond} ORDER BY start_time DESC, id DESC LIMIT ? OFFSET ?",
        params + [limit, offset],
    ).fetchall()
    return jsonify({
        "success": True,
        "data": [dict(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(rows) < total,
    })


@bp.route("/api/babies/<int:baby_id>/care-events/<int:record_id>", methods=["PUT"])
def update_care_event(baby_id, record_id):
    """修改照护记录（只更新传了的字段）"""
    db = get_db()
    row = db.execute(
        "SELECT * FROM care_events WHERE id = ? AND baby_id = ?", (record_id, baby_id)
    ).fetchone()
    if not row:
        return jsonify({"success": False, "message": "记录不存在"}), 404

    data = json_body()
    # 类型以「改后」为准：把 bath 改成 water 时，amount 校验要按 water 判
    merged = dict(row)
    merged.update(data)
    values, err_resp = _validate_care_payload(merged, require_type=True)
    if err_resp:
        return err_resp

    # 时间/类型必填（合并后一定有值）；其余字段只有传了才更新。
    # 🔴 例外：只要传了 event_type（类型可能变了），剂量三件套 + 时长就必须按新类型
    # 整体重写。只写「data 里出现过的字段」会把旧值留在库里 —— water→bath 后
    # amount=150/unit=ml 还挂着，列表显示「洗澡 · 150ml」；supplement→massage 后
    # substance=AD 还在，显示「抚触 · AD」。这类残留只有界面看得见，统计里查不出来。
    normalized = ("duration_minutes", "amount", "unit", "substance")
    type_changed = "event_type" in data
    write_keys = {"event_type", "start_time", "note"}
    write_keys |= {k for k in normalized if k in data}
    if type_changed:
        write_keys |= set(normalized)
    updates = {
        k: values.get(k)
        for k in ("event_type", "start_time", "duration_minutes", "amount", "unit", "substance", "note")
        if k in write_keys
    }
    if "author" in data:
        updates["author"] = normalize_author(data)
    if updates:
        sets = ", ".join(f"{k} = ?" for k in updates)
        db.execute(f"UPDATE care_events SET {sets} WHERE id = ? AND baby_id = ?",
                   list(updates.values()) + [record_id, baby_id])
        db.commit()
    row = db.execute("SELECT * FROM care_events WHERE id = ?", (record_id,)).fetchone()
    return jsonify({"success": True, "message": "已更新", "data": dict(row)})


@bp.route("/api/care-events/<int:record_id>", methods=["DELETE"])
def delete_care_event(record_id):
    """删除照护记录"""
    db = get_db()
    cur = db.execute("DELETE FROM care_events WHERE id = ?", (record_id,))
    if cur.rowcount == 0:
        db.rollback()
        return jsonify({"success": False, "message": "记录不存在"}), 404
    db.commit()
    return jsonify({"success": True, "message": "已删除"})
