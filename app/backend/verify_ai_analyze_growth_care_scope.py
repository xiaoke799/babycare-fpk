"""门禁：小萌报生长数据要带单位与「称重当天月龄」，「上次洗澡」不能因为窗口外就说没记过（迭代 26）

背景（改前错在哪）：
  ① `analyze_baby_data` 的 `latest_growth` 把 `growth_records` 的一行原样丢给模型：
     `weight: 8.2`、`height: 70.5`、`head_circumference: 44.0`。
     · 没有单位：模型会把 8.2 公斤念成「8 斤多 / 16 斤」（差一倍），
       或者把 44.0 头围说成「44 厘米」以外的东西；
     · 没有「这次测量是几个月龄」：家长问「体重偏轻吗」，模型只能拿宝宝**现在**的
       月龄去套两个月前的旧测量谈百分位；早产儿更是完全没纠正月龄的概念。
  ② `care.last_time_by_type` 只从 `care_list` 里取最近一次，而 `care_list` 被
     `days` 窗口截断（默认 7 天）。10 天前洗的澡在窗口里不存在 → 工具什么都不给
     → 模型答「这几天没有洗澡记录」，家长听成「我没记过？明明记了」。
     而且键还是英文 `bath` / `water`，相对时间也得模型自己算。

改后怎么对：
  · 生长只暴露带单位的键 `weight_kg` / `height_cm` / `head_cm` 与家长说法
    `weight_text`（「8.20 公斤（约 16.4 斤）」）/ `height_text` / `head_text`，
    并给 `age_months_at_record`（按 `growth_utils.corrected_age_months`，
    早产儿自动用纠正月龄，与生长页百分位同一口径）、`age_corrected`、
    以及 `unit_note`（明说别把 8.2 公斤说成 8 斤）；
  · 照护的「最近一次」改成单查每个类型的 `MAX(start_time)`（全时段，不受窗口限制），
    另给 `last_text_by_type`（中文键 + 相对时间「12-17 04:28（2 小时前）」）与
    `last_time_scope`（次数只算窗口内、最近一次是全时段，别把窗口 0 次说成从来没记）。

跑法：python verify_ai_analyze_growth_care_scope.py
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

TMP = tempfile.mkdtemp(prefix="babycare_ai_growth_care_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

server.app.config["TESTING"] = True
server.init_db()
server._run_migrations()

import ai_engine  # noqa: E402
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
SRC_E = read("ai_engine.py")

print("A. 静态：单位/月龄与「全时段最近一次」的口径都在位")
check("A1 新增 _positive_float 并把脏值/0 当「没记」",
      "def _positive_float(" in SRC_T and "return v if v > 0 else None" in SRC_T)
check("A2 生长块只给带单位的键（weight_kg / height_cm / head_cm）",
      '"weight_kg": round(_gw, 2)' in SRC_T
      and '"height_cm": round(_gh, 1)' in SRC_T
      and '"head_cm": round(_ghd, 1)' in SRC_T)
check("A3 给了家长说法 *_text（公斤+斤 / 厘米）",
      '"weight_text": ("%.2f 公斤（约 %.1f 斤）"' in SRC_T
      and '"height_text": ("%.1f 厘米"' in SRC_T
      and '"head_text": ("%.1f 厘米"' in SRC_T)
check("A4 月龄取「称重那天」且走全站纠正月龄口径",
      "growth_utils.corrected_age_months(" in SRC_T
      and "_rec_date or None" in SRC_T
      and '"age_months_at_record"' in SRC_T)
check("A5 unit_note 明说别把公斤乘 2 / 说成 8 斤",
      "不要把 8.2 公斤说成「8 斤」" in SRC_T and "1 公斤 = 2 斤" in SRC_T)
check("A6 照护最近一次改成全时段 MAX(start_time) GROUP BY event_type",
      "MAX(start_time) AS last_time FROM care_events" in SRC_T
      and "GROUP BY event_type" in SRC_T)
check("A7 不再从窗口行里取最近一次（负向：旧分支回退即转红）",
      "if t not in care_last:" not in SRC_T)
check("A8 新增 last_text_by_type（中文键 + 相对时间）与 _last_care_text",
      "def _last_care_text(" in SRC_T and '"last_text_by_type"' in SRC_T)
check("A9 last_time_scope 说明了「次数算窗口、最近一次算全时段」",
      '"last_time_scope"' in SRC_T and "从来没记过" in SRC_T)
check("A10 工具描述交代了 weight_text / age_months_at_record / last_text_by_type",
      "weight_text" in SRC_T and "age_months_at_record" in SRC_T
      and "last_text_by_type" in SRC_T)
check("A11 SYSTEM_PROMPT 同步了生长单位与「上次照护」口径",
      "weight_kg" in ai_engine.SYSTEM_PROMPT
      and "age_months_at_record" in ai_engine.SYSTEM_PROMPT
      and "last_text_by_type" in ai_engine.SYSTEM_PROMPT)
check("A12 _ago_text 对未来时间不编「负几小时前」",
      "if secs < 0:" in SRC_T)

# ---------------------------------------------------------------------------
print("B. 行为：生长读回带单位与称重当天月龄")

db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row
now = datetime.datetime.now()


def ts(hours_ago):
    return (now - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


def d(days_ago):
    return (now - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%d")


def new_baby(name, born_days_ago, due_days_ago=None):
    db.execute("INSERT INTO babies (name, birthday, gender, due_date) VALUES (?,?,?,?)",
               (name, d(born_days_ago), "boy", d(due_days_ago) if due_days_ago is not None else None))
    return db.execute("SELECT id FROM babies ORDER BY id DESC LIMIT 1").fetchone()[0]


B1 = new_baby("足月", 200)
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height,
              head_circumference, bmi, note) VALUES (?,?,?,?,?,?,?)""",
           (B1, d(5), 8.2, 70.5, 44.0, 16.5, ""))

B2 = new_baby("早产", 150, 90)          # 生日 150 天前，预产期 60 天后 → 纠正月龄明显更小
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height,
              head_circumference) VALUES (?,?,?,?,?)""", (B2, d(10), 5.6, 58.0, 40.0))

B3 = new_baby("脏值", 100)              # 体重写成文本、身高 0、头围 NULL
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height,
              head_circumference) VALUES (?,?,?,?,?)""", (B3, d(3), "abc", 0, None))

B4 = new_baby("没量过", 40)             # 一条生长记录都没有
db.commit()

ctx = server.app.app_context()
ctx.push()
conn = server.get_db()

g1 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B1).get("latest_growth") or {}
check("B1 带 measurement 日期", g1.get("record_date") == d(5), g1.get("record_date"))
check("B2 带「称重当天」月龄（≈6.4）而不是现在的月龄",
      isinstance(g1.get("age_months_at_record"), (int, float))
      and 6.0 <= g1["age_months_at_record"] <= 6.6, g1.get("age_months_at_record"))
check("B3 足月不标纠正月龄", g1.get("age_corrected") is False, g1.get("age_corrected"))
check("B4 体重给了家长说法：8.20 公斤（约 16.4 斤）",
      g1.get("weight_text") == "8.20 公斤（约 16.4 斤）", g1.get("weight_text"))
check("B5 身高/头围是厘米说法", g1.get("height_text") == "70.5 厘米"
      and g1.get("head_text") == "44.0 厘米", (g1.get("height_text"), g1.get("head_text")))
check("B6 不再暴露无单位的裸键 weight / height / head_circumference（负向）",
      "weight" not in g1 and "height" not in g1 and "head_circumference" not in g1,
      sorted(g1.keys()))
check("B7 unit_note 提醒别把公斤当斤", "公斤" in (g1.get("unit_note") or "")
      and "weight_text" in (g1.get("unit_note") or ""), g1.get("unit_note"))

g2 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B2).get("latest_growth") or {}
check("B8 早产儿用纠正月龄并标注 age_corrected=true",
      g2.get("age_corrected") is True and g2.get("age_months_at_record") is not None
      and g2["age_months_at_record"] < 4.0, g2.get("age_months_at_record"))

g3 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B3).get("latest_growth") or {}
check("B9 脏值（文本体重 / 0 身高 / NULL 头围）一律当没记，且不炸",
      g3.get("weight_kg") is None and g3.get("height_cm") is None
      and g3.get("head_cm") is None and g3.get("weight_text") is None, g3)

g4 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B4).get("latest_growth")
check("B10 没有生长记录时 latest_growth 是 None（不是空字典冒充有数据）", g4 is None, g4)

# ---------------------------------------------------------------------------
print("C. 行为：照护的「上次xxx」看全时段，次数只看窗口")

_care_ts = {}
for et, hours, amt in (("bath", 240, None), ("water", 2, 120), ("massage", 72, None)):
    _care_ts[et] = ts(hours)
    db.execute("INSERT INTO care_events (baby_id, event_type, start_time, amount) VALUES (?,?,?,?)",
               (B1, et, _care_ts[et], amt))
db.commit()

care = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B1).get("care") or {}
check("C1 7 天窗口内的次数不含 10 天前那次洗澡（by_type 无 bath）",
      "bath" not in (care.get("by_type") or {}), care.get("by_type"))
check("C2 但 last_time_by_type 仍给出洗澡（改前这里什么都没有）",
      (care.get("last_time_by_type") or {}).get("bath", "").startswith(d(10)),
      care.get("last_time_by_type"))
check("C3 last_text_by_type 用中文键，且是 10 天前那次的日期",
      (care.get("last_text_by_type") or {}).get("洗澡", "").startswith(
          datetime.datetime.strptime(d(10), "%Y-%m-%d").strftime("%m-%d")),
      care.get("last_text_by_type"))
check("C4 「喝水」的相对时间是「2 小时前」",
      "2 小时前" in (care.get("last_text_by_type") or {}).get("喝水", ""),
      care.get("last_text_by_type"))
check("C5 抚触按摩也是中文键（不再 massage）", "massage" not in (care.get("last_text_by_type") or {}),
      care.get("last_text_by_type"))
check("C6 last_time_scope 明说次数算窗口、最近一次算全时段",
      "最近 7 天" in (care.get("last_time_scope") or "")
      and "全时段" in (care.get("last_time_scope") or ""), care.get("last_time_scope"))
check("C7 每个类型取的是 MAX(start_time)（喝水 2 小时前最新）",
      (care.get("last_time_by_type") or {}).get("water") == _care_ts["water"],
      (care.get("last_time_by_type"), _care_ts["water"]))

care30 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 30}, conn, B1).get("care") or {}
check("C8 days=30 时 10 天前的洗澡进入窗口计数（窗口参数仍然生效）",
      (care30.get("by_type") or {}).get("bath") == 1, care30.get("by_type"))

# ---------------------------------------------------------------------------
print("D. 负向对照：把实现改回旧口径，症状必须重现")


def old_growth_payload(row):
    """改前的写法：dict(growth_record) 原样给模型 —— 8.2 没有单位。"""
    return dict(row)


row = db.execute("SELECT * FROM growth_records WHERE baby_id = ?", (B1,)).fetchone()
old = old_growth_payload(row)
check("D1 旧写法吐出的就是无单位的 8.2 / 70.5（证明改动不可省）",
      old.get("weight") == 8.2 and "weight_text" not in old, old.get("weight"))
check("D2 旧写法没有月龄，模型只能用「现在」的月龄（新块有 age_months_at_record）",
      "age_months_at_record" not in old and g1.get("age_months_at_record") is not None)


def old_last_by_type(care_rows):
    """改前的写法：只从窗口行里挑最近一次。"""
    picked = {}
    for r in care_rows:
        picked.setdefault(r["event_type"], r["start_time"])
    return picked


window_rows = [dict(r) for r in db.execute(
    "SELECT * FROM care_events WHERE baby_id = ? AND start_time >= ? ORDER BY start_time DESC",
    (B1, (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d 00:00:00"))).fetchall()]
old_last = old_last_by_type(window_rows)
check("D3 旧写法在同一份数据上拿不到 bath（正是「这几天没洗澡」的来源）",
      "bath" not in old_last and "bath" in (care.get("last_time_by_type") or {}), old_last)
check("D4 源码里不再有「从窗口行兜底最近一次」的旧分支",
      "if t not in care_last:" not in SRC_T)
check("D5 「8.2 × 2 = 16.4 斤」的换算只出现在 weight_text 里，不在模型侧（负向）",
      '%.1f 斤' in SRC_T and "16.4" in g1.get("weight_text", ""))

check("D6 _ago_text：9 小时前 → 「9 小时前」；8 天前不编相对时间",
      T._ago_text(ts(9)) == "9 小时前" and T._ago_text(ts(24 * 8)) == "",
      (T._ago_text(ts(9)), T._ago_text(ts(24 * 8))))
check("D7 _last_care_text 解析不出来时只回原串、不吐空括号",
      T._last_care_text("乱写的时间") == "乱写的时间", T._last_care_text("乱写的时间"))

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
