#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""报表窗口与逐日骨架的共用工具（喂养 / 睡眠 / 排泄报表都走这里）。

为什么要单独一个模块：
    报表页各 tab 原先各自定「最近 30 天」：喂养/睡眠/照护在 JS 里算日期，
    排泄在 Python 里再减 30 天，日均又各自除 30 —— 三份口径，改一处不同步。
    窗口解析只在这里定义一份，接口负责把 start/end 归一化成闭区间。

约定：
  · 默认窗口 30 天（含今天），最长 366 天（一年多，再多不该在手机上画）；
  · 日期一律先过 validators.validate_date：非法参数返回 400 文案，
    绝不能 200 + 空数组冒充「这段时间确实没记录」；
  · 逐日序列恒为定长（区间内每天一项，没有记录的那天是 0），
    前端据此判「全 0 = 无数据」，不会画出半张图冒充趋势。
"""

import datetime

from validators import validate_date

DEFAULT_REPORT_DAYS = 30
MAX_REPORT_DAYS = 366


class ReportWindowError(ValueError):
    """窗口参数不合法：调用方应转成 400 + message，而不是吞掉。"""


def resolve_report_window(start_raw, end_raw, default_days=DEFAULT_REPORT_DAYS):
    """把请求里的 start/end 解析成闭区间 (start_date, end_date)。

    只给 end 时向前取 default_days 天；都不给则取「最近 default_days 天」。
    """
    ok, start, err = validate_date(start_raw, "开始日期")
    if not ok:
        raise ReportWindowError(err)
    ok, end, err = validate_date(end_raw, "结束日期")
    if not ok:
        raise ReportWindowError(err)

    end_d = datetime.date.fromisoformat(end) if end else datetime.date.today()
    if start:
        start_d = datetime.date.fromisoformat(start)
    else:
        start_d = end_d - datetime.timedelta(days=max(default_days, 1) - 1)

    if start_d > end_d:
        raise ReportWindowError("开始日期不能晚于结束日期")
    if (end_d - start_d).days + 1 > MAX_REPORT_DAYS:
        raise ReportWindowError("统计区间最长 %d 天" % MAX_REPORT_DAYS)
    return start_d, end_d


def iter_days(start_d, end_d):
    """闭区间逐日迭代（含两端）。"""
    day = start_d
    while day <= end_d:
        yield day
        day += datetime.timedelta(days=1)


def previous_window(start_d, end_d):
    """紧邻当前窗口之前、**等长**的窗口（用于环比）。

    等长很关键：30 天比 28 天会给出「上升 7%」的假结论。
    """
    span = (end_d - start_d).days + 1
    prev_end = start_d - datetime.timedelta(days=1)
    prev_start = prev_end - datetime.timedelta(days=span - 1)
    return prev_start, prev_end


def daily_skeleton(start_d, end_d):
    """定长逐日骨架：{date: {...}}，顺序与日历一致。"""
    return {d.isoformat(): None for d in iter_days(start_d, end_d)}


def ratio_change(cur, prev):
    """环比变化百分比（一位小数）；上期为 0 时返回 None（不能除）。

    None 与「0%」必须区分：以前没有任何记录时说「持平」是错的，
    前端要显示「上期无记录」而不是「0%」。
    """
    try:
        cur_v = float(cur or 0)
        prev_v = float(prev or 0)
    except (TypeError, ValueError):
        return None
    if prev_v <= 0:
        return None
    return round((cur_v - prev_v) / prev_v * 100, 1)
