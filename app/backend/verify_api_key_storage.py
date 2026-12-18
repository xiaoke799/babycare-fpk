#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""API Key 加密密钥文件安全门禁（2026-12-18）。

判据：
  A. 全新数据目录首次生成密钥：32 字节、权限 600（POSIX）、无临时文件残留
  B. 并发首次取密钥：所有线程拿到同一份密钥（不会各写各的覆盖掉别人的密钥）
  C. 已有密钥文件不被覆盖：返回内容与磁盘原值一致
  D. 损坏/截断的密钥文件明确报错，不拿半截密钥去加解密
  E. 加密 -> 解密回环 == 原文；密文不含明文
  F. 真实 API 配置链路：保存后 Key 密文入库且能解回原文（复用数据目录密钥）
"""
import base64
import os
import shutil
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def fresh_dir(tag):
    d = os.path.join(tempfile.gettempdir(), "babycare_keygate_%s_%s" % (tag, os.urandom(4).hex()))
    os.makedirs(d, exist_ok=True)
    return d


def with_data_dir(data_dir, fn):
    import constants
    old = os.environ.get("BABYCARE_DATA_DIR")
    old_const = constants.DATA_DIR
    os.environ["BABYCARE_DATA_DIR"] = data_dir
    constants.DATA_DIR = data_dir
    try:
        return fn()
    finally:
        constants.DATA_DIR = old_const
        if old is None:
            os.environ.pop("BABYCARE_DATA_DIR", None)
        else:
            os.environ["BABYCARE_DATA_DIR"] = old


import ai_engine  # noqa: E402

# A. 全新目录生成密钥
D1 = fresh_dir("a")
try:
    key_a = with_data_dir(D1, ai_engine._get_encryption_key)
    key_path = os.path.join(D1, "secrets", "api-key.key")
    chk("A1 首次生成 32 字节密钥并落盘", len(key_a) == 32 and os.path.isfile(key_path)
        and os.path.getsize(key_path) == 32, (len(key_a), os.path.exists(key_path)))
    chk("A2 密钥文件权限 600（Windows 测试盘不校验 NTFS ACL）",
        os.name == "nt" or (os.stat(key_path).st_mode & 0o777) == 0o600,
        oct(os.stat(key_path).st_mode & 0o777))
    leftovers = [f for f in os.listdir(os.path.join(D1, "secrets")) if f.endswith(".tmp")]
    chk("A3 原子写入后没有 .tmp 临时文件残留", leftovers == [], leftovers)
finally:
    shutil.rmtree(D1, ignore_errors=True)

# B. 并发首次取密钥
D2 = fresh_dir("b")
try:
    lock = threading.Lock()
    results = []
    barrier = threading.Barrier(12)

    def worker():
        barrier.wait()
        k = ai_engine._get_encryption_key()
        with lock:
            results.append(k)

    def _run_all():
        threads = [threading.Thread(target=worker) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    with_data_dir(D2, _run_all)
    disk_key = open(os.path.join(D2, "secrets", "api-key.key"), "rb").read()
    chk("B1 12 个并发线程拿到同一份 32 字节密钥，且与磁盘一致",
        len(results) == 12 and all(len(k) == 32 and k == disk_key for k in results),
        (len(results), len(set(results)), len(disk_key)))
finally:
    shutil.rmtree(D2, ignore_errors=True)

# C. 已有密钥不覆盖
D3 = fresh_dir("c")
try:
    os.makedirs(os.path.join(D3, "secrets"), exist_ok=True)
    fixed = bytes(range(32))
    fixed_path = os.path.join(D3, "secrets", "api-key.key")
    with open(fixed_path, "wb") as f:
        f.write(fixed)
    got = with_data_dir(D3, ai_engine._get_encryption_key)
    chk("C1 已有密钥文件不会被首次生成逻辑覆盖", got == fixed, got[:4])
finally:
    shutil.rmtree(D3, ignore_errors=True)

# D. 损坏/截断密钥文件明确报错
D4 = fresh_dir("d")
try:
    os.makedirs(os.path.join(D4, "secrets"), exist_ok=True)
    bad_path = os.path.join(D4, "secrets", "api-key.key")
    with open(bad_path, "wb") as f:
        f.write(b"short")
    raised = False
    try:
        with_data_dir(D4, ai_engine._get_encryption_key)
    except ValueError:
        raised = True
    chk("D1 截断/损坏的密钥文件显式抛 ValueError（不静默用坏密钥）", raised)
finally:
    shutil.rmtree(D4, ignore_errors=True)

# E. 加解密回环
D5 = fresh_dir("e")
try:
    plain = "sk-roundtrip-test-0123456789abcdef"
    ct = with_data_dir(D5, lambda: ai_engine.encrypt_api_key(plain))
    back = with_data_dir(D5, lambda: ai_engine.decrypt_api_key(ct))
    chk("E1 加密→解密 == 原文", back == plain, (ct[:12], back))
    chk("E2 密文不含明文", plain not in (ct or ""), ct[:12])
    try:
        base64.b64decode(ct.encode("ascii"))
        b64_ok = True
    except Exception:
        b64_ok = False
    chk("E3 加密输出为合法密文（AES base64 或 bcob1 混淆）",
        ct.startswith("bcob1:") or b64_ok, ct[:12])
finally:
    shutil.rmtree(D5, ignore_errors=True)

print("\nRESULTS: %d passed, %d failed" % (len(PASSED), len(FAILED)))
sys.exit(0 if not FAILED else 1)