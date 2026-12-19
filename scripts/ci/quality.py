#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""育儿宝 CI 质量入口：静态检查 → 同类排查 → 全量门禁。

为什么不让每个 CI 平台各写一套命令：
    GitHub Actions、CNB、本地开发机如果各自拼命令，迟早出现「GitHub 跑了
    node 检查、CNB 没跑」「本地说全绿、CI 少跑了 3 条」的分叉。所有平台
    都只调用本脚本，本地也能复现同一条流水线。

阶段：
    static  Python 语法(AST) + 前端 JS 语法(node --check) + 工作流 YAML 校验
            + 同类问题全库排查 verify_class_sweep.py
    gates   app/backend/run_gates.py（每条门禁独立沙箱）
    all     先 static 再 gates（默认）

用法：
    python scripts/ci/quality.py                       # 本地全流程
    python scripts/ci/quality.py --phase static
    python scripts/ci/quality.py --phase gates --jobs 4 --fail-on-skip
    python scripts/ci/quality.py --output-dir ci-artifacts

产物（默认 ci-artifacts/）：
    static.json / class_sweep.log
    gates.txt / gates.json / logs/<失败门禁>.log
    summary.md（有 GITHUB_STEP_SUMMARY 时同步追加，形成 Actions 摘要）
"""
import argparse
import ast
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {
    '.git', '__pycache__', 'node_modules', 'vendor', '.venv', 'venv',
    '.playwright-cli', '.tools', '.ci-tools', '_buildtmp', 'dist',
    'ci-artifacts', 'outputs', '.pytest_cache', '.mypy_cache',
}
PINNED_ACTION_RE = re.compile(r'^[^@\s]+@[0-9a-f]{40}$')


def _iter_files(suffixes):
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            if any(name.endswith(s) for s in suffixes):
                yield Path(dirpath) / name


def check_python_syntax():
    errors = []
    count = 0
    for path in _iter_files(('.py',)):
        count += 1
        try:
            with tokenize.open(str(path)) as fh:
                source = fh.read()
            ast.parse(source, filename=str(path))
        except Exception as exc:  # noqa: BLE001
            errors.append('%s: %s' % (path.relative_to(ROOT), exc))
    return count, errors


def check_js_syntax():
    node = shutil.which('node')
    if not node:
        return 0, ['未找到 node（CI 需要 Node 做前端语法检查，本地请安装 Node 22 LTS）']
    errors = []
    count = 0
    # 只检查前端与集成脚本；vendor 已在上层目录过滤中排除
    for path in _iter_files(('.js', '.mjs')):
        rel = path.relative_to(ROOT).as_posix()
        if not (rel.startswith('app/frontend/') or rel.startswith('ha-integration/')):
            continue
        count += 1
        proc = subprocess.run(
            [node, '--check', str(path)],
            cwd=str(ROOT), capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or '').strip().splitlines()
            errors.append('%s: %s' % (rel, detail[-1] if detail else 'node --check failed'))
    return count, errors


def _walk_uses(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ('env', 'with'):
                continue  # 步骤/Job 的 env、with 不是 Action 引用，避免同名键误报
            if k == 'uses' and isinstance(v, str):
                yield v
            else:
                yield from _walk_uses(v)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_uses(item)


def check_workflows():
    """校验仓库内 YAML，并强制第三方 Action 固定到 40 位 commit SHA。"""
    try:
        import yaml  # type: ignore
    except ImportError:
        return 0, ['缺少 PyYAML（请先 pip install -r scripts/ci/requirements.txt）']
    errors = []
    paths = sorted((ROOT / '.github' / 'workflows').glob('*.y*ml'))
    for extra in (ROOT / '.github' / 'dependabot.yml', ROOT / '.cnb.yml'):
        if extra.is_file():
            paths.append(extra)
    for path in paths:
        rel = path.relative_to(ROOT).as_posix()
        try:
            with open(path, encoding='utf-8') as fh:
                doc = yaml.safe_load(fh)
        except Exception as exc:  # noqa: BLE001
            errors.append('%s: YAML 解析失败: %s' % (rel, exc))
            continue
        if not isinstance(doc, dict):
            errors.append('%s: 顶层必须是映射' % rel)
            continue
        if rel.startswith('.github/workflows/'):
            if 'jobs' not in doc or not isinstance(doc.get('jobs'), dict) or not doc['jobs']:
                errors.append('%s: 缺少 jobs' % rel)
            # PyYAML 1.1 会把裸 on 解析成布尔 True
            if 'on' not in doc and True not in doc:
                errors.append('%s: 缺少触发条件 on' % rel)
            for uses in _walk_uses(doc):
                if uses.startswith('./') or uses.startswith('docker://'):
                    continue
                if not PINNED_ACTION_RE.match(uses):
                    errors.append('%s: Action 未固定到 40 位 SHA: %s' % (rel, uses))
    return len(paths), errors


def _write_static_result(out_dir, started, checks, errors, sweep_rc, sweep_out, selftest_out=''):
    payload = {
        'schema': 1,
        'started_at': started,
        'duration_sec': round(_elapsed(started), 2),
        'checks': checks,
        'class_sweep_returncode': sweep_rc,
        'errors': errors,
    }
    (out_dir / 'static.json').write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (out_dir / 'class_sweep.log').write_text(sweep_out, encoding='utf-8')
    if selftest_out:
        (out_dir / 'ci_selftest.log').write_text(selftest_out, encoding='utf-8')


def _elapsed(started_iso):
    started = datetime.datetime.fromisoformat(started_iso)
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    return max(0.0, (now - started).total_seconds())


def phase_static(out_dir):
    started = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    print('=' * 78)
    print('阶段 1/2：静态检查 + 同类问题全库排查')
    print('=' * 78)
    errors = []
    checks = {}

    print('[1/5] Python 语法（AST，不产生 __pycache__）...')
    py_count, py_errors = check_python_syntax()
    checks['python_files'] = py_count
    checks['python_syntax'] = 'pass' if not py_errors else 'fail'
    print('  Python 文件 %d 个：%s' % (py_count, 'OK' if not py_errors else 'FAIL'))
    errors.extend(py_errors)

    print('[2/5] 前端 JS 语法（node --check）...')
    js_count, js_errors = check_js_syntax()
    checks['js_files'] = js_count
    checks['js_syntax'] = 'pass' if not js_errors else 'fail'
    print('  JS 文件 %d 个：%s' % (js_count, 'OK' if not js_errors else 'FAIL'))
    errors.extend(js_errors)

    print('[3/5] CI 工作流 YAML 与 Action 固定 SHA ...')
    yaml_count, yaml_errors = check_workflows()
    checks['workflow_files'] = yaml_count
    checks['workflow_config'] = 'pass' if not yaml_errors else 'fail'
    print('  YAML 文件 %d 个：%s' % (yaml_count, 'OK' if not yaml_errors else 'FAIL'))
    errors.extend(yaml_errors)

    print('[4/5] 同类问题全库排查（verify_class_sweep.py）...')
    proc = subprocess.run(
        [sys.executable, 'app/backend/verify_class_sweep.py'],
        cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', errors='replace',
    )
    sweep_out = (proc.stdout or '') + (proc.stderr or '')
    print(sweep_out.rstrip())
    checks['class_sweep'] = 'pass' if proc.returncode == 0 else 'fail'

    print('[5/5] CI 工具自测（scripts/ci/selftest.py）...')
    proc_self = subprocess.run(
        [sys.executable, 'scripts/ci/selftest.py'],
        cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8', errors='replace',
    )
    selftest_out = (proc_self.stdout or '') + (proc_self.stderr or '')
    checks['ci_selftest'] = 'pass' if proc_self.returncode == 0 else 'fail'
    print('  CI 工具自测：%s' % ('OK' if proc_self.returncode == 0 else 'FAIL'))
    if proc_self.returncode != 0:
        tail = [x for x in selftest_out.strip().splitlines() if x][-12:]
        errors.append('CI 工具自测失败：\n' + '\n'.join(tail))

    for err in errors:
        print('  [FAIL] ' + err, file=sys.stderr)
    _write_static_result(out_dir, started, checks, errors, proc.returncode, sweep_out, selftest_out)
    return 1 if (errors or proc.returncode != 0 or proc_self.returncode != 0) else 0


def phase_gates(out_dir, jobs, fail_on_skip, only=''):
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, 'app/backend/run_gates.py',
        '--jobs', str(jobs),
        '--report', str(out_dir / 'gates.txt'),
        '--report-json', str(out_dir / 'gates.json'),
        '--log-dir', str(out_dir / 'logs'),
    ]
    if fail_on_skip:
        cmd.append('--fail-on-skip')
    if only:
        cmd.extend(['--only', only])
    print('$', ' '.join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(ROOT))
    _write_summary(out_dir)
    return proc.returncode


def _write_summary(out_dir):
    summary_path = out_dir / 'summary.md'
    try:
        data = json.loads((out_dir / 'gates.json').read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        summary_path.write_text('## 质量门禁\n\n未生成 gates.json，请查看运行日志。\n', encoding='utf-8')
        return
    failed = [g for g in data.get('gates', []) if g.get('status') in ('fail', 'timeout')]
    skipped = [g for g in data.get('gates', []) if g.get('status') == 'skip']
    lines = [
        '## 质量门禁结果',
        '',
        '- 总计：**%d** ｜ 通过：**%d** ｜ 失败：**%d** ｜ 跳过：**%d** ｜ 耗时：**%ss** ｜ 并行：**%s**'
        % (data.get('total', 0), data.get('passed', 0), data.get('failed', 0),
           data.get('skipped', 0), data.get('duration_sec', '?'), data.get('jobs', '?')),
    ]
    if failed:
        lines += ['', '### 失败门禁', '']
        for g in failed:
            lines.append('- `%s`（rc=%s）：%s' % (g.get('name'), g.get('returncode'), g.get('first_error') or ''))
            lines.append('  - 完整日志：`logs/%s.log`' % g.get('name'))
    if skipped:
        lines += ['', '### 跳过门禁', '']
        for g in skipped:
            lines.append('- `%s`：%s' % (g.get('name'), g.get('reason') or '环境缺失'))
        if data.get('fail_on_skip'):
            lines += ['', '> `--fail-on-skip` 已启用：以上 SKIP 在本次 CI 中按失败处理。']
    if not failed and not skipped:
        lines += ['', '全部门禁真实执行并通过。']
    text = '\n'.join(lines) + '\n'
    summary_path.write_text(text, encoding='utf-8')
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        with open(step_summary, 'a', encoding='utf-8') as fh:
            fh.write(text + '\n')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--phase', choices=('static', 'gates', 'all'), default='all')
    parser.add_argument('--jobs', type=int, default=int(os.environ.get('GATES_JOBS') or min(4, os.cpu_count() or 1)))
    parser.add_argument('--output-dir', default='ci-artifacts')
    parser.add_argument('--fail-on-skip', action='store_true')
    parser.add_argument('--only', default='')
    args = parser.parse_args()
    out_dir = (ROOT / args.output_dir).resolve()
    rc = 0
    if args.phase in ('static', 'all'):
        rc = phase_static(out_dir)
    if rc == 0 and args.phase in ('gates', 'all'):
        rc = phase_gates(out_dir, max(1, args.jobs), args.fail_on_skip, args.only)
    return rc


if __name__ == '__main__':
    sys.exit(main())