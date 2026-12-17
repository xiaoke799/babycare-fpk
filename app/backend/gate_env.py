#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁的运行环境探测：浏览器 / node 有没有。

为什么需要它：
    以前四条渲染门禁把 Windows 上 Edge 的安装路径写死在文件里。换到 CI 的
    Linux 容器上，这个路径当然不存在，于是门禁直接判红——红的不是代码，
    是环境。被环境噪声反复打红之后，人就开始无视红灯，门禁等于废掉。

约定：
    - 找得到就用；找不到就 **SKIP（退出码 77）**，并在输出里写明原因；
    - 由 run_gates.py 把 77 记成 SKIP 单列出来，不进「失败」也不悄悄消失；
    - 想指定浏览器：设环境变量 BABYCARE_BROWSER=/usr/bin/chromium。
"""
import os
import shutil
import socket
import sys

SKIP_CODE = 77

BROWSER_ENV = 'BABYCARE_BROWSER'

# 只作为候选，找到第一个存在的就用；命令行参数都是 Chromium 系通用的
BROWSER_CANDIDATES = [
    r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    r'C:\Program Files\Google\Chrome\Application\chrome.exe',
    r'C:\Program Files (x86)\Google\Chrome\Application\chrome.exe',
    '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge',
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    '/usr/bin/google-chrome',
    '/usr/bin/microsoft-edge',
]

BROWSER_NAMES = ['msedge', 'microsoft-edge', 'chrome', 'google-chrome', 'chromium',
                 'chromium-browser', 'chrome.exe', 'msedge.exe']


def find_browser():
    """返回浏览器可执行文件路径，找不到返回 None。"""
    override = os.environ.get(BROWSER_ENV, '').strip()
    if override:
        return override if os.path.exists(override) else None
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for candidate in BROWSER_CANDIDATES:
        if os.path.exists(candidate):
            return candidate
    return None


def find_node():
    """返回 node 可执行文件路径，找不到返回 None。"""
    found = shutil.which('node')
    if found:
        return found
    for candidate in (r'C:\Program Files\nodejs\node.exe',
                      '/usr/local/bin/node',
                      '/usr/bin/node'):
        if os.path.exists(candidate):
            return candidate
    return None


def skip(reason):
    """以 SKIP 退出：不判红，但要在 CI 日志里显眼。"""
    print('SKIP: %s' % reason)
    print('（判为环境缺失，不计失败；本机想看全量就装上，或设 %s=路径）' % BROWSER_ENV)
    sys.exit(SKIP_CODE)


def require_browser(gate):
    """门禁开跑前调用：没有浏览器就整体 SKIP，而不是把环境问题记成代码问题。"""
    browser = find_browser()
    if not browser:
        skip('%s 需要 Chromium 系浏览器（Edge/Chrome），本机没找到' % gate)
    return browser


def pick_port(preferred):
    """优先用写好的端口，被占了就换系统分配的临时端口。

    依据：云主机上 127.0.0.1:18081 被别的服务（gost 代理）听着，门禁直接判红
    「端口被占用」——那是环境问题，不是页面渲染坏了。CI 容器里谁在听什么端口
    更没法预期，所以固定端口只能当「偏好」而不是「要求」。
    """
    for candidate in (preferred, 0):
        sock = socket.socket()
        try:
            sock.bind(('127.0.0.1', candidate))
            return sock.getsockname()[1]
        except OSError:
            continue
        finally:
            sock.close()
    return preferred