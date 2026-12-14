#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量入口：调 verify_timeline_detail_labels.js 验时间线 detail 枚举中文翻译。

真正的判据在 .workbuddy/scripts/verify_timeline_detail_labels.js（Node vm 跑
getTimelineDetail 函数 + 真负向对照）。run_all_gates 只扫 .py，这里做壳让门禁进批量。

跑法（必须 venv，需 PATH 有 node）：
  python app/backend/verify_timeline_detail_labels.py
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
JS = os.path.join(ROOT, '.workbuddy', 'scripts', 'verify_timeline_detail_labels.js')

if not os.path.exists(JS):
    print('FAIL: 找不到 %s' % JS)
    sys.exit(1)

try:
    p = subprocess.run(['node', JS], cwd=ROOT, capture_output=True, text=True,
                       encoding='utf-8', errors='replace', timeout=120)
    out = (p.stdout or '') + (p.stderr or '')
    print(out)
    sys.exit(p.returncode)
except FileNotFoundError:
    print('FAIL: node 不在 PATH，无法跑时间线 detail 门禁')
    sys.exit(1)
except subprocess.TimeoutExpired:
    print('FAIL: 门禁超时')
    sys.exit(1)
