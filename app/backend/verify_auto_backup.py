#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自动备份门禁（2026-12-25，0.0.13 真机复现后修复）。

背景（真机复现）：
  用户在真机启用「定时自动备份」/ 点「立即自动备份」后都没有任何备份文件，
  接口返回 last_message = "自动备份失败: Working outside of application context."
  根因两处：
    ① 后台线程 / 手动触发线程没有 Flask 应用上下文，_collect_all_data() 与
       write_backup_archive() 走 get_db()（Flask g）/ current_app 直接抛错；
    ② 就算不抛错，_run_auto_backup 写的是 DATA_DIR/backups 私有目录，而列表 /
       下载 / 恢复 / 总览用的是 _get_backup_dir()（fnOS 共享目录 backups），
       备份写进去也「看不见」。

断言：
  A. 静态：_run_auto_backup 补 app_context；_do_auto_backup 用 _get_backup_dir；
     原子落盘（tmp + os.replace）；循环不因单次异常退出
  B. 纯函数：_auto_backup_due 到期/未到期/失败退避；_compute_auto_backup_next_run
  C. 核心回归：无应用上下文线程里 _run_auto_backup 成功，备份落在列表可见目录，
     列表/总览/配置状态都能看到，archive 校验通过
  D. 共享目录：TRIM_DATA_SHARE_PATHS 指向共享 backups 时写共享目录（与列表一致）
  E. 手动触发接口：200 后线程完成并落盘；running 时 409
  F. 轮转：只清自动备份，保留 keep_count 份；手动备份不受影响
  G. 失败路径：状态 error 落库、不留 .tmp、不留半截文件、退避 10 分钟
  H. 重启持久化：内存清空后从 app_settings 恢复；缺 last_run 时用最新文件兜底
  I. 前端：失败原因展示、触发后自动刷新、说明文案、status-error 样式
  J. 负向对照：不经 app_context 直接调 _do_auto_backup 必失败（证明修复点有效）
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
FRONTEND = os.path.join(ROOT, "app", "frontend")
sys.path.insert(0, HERE)

TMP = tempfile.mkdtemp(prefix="babycare_auto_backup_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")
os.environ.pop("TRIM_DATA_SHARE_PATHS", None)

if "fcntl" not in sys.modules:
    _fcntl = types.ModuleType("fcntl")
    _fcntl.LOCK_EX, _fcntl.LOCK_NB, _fcntl.LOCK_UN = 2, 4, 8
    _fcntl.flock = lambda *a, **k: None
    sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import blueprints.storage as storage  # noqa: E402
import blueprints.backup as backup_bp  # noqa: E402

PASSED, FAILED = [], []


def chk(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("  [ok]   " if cond else "  [FAIL] ") + name + ("" if cond else "  <-- " + str(detail)))


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def reset_state(**over):
    st = storage._auto_backup_state
    for k in list(st.keys()):
        st.pop(k, None)
    st.update({
        "enabled": False, "interval_hours": 24, "keep_count": 10,
        "last_run": None, "last_attempt": None, "last_status": None,
        "last_message": "", "next_run": None, "running": False,
    })
    st.update(over)


def db_rows():
    conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
    try:
        return dict(conn.execute("SELECT key, value FROM app_settings WHERE key LIKE 'autobackup_%'").fetchall())
    finally:
        conn.close()


def clear_settings():
    conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
    conn.execute("DELETE FROM app_settings WHERE key LIKE 'autobackup_%'")
    conn.commit()
    conn.close()


def auto_files(d=None):
    d = d or os.path.join(TMP, "backups")
    if not os.path.isdir(d):
        return []
    return sorted(f for f in os.listdir(d) if f.startswith("auto_backup_") and f.endswith(".zip"))


def run_in_thread(fn, *args):
    box = {}

    def _w():
        try:
            box["ret"] = fn(*args)
        except Exception as e:  # noqa: BLE001
            box["err"] = repr(e)
    t = threading.Thread(target=_w, daemon=True)
    t.start()
    t.join(20)
    return box


# ---------------------------------------------------------------------------
print("=== A. 静态判据（修复点仍在代码里） ===")
src = read(os.path.join(HERE, "blueprints", "storage.py"))
chk("_run_auto_backup 会 push app_context", "with app_obj.app_context():" in src and "def _do_auto_backup" in src)
chk("_do_auto_backup 写入与列表一致的 _get_backup_dir()", "backup_dir = _get_backup_dir()" in src)
chk("不再写私有目录 dirs['backups']", 'backup_dir = dirs["backups"]' not in src)
chk("原子落盘 tmp + os.replace", "os.replace(tmp_path, filepath)" in src and "os.remove(tmp_path)" in src)
chk("调度循环捕获异常不退出", "自动备份调度循环异常" in src)
chk("失败退避常量存在", "_AUTO_BACKUP_RETRY_SECONDS = 600" in src)
chk("运行状态落库键存在", "autobackup_last_attempt" in src and "autobackup_last_status" in src)
bsrc = read(os.path.join(HERE, "blueprints", "backup.py"))
chk("_get_backup_dir 无上下文也能解析（try/except current_app）",
    "后台线程（自动备份）调用时没有请求上下文" in bsrc and "except Exception:" in bsrc)

# 先屏蔽真实后台循环线程，避免测试期间被调度线程打扰
storage._auto_backup_loop = lambda: None
server.init_db()
c = server.app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True
    s["is_admin"] = True
    s["user_id"] = 1

# 首请求触发 _do_init（启动自动备份线程：已屏蔽循环体，只验证 app 捕获）
r0 = c.get("/api/storage/auto-backup/config")
chk("配置接口可访问", r0.status_code == 200, r0.status_code)
chk("_start_auto_backup_thread 捕获到 app 对象", storage._auto_backup_app is server.app,
    repr(storage._auto_backup_app))

# ---------------------------------------------------------------------------
print()
print("=== B. 纯函数：到期判定与下次时间 ===")
t0 = datetime.datetime(2026, 12, 25, 10, 0, 0)
chk("未启用 → 不跑", storage._auto_backup_due(t0, {"enabled": False}) is False)
chk("running=True → 不跑", storage._auto_backup_due(t0, {"enabled": True, "running": True}) is False)
chk("启用且从未成功 → 立即跑", storage._auto_backup_due(t0, {"enabled": True, "interval_hours": 24}) is True)
chk("距上次成功 23h → 未到期",
    storage._auto_backup_due(t0, {"enabled": True, "interval_hours": 24,
                                  "last_run_dt": t0 - datetime.timedelta(hours=23)}) is False)
chk("距上次成功 25h → 到期",
    storage._auto_backup_due(t0, {"enabled": True, "interval_hours": 24,
                                  "last_run_dt": t0 - datetime.timedelta(hours=25)}) is True)
chk("失败后 5 分钟内 → 退避不重试",
    storage._auto_backup_due(t0, {"enabled": True, "interval_hours": 24, "last_status": "error",
                                  "last_attempt_dt": t0 - datetime.timedelta(minutes=5)}) is False)
chk("失败后 11 分钟 → 重试",
    storage._auto_backup_due(t0, {"enabled": True, "interval_hours": 24, "last_status": "error",
                                  "last_attempt_dt": t0 - datetime.timedelta(minutes=11)}) is True)
chk("未启用 next_run=None", storage._compute_auto_backup_next_run({"enabled": False}) is None)
chk("从未成功 next_run=下次检查时",
    storage._compute_auto_backup_next_run({"enabled": True, "interval_hours": 24}) == "下次检查时")
chk("成功后 next_run=上次+间隔",
    storage._compute_auto_backup_next_run({"enabled": True, "interval_hours": 6,
                                           "last_run_dt": t0}) == "2026-12-25 16:00:00")
chk("到期尝试失败 next_run=尝试+10分钟",
    storage._compute_auto_backup_next_run({"enabled": True, "interval_hours": 24,
                                           "last_run_dt": t0 - datetime.timedelta(hours=25),
                                           "last_status": "error", "last_attempt_dt": t0}) == "2026-12-25 10:10:00")

# ---------------------------------------------------------------------------
print()
print("=== C. 核心回归：无应用上下文线程里执行自动备份 ===")
clear_settings()
reset_state()
storage._load_auto_backup_config()
r = c.post("/api/storage/auto-backup/config", json={"enabled": True, "interval_hours": 24, "keep_count": 3})
body = r.get_json() or {}
chk("启用配置 200 + saved=True", r.status_code == 200 and body.get("saved") is True, body)
rows = db_rows()
chk("配置已落库 app_settings", rows.get("autobackup_enabled") == "1" and rows.get("autobackup_interval_hours") == "24"
    and rows.get("autobackup_keep_count") == "3", rows)

now = datetime.datetime(2026, 12, 25, 10, 0, 0)
box = run_in_thread(storage._run_auto_backup, now)
chk("后台线程（无 app context）执行成功", box.get("ret") is True, box)
files = auto_files()
chk("备份文件落在 _get_backup_dir()（列表同一目录）", "auto_backup_20261225_100000.zip" in files, files)
fpath = os.path.join(TMP, "backups", "auto_backup_20261225_100000.zip")
rep = backup_bp.inspect_backup_archive(fpath)
chk("备份包完整可恢复（inspect ok）", rep.get("ok") is True, rep)
chk("无残留 .tmp", not any(f.endswith(".tmp") for f in os.listdir(os.path.join(TMP, "backups"))),
    os.listdir(os.path.join(TMP, "backups")))

r = c.get("/api/backup/list")
body = r.get_json() or {}
names = [x.get("filename") for x in (body.get("data") or [])]
chk("备份列表能看到自动备份", "auto_backup_20261225_100000.zip" in names, names)
r = c.get("/api/storage/overview")
ov = (r.get_json() or {}).get("backups") or {}
chk("存储总览计入自动备份", ov.get("count", 0) >= 1 and ov.get("last_backup"), ov)

r = c.get("/api/storage/auto-backup/config")
cfg = r.get_json() or {}
chk("配置状态 last_status=success", cfg.get("last_status") == "success", cfg)
chk("last_run 记录正确", cfg.get("last_run") == "2026-12-25 10:00:00", cfg.get("last_run"))
chk("last_message 指向新文件", "auto_backup_20261225_100000.zip" in (cfg.get("last_message") or ""), cfg.get("last_message"))
chk("next_run = 上次成功 + 24h", cfg.get("next_run") == "2026-12-26 10:00:00", cfg.get("next_run"))
chk("running 已复位", cfg.get("running") is False, cfg.get("running"))
rows = db_rows()
chk("成功状态落库", rows.get("autobackup_last_status") == "success" and rows.get("autobackup_last_run") == "2026-12-25 10:00:00", rows)
chk("1 小时后不重复备份", storage._auto_backup_due(now + datetime.timedelta(hours=1)) is False)

# ---------------------------------------------------------------------------
print()
print("=== D. 共享目录优先：写进 fnOS 共享 backups（与列表一致） ===")
share_dir = os.path.join(TMP, "share_root", "babycare-fpk", "backups")
os.makedirs(share_dir, exist_ok=True)
# Windows 上 TRIM_DATA_SHARE_PATHS 按 ':' 切分会把盘符切开（fnOS 是 Linux 无此问题），
# 这里直接模拟 fnOS 已解析到共享目录的分支
_orig_share_dir = backup_bp._get_share_dir
backup_bp._get_share_dir = lambda name: share_dir if name == "backups" else _orig_share_dir(name)
now_share = datetime.datetime(2026, 12, 26, 11, 0, 0)
box = run_in_thread(storage._run_auto_backup, now_share)
chk("线程内备份成功（共享目录）", box.get("ret") is True, box)
chk("文件写进共享目录 backups", os.path.isfile(os.path.join(share_dir, "auto_backup_20261226_110000.zip")))
chk("不再写私有目录", not os.path.exists(os.path.join(TMP, "backups", "auto_backup_20261226_110000.zip")))
r = c.get("/api/backup/list")
names = [x.get("filename") for x in ((r.get_json() or {}).get("data") or [])]
chk("列表读到共享目录里的自动备份", "auto_backup_20261226_110000.zip" in names, names)
backup_bp._get_share_dir = _orig_share_dir

# ---------------------------------------------------------------------------
print()
print("=== E. 手动触发接口（立即自动备份） ===")
reset_state()  # 重新从库加载真实配置
storage._load_auto_backup_config()
before = set(auto_files())
r = c.post("/api/storage/auto-backup/trigger", json={})
body = r.get_json() or {}
chk("trigger 返回 200 success", r.status_code == 200 and body.get("success") is True, body)
done = False
for _ in range(80):
    if storage._auto_backup_state.get("running") is False and len(set(auto_files()) - before) >= 1:
        done = True
        break
    import time as _time
    _time.sleep(0.1)
chk("触发后后台线程完成并落盘", done, {"files": auto_files(), "running": storage._auto_backup_state.get("running")})
storage._auto_backup_state["running"] = True
r = c.post("/api/storage/auto-backup/trigger", json={})
chk("已有任务运行时 trigger 返回 409", r.status_code == 409, r.status_code)
storage._auto_backup_state["running"] = False

# ---------------------------------------------------------------------------
print()
print("=== F. 轮转：只清自动备份、保留 keep_count 份、手动不受影响 ===")
for f in auto_files():
    os.remove(os.path.join(TMP, "backups", f))
manual_name = "backup_20260101_000000.zip"
with open(os.path.join(TMP, "backups", manual_name), "w", encoding="utf-8") as f:
    f.write("manual-dummy")
c.post("/api/storage/auto-backup/config", json={"enabled": True, "interval_hours": 24, "keep_count": 2})
t_a = datetime.datetime(2026, 12, 27, 8, 0, 0)
for d in (t_a, t_a + datetime.timedelta(hours=1), t_a + datetime.timedelta(hours=2)):
    box = run_in_thread(storage._run_auto_backup, d)
    assert box.get("ret") is True, box
files = auto_files()
chk("只保留最近 2 份自动备份", len(files) == 2, files)
chk("最旧的自动备份被清掉", "auto_backup_20261227_080000.zip" not in files, files)
chk("最新的保留", "auto_backup_20261227_100000.zip" in files, files)
chk("手动备份不受自动清理影响", os.path.isfile(os.path.join(TMP, "backups", manual_name)))
# 手动备份（.zip）也要按 keep_count 在自己这一类里轮转（iter_backup_files only_auto=False 曾漏掉 zip）
bdir = os.path.join(TMP, "backups")
for i in range(1, 4):
    with open(os.path.join(bdir, f"backup_20260101_00000{i}.zip"), "w", encoding="utf-8") as f:
        f.write("manual-dummy")
backup_bp._cleanup_old_backups(bdir, 2, only_auto=False)
manual_left = sorted(f for f in os.listdir(bdir) if f.startswith("backup_") and f.endswith(".zip"))
chk("手动 zip 备份也只保留最近 2 份", len(manual_left) == 2, manual_left)
chk("手动清理不动自动备份", len(auto_files()) == 2, auto_files())
for f in manual_left:
    os.remove(os.path.join(bdir, f))

# ---------------------------------------------------------------------------
print()
print("=== G. 失败路径：报错落库 + 不留半截 + 退避重试 ===")
orig_write = backup_bp.write_backup_archive


def _boom(*a, **k):
    raise RuntimeError("disk full (simulated)")


backup_bp.write_backup_archive = _boom
before = auto_files()
now_fail = t_a + datetime.timedelta(hours=26)  # 恰好到「上次成功 + 24h」的到期时刻
box = run_in_thread(storage._run_auto_backup, now_fail)
chk("写入失败时返回 False（不抛线程外）", box.get("ret") is False, box)
cfg = storage._auto_backup_state
chk("last_status=error", cfg.get("last_status") == "error", cfg.get("last_status"))
chk("last_message 带真实原因", "disk full" in (cfg.get("last_message") or "") and "自动备份失败" in (cfg.get("last_message") or ""),
    cfg.get("last_message"))
chk("失败不留半截 / 不留 .tmp", auto_files() == before and not any(f.endswith(".tmp") for f in os.listdir(os.path.join(TMP, "backups"))),
    os.listdir(os.path.join(TMP, "backups")))
rows = db_rows()
chk("失败状态落库", rows.get("autobackup_last_status") == "error" and "disk full" in (rows.get("autobackup_last_message") or ""), rows)
chk("失败后 1 分钟退避不重试", storage._auto_backup_due(now_fail + datetime.timedelta(minutes=1)) is False)
chk("失败后 11 分钟允许重试", storage._auto_backup_due(now_fail + datetime.timedelta(minutes=11)) is True)
chk("失败后 next_run 给出退避重试时间", cfg.get("next_run") == (now_fail + datetime.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"),
    cfg.get("next_run"))
backup_bp.write_backup_archive = orig_write

# ---------------------------------------------------------------------------
print()
print("=== H. 重启持久化：内存清空后恢复状态 / 磁盘兜底 ===")
reset_state()
storage._load_auto_backup_config()
cfg = storage._auto_backup_state
chk("重启后配置仍在（enabled/interval/keep）", cfg.get("enabled") is True and cfg.get("interval_hours") == 24 and cfg.get("keep_count") == 2, cfg)
chk("重启后仍能看到上次成功时间", cfg.get("last_run") == "2026-12-27 10:00:00" and cfg.get("last_run_dt") is not None, cfg.get("last_run"))
chk("重启后仍能看到失败状态与原因", cfg.get("last_status") == "error" and "disk full" in (cfg.get("last_message") or ""), cfg.get("last_status"))
r = c.get("/api/storage/auto-backup/config")
got = r.get_json() or {}
chk("接口重启后仍返回 last_message", "disk full" in (got.get("last_message") or ""), got.get("last_message"))

conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
conn.execute("DELETE FROM app_settings WHERE key='autobackup_last_run'")
conn.commit()
conn.close()
reset_state(enabled=True, interval_hours=24, keep_count=2)
storage._load_auto_backup_config()
chk("缺 last_run 设置时用磁盘最新自动备份兜底", bool(storage._auto_backup_state.get("last_run"))
    and storage._auto_backup_state.get("last_run_dt") is not None, storage._auto_backup_state.get("last_run"))

# 恢复成功，再跑一次应能自动恢复
box = run_in_thread(storage._run_auto_backup, datetime.datetime(2026, 12, 28, 9, 0, 0))
chk("失败修复后可再次成功", box.get("ret") is True, box)
chk("成功后状态回到 success", storage._auto_backup_state.get("last_status") == "success")

# ---------------------------------------------------------------------------
print()
print("=== I. 前端静态判据 ===")
js = read(os.path.join(FRONTEND, "js", "app.js"))
chk("loadAutoBackupConfig 展示失败原因", "最近一次失败" in js and "data.last_message" in js)
chk("loadAutoBackupConfig 失败用 status-error 样式", "status-error" in js)
chk("triggerAutoBackup 触发后自动刷新状态/列表", "setTimeout(refresh, 1500)" in js and "loadStorageOverview(false)" in js)
html = read(os.path.join(FRONTEND, "index.html"))
chk("说明文案写明自动备份存共享目录备份文件夹", "自动备份存到共享目录 backups 文件夹" in html)
css = read(os.path.join(FRONTEND, "css", "main.css"))
chk("main.css 有 .auto-backup-status.status-error", ".auto-backup-status.status-error" in css)

# ---------------------------------------------------------------------------
print()
print("=== J. 负向对照：不经 app_context 直接执行必失败（证明修复点有效） ===")
saved_app = storage._auto_backup_app
storage._auto_backup_app = None
reset_state(enabled=True, interval_hours=24, keep_count=10, last_status=None)
neg = storage._do_auto_backup(datetime.datetime(2026, 12, 29, 9, 0, 0))
chk("无 app_context 直接调 _do_auto_backup 失败（原 bug 复现）", neg is False
    and "application context" in (storage._auto_backup_state.get("last_message") or ""),
    storage._auto_backup_state.get("last_message"))
storage._auto_backup_app = saved_app
reset_state(enabled=True, interval_hours=24, keep_count=10, last_status=None)
pos = run_in_thread(storage._run_auto_backup, datetime.datetime(2026, 12, 29, 9, 0, 0))
chk("同一函数经 _run_auto_backup 补上下文后成功", pos.get("ret") is True, pos)

# 收尾：清理
shutil.rmtree(TMP, ignore_errors=True)
print()
print("=" * 60)
print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
if FAILED:
    print("失败项：")
    for x in FAILED:
        print("  -", x)
    sys.exit(1)
print("=" * 60)