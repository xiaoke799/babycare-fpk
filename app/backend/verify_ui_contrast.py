# -*- coding: utf-8 -*-
"""文字可读性门禁（WCAG AA 对比度）

起因是真机截图：睡眠页「本周概览」四个数值（平均睡眠 / 入睡时间 / 睡眠次数 / 质量评分）
在手机上几乎看不见，只剩标题的 📊 有颜色。量出来的原因有两个，都不是"设计不够好看"：

  1. 这块卡片是**半透明浅色渐变底 + color: white** —— 白字压在 #FFF7F2 上，
     对比度 1.05:1。这不是"淡"，是等于没写。
  2. 品牌主色 #FFAD7A 被当成**文字色**用了 41 处（「2小时36分前」这类橙色数值）：
     1.72:1。主色是给填充/进度条/边框用的，当文字用必然虚。
     同时 --text-secondary #8A8A8A（3.26:1）、--text-light #B5A8A0（2.19:1）
     也都在 AA 线以下，于是"今天 2次 · 共5小时5分"这类说明文字整体发灰。

所以这个门禁只钉三件事：
  A. 文字令牌（--text-*、--primary-text）在浅色底和深色底上都必须 ≥ 4.5:1；
  B. 品牌主色不得再作为文字色出现（文字另走 --primary-text）；
  C. 「白字 + 浅底」这种结构性错误不许复活（按块检查，不是全局搜索）。

不检查：字体、间距、图标、动效——这些不是可读性问题，用对比度去管只会误报。
"""
import os
import re
import sys

CSS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                   "..", "frontend", "css", "main.css")

PASSED, FAILED = [], []


def check(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    line = ("PASS  " if cond else "FAIL  ") + name
    if detail is not None and not cond:
        line += "\n        <- " + str(detail)
    print(line)


# ---------- 颜色与对比度 ----------
def parse_hex(s):
    s = s.strip().lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))


def _lin(c):
    c = c / 255.0
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def luminance(rgb):
    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast(fg, bg):
    a, b = luminance(fg), luminance(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def over(fg_rgb, bg_rgb, alpha):
    """把带透明度的前景合成到不透明底色上（浏览器实际渲染出来的颜色）"""
    return tuple(round(fg_rgb[i] * alpha + bg_rgb[i] * (1 - alpha)) for i in range(3))


# ---------- 读 CSS ----------
def read_css():
    with open(CSS, encoding="utf-8") as f:
        return f.read()


def token_block(src, opener):
    """取出某个选择器块的原文（只取第一个）"""
    m = re.search(re.escape(opener) + r"\s*\{", src)
    if not m:
        return ""
    depth, i = 0, m.end() - 1
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[m.end():i]
        i += 1
    return ""


def tokens(block):
    out = {}
    for name, val in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block):
        out[name] = val.strip()
    return out


def rule_block(src, selector):
    """取某条规则（选择器完全匹配）的块内文本"""
    m = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{", src)
    if not m:
        return None
    depth, i = 0, m.end() - 1
    while i < len(src):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[m.end():i]
        i += 1
    return None


def main():
    src = read_css()
    light = tokens(token_block(src, ":root"))
    dark = tokens(token_block(src, '[data-theme="dark"]'))

    # A. 文字令牌对比度 —— 浅色主题
    bg = parse_hex(light.get("--bg-color", "#FFFFFF"))
    card = parse_hex(light.get("--card-bg", "#FFFFFF"))
    light_text = ["--text-primary", "--text-secondary", "--text-light", "--primary-text"]
    for t in light_text:
        if t not in light:
            check("浅色：%s 已定义" % t, False, "CSS 里没有这个令牌")
            continue
        fg = parse_hex(light[t])
        for surface, surface_rgb in (("--bg-color", bg), ("--card-bg", card)):
            ratio = contrast(fg, surface_rgb)
            check("浅色：%s 对 %s ≥ 4.5:1" % (t, surface),
                  ratio >= 4.5, "%s %s 实测 %.2f:1" % (t, light[t], ratio))

    # 深色主题：--text-* 与 --primary-text 在深底上同样要够亮
    dbg = parse_hex(dark.get("--bg-color", "#000000"))
    dcard = parse_hex(dark.get("--card-bg", "#000000"))
    for t in light_text:
        if t not in dark:
            check("深色：%s 已定义" % t, False, "深色主题没有覆盖这个令牌")
            continue
        fg = parse_hex(dark[t])
        for surface, surface_rgb in (("--bg-color", dbg), ("--card-bg", dcard)):
            ratio = contrast(fg, surface_rgb)
            check("深色：%s 对 %s ≥ 4.5:1" % (t, surface),
                  ratio >= 4.5, "%s %s 实测 %.2f:1" % (t, dark[t], ratio))

    # B. 品牌主色不得再当文字色（border-color 不算：正则用后行断言排掉）
    as_text = re.findall(r"(?<![-\w])color:\s*var\(--primary-color\)", src)
    check("主色不再作为文字色使用", len(as_text) == 0,
          "还有 %d 处 color: var(--primary-color)，应改用 var(--primary-text)" % len(as_text))

    # C. 结构：白字不许配浅底（逐块查，避免误伤 header 上的玻璃按钮）
    summary = rule_block(src, ".sleep-weekly-summary")
    check("本周概览卡片存在且不再写死白字", summary is not None and
          not re.search(r"(?<![-\w])color:\s*(white|#fff\b|#ffffff)", summary),
          "块内仍有 color: white")
    check("本周概览卡片文字走 --text-primary",
          summary is not None and "color: var(--text-primary)" in summary,
          summary)

    # 卡片底色是 18% 的主色叠在页面底色上：合成后四组数值仍要 ≥ 7:1（小字里的最小值也够用）
    if summary:
        alphas = [float(a) for a in re.findall(r"rgba\([^)]*?,\s*(0?\.\d+)\s*\)", summary)]
        stops = re.findall(r"rgba\((\d+),\s*(\d+),\s*(\d+),\s*(0?\.\d+)\)", summary)
        if stops:
            worst = None
            for r, g, b, a in stops:
                comp = over((int(r), int(g), int(b)), bg, float(a))
                ratio = contrast(parse_hex(light["--text-primary"]), comp)
                worst = ratio if worst is None else min(worst, ratio)
            check("本周概览：--text-primary 叠在卡片合成底色上 ≥ 7:1",
                  worst >= 7.0, "实测最差 %.2f:1（合成后 %s）" % (worst, comp))
        else:
            check("本周概览：卡片底色可解析", False, "没找到 rgba 渐变断点")

    item = rule_block(src, ".weekly-stat-item")
    check("本周概览：数值格是不透明面板（浅色下 alpha ≥ 0.5）",
          item is not None and max(
              [float(a) for a in re.findall(r"background:\s*rgba\([^)]*?,\s*(0?\.\d+)\s*\)", item)] or [0]
          ) >= 0.5, item)

    strong = rule_block(src, ".weekly-stat-item strong")
    check("本周概览：数值显式指定 --text-primary",
          strong is not None and "color: var(--text-primary)" in strong, strong)

    label = rule_block(src, ".weekly-stat-label")
    check("本周概览：标签走 --text-secondary（且不靠 opacity 压暗）",
          label is not None and "color: var(--text-secondary)" in label
          and "opacity" not in label, label)

    # 深色主题下数值格要换成深色面板，否则浅字压白格
    dsp = rule_block(src, '[data-theme="dark"] .weekly-stat-item')
    check("本周概览：深色主题有独立的面板底色覆盖", dsp is not None and "background" in dsp, dsp)

    # ---------- D. 语义色当文字：每种状态色都必须有「文字版」令牌 ----------
    # 起因：--success-color #4CAF84 / --danger-color #FF7A7A / --warning-color #F5B971
    # 是填充色，直接当文字写在 #FFF7F2 上只有 2.55 / 2.39 / 1.64:1；
    # 深色主题更糟——业务里写死的 #C62828、#2E7D32、#065F46 压到 #362B29 上只有 2.8~3.1:1。
    semantic_text = ["--primary-strong-text", "--success-text", "--warning-text",
                     "--danger-text", "--info-text", "--accent-text"]
    for theme_name, tmap, bg_rgb, card_rgb in (
            ("浅色", light, bg, card),
            ("深色", dark, dbg, dcard)):
        for t in semantic_text:
            if t not in tmap:
                check("%s：%s 已定义" % (theme_name, t), False, "主题里没有这个令牌")
                continue
            fg = parse_hex(tmap[t])
            for surface, surface_rgb in (("--bg-color", bg_rgb), ("--card-bg", card_rgb)):
                ratio = contrast(fg, surface_rgb)
                check("%s：%s 对 %s ≥ 4.5:1" % (theme_name, t, surface),
                      ratio >= 4.5, "%s %s 实测 %.2f:1" % (t, tmap[t], ratio))

    # ---------- E. 文字色只许来自「文字令牌」（这条是主题切换不返工的结构保证） ----------
    # 白/继承单独放行：它们压在品牌填充上的可读性是另一件事（见报告里的待决项）。
    TEXT_TOKENS = set(["--text-primary", "--text-secondary", "--text-light",
                       "--primary-text", "--text-on-dark", "--on-primary-ink",
                       "--chip-teal-text"] + semantic_text)
    FILL_TOKENS = ["--primary-color", "--primary-strong", "--primary-dark",
                   "--secondary-color", "--success-color", "--warning-color", "--danger-color"]
    body = re.sub(r"/\*.*?\*/", lambda m: " " * len(m.group(0)), src, flags=re.S)
    decls = re.findall(r"(?<![-\w])color\s*:\s*([^;}{]+)", body)
    bad_fill, bad_hex, allowed_white = [], [], 0
    for raw in decls:
        v = re.sub(r"\s*!\s*important$", "", raw.strip(), flags=re.I)
        if re.fullmatch(r"var\((--[\w-]+)\)", v):
            tok = re.fullmatch(r"var\((--[\w-]+)\)", v).group(1)
            if tok in TEXT_TOKENS:
                continue
            bad_fill.append("%s（%s）" % (tok, "填充色当文字" if tok in FILL_TOKENS else "未登记令牌"))
        elif v.lower() in ("white", "#fff", "#ffffff", "inherit", "currentcolor", "transparent"):
            allowed_white += 1
        elif v.lower().startswith("rgba(255"):
            allowed_white += 1
        else:
            bad_hex.append(v)
    check("文字色只走文字令牌（填充色不得当文字）", not bad_fill,
          "%d 处：%s" % (len(bad_fill), "; ".join(sorted(set(bad_fill))[:6])))
    check("文字色不再写裸 hex（否则主题切换必糊）", not bad_hex,
          "%d 处未被令牌覆盖：%s" % (len(bad_hex), "; ".join(sorted(set(bad_hex))[:8])))

    # 三个「压在特定底色上」的令牌：它们的底色不随主题变，所以单独钉对比度。
    for tok, backdrop, need in (("--on-primary-ink", "--primary-color", 4.5),
                                ("--text-on-dark", "#23262E", 4.5),
                                ("--chip-teal-text", "#E0F7FA", 4.5)):
        for theme_name, tmap in (("浅色", light), ("深色", dark)):
            if tok not in tmap:
                check("%s：%s 已定义" % (theme_name, tok), False, "主题里没有这个令牌")
                continue
            back = tmap.get(backdrop, backdrop)
            ratio = contrast(parse_hex(tmap[tok]), parse_hex(back))
            check("%s：%s 对 %s ≥ %.1f:1" % (theme_name, tok, backdrop, need),
                  ratio >= need, "%s %s 实测 %.2f:1" % (tok, tmap[tok], ratio))

    # ---------- F. 主题切换：底色也必须跟着主题走 ----------
    # 结构错误有两种，方向相反：
    #   a) 写死浅色底 + 主题文字令牌 → 深色主题下浅字压浅底（本轮引入的风险点）；
    #   b) 主题令牌缺失 → 切换后颜色不变，等于没做深色。
    SURFACES = ["--surface-1", "--surface-muted", "--tint-danger", "--tint-danger-strong",
                "--tint-warning", "--tint-accent", "--tint-success", "--tint-info", "--tint-brand"]
    for t in SURFACES:
        for theme_name, tmap in (("浅色", light), ("深色", dark)):
            check("%s：%s 已定义" % (theme_name, t), t in tmap, "主题里没有这个令牌")

    # 每种面（含主色填充）上，正文/次要文字都要够读
    for theme_name, tmap in (("浅色", light), ("深色", dark)):
        fg_main = parse_hex(tmap.get("--text-primary", "#000000"))
        fg_sec = parse_hex(tmap.get("--text-secondary", "#000000"))
        for t in SURFACES:
            if t not in tmap:
                continue
            ratio = contrast(fg_main, parse_hex(tmap[t]))
            check("%s：--text-primary 在 %s 上 ≥ 4.5:1" % (theme_name, t),
                  ratio >= 4.5, "%s %s 实测 %.2f:1" % (t, tmap[t], ratio))
        # 次要文字只要求在高亮面上成立（tint/surface 都是浅/暗面）
        worst = min(contrast(fg_sec, parse_hex(tmap[t])) for t in SURFACES if t in tmap)
        check("%s：--text-secondary 在所有面（含 tint）上最差 ≥ 4.5:1" % theme_name,
              worst >= 4.5, "最差 %.2f:1" % worst)

    # 「浅底 + 主题文字」= 深色下必糊，逐块查
    light_bare = []
    for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
        m_bg = re.search(r"(?<![-\w])background(?:-color)?\s*:\s*(#[0-9a-fA-F]{3,6})\s*;", decl)
        m_fg = re.search(r"(?<![-\w])color\s*:\s*var\((--[\w-]+)\)", decl)
        if not (m_bg and m_fg):
            continue
        lum_bg = luminance(parse_hex(m_bg.group(1)))
        if lum_bg > 0.6 and m_fg.group(1) in TEXT_TOKENS:
            light_bare.append(" ".join(sel.split())[:34])
    check("没有「写死浅底 + 主题文字」的组合（否则深色主题自相矛盾）",
          not light_bare, "%d 处：%s" % (len(light_bare), "; ".join(light_bare[:6])))

    # ---------- G. 白字不许压在品牌填充上（第三十三轮关闭的待决项） ----------
    # A 案：品牌填充色一律不动，改的是压在上面的文字 —— 走深墨 --on-primary-ink。
    # 依据：白字对 #FFAD7A 是 1.82:1、对 #FF86A1 是 2.29:1，两套主题都不达 AA；
    # 深墨 #4A2B1A 对这几个填充最差也有 5.56:1，而品牌主色不需要被改深（视觉不变）。
    WHITE_ON_FILL = re.compile(r"(?<![-\w])color\s*:\s*(white|#fff|#ffffff)\s*;", re.I)
    FILL_ANY = re.compile(r"background(?:-color|-image)?\s*:[^;]*?"
                          r"(--primary-color|--primary-light|--primary-dark|--secondary-color)")
    white_on_fill = []
    for sel, decl in re.findall(r"([^{}]+)\{([^{}]*)\}", body):
        if WHITE_ON_FILL.search(decl) and FILL_ANY.search(decl):
            white_on_fill.append(" ".join(sel.split())[:40])
    check("品牌填充上不再写白字（改走 --on-primary-ink）", not white_on_fill,
          "%d 处：%s" % (len(white_on_fill), "; ".join(white_on_fill[:6])))

    # 深墨字对每一种「当底色的品牌色」（含渐变两端）都要 ≥ 4.5:1，两套主题分别算
    # 不列 --primary-strong：它只做进度条填充与装饰线，上面没有文字。
    for theme_name, tmap in (("浅色", light), ("深色", dark)):
        ink = tmap.get("--on-primary-ink")
        if not ink:
            check("%s：--on-primary-ink 已定义" % theme_name, False, "主题里没有这个令牌")
            continue
        worst, worst_name = None, ""
        for fill in ("--primary-color", "--primary-light", "--primary-dark", "--secondary-color"):
            if fill not in tmap:
                continue
            ratio = contrast(parse_hex(ink), parse_hex(tmap[fill]))
            if worst is None or ratio < worst:
                worst, worst_name = ratio, fill
        check("%s：--on-primary-ink 对最差的品牌填充 %s ≥ 4.5:1" % (theme_name, worst_name),
              worst >= 4.5, "%s %s 实测 %.2f:1" % (worst_name, tmap.get(worst_name), worst))

    print("\n" + "=" * 46)
    print("通过 %d 项，失败 %d 项" % (len(PASSED), len(FAILED)))
    if FAILED:
        print("失败项：")
        for f in FAILED:
            print("  - " + f)
    print("=" * 46)
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
