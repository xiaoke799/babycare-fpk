#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""照护报表柱图几何门槛（node 型）。

为什么要有这道门：报表页画布上的图没有任何 DOM 可供断言。切错字段、日期
取错边、堆叠算错，页面上都只是"一张看起来还行的图"，肉眼和静态正则都抓
不到（仓库里 diapeer 趋势图就曾因为字段名写错而恒为空，图从来没画出来过，
但页面看不出异常）。

做法：把 app.js 里真实的 recordDateKey / drawCareTrendChart 原文抽出来，
在 node 里用假 canvas 跑一遍，录下每次 fillRect 的坐标与颜色，再按几何断言：
  · 只做早教的那天 → 橙色柱，且从基线起
  · 只做日常照护的那天 → 绿色柱，从基线起
  · 两者都有的那天 → 绿在下、橙紧贴其上（无缝隙、无重叠）
  · 日期取两边并集 → 只在早教数据里出现的日子也要有柱子
  · Y 轴刻度是整数等距档，且柱高按刻度上限缩放（不高出图）

每一条判据都配真负向对照（把实现改坏 ⇒ 对应判据必须转红），确保不是恒真。
找不到 node 时明确跳过并提示（与 verify_timeline_render.py 同一套做法）。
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
with open(APP_JS, encoding="utf-8") as f:
    JS = f.read()

# ---------- 抽取真实实现 ----------
i = JS.index("function recordDateKey")
j = JS.index("function renderSummaryCards", i)
RECORD_DATE = JS[i:j].rstrip()

k = JS.index("/**\n * 每日照护 / 早教次数")
m = JS.index("// 绘制成长趋势图", k)
DRAW = JS[k:m].rstrip()

chk("function drawCareTrendChart" in DRAW, "从 app.js 抽到真实的 drawCareTrendChart")
chk("function recordDateKey" in RECORD_DATE, "从 app.js 抽到真实的 recordDateKey")

# ---------- 假 canvas + 探针 ----------
HARNESS = r"""
// ---- 假 DOM / canvas：只录 fillRect 与 fillText ----
function makeCtx() {
    var calls = [];
    var style = '';
    return {
        calls: calls,
        get fillStyle() { return style; },
        set fillStyle(v) { style = v; },
        set strokeStyle(v) {}, set lineWidth(v) {}, set font(v) {}, set textAlign(v) {},
        beginPath: function () {}, moveTo: function () {}, lineTo: function () {},
        stroke: function () {}, clearRect: function () {}, arc: function () {},
        fill: function () {}, scale: function () {},
        measureText: function (t) { return { width: String(t || '').length * 6 }; },
        fillText: function (t, x, y) { calls.push({ kind: 'text', text: String(t), x: x, y: y }); },
        fillRect: function (x, y, w, h) {
            calls.push({ kind: 'rect', style: style, x: x, y: y, w: w, h: h });
        }
    };
}

var ctx = makeCtx();
var titleNode = { textContent: '' };
var canvas = {
    width: 0, height: 0,
    getContext: function () { return ctx; },
    getBoundingClientRect: function () { return { width: 700, height: 250 }; }
};
globalThis.window = { devicePixelRatio: 2 };
globalThis.document = {
    getElementById: function (id) {
        if (id === 'reportChart') return canvas;
        if (id === 'reportChartTitle') return titleNode;
        return null;
    }
};

__RECORD_DATE__

__DRAW__

// 4 天数据：只早教 / 只照护 / 都有 / 都没有（缺的那天不该出现柱子）
// 外加一天 5 次早教，用来卡 Y 轴刻度与柱高上限
var recs = [];
function add(day, n, type) {
    for (var i = 0; i < n; i++) recs.push({ start_time: day + ' 09:0' + i, event_type: type });
}
add('2026-12-01', 3, 'track_card');   // 只早教
add('2026-12-02', 2, 'bath');         // 只照护
add('2026-12-03', 2, 'grasp');        // 都有（早教 2）
add('2026-12-03', 1, 'bath');         // 都有（照护 1）
add('2026-12-05', 5, 'track_card');   // 早教 5 → 总量最大 5

var earlySet = new Set(['track_card', 'grasp']);
drawCareTrendChart(recs, earlySet);

process.stdout.write(JSON.stringify({
    title: titleNode.textContent,
    calls: ctx.calls
}));
"""


def find_node():
    node = shutil.which("node")
    if node:
        return node
    for cand in (r"C:\Program Files\nodejs\node.exe",
                 r"C:\Program Files\nodejs\node.exe",
                 "/usr/local/bin/node", "/usr/bin/node"):
        if os.path.exists(cand):
            return cand
    return None


NODE = find_node()


def probe(draw_src, record_src=RECORD_DATE):
    """跑一次探针，返回解析后的 {title, calls}；失败返回 (None, 错误信息)。"""
    js = HARNESS.replace("__RECORD_DATE__", record_src).replace("__DRAW__", draw_src)
    tmp = os.path.join(tempfile.gettempdir(), "care_chart_probe.js")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(js)
    try:
        r = subprocess.run([NODE, tmp], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90)
        if r.returncode != 0:
            return None, (r.stderr or "").strip()[:400]
        return json.loads(r.stdout), None
    except Exception as e:                      # noqa: BLE001
        return None, str(e)[:300]
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ---------- 几何判据 ----------
BASE_Y = 210.0          # height(250) - padding.bottom(40)
CHART_H = 250 - 34 - 40  # height - padding.top - padding.bottom
GREEN = "#2F8F6B"        # 设计令牌：照护绿
ORANGE = "#C08A2E"       # 设计令牌：早教琥珀
EPS = 0.6


def bars(result):
    """把柱子按 x 分组（同一根堆叠柱共用 x），滤掉图例的小方块。"""
    groups = {}
    for c in result["calls"]:
        if c["kind"] != "rect":
            continue
        if abs(c["w"] - 10) < 0.01:      # 图例色块
            continue
        groups.setdefault(round(c["x"], 2), []).append(c)
    return [groups[x] for x in sorted(groups)]


def texts(result):
    return [c["text"] for c in result["calls"] if c["kind"] == "text"]


def judge(result):
    """返回 {判据名: bool}。负向对照就是「把实现改坏后这里必须出现 False」。"""
    out = {}
    out["标题写成「每日照护 / 早教次数」"] = result["title"] == "每日照护 / 早教次数"

    groups = bars(result)
    # 4 天都有记录（12-04 没有），日期取并集才可能有 4 根
    out["4 根柱子（12-01/02/03/05，缺的 12-04 不画）"] = len(groups) == 4
    if len(groups) != 4:
        # 后面按位置取的判据会跟着失真，直接判红，不硬算
        for name in ("只做早教的那天：只有橙柱且从基线起",
                     "只做照护的那天：只有绿柱且从基线起",
                     "两样都有的那天：绿在下、橙紧贴其上",
                     "柱高按刻度上限缩放，不高出图"):
            out[name] = False
        out["Y 轴刻度是整数等距档（0/2/4/6/8），无重复"] = False
        return out

    only_early, only_daily, mixed, peak = groups[0], groups[1], groups[2], groups[3]

    out["只做早教的那天：只有橙柱且从基线起"] = (
        len(only_early) == 1 and only_early[0]["style"] == ORANGE
        and abs(only_early[0]["y"] + only_early[0]["h"] - BASE_Y) < EPS)

    out["只做照护的那天：只有绿柱且从基线起"] = (
        len(only_daily) == 1 and only_daily[0]["style"] == GREEN
        and abs(only_daily[0]["y"] + only_daily[0]["h"] - BASE_Y) < EPS)

    green = [c for c in mixed if c["style"] == GREEN]
    orange = [c for c in mixed if c["style"] == ORANGE]
    out["两样都有的那天：绿在下、橙紧贴其上"] = (
        len(green) == 1 and len(orange) == 1
        and abs(green[0]["y"] + green[0]["h"] - BASE_Y) < EPS
        and abs(orange[0]["y"] + orange[0]["h"] - green[0]["y"]) < EPS)

    # 最大总量 5 → step=2、axisMax=8，最高柱应占 5/8 图高（不是压满）
    peak_orange = [c for c in peak if c["style"] == ORANGE]
    out["柱高按刻度上限缩放，不高出图"] = (
        len(peak_orange) == 1
        and abs(peak_orange[0]["h"] - CHART_H * 5 / 8) < EPS
        and all(c["y"] >= 34 - EPS for c in peak))

    ax = [t for t in texts(result) if re.fullmatch(r"-?\d+", t)]
    out["Y 轴刻度是整数等距档（0/2/4/6/8），无重复"] = ax == ["0", "2", "4", "6", "8"]
    # 30 根柱子不标日期，读者没法知道「哪天的绿柱少」—— 其他三个 tab 都有日期。
    out["X 轴有 MM-DD 日期标签"] = sum(
        1 for t in texts(result) if re.fullmatch(r"\d{2}-\d{2}", t)) >= 2
    return out


if __name__ == "__main__":
    print("=== ① 真实图表函数在假 canvas 上跑，按几何断言 ===")
    if not NODE:
        print("提示：没找到 node，跳过照护柱图探针（不做假绿判定）")
        sys.exit(0)

    good, err = probe(DRAW)
    if good is None:
        chk(False, "探针能跑通（图表函数本身报错时页面只会是一张白图）", err)
    else:
        verdict = judge(good)
        for name, ok in verdict.items():
            chk(ok, name)
        if not all(verdict.values()):
            print("  探针原始调用：", json.dumps(good["calls"][:12], ensure_ascii=False))

    print()
    print("=== ② 真负向对照：把实现改坏，对应判据必须转红 ===")

    cases = [
        ("日期只取日常照护（丢掉只做早教的那天）",
         DRAW.replace("Array.from(new Set([...Object.keys(earlyByDay), ...Object.keys(dailyByDay)]))",
                      "Object.keys(dailyByDay)"),
         "4 根柱子（12-01/02/03/05，缺的 12-04 不画）"),
        ("堆叠改成从基线直接起（橙柱压住绿柱）",
         DRAW.replace("ctx.fillRect(x, baseY - dailyH - earlyH, barWidth, earlyH)",
                      "ctx.fillRect(x, baseY - earlyH, barWidth, earlyH)"),
         "两样都有的那天：绿在下、橙紧贴其上"),
        ("柱高改用实际最大值缩放（会捅出图顶）",
         DRAW.replace("/ axisMax);", "/ maxVal);"),
         "柱高按刻度上限缩放，不高出图"),
        ("刻度退回 ceil(max*i/4)（印出 0/2/3/4/5 这种）",
         DRAW.replace("ctx.fillText(String(step * i), padding.left - 5, y + 4);",
                      "ctx.fillText(String(Math.ceil(maxVal * (i / 4))), padding.left - 5, y + 4);"),
         "Y 轴刻度是整数等距档（0/2/4/6/8），无重复"),
    ]
    for label, mutated, expect_red in cases:
        chk(mutated != DRAW, "对照：确实改坏了「%s」" % label)
        res, perr = probe(mutated)
        if res is None:
            # 改坏到跑不起来也算判据能抓住，但要说清楚不是静默绿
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
