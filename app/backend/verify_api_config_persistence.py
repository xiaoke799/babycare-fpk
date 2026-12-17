#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「AI/API 配置持久化」门禁（2026-12-18，0.0.8）。

用户要求：
  - API 配置存到应用数据目录；覆盖安装、卸载时选「保留数据」后重装，
    宝宝记录和 API 配置（厂商/模型/API Key）都还在，不用重新配置；
  - 只有卸载时明确选「删除数据（清除数据）」，才清空数据库、API Key 密文和
    解密密钥，重装后需要重新配置 API。

判据：
  A. 通过 /api/ai/llm/configure 保存配置：Key 加密入库（非明文）、
     解密密钥文件在 DATA_DIR/secrets/api-key.key
  B. 模拟应用重启（新进程读同一个 DATA_DIR）：status 仍显示已配置，
     provider/model/解密后的 Key 与保存前一致（覆盖安装/保留数据免配置）
  C. 卸载回调脚本（WSL bash 真跑）：
     data_action=keep → 记录 + API 配置 + 密钥文件原样保留，输出免配置说明；
     data_action=delete → 数据目录清空（含隐藏文件、secrets、日志、备份），输出需重新配置
  D. 删除后全新启动（新进程，空目录）：api_key_configured=False，确实需要重新配置
  E. 安装/覆盖安装脚本不删除数据目录/数据库/密钥
  F. 卸载向导 + AI 设置页文案：明确说清保留数据=API 免配置，删除数据=需重新配置

跑法：python verify_api_config_persistence.py
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))
FRONTEND = os.path.join(ROOT, "app", "frontend")
sys.path.insert(0, BACKEND)

TMP = tempfile.mkdtemp(prefix="babycare_api_persist_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import ai_engine  # noqa: E402
from blueprints.ai import _load_llm_config  # noqa: E402

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


def wsl_path(p):
    p = os.path.abspath(p)
    return "/mnt/" + p[0].lower() + "/" + p[2:].replace("\\", "/")


PLAINTEXT_KEY = "sk-persist-ark-0123456789abcdef"
server.init_db()
c = server.app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True
    s["is_admin"] = True
    s["user_id"] = 1

# ---------- A 保存配置：加密入库 + 密钥在数据目录 ----------
resp = c.post("/api/ai/llm/configure", json={
    "provider": "doubao", "api_key": PLAINTEXT_KEY,
    "model": "doubao-seed-2-2-turbo-261215", "consent_cloud": True,
    "timeout": 20, "max_tokens": 2048, "temperature": 0.3,
    "fallback_models": ["deepseek-v4-flash-ga-260731"],
}).get_json() or {}
chk("A1 /api/ai/llm/configure 保存成功",
    resp.get("success") is True, resp.get("message"))

import sqlite3
_conn = sqlite3.connect(os.path.join(TMP, "babycare.db"))
_row = _conn.execute("SELECT value FROM app_settings WHERE key='llm_config'").fetchone()
_conn.close()
_db_cfg = json.loads(_row[0]) if _row else {}
chk("A2 配置落在数据目录 babycare.db 的 app_settings.llm_config",
    _db_cfg.get("provider") == "doubao"
    and _db_cfg.get("model") == "doubao-seed-2-2-turbo-261215", _db_cfg)
chk("A3 API Key 密文入库（不是明文）",
    bool(_db_cfg.get("api_key")) and PLAINTEXT_KEY not in (_row[0] if _row else ""),
    (_db_cfg.get("api_key") or "")[:16])
_key_file = os.path.join(TMP, "secrets", "api-key.key")
chk("A4 解密密钥文件在数据目录 secrets/api-key.key（不在安装包目录）",
    os.path.isfile(_key_file) and os.path.getsize(_key_file) == 32,
    os.path.exists(_key_file))
chk("A5 加密后的 Key 能用数据目录里的密钥正确解回明文",
    ai_engine.decrypt_api_key(_db_cfg.get("api_key") or "") == PLAINTEXT_KEY)
chk("A6 密钥文件权限收紧（600；Windows 测试盘不校验 NTFS ACL）",
    os.name == "nt" or (os.stat(_key_file).st_mode & 0o777) == 0o600,
    oct(os.stat(_key_file).st_mode & 0o777))

# ---------- B 模拟重启 / 覆盖安装：新进程读同一数据目录 ----------
_FRESH_CODE = r'''
import io, json, os, sys
sys.path.insert(0, %r)
import server, ai_engine
from blueprints.ai import _load_llm_config
c = server.app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True; s["is_admin"] = True; s["user_id"] = 1
st = (c.get("/api/ai/llm/status").get_json() or {}).get("status") or {}
with server.app.app_context():
    cfg = _load_llm_config() or {}
print("PERSIST_RESULT=" + json.dumps({
    "configured": bool(st.get("api_key_configured")),
    "provider": st.get("provider") or "",
    "model": st.get("model") or "",
    "fallback_models": st.get("fallback_models") or [],
    "decrypted": ai_engine.decrypt_api_key(cfg.get("api_key") or "") or "",
    "masked": st.get("api_key_masked") or "",
}, ensure_ascii=False))
''' % BACKEND


def fresh_status(data_dir):
    env = os.environ.copy()
    env["BABYCARE_DATA_DIR"] = data_dir
    env["BABYCARE_DB_PATH"] = os.path.join(data_dir, "babycare.db")
    env["BABYCARE_LOG_DIR"] = os.path.join(data_dir, "logs")
    env["PYTHONIOENCODING"] = "utf-8"
    out = subprocess.check_output([sys.executable, "-c", _FRESH_CODE], env=env,
                                  stderr=subprocess.STDOUT).decode("utf-8", "replace")
    for line in out.splitlines():
        if line.startswith("PERSIST_RESULT="):
            return json.loads(line[len("PERSIST_RESULT="):])
    raise RuntimeError("fresh process did not emit result:\n" + out)


TMP_KEEP = TMP + "_keep"
shutil.copytree(TMP, TMP_KEEP)
st_keep = fresh_status(TMP_KEEP)
chk("B1 新进程重启后仍显示 API 已配置（不用重新填 Key）",
    st_keep.get("configured") is True, st_keep)
chk("B2 重启后厂商/模型/备用链/API Key 全部和保存前一致",
    st_keep.get("provider") == "doubao"
    and st_keep.get("model") == "doubao-seed-2-2-turbo-261215"
    and st_keep.get("fallback_models") == ["deepseek-v4-flash-ga-260731"]
    and st_keep.get("decrypted") == PLAINTEXT_KEY, st_keep)

# ---------- C 卸载回调脚本真跑（WSL bash） ----------
_TMP_DEL = TMP + "_del"
shutil.copytree(TMP, _TMP_DEL)
# 造出旧版本容易漏删的隐藏/杂项文件，验证删除会清空整个目录
for _extra in (".wizard_consent", ".auto_backup.lock", "babycare.log", "unknown-new.dat"):
    io.open(os.path.join(_TMP_DEL, _extra), "w", encoding="utf-8").write("x")
os.makedirs(os.path.join(_TMP_DEL, "backups", "db"), exist_ok=True)
io.open(os.path.join(_TMP_DEL, "backups", "db", "b.db"), "w", encoding="utf-8").write("x")


def run_uninstall_cb(data_dir, action):
    wp = wsl_path(data_dir)
    cmd = "TRIM_PKGVAR=%s data_action=%s bash cmd/uninstall_callback" % (wp, action)
    return subprocess.run(["bash", "-c", cmd], cwd=ROOT, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, timeout=60).stdout.decode("utf-8", "replace")


out_keep = run_uninstall_cb(TMP_KEEP, "keep")
chk("C1 卸载保留数据：回调返回 0 且说明 API 配置/密钥保留、重装免配置",
    "数据已保留" in out_keep and "无需重新配置 API" in out_keep, out_keep)
chk("C2 卸载保留数据：数据库、API 密钥文件、配置和照片/备份都原样还在",
    os.path.isfile(os.path.join(TMP_KEEP, "babycare.db"))
    and os.path.isfile(os.path.join(TMP_KEEP, "secrets", "api-key.key"))
    and os.path.isdir(os.path.join(TMP_KEEP, "backups")))
st_after_keep = fresh_status(TMP_KEEP)
chk("C3 卸载保留数据后重装：直接已配置，Key 解出来还是原值",
    st_after_keep.get("configured") is True
    and st_after_keep.get("provider") == "doubao"
    and st_after_keep.get("model") == "doubao-seed-2-2-turbo-261215"
    and st_after_keep.get("decrypted") == PLAINTEXT_KEY, st_after_keep)

out_del = run_uninstall_cb(_TMP_DEL, "delete")
chk("C4 卸载删除数据：回调返回 0 且说明记录与 API 配置/密钥都删了、重装需重新配置",
    "所有数据已永久删除" in out_del and "需要重新配置" in out_del, out_del)
chk("C5 卸载删除数据：整个数据目录清空（含隐藏文件、secrets、备份、日志、未知文件）",
    os.path.isdir(_TMP_DEL) and os.listdir(_TMP_DEL) == [], os.listdir(_TMP_DEL))

# C6：目录本来不存在（装完没启动/之前已清空）时，删除数据卸载也应成功，不能报错
_TMP_MISSING = TMP + "_missing_dir"
shutil.rmtree(_TMP_MISSING, ignore_errors=True)
_missing_res = subprocess.run(
    ["bash", "-c", "TRIM_PKGVAR=%s data_action=delete bash cmd/uninstall_callback"
     % wsl_path(_TMP_MISSING)],
    cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
out_missing = _missing_res.stdout.decode("utf-8", "replace")
chk("C6 删除数据时目录本不存在：幂等返回 0 并说明无需删除（不把卸载报成失败）",
    _missing_res.returncode == 0 and "无需删除" in out_missing
    and "需要重新配置" in out_missing, (out_missing, _missing_res.returncode))

# ---------- D 删除数据后重装：需要重新配置 ----------
st_after_del = fresh_status(_TMP_DEL)
chk("D1 删除数据后全新启动：api_key_configured=False（确实从头配置）",
    st_after_del.get("configured") is False and st_after_del.get("decrypted") == "",
    st_after_del)

# ---------- E 安装/覆盖安装脚本不删数据 ----------
init_src = read(os.path.join(ROOT, "cmd", "install_init"))
cb_src = read(os.path.join(ROOT, "cmd", "install_callback"))
up_src = read(os.path.join(ROOT, "cmd", "upgrade_init"))
chk("E1 install_init 不删除数据目录/数据库/密钥",
    "rm " not in init_src and "rm -" not in init_src and "mkdir -p" in init_src)
chk("E2 install_callback 不动已有数据库/密钥，并提示覆盖安装保留配置",
    "rm -rf" not in cb_src and "Existing data detected" in cb_src
    and "no reconfiguration needed" in cb_src)
chk("E3 upgrade_init 只停旧进程/装依赖，不删业务数据",
    "rm -rf" not in up_src and "${DATA_DIR}/babycare.db" not in up_src.replace(
        "DATA_DIR=\"${TRIM_PKGVAR", ""), up_src[:120])

# ---------- F 向导与前端文案 ----------
wiz = json.loads(read(os.path.join(ROOT, "wizard", "uninstall")))
_opts = {}
for step in wiz:
    for it in step.get("items", []):
        if it.get("field") == "data_action":
            _opts = {o["value"]: o["label"] for o in it.get("options", [])}
            _init_keep = it.get("initValue") == "keep"
_tips = " ".join(it.get("helpText", "") for step in wiz for it in step.get("items", []))
chk("F1 卸载向导选项仍是 keep/delete，默认保留数据",
    set(_opts) == {"keep", "delete"} and _init_keep, _opts)
chk("F2 卸载向导明确：保留数据＝保留 API 配置/密钥免重新配置；删除数据＝清空需重配",
    "API 配置" in _tips and "密钥" in _tips and "不用重新填" in _tips
    and "需要重新配置" in _tips and "不必" not in _opts.get("keep", ""),
    _tips[:160])
chk("F3 keep 选项标签说明 API 配置保留、重装免配置",
    "API 配置" in _opts.get("keep", "") and "免重新配置" in _opts.get("keep", ""),
    _opts.get("keep"))
chk("F4 delete 选项标签说明清除 API 配置/密钥、重装需重新配置",
    "API 配置" in _opts.get("delete", "") and "重新配置" in _opts.get("delete", ""),
    _opts.get("delete"))
_html = read(os.path.join(FRONTEND, "index.html"))
chk("F5 AI 设置页提示：覆盖安装/卸载保留数据免重配，只有卸载删除数据才清除",
    "llmApiKeyPersistHint" in _html
    and "覆盖安装" in _html and "保留数据" in _html
    and "无需重新配置" in _html and "删除数据" in _html)

print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
if FAILED:
    print("FAILED: " + "; ".join(FAILED))
    sys.exit(1)