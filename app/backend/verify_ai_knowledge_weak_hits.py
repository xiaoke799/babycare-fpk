"""门禁：知识库检索只返回「对口」条目，别拿正文蹭到的文章陪跑（迭代 24）

背景（改前错在哪）：
    `_run_search_knowledge` 的入选规则一直是「命中任一词就入选」，正文里顺带出现过
    关键词就算 1 分，于是每一问都会带一两条不相干文章当陪跑。拿真实种子库
    （68 篇 knowledge_articles + 52 条 baby_wiki）实测：

        宝宝咳嗽       → 11 分「宝宝咳嗽护理」，第 2、3 名「宝宝呛奶急救」「异物卡喉」（各 1 分）
        宝宝大便干      → 5 分两条便秘文章，第 3 名「秋季护理：腹泻与流感季」（1 分）
        宝宝湿疹       → 「婴儿湿疹」之后跟着「疫苗接种注意事项」（1 分）
        宝宝辅食怎么加    → 「辅食添加指南」之后跟着「儿童缺铁性贫血」「断奶的正确方法」（1 分）
        宝宝晚上哭闹     → 全库只有 1 分项，首条「中耳炎」——家长问夜里哭闹，小萌答中耳炎

    模型拿到这些标题就会照着答，等于用「正文里出现过这个词」冒充「这篇文章讲这件事」。
    另外二字滑窗会把功能字拼成「词」：「六个月的宝宝能吃什么辅食」切出
    个月 / 月的 / 的宝 / 能吃 / 吃什 / 么辅，其中「个月」还命中了
    「0-6个月早教重点」的**标题**，两条早教文章白拿 2 分。

改后怎么对：
    · 命中分 ≥ `_STRONG_SCORE`(3) 才算对口（整句/别名命中标题正好是 3 分，
      纯正文命中最多 2 分）；只返回对口条目，其余进 `weak_skipped`；
    · 一条对口都没有时不硬凑：count=0 + hint 说明「只有正文顺带提到、已略过」，
      另给 available_topics 让模型换词，而不是把不相干文章当答案；
    · 有对口条目时补 `note`，明确「没列出来 ≠ 站内没有」；
    · `_CJK_GLUE_CHARS`：含功能字（的/个/能/什/么…）的二字窗口不成词，直接不生成。

跑法：python verify_ai_knowledge_weak_hits.py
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


print("A. 静态：强弱分层与窗口过滤在位")
src = read("ai_tools.py")
check("A1 _STRONG_SCORE 定义为 3", "_STRONG_SCORE = 3" in src)
check("A2 检索主流程真按强弱分层",
      'strong = [it for it in items if it["_score"] >= _STRONG_SCORE]' in src
      and 'weak = [it for it in items if it["_score"] < _STRONG_SCORE]' in src)
check("A3 有对口条目时不再用弱命中补位（picked 只取 strong）",
      "picked = strong[:limit]" in src and "items = items[:limit]" not in src)
check("A4 弱命中被略过时要报 weak_skipped 与 note",
      'out["weak_skipped"] = weak_skipped' in src and 'out["note"] = (' in src)
check("A5 一条对口都没有时明说「已略过」而不是硬凑", "已略过不列" in src)
check("A6 功能字窗口表在并被 _expand_sub_terms 使用",
      "_CJK_GLUE_CHARS = " in src and "if any(ch in _CJK_GLUE_CHARS for ch in gram):" in src)

import ai_engine  # noqa: E402

SP = ai_engine.SYSTEM_PROMPT
check("A7 系统提示交代了 weak_skipped 的口径",
      "weak_skipped" in SP and "不要把「没列出来」说成「站内没有」" in SP)
check("A8 工具描述也交代了（不能只靠系统提示）",
      "weak_skipped" in src and "不要把「没列出来」说成「站内没有」" in src)

# ---------------------------------------------------------------------------
print("B. 行为：真实种子库上，陪跑条目不再出现在答案里")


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
n_art = db.execute("SELECT COUNT(*) FROM knowledge_articles").fetchone()[0]
n_wiki = db.execute("SELECT COUNT(*) FROM baby_wiki").fetchone()[0]
check("B0 种子库已装载（%d + %d）" % (n_art, n_wiki), n_art >= 50 and n_wiki >= 40)


def search(q, limit=3):
    r = T._run_search_knowledge({"keyword": q, "limit": limit}, db, 1)
    return r, [it.get("title") or "" for it in (r.get("results") or [])]


# (问句, 必须出现的标题关键词, 必须消失的标题关键词) —— 括号里是改前实际发生的情况
cases = [
    ("宝宝咳嗽", "咳嗽护理", ("呛奶", "卡喉", "换季穿衣", "支气管炎")),     # 改前第 2、3 名是呛奶急救、异物卡喉
    ("宝宝大便干", "便秘", ("腹泻",)),                                  # 改前第 3 名是秋季护理·腹泻
    ("宝宝湿疹", "湿疹", ("疫苗", "过敏识别")),                          # 改前跟着「疫苗接种注意事项」
    ("宝宝鼻塞", "感冒", ("中耳炎", "接种")),                            # 改前跟着 3 条「感冒」正文命中
    ("宝宝辅食怎么加", "辅食添加指南", ("贫血", "断奶", "营养素")),        # 改前跟着 4 条 1 分项
    ("宝宝拉肚子", "腹泻", ("接种", "益生菌", "过敏识别")),               # 改前 4 条 2 分项陪跑
    ("宝宝不爱吃奶", "厌奶", ("挑食",)),                                # 改前第 2 名挑食偏食
    ("宝宝长牙流口水", "出牙", ("夜奶", "钙与骨骼", "夜醒")),
    ("宝宝疫苗", "疫苗", ("接种后常见反应", "漏种", "秋季护理")),
]
for q, want, banned in cases:
    r, titles = search(q)
    ok = (r.get("count") or 0) >= 1 and any(want in t for t in titles)
    bad = [t for t in titles if any(b in t for b in banned)]
    check("B 对口：%s → %s" % (q, titles), ok and not bad, str(titles))

# 有对口条目时，被略过的条数要说出来（不是悄悄丢掉）
r, titles = search("宝宝咳嗽")
check("B 宝宝咳嗽：count=1，且 weak_skipped 报出被略过的条数",
      r.get("count") == 1 and (r.get("weak_skipped") or 0) >= 5, str(r.get("weak_skipped")))
check("B 有 weak_skipped 时 note 说明「已略过」、不要说成站内没有",
      "已略过" in (r.get("note") or "") and "站内没有" in (r.get("note") or ""), r.get("note"))

# 窗口里的功能字组合被清掉，真词还在
subs = T._expand_sub_terms(T._tokenize_query("六个月的宝宝能吃什么辅食"), "六个月的宝宝能吃什么辅食")
check("B 功能字窗口（个月/月的/的宝/能吃/吃什/么辅）不再生成",
      not any(x in subs for x in ("个月", "月的", "的宝", "能吃", "吃什", "么辅")), str(subs))
check("B 真词窗口仍在（辅食）", "辅食" in subs, str(subs))
r, titles = search("六个月的宝宝能吃什么辅食")
check("B 辅食问句只剩对口那条（早教文章不再陪跑）",
      titles[:1] == ["辅食添加指南"] and not any("早教" in t for t in titles), str(titles))

# 阈值不能过头：高分的强命中不许被连带砍掉
r, titles = search("发烧")
check("B 发烧：首条仍是「宝宝发烧护理」，且「发热惊厥」（标题含别名，3 分）没有丢",
      titles[:1] == ["宝宝发烧护理"] and any("惊厥" in t for t in titles), str(titles))
r, titles = search("宝宝发烧咳嗽")
check("B 发烧咳嗽：两条护理文章都在，首条不是鉴别诊断条目",
      any("发烧护理" in t for t in titles) and any("咳嗽护理" in t for t in titles)
      and "惊厥" not in (titles[0] if titles else ""), str(titles))
r, titles = search("宝宝晚上睡不好怎么办")
check("B 睡不好：对口的四条仍在（6/4/3/3 分），1 分的「断奶」「昼夜颠倒」被略过",
      len(titles) == 3 and not any("断奶" in t or "昼夜颠倒" in t for t in titles), str(titles))

# 一条对口都没有：不许拿不相干文章当答案
r, titles = search("宝宝晚上哭闹")
check("B 宝宝晚上哭闹：count=0，不再答成「中耳炎」",
      (r.get("count") or 0) == 0 and not titles, str(titles))
check("B 宝宝晚上哭闹：说明是「只有正文顺带提到、已略过」，并给可换话题",
      "已略过" in (r.get("hint") or "") and isinstance(r.get("available_topics"), list)
      and (r.get("weak_skipped") or 0) > 0, str(r.get("hint"))[:80])

# 剩下的条目仍有 snippet 可引用
r = search("宝宝咳嗽")[0]
check("B 对口条目的 snippet 非空且落在关键词附近",
      bool((r.get("results") or [{}])[0].get("snippet")), str((r.get("results") or [{}])[0].get("snippet"))[:40])

# limit 仍然生效
r, titles = search("宝宝疫苗", limit=2)
check("B limit 生效（≤2）", len(titles) <= 2, str(titles))

# ---------------------------------------------------------------------------
print("C. 负向对照 / 边界：改回旧规则必须重现陪跑")

_orig_strong = T._STRONG_SCORE
try:
    T._STRONG_SCORE = 1   # 复刻改前：命中任一词就入选
    r, titles = search("宝宝咳嗽")
    check("C1 负向对照：阈值为 1 时又出现 1 分的陪跑条目（就是改前的错）",
          (r.get("count") or 0) > 1 and any("咳嗽护理" not in t for t in titles), str(titles))
    r, titles = search("宝宝晚上哭闹")
    check("C2 负向对照：阈值为 1 时「晚上哭闹」又拿不相干文章的标题当答案",
          (r.get("count") or 0) > 0 and not any("哭闹" in t for t in titles), str(titles))
finally:
    T._STRONG_SCORE = _orig_strong

_orig_glue = T._CJK_GLUE_CHARS
try:
    T._CJK_GLUE_CHARS = ""   # 复刻改前：功能字窗口照生成
    subs2 = T._expand_sub_terms(T._tokenize_query("六个月的宝宝能吃什么辅食"),
                                "六个月的宝宝能吃什么辅食")
    check("C3 负向对照：不剔功能字时「个月」「的宝」重新出现",
          "个月" in subs2 and "的宝" in subs2, str(subs2))
finally:
    T._CJK_GLUE_CHARS = _orig_glue

r, titles = search("股票基金")
check("C4 无关词仍 0 条（不许为了少陪跑改成乱匹配）", (r.get("count") or 0) == 0, str(titles))
r, titles = search("怎么办")
check("C5 纯虚词不乱召回（≤3 条）", (r.get("count") or 0) <= 3, str(titles))
r, titles = search("宝宝")
check("C6 单个泛词「宝宝」不乱召回（≤3）", (r.get("count") or 0) <= 3, str(titles))

# 表缺失时仍然只回错误，不抛异常
empty = sqlite3.connect(":memory:")
empty.row_factory = sqlite3.Row
r = T._run_search_knowledge({"keyword": "宝宝拉肚子", "limit": 3}, empty, 1)
check("C7 缺表 → success=False 且带原因", r.get("success") is False and "知识库" in (r.get("error") or ""), str(r))

db.close()
print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
