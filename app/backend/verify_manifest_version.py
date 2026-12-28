#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：版本号从 manifest 真值读取，覆盖 fnOS 应用中心安装布局。

2026-12-19 真机复测事故：安装包在真机上代码位于 /vol1/@appcenter/babycare-fpk/backend，
而 manifest 由应用中心放在 /var/apps/babycare-fpk/manifest。旧实现只沿 BASE_DIR
往上找 3 层，真机上永远读不到 manifest → /api/storage/app-info 的 version 为空，
关于页显示「版本 —」。本门禁同时锁定源码树、便携解包、fnOS 应用中心三种布局。
"""
import os
import shutil
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
sys.path.insert(0, BACKEND)

import constants  # noqa: E402

fails = []


def chk(label, cond, detail=""):
    print(("  [OK]   " if cond else "  [FAIL] ") + label + ((" -> " + str(detail)) if (detail and not cond) else ""))
    if not cond:
        fails.append(label)


# 1) 源码树：APP_VERSION 等于仓库 manifest 的 version
mf_ver = ""
with open(os.path.join(ROOT, "manifest"), encoding="utf-8") as fh:
    for line in fh:
        if "=" in line:
            k, _, v = line.strip().partition("=")
            if k.strip() == "version":
                mf_ver = v.strip()
                break
chk("仓库 manifest 能读到 version 且形如 x.y.z", bool(mf_ver) and mf_ver.count(".") == 2, mf_ver)
chk("源码树 APP_VERSION == manifest version", constants.APP_VERSION == mf_ver,
    "APP_VERSION=%r manifest=%r" % (constants.APP_VERSION, mf_ver))

# 2) 模拟 fnOS 应用中心布局（包名与目录名一致）
tmp = tempfile.mkdtemp(prefix="bc_ver_")
try:
    pkg = "babycare-fpk"
    app_root = os.path.join(tmp, "vol1", "@appcenter", pkg)
    backend = os.path.join(app_root, "backend")
    os.makedirs(backend)
    apps = os.path.join(tmp, "apps")
    os.makedirs(os.path.join(apps, pkg))
    with open(os.path.join(apps, pkg, "manifest"), "w", encoding="utf-8") as fh:
        fh.write("appname=babycare-fpk\nversion = 9.8.7\ndisplay_name=育儿宝\n")
    got = constants._read_manifest_version(base_dir=backend, apps_dir=apps)
    chk("fnOS 布局（/var/apps/<pkg>/manifest）能读到版本", got == "9.8.7", got)

    # 3) 应用中心目录名与包名不一致时，靠 target 符号链接反查
    apps2 = os.path.join(tmp, "apps2")
    other = os.path.join(apps2, "renamed-dir")
    os.makedirs(other)
    with open(os.path.join(other, "manifest"), "w", encoding="utf-8") as fh:
        fh.write("version=9.8.6\n")
    linked = False
    try:
        os.symlink(app_root, os.path.join(other, "target"), target_is_directory=True)
        linked = True
    except (OSError, NotImplementedError) as exc:
        print("  [SKIP] Windows 下无法创建符号链接，跳过 target 反查子项：%s" % exc)
    if linked:
        got2 = constants._read_manifest_version(base_dir=backend, apps_dir=apps2)
        chk("应用中心目录改名后仍能通过 target 符号链接读到版本", got2 == "9.8.6", got2)

    # 4) 完全找不到时保持空串（不假装是真实版本）
    empty_apps = os.path.join(tmp, "no_apps")
    os.makedirs(empty_apps)
    lone = os.path.join(tmp, "lone", "pkg", "backend")
    os.makedirs(lone)
    got3 = constants._read_manifest_version(base_dir=lone, apps_dir=empty_apps)
    chk("找不到 manifest 时返回空串而不是猜测版本", got3 == "", got3)

    # 5) 便携解包布局：<app>/manifest 与 backend 同级（向上搜索仍覆盖）
    portable = os.path.join(tmp, "portable")
    os.makedirs(os.path.join(portable, "backend"))
    os.makedirs(os.path.join(portable, "app"))
    with open(os.path.join(portable, "manifest"), "w", encoding="utf-8") as fh:
        fh.write("version=9.8.5\n")
    got4 = constants._read_manifest_version(
        base_dir=os.path.join(portable, "app", "backend"), apps_dir=empty_apps)
    chk("源码 / 便携布局向上 3 层搜索仍能读到版本", got4 == "9.8.5", got4)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("=" * 50)
if fails:
    print("失败项：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("全部通过")