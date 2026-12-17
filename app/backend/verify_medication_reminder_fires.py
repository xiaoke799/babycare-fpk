#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用药提醒门禁（迭代 18）：设了的用药提醒必须真的响。

背景（2026-12-16，0.0.6 迭代 18）：
  `medication_reminders.reminder_time` 由 REST 与「小萌」统一走
  `validators.validate_datetime` 归一化成 **'YYYY-MM-DD HH:MM:SS'**；
  调度器却按注释里的 'HH:MM' 直接 `h, m = reminder_time.split(":")` ——
  三段解包成两个变量必然 ValueError，被 `except (ValueError, IndexError): continue`
  吞掉，**每一条用药提醒都一次不会响**，日志里连一行都没有。
  界面有记录、列表显示「每天 08:00」、小萌复述也对，只有到点那一刻是空的。
  修法：`_parse_clock()` 只取「一天几点」，兼容 'HH:MM' / 'YYYY-MM-DD HH:MM' /
  'YYYY-MM-DD HH:MM:SS' / 带 T 四种形态；并把 ±60 秒的等值窗口改成
  「到点后 5 分钟内补发」（调度 60 秒一次，错过一分钟就整天不响）。

判据：
  A 静态：_parse_clock 在位；旧的 split(":") 两段解包必须消失；补发窗口常量在位
  B 触发：四种时间形态都响；补发窗口内晚几分钟仍响；
          负向——提前不响、超过 5 分钟不响
  C 边界：空值 / 越界时刻 / 已停用不响；另一个宝宝的提醒照常发
  D 去重：同一分钟连查两次只发一条；同刻不同药各发一条
  E 回归：_check_all 的开关仍然管用；_parse_clock 的单值口径
"""
import datetime
import io
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


SRC_PATH = os.path.join(HERE, "notifier", "reminder_scheduler.py")
src = io.open(SRC_PATH, encoding="utf-8").read()

# ---------- A 静态 ----------
chk("A1 _parse_clock 已定义（只取一天几点）", "def _parse_clock(value):" in src)
chk("A2 负向：旧的 `h, m = reminder_time.split(\":\")` 必须消失",
    'h, m = reminder_time.split(":")' not in src)
chk("A3 调度器通过 _parse_clock(_row_get(...)) 取值",
    'clock = _parse_clock(_row_get(rem, "reminder_time", ""))' in src)
chk("A4 补发窗口常量在位且被使用",
    "_MEDICATION_CATCHUP_SECONDS = 300" in src and "<= _MEDICATION_CATCHUP_SECONDS" in src)
chk("A5 仍然每天只提醒一次（24 小时去重间隔没被改坏）",
    "med_{rem['id']}" in src and ", 1440," in src)

from notifier.reminder_scheduler import ReminderScheduler, _parse_clock  # noqa: E402


class FakeNotifier:
    db_path = ""

    def __init__(self):
        self.sent = []

    def send_notification(self, title, content, skip_dedup=False):
        self.sent.append((title, content))

        class R:
            success = True
            method = "push"

        return R()


def make_db(rows):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
CREATE TABLE babies (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
  medication_name TEXT NOT NULL, dosage TEXT DEFAULT '', reminder_time TEXT NOT NULL,
  next_dose_time TEXT DEFAULT '', frequency TEXT DEFAULT '', is_active INTEGER DEFAULT 1);
INSERT INTO babies (id, name) VALUES (1, '测试1');
INSERT INTO babies (id, name) VALUES (2, '测试2');
""")
    for r in rows:
        conn.execute("INSERT INTO medication_reminders (baby_id, medication_name, dosage, reminder_time, "
                     "frequency, is_active) VALUES (?,?,?,?,?,?)", r)
    conn.commit()
    return conn


def fire(conn, when):
    n = FakeNotifier()
    sch = ReminderScheduler(n, lambda: conn, {}, lock_dir=".")
    sch._check_medication_reminder(when)
    return n.sent


# ---------- B 触发 ----------
conn = make_db([
    (1, "维生素 D", "400IU", "2026-12-16 08:00:00", "每天一次", 1),
    (1, "益生菌", "1 袋", "2026-12-16 20:30", "每天一次", 1),
    (1, "铁剂", "2ml", "09:15", "每天一次", 1),
    (1, "钙剂", "1 包", "2026-12-16T10:45", "每天一次", 1),
])
sent = fire(conn, datetime.datetime(2026, 12, 16, 8, 0, 10))
chk("B1 'YYYY-MM-DD HH:MM:SS' 到点就响，内容带药名与剂量",
    len(sent) == 1 and "维生素 D" in sent[0][1] and "400IU" in sent[0][1], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 20, 30, 20))
chk("B2 'YYYY-MM-DD HH:MM' 形态照样响", len(sent) == 1 and "益生菌" in sent[0][1], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 9, 15, 5))
chk("B3 'HH:MM' 老形态仍然兼容（不许改坏已存的短形态）",
    len(sent) == 1 and "铁剂" in sent[0][1], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 10, 45, 40))
chk("B4 带 T 的 'YYYY-MM-DDTHH:MM' 形态响", len(sent) == 1 and "钙剂" in sent[0][1], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 8, 3, 59))
chk("B5 补发窗口内（晚 3 分 59 秒）仍响", len(sent) == 1 and "维生素 D" in sent[0][1], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 8, 5, 1))
chk("B6 负向：超过 5 分钟补发窗口就不再补（避免半夜补一条早上的药）", sent == [], sent)

sent = fire(conn, datetime.datetime(2026, 12, 16, 7, 59, 50))
chk("B7 负向：到点之前不提前响", sent == [], sent)

# ---------- C 边界 ----------
conn2 = make_db([
    (1, "空时间", "", "", "每天一次", 1),
    (1, "越界", "1 片", "2026-12-16 25:00:00", "每天一次", 1),
    (1, "越界分钟", "1 片", "08:75", "每天一次", 1),
    (1, "已停用", "1 片", "2026-12-16 08:00:00", "每天一次", 0),
])
for when in (datetime.datetime(2026, 12, 16, 8, 0, 5), datetime.datetime(2026, 12, 16, 23, 59, 5)):
    sent = fire(conn2, when)
    chk("C1 空/越界/已停用都不响，也不抛异常（%02d 点）" % when.hour, sent == [], sent)

conn3 = make_db([(2, "宝宝2的药", "5ml", "2026-12-16 08:00:00", "每天一次", 1)])
sent = fire(conn3, datetime.datetime(2026, 12, 16, 8, 0, 30))
chk("C2 另一个宝宝的用药提醒照常发，且内容是那个宝宝的名字",
    len(sent) == 1 and "测试2" in sent[0][1] and "宝宝2的药" in sent[0][1], sent)

# ---------- D 去重 ----------
conn4 = make_db([(1, "维生素 D", "400IU", "2026-12-16 08:00:00", "每天一次", 1)])
n = FakeNotifier()
sch = ReminderScheduler(n, lambda: conn4, {}, lock_dir=".")
sch._check_medication_reminder(datetime.datetime(2026, 12, 16, 8, 0, 5))
sch._check_medication_reminder(datetime.datetime(2026, 12, 16, 8, 1, 5))
chk("D1 同一分钟内连查两次只发一条（每天一次不被刷屏）", len(n.sent) == 1, n.sent)

conn5 = make_db([
    (1, "维生素 D", "400IU", "2026-12-16 08:00:00", "每天一次", 1),
    (1, "益生菌", "1 袋", "2026-12-16 08:00:00", "每天一次", 1),
])
sent = fire(conn5, datetime.datetime(2026, 12, 16, 8, 0, 5))
chk("D2 负向：同刻的两种药各发一条（去重是按提醒 ID 不是全局）",
    len(sent) == 2 and any("维生素 D" in s[1] for s in sent) and any("益生菌" in s[1] for s in sent), sent)

# ---------- E 回归 ----------
class Counting(ReminderScheduler):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.called = []

    def _check_medication_reminder(self, now):
        self.called.append("med")
        super()._check_medication_reminder(now)


c_on = make_db([])
s_on = Counting(FakeNotifier(), lambda: c_on, {"medication_reminder_enabled": True}, lock_dir=".")
s_on._check_all()
chk("E1 开关打开时 _check_all 会走到用药检查", s_on.called == ["med"], s_on.called)

c_off_db = make_db([])
s_off = Counting(FakeNotifier(), lambda: c_off_db, {"medication_reminder_enabled": False}, lock_dir=".")

s_off = Counting(FakeNotifier(), lambda: c_off_db, {"medication_reminder_enabled": False}, lock_dir=".")
s_off._check_all()
chk("E2 负向：开关关闭时不走用药检查（配置口径没被改坏）", s_off.called == [], s_off.called)

chk("E3 _parse_clock 单值口径：'08:00' / 带 T / 空 / None / 越界",
    _parse_clock("08:00") == (8, 0)
    and _parse_clock(" 2026-12-16T20:30 ") == (20, 30)
    and _parse_clock("2026-12-16 08:05:09") == (8, 5)
    and _parse_clock("") is None and _parse_clock(None) is None
    and _parse_clock("24:00") is None and _parse_clock("08:75") is None
    and _parse_clock("2026-12-16") is None,
    (_parse_clock("08:00"), _parse_clock(" 2026-12-16T20:30 "), _parse_clock("2026-12-16")))

print()
print("通过 %d / 共 %d" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("失败：" + "；".join(FAILED))
    sys.exit(1)
