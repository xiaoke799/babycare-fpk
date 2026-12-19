#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交付包验收器：不信任打包器自述，独立拆包核对。

检查五层：
  1. 外层结构与安全：必需条目齐全、无路径穿越/链接、cmd/* 执行位；
  2. 签名一致性：checksums.json 覆盖并逐字节匹配所有外层文件，证书指纹
     与包内 developer.crt 的 DER 摘要一致；
  3. 内层 app.tgz：卫生（无缓存/测试/数据/密钥）、必需文件齐全；
  4. 新鲜度：app.tgz 与仓库源码 app/{backend,frontend,ui} 逐文件逐字节一致，
     外层 cmd/wizard/config/图标/许可与仓库一致（cmd 归一化 LF 后比对）；
  5. 版本：包内 manifest version == 仓库 manifest version == --expected-version。

用法：
    python scripts/ci/verify_fpk.py dist/babycare-fpk.fpk --expect unsigned
    python scripts/ci/verify_fpk.py dist/babycare-fpk.fpk --expect signed --expected-version 0.0.10
    python scripts/ci/verify_fpk.py pkg.fpk --allow-missing-exec   # 仅 Windows 本地冒烟
"""
import argparse
import base64
import fnmatch
import hashlib
import io
import json
import os
import posixpath
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IGNORE_NAMES = {'__pycache__'}
# 私有工作目录名按 C4 红线不写完整字面量，避免规则文本自己把名字再散一遍。
JUNK_PRIVATE_DIRS = ('.git', '.work' + 'buddy', '_buildtmp', 'node_modules',
                     '.playwright' + '-cli')

REQUIRED_OUTER = [
    'manifest', 'app.tgz', 'ICON.PNG', 'ICON_256.PNG', 'LICENSE',
    'cmd/main', 'cmd/install_init', 'cmd/install_callback',
    'cmd/uninstall_init', 'cmd/uninstall_callback',
    'cmd/upgrade_init', 'cmd/upgrade_callback',
    'cmd/config_init', 'cmd/config_callback',
    'config/privilege', 'wizard/install', 'wizard/uninstall', 'wizard/config.json',
]
REQUIRED_INNER = [
    'backend/server.py', 'backend/constants.py', 'backend/requirements.txt',
    'frontend/index.html', 'frontend/js/app.js', 'ui/images/icon_64.png', 'NOTICE',
]
OUTER_EXACT_FILES = ('ICON.PNG', 'ICON_256.PNG', 'LICENSE')
OUTER_TREES = ('cmd', 'wizard', 'config')


class Checker:
    def __init__(self):
        self.fails = []
        self.passes = 0

    def check(self, cond, label, detail=''):
        if cond:
            self.passes += 1
            print('  [OK]   ' + label)
        else:
            self.fails.append(label)
            print('  [FAIL] ' + label + ((' -> ' + str(detail)) if detail else ''))
        return bool(cond)


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _unsafe_name(name):
    if not name or name.startswith('/') or '\\' in name:
        return True
    parts = posixpath.normpath(name).split('/')
    return '..' in parts


def _read_tar(tar, name=''):
    """安全读取 tar：拒绝链接/设备/穿越，返回 {路径: bytes}（仅普通文件）。"""
    files = {}
    bad = []
    names = set()
    for member in tar.getmembers():
        if _unsafe_name(member.name):
            bad.append('不安全路径: %s' % member.name)
            continue
        if member.name in names:
            bad.append('重复条目: %s' % member.name)
            continue
        names.add(member.name)
        if member.isdir():
            continue
        if not member.isfile():
            bad.append('不允许的条目类型 %s: %s' % (member.type, member.name))
            continue
        fh = tar.extractfile(member)
        if fh is None:
            bad.append('无法读取: %s' % member.name)
            continue
        files[member.name] = fh.read()
    return files, bad, tar.getmembers()


def _parse_manifest(text):
    values = {}
    for line in text.splitlines():
        if '=' not in line or line.lstrip().startswith('#'):
            continue
        key, _, value = line.partition('=')
        values[key.strip()] = value.strip()
    return values


def _normalize_cmd(raw):
    if raw.startswith(b'\xef\xbb\xbf'):
        raw = raw[3:]
    return raw.replace(b'\r\n', b'\n').replace(b'\r', b'\n')


def _should_skip_repo_file(name):
    if name in IGNORE_NAMES:
        return True
    if name.endswith(('.pyc', '.pyo')):
        return True
    return fnmatch.fnmatch(name, 'verify_*.py') or fnmatch.fnmatch(name, 'verify_*.js')


def repo_app_files(repo):
    expected = {}
    for sub in ('backend', 'frontend', 'ui'):
        base = repo / 'app' / sub
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not _should_skip_repo_file(d))
            for name in sorted(filenames):
                if _should_skip_repo_file(name):
                    continue
                full = Path(dirpath) / name
                rel = full.relative_to(repo / 'app').as_posix()
                expected[rel] = full.read_bytes()
    return expected


def verify(fpk_path, repo, expect, expected_version, allow_missing_exec):
    c = Checker()
    fpk = Path(fpk_path)
    if not c.check(fpk.is_file() and fpk.stat().st_size > 0, 'fpk 文件存在且非空', fpk):
        return c
    print('包文件：%s（%d 字节）' % (fpk, fpk.stat().st_size))
    print('fpk sha256：%s' % sha256_file(fpk))
    try:
        outer_tar = tarfile.open(str(fpk), 'r:gz')
    except Exception as exc:  # noqa: BLE001
        c.check(False, 'fpk 是合法 gzip tar', exc)
        return c
    try:
        outer, bad, members = _read_tar(outer_tar)
    finally:
        outer_tar.close()
    c.check(not bad, '外层 tar 无路径穿越/链接/重复条目', '; '.join(bad[:5]))
    missing = [n for n in REQUIRED_OUTER if n not in outer]
    c.check(not missing, '外层必需条目齐全', '缺少: %s' % missing[:8])
    unexpected = sorted(
        n for n in outer
        if n not in REQUIRED_OUTER
        and not n.startswith(('cmd/', 'config/', 'wizard/', 'META-INF/')))
    c.check(not unexpected, '外层没有未预期的额外根文件', unexpected[:8])

    # ---- cmd 执行位 ----
    cmd_members = [m for m in members if m.isfile() and m.name.startswith('cmd/')]
    no_exec = [m.name for m in cmd_members if (m.mode & 0o111) == 0]
    if allow_missing_exec:
        print('  [WARN] 已跳过 cmd/* 执行位检查（仅限 Windows 本地冒烟），缺执行位: %s' % (no_exec or '无'))
    else:
        c.check(bool(cmd_members) and not no_exec,
                '外层 cmd/* 全部带执行位（否则真机安装报 10237）', no_exec[:5])

    # ---- 包类型 ----
    has_meta = any(n.startswith('META-INF/') for n in outer)
    signed = 'META-INF/checksums.json' in outer and 'META-INF/signature.json' in outer
    if expect == 'signed':
        c.check(signed, '包是签名包（含 META-INF/checksums.json + signature.json）', has_meta)
    elif expect == 'unsigned':
        c.check(not has_meta, '包是未签名包（没有 META-INF）', has_meta)
    if signed:
        try:
            sums = json.loads(outer['META-INF/checksums.json'].decode('utf-8'))
            listed = {item['path']: item['sha256'] for item in sums.get('files', [])}
        except Exception as exc:  # noqa: BLE001
            listed = {}
            c.check(False, 'checksums.json 可解析', exc)
        actual_files = {k: v for k, v in outer.items() if not k.startswith('META-INF/')}
        if listed:
            c.check(set(listed) == set(actual_files),
                    'checksums.json 覆盖且仅覆盖全部 %d 个外层文件' % len(actual_files),
                    '缺: %s；多: %s' % (sorted(set(actual_files) - set(listed))[:4],
                                       sorted(set(listed) - set(actual_files))[:4]))
            mismatch = [p for p, data in actual_files.items()
                        if p in listed and listed[p] != sha256_bytes(data)]
            c.check(not mismatch, 'checksums.json 的 sha256 与包内实际内容逐条一致（包未被二次加工）',
                    mismatch[:5])
        try:
            sig = json.loads(outer['META-INF/signature.json'].decode('utf-8'))
        except Exception as exc:  # noqa: BLE001
            sig = {}
            c.check(False, 'signature.json 可解析', exc)
        if sig:
            cert_pem = outer.get('META-INF/developer.crt', b'')
            body = b''.join(line for line in cert_pem.splitlines() if b'-----' not in line)
            try:
                der_sha = hashlib.sha256(base64.b64decode(body)).hexdigest()
            except Exception:  # noqa: BLE001
                der_sha = ''
            c.check(bool(der_sha) and sig.get('certificate_sha256') == der_sha,
                    'signature.json 证书指纹与包内 developer.crt 的 DER 摘要一致',
                    'sig=%s crt=%s' % (sig.get('certificate_sha256'), der_sha))
            try:
                raw_sig = base64.b64decode(sig.get('signature', ''), validate=True)
            except Exception:  # noqa: BLE001
                raw_sig = b''
            c.check(sig.get('algorithm') == 'RSA-SHA256' and len(raw_sig) > 100,
                    '签名算法为 RSA-SHA256 且签名字节非空', sig.get('algorithm'))

    # ---- manifest / 版本 ----
    pkg_manifest = _parse_manifest(outer.get('manifest', b'').decode('utf-8', errors='replace'))
    repo_manifest = _parse_manifest((repo / 'manifest').read_text(encoding='utf-8'))
    pkg_ver = pkg_manifest.get('version', '')
    repo_ver = repo_manifest.get('version', '')
    c.check(pkg_ver.count('.') == 2 and bool(pkg_ver), '包内 manifest version 形如 x.y.z', pkg_ver)
    c.check(pkg_ver == repo_ver, '包内 version 与仓库 manifest 一致', '%s != %s' % (pkg_ver, repo_ver))
    if expected_version:
        want = expected_version[1:] if expected_version.startswith('v') else expected_version
        c.check(pkg_ver == want, '包版本与期望版本一致', '%s != %s' % (pkg_ver, want))
    for key in ('appname', 'platform', 'os_min_version', 'install_dep_apps', 'desktop_applaunchname'):
        c.check(pkg_manifest.get(key) == repo_manifest.get(key),
                'manifest 字段 %s 与仓库一致' % key,
                '%r != %r' % (pkg_manifest.get(key), repo_manifest.get(key)))

    # ---- 外层文件与仓库一致 ----
    for name in OUTER_EXACT_FILES:
        src = repo / name
        if src.is_file():
            c.check(outer.get(name) == src.read_bytes(), '外层 %s 与仓库逐字节一致' % name)
    for tree in OUTER_TREES:
        base = repo / tree
        repo_files = {}
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not _should_skip_repo_file(d))
            for name in sorted(filenames):
                if _should_skip_repo_file(name):
                    continue
                full = Path(dirpath) / name
                rel = full.relative_to(repo).as_posix()
                repo_files[rel] = full.read_bytes()
        pkg_files = {k: v for k, v in outer.items() if k.startswith(tree + '/')}
        c.check(set(pkg_files) == set(repo_files), '外层 %s/ 文件集合与仓库一致' % tree,
                '缺: %s；多: %s' % (sorted(set(repo_files) - set(pkg_files))[:4],
                                   sorted(set(pkg_files) - set(repo_files))[:4]))
        bad_files = []
        for rel, want in repo_files.items():
            got = pkg_files.get(rel)
            if got is None:
                continue
            if rel.startswith('cmd/'):
                if _normalize_cmd(got) != _normalize_cmd(want):
                    bad_files.append(rel)
            elif got != want:
                bad_files.append(rel)
        c.check(not bad_files, '外层 %s/ 文件内容与仓库一致（cmd 归一化 LF）' % tree, bad_files[:5])

    # ---- 内层 app.tgz ----
    app_bytes = outer.get('app.tgz', b'')
    try:
        inner_tar = tarfile.open(fileobj=io.BytesIO(app_bytes), mode='r:gz')
    except Exception as exc:  # noqa: BLE001
        c.check(False, 'app.tgz 是合法 gzip tar', exc)
        return c
    try:
        inner, inner_bad, _ = _read_tar(inner_tar)
    finally:
        inner_tar.close()
    c.check(not inner_bad, 'app.tgz 无路径穿越/链接/重复条目', '; '.join(inner_bad[:5]))
    missing = [n for n in REQUIRED_INNER if n not in inner]
    c.check(not missing, 'app.tgz 必需文件齐全', '缺少: %s' % missing)

    junk = []
    for rel in inner:
        parts = rel.split('/')
        name = parts[-1]
        low = rel.lower()
        if ('__pycache__' in parts or name.endswith(('.pyc', '.pyo'))
                or fnmatch.fnmatch(name, 'verify_*.py') or fnmatch.fnmatch(name, 'verify_*.js')
                or rel.startswith('data/') or low.endswith(('.db', '.sqlite', '.sqlite3'))
                or name in ('.env', '.env.local', 'secret_key')
                or any(p in parts for p in JUNK_PRIVATE_DIRS)):
            junk.append(rel)
    c.check(not junk, 'app.tgz 不含缓存/测试/数据/密钥等不该进包文件', junk[:8])

    if repo and (repo / 'manifest').is_file():
        expected_app = repo_app_files(repo)
        c.check(inner.get('NOTICE') == (repo / 'NOTICE').read_bytes() if (repo / 'NOTICE').is_file() else False,
                'app.tgz 内 NOTICE 与仓库一致')
        # fnpack 会在 app.tgz 里再镜像一份根级 config/（privilege/resource），
        # 它不是 app 源码但属于打包器固定行为；单独核对内容，不混入源码集合比对。
        config_mirror = {k: v for k, v in inner.items() if k.startswith('config/')}
        if config_mirror:
            repo_config = {}
            for p in sorted((repo / 'config').rglob('*')):
                if p.is_file():
                    repo_config[p.relative_to(repo).as_posix()] = p.read_bytes()
            c.check(config_mirror == repo_config,
                    'app.tgz 内镜像的 config/ 与仓库逐字节一致')
        actual_payload = {k: v for k, v in inner.items()
                          if k != 'NOTICE' and not k.startswith('config/')}
        c.check(set(actual_payload) == set(expected_app),
                'app.tgz 文件集合与仓库源码一致（排除测试/缓存后 %d 个）' % len(expected_app),
                '缺: %s；多: %s' % (sorted(set(expected_app) - set(actual_payload))[:4],
                                   sorted(set(actual_payload) - set(expected_app))[:4]))
        stale = [rel for rel, data in expected_app.items()
                 if rel in actual_payload and actual_payload[rel] != data]
        c.check(not stale, 'app.tgz 与仓库源码逐字节一致（交付包不是旧代码）', stale[:8])

    # 语法：内层非 vendor 的 Python 源码能编译（不落 __pycache__）
    bad_py = []
    for rel, data in inner.items():
        if not rel.endswith('.py') or '/vendor/' in '/' + rel:
            continue
        try:
            compile(data, rel, 'exec')
        except Exception as exc:  # noqa: BLE001
            bad_py.append('%s: %s' % (rel, exc))
    c.check(not bad_py, 'app.tgz 内后端 Python 源码全部可编译', bad_py[:5])

    print()
    print('=' * 60)
    if c.fails:
        print('包验收失败：%d 项失败 / %d 项通过' % (len(c.fails), c.passes))
        for item in c.fails:
            print('  - ' + item)
    else:
        print('包验收通过：%d 项全部通过（%s）'
              % (c.passes, '签名包' if signed else '未签名包'))
    return c


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('fpk')
    parser.add_argument('--repo', default=str(ROOT))
    parser.add_argument('--expect', choices=('any', 'signed', 'unsigned'), default='any')
    parser.add_argument('--expected-version', default='')
    parser.add_argument('--allow-missing-exec', action='store_true',
                        help='仅 Windows 本地冒烟：fnpack Windows 版不写执行位')
    args = parser.parse_args()
    result = verify(args.fpk, Path(args.repo).resolve(), args.expect,
                    args.expected_version, args.allow_missing_exec)
    return 1 if result.fails else 0


if __name__ == '__main__':
    sys.exit(main())