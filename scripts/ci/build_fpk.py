#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""育儿宝 fpk 跨平台构建脚本（CI 与本地共用）。

产物规则：
    - 交付包必须在 Linux 侧用 fnpack 构建并签名（Windows fnpack 写的 tar
      mode 恒为 0666，真机安装会报 10237；签名后不能再改字节补执行位）。
    - 没给 --key/--cert 时必须显式 --no-sign，只用于本地/CI 冒烟校验，
      不能被当成正式发布件。
    - 输出目录同时保留 babycare-fpk.fpk 与同字节版本副本
      babycare-fpk-<manifest version>.fpk，以及 .sha256、build-info.json。

用法：
    python scripts/ci/build_fpk.py --no-sign --download-fnpack --out-dir dist
    python scripts/ci/build_fpk.py --download-fnpack --out-dir dist \
        --key /secure/developer.key --cert /secure/developer.crt
    python scripts/ci/build_fpk.py --no-sign --stage-only --stage-dir /tmp/bc_stage

fnpack 版本固定 1.3.4，Linux x64 二进制从官方地址下载并校验 SHA-256；
缓存到 .tools/fnpack/（.gitignore 已排除）。也可以 --fnpack 指定已有二进制。
"""
import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FNPACK_VERSION = '1.3.4'
FNPACK_DOWNLOADS = {
    ('Linux', 'x86_64'): (
        'https://static2.fnnas.com/fnpack/fnpack-1.3.4-linux-amd64',
        'f1c8579c161b4dea79cbe193343a32a52b238a77312c73ade7672880408a0269',
    ),
}
ROOT_PAYLOAD = ('manifest', 'ICON.PNG', 'ICON_256.PNG', 'LICENSE', 'NOTICE')
APP_DIRS = ('backend', 'frontend', 'ui')
SKIP_HYGIENE_DIRS = {'__pycache__'}
# 私有工作目录名按 C4 红线不写完整字面量，避免规则文本自己把名字再散一遍。
JUNK_PRIVATE_DIRS = ('.git', '.work' + 'buddy', '_buildtmp', 'node_modules',
                     '.playwright' + '-cli')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def read_manifest(repo):
    values = {}
    with open(repo / 'manifest', encoding='utf-8') as fh:
        for line in fh:
            if '=' not in line or line.lstrip().startswith('#'):
                continue
            key, _, value = line.partition('=')
            values[key.strip()] = value.strip()
    return values


def _ignore_filter(_dir, names):
    ignored = set()
    for name in names:
        if name in SKIP_HYGIENE_DIRS:
            ignored.add(name)
        elif name.endswith(('.pyc', '.pyo')):
            ignored.add(name)
        elif fnmatch.fnmatch(name, 'verify_*.py') or fnmatch.fnmatch(name, 'verify_*.js'):
            ignored.add(name)
    return ignored


def _assert_stage_clean(stage):
    bad = []
    for path in stage.rglob('*'):
        if not path.is_file():
            continue
        rel = path.relative_to(stage).as_posix()
        name = path.name
        parts = rel.split('/')
        low = rel.lower()
        if ('__pycache__' in parts or name.endswith(('.pyc', '.pyo'))
                or fnmatch.fnmatch(name, 'verify_*.py')
                or fnmatch.fnmatch(name, 'verify_*.js')
                or rel.startswith('data/') or rel.startswith('app/data/')
                or low.endswith(('.db', '.sqlite', '.sqlite3'))
                or name in ('.env', '.env.local', 'secret_key')
                or any(p in parts for p in JUNK_PRIVATE_DIRS)):
            bad.append(rel)
    if bad:
        raise SystemExit('stage 里混入不该进包的文件 %d 个，例：%s' % (len(bad), bad[:5]))


def assemble_stage(repo, stage, manifest_version):
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    for name in ROOT_PAYLOAD:
        src = repo / name
        if not src.is_file():
            raise SystemExit('仓库缺少打包必需文件：%s' % name)
        shutil.copy2(src, stage / name)
    for name in ('cmd', 'config', 'wizard'):
        src = repo / name
        if not src.is_dir():
            raise SystemExit('仓库缺少打包必需目录：%s' % name)
        shutil.copytree(src, stage / name, ignore=_ignore_filter)
    app_stage = stage / 'app'
    app_stage.mkdir()
    # fnpack 会把根级 NOTICE 丢掉；许可声明必须随 app.tgz 分发（与现有交付包一致）
    shutil.copy2(repo / 'NOTICE', app_stage / 'NOTICE')
    for name in APP_DIRS:
        src = repo / 'app' / name
        if not src.is_dir():
            raise SystemExit('仓库缺少 app/%s 目录' % name)
        shutil.copytree(src, app_stage / name, ignore=_ignore_filter)

    # cmd/* 必须是 LF、无 BOM、带执行位；Windows 上 git 可能检出 CRLF
    cmd_dir = stage / 'cmd'
    for path in sorted(cmd_dir.rglob('*')):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        if raw.startswith(b'\xef\xbb\xbf'):
            raw = raw[3:]
        raw = raw.replace(b'\r\n', b'\n').replace(b'\r', b'\n')
        path.write_bytes(raw)
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass

    _assert_stage_clean(stage)
    if read_manifest(stage).get('version') != manifest_version:
        raise SystemExit('stage manifest version 与仓库不一致')
    return stage


def _download_fnpack(url, expected_sha, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.part')
    print('下载 fnpack %s：%s' % (FNPACK_VERSION, url))
    req = urllib.request.Request(url, headers={'User-Agent': 'babycare-ci-build'})
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, 'wb') as out:
        shutil.copyfileobj(resp, out)
    got = sha256_file(tmp)
    if got.lower() != expected_sha.lower():
        tmp.unlink(missing_ok=True)
        raise SystemExit('fnpack 校验失败：期望 sha256=%s，实际=%s' % (expected_sha, got))
    os.replace(tmp, dest)
    try:
        os.chmod(dest, 0o755)
    except OSError:
        pass
    print('  fnpack sha256 OK：%s' % got)


def resolve_fnpack(args):
    key = (platform.system(), platform.machine().lower())
    if args.fnpack:
        path = Path(args.fnpack).expanduser().resolve()
        if not path.is_file():
            raise SystemExit('--fnpack 不存在：%s' % path)
        return path
    env_bin = os.environ.get('FNPACK_BIN', '').strip()
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    if key not in FNPACK_DOWNLOADS:
        found = shutil.which('fnpack')
        if found:
            return Path(found)
        raise SystemExit(
            '当前平台 %s/%s 没有预置 fnpack 下载；请用 --fnpack 指定官方二进制' % key)
    url, expected_sha = FNPACK_DOWNLOADS[key]
    cached = ROOT / '.tools' / 'fnpack' / url.rsplit('/', 1)[-1]
    if cached.is_file() and sha256_file(cached).lower() == expected_sha.lower():
        return cached
    if args.download_fnpack or not shutil.which('fnpack'):
        _download_fnpack(url, expected_sha, cached)
        return cached
    return Path(shutil.which('fnpack'))


def _git_value(*cmd_args):
    try:
        proc = subprocess.run(['git'] + list(cmd_args), cwd=str(ROOT), capture_output=True, text=True, timeout=10)
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return ''


def write_outputs(src_fpk, out_dir, appname, version, manifest, signed):
    out_dir.mkdir(parents=True, exist_ok=True)
    canonical = out_dir / ('%s.fpk' % appname)
    versioned = out_dir / ('%s-%s.fpk' % (appname, version))
    shutil.copy2(src_fpk, canonical)
    shutil.copy2(src_fpk, versioned)
    digest = sha256_file(versioned)
    sha_file = out_dir / ('%s-%s.fpk.sha256' % (appname, version))
    sha_file.write_text('%s  %s\n' % (digest, versioned.name), encoding='utf-8')
    (out_dir / ('%s.fpk.sha256' % appname)).write_text('%s  %s\n' % (digest, canonical.name), encoding='utf-8')
    # 以实际检出的 HEAD 为准：workflow_dispatch 时 GITHUB_SHA 是触发分支的 SHA，
    # 不等于 checkout 的 tag commit，不能用它写 build-info。
    commit = _git_value('rev-parse', 'HEAD') or os.environ.get('GITHUB_SHA', '')
    ref = (_git_value('describe', '--tags', '--exact-match')
           or os.environ.get('GITHUB_REF')
           or _git_value('symbolic-ref', '-q', 'HEAD')
           or _git_value('describe', '--tags', '--always'))
    info = {
        'schema': 1,
        'appname': appname,
        'version': version,
        'signed': bool(signed),
        'sha256': digest,
        'size_bytes': versioned.stat().st_size,
        'filename': versioned.name,
        'built_at_utc': datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat(),
        'git_commit': commit,
        'git_ref': ref,
        'fnpack_version': FNPACK_VERSION,
        'python': platform.python_version(),
        'platform': '%s/%s' % (platform.system(), platform.machine()),
    }
    (out_dir / 'build-info.json').write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return versioned, digest, info


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo', default=str(ROOT))
    parser.add_argument('--out-dir', default='dist')
    parser.add_argument('--fnpack', default='')
    parser.add_argument('--download-fnpack', action='store_true')
    parser.add_argument('--key', default='')
    parser.add_argument('--cert', default='')
    parser.add_argument('--no-sign', action='store_true')
    parser.add_argument('--stage-dir', default='')
    parser.add_argument('--stage-only', action='store_true')
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    manifest = read_manifest(repo)
    version = manifest.get('version', '')
    appname = manifest.get('appname', '')
    if not version or version.count('.') != 2:
        raise SystemExit('manifest version 无效：%r' % version)
    if appname != 'babycare-fpk':
        raise SystemExit('manifest appname 非预期：%r' % appname)

    if args.stage_only:
        if not args.stage_dir:
            raise SystemExit('--stage-only 需要 --stage-dir 指定要保留的 stage 目录')
        stage = assemble_stage(repo, Path(args.stage_dir).resolve(), version)
        print('stage 已生成：%s（version=%s，文件 %d 个）'
              % (stage, version, sum(1 for p in stage.rglob('*') if p.is_file())))
        return 0

    if args.no_sign and (args.key or args.cert):
        raise SystemExit('--no-sign 不能与 --key/--cert 同时使用')
    if args.no_sign:
        signed = False
    elif args.key and args.cert:
        signed = True
    else:
        raise SystemExit('必须显式传 --no-sign（仅冒烟），或同时传 --key 与 --cert（正式签名）')
    if signed:
        if platform.system() != 'Linux':
            raise SystemExit('正式签名交付包必须在 Linux 侧构建（Windows fnpack 会丢 cmd 执行位）')
        for label, value in (('--key', args.key), ('--cert', args.cert)):
            if not Path(value).is_file():
                raise SystemExit('%s 文件不存在：%s' % (label, value))

    temp_root = None
    if args.stage_dir:
        stage = Path(args.stage_dir).resolve()
    else:
        temp_root = Path(tempfile.mkdtemp(prefix='babycare_fpk_'))
        stage = temp_root / 'stage'
    build_cwd = Path(tempfile.mkdtemp(prefix='babycare_fpk_out_')) if not temp_root else temp_root / 'out'
    build_cwd.mkdir(parents=True, exist_ok=True)
    try:
        assemble_stage(repo, stage, version)
        fnpack = resolve_fnpack(args)
        cmd = [str(fnpack), 'build', '-d', str(stage)]
        if signed:
            cmd.extend(['--key', str(Path(args.key).resolve()),
                        '--cert', str(Path(args.cert).resolve())])
        else:
            cmd.append('--nosign')
        print('执行：%s' % ' '.join(cmd[:4] + (['--key <redacted>', '--cert <redacted>'] if signed else cmd[4:])))
        proc = subprocess.run(cmd, cwd=str(build_cwd), capture_output=True, text=True)
        if proc.stdout:
            print(proc.stdout.rstrip())
        if proc.stderr:
            print(proc.stderr.rstrip(), file=sys.stderr)
        if proc.returncode != 0:
            raise SystemExit('fnpack 打包失败（rc=%s）' % proc.returncode)
        built = build_cwd / ('%s.fpk' % appname)
        if not built.is_file():
            raise SystemExit('fnpack 未产出预期文件：%s' % built)
        versioned, digest, info = write_outputs(
            built, (repo / args.out_dir).resolve() if not os.path.isabs(args.out_dir) else Path(args.out_dir),
            appname, version, manifest, signed)
        print('构建完成：%s（%d 字节）' % (versioned, info['size_bytes']))
        print('  sha256：%s' % digest)
        print('  签名：%s' % ('已签名（fnOS 开发者证书）' if signed else '未签名（仅冒烟，不可作为正式发布件）'))
        return 0
    finally:
        shutil.rmtree(build_cwd, ignore_errors=True)
        if temp_root:
            shutil.rmtree(temp_root, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())