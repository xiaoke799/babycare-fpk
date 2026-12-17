# -*- coding: utf-8 -*-
"""知识库大运动月龄口径回归（第二十九轮）

背景：第二十三、二十六轮把发育里程碑校准到 CDC 2022 检查点（独坐 9 月龄、
扶站 12 月龄、独走 18 月龄，crawling 已从 2022 清单删除），但知识库里两篇
大运动文章还写着「6 月独坐、8 月爬行、10 月扶站、12 月扶物走」「12-15 个月独走」，
正常孩子会被读成「该会了」。这里把两篇文章与 ai_engine.MILESTONES
（唯一真值源）绑在一起断言，防止再漂。
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import ai_engine  # noqa: E402

SEED = os.path.join(HERE, "seeds", "knowledge_articles.json")
passed = 0
failed = 0


def chk(name, cond):
    global passed, failed
    if cond:
        passed += 1
        print("  [OK]   " + name)
    else:
        failed += 1
        print("  [XX]   " + name)


with io.open(SEED, encoding="utf-8") as fh:
    arts = {a["title"]: a.get("content", "") for a in json.load(fh)}

GROSS = arts.get("大运动发展里程碑")
WALK = arts.get("独站与独走训练")

print("=== 知识库大运动月龄与 CDC 2022 对齐 ===")

chk("两篇文章都在种子里", bool(GROSS) and bool(WALK))

M = ai_engine.MILESTONES
MONTHS = ai_engine.MILESTONE_MONTHS

# 1. 文章里的检查点序列必须落在 MILESTONE_MONTHS 之内（不再自造月龄档）
for tag, body in (("大运动发展里程碑", GROSS or ""), ("独站与独走训练", WALK or "")):
    nums = {int(x) for x in re.findall(r"(\d{1,2})\s*月龄", body)}
    chk("%s 提到的月龄都是 CDC 检查点：%s" % (tag, sorted(nums)),
        bool(nums) and nums <= set(MONTHS))

# 2. 旧口径必须清干净（提前的月龄会把正常孩子判成「该会了」）
OLD_PAT = [r"6\s*月独坐", r"8\s*月爬行", r"10\s*月扶站", r"12\s*月扶物走", r"12-15\s*个月独走"]
for pat in OLD_PAT:
    chk("两篇都不再出现旧口径 %s" % pat,
        not re.search(pat, (GROSS or "") + (WALK or "")))

# 3. 三个关键检查点写对，且文案与 MILESTONES 同源
chk("大运动文章：9 月龄自己坐稳不用扶", "9 月龄能自己坐稳不用扶" in (GROSS or ""))
chk("大运动文章：12 月龄扶着东西站起来", "12 月龄能扶着东西站起来" in (GROSS or ""))
chk("大运动文章：18 月龄自己走稳不用扶", "18 月龄能自己走稳不用扶" in (GROSS or ""))
chk("9 月龄条目仍是「坐稳」口径", any("坐稳" in t for t in M.get(9, [])))
chk("12 月龄条目仍是「扶着东西站」口径", any("扶着东西站" in t for t in M.get(12, [])))
chk("18 月龄条目仍是「走稳」口径", any("走稳" in t for t in M.get(18, [])))

# 4. 爬行不再是必达项，必须写清楚，否则家长会当成落后
chk("大运动文章明说爬行不是检查点", "爬行不是检查点" in (GROSS or ""))
chk("整篇不再把爬行列为月龄节点", not re.search(r"爬行[^。]{0,6}\d{1,2}\s*月", GROSS or ""))

# 5. 独走文章给出检查点月龄，而不是「12-15 个月独走」的硬说法
chk("独走文章写明 12 月龄扶站检查点", "「扶着东西站起来」是 12 月龄" in (WALK or ""))
chk("独走文章写明 18 月龄独走检查点", "「自己走稳不用扶」是 18 月龄" in (WALK or ""))
chk("独走文章把 12~15 月龄独走标为「正常提前」", "正常提前" in (WALK or ""))

# 6. 正确的结论不能被这轮改坏：学步车仍是不建议
chk("大运动文章仍不推荐学步车", "学步车" in (GROSS or "") and "不建议" in (GROSS or ""))
chk("独走文章仍不推荐学步车", "不建议用学步车" in (WALK or ""))

print()
print("=" * 46)
print("通过 %d 项，失败 %d 项" % (passed, failed))
print("=" * 46)
sys.exit(1 if failed else 0)
