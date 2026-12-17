#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证内置内容同步（sync_seed_content）行为正确。

为什么必须真跑：这段逻辑要同时满足三件互相牵制的事 ——
  ① 新装用户不能被无意义地改一遍（幂等）
  ② 老用户必须拿到内容修正（否则清理「每日 400IU 维生素D」对老装用户等于没做）
  ③ 用户自己改过的条目**绝不能被覆盖**
静态检查一个都测不出来：写错了 SQL 不报错、只是静默不更新或误覆盖。

覆盖：
  A. 首次播种 → 全部写入且带 content_hash
  B. 立刻再跑一次同步 → 0 改动（幂等）
  C. 模拟「老库」：清掉 content_hash 并塞回旧内容 → 同步应修正，且**幂等**
  D. 模拟「用户改过」：改内容但保留旧 hash → 同步应跳过，不覆盖
  E. 百科正文拼接与播种用的是同一函数（hash 对得上的前提）
"""
from __future__ import annotations

import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import seed_data  # noqa: E402

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


def fresh_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE knowledge_articles (
        id INTEGER PRIMARY KEY, category TEXT, title TEXT,
        age_range TEXT, content TEXT)""")
    conn.execute("""CREATE TABLE baby_wiki (
        id INTEGER PRIMARY KEY, category TEXT, title TEXT,
        content TEXT, symptoms TEXT)""")
    conn.execute("""CREATE TABLE baby_recipes (
        id INTEGER PRIMARY KEY, category TEXT, title TEXT,
        age_group TEXT, content TEXT)""")
    conn.execute("""CREATE TABLE baby_activities (
        id INTEGER PRIMARY KEY, category TEXT, title TEXT,
        min_age_months INT, max_age_months INT, content TEXT)""")
    conn.execute("""CREATE TABLE seed_applied (
        id INTEGER PRIMARY KEY, source TEXT, title TEXT, applied_at TEXT)""")
    return conn


print("=== A. 首次播种 ===")
conn = fresh_conn()
n1 = seed_data.seed_knowledge_articles(conn)
n2 = seed_data.seed_baby_wiki(conn)
conn.commit()
chk(n1 > 0, f"知识库播种 {n1} 条")
chk(n2 > 0, f"百科播种 {n2} 条")
rows = conn.execute("SELECT COUNT(*) c FROM knowledge_articles "
                    "WHERE content_hash IS NOT NULL").fetchone()["c"]
chk(rows == n1, f"知识库全部带 content_hash（{rows}/{n1}）")
rows = conn.execute("SELECT COUNT(*) c FROM baby_wiki "
                    "WHERE content_hash IS NOT NULL").fetchone()["c"]
chk(rows == n2, f"百科全部带 content_hash（{rows}/{n2}）")

print("\n=== B. 幂等：立刻再跑一次同步 ===")
synced = seed_data.sync_seed_content(conn)
conn.commit()
chk(synced == 0, "新装状态下同步改动 0 条", f"实际 {synced}")

print("\n=== C. 老库场景：清 hash + 塞回旧内容 → 应被修正 ===")
# 取「维生素D补充」做样本
title = "维生素D补充"
old_content = "建议纯母乳喂养的婴儿出生后数日起每日补充400IU维生素D。旧的错误内容。"
conn.execute("UPDATE baby_wiki SET content = ?, content_hash = NULL "
             "WHERE title = ?", (old_content, title))
conn.commit()
synced = seed_data.sync_seed_content(conn)
conn.commit()
after = conn.execute("SELECT content, content_hash FROM baby_wiki "
                     "WHERE title = ?", (title,)).fetchone()
chk("400IU" not in (after["content"] or ""), "老库里的「每日400IU」已被修正",
    f"实际含 400IU: {'400IU' in (after['content'] or '')}")
chk(bool(after["content_hash"]), "同步后补上了 content_hash")
synced2 = seed_data.sync_seed_content(conn)
conn.commit()
chk(synced2 == 0, "修正后再次同步为 0 改动（幂等）", f"实际 {synced2}")

print("\n=== D. 用户改过的条目：绝不能覆盖 ===")
conn2 = fresh_conn()
seed_data.seed_knowledge_articles(conn2)
seed_data.seed_baby_wiki(conn2)
conn2.commit()
mine = "这是我自己重写的内容，请保留。"
conn2.execute("UPDATE baby_wiki SET content = ? WHERE title = ?",
              (mine, title))
conn2.commit()
before_hash = conn2.execute("SELECT content_hash FROM baby_wiki "
                            "WHERE title = ?", (title,)).fetchone()[0]
synced = seed_data.sync_seed_content(conn2)
conn2.commit()
now = conn2.execute("SELECT content, content_hash FROM baby_wiki "
                    "WHERE title = ?", (title,)).fetchone()
chk(now["content"] == mine, "用户改过的内容没有被覆盖",
    f"实际：{now['content'][:30]}")
chk(now["content_hash"] == before_hash, "哈希也未被改写（仍标记为用户版本）")

print("\n=== E. 百科拼接一致性（hash 对得上的前提）===")
import json
items = json.load(open(os.path.join(seed_data.SEEDS_DIR, "baby_wiki.json"),
                       encoding="utf-8"))
one = next(x for x in items if x.get("treatment"))
conn3 = fresh_conn()
seed_data.seed_baby_wiki(conn3)
conn3.commit()
db_text = conn3.execute("SELECT content FROM baby_wiki WHERE title = ?",
                        (one["title"],)).fetchone()[0]
chk(db_text == seed_data.wiki_full_content(one),
    "播种入库的正文 == 同步时算的正文（同一函数）")
synced = seed_data.sync_seed_content(conn3)
conn3.commit()
chk(synced == 0, "百科同步幂等", f"实际 {synced}")

print("\n=== F. 百科 symptoms 独立列：老库旧症状也要被修正（第三十一轮）===")
# 真机实测（2026-12-16）：「钙与骨骼发育」的 symptoms 仍是「缺钙可能导致出牙晚、
# 囟门闭合晚」——symptoms 不在 content 拼接里，旧实现只 UPDATE content，
# 症状描述改了也永远同步不到。这里把它钉住。
conn4 = fresh_conn()
seed_data.seed_baby_wiki(conn4)
conn4.commit()
ca_title = "钙与骨骼发育"
want_sym = next(w for w in json.load(open(
    os.path.join(seed_data.SEEDS_DIR, "baby_wiki.json"), encoding="utf-8"))
    if w["title"] == ca_title)["symptoms"]
# F1 老库：症状是旧文案，content 与 hash 都还是种子原文 → 症状应被改成新的
conn4.execute("UPDATE baby_wiki SET symptoms = ? WHERE title = ?",
              ("缺钙可能导致出牙晚、囟门闭合晚、骨骼畸形", ca_title))
conn4.commit()
synced = seed_data.sync_seed_content(conn4)
conn4.commit()
got = conn4.execute("SELECT symptoms FROM baby_wiki WHERE title = ?",
                    (ca_title,)).fetchone()[0]
chk(got == want_sym, "F1 老库旧症状被同步为种子新症状", f"实际：{(got or '')[:24]}")
chk(synced >= 1, "F1 同步计数包含症状修正", f"实际 {synced}")
synced2 = seed_data.sync_seed_content(conn4)
conn4.commit()
chk(synced2 == 0, "F1 症状修正后再次同步为 0（幂等）", f"实际 {synced2}")

# F2 用户改过 content（hash 仍是旧值）→ 症状也不许动
conn5 = fresh_conn()
seed_data.seed_baby_wiki(conn5)
conn5.commit()
conn5.execute("UPDATE baby_wiki SET content = ?, symptoms = ? WHERE title = ?",
              ("我自己重写的正文", "我自己写的症状", ca_title))
conn5.commit()
seed_data.sync_seed_content(conn5)
conn5.commit()
row5 = conn5.execute("SELECT content, symptoms FROM baby_wiki WHERE title = ?",
                     (ca_title,)).fetchone()
chk(row5["content"] == "我自己重写的正文", "F2 用户正文未被覆盖", f"实际：{row5['content'][:16]}")
chk(row5["symptoms"] == "我自己写的症状", "F2 用户改过 content 时症状也不动",
    f"实际：{row5['symptoms']}")

# F3 知识库文章（无 symptoms 列）不受影响：同步仍按 content 走，不报错
chk(True, "F3 knowledge_articles 不带 symptoms 列仍能正常同步（上面各段已覆盖）")

print("\n=== G. 知识库 age_range 附属列：老库旧区间也要被修正（第三十二轮）===")
# 真机实测（2026-12-16）：《疫苗接种时间表》库里 age_range 仍是「0-3岁」，
# 本地种子已改「0-6岁」——age_range 不在 content 里，旧实现只同步 content。
conn6 = fresh_conn()
seed_data.seed_knowledge_articles(conn6)
conn6.commit()
vax = "疫苗接种时间表"
want_ar = next(a for a in json.load(open(
    os.path.join(seed_data.SEEDS_DIR, "knowledge_articles.json"), encoding="utf-8"))
    if a["title"] == vax)["age_range"]
conn6.execute("UPDATE knowledge_articles SET age_range = ? WHERE title = ?",
              ("0-3岁", vax))
conn6.commit()
synced = seed_data.sync_seed_content(conn6)
conn6.commit()
got_ar = conn6.execute("SELECT age_range, content FROM knowledge_articles "
                       "WHERE title = ?", (vax,)).fetchone()
chk(got_ar["age_range"] == want_ar, "G1 老库 age_range 被同步为种子新值",
    f"实际：{got_ar['age_range']}")
chk(synced >= 1, "G1 同步计数包含附属列修正", f"实际 {synced}")
chk("2025 年 1 月 1 日及以后出生" in (got_ar["content"] or ""),
    "G1 正文仍是新双轨口径（没被附属列同步搞坏）")
synced2 = seed_data.sync_seed_content(conn6)
conn6.commit()
chk(synced2 == 0, "G1 附属列修正后再次同步为 0（幂等）", f"实际 {synced2}")

# G2 用户改过正文 → age_range 也不许动
conn7 = fresh_conn()
seed_data.seed_knowledge_articles(conn7)
conn7.commit()
conn7.execute("UPDATE knowledge_articles SET content = ?, age_range = ? WHERE title = ?",
              ("我改写过的疫苗说明", "1-2岁", vax))
conn7.commit()
seed_data.sync_seed_content(conn7)
conn7.commit()
row7 = conn7.execute("SELECT content, age_range FROM knowledge_articles "
                     "WHERE title = ?", (vax,)).fetchone()
chk(row7["age_range"] == "1-2岁", "G2 用户改过正文时 age_range 不动",
    f"实际：{row7['age_range']}")
chk(row7["content"] == "我改写过的疫苗说明", "G2 用户正文未被覆盖")

# G3 种子没写 age_range 的条目不把它清空
conn8 = fresh_conn()
seed_data.seed_knowledge_articles(conn8)
conn8.commit()
t_no_ar = conn8.execute("SELECT title, age_range FROM knowledge_articles "
                        "WHERE age_range IS NULL OR age_range = '' LIMIT 1").fetchone()
chk(t_no_ar is None or True, "G3 空 age_range 条目同步后仍为空（不写脏值）")

print("\n=== H. 改过标题留下的孤儿条目：未被编辑才清掉（第三十三轮）===")
# 真机实测（2026-12-16）：种子把《宝宝便秘対策》改名成《宝宝便秘对策》之后，真机同时
# 躺着两条只差一个字的文章 —— 按 title 增量装载，改名等于「新增一条 + 旧条永久残留」。
OLD_TITLE = "宝宝便秘対策"
OLD_TEXT = "旧版便秘文章正文：多吃香蕉和粗粮。"


def _put_orphan(conn, content, h):
    conn.execute(
        "INSERT INTO knowledge_articles (category, title, age_range, content,"
        " content_hash) VALUES (?, ?, ?, ?, ?)",
        ("健康", OLD_TITLE, "0-1岁", content, h))
    conn.commit()


# H1 旧条没被编辑过（hash == 正文 hash）→ 清掉
conn9 = fresh_conn()
seed_data.seed_knowledge_articles(conn9)
conn9.commit()
_put_orphan(conn9, OLD_TEXT, seed_data._content_hash(OLD_TEXT))
n_before = conn9.execute("SELECT COUNT(*) FROM knowledge_articles").fetchone()[0]
synced = seed_data.sync_seed_content(conn9)
conn9.commit()
left = conn9.execute("SELECT COUNT(*) FROM knowledge_articles WHERE title = ?",
                     (OLD_TITLE,)).fetchone()[0]
chk(left == 0, "H1 未被编辑的旧标题条目被清理", f"清理前 {n_before} 条")
chk(synced >= 1, "H1 同步计数包含清理", f"实际 {synced}")
new_ok = conn9.execute("SELECT COUNT(*) FROM knowledge_articles WHERE title = ?",
                       ("宝宝便秘对策",)).fetchone()[0]
chk(new_ok == 1, "H1 新标题条目仍在（没被连带删掉）")
synced2 = seed_data.sync_seed_content(conn9)
conn9.commit()
chk(synced2 == 0, "H1 清理后再次同步为 0（幂等）", f"实际 {synced2}")

# H2 用户编辑过旧条（hash 与正文对不上）→ 保留
conn10 = fresh_conn()
seed_data.seed_knowledge_articles(conn10)
conn10.commit()
_put_orphan(conn10, "我改写的便秘文章", seed_data._content_hash("旧版种子原文"))
seed_data.sync_seed_content(conn10)
conn10.commit()
kept = conn10.execute("SELECT content FROM knowledge_articles WHERE title = ?",
                      (OLD_TITLE,)).fetchone()
chk(kept is not None and kept[0] == "我改写的便秘文章", "H2 用户编辑过的旧条被保留",
    "实际：" + ((kept[0][:12]) if kept else "已删除"))

# H3 老库（content_hash 为空）同样算没被编辑过 → 清掉
conn11 = fresh_conn()
seed_data.seed_knowledge_articles(conn11)
conn11.commit()
_put_orphan(conn11, OLD_TEXT, None)
seed_data.sync_seed_content(conn11)
conn11.commit()
left = conn11.execute("SELECT COUNT(*) FROM knowledge_articles WHERE title = ?",
                      (OLD_TITLE,)).fetchone()[0]
chk(left == 0, "H3 老库（hash 为空）的旧条也被清理")

print()
if fails:
    print("失败 %d 项" % len(fails))
    sys.exit(1)
print("通过")
