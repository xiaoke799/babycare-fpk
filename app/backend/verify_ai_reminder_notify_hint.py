"""门禁：提醒「设了会不会真的响」要说清楚（迭代 19）

背景（改前错在哪）：
    小萌建完提醒会说「每天 08:00 提醒你」，query_reminders 也把每条用药提醒标成
    「启用中」。但真正决定到点响不响的，是「设置 → 通知」里的另一个开关：
    medication_reminder_enabled 默认 False（产品口径：推送要家长自己开），
    health_reminder_enabled 默认 True。开关关着时到点什么都不发生，
    家长的合理推论就是「提醒功能坏了」，而小萌那句话还让他确信「已经设好了」。

改后怎么对：
    · create_reminder 返回 notification_enabled（True/False）与 notification_hint
      （关着时给家长的一句话）；取不到 notifier 时两者都不出现，不猜、不承诺。
    · query_reminders 返回 notification_switches，并在开关关着且有启用中提醒时
      在 note 里说明，家长问「设了提醒怎么没提醒我」能立刻定位。
    · SYSTEM_PROMPT / 工具描述要求小萌照实转告，不许说成「到点会提醒你」。

验证方式：python verify_ai_reminder_notify_hint.py
"""
import io
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

PASS = 0
FAIL = 0


def check(label, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [OK] %s" % label)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (label, detail))


def read(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as f:
        return f.read()


class _FakeNotifier:
    def __init__(self, config):
        self.config = dict(config)


def _set_notifier(cfg, channel="bark"):
    """装一个假 notifier。

    channel="bark"：默认带一个已配置的推送渠道 —— 本文件要验的是「开关关着时怎么说」，
    迭代 29 起 _notification_hint 还会先判「有没有配渠道」，没渠道时那句话会抢在前面，
    把开关口径测不到。channel=None 用来专门测「没渠道」那一支。
    """
    import blueprints.notifications as N
    if cfg is None:
        N._notifier = None
        return
    cfg = dict(cfg)
    if channel == "bark" and not any(str(cfg.get(k) or "").strip() for k in
                                    ("wechat_webhook_url", "dingtalk_webhook_url",
                                     "feishu_webhook_url", "bark_url", "pushplus_token")):
        cfg["bark_url"] = "https://api.day.app/verify"
    N._notifier = _FakeNotifier(cfg)


# ---------------------------------------------------------------------------
print("A. 静态：函数/字段/口径都在位")
src = read("ai_tools.py")
check("A1 _notification_switch_state 定义在位", "def _notification_switch_state(" in src)
check("A2 _notification_hint 定义在位", "def _notification_hint(" in src)
check("A3 两种提醒都映射到通知开关",
      '"medication_reminder": ("medication_reminder_enabled"' in src
      and '"health_reminder": ("health_reminder_enabled"' in src)
check("A4 create_reminder 结果附带 notification_enabled / notification_hint",
      'result["notification_enabled"]' in src and 'result["notification_hint"]' in src)
check("A5 query_reminders 返回 notification_switches",
      'out["notification_switches"] = switches' in src)
check("A6 工具描述要求照实转告（query_reminders）", "notification_switches 是" in src)
engine = read("ai_engine.py")
check("A7 SYSTEM_PROMPT 写了「设了提醒却没提醒我」怎么答",
      "设了提醒却没提醒我" in engine and "notification_switches" in engine)

# ---------------------------------------------------------------------------
print("B. 行为：开关状态决定怎么说")
import ai_tools as T

conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE babies (id INTEGER PRIMARY KEY, name TEXT, birthday TEXT, gender TEXT);
CREATE TABLE medication_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    medication_name TEXT NOT NULL, dosage TEXT, frequency TEXT, reminder_time TEXT NOT NULL,
    next_dose_time TEXT, repeat_interval TEXT, is_active INTEGER DEFAULT 1, note TEXT, created_at TEXT);
CREATE TABLE health_reminders (id INTEGER PRIMARY KEY AUTOINCREMENT, baby_id INTEGER,
    reminder_type TEXT NOT NULL, title TEXT NOT NULL, description TEXT, due_date TEXT NOT NULL,
    is_completed INTEGER DEFAULT 0, completed_date TEXT, note TEXT, created_at TEXT);
INSERT INTO babies (id, name, birthday, gender) VALUES (1, '测试1', '2026-10-09', 'boy');
""")

# B1 用药提醒 + 开关关（默认）→ 明确说不会响
_set_notifier({})
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "维生素D", "reminder_time": "08:00"}, conn, 1)
check("B1 用药提醒开关关 → notification_enabled=False",
      r.get("success") is True and r.get("notification_enabled") is False, str(r))
check("B2 开关关 → hint 点到「用药提醒」与「不会响」",
      "用药提醒" in (r.get("notification_hint") or "")
      and ("不会" in (r.get("notification_hint") or "")), r.get("notification_hint"))
check("B3 复述本身没被破坏（仍说每天 08:00）", "每天 08:00" in (r.get("message") or ""), r.get("message"))

# B4 开关打开 → 不啰嗦、也不许出现 false
_set_notifier({"medication_reminder_enabled": True})
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "益生菌", "reminder_time": "20:30"}, conn, 1)
check("B4 开关开 → notification_enabled=True 且无 hint",
      r.get("notification_enabled") is True and not r.get("notification_hint"), str(r))

# B5 健康提醒默认开 → True 且无 hint
_set_notifier({})
r = T._run_create_reminder({"record_type": "health_reminder", "title": "六个月体检",
                            "due_date": "2026-12-20"}, conn, 1)
check("B5 健康提醒默认开 → True / 无 hint",
      r.get("notification_enabled") is True and not r.get("notification_hint"), str(r))

# B6 健康提醒被关 → False 且 hint 指向「体检/健康提醒」
_set_notifier({"health_reminder_enabled": False})
r = T._run_create_reminder({"record_type": "health_reminder", "title": "打疫苗",
                            "due_date": "2026-12-25"}, conn, 1)
check("B6 健康提醒开关关 → False + hint 指向对应开关",
      r.get("notification_enabled") is False
      and "体检/健康提醒" in (r.get("notification_hint") or ""), str(r))

# B7 总开关关 → 先说是总开关
_set_notifier({"reminder_enabled": False, "medication_reminder_enabled": True})
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "铁剂", "reminder_time": "09:15"}, conn, 1)
check("B7 总开关关 → hint 提「总开关」",
      "总开关" in (r.get("notification_hint") or ""), str(r))

# B8 查提醒时带出开关状态，并在关着时写进 note
_set_notifier({"medication_reminder_enabled": False})
q = T._run_query_reminders({"days": 7}, conn, 1)
check("B8 query_reminders 带 notification_switches",
      q.get("notification_switches", {}).get("medication_reminder_enabled") is False, str(q.get("notification_switches")))
check("B9 有启用中的用药提醒且开关关 → note 说明不会响",
      "不会响" in (q.get("note") or ""), q.get("note"))

# B10 开关全开 → note 不再提这件事（负向对照：不能恒提示）
_set_notifier({"medication_reminder_enabled": True, "health_reminder_enabled": True})
q2 = T._run_query_reminders({"days": 7}, conn, 1)
check("B10 开关全开 → note 不提「不会响」", "不会响" not in (q2.get("note") or ""), q2.get("note"))

# B11 开关全开但一个推送渠道都没配 → 仍要说「不会弹到手机」（迭代 29）
# 投递只走外部渠道，没渠道等于没喇叭；旧逻辑只看开关，会答「到点提醒你」。
_set_notifier({"medication_reminder_enabled": True, "reminder_enabled": True}, channel=None)
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "锌剂", "reminder_time": "12:00"}, conn, 1)
check("B11 开关开但没配渠道 → 仍给 hint", bool(r.get("notification_hint")), str(r))
check("B12 那句 hint 说「一个推送渠道都没配」",
      "一个推送渠道都没配" in (r.get("notification_hint") or ""), r.get("notification_hint"))
check("B13 那句 hint 不说成会响（不许出现「到点会提醒你」）",
      "到点会提醒你" not in (r.get("notification_hint") or ""), r.get("notification_hint"))

# ---------------------------------------------------------------------------
print("C. 负向 / 边界：不确定就不说话")
_set_notifier(None)
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "钙剂", "reminder_time": "10:00"}, conn, 1)
check("C1 没 notifier → 不出现 notification_enabled / hint",
      "notification_enabled" not in r and not r.get("notification_hint"), str(r))
check("C2 没 notifier 时仍然照常写库",
      conn.execute("SELECT COUNT(*) FROM medication_reminders WHERE medication_name='钙剂'").fetchone()[0] == 1)
q3 = T._run_query_reminders({"days": 7}, conn, 1)
check("C3 没 notifier → query 里不硬造开关字段",
      "notification_switches" not in q3, str(q3.get("notification_switches")))

# C4 hint 不许出现「已开启提醒 / 会准时提醒」这类反向承诺
_set_notifier({"medication_reminder_enabled": False})
r = T._run_create_reminder({"record_type": "medication_reminder",
                            "medication_name": "维C", "reminder_time": "11:00"}, conn, 1)
hint = r.get("notification_hint") or ""
check("C4 hint 不含「会准时提醒/已开启」字样",
      "会准时提醒" not in hint and "已开启" not in hint, hint)

# C5 开关关不影响「重复提醒拦截」——第二次同药同刻仍被拦
r2 = T._run_create_reminder({"record_type": "medication_reminder",
                             "medication_name": "维C", "reminder_time": "11:00"}, conn, 1)
check("C5 去重逻辑未被新逻辑破坏", r2.get("duplicate") is True, str(r2))

print("")
print("=" * 46)
print("通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(0 if FAIL == 0 else 1)
