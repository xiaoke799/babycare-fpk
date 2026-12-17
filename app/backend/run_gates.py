#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一门禁跑器：CI 与本地共用同一套入口。

为什么要有它：
    以前门禁清单只存在开发者本机的私有脚本里，CI 无从调用，仓库等于没有
    自动化质量闸门——问题只能靠人记得去跑。这个文件进版本库后，
    「跑哪些门禁」变成仓库的事实，谁跑、在哪跑都一致。

用法：
    python app/backend/run_gates.py                # 跑全部 verify_*.py
    python app/backend/run_gates.py --list         # 只列清单
    python app/backend/run_gates.py --only sweep,ui_contrast
    python app/backend/run_gates.py --jobs 4       # 并行（默认串行）
    python app/backend/run_gates.py --report /tmp/gates.txt

约定：
    - 门禁 = app/backend/verify_*.py，退出码 0 通过、非 0 红。
    - 退出码 77 视为 SKIP（本机缺 node / 缺可选依赖），不计红但要单独列出来，
      免得「悄悄跳过」变成常态。
    - 每条默认 300s 上限；确实要跑很久的（全路由穷举）用 --timeout 或
      在 SLOW_GATES 里单独给预算。
"""
import argparse
import concurrent.futures
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GATE_DIR = os.path.join(ROOT, 'app', 'backend')

DEFAULT_TIMEOUT = 300
SLOW_GATES = {
    # 全路由穷举本来就要几分钟，给 300s 会长期贴着超时线，时灵时不灵比没门禁更贵
    'verify_algorithms': 900,
    'verify_ai_launch_readiness': 600,
}
SKIP_CODE = 77


def is_writable(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, '.write_probe')
        with open(probe, 'w', encoding='utf-8') as fh:
            fh.write('ok')
        os.remove(probe)
        return True
    except OSError:
        return False


def gate_env():
    """给每条门禁准备一份干净的运行环境。

    为什么要管：应用默认把数据/配置放在 /var/apps/babycare-fpk 下（飞牛 NAS 的
    目录约定），非 root 的机器（开发机、CI 容器、云主机）根本建不了这个目录，
    于是所有走 init_db 的门禁在 Linux 上一律 PermissionError 全红——红的不是
    代码，是没权限。门禁本来就该自带数据目录，不依赖机器上恰好有什么。
    """
    env = dict(os.environ)
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    if not (env.get('BABYCARE_DATA_DIR') and is_writable(env['BABYCARE_DATA_DIR'])):
        sandbox = os.path.join(tempfile.gettempdir(), 'babycare-gates',
                               str(os.getpid()))
        os.makedirs(sandbox, exist_ok=True)
        env['BABYCARE_DATA_DIR'] = os.path.join(sandbox, 'var')
        env['BABYCARE_CONFIG_DIR'] = os.path.join(sandbox, 'etc')
        env['BABYCARE_DB_PATH'] = os.path.join(sandbox, 'var', 'babycare.db')
        os.makedirs(env['BABYCARE_DATA_DIR'], exist_ok=True)
        os.makedirs(env['BABYCARE_CONFIG_DIR'], exist_ok=True)
    return env


def discover():
    names = []
    for name in sorted(os.listdir(GATE_DIR)):
        if name.startswith('verify_') and name.endswith('.py'):
            names.append(name)
    return names


def run_one(name, timeout):
    path = os.path.join(GATE_DIR, name)
    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, path],
            cwd=GATE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding='utf-8',
            errors='replace',
            env=gate_env(),
        )
        return name, proc.returncode, (proc.stdout or '') + (proc.stderr or ''), time.time() - started
    except subprocess.TimeoutExpired:
        return name, -99, 'TIMEOUT after %ss' % timeout, time.time() - started
    except Exception as exc:  # noqa: BLE001 - 跑器本身不能因为单条门禁炸掉
        return name, -98, repr(exc), time.time() - started


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--list', action='store_true', help='只列出门禁清单')
    parser.add_argument('--only', default='', help='只跑这些（逗号分隔，子串匹配）')
    parser.add_argument('--jobs', type=int, default=1, help='并行度，默认 1（串行）')
    parser.add_argument('--timeout', type=int, default=0, help='覆盖默认单条上限（秒）')
    parser.add_argument('--report', default='', help='把汇总写到文件')
    args = parser.parse_args()

    gates = discover()
    if args.only:
        wanted = [s.strip() for s in args.only.split(',') if s.strip()]
        gates = [g for g in gates if any(w in g for w in wanted)]
    if args.list:
        for g in gates:
            print(g)
        print('共 %d 条' % len(gates))
        return 0
    if not gates:
        print('没有匹配的门禁')
        return 2

    print('=' * 78)
    print('共 %d 条门禁，并行 %d，默认上限 %ss' % (len(gates), args.jobs, args.timeout or DEFAULT_TIMEOUT))
    print('=' * 78)

    results = []
    started = time.time()

    def budget(name):
        return args.timeout or SLOW_GATES.get(name.replace('.py', ''), DEFAULT_TIMEOUT)

    if args.jobs <= 1:
        for idx, name in enumerate(gates, 1):
            name, code, out, cost = run_one(name, budget(name))
            results.append((name, code, out, cost))
            print('%-5s %6.1fs  %s  (%d/%d)' % (flag_for(code), cost, name, idx, len(gates)), flush=True)
            if code != 0 and code != SKIP_CODE:
                for line in tail(out):
                    print('        | ' + line, flush=True)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = {pool.submit(run_one, name, budget(name)): name for name in gates}
            done = 0
            for fut in concurrent.futures.as_completed(futures):
                name, code, out, cost = fut.result()
                done += 1
                results.append((name, code, out, cost))
                print('%-5s %6.1fs  %s  (%d/%d)' % (flag_for(code), cost, name, done, len(gates)), flush=True)

    results.sort(key=lambda row: row[0])
    bad = [r for r in results if r[1] != 0 and r[1] != SKIP_CODE]
    skipped = [r for r in results if r[1] == SKIP_CODE]
    summary = [
        '=' * 78,
        'total=%d pass=%d fail=%d skip=%d  wall=%.1fs'
        % (len(results), len(results) - len(bad) - len(skipped), len(bad), len(skipped), time.time() - started),
    ]
    if bad:
        summary.append('FAILS:')
        summary.extend('  - %s (rc=%s)  %s' % (r[0], r[1], first_error(r[2])) for r in bad)
    else:
        summary.append('FAILS: none')
    summary.append('SKIPS: ' + (', '.join(r[0] for r in skipped) if skipped else 'none'))
    text = '\n'.join(summary)
    print('\n' + text, flush=True)

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, 'w', encoding='utf-8') as fh:
            fh.write(text + '\n')
    return 1 if bad else 0


def flag_for(code):
    if code == 0:
        return 'PASS'
    if code == SKIP_CODE:
        return 'SKIP'
    if code == -99:
        return 'TIME'
    return 'FAIL'


def tail(out, count=8):
    lines = [ln for ln in (out or '').splitlines() if ln.strip()]
    return [ln[:200] for ln in lines[-count:]]


def first_error(out):
    for line in (out or '').splitlines():
        low = line.lower()
        if 'fail' in low or 'error' in low or 'traceback' in low:
            return line.strip()[:160]
    lines = [ln for ln in (out or '').splitlines() if ln.strip()]
    return lines[-1].strip()[:160] if lines else ''


if __name__ == '__main__':
    sys.exit(main())