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
    SLEEP_DAY_EXPR = date(COALESCE(end_time, start_time))
  - 有 end_time → 醒来日（wake-day）
  - 无 end_time（记录不完整）→ 退回入睡日，不凭空猜醒来日

⚠ 判据与实现分离：本文件只提供表达式与工具函数；
  真正的口径测试在 verify_sleep_split.py（正向 + 负向对照）。
"""

from __future__ import annotations

# 睡眠日 SQL 表达式：醒来日优先，缺 end_time 退回入睡日
SLEEP_DAY_EXPR = "date(COALESCE(end_time, start_time))"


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
# Galland BC et al. Sleep Med Rev 2012;16(3):213-222（34 项研究 meta，日记/问卷）
# 数值为 mean [±1.96SD 参考带]；亚洲研究约短 59 min/24h，这里只做「参考带」不做硬阈值。
# WHO 2019 / AASM 2016：24h 总睡眠推荐区间（含小睡）。
#
# 字段：
#   total_h:  (mean, lo, hi)  24h 总睡眠小时
#   lsp_h:   (mean, lo, hi)  最长连续睡眠（昨夜长觉）小时；None=该年龄段数据不足
#   wakes:   (mean, lo, hi)  夜醒次数/晚（日记观察值）
#   naps:    (mean, lo, hi)  白天小睡次数
#   who_24h: (lo, hi)        指南推荐 24h 总睡眠

def galland_band(age_months: int | None) -> dict | None:
    """按月龄取 Galland/WHO 参考带。月龄未知或超出表返回 None（前端留白，不编结论）。"""
    if age_months is None or age_months < 0:
        return None
    if age_months <= 2:
        key = "0-2m"
    elif age_months <= 5:
        key = "3-5m"
    elif age_months <= 6:
        key = "6m"
    elif age_months <= 11:
        key = "7-11m"
    elif age_months <= 23:
        key = "12-23m"
    elif age_months <= 35:
        key = "2-3y"
    elif age_months <= 59:
        key = "4-5y"
    else:
        return None
    return {"age_band": key, **_GALLAND_BANDS[key]}


_GALLAND_BANDS = {
    "0-2m": {
        "total_h": (14.6, 9.3, 20.0),
        "lsp_h": (5.7, 1.8, 9.6),
        "wakes": (1.7, 0.0, 3.4),
        "naps": (3.1, 1.2, 5.0),
        "who_24h": (14.0, 17.0),
    },
    "3-5m": {
        "total_h": (13.6, 9.4, 17.8),
        "lsp_h": (5.7, 1.8, 9.6),
        "wakes": (0.8, 0.0, 3.0),
        "naps": (3.1, 1.2, 5.0),
        "who_24h": (12.0, 16.0),
    },
    "6m": {
        "total_h": (12.9, 8.8, 17.0),
        "lsp_h": (8.3, 3.0, 13.7),
        "wakes": (0.8, 0.0, 3.0),
        "naps": (2.2, 0.9, 3.5),
        "who_24h": (12.0, 16.0),
    },
    "7-11m": {
        "total_h": (12.6, 9.4, 15.8),
        "lsp_h": (8.3, 3.0, 13.7),
        "wakes": (1.1, 0.0, 3.1),
        "naps": (2.2, 0.9, 3.5),
        "who_24h": (12.0, 16.0),
    },
    "12-23m": {
        "total_h": (12.6, 10.0, 15.2),
        "lsp_h": (8.3, 3.0, 13.7),
        "wakes": (0.7, 0.0, 2.5),
        "naps": (1.2, 0.4, 2.1),
        "who_24h": (11.0, 14.0),
    },
    "2-3y": {
        "total_h": (12.0, 9.7, 14.2),
        "lsp_h": None,
        "wakes": None,
        "naps": (1.2, 0.4, 2.1),
        "who_24h": (11.0, 14.0),
    },
    "4-5y": {
        "total_h": (11.5, 9.1, 13.9),
        "lsp_h": None,
        "wakes": None,
        "naps": None,
        "who_24h": (10.0, 13.0),
    },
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
