"""门禁：小萌读回「吸奶时长单位」与「四张常用表的英文码」（迭代 23）

背景（改前错在哪）：
  ① `query_records(pumping)` 把 `pumping_records.left_duration / right_duration`
     原样交给模型。这两列在库里存的是**秒**（server.py DDL 注释「左侧吸奶时长(秒)，
     由计时器记录」），字段名里却没有单位 —— 与迭代 1 修掉的哺乳时长是同一个坑，
     只是当时只改了 feeding_records，吸奶表漏了。家长问「上次吸奶吸了多久」，
     608 秒会被答成 608 分钟，而界面计时器显示 10:08，两个数直接打架。
  ② 如厕 / 睡眠 / 体温 / 健康档案这四张更常用的表仍在念裸英文码：
       · diaper_type：wet / dirty / both / dry（both 是「大小便」，只数 dirty 会漏；
         dry 是「干爽」，不是「干的大便」）
       · color / skin_condition：yellow / slight_red / rash …
       · sleep_quality：good / normal / poor；is_nap：0 / 1 / **NULL**（未判定，
         不是「不是小憩」，当成夜间睡眠会数错）
       · measure_method：ear / armpit / oral / rectal；is_fever：0 / 1
       · health.record_type：routine / fever / doctor …（HEALTH_TYPE_NAMES 早就有了，
         只是没用在读回路径上）

改后怎么对：
  · `_pumping_row_for_ai`：left/right_duration → `*_seconds` + `*_text`（「10分8秒」），
    裸字段从读回路径消失；`duration_text`（总分钟数）、`pump_type_text`（手动/电动/双边）；
  · `_diaper_row_for_ai` / `_sleep_row_for_ai` / `_temperature_row_for_ai` /
    `_health_row_for_ai`：各自补中文 `*_text`，取值与真值源逐项对照
    （search._ENUM_LABELS / analytics.DIAPER_COLOR_LABEL / babies.DIAPER_SKIN_LABEL /
    HEALTH_TYPE_NAMES）。

跑法：python verify_ai_readback_units_labels.py
"""
import datetime
import os
import sqlite3
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

TMP = tempfile.mkdtemp(prefix="babycare_ai_readback_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

server.app.config["TESTING"] = True
server.init_db()
server._run_migrations()

import ai_tools as T  # noqa: E402

PASS = 0
FAIL = 0


def check(label, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [OK] %s" % label)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (label, detail))


with open(os.path.join(HERE, "ai_tools.py"), encoding="utf-8") as f:
    SRC = f.read()

print("A. 静态：五张表的读回转换都接进了 query_records")
check("A1 _pumping_row_for_ai 定义在位", "def _pumping_row_for_ai(" in SRC)
check("A2 pumping 分支接了转换",
      'elif record_type == "pumping":' in SRC and "_pumping_row_for_ai(r) for r in records" in SRC)
check("A3 吸奶左/右时长带单位（秒）并给中文说法",
      'out[f"{col}_seconds"] = raw' in SRC and 'out[f"{col}_text"] = _seconds_text(raw)' in SRC)
for tname, fname in (("diaper", "_diaper_row_for_ai"), ("sleep", "_sleep_row_for_ai"),
                     ("temperature", "_temperature_row_for_ai"), ("health", "_health_row_for_ai")):
    check("A4 静态 %s 分支接了 %s" % (tname, fname),
          'elif record_type == "%s":' % tname in SRC and "%s(r) for r in records" % fname in SRC)
check("A5 健康记录类型复用 HEALTH_TYPE_NAMES",
      "HEALTH_TYPE_NAMES.get(rt, rt)" in SRC)
check("A6 工具描述交代了吸奶单位与四张表的中文说法",
      "*_duration_seconds" in SRC and "both 大小便" in SRC and "is_nap" in SRC)

# 取值与真值源逐项对照：抄错一个词（棕色写成褐色）就会导出成另一种说法
from blueprints.search import _ENUM_LABELS  # noqa: E402
from blueprints.analytics import DIAPER_COLOR_LABEL  # noqa: E402
from blueprints.babies import DIAPER_SKIN_LABEL  # noqa: E402

check("A7 diaper_type 与 search 真值源一致", _ENUM_LABELS["diaper_type"] == T._DIAPER_TYPE_TEXT,
      str(_ENUM_LABELS["diaper_type"]))
check("A8 尿布颜色与 analytics.DIAPER_COLOR_LABEL 一致",
      DIAPER_COLOR_LABEL == T._DIAPER_COLOR_TEXT, str(DIAPER_COLOR_LABEL))
check("A9 臀部皮肤与 babies.DIAPER_SKIN_LABEL 一致",
      DIAPER_SKIN_LABEL == T._DIAPER_SKIN_TEXT, str(DIAPER_SKIN_LABEL))
check("A10 健康记录类型键集合与写入端枚举一致",
      set(T.HEALTH_TYPE_NAMES) >= {"routine", "fever", "doctor", "dental", "vaccine"},
      str(sorted(T.HEALTH_TYPE_NAMES)))

# 工具描述只在那一次调用里有效；系统提示是每轮都在的，口径必须两边都有
import ai_engine  # noqa: E402

SP = ai_engine.SYSTEM_PROMPT
check("A11 系统提示交代了吸奶秒数单位", "left_duration_seconds" in SP and "duration_minutes 是总分钟数" in SP)
check("A12 系统提示要求引用 *_text 且 is_nap 未判定不能说成夜间睡眠",
      "both 大小便" in SP and "is_nap" in SP and "未判定" in SP)

# ---------------------------------------------------------------------------
print("B. 行为：真实 schema 上跑工具")

db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row
db.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (1, '测试宝宝', '2026-06-01', 'boy')")

now = datetime.datetime.now()
T1 = (now - datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")
T2 = (now - datetime.timedelta(hours=26)).strftime("%Y-%m-%d %H:%M:%S")

# 吸奶：计时器写入的秒数（608 / 260）+ 总分钟数 20 + 电动
db.execute("INSERT INTO pumping_records (baby_id, pump_time, duration_minutes, left_amount, right_amount, "
           "total_amount, pump_type, left_duration, right_duration, note) "
           "VALUES (1, ?, 20, 120.0, 60.0, 180.0, 'electric', 608, 260, '')", (T1,))
# 如厕：四种类型 + 颜色 + 皮肤
for dt, color, skin, ts in (("wet", None, None, T1), ("dirty", "yellow", "rash", T2),
                            ("both", "green", "slight_red", T2), ("dry", None, None, T2)):
    db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type, color, skin_condition) "
               "VALUES (1, ?, ?, ?, ?)", (ts, dt, color, skin))
# 睡眠：质量 poor / is_nap 1、0、NULL
db.execute("INSERT INTO sleep_records (baby_id, start_time, duration_minutes, sleep_quality, is_nap) "
           "VALUES (1, ?, 45, 'poor', 1)", (T1,))
db.execute("INSERT INTO sleep_records (baby_id, start_time, duration_minutes, sleep_quality, is_nap) "
           "VALUES (1, ?, 540, 'good', 0)", (T2,))
db.execute("INSERT INTO sleep_records (baby_id, start_time, duration_minutes, sleep_quality, is_nap) "
           "VALUES (1, ?, 70, 'normal', NULL)", (T2,))
# 体温：腋温 37.4（未达阈值）、耳温 38.2（达到阈值）
db.execute("INSERT INTO temperature_records (baby_id, temperature, measure_time, measure_method, is_fever) "
           "VALUES (1, 37.4, ?, 'armpit', 0)", (T1,))
db.execute("INSERT INTO temperature_records (baby_id, temperature, measure_time, measure_method, is_fever) "
           "VALUES (1, 38.2, ?, 'ear', 1)", (T2,))
# 健康档案：常规体检 + 发烧就诊
db.execute("INSERT INTO health_records (baby_id, record_date, record_type, title) "
           "VALUES (1, ?, 'routine', '社区体检')", (T2[:10],))
db.execute("INSERT INTO health_records (baby_id, record_date, record_type, title) "
           "VALUES (1, ?, 'fever', '发烧就诊')", (T1[:10],))
db.commit()

# ---- 吸奶 ----
r = T._run_query_records({"record_type": "pumping", "days": 7}, db, 1)
recs = r.get("records") or []
rec = recs[0] if recs else {}
check("B1 吸奶查得到 1 条", r.get("success") is True and len(recs) == 1, str(r)[:160])
check("B2 裸秒字段已从读回路径消失（left_duration/right_duration）",
      "left_duration" not in rec and "right_duration" not in rec, str(sorted(rec))[:200])
check("B3 左侧 608 秒 → 「10分8秒」", rec.get("left_duration_seconds") == 608
      and rec.get("left_duration_text") == "10分8秒", str(rec.get("left_duration_text")))
check("B4 右侧 260 秒 → 「4分20秒」", rec.get("right_duration_seconds") == 260
      and rec.get("right_duration_text") == "4分20秒", str(rec.get("right_duration_text")))
check("B5 总时长 20 分钟带中文说法", rec.get("duration_text") == "20分钟", str(rec.get("duration_text")))
check("B6 吸奶方式 electric → 电动", rec.get("pump_type_text") == "电动", str(rec.get("pump_type_text")))

# ---- 如厕 ----
r = T._run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, db, 1)
by_type = {x.get("diaper_type"): x for x in (r.get("records") or [])}
check("B7 四种如厕类型都查到", set(by_type) == {"wet", "dirty", "both", "dry"}, str(sorted(by_type)))
check("B8 wet 小便 / dirty 大便 / both 大小便 / dry 干爽",
      [by_type[k].get("diaper_type_text") for k in ("wet", "dirty", "both", "dry")]
      == ["小便", "大便", "大小便", "干爽"],
      str([by_type[k].get("diaper_type_text") for k in ("wet", "dirty", "both", "dry")]))
check("B9 颜色 yellow/green 翻中文", by_type["dirty"].get("color_text") == "黄色"
      and by_type["both"].get("color_text") == "绿色",
      str([by_type["dirty"].get("color_text"), by_type["both"].get("color_text")]))
check("B10 臀部皮肤 rash/slight_red 翻中文", by_type["dirty"].get("skin_condition_text") == "红臀"
      and by_type["both"].get("skin_condition_text") == "轻微发红",
      str([by_type["dirty"].get("skin_condition_text"), by_type["both"].get("skin_condition_text")]))
check("B11 没填颜色/皮肤的行走径不产生空 text 键",
      "color_text" not in by_type["wet"] and "skin_condition_text" not in by_type["wet"],
      str(sorted(by_type["wet"])))

# ---- 睡眠 ----
r = T._run_query_records({"record_type": "sleep", "days": 7, "limit": 20}, db, 1)
sleep_rows = r.get("records") or []
check("B12 睡眠查得到 3 条", len(sleep_rows) == 3, str(len(sleep_rows)))
check("B13 睡眠质量 poor → 差 / good → 好",
      {x.get("sleep_quality"): x.get("sleep_quality_text") for x in sleep_rows}.get("poor") == "差"
      and {x.get("sleep_quality"): x.get("sleep_quality_text") for x in sleep_rows}.get("good") == "好",
      str([x.get("sleep_quality_text") for x in sleep_rows]))
naps = {x.get("is_nap"): x.get("is_nap_text") for x in sleep_rows}
check("B14 is_nap 三态分开说：1 白天小憩 / 0 夜间睡眠",
      naps.get(1) == "白天小憩" and naps.get(0) == "夜间睡眠", str(naps))
check("B15 is_nap=NULL 说「未判定」，不许说成夜间睡眠",
      "未判定" in (naps.get(None) or "") and naps.get(None) != "夜间睡眠", str(naps.get(None)))
check("B16 睡眠时长 45 分钟 → 45分钟 / 540 → 9小时",
      {x.get("duration_minutes"): x.get("duration_text") for x in sleep_rows}.get(45) == "45分钟"
      and {x.get("duration_minutes"): x.get("duration_text") for x in sleep_rows}.get(540) == "9小时",
      str([x.get("duration_text") for x in sleep_rows]))

# ---- 体温 ----
r = T._run_query_records({"record_type": "temperature", "days": 7, "limit": 20}, db, 1)
temp_rows = r.get("records") or []
tmap = {x.get("measure_method"): x for x in temp_rows}
check("B17 体温查得到 2 条", len(temp_rows) == 2, str(len(temp_rows)))
check("B18 测温部位 armpit 腋温 / ear 耳温",
      tmap.get("armpit", {}).get("measure_method_text") == "腋温"
      and tmap.get("ear", {}).get("measure_method_text") == "耳温",
      str([x.get("measure_method_text") for x in temp_rows]))
check("B19 is_fever 0/1 翻成「未达/达到该部位发烧阈值」",
      "未达" in (tmap.get("armpit", {}).get("is_fever_text") or "")
      and "达到" in (tmap.get("ear", {}).get("is_fever_text") or ""),
      str([x.get("is_fever_text") for x in temp_rows]))

# ---- 健康档案 ----
r = T._run_query_records({"record_type": "health", "days": 7, "limit": 20}, db, 1)
hmap = {x.get("record_type"): x.get("record_type_text") for x in (r.get("records") or [])}
check("B20 健康记录类型 routine → 常规体检 / fever → 发烧",
      hmap.get("routine") == "常规体检" and hmap.get("fever") == "发烧", str(hmap))

# ---- 不越界：别的类型不许混进这些键 ----
r = T._run_query_records({"record_type": "feeding", "days": 7}, db, 1)
check("B21 feeding 不带睡眠/如厕的 text 键",
      all(k not in ("sleep_quality_text", "diaper_type_text", "is_nap_text")
          for k in (r.get("records") or [{}])[0]), "feeding 无记录时不误判")

# ---------------------------------------------------------------------------
print("C. 负向对照：拆掉新逻辑必须退回改前的错")

# C1 复刻改前：pumping 不做转换 → 裸 left_duration 重现、608 会被当分钟
_orig_pump = T._pumping_row_for_ai
try:
    T._pumping_row_for_ai = lambda row: dict(row)
    r = T._run_query_records({"record_type": "pumping", "days": 7}, db, 1)
    rec = (r.get("records") or [{}])[0]
    check("C1 负向对照：拆掉转换后裸 left_duration=608 重现（就是改前的错）",
          rec.get("left_duration") == 608 and "left_duration_text" not in rec, str(sorted(rec))[:200])
finally:
    T._pumping_row_for_ai = _orig_pump

# C2 复刻改前：如厕不做转换 → both 原样外露，模型得自己猜它含不含大便
_orig_diaper = T._diaper_row_for_ai
try:
    T._diaper_row_for_ai = lambda row: dict(row)
    r = T._run_query_records({"record_type": "diaper", "days": 7, "limit": 20}, db, 1)
    texts = [x.get("diaper_type_text") for x in (r.get("records") or [])]
    check("C2 负向对照：拆掉转换后没有任何中文说法", all(t is None for t in texts), str(texts))
finally:
    T._diaper_row_for_ai = _orig_diaper

# C3 标签表被清空 → 英文码原样外露（证明 map 真在起作用，不是碰巧）
_sq = dict(T._SLEEP_QUALITY_TEXT)
try:
    T._SLEEP_QUALITY_TEXT.clear()
    T._SLEEP_QUALITY_TEXT["__none__"] = ""
    r = T._run_query_records({"record_type": "sleep", "days": 7, "limit": 20}, db, 1)
    texts = [x.get("sleep_quality_text") for x in (r.get("records") or [])]
    check("C3 负向对照：清空标签表后只剩英文码", "poor" in texts and "差" not in texts, str(texts))
finally:
    T._SLEEP_QUALITY_TEXT.clear()
    T._SLEEP_QUALITY_TEXT.update(_sq)

# C4 单位换算函数被抹掉 → 不再有「10分8秒」（说明是换算出来的，不是原样抄）
_orig_sec = T._seconds_text
try:
    T._seconds_text = lambda v: None
    r = T._run_query_records({"record_type": "pumping", "days": 7}, db, 1)
    rec = (r.get("records") or [{}])[0]
    check("C4 负向对照：抹掉换算后 *_text 为空但 *_seconds 仍是 608",
          rec.get("left_duration_text") is None and rec.get("left_duration_seconds") == 608,
          str(rec.get("left_duration_seconds")))
finally:
    T._seconds_text = _orig_sec

# C5 空值兜底：Old 记录的 is_fever 为 NULL 时不许替家长下「没发烧」的结论
# （列现在有 DEFAULT 0，所以要显式写 NULL —— 历史库在加列之前的老行就是这个形态）
db.execute("INSERT INTO temperature_records (baby_id, temperature, measure_time, measure_method, is_fever) "
           "VALUES (1, 37.0, ?, 'armpit', NULL)", (T2,))
db.commit()
r = T._run_query_records({"record_type": "temperature", "days": 7, "limit": 20}, db, 1)
nulls = [x for x in (r.get("records") or []) if x.get("is_fever") is None]
check("C5 is_fever=NULL 说「未判定」而不是「未达阈值」",
      bool(nulls) and nulls[0].get("is_fever_text") == "未判定", str(nulls[:1])[:200])

# ---------------------------------------------------------------------------
print("D. analyze_baby_data 的喂养分类也给中文（迭代 24）")

from blueprints.search import _ENUM_LABELS  # noqa: E402

check("D1 静态：analyze 返回里有 by_type_label",
      '"by_type_label": {' in SRC and "_FEEDING_TYPE_TEXT.get(t, t)" in SRC)
check("D2 喂养标签与 search._ENUM_LABELS['feeding_type'] 逐项一致",
      T._FEEDING_TYPE_TEXT == _ENUM_LABELS["feeding_type"],
      str(T._FEEDING_TYPE_TEXT))
check("D3 系统提示要求报喂养分类用 by_type_label",
      "feeding.by_type_label" in SP and "breast" in SP)

for ftype, amount in (("breast", 0), ("bottle", 120), ("bottle", 150), ("solid", 60),
                      ("mixed", 80), ("breastmilk", 100)):  # 最后一条是老库里的脏枚举
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount) VALUES (1, ?, ?, ?)",
               (T1, ftype, amount))
db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount) VALUES (1, ?, 'breast', 0)",
           (T2,))
db.commit()

r = T._run_analyze_baby_data({"days": 7}, db, 1)
lab = (r.get("feeding") or {}).get("by_type_label") or {}
raw = (r.get("feeding") or {}).get("by_type") or {}
check("D4 by_type_label 是中文名（母乳/配方奶/辅食/混合喂养）",
      lab.get("母乳") == 2 and lab.get("配方奶") == 2 and lab.get("辅食") == 1
      and lab.get("混合喂养") == 1, str(lab))
check("D5 英文键 by_type 保留，旧调用方不被改坏",
      raw.get("bottle") == 2 and raw.get("breast") == 2, str(raw))
check("D6 不认识的老值原键保留（breastmilk 不丢数据）", lab.get("breastmilk") == 1, str(lab))
check("D7 奶量仍只算奶（辅食 60 克不进 total_amount）",
      (r.get("feeding") or {}).get("total_amount") == 350.0,
      str((r.get("feeding") or {}).get("total_amount")))

_ff = dict(T._FEEDING_TYPE_TEXT)
try:
    T._FEEDING_TYPE_TEXT.clear()
    r = T._run_analyze_baby_data({"days": 7}, db, 1)
    lab2 = (r.get("feeding") or {}).get("by_type_label") or {}
    check("D8 负向对照：清空标签表后只剩英文键（说明映射真在起作用）",
          lab2.get("bottle") == 2 and "配方奶" not in lab2, str(lab2))
finally:
    T._FEEDING_TYPE_TEXT.clear()
    T._FEEDING_TYPE_TEXT.update(_ff)

db.close()
print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
