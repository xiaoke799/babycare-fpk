#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：周报 / 月报「分享图」（离线 canvas 长图）。

为什么需要这道门禁：分享图是唯一会被「带出 NAS」的东西——家里人看到的是这张图，
不是页面。所以三类错误最要命：
  1) 报告还没加载好就点分享，画出一张全零图，看起来像「宝宝这周什么都没吃」；
  2) 生成失败只在 console 里报错，弹窗永远停在「正在生成...」，用户以为卡死；
  3) 图本身画歪（单位压住数字、睡眠写 8.3333 小时），发出去就是错的。

这些都不会让页面白屏，接口也全 200，只能靠门禁盯。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
APP_JS = os.path.join(ROOT, "app", "frontend", "js", "app.js")
INDEX = os.path.join(ROOT, "app", "frontend", "index.html")
CSS = os.path.join(ROOT, "app", "frontend", "css", "main.css")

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


def func_body(src, name):
    """取 `function name(` 或 `name = (...) =>` 的函数体（按大括号配平）。"""
    m = re.search(r"(?:function\s+" + re.escape(name) + r"\s*\(|(?:const|let|var)\s+" +
                  re.escape(name) + r"\s*=\s*(?:async\s*)?\([^)]*\)\s*=>\s*\{)", src)
    if not m:
        return ""
    i = src.index("{", m.end() - 1)
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[i:j + 1]
    return ""


js = read(APP_JS)
html = read(INDEX)
css = read(CSS)

print("\n[1] 入口与弹窗结构")
chk("页面有「分享图」按钮", 'id="shareReportBtn"' in html)
btn = re.search(r'<button[^>]*id="shareReportBtn"[^>]*>', html)
chk("分享图按钮存在", bool(btn), btn)
chk("分享图按钮不是视图页签样式（不与 本周/本月 同 class）",
    bool(btn) and 'periodic-tab' not in btn.group(0) and 'class="periodic-share"' in btn.group(0),
    btn.group(0) if btn else "")
chk("分享弹窗 reportShareModal 存在", 'id="reportShareModal"' in html)
for el in ("reportShareImg", "reportShareTip", "downloadReportBtn", "closeReportShareModal"):
    chk("弹窗内有 %s" % el, ('id="%s"' % el) in html)

print("\n[2] 数据来源：只认页面已加载的那一份")
load = func_body(js, "loadPeriodicReport")
chk("loadPeriodicReport 存在", bool(load))
chk("成功时缓存报告体 _periodicReportData = d", "_periodicReportData = d" in load)
chk("成功时启用分享按钮", re.search(r"shareBtn\.disabled\s*=\s*false", load) is not None)
chk("失败时清空缓存（不留旧数据）", re.search(r"_periodicReportData\s*=\s*null", load) is not None)
chk("失败时禁用分享按钮", re.search(r"shareBtn\.disabled\s*=\s*true", load) is not None)

click = func_body(js, "renderReportShareCard")
render = click
chk("renderReportShareCard 存在", bool(render))
chk("渲染不再发请求（只用已缓存数据）", ("api(" not in render) and ("fetch(" not in render))
handler_at = js.find("shareReportBtn')?.addEventListener")
onclick = js[handler_at:handler_at + 600] if handler_at >= 0 else ""
chk("点分享前先判空，没数据只提示不画图",
    bool(onclick) and ("_periodicReportData" in onclick) and ("return" in onclick) and
    ("showToast" in onclick), onclick[:80])

print("\n[3] 空周期与失败：不许画全零图、不许卡在「正在生成...」")
chk("空周期有占位文案（这个周期还没有记录）", "这个周期还没有记录" in render)
chk("空周期判断覆盖奶量 / 睡眠 / 尿布 / 早教 / 补剂 / 发热 / 里程碑",
    all(k in render for k in ("feeding_count", "feeding_ml", "sleep_minutes", "diaper_count",
                              "early_items", "supplement_count", "fever_count", "milestone_count")))
chk("生成失败把原因写进提示（不是只 console）",
    re.search(r"catch\s*\(err\)[\s\S]{0,400}fail\(", render) is not None)
chk("fail() 同时隐藏 img、显示 tip",
    re.search(r"tip\.style\.display\s*=\s*''", render) is not None and
    re.search(r"img\.style\.display\s*=\s*'none'", render) is not None)

print("\n[4] 图形本身：尺寸、单位、口径")
chk("画布宽 750（微信里可读）", re.search(r"const\s+W\s*=\s*750", render) is not None)
chk("画布有确定高度（不靠无限长条撑版面）",
    re.search(r"const\s+H\s*=\s*isEmpty \? \d{3,4} : Math\.round\(", render) is not None)
chk("用 img 承载 dataURL（canvas 长按无保存菜单）",
    "toDataURL" in render and re.search(r"img\.src\s*=\s*canvas\.toDataURL", render) is not None)

# 单位位置必须用「数值当前字号」量宽度：量之前最近一次 ctx.font 必须是 30px bold。
fonts = re.findall(r"ctx\.font\s*=\s*[`'\"]([^`'\"]+)[`'\"]", render[:render.index("const vW")]) \
    if "const vW" in render else []
chk("单位宽度按数值自己的字号（30px bold）量，不会压到数字上",
    "const vW" in render and bool(fonts) and "30px" in fonts[-1], fonts[-1] if fonts else None)
chk("数值 + 单位整组水平居中（startX = cx - 总宽/2）",
    "const startX" in render and re.search(r"cx\s*-\s*\(vW \+ gap \+ uW\) / 2", render) is not None)
chk("不再用 12px 字号去量 30px 的数字（负向对照）",
    re.search(r"ctx\.measureText\(String\(cell\.value\)\)", render) is None)

# 第二行指标曾经按 i 取 x，直接画到画布外（真机上「第二行凭空消失」）
chk("指标网格 x 按 i % 4 归位（第二行不会跑出 750 宽画布）",
    re.search(r"colW \* \(i % 4\)", render) is not None)
chk("负向对照：没有 colW * i 这种直接拿序号当列号的写法",
    re.search(r"colW \* i\b", render) is None)
chk("画布高度按内容算（空周期 620，有数据按趋势底边 +118）",
    re.search(r"isEmpty \? 620 : Math\.round\(plotBottom \+ 118\)", render) is not None)
chk("右轴留够宽度（padR = 104），「10.2h」不会溢出白卡",
    re.search(r"padR = 104", render) is not None)
chk("千分位分组（10010 ml → 10,010 ml）",
    "const grp = (v) => String(v).replace(" in render)

chk("睡眠小时保留 1 位（不出现 8.3333 小时）",
    re.search(r"Math\.round\(\(cur\.sleep_minutes \|\| 0\) / 6\) / 10", render) is not None)
chk("睡眠环比同样按 1 位小数格式化", "Math.round(v / 6) / 10" in render)
chk("上期为 0 / 缺数据时写「上期无数据」而不是 +0%", "上期无数据" in render)
chk("奶量单位写 ml、次数写 次", "'ml'" in render and "'次'" in render)
chk("底部写明数据留在自己 NAS", "数据保存在你自己的 NAS" in render)

print("\n[5] 下载与样式")
dl = func_body(js, "downloadReportCard")
chk("downloadReportCard 存在", bool(dl))
chk("没生成图时下载只提示，不抛异常", "还没有生成图片" in dl)
chk("文件名区分周报 / 月报", ("月报" in dl and "周报" in dl) and "getToday()" in dl)
chk("样式 .periodic-share 存在", ".periodic-share" in css)
chk("样式有禁用态（未加载时置灰）", re.search(r"\.periodic-share:disabled", css) is not None)
chk("分享长图 img 样式存在", "#reportShareImg" in css)

print("\n" + "=" * 60)
print("通过 %d 项，失败 %d 项" % (checks - len(fails), len(fails)))
if fails:
    print("失败明细：")
    for f in fails:
        print("  - " + f)
    sys.exit(1)
print("分享图门禁全部通过")
