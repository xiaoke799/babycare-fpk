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
    python app/backend/run_gates.py --report-json /tmp/gates.json
    python app/backend/run_gates.py --log-dir /tmp/gate-logs
    python app/backend/run_gates.py --fail-on-skip # 有 SKIP 也判失败（CI 用）

约定：
    - 门禁 = app/backend/verify_*.py，退出码 0 通过、非 0 红。
    - 退出码 77 视为 SKIP（本机缺 node / 缺可选依赖），默认不计红但要单独列出来，
      免得「悄悄跳过」变成常态；CI 在浏览器/Node 已就绪的环境用 --fail-on-skip
      把 SKIP 也拦下，防止「环境变了导致假绿」。
    - 每条默认 300s 上限；确实要跑很久的（全路由穷举）用 --timeout 或
      在 SLOW_GATES 里单独给预算。
    - 每条门禁都在独立的数据沙箱里执行（并行时互不抢库/配置）；这是 CI 结果
      可重复的前提，不能让 --jobs 4 的执行顺序改变某条门禁的红绿。
"""
import argparse
import concurrent.futures
import datetime
import json
import os
import re
import shutil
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


def gate_env(name=''):
    """给每条门禁准备一份干净的运行环境，返回 (env, 需清理的临时目录或 None)。

    为什么要管：应用默认把数据/配置放在 /var/apps/babycare-fpk 下（飞牛 NAS 的
    目录约定），非 root 的机器（开发机、CI 容器、云主机）根本建不了这个目录，
    于是所有走 init_db 的门禁在 Linux 上一律 PermissionError 全红——红的不是
    代码，是没权限。门禁本来就该自带数据目录，不依赖机器上恰好有什么。

    2026-12-19 CI 加固：旧实现用 runner 进程 PID 拼沙箱路径，同一进程里并发
    跑的 100 多条门禁共用同一份 BABYCARE_DATA_DIR / DB 路径，只要两条门禁同时
    建库或改名文件就会互相污染。现在每条门禁独享一个临时目录，结束后清掉。
    """
    env = dict(os.environ)
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    if env.get('BABYCARE_DATA_DIR') and is_writable(env['BABYCARE_DATA_DIR']):
        return env, None
    base = os.path.join(tempfile.gettempdir(), 'babycare-gates')
    os.makedirs(base, exist_ok=True)
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', name or 'gate')[:80]
    sandbox = tempfile.mkdtemp(prefix=safe + '-', dir=base)
    env['BABYCARE_DATA_DIR'] = os.path.join(sandbox, 'var')
    env['BABYCARE_CONFIG_DIR'] = os.path.join(sandbox, 'etc')
    env['BABYCARE_DB_PATH'] = os.path.join(sandbox, 'var', 'babycare.db')
    os.makedirs(env['BABYCARE_DATA_DIR'], exist_ok=True)
    os.makedirs(env['BABYCARE_CONFIG_DIR'], exist_ok=True)
    return env, sandbox


def discover():
    names = []
    for name in sorted(os.listdir(GATE_DIR)):
        if name.startswith('verify_') and name.endswith('.py'):
            names.append(name)
    return names


def run_one(name, timeout):
    path = os.path.join(GATE_DIR, name)
    started = time.time()
    env, sandbox = gate_env(name)
    try:
        proc = subprocess.run(
            [sys.executable, path],
            cwd=GATE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding='utf-8',
            errors='replace',
            env=env,
        )
        return name, proc.returncode, (proc.stdout or '') + (proc.stderr or ''), time.time() - started
    except subprocess.TimeoutExpired:
        return name, -99, 'TIMEOUT after %ss' % timeout, time.time() - started
    except Exception as exc:  # noqa: BLE001 - 跑器本身不能因为单条门禁炸掉
        return name, -98, repr(exc), time.time() - started
    finally:
        if sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)


def _status_for(code):
    if code == 0:
        return 'pass'
    if code == SKIP_CODE:
        return 'skip'
    if code == -99:
        return 'timeout'
    return 'fail'


def _safe_log_name(name):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', name)


def _write_outputs(args, results, started_wall, started_mono, bad, skipped):
    duration = round(time.time() - started_mono, 2)
    gates = []
    for name, code, out, cost in results:
        status = _status_for(code)
        item = {
            'name': name,
            'status': status,
            'returncode': code,
            'duration_sec': round(cost, 2),
        }
        if status != 'pass':
            item['first_error'] = first_error(out)
            if status == 'skip':
                item['reason'] = tail(out, count=2)[0] if tail(out) else ''
        gates.append(item)

    if args.log_dir:
        os.makedirs(args.log_dir, exist_ok=True)
        for name, code, out, cost in results:
            if code == 0:
                continue
            # 失败/超时/SKIP 的完整输出留给 CI artifact；通过的日志没必要占空间。
            log_path = os.path.join(args.log_dir, _safe_log_name(name) + '.log')
            with open(log_path, 'w', encoding='utf-8') as fh:
                fh.write('status=%s rc=%s duration=%.2fs\n' % (_status_for(code), code, cost))
                fh.write(out or '')

    if args.report_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.report_json)), exist_ok=True)
        payload = {
            'schema': 1,
            'started_at': started_wall,
            'duration_sec': duration,
            'jobs': args.jobs,
            'fail_on_skip': bool(args.fail_on_skip),
            'total': len(results),
            'passed': len(results) - len(bad) - len(skipped),
            'failed': len(bad),
            'skipped': len(skipped),
            'gates': gates,
        }
        with open(args.report_json, 'w', encoding='utf-8') as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write('\n')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--list', action='store_true', help='只列出门禁清单')
    parser.add_argument('--only', default='', help='只跑这些（逗号分隔，子串匹配）')
    parser.add_argument('--jobs', type=int, default=1, help='并行度，默认 1（串行）')
    parser.add_argument('--timeout', type=int, default=0, help='覆盖默认单条上限（秒）')
    parser.add_argument('--report', default='', help='把汇总写到文件')
    parser.add_argument('--report-json', default='', help='把结构化汇总写到 JSON 文件')
    parser.add_argument('--log-dir', default='', help='把非通过门禁的完整输出写到目录')
    parser.add_argument('--fail-on-skip', action='store_true',
                        help='出现 SKIP 也返回非零（CI 完整环境用）')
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
    started_mono = time.time()
    started_wall = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()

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
        % (len(results), len(results) - len(bad) - len(skipped), len(bad), len(skipped), time.time() - started_mono),
    ]
    if bad:
        summary.append('FAILS:')
        summary.extend('  - %s (rc=%s)  %s' % (r[0], r[1], first_error(r[2])) for r in bad)
    else:
        summary.append('FAILS: none')
    summary.append('SKIPS: ' + (', '.join(r[0] for r in skipped) if skipped else 'none'))
    if args.fail_on_skip and skipped:
        summary.append('STRICT: --fail-on-skip 已启用，%d 条 SKIP 视为失败（环境不完整，不允许假绿）' % len(skipped))
    text = '\n'.join(summary)
    print('\n' + text, flush=True)

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, 'w', encoding='utf-8') as fh:
            fh.write(text + '\n')
    _write_outputs(args, results, started_wall, started_mono, bad, skipped)
    return 1 if (bad or (args.fail_on_skip and skipped)) else 0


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