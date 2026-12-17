"""门禁：小萌报「宝宝多大」和「发育达标吗」时，数字要有天、有单位、有中文说法（迭代 27）

背景（改前错在哪）：
  ① `query_baby_info` 的 baby 块只有整数 `age_months` 和裸 `gender`：
     · 2 个月 8 天的宝宝在模型嘴里就是「2 个月」，8 天凭空消失；
     · 家长问「宝宝多少天了」，模型只能自己拿生日减今天，跨月/月末出生容易差一两天；
     · 性别是 `boy` / `girl`，模型要么照念要么自己翻。
     更糟的是这个工具的描述一直写着「总喂养次数、总睡眠时长、总如厕次数」，
     而 `stats` 里只有 `sleep_count` 这类**条数**——家长问「一共睡了多久」，
     模型手里只有一个 12，最自然的答法就是「12 小时」。描述骗了模型一次，
     模型骗家长一次。
  ② `assess_growth` 把百分位算得很准，交给模型的却是裸数字：
     `{"weight": {"value": 8.2, "classification": "P15-P50", "z_score": -0.6,
                  "reference": {"p3": 7.2, "p15": 7.6, "p50": 8.3, "p85": 9.0, "p97": 9.6}}}`
     · `value` 没有单位：8.2 公斤被念成「8.2 斤」（差一倍）——与迭代 26 修掉的
       `latest_growth` 是同一个坑，只是换了个工具；
     · `reference` 五个裸数没单位、也没说哪个是中位数，模型自己拼「正常范围」
       时容易把 P3–P97 说成「正常区间」，或把 P15 当 P50；
     · `classification` 是内部符号（<P3 / P15-P50），照念家长听不懂。

改后怎么对：
  · `query_baby_info` 补 `age_text`（「2 个月 8 天」/「4 天」，走全站
    `growth_utils.age_months_days`）、`age_days`、`gender_text`（男/女/未设置），
    并加 `stats_note` 明说「stats 是记录条数，不是时长也不是奶量」，
    工具描述同步改掉「总睡眠时长」这句假承诺。
  · `assess_growth` 每个指标补 `unit` / `value_text`（「8.20 公斤（约 16.4 斤）」）、
    `percentile` / `percentile_text`（「第 31 百分位」）、`classification_text`
    （「第 15–50 百分位（正常）」）、`reference_text`（「同月龄同性别的参考：
    P3 7.20 / P50 8.30 / P97 9.60 公斤」），并去掉无单位的 `reference` 字典；
    顶层补 `sex_text`、`age_text`（测那天的实际年龄，区别于评估用 `age_months`）
    与 `unit_note`（别把公斤说成斤、P3–P97 不是「正常区间」、纠正月龄怎么说）。

跑法：python verify_ai_baby_info_growth_units.py
"""
import datetime
import io
import json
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

TMP = tempfile.mkdtemp(prefix="babycare_ai_babyinfo_units_")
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
import growth_utils  # noqa: E402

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

print("A. 静态：年龄/性别说法与百分位说法都在位")
check("A1 新增 _age_plain_text，口径走 growth_utils.age_months_days",
      "def _age_plain_text(" in SRC_T and "growth_utils.age_months_days(" in SRC_T)
check("A2 query_baby_info 返回 age_text / age_days / gender_text",
      '"age_text": _age_plain_text(birthday)' in SRC_T
      and '"age_days": age_days' in SRC_T
      and '"gender_text": _SEX_TEXT.get(sex, "未设置")' in SRC_T)
check("A3 stats_note 明说「记录条数不是时长/奶量」",
      '"stats_note"' in SRC_T and "不是时长、不是奶量" in SRC_T
      and "sleep_count=1 表示记了 1 条睡眠" in SRC_T)
check("A4 工具描述不再承诺「总睡眠时长」（负向：改回旧句子即转红）",
      "总睡眠时长" not in SRC_T and "stats 里全是**记录条数**" in SRC_T)
check("A5 _PERCENTILE_BAND_TEXT 覆盖六档 + unknown",
      '"<P3"' in SRC_T and '"P15-P50"' in SRC_T and '">P97"' in SRC_T
      and '"unknown": "无法判定"' in SRC_T)
check("A6 assess_growth 每个指标给 unit / value_text / percentile_text / classification_text / reference_text",
      '"unit": _GROWTH_METRIC_UNIT.get(metric, "")' in SRC_T
      and '"value_text": _growth_value_text(metric, value)' in SRC_T
      and '"percentile_text": pct_text' in SRC_T
      and '"classification_text": _PERCENTILE_BAND_TEXT.get(cls, cls)' in SRC_T
      and '"reference_text": _growth_reference_text(metric, ref)' in SRC_T)
check("A7 裸 reference 字典已去掉（负向：把 reference 加回来即转红）",
      '"reference": ref' not in SRC_T)
check("A8 value_text 体重带公斤+斤、身高头围带厘米",
      'return "%.2f 公斤（约 %.1f 斤）" % (value, value * 2)' in SRC_T
      and 'return "%.1f 厘米" % value' in SRC_T)
check("A9 顶层补 sex_text 与 age_text（测那天实际年龄）",
      '"sex_text": _SEX_TEXT.get(sex, sex)' in SRC_T
      and '"age_text": _age_plain_text(birthday, ref_date)' in SRC_T)
check("A10 unit_note 讲清公斤别当斤、P3–P97 不是「正常区间」、纠正月龄",
      "也不要把体重 8.2 公斤说成「8 斤」" in SRC_T
      and "不能说成「低于 P3 就不正常」" in SRC_T
      and "说发育进度时要讲「按纠正月龄」" in SRC_T)
check("A11 assess_growth 工具描述点名 value_text / classification_text",
      "value_text / classification_text" in SRC_T)
check("A12 percentile 掐到 1~99，不出现「第 0 百分位」",
      "max(1, min(99, int(round(pct))))" in SRC_T)

# ---------------------------------------------------------------------------
print("B. 行为：query_baby_info 的年龄与性别说法")


def minus_months(d, n):
    """日历月回退（月末回退到当月最后一天），用来造「整月龄」生日。"""
    y, m = d.year, d.month - n
    while m <= 0:
        m += 12
        y -= 1
    day = min(d.day, [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return datetime.date(y, m, day)


today = datetime.date.today()
db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row


def new_baby(name, birthday, gender="boy", due=None):
    db.execute("INSERT INTO babies (name, birthday, gender, due_date) VALUES (?,?,?,?)",
               (name, birthday, gender, due))
    return db.execute("SELECT id FROM babies ORDER BY id DESC LIMIT 1").fetchone()[0]


def ymd(d):
    return d.strftime("%Y-%m-%d")


# 2 个月 8 天：用「两个月前的那天再往前 8 天」，避免月末出生导致天数对不齐
B1 = new_baby("两月龄", ymd(minus_months(today - datetime.timedelta(days=8), 2)))
B2 = new_baby("四天", ymd(today - datetime.timedelta(days=4)))
B3 = new_baby("整三月", ymd(minus_months(today, 3)))
B4 = new_baby("女宝", ymd(today - datetime.timedelta(days=200)), "girl")
B5 = new_baby("性别未填", ymd(today - datetime.timedelta(days=100)), "other")
B6 = new_baby("没生日", "", "boy")
B7 = new_baby("生日在未来", ymd(today + datetime.timedelta(days=10)), "boy")
db.commit()

ctx = server.app.app_context()
ctx.push()
conn = server.get_db()

i1 = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B1)["baby"]
check("B1 2 个月 8 天 → age_text「2 个月 8 天」（旧口径只有「2 个月」）",
      i1.get("age_text") == "2 个月 8 天" and i1.get("age_months") == 2,
      (i1.get("age_text"), i1.get("age_months")))
_b1_birthday = db.execute("SELECT birthday FROM babies WHERE id = ?", (B1,)).fetchone()[0]
check("B2 age_days 与生日到今天的日历天数一致",
      i1.get("age_days") == growth_utils.calc_age_days(_b1_birthday, ymd(today)),
      (i1.get("age_days"), growth_utils.calc_age_days(_b1_birthday, ymd(today))))
i2 = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B2)["baby"]
check("B3 不满一个月只说「4 天」", i2.get("age_text") == "4 天" and i2.get("age_months") == 0,
      (i2.get("age_text"), i2.get("age_months")))
check("B4 age_days 是 4", i2.get("age_days") == 4, i2.get("age_days"))
i3 = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B3)["baby"]
check("B5 整三个月说「3 个月」，不拖「0 天」", i3.get("age_text") == "3 个月", i3.get("age_text"))
check("B6 性别翻成中文：boy→男 / girl→女",
      i1.get("gender_text") == "男" and T._TOOL_RUNNERS["query_baby_info"]({}, conn, B4)["baby"].get("gender_text") == "女",
      (i1.get("gender_text"),))
check("B7 性别填了别的值 → 「未设置」（不猜、不照念 other）",
      T._TOOL_RUNNERS["query_baby_info"]({}, conn, B5)["baby"].get("gender_text") == "未设置")
i6 = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B6)["baby"]
check("B8 生日为空：age_text / age_days 都是 None（不是「0 天」）",
      i6.get("age_text") is None and i6.get("age_days") is None, i6)
i7 = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B7)["baby"]
check("B9 生日在未来：不给负数年龄（负向：age_text 不能是「-10 天」）",
      i7.get("age_text") is None and i7.get("age_days") is None, i7)
full = T._TOOL_RUNNERS["query_baby_info"]({}, conn, B1)
check("B10 结果带 stats_note，明说条数不是时长",
      "记录条数" in (full.get("stats_note") or "") and "sleep_count" in (full.get("stats_note") or ""))

# ---------------------------------------------------------------------------
print("C. 行为：assess_growth 的单位与中文分档")

server._load_who_percentile_data()

# 6 月龄男童，7.9 公斤 / 68 厘米 / 43 厘米：都在 P50 附近，避免极端值把断言写脆
B8 = new_baby("六月龄", ymd(today - datetime.timedelta(days=183)), "boy")
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height,
              head_circumference, bmi) VALUES (?,?,?,?,?,?)""",
           (B8, ymd(today), 7.9, 68.0, 43.0, 17.1))
# 两个月前的一次，用来验增速单位
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height,
              head_circumference) VALUES (?,?,?,?,?)""",
           (B8, ymd(today - datetime.timedelta(days=60)), 6.6, 64.0, 42.0))
# 极轻：验证百分位掐到 1 而不是 0
B9 = new_baby("极轻", ymd(today - datetime.timedelta(days=183)), "boy")
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight) VALUES (?,?,?)""",
           (B9, ymd(today), 2.0))
# 早产：生日 150 天前、预产期 90 天前（比生日晚 60 天 = 早产约 8 周）
# ⚠ 预产期不能填「比生日晚 140 天以上」——那按 effective_age_basis 的规则
#   属于「明显不合法」，会被当未填、不纠正（迭代 26 也踩过这个）。
B10 = new_baby("早产", ymd(today - datetime.timedelta(days=150)), "boy",
               ymd(today - datetime.timedelta(days=90)))
db.execute("""INSERT INTO growth_records (baby_id, record_date, weight, height) VALUES (?,?,?,?)""",
           (B10, ymd(today), 5.6, 58.0))
db.commit()

g = T._TOOL_RUNNERS["assess_growth"]({}, conn, B8)
w = (g.get("percentiles") or {}).get("weight") or {}
h = (g.get("percentiles") or {}).get("height") or {}
check("C1 体重 value_text 是「7.90 公斤（约 15.8 斤）」",
      w.get("value_text") == "7.90 公斤（约 15.8 斤）", w.get("value_text"))
check("C2 身高 value_text 是「68.0 厘米」且 unit=厘米",
      h.get("value_text") == "68.0 厘米" and h.get("unit") == "厘米", (h.get("value_text"), h.get("unit")))
check("C3 体重 unit=公斤", w.get("unit") == "公斤", w.get("unit"))
check("C4 原始数值仍保留（模型要做比较），但单位只认 unit/value_text",
      w.get("value") == 7.9 and "公斤" in (w.get("value_text") or ""), w.get("value"))
check("C5 classification_text 是中文说法，不是 <P3 / P15-P50 符号",
      "百分位" in (w.get("classification_text") or "")
      and "<P3" not in (w.get("classification_text") or "")
      and "P15-P50" not in (w.get("classification_text") or ""), w.get("classification_text"))
check("C6 percentile_text 形如「第 N 百分位」",
      (w.get("percentile_text") or "").startswith("第 ") and (w.get("percentile_text") or "").endswith("百分位"),
      w.get("percentile_text"))
check("C7 reference_text 带三个锚点与单位",
      "P3" in (w.get("reference_text") or "") and "P50" in (w.get("reference_text") or "")
      and "公斤" in (w.get("reference_text") or ""), w.get("reference_text"))
check("C8 不再返回无单位的 reference 字典（负向）",
      "reference" not in w and "p3" not in w, sorted(w.keys()))
check("C9 sex_text 是「男」，不是 boy", g.get("sex_text") == "男", g.get("sex_text"))
check("C10 age_text 是测那天的实际年龄（「6 个月 …」），age_months 是评估用小数月龄",
      (g.get("age_text") or "").startswith("6 个月") and isinstance(g.get("age_months"), float),
      (g.get("age_text"), g.get("age_months")))
v = g.get("velocity") or {}
check("C11 增速给的是「克/天」，且注明跨度（多点最小二乘）",
      isinstance(v.get("weight_gain_g_per_day"), (int, float))
      and v.get("span_days") and "克/天" in (g.get("unit_note") or ""), v)
check("C12 unit_note 提醒别把公斤当斤 / P3–P97 不是正常区间",
      "8 斤" in (g.get("unit_note") or "") and "低于 P3 就不正常" in (g.get("unit_note") or ""))

g9 = T._TOOL_RUNNERS["assess_growth"]({}, conn, B9)
w9 = (g9.get("percentiles") or {}).get("weight") or {}
check("C13 极小体重：百分位掐到「第 1 百分位」而不是「第 0 百分位」",
      w9.get("percentile_text") == "第 1 百分位", w9.get("percentile_text"))
check("C14 极小体重仍标 <P3 的中文说法",
      "低于第 3 百分位" in (w9.get("classification_text") or ""), w9.get("classification_text"))

g10 = T._TOOL_RUNNERS["assess_growth"]({}, conn, B10)
check("C15 早产儿：age_corrected=true，评估月龄（纠正）小于实际月龄，age_text 仍说实际年龄",
      g10.get("age_corrected") is True
      and g10.get("age_months") < 4.0
      and (g10.get("age_text") or "").startswith("4 个月"),
      (g10.get("age_corrected"), g10.get("age_months"), g10.get("age_text")))

g11 = T._TOOL_RUNNERS["assess_growth"]({}, conn, B4)   # 只有生日，没有生长记录
check("C16 没有生长记录时明确报错，不编百分位",
      g11.get("success") is False and "生长记录" in (g11.get("error") or ""), g11.get("error"))

# ---------------------------------------------------------------------------
print("D. 负向对照：改回旧口径，症状必须重现")


def old_percentile_payload(value, ref):
    """改前的写法：value 裸数字 + classification 内部符号 + reference 裸数。"""
    return {
        "value": value,
        "classification": growth_utils.classify_percentile(value, ref),
        "z_score": growth_utils.z_score_approx(value, ref),
        "reference": dict(ref),
    }


db_ref = db.execute("SELECT age_in_days, p3, p15, p50, p85, p97 FROM who_weight_percentiles "
                    "WHERE sex = 'boy' ORDER BY age_in_days").fetchall()
ref_rows = [dict(r) for r in db_ref]
ref = growth_utils.interpolate_reference(ref_rows, g["age_in_days"], clamp=False)
old = old_percentile_payload(7.9, ref)
check("D1 旧写法在同一份数据上只给裸 7.9（没有单位，正是「7.9 斤」的来源）",
      old.get("value") == 7.9 and "value_text" not in old, old.get("value"))
check("D2 旧写法的 classification 是内部符号，家长听不懂",
      old.get("classification") in ("<P3", "P3-P15", "P15-P50", "P50-P85", "P85-P97", ">P97")
      and "百分位" not in old.get("classification", ""), old.get("classification"))
check("D3 旧写法的 reference 是五个裸数（没有单位、没有中位数标注）",
      isinstance(old.get("reference"), dict) and "公斤" not in json.dumps(old.get("reference")),
      sorted(old.get("reference") or {}))
check("D4 新写法同一份数据下每项都能直接念给家长（等单位、等 P50 锚点）",
      "公斤（约" in (w.get("value_text") or "")
      and "P50" in (w.get("reference_text") or "")
      and "公斤" in (w.get("reference_text") or ""))

check("D5 _age_plain_text：空生日 → None；乱写 → None；未来 → None",
      T._age_plain_text("") is None and T._age_plain_text("乱写") is None
      and T._age_plain_text(ymd(today + datetime.timedelta(days=5))) is None,
      (T._age_plain_text(""), T._age_plain_text("乱写")))
check("D6 _growth_reference_text 拿到 None/非字典时返回 None，不吐半截句子",
      T._growth_reference_text("weight", None) is None
      and T._growth_reference_text("weight", {"x": 1}) is None)
check("D7 「×2 斤」的换算只在 value_text / weight_text 里，别处不重复（负向：模型侧不算）",
      SRC_T.count('%.1f 斤') == 2, SRC_T.count('%.1f 斤'))
check("D8 query_baby_info 里没有「总睡眠时长」这类不存在的承诺",
      "总睡眠时长" not in SRC_T)

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
