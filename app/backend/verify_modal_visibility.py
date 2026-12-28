#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：动态创建的 .modal-overlay 必须走 mountModal（或加 .show）才可见。

2026-12-19 真机反馈：活动详情里点「完成活动」「查看记录」毫无反应，并非接口报错，
而是两处弹窗 `modal.className = 'modal-overlay'` 后直接 `document.body.appendChild(modal)`，
而 CSS `.modal-overlay{display:none}` 只在带 `.show` 时 `display:flex`（index.html 还有
`:not(.show){display:none!important}` 兜底）。同一模式还影响：活动统计、我的收藏、家长指导、
换尿布报表。本门禁扫描 app.js 中所有动态 modal-overlay，确保都通过 mountModal 挂载。
"""
import os
import re
import sys

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
JS_PATH = os.path.join(ROOT, "app", "frontend", "js", "app.js")
HTML_PATH = os.path.join(ROOT, "app", "frontend", "index.html")
CSS_PATH = os.path.join(ROOT, "app", "frontend", "css", "main.css")

fails = []


def chk(label, cond, detail=""):
    print(("  [OK]   " if cond else "  [FAIL] ") + label + ((" -> " + str(detail)) if (detail and not cond) else ""))
    if not cond:
        fails.append(label)


with open(JS_PATH, encoding="utf-8") as fh:
    js = fh.read()
with open(HTML_PATH, encoding="utf-8") as fh:
    html = fh.read()
with open(CSS_PATH, encoding="utf-8") as fh:
    css = fh.read()

chk("CSS .modal-overlay 默认 display:none", bool(re.search(r"\.modal-overlay\s*\{[^}]*display\s*:\s*none", css)))
chk("CSS .modal-overlay.show 为 display:flex", bool(re.search(r"\.modal-overlay\.show\s*\{[^}]*display\s*:\s*flex", css)))
chk("index.html 保留 :not(.show) 防闪烁规则", ".modal-overlay:not(.show)" in html)

m = re.search(r"function mountModal\s*\([^)]*\)\s*\{", js)
chk("存在统一挂载函数 mountModal", bool(m))
if m:
    body = js[m.start(): m.start() + 600]
    chk("mountModal 会加 .show", "classList.add('show')" in body)
    chk("mountModal 会清理同 id 旧节点", "old.remove()" in body)

# 找每一处 modal.className = 'modal-overlay'
pat = re.compile(r"modal\.className\s*=\s*'modal-overlay'")
hits = list(pat.finditer(js))
chk("app.js 中存在动态 modal-overlay 创建点", len(hits) >= 6, len(hits))
bad = []
for h in hits:
    # 取到下一个顶层函数声明作为作用域上界
    nxt = re.search(r"\nfunction\s+\w+", js[h.end():])
    block = js[h.start(): h.end() + (nxt.start() if nxt else 4000)]
    if "mountModal(modal)" not in block and "modal.classList.add('show')" not in block:
        line = js[:h.start()].count("\n") + 1
        bad.append(str(line))
chk("所有动态 modal-overlay 都通过 mountModal / .show 显示", not bad, ",".join(bad))

js_wo_mount = js
if m:
    end_m = js.find("\n}", m.end())
    if end_m != -1:
        js_wo_mount = js[:m.start()] + js[end_m + 2:]
direct = re.findall(r"document\.body\.appendChild\(modal\)", js_wo_mount)
chk("不再有绕过 mountModal 的 document.body.appendChild(modal)", not direct, len(direct))

print("FAILED=%d" % len(fails))
sys.exit(1 if fails else 0)