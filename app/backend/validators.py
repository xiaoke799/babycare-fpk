#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
共享数据验证函数。
提供数值范围校验、枚举值校验、文本长度限制等。
设计原则：防御性校验 + 清晰错误信息 + 不破坏已有合法数据。
"""

import datetime
import math

# ==================== 数值范围定义 ====================

# 喂奶量：0-2000ml（单次最大 2L，覆盖极端情况）
AMOUNT_MIN = 0.0
AMOUNT_MAX = 2000.0

# 身高：30-200cm（新生儿到成人）
HEIGHT_MIN = 30.0
HEIGHT_MAX = 200.0

# 体重：0.5-50kg（早产儿到幼儿）
WEIGHT_MIN = 0.5
WEIGHT_MAX = 50.0

# BMI：5-50（极端范围覆盖）
BMI_MIN = 5.0
BMI_MAX = 50.0

# 头围：20-60cm
HEAD_CIRC_MIN = 20.0
HEAD_CIRC_MAX = 60.0

# 时长：0-1440分钟（24小时）
DURATION_MIN = 0
DURATION_MAX = 1440

# ==================== 枚举值定义 ====================

# bottle_breast = 瓶喂母乳（挤出母乳用奶瓶喂）：有 ml 奶量、无哺乳侧/亲喂时长，
# 与 bottle 一样计入奶量统计。喂水/补剂/洗澡不走这里——它们是水量/剂量/事件，
# 若混进 feeding_records.amount 会污染「今日奶量」（dashboard 用 SUM(amount)）。
VALID_FEEDING_TYPES = {"breast", "bottle", "bottle_breast", "solid", "mixed"}
# 🔴 「奶量(ml)」口径单一真值源：只有这些类型按毫升记录。
#    solid 是克，任何标 ml 的统计/文案都不得把它加进来（会虚高）。
#    SQL 侧（analytics.MILK_TYPES_SQL）与 Python 侧求和都从这里派生。
MILK_FEEDING_TYPES = {"breast", "bottle", "bottle_breast", "mixed"}
VALID_DIAPER_TYPES = {"wet", "dirty", "both", "dry"}
VALID_SLEEP_QUALITY = {"good", "normal", "poor"}
# babies API 允许 other（未指定/不愿透露），枚举与写入接口保持一致
VALID_BABY_GENDERS = {"boy", "girl", "other"}
VALID_FEEDING_SIDES = {"left", "right", "both"}
# 日常照护事件（care_events.event_type）。洗澡/按摩/玩耍/游泳/户外是「时长型」，
# 喝水/补剂是「剂量型」（amount + unit），other 兜底 —— 前端表单按类型切换字段。
# 日常照护类型（有独立入口/有时长或剂量语义）
VALID_DAILY_CARE_TYPES = {
    "bath", "massage", "play", "swim", "outdoor", "water", "supplement", "other",
    "wash_face",   # 卫生：洗脸（洗澡/游泳已有 bath/swim）
}
# 锻炼早教：照纸质记录本 5 组 16 项。打卡=记一条带时间的 care_event，
# 与洗澡等共用一张表（不另建打卡表，避免同一件事两条录入路径）。
# ⚠ 单独成一个集合：周报要按「本周做了几项早教」统计（distinct），
#   靠一堆 if 从 VALID_CARE_EVENT_TYPES 里筛会又造一个真值源。
VALID_EARLY_LEARN_TYPES = {
    "touch", "feel_ball", "passive_exercise", "gas_exercise",          # 抚触/触感球/被动操/排气操
    "roll_over", "pull_sit", "vestibular",                              # 大动作
    "track_card", "grasp", "foot_piano",                                # 精细动作认知
    "language_eye", "reading", "music_bell",                            # 语言
    "peekaboo", "mirror", "head_butt",                                  # 游戏
}
VALID_CARE_EVENT_TYPES = VALID_DAILY_CARE_TYPES | VALID_EARLY_LEARN_TYPES
# 补剂种类（care_events.substance）：照纸质记录本，喝水已有独立 water 类型，
# 这里只列真正需要「种类」维度的营养补充剂，便于统计「本月 D3 补了几次」。
VALID_SUPPLEMENT_SUBSTANCES = {"AD", "D3", "DHA", "益生菌", "铁剂", "乳糖酶", "其他"}
# 大便性状/量（diaper_records）：纸质记录本有这两列，带去医院医生会问。
VALID_STOOL_TEXTURES = {"稀水", "糊状", "软条", "干硬", "其他"}
VALID_STOOL_AMOUNTS = {"少", "中", "多"}
# 剂量单位白名单：补剂剂量单位五花八门（1 粒维D / 0.5ml 铁剂 / 400IU），
# 不收到白名单里会出现「粒」「粒装」「1粒」各写一遍，统计没法汇总。
VALID_DOSE_UNITS = {"ml", "粒", "滴", "片", "包", "g", "IU"}

# 秒级时长（左右侧哺乳计时器用）：上限 24 小时
SECONDS_MAX = 86400

# ==================== 文本长度限制 ====================

NOTE_MAX_LENGTH = 2000       # 备注字段
TITLE_MAX_LENGTH = 200      # 标题字段
CONTENT_MAX_LENGTH = 5000   # 日记/描述字段
NAME_MAX_LENGTH = 100       # 名称字段



def _to_finite_float(value):
    """转有限浮点数；非数字 / NaN / ±Infinity 一律返回 None。

    为什么必须单独拦：只写 `if v < MIN or v > MAX` 时 NaN 与任何数比较都是 False，
    于是 "nan" 一路过闸写进库里 —— sqlite 把 NaN 存成 NULL（数值静默丢失），
    而 POST 回显的 jsonify 会吐出字面量 NaN（浏览器 JSON.parse 直接抛错，
    记录其实已经写进去了，用户一刷新才发现/或重复提交）。Infinity 同理会把
    整个列表接口的 JSON 变成不可解析，或让求和/排序变成 inf。

    `float("inf")` 会被区间判断拦住，但 `int(float("inf"))` 抛的是 OverflowError
    而不是 ValueError —— 所以这里统一先判 isfinite，转换点不再各自 try。
    """
    try:
        v = float(value)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(v):
        return None
    return v


def validate_amount(value, field_name="奶量"):
    """验证奶量/食物量"""
    if value is None:
        return True, None, None
    v = _to_finite_float(value)
    if v is None:
        return False, None, f"{field_name}必须为数字"
    if v < AMOUNT_MIN or v > AMOUNT_MAX:
        return False, None, f"{field_name}需在 {AMOUNT_MIN}-{AMOUNT_MAX}ml 之间"
    return True, v, None


def validate_height(value, field_name="身高"):
    """验证身高"""
    if value is None:
        return True, None, None
    v = _to_finite_float(value)
    if v is None:
        return False, None, f"{field_name}必须为数字"
    if v < HEIGHT_MIN or v > HEIGHT_MAX:
        return False, None, f"{field_name}需在 {HEIGHT_MIN}-{HEIGHT_MAX}cm 之间"
    return True, v, None


def validate_weight(value, field_name="体重"):
    """验证体重"""
    if value is None:
        return True, None, None
    v = _to_finite_float(value)
    if v is None:
        return False, None, f"{field_name}必须为数字"
    if v < WEIGHT_MIN or v > WEIGHT_MAX:
        return False, None, f"{field_name}需在 {WEIGHT_MIN}-{WEIGHT_MAX}kg 之间"
    return True, v, None


def validate_bmi(value, field_name="BMI"):
    """验证 BMI"""
    if value is None:
        return True, None, None
    v = _to_finite_float(value)
    if v is None:
        return False, None, f"{field_name}必须为数字"
    if v < BMI_MIN or v > BMI_MAX:
        return False, None, f"{field_name}需在 {BMI_MIN}-{BMI_MAX} 之间"
    return True, v, None


def validate_head_circumference(value, field_name="头围"):
    """验证头围"""
    if value is None:
        return True, None, None
    v = _to_finite_float(value)
    if v is None:
        return False, None, f"{field_name}必须为数字"
    if v < HEAD_CIRC_MIN or v > HEAD_CIRC_MAX:
        return False, None, f"{field_name}需在 {HEAD_CIRC_MIN}-{HEAD_CIRC_MAX}cm 之间"
    return True, v, None


def validate_duration(value, field_name="时长"):
    """验证时长（分钟）"""
    if value is None:
        return True, None, None
    f = _to_finite_float(value)
    if f is None:
        return False, None, f"{field_name}必须为整数"
    v = int(f)
    if v < DURATION_MIN or v > DURATION_MAX:
        return False, None, f"{field_name}需在 {DURATION_MIN}-{DURATION_MAX} 分钟之间"
    return True, v, None


def validate_enum(value, valid_set, field_name="类型"):
    """验证枚举值。

    空串按「没填」处理，返回 None 而不是报错：前端下拉的「请选择/未评」项 value 就是 ''，
    （比如睡眠质量的"未评"），当成非法值会让整条记录保存失败。必填字段在路由里另有
    `if not value: 400` 兜底，不会因此放过空值。
    """
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return True, None, None
    if str(value).lower() not in valid_set:
        return False, None, f"{field_name}无效，有效值：{', '.join(sorted(valid_set))}"
    return True, str(value).lower(), None


def validate_text_length(value, max_length, field_name="文本"):
    """验证文本长度。

    list/dict/tuple/set 直接判非法（不做 str() 强转）：请求体里把 object/list 传进
    文本列时，str() 会把它变成 "['a']" / "{'a': 1}" 静默入库；而没走本函数的
    路由直接把它绑给 sqlite，会抛 InterfaceError → 500。文本列只收标量。
    """
    if value is None:
        return True, None, None
    if isinstance(value, (list, dict, tuple, set)):
        return False, None, f"{field_name}必须为文本"
    s = str(value)
    if len(s) > max_length:
        return False, None, f"{field_name}超出最大长度 {max_length} 字符（当前 {len(s)}）"
    return True, s, None


def as_flag(value, field_name="标记", default=0):
    """布尔标志位归一化。返回 (ok, 0/1, 错误)。

    只认 bool / 0 / 1 / '0' / '1' / 'true' / 'false'（大小写不敏感）；
    空值用 default。旧写法 `1 if data.get(k) else 0` 会把字符串 "false" 当 1、
    把 ['x'] 当 1（静默反转语义），也会让对象类型一路入库。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return True, default, None
    if isinstance(value, bool):
        return True, 1 if value else 0, None
    if isinstance(value, (int, float)):
        if math.isfinite(value) and value in (0, 1):
            return True, int(value), None
        return False, None, f"{field_name}格式无效"
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true"):
            return True, 1, None
        if low in ("0", "false"):
            return True, 0, None
    return False, None, f"{field_name}格式无效"


def as_text(value, field_name="文本", max_length=None, default=""):
    """请求体文本字段的统一归一化：返回 (ok, 文本, 错误)。

    None → default；list/dict/tuple/set 判非法（路由据此回 400，而非 500 或
    把 "['a']" 存进库）；其余标量转 str；给了 max_length 就顺带卡长度。
    路由里凡是「data.get(...) 直接 strip() / 直接绑 sqlite」的文本字段都应走这里。
    """
    if value is None:
        return True, default, None
    if isinstance(value, (list, dict, tuple, set)):
        return False, None, f"{field_name}必须为文本"
    s = str(value)
    if max_length is not None and len(s) > max_length:
        return False, None, f"{field_name}超出最大长度 {max_length} 字符（当前 {len(s)}）"
    return True, s, None


def truncate_text(value, max_length):
    """截断文本到指定长度（静默处理，不报错）"""
    if value is None:
        return None
    s = str(value)
    if len(s) > max_length:
        return s[:max_length]
    return s


def now_local_str():
    """当前本地时间 'YYYY-MM-DD HH:MM:SS'。

    不要 new Date().toISOString().slice(0,10) 那套：那是 UTC，东八区早上 8 点前会差一天。
    """
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def validate_datetime(value, field_name="时间", default_now=False):
    """归一化时间为 'YYYY-MM-DD HH:MM:SS'。返回 (ok, 值, 错误)。

    库里时间一律存这个格式：前端 datetime-local 给的是 'YYYY-MM-DDTHH:MM'，
    快捷按钮给的是 'YYYY-MM-DD HH:MM:SS'，两种混存会让按日期范围筛选漏记录
    （字符串比较时 'T' > ' '，带 T 的下午记录会被 '当天 23:59:59' 挡在门外）。
    """
    if value in (None, ""):
        if default_now:
            return True, now_local_str(), None
        return True, None, None

    raw = str(value).strip()
    text = raw.replace("T", " ").replace("/", "-").strip()

    fmt_used = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(text, fmt)
            fmt_used = fmt
            break
        except ValueError:
            continue
    if fmt_used is None:
        return False, None, f"{field_name}格式无法识别：{raw}，请用 YYYY-MM-DD HH:MM"

    if fmt_used == "%Y-%m-%d":
        # 只给到日期：落到当天 12:00，避免凌晨/未来时刻把统计日算错
        dt = dt.replace(hour=12, minute=0, second=0)

    # 年份收口：9999 年入库后任何「+N 天」计算（疫苗计划/随访推荐/飞跃期预测）
    # 都会 OverflowError → 500；0001 年同理会让年龄为十几万天。合理人生范围足够。
    if not (1900 <= dt.year <= 2100):
        return False, None, f"{field_name}年份超出合理范围（1900-2100）"

    return True, dt.strftime("%Y-%m-%d %H:%M:%S"), None


# 记录类时间的未来容差：给设备时钟漂移留 10 分钟，再往后一律当「不可能发生的事」
FUTURE_TOLERANCE_MIN = 10


def validate_record_time(value, field_name="时间", tolerance_min=None, default_now=False):
    """归一化**记录类**时间，并拒绝「明显晚于现在」的时刻。

    为什么要单拎一条（2026-12-27 破坏性实测复现）：手机时区/时钟错乱或手输错年份时，
    一条 2026-12-29 的喂奶记录可以顺利入库；而「上次喂奶」「距上次多久」「预计下次」
    全都按 MAX(time) 算 —— 从那以后「上次」永远停在未来，提醒条再也不响，
    报表还会把未来那条算进「最近 7 天」。所以记录时间不许超过 now + 10 分钟。

    注意：预约类（疫苗计划、随访预约、提醒 remind_at）不走这条，那些天生是未来时间。
    """
    ok, dt_text, err = validate_datetime(value, field_name, default_now=default_now)
    if not ok:
        return False, None, err
    if not dt_text:
        return True, None, None

    tol = FUTURE_TOLERANCE_MIN if tolerance_min is None else tolerance_min
    try:
        parsed = datetime.datetime.strptime(dt_text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return True, dt_text, None
    if (parsed - datetime.datetime.now()).total_seconds() > tol * 60:
        return False, None, (
            f"{field_name}（{parsed:%Y-%m-%d %H:%M}）晚于当前时间，"
            "请检查手机时间，或改成已经发生的时间"
        )
    return True, dt_text, None


def validate_date(value, field_name="日期", default_today=False):
    """归一化**纯日期**为 'YYYY-MM-DD'。返回 (ok, 值, 错误)。

    与 validate_datetime 的区别：保留日期语义，不补 12:00:00。
    出牙 / 辅食 / 囟门 / 飞跃期 这些表的日期列是 DATE 语义，若存成带时间的字符串，
    `ORDER BY <日期> DESC` 与按日期筛选会出现"同一天的数据排不到一起"的怪现象，
    前端按天分组也会错位。
    """
    if value in (None, ""):
        if default_today:
            return True, datetime.datetime.now().strftime("%Y-%m-%d"), None
        return True, None, None

    raw = str(value).strip()
    text = raw.replace("T", " ").replace("/", "-").strip()
    text = text.split(" ")[0]          # 也接受 'YYYY-MM-DD HH:MM:SS'，只取日期部分
    try:
        dt = datetime.datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        return False, None, f"{field_name}格式应为 YYYY-MM-DD"
    if not (1900 <= dt.year <= 2100):
        return False, None, f"{field_name}年份超出合理范围（1900-2100）"
    return True, dt.strftime("%Y-%m-%d"), None


def parse_datetime(value):
    """宽松解析库里的时间字符串 → datetime，解析不了返回 None。

    兼容 'YYYY-MM-DD HH:MM:SS'、'... HH:MM'（无秒）以及带 T 的 datetime-local 格式。
    统计、提醒调度、摘要到处都要解析，统一在这里，别各写一份。
    """
    if not value:
        return None
    text = str(value).replace("T", " ").strip()[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def validate_seconds(value, field_name="时长"):
    """验证秒级时长（左右侧哺乳计时器）。0 视为未填，返回 None。"""
    if value in (None, ""):
        return True, None, None
    f = _to_finite_float(value)
    if f is None:
        return False, None, f"{field_name}必须为数字（单位：秒）"
    v = int(round(f))
    if v < 0 or v > SECONDS_MAX:
        return False, None, f"{field_name}需在 0-{SECONDS_MAX} 秒之间"
    return True, (v if v > 0 else None), None
