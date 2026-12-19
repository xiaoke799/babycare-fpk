#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把已发布的 fpk 安全部署到飞牛 NAS（GitHub Actions / 发布机共用）。

设计原则（都是踩过的坑）：
  - 只通过 SSH 公钥认证；主机密钥必须与 DEPLOY_KNOWN_HOSTS 固定值匹配，
    否则在发密码/密钥之前中止（防中间人）。
  - 默认 --dry-run：只做连通性、sudo、版本、磁盘、上传与 SHA-256 核对，
    不备份、不停止、不安装；真正发布必须显式去掉 --dry-run。
  - 同版本拒绝安装：appcenter-cli 不会覆盖同版本包，硬装只会得到假成功。
  - 安装前用 root 备份 /vol1/@appdata/babycare-fpk 到 /tmp（保留最近 5 份）；
    安装走官方 `appcenter-cli install-fpk -v 1`，不手工替换应用目录。
  - 安装后校验 /var/apps/<app>/manifest 版本，并轮询 app.sock /api/health
    （status=ok 且 database=connected）；失败打印应用日志尾部并返回非零。

用法：
    python scripts/ci/deploy_nas.py --fpk dist/babycare-fpk-0.0.10.fpk \
        --version 0.0.10 --sha256 <expected> --dry-run

环境变量：DEPLOY_HOST / DEPLOY_PORT / DEPLOY_USER / DEPLOY_SSH_KEY_FILE /
DEPLOY_KNOWN_HOSTS_FILE / DEPLOY_SUDO_PASSWORD（可选，支持 NOPASSWD sudo 时留空）。
"""
import argparse
import base64
import hashlib
import json
import os
import posixpath
import re
import shlex
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

APP = 'babycare-fpk'
DEFAULT_DATA_DIR = '/vol1/@appdata/babycare-fpk'
DEFAULT_APP_DIR = '/var/apps/babycare-fpk'
DEFAULT_SOCKET = '/vol1/@appcenter/babycare-fpk/app.sock'
APP_LABEL = '育儿宝'


class DeployError(RuntimeError):
    pass


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def read_fpk_version(path):
    try:
        with tarfile.open(str(path), 'r:gz') as tar:
            names = set(tar.getnames())
            data = tar.extractfile('manifest').read().decode('utf-8', errors='replace')
    except Exception as exc:  # noqa: BLE001
        raise DeployError('读取 fpk manifest 失败：%s' % exc)
    for line in data.splitlines():
        if '=' in line:
            key, _, value = line.partition('=')
            if key.strip() == 'version':
                return value.strip(), names
    raise DeployError('fpk 内 manifest 没有 version')


def parse_manifest_version(text):
    for line in (text or '').splitlines():
        if '=' in line:
            key, _, value = line.partition('=')
            if key.strip() == 'version':
                return value.strip()
    return ''


def load_allowed_host_keys(path, host, port):
    keys = []
    try:
        lines = Path(path).read_text(encoding='utf-8').splitlines()
    except OSError as exc:
        raise DeployError('无法读取 known_hosts：%s' % exc)
    # OpenSSH 约定：非默认端口必须在 known_hosts 里写 [host]:port；不能用
    # 默认 22 端口的裸 host 条目跨端口匹配，否则等于放宽了主机密钥校验。
    if port == 22:
        names = {host, '[%s]:22' % host}
    else:
        names = {'[%s]:%d' % (host, port)}
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        hosts, keytype, keydata = parts[0], parts[1], parts[2]
        if hosts.startswith('|') or hosts.startswith('@'):
            continue  # 暂不支持 hashed known_hosts；请用 ssh-keyscan 生成明文条目
        if any(token.strip() in names for token in hosts.split(',')):
            keys.append(keydata)
    if not keys:
        raise DeployError(
            'DEPLOY_KNOWN_HOSTS 里没有 %s（端口 %d）的主机密钥；请在可信网络执行 '
            '`ssh-keyscan -p %d %s` 后保存为 secret DEPLOY_KNOWN_HOSTS' % (host, port, port, host))
    return keys


class Remote:
    def __init__(self, client, sudo_password=None):
        self.client = client
        self.sudo_password = sudo_password or None

    def run(self, cmd, timeout=120, sudo=False, check=False, print_output=False):
        quoted = shlex.quote(cmd)
        if sudo:
            if self.sudo_password:
                full = "sudo -S -p '' bash -c " + quoted
            else:
                full = 'sudo -n bash -c ' + quoted
        else:
            full = 'bash -c ' + quoted
        chan = self.client.get_transport().open_session(timeout=15)
        chan.settimeout(15)
        chan.exec_command(full)
        if sudo and self.sudo_password:
            # 密码只走 stdin，不进 argv、不进日志
            chan.sendall((self.sudo_password + '\n').encode('utf-8'))
        try:
            chan.shutdown_write()
        except Exception:  # noqa: BLE001
            pass
        out_chunks, err_chunks = [], []
        deadline = time.time() + timeout
        while True:
            if chan.recv_ready():
                out_chunks.append(chan.recv(65536))
                continue
            if chan.recv_stderr_ready():
                err_chunks.append(chan.recv_stderr(65536))
                continue
            if chan.exit_status_ready():
                break
            if time.time() > deadline:
                chan.close()
                raise DeployError('远程命令超时（%ss）：%s' % (timeout, cmd[:160]))
            time.sleep(0.05)
        while chan.recv_ready():
            out_chunks.append(chan.recv(65536))
        while chan.recv_stderr_ready():
            err_chunks.append(chan.recv_stderr(65536))
        rc = chan.recv_exit_status()
        chan.close()
        out = b''.join(out_chunks).decode('utf-8', errors='replace')
        err = b''.join(err_chunks).decode('utf-8', errors='replace')
        if print_output and out.strip():
            print(out.rstrip())
        if print_output and err.strip():
            print(err.rstrip(), file=sys.stderr)
        if check and rc != 0:
            raise DeployError('远程命令失败 rc=%s：%s\n%s%s' % (
                rc, cmd[:200], out[-1200:], ('\n' + err[-1200:]) if err else ''))
        return rc, out, err


def _make_client(host, port, user, key_file, allowed_keys):
    try:
        import paramiko  # type: ignore
    except ImportError:
        raise DeployError('缺少 paramiko：请安装 scripts/ci/requirements-deploy.txt')

    class PinnedHostKeyPolicy(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            got = key.get_base64()
            if got not in allowed_keys:
                fp = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode('ascii').rstrip('=')
                raise DeployError(
                    'SSH 主机密钥不匹配（%s，SHA256:%s…）；拒绝连接，请核对 DEPLOY_KNOWN_HOSTS'
                    % (hostname, fp[:16]))

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(PinnedHostKeyPolicy())
    try:
        client.connect(
            host, port=port, username=user, key_filename=str(key_file),
            look_for_keys=False, allow_agent=False,
            timeout=20, banner_timeout=20, auth_timeout=20,
        )
    except DeployError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DeployError('SSH 连接认证失败：%s' % exc)
    transport = client.get_transport()
    transport.set_keepalive(15)
    remote_key = transport.get_remote_server_key()
    fp = base64.b64encode(hashlib.sha256(remote_key.asbytes()).digest()).decode('ascii').rstrip('=')
    print('SSH 已连接 %s@%s:%s（主机密钥 SHA256:%s）' % (user, host, port, fp[:24] + '…'))
    return client


def read_remote_version(remote, app_dir):
    cmd = ("f=%s/manifest; if [ -f \"$f\" ]; then cat \"$f\"; "
           "elif [ -f /vol1/@appcenter/%s/manifest ]; then cat /vol1/@appcenter/%s/manifest; fi"
           % (app_dir, APP, APP))
    rc, out, _ = remote.run(cmd, timeout=30)
    return parse_manifest_version(out) if rc == 0 else ''


def parse_health(out):
    try:
        data = json.loads(out)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def poll_health(remote, socket_path, timeout, version, remote_version_fn, start_fn):
    deadline = time.time() + timeout
    started_once = False
    last = None
    while time.time() < deadline:
        cur = remote_version_fn()
        rc, out, _ = remote.run(
            'curl -sS -m 5 --unix-socket %s http://localhost/api/health 2>/dev/null || true'
            % shlex.quote(socket_path), timeout=15)
        health = parse_health(out) if rc == 0 else None
        last = health
        if cur == version and health and health.get('status') == 'ok' \
                and health.get('database') == 'connected':
            return True, health
        if not started_once and time.time() > deadline - timeout + 8:
            started_once = True
            print('应用未自动就绪，调用 appcenter-cli start 拉起...')
            start_fn()
        time.sleep(2)
    return False, last


def _write_summary(lines):
    text = '\n'.join(lines) + '\n'
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        try:
            with open(path, 'a', encoding='utf-8') as fh:
                fh.write(text + '\n')
        except OSError:
            pass
    print('\n' + text)


def run(args):
    fpk = Path(args.fpk).expanduser().resolve()
    if not fpk.is_file():
        raise DeployError('找不到 fpk：%s' % fpk)
    version = args.version.strip()
    if not re.fullmatch(r'\d+\.\d+\.\d+', version):
        raise DeployError('--version 必须形如 x.y.z：%r' % version)
    fpk_ver, fpk_names = read_fpk_version(fpk)
    if fpk_ver != version:
        raise DeployError('fpk 内版本 %s 与 --version %s 不一致' % (fpk_ver, version))
    if not args.allow_unsigned:
        if not {'META-INF/checksums.json', 'META-INF/signature.json'}.issubset(fpk_names):
            raise DeployError('拒绝部署未签名包：正式部署只能使用带 META-INF 的签名交付包'
                              '（如仅本地调试，显式加 --allow-unsigned）')
    local_sha = sha256_file(fpk)
    if args.sha256 and local_sha.lower() != args.sha256.strip().lower():
        raise DeployError('本地 fpk SHA-256 与期望值不一致：%s != %s' % (local_sha, args.sha256))

    host = (args.host or os.environ.get('DEPLOY_HOST', '')).strip()
    port = args.port or int(os.environ.get('DEPLOY_PORT', '22') or 22)
    user = (args.user or os.environ.get('DEPLOY_USER', '')).strip()
    key_file = args.key_file or os.environ.get('DEPLOY_SSH_KEY_FILE', '')
    known_hosts = args.known_hosts or os.environ.get('DEPLOY_KNOWN_HOSTS_FILE', '')
    password = os.environ.get('DEPLOY_SUDO_PASSWORD', '') or None
    if not all([host, user, key_file, known_hosts]):
        raise DeployError('缺少部署参数：--host/--user/--key-file/--known-hosts（或对应 DEPLOY_* 环境变量）')
    for label, p in (('SSH 私钥', key_file), ('known_hosts', known_hosts)):
        if not Path(p).is_file():
            raise DeployError('%s 文件不存在：%s' % (label, p))
    allowed = load_allowed_host_keys(known_hosts, host, port)

    client = _make_client(host, port, user, key_file, allowed)
    remote = Remote(client, password)
    remote_fpk = ''
    backup_path = ''
    try:
        # ---- 预检 ----
        rc, out, err = remote.run('id -un; uname -m', check=True)
        print('远端用户/架构：' + ' / '.join(x.strip() for x in out.splitlines() if x.strip()))
        rc, out, err = remote.run('true', timeout=30, sudo=True)
        if rc != 0:
            raise DeployError('sudo 不可用：请配置 DEPLOY_SUDO_PASSWORD（SSH 用户 sudo 密码）'
                              '或为部署用户在 NAS 上配置 NOPASSWD sudo。%s' % (err.strip()[:200],))
        print('sudo 权限：OK（%s）' % ('密码 stdin' if password else 'NOPASSWD'))

        current = read_remote_version(remote, args.app_dir)
        print('远端当前版本：%s；目标版本：%s' % (current or '(未安装)', version))
        if current == version:
            raise DeployError(
                '远端已经是 %s 版本：appcenter-cli 不会覆盖同版本包。'
                '请先提升 manifest version 并重新打开发版标签（v%s）。' % (version, version))

        rc, out, _ = remote.run(
            "df -Pk /vol1 2>/dev/null | awk 'NR==2 {print $4}'", timeout=30)
        try:
            free_kb = int((out or '').strip().splitlines()[-1])
        except Exception:  # noqa: BLE001
            free_kb = -1
        min_free_kb = int(os.environ.get('DEPLOY_MIN_FREE_MB', '100')) * 1024
        if free_kb >= 0:
            print('远端 /vol1 可用空间：%.1f MB' % (free_kb / 1024.0))
            if free_kb < min_free_kb:
                raise DeployError('远端可用空间不足（需至少 %.0f MB，当前 %.1f MB）'
                                  % (min_free_kb / 1024.0, free_kb / 1024.0))

        # ---- 上传并核对 SHA-256 ----
        token = re.sub(r'[^A-Za-z0-9_.-]+', '_', os.environ.get('GITHUB_RUN_ID', '') or str(int(time.time())))
        remote_fpk = '/tmp/%s-%s-%s.fpk' % (APP, version, token)
        remote_part = remote_fpk + '.part'
        print('上传 %s -> %s（%.2f MB）' % (fpk.name, remote_fpk, fpk.stat().st_size / 1048576.0))
        sftp = client.open_sftp()
        try:
            sftp.put(str(fpk), remote_part)
        finally:
            sftp.close()
        remote.run('mv %s %s' % (shlex.quote(remote_part), shlex.quote(remote_fpk)), check=True)
        rc, out, _ = remote.run('sha256sum %s' % shlex.quote(remote_fpk), timeout=60)
        remote_sha = (out or '').strip().split()[0] if (out or '').strip() else ''
        if not remote_sha or remote_sha.lower() != local_sha.lower():
            raise DeployError('远端文件 SHA-256 不一致：本地 %s / 远端 %s' % (local_sha, remote_sha))
        print('远端 SHA-256 核对通过：%s' % remote_sha)
        print('（本地）SHA-256：%s' % local_sha)

        if args.dry_run:
            _write_summary([
                '## 育儿宝部署预检（dry-run）',
                '',
                '- 目标：`%s:%s`（用户 `%s`）' % (host, port, user),
                '- 当前版本：`%s` → 目标版本：`%s`' % (current or '(未安装)', version),
                '- 包：`%s`（%d 字节）' % (fpk.name, fpk.stat().st_size),
                '- SHA-256：`%s`（远端上传后核对一致）' % local_sha,
                '- 未执行任何安装/备份/重启操作。',
            ])
            return 0

        # ---- 备份 ----
        backup_dir = '/tmp/babycare-deploy-backups'
        ts = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
        backup_path = '%s/%s-before-%s-%s.tgz' % (backup_dir, APP, version, ts)
        remote.run('mkdir -p %s && chmod 700 %s' % (backup_dir, backup_dir), sudo=True, check=True)
        rc, out, err = remote.run(
            'tar czf %s -C /vol1/@appdata %s && stat -c %%s %s'
            % (shlex.quote(backup_path), APP, shlex.quote(backup_path)),
            timeout=600, sudo=True)
        if rc != 0:
            raise DeployError('安装前数据备份失败：%s' % (err.strip()[:400] or out.strip()[:400]))
        size_bytes = int((out or '0').strip().splitlines()[-1] or 0) if (out or '').strip() else 0
        if size_bytes <= 0:
            raise DeployError('安装前数据备份为空，已中止部署')
        print('已备份数据：%s（%.2f MB）' % (backup_path, size_bytes / 1048576.0))
        # 只保留最近 5 份临时备份
        remote.run(
            "ls -1t %s/*.tgz 2>/dev/null | tail -n +6 | xargs -r rm -f" % backup_dir,
            sudo=True, timeout=60)

        # ---- 官方安装 ----
        print('执行 appcenter-cli install-fpk（升级/安装走官方回调）...')
        rc, out, err = remote.run(
            'appcenter-cli install-fpk %s -v %s' % (shlex.quote(remote_fpk), shlex.quote(str(args.volume))),
            timeout=1200, sudo=True)
        print((out or '').rstrip()[-3000:])
        if err.strip():
            print((err or '').rstrip()[-2000:], file=sys.stderr)
        if rc != 0:
            raise DeployError('appcenter-cli install-fpk 失败（rc=%s）；备份：%s' % (rc, backup_path))

        # ---- 安装后版本 + 健康检查 ----
        def start_app():
            return remote.run('appcenter-cli start %s' % APP, timeout=180, sudo=True)

        ok, health = poll_health(
            remote, args.socket, args.health_timeout, version,
            lambda: read_remote_version(remote, args.app_dir), start_app)
        if not ok:
            logs = ''
            rc_log, out_log, err_log = remote.run(
                'tail -n 60 /vol1/@appdata/%s/babycare.log 2>/dev/null; '
                'tail -n 40 /var/log/apps/%s.log 2>/dev/null' % (APP, APP),
                timeout=30, sudo=True)
            logs = ((out_log or '') + (err_log or '')).strip()
            if logs:
                print('--- 应用日志尾部 ---\n' + logs[-3000:], file=sys.stderr)
            raise DeployError(
                '安装完成但健康检查未通过（版本/health 未就绪，最后状态：%s）；'
                '备份：%s；请查看上方应用日志，不要直接重启掩盖问题。' % (health, backup_path))
        print('健康检查通过：status=%s database=%s' % (health.get('status'), health.get('database')))
        print('远端版本确认：%s' % read_remote_version(remote, args.app_dir))

        _write_summary([
            '## 育儿宝部署完成',
            '',
            '- 目标：`%s:%s`（用户 `%s`）' % (host, port, user),
            '- 版本：`%s` → `%s`' % (current or '(未安装)', version),
            '- 包：`%s`（%d 字节）' % (fpk.name, fpk.stat().st_size),
            '- SHA-256：`%s`' % local_sha,
            '- 安装前备份：`%s`' % backup_path,
            '- 健康检查：`status=%s`, `database=%s`' % (health.get('status'), health.get('database')),
        ])
        return 0
    finally:
        try:
            if remote_fpk:
                remote.run('rm -f %s %s' % (shlex.quote(remote_fpk), shlex.quote(remote_fpk + '.part')),
                           timeout=30)
        except Exception:  # noqa: BLE001
            pass
        client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--fpk', required=True)
    parser.add_argument('--version', required=True)
    parser.add_argument('--sha256', default='')
    parser.add_argument('--host', default='')
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--user', default='')
    parser.add_argument('--key-file', default='')
    parser.add_argument('--known-hosts', default='')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--allow-unsigned', action='store_true',
                        help='仅本地调试：允许部署未签名包（正式发布禁止）')
    parser.add_argument('--app-dir', default=DEFAULT_APP_DIR)
    parser.add_argument('--socket', default=DEFAULT_SOCKET)
    parser.add_argument('--volume', default='1')
    parser.add_argument('--health-timeout', type=int, default=90)
    args = parser.parse_args()
    if not args.port:
        args.port = int(os.environ.get('DEPLOY_PORT', '22') or 22)
    try:
        return run(args)
    except DeployError as exc:
        print('DEPLOY FAILED: %s' % exc, file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())