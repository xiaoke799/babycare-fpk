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
