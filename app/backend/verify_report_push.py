#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证周报 / 月报定时推送（notifier/report_push.py）。

为什么必须真跑：推送是「家人群自动见」的最后一公里，错了分两种 ——
推重了（同一份周报发两遍）很烦但能发现；推漏了（该推没推）则完全静默，
家长只会以为「这功能没用」。这两种都必须在这里被锁死。

断言：
  A. 路由与推送共用同一份算法：HTTP 接口 JSON 与 build_periodic_report 输出逐键相等；
     负向对照 —— 把纯函数换成会炸的桩，路由必须跟着炸（证明不是两份算法）
  B. 到点判断 due_report_periods：周一 8 点前不推 / 到点推上周 / 周三属于补发 /
     月报锚点 1 号 / both 两类都出 / 非法配置回空
  C. 推送链路 check_and_send：开关关不推；首次开启只记账不补发；记账后不重发；
     新周期才再推；发送失败 / 勿扰跳过不记账（下轮重试）；文本数字与库实算一致
  D. seed_fired：开启时把已到期周期种上，之后 check_and_send 不再补发
"""
from __future__ import annotations

import datetime
import inspect
import json
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_reportpush_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


from utils import get_db  # noqa: E402
from notifier.report_push import (  # noqa: E402
    check_and_send, due_report_periods, period_key, read_fired,
    render_report_push_text, seed_fired, FIRE_SETTING_KEY,
)
from blueprints.analytics import build_periodic_report, get_periodic_report  # noqa: E402

today = datetime.date.today()
monday = today - datetime.timedelta(days=today.weekday())
prev_monday = monday - datetime.timedelta(days=7)

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", str(today - datetime.timedelta(days=150)), "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.execute(
        "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
        " VALUES (?,?,?,?)", (bid, f"{monday.isoformat()} 10:00:00", "bottle", 120))
    db.execute(
        "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
        " VALUES (?,?,?,?)", (bid, f"{monday.isoformat()} 14:00:00", "bottle", 130))
    db.commit()

# ============ A. 路由与推送共用同一份算法 ============
print("=== A. 接口 JSON == 纯函数输出（逐键） ===")
c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

with app.app_context():
    baby_row = get_db().execute("SELECT * FROM babies WHERE id=?", (bid,)).fetchone()
    fn_out = build_periodic_report(get_db(), baby_row, "week", monday)
api_out = c.get(f"/api/babies/{bid}/periodic-report?period=week&date={monday.isoformat()}").get_json()["data"]
same = json.dumps(fn_out, sort_keys=True, default=str) == json.dumps(api_out, sort_keys=True, default=str)
chk(same, "接口 data 与 build_periodic_report 逐键相等")
if not same:
    for k in set(fn_out) | set(api_out):
        if json.dumps(fn_out.get(k), default=str) != json.dumps(api_out.get(k), default=str):
            print(f"    不同键：{k}: fn={fn_out.get(k)!r} api={api_out.get(k)!r}")

# 负向对照：路由真的调用纯函数（把纯函数换成炸桩，路由必须跟着 500）
src = inspect.getsource(get_periodic_report)
chk("build_periodic_report" in src, "路由体里引用了 build_periodic_report（共用而非另抄）")
chk("SELECT COUNT" not in src and "SUM(" not in src,
    "路由体里没有第二份统计 SQL（C18 反向：两份算法迟早算出两个「本周奶量」）")

# ============ B. 到点判断 ============
print("=== B. due_report_periods 到点判断 ===")
d = datetime.datetime
t = datetime.time
chk(due_report_periods(d(2026, 12, 21, 7, 59), "week", 8) == [],
    "周一 07:59 不到点")
chk(due_report_periods(d(2026, 12, 21, 8, 0), "week", 8) == [("week", datetime.date(2026, 12, 14))],
    "周一 08:00 到点，推上一个完整周（12-14 那周）")
chk(("week", datetime.date(2026, 12, 14)) in due_report_periods(d(2026, 12, 23, 10, 0), "both", 8),
    "周三属于补发日（锚点日错过仍可推，去重交给周期键）")
chk(("month", datetime.date(2026, 11, 1)) in due_report_periods(d(2026, 12, 23, 10, 0), "both", 8),
    "both 时月报（上月 1 号起）也在补发清单里")
chk(due_report_periods(d(2026, 12, 31, 9, 0), "month", 8) == [("month", datetime.date(2026, 11, 1))],
    "12 月 31 日属补发日：锚点（1 号）已过，上月仍在补发清单（去重交给周期键）")
chk(due_report_periods(d(2027, 1, 1, 8, 0), "month", 8) == [("month", datetime.date(2026, 12, 1))],
    "1 月 1 日 08:00 推上月（2026-12）")
chk(due_report_periods(d(2026, 12, 23, 10, 0), "quarter", 8) == [],
    "period_setting 非法值回空（宁可不推不错推）")
chk(due_report_periods(d(2026, 12, 23, 10, 0), "week", "not-a-number") != [],
    "hour 配置脏数据回退默认值而不是抛异常")

# ============ C. 推送链路 ============
print("=== C. check_and_send 推送链路 ===")


class FakeResult:
    def __init__(self, success, method="multiple"):
        self.success = success
        self.method = method
        self.details = {}


class FakeNotifier:
    def __init__(self, success=True, method="multiple"):
        self.success = success
        self.method = method
        self.calls = []

    def send_notification(self, title, content, **kw):
        self.calls.append((title, content))
        return FakeResult(self.success, self.method)


def fresh_db():
    """调度线程专用连接（database.get_scheduler_db 语义的轻量替身）"""
    import sqlite3
    conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
    conn.row_factory = __import__("sqlite3").Row
    return conn


cfg = {"report_push_enabled": True, "report_push_period": "week", "report_push_hour": 8}
# now 取本周一的 10:00：周一 8 点后 → 上一周已完整；不依赖「今天是周几」
now = d.combine(monday, t(10, 0))

notifier = FakeNotifier()
n = check_and_send(notifier, fresh_db, cfg, now)
chk(n == 0 and not notifier.calls, "首次启用（无记账历史）：只记账不补发", f"n={n} calls={len(notifier.calls)}")
fired = read_fired(fresh_db())
expected_key = period_key("week", prev_monday)
chk(expected_key in fired, "已到期周期进了记账表", f"{expected_key} -> {list(fired)}")

notifier2 = FakeNotifier()
n2 = check_and_send(notifier2, fresh_db, cfg, d.combine(monday, t(10, 1)))
chk(n2 == 0 and not notifier2.calls, "记账后同一周期不重发")

# 新周期（下周同一时刻）
next_monday_anchor = d.combine(monday + datetime.timedelta(days=7), t(10, 0))
notifier3 = FakeNotifier()
n3 = check_and_send(notifier3, fresh_db, cfg, next_monday_anchor)
chk(n3 == 1 and len(notifier3.calls) == 1, "新周期到点真正推送一次", f"n={n3}")
if notifier3.calls:
    title, content = notifier3.calls[0]
    chk("周报" in title, "标题带「周报」", title)
    chk("喂奶 2 次" in content and "奶量 250 ml" in content,
        "正文数字与库实算一致（本周 2 次 250ml）",
        " | ".join(content.splitlines()[:2]))
    chk("小禾" in content, "正文带宝宝名")

# 发送失败：不记账，下一轮（同周期键仍在 pending）重试。
# ⚠ 只删 week 键、保留其余键：清成空表会触发「首次启用只记账不补发」分支，
#   那是另一条已测过的路径，测不出「失败不记账」。
import sqlite3 as _sq
import json as _json


def clear_week_key():
    conn = _sq.connect(os.environ["BABYCARE_DB_PATH"])
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (FIRE_SETTING_KEY,)).fetchone()
    data = _json.loads(row[0]) if row and row[0] else {}
    if not isinstance(data, dict):
        data = {}
    data.pop(period_key("week", prev_monday), None)
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)",
                 (FIRE_SETTING_KEY, _json.dumps(data, ensure_ascii=False)))
    conn.commit()
    conn.close()


clear_week_key()
failing = FakeNotifier(success=False, method="none")
nf = check_and_send(failing, fresh_db, cfg, now)
chk(nf == 0 and len(failing.calls) == 1, "发送失败：调用过但不记账", f"n={nf} calls={len(failing.calls)}")
fired_after_fail = read_fired(fresh_db())
chk(expected_key not in fired_after_fail, "失败周期没进记账表（下轮会重试）")
ok_n = check_and_send(FakeNotifier(), fresh_db, cfg, d.combine(monday, t(10, 2)))
chk(ok_n == 1, "失败后下一轮成功补推")

# 勿扰跳过：method=dnd_skipped 不算真正发出
clear_week_key()
dnd = FakeNotifier(success=True, method="dnd_skipped")
nd = check_and_send(dnd, fresh_db, cfg, now)
chk(nd == 0 and len(dnd.calls) == 1, "勿扰跳过：调用了但不记账", f"n={nd}")
nd2 = check_and_send(FakeNotifier(), fresh_db, cfg, d.combine(monday, t(10, 3)))
chk(nd2 == 1, "勿扰结束后下轮补推（不会被跳过吞掉）")

# 开关关闭：完全静默
clear_week_key()
cfg_off = dict(cfg, report_push_enabled=False)
silent = FakeNotifier()
chk(check_and_send(silent, fresh_db, cfg_off, now) == 0 and not silent.calls,
    "开关关闭：零调用零推送")

# 周期键去重上限（防 app_settings 单键无限膨胀）
big = {period_key("week", prev_monday - datetime.timedelta(days=7 * i)): "x" for i in range(30)}
from notifier.report_push import _trim
chk(len(_trim(big)) == 12, "记账表只留最近 12 个周期键")

# ============ D. seed_fired ============
print("=== D. seed_fired 首开种子 ===")
conn = _sq.connect(os.environ["BABYCARE_DB_PATH"])
conn.execute("DELETE FROM app_settings WHERE key=?", (FIRE_SETTING_KEY,))
conn.commit(); conn.close()
seeded = seed_fired(fresh_db(), now)
chk(seeded >= 1, "种子把已到期周期记上（week+month 至少 1 个）", f"seeded={seeded}")
chk(expected_key in read_fired(fresh_db()), "week 键已在种子清单里")
chk(check_and_send(FakeNotifier(), fresh_db, cfg, d.combine(monday, t(10, 4))) == 0,
    "种子之后 check_and_send 不再补发已到期周期")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
