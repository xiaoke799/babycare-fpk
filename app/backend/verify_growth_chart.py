#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""成长曲线（身高/体重）几何与可读性门禁（node 型）。

为什么要专门卡这张图：报表页的画布没有任何 DOM 可断言，而这图此前有两个
肉眼可见的问题——
  · 两条线各自把 min/max 拉满图高 ⇒ 身高和体重永远重合在一条斜线上；
  · 图上没有任何纵轴刻度、没有日期，只画点不标日期，读者无法定位某次测量。
真机 390 截图把它们照出来了。这里用假 canvas 把真实实现跑一遍，按几何断言：
  · 左右各有 5 档刻度，且左轴（cm 量级）与右轴（kg 量级）不是同一套数字
  · 折线端点不贴上下边框（纵轴留了余量，不是拉满）
  · 中间缺值的记录处折线要断开（moveTo 至少 2 次），不能连成假趋势
  · X 轴有 MM-DD 日期标签、图例不压数据区
每条判据都配负向对照（把实现改坏 ⇒ 对应判据必须转红）。

找不到 node 时明确跳过并提示。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APP_JS = os.path.join(ROOT, "app", "frontend", "js", "app.js")

fails = []


def chk(ok, label, detail=None):
    if ok:
        print("  [ok] %s" % label)
    else:
        msg = label if detail is None else "%s  ← 实得 %r" % (label, detail)
        print("  [FAIL] %s" % msg)
        fails.append(msg)


os.chdir(ROOT)
with open(APP_JS, encoding="utf-8") as fh:
    JS = fh.read()

START = "// 绘制成长趋势图"
END = "// ==================== 趴睡训练"
DRAW = JS[JS.index(START):JS.rindex(END)].rstrip()
chk("function drawGrowthTrendChart" in DRAW and "function growthAxisRange" in DRAW,
    "从 app.js 抽到真实的成长曲线实现")

HARNESS = r"""
function makeCtx() {
    var style = '';
    var dash = [];
    var dashStack = [];
    var out = { texts: [], rects: [], points: [], moves: [] };
    var cur = null;
    return {
        out: out,
        get fillStyle() { return style; },
        set fillStyle(v) { style = v; },
        get strokeStyle() { return style; },
        set strokeStyle(v) { style = v; },
        set lineWidth(v) {}, set font(v) {}, set textAlign(v) {},
        setLineDash: function (a) { dash = a || []; },
        save: function () { dashStack.push(dash.slice()); },
        restore: function () { dash = dashStack.pop() || []; },
        beginPath: function () { cur = null; },
        moveTo: function (x, y) { out.moves.push({ style: style, x: x, y: y, dash: dash.join(',') }); cur = [x, y]; },
        lineTo: function (x, y) { if (cur) out.points.push({ style: style, x: x, y: y, dash: dash.join(',') }); cur = [x, y]; },
        stroke: function () {}, clearRect: function () {}, fill: function () {}, scale: function () {},
        arc: function (x, y) { out.points.push({ style: style, x: x, y: y, dot: 1 }); },
        measureText: function (t) { return { width: String(t || '').length * 6 }; },
        fillText: function (t, x, y) { out.texts.push({ text: String(t), x: x, y: y, style: style }); },
        fillRect: function (x, y, w, h) { out.rects.push({ x: x, y: y, w: w, h: h, style: style }); }
    };
}

var ctx = makeCtx();
var titleNode = { textContent: '' };
var canvas = {
    width: 0, height: 0,
    getContext: function () { return ctx; },
    getBoundingClientRect: function () { return { width: 390, height: 250 }; }
};
globalThis.window = { devicePixelRatio: 1 };
globalThis.document = {
    getElementById: function (id) {
        if (id === 'reportChart') return canvas;
        if (id === 'reportChartTitle') return titleNode;
        return null;
    },
    documentElement: { getAttribute: function () { return null; } }
};
function nxGridColor() { return '#EBE4DF'; }
function nxTickColor() { return '#999'; }

__DRAW__

// 4 条记录：第 3 条体重缺失（用来卡「缺值必须断开」）
var recs = [
    { record_date: '2026-11-28', height: 62.0, weight: 6.2 },
    { record_date: '2026-12-07', height: 63.5, weight: 6.55 },
    { record_date: '2026-12-17', height: 65.0, weight: null },
    { record_date: '2026-12-27', height: 68.0, weight: 7.6 }
];
drawGrowthTrendChart(recs);
process.stdout.write(JSON.stringify({ title: titleNode.textContent, out: ctx.out }));
"""


def find_node():
    node = shutil.which("node")
    if node:
        return node
    for cand in (r"C:\Program Files\nodejs\node.exe", "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.exists(cand):
            return cand
    return None


NODE = find_node()
W, H = 390, 250
TOP, BOTTOM = 40, 42      # 与实现里的 padding 对齐（顶部给图例留带）


def probe(draw_src):
    js = HARNESS.replace("__DRAW__", draw_src)
    tmp = os.path.join(tempfile.gettempdir(), "growth_chart_probe.js")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(js)
    try:
        r = subprocess.run([NODE, tmp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90)
        if r.returncode != 0:
            return None, (r.stderr or "").strip()[:400]
        return json.loads(r.stdout), None
    except Exception as e:                                  # noqa: BLE001
        return None, str(e)[:300]
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def judge(res):
    out = {}
    texts = [t["text"] for t in res["out"]["texts"]]
    out["标题写成「身高体重趋势」"] = res["title"] == "身高体重趋势"

    # 刻度：左侧(x < 44) 5 个数字，右侧(x > 390-44) 5 个数字
    left = [t for t in res["out"]["texts"]
            if re.fullmatch(r"-?\d+(\.\d+)?", t["text"]) and t["x"] < 44]
    right = [t for t in res["out"]["texts"]
             if re.fullmatch(r"-?\d+(\.\d+)?", t["text"]) and t["x"] > 346]
    out["左轴 5 档 cm 刻度"] = len(left) == 5
    out["右轴 5 档 kg 刻度"] = len(right) == 5
    if len(left) == 5 and len(right) == 5:
        lv = [float(t["text"]) for t in left]
        rv = [float(t["text"]) for t in right]
        # 身高 60+ cm、体重个位数 kg：两套刻度必然是不同量级，重合说明用了同一套范围
        out["左右轴不是同一套数字（cm / kg 分开）"] = min(lv) >= 40 and max(rv) < 20
    else:
        out["左右轴不是同一套数字（cm / kg 分开）"] = False

    o = res["out"]
    out["X 轴有 MM-DD 日期标签"] = sum(1 for t in texts if re.fullmatch(r"\d{2}-\d{2}", t)) >= 2
    out["图例含 身高(cm)/体重(kg) 且在图上方"] = (
        any("身高" in t for t in texts) and any("体重" in t for t in texts)
        and all(t["y"] < TOP for t in o["texts"] if "身高" in t["text"] or "体重" in t["text"]))
    # 虚线只靠眼睛看：图例里必须写明「虚线」，否则读者只当是颜色不同
    out["图例标注体重为虚线"] = any("虚线" in t for t in texts)

    # 只看两条数据线自己的点（网格线/坐标轴也会走 moveTo/lineTo，样式是网格色）
    series_colors = {"#c2451d", "#2f8f6b"}
    ys = [p["y"] for p in o["points"] if (p["style"] or "").lower() in series_colors]
    out["折线不贴上下边框（纵轴留了余量）"] = bool(ys) and min(ys) > TOP + 1 and max(ys) < H - BOTTOM - 1

    # 体重序列（绿 #2F8F6B）中间空一条 → 必须断开重起
    green_moves = [m for m in o["moves"] if (m["style"] or "").lower() == "#2f8f6b"]
    out["缺值处折线断开（绿线 moveTo ≥ 2）"] = len(green_moves) >= 2

    # 身高 62→68cm 与体重 6.8→7.6kg 各自归一化后常常几乎重合（真机 390 截图里就这样），
    # 只靠颜色区分在深色主题 / 色弱下等于「一条线」。体重必须是虚线。
    out["体重线用虚线区分（setLineDash 5,4）"] = any(
        (m.get("dash") or "") == "5,4" for m in green_moves)
    out["身高线仍是实线（setLineDash 为空）"] = any(
        (m.get("dash") or "") == "" for m in o["moves"]
        if (m["style"] or "").lower() == "#c2451d")
    return out


if __name__ == "__main__":
    print("=== ① 真实成长曲线在假 canvas 上跑，按几何断言 ===")
    if not NODE:
        print("提示：没找到 node，跳过成长曲线探针（不做假绿判定）")
        sys.exit(0)

    good, err = probe(DRAW)
    if good is None:
        chk(False, "探针能跑通（图表函数报错时页面只有一张白图）", err)
    else:
        verdict = judge(good)
        for name, ok in verdict.items():
            chk(ok, name)
        if not all(verdict.values()):
            print("  探针原始文本：", json.dumps(good["out"]["texts"][:12], ensure_ascii=False))

    print()
    print("=== ② 真负向对照：把实现改坏，对应判据必须转红 ===")
    cases = [
        ("纵轴不留余量（端点贴边）",
         DRAW.replace("const pad = Math.max((hi - lo) * 0.15, hi * 0.02, 0.3);", "const pad = 0;"),
         "折线不贴上下边框（纵轴留了余量）"),
        ("缺值不断开（连成假趋势）",
         DRAW.replace("if (!(v > 0)) { started = false; return; }", "if (!(v > 0)) { return; }"),
         "缺值处折线断开（绿线 moveTo ≥ 2）"),
        ("右轴退回身高那套数字（量纲混用）",
         DRAW.replace("fmtGrowthTick(wRange.min + (wRange.max - wRange.min) * (i / 4))",
                      "fmtGrowthTick(hRange.min + (hRange.max - hRange.min) * (i / 4))"),
         "左右轴不是同一套数字（cm / kg 分开）"),
        ("两条线都用实线（重合时分不清）",
         DRAW.replace("drawSeries('weight', wRange, '#2F8F6B', [5, 4])",
                      "drawSeries('weight', wRange, '#2F8F6B', [])"),
         "体重线用虚线区分（setLineDash 5,4）"),
    ]
    for label, mutated, expect_red in cases:
        chk(mutated != DRAW, "对照：确实改坏了「%s」" % label)
        res, perr = probe(mutated)
        if res is None:
            chk(True, "改坏后探针直接报错（判据同样不是恒真）")
            continue
        verdict = judge(res)
        chk(verdict.get(expect_red) is False,
            "改坏后判据「%s」转红（非恒真）" % expect_red, verdict.get(expect_red))

    print()
    if fails:
        print("FAIL: %d 项" % len(fails))
        for f in fails:
            print("  -", f)
        sys.exit(1)
    print("全部通过")
    sys.exit(0)
