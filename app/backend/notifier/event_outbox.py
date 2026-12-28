#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799

"""
出站事件 Webhook（发件箱模式）。

为什么要有：此前全系统的集成方向只有「别人来拉」——HA 60 秒轮询、前端定时刷新。
没有任何「应用主动把新记录推出去」的通道，n8n / HA 自动化想在新记录落库的瞬间
做点什么，只能靠轮询碰运气。这里给每笔新记录一条出站推送：用户在设置页自填一个
URL，每笔新写入 POST 一条 JSON 过去（带 HMAC 签名，接收方能验证来源）。

设计上钉死的几条（门禁 verify_outbound_webhook 锁着）：
  1. **记录永远优先于通知**。emit_record_event 里任何异常都被吞掉并打日志，
     绝不影响记录主流程 —— 通知挂了不能让「记一笔奶」失败。
  2. **发件箱模式**。emit 只往 outbound_events 表插一行（同步、本地、必成功），
     真正的网络投递由后台线程异步做。网络抖动、对端挂掉都不阻塞请求。
  3. **行级认领替代文件锁**。gunicorn 两个 worker 各有一个派发线程，
     靠 `UPDATE ... SET status='sending', claim_token=?` 的原子性保证同一行
     只被一个进程投递；认领超过 10 分钟没结果的（进程崩溃）自动被别人接手。
     提醒调度器用文件锁是因为它「每轮只该有一个进程跑」，而这里两进程
     并发抢同一批行是正常路径，数据库行级状态天然适合。
  4. **默认关闭**。启用 = 把宝宝数据发往用户填的第三方地址，开关、地址、
     密钥都在设置页，配置键走 notifications.CONFIG_KEYS 的既有校验链路。
  5. **配置每次投递前从 app_settings 现读**，不缓存不热载 —— 设置页保存后
     立即生效，也没有「改了配置、老线程还拿着旧地址」的同步问题。

事件只覆盖「新增」：修改 / 删除目前没有真实消费方（HA 自动化关心的是
「刚记了一笔」），等有需求再加，避免把 payload 契约一次铺太大。
"""

import hashlib
import hmac
import json
import logging
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional, Tuple

from constants import DB_PATH

logger = logging.getLogger(__name__)

# 业务表 → 事件类型。emit_record_event(table, id) 的 table 必须在这里登记，
# 未登记的表直接忽略（emit 是宽容的：宁可不发，不能报错）。
TABLE_EVENTS: Dict[str, str] = {
    "feeding_records": "feeding",
    "sleep_records": "sleep",
    "diaper_records": "diaper",
    "growth_records": "growth",
    "temperature_records": "temperature",
    "medication_records": "medication",
    "care_events": "care",
    "solid_food_records": "solid_food",
    "pumping_records": "pumping",
    "tummy_time_records": "tummy_time",
}

# 认领超时（秒）：sending 状态超过这个时长视为投递进程已死，允许别人接手
_CLAIM_TIMEOUT = 600
# 每轮最多投递的行数；正常量级（一天几十笔记录）远用不满
_BATCH_LIMIT = 50
# 退避表（秒）：第 1~5 次失败的等待时间，第 6 次起标 failed
_BACKOFF = [60, 600, 3600, 6 * 3600, 24 * 3600]
_MAX_ATTEMPTS = 6

# 配置读取的小缓存：emit 在每次记录写入时都要问一次「开关开了没」，
# 每次 SELECT 一行虽然不贵，但缓存几秒能省掉高频写场景下的重复读。
_cfg_cache: Dict[str, Any] = {"at": 0.0, "data": (False, "", "")}
_CFG_TTL = 3.0


def _connect() -> sqlite3.Connection:
    """独立连接：emit 与派发线程都可能跑在无 Flask 上下文的地方，不走 utils.get_db。"""
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def _load_config(force: bool = False) -> Tuple[bool, str, str]:
    """从 app_settings 现读 (enabled, url, secret)。配置键由 notifications.CONFIG_KEYS
    统一校验落库（notify_ 前缀），这里只消费。"""
    now = time.time()
    if not force and now - _cfg_cache["at"] < _CFG_TTL:
        return _cfg_cache["data"]
    enabled, url, secret = False, "", ""
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key IN"
            " ('notify_event_webhook_enabled', 'notify_event_webhook_url',"
            "  'notify_event_webhook_secret')"
        ).fetchall()
        conn.close()
        data = {r["key"]: r["value"] for r in rows}
        raw_enabled = data.get("notify_event_webhook_enabled", "")
        enabled = str(raw_enabled).lower() in ("1", "true", "yes") if isinstance(raw_enabled, str) else bool(raw_enabled)
        url = str(data.get("notify_event_webhook_url") or "").strip()
        secret = str(data.get("notify_event_webhook_secret") or "").strip()
    except Exception as e:  # noqa: BLE001
        logger.warning("[EventOutbox] 读取配置失败（按未启用处理）: %s", e)
        enabled, url, secret = False, "", ""
    data = (enabled, url, secret)
    _cfg_cache["at"] = now
    _cfg_cache["data"] = data
    return data


def emit_record_event(table: str, row_id: Any) -> None:
    """一笔新记录落库后调用：把该行快照塞进发件箱。**永不抛异常**。

    在对应路由 INSERT + commit 成功之后调用；用独立连接回读该行，
    所以调用方必须先 commit（没 commit 读不到，事件就静默丢了 —— 门禁
    会核对每处 emit 都在 commit 之后）。
    """
    try:
        event = TABLE_EVENTS.get(table)
        if not event or row_id in (None, ""):
            return
        enabled, _, _ = _load_config()
        if not enabled:
            return
        conn = _connect()
        try:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE id = ?", (row_id,)  # noqa: S608 — 表名来自白名单常量
            ).fetchone()
            if row is None:
                return
            record = dict(row)
            now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
            payload = json.dumps({
                "event": event,
                "table": table,
                "record": record,
                "created_at": now_iso,
            }, ensure_ascii=False, default=str)
            conn.execute(
                "INSERT INTO outbound_events (event_type, baby_id, payload, status,"
                " attempts, created_at) VALUES (?,?,?,'pending',0,?)",
                (event, record.get("baby_id"), payload, now_iso),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        # 第 1 条铁律：通知问题绝不影响记录主流程
        logger.warning("[EventOutbox] 事件入箱失败（table=%s id=%s）: %s", table, row_id, e)


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _deliver(url: str, secret: str, body: bytes, event_type: str,
             timeout: int = 5) -> Tuple[bool, str]:
    """POST 一条事件。返回 (ok, 错误信息)。错误信息已脱敏（不含 body 内容）。"""
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["X-BabyCare-Signature"] = _sign(secret, body)
    headers["X-BabyCare-Event"] = event_type
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if 200 <= resp.status < 300:
                return True, ""
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        # 可能含内网地址 / DNS 细节的异常文本，别原样进库
        return False, type(e).__name__


def claim_batch(conn: sqlite3.Connection, now: float) -> list:
    """原子认领一批待投递事件。

    pending 行 + 认领超时的 sending 行（进程崩溃留下的悬挂）都可被认领；
    UPDATE 带子查询在 SQLite 写锁下天然串行，两个 worker 并发调用时
    后到者看到的已是前者的 status='sending'，不会重复认领同一行。
    next_retry_at 未到期的行不认领 —— 没有这一条，退避表就是摆设
    （30s 一轮的派发线程会把刚失败的行每轮都重投一遍）。
    """
    token = uuid.uuid4().hex
    conn.execute(
        "UPDATE outbound_events SET status='sending', claim_token=?, claimed_at=?, attempts=attempts"
        " WHERE id IN (SELECT id FROM outbound_events"
        "  WHERE (status='pending' AND next_retry_at <= ?)"
        "     OR (status='sending' AND (claimed_at IS NULL OR claimed_at < ?))"
        "  ORDER BY id LIMIT ?)",
        (token, now, now, now - _CLAIM_TIMEOUT, _BATCH_LIMIT),
    )
    conn.commit()
    rows = conn.execute(
        "SELECT * FROM outbound_events WHERE status='sending' AND claim_token=? ORDER BY id",
        (token,),
    ).fetchall()
    return rows


def dispatch_once(timeout: int = 5) -> Dict[str, int]:
    """投递一轮。返回 {sent, failed, skipped}，供测试与 /webhook/events 旁证。"""
    enabled, url, secret = _load_config()
    if not enabled or not url:
        return {"sent": 0, "failed": 0, "skipped": 0}

    conn = _connect()
    sent = failed = 0
    try:
        rows = claim_batch(conn, time.time())
        for row in rows:
            body = (row["payload"] or "").encode("utf-8")
            ok, err = _deliver(url, secret, body, row["event_type"], timeout=timeout)
            now_iso = time.strftime("%Y-%m-%d %H:%M:%S")
            attempts = (row["attempts"] or 0) + 1
            if ok:
                conn.execute(
                    "UPDATE outbound_events SET status='sent', sent_at=?, last_error='',"
                    " claim_token=NULL, claimed_at=NULL WHERE id=?",
                    (now_iso, row["id"]),
                )
                sent += 1
            elif attempts >= _MAX_ATTEMPTS:
                conn.execute(
                    "UPDATE outbound_events SET status='failed', attempts=?, last_error=?,"
                    " next_retry_at=0, claim_token=NULL, claimed_at=NULL WHERE id=?",
                    (attempts, err[:200], row["id"]),
                )
                failed += 1
                logger.warning("[EventOutbox] 事件 %s 投递 %d 次仍失败: %s",
                               row["id"], attempts, err)
            else:
                delay = _BACKOFF[min(attempts - 1, len(_BACKOFF) - 1)]
                conn.execute(
                    "UPDATE outbound_events SET status='pending', attempts=?, last_error=?,"
                    " next_retry_at=?, claim_token=NULL, claimed_at=NULL WHERE id=?",
                    (attempts, err[:200], time.time() + delay, row["id"]),
                )
        conn.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("[EventOutbox] 派发轮异常: %s", e)
    finally:
        conn.close()
    return {"sent": sent, "failed": failed, "skipped": 0}


def retry_failed() -> int:
    """把 failed 的行重置回 pending（设置页「重试失败事件」用）。返回重置条数。"""
    try:
        conn = _connect()
        cur = conn.execute(
            "UPDATE outbound_events SET status='pending', attempts=0, next_retry_at=0,"
            " last_error='' WHERE status='failed'"
        )
        conn.commit()
        conn.close()
        return cur.rowcount or 0
    except Exception as e:  # noqa: BLE001
        logger.warning("[EventOutbox] 重置失败事件出错: %s", e)
        return 0


def recent_events(limit: int = 50) -> list:
    """最近的出站事件（设置页「最近投递」用）。字段裁剪过，payload 不回传全文。"""
    try:
        conn = _connect()
        rows = conn.execute(
            "SELECT id, event_type, baby_id, status, attempts, last_error,"
            " created_at, sent_at FROM outbound_events ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:  # noqa: BLE001
        logger.warning("[EventOutbox] 读取事件列表失败: %s", e)
        return []


_dispatcher_thread: Optional[threading.Thread] = None


def start_event_dispatcher(interval: float = 30.0) -> None:
    """启动后台派发线程（幂等；daemon，进程退出不拦）。"""
    global _dispatcher_thread
    if _dispatcher_thread is not None and _dispatcher_thread.is_alive():
        return

    def _loop():
        while True:
            try:
                dispatch_once()
            except Exception as e:  # noqa: BLE001
                logger.warning("[EventOutbox] 派发线程异常: %s", e)
            time.sleep(interval)

    t = threading.Thread(target=_loop, daemon=True, name="event-outbox")
    t.start()
    _dispatcher_thread = t
    logger.info("[EventOutbox] 出站事件派发线程已启动（间隔 %.0fs）", interval)
