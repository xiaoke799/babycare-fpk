"""门禁：小萌查知识库时，家长的口语说法能对上库里的规范词（迭代 21）

背景（改前错在哪）：
    迭代 20 加了二字滑窗，解决了「整句当成一个词」的零召回，但滑窗只认「字面相邻」，
    家长说的和库里写的用词不同时照样查不到。拿真实种子库（68 篇 + 52 条）实测：

        宝宝拉肚子            → 0 条        （库里叫「宝宝腹泻护理」）
        宝宝晚上睡不好怎么办    → 3 条，首条「断奶的正确方法」（只靠「晚上」蹭到 1 分）
        宝宝不爱吃奶          → 首条「挑食偏食应对」，真正对口的「宝宝厌奶期应对」排第三
        宝宝不爱吃奶          → 榜里还有「宝宝指甲护理」（靠「宝不」这个残片蹭分）

    也就是说：字面相邻不等于同一个概念，而且「宝宝」被切开的残片（宝不/宝大/宝夜）
    会给一堆不相干文章白送分。

改后怎么对：
    · `_CJK_TOPIC_ALIASES` 把家长口语翻成库里真实出现的规范词（拉肚子→腹泻、
      睡不好→夜醒/入睡困难、不爱吃奶→厌奶、长牙/流口水→出牙、红屁股→尿布疹…）；
    · `_expand_alias_terms` 生成这些规范词，已作为整句/滑窗出现的词不重复加入；
    · `_score_text` 里别名一个词只计一次分（标题 +3 / 正文 +2），不叠加，避免「发热」
      这种泛词顶两个词、把鉴别诊断条目顶到护理文章前面；
    · 别名也进 `_snippet` 的 fallback，命中位置才落在「腹泻」那句上，而不是正文开头；
    · `_expand_sub_terms` 丢掉以「宝/孩/婴」开头的残片窗口（`_CJK_PREFIX_RESIDUE`）。

验证方式：python verify_ai_knowledge_alias.py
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


print("A. 静态：口语归一链路在位")
src = read("ai_tools.py")
check("A1 口语→规范词表在", "_CJK_TOPIC_ALIASES" in src and '"拉肚子"' in src and '"腹泻"' in src)
check("A2 _expand_alias_terms 定义在位", "def _expand_alias_terms(" in src)
check("A3 _score_text 接收 alias_terms", "alias_terms: Optional[List[str]] = None" in src)
check("A4 两条检索来源都真传了别名",
      src.count('_score_text(title, content, "", terms, keyword, sub_terms, alias_terms)') == 1
      and src.count('_score_text(title, content, symptoms, terms, keyword, sub_terms, alias_terms)') == 1)
check("A5 别名进 snippet 的 fallback",
      "fallback_terms = list(terms) + list(alias_terms) + list(sub_terms)" in src)
check("A6 残片窗口被剔除", "_CJK_PREFIX_RESIDUE" in src and "if gram[0] in _CJK_PREFIX_RESIDUE" in src)

# ---------------------------------------------------------------------------
print("B. 行为：真实种子库上的口语问句")


def build_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
CREATE TABLE knowledge_articles (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, title TEXT, content TEXT);
CREATE TABLE baby_wiki (id INTEGER PRIMARY KEY AUTOINCREMENT, category TEXT, title TEXT, content TEXT, symptoms TEXT);
""")
    for fn, tbl in (("knowledge_articles.json", "knowledge_articles"), ("baby_wiki.json", "baby_wiki")):
        data = json.load(io.open(os.path.join(HERE, "seeds", fn), encoding="utf-8"))
        if isinstance(data, dict):
            data = data.get("articles") or data.get("items") or []
        for a in data:
            if tbl == "knowledge_articles":
                db.execute("INSERT INTO knowledge_articles (category,title,content) VALUES (?,?,?)",
                           (a.get("category") or "", a.get("title") or "", a.get("content") or ""))
            else:
                db.execute("INSERT INTO baby_wiki (category,title,content,symptoms) VALUES (?,?,?,?)",
                           (a.get("category") or "", a.get("title") or "", a.get("content") or "",
                            a.get("symptoms") or ""))
    db.commit()
    return db


import ai_tools as T  # noqa: E402

db = build_db()


def search(q, limit=3):
    r = T._run_search_knowledge({"keyword": q, "limit": limit}, db, 1)
    return r, [it.get("title") or "" for it in (r.get("results") or [])]


# 每条：(问句, 首条标题必须含的词) —— 括号里是改前实际发生的情况
cases = [
    ("宝宝拉肚子", "腹泻"),          # 改前 0 条
    ("宝宝大便干", "便秘"),
    ("宝宝晚上睡不好怎么办", "夜醒"),  # 改前首条「断奶的正确方法」
    ("宝宝夜里总醒", "夜醒"),
    ("宝宝睡不安稳", "入睡困难"),
    ("宝宝不爱吃奶", "厌奶"),        # 改前首条「挑食偏食应对」
    ("宝宝长牙流口水", "出牙"),
    ("宝宝红屁股", "尿布疹"),
    ("宝宝掉下床", "跌落"),
    ("宝宝鼻塞", "感冒"),
    ("宝宝贫血", "贫血"),
]
for q, want in cases:
    r, titles = search(q)
    t1 = titles[0] if titles else ""
    check("B 口语问句：%s → count=%s，首条含「%s」" % (q, r.get("count"), want),
          (r.get("count") or 0) >= 1 and want in t1, str(titles))

# 命中位置也要跟着别名走，不能退化成正文开头
r, titles = search("宝宝拉肚子")
snip = (r.get("results") or [{}])[0].get("snippet") or ""
check("B snippet 落在「腹泻」那句上（不是正文开头）", "腹泻" in snip, snip[:60])

# 别名不是把原词顶掉：原文命中仍然第一
r, titles = search("发烧")
check("B 原文命中仍然第一：发烧 → 宝宝发烧护理", titles[:1] == ["宝宝发烧护理"], str(titles[:2]))

# 一个别名只计一次分（标题优先），不许标题+正文叠加
score_title, m1 = T._score_text("发热惊厥", "发热时注意", "", [], "zzz", [], ["发热"])
check("B 别名只计一次：标题命中 = 3 分（叠加会变 5）", score_title == 3 and m1 == 1, str((score_title, m1)))
score_body, m2 = T._score_text("普通感冒", "可能发热", "", [], "zzz", [], ["发热"])
check("B 别名只计一次：仅正文命中 = 2 分", score_body == 2 and m2 == 1, str((score_body, m2)))

# ---------------------------------------------------------------------------
print("C. 负向 / 边界：不许为了召回乱匹配")

r, titles = search("股票基金")
check("C1 无关词仍 0 条", (r.get("count") or 0) == 0, str(titles))
r, titles = search("python编程")
check("C2 另一个无关词也 0 条", (r.get("count") or 0) == 0, str(titles))

# 残片窗口（宝不/宝大）不能再把不相干文章抬进榜
r, titles = search("宝宝不爱吃奶")
check("C3 不再靠「宝不」召回到指甲护理", not any("指甲" in t for t in titles), str(titles))
r, titles = search("宝宝大便干")
check("C4 不再靠「宝大」召回到大运动里程碑", not any("大运动" in t for t in titles), str(titles))

# 别名不能自我放大：查询里已经有规范词时，不要把它再当别名加一遍
terms = T._tokenize_query("腹泻")
subs = T._expand_sub_terms(terms, "腹泻")
alias = T._expand_alias_terms(terms, subs, "腹泻")
check("C5 已出现的规范词不重复加别名（腹泻）", "腹泻" not in alias, str(alias))
terms = T._tokenize_query("宝宝夜醒")
subs = T._expand_sub_terms(terms, "宝宝夜醒")
alias = T._expand_alias_terms(terms, subs, "宝宝夜醒")
check("C6 已在滑窗里的词不重复加别名（夜醒）", "夜醒" not in alias, str(alias))

# 单个泛词查询不许被别名扩成满库
r, titles = search("宝宝")
check("C7 只有「宝宝」时 count 有上限（≤3）", (r.get("count") or 0) <= 3, str(titles))

# 双症状问句：两条护理文章都在前三，鉴别诊断条目不夺冠
r, titles = search("宝宝发烧咳嗽")
check("C8 双症状不把「发热惊厥」排第一",
      bool(titles) and "惊厥" not in titles[0], str(titles))

# 表缺失时仍然只回错误，不抛异常
empty = sqlite3.connect(":memory:")
empty.row_factory = sqlite3.Row
r = T._run_search_knowledge({"keyword": "宝宝拉肚子", "limit": 3}, empty, 1)
check("C9 缺表 → success=False 且带原因", r.get("success") is False and "知识库" in (r.get("error") or ""), str(r))

print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
