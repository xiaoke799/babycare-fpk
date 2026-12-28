#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
存储管理 Blueprint。

提供数据存储全方位管理能力：
- 存储总览：数据库、照片、备份、日志各自占用与磁盘余量
- 数据库健康：完整性检查、VACUUM 优化、记录数统计
- 照片孤立文件清理：扫描磁盘上未被 DB 引用的照片/缩略图
- 日志管理：日志文件大小与清理
- 自动备份：基于配置的定时备份与记录
"""

import datetime
import glob
import logging
import os
import platform
import shutil
import sqlite3
import sys
import threading
import time
from flask import Blueprint, request, jsonify, current_app, has_app_context

from constants import DATA_DIR, DB_PATH, APP_VERSION, APP_NAME
from utils import get_db, json_body
from user_context import require_admin

bp = Blueprint("storage", __name__)

# 进程启动时刻（模块导入 ≈ 进程启动）。gunicorn 多 worker 时每个 worker 各算各的，
# 用于「系统诊断 → 应用信息」里显示运行时长，够用。
_PROCESS_START = time.time()

# ---------------------------------------------------------------------------
# 自动备份调度器（进程内后台线程）
# ---------------------------------------------------------------------------
_auto_backup_thread = None
_auto_backup_lock = threading.Lock()
# 启动时捕获的 Flask app 对象：后台线程/手动触发线程没有请求上下文，
# 而 collect/write 备份要走 get_db()（Flask g）与 current_app，必须 push app_context
_auto_backup_app = None
_auto_backup_state = {
    "enabled": False,
    "interval_hours": 24,
    "keep_count": 10,
    "last_run": None,
    "last_attempt": None,
    "last_status": None,   # 'success' | 'error'
    "last_message": "",
    "next_run": None,
    "running": False,
}

# 自动备份配置在 app_settings 里的键名（autobackup_ 前缀，与推送的 notify_ 区分开）
_AUTO_BACKUP_SETTING_KEYS = {
    "enabled": "autobackup_enabled",
    "interval_hours": "autobackup_interval_hours",
    "keep_count": "autobackup_keep_count",
}
# 运行状态同样落库：重启后界面仍能看到上次结果与下次时间，调度也不会因为内存清零而重复/停摆
_AUTO_BACKUP_STATE_SETTING_KEYS = {
    "last_run": "autobackup_last_run",
    "last_attempt": "autobackup_last_attempt",
    "last_status": "autobackup_last_status",
    "last_message": "autobackup_last_message",
    "next_run": "autobackup_next_run",
}
_AUTO_BACKUP_DT_FMT = "%Y-%m-%d %H:%M:%S"
# 失败后的重试退避：别每 60 秒重试一次把日志刷爆（磁盘满时还会持续制造压力）
_AUTO_BACKUP_RETRY_SECONDS = 600


def _parse_auto_backup_dt(raw):
    try:
        return datetime.datetime.strptime(str(raw), _AUTO_BACKUP_DT_FMT)
    except Exception:
        return None


def _load_auto_backup_config():
    """从 app_settings 读回自动备份配置与最近运行状态。

    后台线程里不能用 Flask 的 g.db（无请求上下文），所以这里自建连接。

    为什么必须持久化 + 反复读取：
      ① 早期配置只活在进程内存里，重启就回到默认（enabled=False）——
         自动备份静默停止，而用户以为它还开着；
      ② gunicorn 多 worker 各持一份内存状态，备份循环却只跑在抢到文件锁的那个
         worker 上：用户在前端点开的开关，真正干活的进程可能根本不知道。
         所以循环每轮都重新读一次（每分钟 1 次轻量 SELECT，代价可忽略）。
    """
    keys = tuple(_AUTO_BACKUP_SETTING_KEYS.values()) + tuple(_AUTO_BACKUP_STATE_SETTING_KEYS.values())
    try:
        conn = sqlite3.connect(DB_PATH)
        try:
            rows = dict(conn.execute(
                "SELECT key, value FROM app_settings WHERE key IN (%s)" % ",".join("?" for _ in keys),
                keys,
            ).fetchall())
        finally:
            conn.close()
    except Exception as e:
        try:
            current_app.logger.warning("读取自动备份配置失败: %s", e)
        except Exception:
            pass
        return

    for field, key in _AUTO_BACKUP_SETTING_KEYS.items():
        raw = rows.get(key)
        if raw is None:
            continue
        try:
            value = (str(raw).lower() in ("1", "true", "yes")) if field == "enabled" else int(raw)
        except (TypeError, ValueError):
            continue
        _auto_backup_state[field] = value

    for field, key in _AUTO_BACKUP_STATE_SETTING_KEYS.items():
        raw = rows.get(key)
        if raw is None:
            continue
        val = str(raw)
        if field == "last_message":
            _auto_backup_state[field] = val
            continue
        if val == "":
            _auto_backup_state[field] = None
            _auto_backup_state.pop(field + "_dt", None)
            continue
        if field in ("last_run", "last_attempt"):
            dt = _parse_auto_backup_dt(val)
            if dt is None:
                continue
            _auto_backup_state[field] = val
            _auto_backup_state[field + "_dt"] = dt
        else:
            _auto_backup_state[field] = val

    # 兼容旧版本：运行状态还没落库时，用磁盘上最新的自动备份文件时间兜底，
    # 免得一重启就把 last_run 忘光、刚起进程又立刻重做一份
    if not _auto_backup_state.get("last_run"):
        try:
            from blueprints.backup import _get_backup_dir, iter_backup_files
            files = iter_backup_files(_get_backup_dir(), only_auto=True)
            if files:
                mt = datetime.datetime.fromtimestamp(os.path.getmtime(files[0]))
                _auto_backup_state["last_run"] = mt.strftime(_AUTO_BACKUP_DT_FMT)
                _auto_backup_state["last_run_dt"] = mt
                if not _auto_backup_state.get("last_status"):
                    _auto_backup_state["last_status"] = "success"
                    _auto_backup_state["last_message"] = f"自动备份：{os.path.basename(files[0])}"
        except Exception:
            pass


def _save_auto_backup_config():
    """把自动备份配置写进 app_settings（在请求上下文内调用）"""
    from utils import _set_app_setting
    for field, key in _AUTO_BACKUP_SETTING_KEYS.items():
        value = _auto_backup_state[field]
        if isinstance(value, bool):
            value = "1" if value else "0"
        _set_app_setting(key, value)


def _persist_auto_backup_state():
    """把最近运行状态写进 app_settings（需在应用上下文内调用）"""
    from utils import _set_app_setting
    cfg = _auto_backup_state
    for field, key in _AUTO_BACKUP_STATE_SETTING_KEYS.items():
        val = cfg.get(field)
        _set_app_setting(key, "" if val is None else str(val))


def _auto_backup_interval(cfg=None):
    cfg = _auto_backup_state if cfg is None else cfg
    try:
        return max(1, int(cfg.get("interval_hours") or 24))
    except (TypeError, ValueError):
        return 24


def _compute_auto_backup_next_run(cfg=None):
    """推算下次自动备份时间（未启用返回 None；从未成功过返回「下次检查时」）"""
    cfg = _auto_backup_state if cfg is None else cfg
    if not cfg.get("enabled"):
        return None
    interval = _auto_backup_interval(cfg)
    due = None
    last = cfg.get("last_run_dt")
    if last is not None:
        due = last + datetime.timedelta(hours=interval)
    attempt = cfg.get("last_attempt_dt")
    if cfg.get("last_status") == "error" and attempt is not None:
        retry_at = attempt + datetime.timedelta(seconds=_AUTO_BACKUP_RETRY_SECONDS)
        # 到期那次尝试失败 → 下次 = 退避重试时间；手动触发失败且定时还没到 → 定时不变
        if due is None or attempt >= due:
            due = retry_at
    if due is None:
        return "下次检查时"
    return due.strftime(_AUTO_BACKUP_DT_FMT)


def _auto_backup_due(now, cfg=None):
    """当前是否应当执行一次自动备份（纯函数，便于单测）。

    到期条件：
      - 已启用且没有任务在跑；
      - 从未成功过，或距上次成功已满 interval_hours；
      - 上一次失败后需等退避时间（_AUTO_BACKUP_RETRY_SECONDS）再重试，避免每分钟刷屏。
    """
    cfg = _auto_backup_state if cfg is None else cfg
    if not cfg.get("enabled") or cfg.get("running"):
        return False
    interval = _auto_backup_interval(cfg)
    last = cfg.get("last_run_dt")
    if last is not None and (now - last).total_seconds() < interval * 3600:
        return False
    attempt = cfg.get("last_attempt_dt")
    if (cfg.get("last_status") == "error" and attempt is not None
            and 0 <= (now - attempt).total_seconds() < _AUTO_BACKUP_RETRY_SECONDS):
        return False
    return True


def _format_size(size):
    """人性化文件大小"""
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _format_uptime(seconds: int) -> str:
    """人性化运行时长：3 天 4 小时 / 4 小时 12 分 / 12 分 30 秒"""
    seconds = max(int(seconds), 0)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes} 分"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


def _ensure_dirs():
    """确保关键目录存在并返回路径字典"""
    photos_dir = os.path.join(DATA_DIR, "photos")
    backup_dir = os.path.join(DATA_DIR, "backups")
    log_dir = os.path.join(DATA_DIR, "logs")
    for d in (photos_dir, backup_dir, log_dir):
        os.makedirs(d, exist_ok=True)
    return {"photos": photos_dir, "backups": backup_dir, "logs": log_dir}


_has_fcntl = True
try:
    import fcntl  # Linux/macOS：跨进程排他锁
except ImportError:
    _has_fcntl = False  # Windows 开发环境：通常单 worker，直接放行


def _acquire_backup_lock():
    """跨 worker 抢备份锁：同一时刻只有一个 worker 做备份。返回锁句柄或 None。"""
    if not _has_fcntl:
        # Windows / 无 fcntl：直接放行（开发环境默认单 worker）
        return open(os.path.join(DATA_DIR, ".auto_backup.lock"), "w")
    lock_path = os.path.join(DATA_DIR, ".auto_backup.lock")
    try:
        fh = open(lock_path, "w")
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        return fh
    except OSError:
        # 另一 worker 已持有锁 → 本 worker 不参与备份
        return None


def _auto_backup_loop():
    """后台线程：按配置周期创建自动备份（仅持锁 worker 执行）。"""
    # 当前进程是否负责备份：首次即抢锁，抢不到就退出线程
    lock_fh = _acquire_backup_lock()
    if lock_fh is None:
        return  # 其它 worker 已在跑备份调度
    delay = 15  # 启动后稍等应用初始化完先查一次（升级/重启后不用等满 60 秒），之后每分钟检查
    while True:
        time.sleep(delay)
        delay = 60
        try:
            # 每轮都重新读一次库里的配置：多 worker 下，用户在前端改的开关可能落在
            # 别的进程内存里，只有真正执行备份的这个进程也读得到才算数
            _load_auto_backup_config()
            now = datetime.datetime.now()
            if _auto_backup_due(now):
                _run_auto_backup(now)
        except Exception as e:
            # 调度循环绝不能因单次异常退出（否则自动备份永久静默失效）
            try:
                logging.getLogger("babycare.storage").warning("自动备份调度循环异常: %s", e)
            except Exception:
                pass


def _try_begin_auto_backup():
    """原子占位：running False→True 才允许开跑，避免连点/调度线程撞车"""
    with _auto_backup_lock:
        if _auto_backup_state.get("running"):
            return False
        _auto_backup_state["running"] = True
        return True


def _run_auto_backup(now, app=None, reserved=False):
    """执行一次自动备份（可在无请求上下文的后台线程/手动触发线程里调用）。

    修复（2026-12-25）：此前线程里直接调 _collect_all_data()/write_backup_archive()，
    它们内部用 Flask 的 get_db()（依赖 g）与 current_app，后台线程没有应用上下文，
    每次都以「Working outside of application context」失败 —— 自动备份与「立即备份」
    全部静默失效。现在统一在这里 push app_context 再执行。
    """
    if not reserved and not _try_begin_auto_backup():
        return False
    cfg = _auto_backup_state
    try:
        app_obj = app or _auto_backup_app
        if app_obj is None:
            try:
                if has_app_context():
                    app_obj = current_app._get_current_object()
            except Exception:
                app_obj = None
        if app_obj is not None and not has_app_context():
            with app_obj.app_context():
                return _do_auto_backup(now)
        return _do_auto_backup(now)
    finally:
        with _auto_backup_lock:
            cfg["running"] = False


def _do_auto_backup(now):
    """真正干活的部分（需要已在应用上下文内）。返回是否成功。"""
    cfg = _auto_backup_state
    tmp_path = None
    try:
        from blueprints.backup import (
            _collect_all_data, write_backup_archive, _get_backup_dir, _cleanup_old_backups,
        )
        # 写入与列表/下载/恢复/总览同一目录（fnOS 共享目录 backups，文件管理器可见）；
        # 早期写 DATA_DIR/backups 私有目录，就算成功列表里也看不到 → 用户以为没备份
        backup_dir = _get_backup_dir()
        os.makedirs(backup_dir, exist_ok=True)

        timestamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"auto_backup_{timestamp}.zip"
        filepath = os.path.join(backup_dir, filename)
        seq = 1
        while os.path.exists(filepath):  # 同一秒内连续触发时不互相覆盖
            filename = f"auto_backup_{timestamp}_{seq}.zip"
            filepath = os.path.join(backup_dir, filename)
            seq += 1

        # 收集数据（复用备份蓝图的逻辑，避免 import 循环则内联轻量版）
        all_data = _collect_all_data(baby_id=None)
        all_data["note"] = f"自动备份（间隔 {_auto_backup_interval(cfg)} 小时）"
        all_data["backup_type"] = "auto"

        # 先写同目录临时文件再原子改名：中途失败（磁盘满/进程被杀）不会留下半截 zip
        # 被当成正常备份展示，也不会在清理旧备份时挤掉好备份
        tmp_path = os.path.join(backup_dir, f".{filename}.tmp")
        write_backup_archive(tmp_path, all_data, baby_id=None)
        os.replace(tmp_path, filepath)
        tmp_path = None

        # 清理旧备份：只清自动备份这一类，手动备份不受影响
        keep = max(1, int(cfg.get("keep_count", 10)))
        _cleanup_old_backups(backup_dir, keep, only_auto=True)

        ts = now.strftime(_AUTO_BACKUP_DT_FMT)
        cfg["last_run"] = ts
        cfg["last_run_dt"] = now
        cfg["last_attempt"] = ts
        cfg["last_attempt_dt"] = now
        cfg["last_status"] = "success"
        cfg["last_message"] = f"自动备份成功：{filename}"
        cfg["next_run"] = _compute_auto_backup_next_run(cfg)
        try:
            _persist_auto_backup_state()
        except Exception as e:
            logging.getLogger("babycare.storage").warning("自动备份状态写入失败: %s", e)
        return True
    except Exception as e:
        ts = now.strftime(_AUTO_BACKUP_DT_FMT)
        cfg["last_attempt"] = ts
        cfg["last_attempt_dt"] = now
        cfg["last_status"] = "error"
        cfg["last_message"] = f"自动备份失败: {e}"
        cfg["next_run"] = _compute_auto_backup_next_run(cfg)
        try:
            _persist_auto_backup_state()
        except Exception:
            pass
        try:
            logging.getLogger("babycare.storage").error("自动备份失败: %s", e, exc_info=True)
        except Exception:
            pass
        return False
    finally:
        if tmp_path and os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _start_auto_backup_thread(app=None):
    """确保后台线程在应用启动时运行（由 server.py 调用）"""
    global _auto_backup_thread, _auto_backup_app
    if app is None:
        try:
            if has_app_context():
                app = current_app._get_current_object()
        except Exception:
            app = None
    if app is not None:
        _auto_backup_app = app
    _load_auto_backup_config()   # 先恢复持久化的配置，再起线程
    with _auto_backup_lock:
        if _auto_backup_thread is None or not _auto_backup_thread.is_alive():
            t = threading.Thread(target=_auto_backup_loop, daemon=True, name="auto-backup")
            t.start()
            _auto_backup_thread = t


# ---------------------------------------------------------------------------
# 存储总览
# ---------------------------------------------------------------------------

@bp.route("/api/storage/overview", methods=["GET"])
@require_admin
def storage_overview():
    """存储总览：数据库、照片、备份、日志占用与磁盘余量"""
    dirs = _ensure_dirs()
    overview = {"success": True, "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    # 数据库
    db_size = 0
    db_wal = 0
    try:
        db_path = DB_PATH
        if os.path.isfile(db_path):
            db_size = os.path.getsize(db_path)
        wal_path = db_path + "-wal"
        if os.path.isfile(wal_path):
            db_wal = os.path.getsize(wal_path)
    except OSError:
        pass
    db_records = {}
    try:
        d = get_db()
        for t in ("babies", "feeding_records", "sleep_records", "diaper_records",
                  "growth_records", "photos", "milestones", "diary_entries", "vaccines"):
            try:
                row = d.execute(f"SELECT COUNT(*) FROM {t}").fetchone()
                db_records[t] = row[0] if row else 0
            except Exception:
                db_records[t] = 0
    except Exception:
        pass

    overview["database"] = {
        "size": db_size,
        "size_human": _format_size(db_size + db_wal),
        "wal_size": db_wal,
        "tables": db_records,
    }

    # 照片
    photo_count = 0
    photo_size = 0
    thumb_count = 0
    thumb_size = 0
    try:
        for root, _, files in os.walk(dirs["photos"]):
            for fn in files:
                fp = os.path.join(root, fn)
                try:
                    sz = os.path.getsize(fp)
                except OSError:
                    continue
                if fn.startswith("thumb_"):
                    thumb_count += 1
                    thumb_size += sz
                else:
                    photo_count += 1
                    photo_size += sz
    except OSError:
        pass
    overview["photos"] = {
        "count": photo_count,
        "size": photo_size,
        "size_human": _format_size(photo_size),
        "thumb_count": thumb_count,
        "thumb_size": thumb_size,
        "thumb_size_human": _format_size(thumb_size),
        "total_size": photo_size + thumb_size,
        "total_size_human": _format_size(photo_size + thumb_size),
    }

    # 备份
    # 🔴 统计口径必须与 backup.py 一致：真实备份是 .zip（manual/auto 两套前缀），
    #    且 fnOS 上落在**共享目录**（_get_backup_dir 优先 /var/apps/.../share/backups）。
    #    此前这里 glob 的是 DATA_DIR/backups/*.json —— 既看不到 .zip，目录也可能
    #    根本不是备份真正所在 ⇒ 存储总览恒显示「备份 0 个 / 0B」，
    #    磁盘被备份塞满时用户无从察觉（监控工具本身失效）。
    backup_count = 0
    backup_size = 0
    last_backup = None
    try:
        from blueprints.backup import _get_backup_dir, BACKUP_GLOBS
        backup_dir = _get_backup_dir()
        for pattern in BACKUP_GLOBS:
            for fp in glob.glob(os.path.join(backup_dir, pattern)):
                try:
                    backup_size += os.path.getsize(fp)
                    backup_count += 1
                    mt = os.path.getmtime(fp)
                    if last_backup is None or mt > last_backup:
                        last_backup = mt
                except OSError:
                    pass
    except Exception:
        pass
    overview["backups"] = {
        "count": backup_count,
        "size": backup_size,
        "size_human": _format_size(backup_size),
        "last_backup": datetime.datetime.fromtimestamp(last_backup).strftime("%Y-%m-%d %H:%M:%S")
        if last_backup else None,
    }

    # 日志
    log_count = 0
    log_size = 0
    try:
        for fn in os.listdir(dirs["logs"]):
            fp = os.path.join(dirs["logs"], fn)
            if os.path.isfile(fp):
                try:
                    log_size += os.path.getsize(fp)
                    log_count += 1
                except OSError:
                    pass
    except OSError:
        pass
    overview["logs"] = {
        "count": log_count,
        "size": log_size,
        "size_human": _format_size(log_size),
        "log_dir": dirs["logs"],
    }

    # 磁盘
    try:
        disk = shutil.disk_usage(DATA_DIR)
        overview["disk"] = {
            "total": disk.total,
            "total_human": _format_size(disk.total),
            "used": disk.used,
            "used_human": _format_size(disk.used),
            "free": disk.free,
            "free_human": _format_size(disk.free),
            "percent_used": round(disk.used / disk.total * 100, 1) if disk.total else 0,
        }
    except OSError as e:
        overview["disk"] = {"error": str(e)}

    return jsonify(overview)


# ---------------------------------------------------------------------------
# 应用信息（设置页「系统诊断」）
# ---------------------------------------------------------------------------

@bp.route("/api/storage/app-info", methods=["GET"])
@require_admin
def app_info():
    """应用与运行环境信息：版本、运行时长、解释器/数据库版本、关键路径。

    只读信息，用户遇到问题时要报「版本 + 环境」，这里一次性给全，
    省得再去翻日志或问东问西。
    """
    try:
        started = datetime.datetime.fromtimestamp(_PROCESS_START)
        uptime = max(int(time.time() - _PROCESS_START), 0)
        info = {
            "success": True,
            "app_name": APP_NAME,
            "version": APP_VERSION,
            "started_at": started.strftime("%Y-%m-%d %H:%M:%S"),
            "uptime_seconds": uptime,
            "uptime_human": _format_uptime(uptime),
            "server_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "python_version": sys.version.split()[0],
            "sqlite_version": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "data_dir": DATA_DIR,
            "db_path": DB_PATH,
            "pid": os.getpid(),
        }
        # 进程内存占用：Linux 下从 /proc 读；读不到就不显示（不报错）
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        rss = int(line.split()[1]) * 1024
                        info["memory_rss"] = rss
                        info["memory_rss_human"] = _format_size(rss)
                        break
        except Exception:
            pass
        return jsonify(info)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


# ---------------------------------------------------------------------------
# 数据库健康与优化
# ---------------------------------------------------------------------------

@bp.route("/api/storage/db/health", methods=["GET"])
@require_admin
def db_health():
    """数据库健康检查：完整性 + 页数/空闲页 + 编码"""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
            encoding = conn.execute("PRAGMA encoding").fetchone()[0]
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        return jsonify({
            "success": True,
            "integrity": integrity,             # 'ok' 表示正常
            "integrity_ok": integrity == "ok",
            "page_count": page_count,
            "freelist_count": freelist,
            "encoding": encoding,
            "journal_mode": journal,
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


@bp.route("/api/storage/db/optimize", methods=["POST"])
@require_admin
def db_optimize():
    """执行 VACUUM 回收空闲页，优化数据库大小。可以在空闲时执行。"""
    t0 = time.time()
    try:
        size_before = os.path.getsize(DB_PATH) if os.path.isfile(DB_PATH) else 0
        # VACUUM 不能在事务内执行，需要独立连接
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            conn.execute("VACUUM")
            conn.execute("ANALYZE")
        finally:
            conn.close()
        size_after = os.path.getsize(DB_PATH) if os.path.isfile(DB_PATH) else 0
        return jsonify({
            "success": True,
            "message": "数据库已优化",
            "size_before": size_before,
            "size_before_human": _format_size(size_before),
            "size_after": size_after,
            "size_after_human": _format_size(size_after),
            "saved": size_before - size_after,
            "saved_human": _format_size(max(0, size_before - size_after)),
            "elapsed_seconds": round(time.time() - t0, 2),
        })
    except Exception as e:
        return jsonify({"success": False, "message": f"优化失败: {e}"}), 500


# ---------------------------------------------------------------------------
# 照片孤立文件清理
# ---------------------------------------------------------------------------

@bp.route("/api/storage/photos/orphans", methods=["GET"])
@require_admin
def detect_orphan_photos():
    """扫描磁盘上的照片文件，找出未被 photos 表引用的孤立文件。"""
    dirs = _ensure_dirs()
    photos_dir = dirs["photos"]

    # 收集所有被引用的相对路径
    referenced = set()
    try:
        db = get_db()
        for row in db.execute("SELECT file_path, thumbnail_path FROM photos"):
            ref = dict(row)
            for k in ("file_path", "thumbnail_path"):
                v = ref.get(k)
                if v:
                    referenced.add(v)
                    referenced.add(os.path.basename(v))
    except Exception:
        pass

    orphans = []
    orphan_size = 0
    try:
        for root, _, files in os.walk(photos_dir):
            for fn in files:
                full = os.path.join(root, fn)
                try:
                    sz = os.path.getsize(full)
                except OSError:
                    continue
                rel = os.path.relpath(full, DATA_DIR)
                rel_slash = rel.replace(os.sep, "/")
                base = os.path.basename(full)
                if rel_slash not in referenced and base not in referenced:
                    orphans.append({"path": rel_slash, "size": sz, "size_human": _format_size(sz)})
                    orphan_size += sz
    except OSError:
        pass

    return jsonify({
        "success": True,
        "orphan_count": len(orphans),
        "orphan_size": orphan_size,
        "orphan_size_human": _format_size(orphan_size),
        "orphans": orphans[:200],  # 限制返回数量
    })


@bp.route("/api/storage/photos/cleanup", methods=["POST"])
@require_admin
def cleanup_orphan_photos():
    """清理孤立的照片文件。请求体可传 {"dry_run": true} 仅预览。"""
    raw = request.get_json(silent=True)
    data = raw if isinstance(raw, dict) else {}
    dry_raw = data.get("dry_run", False)
    if isinstance(dry_raw, (list, dict, tuple, set)):
        return jsonify({"success": False, "message": "dry_run 格式不正确"}), 400
    # bool("false") == True：字符串别当成真，'0'/'false'/空都是不干跑
    dry_run = dry_raw in (True, 1, "1", "true", "True")

    dirs = _ensure_dirs()
    photos_dir = dirs["photos"]

    referenced = set()
    try:
        db = get_db()
        for row in db.execute("SELECT file_path, thumbnail_path FROM photos"):
            ref = dict(row)
            for k in ("file_path", "thumbnail_path"):
                v = ref.get(k)
                if v:
                    referenced.add(v)
                    referenced.add(os.path.basename(v))
    except Exception:
        pass

    removed = []
    freed = 0
    errors = []
    try:
        for root, _, files in os.walk(photos_dir):
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, DATA_DIR).replace(os.sep, "/")
                base = os.path.basename(full)
                if rel not in referenced and base not in referenced:
                    try:
                        sz = os.path.getsize(full)
                        if not dry_run:
                            os.remove(full)
                        removed.append(rel)
                        freed += sz
                    except OSError as e:
                        errors.append(f"{rel}: {e}")
    except OSError as e:
        return jsonify({"success": False, "message": str(e)}), 500

    return jsonify({
        "success": True,
        "dry_run": dry_run,
        "removed_count": len(removed),
        "freed_size": freed,
        "freed_size_human": _format_size(freed),
        "removed": removed[:50],
        "errors": errors[:20],
    })


# ---------------------------------------------------------------------------
# 日志管理
# ---------------------------------------------------------------------------

@bp.route("/api/storage/logs/files", methods=["GET"])
@require_admin
def log_files():
    """列出各日志文件及其大小"""
    dirs = _ensure_dirs()
    files = []
    try:
        for fn in sorted(os.listdir(dirs["logs"])):
            fp = os.path.join(dirs["logs"], fn)
            if os.path.isfile(fp):
                try:
                    sz = os.path.getsize(fp)
                    mt = os.path.getmtime(fp)
                except OSError:
                    continue
                files.append({
                    "name": fn,
                    "size": sz,
                    "size_human": _format_size(sz),
                    "modified_at": datetime.datetime.fromtimestamp(mt).strftime("%Y-%m-%d %H:%M:%S"),
                })
    except OSError:
        pass
    total = sum(f["size"] for f in files)
    return jsonify({
        "success": True,
        "files": files,
        "total_size": total,
        "total_size_human": _format_size(total),
    })


@bp.route("/api/storage/logs/cleanup", methods=["POST"])
@require_admin
def cleanup_logs():
    """清理日志文件。可按天数清理旧的 error_tracker，或直接清空文件日志。"""
    raw = request.get_json(silent=True)
    data = raw if isinstance(raw, dict) else {}
    action = data.get("action", "truncate")  # truncate | clear_error_db
    if not isinstance(action, str):
        return jsonify({"success": False, "message": "action 格式不正确"}), 400
    errors = []
    freed = 0

    if action == "clear_error_db":
        try:
            from error_tracker import clear_old_errors
            days = int(data.get("days", 30))
            days = max(1, min(days, 365))
            count = clear_old_errors(days=days)
            return jsonify({"success": True, True: True, "message": f"已清理 {count} 条错误记录（保留 {days} 天）", "count": count})
        except Exception as e:
            return jsonify({"success": False, "message": str(e)}), 500

    # truncate: 清空文件日志（保留文件但归零）
    dirs = _ensure_dirs()
    try:
        for fn in os.listdir(dirs["logs"]):
            if not fn.endswith(".log"):
                continue
            fp = os.path.join(dirs["logs"], fn)
            try:
                sz = os.path.getsize(fp)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(f"# truncated at {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                freed += sz
            except OSError as e:
                errors.append(f"{fn}: {e}")
    except OSError as e:
        return jsonify({"success": False, "message": str(e)}), 500

    return jsonify({
        "success": True,
        "message": f"已清空日志，释放 {_format_size(freed)}",
        "freed_size": freed,
        "freed_size_human": _format_size(freed),
        "errors": errors,
    })


# ---------------------------------------------------------------------------
# 自动备份配置
# ---------------------------------------------------------------------------

@bp.route("/api/storage/auto-backup/config", methods=["GET"])
@require_admin
def get_auto_backup_config():
    """获取自动备份配置"""
    cfg = _auto_backup_state
    next_run = cfg.get("next_run")
    if not cfg["enabled"]:
        next_run = None
    else:
        # 以「上次成功 + 间隔」实时推算（失败后退避同理），改间隔后立刻准确，不受旧 next_run 残留影响
        computed = _compute_auto_backup_next_run(cfg)
        if computed and computed != "下次检查时":
            next_run = computed
        elif not next_run:
            next_run = "下次检查时"
    return jsonify({
        "success": True,
        "enabled": cfg["enabled"],
        "interval_hours": cfg["interval_hours"],
        "keep_count": cfg["keep_count"],
        "last_run": cfg["last_run"],
        "last_attempt": cfg.get("last_attempt"),
        "last_status": cfg["last_status"],
        "last_message": cfg["last_message"],
        "next_run": next_run,
        "running": cfg["running"],
    })


@bp.route("/api/storage/auto-backup/config", methods=["POST"])
@require_admin
def set_auto_backup_config():
    """更新自动备份配置"""
    data = json_body()
    cfg = _auto_backup_state

    # 数值项先解析校验：早期直接 int(data[...])，前端传个非数字就整条请求 500
    new_interval = None
    if "interval_hours" in data:
        try:
            new_interval = int(data["interval_hours"])
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "间隔小时数需要是数字"}), 400

    new_keep = None
    if "keep_count" in data:
        try:
            new_keep = int(data["keep_count"])
        except (TypeError, ValueError):
            return jsonify({"success": False, "message": "保留份数需要是数字"}), 400

    with _auto_backup_lock:
        if "enabled" in data:
            # bool("false") == True ⇒ 前端传字符串/数组会被当成「开启」，
            # 自动备份永远停不下来。同 as_flag 口径，乱值直接拒。
            from validators import as_flag
            ok_en, en, enerr = as_flag(data["enabled"], "enabled")
            if not ok_en:
                return jsonify({"success": False, "message": enerr}), 400
            cfg["enabled"] = bool(en)
        if new_interval is not None:
            cfg["interval_hours"] = max(1, min(new_interval, 720))  # 1 小时 ~ 30 天
        if new_keep is not None:
            cfg["keep_count"] = max(1, min(new_keep, 30))
        # 重新计算下次运行
        cfg["next_run"] = _compute_auto_backup_next_run(cfg)

    # 持久化：只存内存的话重启即回默认值，多 worker 之间也互不可见
    saved = True
    try:
        _save_auto_backup_config()
    except Exception as e:
        saved = False
        current_app.logger.warning("保存自动备份配置失败: %s", e)

    return jsonify({"success": True, "saved": saved, "message": "配置已更新" if saved else
                    "配置已生效，但写入数据库失败（重启后会丢失）", **{
        "enabled": cfg["enabled"], "interval_hours": cfg["interval_hours"],
        "keep_count": cfg["keep_count"], "next_run": cfg["next_run"],
    }})


@bp.route("/api/storage/auto-backup/trigger", methods=["POST"])
@require_admin
def trigger_auto_backup():
    """立即触发一次自动备份"""
    if not _try_begin_auto_backup():
        return jsonify({"success": False, "message": "已有一个备份任务在运行中"}), 409
    app_obj = None
    try:
        app_obj = current_app._get_current_object()
    except Exception:
        app_obj = _auto_backup_app
    # 在后台线程执行，避免阻塞请求；把 app 对象传进去，线程里才能 push 应用上下文
    t = threading.Thread(
        target=_run_auto_backup,
        args=(datetime.datetime.now(), app_obj, True),
        daemon=True,
        name="auto-backup-manual",
    )
    t.start()
    return jsonify({"success": True, "message": "自动备份任务已启动"})
