#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：同类问题全库排查（Problem-Class Sweep）。

这条门禁存在的唯一理由：
    **修一个 bug 只修那一处，等于没修。** 同一个错误写法在别的文件里还有，
    下次换个入口复发。所以规则是：每发现一类问题，除了把当前这处改掉，
    还必须在这个文件里登记「类」，然后由它去全库扫一遍同类写法。

登记流程（三步，缺一不可）：
    1. 修掉当前这处；
    2. 在 RULES 里加一条检查（或者给已有规则补模式），写明「依据」= 出过什么事故；
    3. 本地跑 python app/backend/verify_class_sweep.py，把扫出来的其它同类
       一并改掉——CI 会把这条门禁当成合并前置条件。

已登记的问题类（每条都对应一次真实事故）：
    C1 计时器用秒数自增 / 自减         灭屏后计时停走（v0.0.8 修）
    C2 本机绝对路径写进代码 / 文档      换台机器就跑不起来
    C3 凭据、令牌随 URL 或常量落库      推上去等于公开（.git config、文档、脚本）
    C4 私有工作目录、缓存、虚拟环境入库  曾把 AI 工作目录整目录提交并推上三个远端
    C5 门禁自身没有失败出口            只 print 不判红的门禁，看起来全绿其实没判据
    C6 版本号与交付包不一致            改了 manifest 却忘了重新打包，用户装到旧包
    C7 门禁写死监听端口                云主机上端口被别的服务占着，门禁假红
    C8 首页回看漏块                    历史日期下摆今天的数据（奶量卡曾固定「今日」）
    C9 相对时间只算一次                页面放着不动「2小时45分前」就永远是 2 小时 45 分
    C18 配置项有后端没前端入口         CONFIG_KEYS 加项而设置页不跟进，该项永远是默认值
    C25 配置写一张表读另一张表         界面切成「只读」还提示成功，实际一个请求都不拦

用法：
    python app/backend/verify_class_sweep.py            # 扫全部类
    python app/backend/verify_class_sweep.py --class C1 # 只扫某一类
    python app/backend/verify_class_sweep.py --verbose  # 每个文件都打印
"""
import argparse
import hashlib
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SKIP_DIRS = {'.git', '__pycache__', 'node_modules', '.venv', 'venv', '.idea', '.vscode',
             'vendor', 'dist', 'build', '.pytest_cache', '.mypy_cache'}
TEXT_EXTS = {'.py', '.js', '.json', '.md', '.txt', '.yml', '.yaml', '.sh', '.ps1',
             '.html', '.css', '.ini', '.cfg', '.toml', '.manifest'}
TEXT_NAMES = {'manifest', '.gitattributes', '.gitignore', 'Dockerfile', 'Makefile'}

# C4：私有工作目录名按项目红线不写全名，运行时拼接，避免这条规则本身把名字再散一遍
PRIVATE_DIRS = [
    '.work' + 'buddy',          # AI 工作目录
    '.playwright-cli',
    '.DS_Store',
    '__pycache__',
    'node_modules',
    '.venv',
]

FAILURES = []
SKIPPED_NOTES = []


def check(ok, name, detail=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', name, '' if ok else ' <-- ' + str(detail)))
    if not ok:
        FAILURES.append(name)
    return ok


SELF_REL = 'app/backend/verify_class_sweep.py'
VENDOR_PREFIX = 'app/backend/vendor/'


def git_tracked():
    """git 索引里的文件清单；不是 git 仓库（比如源码压缩包）时返回 None。"""
    try:
        proc = subprocess.run(['git', 'ls-files', '-z'], cwd=ROOT,
                              capture_output=True, timeout=120)
        if proc.returncode != 0:
            return None
        raw = proc.stdout.decode('utf-8', 'replace')
        return [item for item in raw.split('\0') if item]
    except (OSError, subprocess.SubprocessError):
        return None


def iter_files():
    """遍历**入库**文件。

    只看 git 索引，不看磁盘：磁盘上有 .playwright-cli 之类的本地缓存很正常，
    真正的红线是「它被提交了」。没有 git 时退化成遍历磁盘（跳过依赖目录）。
    """
    tracked = git_tracked()
    if tracked is not None:
        for rel in tracked:
            path = os.path.join(ROOT, rel.replace('/', os.sep))
            if os.path.isfile(path):
                yield path, rel
        return
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = os.path.join(base, name)
            yield path, os.path.relpath(path, ROOT).replace('\\', '/')


def is_text(rel, name):
    ext = os.path.splitext(name)[1].lower()
    return ext in TEXT_EXTS or name in TEXT_NAMES


def read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            return fh.read()
    except OSError:
        return ''


# ---------------------------------------------------------------- C1 计时器
TIMER_PATTERNS = [
    (re.compile(r'\b[A-Za-z_$][\w$]*[Ss]econds\s*(\+\+|--|\+=|-=)'), '秒数自增/自减'),
    (re.compile(r'\b(?:setInterval|setTimeout)\s*\(\s*(?:function\s*\([^)]*\)\s*\{|\([^)]*\)\s*=>\s*\{)[^}]{0,200}?[Ss]econds\s*\+=', re.S),
     'interval 回调里累加秒数'),
]
WALL_CLOCK_HINTS = ('Date.now()', 'performance.now()')


def rule_c1():
    """计时必须有墙钟锚点。依据：灭屏 / 切后台后 setInterval 被挂起，秒数停走。"""
    hits = []
    for path, rel in iter_files():
        if not rel.endswith('.js'):
            continue
        text = read_text(path)
        if not text:
            continue
        for pattern, label in TIMER_PATTERNS:
            for match in pattern.finditer(text):
                line = text.count('\n', 0, match.start()) + 1
                snippet = text[match.start():match.start() + 70].split('\n')[0]
                hits.append('%s:%d  %s -> %s' % (rel, line, label, snippet.strip()))
    return hits


# ------------------------------------------------------- C2 本机绝对路径
ABS_PATH_PATTERNS = [
    re.compile(r'[A-Za-z]:[\\/]{1,2}Users[\\/]'),
    re.compile(r'[A-Za-z]:[\\/]{1,2}育儿'),
    re.compile(r'/home/user/'),
    re.compile(r'/Users/[A-Za-z0-9._-]+/'),
]


def rule_c2():
    """代码与文档不得写死本机路径。依据：换机器 / CI 上直接崩。"""
    hits = []
    for path, rel in iter_files():
        if rel == SELF_REL:
            continue  # 规则文件里必然写着要抓的模式，跳过自身
        if rel.startswith(VENDOR_PREFIX):
            continue  # 第三方库（vendor）不改，也不算我们的写法
        if not is_text(rel, os.path.basename(path)):
            continue
        text = read_text(path)
        for pattern in ABS_PATH_PATTERNS:
            for match in pattern.finditer(text):
                line = text.count('\n', 0, match.start()) + 1
                snippet = text[max(0, match.start() - 20):match.start() + 60].replace('\n', ' ')
                hits.append('%s:%d  %s' % (rel, line, snippet.strip()))
    return hits


# ------------------------------------------------------------ C3 凭据
SECRET_PATTERNS = [
    (re.compile(r'https?://[^\s/:@]+:[^\s/@]{6,}@'), 'URL 内联用户名口令'),
    (re.compile(r'gh[pousr]_[A-Za-z0-9]{20,}'), 'GitHub 令牌'),
    (re.compile(r'sk-[A-Za-z0-9]{20,}'), 'API Key'),
    (re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'), '私钥'),
    (re.compile(r'(?i)\b(?:password|passwd|token|secret)\s*[=:]\s*["\'][^"\'\s]{8,}["\']'), '口令字面量'),
]


def rule_c3():
    """凭据只能来自环境变量 / 用户输入。依据：令牌包进 remote URL 会被写进 .git/config 并随命令历史外泄。"""
    hits = []
    for path, rel in iter_files():
        if rel == SELF_REL:
            continue
        if rel.startswith(VENDOR_PREFIX):
            continue
        if not is_text(rel, os.path.basename(path)):
            continue
        text = read_text(path)
        for pattern, label in SECRET_PATTERNS:
            for match in pattern.finditer(text):
                line = text.count('\n', 0, match.start()) + 1
                raw = match.group(0)
                masked = raw[:12] + '***' if len(raw) > 12 else raw
                hits.append('%s:%d  %s -> %s' % (rel, line, label, masked))
    return hits


# --------------------------------------------------- C4 私有目录 / 缓存
def rule_c4():
    """私有工作目录、缓存、虚拟环境一律不进版本库，名字也不许出现在任何文本里。

    依据：曾整目录入库并推上三个远端；后来又有一条门禁的注释把项目私有路径
    连名字一起写了进去——路径能改，名字散出去就收不回来了。
    """
    hits = []
    token = PRIVATE_DIRS[0]
    for path, rel in iter_files():
        parts = rel.split('/')
        for part in parts:
            if part in PRIVATE_DIRS:
                hits.append('%s  <- 含私有/缓存目录 %s' % (rel, part))
                break
        else:
            if rel == SELF_REL:
                continue
            if is_text(rel, os.path.basename(path)):
                text = read_text(path)
                low = text.lower()
                if token in low:
                    line = low.count('\n', 0, low.index(token)) + 1
                    hits.append('%s:%d  <- 正文出现私有工作目录名' % (rel, line))
    return hits


# ------------------------------------------- C5 门禁必须有失败出口
FAIL_EXIT_MARKERS = ('sys.exit(1 if', 'sys.exit(0 if', 'sys.exit(1)', 'raise SystemExit',
                     'FAIL', 'return 1')


def rule_c5():
    """每个 verify_*.py 都得能判红。依据：只 print 的门禁看着全绿，其实什么也没判。"""
    hits = []
    gate_dir = os.path.join(ROOT, 'app', 'backend')
    if not os.path.isdir(gate_dir):
        return ['app/backend 不存在']
    for name in sorted(os.listdir(gate_dir)):
        if not (name.startswith('verify_') and name.endswith('.py')):
            continue
        text = read_text(os.path.join(gate_dir, name))
        if not text.strip():
            hits.append('app/backend/%s 空文件' % name)
            continue
        if not any(marker in text for marker in FAIL_EXIT_MARKERS):
            hits.append('app/backend/%s 没有失败出口（找不到 %s）' % (name, '/'.join(FAIL_EXIT_MARKERS)))
    return hits


# -------------------------------------- C6 版本号 ↔ 交付包一致性
def rule_c6():
    """manifest 版本必须与仓库里的交付包对得上。依据：改了版本却忘重新打包，用户装到旧包。

    交付包不进版本库（.gitignore 排除了 *.fpk），所以在干净 clone / CI 上这两个
    文件本来就不存在——那是「没东西可查」，不是「查了不对」，记 SKIP 不记红。
    """
    hits = []
    manifest = os.path.join(ROOT, 'manifest')
    if not os.path.isfile(manifest):
        return ['manifest 缺失']
    version = ''
    for line in read_text(manifest).splitlines():
        if line.strip().startswith('version='):
            version = line.split('=', 1)[1].strip()
            break
    if not version:
        return ['manifest 里没有 version= 行']

    stamped = os.path.join(ROOT, 'babycare-fpk-%s.fpk' % version)
    stable = os.path.join(ROOT, 'babycare-fpk.fpk')
    if not os.path.isfile(stamped) and not os.path.isfile(stable):
        SKIPPED_NOTES.append('C6 交付包不在版本库里（本机没打包），打包机上才会校验')
        return []
    if not os.path.isfile(stamped):
        hits.append('manifest=%s 但缺少交付包 babycare-fpk-%s.fpk' % (version, version))
    if not os.path.isfile(stable):
        hits.append('缺少固定名交付包 babycare-fpk.fpk')
    if os.path.isfile(stamped) and os.path.isfile(stable):
        if digest(stamped) != digest(stable):
            hits.append('babycare-fpk.fpk 与 babycare-fpk-%s.fpk 内容不一致（打包后没同步副本）' % version)
    return hits


def digest(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            sha.update(chunk)
    return sha.hexdigest()


# ------------------------------------------- C7 门禁写死监听端口
HARD_PORT = re.compile(r'^\s*PORT\s*=\s*[1-9]\d{3,4}\s*$', re.M)


def rule_c7():
    """要监听端口的门禁必须走 gate_env.pick_port()。依据：云主机上 18081 被别的服务占着。"""
    hits = []
    gate_dir = os.path.join(ROOT, 'app', 'backend')
    for name in sorted(os.listdir(gate_dir)):
        if not (name.startswith('verify_') and name.endswith('.py')):
            continue
        text = read_text(os.path.join(gate_dir, name))
        for match in HARD_PORT.finditer(text):
            line = text.count('\n', 0, match.start()) + 1
            hits.append('app/backend/%s:%d  %s' % (name, line, match.group(0).strip()))
    return hits


# --------------------------------- C8 首页回看漏块（今日口径漏改）
# 概览区的边界：从「概览」小标题起，到「主体两栏」注释止
SWEEP_OVERVIEW_START = 'id="homeStatsTitle"'
SWEEP_OVERVIEW_END = '主体两栏'
NON_DATA_TAGS = {'button', 'input', 'select', 'textarea', 'a', 'svg', 'use', 'path'}
CALL_RE = re.compile(r'\b([A-Za-z_$][\w$]*)\s*\(')
FUNC_SPLIT_RE = re.compile(r'\n(?=(?:async\s+)?function\s+[A-Za-z_$]|const\s+[A-Za-z_$]|let\s+[A-Za-z_$]|/\* =)')


def js_function_bodies(src):
    """把 app.js 粗切成 {函数名: 函数体文本}。

    不追求解析器级精度：顶层 `function xxx(` / `const xxx =` 起一行是这份文件的
    既有写法，按行首切块足够覆盖「谁调了谁」这一层关系。切粗了只会把更多代码算进
    某个函数（判据变宽松），不会凭空造出红色 —— 宁可漏报也不误报。
    """
    bodies = {}
    for chunk in FUNC_SPLIT_RE.split(src):
        match = re.match(r'(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(', chunk)
        if not match:
            match = re.match(r'(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=', chunk)
            if not match:
                continue
        name = match.group(1)
        bodies.setdefault(name, '')
        bodies[name] += chunk
    return bodies


def rule_c8():
    """首页「看某一天」必须让概览区每一块都跟着日期重算，或整块隐藏。

    依据（2026-12-25）：顶部日期条能选过去某天，概览三卡重算了，奶量卡却始终
    显示今天的量、今天的标题（「今日奶量」）、今天的月龄参考区间 —— 在一份历史
    日期下面摆今天的结论，比空着更容易误导。

    判据不看清单、看调用关系：概览区里每个「展示型元素 id」，必须能从
    loadHomeDayView 出发、沿函数调用走到（即它有回看态的分支），否则说明这块
    在回看时保持原样。新增块自动纳入；要豁免就得在 applyHomeDateUI 里显式隐藏。
    """
    idx_path = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    if not (os.path.isfile(idx_path) and os.path.isfile(js_path)):
        return ['首页 index.html / app.js 缺失，无法核对回看口径']
    idx = read_text(idx_path)
    js = read_text(js_path)

    start = idx.find(SWEEP_OVERVIEW_START)
    end = idx.find(SWEEP_OVERVIEW_END, start + 1) if start >= 0 else -1
    if start < 0 or end < 0:
        return ['找不到首页概览区边界（%s … %s），规则失效' % (SWEEP_OVERVIEW_START, SWEEP_OVERVIEW_END)]
    section = idx[start:end]
    if 'homeStatsTitle' not in section:
        return ['概览区切片不含 homeStatsTitle，切片失效（别静默跳过）']

    bodies = js_function_bodies(js)
    if 'loadHomeDayView' not in bodies:
        return ['app.js 里找不到 loadHomeDayView，回看分支不存在']
    reachable = {'loadHomeDayView'}
    for _ in range(4):
        for name in list(reachable):
            for callee in CALL_RE.findall(bodies.get(name, '')):
                if callee in bodies:
                    reachable.add(callee)
    covered = '\n'.join(bodies.get(name, '') for name in reachable)

    hits = []
    seen = set()
    for match in re.finditer(r'<([A-Za-z][\w-]*)([^>]*?)\sid="([^"]+)"', section):
        tag, attrs, el_id = match.group(1).lower(), match.group(2), match.group(3)
        if tag in NON_DATA_TAGS or 'aria-haspopup' in attrs:
            continue
        if el_id in seen:
            continue
        seen.add(el_id)
        if ("'%s'" % el_id) in covered or ('"%s"' % el_id) in covered:
            continue
        hits.append('app/frontend/index.html#%s  <-> 回看分支没有更新它，也没在 applyHomeDateUI 里隐藏' % el_id)
    return hits


def rule_c9():
    """相对时间 / 预计时间必须能被实时刷新器重算，不能在取数时算一次就写死。

    依据（2026-12-25 真机反馈「时间不对」）：
        喂奶页横幅写着「上次喂奶在 2小时45分前…还有约 15 分钟，预计 00:39 左右再喂」，
        而手机时间是 00:51 —— 这三个数只有 00:24 那一刻才同时成立。原因是这些数
        在进页面时算好写进 DOM 就再没更新过。睡眠页「上次」是同一个写法。

    判据看调用关系不看清单：凡是调用「现算时间三件套」的函数
    （formatAgoCN（多久前）/ minutesSinceTime（距今几分钟）/ hhmmAfter（现在 + N 分钟的钟点）），
    都必须能从实时刷新入口 syncLiveAgo 出发沿调用走到，且**不能挂在取数函数
    （load*）里**——取数只在进页面/记一笔时跑一次，挂在里面的等于又回到老写法。
    新增页面照这个要求接进去，否则 CI 直接红。
    """
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    if not os.path.isfile(js_path):
        return ['app.js 缺失，无法核对相对时间口径']
    bodies = js_function_bodies(read_text(js_path))
    if 'syncLiveAgo' not in bodies:
        return ['app.js 里找不到 syncLiveAgo（相对时间的实时刷新入口不存在）']

    reachable = {'syncLiveAgo'}
    for _ in range(4):
        for name in list(reachable):
            for callee in CALL_RE.findall(bodies.get(name, '')):
                # load* 是取数层：只在进页面时跑一次，从它往下走不算「实时刷新」
                if callee in bodies and not callee.startswith('load'):
                    reachable.add(callee)

    helpers = ('formatAgoCN', 'minutesSinceTime', 'hhmmAfter')
    hits = []
    for name in sorted(bodies):
        if name in helpers:
            continue
        used = [h for h in helpers if (h + '(') in bodies[name]]
        if not used or name in reachable:
            continue
        where = '（挂在取数函数里）' if name.startswith('load') else ''
        hits.append('app.js %s() 直接算 %s(...)，但不在 syncLiveAgo 下游%s'
                    ' —— 取数时算一次就写死，页面放着不动会停在原地'
                    % (name, '/'.join(used), where))

    # ② 绕过统一入口自己算分钟差：`new Date() - new Date(...)` 一律算违规
    js_all = read_text(js_path)
    for i, line in enumerate(js_all.splitlines(), 1):
        if 'new Date() - new Date(' in line and not line.strip().startswith('//'):
            hits.append('app.js:%d 自己用「新时间 - 记录时间」算分钟差，'
                        '必须改走 minutesSinceTime()：%s' % (i, line.strip()[:90]))

    # ③ 页面上每个「上次 xx」小卡都必须由统一渲染函数托管（新增页面漏接就红）
    idx_path = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    if os.path.isfile(idx_path):
        for el_id in re.findall(r'id="([A-Za-z0-9_]*LastTime)"', read_text(idx_path)):
            if ("renderLastChipAt('%s'" % el_id) not in js_all:
                hits.append('index.html 的 #%s 没有走 renderLastChipAt()，'
                            '会变成取数时算一次就写死' % el_id)
    return hits


def rule_c10():
    """记录卡片里的「编辑 / 删除」按钮：必须有尺寸样式，且两个按钮不能落在同一位置。

    依据（2026-12-25 真机反馈「计时器那条不能修改」「修改的按钮位置也不对」）：
        趴睡训练记录卡片渲染了 .tummytime-edit（✎）和 .tummytime-delete（✕），
        但 CSS 里根本没有 .tummytime-edit —— 它是页面里唯一无样式的按钮，
        默认小尺寸、流内定位，正好被 position:absolute 钉在右上角的 .tummytime-delete
        盖住，点击永远先命中 ✕。于是「上面计时器生成的那条改不了」，
        连带「也没法给它加成就」。同类问题（增删按钮撞车）在别的列表也可能复发，
        所以这里做静态兜底：
            ① JS 模板里出现的操作按钮 class，必须在 CSS 里有带 width/min-width 的规则
               （无样式按钮 = 尺寸不可控，手指点不准，也会被相邻元素压住）
            ② 同一个模板里成对出现的 edit/delete 按钮，不允许两个 class 都解析成
               position:absolute 且 right 相同（同一个坑位叠两个按钮）
    """
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    css_paths = [os.path.join(ROOT, 'app', 'frontend', 'css', name)
                 for name in ('main.css', 'shell.css')]
    if not os.path.isfile(js_path):
        return ['app.js 缺失，无法核对操作按钮']
    css = ''
    for path in css_paths:
        if os.path.isfile(path):
            css += read_text(path) + '\n'
    if not css.strip():
        return ['CSS 缺失，无法核对操作按钮有无样式']

    ACTION_CLASS = r'class="([A-Za-z0-9_-]*(?:edit|delete)[A-Za-z0-9_-]*)"'
    used = {}
    for m in re.finditer(ACTION_CLASS, read_text(js_path)):
        used[m.group(1)] = used.get(m.group(1), 0) + 1

    def decls_of(cls):
        """把 .cls 参与的所有规则体拼起来（含 `.card .cls {` 这种复合选择器）。"""
        pattern = r'[^{}]*\.' + re.escape(cls) + r'(?![A-Za-z0-9_-])[^{}]*\{([^{}]*)\}'
        return ' '.join(m.group(1) for m in re.finditer(pattern, css))

    hits = []
    for cls in sorted(used):
        body = decls_of(cls)
        if not body.strip():
            hits.append('.%s 在 app.js 里渲染成按钮，但 CSS 里没有它的任何规则'
                        ' —— 无样式按钮点不准，还会被相邻按钮压住' % cls)
            continue
        sizes = [int(x) for x in re.findall(r'(?:min-)?width\s*:\s*(\d+)px', body)]
        if not sizes:
            hits.append('.%s 的 CSS 没有写死的 width/min-width —— 点击区域尺寸不可控' % cls)
        elif max(sizes) < 36:
            hits.append('.%s 的点击区域只有 %dpx 宽（<36px），手指点不准' % (cls, max(sizes)))

    # ② 成对出现的 edit / delete：不允许两个都 position:absolute 且钉在同一个 right
    js_all = read_text(js_path)
    pairs = set()
    for m in re.finditer(r'class="([A-Za-z0-9_-]*edit[A-Za-z0-9_-]*)"', js_all):
        start, end = max(0, m.start() - 500), min(len(js_all), m.end() + 500)
        for dm in re.finditer(r'class="([A-Za-z0-9_-]*delete[A-Za-z0-9_-]*)"', js_all[start:end]):
            pairs.add((m.group(1), dm.group(1)))
    for edit_cls, del_cls in sorted(pairs):
        bodies = {'edit': decls_of(edit_cls), 'delete': decls_of(del_cls)}
        pos = {}
        for key, body in bodies.items():
            if re.search(r'position\s*:\s*absolute', body):
                right = re.search(r'right\s*:\s*(-?\d+)px', body)
                pos[key] = right.group(1) if right else 'auto'
        if len(pos) == 2 and pos['edit'] == pos['delete']:
            hits.append('.%s 与 .%s 都钉在 right:%spx —— 两个按钮叠在同一处，'
                        '上面的会把下面的点击吃掉' % (edit_cls, del_cls, pos['edit']))
    return hits


def rule_c11():
    """「停止 / 保存计时器」这类函数：归属必须用开始那一刻的快照，失败必须有出口。

    依据（2026-12-25 深入排查）：趴睡计时器和睡眠计时器都是**开始时不记人、
    保存时才读 App.currentBaby**。计时本来可以跑十几分钟，中途给「切换宝宝」
    换到另一个孩子（页面上没有任何提示），保存就落到后一个孩子名下：时间对、
    时长对，就是人错了，事后翻记录根本看不出异常。
    同一批还查出两处健壮性问题：保存请求没有失败分支（失败即静默丢数据，
    秒数已经清零，用户以为记上了）、没有连点保护（双击出两条一样的记录）。
    这两条都只在「计时器 + 网络请求」这个组合里出现过，所以判据按调用来认，
    不按文件名、不维护清单：

        ① 函数名以 stop/save/finish 开头、且函数体里有 api( 的
           → 不得出现 App.currentBaby（必须用 startXxxTimer 里存下的快照变量）
        ② 同一类函数 → 必须有失败分支（catch 或 else），否则等于静默丢数据
    """
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    if not os.path.isfile(js_path):
        return ['app.js 缺失，无法核对计时器保存口径']
    bodies = js_function_bodies(read_text(js_path))
    hits = []
    checked = 0
    for name, body in bodies.items():
        if 'Timer' not in name or 'api(' not in body:
            continue
        if not re.match(r'(stop|save|finish)', name):
            continue
        checked += 1
        # 只认「拿 App.currentBaby 当保存目标」的写法；把它当比较项（切了没切）是正当用法
        uses_current_as_target = (
            re.search(r'babies/\$\{\s*App\.currentBaby\s*\}', body)
            or re.search(r'baby_id\s*:\s*App\.currentBaby', body)
        )
        if uses_current_as_target:
            hits.append('app.js %s() 保存计时记录时把 App.currentBaby 当目标宝宝 —— '
                        '计时中切宝宝就会把这段记录记到另一个孩子头上，'
                        '必须用开始计时那一刻的快照（tummyTimerBaby / sleepTimerBaby）' % name)
        if not (re.search(r'\.catch\s*\(', body) or re.search(r'\}\s*else\s*\{', body)):
            hits.append('app.js %s() 的保存请求没有失败分支（无 catch、无 else）—— '
                        '失败即静默丢数据，用户以为已经记上了' % name)
    if not checked:
        return ['app.js 里找不到任何「停止/保存计时器」函数，规则失效（别静默跳过）']
    return hits




def _match_brace(text, open_idx):
    """text[open_idx] == '{' → 配对的 '}' 下标（跳过字符串 / 模板串 / 行注释）。"""
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in '\'"`':
            q = ch
            i += 1
            while i < n:
                if text[i] == '\\':
                    i += 2
                    continue
                if text[i] == q:
                    break
                i += 1
            i += 1
            continue
        if ch == '/' and i + 1 < n and text[i + 1] == '/':
            nl = text.find('\n', i)
            if nl < 0:
                return -1
            i = nl
            continue
        if ch == '/':
            # 块注释：只有 /* 才跳，避免把 `/` 除法当注释
            if i + 1 < n and text[i + 1] == '*':
                end = text.find('*/', i + 2)
                if end < 0:
                    return -1
                i = end + 2
                continue
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def js_function_spans(text):
    """按真实花括号配对切出 `function name(...) { ... }`，返回 {name: body}。

    与 js_function_bodies 的区别：那个是「按行首 function 切块」，会把
    `const XXX = { extract() { ... } }` 这类对象字面量里的方法也算成函数、
    还会把后面的代码一并吞进上一个函数，做「写接口有没有失败分支」这种判据时
    噪音太大；这里只认真实的函数声明，并精确到配对的那个右花括号。
    """
    out = {}
    for m in re.finditer(r'^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{', text, re.M):
        name = m.group(1)
        open_idx = text.index('{', m.end() - 1)
        close = _match_brace(text, open_idx)
        if close < 0:
            continue
        out[name] = text[open_idx:close + 1]
    return out


# 写操作判据：只看真的改了服务端数据的调用
WRITE_METHOD_RE = re.compile(r"method:\s*'(?:POST|PUT|PATCH|DELETE)'")
# 显式的失败出口。注意 api() 永不 reject，所以 .catch 不算
NEG_BRANCH_RE = re.compile(
    r'!\s*[\w.\[\]]*\.?success\s*(?:\)|\}|\|\||&&)'
    r'|\.success\s*===?\s*false'
    r'|\}\s*else\s*\{'
    r'|\.success\s*\?')


def rule_c12():
    """写接口只看成功分支 = 失败静默；用户不知道到底存/删没成。

    依据（2026-12-25 深入排查）：用户反馈「点删除没反应，也不知道删没删掉」。
    趴睡那条修完后按同一口径横扫全站：30 个 delete/remove 里有 18 个只写
    `if (res.success) { 提示 + 刷新 }`；继续用「函数体里有 method: 'POST/PUT/DELETE'」
    去认所有写操作，又抓出 16 个保存类（体检 / 疫苗 / 筛查 / 过敏 / 用药提醒 /
    里程碑 / 喂奶摘要 …）和 3 个状态切换（提醒完成、用药提醒开关、顶部计时器启动），
    最刺眼的是「吊销集成 Token」——失败也弹「已吊销」，用户以为 Home Assistant 的
    钥匙已经作废。

    为什么 `.catch()` 不算失败出口：`api()` 是「永不 reject」的封装（断网 / 超时 /
    4xx/5xx 全部 resolve 成 `{success:false, message}`，网络层自己弹一次 toast），
    所以真正必须处理的是 `res.success === false` 这条分支。
    """
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    if not os.path.isfile(js_path):
        return ['app.js 缺失，无法核对写接口的失败提示']
    text = read_text(js_path)
    spans = js_function_spans(text)
    hits = []
    checked = 0
    for name, body in spans.items():
        if 'api(' not in body or not WRITE_METHOD_RE.search(body):
            continue
        checked += 1
        if NEG_BRANCH_RE.search(body):
            continue
        hits.append('app.js %s() 调了写接口却只看成功分支：失败（含重复点导致的 404）'
                    '没有任何提示，用户不知道到底存上了没有' % name)
    if not checked:
        return ['app.js 里找不到任何带 method 的写接口函数，规则失效（别静默跳过）']
    return hits


def rule_c13():
    """前端不许再用原生 alert() 报消息。

    依据（2026-12-25）：健康档案 / 体检 / 里程碑 / 筛查 / 过敏 / 用药提醒这些模块
    还留着 14 处原生 `alert()`。两个问题：① 与 0.0.9 之后统一的站内 toast 完全是
    两种观感，平板 PWA 上尤其突兀；② 无头浏览器里 `alert()` 会把渲染进程挂住
    （不弹窗也不返回，`--dump-dom` 永不结束），任何探针走到这一步都会卡到超时 ——
    这一条已经在 `verify_tummytime_page.py` 的 `confirm` 上真实踩过。
    表单校验失败、保存失败、保存成功一律走 `showToast.error/success`。
    """
    hits = []
    for path, rel in iter_files():
        if not rel.endswith('.js') or rel.startswith('app/backend/'):
            continue
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            if re.search(r'(?<![\w$])alert\s*\(', line) and 'showToast' not in line:
                hits.append('%s:%d 用了原生 alert()（无头浏览器会挂住渲染进程，'
                            '观感也和站内 toast 不一致）' % (rel, lineno))
    return hits


def rule_c14():
    """动态弹窗的结构不能反：遮罩在外、卡片在内。

    依据（2026-12-25）：`showGrowthComparison()` 里把 `.modal` 当成根节点挂到 body，
    再把 `.modal-overlay` 塞进它里面 —— 而全站约定正好相反：`.modal-overlay` 是
    fixed 遮罩（默认 `display:none`，加 `.show` 才 `display:flex`），`.modal` 才是卡片，
    它**没有 display:none**。于是这个「成长对比」：`showModal` 给根节点加了 `.show`
    也毫无反应（没有 `.modal.show` 这条规则），卡片却一直挂在页面最底下，连 ✕ 都关不掉
    （`hideModal` 只是摘 `.show`）。附带查出 `.modal-content` 这个类名全站 CSS 里不存在。

    判据（静态，宁可少抓不要噪音）：
        ① app.js 里出现 `className = 'modal'`（把卡片当遮罩根节点）；
        ② 前端出现 `modal-content` 类名（CSS 里没有这个类，写了就是失效的结构）；
        ③ `<div class="modal-overlay"` 出现在模板里且模板根是 `.modal` —— 太依赖上下文，
           不做，靠 ① 兜。
    """
    js_path = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    if not os.path.isfile(js_path):
        return ['app.js 缺失，无法核对弹窗结构']
    hits = []
    text = read_text(js_path)
    for lineno, line in enumerate(text.splitlines(), 1):
        if re.search(r"className\s*=\s*'modal'\s*;", line) or re.search(r'className\s*=\s*"modal"\s*;', line):
            hits.append('app.js:%d 把 `.modal`（卡片）当成了弹窗外层 —— 遮罩必须是 '
                        '`.modal-overlay` 包着 `.modal`，否则弹窗永远出不来、卡片却常驻页面' % lineno)
        if 'modal-content' in line and 'class' in line:
            hits.append('app.js:%d 用了 `.modal-content`，但全站 CSS 里没有这个类，'
                        '写了等于没写结构' % lineno)
    idx = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    if os.path.isfile(idx):
        for lineno, line in enumerate(read_text(idx).splitlines(), 1):
            if 'modal-content' in line and 'class' in line:
                hits.append('index.html:%d 用了 `.modal-content`，但 CSS 里没有这个类' % lineno)
    return hits


def _frontend_sources():
    """前端两个文本源：app.js 与 index.html（缺失时返回 None）。"""
    js = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    idx = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    return (read_text(js) if os.path.isfile(js) else None,
            read_text(idx) if os.path.isfile(idx) else None)


def _line_of(text, needle):
    return text[:text.index(needle)].count('\n') + 1


def rule_c15():
    """按钮/入口必须指向真实存在的弹窗与页面。

    依据（2026-12-26）全面审查：
      ① 健康档案 › 体检 ›「＋ 添加体检」点了**完全没反应** —— `initCheckupPage()`
         把按钮绑到了 `showCheckupModal()`，而它渲染进 `#checkupModalBody`、
         再 `showModal('checkupModal')`，这两个 id 在 index.html 里从来不存在。
         真正能用的实现是 `showCheckupForm(record)`（写通用弹窗 `#checkupFormModal`）。
      ② 首页「下次随访」卡片 `switchPage('followup')`、成长页「去疫苗页生成」
         `switchPage('vaccines')` —— 这两个页面早已删掉（随访并进健康档案的 Tab、
         疫苗追踪并进健康档案的疫苗 Tab），点了同样毫无反应。
      共同点：**调用方以为目标存在，目标其实不存在，且两边都不报错**。静态判据：
        - `showModal('x')` / `hideModal('x')`：x 必须在 index.html 的 id 里，
          或在 app.js 里被动态创建（`.id = 'x'` 或模板里的 `id="x"`）；
        - `switchPage('x')`：必须有 `id="page-x"`；
        - `activateHealthTab('x')`：必须有 `.health-tab[data-tab="x"]`。
    """
    js, idx = _frontend_sources()
    if js is None or idx is None:
        return ['前端源文件缺失，无法核对入口可达性']
    html_ids = set(re.findall(r'\sid\s*=\s*["\']([^"\']+)["\']', idx))
    dyn_ids = set(re.findall(r"\.id\s*=\s*['\"]([^'\"]+)['\"]", js))
    dyn_ids |= set(re.findall(r"""id=["']([A-Za-z][\w-]*)["']""", js))
    known = html_ids | dyn_ids

    hits = []
    for tag, text in (('app.js', js), ('index.html', idx)):
        lines = text.splitlines()

        def _skip(pos):
            """注释行不算（说明文字里会引用这些调用，不能当代码判）。"""
            lineno = text[:pos].count('\n')
            stripped = lines[lineno].strip() if lineno < len(lines) else ''
            return stripped.startswith(('//', '*', '/*', '<!--'))

        for m in re.finditer(r"(show|hide)Modal\(\s*'([^']+)'", text):
            target = m.group(2)
            if target not in known and not _skip(m.start()):
                hits.append("%s:%d %sModal('%s') 的目标元素不存在（点下去什么都不会发生）"
                            % (tag, _line_of(text, m.group(0)), m.group(1), target))
        for m in re.finditer(r"switchPage\(\s*'([^']+)'", text):
            if ('page-' + m.group(1)) not in html_ids and not _skip(m.start()):
                hits.append("%s:%d switchPage('%s') 没有对应的 #page-%s（点了不会跳转）"
                            % (tag, _line_of(text, m.group(0)), m.group(1), m.group(1)))
        for m in re.finditer(r"activateHealthTab\(\s*'([^']+)'", text):
            tab = m.group(1)
            has_tab = re.search(r'class="health-tab"[^>]*data-tab="%s"' % re.escape(tab), idx)
            if not has_tab and not _skip(m.start()):
                hits.append("%s:%d activateHealthTab('%s') 没有对应 .health-tab[data-tab]"
                            % (tag, _line_of(text, m.group(0)), tab))
    return hits


def rule_c16():
    """静态资源必须用带网关前缀的绝对 URL，不能用相对路径。

    依据（2026-12-26 真机反馈「音乐播放都失败了」）：
      安抚音效页 12 首育儿音乐用 `new Audio('audio/' + 文件名)` 取文件。相对路径
      按**当前文档目录**解析，而 fnOS 应用入口是 `/app/babycare-fpk`（**没有尾斜杠**），
      于是解析成 `/app/audio/x.mp3` —— 既没应用前缀也不在 `/audio/` 登录白名单里，
      直接 401，12 首全部「播放失败」；而 css/js 写的是绝对前缀一直正常，
      所以看起来像「只有音乐坏了」。
      正确写法：`(window.GATEWAY_PREFIX || '') + '/audio/' + 文件名`
      （index.html 里的 `/app/babycare-fpk/css/...` 就是同一套前缀）。

    判据：app.js / index.html 里凡是把 audio|images|css|js|static 当 URL 用的
    字符串字面量，都不许以裸目录名开头。
    """
    js, idx = _frontend_sources()
    if js is None or idx is None:
        return ['前端源文件缺失，无法核对静态资源 URL']
    pattern = re.compile(
        r"""(?:new\s+Audio\(\s*|\.src\s*=\s*|href\s*=\s*|src\s*=\s*|fetch\(\s*"""
        r"""|\burl\(\s*)['"`](audio|images|css|js|static)/""")
    hits = []
    for tag, text in (('app.js', js), ('index.html', idx)):
        lines = text.splitlines()
        for m in pattern.finditer(text):
            lineno = text[:m.start()].count('\n')
            stripped = lines[lineno].strip() if lineno < len(lines) else ''
            if stripped.startswith(('//', '*', '/*', '<!--')):
                continue
            hits.append("%s:%d 静态资源用了相对路径 '%s/…'（入口没有尾斜杠时会解析到错位置，"
                        "应改为 (window.GATEWAY_PREFIX || '') + '/%s/…'）"
                        % (tag, _line_of(text, m.group(0)), m.group(1), m.group(1)))
    return hits


def rule_c17():
    """报表统计不许用列表接口自己算（列表有 limit，30 天必被截断）。

    依据（2026-12-27「完善一下项目各种统计」）：
      报表页的睡眠 / 喂养 / 排泄 tab 都是 `api('/api/babies/x/feedings?start=…')`
      拉明细，再用 JS 累加。列表接口默认 limit=100（上限 500），0-1 岁一天
      8~12 次，30 天 240~360 条 —— 报表只算到最近 100 条，次数/奶量/日均/趋势
      全部偏小，页面上没有任何异常提示。排泄更隐蔽：后端早有 /diaper/report
      聚合接口（日均按有记录天数），前端却仍自己拉列表再 `/30`，两套口径打架。

    判据：load*Report 函数体里必须出现 `<资源>/report`，且不得出现列表接口的
    `?start=` 调用；报表函数里也不许出现 `records.length / 30` 这种窗口常量。
    """
    js, _idx = _frontend_sources()
    if js is None:
        return ['前端源文件缺失，无法核对报表数据来源']
    hits = []
    pairs = [
        ('loadSleepReport', 'loadFeedingReport', 'sleep'),
        ('loadFeedingReport', 'loadDiaperReport', 'feeding'),
        ('loadDiaperReport', '/**\n * 照护 / 早教报表', 'diaper'),
    ]
    for start_marker, end_marker, kind in pairs:
        try:
            start = js.index('function ' + start_marker)
            end = js.index(end_marker, start)
        except ValueError:
            hits.append('%s 找不到报表函数或其后继标记（结构变了要同步改判据）' % start_marker)
            continue
        body = js[start:end]
        if '%s/report' % kind not in body:
            hits.append('%s 没有调用 /%s/report 聚合接口（明细有 limit，统计会被截断）'
                        % (start_marker, kind))
        if ('/%ss?start=' % kind) in body or ('/sleep?start=' in body and kind == 'sleep'):
            hits.append('%s 仍在拉明细列表自己算（列表默认 limit=100）' % start_marker)
        if 'records.length / 30' in body:
            hits.append('%s 硬编码除以 30（记 5 天也会被按 30 天平均）' % start_marker)
    return hits


# ============ C18 / C25：配置项的「存」与「读」两条腿 ============
# 这两个类都是同一场事故的两半，来自「家庭成员访问」只读档：
#   · 设置页把档位随整页 PUT /api/settings 提交（写 settings 表），
#     而拦截钩子只读 app_settings ⇒ 界面点了保存、提示成功、实际一个请求都不拦；
#   · 反过来，后端 CONFIG_KEYS 里加了一项、设置页不加入口，这项就只能是默认值。
# 两边都不会报错，页面上也看不出异常 —— 只有「设了没用 / 有项没入口」时才暴露。

# 明确不面向用户的内部参数（故意不给界面入口）。新增 CONFIG_KEYS 时若不属于这里，
# 必须同时补设置页控件，否则 C18 会红。
_INTERNAL_CONFIG_KEYS = {
    "reminder_check_interval",  # 调度器扫描间隔，属于部署级调优
    "notify_timeout",           # 单次推送 HTTP 超时，属于部署级调优
}


def rule_c18():
    """后端 CONFIG_KEYS 有项、设置页没入口（能存但改不了）。"""
    hits = []
    cfg = os.path.join(ROOT, 'app', 'backend', 'blueprints', 'notifications.py')
    fe_js = os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')
    fe_html = os.path.join(ROOT, 'app', 'frontend', 'index.html')
    try:
        src = read_text(cfg)
        front = read_text(fe_js) + read_text(fe_html)
    except OSError as e:
        return ['读取配置 / 前端失败：%s' % e]
    m = re.search(r'CONFIG_KEYS\s*=\s*\((.*?)\)\n', src, re.S)
    if not m:
        return ['notifications.py 里找不到 CONFIG_KEYS（规则过时，先修规则）']
    for key in re.findall(r'"([a-z_0-9]+)"', m.group(1)):
        if key in _INTERNAL_CONFIG_KEYS:
            continue
        if key not in front:
            hits.append('CONFIG_KEYS 的 %r 在设置页没有任何入口（只能停在默认值）' % key)
    return hits


def rule_c25():
    """配置写一张表、读另一张表（界面改了不生效）。

    事故形状很具体：设置页整页 `PUT /api/settings` 写的是 `settings` 表，
    而拦截钩子用 `_get_app_setting()` 读的是 `app_settings` 表 —— 界面上切成
    「只读」、保存还提示成功，实际一个请求都没拦住。两个表都合法存在，所以
    没有任何报错，只能靠「读 app_settings 的地方必须一并认 settings 表」来防。

    判据：某个键同时满足 ①后端用 `_get_app_setting(常量)` 读它（常量形如
    `_X_SETTING = "key"`，直接写字面量也算）②前端 index.html / app.js 里出现过
    这个键（说明用户在界面上能改它）—— 那么读它的那个文件里必须同时出现
    `FROM settings WHERE key` 的回落查询。
    """
    hits = []
    backend = os.path.join(ROOT, 'app', 'backend')
    try:
        front = read_text(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js')) + \
            read_text(os.path.join(ROOT, 'app', 'frontend', 'index.html'))
    except OSError:
        front = ''
    for dirpath, dirnames, filenames in os.walk(backend):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if not name.endswith('.py'):
                continue
            try:
                body = read_text(os.path.join(dirpath, name))
            except OSError:
                continue
            if '_get_app_setting' not in body:
                continue
            consts = dict(re.findall(r'([A-Z][A-Z0-9_]*)\s*=\s*["\']([a-z_0-9]+)["\']', body))
            keys = set()
            for arg in re.findall(r'_get_app_setting\(\s*([A-Za-z_][\w]*)\s*\)', body):
                # 常量名常带前导下划线（_READONLY_MODE_SETTING），正则按 [A-Z] 起头会
                # 把下划线吃掉，所以两种写法都要认，否则这条规则永远扫不出东西来。
                if arg in consts:
                    keys.add(consts[arg])
                elif arg.lstrip('_') in consts:
                    keys.add(consts[arg.lstrip('_')])
                elif re.fullmatch(r'["\'][a-z_0-9]+["\']', arg):
                    keys.add(arg.strip('"\''))
            ui_keys = sorted(k for k in keys if k in front)
            if ui_keys and 'FROM settings WHERE key' not in body:
                hits.append('%s 用 _get_app_setting 读 %s（界面可改，写的是 settings 表），'
                            '本文件没有一并读 settings 表' % (name, ', '.join(ui_keys)))
    return hits



RULES = [

    ('C1', '计时器用秒数自增 / 自减（灭屏后停走）', rule_c1),
    ('C2', '本机绝对路径写进代码 / 文档', rule_c2),
    ('C3', '凭据 / 令牌随 URL、常量落库', rule_c3),
    ('C4', '私有工作目录 / 缓存 / 虚拟环境入库', rule_c4),
    ('C5', '门禁自身没有失败出口', rule_c5),
    ('C6', '版本号与交付包不一致', rule_c6),
    ('C7', '门禁写死监听端口（被占用就假红）', rule_c7),
    ('C8', '首页「看某一天」漏掉某块（历史日期下摆今天的数据）', rule_c8),
    ('C9', '相对时间 / 预计时间只算一次（页面放着不动就停在原地）', rule_c9),
    ('C10', '记录卡片的编辑/删除按钮无样式或叠在同一位置', rule_c10),
    ('C11', '计时器保存用当前宝宝 / 失败静默丢数据', rule_c11),
    ('C12', '写接口只看成功分支（失败静默、用户不知道存/删没成）', rule_c12),
    ('C13', '前端用原生 alert() 报消息（无头环境会挂死渲染进程）', rule_c13),
    ('C14', '动态弹窗结构反了（卡片当遮罩 / 用了不存在的 modal-content）', rule_c14),
    ('C15', '入口指向不存在的弹窗或页面（点了没反应）', rule_c15),
    ('C16', '静态资源用相对 URL（入口少个尾斜杠就 401 / 404）', rule_c16),
    ('C17', '报表统计用列表接口自己算（limit 截断 / 分母硬编码）', rule_c17),
    ('C18', '后端有配置项、前端没入口（能存但改不了）', rule_c18),
    ('C25', '配置写一张表、读另一张表（界面改了不生效）', rule_c25),
]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--class', dest='only', default='', help='只跑某一类，如 C1')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()

    print('=== 同类问题全库排查 ===')
    print('仓库根：%s' % ROOT)
    selected = [r for r in RULES if not args.only or r[0].lower() == args.only.lower()]
    if not selected:
        print('没有匹配的问题类：%s' % args.only)
        return 2

    for code, title, fn in selected:
        hits = fn()
        ok = not hits
        check(ok, '%s %s' % (code, title), '%d 处' % len(hits) if hits else '')
        if hits and (args.verbose or True):
            for item in hits[:40]:
                print('        - ' + item)
            if len(hits) > 40:
                print('        ... 其余 %d 处省略' % (len(hits) - 40))

    print()
    for note in SKIPPED_NOTES:
        print('  [skip] ' + note)
    print()
    if FAILURES:
        print('结论：有 %d 类问题命中，先修点，再确认同类已清零' % len(FAILURES))
        return 1
    print('结论：%d 类问题全部清零' % len(selected))
    return 0


if __name__ == '__main__':
    sys.exit(main())