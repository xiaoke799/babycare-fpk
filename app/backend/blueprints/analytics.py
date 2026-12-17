#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
数据分析路由 Blueprint。
提供仪表盘、时间线、WHO 百分位、睡眠分析、喂奶间隔分析等功能。
"""

import datetime
import math
import sqlite3
import statistics
from flask import Blueprint, request, jsonify

from utils import get_db, row_to_dict, rows_to_list, _get_int_arg
from logger import get_logger
from validators import MILK_FEEDING_TYPES, VALID_EARLY_LEARN_TYPES, validate_date
import growth_utils
import vaccine_utils
from sleep_utils import (
    SLEEP_DAY_EXPR,
    galland_band,
    sleep_judge_band,
    evaluate_bisq,
    night_wakes_from_sessions,
    night_wakeful_gaps,
)
# 睡眠达标判定复用 ai_engine 的一套口径（SLEEP_GUIDELINES + ±2 小时容差），
# 不在这里另立第二份参考值 —— 否则「睡眠分析」和「AI 睡眠洞察」会给出互相打架的结论。
from ai_engine import (SLEEP_GUIDELINES, FEEDING_GUIDELINES, TODDLER_MILK_ML,
                       NEWBORN_DAILY_ML, milk_band, get_age_months, newborn_daily_ml)

bp = Blueprint("analytics", __name__)
logger = get_logger("analytics")

# 睡眠质量分数 → 中文标签。与上面 SQL 里的 CASE 映射一一对应（好=3 一般=2 差=1），
# 改一处必须改另一处。分数是 AVG 出来的，可能是小数，用 round 归到最近档。
SLEEP_QUALITY_LABELS = {3: "好", 2: "一般", 1: "差"}


# ==================== 奶量目标估算（今日目标 vs 实际达成） ====================
# 按日龄分段 × 最新体重估算每日总奶量。系数取自国内通行喂养指导的常用区间
# （只做提示不判读——跟「本月要点」同一立场：给参考值，不给诊断结论）。
# 达成率口径：当天有 amount 的喂养记录之和（母乳亲喂常不记量，detail 里注明）。
_MILK_STAGE_COEFFS = [
    # (日龄上限, ml/kg 系数或 None=固定值, 固定 ml, 说明)
    (0, None, 60, "出生首日"),
    (1, 60, None, "日龄 1 天"),
    (3, 80, None, "日龄 2-3 天"),
    (7, 100, None, "日龄 4-7 天"),
    (14, 120, None, "日龄 8-14 天"),
    (28, 135, None, "日龄 15-28 天"),
    (90, 150, None, "1-3 月龄"),
    (180, 150, None, "4-6 月龄（900ml 封顶）"),
]

_MILK_CAP_4_6 = 900


# 新生儿每日总奶量锚点（出生天数 → ml/日）已上移到 ai_engine.NEWBORN_DAILY_ML /
# ai_engine.newborn_daily_ml()：首页奶量卡与对话回答（_answer_feeding / analyze_feeding）
# 必须是同一份数值 —— 第四十八轮之前两处各存一份（本文件插值 60/240/420/600/700/800，
# AI 侧固定 60×8=480），同一个 20 天宝宝首页说 770ml、AI 说 480ml。
# 这里保留旧变量名作只读别名，表本身只有 ai_engine 一份。
_NEONATAL_DAILY_ML = NEWBORN_DAILY_ML


def _estimate_milk_target(baby, latest_growth):
    """
    估算每日奶量目标。
    返回 dict：target_ml / method(custom/auto/no-weight) / detail
    优先级：宝宝级自定义目标（医生给定制方案时手填）> 日龄×体重自动估算。
    没有体重也能按纯月龄给粗略档（6-12 月、1 岁+ 与体重无关）。
    """
    # 自定义目标优先：早产追重、医嘱加奶这类场景，自动公式必然算错
    custom = baby.get("custom_milk_target") if baby else None
    try:
        custom = float(custom) if custom not in (None, "", 0) else None
    except (ValueError, TypeError):
        custom = None
    if custom and 30 <= custom <= 3000:
        return {
            "target_ml": round(custom),
            "method": "custom",
            "detail": "自定义目标（在首页奶量卡修改）",
        }

    birthday = (baby.get("birthday") or "")[:10]
    if not birthday:
        return None
    try:
        birth = datetime.datetime.strptime(birthday, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
    age_days = (datetime.date.today() - birth).days
    if age_days < 0:
        return None
    age_months = get_age_months(birthday)      # 日历月口径，与疫苗/辅食档位同源
    age_m = round(age_days / 30.4375, 1)       # 仅用于文案展示
    weight = (latest_growth.get("weight") if latest_growth else None) or None

    # 6 月龄以上：奶量随辅食占比递减，与体重脱钩。
    # 直接取 AI 侧同一份月龄档（每次量×次数），不再自造 "800 − 30×(月龄−6)" 的
    # 线性公式 —— 那条与月龄档最多差 20ml，两处数字不同会让家长在首页奶量卡
    # 和 AI 回答里看到两个目标，反而不知道该按哪个喂。
    # ⚠ 档位必须用**满月龄**（日历月），不能用 int(天/30.44)：2 月出生的宝宝
    # 满 6 月龄是第 181 天，181/30.44=5.94 → 取到 5 月龄档（900ml），比实际多 100ml。
    # ⚠ 门槛 12 = 满 1 周岁，与 ai_engine.analyze_feeding 的 is_toddler、_answer_feeding
    # 同一道门槛。三处曾分别为 12 / 13 / 12：刚过生日的宝宝首页奶量卡写 500ml，
    # AI 回答却说 600ml（12 月龄档 200×3）。指南的「7–12 月龄」到满 12 个月为止。
    if age_months >= 12:
        # 按月龄取档（12~24 / 25~71 / ≥72），与 ai_engine.analyze_feeding、_answer_feeding
        # 同一个 milk_band()。第三十九轮之前这里对 12 月龄以上一律 500ml 且写「辅食为主」：
        # 4 岁孩子的首页奶量目标仍是「辅食为主 500ml」，6 岁孩子也照样按 500 算进度。
        band = milk_band(age_months)
        target, detail = band['target'], (
            f"{band['label']}：奶量{band['ref_text']}/天（月龄 {age_m:g}）")
    elif age_months >= 6:
        per_feed, times, _note = FEEDING_GUIDELINES[min(age_months, 12)]
        target = per_feed * times
        detail = f"{age_months} 月龄：辅食渐入，奶量约 {target}ml/天"
    else:
        if not weight or weight <= 0:
            # 没体重时的兜底：**不另造一张口径**，直接复用 AI 侧同一份月龄档
            # （每次量 × 每日次数），首页奶量卡与 AI 回答才不会互相打脸。
            # 新生儿（≤28 天）例外，按天给：第 1 天总奶量也就 60ml（胃容量 5–7ml），
            # 拿"满月 480ml/日"套第 3 天会高 7 倍。
            if age_days <= 28:
                fallback = newborn_daily_ml(age_days)
                detail = f"{_stage_label(age_days, birthday)}（未录入体重，按出生天数参考）"
            else:
                per_feed, times, _note = FEEDING_GUIDELINES[min(age_months, 12)]
                fallback = per_feed * times
                detail = f"{age_months} 月龄（未录入体重，按月龄中位参考值）"
            return {
                "target_ml": round(fallback),
                "method": "no-weight",
                "detail": detail,
            }
        for max_day, coeff, fixed, label in _MILK_STAGE_COEFFS:
            if age_days <= max_day:
                if fixed is not None:
                    target, detail = fixed, f"{label}：固定 {fixed}ml/天"
                else:
                    target = weight * coeff
                    detail = f"{label}：{weight:g}kg × {coeff}ml/kg"
                break
        else:
            target = min(weight * 150, _MILK_CAP_4_6)
            detail = f"4-6 月龄：{weight:g}kg × 150ml/kg（900ml 封顶）"
        if age_days > 150:
            target = min(target, _MILK_CAP_4_6)
    return {"target_ml": round(target), "method": "auto", "detail": detail}


def _stage_label(age_days, birthday=None):
    """文案用的阶段名。

    ⚠ 不能用 age_days // 30 反推月龄：天数 / 30 与「满几个月」不是一回事
    （2 月出生满 6 月龄是第 181 天，181/30 = 6.03 → 6 ✓；但满 3 月龄只有 89 天 → 2 ✗）。
    有生日就按日历月算（与疫苗/辅食/奶量档位同源），没有才退回平均月长四舍五入。
    """
    if age_days <= 7:
        return "新生儿期"
    if age_days <= 28:
        return "月内宝宝"
    months = None
    if birthday:
        try:
            months = growth_utils.age_months_floor(birthday)
        except Exception:
            months = None
    if months is None:
        months = int(round(age_days / 30.4375))
    return f"{int(months)} 月龄"


def _milk_target_payload(db, baby, latest_growth, feeding):
    """组装首页「今日奶量目标」卡的数据。估算不可用时返回 None，前端留白不硬编。"""
    try:
        estimate = _estimate_milk_target(row_to_dict(baby) if baby else None,
                                         row_to_dict(latest_growth) if latest_growth else None)
        if not estimate:
            return None
        today_amount = round((feeding["total"] if feeding else 0) or 0)
        target = estimate["target_ml"]
        percent = round(today_amount / target * 100) if target > 0 else 0
        return {
            "target_ml": target,
            "method": estimate["method"],
            "detail": estimate["detail"],
            "today_amount": today_amount,
            "today_count": feeding["count"] if feeding else 0,
            "percent": percent,
            "note": "按有奶量记录的喂养统计；母乳亲喂未记量不计入",
        }
    except Exception as e:
        logger.error("milk_target error: %s", e, exc_info=True)
        return None



def _parse_datetime(value):
    """统一解析日期时间字符串，失败返回 None（P1-6: 避免裸露 strptime）"""
    if not value:
        return None
    try:
        return datetime.datetime.strptime(str(value).strip(), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None


def _calc_feeding_interval(db, baby_id):
    """计算喂奶间隔（供仪表盘调用）。

    ⚠ 只统计奶类记录（MILK_TYPES_SQL），不把辅食算进「喂奶间隔」。
    辅食 amount 单位是克，且与奶在时间上交替出现：8 月龄「07:00 奶 / 08:00 辅食 /
    11:00 奶 / 12:00 辅食 / 15:00 奶」若一起算，差值变成 60/180/60/180 分钟，
    均价 2 小时 → 卡片写「平均每 2 小时喂奶一次」，下次喂奶被预测在刚吃完辅食
    2 小时后，而真实奶间隔是 4 小时（间隔越短越容易诱导过度喂养）。
    「上次喂奶」也必须是奶，否则 last_amount 会把 100g 米糊当 100ml 显示。
    """
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    # 同上：直接比 start_time，让 (baby_id, start_time) 索引可用
    feedings = db.execute(
        f"""SELECT start_time, feeding_type, amount FROM feeding_records
           WHERE baby_id = ? AND start_time >= ?
             AND feeding_type IN {MILK_TYPES_SQL}
           ORDER BY start_time DESC LIMIT 50""",
        (baby_id, week_ago),
    ).fetchall()

    if not feedings or len(feedings) < 2:
        # 字段形状必须与正常分支一致：缺 key 时前端渲染成 undefined
        return {"avg_interval_minutes": 0, "median_interval_minutes": 0,
                "interval_samples": 0, "avg_interval_text": "",
                "next_feeding": None, "next_feeding_minutes": None,
                "last_feeding": None, "last_feeding_type": None,
                "last_amount": None, "pattern": "数据不足"}

    intervals = []
    for i in range(len(feedings) - 1):
        t1 = _parse_datetime(feedings[i]["start_time"])
        t2 = _parse_datetime(feedings[i + 1]["start_time"])
        if t1 is None or t2 is None:
            continue
        diff = abs((t1 - t2).total_seconds() / 60)
        # 下限必须设：同一顿记录被拆成两条（记一次奶、再补一条"加了 30ml"）时
        # diff 会是 0~2 分钟，这类"间隔"会把平均值硬拽到一小时以内，
        # 于是"下次喂奶"被预测在刚喂完 40 分钟后 —— 家长照着喂就是过度喂养。
        # 上限 600 分钟挡隔夜/跨天录入。
        if 10 <= diff < 600:
            intervals.append(diff)

    avg_interval = sum(intervals) / len(intervals) if intervals else 180
    # 中位数同时给出：新生儿"集群喂养"（傍晚连喂 3~4 顿 + 夜里睡 5 小时）时
    # 均值会被那一次长间隔拉高，中位数才是家长实际感受到的节奏。
    median_interval = statistics.median(intervals) if intervals else 180
    last = feedings[0]
    last_time = _parse_datetime(last["start_time"])
    if last_time is None:
        last_time = datetime.datetime.now()
    next_time = last_time + datetime.timedelta(minutes=avg_interval)
    now = datetime.datetime.now()
    minutes_until_next = (next_time - now).total_seconds() / 60

    return {
        "avg_interval_minutes": round(avg_interval),
        "median_interval_minutes": round(median_interval),
        "interval_samples": len(intervals),
        "avg_interval_text": f"{int(avg_interval // 60)}小时{int(avg_interval % 60)}分钟",
        "next_feeding": next_time.strftime("%H:%M"),
        "next_feeding_minutes": round(minutes_until_next),
        "last_feeding": last_time.strftime("%m/%d %H:%M"),
        "last_feeding_type": last["feeding_type"],
        "last_amount": last["amount"],
        "pattern": f"平均每{int(avg_interval // 60)}小时{int(avg_interval % 60)}分钟喂奶一次",
    }


def _calc_diaper_interval(db, baby_id):
    """计算换尿布间隔（供仪表盘调用）"""
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    # 用 change_time >= ? 而不是 date(change_time) >= ?：库里时间已统一成
    # 'YYYY-MM-DD HH:MM:SS'，两种写法选中的行完全相同，但前者能吃
    # (baby_id, change_time) 索引，后者只能全表扫（实测 25k 行 74ms/次，首页每次都跑）。
    records = db.execute(
        """SELECT change_time FROM diaper_records
           WHERE baby_id = ? AND change_time >= ?
           ORDER BY change_time ASC""",
        (baby_id, week_ago),
    ).fetchall()

    if len(records) < 2:
        return None

    # 🔴 这里以前直接 datetime.fromisoformat()：库里只要有一条脏时间
    #（老版本写进去的 '2026/09/16'、空串），整个仪表盘就 500「数据加载失败」——
    # 一条尿布记录能把首页打挂。改成逐条解析、跳过解不了的。
    times = []
    for r in records:
        t = _parse_datetime(r["change_time"])
        if t is not None:
            times.append(t)

    intervals = []
    for i in range(1, len(times)):
        interval_minutes = (times[i] - times[i - 1]).total_seconds() / 60
        # 下限 10 分钟：连点两次「已换」或补录会造出 0~3 分钟的"间隔"，
        # 平均值被拉到十几分钟后，"下次提醒"就变成一个没有意义的时刻。
        if 10 <= interval_minutes < 240:
            intervals.append(interval_minutes)

    if not intervals:
        return None

    avg_interval = sum(intervals) / len(intervals)
    median_interval = statistics.median(intervals)
    last_time = times[-1]
    predicted_next = last_time + datetime.timedelta(minutes=avg_interval)

    today_start = datetime.date.today().strftime("%Y-%m-%d")
    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    today_count = db.execute(
        "SELECT COUNT(*) FROM diaper_records "
        "WHERE baby_id = ? AND change_time >= ? AND change_time < ?",
        (baby_id, today_start, tomorrow),
    ).fetchone()[0]

    return {
        "avg_interval_minutes": round(avg_interval, 1),
        "median_interval_minutes": round(median_interval, 1),
        "interval_samples": len(intervals),
        "total_records": len(records),
        "today_count": today_count,
        "predicted_next": predicted_next.strftime("%H:%M"),
        "predicted_in_minutes": round((predicted_next - datetime.datetime.now()).total_seconds() / 60),
    }


def _get_dashboard_ai_insights(db, baby_id):
    """获取仪表盘AI洞察（最多3条）"""
    try:
        from blueprints.ai import _ensure_llm_applied
        _ensure_llm_applied()
        from ai_engine import generate_full_report

        result = generate_full_report(db, baby_id)
        if not result.get("success"):
            return []
        insights = result.get("insights", [])
        priority_order = {"warning": 0, "success": 1, "info": 2}
        sorted_insights = sorted(insights, key=lambda x: priority_order.get(x.get("type", "info"), 2))
        return sorted_insights[:3]
    except Exception:
        return []


def _format_age(birthday_str):
    """根据生日返回中文年龄字符串（如 8个月 / 2岁3个月）

    ⚠ 原来自己按「日」比较（today.day < birth.day 就减一个月），月末出生的宝宝
    在月末这几天会少显示一个月：1/31 出生、2/28 已经满 1 个月，却显示「0个月」。
    现在统一走 growth_utils.age_months_floor（日历月锚点口径）。
    """
    if not birthday_str:
        return ""
    try:
        birth = datetime.datetime.strptime(str(birthday_str).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return ""
    today = datetime.date.today()
    if today < birth:
        return "未出生"
    total = growth_utils.age_months_floor(birth, today)
    if total is None:
        return ""
    years, months = total // 12, total % 12
    if years <= 0:
        return f"{months}个月"
    return f"{years}岁{months}个月"


# 性别标签：库里真实存的是 boy / girl / other（前端新增宝宝下拉、babies.py INSERT
# 用的都是这三个值），其余写法是历史数据兼容——键必须包含 boy/girl/other，
# 否则首页档案卡会直接显示英文 "boy" / "girl" / "other"。
GENDER_LABEL = {
    "boy": "男宝",
    "girl": "女宝",
    "other": "其他",
    "male": "男宝",
    "female": "女宝",
    "男": "男宝",
    "女": "女宝",
}
FEEDING_TYPE_LABEL = {
    "breast": "母乳", "bottle": "奶瓶", "bottle_breast": "瓶喂母乳",
    "mixed": "混合", "solid": "辅食",
}
# 🔴 「奶量」只统计按毫升记录的类型。solid 是克，混进 SUM(amount) 会把奶量算虚高
#    （曾让首页「今日奶量目标」进度虚高）。白名单从 validators.MILK_FEEDING_TYPES 派生，
#    别在这里另抄一份 —— 两处清单走岔就是下一步静默出错。
MILK_TYPES_SQL = "(" + ",".join("'%s'" % t for t in sorted(MILK_FEEDING_TYPES)) + ")"
# 早教 16 项类型集合（周报按「本周完成了几项」做 distinct 统计）。从 validators 派生，
# 与打卡白名单同源，别在这里另抄一份。
EARLY_TYPES_SQL = "(" + ",".join("'%s'" % t for t in sorted(VALID_EARLY_LEARN_TYPES)) + ")"
DIAPER_TYPE_LABEL = {"wet": "尿湿", "dirty": "大便", "both": "大小便", "dry": "干爽"}
DIAPER_COLOR_LABEL = {"black": "黑色", "brown": "棕色", "green": "绿色", "yellow": "黄色", "other": "其他"}
SIDE_LABEL = {"left": "左侧", "right": "右侧", "both": "双侧"}


def _format_baby_profile(baby_row, latest_growth_row):
    """格式化宝宝档案卡（供首页显示）

    注意：本项目的连接都设了 row_factory = sqlite3.Row（utils.get_db），
    Row 对象**没有 .get()**。直接对 Row 调 .get() 会抛 AttributeError，
    被 get_dashboard() 的 except 吞掉后整个首页接口返回 500，
    前端 loadDashboard 里 `if (!res.success) return` 直接退出 →
    首页永远停在占位（宝宝 / -- · -- · -- / 0 / 0m / 暂无记录）。
    所以这里必须先 dict(row) 再取字段。
    """
    if not baby_row:
        return None
    baby_row = dict(baby_row)
    if latest_growth_row is not None:
        latest_growth_row = dict(latest_growth_row)
    return {
        "id": baby_row["id"],
        "name": baby_row.get("name") or "宝宝",
        "age": _format_age(baby_row.get("birthday")),
        "gender": GENDER_LABEL.get(baby_row.get("gender"), baby_row.get("gender") or ""),
        "weight": latest_growth_row.get("weight") if latest_growth_row else None,
        "birthday": baby_row.get("birthday"),
    }


def _format_duration(minutes):
    """将分钟格式化为 xhym"""
    if minutes is None or minutes <= 0:
        return ""
    h, m = divmod(int(minutes), 60)
    if h > 0 and m > 0:
        return f"{h}h{m}m"
    if h > 0:
        return f"{h}h"
    return f"{m}m"


def _parse_time_str(value):
    """解析 yyyy-mm-dd HH:MM:SS / ISO / yyyy-mm-dd，失败返回 None"""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


def _get_recent_records(db, baby_id, limit=6):
    """获取最近跨类型记录，供首页最近记录列表"""
    records = []

    feedings = db.execute(
        """SELECT id, start_time, feeding_type, amount, side, note
           FROM feeding_records WHERE baby_id = ? ORDER BY start_time DESC LIMIT ?""",
        (baby_id, limit),
    ).fetchall()
    for r in feedings:
        t = _parse_time_str(r["start_time"])
        parts = [FEEDING_TYPE_LABEL.get(r["feeding_type"], r["feeding_type"])]
        if r["amount"]:
            parts.append(f"{int(r['amount'])}ml" if r["feeding_type"] != "solid" else f"{int(r['amount'])}g")
        if r["side"] and r["feeding_type"] == "breast":
            parts.append(SIDE_LABEL.get(r["side"], r["side"]))
        records.append({
            "type": "feeding",
            "type_label": "喂奶",
            "time": t.strftime("%H:%M") if t else "",
            "sort_time": t or datetime.datetime.min,
            "title": "喂奶",
            "summary": " · ".join(parts) if len(parts) > 1 else (parts[0] if parts else "记录"),
            "id": r["id"],
        })

    sleeps = db.execute(
        """SELECT id, start_time, duration_minutes, is_nap, note
           FROM sleep_records WHERE baby_id = ? ORDER BY start_time DESC LIMIT ?""",
        (baby_id, limit),
    ).fetchall()
    for r in sleeps:
        t = _parse_time_str(r["start_time"])
        summary_parts = []
        dur = _format_duration(r["duration_minutes"])
        if dur:
            summary_parts.append(dur)
        if r["is_nap"] == 1:
            summary_parts.append("小憩")
        elif r["is_nap"] == 0:
            summary_parts.append("夜间睡眠")
        records.append({
            "type": "sleep",
            "type_label": "睡眠",
            "time": t.strftime("%H:%M") if t else "",
            "sort_time": t or datetime.datetime.min,
            "title": "睡眠",
            "summary": " · ".join(summary_parts) if summary_parts else "记录",
            "id": r["id"],
        })

    diapers = db.execute(
        """SELECT id, change_time, diaper_type, color, note
           FROM diaper_records WHERE baby_id = ? ORDER BY change_time DESC LIMIT ?""",
        (baby_id, limit),
    ).fetchall()
    for r in diapers:
        t = _parse_time_str(r["change_time"])
        summary = DIAPER_TYPE_LABEL.get(r["diaper_type"], r["diaper_type"] or "更换尿布")
        if r["color"]:
            summary += f" · {DIAPER_COLOR_LABEL.get(r['color'], r['color'])}"
        records.append({
            "type": "diaper",
            "type_label": "尿布",
            "time": t.strftime("%H:%M") if t else "",
            "sort_time": t or datetime.datetime.min,
            "title": "尿布",
            "summary": summary,
            "id": r["id"],
        })

    growths = db.execute(
        """SELECT id, record_date, weight, height, head_circumference
           FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT ?""",
        (baby_id, limit),
    ).fetchall()
    for r in growths:
        t = _parse_time_str(r["record_date"])
        parts = []
        if r["weight"]:
            parts.append(f"{r['weight']}kg")
        if r["height"]:
            parts.append(f"{r['height']}cm")
        records.append({
            "type": "growth",
            "type_label": "成长",
            "time": t.strftime("%m-%d") if t else "",
            "sort_time": t or datetime.datetime.min,
            "title": "成长",
            "summary": " · ".join(parts) if parts else "记录",
            "id": r["id"],
        })

    records.sort(key=lambda x: x["sort_time"], reverse=True)
    # 去掉 sort_time 后再返回，保持前端字段干净
    return [{k: v for k, v in rec.items() if k != "sort_time"} for rec in records[:limit]]


def _get_who_percentile(sex, age_in_days, weight=None, height=None, bmi=None, head_circumference=None):
    """计算 WHO 百分位（growth_utils 插值 + z 空间百分位）。"""
    db = get_db()
    result = {}

    table_map = {
        "weight": "who_weight_percentiles",
        "height": "who_height_percentiles",
        "bmi": "who_bmi_percentiles",
        "head_circumference": "who_head_percentiles",
    }
    field_map = {"weight": weight, "height": height, "bmi": bmi, "head_circumference": head_circumference}

    # 性别统一口径（'other'/未填按女童曲线，但不再静默：见 growth_utils.resolve_who_sex）
    sex, _unknown = growth_utils.resolve_who_sex(sex)

    for metric, value in field_map.items():
        if value is None:
            continue
        rows = db.execute(
            f"SELECT age_in_days, p3, p15, p50, p85, p97 FROM {table_map[metric]} WHERE sex = ? ORDER BY age_in_days",
            (sex,),
        ).fetchall()
        # clamp=False：超过 WHO 表覆盖范围（约 5 岁）时不给结论，不用端点顶替
        ref = growth_utils.interpolate_reference(rows, age_in_days, clamp=False)
        if ref:
            result[metric] = {
                "value": value,
                "percentile": growth_utils.percentile_from_ref(value, ref),
                "classification": growth_utils.classify_percentile(value, ref),
                "z_score": growth_utils.z_score_approx(value, ref),
                "reference": ref,
            }
    return result


def _generate_pattern_note(peak_hours, avg_interval, avg_duration):
    """生成睡眠模式解读"""
    notes = []
    if peak_hours:
        hours_str = "、".join([f"{h[0]}点" for h in peak_hours[:2]])
        notes.append(f"宝宝通常在{hours_str}入睡")
    if avg_interval:
        if avg_interval < 2:
            notes.append("睡眠间隔较短，可能需要增加活动量")
        elif avg_interval > 4:
            notes.append("睡眠间隔较长，宝宝精力充沛")
    if avg_duration:
        if avg_duration < 30:
            notes.append("单次睡眠较短，建议培养自主入睡")
        elif avg_duration > 120:
            notes.append("单次睡眠充足，睡眠质量良好")
    return "；".join(notes) if notes else "继续记录更多数据以获得更准确的分析"


# ==================== 路由 ====================


@bp.route("/api/babies/<int:baby_id>/today-summary", methods=["GET"])
def today_summary(baby_id):
    """今日汇总：喂奶次数/奶量、尿布、睡眠分钟、最近身高体重。"""
    today = datetime.date.today().isoformat()
    db = get_db()
    if not db.execute("SELECT id FROM babies WHERE id = ?", (baby_id,)).fetchone():
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    def _one(sql, args=()):
        row = db.execute(sql, args).fetchone()
        return row[0] if row and row[0] is not None else 0

    growth = db.execute(
        "SELECT height, weight, bmi, head_circumference, record_date FROM growth_records "
        "WHERE baby_id=? ORDER BY record_date DESC, id DESC LIMIT 1",
        (baby_id,),
    ).fetchone()
    return jsonify({
        "success": True,
        "data": {
            "baby_id": baby_id,
            "date": today,
            "feeding_count": _one(
                "SELECT COUNT(*) FROM feeding_records WHERE baby_id=? AND substr(start_time,1,10)=?",
                (baby_id, today)),
            "feeding_ml": _one(
                f"SELECT COALESCE(SUM(amount),0) FROM feeding_records"
                f" WHERE baby_id=? AND substr(start_time,1,10)=? AND feeding_type IN {MILK_TYPES_SQL}",
                (baby_id, today)),
            "diaper_count": _one(
                "SELECT COUNT(*) FROM diaper_records WHERE baby_id=? AND substr(change_time,1,10)=?",
                (baby_id, today)),
            "sleep_minutes": _one(
                f"SELECT COALESCE(SUM(duration_minutes),0) FROM sleep_records"
                f" WHERE baby_id=? AND {SLEEP_DAY_EXPR}=?",
                (baby_id, today)),
            "latest_growth": dict(growth) if growth else None,
        },
    })


@bp.route("/api/babies/<int:baby_id>/dashboard", methods=["GET"])
def get_dashboard(baby_id):
    """获取仪表盘统计数据（合并版：包含今日统计、间隔分析、AI洞察）"""
    db = get_db()
    today = datetime.date.today().strftime("%Y-%m-%d")
    # 今日统计一律用 [今天 00:00, 明天 00:00) 半开区间，不写 date(col) = ?：
    # 库内时间格式已统一，两者结果相同，但前者能走 (baby_id, 时间列) 索引 ——
    # 首页是打开应用必打的一次请求，全表扫三张表最不划算。
    tomorrow = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")

    try:
        baby = db.execute(
            "SELECT * FROM babies WHERE id = ?", (baby_id,)
        ).fetchone()

        feeding = db.execute(
            f"""SELECT COUNT(*) as count, COALESCE(SUM(amount), 0) as total
               FROM feeding_records WHERE baby_id = ? AND start_time >= ? AND start_time < ?
                 AND feeding_type IN {MILK_TYPES_SQL}""",
            (baby_id, today, tomorrow),
        ).fetchone()

        sleep = db.execute(
            f"""SELECT COALESCE(SUM(duration_minutes), 0) as total_minutes
               FROM sleep_records WHERE baby_id = ?
                 AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?""",
            (baby_id, today, tomorrow),
        ).fetchone()

        diaper = db.execute(
            "SELECT COUNT(*) as count FROM diaper_records "
            "WHERE baby_id = ? AND change_time >= ? AND change_time < ?",
            (baby_id, today, tomorrow),
        ).fetchone()

        latest_growth = db.execute(
            "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1",
            (baby_id,),
        ).fetchone()

        latest_milestones = db.execute(
            "SELECT * FROM milestones WHERE baby_id = ? ORDER BY achieved_date DESC LIMIT 3",
            (baby_id,),
        ).fetchall()

        week_ago = (datetime.date.today() - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
        feeding_trend = db.execute(
            f"""SELECT date(start_time) as date, COUNT(*) as count, COALESCE(SUM(amount), 0) as total
               FROM feeding_records WHERE baby_id = ? AND start_time >= ? AND start_time < ?
                 AND feeding_type IN {MILK_TYPES_SQL}
               GROUP BY date(start_time) ORDER BY date""",
            (baby_id, week_ago, tomorrow),
        ).fetchall()

        feeding_interval_data = _calc_feeding_interval(db, baby_id)
        diaper_interval_data = _calc_diaper_interval(db, baby_id)
        ai_insights = _get_dashboard_ai_insights(db, baby_id)

        # 即将到来的用药提醒（可选表，不存在时返回空列表）
        upcoming_medications = []
        try:
            upcoming_medications = db.execute(
                """SELECT * FROM medication_reminders
                   WHERE baby_id = ? AND is_active = 1
                   ORDER BY next_dose_time ASC LIMIT 5""",
                (baby_id,),
            ).fetchall()
        except Exception:
            pass

        # 即将到来的疫苗。vaccines 是早期表（写入只进 vaccine_details），
        # 统一走 vaccine_utils 合并两张表后再筛 —— 只读老表这里是恒空的。
        upcoming_vaccines = []
        try:
            upcoming_vaccines = sorted(
                (
                    v
                    for v in vaccine_utils.merged_vaccinations(db, baby_id)
                    if (v.get("status") or "") == "pending"
                    and (v.get("scheduled_date") or "")[:10] >= today
                ),
                key=lambda v: v.get("scheduled_date") or "",
            )[:5]
        except Exception:
            pass

        # 即将到来的倒计时（未来 30 天内按日期升序取 3 条；表是 v8 新增的，老库未迁移时不炸）
        upcoming_countdowns = []
        try:
            horizon = (datetime.date.today() + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
            upcoming_countdowns = rows_to_list(
                db.execute(
                    """SELECT id, title, target_date, note FROM countdowns
                       WHERE baby_id = ? AND target_date >= ? AND target_date <= ?
                       ORDER BY target_date ASC LIMIT 3""",
                    (baby_id, today, horizon),
                ).fetchall()
            )
        except Exception:
            pass

        # 下一次健康随访（未完成档里最近的一个）——首页与倒计时同一条展示
        upcoming_followup = None
        try:
            from blueprints.health_records import build_followup_items
            _, _fu_items = build_followup_items(db, baby)
            _fu_next = [i for i in _fu_items
                        if i["status"] != "done" and i["days_left"] is not None and i["days_left"] >= 0]
            if _fu_next:
                upcoming_followup = {
                    "label": _fu_next[0]["label"],
                    "days_left": _fu_next[0]["days_left"],
                    "date": _fu_next[0]["planned_date"] or _fu_next[0]["suggested_date"],
                }
        except Exception as e:
            logger.error("upcoming_followup error: %s", e, exc_info=True)

        data = {
            "baby_profile": _format_baby_profile(baby, latest_growth),
            "today_feeding": {"count": feeding["count"] if feeding else 0, "total_amount": feeding["total"] if feeding else 0},
            "today_sleep": {"total_minutes": sleep["total_minutes"] if sleep else 0},
            "today_diaper": {"count": diaper["count"] if diaper else 0},
            "milk_target": _milk_target_payload(db, baby, latest_growth, feeding),
            "upcoming_countdowns": upcoming_countdowns,
            "upcoming_followup": upcoming_followup,
            "latest_growth": row_to_dict(latest_growth),
            "latest_milestones": rows_to_list(latest_milestones),
            "recent_records": _get_recent_records(db, baby_id, limit=6),
            "feeding_trend": rows_to_list(feeding_trend),
            "feeding_interval": feeding_interval_data,
            "diaper_interval": diaper_interval_data,
            "ai_insights": ai_insights,
            "upcoming_medications": rows_to_list(upcoming_medications),
            "upcoming_vaccines": rows_to_list(upcoming_vaccines),
        }
        return jsonify({"success": True, "data": data})
    except Exception as e:
        logger.error("Dashboard error: %s", e, exc_info=True)
        return jsonify({"success": False, "message": "数据加载失败，请稍后重试"}), 500


@bp.route("/api/babies/<int:baby_id>/feeding-interval", methods=["GET"])
def get_feeding_interval(baby_id):
    """分析喂奶间隔规律，预测下次喂奶时间"""
    db = get_db()
    week_ago = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")

    # 复用 _calc_feeding_interval 计算间隔数据（P2-1: 消除重复代码）
    interval_data = _calc_feeding_interval(db, baby_id)

    # 获取每日统计
    daily_counts = db.execute(
        f"""SELECT date(start_time) as date, COUNT(*) as count, COALESCE(SUM(amount), 0) as total
           FROM feeding_records WHERE baby_id = ? AND date(start_time) >= ?
             AND feeding_type IN {MILK_TYPES_SQL}
           GROUP BY date(start_time) ORDER BY date""",
        (baby_id, week_ago),
    ).fetchall()

    # 获取总记录数
    total = db.execute(
        "SELECT COUNT(*) FROM feeding_records WHERE baby_id = ? AND date(start_time) >= ?",
        (baby_id, week_ago),
    ).fetchone()[0]

    return jsonify({
        "success": True,
        "data": {
            **interval_data,
            "total_records_7d": total,
            "daily_counts": rows_to_list(daily_counts),
        },
    })


# ==================== 时间线数据源 ====================
# 结构：(类型标识, 表名, 时间列, [(输出字段, SQL 表达式)], 附加 WHERE)
#
# ⚠️ 三条铁律，改这里之前先读：
#   1. 时间列必须是「事件发生时间」（start_time / measure_time / xxx_date），
#      **绝不能图省事用 created_at** —— 那是入库时间，补录一条上个月的记录会直接
#      显示成今天，整条时间线就错位了。
#   2. 输出字段名要和前端 app.js 的 typeMap / getTimelineDetail 对得上。
#      改名不会报错，只会让那个类型的明细**静默空掉**。
#   3. 列名必须与 server.py 建表语句逐字一致；写错的后果是这类查空（也是静默的）。
#      所以下面每张表都单独 try 包住，失败会写 warning 日志，不影响其它类型。
_TIMELINE_SOURCES = [
    # ---- 原有 5 类：字段名保持不变，前端已在用 ----
    ("feeding", "feeding_records", "start_time",
     [("subtype", "feeding_type"), ("amount", "amount"), ("side", "side"), ("note", "note")], ""),
    ("sleep", "sleep_records", "start_time",
     [("end_time", "end_time"), ("duration_minutes", "duration_minutes"),
      ("is_nap", "is_nap"), ("sleep_quality", "sleep_quality"), ("note", "note")], ""),
    ("diaper", "diaper_records", "change_time",
     [("diaper_type", "diaper_type"), ("color", "color"),
      ("stool_texture", "stool_texture"), ("stool_amount", "stool_amount"), ("note", "note")], ""),
    ("growth", "growth_records", "record_date",
     [("height", "height"), ("weight", "weight"),
      ("head_circumference", "head_circumference"), ("bmi", "bmi"), ("note", "note")], ""),
    ("milestone", "milestones", "achieved_date",
     [("title", "title"), ("description", "description"), ("category", "category")], ""),
    # ---- 本次扩容：记录栏其余入口 ----
    ("pumping", "pumping_records", "pump_time",
     [("total_amount", "total_amount"), ("left_amount", "left_amount"), ("right_amount", "right_amount"),
      ("duration_minutes", "duration_minutes"), ("pump_type", "pump_type"), ("note", "note")], ""),
    ("solidfood", "solid_food_records", "first_try_date",
     [("food_name", "food_name"), ("food_category", "food_category"), ("amount", "amount"),
      ("reaction", "reaction"), ("note", "note")], ""),
    ("tummy", "tummy_time_records", "start_time",
     [("duration_minutes", "duration_minutes"), ("milestone", "milestone"), ("note", "note")], ""),
    # 日常照护（洗澡/按摩/玩耍/游泳/户外/喝水/补剂/其他）：一张表按 event_type 区分
    ("care", "care_events", "start_time",
     [("event_type", "event_type"), ("duration_minutes", "duration_minutes"),
      ("amount", "amount"), ("unit", "unit"), ("substance", "substance"), ("note", "note")], ""),
    ("teething", "teething_records", "erupt_date",
     [("tooth_code", "tooth_code"),
      ("tooth_name", "tooth_name"), ("position", "position"), ("side", "side"), ("note", "note")], ""),
    ("fontanelle", "fontanelle_records", "check_date",
     [("anterior_size", "anterior_size"), ("anterior_status", "anterior_status"),
      ("posterior_status", "posterior_status"), ("note", "note")], ""),
    ("leap", "leap_records", "start_date",
     [("leap_number", "leap_number"), ("end_date", "end_date"),
      ("is_completed", "is_completed"), ("note", "note")], ""),
    ("diary", "diary_entries", "entry_date",
     [("title", "title"), ("content", "content"), ("mood", "mood")], ""),
    ("photo", "photos", "photo_date",
     [("description", "description"), ("file_path", "file_path"), ("is_cover", "is_cover")], ""),
    # ---- 健康档案里的几类，之前只在各自 Tab 里看得到 ----
    ("temperature", "temperature_records", "measure_time",
     [("temperature", "temperature"), ("measure_method", "measure_method"),
      ("is_fever", "is_fever"), ("note", "note")], ""),
    ("medication", "medication_records", "measure_time",
     [("medication_name", "medication_name"), ("dosage", "dosage"),
      ("dosage_unit", "dosage_unit"), ("note", "note")], ""),
    ("vaccine", "vaccine_details", "actual_date",
     [("vaccine_name", "vaccine_name"), ("vaccine_type", "vaccine_type"),
      ("dose_number", "dose_number"), ("hospital", "hospital"),
      ("has_reaction", "has_reaction"), ("reaction_detail", "reaction_detail"), ("note", "note")],
     # 只收「已接种」的：没打的只有 scheduled_date，挂到时间线上会让人误以为打过了
     "actual_date IS NOT NULL AND actual_date != ''"),
    ("allergy", "allergy_tests", "test_date",
     [("food_name", "food_name"), ("day_number", "day_number"), ("has_reaction", "has_reaction"),
      ("reaction_detail", "reaction_detail"), ("status", "status"), ("note", "note")], ""),
    ("checkup", "checkup_records", "checkup_date",
     [("hospital", "hospital"), ("doctor", "doctor"), ("result", "result"),
      ("height", "height"), ("weight", "weight"), ("head_circumference", "head_circumference"),
      ("note", "note")], ""),
]


@bp.route("/api/babies/<int:baby_id>/timeline", methods=["GET"])
def get_timeline(baby_id):
    """获取宝宝时间线（聚合所有事件按时间倒序）"""
    db = get_db()
    # 非法日期必须 400：此前 from=zzz 直接进 date(col) >= 'zzz' 恒假，
    # 返回 200 空时间线，看起来像「记录的都没了」。
    ok_from, date_from, ferr = validate_date(request.args.get("from"), "开始日期")
    if not ok_from:
        return jsonify({"success": False, "message": ferr}), 400
    ok_to, date_to, terr = validate_date(request.args.get("to"), "结束日期")
    if not ok_to:
        return jsonify({"success": False, "message": terr}), 400
    # 服务端按类型筛：前端以前是「拉回来再本地筛」，而 limit 是在服务端截断的，
    # 于是高频类型（喂奶）会把低频类型挤出 limit 之外，选「出牙」结果是空的。
    # 现在把类型下推到 SQL 之前，只有被选中的表参与查询和 limit 竞争。
    type_arg = (request.args.get("type") or "").strip()
    wanted = None
    if type_arg and type_arg != "all":
        wanted = {t for t in type_arg.split(",") if t}
    limit, err = _get_int_arg("limit", 50, minimum=1, maximum=2000)
    if err:
        return err

    events = []

    # 逐表查询后合并排序（不写 UNION：各家列不一样，UNION 反而更难维护）
    for type_key, table, time_col, columns, extra_where in _TIMELINE_SOURCES:
        if wanted is not None and type_key not in wanted:
            continue

        select_sql = "".join(", {} AS {}".format(expr, alias) for alias, expr in columns)
        q = "SELECT id, {} AS time{} FROM {} WHERE baby_id = ?".format(time_col, select_sql, table)
        params = [baby_id]
        if extra_where:
            q += " AND " + extra_where
        if date_from:
            # 统一用 date() 比较：库里既有 'YYYY-MM-DD'（日期列）也有
            # 'YYYY-MM-DD HH:MM:SS'（时间列），date() 两种都能吃，不用分支处理。
            q += " AND date({}) >= ?".format(time_col)
            params.append(date_from)
        if date_to:
            q += " AND date({}) <= ?".format(time_col)
            params.append(date_to)

        # 🔴 每表只取前 limit 条。此前是「把 18 张表整表拉回 Python 再排序截断」：
        # 三年数据下时间线要读 ~7 万行、只为返回 20 条（实测 270ms，响应 3KB）。
        # 取每表 top-N 与全量合并再截断**结果完全等价**：全局第 k 名在它自己表里
        # 也必然是前 k 名。ORDER BY 用与 Python 排序相同的字符串比较，顺序不变；
        # 时间列为 NULL 的脏数据在 DESC 里排在最后，不会挤掉有效记录。
        q += " ORDER BY {} DESC LIMIT ?".format(time_col)
        params.append(limit)

        # 单表失败不能让整条时间线挂掉：一张表列名/表名对不上就跳过它，其余照常。
        try:
            rows = db.execute(q, params).fetchall()
        except Exception as e:
            logger.warning("时间线跳过数据源 %s(%s)：%s", type_key, table, e)
            continue

        for r in rows:
            if not r["time"]:
                # 时间列为空的历史脏数据：挂不上时间轴，跳过（否则排序时会 TypeError）
                continue
            ev = {"id": r["id"], "type": type_key, "time": r["time"]}
            for alias, _expr in columns:
                ev[alias] = r[alias]
            events.append(ev)

    events.sort(key=lambda x: x["time"], reverse=True)
    events = events[:limit]
    return jsonify({"success": True, "data": events})


@bp.route("/api/babies/<int:baby_id>/memories/today", methods=["GET"])
def get_memories_today(baby_id):
    """「那年今天」：往年同月同日发生过什么。

    与时间线共用一套数据源（_TIMELINE_SOURCES，18 类），只是把过滤条件
    从「某段日期」换成「月-日 相同且年份更早」。所以不只是日记，
    喂养/睡眠/里程碑/出牙/照片全都能命中——比只翻日记更有看头。

    参数：
      date  —— 可选，指定「哪一天的往年」（YYYY-MM-DD），默认今天。
               首页选了某一天回看时，就能顺带看「那年的这一天」。
      limit —— 可选，默认 30，上限 200。

    库里时间列既有 'YYYY-MM-DD'（日期列）也有 'YYYY-MM-DD HH:MM:SS'（时间列），
    strftime 两种都能吃，不必分支处理。
    """
    db = get_db()
    baby = db.execute("SELECT id FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    limit, err = _get_int_arg("limit", 30, minimum=1, maximum=200)
    if err:
        return err

    date_arg = (request.args.get("date") or "").strip()
    if date_arg:
        try:
            anchor = datetime.datetime.strptime(date_arg[:10], "%Y-%m-%d").date()
        except ValueError:
            return jsonify({"success": False, "message": "日期格式不正确"}), 400
    else:
        anchor = datetime.date.today()

    md = anchor.strftime("%m-%d")
    anchor_year = anchor.year

    events = []
    for type_key, table, time_col, columns, extra_where in _TIMELINE_SOURCES:
        select_sql = "".join(", {} AS {}".format(expr, alias) for alias, expr in columns)
        q = (
            "SELECT id, {t} AS time{cols} FROM {tbl} WHERE baby_id = ? "
            "AND strftime('%m-%d', {t}) = ? "
            "AND CAST(strftime('%Y', {t}) AS INTEGER) < ?"
        ).format(t=time_col, cols=select_sql, tbl=table)
        params = [baby_id, md, anchor_year]
        if extra_where:
            q += " AND " + extra_where

        # 单表失败不能让整块回忆挂掉（列名/表名对不上就跳过它）
        try:
            rows = db.execute(q, params).fetchall()
        except Exception as e:
            logger.warning("那年今天跳过数据源 %s(%s)：%s", type_key, table, e)
            continue

        for r in rows:
            if not r["time"]:
                continue  # 时间列为空的历史脏数据，算不出「几年前的今天」
            try:
                year = int(str(r["time"])[:4])
            except ValueError:
                continue
            ev = {
                "id": r["id"],
                "type": type_key,
                "time": r["time"],
                "years_ago": anchor_year - year,
            }
            for alias, _expr in columns:
                ev[alias] = r[alias]
            events.append(ev)

    events.sort(key=lambda x: x["time"], reverse=True)
    events = events[:limit]
    return jsonify({
        "success": True,
        "data": events,
        "date": anchor.isoformat(),
        "month_day": md,
        "count": len(events),
    })


def _count_in_year(db, table, time_col, year, baby_id, extra_where=""):
    """按年计数。表/列不存在就当 0 —— 年度报告是锦上添花，不能因为一张表缺列整个挂掉。"""
    try:
        q = ("SELECT COUNT(*) AS c FROM {} WHERE baby_id = ? "
             "AND CAST(strftime('%Y', {}) AS INTEGER) = ?").format(table, time_col)
        if extra_where:
            q += " AND " + extra_where
        row = db.execute(q, (baby_id, year)).fetchone()
        return row["c"] or 0
    except Exception as e:
        logger.warning("年度统计跳过 %s：%s", table, e)
        return 0


@bp.route("/api/babies/<int:baby_id>/yearly-report", methods=["GET"])
def get_yearly_report(baby_id):
    """年度成长报告：把一年的记录汇成一份能回头看的东西。

    数据攒久了是需要回望的——这也是本地私有存储真正的价值所在。
    统计全部来自库里真实数据；AI 总结可选（summary=1），
    未配置模型或调用失败时只给数据，不影响报告本身。

    参数：
      year    —— 可选，默认今年
      summary —— 可选，1 表示附带 AI 文字回顾
    """
    db = get_db()
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    year, err = _get_int_arg("year", datetime.date.today().year,
                             minimum=1970, maximum=datetime.date.today().year)
    if err:
        return err
    want_summary = (request.args.get("summary") or "") == "1"

    y = str(year)
    next_y = str(year + 1)

    def _range_where(time_col):
        """时间列既有日期也有时间戳，统一用 date() 比较"""
        return "date({}) >= ? AND date({}) < ?".format(time_col, time_col)

    def _sum(table, col, time_col, day_expr=None):
        """求和。day_expr 覆盖默认 date(time_col) —— 睡眠按 wake-day 归日。"""
        try:
            where = f"{day_expr} >= ? AND {day_expr} < ?" if day_expr else _range_where(time_col)
            q = ("SELECT SUM({}) AS s FROM {} WHERE baby_id = ? AND {}").format(
                col, table, where)
            row = db.execute(q, (baby_id, y + "-01-01", next_y + "-01-01")).fetchone()
            return row["s"] or 0
        except Exception as e:
            logger.warning("年度求和跳过 %s.%s：%s", table, col, e)
            return 0

    feeding_count = _count_in_year(db, "feeding_records", "start_time", year, baby_id)
    feeding_ml = round(float(_sum("feeding_records", "amount", "start_time") or 0))
    # 睡眠按 wake-day 计入年：12-31 23:00→01-01 03:00 的整觉算进新年第一天
    try:
        sleep_count = db.execute(
            f"SELECT COUNT(*) AS c FROM sleep_records WHERE baby_id = ? "
            f"AND CAST(strftime('%Y', {SLEEP_DAY_EXPR}) AS INTEGER) = ?",
            (baby_id, year),
        ).fetchone()["c"] or 0
    except Exception as e:
        logger.warning("年度睡眠计数跳过：%s", e)
        sleep_count = 0
    sleep_minutes = _sum("sleep_records", "duration_minutes", "start_time", day_expr=SLEEP_DAY_EXPR)
    sleep_hours = round(float(sleep_minutes or 0) / 60, 1)
    diaper_count = _count_in_year(db, "diaper_records", "change_time", year, baby_id)
    diary_count = _count_in_year(db, "diary_entries", "entry_date", year, baby_id)
    photo_count = _count_in_year(db, "photos", "photo_date", year, baby_id)
    milestone_count = _count_in_year(db, "milestones", "achieved_date", year, baby_id)
    vaccine_count = _count_in_year(db, "vaccine_details", "actual_date", year, baby_id)
    checkup_count = _count_in_year(db, "checkup_records", "checkup_date", year, baby_id)
    teething_count = _count_in_year(db, "teething_records", "erupt_date", year, baby_id)

    # 年初/年末的身高体重：一年里最早与最近的一次测量
    height_from = height_to = weight_from = weight_to = None
    try:
        rows = db.execute(
            "SELECT height, weight FROM growth_records WHERE baby_id = ? AND {} "
            "ORDER BY date(record_date) ASC".format(_range_where("record_date")),
            (baby_id, y + "-01-01", next_y + "-01-01"),
        ).fetchall()
        if rows:
            height_from = rows[0]["height"]
            weight_from = rows[0]["weight"]
            height_to = rows[-1]["height"]
            weight_to = rows[-1]["weight"]
    except Exception as e:
        logger.warning("年度生长数据读取失败：%s", e)

    milestone_titles = []
    try:
        mrows = db.execute(
            "SELECT title, achieved_date FROM milestones WHERE baby_id = ? AND {} "
            "ORDER BY date(achieved_date) ASC".format(_range_where("achieved_date")),
            (baby_id, y + "-01-01", next_y + "-01-01"),
        ).fetchall()
        milestone_titles = [r["title"] for r in mrows if r["title"]]
    except Exception as e:
        logger.warning("年度里程碑读取失败：%s", e)

    data = {
        "year": year,
        "baby_name": baby["name"],
        "diary_count": diary_count,
        "photo_count": photo_count,
        "feeding_count": feeding_count,
        "feeding_ml": feeding_ml,
        "sleep_count": sleep_count,
        "sleep_hours": sleep_hours,
        "diaper_count": diaper_count,
        "milestone_count": milestone_count,
        "milestone_titles": milestone_titles,
        "vaccine_count": vaccine_count,
        "checkup_count": checkup_count,
        "teething_count": teething_count,
        "height_from": height_from,
        "height_to": height_to,
        "weight_from": weight_from,
        "weight_to": weight_to,
    }

    summary = None
    if want_summary:
        try:
            from blueprints.ai import _ensure_llm_applied
            _ensure_llm_applied()
            from ai_writer import generate_yearly_summary
            from ai_engine import get_age_months
            ok, text = generate_yearly_summary(
                {"name": baby["name"],
                 "age_months": get_age_months(baby["birthday"], baby["due_date"] if "due_date" in baby.keys() else None)},
                data,
            )
            if ok:
                summary = text
        except Exception as e:
            logger.warning("年度 AI 总结生成失败（报告仍返回数据）：%s", e)

    return jsonify({"success": True, "data": data, "summary": summary})


@bp.route("/api/babies/<int:baby_id>/percentiles", methods=["GET"])
def get_percentiles(baby_id):
    """获取宝宝最新 WHO 生长百分位（早产儿自动使用纠正月龄）"""
    db = get_db()
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    baby_d = row_to_dict(baby)
    sex = baby_d["gender"] if baby_d["gender"] in ("boy", "girl") else "boy"
    today = datetime.date.today()

    latest = db.execute(
        "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1",
        (baby_id,),
    ).fetchone()

    # 参考年龄要按「这次测量的日期」算，不是今天：最新一条是三个月前的记录时，
    # 用今天的月龄去套那次的体重会把百分位系统性算偏（孩子越大偏得越多）。
    # 记录日期解析不了（历史脏数据）才退回今天。
    ref_date = today
    if latest and latest["record_date"]:
        try:
            from datetime import date as _date
            ref_date = _date.fromisoformat(str(latest["record_date"])[:10])
        except ValueError:
            ref_date = today

    age_in_days_actual = growth_utils.calc_age_days(baby_d["birthday"], ref_date)
    basis_date, is_corrected = growth_utils.effective_age_basis(
        baby_d["birthday"], baby_d.get("due_date"), age_in_days_actual,
    )
    # 生日为空/脏数据时 basis_date 是 None（旧代码直接相减会 TypeError → 500）
    age_in_days = max((ref_date - basis_date).days, 0) if basis_date else 0

    result = {"age_in_days": age_in_days, "age_corrected": is_corrected, "sex": sex, "percentiles": {}}

    if latest:
        w = latest["weight"] if latest["weight"] else None
        h = latest["height"] if latest["height"] else None
        b = latest["bmi"] if latest["bmi"] else None
        hc = latest["head_circumference"] if latest["head_circumference"] else None
        result["percentiles"] = _get_who_percentile(sex, age_in_days, weight=w, height=h, bmi=b, head_circumference=hc)
        result["latest"] = row_to_dict(latest)

    return jsonify({"success": True, "data": result})


@bp.route("/api/who-reference", methods=["GET"])
def get_who_reference():
    """获取 WHO 标准参考数据（用于画图）"""
    sex = request.args.get("sex", "boy")
    metric = request.args.get("metric", "weight")
    table_map = {
        "weight": "who_weight_percentiles",
        "height": "who_height_percentiles",
        "head_circumference": "who_head_percentiles",
        "bmi": "who_bmi_percentiles",
    }
    table = table_map.get(metric, "who_weight_percentiles")

    rows = get_db().execute(
        f"SELECT age_in_days, p3, p15, p50, p85, p97 FROM {table} WHERE sex = ? ORDER BY age_in_days",
        (sex,),
    ).fetchall()

    return jsonify({"success": True, "data": rows_to_list(rows)})


# 达标判定容差（小时）：日均与建议值相差不超过 2 小时都算正常。
# 仅在拿不到分龄区间（WHO 2019 / galland_band）时作为兜底，见 _build_sleep_reference。
# 与 ai_engine.analyze_sleep 的判定口径一致，改这里要同步改那边。
SLEEP_TOLERANCE_HOURS = 2

# 一天 1440 分钟、入睡钟点是一个**环**（23:50 和 00:10 只差 20 分钟）。
# 以 18:00 为原点折算成偏移量再做圆周统计：夜间入睡几乎都落在这个点的"后半圈"，
# 原点取 18:00 能让偏移量远离 ±720 的对跖点，数值更稳。
BEDTIME_ORIGIN_MIN = 18 * 60


def _circular_mean_minutes(values, origin_min=BEDTIME_ORIGIN_MIN):
    """一天内钟点（0~1439 分钟）的圆周均值，返回 0~1439 的整数分钟。

    ⚠ 为什么不能用线性平均：23:20 / 23:50 / 00:10 / 00:40 的线性均值是 720
    分钟（中午 12:00），而真实均值是 00:00。标准差更夸张（约 695 分钟，
    相当于"入睡时间完全随机"），于是「作息规律性」永远显示为极差，
    越接近规律作息的宝宝反而越差。
    """
    vals = [int(v) for v in values if v is not None]
    if not vals:
        return None
    sin_sum = 0.0
    cos_sum = 0.0
    for v in vals:
        ang = 2 * math.pi * ((v - origin_min) % 1440) / 1440.0
        sin_sum += math.sin(ang)
        cos_sum += math.cos(ang)
    if abs(sin_sum) < 1e-12 and abs(cos_sum) < 1e-12:
        # 样本在环上均匀铺开（比如一半 00:00、一半 12:00），没有可用的"平均钟点"
        return None
    ang = math.atan2(sin_sum, cos_sum)
    return int(round(origin_min + ang / (2 * math.pi) * 1440)) % 1440


def _circular_sd_minutes(values, mean_min):
    """相对均值钟点的圆周离散度（分钟，RMS 最短环距离）。

    用"到均值的最短环距离"而不是线性差：这样 23:55 与 00:05 的距离是 10 分钟，
    而不是 1430 分钟。
    """
    vals = [int(v) for v in values if v is not None]
    if not vals or mean_min is None:
        return None
    sq = 0.0
    for v in vals:
        d = ((v - mean_min + 720) % 1440) - 720
        sq += d * d
    return round((sq / len(vals)) ** 0.5, 1)


def _build_sleep_reference(db, baby_id, total_minutes, days, data_days=None):
    """按宝宝月龄算出「建议睡多久」和达标情况。

    ⚠ 两个口径修正，都直接决定家长会不会看到「睡眠不足」四个字：

    1. 日均必须除以**有记录的天数**，不是窗口天数。7 天窗口只记了 3 天、
       每天实睡 13 小时，除以 7 得 5.6 小时 → 判「严重不足」。
       漏掉的是记录，不是睡眠 —— 这会让记性好的家长反而被报异常。
    2. 判定用**分龄区间**，不是「单值 ±2 小时」。AASM/WHO 给的是区间
       （如 4-11 月龄 12-16 小时、0-3 月龄 14-17 小时），落在区间内即正常。
       用 14±2 会把睡 12.5 小时的宝宝判成"不足"，而 12.5 完全在 12-16 内。

    没有生日（算不出月龄）时返回 None，前端就不显示这张卡。
    """
    try:
        baby = db.execute("SELECT birthday FROM babies WHERE id = ?", (baby_id,)).fetchone()
    except sqlite3.Error:
        # 历史库可能没有 birthday 列。达标卡片只是锦上添花，
        # 不能因为它把整个睡眠分析接口拖成 500。
        logger.warning("查询宝宝生日失败，跳过睡眠达标参考")
        return None
    if not baby or not baby["birthday"]:
        return None

    age_months = get_age_months(baby["birthday"])
    guide = SLEEP_GUIDELINES.get(min(age_months, 12), SLEEP_GUIDELINES[12])

    # 优先用分龄区间（sleep_utils.galland_band 的 who_24h 来自 WHO 2019 婴幼儿睡眠指南）；
    # 月龄未知/超范围时退回旧的单值±容差，至少不报错。
    band = galland_band(age_months) or {}
    who_range = band.get("who_24h")
    if who_range:
        low_h, high_h = float(who_range[0]), float(who_range[1])
        suggested_hours = round((low_h + high_h) / 2, 1)
    else:
        low_h = guide[0] - SLEEP_TOLERANCE_HOURS
        high_h = guide[0] + SLEEP_TOLERANCE_HOURS
        suggested_hours = guide[0]

    denom = data_days if data_days else days
    actual_hours = round((total_minutes or 0) / denom / 60, 1) if denom else 0.0
    # AASM 2016 共识**明确不对 4 月龄以下给推荐时长**（原文：Recommendations for
    # infants younger than 4 months are not included due to the wide range of
    # normal variation…）。0–3 月龄照 14–17 h 判"偏少/偏多"是伪精确：新生儿睡
    # 11 小时和 19 小时都可能是正常的。这里只给区间与实际值，判定置
    # not_applicable，前端显示"不判定 + 观察重点"。
    note = None
    # 5 岁以上的区间、文案与小睡次数统一从 sleep_utils.sleep_judge_band 取
    # （AASM 2016：3-5 岁 10-13 / 6-12 岁 9-12 / 13-18 岁 8-10）。不覆盖时这些字段
    # 会从 SLEEP_GUIDELINES[12]（12 月龄那一档）带出「10-14 小时 / 白天小睡 1 次 /
    # 夜间连续 10-12 小时」—— 卡片画的区间跟文案说的 10-13 自相矛盾，还把 1 岁的
    # 小睡次数当成 6 岁的建议。
    # ⚠ 第四十三轮两处修正：
    #   a) 13 岁以上（>155 月龄）此前继续套「6-12 岁 9-12 小时」：表到 6-12 岁为止，
    #      代码却当它也管 14 岁。AASM 2016 对 13-18 岁明写 8-10 小时。
    #   b) >215 月龄（18 岁以上）已超出所有儿科指南，整张卡不显示（return None），
    #      不再拿学龄期的 9-12 小时去套成人。
    _aasm_band = sleep_judge_band(age_months) if (age_months is not None and age_months > 59) else None
    if age_months is not None and age_months > 59:
        if _aasm_band is None:
            return None
        low_h, high_h = float(_aasm_band[0]), float(_aasm_band[1])
        _aasm_text = f"{_aasm_band[2]}：一般每天 {low_h:g}–{high_h:g} 小时"
        suggested_hours = round((low_h + high_h) / 2, 1)
        # 夜间连续睡眠不在 AASM 的推荐项里（它只给 24h 总量），留空不编；
        # 前端对空值不渲染，0 也不渲染，所以 nap_times=0 不会显示成「小睡 0 次」。
        night_stretch_override = None
        # 3-5 岁多数仍保留 1 次午睡，6 岁起多数已不睡（AASM 只给总量，此项仅作展示）
        nap_times_override = 1 if age_months <= 71 else 0
    else:
        _aasm_text = None
        nap_times_override = None
        night_stretch_override = None

    if age_months is not None and age_months < 4:
        status = "not_applicable" if total_minutes else "none"
        note = "0–3 月龄睡眠个体差异极大，不做达标判定；以吃奶量、尿量、精神反应为观察重点"
    elif age_months is not None and age_months > 59:
        # 5 岁以上按 AASM 2016 判定，不再置 not_applicable：WHO 2019 表到 59 月龄为止，
        # 但 AASM 覆盖 5-18 岁。第四十三轮前这里一律「不判定」，而成长页关联卡对同一份
        # 数据已经用 sleep_judge_band 直接判 —— 同一份记录，一张卡说「不判定」、
        # 另一张说「偏少」。现在两边同一个 band、同一个结论。
        note = _aasm_text
        if not total_minutes:
            status = "none"
        elif actual_hours < low_h:
            status = "low"
        elif actual_hours > high_h:
            status = "high"
        else:
            status = "ok"
    elif not total_minutes:
        status = "none"      # 这段时间压根没记录，谈不上达标
    elif actual_hours < low_h:
        status = "low"
    elif actual_hours > high_h:
        status = "high"
    else:
        status = "ok"

    return {
        "age_months": age_months,
        "suggested_hours": suggested_hours,
        "range_hours": [low_h, high_h],
        "actual_hours": actual_hours,
        "status": status,
        "note": note,
        "days": days,
        "data_days": denom,
        # 白天小睡次数 / 夜间连续睡眠：5 岁以上按上面 AASM 段的覆盖值走，
        # 其余月龄仍取 SLEEP_GUIDELINES（12 月龄那一档兜底）。
        "nap_times": nap_times_override if nap_times_override is not None else guide[1],
        "night_stretch": night_stretch_override if age_months is not None and age_months > 59 else guide[2],
    }


@bp.route("/api/babies/<int:baby_id>/sleep-analysis", methods=["GET"])
def get_sleep_analysis(baby_id):
    """获取睡眠深度分析"""
    db = get_db()
    today = datetime.date.today()

    # 支持自定义天数范围
    days, err = _get_int_arg("days", 7, minimum=1, maximum=90)
    if err:
        return err

    start_date = (today - datetime.timedelta(days=days - 1)).strftime("%Y-%m-%d")

    # 每日睡眠统计
    # 注意 sleep_quality 是文本（good/normal/poor），不能直接 AVG：
    # SQLite 对非数字文本一律按 0 参与聚合，AVG(sleep_quality) 恒等于 0，
    # 前端再拿 0 去查标签表就永远查不到 —— 「睡眠质量」一直显示不出来。
    rows = db.execute(
        f"""SELECT {SLEEP_DAY_EXPR} as date, SUM(duration_minutes) as total,
                  SUM(CASE WHEN is_nap = 1 THEN duration_minutes ELSE 0 END) as nap_total,
                  SUM(CASE WHEN COALESCE(is_nap, 0) = 0 THEN duration_minutes ELSE 0 END) as night_total,
                  MAX(CASE WHEN COALESCE(is_nap, 0) = 0 THEN duration_minutes ELSE 0 END) as longest_night,
                  SUM(CASE WHEN COALESCE(is_nap, 0) = 0 THEN 1 ELSE 0 END) as night_sessions,
                  COUNT(*) as sessions,
                  AVG(CASE sleep_quality WHEN 'good' THEN 3
                                         WHEN 'normal' THEN 2
                                         WHEN 'poor' THEN 1 END) as quality_score
           FROM sleep_records
           WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ?
           GROUP BY date
           ORDER BY date""",
        (baby_id, start_date),
    ).fetchall()

    # 夜觉段明细（算段间清醒近似 WASO）：只取夜觉，按入睡时间排
    night_rows = db.execute(
        f"""SELECT {SLEEP_DAY_EXPR} as date, start_time, end_time, duration_minutes
           FROM sleep_records
           WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND COALESCE(is_nap, 0) = 0
           ORDER BY start_time""",
        (baby_id, start_date),
    ).fetchall()
    night_by_day: dict[str, list[tuple]] = {}
    for r in night_rows:
        d = r["date"]
        night_by_day.setdefault(d, []).append((r["start_time"] or "", r["end_time"] or ""))

    # 平均值统计（按睡眠日 wake-day 筛）
    stats = db.execute(
        f"""SELECT AVG(duration_minutes) as avg_duration,
                  AVG(CASE WHEN is_nap = 1 THEN duration_minutes ELSE NULL END) as avg_nap,
                  AVG(CASE WHEN COALESCE(is_nap, 0) = 0 THEN duration_minutes ELSE NULL END) as avg_night,
                  SUM(duration_minutes) as sum_total,
                  COUNT(*) as total_sessions
           FROM sleep_records WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ?""",
        (baby_id, start_date),
    ).fetchone()

    # 睡眠质量分布
    quality_dist = db.execute(
        f"""SELECT sleep_quality, COUNT(*) as count
           FROM sleep_records
           WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND sleep_quality IS NOT NULL
           GROUP BY sleep_quality""",
        (baby_id, start_date),
    ).fetchall()

    # 入睡时间分析（夜间睡眠）——入睡钟点按环处理，不做线性平均。
    # 23:20/23:50/00:10/00:40 线性均值会算成 12:00、标准差 695 分钟（见辅助函数注释）。
    bedtime_minutes = [
        int(r["bedtime_minutes"])
        for r in db.execute(
            f"""SELECT CAST(strftime('%H', start_time) AS INTEGER) * 60 + CAST(strftime('%M', start_time) AS INTEGER) as bedtime_minutes
               FROM sleep_records
               WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND COALESCE(is_nap, 0) = 0 AND start_time IS NOT NULL""",
            (baby_id, start_date),
        ).fetchall()
        if r["bedtime_minutes"] is not None
    ]
    avg_bedtime_min = _circular_mean_minutes(bedtime_minutes)
    bedtime_stats = {"avg_bedtime_minutes": avg_bedtime_min} if avg_bedtime_min is not None else None

    # 睡眠规律性（入睡时间的圆周标准差，分钟）
    bedtime_variance = None
    if avg_bedtime_min is not None and len(bedtime_minutes) > 1:
        bedtime_variance = _circular_sd_minutes(bedtime_minutes, avg_bedtime_min)

    # 构建质量分布字典
    quality_map = {"good": 0, "normal": 0, "poor": 0}
    for q in quality_dist:
        if q["sleep_quality"] in quality_map:
            quality_map[q["sleep_quality"]] = q["count"]

    # 平均入睡时间（0 点是合法的均值：00:00 在 Python 里是 falsy，不能直接判断真假）
    avg_bedtime_str = ""
    if bedtime_stats and bedtime_stats["avg_bedtime_minutes"] is not None:
        bt_min = int(bedtime_stats["avg_bedtime_minutes"])
        avg_bedtime_str = f"{bt_min // 60:02d}:{bt_min % 60:02d}"

    # 质量分数（1-3）翻成中文标签。映射只在这一处维护，前端直接用 label，
    # 免得前后端各存一份分数→文字的对照表、改了一边忘另一边。
    daily = rows_to_list(rows)
    wake_days_with_data = 0
    sum_wakes = 0
    sum_wakeful = 0
    sum_total_for_bisq = 0
    for d in daily:
        score = d.get("quality_score")
        # 别用 round()：Python 是「银行家舍入」，2.5 会舍成 2（偶数），
        # 跟「四舍五入」的直觉不符。这里显式取最近的一档。
        d["quality_label"] = (
            SLEEP_QUALITY_LABELS.get(int(score + 0.5), "") if score is not None else ""
        )
        # 夜醒 = 夜觉段数 − 1；段间清醒 ≈ WASO（日记推导，家长对自主接觉偏漏报）
        n_sessions = int(d.get("night_sessions") or 0)
        d["night_wakes"] = night_wakes_from_sessions(n_sessions)
        d["night_wakeful_min"] = night_wakeful_gaps(night_by_day.get(d.get("date") or "", []))
        if (d.get("total") or 0) > 0:
            wake_days_with_data += 1
            sum_wakes += d["night_wakes"]
            sum_wakeful += d["night_wakeful_min"]
            sum_total_for_bisq += (d.get("total") or 0)

    avg_wakes = (sum_wakes / wake_days_with_data) if wake_days_with_data else None
    avg_wakeful = (sum_wakeful / wake_days_with_data) if wake_days_with_data else None
    avg_total_min = (sum_total_for_bisq / wake_days_with_data) if wake_days_with_data else None
    screening = evaluate_bisq(avg_wakes, avg_wakeful, avg_total_min)
    # 日均按「有记录的天数」摊，不按窗口天数（见 _build_sleep_reference 注释）
    reference = _build_sleep_reference(
        db, baby_id, stats["sum_total"] or 0, days, wake_days_with_data
    )
    bands = galland_band(reference["age_months"] if reference else None)

    return jsonify({
        "success": True,
        "data": {
            "daily": daily,
            "reference": reference,
            "screening": screening,
            "bands": bands,
            "convention": "wake-day",
            "averages": {
                # ⚠ avg_duration 是「每次睡眠的平均时长」，不是日均：一周 25 段、
                # 单段约 1h53m，前端把「平均睡眠」直接绑到这个字段，家长读成
                # 「一天只睡不到 2 小时」。日均必须按「有记录天数」摊（与
                # reference、BISQ 共用同一分母），单列成 avg_daily_minutes。
                "avg_duration": round(stats["avg_duration"] or 0, 1),
                "avg_daily_minutes": round(
                    (stats["sum_total"] or 0) / wake_days_with_data, 0
                ) if wake_days_with_data else 0,
                "avg_nap": round(stats["avg_nap"] or 0, 1),
                "avg_night": round(stats["avg_night"] or 0, 1),
                "avg_night_wakes": round(avg_wakes, 2) if avg_wakes is not None else None,
                "avg_night_wakeful_min": round(avg_wakeful, 0) if avg_wakeful is not None else None,
                "avg_longest_night": round(
                    (sum((d.get("longest_night") or 0) for d in daily) / wake_days_with_data)
                    if wake_days_with_data else 0, 0),
                "sum_total": stats["sum_total"] or 0,
                "total_sessions": stats["total_sessions"] or 0,
                "days_with_data": wake_days_with_data,
            },
            "quality_distribution": quality_map,
            "avg_bedtime": avg_bedtime_str,
            "bedtime_variance": bedtime_variance,
            "days": days,
        },
    })


@bp.route("/api/babies/<int:baby_id>/pattern/<string:pattern_type>", methods=["GET"])
def get_pattern_data(baby_id, pattern_type):
    """获取喂养/睡眠24小时节律数据"""
    days, err = _get_int_arg("days", 7, minimum=1, maximum=365)
    if err:
        return err
    db = get_db()

    if pattern_type == "feeding":
        # 窗口是「今天在内往前数 days 天」（与 sleep-analysis 同口径）。
        # 旧写法 today - days 会多含一天（days+1 个自然日）却仍除以 days，
        # 日均直接被摊薄 ~1/(days+1)。睡眠分支同改。
        start_date = (datetime.date.today() - datetime.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        records = db.execute(
            f"""SELECT start_time, feeding_type,
                       CASE WHEN feeding_type IN {MILK_TYPES_SQL} THEN amount ELSE 0 END AS amount
                FROM feeding_records
                WHERE baby_id = ? AND start_time >= ?""",
            (baby_id, start_date),
        ).fetchall()
        hourly = {h: {"count": 0, "total_amount": 0} for h in range(24)}
        for r in records:
            dt = _parse_datetime(r["start_time"])
            if dt is None:
                continue
            hour = dt.hour
            hourly[hour]["count"] += 1
            # 只把按毫升记的类型计入奶量：solid 的 amount 是克，混进「每小时 ml」
            # 会虚高（与周报 feeding_ml / 首页今日奶量同一真值源 MILK_FEEDING_TYPES）
            hourly[hour]["total_amount"] += (r["amount"] or 0)
        data = []
        for h in range(24):
            data.append({
                "hour": h,
                "count": round(hourly[h]["count"] / days, 1),
                "amount": round(hourly[h]["total_amount"] / days, 1),
            })
        return jsonify({"success": True, "data": data, "type": "feeding"})

    elif pattern_type == "sleep":
        # 24h 节律按入睡钟点分桶（这是对的），但样本窗口按睡眠日 wake-day 圈：
        # 昨晚 23:00 入睡、今早 03:00 醒的那觉，钟点落在 23 点桶，日子算今天。
        start_date = (datetime.date.today() - datetime.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        end_exclusive = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        records = db.execute(
            f"""SELECT start_time, end_time, duration_minutes, is_nap FROM sleep_records
               WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?""",
            (baby_id, start_date, end_exclusive),
        ).fetchall()
        hourly = {h: {"nap": 0, "night": 0, "count": 0} for h in range(24)}
        for r in records:
            dt = _parse_datetime(r["start_time"])
            if dt is None:
                continue
            start_hour = dt.hour
            duration = r["duration_minutes"] or 0
            # 未判定（NULL）归夜间：下面 total = nap + night 才能对所有记录成立
            #（sleep-analysis 的 night 统计同步改成 COALESCE(is_nap,0)=0）
            if r["is_nap"] == 1:
                hourly[start_hour]["nap"] += duration
            else:
                hourly[start_hour]["night"] += duration
            hourly[start_hour]["count"] += 1
        data = []
        for h in range(24):
            data.append({
                "hour": h,
                "nap": round(hourly[h]["nap"] / days, 1),
                "night": round(hourly[h]["night"] / days, 1),
                "total": round((hourly[h]["nap"] + hourly[h]["night"]) / days, 1),
            })
        return jsonify({"success": True, "data": data, "type": "sleep"})

    return jsonify({"success": False, "message": "未知类型"}), 400


@bp.route("/api/babies/<int:baby_id>/sleep-prediction", methods=["GET"])
def get_sleep_prediction(baby_id):
    """基于历史数据预测下次睡眠时间"""
    db = get_db()
    today = datetime.date.today()
    start_date = (today - datetime.timedelta(days=13)).strftime("%Y-%m-%d")
    records = db.execute(
        f"""SELECT start_time, end_time, duration_minutes, is_nap FROM sleep_records
           WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ?
           ORDER BY start_time DESC""",
        (baby_id, start_date),
    ).fetchall()

    if not records:
        return jsonify({"success": True, "data": None, "message": "暂无足够数据进行预测"})

    sleep_starts = []
    for r in records:
        st = _parse_datetime(r["start_time"])
        if st is not None:
            sleep_starts.append(st)

    intervals = []
    for i in range(len(sleep_starts) - 1):
        diff = (sleep_starts[i] - sleep_starts[i + 1]).total_seconds() / 3600
        if 0.5 < diff < 12:
            intervals.append(diff)

    durations = [r["duration_minutes"] for r in records if r["duration_minutes"] and r["duration_minutes"] > 0]
    avg_duration = sum(durations) / len(durations) if durations else 0

    hour_counts = {}
    for st in sleep_starts:
        h = st.hour
        hour_counts[h] = hour_counts.get(h, 0) + 1

    peak_hours = sorted(hour_counts.items(), key=lambda x: x[1], reverse=True)[:3]
    last_sleep = sleep_starts[0] if sleep_starts else None

    prediction = None
    if intervals and last_sleep:
        avg_interval = sum(intervals) / len(intervals)

        # intervals 是「入睡 → 下一次入睡」的间隔（由 sleep_starts 相邻相减得到），
        # 所以下一次入睡 = 上次**入睡时刻** + 平均间隔。
        # 原实现用 last_end（上次入睡 + 时长）再加间隔，等于把一个睡眠时长算了两遍，
        # 预测系统性偏晚约一整段小睡（90 分钟）——家长按这个时间等，永远等不到。
        next_sleep = last_sleep + datetime.timedelta(hours=avg_interval)

        # 与"高峰入睡钟点"对齐时必须用**环距离**：23 点与 1 点差 2 小时，不是 22 小时。
        # 线性 abs(h1-h2) 会让 23:30 的预测被强行拉到"夜里 0 点"这个高峰上。
        def _hour_gap(a, b):
            d = abs(a - b) % 24
            return min(d, 24 - d)

        next_hour = next_sleep.hour
        closest_peak = min(peak_hours, key=lambda x: _hour_gap(x[0], next_hour))
        # 吸附只在"几乎重合"（≤1 小时）时做，不再"离得远就强行拉过去"。
        # 原逻辑 gap>2 就改写：预测 20:00、最近高峰 14:00 会被拉回下午 2 点。
        # peak 只是历史最常见钟点，不能覆盖"距上次入睡已过 N 小时"这个更强的时间信号。
        if _hour_gap(closest_peak[0], next_hour) <= 1:
            next_sleep = next_sleep.replace(hour=closest_peak[0], minute=0)

        prediction = {
            "next_sleep_time": next_sleep.strftime("%H:%M"),
            "next_sleep_date": next_sleep.strftime("%Y-%m-%d"),
            # 置信度必须随样本量**单调上升**：样本越多越可信。
            # 原式 100 - len*2 是反向的 —— 记满 30 次反而只剩 40%，
            # 恰好惩罚了最用心记录的家长。
            "confidence": min(90, 40 + len(intervals) * 5),
            "sample_size": len(intervals),
            "avg_interval_hours": round(avg_interval, 1),
            "avg_duration_minutes": round(avg_duration, 0),
            "peak_sleep_hours": [h[0] for h in peak_hours],
            "last_sleep": last_sleep.strftime("%m-%d %H:%M") if last_sleep else None,
            "pattern_note": _generate_pattern_note(peak_hours, avg_interval, avg_duration),
        }

    return jsonify({"success": True, "data": prediction})


# ==================== 周报 / 月报 ====================
# 年度报告太长，日常其实想看的是「这一周/这个月怎么样，比上一周期怎么样」。
# 之前只有 yearly-report，feeding_summary 表里又只有月度汇总没有月报接口，
# 于是「最近一周」这个问题只能自己翻记录。

@bp.route("/api/babies/<int:baby_id>/periodic-report", methods=["GET"])
def get_periodic_report(baby_id):
    """周报 / 月报：本周期关键指标 + 与上一周期的环比。

    参数：
      period —— week（默认，周一到周日）或 month（自然月）
      date   —— 可选，周期内的任意一天，默认今天
    """
    logger = get_logger(__name__)
    db = get_db()
    baby = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    period = (request.args.get("period") or "week").strip().lower()
    if period not in ("week", "month"):
        return jsonify({"success": False, "message": "period 只能是 week 或 month"}), 400

    raw_date = (request.args.get("date") or "").strip()
    try:
        ref = datetime.date.fromisoformat(raw_date) if raw_date else datetime.date.today()
    except ValueError:
        return jsonify({"success": False, "message": "date 格式应为 YYYY-MM-DD"}), 400

    if period == "week":
        start = ref - datetime.timedelta(days=ref.weekday())   # 周一为一周之始
        end = start + datetime.timedelta(days=7)
        prev_start = start - datetime.timedelta(days=7)
    else:
        start = ref.replace(day=1)
        end = (start + datetime.timedelta(days=32)).replace(day=1)
        prev_start = (start - datetime.timedelta(days=1)).replace(day=1)
    prev_end = start

    s_cur, e_cur = start.isoformat(), end.isoformat()
    s_prev, e_prev = prev_start.isoformat(), prev_end.isoformat()

    def _scalar(sql, params):
        """单值查询；单表出问题只影响这一项，不拖垮整份报告。"""
        try:
            row = db.execute(sql, params).fetchone()
            return row[0] if row else 0
        except Exception as e:  # noqa: BLE001
            logger.warning("周期报告查询失败 %s：%s", sql[:60], e)
            return 0

    def _bucket(s, e):
        """一个周期内的五项计数。"""
        return {
            "feeding_count": int(_scalar(
                "SELECT COUNT(*) FROM feeding_records WHERE baby_id = ?"
                " AND start_time >= ? AND start_time < ?",
                (baby_id, s, e)) or 0),
            "feeding_ml": round(float(_scalar(
                f"SELECT SUM(amount) FROM feeding_records WHERE baby_id = ?"
                f" AND start_time >= ? AND start_time < ?"
                f" AND feeding_type IN {MILK_TYPES_SQL}",
                (baby_id, s, e)) or 0)),
            "sleep_minutes": int(float(_scalar(
                f"SELECT SUM(duration_minutes) FROM sleep_records WHERE baby_id = ?"
                f" AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?",
                (baby_id, s, e)) or 0)),
            "diaper_count": int(_scalar(
                "SELECT COUNT(*) FROM diaper_records WHERE baby_id = ?"
                " AND change_time >= ? AND change_time < ?",
                (baby_id, s, e)) or 0),
            "fever_count": int(_scalar(
                "SELECT COUNT(*) FROM temperature_records WHERE baby_id = ?"
                " AND is_fever = 1 AND measure_time >= ? AND measure_time < ?",
                (baby_id, s, e)) or 0),
            # 照护：纸质记录本落地后，家长会问「这周早教做了几项 / 补剂吃了几次」。
            # early_items 取「不同早教项目数」——纸质本是打勾表，同一项做 5 遍仍算 1 项。
            "care_count": int(_scalar(
                "SELECT COUNT(*) FROM care_events WHERE baby_id = ?"
                " AND start_time >= ? AND start_time < ?",
                (baby_id, s, e)) or 0),
            "early_items": int(_scalar(
                "SELECT COUNT(DISTINCT event_type) FROM care_events WHERE baby_id = ?"
                " AND start_time >= ? AND start_time < ?"
                f" AND event_type IN {EARLY_TYPES_SQL}",
                (baby_id, s, e)) or 0),
            "supplement_count": int(_scalar(
                "SELECT COUNT(*) FROM care_events WHERE baby_id = ?"
                " AND start_time >= ? AND start_time < ?"
                " AND event_type = 'supplement'",
                (baby_id, s, e)) or 0),
        }

    cur, prev = _bucket(s_cur, e_cur), _bucket(s_prev, e_prev)

    # 逐日趋势（给报表页画迷你柱状图）：一次 GROUP BY 拿全周期，避免按天循环查库。
    # ⚠ 恒返定长数组（每天一项）= 全 0 时前端必须判「无数据」而不是画一张全空的图
    #    ——— 这条在 verify_dashboard_trend.py 里有负向对照。
    daily = []
    try:
        feed_by_day = {
            (r[0] or ''): float(r[1] or 0)
            for r in db.execute(
                f"SELECT date(start_time) d, SUM(amount) v FROM feeding_records"
                f" WHERE baby_id = ? AND start_time >= ? AND start_time < ?"
                f" AND feeding_type IN {MILK_TYPES_SQL}"
                " GROUP BY d", (baby_id, s_cur, e_cur)).fetchall()
        }
        sleep_by_day = {
            (r[0] or ''): float(r[1] or 0)
            for r in db.execute(
                f"SELECT {SLEEP_DAY_EXPR} d, SUM(duration_minutes) v FROM sleep_records"
                f" WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?"
                " GROUP BY d", (baby_id, s_cur, e_cur)).fetchall()
        }
        for i in range((end - start).days):
            day = (start + datetime.timedelta(days=i)).isoformat()
            daily.append({
                'date': day,
                'feeding_ml': round(feed_by_day.get(day, 0)),
                'sleep_minutes': round(sleep_by_day.get(day, 0)),
            })
    except Exception as e:  # noqa: BLE001
        logger.warning("周期报告逐日趋势查询失败：%s", e)
        daily = []

    def _growth_at(s, e):
        """周期内最后一次量到的身高体重（没有就返回 None，别拿 0 冒充）。"""
        try:
            row = db.execute(
                "SELECT record_date, height, weight, head_circumference FROM growth_records"
                " WHERE baby_id = ? AND record_date >= ? AND record_date < ?"
                " AND (height IS NOT NULL OR weight IS NOT NULL)"
                " ORDER BY record_date DESC LIMIT 1",
                (baby_id, s, e)).fetchone()
            return row_to_dict(row) if row else None
        except Exception as e:  # noqa: BLE001
            logger.warning("周期报告成长记录查询失败：%s", e)
            return None

    growth_cur = _growth_at(s_cur, e_cur)

    def _delta(key):
        """环比差值：上一周期为 0 时不给出（避免出现 +999 这种假增长）。"""
        a, b = cur.get(key, 0), prev.get(key, 0)
        return None if not b else a - b

    days = (end - start).days
    return jsonify({
        "success": True,
        "data": {
            "period": period,
            "start_date": s_cur,
            "end_date": e_cur,
            "prev_start_date": s_prev,
            "prev_end_date": e_prev,
            "days": days,
            "baby": {"name": baby["name"], "birthday": baby["birthday"]},
            "current": cur,
            "previous": prev,
            "daily": daily,
            "delta": {k: _delta(k) for k in
                      ("feeding_count", "feeding_ml", "sleep_minutes",
                       "diaper_count", "fever_count",
                       "care_count", "early_items", "supplement_count")},
            "growth": growth_cur,
            "milestone_count": int(_scalar(
                "SELECT COUNT(*) FROM milestones WHERE baby_id = ?"
                " AND date(achieved_date) >= ? AND date(achieved_date) < ?",
                (baby_id, s_cur, e_cur)) or 0),
        },
    })
