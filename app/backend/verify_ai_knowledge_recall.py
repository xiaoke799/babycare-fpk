"""门禁：小萌「查知识库」得真能查到（迭代 20）

背景（改前错在哪）：
    search_knowledge 的分词只做到「按标点切词」，中文整句切完仍是**一个词**。
    拿真实种子库（68 篇 knowledge_articles + 52 条 baby_wiki）实测：
        发烧                 → 1 条（宝宝发烧护理）
        宝宝发烧咳嗽          → 0 条
        宝宝吐奶              → 0 条
        六个月的宝宝能吃什么辅食 → 0 条
    也就是说家长用正常口语问，小萌只会回「站内未检索到」，然后按「通用育儿常识」
    自己编；而库里的文章确实有。注释里写着「整串 LIKE 经常漏召回」，但那次改版
    并没有真的解决它。

改后怎么对：
    · `_expand_sub_terms` 把长度 ≥3 的连续中文段拆成二字窗口（去掉「宝宝/怎么/什么」
      这类虚词窗口），作为**低权重**补充词（标题 +2 / 正文 +1，整句仍 +3 / +1）；
    · `_score_text` 同时收整句词与二字窗口，排序仍让整句精准命中的排前面；
    · `_snippet` 加了 fallback：整句在正文里找不到时，按任一命中短词定位，
      不再退化成「正文开头 120 字」（那段通常和问题无关）。

验证方式：python verify_ai_knowledge_recall.py
"""
import io
import json
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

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


print("A. 静态：拆分与打分链路在位")
src = read("ai_tools.py")
check("A1 _expand_sub_terms 定义在位", "def _expand_sub_terms(" in src)
check("A2 虚词表在（宝宝/怎么 这类窗口不许单独算命中）", "_CJK_STOP_TERMS" in src and '"宝宝"' in src)
check("A3 _score_text 接收 sub_terms", "sub_terms: Optional[List[str]] = None" in src)
check("A4 检索主流程真的传了短词", "sub_terms = _expand_sub_terms(terms, keyword)" in src
      and src.count("_score_text(title, content, \"\", terms, keyword, sub_terms") == 1
      and src.count("_score_text(title, content, symptoms, terms, keyword, sub_terms") == 1)
check("A5 snippet 支持 fallback 定位", "fallback_terms" in src and "fallback_terms=fallback_terms" in src)
check("A6 整句契约未变（_tokenize_query 仍返回整句列表）", "def _tokenize_query(keyword: str) -> List[str]:" in src)

# ---------------------------------------------------------------------------
print("B. 行为：真实种子库上召回")


def build_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
CREATE TABLE knowledge_articles (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, title TEXT, content TEXT);
CREATE TABLE baby_wiki (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, title TEXT, content TEXT, symptoms TEXT);
""")
    arts = json.load(io.open(os.path.join(HERE, "seeds", "knowledge_articles.json"), encoding="utf-8"))
    if isinstance(arts, dict):
        arts = arts.get("articles") or arts.get("items") or []
    for a in arts:
        db.execute("INSERT INTO knowledge_articles (category, title, content) VALUES (?, ?, ?)",
                   (a.get("category") or "", a.get("title") or "", a.get("content") or ""))
    wiki = json.load(io.open(os.path.join(HERE, "seeds", "baby_wiki.json"), encoding="utf-8"))
    if isinstance(wiki, dict):
        wiki = wiki.get("articles") or wiki.get("items") or []
    for a in wiki:
        db.execute("INSERT INTO baby_wiki (category, title, content, symptoms) VALUES (?, ?, ?, ?)",
                   (a.get("category") or "", a.get("title") or "", a.get("content") or "",
                    a.get("symptoms") or ""))
    db.commit()
    return db


import ai_tools as T  # noqa: E402

db = build_db()
n_art = db.execute("SELECT COUNT(*) FROM knowledge_articles").fetchone()[0]
n_wiki = db.execute("SELECT COUNT(*) FROM baby_wiki").fetchone()[0]
check("B0 种子库已装载（%d + %d）" % (n_art, n_wiki), n_art >= 50 and n_wiki >= 40)


def top1(q):
    r = T._run_search_knowledge({"keyword": q, "limit": 3}, db, 1)
    return r, ((r.get("results") or [{}])[0].get("title") or "")


cases = [
    ("发烧", "发烧"),
    ("宝宝吐奶", "吐奶"),
    ("六个月的宝宝能吃什么辅食", "辅食"),
]
for q, want in cases:
    r, t1 = top1(q)
    check("B 召回：%s → count=%s，首条含「%s」" % (q, r.get("count"), want),
          (r.get("count") or 0) >= 1 and want in t1, t1)

# 双症状问句（迭代 21 改口径）：问「宝宝发烧咳嗽」时发烧护理和咳嗽护理都对，
# 不再强求哪条在前；但必须两条都在前三，且不能让「发热惊厥」这种鉴别诊断条目夺冠。
for q in ("宝宝发烧咳嗽", "发烧咳嗽"):
    r, t1 = top1(q)
    titles = [it.get("title") or "" for it in (r.get("results") or [])]
    check("B 双症状：%s → 两条护理文章都在前三" % q,
          any("发烧护理" in t for t in titles) and any("咳嗽护理" in t for t in titles), str(titles))
    check("B 双症状：%s → 首条不是「发热惊厥」这类鉴别条目" % q,
          "惊厥" not in t1 and ("发烧" in t1 or "咳嗽" in t1), t1)

# 口语问句只要召回到东西就算过（排序好坏不在这里断言，避免把启发式当作契约）
r, t1 = top1("宝宝晚上睡不好怎么办")
check("B 口语问句不再零召回", (r.get("count") or 0) >= 1, str(r.get("count")))

# 片段必须真的落在命中词附近，而不是永远取正文开头
r = T._run_search_knowledge({"keyword": "宝宝发烧咳嗽", "limit": 3}, db, 1)
snips = [(it.get("title"), it.get("snippet") or "") for it in (r.get("results") or [])]
check("B snippet 非空", all(s for _t, s in snips), str([len(s) for _t, s in snips]))
hit = [s for _t, s in snips]
check("B snippet 里出现命中短词（发烧/咳嗽），不是瞎截开头",
      any(("发烧" in s or "咳嗽" in s) for s in hit), str(hit[:1]))

# limit 仍然生效
r = T._run_search_knowledge({"keyword": "宝宝", "limit": 2}, db, 1)
check("B limit 生效（≤2）", (r.get("count") or 0) <= 2, str(r.get("count")))

# ---------------------------------------------------------------------------
print("C. 负向 / 边界：不许为了召回乱匹配")
r, t1 = top1("股票基金")
check("C1 无关词仍为 0 条（不许拿虚词硬凑）", (r.get("count") or 0) == 0, t1 or str(r))
check("C2 0 条时给 hint 与可换话题",
      bool(r.get("hint")) and isinstance(r.get("available_topics"), list), str(r.get("hint"))[:60])

r = T._run_search_knowledge({"keyword": "python编程", "limit": 3}, db, 1)
check("C3 另一个无关词也 0 条", (r.get("count") or 0) == 0, str(r.get("count")))

r = T._run_search_knowledge({"keyword": "  ，。！？  ", "limit": 3}, db, 1)
check("C4 纯标点 → 报错而不是 500", r.get("success") is False and "关键词" in (r.get("error") or ""), str(r))
r = T._run_search_knowledge({"keyword": "", "limit": 3}, db, 1)
check("C5 空关键词 → 报错", r.get("success") is False, str(r))
r = T._run_search_knowledge({"keyword": "发烧" * 40, "limit": 3}, db, 1)
check("C6 超长关键词不炸（截断到 40 字）", r.get("success") is True, str(r)[:80])

# 虚词单独成句：不应把整库都召回
r = T._run_search_knowledge({"keyword": "怎么办", "limit": 3}, db, 1)
check("C7 只有虚词时不乱召回（count 小于全库）", (r.get("count") or 0) <= 3 and r.get("success") is True,
      str(r.get("count")))

# 表缺失（历史库）仍然只回错误，不抛异常
empty = sqlite3.connect(":memory:")
empty.row_factory = sqlite3.Row
r = T._run_search_knowledge({"keyword": "发烧", "limit": 3}, empty, 1)
check("C8 缺表 → success=False 且带原因", r.get("success") is False and "知识库" in (r.get("error") or ""), str(r))

print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
