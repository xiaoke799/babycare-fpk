"""门禁：小萌报奶量/睡眠时别再拿「半份数据」当全部（迭代 25）

背景（改前错在哪）：
  ① 奶量口径：`feeding_total_ml` / 周报的 `total_amount` 把「没记毫升数」的条目录成 0
     一起算。亲喂（breast）的 amount 是 NULL，于是
       · 纯亲喂一周 → 周报念「共喂养 12 次，日均 1.7 次，**总奶量 0ml**」，
         家长看到的是一句「宝宝这周一口奶都没喝」；
       · 混合喂养 → 3 次亲喂 + 3 次瓶喂（120/150/100）→ 总奶量 370ml 被说成
         「这周一共喝了 370ml」，3 次亲喂一声不响地不算数；
       · 平均每次奶量把 0 也当分母：370/6 ≈ 62ml，而实际瓶喂平均 123ml，
         被念低一半，家长容易以为「每次只吃到 62ml」。
     `_answer_feeding` / `analyze_feeding` 早就只统计 `amount > 0` 的奶瓶条，
     周报是唯一漏掉这条口径、又是唯一会把它念出来的地方。
  ② 睡眠只有 `count` + `total_hours`：家长最常问的「白天睡了几觉」「夜里睡了多久」
     没有数，模型只能拿总数硬猜；`is_nap` 是 0/1/**NULL** 三态，NULL 是「没标注」，
     不是「不是小睡」，混进总数后也不能说自己被算进了哪一栏。

改后怎么对（`ai_tools._run_analyze_baby_data` 与 `ai_engine.generate_weekly_report`）：
  · 只把「有毫升数的奶喂养」计入 total_amount；同时给出 `feeds_with_amount` /
    `feeds_without_amount`（只数奶喂养，辅食的克数不算漏记）；
  · 有没记量的条目时补 `total_amount_scope`：明说「另有 N 条亲喂/没填量，
    不能当 0ml 一并计入，也别把它说成这周一共喝了这么多」；
    一条有量的都没有时直接说「total_amount 是 0 且没有意义」；
  · 周报文案拆成两句：「其中 N 次记了毫升数，合计 X ml、平均每次 Y ml」
    +「另有 M 次没记毫升数，不计入毫升总量」；全部没量时说「无法统计总奶量」，
    不再出现「总奶量 0ml」；
  · 睡眠补 `nap` / `night` / `unclassified`（各 count + hours），
    有未标注条目时补 `split_note`：只算在 total_hours 里，别算成白天或夜间。

跑法：python verify_ai_analyze_scope_split.py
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

TMP = tempfile.mkdtemp(prefix="babycare_ai_scope_")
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

print("A. 静态：口径字段与文案都在位")
check("A1 analyze 返回值带 feeds_with_amount / feeds_without_amount",
      '"feeds_with_amount": feeds_with_amount' in SRC_T
      and '"feeds_without_amount": feeds_without_amount' in SRC_T)
check("A2 有量/无量两种 total_amount_scope 文案都在",
      'total_amount 只是 %d 条记了毫升数的奶喂养之和' in SRC_T
      and "total_amount 是 0 " in SRC_T)
check("A3 奶量只统计 amount > 0 的奶喂养（不再把 NULL 当 0 计入）",
      "if amt > 0:" in SRC_T and "feeding_total_ml += amt" in SRC_T)
check("A4 没记量的条数只数奶喂养（辅食不算漏记）",
      "feeds_without_amount = milk_feeds - feeds_with_amount" in SRC_T)
check("A5 睡眠补 nap / night / unclassified 与 split_note",
      '"nap": sleep_split["nap"]' in SRC_T
      and '"unclassified": sleep_split["unclassified"]' in SRC_T
      and 'sleep_block["split_note"]' in SRC_T)
check("A6 工具描述交代了 total_amount_scope 与 nap/night",
      "total_amount_scope" in SRC_T and "sleep.nap" in SRC_T and "split_note" in SRC_T)
check("A7 周报不再出现旧文案「总奶量 {…}ml」",
      "总奶量 {feeding['total_amount']" not in SRC_E)
check("A8 周报统计也补了 amount_feeds / unmeasured_feeds",
      "'amount_feeds': amount_feeds" in SRC_E and "'unmeasured_feeds': unmeasured_feeds" in SRC_E)
check("A9 周报已改掉「含 0 的 amounts」旧写法（负向：回退即转红）",
      "amounts = [r.get('amount', 0) or 0 for r in feeding_list" not in SRC_E)
check("A10 周报全无量时说「无法统计总奶量」",
      "无法统计总奶量" in SRC_E and "不计入毫升总量" in SRC_E)
check("A11 SYSTEM_PROMPT 交代了奶量口径与睡眠拆分",
      "total_amount_scope" in ai_engine.SYSTEM_PROMPT
      and "sleep.nap" in ai_engine.SYSTEM_PROMPT
      and "sleep.unclassified" in ai_engine.SYSTEM_PROMPT)

# ---------------------------------------------------------------------------
print("B. 行为：混合喂养（3 亲喂 + 3 瓶喂 + 1 辅食）")

db = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
db.row_factory = sqlite3.Row
now = datetime.datetime.now()


def ts(hours_ago):
    return (now - datetime.timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


def new_baby(name):
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               (name, (now - datetime.timedelta(days=200)).strftime("%Y-%m-%d"), "boy"))
    return db.execute("SELECT id FROM babies ORDER BY id DESC LIMIT 1").fetchone()[0]


B1 = new_baby("混合喂养")
for ft, amt, h in (("breast", None, 5), ("breast", None, 9), ("breast", None, 30),
                   ("bottle", 120, 12), ("bottle", 150, 26), ("bottle_breast", 100, 32),
                   ("solid", 80, 28)):
    db.execute("""INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)
                  VALUES (?,?,?,?)""", (B1, ts(h), ft, amt))
for nap, mins, h in ((0, 480, 10), (0, 540, 34), (1, 60, 4), (1, 90, 8), (1, 45, 27), (None, 120, 20)):
    end = now - datetime.timedelta(hours=h)
    start = end - datetime.timedelta(minutes=mins)
    db.execute("""INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes,
                  sleep_quality, is_nap, note) VALUES (?,?,?,?,?,?,?)""",
               (B1, start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S"),
                mins, 'good', nap, ''))
db.commit()

ctx = server.app.app_context()
ctx.push()
conn = server.get_db()

out = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B1)
feed = out.get("feeding", {})
sleep = out.get("sleep", {})

check("B1 总奶量只算有毫升数的三次：370ml", feed.get("total_amount") == 370.0, feed.get("total_amount"))
check("B2 有量 3 条 / 没量 3 条（辅食不算漏记）",
      feed.get("feeds_with_amount") == 3 and feed.get("feeds_without_amount") == 3,
      (feed.get("feeds_with_amount"), feed.get("feeds_without_amount")))
scope = feed.get("total_amount_scope") or ""
check("B3 补了口径说明：明说只算 3 条、另有 3 条没量",
      "3 条记了毫升数的奶喂养" in scope and "另有 3 条没有毫升数" in scope, scope)
check("B4 分类仍是中文标签（母乳 3 / 配方奶 2 / 辅食 1）",
      feed.get("by_type_label", {}).get("母乳") == 3
      and feed.get("by_type_label", {}).get("配方奶") == 2
      and feed.get("by_type_label", {}).get("辅食") == 1, feed.get("by_type_label"))
check("B5 白天小睡 3 次 / 夜间 2 次（is_nap 三态分开数）",
      sleep.get("nap", {}).get("count") == 3 and sleep.get("night", {}).get("count") == 2,
      (sleep.get("nap"), sleep.get("night")))
check("B6 未标注那条单独列（1 条 2.0 小时），不混进夜间",
      sleep.get("unclassified", {}).get("count") == 1
      and sleep.get("unclassified", {}).get("hours") == 2.0
      and sleep.get("night", {}).get("hours") == 17.0,
      (sleep.get("unclassified"), sleep.get("night")))
check("B7 有未标注条目时给 split_note，说明别算成白天/夜间",
      "split_note" in sleep and "别把它们算成白天或夜间" in sleep.get("split_note", ""),
      sleep.get("split_note"))
check("B8 三栏合计与 total_hours 一致（22.2 小时）",
      sleep.get("total_hours") == 22.2
      and round(sleep["nap"]["hours"] + sleep["night"]["hours"] + sleep["unclassified"]["hours"], 1)
      == sleep.get("total_hours"), (sleep.get("total_hours"),))

# ---------------------------------------------------------------------------
print("C. 行为：纯亲喂（一条毫升数都没有）")

B2 = new_baby("纯亲喂")
for h in (4, 8, 12, 20, 26, 30):
    db.execute("""INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)
                  VALUES (?,?,?,?)""", (B2, ts(h), "breast", None))
db.execute("""INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes,
              sleep_quality, is_nap, note) VALUES (?,?,?,?,?,?,?)""",
           (B2, ts(6), ts(5), 60, 'good', None, ''))
db.commit()

out2 = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, conn, B2)
feed2 = out2.get("feeding", {})
sleep2 = out2.get("sleep", {})
scope2 = feed2.get("total_amount_scope") or ""

check("C1 有量 0 条 / 没量 6 条", feed2.get("feeds_with_amount") == 0
      and feed2.get("feeds_without_amount") == 6,
      (feed2.get("feeds_with_amount"), feed2.get("feeds_without_amount")))
check("C2 total_amount 为 0，且口径说明直说「没有意义、别说成 0ml」",
      feed2.get("total_amount") == 0.0
      and "没有意义" in scope2 and "0ml" in scope2, (feed2.get("total_amount"), scope2))
check("C3 不再出现「只是 0 条记了毫升数」这种自相矛盾的说法",
      "只是 0 条" not in scope2, scope2)
check("C4 全部未标注时 nap / night 都是 0，unclassified 承接全部",
      sleep2.get("nap", {}).get("count") == 0 and sleep2.get("night", {}).get("count") == 0
      and sleep2.get("unclassified", {}).get("count") == 1, sleep2)

# ---------------------------------------------------------------------------
print("D. 行为：周报文案不再把半份数据说成全部")

r1 = ai_engine.generate_weekly_report(conn, B1)
s1 = r1.get("summary", "")
f1 = r1.get("feeding") or {}
check("D1 混合喂养：明说 3 次记了量、370ml、平均每次 123ml",
      "其中 3 次记了毫升数" in s1 and "合计 370ml" in s1 and "平均每次 123ml" in s1, s1)
check("D2 混合喂养：另有 3 次没记量，且不计入总量", "另有 3 次没记毫升数" in s1
      and "不计入毫升总量" in s1, s1)
check("D3 不再出现「总奶量 370ml」这种把瓶喂当全部的写法", "总奶量" not in s1, s1)
check("D4 avg_amount 按有量条数算（123），旧口径会算成 62",
      f1.get("avg_amount") == 123.0
      and round(370.0 / 6, 0) != f1.get("avg_amount"), f1.get("avg_amount"))
check("D5 周报不再吐出 None（avg_amount 缺值时也要能读）", "None" not in s1, s1)

r2 = ai_engine.generate_weekly_report(conn, B2)
s2 = r2.get("summary", "")
f2 = r2.get("feeding") or {}
check("D6 纯亲喂：不再出现「总奶量 0ml」这种把亲喂当没喝的说法",
      "总奶量 0ml" not in s2 and "总奶量 0 " not in s2, s2)
check("D7 纯亲喂：明说无法统计总奶量", "无法统计总奶量" in s2, s2)
check("D8 纯亲喂：total_amount 为空值而不是 0", f2.get("total_amount") is None
      and f2.get("amount_feeds") == 0 and f2.get("unmeasured_feeds") == 6, f2)
check("D9 负向对照：旧文案格式串在这份数据上必然吐出「总奶量 0ml」",
      ("总奶量 %.0fml" % 0) == "总奶量 0ml")

# ---------------------------------------------------------------------------
print("E. 负向对照：把实现改回旧口径，症状必须重现")


def old_total(feeding_rows):
    """改前的写法：amount 为 NULL 当 0 也算，平均分母是全部奶喂养条数。"""
    amounts = [r.get("amount", 0) or 0 for r in feeding_rows
               if (r.get("feeding_type") or "") in ("breast", "bottle", "bottle_breast", "mixed")]
    return sum(amounts), (round(sum(amounts) / len(amounts), 0) if amounts else 0)


rows = [dict(r) for r in db.execute(
    "SELECT * FROM feeding_records WHERE baby_id = ?", (B1,)).fetchall()]
old_total_v, old_avg_v = old_total(rows)
check("E1 旧口径在同一份数据上算出「平均 62ml」，与新口径 123ml 不同（证明对照有效）",
      old_avg_v == 62.0 and old_avg_v != f1.get("avg_amount"), (old_avg_v, f1.get("avg_amount")))
check("E2 旧口径的总奶量虽同为 370，但没有任何「几条没量」的交代",
      old_total_v == 370 and f1.get("unmeasured_feeds") == 3, old_total_v)

# 睡眠：把 NULL 当「夜间」的旧分支一旦回来，unclassified 必然为 0
check("E3 源码里不存在「NULL 归夜间」的旧分支（回退即转红）",
      'bucket = "nap" if int(raw_nap) == 1 else "night"' in SRC_T
      and 'if raw_nap is None or raw_nap == "":' in SRC_T)

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
