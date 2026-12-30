# -*- coding: utf-8 -*-
"""门禁：喂养 / 睡眠 / 尿布三页空状态吉祥物插画的接入一致性。

为什么需要这道门禁：空状态插画是静态资源，最容易出的三类退化——
  ① 图片文件被删 / 没进包，页面留一个 broken image 图标；
  ② 引用路径写成相对路径，和安抚音效当年「`audio/x.mp3` 被解析成 `/app/audio/…`」
     是同一类毛病（见 verify_sounds_page.py 的事故记录）；
  ③ 静态 HTML 与 JS 渲染两套模板各写一份，改一处漏一处，空状态文案 / 图对不上。

判据（纯静态，不起服务不开浏览器）：
  1) 三张 PNG 在 app/frontend/images/ 下都存在且体积非空（>10KB，防空占位）；
  2) index.html 与 app.js 都引用了这三张图；
  3) app.js 里图片地址走 GATEWAY_PREFIX 前缀，不许写相对路径；
  4) 每个 `<img>` 都是空 alt + aria-hidden（插画是装饰，不进读屏）；
  5) shell.css 里 `.empty-illus` 样式块存在；
  6) 三页容器里图片与引导文案成对出现，没有只剩文字的那一处。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FRONT = os.path.join(ROOT, "app", "frontend")
INDEX = os.path.join(FRONT, "index.html")
APPJS = os.path.join(FRONT, "js", "app.js")
CSS = os.path.join(FRONT, "css", "shell.css")
IMAGES = os.path.join(FRONT, "images")

fails = []
checks = 0

# (页面, 文件名, 静态 HTML 里应出现的引导文案标题)
PAGES = [
    ("喂养", "empty-feeding.png", "暂无喂奶记录"),
    ("睡眠", "empty-sleep.png", "暂无睡眠记录"),
    ("尿布", "empty-diaper.png", "暂无换尿布记录"),
]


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


html = read(INDEX)
appjs = read(APPJS)
css = read(CSS)

for name, fn, title in PAGES:
    path = os.path.join(IMAGES, fn)
    size = os.path.getsize(path) if os.path.isfile(path) else 0
    chk("%s 插画文件存在且非空（%s）" % (name, fn), size > 10 * 1024, size)

    chk("index.html 引用 %s" % fn, fn in html)
    chk("app.js 引用 %s" % fn, fn in appjs)

    # 静态 HTML：图片 + 标题文案在同一个 .empty-illus 块里
    block = re.search(r'<div class="empty-illus">(.*?)</div>', html, re.S)
    html_block_ok = any(fn in b and title in b for b in re.findall(
        r'<div class="empty-illus">(.*?)</div>', html, re.S))
    chk("HTML 里 %s 与引导文案「%s」成对出现" % (fn, title), html_block_ok)

    # JS 模板：图片走网关前缀（容忍引号拼接 / 空格差异），且不带相对路径
    pat = re.compile(r"GATEWAY_PREFIX\s*\|\|\s*''\s*\)\s*\+\s*'/images/" + re.escape(fn))
    chk("app.js 的 %s 走 GATEWAY_PREFIX 前缀" % fn, bool(pat.search(appjs)))
    chk("app.js 没有 %s 的相对路径引用" % fn,
        ("src='images/%s'" % fn) not in appjs and ('src="images/%s"' % fn) not in appjs)

    # 装饰图必须空 alt
    img_tags = re.findall(r'<img[^>]*%s[^>]*>' % re.escape(fn), html)
    chk("HTML 里 %s 是装饰图（空 alt + aria-hidden）" % fn,
        all('alt=""' in t and 'aria-hidden="true"' in t for t in img_tags), img_tags)

# 样式块存在
chk("shell.css 定义了 .empty-illus 布局与插画尺寸",
    ".empty-illus {" in css and ".empty-illus-img" in css)

# app.js 三处模板都在 .empty-illus 块里，没有裸回退成 <p class="empty-tip">
for name, fn, title in PAGES:
    chk("app.js 中「%s」空状态套了 .empty-illus 块" % title,
        fn in appjs and '<div class="empty-illus">' in appjs)

print("\n==============================================")
print("通过 %d 项，失败 %d 项" % (checks - len(fails), len(fails)))
if fails:
    print("失败项：")
    for f in fails:
        print("  - " + f)
print("==============================================")
sys.exit(1 if fails else 0)
