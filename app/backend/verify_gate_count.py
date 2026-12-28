#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：门禁条数本身的口径一致性（文档 / manifest / 真实条数）。

为什么需要这道门禁：`run_gates.py` 按文件名自动发现 `verify_*.py`，所以「总共有多少条」
是算出来的；但对外文案（manifest changelog、README 发行说明、docs/质量门禁.md）里
这个数字是**手写的**。每加一道门禁就多一条，而手写的地方散在三处，改两处漏一处
不会让任何功能坏掉，只会让人对着 0.0.16 的说明数「全量 115 条」、实际却跑 119 条——
用户拿这个数字判断「这次到底测得有多充分」，写错等于虚报测试量。

判据（全部是硬断言，不靠人眼）：
  1) 真实条数 = app/backend/verify_*.py 的文件个数，且必须 > 100（防止路径算错数到 0）；
  2) manifest 最新版本段（changelog 里第一个「全量 N 条」）必须等于真实条数；
  3) manifest 最新版本段里每处「全量 N 条」都必须等于真实条数（防「只改一处」）；
  4) README 第一处「全量 N 条」（最新发行说明）必须等于真实条数；
  5) docs/质量门禁.md 里「门禁总数：N 条」必须等于真实条数；
  6) docs/质量门禁.md 的同类排查编号 C1..Cn 必须连续、无重复（复制一行忘改号会撞车）。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
MANIFEST = os.path.join(ROOT, "manifest")
README = os.path.join(ROOT, "README.md")
DOCS = os.path.join(ROOT, "docs", "质量门禁.md")

fails = []
checks = 0


def chk(label, cond, detail=None):
    global checks
    checks += 1
    if cond:
        print("  [OK]  " + label)
    else:
        print("  [XX]  " + label + (("  -> " + str(detail)) if detail else ""))
        fails.append(label)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


# ---------- 1. 真实条数 ----------
files = sorted(f for f in os.listdir(HERE)
               if f.startswith("verify_") and f.endswith(".py"))
total = len(files)
chk("能数到 verify_*.py（> 100 条）", total > 100, "total=%d" % total)
chk("本门禁自己也在其中", "verify_gate_count.py" in files, files[:3])

# ---------- 2/3. manifest 最新版本段 ----------
man = read(MANIFEST)
counts_in_manifest = [int(n) for n in re.findall(r"全量\s*(\d+)\s*条", man)]
chk("manifest changelog 至少写了一处「全量 N 条」", len(counts_in_manifest) >= 1,
    counts_in_manifest)
chk("manifest 最新版本段的条数 == 真实条数",
    counts_in_manifest[:1] == [total], "写了 %s，实际 %d" % (counts_in_manifest[:1], total))

# 最新版本段 = 从第一处「全量」往后到下一个版本号标题之间
m = re.search(r"全量\s*\d+\s*条", man)
seg = ""
if m:
    tail = man[m.start():]
    nxt = re.search(r"\d+\.\d+\.\d+（\d{4}-\d{2}-\d{2}）", tail)
    seg = tail[:nxt.start()] if nxt else tail
seg_counts = [int(n) for n in re.findall(r"全量\s*(\d+)\s*条", seg)]
chk("最新版本段内所有「全量 N 条」一致且等于真实条数",
    bool(seg_counts) and set(seg_counts) == {total}, seg_counts)

# ---------- 4. README ----------
rd = read(README)
rd_counts = [int(n) for n in re.findall(r"全量\s*(\d+)\s*条", rd)]
chk("README 写了「全量 N 条」", bool(rd_counts), rd_counts)
chk("README 最新发行说明的条数 == 真实条数",
    rd_counts[:1] == [total], "写了 %s，实际 %d" % (rd_counts[:1], total))

# ---------- 5. docs ----------
docs = read(DOCS)
dm = re.search(r"门禁总数[：:]\s*(\d+)\s*条", docs)
chk("docs/质量门禁.md 写了「门禁总数：N 条」", dm is not None)
if dm:
    chk("docs 的门禁总数 == 真实条数", int(dm.group(1)) == total,
        "写了 %s，实际 %d" % (dm.group(1), total))

# ---------- 6. C 编号连续无重复 ----------
nums = [int(n) for n in re.findall(r"^\|\s*C(\d+)\s*\|", docs, re.M)]
chk("docs 能解析出同类排查编号 C1..Cn", len(nums) >= 15, len(nums))
chk("C 编号连续 1..n、无重复", nums == list(range(1, len(nums) + 1)),
    [n for n in nums if nums.count(n) > 1][:5] or nums[:8])

print("\n" + "=" * 60)
print("真实门禁条数：%d（app/backend/verify_*.py）" % total)
print("通过 %d 项，失败 %d 项" % (checks - len(fails), len(fails)))
if fails:
    print("失败明细：")
    for f in fails:
        print("  - " + f)
    sys.exit(1)
print("门禁条数口径一致")
