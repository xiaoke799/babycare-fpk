#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CI 工具链自测（stdlib unittest，不依赖外部服务/浏览器/NAS）。

覆盖最容易悄悄坏掉的边界：
  - build_fpk：stage 过滤缓存/门禁脚本/数据/密钥，cmd 去 BOM+CRLF、补执行位；
  - verify_fpk：未签名/签名包通过，内层源码过期、cmd 缺执行位、checksums/签名
    字段异常、路径穿越等必须判红；
  - deploy_nas：带空格 manifest 解析、known_hosts 主机/端口匹配、拒绝未签名包、
    sudo 密码只走 stdin 不进命令行、health JSON 解析；
  - quality：Action 必须固定 40 位 SHA。

用法：
    python scripts/ci/selftest.py
"""
import argparse
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

CI_DIR = Path(__file__).resolve().parent
ROOT = CI_DIR.parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location('ci_selftest_' + name, CI_DIR / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_fpk = _load('build_fpk')
verify_fpk = _load('verify_fpk')
deploy_nas = _load('deploy_nas')
quality = _load('quality')


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_repo(root, version='9.9.9'):
    """最小但满足验包器全部必需条目的合成仓库。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    _write(root / 'manifest', (
        'appname=babycare-fpk\n'
        'version=%s\n'
        'platform=all\n'
        'os_min_version=1.1.3100\n'
        'install_dep_apps=python312\n'
        'desktop_applaunchname=babycare-fpk.main\n' % version).encode('utf-8'))
    for name, data in (
            ('ICON.PNG', b'icon'), ('ICON_256.PNG', b'icon256'),
            ('LICENSE', b'license'), ('NOTICE', b'notice')):
        _write(root / name, data)
    for name in ('main', 'install_init', 'install_callback', 'uninstall_init',
                 'uninstall_callback', 'upgrade_init', 'upgrade_callback',
                 'config_init', 'config_callback'):
        _write(root / 'cmd' / name, ('#!/bin/sh\necho %s\n' % name).encode('utf-8'))
    _write(root / 'config/privilege', b'{"run_as":"package"}\n')
    _write(root / 'config/resource', b'{}\n')
    _write(root / 'wizard/install', b'#!/bin/sh\nexit 0\n')
    _write(root / 'wizard/uninstall', b'#!/bin/sh\nexit 0\n')
    _write(root / 'wizard/config.json', b'{"steps":[]}\n')
    _write(root / 'app/backend/server.py', b'print("server")\n')
    _write(root / 'app/backend/constants.py', b'VERSION = "9.9.9"\n')
    _write(root / 'app/backend/requirements.txt', b'flask\n')
    _write(root / 'app/frontend/index.html', b'<html></html>\n')
    _write(root / 'app/frontend/js/app.js', b'console.log(1);\n')
    _write(root / 'app/ui/images/icon_64.png', b'png')
    return root


def make_package(repo, out_path, signed=False, cmd_mode=0o755, inner_overrides=None,
                 manifest_override=None, sig_override=None, extra_outer=None,
                 bad_member=None):
    """构造合成 fpk，用于正向与负向测试验包器。"""
    repo = Path(repo)
    inner_buf = io.BytesIO()
    inner_files = {'NOTICE': (repo / 'NOTICE').read_bytes()}
    for sub in ('backend', 'frontend', 'ui'):
        for dirpath, dirnames, filenames in os.walk(repo / 'app' / sub):
            dirnames[:] = sorted(dirnames)
            for name in sorted(filenames):
                full = Path(dirpath) / name
                rel = full.relative_to(repo / 'app').as_posix()
                inner_files[rel] = full.read_bytes()
    for path in sorted((repo / 'config').rglob('*')):
        if path.is_file():
            inner_files[path.relative_to(repo).as_posix()] = path.read_bytes()
    for rel, data in (inner_overrides or {}).items():
        inner_files[rel] = data
    with tarfile.open(fileobj=inner_buf, mode='w:gz') as tar:
        for name in sorted(inner_files):
            data = inner_files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))

    outer_files = {}
    for tree in ('cmd', 'config', 'wizard'):
        for path in sorted((repo / tree).rglob('*')):
            if path.is_file():
                outer_files[path.relative_to(repo).as_posix()] = path.read_bytes()
    for name in verify_fpk.REQUIRED_OUTER:
        if name in outer_files:
            continue
        if name == 'app.tgz':
            outer_files[name] = inner_buf.getvalue()
        elif name == 'manifest':
            outer_files[name] = ((manifest_override if manifest_override is not None
                                  else (repo / 'manifest').read_bytes()))
        else:
            outer_files[name] = (repo / name).read_bytes()
    for name, data in (extra_outer or {}).items():
        outer_files[name] = data
    if signed:
        der = b'FAKE-CERT-DER-FOR-SELFTEST'
        body = base64.b64encode(der).decode('ascii')
        cert_pem = ('-----BEGIN CERTIFICATE-----\n' + body + '\n-----END CERTIFICATE-----\n').encode('ascii')
        checksums = {
            'version': 1,
            'hash': 'sha256',
            'files': [{'path': name, 'sha256': hashlib.sha256(outer_files[name]).hexdigest()}
                      for name in sorted(outer_files)],
        }
        sig = {
            'version': 1,
            'algorithm': 'RSA-SHA256',
            'certificate_sha256': hashlib.sha256(der).hexdigest(),
            'signature': base64.b64encode(b'S' * 256).decode('ascii'),
        }
        sig.update(sig_override or {})
        outer_files['META-INF/checksums.json'] = json.dumps(
            checksums, separators=(',', ':'), sort_keys=True).encode('utf-8')
        outer_files['META-INF/developer.crt'] = cert_pem
        outer_files['META-INF/signature.json'] = json.dumps(
            sig, separators=(',', ':'), sort_keys=True).encode('utf-8')

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if bad_member:
        with tarfile.open(out_path, 'w:gz') as tar:
            info = tarfile.TarInfo(bad_member)
            info.size = 1
            tar.addfile(info, io.BytesIO(b'x'))
        return out_path
    with tarfile.open(out_path, 'w:gz') as tar:
        for name in sorted(outer_files):
            data = outer_files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = cmd_mode if name.startswith('cmd/') else 0o644
            info.mtime = 0
            tar.addfile(info, io.BytesIO(data))
    return out_path


def run_verify(pkg, repo, expect='unsigned', expected_version='', allow_missing_exec=False):
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        result = verify_fpk.verify(pkg, Path(repo), expect, expected_version, allow_missing_exec)
    return result, buf.getvalue()


class BuildFpkTests(unittest.TestCase):
    def test_assemble_stage_filters_and_normalizes_cmd(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / 'repo')
            _write(repo / 'app/backend/__pycache__/x.pyc', b'cache')
            _write(repo / 'app/backend/verify_temp_gate.py', b'print(1)\n')
            _write(repo / 'app/backend/verify_temp.js', b'console.log(1);\n')
            _write(repo / 'cmd/main', b'\xef\xbb\xbf#!/bin/sh\r\necho main\r\n')
            stage = Path(tmp) / 'stage'
            build_fpk.assemble_stage(repo, stage, '9.9.9')
            self.assertFalse((stage / 'app/backend/__pycache__').exists())
            self.assertFalse((stage / 'app/backend/verify_temp_gate.py').exists())
            self.assertFalse((stage / 'app/backend/verify_temp.js').exists())
            self.assertEqual((stage / 'cmd/main').read_bytes(), b'#!/bin/sh\necho main\n')
            self.assertTrue((stage / 'app/backend/server.py').is_file())
            if os.name != 'nt':
                self.assertTrue((stage / 'cmd/main').stat().st_mode & 0o111)
            build_fpk._assert_stage_clean(stage)

    def test_stage_clean_rejects_junk_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            for rel in ('app/data/secret.json', 'app/backend/.env', 'app/backend/secret_key',
                        'app/backend/babycare.db', 'app/backend/__pycache__/x.pyc',
                        'app/backend/verify_leak.py', 'node_modules/a.js'):
                junk = Path(tmp) / 'stage'
                if junk.exists():
                    shutil.rmtree(junk)
                _write(junk / rel, b'x')
                with self.assertRaises(SystemExit, msg=rel):
                    build_fpk._assert_stage_clean(junk)

    def test_write_outputs_versions_and_checksums(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'built.fpk'
            _write(src, b'fake-fpk-bytes')
            out = Path(tmp) / 'out'
            versioned, digest, info = build_fpk.write_outputs(
                src, out, 'babycare-fpk', '9.9.9', {'version': '9.9.9'}, False)
            self.assertEqual(versioned.read_bytes(), b'fake-fpk-bytes')
            self.assertEqual((out / 'babycare-fpk.fpk').read_bytes(), b'fake-fpk-bytes')
            self.assertEqual(digest, hashlib.sha256(b'fake-fpk-bytes').hexdigest())
            self.assertIn(digest, (out / 'babycare-fpk-9.9.9.fpk.sha256').read_text(encoding='utf-8'))
            self.assertIn(digest, (out / 'babycare-fpk.fpk.sha256').read_text(encoding='utf-8'))
            saved = json.loads((out / 'build-info.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['schema'], 1)
            self.assertEqual(saved['version'], '9.9.9')
            self.assertFalse(saved['signed'])
            self.assertEqual(info['sha256'], digest)


class VerifyFpkTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.repo = make_repo(self.tmp / 'repo')

    def tearDown(self):
        self._tmp.cleanup()

    def test_unsigned_package_passes(self):
        pkg = make_package(self.repo, self.tmp / 'unsigned.fpk')
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertEqual(result.fails, [], out)

    def test_stale_inner_source_fails(self):
        pkg = make_package(self.repo, self.tmp / 'stale.fpk',
                           inner_overrides={'backend/server.py': b'print("old")\n'})
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('逐字节一致' in label for label in result.fails), out)

    def test_manifest_version_mismatch_fails(self):
        old_manifest = (self.repo / 'manifest').read_bytes().replace(b'9.9.9', b'9.9.8')
        pkg = make_package(self.repo, self.tmp / 'badver.fpk', manifest_override=old_manifest)
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('version' in label for label in result.fails), out)

    def test_missing_cmd_exec_bit_fails(self):
        pkg = make_package(self.repo, self.tmp / 'noexec.fpk', cmd_mode=0o644)
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('执行位' in label for label in result.fails), out)
        result2, out2 = run_verify(pkg, self.repo, 'unsigned', '9.9.9', allow_missing_exec=True)
        self.assertEqual(result2.fails, [], out2)

    def test_signed_package_passes_and_bad_signature_fails(self):
        pkg = make_package(self.repo, self.tmp / 'signed.fpk', signed=True)
        result, out = run_verify(pkg, self.repo, 'signed', '9.9.9')
        self.assertEqual(result.fails, [], out)
        bad_sig = make_package(self.repo, self.tmp / 'badsig.fpk', signed=True,
                               sig_override={'algorithm': 'MD5'})
        result2, out2 = run_verify(bad_sig, self.repo, 'signed', '9.9.9')
        self.assertTrue(any('RSA-SHA256' in label for label in result2.fails), out2)
        bad_cert = make_package(self.repo, self.tmp / 'badcert.fpk', signed=True,
                                sig_override={'certificate_sha256': '0' * 64})
        result3, out3 = run_verify(bad_cert, self.repo, 'signed', '9.9.9')
        self.assertTrue(any('证书指纹' in label for label in result3.fails), out3)

    def test_unsigned_with_meta_dir_fails(self):
        pkg = make_package(self.repo, self.tmp / 'meta.fpk',
                           extra_outer={'META-INF/extra.txt': b'x'})
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('未签名包' in label for label in result.fails), out)

    def test_path_traversal_member_fails(self):
        pkg = make_package(self.repo, self.tmp / 'evil.fpk', bad_member='../evil')
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('路径穿越' in label for label in result.fails), out)

    def test_unexpected_outer_file_fails(self):
        pkg = make_package(self.repo, self.tmp / 'extra.fpk',
                           extra_outer={'unexpected.bin': b'x'})
        result, out = run_verify(pkg, self.repo, 'unsigned', '9.9.9')
        self.assertTrue(any('额外根文件' in label for label in result.fails), out)


class FakeChannel:
    def __init__(self, out=b'OK\n'):
        self.cmd = ''
        self.stdin = b''
        self._out = out
        self.closed = False
        self._exit = 0

    def settimeout(self, _seconds):
        pass

    def exec_command(self, cmd):
        self.cmd = cmd

    def sendall(self, data):
        self.stdin += data

    def shutdown_write(self):
        pass

    def recv_ready(self):
        return bool(self._out)

    def recv(self, _n):
        data, self._out = self._out, b''
        return data

    def recv_stderr_ready(self):
        return False

    def recv_stderr(self, _n):
        return b''

    def exit_status_ready(self):
        return True

    def recv_exit_status(self):
        return self._exit

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, chan):
        self.chan = chan

    def open_session(self, timeout=15):
        return self.chan


class FakeClient:
    def __init__(self, chan):
        self.chan = chan
        self.transport = FakeTransport(chan)

    def get_transport(self):
        return self.transport


class DeployNasTests(unittest.TestCase):
    def test_parse_manifest_version_with_spaces(self):
        text = 'appname                    = babycare-fpk\nversion                    = 1.2.3\n'
        self.assertEqual(deploy_nas.parse_manifest_version(text), '1.2.3')
        self.assertEqual(deploy_nas.parse_manifest_version(''), '')

    def test_known_hosts_selection_and_hashed_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            kh = Path(tmp) / 'known_hosts'
            kh.write_text(
                '[192.168.1.13]:2222 ssh-ed25519 AAAA\n'
                '192.168.1.13 ssh-rsa CCCC\n'
                '|1|hashed ssh-ed25519 BBBB\n', encoding='utf-8')
            self.assertEqual(deploy_nas.load_allowed_host_keys(kh, '192.168.1.13', 2222), ['AAAA'])
            self.assertEqual(deploy_nas.load_allowed_host_keys(kh, '192.168.1.13', 22), ['CCCC'])
            with self.assertRaises(deploy_nas.DeployError):
                deploy_nas.load_allowed_host_keys(kh, '10.0.0.1', 22)
            kh2 = Path(tmp) / 'hashed_only'
            kh2.write_text('|1|hashed ssh-ed25519 BBBB\n', encoding='utf-8')
            with self.assertRaises(deploy_nas.DeployError):
                deploy_nas.load_allowed_host_keys(kh2, '192.168.1.13', 22)

    def test_package_policy_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(Path(tmp) / 'repo')
            unsigned = make_package(repo, Path(tmp) / 'unsigned.fpk')
            signed = make_package(repo, Path(tmp) / 'signed.fpk', signed=True)
            ver, names = deploy_nas.read_fpk_version(unsigned)
            self.assertEqual(ver, '9.9.9')
            self.assertNotIn('META-INF/signature.json', names)
            with self.assertRaises(deploy_nas.DeployError) as ctx:
                deploy_nas.run(SimpleNamespace(fpk=str(unsigned), version='9.9.9',
                                               allow_unsigned=False))
            self.assertIn('未签名包', str(ctx.exception))
            args = argparse.Namespace(
                fpk=str(signed), version='9.9.9', allow_unsigned=False, sha256='',
                host='', port=0, user='', key_file='', known_hosts='', dry_run=True,
                app_dir=deploy_nas.DEFAULT_APP_DIR, socket=deploy_nas.DEFAULT_SOCKET,
                volume='1', health_timeout=1)
            with mock.patch.dict(os.environ, {
                    'DEPLOY_HOST': '', 'DEPLOY_PORT': '', 'DEPLOY_USER': '',
                    'DEPLOY_SSH_KEY_FILE': '', 'DEPLOY_KNOWN_HOSTS_FILE': ''}):
                with self.assertRaises(deploy_nas.DeployError) as ctx2:
                    deploy_nas.run(args)
            self.assertIn('缺少部署参数', str(ctx2.exception))

    def test_remote_sudo_password_only_on_stdin(self):
        chan = FakeChannel(b'OK\n')
        remote = deploy_nas.Remote(FakeClient(chan), sudo_password='pw')
        rc, out, err = remote.run('echo hi', sudo=True)
        self.assertEqual((rc, out, err), (0, 'OK\n', ''))
        self.assertTrue(chan.cmd.startswith("sudo -S -p '' bash -c "))
        self.assertIn("'echo hi'", chan.cmd)
        self.assertNotIn('pw', chan.cmd)
        self.assertEqual(chan.stdin, b'pw\n')

    def test_parse_health(self):
        self.assertEqual(deploy_nas.parse_health('{"status":"ok","database":"connected"}'),
                         {'status': 'ok', 'database': 'connected'})
        self.assertIsNone(deploy_nas.parse_health('not json'))
        self.assertIsNone(deploy_nas.parse_health('[]'))


class QualityTests(unittest.TestCase):
    def test_action_pin_pattern(self):
        self.assertTrue(quality.PINNED_ACTION_RE.match('actions/checkout@' + 'a' * 40))
        self.assertFalse(quality.PINNED_ACTION_RE.match('actions/checkout@v4'))
        self.assertFalse(quality.PINNED_ACTION_RE.match('actions/checkout@' + 'A' * 40))

    def test_walk_uses_finds_nested(self):
        doc = {'jobs': {'a': {'steps': [
            {'uses': 'actions/checkout@' + 'b' * 40},
            {'run': 'echo', 'env': {'uses': 'not-an-action'}},
        ]}}}
        self.assertEqual(list(quality._walk_uses(doc)), ['actions/checkout@' + 'b' * 40])


def main():
    loader = unittest.TestLoader()
    suite = unittest.TestSuite([
        loader.loadTestsFromTestCase(BuildFpkTests),
        loader.loadTestsFromTestCase(VerifyFpkTests),
        loader.loadTestsFromTestCase(DeployNasTests),
        loader.loadTestsFromTestCase(QualityTests),
    ])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == '__main__':
    raise SystemExit(main())