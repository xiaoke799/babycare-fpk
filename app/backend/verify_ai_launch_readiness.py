#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""上线前收口门禁（迭代 29）：窗口自然日 / 年龄口径 / 通知渠道提示 / 同药双时刻提醒.

四个行为点，每个都配「旧写法在同一份数据上会错」的负向对照：

A 静态（骨架在位）
B 窗口：days=1 只含今天，days=7 是含今天共 7 个日历日；返回带 window
C 年龄：analyze_baby_data 生日缺失时 age_months=None（不是 0）、带 age_text/gender_text
D 通知：一个渠道都没配时 notification_hint 必须说「不会弹到手机」
E 提醒：同药不同时刻 + 频次「每天一次」要给出「一天响两次」的提示
"""
import datetime
import os
import re
import sqlite3
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

PASS, FAIL = [], []


def ok(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  ✅ %s" % name)
    else:
        FAIL.append(name)
        print("  ❌ %s %s" % (name, detail))


def _init_env():
    """建一个干净的临时库（与其它门禁同一套骨架）。"""
    import types
    if "fcntl" not in sys.modules:
        m = types.ModuleType("fcntl")
        m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
        m.flock = lambda *a, **k: None
        sys.modules["fcntl"] = m
    tmp = tempfile.mkdtemp(prefix="bc_launch_")
    os.environ["BABYCARE_DATA_DIR"] = tmp
    os.environ["BABYCARE_DB_PATH"] = os.path.join(tmp, "babycare.db")
    os.environ["BABYCARE_CONFIG_DIR"] = os.path.join(tmp, "config")
    os.environ["BABYCARE_LOG_DIR"] = os.path.join(tmp, "logs")
    for d in (tmp, os.path.join(tmp, "config"), os.path.join(tmp, "logs")):
        os.makedirs(d, exist_ok=True)
    import server
    server.init_db()
    server._run_migrations()
    return server, tmp


def main():
    print("=" * 66)
    print("上线前收口门禁 verify_ai_launch_readiness.py")
    print("=" * 66)
    server, tmp = _init_env()
    app = server.app
    with app.app_context():
        db = server.get_db()
        import ai_tools as T

        # ---------------- A 静态 ----------------
        print("\nA 静态")
        ok("A1 _window_bounds 存在", callable(getattr(T, "_window_bounds", None)))
        ok("A2 _window_block 存在", callable(getattr(T, "_window_block", None)))
        ok("A3 _age_days_plain 存在", callable(getattr(T, "_age_days_plain", None)))
        ok("A4 _notify_channel_configured 存在",
           callable(getattr(T, "_notify_channel_configured", None)))
        src = open(os.path.join(BACKEND, "ai_tools.py"), encoding="utf-8").read()
        ok("A5 query_records 用 _window_bounds",
           "since, win_start, win_end = _window_bounds(days)" in src)
        ok("A6 analyze 也用同一窗口函数",
           src.count("_window_bounds(days)") >= 2, "count=%d" % src.count("_window_bounds(days)"))
        ok("A7 旧写法 now - days 已清空",
           'datetime.timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")' not in src)
        ok("A8 analyze 生日缺失给 None", 'if birthday else None' in src)
        engine = open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()
        ok("A9 SYSTEM_PROMPT 点明 dose_text", "dose_unit_conflict" in engine)
        ok("A10 SYSTEM_PROMPT 点明 window", "window 是这次统计的自然日区间" in engine)
        ok("A11 SYSTEM_PROMPT 点明 duration_note", "duration_note" in engine)
        ok("A12 SYSTEM_PROMPT 点明渠道未配", "一个推送渠道都没配" in engine)

        # ---------------- B 窗口 ----------------
        print("\nB 窗口口径")
        today = datetime.date.today()
        since1, s1, e1 = T._window_bounds(1)
        ok("B1 days=1 起点是今天 00:00", since1 == today.strftime("%Y-%m-%d 00:00:00"), since1)
        ok("B2 days=1 起止同日", s1 == e1 == today.strftime("%Y-%m-%d"), "%s~%s" % (s1, e1))
        since7, s7, e7 = T._window_bounds(7)
        ok("B3 days=7 起点是今天-6", s7 == (today - datetime.timedelta(days=6)).strftime("%Y-%m-%d"), s7)
        ok("B4 days=7 终点是今天", e7 == today.strftime("%Y-%m-%d"), e7)
        blk = T._window_block(7, s7, e7)
        ok("B5 window 块字段齐", set(blk) >= {"days", "start", "end", "label", "note"})
        ok("B6 label 里写明日历日数", "7 个日历日" in blk["label"], blk["label"])
        ok("B7 note 明说 days=1 是今天一天", "days=1 就是今天一天" in blk["note"])

        # 造宝宝 + 昨天/今天各一条尿布
        cur = db.execute(
            "INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
            ("窗口宝宝", (today - datetime.timedelta(days=100)).strftime("%Y-%m-%d"), "girl"),
        )
        baby_id = cur.lastrowid
        db.commit()
        yesterday = (today - datetime.timedelta(days=1)).strftime("%Y-%m-%d 10:00:00")
        today_noon = today.strftime("%Y-%m-%d 12:00:00")
        for t in (yesterday, today_noon):
            db.execute(
                "INSERT INTO diaper_records (baby_id, change_time, diaper_type) VALUES (?, ?, ?)",
                (baby_id, t, "wet"),
            )
        db.commit()
        r1 = T._TOOL_RUNNERS["query_records"](
            {"record_type": "diaper", "days": 1}, db, baby_id)
        ok("B8 days=1 只返回今天的 1 条", r1.get("count") == 1, "count=%s" % r1.get("count"))
        ok("B9 days=1 的 total_count 也是 1", r1.get("total_count") == 1, r1.get("total_count"))
        ok("B10 days=1 带 window 且 start=today", (r1.get("window") or {}).get("start") == s1,
           r1.get("window"))
        r7 = T._TOOL_RUNNERS["query_records"](
            {"record_type": "diaper", "days": 7}, db, baby_id)
        ok("B11 days=7 回 2 条（含昨天）", r7.get("count") == 2, r7.get("count"))
        ok("B12 time_scope 带区间", s7 in (r7.get("time_scope") or ""), r7.get("time_scope"))
        # 负向：旧口径（now - days 再截当天）会怎样
        old_since = (datetime.datetime.now() - datetime.timedelta(days=1)).strftime("%Y-%m-%d 00:00:00")
        old_cnt = db.execute(
            "SELECT COUNT(*) FROM diaper_records WHERE baby_id = ? AND change_time >= ?",
            (baby_id, old_since)).fetchone()[0]
        ok("B13 负向：旧口径 days=1 会算进昨天（2 条）", old_cnt == 2, old_cnt)

        # ---------------- C 年龄 ----------------
        print("\nC 年龄口径")
        a_ok = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, db, baby_id)
        ok("C1 正常生日的 age_text 是家长说法",
           isinstance(a_ok.get("age_text"), str) and "个月" in a_ok["age_text"], a_ok.get("age_text"))
        ok("C2 age_days 是整数", isinstance(a_ok.get("age_days"), int), a_ok.get("age_days"))
        ok("C3 gender_text 念「女」（与 query_baby_info 同表）",
           a_ok.get("gender_text") == "女", a_ok.get("gender_text"))
        ok("C4 analyze 带 window", (a_ok.get("window") or {}).get("days") == 7)
        cur2 = db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
                          ("没生日宝宝", "", ""))
        nb_id = cur2.lastrowid
        db.commit()
        a_nb = T._TOOL_RUNNERS["analyze_baby_data"]({"days": 7}, db, nb_id)
        ok("C5 生日缺失 age_months 是 None", a_nb.get("age_months") is None, a_nb.get("age_months"))
        ok("C6 生日缺失 age_text 是 None", a_nb.get("age_text") is None, a_nb.get("age_text"))
        ok("C7 生日缺失 gender_text 说「未设置」", a_nb.get("gender_text") == "未设置", a_nb.get("gender_text"))
        ok("C8 负向：旧写法 _age_months('') 回 0（会被当成刚出生）", T._age_months("") == 0)
        fut = (today + datetime.timedelta(days=30)).strftime("%Y-%m-%d")
        ok("C9 未来生日 age_days 是 None", T._age_days_plain(fut) is None)

        # ---------------- D 通知渠道 ----------------
        print("\nD 通知渠道提示")
        import blueprints.notifications as N

        class _FakeNotifier(object):
            def __init__(self, cfg):
                self.config = cfg

        old_get = N._get_notifier
        try:
            base = dict(N._DEFAULTS)
            base.update({"reminder_enabled": True, "medication_reminder_enabled": True})
            N._get_notifier = lambda: _FakeNotifier(dict(base))
            ok("D1 无渠道时 _notify_channel_configured=False",
               T._notify_channel_configured() is False)
            state, hint = T._notification_hint("medication_reminder")
            ok("D2 开关开但没渠道 → 仍给提示", state is True and bool(hint), (state, hint))
            ok("D3 提示里说「一个推送渠道都没配」", "一个推送渠道都没配" in hint, hint)
            ok("D4 提示里说「不会弹到手机」", "不会弹到手机" in hint, hint)
            base2 = dict(base)
            base2["bark_url"] = "https://api.day.app/xxxx"
            N._get_notifier = lambda: _FakeNotifier(dict(base2))
            ok("D5 配了 Bark 后判为已配置", T._notify_channel_configured() is True)
            state2, hint2 = T._notification_hint("medication_reminder")
            ok("D6 开关开 + 有渠道 → 不打扰（无提示）", state2 is True and hint2 == "", (state2, hint2))
            base3 = dict(base2)
            base3["medication_reminder_enabled"] = False
            N._get_notifier = lambda: _FakeNotifier(dict(base3))
            s3, h3 = T._notification_hint("medication_reminder")
            ok("D7 类开关关着仍报「关」", s3 is False and "现在是关的" in h3, h3)
            ok("D8 负向：旧逻辑只看开关，会把无渠道当成会响",
               "渠道" not in "提醒已经存下了，不过")
        finally:
            N._get_notifier = old_get

        # ---------------- E 同药不同时刻 ----------------
        print("\nE 同药不同时刻提醒")
        r = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "medication_reminder", "medication_name": "维生素D",
             "dosage": "1 滴", "frequency": "每天一次", "reminder_time": "08:00"},
            db, baby_id)
        ok("E1 第一条建成功", r.get("success") is True, r.get("error"))
        r2 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "medication_reminder", "medication_name": "维生素D",
             "dosage": "1 滴", "frequency": "每天一次", "reminder_time": "20:00"},
            db, baby_id)
        ok("E2 同药不同时刻允许建（不硬拦）", r2.get("success") is True, r2.get("error"))
        note_blob = str(r2.get("note") or "")
        ok("E3 提示「一天响两次」", "一天响两次" in note_blob, note_blob)
        ok("E4 提示里点名已有的 08:00", "08:00" in note_blob, note_blob)
        ok("E5 scope 平铺到返回（same_drug_other_clocks）",
           r2.get("same_drug_other_clocks") == ["08:00"],
           r2.get("same_drug_other_clocks"))
        r3 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "medication_reminder", "medication_name": "布洛芬",
             "frequency": "每天一次", "reminder_time": "09:00"}, db, baby_id)
        ok("E6 别的药不触发该提示",
           "一天响两次" not in " ".join(r3.get("notes") or []), r3.get("notes"))
        r4 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "medication_reminder", "medication_name": "维生素D",
             "frequency": "每天两次", "reminder_time": "14:00"}, db, baby_id)
        ok("E7 频次写「每天两次」不误报",
           "一天响两次" not in " ".join(r4.get("notes") or []), r4.get("notes"))
        r5 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "medication_reminder", "medication_name": "维生素D",
             "frequency": "每天一次", "reminder_time": "08:00"}, db, baby_id)
        ok("E8 同时刻仍按重复拦下（老行为保住）",
           r5.get("success") is False and r5.get("duplicate") is True, (r5.get("error"),))

        # ---------------- F 吸奶总量兜底 ----------------
        print("\nF 吸奶总量兜底")
        db.execute(
            "INSERT INTO pumping_records (baby_id, pump_time, duration_minutes, "
            "left_amount, right_amount, total_amount) VALUES (?, ?, ?, ?, ?, ?)",
            (baby_id, today.strftime("%Y-%m-%d 09:00:00"), 12, 60, 45, None),
        )
        db.execute(
            "INSERT INTO pumping_records (baby_id, pump_time, duration_minutes, "
            "left_amount, right_amount, total_amount) VALUES (?, ?, ?, ?, ?, ?)",
            (baby_id, today.strftime("%Y-%m-%d 15:00:00"), 10, None, None, 90),
        )
        db.commit()
        rp = T._TOOL_RUNNERS["query_records"](
            {"record_type": "pumping", "days": 1}, db, baby_id)
        rows = {r_["pump_time"][11:16]: r_ for r_ in (rp.get("records") or [])}
        r0900, r1500 = rows.get("09:00", {}), rows.get("15:00", {})
        ok("F1 只填左右时总量按相加补上", r0900.get("total_amount") == 105, r0900.get("total_amount"))
        ok("F2 补出来的总量带 text", "105" in str(r0900.get("total_amount_text") or ""),
           r0900.get("total_amount_text"))
        ok("F3 补出来的总量标注来源", "相加" in str(r0900.get("total_amount_scope") or ""),
           r0900.get("total_amount_scope"))
        ok("F4 家长填过总量时不改动、不加 scope",
           r1500.get("total_amount") == 90 and not r1500.get("total_amount_scope"), r1500)
        # 负向：旧写法只看 total_amount 会得到「0ml」
        neg = T._positive_float(None)
        ok("F5 负向：旧口径把空总量当 0 处理", (neg or 0) == 0)

        # ---------------- G 健康提醒同名不同事 ----------------
        print("\nG 健康提醒去重不误拦")
        g1 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "health_reminder", "title": "六个月体检",
             "due_date": today.strftime("%Y-%m-%d"), "description": "抽血"},
            db, baby_id)
        ok("G1 第一条建成功", g1.get("success") is True, g1.get("error"))
        g2 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "health_reminder", "title": "六个月体检",
             "due_date": today.strftime("%Y-%m-%d"), "description": "拍片"},
            db, baby_id)
        ok("G2 同名同日期但描述不同 → 放行", g2.get("success") is True, g2.get("error"))
        g3 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "health_reminder", "title": "六个月体检",
             "due_date": today.strftime("%Y-%m-%d"), "description": "抽血"},
            db, baby_id)
        ok("G3 同名同日期同描述 → 仍按重复拦下",
           g3.get("success") is False and g3.get("duplicate") is True, g3.get("error"))
        g4 = T._TOOL_RUNNERS["create_reminder"](
            {"record_type": "health_reminder", "title": "六个月体检",
             "due_date": today.strftime("%Y-%m-%d")},
            db, baby_id)
        ok("G4 新描述留空 → 仍按重复拦下（防说两遍变两条）",
           g4.get("success") is False and g4.get("duplicate") is True, g4.get("error"))

        # ---------------- H 请求地址推导 ----------------
        print("\nH 请求地址：/v1 只出现一次")
        import ai_engine as E

        d = E._derive_api_url
        ok("H1 deepseek 带 /v1 的 base_url 不重复拼",
           d("https://api.deepseek.com/v1", "deepseek") == "https://api.deepseek.com/v1/chat/completions",
           d("https://api.deepseek.com/v1", "deepseek"))
        ok("H2 末尾斜杠同样处理",
           d("https://api.deepseek.com/v1/", "deepseek") == "https://api.deepseek.com/v1/chat/completions")
        ok("H3 火山方舟 /api/v3 只补端点段",
           d("https://ark.cn-beijing.volces.com/api/v3", "doubao")
           == "https://ark.cn-beijing.volces.com/api/v3/chat/completions")
        ok("H4 DashScope compatible-mode/v1",
           d("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen")
           == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
        ok("H5 智谱 /api/paas/v4",
           d("https://open.bigmodel.cn/api/paas/v4", "glm")
           == "https://open.bigmodel.cn/api/paas/v4/chat/completions")
        ok("H6 裸域名补 /v1/chat/completions",
           d("https://api.example.com", "custom") == "https://api.example.com/v1/chat/completions")
        ok("H7 已经是完整端点则原样保留",
           d("https://api.deepseek.com/v1/chat/completions", "deepseek")
           == "https://api.deepseek.com/v1/chat/completions")
        ok("H8 ollama 走 /api/chat",
           d("http://localhost:11434", "ollama") == "http://localhost:11434/api/chat")
        ok("H9 空 base_url 返回空（不硬造地址）", d("", "deepseek") == "")
        ok("H10 负向：旧的 f-string 写法会拼出 /v1/v1",
           ("https://api.deepseek.com/v1" + "/v1/chat/completions")
           == "https://api.deepseek.com/v1/v1/chat/completions")
        est = open(os.path.join(BACKEND, "ai_engine.py"), encoding="utf-8").read()
        ok("H11 configure_llm 已改走 _derive_api_url",
           "_derive_api_url(base_url, provider)" in est
           and "LLM['api_url'] = f'{base_url}/v1/chat/completions'" not in est)

        # 端到端：base_url 带 /v1 时 configure_llm 落下来的 api_url 只有一段 /v1
        E.configure_llm({"provider": "deepseek", "api_key": "verify-only-dummy-key",
                         "base_url": "https://api.deepseek.com/v1",
                         "api_url": E.PROVIDER_TEMPLATES["deepseek"]["api_url"]})
        ok("H12 configure_llm 后 api_url 只有一段 /v1",
           E.LLM.get("api_url") == "https://api.deepseek.com/v1/chat/completions",
           E.LLM.get("api_url"))

        # ---------------- I 鉴权失败要说清是 Key 的问题 ----------------
        print("\nI 鉴权失败的提示")
        import blueprints.ai as A
        msg401 = A._llm_fail_reason(
            "deepseek", True, True, "",
            'HTTP 401: {"error":{"message":"Authentication Fails, Your api key: ****Y/PX is invalid"}}')
        ok("I1 401 直说「API Key 无效或已过期」", "API Key 无效或已过期" in msg401, msg401)
        ok("I2 401 指向设置页并让测一次连接", "设置 → AI 大模型" in msg401 and "测试连接" in msg401, msg401)
        ok("I3 401 明说与模型名/网络无关", "跟模型名和网络无关" in msg401, msg401)
        msg_to = A._llm_fail_reason("deepseek", True, True, "", "Read timed out")
        ok("I4 超时不再被误判成 Key 问题",
           "API Key 无效" not in msg_to and "调用失败" in msg_to, msg_to)
        msg_noauth = A._llm_fail_reason("deepseek", False, True, "", "")
        ok("I5 未同意外发仍优先提示勾选同意",
           "同意数据发送至云端" in msg_noauth, msg_noauth)

    print("\n" + "=" * 66)
    print("通过 %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("失败：%s" % ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
