#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
入站 Webhook：给床头无线按钮 / 手机自动化脚本一条「一句话记一笔」的通道。

为什么要有：Home Assistant 集成能覆盖绝大多数场景，但**不经过 HA 的设备**——
贴在床头柜上的实体无线按钮、手机上的自动化 App（Tasker / iOS 快捷指令）、
以及只用 curl 的脚本——不在 HA 里，也没法为了按一下按钮去装一整套 HA。
Baby Buddy 这类应用都有这个入口。

与 HA 集成的关系（容易搞混，这里写死）：
  - HA 集成走**集成 Token**（bcb_ 前缀），在 ha-integration/ 里，**双向**，
    随源码分发但**不进 fpk**，HA 侧要自己装组件；
  - 本Webhook 走 **Webhook Token**（bcw_ 前缀），单向只写，**不依赖 HA**。
  -两者完全独立，Token 也各自独立吊销。
  - ⚠ **仅局域网可用**：音箱类云端助手（如小爱同学）**访问不到局域网地址**，
    且小爱开放平台的自定义技能要求配**公网可达的HTTPS 服务**，
    所以本通道对那类设备不可用 —— 不要在文档里声称支持「语音助手」。

安全设计（这是**对外开放**的网络入口，比集成 Token 敏感得多）：
  1. 独立 Token（bcw_ 前缀，PBKDF2 只存哈希），与集成 Token 分开存 ——
     吊销其中一个不影响另一个。
  2. 只允许「新增记录」，不提供删除 / 修改 / 改设置的任何入口。
  3. 事件类型与字段都是白名单常量，不接受调用方传列名，杜绝 SQL 注入面。
  4. 限流：单 IP 每分钟 N 次（内存计数，多 worker 下是每 worker 独立，
     属于「防误触和简单暴力」级别，不是防 DDoS）。
     这个量级是按**物理按钮**设计的（一天按几十次），不是按 HA 的轮询刷新。
  5. 每次调用都落审计表（成功/失败都记），出问题能查是谁在调。
     审计可在设置页「快捷记录 Webhook → 调用记录」查看与清理。
  6. 校验失败统一返回 401，不透露「token 存在但不对」这类信息。
"""
from __future__ import annotations

import datetime
import time

from flask import Blueprint, g, jsonify, request

from api_token import verify_webhook_token
from logger import get_logger
from utils import get_db, normalize_author
from validators import validate_date, validate_datetime

bp = Blueprint("webhook", __name__, url_prefix="/api/webhook")

# ---- 限流：每 IP 每分钟最多 30 次 ----
_RATE_LIMIT = 30
_RATE_WINDOW = 60
# 字典里 key 超过这个数就做一次过期清扫（防内存单调增长）
_RATE_SWEEP_THRESHOLD = 2000
_hits: dict[str, list[float]] = {}

# ---- 事件白名单：key -> (表名, {外部字段: 内部列}, 必填字段) ----
# 刻意写死映射而不是拼 SQL 字符串：调用方永远碰不到列名。
_EVENTS: dict[str, dict] = {
    "feeding": {
        "table": "feeding_records",
        "time_col": "start_time",
        "fields": {
            "feeding_type": "feeding_type",
            "amount": "amount",
            "start_time": "start_time",
            "note": "note",
        },
        "required": ("feeding_type",),
        "defaults": {"feeding_type": "breast", "note": "来自 webhook"},
    },
    "diaper": {
        "table": "diaper_records",
        "time_col": "change_time",
        "fields": {
            "diaper_type": "diaper_type",
            "change_time": "change_time",
            "note": "note",
        },
        "required": ("diaper_type",),
        "defaults": {"diaper_type": "wet", "note": "来自 webhook"},
    },
    "sleep": {
        "table": "sleep_records",
        "time_col": "start_time",
        "fields": {
            "start_time": "start_time",
            "end_time": "end_time",
            "duration_minutes": "duration_minutes",
            "note": "note",
        },
        "required": ("start_time",),
        "defaults": {"note": "来自 webhook"},
    },
    "temperature": {
        "table": "temperature_records",
        "time_col": "measure_time",
        "fields": {
            "temperature": "temperature",
            "measure_time": "measure_time",
            "measure_method": "measure_method",
            "note": "note",
        },
        "required": ("temperature",),
        "defaults": {"measure_method": "armpit", "note": "来自 webhook"},
    },
    # 量身高体重（智能体重秤 / 手动自动化）：至少要有一个测量值（下面单独拦）
    "growth": {
        "table": "growth_records",
        "time_col": "record_date",
        "fields": {
            "record_date": "record_date",
            "height": "height",
            "weight": "weight",
            "head_circumference": "head_circumference",
            "note": "note",
        },
        "required": (),
        "defaults": {"note": "来自 webhook"},
    },
    # 用药：喂了什么药、多少，床头按钮 / 语音自动化最常见的健康类事件。
    # ⚠ medication_records 表没有 author 列（历史表结构，HTTP 手填路径同样不写），
    #   用 has_author=False 关掉通用路径的 author 注入，否则 INSERT 直接 500。
    "medication": {
        "table": "medication_records",
        "time_col": "measure_time",
        "has_author": False,
        "fields": {
            "medication_name": "medication_name",
            "dosage": "dosage",
            "dosage_unit": "dosage_unit",
            "measure_time": "measure_time",
            "note": "note",
        },
        "required": ("medication_name",),
        "defaults": {"dosage_unit": "mg", "note": "来自 webhook"},
    },
    # 照护 / 早教：洗澡、喝水、补剂、早教打卡（16 项早教也在这个白名单里）
    "care": {
        "table": "care_events",
        "time_col": "start_time",
        "fields": {
            "event_type": "event_type",
            "start_time": "start_time",
            "duration_minutes": "duration_minutes",
            "amount": "amount",
            "unit": "unit",
            "substance": "substance",
            "note": "note",
        },
        "required": ("event_type",),
        "defaults": {"note": "来自 webhook"},
    },
}

# 数值字段：范围钳制，避免写入离谱的值（体温 999 度不是记录，是脏数据）
_NUMERIC_LIMITS = {
    "amount": (0, 5000),
    "duration_minutes": (0, 24 * 60),
    "temperature": (30, 45),
    "height": (20, 200),
    "weight": (0.5, 50),
    "head_circumference": (20, 60),
}


def _client_ip() -> str:
    """取调用方 IP。

    ⚠ 原实现无条件信任 `X-Forwarded-For`。这个头是**任何调用方都能自己填**的，
    于是攻击者每次换一个伪造的 XFF 就能绕过按 IP 限流，还能让审计表记下
    完全虚假的来源。X-Trim-* 系列头之所以能信，是因为网关鉴权时校验过
    gateway_trusted；这里同样：只有在受信任网关后面才读 XFF，否则用
    直连地址。宁可把同一网关后的多个客户端算成一个 IP（限流偏严，
    那是安全侧的偏差），也不能让人靠一个头就随便换身份。
    """
    if getattr(g, "gateway_trusted", False):
        fwd = request.headers.get("X-Forwarded-For", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _rate_limited(ip: str) -> bool:
    """按 IP 限流。返回 True 表示已超限。

    同时顺手清掉过期的 IP 记录：字典只增不减的话，配合伪造 XFF 每个新 IP
    都会留下一个常驻 key（key 本身 + list 对象），长期运行必然吃掉内存。
    """
    now = time.time()
    # 定期淘汰：超过窗口的 key 直接删，别只清它自己的时间戳
    if len(_hits) > _RATE_SWEEP_THRESHOLD:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > _RATE_WINDOW]:
            _hits.pop(k, None)
    hits = [t for t in _hits.get(ip, []) if now - t < _RATE_WINDOW]
    if len(hits) >= _RATE_LIMIT:
        _hits[ip] = hits
        return True
    hits.append(now)
    _hits[ip] = hits
    return False


def _log_attempt(event: str, baby_id, ok: bool, reason: str, ip: str) -> None:
    """审计：成功失败都记。表不存在时不能反过来影响主流程，所以整段吞掉。"""
    try:
        db = get_db()
        db.execute(
            "INSERT INTO webhook_logs (created_at, event, baby_id, ok, reason, remote_addr)"
            " VALUES (?,?,?,?,?,?)",
            (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
             event, baby_id, 1 if ok else 0, reason[:200], ip),
        )
        db.commit()
    except Exception:  # noqa: BLE001
        pass


def _extract_token() -> str | None:
    auth = request.headers.get("Authorization", "") or ""
    parts = auth.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
        return parts[1].strip()
    # 智能按钮类设备往往没法自定义请求头，给一个专用头
    return (request.headers.get("X-BabyCare-Token", "") or "").strip() or None


@bp.route("/log", methods=["POST"])
def webhook_log():
    """记录一笔。请求体：{event, baby_id, ...事件字段}"""
    logger = get_logger(__name__)
    ip = _client_ip()

    # ⚠ 限流必须在 token 校验**之前**。
    # 原顺序是「先记审计再校验 token，校验过了才限流」—— 那样未授权流量
    # 根本不经过限流，每个请求都能往 webhook_logs 插一行；而该表不在
    # EXPORT_TABLES / 清理范围内，攻击者可以把它撑到磁盘爆。
    # 现在超限直接 429 且**不写审计**，否则限流等于白设。
    if _rate_limited(ip):
        return jsonify({"success": False, "message": "请求过于频繁"}), 429

    if not verify_webhook_token(_extract_token()):
        _log_attempt("", None, False, "token 无效", ip)
        # 不区分「token 不存在」和「token 不对」，不给探测者反馈
        return jsonify({"success": False, "message": "Unauthorized"}), 401

    raw = request.get_json(silent=True)
    # 非对象 body（数组/字符串/数字）以前 truthy 直接当 dict 用 .get → 500。
    data = raw if isinstance(raw, dict) else {}
    event = str(data.get("event") or "").strip().lower()
    spec = _EVENTS.get(event)
    if not spec:
        _log_attempt(event[:30], None, False, "未知事件类型", ip)
        return jsonify({"success": False,
                        "message": "event 只能是 " + " / ".join(_EVENTS)}), 400

    try:
        baby_id = int(data.get("baby_id"))
    except (TypeError, ValueError):
        _log_attempt(event, None, False, "baby_id 非法", ip)
        return jsonify({"success": False, "message": "缺少合法的 baby_id"}), 400

    db = get_db()
    baby = db.execute("SELECT id FROM babies WHERE id = ?", (baby_id,)).fetchone()
    if not baby:
        _log_attempt(event, baby_id, False, "宝宝不存在", ip)
        return jsonify({"success": False, "message": "宝宝不存在"}), 404

    for key in spec["required"]:
        if data.get(key) in (None, ""):
            _log_attempt(event, baby_id, False, f"缺少必填 {key}", ip)
            return jsonify({"success": False, "message": f"缺少必填字段 {key}"}), 400

    # --- 体温：先归一部分，写库前按部位阈值算 is_fever（见插入前的 fever_thresholds 段） ---
    # 部位阈值只在 blueprints.health.FEVER_THRESHOLDS 存一份，这里延迟导入复用，
    # 不复制常量（复制一份就是下一处「两边慢慢改歪」的起点）。顶层导入会在
    # server 注册 Blueprint 阶段形成循环依赖，所以放在函数里。
    fever_thresholds = None
    if spec["table"] == "temperature_records":
        from blueprints.health import FEVER_THRESHOLDS as fever_thresholds
        method = str(data.get("measure_method") or "").strip()
        if method not in fever_thresholds:
            # 认不出的部位（如额温）不猜新阈值，退回该事件的默认口径；
            # 留着它只会让阈值查不到、is_fever 只能写 0 —— 等于又把发烧吞掉。
            method = spec["defaults"].get("measure_method") or "ear"
        data = dict(data)
        data["measure_method"] = method

    cols = {"baby_id": baby_id}
    vals: list = [baby_id]
    # 个别历史表（medication_records）没有 author 列；通用路径默认带记录者，
    # spec 可用 has_author=False 关掉
    if spec.get("has_author", True):
        cols["author"] = normalize_author({"author": data.get("author")})
        vals.append(cols["author"])
    unknown = []
    for ext, col in spec["fields"].items():
        raw = data.get(ext, spec["defaults"].get(ext))
        if raw in (None, ""):
            raw = spec["defaults"].get(ext)
        if raw is None:
            continue
        if col in _NUMERIC_LIMITS:
            try:
                num = float(raw)
            except (TypeError, ValueError):
                _log_attempt(event, baby_id, False, f"{ext} 不是数字", ip)
                return jsonify({"success": False,
                                "message": f"{ext} 必须是数字"}), 400
            lo, hi = _NUMERIC_LIMITS[col]
            num = max(lo, min(hi, num))       # 钳制，超范围不报错但也不放行脏值
            raw = int(num) if col == "duration_minutes" else round(num, 1)
        elif "time" in col or col.endswith("_date"):
            # 时间列统一补秒；只有日期时走 validate_date。
            # 注意 validate_* 返回 (ok, 值, 错误) 三元组，不是裸值。
            ok, norm, _ = validate_datetime(raw)
            if not ok:
                ok2, norm2, _ = validate_date(raw)
                norm = norm2 if ok2 else str(raw)[:32]
            raw = norm
        else:
            if isinstance(raw, (list, dict, tuple, set)):
                _log_attempt(event, baby_id, False, f"{ext} 格式不合法", ip)
                return jsonify({"success": False,
                                "message": f"{ext} 格式不正确"}), 400
            raw = str(raw)[:200]              # 文本一律截断，别让调用方塞长文本
        if ext not in data:
            unknown.append(ext)                # 只是记录，不影响（默认值路径）
        cols[col] = raw
        vals.append(raw)

    # 时间列必填且没有库级默认值（feeding.start_time / diaper.change_time）。
    # webhook 的典型用法就是床头按一下记一笔，没带时间就记当下；
    # 直接丢给数据库会因 NOT NULL 报 500，那种报错对调用方毫无意义。
    if spec["time_col"] not in cols:
        cols[spec["time_col"]] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        vals.append(cols[spec["time_col"]])

    # 体温的「是否发烧」标记：手工表单（health.add_temperature）和 AI 录入
    # （ai_tools）都在写库前按部位阈值算，只有 webhook 这条路直接透传 ——
    # 39.5℃ 记进来 is_fever 仍是库默认 0：时间轴标「正常」、周报「发烧 0 次」、
    # 健康档案答「无发热」。数值这时已经钳制过，这里只补标记。
    if fever_thresholds is not None:
        _is_fever = 1 if float(cols["temperature"]) >= fever_thresholds[cols["measure_method"]] else 0
        cols["is_fever"] = _is_fever
        vals.append(_is_fever)

    # 成长记录：至少要有一个测量值（量了什么记什么，全空没有意义）；
    # 没带日期按今天记。类型校验放在通用必填检查之后，错误文案说清缺什么。
    if spec["table"] == "growth_records":
        if not any(data.get(k) not in (None, "") for k in ("height", "weight", "head_circumference")):
            _log_attempt(event, baby_id, False, "缺少测量值", ip)
            return jsonify({"success": False,
                            "message": "height / weight / head_circumference 至少填一个"}), 400
        if "record_date" not in cols:
            cols["record_date"] = datetime.datetime.now().strftime("%Y-%m-%d")
            vals.append(cols["record_date"])
        # 身高体重都有时顺手算 BMI（与 HTTP 手填路径同口径：两位小数舍弃、保留 1 位）
        if cols.get("height") and cols.get("weight"):
            try:
                cols["bmi"] = round(float(cols["weight"]) / (float(cols["height"]) / 100.0) ** 2, 1)
                vals.append(cols["bmi"])
            except (TypeError, ValueError, ZeroDivisionError):
                pass

    # 照护事件：类型必须在白名单里（洗澡 / 按摩 / 喝水 / 补剂 / 早教 16 项…）。
    # 认不出的类型直接拒绝而不是放行 —— 放行了出站事件与报表筛选里全是野类型。
    if spec["table"] == "care_events":
        from validators import VALID_CARE_EVENT_TYPES
        et = str(cols.get("event_type") or "").strip()
        if et not in VALID_CARE_EVENT_TYPES:
            _log_attempt(event, baby_id, False, f"未知照护类型 {et[:30]}", ip)
            return jsonify({"success": False,
                            "message": "event_type 必须是 " + " / ".join(sorted(VALID_CARE_EVENT_TYPES))}), 400

    col_names = ", ".join(cols)
    placeholders = ", ".join("?" * len(cols))
    try:
        cur = db.execute(
            f"INSERT INTO {spec['table']} ({col_names}) VALUES ({placeholders})",  # noqa: S608
            tuple(vals))
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.error("[Webhook] 写入 %s 失败：%s", spec['table'], e)
        _log_attempt(event, baby_id, False, "写库失败", ip)
        return jsonify({"success": False, "message": "写入失败"}), 500

    # 入站写成的记录同样是「一笔新记录」，出站事件照发（外部按按钮 → HA 也能收到回执）
    from notifier.event_outbox import emit_record_event
    emit_record_event(spec["table"], cur.lastrowid)

    _log_attempt(event, baby_id, True, f"记录 {cur.lastrowid}", ip)
    return jsonify({"success": True, "data": {"id": cur.lastrowid, "event": event}}), 201


@bp.route("/status", methods=["GET"])
def webhook_status():
    """给集成方探活用：只看是否配置、不泄露任何凭据。"""
    from api_token import has_webhook_token
    return jsonify({"success": True, "data": {
        "configured": has_webhook_token(),
        "events": sorted(_EVENTS),
        "rate_limit_per_minute": _RATE_LIMIT,
    }})
