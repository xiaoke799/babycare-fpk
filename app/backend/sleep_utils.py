#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""睡眠日归属（wake-day）单一真值源。

专业惯例（WS/T 579—2017 / 睡眠日记研究 / Galland 2012 指标定义）：
- 夜间长觉是「一整段」，从入睡到晨醒，**不按午夜 0 点切**。
- 「睡眠日」= 晨醒日：23:00→次日 03:00 的整觉归醒来那天（date(end_time)）。
- 24h 指南对比 = 昨夜长觉 + 当日小睡（同一睡眠日窗口内）。

为什么要有这个模块：
此前各处直接 date(start_time) 归日 —— 23:00 睡到次日 03:00 的 4 小时
全部记在前一天，与专业睡眠日记口径相反（用户截图核实过）。
统计点分散在 sleep.py / analytics.py / ai_engine.py，口径必须只在这里定义。

SQL 表达式：
    SLEEP_END_EXPR = COALESCE(NULLIF(end_time, ''), start_time)
    SLEEP_DAY_EXPR = date(SLEEP_END_EXPR)
  - 有 end_time → 醒来日（wake-day）；end_time 为空串（老导入数据）也按缺省处理
  - 无 end_time（记录不完整）→ 退回入睡日，不凭空猜醒来日

⚠ 判据与实现分离：本文件只提供表达式与工具函数；
  真正的口径测试在 verify_sleep_split.py（正向 + 负向对照）。
"""

from __future__ import annotations

import datetime

# 「这条睡眠在什么时候结束」表达式：时间线 / 最近记录也用它做睡眠锚点，
# 保证同一条跨夜整觉在列表、统计、时间线、首页回看里落在同一天。
SLEEP_END_EXPR = "COALESCE(NULLIF(end_time, ''), start_time)"

# 睡眠日 SQL 表达式：醒来日优先，缺 end_time 退回入睡日
SLEEP_DAY_EXPR = f"date({SLEEP_END_EXPR})"


def sleep_day_where(day: str) -> tuple[str, tuple]:
    """单日（自然日字符串 YYYY-MM-DD）的 WHERE 片段与参数。

    返回 (where_sql, params)。where_sql 形如：
        date(COALESCE(end_time, start_time)) = ?
    """
    return f"{SLEEP_DAY_EXPR} = ?", (day,)


def sleep_day_range_where(start_day: str, end_day: str, end_exclusive: bool = True) -> tuple[str, tuple]:
    """睡眠日区间 [start_day, end_day) 或 [start_day, end_day] 的 WHERE 片段。

    end_exclusive=True 时 end_day 不含（半开区间，推荐）。
    """
    if end_exclusive:
        return f"{SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ?", (start_day, end_day)
    return f"{SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} <= ?", (start_day, end_day)


def sleep_window(days: int, today=None) -> tuple[str, str]:
    """近 N 个睡眠日的日期窗口 `[start_day, end_day_exclusive)`。

    「近 7 天」= 含今天在内往前数 7 个自然日（today-6 .. today），且**不含未来日期**。
    旧写法 `today - days` 会多含一天（8 个自然日），不同消费方算出的「近 7 天」
    起止还各不相同（AI 报告按 now-7 天、睡眠分析按 today-6 天），同一份记录
    在不同页面结论可能对不上。日期范围筛选统一走这里。
    """
    if isinstance(today, str):
        today = datetime.date.fromisoformat(today[:10])
    elif isinstance(today, datetime.datetime):
        today = today.date()
    elif today is None:
        today = datetime.date.today()
    start = today - datetime.timedelta(days=max(int(days), 1) - 1)
    end_exclusive = today + datetime.timedelta(days=1)
    return start.isoformat(), end_exclusive.isoformat()


def repair_legacy_sleep_duration(start_time, end_time, current_duration):
    """启动时修复历史睡眠记录时长的纯函数：该写入的新分钟数，None 表示不动。

    只处理两种「旧版本遗留」：
      1. `duration_minutes < 0`：老版本直接 end-start 相减，同一天里写了
         23:30→07:00 这种跨夜整觉就会得到负数。旧版就是按跨夜理解的，
         这里仍 +1 天还原（结果须 ≤ 1440 分钟）。
      2. `duration_minutes IS NULL` 且起止齐全、结束晚于开始：按起止补上（≤ 1440）。

    ⚠ 绝不再把「起止倒挂（end <= start）」一律 +1 天：
      - 缺时长 + 倒挂（如 18:50→18:45）是旧版白天填反的坏记录，以前启动时
        会被这里补成 23 小时 55 分，等于把已经修掉的 bug 在重启时又写回库里。
        现在不猜跨夜，保持原样，交给用户在编辑页改对时间（跨夜把结束日期选次日）。
      - 相同时刻（0 分钟）或缺时长都不伪造时长。
    """
    if not start_time or not end_time:
        return None
    try:
        s = datetime.datetime.strptime(str(start_time)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.strptime(str(end_time)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    delta = int((e - s).total_seconds() // 60)
    if delta > 0:
        return delta if delta <= 24 * 60 else None
    # 以下 e <= s
    try:
        current = int(current_duration) if current_duration is not None else None
    except (TypeError, ValueError):
        current = None
    if current is not None and current < 0 and delta < 0:
        minutes = delta + 24 * 60
        return minutes if 0 < minutes <= 24 * 60 else None
    return None


def sleep_day_from_row(row) -> str | None:
    """Python 侧算睡眠日（与 SLEEP_DAY_EXPR 同口径）。row 需含 end_time / start_time。"""
    try:
        end = row["end_time"] if hasattr(row, "keys") and "end_time" in row.keys() else row.get("end_time")
        start = row["start_time"] if hasattr(row, "keys") and "start_time" in row.keys() else row.get("start_time")
    except Exception:
        end = getattr(row, "end_time", None)
        start = getattr(row, "start_time", None)
    raw = (end or start or "")[:10]
    return raw or None


# ==================== 分龄参考带（Galland 2012 / WHO·AASM） ====================
# Galland BC et al. Sleep Med Rev 2012;16(3):213-222（34 项研究、18 国、69542 人的 meta，
# 日记/问卷）。数值为 mean 与 ±1.96SD 上下限；亚洲研究约短 1 小时/24h，
# 这里只做「参考带」不做硬阈值。WHO 2019 / AASM 2016：24h 总睡眠推荐区间（含小睡）。
#
# ⚠ 分档必须忠于原文：Galland Table 2 的总睡眠只给了 8 个档 ——
#   0–2 月 14.6｜≤3 月 13.6｜≤6 月 12.9｜≤9 月 12.6｜≤12 月 12.9｜1–2 岁 12.6｜
#   2–3 岁 12.0｜4–5 岁 11.5（单位 h/24h，括号内为 ±1.96SD）。
#   此前代码自造了「3-5m」「7-11m」两档：4–5 月龄套的是 ≤3 月的 13.6（偏高 0.5–0.9h），
#   10–11 月龄套的是 ≤9 月的 12.6（偏低），而 **≤12 月那一行整行丢失**，
#   12 月龄（正好一周岁）落到 1–2 岁档 12.6，家长会看到「满 12 个月参考值反而比 11 个月低」。
#   另外 36–59 月龄曾整段套 4–5 岁的 11.5，三岁孩子被按四五岁的标准判。
#   现在：点上直接取原文值，点与点之间（4/5、7/8、10/11 月龄）按两端点线性插值，
#   13 月龄以上用原文的粗档。插值只影响 4 个中间月龄，且明示「两点插值」。
#
# 字段：
#   total_h:  (mean, lo, hi)  24h 总睡眠小时
#   lsp_h:   (mean, lo, hi)  最长连续睡眠（昨夜长觉）小时；None=该年龄段数据不足
#   wakes:   (mean, lo, hi)  夜醒次数/晚（日记观察值）
#   naps:    (mean, lo, hi)  白天小睡次数
#   who_24h: 由 who_24h_band() 单独给，不写进本表（见下）

# WHO 2019《5 岁以下儿童身体活动、久坐与睡眠指南》的分段与新表的分段**不一样**：
#   0-3 月 14-17h｜4-11 月 12-16h｜1-2 岁 11-14h｜3-4 岁 10-13h
# 而 Galland 的分档是 0-2 月 / ≤3 月 / ≤6 月 / ≤9 月 / ≤12 月 / 1-2 岁 / 2-3 岁 / 4-5 岁（见上）。
# 此前把 who_24h 直接写进 Galland 档，一段里只能取一个值，于是**3 月龄**
# （WHO 明确仍属 0-3 月，应 14-17h）被按 4-11 月的 12-16h 判，
# 一个每晚只睡 13 小时的 3 月龄宝宝会被判成"达标"，实际低于指南下限 1 小时。
# 现在 WHO 区间按 WHO 自己的分段算，两个体系各管一段，互不迁就。
_WHO_24H_BANDS = (
    (0, 3, (14.0, 17.0)),    # 0-3 月
    (4, 11, (12.0, 16.0)),   # 4-11 月
    (12, 35, (11.0, 14.0)),  # 1-2 岁
    (36, 59, (10.0, 13.0)),  # 3-4 岁
)


def who_24h_band(age_months: int | None):
    """WHO 2019 推荐 24h 总睡眠区间 (lo, hi)；月龄未知或 ≥5 岁返回 None。"""
    if age_months is None or age_months < 0:
        return None
    for lo_m, hi_m, rng in _WHO_24H_BANDS:
        if lo_m <= age_months <= hi_m:
            return rng
    return None

# 5 岁以上：WHO 2019 只覆盖 59 月龄以下（见 who_24h_band），改用 AASM 2016 共识。
#   3-5 岁 10-13 小时 / 6-12 岁 9-12 小时（AASM《Recommended Amount of Sleep for
#   Pediatric Populations》2016，与 _answer_sleep、睡眠页同源）。
_AASM_24H_BANDS = (
    (60, 71, (10.0, 13.0), "3-5 岁（AASM 2016）"),
    (72, 155, (9.0, 12.0), "6-12 岁（AASM 2016）"),
    # 13-18 岁 8-10 小时：AASM 2016 原文的第四段（4-12 月 12-16 / 1-2 岁 11-14 /
    # 3-5 岁 10-13 / 6-12 岁 9-12 / 13-18 岁 8-10）。
    # 第四十三轮补上：此前表到 6-12 岁为止、156 月龄起返回 None，睡眠页与 AI 报告
    # 于是把「6-12 岁 9-12 小时」这句继续套在 13 岁以上 —— 14 岁孩子睡 8 小时
    # （AASM 正常）会被按学龄期的 9 小时下限说成「偏少」。
    (156, 215, (8.0, 10.0), "13-18 岁（AASM 2016）"),
)


def sleep_judge_band(age_months):
    """可用于**判定**的 24h 总睡眠区间 `(lo, hi, 出处)`；月龄未知或超出范围返回 None。

    0-59 月龄取 WHO 2019，60 月龄起取 AASM 2016。两表合起来覆盖 0-215 月龄
    （18 岁）；再往上没有任何儿科睡眠指南区间，返回 None（不硬判）。
    ⚠ 这里是「拿来判定」的口径，不是 Galland 的观察值：Galland 分档更细但含小睡
      分布差异，用来判「偏少」会误伤；判定一律用指南区间。
    """
    band = who_24h_band(age_months)
    if band:
        return (float(band[0]), float(band[1]), "WHO 2019")
    if age_months is None:
        return None
    for lo_m, hi_m, rng, label in _AASM_24H_BANDS:
        if lo_m <= age_months <= hi_m:
            return (rng[0], rng[1], label)
    return None


# 可以拿睡眠时长做「达标 / 偏少 / 偏多」判定的最小月龄。
# AASM 2016 共识明确不对 4 月龄以下给推荐时长（正常变异范围太宽）；
# 睡眠页达标卡（analytics._build_sleep_reference）据此对 0–3 月龄置 not_applicable。
# 其它消费方（AI 报告、成长页关联卡、BISQ 筛查）必须用同一个开关：
# 以前只有睡眠页不判定，AI 报告 / 成长关联仍按 WHO 14–17h 判「睡眠不足 / 偏少」，
# 同一份 12 天宝宝的记录，一个页面说「不判定」、另一个页面说「偏少」。
SLEEP_JUDGE_MIN_AGE_MONTHS = 4


def sleep_judgment_applicable(age_months) -> bool:
    """该月龄是否适合做睡眠时长达标判定。0–3 月龄或月龄未知 → False（只展示、不判定）。"""
    if age_months is None:
        return False
    try:
        return float(age_months) >= SLEEP_JUDGE_MIN_AGE_MONTHS
    except (TypeError, ValueError):
        return False


# Galland 2012 Table 2 的总睡眠**原始分档**：原文只在这些月龄给了数值。
#   (月龄, mean, lo, hi, key, 中文标签, 原文分档名)
_GALLAND_TOTAL_POINTS = (
    (0, 14.6, 9.3, 20.0, "0-2m", "0–2 月", "0–2 months"),
    (3, 13.6, 9.4, 17.8, "3m", "≤3 月", "≤3 months"),
    (6, 12.9, 8.8, 17.0, "6m", "≤6 月", "≤6 months"),
    (9, 12.6, 9.4, 15.8, "9m", "≤9 月", "≤9 months"),
    (12, 12.9, 10.1, 15.8, "12m", "≤12 月", "≤12 months"),
)

# 13 月龄以上原文就是粗档（1–2 岁 / 2–3 岁 / 4–5 岁），整段套用，不插值。
#   (月龄下限, 月龄上限, mean, lo, hi, key, 中文标签, 原文分档名)
_GALLAND_COARSE_TOTAL = (
    (13, 23, 12.6, 10.0, 15.2, "1-2y", "1–2 岁", "1–2 years"),
    (24, 47, 12.0, 9.7, 14.2, "2-3y", "2–3 岁", "2–3 years"),
    (48, 59, 11.5, 9.1, 13.9, "4-5y", "4–5 岁", "4–5 years"),
)

# 最长连续睡眠 / 夜醒次数 / 白天小睡次数：Galland 这三项的分档比总睡眠更粗，
# 原文（及一手转述一致）为：
#   最长连续睡眠 —— 0–5 月 5.7h；6–24 月 8.3h；>24 月未报告
#   夜醒次数     —— 0–2 月 1.7；3–6 月 0.8；7–11 月 1.1；1–2 岁 0.7；>24 月未报告
#   白天小睡次数 —— 0–5 月 3.1；6–11 月 2.2；1–2 岁 1.2；2–5 岁原文未给观察值
# （2–3 岁沿用 1–2 岁的 1.2 作参考带，仅作展示，不参与任何判定。）
_GALLAND_LSP = (
    (0, 5, (5.7, 1.8, 9.6)),
    (6, 24, (8.3, 3.0, 13.7)),
)
_GALLAND_WAKES = (
    (0, 2, (1.7, 0.0, 3.4)),
    (3, 6, (0.8, 0.0, 3.0)),
    (7, 11, (1.1, 0.0, 3.1)),
    (12, 24, (0.7, 0.0, 2.5)),
)
_GALLAND_NAPS = (
    (0, 5, (3.1, 1.2, 5.0)),
    (6, 11, (2.2, 0.9, 3.5)),
    (12, 47, (1.2, 0.4, 2.1)),
)


def _band_lookup(table, age_months: int):
    for lo_m, hi_m, val in table:
        if lo_m <= age_months <= hi_m:
            return val
    return None


def _galland_total(age_months: int):
    """总睡眠 (mean, lo, hi, key, label)：原文点直接取，点间线性插值。"""
    pts = _GALLAND_TOTAL_POINTS
    # 0–2 月是原文的**一段**（不是一个点），0/1/2 月龄同值，不插值
    if age_months <= 2:
        return pts[0][1:6]
    for left, right in zip(pts, pts[1:]):
        m0, mean0, lo0, hi0, _k0, lab0, _s0 = left
        m1, mean1, lo1, hi1, key1, lab1, _s1 = right
        if age_months == m1:
            return (mean1, lo1, hi1, key1, lab1)
        if age_months < m1:
            t = (age_months - m0) / (m1 - m0)
            return (
                round(mean0 + (mean1 - mean0) * t, 1),
                round(lo0 + (lo1 - lo0) * t, 1),
                round(hi0 + (hi1 - hi0) * t, 1),
                f"{age_months}m",
                f"{age_months} 月（{lab0} ↔ {lab1} 两点插值）",
            )
    for lo_m, hi_m, mean, lo, hi, key, label, _src in _GALLAND_COARSE_TOTAL:
        if lo_m <= age_months <= hi_m:
            return (mean, lo, hi, key, label)
    return None


def galland_band(age_months: int | None) -> dict | None:
    """按月龄取 Galland/WHO 参考带。月龄未知或超出表返回 None（前端留白，不编结论）。"""
    if age_months is None or age_months < 0:
        return None
    total = _galland_total(age_months)
    if total is None:
        return None
    mean, lo, hi, key, label = total
    return {
        "age_band": key,
        "band_label": label,
        "total_h": (mean, lo, hi),
        "lsp_h": _band_lookup(_GALLAND_LSP, age_months),
        "wakes": _band_lookup(_GALLAND_WAKES, age_months),
        "naps": _band_lookup(_GALLAND_NAPS, age_months),
        "who_24h": who_24h_band(age_months),
    }


# ==================== BISQ 筛查（Sadeh 2004 Pediatrics） ====================
# 三条任一命中 → 「建议咨询儿保」，**不是诊断**。
#   1) 夜醒 > 3 次/晚
#   2) 夜间清醒总时长 > 1 小时（日记推：夜觉段之间的清醒间隙）
#   3) 24h 总睡眠 < 9 小时

BISQ_WAKE_MAX = 3
BISQ_NIGHT_WAKEFUL_MIN = 60
BISQ_TOTAL_MIN = 9 * 60


def evaluate_bisq(avg_night_wakes: float | None, avg_night_wakeful_min: float | None,
                  avg_total_min: float | None) -> dict:
    """按 BISQ 切点筛查。数据不足的项返回 None，不硬判。

    返回 {"flags": [...], "should_consult": bool, "details": {...}}
    """
    flags: list[str] = []
    details: dict = {
        "night_wakes": round(avg_night_wakes, 2) if avg_night_wakes is not None else None,
        "night_wakeful_min": round(avg_night_wakeful_min, 0) if avg_night_wakeful_min is not None else None,
        "total_24h_min": round(avg_total_min, 0) if avg_total_min is not None else None,
    }
    if avg_night_wakes is not None and avg_night_wakes > BISQ_WAKE_MAX:
        flags.append("night_wakes")
    if avg_night_wakeful_min is not None and avg_night_wakeful_min > BISQ_NIGHT_WAKEFUL_MIN:
        flags.append("night_wakefulness")
    if avg_total_min is not None and avg_total_min < BISQ_TOTAL_MIN:
        flags.append("short_total")
    return {
        "flags": flags,
        "should_consult": bool(flags),
        "details": details,
        "source": "BISQ (Sadeh 2004)",
        "note": "筛查提示，不是诊断；如有担心请咨询儿保或儿童睡眠门诊",
    }


def night_wakes_from_sessions(night_sessions: int) -> int:
    """日记侧夜醒次数：夜觉段数 − 1（段与段之间的觉醒）。

    只有 1 段连睡 = 0 次；0 段 = 0（无夜觉，不编）。
    家长日记对「自主接觉」的夜醒偏漏报，此值只作观察参考。
    """
    if night_sessions <= 1:
        return 0
    return int(night_sessions) - 1


def night_wakeful_gaps(sessions: list[tuple]) -> int:
    """夜间段之间的清醒总分钟（近似 WASO）。

    sessions: [(start_str, end_str)]，须已按 start 排序且都是夜觉。
    只累计 0 < gap <= 3 小时的间隙（更长的间隙当作两段独立夜睡，不硬算清醒）。
    """
    from datetime import datetime

    def _parse(s):
        s = (s or "").replace("T", " ")[:19]
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        return None

    total = 0
    prev_end = None
    for start_s, end_s in sessions:
        st, en = _parse(start_s), _parse(end_s)
        if st is None or en is None or en <= st:
            prev_end = en or prev_end
            continue
        if prev_end is not None:
            gap = (st - prev_end).total_seconds() / 60.0
            if 0 < gap <= 180:
                total += gap
        prev_end = en
    return int(round(total))
