"""门禁：小萌查记录时「口语类型名」能对上表、「护理事件」带中文说法（迭代 22）

背景（改前错在哪）：
  ① 类型名只认英文枚举。`query_records` 收到家长口语就直接失败：
         record_type="尿布"  → {"error": "不支持的记录类型: 尿布"}
         record_type=""      → {"error": "不支持的记录类型: "}
     报错里既没有可选类型，也没有「别传家长原话」的提示——模型只能再猜一次，
     猜错第二次就变成「最近没有相关记录」这种答非所问。
  ② `query_records(care)` 把 `care_events.event_type` 的英文码原样交给模型：
     家长问「这周洗了几次澡」，模型看到 `event_type: "bath"` 得靠猜，
     `supplement`（营养补剂）还容易被当成喝水；而 `analyze_baby_data` 早就翻成中文了，
     同一条数据在两个工具里两种说法。

改后怎么对：
  · `_RECORD_TYPE_ALIASES` + `_normalize_record_type`：尿布→diaper、喂奶→feeding、
    体重→growth、吃药→medication、体检提醒→health_reminder…查询/修改/删除/建提醒四处共用；
  · `_record_type_error`：真不认识时给出 supported_types 与「别传家长原话」的 hint；
  · `_care_row_for_ai`：每行补 `event_type_text`（中文）、`amount_text`（含单位）、
    `substance_text`，与 feeding 的 *_text 同口径；
  · 结果里补 `count_by_type`（走 DB GROUP BY，不受 limit 截断影响），
    家长问「洗了几次澡」不用靠模型数行。

跑法：python verify_ai_record_type_and_care.py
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

TMP = tempfile.mkdtemp(prefix="babycare_ai_rtype_")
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

print("A. 静态：归一与护理中文化接线")
check("A1 口语别名表在位", "_RECORD_TYPE_ALIASES" in SRC and '"尿布": "diaper"' in SRC)
check("A2 _normalize_record_type 定义在位", "def _normalize_record_type(" in SRC)
check("A3 未知类型报错带可选清单", "def _record_type_error(" in SRC and '"supported_types": list(supported)' in SRC)
check("A4 查询/修改/删除/建提醒四处都走了归一",
      SRC.count("_normalize_record_type(") >= 5, SRC.count("_normalize_record_type("))
check("A5 护理行转换函数在位并接进查询", "def _care_row_for_ai(" in SRC
      and 'elif record_type == "care":' in SRC and "_care_row_for_ai(r) for r in records" in SRC)
check("A6 按类计数走 DB 分组", "GROUP BY event_type" in SRC and '"count_by_type"' in SRC)

# ---------------------------------------------------------------------------
print("B. 行为：真实 schema 上跑工具")

db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row
db.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (1, '测试宝宝', '2026-06-01', 'boy')")

now = datetime.datetime.now()
T1 = (now - datetime.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
T2 = (now - datetime.timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
T3 = (now - datetime.timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")

# 护理事件：洗澡 2 / 抚触 1 / 喝水 1 / 补剂 1
for et, ts in (("bath", T1), ("bath", T2), ("massage", T2), ("water", T3)):
    db.execute("INSERT INTO care_events (baby_id, event_type, start_time, duration_minutes) VALUES (1, ?, ?, 10)",
               (et, ts))
db.execute("INSERT INTO care_events (baby_id, event_type, start_time, amount, unit, substance) "
           "VALUES (1, 'supplement', ?, 1, '粒', 'D3')", (T3,))
# 尿布 2 条、体重 1 条、体温 1 条（用于改/删与「别张冠李戴」）
db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type) VALUES (1, ?, 'wet')", (T1,))
db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type) VALUES (1, ?, 'dirty')", (T2,))
db.execute("INSERT INTO growth_records (baby_id, record_date, weight, height) VALUES (1, ?, 7.2, 68.0)",
           (T2[:10],))
db.execute("INSERT INTO temperature_records (baby_id, temperature, measure_time) VALUES (1, 38.2, ?)", (T1,))
db.commit()

# B1 口语类型名直接可用
r = T._run_query_records({"record_type": "尿布"}, db, 1)
check("B1 「尿布」→ diaper 且查到 2 条",
      r.get("success") is True and r.get("record_type") == "diaper" and r.get("total_count") == 2, str(r)[:160])

r = T._run_query_records({"record_type": " Diaper "}, db, 1)
check("B2 大小写/空格不规整也能用", r.get("success") is True and r.get("record_type") == "diaper", str(r)[:120])

r = T._run_query_records({"record_type": "喂奶"}, db, 1)
check("B3 「喂奶」→ feeding（无记录也算查成功）", r.get("success") is True and r.get("record_type") == "feeding",
      str(r)[:120])

r = T._run_query_records({"record_type": {"type": "体温"}}, db, 1)
check("B4 record_type 被包成对象也能归一", r.get("success") is True and r.get("record_type") == "temperature",
      str(r)[:120])

# B5 护理事件带中文说法
r = T._run_query_records({"record_type": "洗澡", "limit": 20}, db, 1)
recs = r.get("records") or []
texts = [x.get("event_type_text") or "" for x in recs]
check("B5 care 查得到 5 条", r.get("record_type") == "care" and len(recs) == 5, str(len(recs)))
check("B6 每行都有中文说法（不是裸码）",
      all(t and t not in ("bath", "massage", "water", "supplement") for t in texts), str(texts))
check("B7 洗澡/抚触/喝水 都翻对", "洗澡" in texts and "抚触按摩" in texts and "喝水" in texts, str(texts))

sup = [x for x in recs if x.get("event_type_code") == "supplement"]
check("B8 补剂行带剂量与种类", bool(sup) and sup[0].get("amount_text") == "1 粒"
      and sup[0].get("substance_text") == "D3", str(sup[:1])[:200])

# B9 按类计数不受 limit 影响
r = T._run_query_records({"record_type": "care", "limit": 1}, db, 1)
cbt = r.get("count_by_type") or {}
check("B9 limit=1 时仍返回全量分类计数", len(r.get("records") or []) == 1
      and cbt.get("洗澡") == 2 and cbt.get("抚触按摩") == 1 and cbt.get("营养补剂") == 1, str(cbt))

# B10 修改走口语类型名
gid = db.execute("SELECT id FROM growth_records").fetchone()[0]
r = T._run_update_record({"record_type": "体重", "record_id": gid, "fields": {"weight_kg": 7.6}}, db, 1)
w = db.execute("SELECT weight FROM growth_records WHERE id = ?", (gid,)).fetchone()[0]
check("B10 「体重」→ growth 能改且真的落库", r.get("success") is True and abs(w - 7.6) < 1e-6, str(r)[:160])

# B11 删除走口语类型名
did = db.execute("SELECT id FROM diaper_records ORDER BY id LIMIT 1").fetchone()[0]
r = T._run_delete_record({"record_type": "尿布", "record_id": did, "confirm": True}, db, 1)
left = db.execute("SELECT COUNT(*) FROM diaper_records").fetchone()[0]
check("B11 「尿布」→ diaper 能删且真删掉", r.get("success") is True and left == 1, str(r)[:160])

# ---------------------------------------------------------------------------
print("C. 负向 / 边界：别把「猜错的」当「支持的」")

r = T._run_query_records({"record_type": "nappy"}, db, 1)
check("C1 真不认识时失败", r.get("success") is False, str(r)[:120])
check("C2 报错带可选类型清单", isinstance(r.get("supported_types"), list)
      and "diaper" in r["supported_types"] and "care" in r["supported_types"], str(r)[:160])
check("C3 报错给自救提示（别传原话）", "hint" in r and "原话" in (r.get("hint") or ""), str(r.get("hint")))

r = T._run_query_records({}, db, 1)
check("C4 空类型说「缺少 record_type」并给清单",
      r.get("success") is False and "缺少 record_type" in (r.get("error") or "")
      and isinstance(r.get("supported_types"), list), str(r)[:160])

# 猜错的类型不许改动任何数据
r = T._run_update_record({"record_type": "nappy", "record_id": gid, "fields": {"weight_kg": 9.9}}, db, 1)
w2 = db.execute("SELECT weight FROM growth_records WHERE id = ?", (gid,)).fetchone()[0]
check("C5 未知类型修改失败且数据没动", r.get("success") is False and abs(w2 - 7.6) < 1e-6, str(r)[:120])

did2 = db.execute("SELECT id FROM diaper_records ORDER BY id LIMIT 1").fetchone()[0]
r = T._run_delete_record({"record_type": "nappy", "record_id": did2, "confirm": True}, db, 1)
still = db.execute("SELECT COUNT(*) FROM diaper_records WHERE id = ?", (did2,)).fetchone()[0]
check("C6 未知类型删除失败且行还在", r.get("success") is False and still == 1, str(r)[:120])

# 「体温」不能落到 health 表（口径上一次就踩过）
r = T._run_query_records({"record_type": "体温"}, db, 1)
check("C7 「体温」走 temperature_records 而不是 health",
      r.get("time_field") == "measure_time" and r.get("total_count") == 1, str(r)[:160])

# 只有 care 才有分类计数，别的类型不许混进来
r = T._run_query_records({"record_type": "diaper"}, db, 1)
check("C8 非 care 类型不带 count_by_type", "count_by_type" not in r, str(list(r))[:120])

# 动态负向对照 ①：把归一拆掉，「尿布」必须重新变成失败（否则说明测的不是新逻辑）
_orig_norm = T._normalize_record_type
try:
    T._normalize_record_type = lambda v: str(v or "").strip().lower()
    r = T._run_query_records({"record_type": "尿布"}, db, 1)
    check("C9 负向对照：拆掉归一后「尿布」查不了", r.get("success") is False, str(r)[:120])
finally:
    T._normalize_record_type = _orig_norm

# 动态负向对照 ②：把护理行转换拆掉，模型又只能看到裸码
_orig_care = T._care_row_for_ai
try:
    T._care_row_for_ai = lambda row: dict(row)
    r = T._run_query_records({"record_type": "care", "limit": 20}, db, 1)
    texts = [x.get("event_type_text") for x in (r.get("records") or [])]
    check("C10 负向对照：拆掉转换后不再有中文说法", all(t is None for t in texts), str(texts))
finally:
    T._care_row_for_ai = _orig_care

db.close()
print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
