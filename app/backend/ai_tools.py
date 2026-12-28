# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
小萌 AI 工具集（Function Calling / Tool Use）。

提供让 LLM 通过结构化 JSON 调用本项目数据操作能力的工具集，
涵盖：查询、创建、分析、删除四大类。所有工具均经过参数校验，
统一通过 ToolRegistry + ToolExecutor 调度执行。

每个工具定义遵循 OpenAI function calling 规范（name + description +
parameters JSON Schema），可被直接序列化后发给 LLM。

安全规则：
- 所有写操作（create / update / delete）只对当前选中宝宝 (baby_id) 生效
- 字段类型、范围、长度全部校验（validators.py）
- 所有 SQL 参数化执行（无字符串拼接）
- 删除操作前强制确认 (confirm=True)，防止误删
"""

from __future__ import annotations

import datetime
import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from utils import get_db
from notifier.event_outbox import emit_record_event
from validators import (
    validate_amount,
    validate_duration,
    validate_enum,
    validate_height,
    validate_head_circumference,
    validate_text_length,
    validate_weight,
    VALID_FEEDING_TYPES,
    VALID_FEEDING_SIDES,
    MILK_FEEDING_TYPES,
    VALID_DIAPER_TYPES,
    VALID_CARE_EVENT_TYPES,
    VALID_EARLY_LEARN_TYPES,
    VALID_DOSE_UNITS,
    VALID_SUPPLEMENT_SUBSTANCES,
    DURATION_MAX,
    NOTE_MAX_LENGTH,
    NAME_MAX_LENGTH,
    as_flag,
    as_text,
)
# 照护类型的中文标签真值源（与 CSV/时间线/前端同一份）。
# 模型拿到 {"bath": 3, "track_card": 2} 只会照着念英文键，或者把 track_card
# 当成"轨道卡"瞎猜；给中文标签它才答得出「追视卡做了 2 次」。
from blueprints.care_events import CARE_EVENT_TYPE_LABEL

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 工具定义（OpenAI function calling 格式）
# ---------------------------------------------------------------------------

# validators 里的类型集合是 set，直接塞进 JSON Schema 会导致 json.dumps 报
# "Object of type set is not JSON serializable"，工具定义就发不出去。
# 统一转成排序后的列表：既可序列化，顺序也稳定（提示词可复现）。
FEEDING_TYPE_LIST = sorted(VALID_FEEDING_TYPES)
DIAPER_TYPE_LIST = sorted(VALID_DIAPER_TYPES)

# 取值范围对齐前端下拉框（app.js 的 diaperColor / skin_condition / side 选项）
VALID_DIAPER_COLORS = {"black", "brown", "green", "yellow", "other"}
VALID_SKIN_CONDITIONS = {"normal", "slight_red", "rash", "severe_rash"}
# VALID_FEEDING_SIDES 来自 validators（喂奶路由与 AI 工具共用同一份枚举）
DIAPER_COLOR_LIST = sorted(VALID_DIAPER_COLORS)
SKIN_CONDITION_LIST = sorted(VALID_SKIN_CONDITIONS)
FEEDING_SIDE_LIST = sorted(VALID_FEEDING_SIDES)

# 健康记录类型 → 中文名（与 blueprints/health.py::add_health_record 保持一致）。
# fever/doctor/medication 是前端「健康记录」页在用的类型；routine/vaccine 那套是
# 「体检记录」页的。两边共用 health_records 表，所以枚举必须合起来。
HEALTH_TYPE_NAMES = {
    "fever": "发烧",
    "doctor": "就医",
    "medication": "用药",
    "routine": "常规体检",
    "vaccine": "疫苗接种",
    "dental": "口腔检查",
    "eye": "视力检查",
    "blood": "血液检查",
    "other": "其他",
}
HEALTH_TYPE_LIST = list(HEALTH_TYPE_NAMES)


def get_tool_definitions(baby_id: Optional[int] = None,
                         include_create_records: bool = True) -> List[Dict[str, Any]]:
    """返回当前可用工具的 JSON Schema 列表。

    include_create_records=False 时不注入 create_* 五个「新增记录」工具
    （2026-10-17 用户拍板：对话内记录统一走确认卡——模型自主直写没有确认框，
    与「每次记录前都要弹框」的要求冲突，还会和确认卡重复写入同一条；
    用户在对话框描述一件事，由 extract-auto 识别 → 确认卡 → 点「记下来」落库）。
    查询/分析/update/delete 工具不受影响。
    唯一例外是 create_reminder（迭代 13）：提醒不是事件记录，确认卡没有这种卡，
    不放开它「帮我设个提醒」永远答不了——见下面过滤处的注释。
    """
    tools = [
        {
            "name": "query_baby_info",
            "description": (
                "查询宝宝的基本信息（姓名、性别、出生日期、现在多大）以及各表的记录总条数"
                "（喂养/睡眠/如厕/生长/健康档案）。年龄直接引用 age_text（「2 个月 8 天」/「4 天」）"
                "和 age_days，性别引用 gender_text，不要自己拿生日和今天相减。"
                "stats 里全是**记录条数**，不是时长也不是奶量（sleep_count 不是小时数）："
                "问「一共睡了多久」「这周喝了多少奶」要用 analyze_baby_data。"
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "query_records",
            "description": "按类型与时间范围查询宝宝的记录列表。支持: feeding(喂养/辅食), sleep(睡眠), diaper(如厕), growth(生长), health(健康档案/看诊类记录，只含健康记录里的体温、用药文本), care(日常照护: 洗澡/抚触/玩耍/游泳/户外/喝水/补剂), temperature(体温计测温记录，家长问「体温多少」用它), medication(用药记录), vaccine(已接种疫苗), pumping(吸奶), teething(出牙), milestone(成长里程碑与「第一次」), allergy(辅食过敏测试), solid_food(辅食添加史: 吃过什么、什么反应), checkup(体检记录), fontanelle(囟门), allergy_history(过敏史: 已确认的过敏原与严重程度), asq(ASQ 发育筛查结果), leap(成长飞跃期)。返回值注意单位：哺乳时长是 left_duration_seconds / right_duration_seconds（单位秒），同名的 *_text 已经是「10分8秒」说法，回答家长时直接引用 *_text，禁止把秒数当分钟。吸奶（pumping）也是同一套：左右侧时长在 *_duration_seconds（秒）与 *_duration_text，duration_minutes / duration_text 是「总分钟数」，两者别混。如厕（wet 小便 / dirty 大便 / both 大小便 / dry 干爽）、颜色、臀部皮肤、睡眠质量与 is_nap（白天小憩 / 夜间睡眠 / 未判定）、测温部位与是否达到发烧阈值、健康记录类型，全部带 *_text 中文说法，直接引用。牙位、过敏结论、里程碑分类、辅食分类与反应、体检/ASQ 结论、囟门状态都带 *_text 中文说法，直接引用即可，不要念 tooth_code、reaction=mild、result=refer 这类编码。teething / milestone / allergy / solid_food / checkup / fontanelle / allergy_history / asq / leap 是「状态清单/长期档案」不是「近期活动」，不受 days 限制（返回全部历史）。问疫苗打了几针、下一针什么时候，用 query_vaccine_summary 而不是这里的 vaccine。用药（medication）的剂量看 dose_text（「5ml」「半片」这类家长说法）：dosage_unit 可能是这张表的默认值 mg，dose_unit_conflict 为 true 时别把两个单位拼起来念；medication 查出 0 条而家长说的是看病时写在健康档案里的用药文本时，改查 health（看诊记录）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "record_type": {
                        "type": "string",
                        "enum": ["feeding", "sleep", "diaper", "growth", "health", "care",
                                 "temperature", "medication", "vaccine", "pumping",
                                 "teething", "milestone", "allergy",
                                 "solid_food", "checkup", "fontanelle", "allergy_history",
                                 "asq", "leap"],
                        "description": "要查询的记录类型（care=洗澡/按摩/玩耍/游泳/户外/喝水/补剂等日常照护；temperature=体温页记的体温；vaccine=已接种的疫苗；teething=出牙；milestone=成长里程碑/第一次；allergy=辅食过敏测试；solid_food=辅食添加史；checkup=体检；fontanelle=囟门；allergy_history=过敏史；asq=ASQ 筛查；leap=飞跃期）",
                    },
                    "days": {
                        "type": "integer",
                        "description": "查询最近多少天的记录，默认 7（长期档案类类型忽略此参数，始终返回全部历史）",
                        "default": 7,
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 20",
                        "default": 20,
                    },
                },
                "required": ["record_type"],
            },
        },
        {
            "name": "query_vaccine_summary",
            "description": "查询疫苗进度：已经打了几针、下一针什么时候打（疫苗名+剂次）、有哪些计划日期已过但没记接种的针、有没有接种后不良反应。合并了新旧两张疫苗表（vaccine_details + vaccines）去重，不会漏数据。家长问「疫苗打了几针」「下一针什么时候」「有没有漏打」「上次打针有没有反应」都用它，不要用 query_records 的 vaccine（那张只含已接种，问不到下一针）。note 非空时要按它说明（例如可能只是漏记，不是漏打）。",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "query_teeth_summary",
            "description": "查询出牙进度：乳牙共 20 颗，已经长了几颗、还差几颗、哪几颗还没长（按右上/左上/左下/右下分象限）。家长问「长了几颗牙」「还差几颗」「上牙长齐了吗」「哪颗还没长」就用它；只想知道每颗牙具体哪天长的，用 query_records 的 teething。返回值 erupted_count 是已长颗数、remaining_count 是还差几颗、missing_teeth 是还没长的牙位中文名、missing_by_quadrant 是各象限还差几颗，直接引用，不要让家长自己数；note 非空时要按它说明（例如有记录没牙位编码时，名单可能包含其实已长的牙）。",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "query_reminders",
            "description": "查询提醒清单：① 在吃哪些药、剂量、频次、下次吃药时间（用药提醒）；② 体检/疫苗/自定义提醒哪天到期、今天要做哪些、有没有过期没打卡的。家长问「今天要吃什么药」「下次什么时候吃药」「有没有要体检的提醒」「疫苗提醒还有几天」用它。注意：提醒只是「该做了」的清单，不代表已经吃过/已经做过——问「吃了吗」要用 query_records 查 medication 记录；返回 note 非空时要照着说明，不要断言家长漏做。窗口只有 days 天（默认 7），更远的未完成提醒放在 beyond_window / beyond_window_count 里：家长问「有没有体检/疫苗提醒」「下次体检哪天」时不能只看窗口内就答「没有」，beyond_window 非空就照实报出；要看更远就把 days 调大（最大 365）。返回的 completed 是已经打完/做完的，不要算进「还要做几件」。返回的 notification_switches 是「设置 → 通知」里对应推送开关的真实状态：false 表示提醒设了也不会响，家长问「设了提醒怎么没提醒我」时先看它再下结论。要把某条提醒改时间、标记已做、停用或删掉，用 update_record / delete_record，record_type 传 medication_reminder 或 health_reminder，不要删了重加。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "往后看几天内到期的健康提醒，默认 7 天，最多 365。过期的提醒不受这个窗口限制，总会单独列出来；窗口外更远的未完成提醒不会消失，会列在 beyond_window 里并附说明。",
                    },
                    "include_completed": {
                        "type": "boolean",
                        "description": "是否把已完成/已打卡的提醒也算进来，默认 false。",
                    },
                    "include_inactive": {
                        "type": "boolean",
                        "description": "是否把已停用的用药提醒也算进来，默认 false。",
                    },
                },
            },
        },
        {
            "name": "create_reminder",
            "description": "新增一条提醒（注意：提醒是「以后该做的事」，不是已经发生的事）。两种：① record_type=medication_reminder 用药提醒——药名、剂量、频次、几点提醒；② record_type=health_reminder 健康提醒——体检/疫苗/自定义待办，哪天到期。家长说「帮我设个每天八点吃维生素 D 的提醒」「提醒我下个月 5 号去体检」「两周后要打疫苗，提醒我」就用它。缺关键信息（药名、几点提醒、到期日）先问一句，不要自己编时间；相对日期（下个月 5 号、两周后）先换算成具体日期再传。建完把药名/时间/频次复述一遍，并说明这只是提醒、不代表已经吃过。返回里带 notification_hint 时，必须把这句一起告诉家长（意思是「提醒设好了，但通知开关关着、到点不会响」），不许说成「到点会提醒你」；notification_enabled=false 是同一个意思，别忽略。改或删已存在的提醒用 update_record / delete_record，不要删了重加。",
            "parameters": {
                "type": "object",
                "properties": {
                    "record_type": {
                        "type": "string",
                        "enum": ["medication_reminder", "health_reminder"],
                        "description": "medication_reminder=用药提醒（吃哪个药、几点吃）；health_reminder=健康提醒（体检/疫苗/自定义待办，哪天到期）。",
                    },
                    "medication_name": {
                        "type": "string",
                        "description": "药名，例如「维生素 D」「布洛芬混悬液」。用药提醒必填。",
                    },
                    "dosage": {
                        "type": "string",
                        "description": "剂量，例如「400IU」「5ml」。用药提醒可选。",
                    },
                    "frequency": {
                        "type": "string",
                        "description": "频次，例如「每天一次」「每 8 小时」。用药提醒可选。",
                    },
                    "reminder_time": {
                        "type": "string",
                        "description": "提醒时间（每天几点吃），格式 YYYY-MM-DD HH:MM，也可以只给时刻（如 08:00，会落到今天）。语义是「每天这个时刻」，日期只是从哪天开始。用药提醒必填——没有时间到点不会响。",
                    },
                    "next_dose_time": {
                        "type": "string",
                        "description": "下次该吃药的具体时间 YYYY-MM-DD HH:MM。可选；只给这个而不给 reminder_time 时，会用它当提醒时间。",
                    },
                    "title": {
                        "type": "string",
                        "description": "健康提醒的标题，例如「六个月体检」「流感疫苗第二针」。健康提醒必填。",
                    },
                    "description": {
                        "type": "string",
                        "description": "健康提醒的补充说明，例如「带接种本」「空腹」。可选。",
                    },
                    "due_date": {
                        "type": "string",
                        "description": "健康提醒的到期日 YYYY-MM-DD（可以是将来，例如 2027-03-05）。健康提醒必填。",
                    },
                    "reminder_type": {
                        "type": "string",
                        "enum": ["checkup", "vaccine", "medication", "custom"],
                        "description": "健康提醒分类：checkup(体检)/vaccine(疫苗)/medication(用药)/custom(自定义，默认)。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注。可选。",
                    },
                },
                "required": ["record_type"],
            },
        },
        {
            "name": "create_feeding_record",
            "description": "新增一条喂养记录（母乳/配方奶/辅食/吸奶）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "feeding_type": {
                        "type": "string",
                        "enum": FEEDING_TYPE_LIST,
                        "description": f"喂养类型：{'/'.join(FEEDING_TYPE_LIST)}",
                    },
                    "amount": {
                        "type": "number",
                        "description": "奶量或辅食量（毫升或克），可为 0",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "喂养开始时间，格式 YYYY-MM-DD HH:MM，例如 2026-09-04 14:30。不填默认当前时间。",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "喂养结束时间，格式 YYYY-MM-DD HH:MM。可选。",
                    },
                    "left_duration": {
                        "type": "number",
                        "description": "左侧哺乳时长（写入用分钟，可带小数如 12.5；库里按秒存，查询返回的是 left_duration_seconds 秒 + left_duration_text 文本），母乳喂养时可选。",
                    },
                    "right_duration": {
                        "type": "number",
                        "description": "右侧哺乳时长（写入用分钟，可带小数如 8.5；库里按秒存，查询返回的是 right_duration_seconds 秒 + right_duration_text 文本），母乳喂养时可选。",
                    },
                    "side": {
                        "type": "string",
                        "enum": sorted(VALID_FEEDING_SIDES),
                        "description": "哺乳侧：left(左)/right(右)/both(双侧)，可选。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注文字，最多 200 字。",
                    },
                },
                "required": ["feeding_type"],
            },
        },
        {
            "name": "create_sleep_record",
            "description": "新增一条睡眠记录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {
                        "type": "string",
                        "description": "入睡时间，格式 YYYY-MM-DD HH:MM。不填默认当前时间。",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "醒来时间，格式 YYYY-MM-DD HH:MM。可选（仍睡着可省略）。",
                    },
                    "duration_minutes": {
                        "type": "number",
                        "description": "睡眠时长（分钟）。如果不填且给了 end_time 会自动计算（跨夜也能算对）。",
                    },
                    "quality": {
                        "type": "string",
                        "description": "睡眠质量：good/normal/poor，可选。",
                    },
                    "is_nap": {
                        "type": "boolean",
                        "description": "是否白天小憩。true=白天小睡，false=夜间睡眠。可选。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注，最多 200 字。",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "create_diaper_record",
            "description": "新增一条如厕记录（大小便）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "diaper_type": {
                        "type": "string",
                        "enum": DIAPER_TYPE_LIST,
                        "description": f"类型：{'/'.join(DIAPER_TYPE_LIST)}（wet=小便 dirty=大便 both=都有 dry=干爽）",
                    },
                    "time": {
                        "type": "string",
                        "description": "发生时间，格式 YYYY-MM-DD HH:MM。不填默认当前时间。",
                    },
                    "color": {
                        "type": "string",
                        "enum": DIAPER_COLOR_LIST,
                        "description": "便便颜色，大便/混合时填：black(黑，胎便)/brown(棕，正常)/green(绿)/yellow(黄)/other(其他)。",
                    },
                    "skin_condition": {
                        "type": "string",
                        "enum": SKIN_CONDITION_LIST,
                        "description": "臀部皮肤状况：normal(正常)/slight_red(轻微发红)/rash(红臀)/severe_rash(严重红臀)。",
                    },
                    "brand": {
                        "type": "string",
                        "description": "纸尿裤品牌，可选。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注（如气味、量多量少），最多 200 字。颜色和皮肤状况请填对应字段，不要写进备注。",
                    },
                },
                "required": ["diaper_type"],
            },
        },
        {
            "name": "create_growth_record",
            "description": "新增一条生长记录（体重/身高/头围）。BMI 会根据身高体重自动计算，无需传。",
            "parameters": {
                "type": "object",
                "properties": {
                    "weight_kg": {
                        "type": "number",
                        "description": "体重（公斤），精确到 0.01。",
                    },
                    "height_cm": {
                        "type": "number",
                        "description": "身高/身长（厘米），精确到 0.1。",
                    },
                    "head_cm": {
                        "type": "number",
                        "description": "头围（厘米），精确到 0.1。",
                    },
                    "date": {
                        "type": "string",
                        "description": "测量日期，格式 YYYY-MM-DD。不填默认今天。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注，最多 200 字。",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "create_health_record",
            "description": (
                "新增一条健康档案记录。共用一张表的两类用途："
                "① 生病/就医/用药（record_type=fever/doctor/medication，配合 temperature/symptom/medication）；"
                "② 体检/疫苗/口腔/视力/血液（record_type=routine/vaccine/dental/eye/blood）。"
                "title 不填会按类型自动生成。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "record_date": {
                        "type": "string",
                        "description": "记录日期，格式 YYYY-MM-DD。不填默认今天。",
                    },
                    "record_type": {
                        "type": "string",
                        "enum": HEALTH_TYPE_LIST,
                        "description": (
                            "记录类型：fever(发烧)/doctor(就医)/medication(用药)/"
                            "routine(常规体检)/vaccine(疫苗)/dental(口腔)/eye(视力)/blood(血液)/other(其他)。默认 routine。"
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": "记录标题，如 6月龄体检 / 感冒发烧。不填则按类型自动生成。",
                    },
                    "temperature": {
                        "type": "number",
                        "description": "体温（摄氏度）。发烧时必填，如 38.6。取值 30-45。",
                    },
                    "symptom": {
                        "type": "string",
                        "description": "症状描述，如 半夜发热、精神尚可、咳嗽有痰。",
                    },
                    "medication": {
                        "type": "string",
                        "description": "用药记录，如 布洛芬混悬液 4ml。只记录家长告知的用药，不要自行建议用药。",
                    },
                    "hospital": {
                        "type": "string",
                        "description": "医院/机构名称。",
                    },
                    "doctor": {
                        "type": "string",
                        "description": "医生姓名。",
                    },
                    "height": {
                        "type": "number",
                        "description": "身高（cm）。",
                    },
                    "weight": {
                        "type": "number",
                        "description": "体重（kg）。",
                    },
                    "head_circumference": {
                        "type": "number",
                        "description": "头围（cm）。",
                    },
                    "diagnosis": {
                        "type": "string",
                        "description": "医生诊断结果（照录医嘱，不要自行判断）。",
                    },
                    "advice": {
                        "type": "string",
                        "description": "医嘱/建议。",
                    },
                    "note": {
                        "type": "string",
                        "description": "备注，最多 2000 字。",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "update_record",
            "description": (
                "修改一条已存在的记录（改错值专用，不要删了重加）。"
                "先用 query_records 查到 record_id，再把要改的字段放进 fields；"
                "只改 fields 里出现的字段，其余保持不变。"
                "各类型可改字段见 fields 的说明，填错类型的字段会被忽略并告知。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "record_type": {
                        "type": "string",
                        "enum": ["feeding", "sleep", "diaper", "growth", "health", "care",
                                 "temperature", "medication", "pumping",
                                 "teething", "milestone", "allergy",
                                 "vaccine", "solid_food",
                                 "checkup", "fontanelle", "allergy_history", "asq", "leap",
                                 "medication_reminder", "health_reminder"],
                        "description": "要修改的记录类型（teething=出牙；milestone=成长里程碑/第一次；allergy=辅食过敏测试；vaccine=疫苗；solid_food=辅食添加史；checkup=体检；fontanelle=囟门；allergy_history=已确认过敏史；asq=ASQ 发育筛查；leap=飞跃期；medication_reminder=用药提醒；health_reminder=健康提醒（体检/疫苗/自定义待办））。",
                    },
                    "record_id": {
                        "type": "integer",
                        "description": "要修改的记录 ID（先用 query_records 查到）。",
                    },
                    "fields": {
                        "type": "object",
                        "description": (
                            "要修改的字段（只填需要改的）。按 record_type 取用："
                            "feeding: start_time/end_time/feeding_type/amount/side/left_duration/right_duration/note；"
                            "sleep: start_time/end_time/duration_minutes/quality/is_nap/note；"
                            "diaper: time/diaper_type/color/skin_condition/brand/note；"
                            "growth: date/weight_kg/height_cm/head_cm/note；"
                            "health: record_date/health_type/title/hospital/doctor/temperature/symptom/medication/diagnosis/advice/note；"
                            "care（日常照护/早教打卡）: start_time/event_type/duration_minutes/amount/unit/substance/note；"
                            "temperature（体温页）: measure_time/temperature/measure_method/note；"
                            "medication（用药页）: medication_name/dosage/dosage_unit/measure_time/next_dose_interval/note；"
                            "pumping（吸奶页）: pump_time/duration_minutes/left_amount/right_amount/total_amount/note。"
                            "teething（出牙）: erupt_date/tooth_code/tooth_name/position/side/note；"
                            "milestone（里程碑）: achieved_date/title/description/category/is_first；"
                            "allergy（过敏测试）: food_name/test_date/day_number/has_reaction/reaction_detail/status/note。"
                            "vaccine（疫苗）: vaccine_name/vaccine_type/dose_number/scheduled_date/actual_date/status/has_reaction/reaction_detail/hospital/note；"
                            "solid_food（辅食添加史）: food_name/food_category/first_try_date/amount/reaction/reaction_detail/is_favorite/note。"
                            "checkup（体检）: checkup_date/height_cm/weight_kg/head_cm/result/doctor/hospital/advice/next_checkup_date/note；"
                            "fontanelle（囟门）: check_date/anterior_size/anterior_status/posterior_status/note；"
                            "allergy_history（已确认过敏史）: allergen_type/allergen_name/reaction_detail/severity_level/"
                            "first_occurrence_date/last_occurrence_date/diagnosis_method/diagnosed_by/management/status/note；"
                            "asq（ASQ 筛查）: screening_date/age_months/五个能区分数/note（result 不可改，写入端只存原始分）；"
                            "leap（飞跃期）: leap_number/start_date/end_date/is_completed/note。"
                            "medication_reminder（用药提醒）: medication_name/dosage/frequency/reminder_time/next_dose_time/is_active/note；"
                            "health_reminder（健康提醒）: title/description/due_date/reminder_type/is_completed/note"
                            "（due_date 本来就是将来日期，可以直接给；is_completed=true 会自动把完成日期记为今天，撤回会清掉）。"
                            "哺乳时长写入按分钟给（库里存秒，查询返回 *_seconds 与 *_text）；改生长记录的身高体重后 BMI 会自动重算；"
                            "改体温后「是否发烧」、改用药时间/间隔后「下次用药时间」、改单侧奶量后「总奶量」"
                            "、改 ASQ 能区分数后「总分」也会自动重算。"
                        ),
                        "properties": {
                            "start_time": {"type": "string", "description": "开始/入睡时间 YYYY-MM-DD HH:MM（feeding/sleep）。"},
                            "end_time": {"type": "string", "description": "结束/醒来时间 YYYY-MM-DD HH:MM（feeding/sleep）。"},
                            "feeding_type": {"type": "string", "enum": FEEDING_TYPE_LIST, "description": "喂养类型（feeding）。"},
                            "amount": {"type": "number", "description": "奶量/辅食量 ml 或 g（feeding）。"},
                            "side": {"type": "string", "enum": FEEDING_SIDE_LIST, "description": "哺乳侧（feeding）。"},
                            "left_duration": {"type": "number", "description": "左侧哺乳时长，写入用分钟（库里按秒存，查询返回 left_duration_seconds/text）（feeding）。"},
                            "right_duration": {"type": "number", "description": "右侧哺乳时长，写入用分钟（库里按秒存，查询返回 right_duration_seconds/text）（feeding）。"},
                            "duration_minutes": {"type": "number", "description": "睡眠/照护时长分钟（sleep/care）。"},
                            "event_type": {"type": "string", "enum": sorted(VALID_CARE_EVENT_TYPES), "description": "照护类型（care）。"},
                            "unit": {"type": "string", "description": "剂量单位 ml/粒/滴…（care）。"},
                            "substance": {"type": "string", "description": "补剂种类 AD/D3/DHA/益生菌等（care，仅 supplement）。"},
                            "quality": {"type": "string", "enum": ["good", "normal", "poor"], "description": "睡眠质量（sleep）。"},
                            "is_nap": {"type": "boolean", "description": "是否白天小憩（sleep）。"},
                            "time": {"type": "string", "description": "如厕时间 YYYY-MM-DD HH:MM（diaper）。"},
                            "diaper_type": {"type": "string", "enum": DIAPER_TYPE_LIST, "description": "如厕类型（diaper）。"},
                            "color": {"type": "string", "enum": DIAPER_COLOR_LIST, "description": "便便颜色（diaper）。"},
                            "skin_condition": {"type": "string", "enum": SKIN_CONDITION_LIST, "description": "臀部皮肤状况（diaper）。"},
                            "brand": {"type": "string", "description": "纸尿裤品牌（diaper）。"},
                            "date": {"type": "string", "description": "测量日期 YYYY-MM-DD（growth）。"},
                            "weight_kg": {"type": "number", "description": "体重 kg（growth）。"},
                            "height_cm": {"type": "number", "description": "身高 cm（growth）。"},
                            "head_cm": {"type": "number", "description": "头围 cm（growth）。"},
                            "record_date": {"type": "string", "description": "记录日期 YYYY-MM-DD（health）。"},
                            "health_type": {"type": "string", "enum": HEALTH_TYPE_LIST, "description": "健康记录类型（health）。"},
                            "title": {"type": "string", "description": "标题（health/health_reminder）。"},
                            "hospital": {"type": "string", "description": "医院（health）。"},
                            "doctor": {"type": "string", "description": "医生（health）。"},
                            "temperature": {"type": "number", "description": "体温 ℃（health 的体温字段 / temperature 体温记录）。"},
                            "measure_time": {"type": "string", "description": "测量/用药时间 YYYY-MM-DD HH:MM（temperature/medication）。"},
                            "measure_method": {"type": "string", "enum": ["armpit", "ear", "oral", "rectal"], "description": "测温部位（temperature）：armpit 腋温 / ear 耳温 / oral 口温 / rectal 肛温，影响发烧阈值。"},
                            "medication_name": {"type": "string", "description": "药品名称（medication）。"},
                            "dosage": {"type": "string", "description": "剂量（medication）。"},
                            "dosage_unit": {"type": "string", "description": "剂量单位 ml/mg/片…（medication）。"},
                            "next_dose_interval": {"type": "integer", "description": "下次用药间隔小时数，0 表示不提醒（medication，最多 720）。"},
                            "pump_time": {"type": "string", "description": "吸奶时间 YYYY-MM-DD HH:MM（pumping）。"},
                            "left_amount": {"type": "number", "description": "左侧奶量 ml（pumping）。"},
                            "right_amount": {"type": "number", "description": "右侧奶量 ml（pumping）。"},
                            "total_amount": {"type": "number", "description": "总奶量 ml（pumping，不传则按左右相加）。"},
                            "erupt_date": {"type": "string", "description": "萌出日期 YYYY-MM-DD（teething）。"},
                            "tooth_code": {"type": "string", "description": "牙位 FDI 乳牙编码 51~55/61~65/71~75/81~85（teething）。改了编码会自动同步牙名；传空串表示清掉错误编码。"},
                            "tooth_name": {"type": "string", "description": "牙名（teething），如 中切牙/侧切牙/犬牙/第一乳磨牙/第二乳磨牙；一般不用手填，改 tooth_code 时自动同步。"},
                            "position": {"type": "string", "enum": ["upper", "lower"], "description": "上/下颌（teething）。"},
                            "achieved_date": {"type": "string", "description": "达成日期 YYYY-MM-DD（milestone）。"},
                            "description": {"type": "string", "description": "描述（milestone/health_reminder）。"},
                            "category": {"type": "string", "enum": ["motor", "language", "social", "cognitive", "other"], "description": "里程碑分类（milestone）：motor 大运动 / language 语言 / social 社交 / cognitive 认知 / other 其他。"},
                            "is_first": {"type": "boolean", "description": "是否属于「第一次」成就（milestone）。"},
                            "food_name": {"type": "string", "description": "测试的食物名称（allergy）。"},
                            "test_date": {"type": "string", "description": "测试日期 YYYY-MM-DD（allergy）。"},
                            "day_number": {"type": "integer", "description": "测试第几天，1~3（allergy）。"},
                            "has_reaction": {"type": "boolean", "description": "是否有过敏反应（allergy）。"},
                            "reaction_detail": {"type": "string", "description": "反应详情（allergy）。"},
                            "status": {"type": "string", "enum": ["testing", "passed", "failed"], "description": "测试状态（allergy）：testing 测试中 / passed 通过 / failed 未通过。"},
                            "symptom": {"type": "string", "description": "症状（health）。"},
                            "medication": {"type": "string", "description": "用药（health）。"},
                            "diagnosis": {"type": "string", "description": "诊断（health）。"},
                            "advice": {"type": "string", "description": "医嘱（health/checkup）。"},
                            "reminder_time": {"type": "string", "description": "用药提醒的提醒时间 YYYY-MM-DD HH:MM（medication_reminder，不能清空）。"},
                            "next_dose_time": {"type": "string", "description": "下次用药时间 YYYY-MM-DD HH:MM（medication_reminder）；传空串表示不提醒。"},
                            "frequency": {"type": "string", "description": "用药频次，如 每日/每 8 小时/按需（medication_reminder）。"},
                            "is_active": {"type": "boolean", "description": "用药提醒是否启用（medication_reminder）：false 表示停用，不再提醒。"},
                            "due_date": {"type": "string", "description": "健康提醒的到期日期 YYYY-MM-DD（health_reminder，不能清空）。"},
                            "reminder_type": {"type": "string", "enum": ["checkup", "vaccine", "medication", "custom"], "description": "健康提醒类型（health_reminder）：checkup 体检 / vaccine 疫苗 / medication 用药 / custom 自定义。"},
                            "is_completed": {"type": "boolean", "description": "是否已完成（health_reminder）：true 记今天完成，false 撤回（会清掉完成日期）。leap 也表示飞跃期是否已度过。"},
                            "note": {"type": "string", "description": "备注（所有类型）。"},
                        },
                    },
                },
                "required": ["record_type", "record_id", "fields"],
            },
        },
        {
            "name": "delete_record",
            "description": "删除宝宝的一条指定记录或提醒。出于安全考虑，必须显式传 confirm=True 才会真正执行删除。",
            "parameters": {
                "type": "object",
                "properties": {
                    "record_type": {
                        "type": "string",
                        "enum": ["feeding", "sleep", "diaper", "growth", "health", "care",
                                 "temperature", "medication", "pumping",
                                 "teething", "milestone", "allergy",
                                 "vaccine", "solid_food",
                                 "checkup", "fontanelle", "allergy_history", "asq", "leap",
                                 "medication_reminder", "health_reminder"],
                        "description": "要删除的记录类型（medication_reminder=用药提醒；health_reminder=健康提醒，含体检/疫苗/自定义待办）。",
                    },
                    "record_id": {
                        "type": "integer",
                        "description": "要删除的记录 ID（从查询结果中获得）。",
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "确认删除标志。必须显式传 true 才会真正删除。",
                    },
                },
                "required": ["record_type", "record_id"],
            },
        },
        {
            "name": "analyze_baby_data",
            "description": "综合分析宝宝最近一段时间的数据，生成包含生长、喂养、睡眠、日常照护（洗澡/喝水/抚触/早教打卡等，含补剂按种类统计、早教按项目与总次数统计）的周报或月报。喂养分类报 feeding.by_type_label 的中文名（母乳/配方奶/辅食），不要念 breast/bottle/solid。报奶量时注意 feeding.total_amount 只统计「记了毫升数」的喂养：若带 total_amount_scope，说明另有几条亲喂/没记量，不能说成「这周一共喝了这么多」，也别把没记量的当成 0ml。睡眠分白天小睡（sleep.nap）、夜间长觉（sleep.night）与未标注（sleep.unclassified），问「白天睡了几觉/夜里睡多久」用这两个；带 split_note 时未标注的那几条别硬算进白天或夜间。生长看 latest_growth：只给了带单位的 weight_kg / height_cm / head_cm 和家长说法 weight_text / height_text / head_text，age_months_at_record 是称重那天的月龄（age_corrected=true 为早产纠正月龄），谈百分位要用它而不是宝宝现在的月龄。照护的「上次洗澡/上次抚触」用 care.last_text_by_type（中文键 + 相对时间），它是全时段最近一次，而 care.by_type 的次数只算 days 窗口内，别把「窗口内 0 次」说成「从来没记过」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {
                        "type": "integer",
                        "description": "分析的时间窗口（天）。默认 7（周报），可设 30（月报）。",
                        "default": 7,
                    },
                },
            },
        },
        {
            "name": "search_knowledge",
            "description": (
                "检索站内育儿知识库与健康百科（本应用自带的权威内容）。"
                "回答育儿知识、护理方法、症状处理、辅食、睡眠、发育常识这类问题时，"
                "应先调用本工具检索，并优先依据检索到的内容作答；"
                "若检索不到相关内容，再明确说明以下为通用建议。"
                "不要凭记忆编造具体条文、数字或机构名称。"
                "keyword 直接用家长的原话即可（「宝宝发烧咳嗽怎么办」这种整句也能检索，"
                "工具会自己拆词，也会把「拉肚子」「睡不好」这类口语说法对到站内规范词，"
                "不必自己先改成书面语）；返回 count=0 时才换词重试，hint 里的 available_topics 是库里现成话题。"
                "只返回主题对口的条目：如果返回里带 weak_skipped / note，说明另有若干条只是正文里顺带提到"
                "关键词、与问题不对口而没列出来——不要把「没列出来」说成「站内没有」，也不要去猜那些条目的标题。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "检索关键词，如「发烧」「辅食添加」「睡眠倒退」「黄疸」「湿疹」。",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "返回条数，默认 3，最多 5。",
                        "default": 3,
                    },
                },
                "required": ["keyword"],
            },
        },
        {
            "name": "assess_growth",
            "description": (
                "评估宝宝生长发育是否达标：按 WHO 生长标准计算体重/身高/头围的百分位分档与近似 z 值，"
                "并结合上一次测量给出增速评估（偏快/正常/偏慢）。"
                "用于回答「发育达标吗」「体重偏轻吗」「长得快不快」「头围正常吗」这类问题。"
                "体检记录页的百分位口径与本工具一致。"
                "返回里每个指标都带 value_text / classification_text / percentile_text / "
                "reference_text（带单位、可以直接念给家长的中文说法），报结论就引用这些，"
                "不要念 <P3 / P15-P50 这类符号，也不要把 8.2 公斤说成「8 斤」；"
                "age_text 是测量那天的实际年龄，age_months 是评估用月龄"
                "（age_corrected=true 时是早产纠正月龄，说进度要讲「按纠正月龄」）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "record_date": {
                        "type": "string",
                        "description": "要评估的测量日期 YYYY-MM-DD；不填则用最近一次生长记录。",
                    },
                },
            },
        },
    ]
    if not include_create_records:
        # 事件记录类的 create_* 全部关掉（2026-10-17 的确认卡要求），
        # 只给 create_reminder 开例外：提醒不是「已经发生的事」，确认卡那套
        # extract-auto 提取流程里根本没有提醒这种卡，update_record/delete_record
        # 也只作用于已存在的行——不放开它，「帮我设个提醒」就永远答不了。
        tools = [t for t in tools
                 if not t["name"].startswith("create_") or t["name"] == "create_reminder"]
    return tools


# ---------------------------------------------------------------------------
# 工具执行器
# ---------------------------------------------------------------------------

def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _today_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _safe_limit(v: Any, default: int = 20, max_v: int = 100) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, max_v))


def _safe_days(v: Any, default: int = 7, max_v: int = 365) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, max_v))


def _window_bounds(days: int) -> Tuple[str, str, str]:
    """把 days 换成**自然日**窗口，返回 (SQL 下界, 起日 YYYY-MM-DD, 止日 YYYY-MM-DD)。

    改前错在哪（上线前收口）：`since = now - days 天`，再截成当天 00:00 ——
    days=1 拿到的是「昨天 00:00 起」，窗口实际覆盖 N+1 个日历日：
    家长问「昨天换了几次尿布」，模型传 days=1，今天记的也一起算进来，条数偏大；
    问「今天」和「昨天」拿到的是同一批数据，「这周」实际是 8 天。

    改后：days=1 就是今天一天，days=7 是「含今天在内的最近 7 个日历日」。
    返回值里同时给起止日期，让模型能说清「08-12 到 08-18」而不是含糊的「最近」。
    """
    today = datetime.date.today()
    start = today - datetime.timedelta(days=max(int(days or 1), 1) - 1)
    return (start.strftime("%Y-%m-%d 00:00:00"),
            start.strftime("%Y-%m-%d"),
            today.strftime("%Y-%m-%d"))


def _window_block(days: int, start: str, end: str) -> Dict[str, Any]:
    """给模型看的窗口描述：天数、起止日、以及「别把 N 天说成 N+1 天」的口径。"""
    return {
        "days": int(days),
        "start": start,
        "end": end,
        "label": "今天" if int(days) == 1 else "%s 至 %s（含今天共 %d 个日历日）" % (start, end, int(days)),
        "note": ("窗口按自然日算：days=1 就是今天一天，days=%d 是含今天在内的 %d 天，"
                 "不含第 %d 天及更早。报范围时说「%s 至 %s」，别含糊成「最近这段时间」。"
                 % (int(days), int(days), int(days) + 1, start, end)),
    }


def _get_baby(db, baby_id: int) -> Optional[Dict[str, Any]]:
    row = db.execute("SELECT * FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not row:
        return None
    return dict(row)


def _age_months(birthday_str: str) -> int:
    """月龄（整数日历月），与全站同一口径。

    ⚠ 不能用 (today - bd).days // 30：2 月 1 日出生到 5 月 1 日只有 89 天，
    //30 得 2 月龄，实际已满 3 个月；1 月 31 日出生到 3 月 1 日是 29 天，得 0 月龄。
    这个值会原样进 AI 上下文（query_baby_info / analyze_baby_data 的 age_months），
    模型据此决定「按几个月龄给建议」，差一档就是整段建议错位。
    口径统一走 growth_utils.age_months_floor（日历月锚点，月末出生也不会少算）。
    """
    if not birthday_str:
        return 0
    try:
        import growth_utils
        m = growth_utils.age_months_floor(birthday_str)
        return int(m) if m and m > 0 else 0
    except Exception:
        return 0


def _age_plain_text(birthday_str: str, on_date: Optional[str] = None) -> Optional[str]:
    """家长说法：已满「N 个月 D 天」，不满一个月只给「D 天」；算不出来返回 None。

    🔴 改前错在哪（迭代 27）：query_baby_info 只给整数 age_months，2 个月 8 天
    的宝宝在模型嘴里就是「2 个月」——8 天凭空消失；家长问「宝宝多少天了」
    更没法答，模型只能自己拿 birthday 减今天，跨月、月末出生都容易差一两天。
    口径与全站一致走 growth_utils.age_months_days（日历月锚点，月末出生不漏算）。
    """
    if not birthday_str:
        return None
    try:
        import growth_utils
        md = growth_utils.age_months_days(birthday_str, on_date or None)
    except Exception:
        return None
    if not md:
        return None
    try:
        months, days = int(md[0]), int(md[1])
    except (IndexError, TypeError, ValueError):
        return None
    if months <= 0:
        return "%d 天" % days
    if days == 0:
        return "%d 个月" % months
    return "%d 个月 %d 天" % (months, days)


def _age_days_plain(birthday_str: str, on_date: Optional[str] = None) -> Optional[int]:
    """年龄天数（自然日）；生日缺失、解析不了、填在未来一律 None。

    query_baby_info 与 analyze_baby_data 共用一份口径：以前 analyze 只给整数月龄、
    生日缺失时还给 0（=「刚出生」），模型会拿新生儿标准去评价大月龄宝宝。
    """
    if not birthday_str:
        return None
    try:
        import growth_utils
        bd = growth_utils.parse_date(birthday_str)
        # 生日在未来（手填错/时区）不报负数年龄，直接当「算不出来」
        if bd is None or bd > datetime.date.today():
            return None
        days = growth_utils.calc_age_days(birthday_str, on_date or _today_str())
        if days is None:
            return None
        days = int(days)
        return days if 0 <= days <= 36500 else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 时间 / 数值归一化
#
# 这些辅助函数解决的是「LLM 自然语言 → 数据库严格格式」的落差：
# 模型经常给出 "2026/09/13 15:00"、"2026-09-13T15:00"、"今天下午三点" 这类输入，
# 而库里的时间列是纯文本，后续统计全靠 date(start_time)、start_time >= ? 这类
# 字符串比较。一旦格式不统一，统计会静默算错（不报错，只是数字不对）。
# 所以写入前必须统一成 'YYYY-MM-DD HH:MM:SS'，解析不了就报错让模型重试，
# 而不是原样入库。
# ---------------------------------------------------------------------------

# 允许的自然语言别名：模型有时直接回「今天 / 昨天」而不给完整日期
_RELATIVE_DAY_WORDS = {
    "今天": 0, "今日": 0, "today": 0,
    "昨天": -1, "昨日": -1, "yesterday": -1,
    "前天": -2, "明天": 1, "明日": 1, "tomorrow": 1,
}

# 下限：早于这个时间的记录基本是解析错误（时间戳被当成日期之类）
_MIN_SENSIBLE_DT = datetime.datetime(2000, 1, 1)

# 未来容差：允许 1 天，覆盖时区差异与零点附近的边界情况
_FUTURE_TOLERANCE = datetime.timedelta(days=1)


def _parse_date(value: Any, field_name: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """归一化日期字段为 'YYYY-MM-DD'。返回 (ok, 值, 错误)。"""
    if value in (None, ""):
        return True, None, None
    raw = str(value).strip()
    text = _RELATIVE_DAY_WORDS.get(raw, raw)
    if isinstance(text, int):
        d = (datetime.date.today() + datetime.timedelta(days=text)).strftime("%Y-%m-%d")
        return True, d, None

    text = raw.replace("/", "-").replace(".", "-").replace("年", "-").replace("月", "-").replace("日", "")
    text = text.strip()[:10]
    try:
        d = datetime.datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return False, None, (
            f"{field_name} 格式无法识别：{raw!r}。请用 YYYY-MM-DD（如 2026-09-13）"
        )

    dt = datetime.datetime.combine(d, datetime.time(12, 0))
    if dt > datetime.datetime.now() + _FUTURE_TOLERANCE:
        return False, None, f"{field_name} 是未来日期（{d}），记录的是已发生的事，请确认。"
    if dt < _MIN_SENSIBLE_DT:
        return False, None, f"{field_name} 早于 2000 年（{d}），疑似解析错误，请确认。"
    return True, d.strftime("%Y-%m-%d"), None


def _parse_datetime(
    value: Any, field_name: str, default_now: bool = True, allow_future: bool = False,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """归一化时间字段为 'YYYY-MM-DD HH:MM:SS'。返回 (ok, 值, 错误)。

    接受：'YYYY-MM-DD HH:MM[:SS]'、'YYYY-MM-DDTHH:MM[:SS]'、'YYYY-MM-DD'、
    以及「今天/昨天」这类相对日期。
    - 只给日期且是今天 → 用当前时刻（避免记成凌晨/未来）
    - 只给日期且不是今天 → 用当天 12:00（当天内，不会跨统计日）
    - default_now=True 且完全没给 → 当前时刻
    - allow_future=True 用于「以后才会发生」的时间（提醒的提醒时间 / 下次吃药时间）：
      默认口径把未来时间一律判成手误，而这两个字段本来就该是将来。
    """
    if value in (None, ""):
        return (True, _now_str(), None) if default_now else (True, None, None)
    raw = str(value).strip()
    text = _RELATIVE_DAY_WORDS.get(raw, raw)

    # 「今天 15:30」「昨天 19点」—— 模型几乎总是把相对日期和时刻写在一起，
    # 老实现只认「整串等于今天」，这种组合掉进下面的严格格式解析直接报格式错误，
    # 于是「刚洗了澡」这类最普通的描述反而记不上。拆成日期偏移 + 时刻再解析。
    if not isinstance(text, int):
        for word, off in _RELATIVE_DAY_WORDS.items():
            if text.startswith(word):
                rest = text[len(word):].strip(' :,，')
                if rest:
                    target = datetime.date.today() + datetime.timedelta(days=off)
                    ok2, val2, err2 = _parse_datetime(
                        "%s %s" % (target.strftime("%Y-%m-%d"), rest),
                        field_name, default_now=False, allow_future=allow_future,
                    )
                    return (True, val2, None) if ok2 else (False, None, err2)
                break

    if isinstance(text, int):
        target = datetime.date.today() + datetime.timedelta(days=text)
        if text == 0:
            return True, _now_str(), None
        return True, datetime.datetime.combine(target, datetime.time(12, 0)).strftime("%Y-%m-%d %H:%M:%S"), None

    text = raw.replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    text = text.replace("T", " ").strip()
    # 中文时间描述常见形式：'2026-09-13 15点30'、'2026-09-13 15时30分'
    text = text.replace("点", ":").replace("时", ":").replace("分", "")
    text = re.sub(r"\s+", " ", text)

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    else:
        return False, None, (
            f"{field_name} 格式无法识别：{raw!r}。请用 YYYY-MM-DD HH:MM（如 2026-09-13 15:00）"
        )

    if fmt == "%Y-%m-%d":
        # 只给到日：今天用当前时刻，其余日期用当天 12:00
        if dt.date() == datetime.date.today():
            return True, _now_str(), None
        dt = datetime.datetime.combine(dt.date(), datetime.time(12, 0))

    if not allow_future and dt > datetime.datetime.now() + _FUTURE_TOLERANCE:
        return False, None, (
            f"{field_name} 是未来时间（{dt:%Y-%m-%d %H:%M}），记录的是已发生的事，请确认。"
        )
    if allow_future and dt > datetime.datetime.now() + datetime.timedelta(days=3650):
        # 十年上限只为拦「2026 写成 2062」这种手误，不放宽到任意远（与 date_future_ok 同口径）
        return False, None, f"{field_name} 超出合理范围（{dt:%Y-%m-%d}），请确认"
    if dt < _MIN_SENSIBLE_DT:
        return False, None, f"{field_name} 早于 2000 年（{dt:%Y-%m-%d}），疑似解析错误，请确认。"
    return True, dt.strftime("%Y-%m-%d %H:%M:%S"), None


def _minutes_to_seconds(value: Any, field_name: str) -> Tuple[bool, Optional[int], Optional[str]]:
    """LLM 按「分钟」描述时长，库里存「秒」（见 server.py 建表注释与前端计时器）。

    schema 里写什么单位，模型就按什么单位给值。这里统一在入库前换算，
    避免让模型自己做乘法（它经常算错），也避免差 60 倍的静默错误。

    注意不要走 validate_duration：那个函数会 int(float(v)) 取整，
    「喂了 12.5 分钟」会被截成 12 分钟，小数部分凭空消失。
    """
    if value in (None, ""):
        return True, None, None
    try:
        minutes = float(value)
    except (TypeError, ValueError):
        return False, None, f"{field_name}必须为数字（单位分钟）"
    if minutes < 0 or minutes > DURATION_MAX:
        return False, None, f"{field_name}需在 0-{DURATION_MAX} 分钟之间"
    return True, int(round(minutes * 60)), None


def _seconds_text(seconds: Any) -> Optional[str]:
    """把库里存的「秒」翻成家长看得懂的中文说法（608 → 「10分8秒」）。"""
    if seconds in (None, ""):
        return None
    try:
        s = int(round(float(seconds)))
    except (TypeError, ValueError):
        return None
    if s < 0:
        return None
    m, sec = divmod(s, 60)
    if m and sec:
        return f"{m}分{sec}秒"
    if m:
        return f"{m}分钟"
    return f"{sec}秒"


def _positive_float(value: Any) -> Optional[float]:
    """数值列转正浮点；None / 空串 / 文本 / 0 及负数一律当「没记」。

    `analyze_baby_data` 的生长与照护块要读老库里的裸列，脏值不能让它整块报错，
    也不能把 0（没填）当成一个真实的测量值念出来。
    """
    if value in (None, ""):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def _ago_text(when_str: Any) -> str:
    """「2026-12-16 21:10:00」→「9 小时前」。解析不出来返回空串（不猜）。"""
    if not when_str:
        return ""
    raw = str(when_str).strip()
    dt_parsed = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            dt_parsed = datetime.datetime.strptime(raw, fmt)
            break
        except ValueError:
            dt_parsed = None
    if dt_parsed is None:
        return ""
    secs = (datetime.datetime.now() - dt_parsed).total_seconds()
    if secs < 0:
        # 库里真有未来时间（时区/手工改库）时，别编「-3 小时前」这种说法
        return ""
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return "%d 分钟前" % int(secs // 60)
    if secs < 86400:
        return "%d 小时前" % int(secs // 3600)
    if secs < 7 * 86400:
        return "%d 天前" % int(secs // 86400)
    return ""


def _last_care_text(when_str: Any) -> str:
    """「最近一次」的家长说法：「12-16 21:10（9 小时前）」。

    时间格式认不出来时只回原串：不加空括号，也不编一个相对时间。
    """
    raw = str(when_str or "").strip()
    if not raw:
        return ""
    hhmm = ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            hhmm = datetime.datetime.strptime(raw, fmt).strftime("%m-%d %H:%M")
            break
        except ValueError:
            hhmm = ""
    base = hhmm or raw
    ago = _ago_text(raw)
    return "%s（%s）" % (base, ago) if ago else base


def _feeding_row_for_ai(row: Dict[str, Any]) -> Dict[str, Any]:
    """哺乳时长读回时把「秒」说清楚，避免模型把 608 秒读成 608 分钟。

    背景（2026-12-15）：写入侧 schema 用「分钟」，入库换算成「秒」；查询侧却
    把 SELECT * 的原始秒数直接丢给模型，字段名还是 left_duration。模型按
    schema 里「单位分钟」的说明去读，608 秒被当成 608 分钟，回头跟家长争
    「数据没错，是单位不一样」。这里把原始列改名带单位，再补一个中文说法，
    读回路径不再有裸的 left_duration/right_duration。
    """
    out = dict(row)
    for col in ("left_duration", "right_duration"):
        if col not in out:
            continue
        raw = out.pop(col)
        out[f"{col}_seconds"] = raw
        out[f"{col}_text"] = _seconds_text(raw)
    return out


def _sleep_minutes(start_dt: str, end_dt: str) -> Optional[int]:
    """算睡眠时长（分钟）；跨夜靠结束日期为次日直接相减。

    结束时间早于开始时间（尤其同一天 18:50→18:45）是误填，返回 None 让调用方
    报错，不再静默 +1 天算成 23 小时 55 分。
    """
    try:
        s = datetime.datetime.strptime(start_dt[:19], "%Y-%m-%d %H:%M:%S")
        e = datetime.datetime.strptime(end_dt[:19], "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    if e == s:
        return 0
    if e < s:
        return None
    return int((e - s).total_seconds() // 60)


def _calc_bmi(weight_kg: Any, height_cm: Any) -> Optional[float]:
    """体重(kg) / 身高(m)^2，保留 1 位小数。

    与 blueprints/growth.py 的写入逻辑保持一致——否则 AI 记的生长记录
    在 BMI 趋势图里会是一条空线。
    """
    try:
        w = float(weight_kg)
        h = float(height_cm)
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    h_m = h / 100.0
    if h_m <= 0:
        return None
    bmi = round(w / (h_m * h_m), 1)
    return bmi if 5 <= bmi <= 50 else None


# 健康记录类型 → 中文名见文件顶部 HEALTH_TYPE_NAMES（schema 与执行器共用）


def _validate_choice(value: Any, valid: set, field_name: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """校验取值必须落在给定集合内（比 validate_enum 多一个「不许空」的语义判断入口）。"""
    if value in (None, ""):
        return True, None, None
    v = str(value).strip().lower()
    if v not in valid:
        return False, None, f"{field_name}无效：{value!r}，可选 {'/'.join(sorted(valid))}"
    return True, v, None


def _run_query_baby_info(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    baby = _get_baby(db, baby_id)
    if not baby:
        return {"success": False, "error": f"找不到 id={baby_id} 的宝宝"}
    birthday = (baby.get("birthday") or "")[:10]
    age_months = _age_months(baby.get("birthday", ""))
    sex = _normalize_sex(baby.get("gender"))
    # 具体到天的年龄：家长问「宝宝多大了 / 多少天了」要答得准，不能只有整数月龄。
    age_days = _age_days_plain(birthday)
    stats = {
        "feeding_count": db.execute("SELECT COUNT(*) FROM feeding_records WHERE baby_id = ?", (baby_id,)).fetchone()[0],
        "sleep_count": db.execute("SELECT COUNT(*) FROM sleep_records WHERE baby_id = ?", (baby_id,)).fetchone()[0],
        "diaper_count": db.execute("SELECT COUNT(*) FROM diaper_records WHERE baby_id = ?", (baby_id,)).fetchone()[0],
        "growth_count": db.execute("SELECT COUNT(*) FROM growth_records WHERE baby_id = ?", (baby_id,)).fetchone()[0],
        "health_count": db.execute("SELECT COUNT(*) FROM health_records WHERE baby_id = ?", (baby_id,)).fetchone()[0],
    }
    return {
        "success": True,
        "baby": {
            "id": baby["id"],
            "name": baby.get("name", ""),
            "birthday": birthday,
            "gender": baby.get("gender", ""),
            "gender_text": _SEX_TEXT.get(sex, "未设置"),
            "age_months": age_months,
            "age_days": age_days,
            # None = 生日缺失/解析不了，不是「刚出生」
            "age_text": _age_plain_text(birthday),
        },
        "stats": stats,
        "stats_note": (
            "stats 里全是「记录条数」，不是时长、不是奶量：sleep_count=1 表示记了 1 条睡眠，"
            "不代表睡了 1 小时，feeding_count 也不代表喂了多少毫升。问「一共睡了多久」"
            "「这周喝了多少奶」要用 analyze_baby_data，别把条数当小时数/毫升数念出来。"
        ),
    }


# ---- 出牙 / 里程碑 / 过敏：读回口径（2026-12-16）----
# 这三类的库值是**给界面用的编码**：牙位是 FDI 编码（51~85）、过敏结论是 has_reaction(0/1)
# 与 status(testing/passed/failed)、里程碑分类是 motor/language/…。
# 直接丢给模型，它要么照念 "51"，要么猜错含义（和哺乳时长那次「608 分钟」同型）。
# 所以读回时补一份 *_text 中文说法，模型直接引用即可。
_TEETH_POSITION_TEXT = {"upper": "上颌", "lower": "下颌"}
_TEETH_SIDE_TEXT = {"left": "左侧", "right": "右侧", "center": "中间"}
# FDI 乳牙编码首位：5=右上 6=左上 7=左下 8=右下（与前端 TEETH_DATA 一致）
_TEETH_QUADRANT_TEXT = {"5": ("upper", "right"), "6": ("upper", "left"),
                        "7": ("lower", "left"), "8": ("lower", "right")}
_ALLERGY_STATUS_TEXT = {"testing": "测试中", "passed": "通过（没过敏）", "failed": "未通过（有过敏）"}
_MILESTONE_CATEGORY_TEXT = {"motor": "大运动", "language": "语言", "social": "社交",
                            "cognitive": "认知", "other": "其他"}
# ---- 辅食 / 体检 / 囟门 / 过敏史 / ASQ / 飞跃：读回口径（2026-12-16 迭代 10）----
# 同样是「库值给界面用、模型看不懂」：food_category=vegetable、
# reaction=mild、severity_level=anaphylaxis、result=refer 这类英文键直接进模型，
# 它要么照念要么翻译错（refer 会被答成「推荐」而不是「建议转诊」）。
_FOOD_CATEGORY_TEXT = {"vegetable": "蔬菜", "fruit": "水果", "meat": "肉类",
                       "grain": "谷物", "dairy": "奶制品", "other": "其他"}
_FOOD_REACTION_TEXT = {"none": "没有反应", "mild": "轻微反应", "severe": "明显反应"}
_FONTANELLE_STATUS_TEXT = {"open": "未闭合", "closing": "正在闭合", "closed": "已闭合"}
_ALLERGEN_TYPE_TEXT = {"food": "食物", "drug": "药物", "environmental": "环境因素", "other": "其他"}
_ALLERGY_SEVERITY_TEXT = {"mild": "轻微", "moderate": "中度", "severe": "重度",
                          "anaphylaxis": "过敏性休克"}
_ALLERGY_HISTORY_STATUS_TEXT = {"active": "仍存在", "resolved": "已缓解", "monitoring": "观察中"}
_ASQ_RESULT_TEXT = {"normal": "正常", "monitor": "需观察", "refer": "建议转诊",
                    # 现行写入端固定存 score_only：标准 ASQ-3 要按月龄常模判读，
                    # 不能靠五维求和卡阈值，所以库里绝大多数行是这个值。
                    "score_only": "仅记录原始分（未做临床判读）"}
_CHECKUP_RESULT_TEXT = {"normal": "正常", "abnormal": "异常", "borderline": "边缘"}
_VACCINE_STATUS_TEXT = {"pending": "未接种", "completed": "已接种",
                        "skipped": "已跳过", "delayed": "延迟"}
_VACCINE_TYPE_TEXT = {"free": "免费（一类）", "paid": "自费（二类）"}
# 健康提醒的四种类型（与 blueprints/health_records._E_REMINDER_TYPES 同口径）
_REMINDER_TYPE_TEXT = {"checkup": "体检", "vaccine": "疫苗", "medication": "用药", "custom": "自定义"}

# 提醒类型 → 「设置 → 通知」里的开关键与中文名。开关默认值以
# blueprints.notifications 的 _DEFAULTS 为准（用药提醒默认关、健康提醒默认开），
# 这里只负责「建完提醒时怎么跟家长说」，不复制默认值。
_NOTIFY_SWITCH_BY_REMINDER: Dict[str, Tuple[str, str]] = {
    "medication_reminder": ("medication_reminder_enabled", "用药提醒"),
    "health_reminder": ("health_reminder_enabled", "体检/健康提醒"),
}
# ASQ 五个能区（列名与顺序同 blueprints/development.ASQ_AREAS），total_score 是它们之和
_ASQ_AREA_COLUMNS = ("communication_score", "gross_motor_score", "fine_motor_score",
                     "problem_solving_score", "personal_social_score")

# ---------------------------------------------------------------------------
# 「每天都在用」的四张表的中文说法（迭代 23）
#
# 迭代 22 只给 care_events 补了 event_type_text。如厕 / 睡眠 / 体温 / 健康档案
# 这四张更常用的表仍在把裸英文码交给模型：wet/dirty/both/dry、good/poor、
# is_nap=1/0/NULL、ear/armpit、routine/fever。模型只能靠猜，于是
# 「昨天拉了几次」把 both（大小便）漏掉、「上次体检是什么类型」念出 routine、
# 「昨晚睡得怎么样」把 NULL（未判定）说成夜间睡眠。
#
# 下面几张表的取值与真值源对齐（门禁 verify_ai_readback_units_labels.py 逐项对照）：
#   · diaper_type  ← blueprints/search._ENUM_LABELS["diaper_type"]
#   · color        ← blueprints/analytics.DIAPER_COLOR_LABEL
#   · skin_condition ← blueprints/babies.DIAPER_SKIN_LABEL
#   · 健康记录类型 ← 本文件的 HEALTH_TYPE_NAMES（写入端同一份）
# ---------------------------------------------------------------------------
_DIAPER_TYPE_TEXT = {"wet": "小便", "dirty": "大便", "both": "大小便", "dry": "干爽"}
_DIAPER_COLOR_TEXT = {"black": "黑色", "brown": "棕色", "green": "绿色",
                      "yellow": "黄色", "other": "其他"}
_DIAPER_SKIN_TEXT = {"normal": "正常", "slight_red": "轻微发红",
                     "rash": "红臀", "severe_rash": "重度红臀"}
_SLEEP_QUALITY_TEXT = {"good": "好", "normal": "一般", "poor": "差"}
# is_nap 是三态：0 夜间睡眠 / 1 白天小憩 / NULL 未判定。
# NULL 不是「不是小憩」——老记录与快速记录没判定过，不能替家长下结论。
_MEASURE_METHOD_TEXT = {"armpit": "腋温", "ear": "耳温", "oral": "口温", "rectal": "肛温"}
_PUMP_TYPE_TEXT = {"manual": "手动", "electric": "电动", "double": "双边"}
# 喂养类型的中文名：与 blueprints/search._ENUM_LABELS["feeding_type"] 逐项一致
# （那是全站搜索与时间线共用的标签源）。analyze_baby_data 的 by_type 一直是英文键
# （breast/bottle/solid），而照护早就给了 by_type_label —— 同一个工具里两套口径，
# 模型报「母乳 3 次、配方奶 2 次」时得靠自己翻译，翻错也没人拦（迭代 24）。
_FEEDING_TYPE_TEXT = {"breast": "母乳", "bottle": "配方奶", "bottle_breast": "瓶喂母乳",
                      "mixed": "混合喂养", "solid": "辅食"}


# ---------------------------------------------------------------------------
# 生长评估的读回口径（迭代 27）
#
# assess_growth 是唯一一个「算完直接给结论」的工具，可它交给模型的仍是裸数字：
#   {"weight": {"value": 8.2, "classification": "P15-P50", "z_score": -0.6,
#               "reference": {"p3": 7.2, "p15": 7.6, "p50": 8.3, "p85": 9.0, "p97": 9.6}}}
# 三处会让家长听错：
#   · value 没有单位 —— 8.2 公斤被念成「8.2 斤 / 8 斤多」（差一倍），与迭代 26
#     修掉的 latest_growth 是同一个坑，只是换了个工具；
#   · reference 是五个裸数，没有单位、也没说哪个是中位数，模型自己拼「正常范围
#     7.2–9.6 公斤」时容易把 P3–P97 说成「正常区间」或报错档；
#   · classification 是内部符号（<P3 / P15-P50），照念家长听不懂。
# 现在每个指标补 value_text / classification_text / percentile_text / reference_text，
# 并去掉无单位的 reference 字典（门禁有负向对照：把 reference 加回来即转红）。
# ---------------------------------------------------------------------------
_PERCENTILE_BAND_TEXT = {
    # 文案对体重/身高/头围都成立，所以用「偏低/偏高」而不是「偏轻/偏重」
    "<P3": "低于第 3 百分位（同龄偏低）",
    "P3-P15": "第 3–15 百分位（正常偏下）",
    "P15-P50": "第 15–50 百分位（正常）",
    "P50-P85": "第 50–85 百分位（正常偏上）",
    "P85-P97": "第 85–97 百分位（正常偏高）",
    ">P97": "高于第 97 百分位（同龄偏高）",
    "unknown": "无法判定",
}
_GROWTH_METRIC_UNIT = {"weight": "公斤", "height": "厘米", "head_circumference": "厘米"}


def _growth_value_text(metric: str, value: float) -> str:
    """家长说法：体重「8.20 公斤（约 16.4 斤）」，身高/头围「70.5 厘米」。"""
    if metric == "weight":
        return "%.2f 公斤（约 %.1f 斤）" % (value, value * 2)
    return "%.1f 厘米" % value


def _growth_reference_text(metric: str, ref: Any) -> Optional[str]:
    """参考带说成一句话：「同月龄同性别的参考：P3 7.20 / P50 8.30 / P97 9.60 公斤」。

    P3–P97 是同龄 94% 孩子所在的范围，不是「正常区间」，所以这里只报三个锚点，
    由 unit_note 交代别把它说成「低于 7.2 就不正常」。
    """
    if not isinstance(ref, dict):
        return None
    unit = _GROWTH_METRIC_UNIT.get(metric, "")
    fmt = "%.2f" if metric == "weight" else "%.1f"
    parts = []
    for key, label in (("p3", "P3"), ("p50", "P50"), ("p97", "P97")):
        v = ref.get(key)
        if isinstance(v, (int, float)):
            parts.append("%s %s" % (label, fmt % v))
    if not parts:
        return None
    return "同月龄同性别的参考：" + " / ".join(parts) + " " + unit


# 20 颗乳牙的 FDI 编码 → 裸牙名。必须与前端 app.js 的 TEETH_DATA 逐字一致
# （那边存的是裸名「中切牙」，象限靠分组表达；出牙页反查 code→name 也用它），
# verify_ai_dev_record_maintenance.py 会直接解析 app.js 交叉校验，改一边就得改两边。
_FDI_TOOTH_NAME = {
    "51": "中切牙", "52": "侧切牙", "53": "犬牙", "54": "第一乳磨牙", "55": "第二乳磨牙",
    "61": "中切牙", "62": "侧切牙", "63": "犬牙", "64": "第一乳磨牙", "65": "第二乳磨牙",
    "71": "中切牙", "72": "侧切牙", "73": "犬牙", "74": "第一乳磨牙", "75": "第二乳磨牙",
    "81": "中切牙", "82": "侧切牙", "83": "犬牙", "84": "第一乳磨牙", "85": "第二乳磨牙",
}
# 展示顺序：右上 → 左上 → 左下 → 右下（与前端 TEETH_DATA 的分组顺序一致）
_FDI_TOOTH_ORDER = [c for c in ("51", "52", "53", "54", "55",
                                "61", "62", "63", "64", "65",
                                "71", "72", "73", "74", "75",
                                "81", "82", "83", "84", "85")]
_TOOTH_QUADRANT_TEXT = {"5": "右上", "6": "左上", "7": "左下", "8": "右下"}
_QUADRANT_PREFIXES = ("上颌", "下颌", "左上", "右上", "左下", "右下", "上", "下")


def _tooth_quadrant_text(tooth_code):
    code = str(tooth_code or "").strip()
    if len(code) != 2 or not code.isdigit():
        return ""
    return _TOOTH_QUADRANT_TEXT.get(code[0], "")


def _tooth_label(tooth_code):
    """FDI 编码 → 「右上中切牙」。不认识的编码返回空串。"""
    code = str(tooth_code or "").strip()
    name = _FDI_TOOTH_NAME.get(code)
    if not name:
        return ""
    quad = _tooth_quadrant_text(code)
    return (quad + name) if quad else name



def _teeth_quadrant(tooth_code):
    """FDI 牙位编码 → (上/下颌, 左/右)。拿不准返回 (None, None)。"""
    code = str(tooth_code or "").strip()
    if len(code) != 2 or not code.isdigit():
        return None, None
    return _TEETH_QUADRANT_TEXT.get(code[0], (None, None))


def _teething_row_for_ai(row):
    """出牙记录：牙位编码翻成「右上中切牙（51）」这种说法。

    tooth_name 库里存的是**裸名**（「中切牙」，见前端 TEETH_DATA），不带象限 ——
    而中切牙一共 4 颗，只念「中切牙（51）」家长分不清是哪颗。所以名字不带方位时
    用 FDI 首位补象限前缀；名字本身已带方位（老记录手填「下面第一颗牙」）则原样保留。
    position / side 两列只有牙位图那条录入路径会填，多数记录是空的，
    空的时候同样用编码补出来。
    """
    out = dict(row)
    code = str(row.get("tooth_code") or "").strip()
    name = str(row.get("tooth_name") or "").strip()
    quad = _tooth_quadrant_text(code)
    if name and quad and not name.startswith(_QUADRANT_PREFIXES):
        label = quad + name
    elif name:
        label = name
    else:
        # 只有编码（或名字为空）时用编码反查，别让模型看到「牙位 51」
        label = _tooth_label(code) or (("牙位 %s" % code) if code else "")
    out["tooth_text"] = ("%s（%s）" % (label, code)) if (label and code) else label

    quad_pos, quad_side = _teeth_quadrant(code)
    pos = str(row.get("position") or "").strip().lower() or quad_pos or ""
    side = str(row.get("side") or "").strip().lower() or quad_side or ""
    out["position_text"] = _TEETH_POSITION_TEXT.get(pos, "")
    out["side_text"] = _TEETH_SIDE_TEXT.get(side, "")
    return out



def _care_row_for_ai(row):
    """护理事件（洗澡/抚触/户外/喝水/补剂…）：event_type 是英文码，翻成中文说法。

    care_events.event_type 存的是 bath / massage / outdoor / water / supplement 这类码，
    `analyze_baby_data` 里有翻成中文，`query_records` 却把裸码直接交给模型（迭代 22 改前）。
    于是家长问「这周洗了几次澡」，模型看到 event_type="bath" 只能靠猜，
    轻则答「bath 1 次」，重则把 supplement（营养补剂）当成喝水。
    与 feeding 的 *_text、vaccine 的 type_text 保持同一套做法。
    """
    out = dict(row)
    et = str(row.get("event_type") or "").strip().lower()
    out["event_type_code"] = et
    out["event_type_text"] = CARE_EVENT_TYPE_LABEL.get(et, et or "其他事件")
    unit = str(row.get("unit") or "").strip()
    amount = row.get("amount")
    if amount not in (None, ""):
        try:
            num = float(amount)
            num_txt = str(int(num)) if num == int(num) else ("%g" % num)
        except (TypeError, ValueError):
            num_txt = str(amount)
        out["amount_text"] = (num_txt + (" " + unit if unit else "")).strip()
    substance = str(row.get("substance") or "").strip()
    if substance:
        # 补剂种类也是英文码（AD/D3/DHA…），工程上一律大写，交给模型原样念即可
        out["substance_text"] = substance.upper()
    return out


def _minutes_text(minutes: Any) -> Optional[str]:
    """把「分钟」翻成家长说法（125 → 「2小时5分」），用于吸奶/睡眠时长。"""
    if minutes in (None, ""):
        return None
    try:
        total = int(round(float(minutes)))
    except (TypeError, ValueError):
        return None
    if total < 0:
        return None
    h, m = divmod(total, 60)
    if h and m:
        return f"{h}小时{m}分"
    if h:
        return f"{h}小时"
    return f"{m}分钟"


def _pumping_row_for_ai(row):
    """吸奶记录：left_duration / right_duration 库里是「秒」，名字里却没单位。

    这与迭代 1 修掉的哺乳时长是**同一个坑，只是换了张表**：feeding_records
    已经改成 left_duration_seconds / *_text，pumping_records 的 left_duration /
    right_duration 同样是秒（server.py 的 DDL 注释「左侧吸奶时长(秒)，由计时器记录」），
    `query_records(pumping)` 却还是 SELECT * 原样交给模型。家长问「上次吸奶吸了多久」，
    608 秒会被答成 608 分钟，而界面计时器显示 10:08 —— 家长看到的就是两个数打架。

    duration_minutes 是「总分钟数」，与左右两侧的秒数是两种单位，所以两者都带
    中文说法（duration_text 与 *_text），模型不必自己换算。
    """
    out = dict(row)
    for col in ("left_duration", "right_duration"):
        if col not in out:
            continue
        raw = out.pop(col)
        out[f"{col}_seconds"] = raw
        out[f"{col}_text"] = _seconds_text(raw)
    out["duration_text"] = _minutes_text(row.get("duration_minutes"))
    # 总量兜底（上线前收口）：REST 写入时会算 total_amount，但老数据/直接改库的行
    # 可能只填了左、右。总量为空时模型会答「一共 0ml」，而实际两侧都有数。
    # 这里按左+右相加补上，并明确标注「是相加得出的」，不冒充家长填的原值。
    if not _positive_float(row.get("total_amount")):
        _left = _positive_float(row.get("left_amount"))
        _right = _positive_float(row.get("right_amount"))
        if _left or _right:
            _sum = round((_left or 0) + (_right or 0), 1)
            if _sum > 0:
                out["total_amount"] = _sum
                out["total_amount_text"] = "%g 毫升" % _sum
                out["total_amount_scope"] = "原记录没填总量，这里按左侧+右侧相加得出，不是家长直接填的"
    pt = str(row.get("pump_type") or "").strip().lower()
    if pt:
        out["pump_type_text"] = _PUMP_TYPE_TEXT.get(pt, pt)
    return out


def _diaper_row_for_ai(row):
    """如厕：类型/颜色/臀部皮肤翻中文。

    both 是「大小便」——家长问「昨天拉了几次」，只数 dirty 会漏掉 it；
    dry 是「干爽」（尿布是干的），不是「有点脱水」，也不能念成「干的大便」。
    """
    out = dict(row)
    for col, table in (("diaper_type", _DIAPER_TYPE_TEXT),
                       ("color", _DIAPER_COLOR_TEXT),
                       ("skin_condition", _DIAPER_SKIN_TEXT)):
        raw = str(row.get(col) or "").strip().lower()
        if raw:
            out[col + "_text"] = table.get(raw, raw)
    return out


def _sleep_row_for_ai(row):
    """睡眠：质量翻中文；is_nap 是三态，NULL 不能说成「夜间睡眠」。

    is_nap：0 夜间睡眠 / 1 白天小憩 / NULL 未判定。老记录与「快速记录」没填过，
    库里的 NULL 不是「不是小憩」——家长问「白天睡了几觉」时，把 NULL 算成夜里
    会少数，算成白天会多数，只能照实说「未判定」。
    """
    out = dict(row)
    q = str(row.get("sleep_quality") or "").strip().lower()
    if q:
        out["sleep_quality_text"] = _SLEEP_QUALITY_TEXT.get(q, q)
    nap = row.get("is_nap")
    if nap in (1, "1", True, "true", "True"):
        out["is_nap_text"] = "白天小憩"
    elif nap in (0, "0", False, "false", "False"):
        out["is_nap_text"] = "夜间睡眠"
    else:
        out["is_nap_text"] = "未判定（没选过白天/夜间，别当成夜间睡眠）"
    out["duration_text"] = _minutes_text(row.get("duration_minutes"))
    return out


def _temperature_row_for_ai(row):
    """体温：测温部位与「是否达到发烧阈值」翻中文。

    is_fever 是本项目按部位阈值算出来的结论（腋温 37.5 / 耳温 38.0 / 口温 37.8 /
    肛温 38.0，见 blueprints.health.FEVER_THRESHOLDS），模型念 0/1 只会绕回
    「没发烧」；老记录没算过（NULL）时照实说未判定，不替它下结论。
    """
    out = dict(row)
    m = str(row.get("measure_method") or "").strip().lower()
    if m:
        out["measure_method_text"] = _MEASURE_METHOD_TEXT.get(m, m)
    fever = row.get("is_fever")
    if fever in (1, "1", True, "true", "True"):
        out["is_fever_text"] = "达到该部位发烧阈值"
    elif fever in (0, "0", False, "false", "False"):
        out["is_fever_text"] = "未达该部位发烧阈值"
    else:
        out["is_fever_text"] = "未判定"
    return out


def _health_row_for_ai(row):
    """健康档案：record_type（routine/fever/doctor…）翻中文。

    与写入端共用同一份 HEALTH_TYPE_NAMES，避免「体检记录」页的 routine 与
    「健康记录」页的 fever/doctor 两套枚举在两张表里各说各话。
    """
    out = dict(row)
    rt = str(row.get("record_type") or "").strip().lower()
    if rt:
        out["record_type_text"] = HEALTH_TYPE_NAMES.get(rt, rt)
    return out


# ---- 用药记录：剂量单位（迭代 28）----
# 🔴 改前错在哪：medication_records 把剂量拆成 dosage + dosage_unit 两列，而
# dosage_unit 的库默认值是 'mg'（blueprints.health.add_medication：空串也被
# `dosage_unit or 'mg'` 兜成 mg）。小萌确认卡把模型给的 dose 原文塞进 dosage
# （「5ml」「半片」「1 滴」），dosage_unit 传空 → 落库就是 'mg'。
# query_records 再把这两列原样交给模型，于是它念出「5ml，单位毫克」，
# 或者把「半片」配成「半片毫克」。数字对、单位错 —— 家长据此算下一次给药量会出事，
# 而这正是迭代 1/23「608 秒被念成 608 分钟」同一型的问题。
# 读回时先看 dosage 文本里有没有自带单位：有就以它为准，并把表的单位标成
# 「默认值、别念」；没有才按单位表拼上去（mg→毫克，ml→毫升）。
_MEDICATION_UNIT_TEXT = {
    "mg": "毫克", "ml": "毫升", "g": "克", "ug": "微克", "μg": "微克",
    "mcg": "微克", "iu": "IU", "oz": "盎司",
    "片": "片", "粒": "粒", "滴": "滴", "包": "包", "袋": "袋", "支": "支", "喷": "喷",
}

# 剂量文本里的单位：中文单位直接认；拉丁单位要注意边界，
# 「grape」里的 g、「Vitamin」里的 iu 都不算单位（(?<![a-z]) … (?![a-z])）。
_DOSE_UNIT_IN_TEXT_RE = re.compile(
    r"(毫升|毫克|微克|盎司|片|粒|滴|包|袋|支|喷)"
    r"|(?<![a-z])(mcg|mg|ml|μg|ug|iu|oz|g)(?![a-z])",
    re.IGNORECASE,
)


def _dose_text_has_unit(text: Any) -> bool:
    """剂量文本里是否已经带了单位（「5ml」「半片」「1 滴」都算）。"""
    return bool(_DOSE_UNIT_IN_TEXT_RE.search(str(text or "")))


def _medication_row_for_ai(row):
    """用药记录：把 dosage + dosage_unit 合成一句能直接念的剂量。

    返回在原始两列之外补 dose_text（家长说法）、dosage_unit_text（中文单位），
    并在「文本自带单位 + 表里还有单位」时给 dose_unit_conflict / dose_note，
    让模型知道 dosage_unit 是默认值、不许拼进去。
    """
    out = dict(row)
    dosage = str(row.get("dosage") or "").strip()
    unit_raw = str(row.get("dosage_unit") or "").strip()
    unit_text = _MEDICATION_UNIT_TEXT.get(unit_raw.lower(), unit_raw) if unit_raw else ""
    if unit_text:
        out["dosage_unit_text"] = unit_text

    dose = ""
    if dosage:
        if _dose_text_has_unit(dosage):
            dose = dosage
            if unit_raw:
                out["dose_unit_conflict"] = True
                out["dose_note"] = (
                    "dosage 原文（%s）里已经带了单位，dosage_unit=%s 是这张表的默认值、"
                    "不代表家长说的单位；念剂量只用 dose_text，别拼成「%s%s」"
                    % (dosage, unit_raw, dosage, unit_raw)
                )
        elif unit_text:
            dose = "%s %s" % (dosage, unit_text)
        else:
            dose = dosage
    if dose:
        out["dose_text"] = dose
    return out


def _allergy_row_for_ai(row):
    """过敏测试：has_reaction / status 编码翻成中文结论。"""
    out = dict(row)
    raw = row.get("has_reaction")
    has = raw in (1, "1", True, "true", "True")
    out["reaction_text"] = "有反应" if has else "无反应"
    status = str(row.get("status") or "").strip().lower()
    out["status_text"] = _ALLERGY_STATUS_TEXT.get(status, "")
    return out


def _milestone_row_for_ai(row):
    """里程碑：分类英文键翻中文，「第一次」单独标出来。"""
    out = dict(row)
    cat = str(row.get("category") or "").strip().lower()
    out["category_text"] = _MILESTONE_CATEGORY_TEXT.get(cat, cat)
    out["first_text"] = "是（第一次）" if row.get("is_first") else "不是"
    return out


def _solid_food_row_for_ai(row):
    """辅食添加：分类/反应/是否常吃翻中文（reaction=mild 不能直接给模型）。"""
    out = dict(row)
    cat = str(row.get("food_category") or "").strip().lower()
    out["food_category_text"] = _FOOD_CATEGORY_TEXT.get(cat, cat)
    reac = str(row.get("reaction") or "").strip().lower()
    out["reaction_text"] = _FOOD_REACTION_TEXT.get(reac, reac)
    out["favorite_text"] = "常吃" if row.get("is_favorite") else "不常吃"
    return out


def _checkup_row_for_ai(row):
    """体检：result 翻中文（normal/abnormal/borderline）。"""
    out = dict(row)
    res = str(row.get("result") or "").strip().lower()
    out["result_text"] = _CHECKUP_RESULT_TEXT.get(res, res)
    return out


def _fontanelle_row_for_ai(row):
    """囟门：open/closing/closed 翻成未闭合/正在闭合/已闭合。"""
    out = dict(row)
    for col in ("anterior_status", "posterior_status"):
        raw = str(row.get(col) or "").strip().lower()
        out[col + "_text"] = _FONTANELLE_STATUS_TEXT.get(raw, raw)
    return out


def _allergy_history_row_for_ai(row):
    """过敏史：过敏原类型/严重程度/状态翻中文。anaphylaxis 绝不能被念成「过敏性」了事。"""
    out = dict(row)
    for col, table in (("allergen_type", _ALLERGEN_TYPE_TEXT),
                       ("severity_level", _ALLERGY_SEVERITY_TEXT),
                       ("status", _ALLERGY_HISTORY_STATUS_TEXT)):
        raw = str(row.get(col) or "").strip().lower()
        out[col + "_text"] = table.get(raw, raw)
    return out


def _asq_row_for_ai(row):
    """ASQ 筛查：result 翻中文，并把五个能区分数收成中文键，方便模型逐项说。"""
    out = dict(row)
    res = str(row.get("result") or "").strip().lower()
    out["result_text"] = _ASQ_RESULT_TEXT.get(res, res)
    out["areas"] = {
        "沟通": row.get("communication_score"),
        "大运动": row.get("gross_motor_score"),
        "精细动作": row.get("fine_motor_score"),
        "解决问题": row.get("problem_solving_score"),
        "个人-社会": row.get("personal_social_score"),
    }
    return out


def _leap_row_for_ai(row):
    """飞跃期：leap_number 说成「第 N 次飞跃」，完成状态说人话。"""
    out = dict(row)
    try:
        n = int(row.get("leap_number"))
        out["leap_text"] = "第 %d 次飞跃" % n
    except (TypeError, ValueError):
        out["leap_text"] = ""
    if not row.get("end_date"):
        out["state_text"] = "进行中（结束日期未记录）"
    elif row.get("is_completed"):
        out["state_text"] = "已度过"
    else:
        out["state_text"] = "已记录结束日期但未标记度过"
    return out


# 查空了要指路，而不是让模型直接回「没有记录」。
# 家长嘴里的「体检」既可能指儿保体检（checkup_records：身高体重头围、结论、下次日期），
# 也可能指看病（health_records：发烧、症状、用药文本）；「体温」也可能记在健康档案里。
# 选错表时返回的是 0 条——比报错更糟，家长会以为自己记漏了。空结果附一句指路，
# 模型可以在同一轮换表重查，不用家长再问一遍。只在 0 条时出现，有数据时不搅局。
_EMPTY_HINT_BY_TYPE: Dict[str, str] = {
    "health": ("健康档案（就诊/症状/用药文本）里没有这条记录。"
               "若家长问的其实是儿保体检（身高体重头围、体检结论、下次体检日），"
               "改用 record_type=checkup 再查一次；若问的是体温，用 temperature。"),
    "checkup": ("体检记录里没有。若家长问的其实是看病/发烧/症状，"
                "改用 record_type=health；问疫苗用 query_vaccine_summary。"),
    "temperature": ("体温页没有测温记录。若家长说的是健康档案里手填的体温，"
                    "改用 record_type=health；没测过就直说没记录。"),
    "medication": ("用药记录里没有这条。若家长说的是看病时顺手写在健康档案里的用药文本"
                   "（health 的 medication 字段），改用 record_type=health 再查一次；"
                   "问有没有设吃药提醒，用 query_reminders。"),
}

# 查空了会指路（上面那张表），但「有数据却查错了表」一句话都不说，比查空更难发现：
# 家长问「上次体检怎么样」，模型去查 health（就诊）照样拿到几条感冒记录，于是把感冒
# 当体检答了；有数据、有 ID、有日期，看上去完全可信。这三张最易混的表只要带回数据就
# 附一句「本表到底装什么」，模型看见就能自己纠回来。
# 只在有数据时加：查空时由 _EMPTY_HINT_BY_TYPE 负责，别一次回两段同样的话。
_SCOPE_NOTE_BY_TYPE: Dict[str, str] = {
    "health": ("本表是健康档案/看诊记录（发烧、症状、用药文本、健康档案里手填的体温），"
               "不含身高体重与体检结论。家长问的若是儿保体检（身高体重头围、体检结论、"
               "下次体检日），改用 record_type=checkup；问吃过的药，"
               "改用 record_type=medication。"),
    "checkup": ("本表是儿保体检记录（身高体重头围、体检结论、下次体检日），不含发烧、症状、"
                "用药。家长问的若是看病/发烧，改用 record_type=health。"),
    "temperature": ("本表是「体温」页的测温记录（measure_time 与测温值），"
                    "不含健康档案里手填的体温（那些在 health），也不含用药记录（medication）。"),
    "medication": ("本表是「用药」页的吃药记录（药名、剂量、吃药时间），"
                   "不含用药提醒（那些用 query_reminders），也不含健康档案/看诊记录里"
                   "顺手写的用药文本（那些在 health 的 medication 字段）。"),
}


def _run_query_records(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    # record_type 可能是字符串、也可能是模型顺手包成 {"type": "diaper"} 的对象（迭代 22 统一处理）
    raw_type = args.get("record_type")
    if isinstance(raw_type, dict):
        raw_type = raw_type.get("type")
    record_type = _normalize_record_type(raw_type)
    days = _safe_days(args.get("days"), default=7)
    limit = _safe_limit(args.get("limit"), default=20)
    # 自然日窗口（上线前收口）：days=1 是今天一天，不再把昨天算进来
    since, win_start, win_end = _window_bounds(days)

    table_map = {
        "feeding": ("feeding_records", "start_time"),
        "sleep": ("sleep_records", "start_time"),
        "diaper": ("diaper_records", "change_time"),
        "growth": ("growth_records", "record_date"),
        # health 是健康档案/看诊类记录（含健康记录里手填的体温、用药文本），
        # 与「体温」页记在 temperature_records 的测温记录是两回事 —— 以前 schema
        # 把 health 写成「健康/体温」，家长问「今天体温多少」时查到的是健康记录，
        # 体温页刚记的 38.2℃ 一条都看不到，模型还答得理直气壮。
        "health": ("health_records", "record_date"),
        "care": ("care_events", "start_time"),
        "temperature": ("temperature_records", "measure_time"),
        "medication": ("medication_records", "measure_time"),
        # 疫苗用实际接种日期：只排了计划没打的（actual_date 为空）不该算「打过」，
        # 查「最近打了什么疫苗」时被 NULL 排除掉正是想要的结果。
        "vaccine": ("vaccine_details", "actual_date"),
        "pumping": ("pumping_records", "pump_time"),
        "teething": ("teething_records", "erupt_date"),
        "milestone": ("milestones", "achieved_date"),
        "allergy": ("allergy_tests", "test_date"),
        # 迭代 10：把「发育/健康那一侧」剩下的记录类型补齐（见下方 history_types）
        "solid_food": ("solid_food_records", "first_try_date"),
        "checkup": ("checkup_records", "checkup_date"),
        "fontanelle": ("fontanelle_records", "check_date"),
        "allergy_history": ("allergy_history", "first_occurrence_date"),
        "asq": ("asq_screenings", "screening_date"),
        "leap": ("leap_records", "start_date"),
    }
    # 这些是「状态清单 / 长期档案」而不是「近期活动」：牙长出来就一直算数、里程碑发生过
    # 就一直算数、辅食加过就一直算数、体检与 ASQ 是档案、过敏史是长期结论。
    # 套 7 天窗口会让家长问「第一次吃鸡蛋是什么时候」时听到「近 7 天没有记录」。
    history_types = {"teething", "milestone", "allergy",
                     "solid_food", "checkup", "fontanelle", "allergy_history", "asq", "leap"}

    if record_type not in table_map:
        return _record_type_error(raw_type, list(table_map))
    table, time_col = table_map[record_type]

    try:
        if record_type in history_types:
            rows = db.execute(
                f"SELECT * FROM {table} WHERE baby_id = ? ORDER BY {time_col} DESC LIMIT ?",
                (baby_id, limit),
            ).fetchall()
        elif record_type == "sleep":
            # 睡眠按「睡眠日」（醒来日）过滤，与睡眠页 / 统计 / analyze_baby_data 同口径：
            # 23:00→次日 07:00 的整觉属于醒来那天，按 start_time 筛会在「今天 / 近 1 天」
            # 里整段漏掉；同时加明天上界，误填成未来醒来的记录不算进「近 N 天」。
            import sleep_utils
            _sleep_end_excl = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            rows = db.execute(
                f"SELECT * FROM {table} WHERE baby_id = ?"
                f" AND {sleep_utils.SLEEP_DAY_EXPR} >= ? AND {sleep_utils.SLEEP_DAY_EXPR} < ?"
                f" ORDER BY {time_col} DESC LIMIT ?",
                (baby_id, win_start, _sleep_end_excl, limit),
            ).fetchall()
        else:
            rows = db.execute(
                f"SELECT * FROM {table} WHERE baby_id = ? AND {time_col} >= ? ORDER BY {time_col} DESC LIMIT ?",
                (baby_id, since, limit),
            ).fetchall()
        records = [dict(r) for r in rows]
        if record_type == "feeding":
            # 哺乳时长库里存秒，读出去必须带单位（*_seconds + *_text），
            # 否则模型按 schema 的「分钟」去理解，608 秒会被答成 608 分钟。
            records = [_feeding_row_for_ai(r) for r in records]
        elif record_type == "teething":
            records = [_teething_row_for_ai(r) for r in records]
        elif record_type == "allergy":
            records = [_allergy_row_for_ai(r) for r in records]
        elif record_type == "milestone":
            records = [_milestone_row_for_ai(r) for r in records]
        elif record_type == "solid_food":
            records = [_solid_food_row_for_ai(r) for r in records]
        elif record_type == "checkup":
            records = [_checkup_row_for_ai(r) for r in records]
        elif record_type == "fontanelle":
            records = [_fontanelle_row_for_ai(r) for r in records]
        elif record_type == "allergy_history":
            records = [_allergy_history_row_for_ai(r) for r in records]
        elif record_type == "asq":
            records = [_asq_row_for_ai(r) for r in records]
        elif record_type == "leap":
            records = [_leap_row_for_ai(r) for r in records]
        elif record_type == "care":
            # event_type 是英文码（bath/outdoor/water…），必须带中文说法出去（迭代 22）
            records = [_care_row_for_ai(r) for r in records]
        elif record_type == "pumping":
            # 左/右侧时长库里是秒（迭代 23，与迭代 1 的哺乳时长同一个坑）
            records = [_pumping_row_for_ai(r) for r in records]
        elif record_type == "diaper":
            # wet/dirty/both/dry、颜色、臀部皮肤都是英文码（迭代 23）
            records = [_diaper_row_for_ai(r) for r in records]
        elif record_type == "sleep":
            # 质量与 is_nap 三态（迭代 23）
            records = [_sleep_row_for_ai(r) for r in records]
        elif record_type == "temperature":
            # 测温部位与 is_fever 结论（迭代 23）
            records = [_temperature_row_for_ai(r) for r in records]
        elif record_type == "health":
            # record_type routine/fever/doctor…（迭代 23）
            records = [_health_row_for_ai(r) for r in records]
        elif record_type == "medication":
            # 剂量单位（迭代 28）：dosage + dosage_unit 原样出去会念成「5ml 毫克」
            records = [_medication_row_for_ai(r) for r in records]
        result = {
            "success": True,
            "record_type": record_type,
            "time_field": time_col,
            "days": days,
            "count": len(records),
            "records": records,
        }
        # 告诉模型这次的窗口到底是「近 N 天」还是「全部历史」，
        # 否则它会照着 days=7 说「近 7 天」，而返回的其实是从小到大的全部牙。
        if record_type in history_types:
            result["time_scope"] = "全部历史（该类型是长期状态，不受 days 限制）"
        else:
            # 迭代 29：把窗口说成具体日期区间（「08-12 至 08-18」），
            # 模型照着「近 N 天」念时家长没法核对，问「昨天」「这周」还容易差一天。
            result["time_scope"] = "近 %d 个日历日（%s 至 %s，含今天）" % (days, win_start, win_end)
            result["window"] = _window_block(days, win_start, win_end)
        # count 只是「本次返回了几条」。limit 一截断它就不是总数了，而模型会直接把 count
        # 当总数答出来：近 7 天换了 30 次尿布、limit=20 时，家长听到的是「20 次」，
        # 少报的 10 次一声不响。补一条 COUNT(*)（同窗口、同宝宝）给出真实总数，
        # 并在被截断时明说不要拿 count 当总数、要明细就把 limit 调大。
        total = None
        try:
            if record_type in history_types:
                cnt_row = db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE baby_id = ?", (baby_id,)
                ).fetchone()
            else:
                cnt_row = db.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE baby_id = ? AND {time_col} >= ?",
                    (baby_id, since),
                ).fetchone()
            if cnt_row is not None:
                total = int(cnt_row[0])
        except sqlite3.Error:
            total = None       # 计数失败不能连累主查询，退回「只报本次条数」
        if total is not None:
            result["total_count"] = total
            result["truncated"] = total > len(records)
            if result["truncated"]:
                result["note"] = ("本次只返回最近 %d 条，同范围内共 %d 条："
                                  "报「一共几次 / 共几条」要用 total_count，"
                                  "不要把 count 当总数；要更多明细把 limit 调大（最大 100）。"
                                  % (len(records), total))
        if records:
            scope_note = _SCOPE_NOTE_BY_TYPE.get(record_type)
            if scope_note:
                result["scope_note"] = scope_note
        if not records:
            hint = _EMPTY_HINT_BY_TYPE.get(record_type)
            if hint:
                result["hint"] = hint
        # 护理事件再给一份「按类别计数」（迭代 22）：家长问「这周洗了几次澡」「抚触做了几次」，
        # 让模型去数 records 容易漏（尤其被 limit 截断时），直接给它按类别的总数。
        # 计数走 DB 而非返回行，截断也不会少算。
        if record_type == "care":
            try:
                cnt_rows = db.execute(
                    "SELECT event_type, COUNT(*) FROM care_events "
                    "WHERE baby_id = ? AND start_time >= ? GROUP BY event_type",
                    (baby_id, since),
                ).fetchall()
                if cnt_rows:
                    result["count_by_type"] = {
                        CARE_EVENT_TYPE_LABEL.get(str(t or "").strip().lower(), str(t or "")): int(n)
                        for t, n in cnt_rows
                    }
                    result["count_by_type_scope"] = (
                        "%s 至 %s（%d 个日历日），按类别计全部条数（不受 limit 影响）"
                        % (win_start, win_end, days))
            except sqlite3.Error:
                pass
        return result
    except Exception as e:
        return {"success": False, "error": str(e)}


def _run_query_vaccine_summary(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """疫苗进度：打了几针 / 下一针什么时候 / 有没有逾期没打 / 有没有不良反应。

    为什么不直接用 query_records 的 vaccine：那张表只有「实际接种日」，只排了计划
    没打的针（actual_date 为空）会被过滤掉，家长问「下一针什么时候」永远答不上来；
    而且历史上还并存一张老表 vaccines（vaccine_utils 已统一合并口径），
    自己写 SQL 选一张表会漏数据。
    """
    try:
        from vaccine_utils import merged_vaccinations
    except Exception as e:                                    # pragma: no cover
        return {"success": False, "error": "疫苗模块加载失败: %s" % e}

    rows = merged_vaccinations(db, baby_id) or []
    today = datetime.date.today().strftime("%Y-%m-%d")

    def _loc(r):
        status = str(r.get("status") or "").strip().lower()
        vtype = str(r.get("vaccine_type") or "").strip().lower()
        dose = r.get("dose_number")
        try:
            dose_text = "第 %d 针" % int(dose)
        except (TypeError, ValueError):
            dose_text = ""
        return {
            "vaccine_name": r.get("vaccine_name") or "",
            "dose_text": dose_text,
            "type_text": _VACCINE_TYPE_TEXT.get(vtype, vtype),
            "status_text": _VACCINE_STATUS_TEXT.get(status, status),
            "scheduled_date": r.get("scheduled_date") or "",
            "actual_date": r.get("actual_date") or "",
            "has_reaction": 1 if r.get("has_reaction") else 0,
            "reaction_detail": r.get("reaction_detail") or "",
        }

    vaccinated = [_loc(r) for r in rows if r.get("actual_date")]
    pending = [_loc(r) for r in rows if not r.get("actual_date")]
    upcoming = sorted([p for p in pending if p["scheduled_date"] and p["scheduled_date"] >= today],
                      key=lambda x: x["scheduled_date"])
    overdue = sorted([p for p in pending if p["scheduled_date"] and p["scheduled_date"] < today],
                     key=lambda x: x["scheduled_date"])
    reactions = [v for v in vaccinated if v["has_reaction"]]

    notes = []
    if not rows:
        notes.append("库里还没有疫苗记录（既没排计划也没接种记录），不能据此说「一针都没打」——"
                     "可能是没录，先问家长是否记录过。")
    if overdue:
        notes.append("有 %d 针计划日期已过但没记接种，可能只是漏记，也可能是漏打；"
                     "提醒家长核对接种本，不要直接断言「漏种」。" % len(overdue))

    return {
        "success": True,
        "total_count": len(rows),
        "vaccinated_count": len(vaccinated),
        "pending_count": len(pending),
        "next_dose": upcoming[0] if upcoming else None,
        "upcoming": upcoming[:5],
        "overdue": overdue[:5],
        "overdue_count": len(overdue),
        "recent_vaccinated": vaccinated[:3],
        "reaction_count": len(reactions),
        "reactions": reactions[:3],
        "note": " ".join(notes),
        "source": "vaccine_details + vaccines（合并去重后的结果）",
    }


def _run_query_teeth_summary(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """出牙进度：已长几颗 / 还差几颗 / 哪几颗还没长。

    为什么单开一个工具而不塞进 query_records：家长问「长了几颗牙」「还差几颗」
    「上牙长齐了吗」，需要的是**相对 20 颗乳牙的补集**，而 query_records 只能回
    一串记录。让模型自己拿 6 条记录去跟 20 颗比，它会数错，也说不清「哪几颗没长」。
    """
    rows = db.execute(
        "SELECT * FROM teething_records WHERE baby_id = ? ORDER BY erupt_date DESC, id DESC",
        (baby_id,),
    ).fetchall()
    records = [dict(r) for r in rows]

    codes: List[str] = []
    for r in records:
        code = str(r.get("tooth_code") or "").strip()
        if code in _FDI_TOOTH_ORDER and code not in codes:
            codes.append(code)

    missing = [{"tooth_code": c, "tooth_text": _tooth_label(c) or c,
                "quadrant": _tooth_quadrant_text(c),
                "position_text": _TEETH_POSITION_TEXT.get(_teeth_quadrant(c)[0] or "", ""),
                "side_text": _TEETH_SIDE_TEXT.get(_teeth_quadrant(c)[1] or "", "")}
               for c in _FDI_TOOTH_ORDER if c not in codes]

    by_quadrant: Dict[str, int] = {}
    for c in codes:
        q = _tooth_quadrant_text(c)
        if q:
            by_quadrant[q] = by_quadrant.get(q, 0) + 1
    # 「上牙还差几颗」这种问法要现成答案：模型自己从 15 个名单里按象限数会数错
    missing_by_quadrant: Dict[str, int] = {}
    for m in missing:
        q = m["quadrant"]
        if q:
            missing_by_quadrant[q] = missing_by_quadrant.get(q, 0) + 1

    notes = []
    unmapped = len(records) - len(codes)
    if unmapped > 0:
        notes.append("有 %d 条出牙记录没有牙位编码（老记录或手填），已按条数计入已长颗数；"
                     "「哪几颗还没长」是按编码算的，所以那份名单里可能有至多 %d 颗其实已经长了、"
                     "只是没记牙位，别把名单当成绝对结论。" % (unmapped, unmapped))
    if not records:
        notes.append("库里还没有出牙记录，不能推断「一颗都没长」——可能是没记，先问家长是否记录过。")

    return {
        "success": True,
        "total_teeth": 20,
        # 已长颗数按记录条数（出牙页一条记录 = 一颗牙）；remaining 由它推出，
        # 而 missing 是按牙位编码算的补集 —— 两者在「有记录没编码」时不等，
        # 这种事在 note 里说清楚，别让模型把 13 和 15 混着念。
        "erupted_count": len(records),
        "mapped_count": len(codes),             # 能对上牙位编码的颗数
        "unmapped_count": unmapped,
        "remaining_count": max(0, 20 - len(records)),
        "by_quadrant": by_quadrant,
        "missing_by_quadrant": missing_by_quadrant,
        "missing_teeth": [m["tooth_text"] for m in missing],
        "missing_detail": missing,
        "latest_erupt_date": (records[0].get("erupt_date") or "") if records else "",
        "note": " ".join(notes),
        "source": "teething_records",
    }


def _clock_hhmm(value: Any) -> Optional[str]:
    """取出一串时间里的「一天几点」，返回 'HH:MM'；取不到回 None。

    为什么单独抽出来（2026-12-16 迭代 14）：`medication_reminders.reminder_time`
    按写入口的统一口径存的是 'YYYY-MM-DD HH:MM:SS'，可「每天八点吃维生素 D」
    这句话里**日期部分只是「从哪天开始」，没有语义**。拿整串去做两件事都会错：

      ① 去重：同一句话隔一天说一遍，日期不同就去重不上 ⇒ 库里两条 ⇒ 一天响两次
         （迭代 13 的去重是 `reminder_time = ?` 整串比较，只有当天重说才拦得住）；
      ② 复述：把 '2026-12-16 08:00:00' 原样念给家长，听着像「只在今天八点提醒」。

    兼容库里可能出现的三种形态：'YYYY-MM-DD HH:MM:SS'、'YYYY-MM-DD HH:MM'、'HH:MM'。
    REST 侧允许 reminder_time 为空串（前端只提交 next_dose_time），空值回 None。
    """
    s = str(value or "").strip()
    if not s:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return None
    return "%02d:%02d" % (hour, minute)


def _reminder_day_phrase(date_str: str, today: Optional[datetime.date] = None) -> str:
    """把「2026-12-20」说成「今天 / 明天 / 3 天后 / 2 天前」。

    提醒类问答全是相对时间（「还有几天」「是不是过期了」），只给绝对日期模型会自己心算，
    算错一天就会把明天的疫苗说成今天。算不出来就回空串，不编。
    """
    today = today or datetime.date.today()
    s = str(date_str or "").strip()[:10]
    try:
        d = datetime.datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    delta = (d - today).days
    if delta == 0:
        return "今天"
    if delta == 1:
        return "明天"
    if delta == 2:
        return "后天"
    if delta == -1:
        return "昨天"
    if delta > 0:
        return "%d 天后" % delta
    return "%d 天前" % (-delta)


def _run_query_reminders(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """提醒清单：在吃哪些药、什么时候吃，以及体检/疫苗/自定义提醒哪天到期。

    为什么单开：medication_reminders / health_reminders 是两张独立表，
    query_records 一张也不覆盖，家长问「今天要吃什么药」「提醒还有几天到期」
    只能听「查不到」。而这两张表最容易答错的地方是**把提醒当成已完成**——
    窗口只有 days 天（默认 7），但「有没有提醒」这句话问的是全库：窗口外的未完成提醒
    单独放在 beyond_window 里并附说明，不能因为窗口内为空就答「没有提醒」（迭代 17）。
    """
    # days 不走 _safe_days：那里的下界是 1，模型偶尔会给 0 或负数（「就看今天」写成
    # days=0），clamp 成 1 天等于偷偷把窗口缩到「只看明天」，家长问的「这周还有啥提醒」
    # 就会漏。这里 ≤0 一律回落到默认 7 天。
    try:
        days = int(args.get("days"))
    except (TypeError, ValueError):
        days = 7
    if days <= 0:
        days = 7
    days = min(days, 365)
    ok_i, include_inactive, err_i = as_flag(args.get("include_inactive"), "include_inactive")
    if not ok_i:
        return {"success": False, "error": err_i}
    ok_c, include_completed, err_c = as_flag(args.get("include_completed"), "include_completed")
    if not ok_c:
        return {"success": False, "error": err_c}

    today = datetime.date.today()
    today_s = today.strftime("%Y-%m-%d")
    window_end = (today + datetime.timedelta(days=days)).strftime("%Y-%m-%d")

    # ---- 用药提醒 ----
    try:
        med_rows = db.execute(
            "SELECT * FROM medication_reminders WHERE baby_id = ? ORDER BY reminder_time ASC, id ASC",
            (baby_id,),
        ).fetchall()
    except sqlite3.Error as e:
        return {"success": False, "error": "读取用药提醒失败: %s" % e}
    medications = []
    has_active_med = False
    for r in med_rows:
        row = dict(r)
        active = 1 if row.get("is_active") in (1, "1", True) else 0
        if active:
            has_active_med = True
        if not active and not include_inactive:
            continue
        next_dose = str(row.get("next_dose_time") or "")
        clock = _clock_hhmm(row.get("reminder_time"))
        medications.append({
            "id": row.get("id"),
            "medication_name": row.get("medication_name") or "",
            "dosage": row.get("dosage") or "",
            "frequency": row.get("frequency") or "",
            "reminder_time": row.get("reminder_time") or "",
            # reminder_time 落库是整串「起始日期 + 几点」，直接交给模型会被读成
            # 「只在某个日期提醒」。这里把「一天几点」单独说清楚（迭代 14）。
            "reminder_clock": clock,
            "reminder_time_text": ("每天 %s" % clock) if clock else "未设置提醒时间",
            "next_dose_time": next_dose,
            "next_dose_day_phrase": _reminder_day_phrase(next_dose, today) if next_dose else "",
            "active_text": "启用中" if active else "已停用",
        })

    # ---- 体检 / 疫苗 / 自定义提醒 ----
    try:
        health_rows = db.execute(
            "SELECT * FROM health_reminders WHERE baby_id = ? ORDER BY due_date ASC, id ASC",
            (baby_id,),
        ).fetchall()
    except sqlite3.Error as e:
        return {"success": False, "error": "读取健康提醒失败: %s" % e}

    overdue, due_today, upcoming, later, completed = [], [], [], [], []
    completed_count = 0
    for r in health_rows:
        row = dict(r)
        done = row.get("is_completed") in (1, "1", True)
        if done:
            completed_count += 1
        due = str(row.get("due_date") or "")
        rtype = str(row.get("reminder_type") or "").strip().lower()
        item = {
            "id": row.get("id"),
            "reminder_type_text": _REMINDER_TYPE_TEXT.get(rtype, rtype),
            "title": row.get("title") or "",
            "due_date": due,
            "day_phrase": _reminder_day_phrase(due, today),
            "is_completed": 1 if done else 0,
            "status_text": "已完成" if done else "未完成",
        }
        if done:
            # 已完成不是「待办」。以前 done 的项会落进 upcoming，include_completed=true 时
            # 连 upcoming_count 都跟着涨，家长听到「窗口内还有 5 件要办」，其中 3 件其实
            # 早就打完了。现在单独放 completed，待办只数没做的。
            if include_completed:
                completed.append(item)
            continue
        if due and due < today_s:
            overdue.append(item)
        elif due == today_s:
            due_today.append(item)
        elif due and due <= window_end:
            upcoming.append(item)
        elif due:
            # 窗口外（7 天后）的未完成提醒：以前直接丢掉，返回里一个字都没有。
            # 家长问「有没有体检提醒」「下次体检哪天」时，模型只看见窗口内的部分，
            # 很自然就答「没有提醒」——库里却明明有一条下个月的体检。
            # 这类「静默丢数据」比报错难发现得多，所以单独列出来并附说明。
            later.append(item)

    notes = []
    if medications:
        notes.append("用药提醒只是「该吃了」的清单，是否已经吃要看 query_records 的 medication 记录，"
                     "不要把提醒当成已服用。")
    if not medications and not health_rows:
        notes.append("库里还没有任何提醒记录，不能据此说「没有要吃的药 / 没有要体检」——"
                     "可能是家长没设提醒，先问一句。")
    if overdue:
        notes.append("有 %d 条提醒已过到期日且没标完成，可能只是忘了打卡，不要直接说「已经耽误了」。" % len(overdue))
    if later:
        head = later[0]
        when = head.get("day_phrase") or head.get("due_date") or ""
        notes.append("另有 %d 条未完成提醒在 %d 天窗口之外（最近一条 %s：%s）。"
                     "家长问「有没有体检/疫苗提醒」「下次体检哪天」时，不要只看窗口内就回「没有」，"
                     "先把这条说出来；要更完整的清单把 days 调大（最大 365）。"
                     % (len(later), days, when, head.get("title") or ""))

    # 「设了提醒却一次都没响」是家长最难自查的一类问题：提醒页写着「启用中」，
    # 可推送开关在「设置 → 通知」里另有一份（用药提醒默认关）。这里把两个开关的
    # 真实状态一起带出去，关着就说明白，别让家长等到点没动静了再来问（迭代 19）。
    switches = {}
    for rtype, (key, _label) in _NOTIFY_SWITCH_BY_REMINDER.items():
        state = _notification_switch_state(rtype)
        if state is not None:
            switches[key] = bool(state)
    any_pending_health = bool(overdue or due_today or upcoming or later)
    off_labels = []
    if switches.get("medication_reminder_enabled") is False and has_active_med:
        off_labels.append("用药提醒")
    if switches.get("health_reminder_enabled") is False and any_pending_health:
        off_labels.append("体检/健康提醒")
    if off_labels:
        notes.append("提醒本身是启用中的，但「设置 → 通知」里 %s 的推送开关关着，到点不会响；"
                     "家长问「设了提醒怎么没提醒我」时先说这一句，再让他去打开开关。"
                     % " / ".join(off_labels))
    if _reminder_master_on() is False and (has_active_med or any_pending_health):
        notes.append("另外「设置 → 通知」的提醒总开关也是关的，所有提醒到点都不会推送，"
                     "要响得先把这个总开关打开。")

    out = {
        "success": True,
        "window_days": days,
        "window_end": window_end,
        "medication_count": len(medications),
        "medications": medications,
        "due_today": due_today,
        "due_today_count": len(due_today),
        "overdue": overdue[:5],
        "overdue_count": len(overdue),
        "upcoming": upcoming[:8],
        "upcoming_count": len(upcoming),
        # 窗口外但确实存在的未完成提醒：看见它才敢说「有」或「没有」
        "beyond_window": later[:5],
        "beyond_window_count": len(later),
        "completed": completed[:5],
        "completed_count": completed_count,
        "note": " ".join(notes),
        "source": "medication_reminders + health_reminders",
    }
    if switches:
        out["notification_switches"] = switches
    return out


def _run_create_feeding_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    ok, feeding_type, err = validate_enum(args.get("feeding_type"), VALID_FEEDING_TYPES, "喂养类型")
    if not ok:
        return {"success": False, "error": err}

    ok, amount, err = validate_amount(args.get("amount"), "奶量")
    if not ok:
        return {"success": False, "error": err}
    if amount is None:
        amount = 0

    # 模型按「分钟」给，库里存「秒」
    ok, left_sec, err = _minutes_to_seconds(args.get("left_duration"), "左侧哺乳时长")
    if not ok:
        return {"success": False, "error": err}

    ok, right_sec, err = _minutes_to_seconds(args.get("right_duration"), "右侧哺乳时长")
    if not ok:
        return {"success": False, "error": err}

    ok, side, err = _validate_choice(args.get("side"), VALID_FEEDING_SIDES, "哺乳侧")
    if not ok:
        return {"success": False, "error": err}

    ok, note, err = validate_text_length(args.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return {"success": False, "error": err}

    ok, start_time, err = _parse_datetime(args.get("start_time"), "喂养开始时间")
    if not ok:
        return {"success": False, "error": err}

    ok, end_time, err = _parse_datetime(args.get("end_time"), "喂养结束时间", default_now=False)
    if not ok:
        return {"success": False, "error": err}
    if end_time and end_time < start_time:
        return {"success": False, "error": f"喂养结束时间（{end_time}）早于开始时间（{start_time}），请确认。"}

    try:
        cur = db.execute(
            """INSERT INTO feeding_records
               (baby_id, start_time, end_time, feeding_type, amount, side, note, left_duration, right_duration)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (baby_id, start_time, end_time, feeding_type, amount, side, note, left_sec, right_sec),
        )
        db.commit()
        emit_record_event("feeding_records", cur.lastrowid)
        return {
            "success": True,
            "message": f"已添加喂养记录（ID={cur.lastrowid}）",
            "id": cur.lastrowid,
            "feeding_type": feeding_type,
            "amount": amount,
            "start_time": start_time,
        }
    except Exception as e:
        return {"success": False, "error": f"插入喂养记录失败: {e}"}


def _run_create_sleep_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    ok, start_time, err = _parse_datetime(args.get("start_time"), "入睡时间")
    if not ok:
        return {"success": False, "error": err}

    ok, end_time, err = _parse_datetime(args.get("end_time"), "醒来时间", default_now=False)
    if not ok:
        return {"success": False, "error": err}

    ok, duration, err = validate_duration(args.get("duration_minutes"), "睡眠时长")
    if not ok:
        return {"success": False, "error": err}

    # 起止时间都给时：必须「结束晚于开始」且单次 ≤ 24 小时；时长一律由起止算出来。
    # 旧注释为避免「跨夜报错」允许 end < start，结果同一天 18:50→18:45 被静默
    # 算成 23h55m。Round 12 只拦了 None，漏了两处：
    #   · 模型同时传了 duration_minutes 时，旧逻辑 `if duration is None` 才用算出来的值，
    #     于是模型自报的 0 分钟 / 与起止对不上的数会覆盖真实时长；
    #   · 起止相同（0 分钟）当时 `_sleep_minutes` 返回 0 不算错；
    #   · 起止跨了两天以上（> 1440 分钟）当时不拦。
    if end_time:
        computed = _sleep_minutes(start_time, end_time)
        if computed is None:
            return {"success": False,
                    "error": f"醒来时间（{end_time}）早于入睡时间（{start_time}），请检查；若跨夜，请把醒来日期写为次日"}
        if computed <= 0:
            return {"success": False,
                    "error": f"醒来时间（{end_time}）与入睡时间（{start_time}）相同，睡眠时长不能为 0 分钟，请检查；若跨夜，请把醒来日期写为次日"}
        if computed > 24 * 60:
            return {"success": False,
                    "error": f"单次睡眠时长不能超过 24 小时（按起止算是 {computed // 60} 小时 {computed % 60} 分钟），请检查入睡 / 醒来时间"}
        # 起止齐全时以起止为准：模型自报的 duration_minutes 与起止不一致就忽略它。
        duration = computed
    elif duration is not None and duration <= 0:
        # 只有入睡时间、没给醒来时间，却报 0 分钟：不是有效记录。
        # 还在睡 → 两个都别填（记为「进行中」）；睡完了 → 补上醒来时间或正的时长。
        return {"success": False,
                "error": "睡眠时长必须大于 0 分钟；若宝宝还在睡，请不要填 duration_minutes（稍后补醒来时间或时长）"}

    quality = args.get("quality")
    if quality in (None, ""):
        quality = None
    else:
        quality = str(quality).strip().lower()
        if quality not in ("good", "normal", "poor"):
            return {"success": False, "error": f"quality 无效：{quality}，应为 good/normal/poor"}

    is_nap = args.get("is_nap")
    if is_nap in (None, ""):
        is_nap = None
    else:
        # bool("false")/bool(["x"]) 恒 True ⇒ 模型传字符串/数组也会被记成小憩。
        # 显式标记必须按真值解析，乱值直接报错而不是静默猜一个。
        ok_f, is_nap, ferr = as_flag(is_nap, "is_nap")
        if not ok_f:
            return {"success": False, "error": ferr}

    ok, note, err = validate_text_length(args.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return {"success": False, "error": err}

    try:
        cur = db.execute(
            """INSERT INTO sleep_records
               (baby_id, start_time, end_time, duration_minutes, sleep_quality, is_nap, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (baby_id, start_time, end_time, duration, quality, is_nap, note),
        )
        db.commit()
        emit_record_event("sleep_records", cur.lastrowid)
        extra = f"，{duration} 分钟" if duration is not None else ""
        return {
            "success": True,
            "message": f"已添加睡眠记录（ID={cur.lastrowid}{extra}）",
            "id": cur.lastrowid,
            "duration_minutes": duration,
            "start_time": start_time,
            "end_time": end_time,
        }
    except Exception as e:
        return {"success": False, "error": f"插入睡眠记录失败: {e}"}


def _run_create_diaper_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    ok, diaper_type, err = validate_enum(args.get("diaper_type"), VALID_DIAPER_TYPES, "如厕类型")
    if not ok:
        return {"success": False, "error": err}

    # 颜色/皮肤状态是独立列，不能再塞进 note —— 塞进 note 后前端显示不出颜色标签、
    # 红臀统计也看不到。取值对齐前端下拉框。
    ok, color, err = _validate_choice(args.get("color"), VALID_DIAPER_COLORS, "便便颜色")
    if not ok:
        return {"success": False, "error": err}

    ok, skin, err = _validate_choice(args.get("skin_condition"), VALID_SKIN_CONDITIONS, "皮肤状况")
    if not ok:
        return {"success": False, "error": err}

    ok, brand, err = validate_text_length(args.get("brand"), 100, "尿布品牌")
    if not ok:
        return {"success": False, "error": err}

    ok, note, err = validate_text_length(args.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return {"success": False, "error": err}

    ok, time_str, err = _parse_datetime(args.get("time"), "如厕时间")
    if not ok:
        return {"success": False, "error": err}

    try:
        cur = db.execute(
            """INSERT INTO diaper_records
               (baby_id, change_time, diaper_type, color, skin_condition, brand, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (baby_id, time_str, diaper_type, color, skin, brand, note),
        )
        db.commit()
        emit_record_event("diaper_records", cur.lastrowid)
        return {
            "success": True,
            "message": f"已添加如厕记录（ID={cur.lastrowid}）",
            "id": cur.lastrowid,
            "diaper_type": diaper_type,
            "time": time_str,
        }
    except Exception as e:
        return {"success": False, "error": f"插入如厕记录失败: {e}"}


def _run_create_growth_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    weight = args.get("weight_kg")
    height = args.get("height_cm")
    head = args.get("head_cm")
    if weight is None and height is None and head is None:
        return {"success": False, "error": "weight_kg / height_cm / head_cm 至少填一个"}
    if weight is not None:
        ok, weight, err = validate_weight(weight, "体重")
        if not ok:
            return {"success": False, "error": err}
    if height is not None:
        ok, height, err = validate_height(height, "身高")
        if not ok:
            return {"success": False, "error": err}
    if head is not None:
        ok, head, err = validate_head_circumference(head, "头围")
        if not ok:
            return {"success": False, "error": err}

    ok, note, err = validate_text_length(args.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return {"success": False, "error": err}

    ok, date_str, err = _parse_date(args.get("date"), "测量日期")
    if not ok:
        return {"success": False, "error": err}
    if not date_str:
        date_str = _today_str()

    # BMI 要跟 REST 接口一样自动算，否则 AI 记的生长记录在 BMI 图表里是空的
    bmi = _calc_bmi(weight, height)

    try:
        cur = db.execute(
            """INSERT INTO growth_records (baby_id, record_date, weight, height, head_circumference, bmi, note)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (baby_id, date_str, weight, height, head, bmi, note),
        )
        db.commit()
        emit_record_event("growth_records", cur.lastrowid)
        parts = []
        if weight is not None:
            parts.append(f"体重 {weight}kg")
        if height is not None:
            parts.append(f"身高 {height}cm")
        if head is not None:
            parts.append(f"头围 {head}cm")
        if bmi is not None:
            parts.append(f"BMI {bmi}")
        detail = f"，{'，'.join(parts)}" if parts else ""

        # 同一天重复记录很常见（误操作或一天量两次），提示一下但不禁用
        same_day = db.execute(
            "SELECT COUNT(*) FROM growth_records WHERE baby_id = ? AND date(record_date) = ?",
            (baby_id, date_str),
        ).fetchone()[0]
        tip = f"；注意 {date_str} 当天已有 {same_day} 条生长记录" if same_day > 1 else ""
        return {
            "success": True,
            "message": f"已添加生长记录（ID={cur.lastrowid}{detail}）{tip}",
            "id": cur.lastrowid,
            "date": date_str,
            "bmi": bmi,
        }
    except Exception as e:
        return {"success": False, "error": f"插入生长记录失败: {e}"}


def _run_create_health_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    ok, record_date, err = _parse_date(args.get("record_date"), "记录日期")
    if not ok:
        return {"success": False, "error": err}
    if not record_date:
        record_date = _today_str()

    # 类型必须包含 fever/doctor/medication —— 前端「健康记录」页就用这三个，
    # 只给 routine/vaccine 那套会让「宝宝发烧 38.6 度」根本记不下来。
    record_type = str(args.get("record_type") or "routine").strip().lower()
    if record_type not in HEALTH_TYPE_NAMES:
        return {"success": False, "error": f"record_type 无效: {record_type}，可选 {'/'.join(HEALTH_TYPE_LIST)}"}

    def _txt(key, limit):
        # 旧写法 str(v).strip()[:limit] 会把 list/dict 变成 "['x']" 静默入库。
        ok_t, v, err_t = as_text(args.get(key), key, max_length=limit)
        if not ok_t:
            raise ValueError(err_t)
        return (v or "").strip()[:limit]

    try:
        symptom = _txt("symptom", 200)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    temperature = args.get("temperature")
    if temperature in (None, ""):
        temperature = None
    else:
        try:
            temperature = float(temperature)
        except (TypeError, ValueError):
            return {"success": False, "error": "temperature 必须为数字（摄氏度）"}
        # 与 blueprints/health.py 的校验区间一致
        if not 30 < temperature <= 45:
            return {"success": False, "error": "temperature 应在 30-45 ℃ 之间"}

    # title 是 NOT NULL。没给就按「类型中文名 + 症状」推导，与 REST 接口同口径。
    try:
        title = _txt("title", 200)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if not title:
        title = HEALTH_TYPE_NAMES[record_type] + (f" · {symptom[:40]}" if symptom else "")
    if not title:
        return {"success": False, "error": "title 不能为空"}

    ok, note, err = validate_text_length(args.get("note"), NOTE_MAX_LENGTH, "备注")
    if not ok:
        return {"success": False, "error": err}

    ok, hospital, err = validate_text_length(args.get("hospital"), 200, "医院名")
    if not ok:
        return {"success": False, "error": err}

    ok, doctor, err = validate_text_length(args.get("doctor"), 100, "医生名")
    if not ok:
        return {"success": False, "error": err}

    ok, diagnosis, err = validate_text_length(args.get("diagnosis"), 500, "诊断")
    if not ok:
        return {"success": False, "error": err}

    ok, advice, err = validate_text_length(args.get("advice"), 500, "医嘱")
    if not ok:
        return {"success": False, "error": err}

    try:
        medication = _txt("medication", 200)
    except ValueError as e:
        return {"success": False, "error": str(e)}

    height = args.get("height")
    if height is not None:
        ok, height, err = validate_height(height, "身高")
        if not ok:
            return {"success": False, "error": err}

    weight = args.get("weight")
    if weight is not None:
        ok, weight, err = validate_weight(weight, "体重")
        if not ok:
            return {"success": False, "error": err}

    head_circ = args.get("head_circumference")
    if head_circ is not None:
        ok, head_circ, err = validate_head_circumference(head_circ, "头围")
        if not ok:
            return {"success": False, "error": err}

    try:
        cur = db.execute(
            """INSERT INTO health_records
               (baby_id, record_date, record_type, title, hospital, doctor,
                height, weight, head_circumference, temperature, symptom, medication,
                diagnosis, advice, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (baby_id, record_date, record_type, title, hospital or "", doctor or "",
             height, weight, head_circ, temperature, symptom, medication,
             diagnosis or "", advice or "", note),
        )
        db.commit()
        bits = []
        if temperature is not None:
            bits.append(f"体温 {temperature}℃")
        if symptom:
            bits.append(symptom[:30])
        detail = f"，{'，'.join(bits)}" if bits else ""
        return {
            "success": True,
            "message": f"已添加健康档案（ID={cur.lastrowid}，{title}{detail}）",
            "id": cur.lastrowid,
            "title": title,
            "record_date": record_date,
            "record_type": record_type,
            "temperature": temperature,
        }
    except Exception as e:
        return {"success": False, "error": f"插入健康档案失败: {e}"}


def _notification_switch_state(record_type: str) -> Optional[bool]:
    """这条提醒对应的「通知开关」是否打开；判断不了就回 None（不猜、不吓人）。

    为什么需要它（2026-12-16 迭代 19）：小萌建完提醒会说「每天 08:00 提醒你」，
    可**响不响另有一个开关**——设置 → 通知 里的「用药提醒」默认是关的
    （blueprints.notifications 的 _DEFAULTS：medication_reminder_enabled=False，
    体检/健康提醒默认开）。开关关着时到点什么都不发生，家长只会以为提醒功能坏了，
    而小萌那句话正好让他确信「已经设好了、会响」。

    取不到 notifier（离线单测、调度器还没注入）时回 None：不确定就别说话，
    不要凭空承诺「会提醒你」。
    """
    try:
        from blueprints.notifications import _get_notifier, _DEFAULTS
    except Exception:
        return None
    notifier = _get_notifier()
    if notifier is None:
        return None
    key, _label = _NOTIFY_SWITCH_BY_REMINDER.get(record_type, (None, None))
    if not key:
        return None
    cfg = getattr(notifier, "config", None) or {}
    return bool(cfg.get(key, _DEFAULTS.get(key, False)))


def _reminder_master_on() -> Optional[bool]:
    """「设置 → 通知」的提醒总开关；取不到 notifier 时回 None。"""
    try:
        from blueprints.notifications import _get_notifier, _DEFAULTS
    except Exception:
        return None
    notifier = _get_notifier()
    if notifier is None:
        return None
    cfg = getattr(notifier, "config", None) or {}
    return bool(cfg.get("reminder_enabled", _DEFAULTS.get("reminder_enabled", True)))


def _notify_channel_configured() -> Optional[bool]:
    """「设置 → 通知」里至少配了一个推送渠道吗？取不到 notifier 时回 None。

    为什么加它（上线前收口）：提醒的投递**只走外部渠道**（微信/钉钉/飞书 webhook、
    Bark、PushPlus），应用内没有第二条路。新装用户一个渠道都没配，开关全开也
    一条都发不出去；而小萌以前只判开关，开关是开的就直接说「到点提醒你」——
    家长等到点什么都没发生，只会认为提醒功能是坏的。
    """
    try:
        from blueprints.notifications import _get_notifier
    except Exception:
        return None
    notifier = _get_notifier()
    if notifier is None:
        return None
    cfg = getattr(notifier, "config", None) or {}
    for key in ("wechat_webhook_url", "dingtalk_webhook_url", "feishu_webhook_url",
                "bark_url", "pushplus_token"):
        if str(cfg.get(key) or "").strip():
            return True
    return False


def _notification_hint(record_type: str) -> Tuple[Optional[bool], str]:
    """返回 (开关状态, 给家长的一句话)。不确定或确实会响时，那句话是空串。"""
    key, label = _NOTIFY_SWITCH_BY_REMINDER.get(record_type, (None, None))
    if not key:
        return None, ""
    state = _notification_switch_state(record_type)
    if state is None:
        return None, ""
    # 总开关关着时，即使这一类开关是开的也照样不推送，所以先判总开关
    if _reminder_master_on() is False:
        return state, ("提醒已经存下了，但「设置 → 通知」里的提醒总开关是关的：到点不会推送。"
                       "要真的提醒，先把总开关和「%s」都打开。" % label)
    # 开关开着也可能一条都发不出去：投递只走外部渠道，一个都没配等于没有喇叭
    if _notify_channel_configured() is False:
        return state, ("提醒已经存下了，但「设置 → 通知」里一个推送渠道都没配"
                       "（微信/钉钉/飞书/Bark/PushPlus 都没有）：到点不会弹到手机上，"
                       "只能在提醒页看到这条到点了。要真提醒，先配一个渠道。")
    if state is True:
        return True, ""
    return state, ("提醒已经存下了，不过「设置 → 通知 → %s」现在是关的：到点不会推送"
                   "（App 通知、微信/飞书/Bark 都不会响）。要真的提醒就把这个开关打开。"
                   % label)


def _run_create_reminder(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """新增一条提醒（用药提醒 / 健康提醒）。

    为什么非要单开这个工具：提醒是「以后该做的事」，它既不在 extract-auto 的十一类
    事件记录里（确认卡没有「提醒」这种卡），query/update/delete 又只覆盖已存在的行。
    「帮我设个每天八点吃维生素 D 的提醒」「提醒我下个月 5 号去体检」在小萌这里
    只能回「你去提醒页加」——这是提醒这条线最后一块缺口（迭代 11 能查、12 能改能删、
    本轮能建）。

    字段校验**复用 _UPDATE_FIELDS / _convert_update_value**，不另抄一套：
    新建和修改同一列必须同一口径（纯 HH:MM 落今天、到期日允许将来、布尔三种写法），
    否则会出现「刚建好的提醒反而改不动」这种自相矛盾的状态。
    """
    record_type = _normalize_record_type(args.get("record_type"))
    if record_type not in _REMINDER_TABLES:
        return {"success": False,
                "error": f"record_type 无效: {args.get('record_type')!r}，可选 {'/'.join(sorted(_REMINDER_TABLES))}"}
    table = _REMINDER_TABLES[record_type]
    spec = _UPDATE_FIELDS.get(record_type) or {}

    values: Dict[str, Any] = {}
    ignored: List[str] = []
    for key, raw in args.items():
        if key in ("record_type", "confirm"):
            continue
        if key not in spec:
            # 模型经常顺手传别的类型的字段（给健康提醒塞 dosage）。不静默吞掉，
            # 也不因此失败——照 update_record 的做法回报，让模型知道没生效。
            ignored.append(key)
            continue
        column, kind = spec[key]
        ok, val, err = _convert_update_value(kind, raw, key)
        if not ok:
            return {"success": False, "error": err}
        values[column] = val

    if record_type == "medication_reminder":
        if "medication_name" not in values:
            return {"success": False, "error": "用药提醒必须给药名（medication_name）"}
        # reminder_time 是 NOT NULL，而且没有它调度器到点不会响 —— 空提醒等于没设。
        # 前端只提交 next_dose_time 时 REST 侧也用后者补前者（blueprints/health.py），同口径。
        if "reminder_time" not in values:
            if values.get("next_dose_time"):
                values["reminder_time"] = values["next_dose_time"]
            else:
                return {"success": False,
                        "error": "用药提醒要一个提醒时间（几点吃），否则到点不会有提醒。"
                                 "请先问清家长每天几点吃，或给出具体时间。"}
        # 去重：同一个药、同一个「每天几点」已经有了就别再建一条。
        # 「每天八点吃维生素 D」家长说两遍很常见，建出两条会变成一天响两次。
        #
        # 比较的是时刻、不是整串日期时间（迭代 14 修）：reminder_time 落库是
        # 'YYYY-MM-DD HH:MM:SS'，日期部分只是「从哪天开始」。迭代 13 用整串等值比较，
        # 结果**只有当天重说才拦得住**——隔一天再说一遍日期就变了，照样建出两条；
        # 而库里还可能有 REST 侧写进来的 'HH:MM' 短形态，SQL 里比字符串也匹配不上。
        # 所以先按「同宝宝 + 同药名 + 启用中」取候选，再在 Python 里按 _clock_hhmm 比。
        new_clock = _clock_hhmm(values["reminder_time"])
        dup_id = None
        other_clocks = []
        if new_clock:
            candidates = db.execute(
                "SELECT id, reminder_time FROM medication_reminders WHERE baby_id = ? "
                "AND TRIM(medication_name) = ? AND COALESCE(is_active, 1) = 1",
                (baby_id, values["medication_name"]),
            ).fetchall()
            for c in candidates:
                c_clock = _clock_hhmm(c["reminder_time"])
                if c_clock == new_clock:
                    dup_id = c["id"]
                    break
                if c_clock:
                    other_clocks.append(c_clock)
        if dup_id is not None:
            return {"success": False,
                    "error": f"已有一条同样的用药提醒（ID={dup_id}，{values['medication_name']} "
                             f"每天 {new_clock}），本次没有重复添加。"
                             "要改时间或剂量用 update_record（record_type=medication_reminder）。",
                    "existing_id": dup_id, "duplicate": True,
                    "existing_clock": new_clock}
    else:
        # 健康提醒：title / reminder_type / due_date 都是 NOT NULL。
        # reminder_type 缺省给 custom —— 家长只说「提醒我 5 号去打疫苗」时，
        # 类型填错比留 custom 更糟（提醒页按类型分组显示）。
        if "title" not in values:
            return {"success": False, "error": "健康提醒要一个标题（title），例如「六个月体检」"}
        values.setdefault("reminder_type", "custom")
        if "due_date" not in values:
            return {"success": False,
                    "error": "健康提醒要一个到期日（due_date，YYYY-MM-DD），否则不知道哪天提醒。"
                             "相对说法（下个月 5 号、两周后）请先换算成具体日期。"}
        # 新建就是「还没做」，不让模型顺手传 is_completed=true 建出一条已完成待办
        # （完成日期派生在 update 里，建的时候没有完成可言）。
        if values.pop("is_completed", 0):
            ignored.append("is_completed")
        # 去重：同一个标题 + 同一个到期日，且原来那条还没完成，就别再建一条
        # （迭代 15 补）。用药提醒那边按「药名 + 每天几点」比，健康提醒没有时刻，
        # 只能按「标题 + 到期日」比；已经完成的那条不算重复——那通常正是
        # 「上次打完了，这次再建一条下个月的」。
        #
        # 只按标题+日期比会误拦（上线前收口）：同一天真可能有两件同名不同的事
        # （「六个月体检」抽血 + 拍片，家长分两条记，描述写明差在哪）。
        # 现在把 description 也纳入比较：新描述与旧描述**都非空且不同**时按两件事
        # 放行（附一句提示）；任一为空或相同仍按重复拦下，避免「说了两遍变成两条」。
        new_desc = str(values.get("description") or "").strip()
        exist_rows = db.execute(
            "SELECT id, COALESCE(description, '') AS description FROM health_reminders "
            "WHERE baby_id = ? AND TRIM(title) = ? AND due_date = ? "
            "AND COALESCE(is_completed, 0) = 0",
            (baby_id, values["title"], values["due_date"]),
        ).fetchall()
        exist = None
        for _r in exist_rows:
            _old_desc = str(_r["description"] or "").strip()
            if new_desc and _old_desc and new_desc != _old_desc:
                continue          # 描述明确不同 → 不是同一件事
            exist = _r
            break
        if exist:
            return {"success": False,
                    "error": f"已有一条同样的健康提醒（ID={exist['id']}，{values['title']}，"
                             f"{values['due_date']} 到期），本次没有重复添加。"
                             "要改日期或标题用 update_record（record_type=health_reminder）。",
                    "existing_id": exist["id"], "duplicate": True}

    columns = ["baby_id"] + list(values.keys())
    placeholders = ", ".join("?" for _ in columns)
    try:
        cur = db.execute(
            f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})",
            [baby_id] + list(values.values()),
        )
        db.commit()
    except Exception as e:
        return {"success": False, "error": f"新增提醒失败: {e}"}

    new_id = cur.lastrowid
    notes = []
    if ignored:
        notes.append(f"忽略了不属于该类型的字段：{'/'.join(sorted(set(ignored)))}。")
    if record_type == "medication_reminder":
        clock = _clock_hhmm(values["reminder_time"])
        msg = f"已添加用药提醒（ID={new_id}，{values['medication_name']}"
        if values.get("dosage"):
            msg += f"，{values['dosage']}"
        if values.get("frequency"):
            msg += f"，{values['frequency']}"
        # 复述用「每天 08:00」，不念整串 '2026-12-16 08:00:00'：后者听着像「只在今天」
        msg += f"，每天 {clock} 提醒）" if clock else f"，{values['reminder_time']} 提醒）"
        notes.append("这只是「该吃了」的提醒，不代表已经吃过；真吃了之后再记一条用药记录。")
        notes.append("提醒时间按「每天几点」理解，库里存的起始日期只是从哪天开始，复述时不用念日期。")
        # 同药、不同时刻、频次却写「每天一次」（上线前收口）：库里的频次只是文案，
        # 调度器按「每条提醒各自每天响一次」跑，所以两条 = 一天响两次。
        # 不拦（一天两次本身可能是对的），但必须把矛盾点摆给家长，别让他以为只响一次。
        freq_text = str(values.get("frequency") or "")
        once_a_day = bool(re.search(r"(每天|每日|1\s*次|一\s*次|qd)", freq_text))
        conflict_clocks = sorted(other_clocks) if (other_clocks and once_a_day) else []
        if conflict_clocks:
            notes.append(
                "注意：这个药已经有一条 %s 的提醒，这条又设在 %s，而频次写的是「%s」——"
                "两条各自每天响一次，实际会一天响两次。如果本来就该一天两次，"
                "把频次改成「每天两次」；如果只想留一条，用 update_record 改时间或 is_active=false 停用另一条。"
                % ("、".join(conflict_clocks), clock or values["reminder_time"], freq_text))
        next_dose = values.get("next_dose_time") or ""
        scope = {
            "reminder_time": values["reminder_time"],
            "reminder_clock": clock,
            "next_dose_time": next_dose,
            "next_dose_day_phrase": _reminder_day_phrase(next_dose) if next_dose else "",
        }
        if conflict_clocks:
            scope["same_drug_other_clocks"] = conflict_clocks
    else:
        msg = (f"已添加健康提醒（ID={new_id}，{values['title']}，"
               f"{_REMINDER_TYPE_TEXT.get(values.get('reminder_type') or 'custom', '自定义')}，"
               f"{values['due_date']} 到期）")
        scope = {
            "reminder_type": values.get("reminder_type") or "custom",
            "due_date": values["due_date"],
            "day_phrase": _reminder_day_phrase(values["due_date"]),
        }

    result = {
        "success": True,
        "message": msg,
        "id": new_id,
        "record_type": record_type,
        "source": table,
    }
    result.update(scope)
    # 建完就说清「会不会真的响」：开关关着时小萌不许说「已经设好、到点提醒你」
    enabled, hint = _notification_hint(record_type)
    if enabled is not None:
        result["notification_enabled"] = bool(enabled)
    if hint:
        result["notification_hint"] = hint
    if notes:
        result["note"] = " ".join(notes)
    return result


# ---------------------------------------------------------------------------
# 修改记录：字段白名单
#
# 结构：record_type -> { LLM 传的字段名: (数据库列名, 校验/转换方式) }
# 只有表里真实存在的列才在白名单里——模型多传的字段一律忽略并回报，
# 防止它凭空造出 "milk_powder_brand" 之类不存在的列导致 SQL 报错。
# ---------------------------------------------------------------------------

# 类型 → 物理表。查询、修改、删除三处共用这一份：此前 query 一张表、
# update 又手抄一张、delete 再抄一张，加类型时必然只改到一处，
# 表现就是「能查出来，但小萌说改不了/删不了」。
_RECORD_TABLES: Dict[str, str] = {
    "feeding": "feeding_records",
    "sleep": "sleep_records",
    "diaper": "diaper_records",
    "growth": "growth_records",
    "health": "health_records",
    "care": "care_events",
    "temperature": "temperature_records",
    "medication": "medication_records",
    "pumping": "pumping_records",
    # 出牙 / 里程碑 / 过敏测试：迭代 8 起能查，迭代 9 起能改能删
    "teething": "teething_records",
    "milestone": "milestones",
    "allergy": "allergy_tests",
    # 迭代 10：疫苗只改现行表 vaccine_details（vaccines 是早期表，写入端早已只进 details；
    # 两边历史数据由 vaccine_utils 合并读取，改数据不能落到不写的那张表上）。
    "vaccine": "vaccine_details",
    "solid_food": "solid_food_records",
    # 迭代 11：体检 / 囟门 / 已确认过敏史 / ASQ / 飞跃期——这五类在迭代 10 能查，
    # 但改、删还停在原十四类，「体检数据记错了」「过敏已经缓解了」只能去页面改。
    "checkup": "checkup_records",
    "fontanelle": "fontanelle_records",
    "allergy_history": "allergy_history",
    "asq": "asq_screenings",
    "leap": "leap_records",
}

# 提醒（迭代 12）：medication_reminders / health_reminders 只给「改/删」用，
# **故意不进 _RECORD_TABLES**。那张表同时是 query_records 的类型白名单，
# 混进来等于让「一天喂了几次」这类日常查询也接受 reminder，读的列、按时间排序的
# 口径全对不上；查询提醒有专用工具 query_reminders。
_REMINDER_TABLES: Dict[str, str] = {
    "medication_reminder": "medication_reminders",
    "health_reminder": "health_reminders",
}

# 改/删共用的表映射（日常记录 + 提醒）。_run_update_record / _run_delete_record
# 都走这一份，别再各抄一张。
_WRITE_TABLES: Dict[str, str] = {**_RECORD_TABLES, **_REMINDER_TABLES}

# 家长口语 → 表的类型名（迭代 22）。
# 工具 schema 里 record_type 是 enum，但模型经常把家长的原话直接塞进来（「尿布」「吃奶」），
# 或者带空格/大写。改前一律回「不支持的记录类型: 尿布」，不给可选清单——模型只能再猜一次，
# 猜错第二次就变成「没有记录」这种答非所问。这里先把口语归一到类型名，剩下的才真算不支持。
_RECORD_TYPE_ALIASES: Dict[str, str] = {
    "尿布": "diaper", "纸尿裤": "diaper", "尿不湿": "diaper", "换尿布": "diaper", "大小便": "diaper",
    "喂奶": "feeding", "吃奶": "feeding", "喝奶": "feeding", "奶量": "feeding",
    "母乳": "feeding", "配方奶": "feeding", "喂养": "feeding", "哺乳": "feeding",
    "睡眠": "sleep", "睡觉": "sleep", "小睡": "sleep", "哄睡": "sleep", "入睡": "sleep",
    "身高体重": "growth", "身高": "growth", "体重": "growth", "身长": "growth", "头围": "growth", "生长": "growth",
    "体温": "temperature", "温度": "temperature", "发烧": "temperature", "测温": "temperature",
    "吃药": "medication", "用药": "medication", "药物": "medication", "服药": "medication",
    "洗澡": "care", "抚触": "care", "户外": "care", "护理": "care", "早教打卡": "care",
    "疫苗": "vaccine", "接种": "vaccine", "打针": "vaccine", "预防针": "vaccine",
    "辅食": "solid_food", "辅食记录": "solid_food", "添加辅食": "solid_food",
    "体检": "checkup", "儿保": "checkup",
    "囟门": "fontanelle",
    "出牙": "teething", "长牙": "teething",
    "里程碑": "milestone", "大运动": "milestone", "发育里程碑": "milestone",
    "过敏测试": "allergy", "过敏原": "allergy",
    "过敏史": "allergy_history",
    "asq": "asq", "筛查": "asq", "发育筛查": "asq",
    "飞跃期": "leap", "睡眠倒退": "leap",
    "泵奶": "pumping", "吸奶": "pumping", "挤奶": "pumping",
    # 提醒（只有改/删/新建用得到，查询提醒走 query_reminders）
    "用药提醒": "medication_reminder", "吃药提醒": "medication_reminder",
    "健康提醒": "health_reminder", "体检提醒": "health_reminder", "疫苗提醒": "health_reminder",
}


def _normalize_record_type(value: Any) -> str:
    """record_type 归一：去空白、转小写、按 `_RECORD_TYPE_ALIASES` 翻译口语（迭代 22）。"""
    rt = str(value or "").strip().lower()
    rt = re.sub(r"\s+", "", rt)
    if not rt:
        return ""
    return _RECORD_TYPE_ALIASES.get(rt, rt)


def _record_type_error(raw: Any, supported: List[str]) -> Dict[str, Any]:
    """未知 record_type 的报错：给可选类型 + 明确「别传家长原话」，让模型一轮内能自我纠正。"""
    shown = str(raw or "").strip()
    if not shown:
        return {
            "success": False,
            "error": "缺少 record_type（必填）。可用类型：%s" % "/".join(supported),
            "supported_types": list(supported),
            "hint": "按要查的内容选一个类型名传进来，不要传家长的原话。",
        }
    return {
        "success": False,
        "error": "不支持的记录类型: %s。可用类型：%s" % (shown, "/".join(supported)),
        "supported_types": list(supported),
        "hint": "record_type 要传类型名（英文），不是家长原话；按 supported_types 里最接近的一个重试，不要反复猜。",
    }

_UPDATE_FIELDS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "feeding": {
        "start_time": ("start_time", "dt"),
        "end_time": ("end_time", "dt_optional"),
        "feeding_type": ("feeding_type", "feeding_type"),
        "amount": ("amount", "amount"),
        "side": ("side", "side"),
        "left_duration": ("left_duration", "min_to_sec"),
        "right_duration": ("right_duration", "min_to_sec"),
        "note": ("note", "note"),
    },
    "sleep": {
        "start_time": ("start_time", "dt"),
        "end_time": ("end_time", "dt_optional"),
        "duration_minutes": ("duration_minutes", "duration"),
        "quality": ("sleep_quality", "quality"),
        "is_nap": ("is_nap", "bool_int"),
        "note": ("note", "note"),
    },
    "diaper": {
        "time": ("change_time", "dt"),
        "diaper_type": ("diaper_type", "diaper_type"),
        "color": ("color", "color"),
        "skin_condition": ("skin_condition", "skin"),
        "brand": ("brand", "text100"),
        "note": ("note", "note"),
    },
    "growth": {
        "date": ("record_date", "date"),
        "weight_kg": ("weight", "weight"),
        "height_cm": ("height", "height"),
        "head_cm": ("head_circumference", "head"),
        "note": ("note", "note"),
    },
    # 日常照护 / 早教打卡：能查就能改（否则 AI 只能说「我改不了，你去照护页改」）
    "care": {
        "start_time": ("start_time", "dt"),
        "event_type": ("event_type", "care_type"),
        "duration_minutes": ("duration_minutes", "duration"),
        "amount": ("amount", "amount"),
        "unit": ("unit", "dose_unit"),
        "substance": ("substance", "substance"),
        "note": ("note", "note"),
    },
    "health": {
        "record_date": ("record_date", "date"),
        "health_type": ("record_type", "health_type"),
        "title": ("title", "title"),
        "hospital": ("hospital", "text200"),
        "doctor": ("doctor", "text100"),
        "temperature": ("temperature", "temperature"),
        "symptom": ("symptom", "text200"),
        "medication": ("medication", "text200"),
        "diagnosis": ("diagnosis", "text500"),
        "advice": ("advice", "text500"),
        "note": ("note", "note"),
    },
    # 体温页 / 用药页 / 吸奶页：原先只能查，迭代 9 起能改能删。
    # 这三类的「是否发烧」「下次用药时间」「总奶量」都是派生列，
    # 改完由 _run_update_record 统一重算（见下面的派生块）。
    "temperature": {
        "measure_time": ("measure_time", "dt"),
        "temperature": ("temperature", "temperature"),
        "measure_method": ("measure_method", "measure_method"),
        "note": ("note", "note"),
    },
    "medication": {
        "medication_name": ("medication_name", "name"),
        "dosage": ("dosage", "text100"),
        "dosage_unit": ("dosage_unit", "text20"),
        "measure_time": ("measure_time", "dt"),
        "next_dose_interval": ("next_dose_interval", "dose_interval"),
        "note": ("note", "note"),
    },
    "pumping": {
        "pump_time": ("pump_time", "dt"),
        "duration_minutes": ("duration_minutes", "duration"),
        "left_amount": ("left_amount", "amount"),
        "right_amount": ("right_amount", "amount"),
        "total_amount": ("total_amount", "amount"),
        "note": ("note", "note"),
    },
    # 出牙 / 里程碑 / 过敏测试：这类「记录错了要改一下」的场景最常见的是牙位选错
    # （51 点成 61）、里程碑分类选错、过敏结论填反。以前只能去页面改或删了重加。
    "teething": {
        "erupt_date": ("erupt_date", "date"),
        "tooth_code": ("tooth_code", "tooth_code"),
        "tooth_name": ("tooth_name", "text50"),
        "position": ("position", "teeth_position"),
        "side": ("side", "teeth_side"),
        "note": ("note", "note"),
    },
    # milestones 表没有 note 列（title/description/achieved_date/category/is_first/photo_path）
    "milestone": {
        "achieved_date": ("achieved_date", "date"),
        "title": ("title", "title"),
        "description": ("description", "text500"),
        "category": ("category", "milestone_category"),
        "is_first": ("is_first", "bool_int"),
    },
    "allergy": {
        "food_name": ("food_name", "name"),
        "test_date": ("test_date", "date"),
        "day_number": ("day_number", "allergy_day"),
        "has_reaction": ("has_reaction", "bool_int"),
        "reaction_detail": ("reaction_detail", "text500"),
        "status": ("status", "allergy_status"),
        "note": ("note", "note"),
    },
    # 疫苗：只列两张表 DDL 都有的列（manufacturer/batch_number/hospital 在早期迁移版
    # 可能不存在，reaction_severity 只有新库有），避免写到一个不存在的列上。
    "vaccine": {
        "vaccine_name": ("vaccine_name", "name"),
        "vaccine_type": ("vaccine_type", "vaccine_type"),
        "dose_number": ("dose_number", "dose_number"),
        "scheduled_date": ("scheduled_date", "date"),
        "actual_date": ("actual_date", "date"),
        "status": ("status", "vaccine_status"),
        "has_reaction": ("has_reaction", "bool_int"),
        "reaction_detail": ("reaction_detail", "text500"),
        "hospital": ("hospital", "text200"),
        "note": ("note", "note"),
    },
    "solid_food": {
        "food_name": ("food_name", "name"),
        "food_category": ("food_category", "food_category"),
        "first_try_date": ("first_try_date", "date"),
        "amount": ("amount", "text100"),
        "reaction": ("reaction", "food_reaction"),
        "reaction_detail": ("reaction_detail", "text500"),
        "is_favorite": ("is_favorite", "bool_int"),
        "note": ("note", "note"),
    },
    # 体检 / 囟门 / 过敏史 / ASQ / 飞跃期（迭代 11）：只列 DDL 里确实存在、
    # 且家长真会改错的列。age_months 是现算的派生展示值，不让模型手填改。
    "checkup": {
        "checkup_date": ("checkup_date", "date"),
        "height_cm": ("height", "height"),
        "weight_kg": ("weight", "weight"),
        "head_cm": ("head_circumference", "head"),
        "result": ("result", "checkup_result"),
        "doctor": ("doctor", "text100"),
        "hospital": ("hospital", "text200"),
        "advice": ("advice", "text500"),
        "next_checkup_date": ("next_checkup_date", "date_future_optional"),
        "note": ("note", "note"),
    },
    "fontanelle": {
        "check_date": ("check_date", "date"),
        "anterior_size": ("anterior_size", "cm_size"),
        "anterior_status": ("anterior_status", "fontanelle_status"),
        "posterior_status": ("posterior_status", "fontanelle_status"),
        "note": ("note", "note"),
    },
    # allergy_history 与 allergy_tests 是两张不同的表：前者是「已经确认的过敏史」，
    # allergen_name / allergen_type 都是 NOT NULL，所以这两个字段用 name 口径（不许改空）。
    "allergy_history": {
        "allergen_type": ("allergen_type", "allergen_type"),
        "allergen_name": ("allergen_name", "name"),
        "reaction_detail": ("reaction_detail", "text500"),
        "severity_level": ("severity_level", "allergy_severity"),
        "first_occurrence_date": ("first_occurrence_date", "date_optional"),
        "last_occurrence_date": ("last_occurrence_date", "date_optional"),
        "diagnosis_method": ("diagnosis_method", "text200"),
        "diagnosed_by": ("diagnosed_by", "text100"),
        "management": ("management", "text500"),
        "status": ("status", "allergy_history_status"),
        "note": ("note", "note"),
    },
    # ASQ：五个能区分数是家长抄量表时最容易抄错的；total_score 是派生列，
    # 只改某个能区而不重算总数，会让「总分」与五能区对不上（见 _run_update_record）。
    # 这里**故意不放 result**：写入端固定存 score_only（不做临床判读），
    # 让模型改 result 等于让它替家长下「正常/建议转诊」的结论，超出记录工具边界。
    "asq": {
        "screening_date": ("screening_date", "date"),
        "age_months": ("age_months", "asq_months"),
        "communication_score": ("communication_score", "asq_score"),
        "gross_motor_score": ("gross_motor_score", "asq_score"),
        "fine_motor_score": ("fine_motor_score", "asq_score"),
        "problem_solving_score": ("problem_solving_score", "asq_score"),
        "personal_social_score": ("personal_social_score", "asq_score"),
        "total_score": ("total_score", "asq_total"),
        "note": ("note", "note"),
    },
    # leap_records 没有 note 以外的可空列；leap_number 是 1-10 的序数
    "leap": {
        "leap_number": ("leap_number", "leap_number"),
        "start_date": ("start_date", "date"),
        "end_date": ("end_date", "date_optional"),
        "is_completed": ("is_completed", "bool_int"),
        "note": ("note", "note"),
    },
    # ---- 提醒（迭代 12）----
    # 为什么单列两张：提醒是「该做了」的待办，不是已经发生的事，改它的口径和改记录不同
    # （见 _run_update_record 里 completed_date 的派生）。以前只会说「提醒改不了，
    # 你去提醒页改」，而「明天那针改成后天」「这个体检提醒我去了」是最常见的请求。
    # reminder_time 是 NOT NULL，所以用 dt（不许清空）；next_dose_time 是独立输入、
    # 允许清空（与 blueprints.health 的 PUT /medication-reminders 同口径）。
    "medication_reminder": {
        "medication_name": ("medication_name", "name"),
        "dosage": ("dosage", "text100"),
        "frequency": ("frequency", "text100"),
        "reminder_time": ("reminder_time", "reminder_time"),
        "next_dose_time": ("next_dose_time", "dt_future_allow_empty"),
        "is_active": ("is_active", "bool_int"),
        "note": ("note", "note"),
    },
    # due_date / title / reminder_type 都是 NOT NULL，改空一律拦下（与
    # blueprints.health_records 的 PUT /api/health/reminders/detail 同口径）。
    "health_reminder": {
        "title": ("title", "title"),
        "description": ("description", "text500"),
        "due_date": ("due_date", "date_future_ok"),
        "reminder_type": ("reminder_type", "reminder_type"),
        "is_completed": ("is_completed", "bool_int"),
        "note": ("note", "note"),
    },
}

_UNSET = object()


def _convert_update_value(kind: str, value: Any, field_name: str) -> Tuple[bool, Any, Optional[str]]:
    """把模型给的值转成可以直接绑定进 SQL 的值。返回 (ok, 值, 错误)。"""
    if kind == "dt":
        return _parse_datetime(value, field_name)
    if kind == "dt_optional":
        return _parse_datetime(value, field_name, default_now=False)
    if kind == "date":
        ok, v, err = _parse_date(value, field_name)
        if not ok:
            return False, None, err
        if v is None:
            return False, None, f"{field_name} 不能清空"
        return True, v, None
    if kind == "min_to_sec":
        return _minutes_to_seconds(value, field_name)
    if kind == "duration":
        return validate_duration(value, field_name)
    if kind == "amount":
        return validate_amount(value, field_name)
    if kind == "weight":
        return validate_weight(value, field_name)
    if kind == "height":
        return validate_height(value, field_name)
    if kind == "head":
        return validate_head_circumference(value, field_name)
    if kind == "feeding_type":
        return validate_enum(value, VALID_FEEDING_TYPES, field_name)
    if kind == "diaper_type":
        return validate_enum(value, VALID_DIAPER_TYPES, field_name)
    if kind == "care_type":
        return validate_enum(value, VALID_CARE_EVENT_TYPES, field_name)
    if kind == "dose_unit":
        return validate_enum(value, VALID_DOSE_UNITS, field_name)
    if kind == "substance":
        # 补剂种类白名单含大写缩写（AD/D3/DHA），不能用 validate_enum 的 lower，
        # 否则 D3 会被判无效（与 care_events 写入端同一口径）。
        s = str(value or "").strip()
        if not s:
            return True, "", None
        if s not in VALID_SUPPLEMENT_SUBSTANCES:
            return False, None, f"{field_name}无效，可选 {'/'.join(sorted(VALID_SUPPLEMENT_SUBSTANCES))}"
        return True, s, None
    if kind == "side":
        return _validate_choice(value, VALID_FEEDING_SIDES, field_name)
    if kind == "color":
        return _validate_choice(value, VALID_DIAPER_COLORS, field_name)
    if kind == "skin":
        return _validate_choice(value, VALID_SKIN_CONDITIONS, field_name)
    if kind == "health_type":
        v = str(value or "").strip().lower()
        if v not in HEALTH_TYPE_NAMES:
            return False, None, f"{field_name}无效：{value!r}"
        return True, v, None
    if kind == "quality":
        v = str(value or "").strip().lower()
        if v not in ("good", "normal", "poor"):
            return False, None, f"{field_name}无效：{value!r}，应为 good/normal/poor"
        return True, v, None
    if kind == "bool_int":
        # 同 REST 写入端 as_flag：'false'/'0'/容器不是 False，是「值不合法」
        return as_flag(value, field_name)
    if kind == "measure_method":
        return validate_enum(value, {"armpit", "ear", "oral", "rectal"}, field_name)
    if kind == "dose_interval":
        # 与 blueprints.health.MAX_DOSE_INTERVAL_HOURS（720h＝30 天）同口径；
        # 延迟 import 是为了不把 Flask blueprint 拖进工具模块的导入链。
        try:
            hours = int(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为整数小时"
        if hours < 0:
            return False, None, f"{field_name}不能为负数"
        if hours > 720:
            return False, None, f"{field_name}不能超过 720 小时（30 天）"
        return True, hours, None
    # ---- 出牙 / 里程碑 / 过敏测试（本轮新增三类可改）----
    if kind == "tooth_code":
        # 牙位编码的真值源是 blueprints.development.VALID_TOOTH_CODES（出牙页写入端
        # 也在用它校验）；延迟 import 沿用 dose_interval 的做法，不把 Flask blueprint
        # 拖进工具模块的导入链。
        from blueprints.development import VALID_TOOTH_CODES

        s = str(value or "").strip()
        if not s:
            return True, "", None      # 允许清掉一个填错的编码
        if s not in VALID_TOOTH_CODES:
            return False, None, (f"{field_name}无效：{value!r}，应为 FDI 乳牙编码"
                                 "（51~55 / 61~65 / 71~75 / 81~85）")
        return True, s, None
    if kind == "date_optional":
        # 可清空的日期列（过敏首次/最近发生日、飞跃结束日）：
        # 清空落空串而不是 NULL —— 这几列在 DDL 里两种默认都有，统一按 TEXT 空串处理，
        # 列表页和后续「有没有填」的判断都按空串来，不会一半 NULL 一半 ''。
        ok_d, v_d, err_d = _parse_date(value, field_name)
        if not ok_d:
            return False, None, err_d
        if v_d is None:
            return True, "", None
        return True, v_d, None
    if kind in ("date_future_ok", "date_future_optional"):
        # 「以后才会发生」的日期：健康提醒的到期日、下次体检日。
        # 不能走 _parse_date —— 它把未来日期一律判成「记录的是已发生的事」直接拦掉，
        # 于是「体检提醒改到后天」「下次体检约在明年 3 月」这两句根本改不动
        # （迭代 11 的 next_checkup_date 就踩了这条）。
        # optional 版允许清空落空串，必填版传空要报错。
        if value in (None, ""):
            if kind == "date_future_optional":
                return True, "", None
            return False, None, f"{field_name}不能为空"
        raw = str(value).strip()
        text = _RELATIVE_DAY_WORDS.get(raw, raw)
        if isinstance(text, int):
            target = datetime.date.today() + datetime.timedelta(days=text)
        else:
            t = (raw.replace("/", "-").replace(".", "-")
                 .replace("年", "-").replace("月", "-").replace("日", "").strip()[:10])
            try:
                target = datetime.datetime.strptime(t, "%Y-%m-%d").date()
            except ValueError:
                return False, None, (f"{field_name} 格式无法识别：{raw!r}。"
                                     "请用 YYYY-MM-DD（如 2026-12-20）")
        # 十年上限只为拦「2025 写成 2052」这种手误，不放宽到任意远
        if target < datetime.date(2000, 1, 1) or target > datetime.date.today() + datetime.timedelta(days=3650):
            return False, None, f"{field_name}超出合理范围（{target}），请确认"
        return True, target.strftime("%Y-%m-%d"), None
    if kind == "reminder_time":
        # 用药提醒的提醒时间。家长/模型常只给时刻（「改到 9 点」→ 09:15 或 "9:15"），
        # 而 _parse_datetime 只认带日期的整串，纯 "09:15" 会被判格式错误。
        # 只有时刻时落到今天；其余走标准解析（允许将来：「明天 8 点提醒我」是正常说法）。空值要拦：reminder_time 是 NOT NULL，
        # 清空后提醒页那一行就没有「几点吃」了。
        raw_t = str(value or "").strip()
        if re.fullmatch(r"\d{1,2}:\d{2}", raw_t):
            try:
                t_part = datetime.datetime.strptime(raw_t, "%H:%M").time()
            except ValueError:
                return False, None, f"{field_name}时间不合法：{raw_t!r}"
            return True, datetime.datetime.combine(datetime.date.today(), t_part).strftime("%Y-%m-%d %H:%M:%S"), None
        ok_rt, v_rt, err_rt = _parse_datetime(value, field_name, default_now=False, allow_future=True)
        if not ok_rt:
            return False, None, err_rt
        if v_rt is None:
            return False, None, f"{field_name}不能为空（提醒时间必须填）"
        return True, v_rt, None
    if kind == "dt_future_allow_empty":
        # next_dose_time（下次该吃药的时间）本来就该是将来。迭代 12 给它用的是
        # dt_allow_empty —— 那是「已发生的事」的口径，会把「下次吃药改到明天 8 点」
        # 判成「未来时间，记录的是已发生的事」直接拦掉；迭代 13 写 create_reminder
        # 门禁时踩到（带 next_dose_time 的提醒一条都建不出来），一并修掉。
        # 可清空（DTL 默认 ''）+ 允许将来，只拦十年外的手误。
        ok_df, v_df, err_df = _parse_datetime(value, field_name, default_now=False, allow_future=True)
        if not ok_df:
            return False, None, err_df
        return True, ("" if v_df is None else v_df), None
    if kind == "dt_allow_empty":
        # 可清空的时间列。清空落空串而不是 NULL：next_dose_time 的 DDL 默认就是 ''，
        # 一半 NULL 一半 '' 会让「有没有设下次用药时间」的判断分叉
        # （与上面 date_optional 同一个理由）。
        ok_de, v_de, err_de = _parse_datetime(value, field_name, default_now=False)
        if not ok_de:
            return False, None, err_de
        return True, ("" if v_de is None else v_de), None
    if kind in ("teeth_position", "teeth_side", "milestone_category", "allergy_status",
                "vaccine_type", "vaccine_status", "food_category", "food_reaction",
                "checkup_result", "fontanelle_status", "allergen_type", "allergy_severity",
                "allergy_history_status"):
        valid = {
            "teeth_position": {"upper", "lower"},
            "teeth_side": {"left", "right", "center"},
            "milestone_category": {"motor", "language", "social", "cognitive", "other"},
            "allergy_status": {"testing", "passed", "failed"},
            "vaccine_type": {"free", "paid"},
            "vaccine_status": {"pending", "completed", "skipped", "delayed"},
            "food_category": {"vegetable", "fruit", "meat", "grain", "dairy", "other"},
            "food_reaction": {"none", "mild", "severe"},
            "checkup_result": {"normal", "abnormal", "borderline"},
            "fontanelle_status": {"open", "closing", "closed"},
            "allergen_type": {"food", "drug", "environmental", "other"},
            "allergy_severity": {"mild", "moderate", "severe", "anaphylaxis"},
            "allergy_history_status": {"active", "resolved", "monitoring"},
        }[kind]
        ok_c, v, err_c = _validate_choice(value, valid, field_name)
        if not ok_c:
            return False, None, err_c
        # 这几列都是 TEXT DEFAULT ''，清空要落空串而不是 NULL（列表/筛选按空串判）
        return True, (v or ""), None
    if kind == "reminder_type":
        # 提醒类型（checkup/vaccine/medication/custom，与 _REMINDER_TYPE_TEXT、
        # blueprints.health_records._E_REMINDER_TYPES 同源）。单独一支而不是塞进上面
        # 那个 choice 组：那组允许清空落空串，而 reminder_type 是 NOT NULL，
        # 清空后提醒页会把它显示成一串原始英文分类。
        s = str(value or "").strip().lower()
        if s not in _REMINDER_TYPE_TEXT:
            return False, None, (
                f"{field_name}无效：{value!r}，可选 "
                + "/".join(f"{k}（{v}）" for k, v in _REMINDER_TYPE_TEXT.items()))
        return True, s, None
    # ---- 体检 / 囟门 / ASQ / 飞跃期（迭代 11 新增五类可改）----
    if kind in ("asq_score", "asq_total", "asq_months", "leap_number"):
        # 口径直接取 blueprints.development 的常量（能区上限 60、总分上限 60×5、
        # 月龄 1~66），不自己另写一套数字，否则写入端收紧后这里会放行越界值。
        from blueprints.development import (
            ASQ_MAX_AREA_SCORE, ASQ_MAX_TOTAL, ASQ_MIN_MONTHS, ASQ_MAX_MONTHS,
        )

        lo, hi = {
            # 能区单项 0~60，总分 0~300：两者共用 0~60 会把「补录总分」直接判死
            "asq_score": (0, ASQ_MAX_AREA_SCORE),
            "asq_total": (0, ASQ_MAX_TOTAL),
            "asq_months": (ASQ_MIN_MONTHS, ASQ_MAX_MONTHS),
            "leap_number": (1, 10),
        }[kind]
        try:
            n = int(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为整数"
        if n < lo or n > hi:
            return False, None, f"{field_name}需在 {lo}-{hi} 之间"
        return True, n, None
    if kind == "cm_size":
        # 前囟大小（cm）：新生儿约 1.5~2.0，闭前不会超过 6；给个宽口径拦明显手误
        try:
            v = float(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为数字（厘米）"
        if v < 0 or v > 10:
            return False, None, f"{field_name}需在 0-10 厘米之间"
        return True, v, None
    if kind == "dose_number":
        # 疫苗「第几针」，与前端下拉的 1~9 同口径
        try:
            n = int(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为整数（第几针）"
        if n < 1 or n > 20:
            return False, None, f"{field_name}需在 1-20 之间"
        return True, n, None
    if kind == "allergy_day":
        # 与 blueprints.health._clean_allergy_payload 同口径：1~3 天连续测试
        try:
            day_f = float(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为整数（第几天）"
        if day_f != int(day_f):
            return False, None, f"{field_name}必须为整数（第几天）"
        day = int(day_f)
        if day < 1 or day > 3:
            return False, None, f"{field_name}需在 1-3 之间"
        return True, day, None
    if kind == "name":
        # 药品名这类「填了就不能空」的短文本
        ok_n, s, err_n = as_text(value, field_name, max_length=NAME_MAX_LENGTH)
        if not ok_n:
            return False, None, err_n
        s = (s or "").strip()
        if not s:
            return False, None, f"{field_name}不能为空"
        return True, s, None
    if kind == "temperature":
        try:
            t = float(value)
        except (TypeError, ValueError):
            return False, None, f"{field_name}必须为数字（摄氏度）"
        if not 30 < t <= 45:
            return False, None, f"{field_name}应在 30-45 ℃ 之间"
        return True, t, None
    if kind == "title":
        ok_t, s, err_t = as_text(value, field_name, max_length=200)
        if not ok_t:
            return False, None, err_t
        s = s.strip()[:200]
        if not s:
            return False, None, f"{field_name}不能为空"
        return True, s, None
    if kind == "note":
        return validate_text_length(value, NOTE_MAX_LENGTH, field_name)
    if kind.startswith("text"):
        return validate_text_length(value, int(kind[4:]), field_name)
    return True, value, None


def _run_update_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """按 record_id 修改一条记录，只改传入的字段。

    以前只有 create + delete，改一个数字要先删再建：会换 id、丢掉其它字段，
    还容易被误当成两次操作。这里补上"就地修改"。
    """
    record_type = args.get("record_type")
    if isinstance(record_type, dict):
        record_type = record_type.get("type")
    record_type = _normalize_record_type(record_type)

    field_map = _UPDATE_FIELDS.get(record_type)
    if not field_map:
        return {"success": False, "error": f"不支持修改的类型 {record_type!r}，可选 {'/'.join(_UPDATE_FIELDS)}"}

    record_id = args.get("record_id")
    try:
        record_id = int(record_id)
    except (TypeError, ValueError):
        return {"success": False, "error": "record_id 必须为整数（先用 query_records 查到 ID）"}

    fields = args.get("fields")
    if not isinstance(fields, dict):
        return {"success": False, "error": "fields 必须是对象，例如 {\"amount\": 180}"}
    # 允许模型图省事把字段平铺在顶层
    if not fields:
        fields = {k: v for k, v in args.items()
                  if k in field_map and k not in ("record_type", "record_id", "fields")}
    if not fields:
        return {"success": False, "error": "没有要修改的字段（fields 为空）"}

    table = _WRITE_TABLES[record_type]

    row = db.execute(f"SELECT * FROM {table} WHERE id = ? AND baby_id = ?", (record_id, baby_id)).fetchone()
    if not row:
        return {"success": False, "error": f"找不到 id={record_id} 的 {record_type} 记录（可能不属于当前宝宝）"}
    before = dict(row)

    sets: List[str] = []
    values: List[Any] = []
    changed: Dict[str, Any] = {}
    skipped: List[str] = []

    def _set_col(column: str, val: Any) -> None:
        """写一列：已经排进 SET 就替换值，不重复添加（SQLite 会报 duplicate column）。"""
        stmt = f"{column} = ?"
        if stmt in sets:
            values[sets.index(stmt)] = val
        else:
            sets.append(stmt)
            values.append(val)
        changed[column] = val

    for key, raw in fields.items():
        mapping = field_map.get(key)
        if not mapping:
            # 不认识就跳过并回报，而不是硬塞进 SQL
            skipped.append(key)
            continue
        column, kind = mapping
        ok, val, err = _convert_update_value(kind, raw, key)
        if not ok:
            return {"success": False, "error": err}
        if val is _UNSET:
            continue
        sets.append(f"{column} = ?")
        values.append(val)
        changed[column] = val

    if not sets:
        return {"success": False, "error": f"没有可修改的字段。不认识的字段：{skipped or '无'}"}

    # 照护记录：改了 event_type，时长/剂量/单位/补剂种类必须按新类型整体重算。
    # 只写「传了的字段」会把旧值留在库里 —— water→bath 后 amount=150/unit=ml
    # 还挂着，列表显示「洗澡 · 150ml」；supplement→massage 后 substance=AD 还在，
    # 显示「抚触 · AD」。校验口径直接复用 care_events 的纯函数，不另抄一套。
    if record_type == "care" and "event_type" in changed:
        from blueprints.care_events import validate_care_fields

        merged = dict(before)
        merged.update(changed)
        norm, err = validate_care_fields(merged, require_type=True)
        if err:
            return {"success": False, "error": err}
        for col in ("duration_minutes", "amount", "unit", "substance"):
            target = norm.get(col, before.get(col))
            if f"{col} = ?" in sets:
                i = sets.index(f"{col} = ?")      # 同一列不能出现两次
                sets.pop(i)
                values.pop(i)
            sets.append(f"{col} = ?")
            values.append(target)
            changed[col] = target

    # 生长记录：改了身高或体重后 BMI 必须跟着重算，否则趋势图会出现旧 BMI
    if record_type == "growth":
        w = changed.get("weight", before.get("weight"))
        h = changed.get("height", before.get("height"))
        sets.append("bmi = ?")
        values.append(_calc_bmi(w, h))

    # 睡眠记录：时长是起止时间的派生值。旧版 AI 改睡眠记录时什么都不校验：
    #   · 把醒来时间改到早于入睡时间 → 库里出现「18:50→18:45，时长 -5 分钟」或旧时长残留；
    #   · 改了起止时间却不重算 → 列表显示「23:00→07:00 · 1 小时」自相矛盾；
    #   · 把结束时间清空（改回「进行中」）→ 旧时长还留着，进行中的睡眠继续往统计里加。
    # 口径与 blueprints/sleep.py 的 _clean_sleep_payload 完全一致：结束必须晚于开始、
    # 单次 ≤ 24 小时、跨夜由结束日期写次日表达；起止齐全时时长一律以起止为准。
    if record_type == "sleep":
        times_touched = ("start_time" in changed) or ("end_time" in changed)
        start_t = changed.get("start_time", before.get("start_time"))
        end_t = changed.get("end_time", before.get("end_time"))
        if times_touched and end_t:
            computed = _sleep_minutes(start_t, end_t) if start_t else None
            if computed is None:
                return {"success": False,
                        "error": f"醒来时间（{end_t}）早于入睡时间（{start_t}），请检查；若跨夜，请把醒来日期写为次日"}
            if computed <= 0:
                return {"success": False,
                        "error": f"醒来时间（{end_t}）与入睡时间（{start_t}）相同，睡眠时长不能为 0 分钟，请检查；若跨夜，请把醒来日期写为次日"}
            if computed > 24 * 60:
                return {"success": False,
                        "error": f"单次睡眠时长不能超过 24 小时（按起止算是 {computed // 60} 小时 {computed % 60} 分钟），请检查入睡 / 醒来时间"}
            _set_col("duration_minutes", computed)
        else:
            # 结束时间为空（进行中）。清空结束时间却没显式给时长 → 旧的时长不能留着，
            # 否则「没有结束时间、却还记着 8 小时」让进行中的睡眠继续计入统计。
            if end_t is None and "duration_minutes" not in changed \
                    and before.get("duration_minutes") is not None:
                _set_col("duration_minutes", None)
                changed["duration_minutes"] = None
            if end_t is None and "duration_minutes" in changed and changed["duration_minutes"] is not None \
                    and int(changed["duration_minutes"]) <= 0:
                # 没有结束时间的记录（进行中）或只改时长：0 分钟不是有效睡眠时长
                return {"success": False,
                        "error": "睡眠时长必须大于 0 分钟；若宝宝还在睡，请不要填 duration_minutes（或同时清空 end_time）"}

    # 体温记录：是否发烧是派生列（阈值按测量部位区分，与 blueprints.health 的
    # 新增/编辑接口共用一份 FEVER_THRESHOLDS）。不重算的话，把 38.2 改成 36.9
    # 之后列表还标红「发烧」，家长会照着旧结论继续喂退热药。
    if record_type == "temperature":
        from blueprints.health import FEVER_THRESHOLDS

        method = (changed.get("measure_method") or before.get("measure_method") or "ear")
        threshold = FEVER_THRESHOLDS.get(method, FEVER_THRESHOLDS["ear"])
        try:
            is_fever = 1 if float(changed.get("temperature", before.get("temperature"))) >= threshold else 0
        except (TypeError, ValueError):
            return {"success": False, "error": "体温值不合法，无法判断是否发热"}
        _set_col("is_fever", is_fever)

    # 用药记录：下次用药时间 = 用药时间 + 间隔。改任一项都要跟着重算，
    # 否则提醒页会按旧时间催家长「该吃药了」。
    if record_type == "medication" and ("measure_time" in changed or "next_dose_interval" in changed):
        try:
            interval = int(changed.get("next_dose_interval", before.get("next_dose_interval")) or 0)
        except (TypeError, ValueError):
            return {"success": False, "error": "用药间隔必须为整数小时"}
        next_dose_time = ""
        if interval > 0:
            raw = changed.get("measure_time") or before.get("measure_time")
            try:
                base = datetime.datetime.strptime(str(raw), "%Y-%m-%d %H:%M:%S")
                next_dose_time = (base + datetime.timedelta(hours=interval)).strftime("%Y-%m-%d %H:%M:%S")
            except (TypeError, ValueError, OverflowError):
                return {"success": False, "error": "用药时间与间隔超出可计算范围"}
        _set_col("next_dose_time", next_dose_time)

    # 吸奶记录：只改了左/右侧奶量时总量跟着变（与 feeding.py 的 PUT 同口径：
    # 显式传了 total_amount 就以传的为准，不覆盖家长的原始数值）。
    if record_type == "pumping" and "total_amount" not in changed and (
            "left_amount" in changed or "right_amount" in changed):
        left = changed.get("left_amount", before.get("left_amount")) or 0
        right = changed.get("right_amount", before.get("right_amount")) or 0
        try:
            _set_col("total_amount", round(float(left) + float(right), 1))
        except (TypeError, ValueError):
            return {"success": False, "error": "奶量值不合法，无法计算总量"}

    # 出牙记录：改了牙位编码而没说名字时，tooth_name 必须跟着改。
    # 库里 tooth_name 是裸名（「中切牙」），出牙页是从 code 反查的；只改 code 不改名字
    # 会留下「中切牙（61）」其实是右上中切牙这种自相矛盾的记录，小萌照着念就答错了。
    if record_type == "teething" and "tooth_code" in changed and "tooth_name" not in changed:
        new_code = str(changed.get("tooth_code") or "")
        if new_code and new_code in _FDI_TOOTH_NAME:
            _set_col("tooth_name", _FDI_TOOTH_NAME[new_code])
        elif not new_code:
            # 清掉错误编码时名字也别留旧的「中切牙（…）」，保持空，避免假装知道牙位
            _set_col("tooth_name", "")

    # ASQ：五能区是原始分，total_score 在写入端就是 sum(scores)。只改某一能区而
    # 不重算，详情页会出现「五个能区加起来 210、总分还写 225」的自相矛盾。
    # 显式传了 total_score 时以家长传的为准（补录纸质量表时可能只记了总分）。
    if record_type == "asq" and "total_score" not in changed and any(
            col in changed for col in _ASQ_AREA_COLUMNS):
        total = 0
        for col in _ASQ_AREA_COLUMNS:
            try:
                total += int(changed.get(col, before.get(col)) or 0)
            except (TypeError, ValueError):
                return {"success": False, "error": "ASQ 能区分数不合法，无法重算总分"}
        _set_col("total_score", total)

    # 健康提醒：is_completed 是「去做了/处理掉了」的开关，completed_date 必须跟着变
    # （与 blueprints.health_records 的 PUT /api/health/reminders/detail 同口径：
    # 勾上记今天、撤回清空）。只写开关不写日期的话，导出和时间线里还挂着旧日期，
    # 撤回「已完成」之后仍被当成做过了 —— 那条注释里踩过的坑，工具侧不能重踩。
    if record_type == "health_reminder" and "is_completed" in changed:
        _set_col("completed_date",
                 datetime.date.today().strftime("%Y-%m-%d") if changed["is_completed"] else None)

    values.extend([record_id, baby_id])
    try:
        db.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE id = ? AND baby_id = ?", values)
        db.commit()
    except Exception as e:
        return {"success": False, "error": f"修改失败: {e}"}

    after = dict(db.execute(f"SELECT * FROM {table} WHERE id = ?", (record_id,)).fetchone())
    diff = {k: {"旧": before.get(k), "新": after.get(k)}
            for k in after if k in before and before.get(k) != after.get(k)}
    msg = f"已修改 {record_type} 记录 ID={record_id}"
    if skipped:
        msg += f"（忽略了未知字段：{'、'.join(skipped)}）"
    return {
        "success": True,
        "message": msg,
        "id": record_id,
        "record_type": record_type,
        "changed": diff,
    }


def _run_delete_record(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    rec_type_raw = args.get("record_type", {})
    if isinstance(rec_type_raw, dict):
        record_type = _normalize_record_type(rec_type_raw.get("type"))
    elif isinstance(rec_type_raw, (str, int, float)):
        record_type = _normalize_record_type(rec_type_raw)
    else:
        return {"success": False, "error": "record_type 格式不合法"}

    record_id = args.get("record_id")
    if record_id is None:
        return {"success": False, "error": "record_id 不能为空"}
    try:
        record_id = int(record_id)
    except (TypeError, ValueError):
        return {"success": False, "error": "record_id 必须为整数"}

    # bool("false")/bool(["x"]) 恒 True ⇒ 模型哪怕把 confirm 写成 "false"
    # 也会真删。删除只认真布尔/0/1，其它一律拒掉并不执行。
    ok_f, confirm, ferr = as_flag(args.get("confirm"), "confirm")
    if not ok_f:
        return {"success": False, "error": ferr or "confirm 需为布尔值"}
    if not confirm:
        return {"success": False, "error": "删除操作需显式传 confirm=True 确认，本次未执行。"}

    table_map = _WRITE_TABLES
    if record_type not in table_map:
        return {"success": False, "error": f"不支持的类型 {record_type}，可选 {'/'.join(table_map)}"}
    table = table_map[record_type]

    try:
        exist = db.execute(f"SELECT id FROM {table} WHERE id = ? AND baby_id = ?", (record_id, baby_id)).fetchone()
        if not exist:
            return {"success": False, "error": f"找不到 id={record_id} 的 {record_type} 记录（所属宝宝不匹配或记录不存在）"}
        db.execute(f"DELETE FROM {table} WHERE id = ? AND baby_id = ?", (record_id, baby_id))
        db.commit()
        return {"success": True, "message": f"已删除 {record_type} 记录 ID={record_id}", "id": record_id, "type": record_type}
    except Exception as e:
        return {"success": False, "error": f"删除失败: {e}"}


def _run_analyze_baby_data(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    days = _safe_days(args.get("days"), default=7)
    baby = _get_baby(db, baby_id)
    if not baby:
        return {"success": False, "error": f"找不到 id={baby_id} 的宝宝"}
    birthday = (baby.get("birthday") or "")[:10]
    # 生日缺失/解析不了时给 None，不是 0：0 月龄会被模型当成「刚出生」，
    # 拿新生儿标准去评价一个 3 个月大的宝宝（上线前收口，与 query_baby_info 同口径）。
    age_months = _age_months(baby.get("birthday", "")) if birthday else None
    sex = _normalize_sex(baby.get("gender"))
    since, win_start, win_end = _window_bounds(days)

    # 喂养（注意：row_factory 为 sqlite3.Row，Row 没有 .get()，必须先转 dict）
    feeding_rows = db.execute(
        "SELECT * FROM feeding_records WHERE baby_id = ? AND start_time >= ? ORDER BY start_time DESC",
        (baby_id, since),
    ).fetchall()
    feeding_list = [dict(r) for r in feeding_rows]
    feeding_count = len(feeding_list)
    # 🔴 feeding_total_ml 会在 AI 上下文里当「奶量 ml」用；solid 的 amount 是克，必须排除
    # 且只收「真记了毫升数」的条目（迭代 25）：亲喂/没填 amount 的行 amount 是 NULL，
    # 以前被当成 0 混进 total，模型就会把「只算瓶喂的 370ml」说成「这周一共喝了 370ml」，
    # 3 次亲喂一声不响地不算数。现在同时报「几条有量、几条没量」，让模型别把它当总量。
    feeding_total_ml = 0.0
    feeds_with_amount = 0
    milk_feeds = 0
    for r in feeding_list:
        if (r.get("feeding_type") or "") not in MILK_FEEDING_TYPES:
            continue
        milk_feeds += 1
        try:
            amt = float(r.get("amount") or 0)
        except (TypeError, ValueError):
            continue
        if amt > 0:
            feeding_total_ml += amt
            feeds_with_amount += 1
    # 奶喂养里「没记毫升数」的条数（亲喂/家长没填）。辅食不在这里——它有克数，
    # 本来就不算奶量，混进来会让口径说明变成「另有 N 条没记量」时把辅食也算成漏记。
    feeds_without_amount = milk_feeds - feeds_with_amount
    feeding_types: Dict[str, int] = {}
    for r in feeding_list:
        t = r.get("feeding_type") or "其他"
        feeding_types[t] = feeding_types.get(t, 0) + 1

    # 睡眠
    # 与睡眠页/统计同口径：按「睡眠日」（醒来日）取窗口。
    # 否则 23:00→次日 03:00 的整觉会因 start_time 早于窗口下界而被漏掉，
    # 家长问「今天睡了多久」时少算一整段。
    import sleep_utils
    _sleep_upper = (datetime.date.today() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    sleep_rows = db.execute(
        f"SELECT * FROM sleep_records WHERE baby_id = ? AND {sleep_utils.SLEEP_DAY_EXPR} >= ?"
        f" AND {sleep_utils.SLEEP_DAY_EXPR} < ?"
        " ORDER BY start_time DESC",
        (baby_id, win_start, _sleep_upper),
    ).fetchall()
    sleep_list = [dict(r) for r in sleep_rows]
    sleep_count = len(sleep_list)
    sleep_total_min = sum((r.get("duration_minutes") or 0) for r in sleep_list if r.get("duration_minutes"))
    sleep_hours = round(sleep_total_min / 60, 1)
    # 没记时长的睡眠（迭代 28）：家长刚哄睡、只填了开始时间的那条，duration 是 NULL；
    # 以前它被 `if r.get("duration_minutes")` 静默跳过，total_hours 少算一整段，
    # 模型答「今天一共睡了 1 小时」——家长明明记了两段。所以把「有几条没时长、
    # 其中几条还在睡」报出去，让模型说明「这 N 段还没算进去」，而不是当成睡了这么久。
    sleep_no_duration = [r for r in sleep_list if not r.get("duration_minutes")]
    sleep_open = [r for r in sleep_no_duration if not r.get("end_time")]
    # 白天小睡 / 夜间长觉 / 未标注（迭代 25）
    # 家长最常问的就是「白天睡了几觉」「夜里睡了多久」，而这里以前只给一个总时长，
    # 模型只能拿总数硬猜，或者干脆不答。is_nap 是 0/1/NULL 三态：NULL 是「没标注」，
    # 不是「不是小睡」，不能硬塞进夜间那一栏，单独列出来并说明。
    sleep_split: Dict[str, Dict[str, Any]] = {
        "nap": {"count": 0, "minutes": 0},
        "night": {"count": 0, "minutes": 0},
        "unclassified": {"count": 0, "minutes": 0},
    }
    for r in sleep_list:
        raw_nap = r.get("is_nap")
        minutes = r.get("duration_minutes") or 0
        if raw_nap is None or raw_nap == "":
            bucket = "unclassified"
        else:
            try:
                bucket = "nap" if int(raw_nap) == 1 else "night"
            except (TypeError, ValueError):
                bucket = "unclassified"
        sleep_split[bucket]["count"] += 1
        sleep_split[bucket]["minutes"] += minutes if isinstance(minutes, (int, float)) else 0
    for _b in sleep_split.values():
        _b["hours"] = round(_b["minutes"] / 60, 1)
        del _b["minutes"]

    # 生长（最近一次）
    # 🔴 改前错在哪：这里把 growth_records 的一行原样丢给模型 —— weight: 8.2，
    # 既没单位、也没说这次测量是几个月龄。模型于是有两种错法：把 8.2 公斤
    # 念成「8 斤多 / 16 斤」（差一倍），或者拿宝宝**现在**的月龄去套两个月前的
    # 旧测量谈百分位。所以只暴露带单位的键（weight_kg / height_cm / head_cm），
    # 另给家长说法 *_text（公斤+斤），月龄按全站口径 growth_utils.corrected_age_months
    # 取「称重那天」的值——早产儿会自动用纠正月龄，和生长页的百分位同一口径。
    latest_growth = db.execute(
        "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1",
        (baby_id,),
    ).fetchone()
    latest_growth_block: Optional[Dict[str, Any]] = None
    if latest_growth:
        _g = dict(latest_growth)
        _rec_date = str(_g.get("record_date") or "")
        _g_months, _g_corrected = 0.0, False
        try:
            import growth_utils
            _g_months, _g_corrected = growth_utils.corrected_age_months(
                baby.get("birthday"), baby.get("due_date"), _rec_date or None
            )
        except Exception:
            _g_months, _g_corrected = 0.0, False
        _gw = _positive_float(_g.get("weight"))
        _gh = _positive_float(_g.get("height"))
        _ghd = _positive_float(_g.get("head_circumference"))
        _gbmi = _positive_float(_g.get("bmi"))
        latest_growth_block = {
            "record_date": _rec_date,
            # None = 算不出来（生日缺失/脏值），不是「刚出生 0 月龄」
            "age_months_at_record": round(_g_months, 1) if _g_months > 0 else None,
            "age_corrected": bool(_g_corrected),
            "weight_kg": round(_gw, 2) if _gw else None,
            "height_cm": round(_gh, 1) if _gh else None,
            "head_cm": round(_ghd, 1) if _ghd else None,
            "bmi": round(_gbmi, 1) if _gbmi else None,
            "weight_text": ("%.2f 公斤（约 %.1f 斤）" % (_gw, _gw * 2)) if _gw else None,
            "height_text": ("%.1f 厘米" % _gh) if _gh else None,
            "head_text": ("%.1f 厘米" % _ghd) if _ghd else None,
            "note": _g.get("note") or "",
            "unit_note": (
                "weight_kg 的单位是公斤（1 公斤 = 2 斤）；念给家长直接用 weight_text 里"
                "已经算好的说法，不要自己再乘 2，也不要把 8.2 公斤说成「8 斤」。"
                "height_cm / head_cm 是厘米。age_months_at_record 是称重那天的月龄，"
                "谈百分位、是否达标要用它，别拿宝宝现在的月龄套旧测量；"
                "age_corrected=true 表示这是早产纠正月龄。"
            ),
        }

    # 日常照护（洗澡/按摩/玩耍/游泳/户外/喝水/补剂/其他）：
    # 小萌要能回答「今天洗了几次澡 / 喝了多少水 / 上次抚触是什么时候」，
    # 这块不进上下文就只能含糊其辞。
    care_rows = db.execute(
        "SELECT * FROM care_events WHERE baby_id = ? AND start_time >= ? ORDER BY start_time DESC",
        (baby_id, since),
    ).fetchall()
    care_list = [dict(r) for r in care_rows]
    care_by_type: Dict[str, int] = {}
    care_supplement_by_substance: Dict[str, int] = {}  # 补剂按种类统计（纸质本「 supplement 」列）
    care_water_ml = 0.0
    for r in care_list:
        t = r.get("event_type") or "other"
        care_by_type[t] = care_by_type.get(t, 0) + 1
        if t == "supplement":
            # 补剂种类（validators.VALID_SUPPLEMENT_SUBSTANCES）：AD/D3/DHA/益生菌…
            # 老记录没有 substance 列/值，归到「未分类」而不是丢掉——
            # 「这个月补了几次」要把所有补剂都算上。
            sub = r.get("substance") or "未分类"
            care_supplement_by_substance[sub] = care_supplement_by_substance.get(sub, 0) + 1
        if t == "water":
            # 容错：写入端有 validate_amount 收口，但老库迁移/手工改库可能混入
            # 非数字。这里单条脏值按 0 计，不能让它拖垮整个 analyze 工具
            # （对比 feeding_total_ml 用 SUM，SQLite 遇文本自带容错）。
            try:
                care_water_ml += float(r.get("amount") or 0)
            except (ValueError, TypeError):
                pass
    # 「上次洗澡 / 上次抚触是什么时候」必须看**全时段**最近一次。
    # 🔴 改前错在哪：这里原先是 `if t not in care_last` 从 care_list 里取，
    # 而 care_list 被 days 窗口截断——10 天前洗的澡在默认 7 天窗口里根本不存在，
    # 工具就什么都不给，模型只能答「这几天没有洗澡记录」，家长听成
    # 「我没记过？明明记了」。现在单查每个类型的 MAX(start_time)，窗口只决定次数。
    care_last: Dict[str, str] = {}
    try:
        _care_last_rows = db.execute(
            "SELECT event_type, MAX(start_time) AS last_time FROM care_events "
            "WHERE baby_id = ? GROUP BY event_type",
            (baby_id,),
        ).fetchall()
    except Exception:
        _care_last_rows = []
    for _r in _care_last_rows:
        try:
            _t, _lt = _r["event_type"], _r["last_time"]
        except (IndexError, TypeError):
            _t, _lt = _r[0], _r[1]
        _t = _t or "other"
        if _lt:
            care_last[_t] = _lt
    care_summary = {
        "count": len(care_list),
        "by_type": care_by_type,
        # 中文标签版：模型照着答「洗澡 3 次」而不是「bath 3 次」。
        # 不认识的老类型退回原键，不丢数据。
        "by_type_label": {
            CARE_EVENT_TYPE_LABEL.get(t, t): n for t, n in care_by_type.items()
        },
        "water_ml": round(care_water_ml),
        "last_time_by_type": care_last,
        # 中文键 + 相对时间（迭代 26）：家长问「上次洗澡什么时候」，模型拿到
        # {"bath": "2026-12-16 21:10:00"} 得先翻译键、再自己算多久以前，两处都可能错；
        # 这里直接给「洗澡: 12-16 21:10（9 小时前）」。
        "last_text_by_type": {
            CARE_EVENT_TYPE_LABEL.get(t, t): _last_care_text(v)
            for t, v in care_last.items()
        },
        # 口径说清楚：次数只算窗口内，「最近一次」是全时段——否则模型会把
        # 「窗口内 0 次洗澡」说成「从来没洗过」。
        "last_time_scope": (
            "by_type / by_type_label 的次数只统计最近 %d 天；"
            "last_time_by_type / last_text_by_type 是全时段最近一次，可能早于窗口，"
            "别说成「这几天没有」更不能说成「从来没记过」" % days
        ),
        "supplement_by_substance": care_supplement_by_substance,
        # 早教单独拎出来：家长问的是「做了几项 / 哪几项没做」，不是「照护 40 次」。
        # items 是去重项数（16 项里碰过几项），times 是打卡总次数，
        # 两个数回答的是不同问题，都给，别让模型自己去猜。
        "early": {
            "items": len({t for t in care_by_type if t in VALID_EARLY_LEARN_TYPES}),
            "total_items": len(VALID_EARLY_LEARN_TYPES),
            "times": sum(n for t, n in care_by_type.items() if t in VALID_EARLY_LEARN_TYPES),
            "by_item": {
                CARE_EVENT_TYPE_LABEL.get(t, t): n
                for t, n in care_by_type.items() if t in VALID_EARLY_LEARN_TYPES
            },
        },
    }

    period_name = "周报" if days <= 7 else ("月报" if days <= 30 else f"{days}天报")
    feeding_block: Dict[str, Any] = {
        "count": feeding_count,
        # 有毫升数的喂养才计入 total_amount（solid 的克数、亲喂的 NULL 都不算）
        "total_amount": round(feeding_total_ml, 1),
        "amount_unit": "ml",
        "feeds_with_amount": feeds_with_amount,
        "feeds_without_amount": feeds_without_amount,
        "by_type": feeding_types,
        # 中文标签版：与 care.by_type_label 同一口径，模型照着答「母乳 3 次」
        # 而不是「breast 3 次」。不认识的老值退回原键，不丢数据。
        "by_type_label": {
            _FEEDING_TYPE_TEXT.get(t, t): n for t, n in feeding_types.items()
        },
    }
    if feeds_without_amount > 0:
        # 口径说明只在真有人没记量时出现：没有这句，模型会把「只算瓶喂的 370ml」
        # 当成「这周一共喝了 370ml」，把 3 次亲喂说成没吃。
        if feeds_with_amount == 0:
            feeding_block["total_amount_scope"] = (
                "这 %d 次奶喂养一条都没记毫升数（多为母乳直接喂），total_amount 是 0 "
                "且没有意义，别说成「这周一共喝了 0ml」，只报喂养次数与类型" % feeds_without_amount
            )
        else:
            feeding_block["total_amount_scope"] = (
                "total_amount 只是 %d 条记了毫升数的奶喂养之和；另有 %d 条没有毫升数"
                "（多为母乳直接喂或没填量），不能当成 0ml 一并计入，"
                "也别把 total_amount 说成「这周一共喝了这么多」"
                % (feeds_with_amount, feeds_without_amount)
            )
    sleep_block: Dict[str, Any] = {
        "count": sleep_count,
        "total_hours": sleep_hours,
        # 白天小睡 / 夜间长觉 / 未标注：家长问「白天睡了几觉」「夜里睡了多久」直接有数
        "nap": sleep_split["nap"],
        "night": sleep_split["night"],
        "unclassified": sleep_split["unclassified"],
    }
    if sleep_split["unclassified"]["count"]:
        sleep_block["split_note"] = (
            "有 %d 条睡眠没标「小睡/夜觉」，只算在 total_hours 里，"
            "别把它们算成白天或夜间；要拆分得先让家长补标" % sleep_split["unclassified"]["count"]
        )
    # 时长缺失（迭代 28）：count 含这些条，total_hours 不含——必须说清，
    # 否则「今天睡了多久」会被答成「只睡了 X 小时」。
    sleep_block["records_without_duration"] = len(sleep_no_duration)
    if sleep_no_duration:
        sleep_block["duration_note"] = (
            "有 %d 条睡眠没记时长（其中 %d 条还在睡或没填结束时间），它们算进 count、"
            "但没算进 total_hours：别把 total_hours 说成「一共只睡了这么久」，"
            "要准确得先补上结束时间" % (len(sleep_no_duration), len(sleep_open))
        )
    return {
        "success": True,
        "period": period_name,
        "days": days,
        # 窗口起止日：报告里说「近 7 天」不如说「08-12 至 08-18」，家长能对上记录
        "window": _window_block(days, win_start, win_end),
        # age_months 为 None = 生日没填/填错，不是「刚出生」；age_text 是家长说法
        "age_months": age_months,
        "age_days": _age_days_plain(birthday),
        "age_text": _age_plain_text(birthday),
        "gender": baby.get("gender", ""),
        "gender_text": _SEX_TEXT.get(sex, "未设置"),
        "feeding": feeding_block,
        "sleep": sleep_block,
        "care": care_summary,
        # 带单位与「称重当天月龄」的读回（迭代 26），不再是裸的 weight: 8.2
        "latest_growth": latest_growth_block,
    }


def _snippet(text: Any, keyword: str, width: int = 120,
             fallback_terms: Optional[List[str]] = None) -> str:
    """截取包含关键词的片段，便于 LLM 直接引用。

    `fallback_terms`（迭代 20）：整句关键词在正文里往往找不到（「宝宝发烧咳嗽」这种
    口语整句），命中的是拆出来的短词。只按整句找位置会永远退化成「正文开头 120 字」，
    那段通常不含任何相关句子，模型照着引用就跑题。这里按「整句 → 依次任一短词」
    取第一个能定位的位置。
    """
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    if not flat:
        return ""
    if not keyword:
        return flat[:width]
    lower = flat.lower()
    idx = lower.find(keyword.lower())
    if idx < 0 and fallback_terms:
        for t in fallback_terms:
            tl = str(t or "").strip().lower()
            if not tl:
                continue
            idx = lower.find(tl)
            if idx >= 0:
                break
    if idx < 0:
        return flat[:width]
    start = max(0, idx - width // 3)
    end = min(len(flat), start + width)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


def _tokenize_query(keyword: str) -> List[str]:
    """把查询拆成检索词。

    中文没有空格分词，直接整串 LIKE 经常漏召回（如查「宝宝发烧咳嗽」匹配不到任何文章）。
    这里按标点/空白切词，保留连续中文整体作为一个词，再过滤空串，得到一组检索词。

    ⚠ 只做到这一步是不够的（迭代 20 实测）：整句「宝宝发烧咳嗽」在被按标点切开后
    仍是**一个**词，正文里几乎不可能出现这 6 个字连在一起，于是匹配数为 0，
    小萌回「站内未检索到」，而单查「发烧」明明有文章。短词由 `_expand_sub_terms`
    另行生成（权重更低），这里保持「整句原样」的契约不变。
    """
    s = re.sub(
        r"[\s,，。、；;：:!！?？()（）\[\]【】/\\\"'‘’\"`~@#$%^&*+\-=<>.]+",
        " ",
        keyword,
    )
    return [p.strip() for p in s.split() if p.strip()]


# 二字窗口里的虚词/口水词：它们在标题正文里到处都是，单独命中没有区分度，
# 留着只会把「宝宝怎么办」这种问句召回到一堆不相干文章上。
_CJK_STOP_TERMS = {
    "宝宝", "孩子", "婴儿", "小儿", "怎么", "什么", "为什", "么办", "怎样", "如何",
    "可以", "需要", "应该", "不能", "是不", "不是", "没有", "有没", "有点", "一直",
    "总是", "经常", "现在", "这个", "那个", "一下", "请问", "帮我", "看看", "我家",
    "我们", "你们", "他们", "的话", "了吗", "时候", "问题", "情况", "方法", "注意",
}


# 「宝宝/孩子/婴儿」被二字滑窗切开的残片（宝晚、宝夜、宝大…）不构成词，
# 但它们几乎必然命中「宝宝xxx」这类标题，等于给一堆不相干文章白送分（迭代 21）。
# 迭代 20 实测：「宝宝不爱吃奶」把「宝宝指甲护理」（靠「宝不」）抬进榜前三。
_CJK_PREFIX_RESIDUE = ("宝", "孩", "婴")


# 含这些虚字/功能字的二字窗口同样不成词（迭代 24）。
# 实测（真实种子库）：家长问「六个月的宝宝能吃什么辅食」会被切成
# 个月 / 月的 / 的宝 / 能吃 / 吃什 / 么辅 / 辅食 —— 其中「个月」正好命中
# 「0-6个月早教重点」「6-12个月早教重点」的**标题**，两条早教文章白拿 2 分
# 排在「辅食添加指南」后面当陪跑；「夜奶的科学断离」靠「个月」「辅食」蹭分。
# 只剔功能字，不动 不/没/多/少 这类会改变语义的字（「睡不」「拉不」仍保留）。
_CJK_GLUE_CHARS = "的了吗呢吧啊个是在有我你他她它这那都也很能会什么怎样如何可要想哪谁把被给就还"

# 命中分达到这个值才算「对口」：整句/别名命中标题是 3 分，二字窗口命中标题 2 分，
# 任何词只命中正文 +1。也就是「正文里顺带提到过关键词」最多 2 分，进不了答案（迭代 24）。
_STRONG_SCORE = 3


def _expand_sub_terms(terms: List[str], keyword: str, max_terms: int = 12) -> List[str]:
    """把长中文词拆成二字窗口，作为低权重的补充检索词（迭代 20）。

    只对长度 ≥3 的连续中文段拆；二字窗口与整句重复的、命中虚词表的都不要。
    以「宝/孩/婴」开头的残片窗口也丢掉（见 `_CJK_PREFIX_RESIDUE`），含功能字的
    窗口（个月 / 月的 / 能吃 / 什么…）同样丢掉（见 `_CJK_GLUE_CHARS`，迭代 24）。
    上限 12 个，避免一句长问句把打分撑爆、也避免把无关文章靠一个泛词召回来。
    """
    base = {str(t or "").strip().lower() for t in terms}
    out: List[str] = []
    for t in terms:
        for run in re.findall(r"[\u4e00-\u9fff]+", str(t or "")):
            if len(run) < 3:
                continue
            for i in range(len(run) - 1):
                gram = run[i:i + 2]
                if gram in _CJK_STOP_TERMS:
                    continue
                if gram[0] in _CJK_PREFIX_RESIDUE:
                    continue
                if any(ch in _CJK_GLUE_CHARS for ch in gram):
                    continue
                if gram.lower() in base or gram in out:
                    continue
                out.append(gram)
                if len(out) >= max_terms:
                    return out
    return out


# 口语 → 库里规范词（迭代 21）。
# 为什么必须有这张表：二字滑窗只能做「字面相邻」，而家长说的和库里的用词经常不同——
# 「宝宝拉肚子」在库里叫「腹泻」，滑窗切出「宝拉/拉肚/肚子」，一条都命中不了（实测 0 条）；
# 「宝宝晚上睡不好怎么办」只靠滑窗命中「晚上」，于是首条变成「断奶的正确方法」（实测）。
# 键是家长常说的口语，值是库里标题/正文真实出现的规范词；命中权重高于二字窗口、
# 低于整句精准命中（见 `_score_text` 的 alias 分支）。
_CJK_TOPIC_ALIASES = (
    # 睡眠：家长说「睡不好 / 夜里老醒」，库里写的是「夜醒」「入睡困难」
    (("睡不好", "睡不安稳", "睡不踏实", "睡觉不踏实", "不睡觉", "不肯睡", "不爱睡",
      "闹觉", "夜里醒", "晚上醒", "半夜醒", "老醒", "总醒", "半夜哭"),
     ("夜醒", "入睡困难")),
    # 排便：口语「拉肚子 / 拉稀」对库里的「腹泻」
    (("拉肚子", "拉稀", "稀便", "水样便", "拉水"), ("腹泻",)),
    (("大便干", "拉不出", "排便困难", "好几天没拉", "几天不拉"), ("便秘",)),
    # 喂养
    (("不爱吃奶", "不肯吃奶", "吃奶少", "奶量下降"), ("厌奶",)),
    (("长牙", "流口水"), ("出牙",)),
    (("溢奶", "漾奶"), ("吐奶",)),
    (("断夜奶", "夜里吃奶"), ("夜奶",)),
    (("第一口辅食", "加辅食", "辅食怎么加", "吃什么辅食"), ("辅食",)),
    # 症状
    (("发烧", "发热", "高烧", "退烧", "体温高"), ("发烧", "发热")),
    (("流鼻涕", "鼻塞", "打喷嚏", "着凉"), ("感冒",)),
    (("嗓子红", "嗓子疼", "嘴里长泡"), ("咽峡炎",)),
    (("皮肤黄", "脸黄", "眼白发黄"), ("黄疸",)),
    (("奶癣",), ("湿疹",)),
    (("红屁股", "屁屁红"), ("尿布疹",)),
    (("胀气", "肠胀气", "哭闹不止", "定时哭"), ("肠绞痛",)),
    (("补钙", "缺钙", "枕秃"), ("维生素D", "钙与骨骼")),
    (("贫血", "补铁", "缺铁", "脸色白"), ("贫血",)),
    # 其他常见主题
    (("打疫苗", "预防针", "接种"), ("疫苗",)),
    (("掉下床", "坠床", "从床上摔"), ("跌落", "撞伤")),
    (("误吞", "吃了不该吃", "吞了东西"), ("误食", "误服")),
)


def _expand_alias_terms(terms: List[str], sub_terms: Optional[List[str]] = None,
                        keyword: str = "", max_terms: int = 8) -> List[str]:
    """按 `_CJK_TOPIC_ALIASES` 把口语问法翻成库里的规范词（迭代 21）。

    已经作为整句/二字窗口出现的词不再重复加入，避免同一串词被算两遍分。
    """
    hay = str(keyword or "")
    for t in list(terms or []) + list(sub_terms or []):
        hay += " " + str(t or "")
    if not hay.strip():
        return []
    base = {str(t or "").strip().lower() for t in list(terms or []) + list(sub_terms or [])}
    out: List[str] = []
    for keys, canon in _CJK_TOPIC_ALIASES:
        if not any(k and k in hay for k in keys):
            continue
        for c in canon:
            if c.lower() in base or c in out:
                continue
            out.append(c)
            if len(out) >= max_terms:
                return out
    return out


def _score_text(title: str, content: str, symptoms: str, terms: List[str], keyword: str,
                sub_terms: Optional[List[str]] = None,
                alias_terms: Optional[List[str]] = None):
    """对单条文本按命中 term 数加权打分。返回 (score, matched_terms)。

    `sub_terms`：二字窗口，权重比整句低（标题 +2 / 正文 +1），只用来「捞回」
    整句匹配不到的条目，排序时仍让整句精准命中的排在前面。
    `alias_terms`：口语归一后的规范词（迭代 21，标题 +3 / 正文 +2）。它代表
    「家长问的这件事」，比字面相邻的二字窗口更可信，所以权重居中；只命中别名的
    条目也算 matched（「宝宝拉肚子」正是靠它召回「宝宝腹泻护理」）。
    注意标题分不能高过整句/原文词的 +3：否则「发烧咳嗽」会把「发热惊厥」
    （标题含「发热」）顶到「宝宝发烧护理」（标题就写着「发烧」）前面。
    """
    hay_title = title.lower()
    hay_body = (content + "\n" + symptoms).lower()
    score = 0
    matched = 0
    for t in terms:
        tl = t.lower()
        hit_title = tl in hay_title
        hit_body = tl in hay_body
        if hit_title:
            score += 3
            matched += 1
        if hit_body:
            score += 1
            matched += 1
    for t in (sub_terms or []):
        tl = str(t or "").lower()
        if not tl:
            continue
        hit_title = tl in hay_title
        hit_body = tl in hay_body
        if hit_title:
            score += 2
            matched += 1
        if hit_body:
            score += 1
            matched += 1
    for t in (alias_terms or []):
        tl = str(t or "").lower()
        if not tl:
            continue
        # 一个别名只计一次分（标题优先）：别名是「把一个概念翻译过来」，
        # 标题正文各加一次会让「发热」这种泛词顶得上两个词，把「发热惊厥」
        # 这类鉴别诊断条目顶到护理文章前面（迭代 21 实测）。
        if tl in hay_title:
            score += 3
            matched += 1
        elif tl in hay_body:
            score += 2
            matched += 1
    # 整体短语命中标题额外加权（精准命中）
    if keyword.lower() in hay_title:
        score += 5
    return score, matched


def _run_search_knowledge(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """检索站内育儿知识库（knowledge_articles）+ 健康百科（baby_wiki）。

    改版：从「整串 LIKE」改为「分词 + 相关度排序」。
    - 查询词拆成多个 term，按 term 在 标题/症状/正文 中的命中加权打分；
    - 至少命中一个 term 才入选，按总分降序返回最相关的若干条（跨两个来源统一排序）；
    - 检索不到时给出库里真实存在的话题标题，引导模型/用户换词，避免凭空编造。
    """
    keyword = str(args.get("keyword") or "").strip()
    limit = _safe_limit(args.get("limit"), default=3, max_v=5)
    if not keyword:
        return {"success": False, "error": "请提供检索关键词（如「发烧」「辅食」）"}
    if len(keyword) > 40:
        keyword = keyword[:40]

    terms = _tokenize_query(keyword)
    if not terms:
        return {"success": False, "error": "请提供有效的检索关键词"}
    # 整句匹配不到时靠二字窗口捞回（迭代 20）：口语整句（「宝宝发烧咳嗽」）在正文里
    # 基本不会连续出现，只有它一个词时等于永远 0 命中。
    sub_terms = _expand_sub_terms(terms, keyword)
    # 再把口语说法归一到库里的规范词（迭代 21）：「拉肚子」→「腹泻」这类只能靠词表，
    # 字面滑窗永远切不出来。snippet 也要用得上，否则命中位置退化成正文开头。
    alias_terms = _expand_alias_terms(terms, sub_terms, keyword)
    fallback_terms = list(terms) + list(alias_terms) + list(sub_terms)

    items: List[Dict[str, Any]] = []
    try:
        art_rows = db.execute(
            "SELECT id, category, title, content FROM knowledge_articles"
        ).fetchall()
        for r in art_rows:
            d = dict(r)
            title = d.get("title") or ""
            content = d.get("content") or ""
            score, matched = _score_text(title, content, "", terms, keyword, sub_terms, alias_terms)
            if matched == 0:
                continue
            items.append({
                "source": "育儿知识",
                "id": d.get("id"),
                "title": title,
                "category": d.get("category") or "",
                "snippet": _snippet(content, keyword, fallback_terms=fallback_terms),
                "_score": score,
            })

        wiki_rows = db.execute(
            "SELECT id, category, title, content, symptoms FROM baby_wiki"
        ).fetchall()
        for r in wiki_rows:
            d = dict(r)
            title = d.get("title") or ""
            content = d.get("content") or ""
            symptoms = d.get("symptoms") or ""
            score, matched = _score_text(title, content, symptoms, terms, keyword, sub_terms, alias_terms)
            if matched == 0:
                continue
            items.append({
                "source": "健康百科",
                "id": d.get("id"),
                "title": title,
                "category": d.get("category") or "",
                "snippet": _snippet(content, keyword, fallback_terms=fallback_terms),
                "_score": score,
            })
    except sqlite3.OperationalError as exc:
        # 表缺失（历史库）时不要让工具炸掉整轮对话
        logger.warning("知识库检索失败: %s", exc)
        return {"success": False, "error": f"知识库暂不可用: {exc}"}

    # 按相关度降序；同分按 id 升序保证稳定
    items.sort(key=lambda x: (-x["_score"], x["id"]))

    # 迭代 24：把「只是正文里顺带提到关键词」的条目挡在答案外面。
    # 以前规则是「命中任一词就入选」，于是 1 分项永远在陪跑（真实种子库实测）：
    #   宝宝咳嗽   → 11 分「宝宝咳嗽护理」之后跟着「宝宝呛奶急救」「异物卡喉」（各 1 分，正文提到咳嗽）
    #   宝宝大便干 → 5 分两条便秘文章之后跟着「秋季护理：腹泻与流感季」（1 分）
    #   宝宝湿疹   → 「疫苗接种注意事项」（1 分）
    #   宝宝晚上哭闹 → 全是 1 分项，首条「中耳炎」——家长问夜里哭闹，小萌答中耳炎。
    # 模型拿到这些标题就会照着答，等于用「正文里出现过这个词」冒充「这篇文章讲这件事」。
    strong = [it for it in items if it["_score"] >= _STRONG_SCORE]
    weak = [it for it in items if it["_score"] < _STRONG_SCORE]
    picked = strong[:limit]
    weak_skipped = len(weak) if strong else 0
    for it in picked:
        it.pop("_score", None)

    if picked:
        out = {"success": True, "keyword": keyword, "count": len(picked), "results": picked}
        if weak_skipped:
            # 说清「略过了什么」，模型才不会把「没列出来」说成「站内没有」
            out["weak_skipped"] = weak_skipped
            out["note"] = (
                "另有 %d 条只在正文里顺带提到关键词、与问题主题不对口，已略过；"
                "不要把「没列出来」说成「站内没有」" % weak_skipped
            )
        return out

    # 没有一条对口：全是「正文里顺带提到」。宁可不给条目，也不能拿不相干文章的
    # 标题当答案（迭代 24：「宝宝晚上哭闹」以前会答成「中耳炎」）。
    try:
        titles = [
            dict(r).get("title") or ""
            for r in db.execute(
                "SELECT title FROM knowledge_articles ORDER BY id LIMIT 20"
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        titles = []
    titles = [t for t in titles if t][:8]
    if weak:
        return {
            "success": True,
            "keyword": keyword,
            "count": 0,
            "results": [],
            "weak_skipped": len(weak),
            "hint": (
                "站内没有专门讲「%s」的专题，只有 %d 条正文里顺带提到关键词、与问题主题不对口，"
                "已略过不列。请按通用育儿常识回答，并说明这是通用建议、不是站内资料。"
                % (keyword, len(weak))
            ),
            "available_topics": titles,
        }
    return {
        "success": True,
        "keyword": keyword,
        "count": 0,
        "results": [],
        "hint": "站内未检索到「%s」相关内容，请换关键词重试或按通用育儿常识回答并说明未引用站内资料。" % keyword,
        "available_topics": titles,
    }


def _normalize_sex(gender: Any) -> Optional[str]:
    """把各种写法的性别归一成 WHO 表用的 boy / girl；无法判定返回 None。"""
    g = str(gender or "").strip().lower()
    if g in ("girl", "female", "f", "女", "女孩"):
        return "girl"
    if g in ("boy", "male", "m", "男", "男孩"):
        return "boy"
    return None


_SEX_TEXT = {"boy": "男", "girl": "女"}


def _run_assess_growth(args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """按 WHO 标准评估发育水平，并给出与上次测量相比的增速评估。

    口径与体检记录页（blueprints/analytics.py::_get_who_percentile）保持一致：
    早产儿按预产期算纠正日龄，且只在 24 月龄内纠正。
    """
    try:
        import growth_utils
    except ImportError as exc:
        return {"success": False, "error": f"缺少生长算法模块: {exc}"}

    baby = _get_baby(db, baby_id)
    if not baby:
        return {"success": False, "error": f"找不到 id={baby_id} 的宝宝"}

    birthday = (baby.get("birthday") or "")[:10]
    if not birthday:
        return {"success": False, "error": "宝宝还未设置出生日期，无法评估生长发育"}

    sex = _normalize_sex(baby.get("gender"))
    if sex is None:
        return {
            "success": False,
            "error": "宝宝性别未设置为「男」或「女」，WHO 生长标准按性别分组，无法评估",
        }

    record_date = str(args.get("record_date") or "").strip()[:10]
    if record_date:
        try:
            datetime.datetime.strptime(record_date, "%Y-%m-%d")
        except ValueError:
            return {"success": False, "error": "record_date 需为 YYYY-MM-DD 格式"}
        row = db.execute(
            "SELECT * FROM growth_records WHERE baby_id = ? AND date(record_date) = ? "
            "ORDER BY record_date DESC LIMIT 1",
            (baby_id, record_date),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1",
            (baby_id,),
        ).fetchone()

    if not row:
        return {
            "success": False,
            "error": "还没有生长记录，无法评估（可先记录一次身高体重，或在「成长」页添加）",
        }
    latest = dict(row)
    latest_date = (latest.get("record_date") or "")[:10]

    # 评估基准日：有指定日期就用指定日期，否则用这条记录自己的日期
    ref_date = record_date or latest_date or _today_str()

    actual_days = growth_utils.calc_age_days(birthday, ref_date)
    basis_date, is_corrected = growth_utils.effective_age_basis(
        birthday, baby.get("due_date"), actual_days,
    )
    if basis_date is None:
        return {"success": False, "error": "出生日期格式无法解析，无法评估"}
    ref_d = growth_utils.parse_date(ref_date)
    age_in_days = max((ref_d - basis_date).days, 0) if ref_d else 0
    age_months, _ = growth_utils.corrected_age_months(birthday, baby.get("due_date"), ref_date)

    table_map = {
        "weight": "who_weight_percentiles",
        "height": "who_height_percentiles",
        "head_circumference": "who_head_percentiles",
    }
    percentiles: Dict[str, Any] = {}
    for metric, table in table_map.items():
        value = latest.get(metric)
        if value in (None, ""):
            continue
        try:
            value = float(value)
        except (TypeError, ValueError):
            continue
        rows = db.execute(
            f"SELECT age_in_days, p3, p15, p50, p85, p97 FROM {table} "
            f"WHERE sex = ? ORDER BY age_in_days",
            (sex,),
        ).fetchall()
        # clamp=False：WHO 表只到 1856 天（约 5 岁 1 个月）。越界必须返回 None，
        # 不能钳到最后一档 —— 否则 6 岁孩子会拿到"5 岁曲线的百分位"，
        # 看着一切正常，实际是把 5 岁的参考硬套在他身上。
        ref = growth_utils.interpolate_reference(rows, age_in_days, clamp=False)
        if not ref:
            continue
        cls = growth_utils.classify_percentile(value, ref)
        # 精确百分位：classify 用的就是它分箱，这里把它一并给出来，家长问
        # 「百分之多少」时不用模型自己猜。0.2 → 掐到 1，99.7 → 99，不念「第 0 百分位」。
        try:
            pct = growth_utils.percentile_from_ref(value, ref)
        except Exception:
            pct = None
        pct_text = None
        if isinstance(pct, (int, float)):
            pct_text = "第 %d 百分位" % max(1, min(99, int(round(pct))))
        percentiles[metric] = {
            "value": value,
            "unit": _GROWTH_METRIC_UNIT.get(metric, ""),
            "value_text": _growth_value_text(metric, value),
            "percentile": round(pct, 1) if isinstance(pct, (int, float)) else None,
            "percentile_text": pct_text,
            "classification": cls,
            "classification_text": _PERCENTILE_BAND_TEXT.get(cls, cls),
            "z_score": growth_utils.z_score_approx(value, ref),
            "reference_text": _growth_reference_text(metric, ref),
        }

    if not percentiles:
        return {
            "success": False,
            "error": (
                "这条生长记录里没有体重/身高/头围数据，或 WHO 参考表未装载，"
                "或月龄已超出 WHO 0–5 岁参考范围（按日龄 %d 天计），无法给出百分位"
                % age_in_days
            ),
        }

    # 与上一次测量比较，算增速
    velocity: Dict[str, Any] = {}
    prev = db.execute(
        "SELECT * FROM growth_records WHERE baby_id = ? AND date(record_date) < ? "
        "ORDER BY record_date DESC LIMIT 1",
        (baby_id, latest_date),
    ).fetchone()
    if prev:
        prev_d = dict(prev)
        prev_date = (prev_d.get("record_date") or "")[:10]
        span = growth_utils.calc_age_days(prev_date, latest_date)
        if span and span > 0:
            velocity["interval_days"] = span
            velocity["previous_date"] = prev_date

    # 增速改用**多点最小二乘**，与成长页 /growth-velocity 同一口径。
    # 末两条相减的毛病：家长连着两天复称时，家用秤 ±50g 的误差除以 1~2 天
    # 会变成 50g/天 的"速度"，而婴儿真实速度是 20~35g/天 —— 结论是噪声；
    # 跨度不足 14 天时只给数值、不给"偏快/偏慢"的判定。
    history = [dict(r) for r in db.execute(
        "SELECT record_date, weight, height FROM growth_records "
        "WHERE baby_id = ? ORDER BY record_date",
        (baby_id,),
    ).fetchall()]
    for metric, scale, digits, gain_key, verdict_key, assess_fn in (
        ("weight", 1000.0, 1, "weight_gain_g_per_day", "weight_verdict",
         growth_utils.assess_weight_velocity),
        ("height", 1.0, 3, "height_gain_cm_per_day", "height_verdict",
         growth_utils.assess_height_velocity),
    ):
        pts = [(r.get("record_date"), r.get(metric)) for r in history if r.get(metric)]
        vel = growth_utils.velocity_from_points(pts)
        if not vel:
            continue
        daily_scaled = vel["daily"] * scale
        velocity[gain_key] = round(daily_scaled, digits)
        velocity["span_days"] = vel["span_days"]
        velocity["sample_size"] = vel["n"]
        velocity[verdict_key] = (
            assess_fn(daily_scaled, age_months) if vel["reliable"]
            else "记录跨度不足 %d 天，暂不评估增速" % growth_utils.VELOCITY_MIN_SPAN_DAYS
        )

    return {
        "success": True,
        "sex": sex,
        "sex_text": _SEX_TEXT.get(sex, sex),
        "age_in_days": age_in_days,
        "age_months": age_months,
        # 测那天的**实际**年龄（家长说法）；age_months 是评估用月龄，早产儿会被纠正。
        "age_text": _age_plain_text(birthday, ref_date),
        "age_corrected": is_corrected,
        "measured_on": latest_date,
        "source": "指定日期" if record_date else "最近一次记录",
        "percentiles": percentiles,
        "velocity": velocity or None,
        "unit_note": (
            "每个指标都有 value_text（体重「8.20 公斤（约 16.4 斤）」、身高/头围「70.5 厘米」）"
            "与 classification_text / percentile_text 的家长说法，报结论直接引用它们；"
            "不要念 <P3 / P15-P50 这类符号，也不要把体重 8.2 公斤说成「8 斤」。"
            "reference_text 的 P3–P97 是同龄 94% 孩子所在的范围，不能说成「低于 P3 就不正常」。"
            "age_text 是测那天的实际年龄；age_months 是评估用月龄，age_corrected=true 表示"
            "早产按预产期纠正（会比 age_text 小），说发育进度时要讲「按纠正月龄」。"
            "velocity 的 weight_gain_g_per_day 单位是克/天、height_gain_cm_per_day 是厘米/天，"
            "span_days 是这组记录的跨度，跨度不足时 verdict 已写明「暂不评估」，不要自己下结论。"
        ),
        "note": (
            "classification 为 WHO 关键百分位分档（<P3 / P3-P15 / P15-P50 / P50-P85 / "
            "P85-P97 / >P97），z_score 由 5 个关键百分位锚点在 z 空间插值、与百分位同源"
            "（不是 WHO LMS），仅供参考，不能替代医生诊断。"
        ),
    }


# 调度表
_TOOL_RUNNERS: Dict[str, Callable] = {
    "query_baby_info": _run_query_baby_info,
    "query_records": _run_query_records,
    "query_teeth_summary": _run_query_teeth_summary,
    "query_vaccine_summary": _run_query_vaccine_summary,
    "query_reminders": _run_query_reminders,
    "create_feeding_record": _run_create_feeding_record,
    "create_sleep_record": _run_create_sleep_record,
    "create_diaper_record": _run_create_diaper_record,
    "create_growth_record": _run_create_growth_record,
    "create_health_record": _run_create_health_record,
    "create_reminder": _run_create_reminder,
    "delete_record": _run_delete_record,
    "update_record": _run_update_record,
    "analyze_baby_data": _run_analyze_baby_data,
    "search_knowledge": _run_search_knowledge,
    "assess_growth": _run_assess_growth,
}


# ---------------------------------------------------------------------------
# 写操作防重复
#
# call_llm_with_tools 会循环多轮，模型有时在下一轮把同一件事再说一遍
# （尤其被工具结果打断后），结果是同一条喂养/睡眠被插入两次。
# 这里对写操作做短窗口同参去重：同宝宝 + 同工具 + 完全相同参数，8 秒内
# 只真正执行一次，第二次直接复用上次结果。
# 只影响「参数一字不差」的重复，正常连记两条不同记录（时间/数量不同）不受影响。
# ---------------------------------------------------------------------------

_WRITE_TOOLS = {
    "create_feeding_record",
    "create_sleep_record",
    "create_diaper_record",
    "create_growth_record",
    "create_health_record",
    # create_reminder 也是写操作（迭代 15 补）：模型在一次回答里把同一个工具调用发两遍
    # 是常见毛病（尤其它先输出了结果又被截断重来），漏在这里就等于健康提醒建出两条。
    "create_reminder",
    "update_record",
    "delete_record",
}

_DEDUP_WINDOW_SECONDS = 8.0
_dedup_lock = threading.Lock()
_recent_writes: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def reset_write_dedup():
    """清空写操作去重窗口（测试用）。"""
    with _dedup_lock:
        _recent_writes.clear()


def _dedup_key(tool_name: str, tool_args: Dict[str, Any], baby_id: int) -> str:
    try:
        payload = json.dumps(tool_args or {}, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = repr(tool_args)
    return f"{baby_id}|{tool_name}|{payload}"


def _dedup_lookup(key: str) -> Optional[Dict[str, Any]]:
    now = time.monotonic()
    with _dedup_lock:
        # 顺手清掉过期项，避免字典无限增长
        for k in [k for k, (ts, _) in _recent_writes.items() if now - ts > _DEDUP_WINDOW_SECONDS]:
            _recent_writes.pop(k, None)
        hit = _recent_writes.get(key)
        return hit[1] if hit else None


def _dedup_store(key: str, result: Dict[str, Any]):
    with _dedup_lock:
        _recent_writes[key] = (time.monotonic(), result)


def execute_tool(tool_name: str, tool_args: Dict[str, Any], db: sqlite3.Connection, baby_id: int) -> Dict[str, Any]:
    """执行一个工具调用，返回结构化结果（始终 JSON 可序列化）。

    返回字典至少包含 success: bool，失败时带 error 描述。
    """
    runner = _TOOL_RUNNERS.get(tool_name)
    if not runner:
        return {"success": False, "error": f"未知工具: {tool_name}"}

    if not baby_id:
        return {"success": False, "error": "未选择宝宝，无法调用宝宝相关工具"}

    dedup_key = _dedup_key(tool_name, tool_args, baby_id) if tool_name in _WRITE_TOOLS else None
    if dedup_key:
        cached = _dedup_lookup(dedup_key)
        if cached is not None:
            repeat = dict(cached)
            repeat["deduplicated"] = True
            base = str(cached.get("message") or "")
            repeat["message"] = (base + "（与刚才是同一条，已跳过重复写入）") if base else "已跳过重复写入"
            logger.info("写操作去重命中: %s", tool_name)
            return repeat

    try:
        result = runner(tool_args or {}, db, baby_id)
        if not isinstance(result, dict):
            result = {"success": True, "result": result}
        # 只缓存成功的写操作：失败的结果不需要去重，模型该重试
        if dedup_key and result.get("success"):
            _dedup_store(dedup_key, result)
        return result
    except Exception as exc:
        logger.exception("工具执行异常 %s: %s", tool_name, exc)
        return {"success": False, "error": f"工具执行异常: {exc}"}
