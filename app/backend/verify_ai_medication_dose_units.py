"""门禁：小萌念用药剂量不能把「5ml」念成「5ml 毫克」，睡着的那一段不能静默不算时长（迭代 28）

背景（改前错在哪）：
  ① `medication_records` 把剂量拆成 `dosage` + `dosage_unit` 两列，而 `dosage_unit`
     的写入默认值是 `'mg'`：小萌确认卡（app.js 的 medication.save）把模型给的
     `dose` 原文塞进 `dosage`（「5ml」「半片」「1 滴」），`dosage_unit` 传空串，
     后端 `dosage_unit or 'mg'` 兜成 mg 落库。`query_records` 再把两列原样交给模型，
     于是它念「5ml，单位毫克」，或者把「半片」配成「半片毫克」——
     数字对、单位错，家长据此估下一次给药量会出事（与迭代 1/23「608 秒念成 608 分钟」同型）。
  ② `analyze_baby_data` 的 `sleep.total_hours` 用
     `sum(duration_minutes for r in sleep_list if r.get("duration_minutes"))` 求和，
     而「刚哄睡、只填了开始时间」的那条 `duration_minutes` 是 NULL（睡眠接口的
     end_time / duration 都是可选的）。它被静默跳过，`count` 却算进去了：
     家长问「今天一共睡了多久」，模型答「1 小时」，听着像孩子只睡了一段。

改后怎么对：
  · 新增 `_medication_row_for_ai`：先判断 `dosage` 文本里有没有自带单位，
    有就以它为准给 `dose_text`，并把 `dosage_unit` 标成「表默认值、别念」
    （`dose_unit_conflict` / `dose_note`）；没有才按单位表拼（mg→毫克，ml→毫升）。
    拉丁单位走 `(?<![a-z])…(?![a-z])` 边界，「grape」「Vitamin」不算剂量单位。
  · `query_records` 分派 medication → `_medication_row_for_ai`；
    medication / health 互加 `scope_note`（有数据时说明本表装什么）与
    `hint`（查空时指路），与迭代 16 的 health/checkup/temperature 同一套。
  · `analyze_baby_data.sleep` 增 `records_without_duration`，并在有条目没时长时给
    `duration_note`（几条没时长、其中几条还在睡、total_hours 不含它们）。

跑法：python verify_ai_medication_dose_units.py
"""
import datetime
import io
import os
import sqlite3
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

TMP = tempfile.mkdtemp(prefix="babycare_ai_med_dose_")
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


def read(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


SRC_T = read("ai_tools.py")

# ---------------------------------------------------------------------------
print("A. 静态：剂量单位归一与表域提示都在位")

check("A1 新增 _medication_row_for_ai 与单位表",
      "def _medication_row_for_ai(" in SRC_T and "_MEDICATION_UNIT_TEXT" in SRC_T)
check("A2 单位表把 mg/ml/g 翻成中文",
      '"mg": "毫克"' in SRC_T and '"ml": "毫升"' in SRC_T and '"g": "克"' in SRC_T)
check("A3 剂量文本里的单位用带边界的正则判断",
      "_DOSE_UNIT_IN_TEXT_RE" in SRC_T and "(?<![a-z])" in SRC_T and "(?![a-z])" in SRC_T)
check("A4 文本已带单位时先给 dose_text、再标冲突",
      '"dose_text"' in SRC_T and '"dose_unit_conflict"' in SRC_T and '"dose_note"' in SRC_T)
check("A5 query_records 分派 medication 到新 helper",
      'elif record_type == "medication":' in SRC_T
      and "records = [_medication_row_for_ai(r) for r in records]" in SRC_T)
check("A6 medication 有了查空指路（指向 health / query_reminders）",
      '"medication": ("用药记录里没有这条。' in SRC_T and "query_reminders" in SRC_T)
check("A7 medication 有了「本表装什么」的口径说明",
      '"medication": ("本表是「用药」页的吃药记录' in SRC_T)
check("A8 health 的口径说明指向 medication（有数据时也知道药在另一张表）",
      "问吃过的药，\"\n               \"改用 record_type=medication" in SRC_T
      or "改用 record_type=medication。" in SRC_T)
check("A9 工具描述交代了 dose_text / dose_unit_conflict",
      "dose_text" in SRC_T and "dose_unit_conflict 为 true" in SRC_T)
check("A10 analyze_baby_data 统计「没记时长」的睡眠条数",
      "sleep_no_duration" in SRC_T and "sleep_open" in SRC_T)
check("A11 sleep 块给出 records_without_duration 与 duration_note",
      '"records_without_duration"' in SRC_T and '"duration_note"' in SRC_T)
check("A12 负向：不再有无条件拼 dosage + unit 的旧写法",
      "dose = \"%s %s\" % (dosage, unit_text)" in SRC_T
      and "elif unit_text:" in SRC_T)

# ---------------------------------------------------------------------------
print("B. 行为：medication 读回的剂量说法")

db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row
now = datetime.datetime.now()


def ts(hours_ago):
    return (now - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


def d(days_ago):
    return (now - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%d")


def new_baby(name, born_days_ago):
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               (name, d(born_days_ago), "boy"))
    return db.execute("SELECT id FROM babies ORDER BY id DESC LIMIT 1").fetchone()[0]


B1 = new_baby("用药", 200)
MEDS = [
    # (药名, dosage, dosage_unit, 几小时前)  —— 前四条模拟小萌确认卡落库的形状
    ("布洛芬", "5ml", "mg", 2),
    ("对乙酰氨基酚", "5", "mg", 3),
    ("蒙脱石散", "半片", "mg", 4),
    ("维生素D", "", "mg", 5),
    ("益生菌", "0.5g", "", 6),
    ("D3", "1 滴", "mg", 7),
    ("铁剂", "维生素D", "IU", 8),
]
for name, dosage, unit, h in MEDS:
    db.execute("""INSERT INTO medication_records
                  (baby_id, medication_name, dosage, dosage_unit, measure_time,
                   next_dose_interval, next_dose_time, note)
                  VALUES (?,?,?,?,?,?,?,?)""",
               (B1, name, dosage, unit, ts(h), 0, "", ""))
db.commit()

res = T._TOOL_RUNNERS["query_records"]({"record_type": "medication", "days": 7}, db, B1)
check("B0 medication 查得回 %d 条" % len(MEDS), res.get("count") == len(MEDS), res.get("count"))
by_name = {}
for r in res.get("records") or []:
    by_name[r.get("medication_name")] = r


def rec(name):
    return by_name.get(name) or {}


check("B1 「5ml」+ 默认 mg → dose_text 就是「5ml」",
      rec("布洛芬").get("dose_text") == "5ml", rec("布洛芬").get("dose_text"))
check("B2 这条同时标出 dose_unit_conflict，且说明 mg 是默认值",
      rec("布洛芬").get("dose_unit_conflict") is True
      and "默认值" in (rec("布洛芬").get("dose_note") or ""), rec("布洛芬").get("dose_note"))
check("B3 纯数字剂量 + mg → 「5 毫克」",
      rec("对乙酰氨基酚").get("dose_text") == "5 毫克", rec("对乙酰氨基酚").get("dose_text"))
check("B4 「半片」不再被配成「半片毫克」",
      rec("蒙脱石散").get("dose_text") == "半片"
      and rec("蒙脱石散").get("dose_unit_conflict") is True,
      (rec("蒙脱石散").get("dose_text"), rec("蒙脱石散").get("dose_unit_conflict")))
check("B5 没填剂量时不给 dose_text（不编「0 毫克」）",
      "dose_text" not in rec("维生素D") and rec("维生素D").get("dosage_unit_text") == "毫克",
      rec("维生素D"))
check("B6 「0.5g」+ 空单位 → 原文照念、不标冲突",
      rec("益生菌").get("dose_text") == "0.5g"
      and "dose_unit_conflict" not in rec("益生菌"), rec("益生菌"))
check("B7 「1 滴」+ 默认 mg → 保留「1 滴」",
      rec("D3").get("dose_text") == "1 滴", rec("D3").get("dose_text"))
check("B8 「维生素D」+ IU → 「维生素D IU」（字母药名不算自带单位）",
      rec("铁剂").get("dose_text") == "维生素D IU", rec("铁剂").get("dose_text"))
check("B9 原始两列仍在（不动字段契约，前端/其它 prompt 不受影响）",
      rec("布洛芬").get("dosage") == "5ml" and rec("布洛芬").get("dosage_unit") == "mg",
      (rec("布洛芬").get("dosage"), rec("布洛芬").get("dosage_unit")))
check("B10 有数据时 medication 带 scope_note（本表装什么）",
      "用药" in (res.get("scope_note") or "")
      and "query_reminders" in (res.get("scope_note") or ""), res.get("scope_note"))

# ---------------------------------------------------------------------------
print("C. 行为：medication / health 查错表能自己纠回来")

B2 = new_baby("空药", 150)
empty_med = T._TOOL_RUNNERS["query_records"]({"record_type": "medication", "days": 7}, db, B2)
check("C1 medication 查空 → hint 指向 health",
      "health" in (empty_med.get("hint") or ""), empty_med.get("hint"))
check("C2 查空时不再叠加 scope_note（一次只说一段）",
      "scope_note" not in empty_med, empty_med.get("scope_note"))
check("C3 查空 hint 也指向 query_reminders（吃药提醒 ≠ 吃药记录）",
      "query_reminders" in (empty_med.get("hint") or ""), empty_med.get("hint"))

db.execute("""INSERT INTO health_records (baby_id, record_date, record_type, title,
              symptom, medication, note) VALUES (?,?,?,?,?,?,?)""",
           (B2, d(1), "fever", "发烧就诊", "夜间发热 38.5", "布洛芬 5ml", ""))
db.commit()
health_res = T._TOOL_RUNNERS["query_records"]({"record_type": "health", "days": 7}, db, B2)
check("C4 health 有数据 → scope_note 明确「问吃过的药改查 medication」",
      "record_type=medication" in (health_res.get("scope_note") or ""),
      health_res.get("scope_note"))
check("C5 health 仍带 record_type_text（迭代 23 的口径没被这次改动碰掉）",
      "发烧就诊" in str(health_res.get("records")),
      (health_res.get("records") or [{}])[0].get("record_type_text"))

B3 = new_baby("空档案", 120)
empty_health = T._TOOL_RUNNERS["query_records"]({"record_type": "health", "days": 7}, db, B3)
check("C6 health 查空 → hint 仍指 checkup / temperature（旧指路没丢）",
      "checkup" in (empty_health.get("hint") or "")
      and "temperature" in (empty_health.get("hint") or ""), empty_health.get("hint"))
bad = T._TOOL_RUNNERS["query_records"]({"record_type": "不存在的类型xyz"}, db, B1)
check("C7 不认识的 record_type 仍报错并列出 medication（回归）",
      bad.get("success") is False and "medication" in (bad.get("supported_types") or []),
      bad.get("supported_types"))
check("C8 medication 的 time_scope 走同一自然日窗口（迭代 29 改口径）",
      "近 7 个日历日" in (res.get("time_scope") or ""), res.get("time_scope"))

# ---------------------------------------------------------------------------
print("D. 行为：没记时长的睡眠不能静默不计入时长")

B4 = new_baby("睡眠", 300)
# 一条完整睡眠（90 分钟）+ 一条刚哄睡只有开始时间（duration NULL）
db.execute("""INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes,
              sleep_quality, is_nap, note, author) VALUES (?,?,?,?,?,?,?,?)""",
           (B4, ts(6), ts(4.5), 90, "good", 1, "", ""))
db.execute("""INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes,
              sleep_quality, is_nap, note, author) VALUES (?,?,?,?,?,?,?,?)""",
           (B4, ts(1), None, None, "normal", 1, "", ""))
db.commit()
ana = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, db, B4)
sleep = ana.get("sleep") or {}
check("D1 count 含「刚哄睡」那一条（2 段）", sleep.get("count") == 2, sleep.get("count"))
check("D2 total_hours 只认真算得出来的 90 分钟（1.5 小时）",
      sleep.get("total_hours") == 1.5, sleep.get("total_hours"))
check("D3 records_without_duration 标出 1 条",
      sleep.get("records_without_duration") == 1, sleep.get("records_without_duration"))
check("D4 duration_note 说明「1 条还在睡/没填结束时间、没算进 total_hours」",
      "还在睡" in (sleep.get("duration_note") or "")
      and "total_hours" in (sleep.get("duration_note") or ""), sleep.get("duration_note"))
check("D5 睡眠拆分没被影响（nap 仍是 2 段）",
      (sleep.get("nap") or {}).get("count") == 2, sleep.get("nap"))

B5 = new_baby("齐全", 300)
db.execute("""INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes,
              sleep_quality, is_nap, note, author) VALUES (?,?,?,?,?,?,?,?)""",
           (B5, ts(8), ts(7), 60, "good", 0, "", ""))
db.commit()
sleep2 = (T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, db, B5).get("sleep") or {})
check("D6 全部有时长时 records_without_duration=0、不出现 duration_note",
      sleep2.get("records_without_duration") == 0 and "duration_note" not in sleep2, sleep2)

# ---------------------------------------------------------------------------
print("E. 负向对照：把实现改回旧口径，症状必须重现")


def old_med_row(row):
    """改前的写法：dict(medication_record) 原样给模型 —— dosage + dosage_unit 并存。"""
    return dict(row)


raw = db.execute("SELECT * FROM medication_records WHERE baby_id = ? AND medication_name = ?",
                 (B1, "布洛芬")).fetchone()
old = old_med_row(raw)
check("E1 旧写法同一行上没有 dose_text、只有裸的 dosage/dosage_unit（证明改动不可省）",
      "dose_text" not in old and old.get("dosage") == "5ml" and old.get("dosage_unit") == "mg",
      old)


def old_join(row):
    """改前的模型侧拼法：dosage + dosage_unit 直接连起来念。"""
    return "%s %s" % (row.get("dosage") or "", row.get("dosage_unit") or "")


check("E2 旧拼法产出的就是「5ml mg」（错在单位，不在数字）",
      old_join(old).strip() == "5ml mg", old_join(old))
check("E3 E1 那行新读法不再给出两个单位并存的念法",
      rec("布洛芬").get("dose_text") == "5ml" and "mg" not in rec("布洛芬").get("dose_text"),
      rec("布洛芬").get("dose_text"))
check("E4 单位正则不把「5」当成自带单位",
      T._dose_text_has_unit("5") is False)
check("E5 单位正则不把词中字母当单位（grape / Vitamin）",
      T._dose_text_has_unit("grape") is False and T._dose_text_has_unit("Vitamin") is False,
      (T._dose_text_has_unit("grape"), T._dose_text_has_unit("Vitamin")))
check("E6 单位正则认大小写与非数字开头的（5MG / 半片 / 1 滴）",
      T._dose_text_has_unit("5MG") is True and T._dose_text_has_unit("半片") is True
      and T._dose_text_has_unit("1 滴") is True)
check("E7 旧的 sleep 求和写法在同一份数据上就是少算一段",
      round(sum((r.get("duration_minutes") or 0) for r in
                [dict(x) for x in db.execute(
                    "SELECT * FROM sleep_records WHERE baby_id = ?", (B4,)).fetchall()]
                if r.get("duration_minutes")) / 60, 1) == 1.5
      and sleep.get("count") == 2)
check("E8 查空 hint 表正好这 4 类（health / checkup / temperature / medication），不多塞不乱指路",
      set(T._EMPTY_HINT_BY_TYPE) == {"health", "checkup", "temperature", "medication"},
      sorted(T._EMPTY_HINT_BY_TYPE))

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
