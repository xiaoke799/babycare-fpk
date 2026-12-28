#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799

"""
周报 / 月报定时推送。

为什么要有：周期报告（blueprints.analytics.build_periodic_report）一直在，
但只有「拉」一种模式 —— 家人得自己打开 NAS 上的应用才看得到。带娃的家庭里
真正想看这份报告的往往是没装 fnOS 的爷爷奶奶，于是报告算得再准也没人看。
这里把它接到已有的推送渠道上（企业微信 / 钉钉 / 飞书 / Bark / PushPlus），
到点自动送出去。

设计上钉死的几条（都有门禁 verify_report_push 锁着）：
  1. **不另写一份算法**。报告数据只从 build_periodic_report 取，路由与推送共用
     同一个函数；两份算法迟早算出两个不同的「本周奶量」。
  2. **按周期键去重，不按时间间隔**。键 = 周期类型 + 周期起始日（如 week:2026-12-21），
     落在 app_settings 里：重启、多 worker、发送失败重试，同一周期都只推一次。
  3. **发送成功才记账**。勿扰跳过 / 渠道全失败都不写键，下一轮调度重试；
     这与 reminder_scheduler._remind 的语义一致（早期版本先记账后发送，
     网络一抖这条提醒就永久丢了）。
  4. **只推数字，不推结论**。正文只有计数、时长与环比，不带 AI 洞察文案、
     不做任何医学判读 —— 推送会发往第三方服务，内容越少越安全。
  5. **首次开启不补发**。刚打开开关时「上一个完整周期」已经到期，如果不处理，
     点保存的 60 秒内家人群就会收到一份「上周周报」。所以每次从关到开，
     都把当前已到期的周期先记为已推，从下一个周期结束才开始真正推。
"""

import json
import logging
from datetime import datetime, time as dtime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 已推周期键落在 app_settings 里的键名。notify_ 前缀会让它被
# utils.scrub_secrets_from_settings_rows 从备份 / 导出里剥掉 —— 这是运行态，
# 换机器恢复后从空开始、下一个周期结束再推，正合适。
FIRE_SETTING_KEY = "notify_report_push_fired"

# 只保留最近 N 个周期键，避免长期运行无限增长
_KEEP_FIRED = 12

PERIOD_LABEL = {"week": "周报", "month": "月报"}
PERIOD_PREV = {"week": "上周", "month": "上月"}


def period_key(period: str, start) -> str:
    """周期去重键：类型 + 周期起始日，如 week:2026-12-21"""
    return f"{period}:{start.isoformat()}"


def due_report_periods(now: datetime, period_setting: Any, hour: Any) -> List[Tuple[str, Any]]:
    """当前时刻「应该推、且已完整结束」的周期 → [(period, 周期起始日), ...]。纯函数。

    规则：
      - 周报：周一为一周之始，所以**周一**当天到 hour 点后，上一周就完整了
      - 月报：每月 **1 号**到 hour 点后，上一个自然月完整了
      - 锚点日（周一 / 1 号）当天要等到 hour 点；其它日子说明锚点那天没推成
        （关机 / 关闭过 / 发送失败），属于补发，任何时刻都可推 —— 去重交给周期键。
    没到点返回 []。period_setting 只认 week / month / both。
    """
    setting = str(period_setting or "week").strip().lower()
    if setting not in ("week", "month", "both"):
        return []
    try:
        hour_i = int(float(hour))
    except (TypeError, ValueError):
        hour_i = 8
    hour_i = max(0, min(23, hour_i))

    today = now.date()
    out: List[Tuple[str, Any]] = []
    if setting in ("week", "both"):
        this_monday = today - timedelta(days=today.weekday())
        if today != this_monday or now.hour >= hour_i:
            out.append(("week", this_monday - timedelta(days=7)))
    if setting in ("month", "both"):
        first = today.replace(day=1)
        if today != first or now.hour >= hour_i:
            out.append(("month", (first - timedelta(days=1)).replace(day=1)))
    return out


def _signed(value: Any, digits: int = 0) -> str:
    """环比数值 → '+3' / '-2' / '±0'"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "±0"
    if abs(v) < (0.05 if digits else 0.5):
        return "±0"
    text = f"{abs(v):.{digits}f}".rstrip("0").rstrip(".") if digits else f"{int(abs(v))}"
    return ("+" if v > 0 else "-") + text


def render_report_push_text(report: Dict[str, Any]) -> str:
    """一份周期报告 → 推送正文的一节（纯文本，4 行）。纯函数。

    只有数字与环比。喂奶 / 奶量 / 睡眠 / 尿布是家长最常问的四项；
    早教 / 补剂 / 发热放在第三行一行带过。环比那一行上期没记录时整行省略，
    不写「+999」这种假增长（与报表页 periodic-delta「上期无数据」同口径）。
    """
    cur = report.get("current") or {}
    delta = report.get("delta") or {}
    period = report.get("period") or "week"
    baby_name = (report.get("baby") or {}).get("name") or "宝宝"
    label = PERIOD_LABEL.get(period, "报告")

    def _n(key: str) -> int:
        try:
            return int(cur.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    sleep_hours = round(_n("sleep_minutes") / 60.0, 1)
    sleep_text = f"{sleep_hours:g}"

    lines = [
        f"【{baby_name}】{label} {str(report.get('start_date', '')[5:])} ~ {str(report.get('end_date', '')[5:])}",
        f"喂奶 {_n('feeding_count')} 次 · 奶量 {_n('feeding_ml')} ml",
        f"睡眠 {sleep_text} 小时 · 换尿布 {_n('diaper_count')} 次",
        f"早教 {_n('early_items')} 项 · 补剂 {_n('supplement_count')} 次 · 发热 {_n('fever_count')} 次",
    ]

    changes = []
    if delta.get("feeding_count") is not None:
        changes.append(f"喂奶 {_signed(delta['feeding_count'])}")
    if delta.get("feeding_ml") is not None:
        changes.append(f"奶量 {_signed(delta['feeding_ml'])}ml")
    if delta.get("sleep_minutes") is not None:
        changes.append(f"睡眠 {_signed(float(delta['sleep_minutes']) / 60.0, 1)}h")
    if delta.get("diaper_count") is not None:
        changes.append(f"尿布 {_signed(delta['diaper_count'])}")
    if changes:
        prev = PERIOD_PREV.get(period, "上期")
        lines.append(f"较{prev}：" + " · ".join(changes))
    return "\n".join(lines)


def read_fired(db) -> Dict[str, str]:
    """读已推周期键 {key: fired_at}。读不到 / 解析失败当空（宁可不推也不重复推）。"""
    try:
        row = db.execute(
            "SELECT value FROM app_settings WHERE key = ?", (FIRE_SETTING_KEY,)
        ).fetchone()
        raw = row[0] if row else ""
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[ReportPush] 读取已推周期失败: %s", e)
        return {}


def _trim(fired: Dict[str, str]) -> Dict[str, str]:
    """只留最近 _KEEP_FIRED 个键（按周期键字典序 = 按时间先后）"""
    if len(fired) <= _KEEP_FIRED:
        return fired
    keep = sorted(fired.keys())[-_KEEP_FIRED:]
    return {k: fired[k] for k in keep}


def write_fired(db, fired: Dict[str, str]) -> bool:
    try:
        db.execute(
            "INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)",
            (FIRE_SETTING_KEY, json.dumps(_trim(fired), ensure_ascii=False)),
        )
        db.commit()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[ReportPush] 写入已推周期失败: %s", e)
        return False


def seed_fired(db, now: Optional[datetime] = None) -> int:
    """把「当前已到期的周期」直接记为已推，不发送。设置页从关到开时调用。

    返回记了几个。失败不抛：种子没写进去最坏结果是多推一份，不该让「保存设置」报错。
    """
    now = now or datetime.now()
    try:
        # 这里不知道用户选的是 week / month / both，按 both 把两类都种上，
        # 多种的键无害（对应的周期本来就到期了）。
        due = due_report_periods(now, "both", 0)
        fired = read_fired(db)
        for period, start in due:
            fired.setdefault(period_key(period, start), now.isoformat())
        write_fired(db, fired)
        return len(due)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ReportPush] 种子写入失败: %s", e)
        return 0


def check_and_send(notifier, db_getter: Callable, config: Dict[str, Any], now: datetime,
                   build_report: Optional[Callable] = None) -> int:
    """调度器每轮调用一次。返回这次真正推出去的份数（0 或 1）。

    多个宝宝合成**一条**推送（每个宝宝一节），而不是一个宝宝一条 ——
    周报是给家人群看的，两三个宝宝各发一条只会把群刷乱。
    """
    if not config.get("report_push_enabled", False):
        return 0

    due = due_report_periods(
        now, config.get("report_push_period", "week"), config.get("report_push_hour", 8))
    if not due:
        return 0

    try:
        db = db_getter()
    except Exception as e:  # noqa: BLE001
        logger.warning("[ReportPush] 取数据库连接失败: %s", e)
        return 0

    fired = read_fired(db)
    pending = [(p, s) for p, s in due if period_key(p, s) not in fired]
    if not pending:
        return 0

    # 从来没推过（刚开启 / 换机器恢复）：只记账不补发，见模块说明第 5 条
    if not fired:
        for p, s in pending:
            fired[period_key(p, s)] = now.isoformat()
        write_fired(db, fired)
        logger.info("[ReportPush] 首次启用，跳过已到期周期，下个周期结束再推")
        return 0

    if build_report is None:
        # 延迟导入：blueprints.analytics 依赖 Flask 侧工具链，notifier 包在
        # server 注册蓝图之前就被 import，顶层导入会形成循环依赖。
        from blueprints.analytics import build_periodic_report as build_report  # noqa: N813

    try:
        babies = db.execute("SELECT * FROM babies ORDER BY id").fetchall()
    except Exception as e:  # noqa: BLE001
        logger.warning("[ReportPush] 读取宝宝列表失败: %s", e)
        return 0

    sections = []
    periods_in_msg = []
    for period, start in pending:
        for baby in babies:
            try:
                report = build_report(db, baby, period, start)
            except Exception as e:  # noqa: BLE001
                # 一个宝宝的报告出错不该拖掉其它宝宝的
                logger.warning("[ReportPush] 生成 %s 报告失败（baby %s）: %s",
                               period, baby["id"] if "id" in baby.keys() else "?", e)
                continue
            sections.append(render_report_push_text(report))
        periods_in_msg.append(period)
    if not sections:
        return 0

    labels = [PERIOD_LABEL.get(p, "报告") for p in dict.fromkeys(periods_in_msg)]
    title = "📊 育儿宝" + "".join(labels)
    result = notifier.send_notification(title, "\n\n".join(sections), skip_dedup=True)
    # dnd_skipped：勿扰时段并没有真的推出去，不能记账，否则勿扰一结束就不会补发了
    if result.success and result.method != "dnd_skipped":
        for p, s in pending:
            fired[period_key(p, s)] = now.isoformat()
        write_fired(db, fired)
        logger.info("[ReportPush] 已推送 %s（%s）", "/".join(labels),
                    ", ".join(period_key(p, s) for p, s in pending))
        return 1
    logger.info("[ReportPush] 推送未成功（method=%s），下轮重试", result.method)
    return 0
