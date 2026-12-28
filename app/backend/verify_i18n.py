#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：界面多语言（中文 / English）真的接上了、真能翻。

背景（2026-12-27，ISSUE #6「为项目适配多语言切换」）：
    界面文案原来全写死中文，没有任何切换入口。这个门禁钉住四件事：

    ① 接线在：index.html 引了 i18n.js（且**早于** app.js，否则英文用户会先看到
       一屏中文再被翻过去）、设置页有语言下拉、app.js 里 loadSettings/initSettings
       认这个下拉、语言存 localStorage 的 babycare_lang；
    ② 覆盖够：两处都要 ≥9 成 ——
       ②a index.html 里的可见中文（结构文本 + 文案属性，不含 script/style）；
       ②b app.js 里**拼出来的**界面文案（toast / confirm 弹窗 / 动态列表 / 图表标签
           / 日期与时长格式）。2026-12-27 补：只查 ②a 时覆盖率 99%，但英文界面仍
           残留一大片中文字 —— 因为一大半文案是 JS 拼的，HTML 里根本没有。
           这条判据下旧词典只有 27.5%，补完 99%（扫描器见 verify_i18n_units.js）；
    ③ 词典干净：译文里不许残留中文、句式占位数量两侧一致（详见 verify_i18n.js）；
    ④ 行为对：把 i18n.js 真跑一遍（Node vm，无浏览器依赖）—— 整句命中、数字位、
       文案位、查不到回落中文、幂等 apply、中文模式空操作、setLang 生效并刷新。

    ①②③ 是静态判据，④ 交给 verify_i18n.js（Node 跑）。两者缺一不可：
    只有静态判据，翻错/误伤看不出来；只有行为判据，忘了接线看不出来。

    ②b③④ 都要 Node，跑不了就 SKIP（退出码 77）—— 那是环境缺失，不是代码坏了。
"""
import os
import re
import json
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
INDEX = os.path.join(ROOT, 'app', 'frontend', 'index.html')
APP_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
I18N_JS = os.path.join(ROOT, 'app', 'frontend', 'js', 'i18n.js')
JS_GATE = os.path.join(HERE, 'verify_i18n.js')

FAILS = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILS.append(name)
    return ok


def read(path):
    with open(path, encoding='utf-8') as fh:
        return fh.read()


# ==================== ① 接线 ====================
print('=== ① 接线判据 ===')
idx = read(INDEX)
appjs = read(APP_JS)
i18n_exist = os.path.isfile(I18N_JS)
check(i18n_exist, 'app/frontend/js/i18n.js 存在')
i18n_src = read(I18N_JS) if i18n_exist else ''

check('js/i18n.js' in idx, 'index.html 引入了 i18n.js')
# 顺序很关键：i18n.js 必须在 app.js 之前 —— app.js 里的 t()/tf() 会用到 window.i18n，
# 而且英文用户要在首屏渲染前就翻好，否则会闪一屏中文。
pos_i18n = idx.find('js/i18n.js')
pos_app = idx.find('js/app.js')
check(0 <= pos_i18n < pos_app, 'i18n.js 在 app.js 之前加载', '%s vs %s' % (pos_i18n, pos_app))

check('id="settingsLanguage"' in idx, '设置页有界面语言下拉')
check(re.search(r'<select[^>]*id="settingsLanguage"[^>]*>[\s\S]{0,300}?value="zh"', idx) is not None,
      '语言下拉有「中文」选项')
check(re.search(r'<select[^>]*id="settingsLanguage"[^>]*>[\s\S]{0,300}?value="en"', idx) is not None,
      '语言下拉有「English」选项')

check('babycare_lang' in i18n_src, '语言偏好存 localStorage 的 babycare_lang')
check("getElementById('settingsLanguage')" in appjs, 'app.js 认设置页的语言下拉')
check('i18n.setLang' in appjs, 'app.js 调 i18n.setLang 切换语言')
check('i18n.getLang' in appjs, 'app.js 用 i18n.getLang 回显当前语言')
check("window.i18n" in i18n_src, 'window.i18n 对外暴露')
check('window.i18n' in appjs, 'app.js 通过 window.i18n 使用（没直接引内部变量）')

# 负向对照：把 i18n.js 的引用删掉，①「index.html 引入 i18n.js」必须由真转假
mutated = idx.replace('js/i18n.js', 'js/_gone.js')
check(('js/i18n.js' in idx) and ('js/i18n.js' not in mutated),
      '负向对照：删掉引用后「引入了 i18n.js」由真转假')

# ==================== ② 覆盖度 ====================
print()
print('=== ② 词典覆盖率 ===')


def dict_of(src):
    """从 i18n.js 里把 EN_EXACT 的键抽出来（只抽键，不执行 JS）。"""
    m = re.search(r'var EN_EXACT = \{([\s\S]*?)\n    \};', src)
    if not m:
        return set()
    keys = set()
    for line in m.group(1).splitlines():
        mm = re.match(r'\s*("(?:[^"\\]|\\.)*")\s*:', line)
        if mm:
            keys.add(mm.group(1)[1:-1].encode().decode('unicode_escape')
                     if '\\u' in mm.group(1) else mm.group(1)[1:-1])
    return keys


def pattern_keys(src):
    m = re.search(r'var EN_PATTERNS = \[([\s\S]*?)\n    \];', src)
    if not m:
        return []
    out = []
    for line in m.group(1).splitlines():
        mm = re.match(r'\s*\[("(?:[^"\\]|\\.)*")', line)
        if mm:
            out.append(mm.group(1)[1:-1])
    return out


exact_keys = dict_of(i18n_src)
pats = pattern_keys(i18n_src)
check(len(exact_keys) >= 800, '整句词典条目 >= 800', len(exact_keys))


def visible_texts(html):
    """html 里「人看得见的」中文：去掉 script/style/svg 后的文本节点 + 文案属性。"""
    body = re.sub(r'<script.*?</script>|<style.*?</style>|<svg.*?</svg>', '',
                  html, flags=re.S)
    out = []
    for t in re.split(r'<[^>]+>', body):
        t = re.sub(r'\s+', ' ', t).strip()
        if t and re.search(r'[\u4e00-\u9fff]', t):
            out.append(t)
    # ⚠ 只认「真文案属性」。data-title="第一次微笑" 是**数据**（用来落库的标题），
    # 翻译它是把用户记录改坏，不是本地化 —— 所以这里要把 data-* 排除掉。
    for m in re.finditer(
            r'(?<![-\w])(?:placeholder|title|aria-label|alt)="([^"]*[\u4e00-\u9fff][^"]*)"', html):
        out.append(re.sub(r'\s+', ' ', m.group(1)).strip())
    return out


def covered(text, keys, patterns):
    if text in keys:
        return True
    for k in patterns:
        if '{' not in k:
            continue
        # 把 {} / {s} 都当通配再比一次（静态覆盖度只看「能不能对上号」，
        # 占位符吃数字还是吃文案这种细节由 verify_i18n.js 的 C 组判据管）
        src = re.escape(k).replace(r'\{\}', '(?:[^\\s]+)').replace(r'\{s\}', '(?:[^\\s]+)')
        if re.fullmatch(src, text):
            return True
    return False


texts = visible_texts(idx)
hit = sum(1 for t in texts if covered(t, exact_keys, pats))
ratio = hit / max(1, len(texts))
check(ratio >= 0.90, 'html 可见中文至少 9 成能翻（%.1f%%）' % (ratio * 100),
      '未覆盖示例：%s' % [t for t in texts if not covered(t, exact_keys, pats)][:8])

# 负向对照：把词典清空后覆盖率必须掉到 9 成以下
empty_hit = sum(1 for t in texts if covered(t, set(), []))
check(empty_hit / max(1, len(texts)) < 0.90,
      '负向对照：词典清空后覆盖率跌破 9 成', '%.1f%%' % (100.0 * empty_hit / max(1, len(texts))))

# ==================== ②b JS 拼的文案覆盖率 ====================
# 为什么单列：上面 ② 只统计 index.html 的静态文案（99%），但界面上有一大半中文
# 是 app.js 里拼出来的 —— toast、confirm 弹窗、动态列表、图表标签、日期与时长格式。
# 这些不在 HTML 里，静态覆盖率门禁看不见，用户看到的就是「切了 English 还一堆中文」。
# 2026-12-27 补这条判据时实测：本判据下旧词典只有 27.5%，补完 99%。
print()
print('=== ②b JS 拼的文案覆盖率 ===')
JS_UNITS = os.path.join(HERE, 'verify_i18n_units.js')
node_bin = shutil.which('node')
if not node_bin:
    print('SKIP: 本机没有 node，JS 侧覆盖率跳过')
else:
    p2 = subprocess.run([node_bin, JS_UNITS, '--json'], cwd=ROOT, capture_output=True,
                        text=True, encoding='utf-8', errors='replace', timeout=180)
    try:
        stats = json.loads(p2.stdout or '{}')
    except ValueError:
        stats = {}
    if not stats.get('total'):
        check(False, 'JS 侧覆盖率统计跑得出来', (p2.stdout or '')[:200] + (p2.stderr or '')[:200])
    else:
        ratio_js = stats.get('ratio', 0)
        check(ratio_js >= 0.90,
              'app.js 拼的界面文案至少 9 成能翻（%.1f%%，%d/%d）'
              % (ratio_js * 100, stats.get('hit', 0), stats.get('total', 0)),
              '未收录示例：%s' % (stats.get('missExact', [])[:5] + stats.get('missPattern', [])[:5]))

        # 负向对照：把词典换成「只有 1 条」的假词典，同一判据必须跌破 9 成 ——
        # 否则这条判据可能是恒真的（比如根本没扫到东西，或者 lookuр 被当成永远命中）。
        fake = os.path.join(tempfile.gettempdir(), 'i18n_thin_%d.js' % os.getpid())
        with open(fake, 'w', encoding='utf-8') as fh:
            # 只认「保存」这一条，其余一律查不到
            fh.write("window.i18n = {"
                     "dict: {'\\u4fdd\\u5b58': 'Save'}, patterns: [],"
                     "lookup: function (t) { return t === '\\u4fdd\\u5b58' ? 'Save' : null; },"
                     "t: function (x) { return x; }, tf: function (x) { return x; },"
                     "apply: function () {}, getLang: function () { return 'en'; }, setLang: function () {}"
                     "};\n")
        env_thin = dict(os.environ, BABYCARE_I18N_JS=fake)
        try:
            p3 = subprocess.run([node_bin, JS_UNITS, '--json'], cwd=ROOT, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=180,
                                env=env_thin)
            thin = json.loads(p3.stdout or '{}')
            check(thin.get('ratio', 1) < 0.90,
                  '负向对照：词典只剩 1 条时覆盖率跌破 9 成（判据不是恒真）',
                  '%.1f%%' % (100.0 * thin.get('ratio', 1)))
        except ValueError:
            check(False, '负向对照：稀词典扫描跑得出来', (p3.stdout or '')[:200])
        finally:
            try:
                os.remove(fake)
            except OSError:
                pass

# ==================== ③ 词典卫生（静态） ====================
print()
print('=== ③ 词典卫生 ===')
residual = []
for line in i18n_src.splitlines():
    mm = re.match(r'\s*"(?:[^"\\]|\\.)*"\s*:\s*("(?:[^"\\]|\\.)*"),\s*$', line)
    if mm and re.search(r'[\u4e00-\u9fff]', mm.group(1)):
        residual.append(line.strip()[:60])
check(not residual, '译文里不残留中文', residual[:3])

# ==================== ④ 行为（Node） ====================
print()
print('=== ④ 行为判据（Node） ===')
node = shutil.which('node')
if not node:
    print('SKIP: 本机没有 node，行为层跳过（占位符误伤 / 幂等 / 切语言都验不了）')
    print()
    if FAILS:
        print('静态判据有 %d 项失败' % len(FAILS))
        sys.exit(1)
    sys.exit(77)

p = subprocess.run([node, JS_GATE], cwd=ROOT, capture_output=True, text=True,
                   encoding='utf-8', errors='replace', timeout=120)
out = (p.stdout or '') + (p.stderr or '')
print(out)
check(p.returncode == 0, 'verify_i18n.js 全部通过', 'rc=%s' % p.returncode)

print()
if FAILS:
    print('失败 %d 项：' % len(FAILS))
    for f in FAILS:
        print('  - ' + f)
    sys.exit(1)
print('多语言门禁全部通过')
sys.exit(0)
