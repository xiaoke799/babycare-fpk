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


RULES = [
    ('C1', '计时器用秒数自增 / 自减（灭屏后停走）', rule_c1),
    ('C2', '本机绝对路径写进代码 / 文档', rule_c2),
    ('C3', '凭据 / 令牌随 URL、常量落库', rule_c3),
    ('C4', '私有工作目录 / 缓存 / 虚拟环境入库', rule_c4),
    ('C5', '门禁自身没有失败出口', rule_c5),
    ('C6', '版本号与交付包不一致', rule_c6),
    ('C7', '门禁写死监听端口（被占用就假红）', rule_c7),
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