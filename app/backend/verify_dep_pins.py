#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：依赖版本三处口径必须一致（requirements / 装机脚本 / vendor）。

为什么需要这道门禁：同一条依赖的版本被写死了三处，而且三处谁都不管谁——
  1) app/backend/requirements.txt（人看的标准清单，CI 装它）；
  2) cmd/install_callback 里的 `pip install flask==3.0.0 gunicorn==21.2.0 pillow==10.4.0`（真机兜底安装用）；
  3) app/backend/vendor/*.dist-info（`cmd/install_init` 明写「vendor 是权威来源」，
     所以真机上真正被 import 的是这个目录，不是 pip 装的那份）。
后果是「升了版本却没生效」或「换台机器行为不一样」：只改 requirements，
Dependabot 提的 PR 看着绿，真机照旧跑 vendor 里的老版本；只改 vendor，
CI 用 requirements 装的又是另一版，测试与线上分叉。三处不一致不会让任何一条功能报错，
只会让「这个版本到底修没修」变成玄学，所以按硬断言钉住。

判据：
  1) requirements.txt 能解析出 name==version 的 pin（至少 Flask / gunicorn / Pillow 三条）；
  2) cmd/install_callback 里每一处 `pip install` 的 name==version 与 requirements 完全一致；
  3) requirements 里每个 pin 都必须出现在 install_callback 的硬编码清单里（防漏装）；
  4) vendor 里存在的包，其 dist-info 版本必须等于 requirements 的 pin；
  5) requirements 里 vendor 没有的包（gunicorn / Pillow），必须由 pip 路径装上，
     且 vendor 里确实没有同名包（否则「权威来源」歧义）；
  6) cmd/install_init 不许再出现第二份硬编码版本清单（只允许走 requirements.txt）；
  7) vendor 的 flask 目录必须真实存在（安装脚本的 `import flask` 探测才有意义）。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
REQ = os.path.join(HERE, "requirements.txt")
CALLBACK = os.path.join(ROOT, "cmd", "install_callback")
INIT = os.path.join(ROOT, "cmd", "install_init")
VENDOR = os.path.join(HERE, "vendor")

fails = []
checks = 0


def chk(label, cond, detail=None):
    global checks
    checks += 1
    if cond:
        print("  [OK]  " + label)
    else:
        print("  [XX]  " + label + (("  -> " + str(detail)) if detail else ""))
        fails.append(label)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def norm(name):
    return name.strip().lower().replace("_", "-")


# ---------- 1. requirements ----------
req_pins = {}
for line in read(REQ).splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;]+)$", line)
    if m:
        req_pins[norm(m.group(1))] = m.group(2).strip()
chk("requirements.txt 解析到 pin（>=3 条）", len(req_pins) >= 3, req_pins)
for must in ("flask", "gunicorn", "pillow"):
    chk("requirements.txt 里有 %s 的精确 pin" % must, must in req_pins, req_pins)

# ---------- 2/3. install_callback 硬编码 ----------
cb = read(CALLBACK)
cb_pins = {}
for m in re.finditer(r"([A-Za-z0-9_.\-]+)==([0-9][0-9A-Za-z.\-]*)", cb):
    cb_pins[norm(m.group(1))] = m.group(2)
chk("install_callback 有硬编码 pin（>=3 条）", len(cb_pins) >= 3, cb_pins)
mismatch = {k: (v, req_pins.get(k)) for k, v in cb_pins.items() if req_pins.get(k) != v}
chk("install_callback 的每个 pin 都与 requirements 一致", not mismatch, mismatch)
missing = [k for k in req_pins if k not in cb_pins]
chk("requirements 的每个包都在 install_callback 里装", not missing, missing)

# ---------- 4/5. vendor ----------
vend = {}
if os.path.isdir(VENDOR):
    for d in os.listdir(VENDOR):
        if not d.endswith(".dist-info"):
            continue
        mp = os.path.join(VENDOR, d, "METADATA")
        if not os.path.isfile(mp):
            continue
        name = ver = None
        for line in read(mp).splitlines():
            if line.startswith("Name: ") and name is None:
                name = norm(line[6:])
            elif line.startswith("Version: ") and ver is None:
                ver = line[9:].strip()
        if name:
            vend[name] = ver
chk("能读到 vendor 的 dist-info（>0 个）", len(vend) > 0, len(vend))
vend_mismatch = {k: (v, req_pins[k]) for k, v in vend.items() if k in req_pins and req_pins[k] != v}
chk("vendor 里 requirements 覆盖的包版本与 pin 一致", not vend_mismatch, vend_mismatch)
chk("vendor 里 flask 版本 == requirements pin",
    vend.get("flask") == req_pins.get("flask"), (vend.get("flask"), req_pins.get("flask")))

not_vendored = [k for k in req_pins if k not in vend]
for k in not_vendored:
    chk("%s 不在 vendor、由 pip 路径提供（有 pin 且 callback 会装）" % k,
        k in cb_pins and cb_pins[k] == req_pins[k], (k, cb_pins.get(k), req_pins[k]))

# ---------- 6/7. install_init 不许有第二份清单 ----------
ini = read(INIT)
ini_pins = re.findall(r"[A-Za-z0-9_.\-]+==[0-9][0-9A-Za-z.\-]*", ini)
chk("install_init 里没有第二份硬编码版本清单", not ini_pins, ini_pins)
chk("install_init 走 requirements.txt 安装", "requirements.txt" in ini, None)
chk("install_init 声明 vendor 为权威来源", "vendor" in ini.lower(), None)
chk("vendor/flask 目录真实存在（import 探测才有意义）",
    os.path.isdir(os.path.join(VENDOR, "flask")), VENDOR)

# ---------- 汇总 ----------
print("\n==============================================")
print("通过 %d 项，失败 %d 项" % (checks - len(fails), len(fails)))
if fails:
    print("失败项：")
    for f in fails:
        print("  - " + f)
print("==============================================")
sys.exit(1 if fails else 0)
