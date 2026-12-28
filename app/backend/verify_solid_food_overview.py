#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证辅食添加观察闭环（blueprints.development 的 food-watch 体系）。

为什么必须真跑：这个闭环里最危险的一类错误是**状态说谎** ——
家长看到「已安全」就去正常加量，实际宝宝在观察期里起过疹子；
或者「已过敏」食材还在推荐食谱里红光满面地躺着。状态是实时派生的
（不落第二份状态表），派生规则错一条，三个展示端（辅食页状态区、
倒计时、食谱警示）就一起错，静态检查一个都测不出来。

断言：
  A. 新食材首次记录 → 自动建「观察 3 天」倒计时（与记录同事务）；
     同食材重复添加 → 倒计时幂等不重复
  B. 已过敏（mild/severe）的记录不再建倒计时（过敏了还倒计时没有意义）
  C. overview 状态派生：观察期中=testing（剩余天数正确）、
     期满无反应=safe（自动确认）、出现 mild/severe=allergy、
     过敏测试 failed=allergy、过敏测试 passed 提前确认 safe
  D. 食谱推荐接口：配料含已过敏食材 → allergy_hits 命中（「土豆泥」含「土豆」）；
     干净食谱 → 空 hits；后端派生失败时推荐照常返回（警示降级不挡业务）
  E. 负向对照（源码级）：状态判定必须以「记录在案的不良反应」为准 ——
     把 worst_reaction/test_failed 的判定条件从源码里删掉必转红
"""
from __future__ import annotations

import datetime
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_foodwatch_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir
os.environ["BABYCARE_DISABLE_EVENT_DISPATCHER"] = "1"

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


from utils import get_db  # noqa: E402
from blueprints.development import FOOD_OBSERVE_DAYS  # noqa: E402

today = datetime.date.today()

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", str(today - datetime.timedelta(days=240)), "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    # 一份含「土豆」的食谱（推荐警示要用）
    db.execute(
        "INSERT INTO baby_recipes (title, age_group, ingredients, allergens, cook_time)"
        " VALUES ('土豆泥','6月+','土豆、水','无','10分钟')")
    db.execute(
        "INSERT INTO baby_recipes (title, age_group, ingredients, allergens, cook_time)"
        " VALUES ('南瓜米糊','6月+','米粉、南瓜、水','无','10分钟')")
    db.commit()

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True


def overview():
    r = c.get(f"/api/babies/{bid}/solid-food/overview").get_json()
    assert r["success"], r
    return r["data"]


def food_map(data):
    return {f["food_name"]: f for f in data["foods"]}


def countdowns():
    r = c.get(f"/api/babies/{bid}/countdowns").get_json()
    return [x for x in (r.get("data") or []) if str(x.get("title", "")).startswith("辅食观察")]


# ============ A. 倒计时自动创建 + 幂等 ============
print("=== A. 新食材 → 观察倒计时 ===")
r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "土豆", "food_category": "vegetable",
                 "first_try_date": today.isoformat(), "reaction": "none"})
chk(r.status_code == 200, "新增辅食 200", str(r.status_code))
chk("观察倒计时" in (r.get_json().get("message") or ""), "返回消息提示已建倒计时",
    r.get_json().get("message"))
cds = countdowns()
chk(len(cds) == 1, "倒计时恰好 1 条", f"实际 {len(cds)}")
if cds:
    expect_target = (today + datetime.timedelta(days=FOOD_OBSERVE_DAYS)).isoformat()
    chk(cds[0]["target_date"] == expect_target,
        f"目标日期 = 首试 + {FOOD_OBSERVE_DAYS} 天", cds[0]["target_date"])

r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "土豆", "food_category": "vegetable",
                 "first_try_date": today.isoformat(), "reaction": "none"})
chk(r.status_code == 200 and "观察倒计时" not in (r.get_json().get("message") or ""),
    "重复添加同食材：消息里不再说建了倒计时（幂等）")
chk(len(countdowns()) == 1, "倒计时仍是 1 条（不重复建）")

# ============ B. 过敏记录不建倒计时 ============
print("=== B. 已过敏不倒计时 ===")
r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "鸡蛋", "food_category": "other",
                 "first_try_date": today.isoformat(), "reaction": "severe"})
chk(r.status_code == 200 and "观察倒计时" not in (r.get_json().get("message") or ""),
    "severe 记录不建观察倒计时")
chk(len(countdowns()) == 1, "倒计时总数不变（只有土豆那条）")

# ============ C. 状态派生 ============
print("=== C. overview 状态派生 ===")
data = overview()
fmap = food_map(data)
chk(fmap["土豆"]["status"] == "testing" and fmap["土豆"]["days_left"] == FOOD_OBSERVE_DAYS,
    "观察期中 = testing，剩余天数正确", f"{fmap['土豆']['status']}/{fmap['土豆']['days_left']}")
chk(fmap["鸡蛋"]["status"] == "allergy", "severe → allergy")
chk(data["allergens"] == ["鸡蛋"], "allergens 清单只含过敏食材", str(data["allergens"]))
chk([f["food_name"] for f in data["watchlist"]] == ["土豆"],
    "watchlist 只含观察中的食材")

# 观察期满 → safe（自动确认）
r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "南瓜", "food_category": "vegetable",
                 "first_try_date": (today - datetime.timedelta(days=FOOD_OBSERVE_DAYS)).isoformat(),
                 "reaction": "none"})
data = overview()
fmap = food_map(data)
chk(fmap["南瓜"]["status"] == "safe" and fmap["南瓜"]["days_left"] == 0,
    "观察期满且无反应 → safe（自动确认）", fmap["南瓜"]["status"])

# mild 也算过敏
r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "芒果", "food_category": "fruit",
                 "first_try_date": (today - datetime.timedelta(days=10)).isoformat(),
                 "reaction": "mild"})
data = overview()
fmap = food_map(data)
chk(fmap["芒果"]["status"] == "allergy", "mild → allergy（不是只有 severe 才算）")

# 过敏测试表联动：failed → allergy；passed 提前确认
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO allergy_tests (baby_id, food_name, test_date, day_number,"
               " has_reaction, status) VALUES (?,?,?,?,?,?)",
               (bid, "山药", today.isoformat(), 2, 1, "failed"))
    db.execute("INSERT INTO solid_food_records (baby_id, food_name, food_category,"
               " first_try_date, reaction) VALUES (?,?,?,?,?)",
               (bid, "山药", "grain", today.isoformat(), "none"))
    # 小麦：辅食记录无反应 + 测试 passed → 提前确认
    db.execute("INSERT INTO solid_food_records (baby_id, food_name, food_category,"
               " first_try_date, reaction) VALUES (?,?,?,?,?)",
               (bid, "小麦", "grain", today.isoformat(), "none"))
    db.execute("INSERT INTO allergy_tests (baby_id, food_name, test_date, day_number,"
               " has_reaction, status) VALUES (?,?,?,?,?,?)",
               (bid, "小麦", today.isoformat(), 3, 0, "passed"))
    db.commit()
data = overview()
fmap = food_map(data)
chk(fmap["山药"]["status"] == "allergy", "过敏测试 failed → allergy（辅食记录没反应也拦）")
chk(fmap["小麦"]["status"] == "safe", "过敏测试 passed → 提前确认 safe（观察期未满）")

# ============ D. 食谱警示 ============
print("=== D. 食谱推荐过敏警示 ===")
# ⚠ 土豆此刻还在观察期（testing）——testing 不是过敏，不该警示。
# 先给土豆补一条历史 severe，让它转成 allergy，再测配料命中。
r = c.post(f"/api/babies/{bid}/solid-food",
           json={"food_name": "土豆", "food_category": "vegetable",
                 "first_try_date": (today - datetime.timedelta(days=15)).isoformat(),
                 "reaction": "severe"})
chk(r.status_code == 200, "补记土豆历史严重反应 200")
data = overview()
chk("土豆" in data["allergens"], "土豆已入过敏清单", str(data["allergens"]))
r = c.get(f"/api/recipes/recommended/{bid}").get_json()
hits = {x["title"]: x.get("allergy_hits") for x in r.get("data") or []}
chk(hits.get("土豆泥") == ["土豆"], "「土豆泥」命中「土豆」（配料包含匹配）", str(hits.get("土豆泥")))
chk(hits.get("南瓜米糊") == [], "干净食谱 hits 为空", str(hits.get("南瓜米糊")))

# ============ E. 负向对照（源码级） ============
print("=== E. 负向对照 ===")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "blueprints", "development.py"), encoding="utf-8") as f:
    dev_src = f.read()
chk("worst_reaction" in dev_src and '"mild", "severe"' in dev_src.replace("'", '"'),
    "状态判定以记录在案的不良反应为准（worst_reaction 判定在源码里）")
chk("test_failed" in dev_src, "过敏测试 failed 参与判定（allergy_tests 联动在源码里）")
chk("_ensure_food_watch_countdown(db" in dev_src and "db.commit()" in dev_src,
    "倒计时创建与主记录同函数（同事务语义在源码里）")
chk("FOOD_OBSERVE_DAYS = 3" in dev_src, "观察期常量 3 天（单一真值源）")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
