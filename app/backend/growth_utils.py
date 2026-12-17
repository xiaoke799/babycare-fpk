# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
growth_utils.py — 育儿领域纯函数算法模块

设计约束：
- 不依赖 Flask / sqlite / 项目内其他模块，可在隔离环境做单元测试；
- 所有涉及医学参考的阈值均来自公开临床常用近似值，注释中注明口径；
- 本模块只负责"纯计算"，数据读取与路由由 server.py 完成。

包含能力：
1. 纠正月龄（早产儿，0-24 月龄适用）计算
2. WHO 参考值线性插值（替代"最近邻取点"）
3. 百分位分档 + z-score（与百分位同源，见 _z_from_ref）
4. 生长速度分龄评估（体重/身高）
5. Wonder Weeks 飞跃期时间表生成
"""

from __future__ import annotations

import datetime as _dt
from statistics import NormalDist as _NormalDist

# ==================== 日期与月龄 ====================


def parse_date(value) -> _dt.date | None:
    """解析 'YYYY-MM-DD'（容忍多余空白），失败返回 None"""
    if not value:
        return None
    try:
        return _dt.datetime.strptime(str(value).strip()[:10], '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def calc_age_days(birthday, ref_date=None) -> int | None:
    """实际日龄：ref_date(默认今天) - 生日"""
    b = parse_date(birthday)
    if b is None:
        return None
    r = parse_date(ref_date) or _dt.date.today()
    return max((r - b).days, 0)


# 预产期合法区间：从生日往前 0~140 天（最早可存活早产约 22 周，即提前 126 天；
# 留到 140 天覆盖极端记录，同时挡住"预产期填成明年""预产期早于生日"这类脏数据）。
_DUE_DATE_MAX_GAP_DAYS = 140


def _plausible_due_date(birthday: _dt.date, due_date: _dt.date) -> bool:
    """预产期是否可信：必须不早于生日、且不早于生日 140 天之前。"""
    gap = (due_date - birthday).days
    return 0 <= gap <= _DUE_DATE_MAX_GAP_DAYS


def effective_age_basis(birthday, due_date, age_days: int | None = None):
    """返回计算发育月龄应使用的"基准出生日"。

    规则（临床惯例）：
    - 未填写预产期           → 用实际生日（不纠正）
    - 已填写预产期且未满 24 月龄 → 用预产期起算（纠正月龄；早产儿才真正受影响，
      足月儿两者几乎重合，统一用预产期亦正确）
    - 已满 24 月龄           → 停止纠正，回到实际生日
    - 预产期明显不合法（早于生日 / 超前 140 天以上）→ 视为未填，不纠正

    ⚠ 最后一条是硬要求：`due_date` 是用户手填的自由文本日期，此前不做任何校验，
    一旦填错（例如把末次月经日或明年日期填进来），矫正月龄会整体偏移数月，
    生长百分位、发育里程碑、飞跃期全部跟着错，而且错得很"合理"，没人能看出来。

    返回 (basis_date, is_corrected)
    """
    b = parse_date(birthday)
    d = parse_date(due_date)
    if b is None:
        return None, False
    if d is not None and not _plausible_due_date(b, d):
        d = None
    if d is not None and (age_days is None or age_days <= 730):
        return d, True
    return b, False


def add_calendar_months(value, months: int) -> _dt.date | None:
    """按**日历月**推进日期（"满 N 月龄"的正确算法）。

    为什么不能用 "生日 + N×30.44 天"：月长不是 30.44 天，而是 28~31 天。
    +30.44×6 = +183 天，而满 6 月龄在 8 月出生时是 +184 天、在 2 月出生时是 +181 天，
    于是"6 月龄该打的疫苗"会被算到还没满 6 月龄的那一天，临床上属于提前接种。

    月末对齐：1/31 加 1 个月没有 2/31，退到 2/28（闰年 2/29），与 dateutil.relativedelta 一致。

    返回 date；入参不可解析时返回 None。
    """
    d = value if isinstance(value, _dt.date) else parse_date(value)
    if d is None:
        return None
    try:
        total = d.month - 1 + int(months)
    except (TypeError, ValueError):
        return None
    year = d.year + total // 12
    month = total % 12 + 1
    day = d.day
    while day >= 1:
        try:
            return _dt.date(year, month, day)
        except ValueError:
            day -= 1
    return None


def age_months_days(birthday, on_date=None) -> tuple[int, int] | None:
    """截至 on_date 的「已满 N 个月 + D 天」，全仓唯一的月龄天数口径。

    为什么必须用锚点比较、不能比较「日」：
    `if d.day < b.day: months -= 1` 对月末出生的孩子会少算一个月。
    1/31 出生、2/28 那天已经满 1 个月（add_calendar_months 月末回退到 2/28），
    但 28 < 31，旧写法得出「0 个月 28 天」——ASQ 问卷因此被判成不在任何
    施测窗口内，2 月龄问卷（窗口 1 个月 0 天 ~ 2 个月 30 天）本该命中却没命中。
    3/31 出生、4/30、8/31 出生、9/30 同理。

    做法：先按年月差试算锚点，锚点晚于当天才退一个月，再算余天。
    """
    b = parse_date(birthday)
    d = parse_date(on_date) or _dt.date.today()
    if b is None or d < b:
        return None
    months = (d.year - b.year) * 12 + (d.month - b.month)
    anchor = add_calendar_months(b, max(months, 0))
    if anchor is None:
        return None
    if anchor > d:
        months -= 1
        anchor = add_calendar_months(b, max(months, 0))
        if anchor is None:
            return None
    return months, (d - anchor).days


def age_months_floor(birthday, on_date=None) -> int | None:
    """只取「已满几个月」（整数日历月）。逻辑判断一律用这个，不要用天数除以 30.44。"""
    md = age_months_days(birthday, on_date)
    return None if md is None else md[0]


def corrected_age_months(birthday, due_date=None, ref_date=None) -> tuple[float, bool]:
    """返回 (用于展示/评估的月龄[支持小数], 是否为纠正月龄)。

    以 30.4375 天 = 1 个月的平均月长度换算（避免 //30 的累计漂移）。
    """
    b = parse_date(birthday)
    if b is None:
        return 0.0, False
    r = parse_date(ref_date) or _dt.date.today()
    age_days = max((r - b).days, 0)
    basis, corrected = effective_age_basis(birthday, due_date, age_days)
    eff_days = max((r - basis).days, 0)
    return round(eff_days / 30.4375, 1), corrected


# ==================== WHO 参考值插值 ====================


_REF_KEYS = ('p3', 'p15', 'p50', 'p85', 'p97')


def resolve_who_sex(gender) -> tuple[str, bool]:
    """把业务层的性别取值映射到 WHO 参考表的两条曲线。

    返回 (sex, is_unknown)；sex ∈ {'boy','girl'}。
    - boy/male/m/男/男宝 → boy
    - girl/female/f/女/女宝 → girl
    - 其他（None、''、'other'、未知）→ 落到 girl 曲线，但 is_unknown=True

    ⚠ 为什么必须集中在这里：全仓此前有 4 处各写一遍
    `'boy' if gender == 'boy' else 'girl'`（health_records、ai_engine._who_ref、
    analytics 两处）。它把 'other' 静默当女童，且一旦某人写成 `== 'girl'` 反向，
    整套百分位会整体错位一个性别。函数化后只有一处口径，且能把 is_unknown
    透出给上层标注"性别未知，按女童曲线估算"。
    """
    g = str(gender or '').strip().lower()
    if g in ('boy', 'male', 'm', '男', '男宝', '男童'):
        return 'boy', False
    if g in ('girl', 'female', 'f', '女', '女宝', '女童'):
        return 'girl', False
    return 'girl', True


def interpolate_reference(rows, age_in_days: float, clamp: bool = True) -> dict | None:
    """在 WHO 关键点之间做线性插值。

    rows: 按 age_in_days 升序的序列（dict 或 sqlite3.Row），
          每行含 age_in_days 与 p3/p15/p50/p85/p97。
    clamp:
      True （默认，向后兼容）→ 早于首点/晚于末点时钳制到端点
      False                → 越界返回 None，让调用方明确"无参考"而不是
                             拿 0 天或 1856 天的曲线去套一个 6 岁孩子

    ⚠ 钳制是"看起来正常、实际错误"的典型：一个 3 岁孩子用 1856 天（约 5.1 岁）
    的参考值评估，会被判成"偏轻"，而调用方完全无法察觉。
    """
    pts = []
    for r in rows:
        row = dict(r)
        a = row.get('age_in_days')
        if a is None:
            continue
        pts.append((float(a), row))
    if not pts:
        return None
    pts.sort(key=lambda t: t[0])

    x = float(age_in_days)
    if x <= pts[0][0] or x >= pts[-1][0]:
        if not clamp:
            return None
        edge = pts[0][1] if x <= pts[0][0] else pts[-1][1]
        return {k: edge.get(k) for k in _REF_KEYS}

    for i in range(len(pts) - 1):
        x0, r0 = pts[i]
        x1, r1 = pts[i + 1]
        if x0 <= x <= x1:
            t = (x - x0) / (x1 - x0) if x1 > x0 else 0.0
            out = {}
            for k in _REF_KEYS:
                v0, v1 = r0.get(k), r1.get(k)
                if v0 is None or v1 is None:
                    out[k] = v1 if v0 is None else v0
                else:
                    out[k] = round(v0 + (v1 - v0) * t, 3)
            return out
    return None


# WHO 表 5 个百分位对应的标准正态分位数（z）。
# p3/p97 是双侧 3%（±1.8808 SD），p15/p85 是 ±1 个 SD。
_Z_ANCHORS = (
    (-1.8808, 'p3'),
    (-1.0364, 'p15'),
    (0.0, 'p50'),
    (1.0364, 'p85'),
    (1.8808, 'p97'),
)

_Z_CLIP = 3.5  # 超出 ±3.5 SD 的估计没有意义，夹住以免给出 0.01%/99.99% 这种伪精度


def _z_from_ref(value: float, ref: dict) -> float | None:
    """把测量值映射到 z：在 5 个锚点之间按 (值 → z) 分段线性插值。

    ⚠ 这是百分位与 z 值的**唯一来源**。以前两者各算一套：
      · 百分位走锚点 z 空间插值（准确）；
      · z 值走 "sd ≈ (p85−p15)/2.0728" 的对称近似。
      结果同一条记录会给出互相矛盾的两组数：12 月龄 9.6kg 之类靠中间的还好，
      越到尾部越离谱 —— 恰好位于 P97 的值，百分位说 97.0，z 却说 +2.56
      （正态下相当于 P99.5），家长/医生看到「P97 却是 +2.56 SD」没法判断信哪个。
      现在统一由本函数算，两者必然自洽。
    """
    if ref is None or value is None:
        return None
    pairs = []
    for z, k in _Z_ANCHORS:
        v = ref.get(k)
        if v is None:
            return None
        pairs.append((float(v), z))
    if any(pairs[i][0] > pairs[i + 1][0] for i in range(len(pairs) - 1)):
        return None  # 锚点非单调，数据有问题，不猜

    v = float(value)
    if v <= pairs[0][0]:
        (v0, z0), (v1, z1) = pairs[0], pairs[1]
    elif v >= pairs[-1][0]:
        (v0, z0), (v1, z1) = pairs[-2], pairs[-1]
    else:
        v0, z0 = pairs[0]
        v1, z1 = pairs[1]
        for i in range(len(pairs) - 1):
            if pairs[i][0] <= v <= pairs[i + 1][0]:
                (v0, z0), (v1, z1) = pairs[i], pairs[i + 1]
                break
    if v1 == v0:
        return None
    z = z0 + (z1 - z0) * (v - v0) / (v1 - v0)
    return max(-_Z_CLIP, min(_Z_CLIP, z))


def percentile_from_ref(value: float, ref: dict) -> float | None:
    """在 **z 空间**插值出精确百分位（0~100，保留 1 位）。

    为什么不能"在数值空间对 p3/p15/p50/p85/p97 线性插值"：
    这 5 个点对应的 z 是 -1.88/-1.04/0/+1.04/+1.88，数值轴上并不等距（受分布偏度影响），
    直接连直线会把中段压平。实测 12 月龄男童 9.6kg：数值空间插值得 P28.9，
    z 空间得 P30.7，真实 LMS 约 P30.9 —— z 空间把误差从 2 个百分点降到 0.2 个。

    做法：先按 value 落在哪个相邻锚点区间，把 (值 → z) 线性插值，再用正态 CDF 反解百分位。
    （插值本身在 `_z_from_ref`，与 z 值共用同一套，避免两个数打架。）
    """
    z = _z_from_ref(value, ref)
    if z is None:
        return None
    try:
        pct = _NormalDist().cdf(z) * 100.0
    except (ValueError, OverflowError):
        return None
    return round(pct, 1)


def classify_percentile(value: float, ref: dict) -> str:
    """按 P3/P15/P50/P85/P97 六档分箱（与 percentile_from_ref 同一坐标系）。

    ⚠ 两处修正：
    1. 边界由 `<=` 改 `<`：恰好等于 P3 的值属于"正常偏下"而不是"<P3"，
       原来 P50 整点会被判成 P15-P50、P97 整点被判成 P85-P97，边界值系统性下沉一档。
    2. 分档改由百分位数值驱动，而不是拿 value 直接和 5 个锚点比大小。
       这样"界面显示 P30.7、标签却是 P15-P50/P50-P85 打架"的情况不会出现。
    """
    pct = percentile_from_ref(value, ref)
    if pct is None:
        return 'unknown'
    if pct < 3:
        return '<P3'
    if pct < 15:
        return 'P3-P15'
    if pct < 50:
        return 'P15-P50'
    if pct < 85:
        return 'P50-P85'
    if pct <= 97:      # ⚠ 必须 <=：五档边界值一律归**下一档起点**（P3→P3-P15、P50→P50-P85…），
                       #   原来这里写 < 97，恰好 P97 的值会被判成 ">P97"，
                       #   成了唯一一个"边界值升一档"的例外（与 P3 侧不对称）。
                       #   本仓百分位保留 1 位小数，96.96 四舍五入也是 97.0，
                       #   这种值标成 P85-P97 是稳妥方向。
        return 'P85-P97'
    return '>P97'


def z_score_approx(value: float, ref: dict) -> float | None:
    """近似 z-score：由 p3/p15/p50/p85/p97 五个锚点在 z 空间插值得到。

    **不是** WHO LMS，仅用于趋势/文案提示；UI 必须标注「估算」。锚点之间线性插值，
    极端值按 ±3.5 SD 夹住。

    ⚠ 曾经的写法是「sd ≈ (p85 − p15) / (2 × 1.0364)，再 (value − p50)/sd」——
    在 P15~P85 之间还挺像，越往尾部越失真：恰好 P97 的值会算成 +2.56 SD
    （正态下 P99.5），与同一条记录里的「百分位 = 97.0」自相矛盾。
    现在与 percentile_from_ref 共用 `_z_from_ref`，两者的换算关系恒等：
    `Φ(z) = 百分位`。锚点处照样精确（P85 → +1.0364）。
    """
    z = _z_from_ref(value, ref)
    if z is None:
        return None
    return round(z, 2)


# ==================== 生长速度分龄评估 ====================

# 体重速度正常带（g/day），按实际月龄分档。
# 口径：公开儿科教材常用中位区间并适度放宽为"正常带"，超出即提示偏快/偏慢。
_WEIGHT_BANDS = [
    # 0~3 月下界 20 → 26（第四十九轮）：AAP/CDC 对新生儿的常见增重是每天 26~30g，
    # 旧下界 20 会让 22g/天（明显偏慢）的宝宝被判「正常」，与新生儿摄入监测
    # （ai_engine.NEWBORN_MIN_GAIN_G_PER_DAY）两套阈值打架。
    (0, 3, 26, 35),
    (3, 6, 10, 25),
    (6, 12, 6, 18),
    (12, 24, 4, 12),
    (24, 999, 3, 9),
]

# 身高速度正常带（cm/day）：由常用 cm/月中位区间换算并放宽。
_HEIGHT_BANDS = [
    (0, 3, 0.07, 0.13),   # 约 2.1-3.9 cm/月
    (3, 6, 0.045, 0.09),  # 约 1.4-2.7 cm/月
    (6, 12, 0.030, 0.065),
    (12, 24, 0.020, 0.045),
    (24, 999, 0.014, 0.035),
]


def assess_weight_velocity(daily_g: float, age_months: float) -> str:
    """按月龄分档评估体重增速（g/day）"""
    return _velocity_verdict(daily_g, _band_for(_WEIGHT_BANDS, age_months))


def assess_height_velocity(daily_cm: float, age_months: float) -> str:
    """按月龄分档评估身高增速（cm/day）"""
    return _velocity_verdict(daily_cm, _band_for(_HEIGHT_BANDS, age_months))


def velocity_band(kind: str, age_months: float):
    """返回按月龄分档的速度正常带（公开取用点，调用方不必复制阈值）。

    kind='weight'（g/天）或 'height'（cm/天）。月龄未知返回 None。
    单位换算是为文案服务：low_per_month / high_per_month 让接口和界面能写出
    「同期正常带 90~270 g/月」这类可核对的数字，而不是只给一个「正常/偏慢」。
    """
    if kind == "weight":
        bands, unit = _WEIGHT_BANDS, "g/天"
    elif kind == "height":
        bands, unit = _HEIGHT_BANDS, "cm/天"
    else:
        return None
    band = _band_for(bands, age_months)
    if band is None:
        return None
    low, high = band
    return {
        "low": low,
        "high": high,
        "unit": unit,
        "low_per_month": round(low * 30, 2),
        "high_per_month": round(high * 30, 2),
    }


def _band_for(bands, age_months: float):
    if age_months is None:
        return None
    for lo, hi, low, high in bands:
        if lo <= age_months < hi:
            return (low, high)
    return None


def _velocity_verdict(value: float, band) -> str:
    if band is None or value is None:
        return '正常'
    low, high = band
    if value < low:
        return '偏慢'
    if value > high:
        return '偏快'
    return '正常'


# 生长速度的最小可判断跨度：短于 14 天的两点之差，主要反映测量误差与日内波动，
# 不足以支撑"偏快/偏慢"结论（体重日波动可达 ±30~50g，身长单次测量差 0.5cm 很常见）。
VELOCITY_MIN_SPAN_DAYS = 14


def velocity_from_points(points, min_span_days: int = VELOCITY_MIN_SPAN_DAYS):
    """由多时点测量序列估计**每日**生长速度。

    points: [(日期或 'YYYY-MM-DD', 数值), ...]，可乱序、可含 None。
    返回 {daily, span_days, n, reliable} 或 None（有效点不足 2 个 / 跨度为 0）。

    为什么不用"最后两条相减"：
    1. 相邻两次记录往往只隔 1~3 天（家长连着量），相除会把秤的 ±50g 误差放大成
       ±50g/天 的"速度"，而婴儿真实速度是 20~35g/天 —— 结论纯噪声。
    2. 只用末两点等于丢掉全部历史，中间一次录错（少打个小数点）就直接翻转结论。
    3 点以上改用最小二乘斜率，对单点噪声不敏感。

    reliable=False 表示跨度不足 min_span_days，调用方应给出"数据太短，暂不评估"
    而不是照常输出偏快/偏慢。
    """
    pts = []
    for item in points or []:
        try:
            d, v = item[0], item[1]
        except (TypeError, IndexError):
            continue
        dd = d if isinstance(d, _dt.date) else parse_date(d)
        if dd is None or v is None:
            continue
        try:
            pts.append((dd, float(v)))
        except (TypeError, ValueError):
            continue
    if len(pts) < 2:
        return None
    pts.sort(key=lambda t: t[0])
    base = pts[0][0]
    xs = [float((d - base).days) for d, _ in pts]
    ys = [v for _, v in pts]
    span = xs[-1] - xs[0]
    if span <= 0:
        return None

    if len(pts) >= 3 and len(set(xs)) >= 2:
        mx = sum(xs) / len(xs)
        my = sum(ys) / len(ys)
        den = sum((x - mx) ** 2 for x in xs)
        slope = (sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den) if den else 0.0
    else:
        slope = (ys[-1] - ys[0]) / span

    return {
        'daily': round(slope, 5),
        'span_days': int(span),
        'n': len(pts),
        'reliable': span >= min_span_days,
    }


# ==================== Wonder Weeks 飞跃期 ====================

# Wonder Weeks（飞跃期）10 次的时间窗，单位：出生后周数（自预产期起算）。
# 官方给的是"约第 N 周开始、持续 1~5 周不等"，不是一个点。
# 此前把 5/8/12/17/26/36/44/53/61/72 当单点、再各 ±1 周当区间，
# 第 4 次（官方 15~19 周）会被算成 16~18 周，把"已经开始"的家长判成"还没到"。
LEAP_WINDOWS = [
    (4, 6),
    (7, 9),
    (11, 13),
    (14, 19),
    (22, 26),
    (33, 37),
    (41, 46),
    (51, 55),
    (59, 64),
    (70, 75),
]

# 兼容旧引用（只取起始周，不要再用它算区间）
LEAP_WEEKS = [w[0] for w in LEAP_WINDOWS]

_LEAP_DESCRIPTIONS = {
    1: '感官变化 - 对光线和声音更敏感',
    2: '模式认知 - 开始识别简单模式',
    3: '平滑运动 - 动作更加流畅',
    4: '事件感知 - 理解事件顺序',
    5: '关系认知 - 理解事物间关系',
    6: '分类能力 - 开始分类和排序',
    7: '序列理解 - 理解步骤和顺序',
    8: '目标导向 - 开始有目的地行动',
    9: '声音实验 - 发出各种声音',
    10: '社交互动 - 更主动与人互动',
}


def leap_base_date(birthday, due_date=None):
    """飞跃期以预产期为基准（Wonder Weeks 理论）；未填预产期则退回生日。"""
    return parse_date(due_date) or parse_date(birthday)


def build_leap_schedule(birthday, due_date=None) -> list[dict] | None:
    """生成 10 次飞跃期的起止日期（区间取官方时间窗，不再是单点 ±1 周）。"""
    base = leap_base_date(birthday, due_date)
    if base is None:
        return None
    schedule = []
    for i, (start_week, end_week) in enumerate(LEAP_WINDOWS, 1):
        try:
            start = base + _dt.timedelta(weeks=start_week)
            end = base + _dt.timedelta(weeks=end_week)
        except (OverflowError, ValueError):
            # 历史脏生日（如 9999-12-31）加上 75 周会溢出年份上限 → 500
            return None
        schedule.append({
            'leap_number': i,
            'start_date': start.strftime('%Y-%m-%d'),
            'end_date': end.strftime('%Y-%m-%d'),
            'start_week': start_week,
            'end_week': end_week,
            'description': _LEAP_DESCRIPTIONS.get(i, '发育飞跃期'),
        })
    return schedule
