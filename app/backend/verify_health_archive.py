#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
健康档案离线体检：不启服务、不碰真实数据库。

用 init_db() + _run_migrations() 建一个和线上同构的临时库（两步都要跑，
少跑迁移会漏列），塞入有代表性的数据，再逐个打所有 /api/health/* 接口，
记录 5xx / 异常 / 关键字段缺失。

空库冒烟只能验证「路由通不通」，验证不了「有数据时算得对不对」——
本脚本专门补这一块。

跑法：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe verify_health_archive.py
"""

import os
import sys
import tempfile
import datetime
import sqlite3

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

# DB_PATH 由环境变量决定（constants.py 里读 BABYCARE_DB_PATH），
# DATA_DIR 默认是 /var/apps/... 在 Windows 上不存在，所以两个都要在 import 前指定好。
TMP_DIR = tempfile.mkdtemp(prefix="babycare_health_verify_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB

# Windows 没有 fcntl，先打桩再 import server
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server

_passed = 0
_failed = 0


def check(name, cond, extra=""):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  [OK]   {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f"  -> {extra}" if extra else ""))


print("\n=== 0. 建库（init_db + 迁移，两步缺一不可）===")
server.init_db()
try:
    server._run_migrations()
except Exception as e:
    print(f"  [警告] 迁移抛异常（继续）：{e}")
check("临时库建好了", os.path.exists(TMP_DB))

TODAY = datetime.date.today().strftime("%Y-%m-%d")
WEEK_AGO = (datetime.date.today() - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
BIRTH = (datetime.date.today() - datetime.timedelta(days=200)).strftime("%Y-%m-%d")

conn = sqlite3.connect(TMP_DB)
conn.execute(
    "INSERT INTO babies (id, name, birthday, gender) VALUES (1, '体检宝宝', ?, 'boy')",
    (BIRTH,),
)

# 体检记录
conn.execute(
    """INSERT INTO health_records (baby_id, record_date, record_type, title, height, weight, doctor, hospital, note)
       VALUES (1, ?, 'routine', '常规体检', 68.5, 8.2, ?, ?, ?)""",
    (TODAY, "张医生", "市妇幼", "发育良好"),
)
conn.execute(
    """INSERT INTO health_records (baby_id, record_date, record_type, title, temperature, symptom, medication)
       VALUES (1, ?, 'fever', '发烧', 38.6, '咳嗽流涕', '布洛芬')""",
    (WEEK_AGO,),
)
# 成长记录（给生长曲线用）
for d, w, h in ((WEEK_AGO, 8.0, 67.0), (TODAY, 8.2, 68.5)):
    conn.execute(
        "INSERT INTO growth_records (baby_id, record_date, weight, height) VALUES (1, ?, ?, ?)",
        (d, w, h),
    )
# 里程碑（健康档案那张表：milestone_details，注意不是成长页的 milestones）
conn.execute(
    """INSERT INTO milestone_details (baby_id, milestone_code, milestone_name, category, achieved_date, status)
       VALUES (1, 'motor_roll_over', '会翻身', 'motor', ?, 'achieved')""",
    (WEEK_AGO,),
)
# 筛查
conn.execute(
    """INSERT INTO screenings (baby_id, screening_type, screening_date, result_status, result_summary, hospital, doctor)
       VALUES (1, 'hearing_筛查', ?, 'normal', '双耳通过', '市妇幼', '李医生')""",
    (TODAY,),
)
# 过敏
conn.execute(
    """INSERT INTO allergy_history (baby_id, allergen_type, allergen_name, severity_level, status, first_occurrence_date)
       VALUES (1, 'food', '牛奶蛋白', 'moderate', 'active', ?)""",
    (WEEK_AGO,),
)
# 指标（指标是「一行一个指标」的窄表，不是一行一次体检）
for nm, code, val, unit in (("身高", "height", 68.5, "cm"), ("体重", "weight", 8.2, "kg")):
    conn.execute(
        """INSERT INTO health_indicators (baby_id, indicator_name, indicator_code, value, unit, record_date)
           VALUES (1, ?, ?, ?, ?, ?)""",
        (nm, code, val, unit, TODAY),
    )
# 提醒
conn.execute(
    """INSERT INTO health_reminders (baby_id, reminder_type, title, due_date, is_completed)
       VALUES (1, 'checkup', '下次体检', ?, 0)""",
    (TODAY,),
)
# 喂养摘要（按月份汇总）
conn.execute(
    """INSERT INTO feeding_summary (baby_id, record_month, feeding_type, avg_daily_ml, feeding_frequency)
       VALUES (1, ?, 'mixed', 720, 8)""",
    (TODAY[:7],),
)
# 疫苗（vaccine_details）
conn.execute(
    """INSERT INTO vaccine_details (baby_id, vaccine_name, dose_number, scheduled_date, status)
       VALUES (1, '乙肝疫苗', 1, ?, 'completed')""",
    (WEEK_AGO,),
)
conn.commit()
conn.close()

app = server.app
app.config["TESTING"] = True
client = app.test_client()
BABY = 1

# 接口都要登录。网关身份头需要 request.gateway_trusted（由前缀中间件打标），
# 测试里直接走 session 更省事 —— 会话登录恒为管理员，与生产同权限。
with client.session_transaction() as sess:
    sess["authenticated"] = True
_probe = client.get(f"/api/health/summary/{BABY}")
if _probe.status_code == 401:
    print("  [FAIL] 会话认证没生效，后续断言会全是假阴性")
else:
    print("  [OK]   已登录（session 认证生效）")

print("\n=== 1. 各 Tab 的 GET 接口（有数据时）===")
GET_ENDPOINTS = [
    ("概览", f"/api/health/summary/{BABY}"),
    ("体检记录", f"/api/health/records/{BABY}"),
    ("趋势", f"/api/health/trend/{BABY}?metric=weight"),
    ("指标", f"/api/health/indicators/{BABY}"),
    ("里程碑", f"/api/health/milestones/{BABY}"),
    ("筛查", f"/api/health/screenings/{BABY}"),
    ("过敏", f"/api/health/allergies/{BABY}"),
    ("喂养摘要", f"/api/health/feeding_summary/{BABY}"),
    ("提醒", f"/api/health/reminders/{BABY}"),
    ("健康疫苗", f"/api/health/vaccines/{BABY}"),
    ("疫苗计划", f"/api/health/vaccine/schedule/{BABY}"),
    ("疫苗计划(旧路径别名)", f"/api/health/vaccines/schedule/{BABY}"),
    ("自费疫苗", "/api/health/vaccine/paid"),
    ("时间线", f"/api/health/timeline/{BABY}"),
    ("生长百分位", f"/api/health/growth/percentile/{BABY}"),
    ("生长速度", f"/api/health/growth/velocity/{BABY}"),
    ("独立页疫苗列表", f"/api/babies/{BABY}/vaccines"),
    ("独立页疫苗状态", f"/api/babies/{BABY}/vaccines/status"),
    ("独立页疫苗时间线", f"/api/babies/{BABY}/vaccines/timeline"),
    ("独立页疫苗统计", f"/api/babies/{BABY}/vaccines/stats"),
    ("独立页疫苗导出", f"/api/babies/{BABY}/vaccines/export"),
]
for name, url in GET_ENDPOINTS:
    try:
        r = client.get(url)
    except Exception as e:
        check(f"{name} GET 不抛异常", False, repr(e))
        continue
    ok = r.status_code < 500
    detail = f"HTTP {r.status_code}"
    if r.status_code >= 500:
        try:
            detail += " " + (r.get_json() or {}).get("message", "")[:80]
        except Exception:
            detail += " " + r.get_data(as_text=True)[:80]
    check(f"{name} GET 返回 200/4xx", ok, detail)

print("\n=== 2. 概览必须真的汇总出数据 ===")
r = client.get(f"/api/health/summary/{BABY}").get_json()
s = r.get("summary") or r.get("data") or {}
check("体检次数 >= 1（不是 0）", (s.get("checkup_count") or 0) >= 1, s.get("checkup_count"))
check("有最新身高", bool(s.get("latest_height") or s.get("latestHeight")),
      s.get("latest_height") or s.get("latestHeight"))
check("有最新体重", bool(s.get("latest_weight") or s.get("latestWeight")),
      s.get("latest_weight") or s.get("latestWeight"))
check("有疫苗完成/总数", s.get("vaccine_total") is not None,
      (s.get("vaccine_completed"), s.get("vaccine_total")))
check("有待办提醒", s.get("pending_reminders") is not None, s.get("pending_reminders"))

print("\n=== 2b. 接口返回键统一（都必须有 data）===")
for name, url in (
    ("体检记录", f"/api/health/records/{BABY}"),
    ("指标", f"/api/health/indicators/{BABY}"),
    ("里程碑", f"/api/health/milestones/{BABY}"),
    ("筛查", f"/api/health/screenings/{BABY}"),
    ("过敏", f"/api/health/allergies/{BABY}"),
    ("提醒", f"/api/health/reminders/{BABY}"),
    ("喂养摘要", f"/api/health/feeding_summary/{BABY}"),
    ("健康疫苗", f"/api/health/vaccines/{BABY}"),
    ("自费疫苗", "/api/health/vaccine/paid"),
):
    body = client.get(url).get_json() or {}
    check(f"{name} 返回体带 data 键", "data" in body, list(body.keys()))

print("\n=== 3. 两套疫苗 API 返回一致（同一个 baby、同一张表）===")
a = client.get(f"/api/health/vaccines/{BABY}").get_json()
b = client.get(f"/api/babies/{BABY}/vaccines").get_json()


def n_vaccines(payload):
    d = payload.get("data") or payload.get("vaccines") or []
    return len(d) if isinstance(d, list) else -1


na, nb = n_vaccines(a), n_vaccines(b)
check("两套接口都返回 success", a.get("success") and b.get("success"), (a.get("success"), b.get("success")))
check("两套接口记录数一致（同源）", na == nb and na >= 1, (na, nb))

print("\n=== 4. 体检记录：时间与类型 ===")
r = client.get(f"/api/health/records/{BABY}").get_json()
recs = r.get("data") or r.get("records") or []
check("返回 2 条（体检 + 发烧）", len(recs) == 2, f"{len(recs)} 条：{[x.get('record_type') for x in recs]}")
types = {x.get("record_type") for x in recs}
check("类型含 routine 与 fever", types == {"routine", "fever"}, types)
if recs:
    t0 = recs[0].get("record_date") or ""
    check("时间格式是 'YYYY-MM-DD HH:MM:SS' 风格（无 T）", "T" not in t0, t0)
    check("按日期倒序（今天在前）",
          t0 >= (recs[-1].get("record_date") or ""), [x.get("record_date") for x in recs])
else:
    check("至少要有记录才测得了排序", False, "列表为空")

print("\n=== 5. 编辑必须是「部分更新」，别把别的字段抹掉 ===")
before = recs[0]
rid = before.get("id")
put = client.put(
    f"/api/health/records/detail/{rid}",
    json={"note": "只改备注"},
).get_json()
check("PUT 成功", put.get("success"), put)
after_row = None
c = sqlite3.connect(TMP_DB)
c.row_factory = sqlite3.Row
row = c.execute("SELECT * FROM health_records WHERE id = ?", (rid,)).fetchone()
c.close()
after_row = dict(row) if row else {}
check("备注已更新", after_row.get("note") == "只改备注", after_row.get("note"))
check("身高没被抹掉（部分更新生效）",
      after_row.get("height") == before.get("height"), (before.get("height"), after_row.get("height")))
check("体重没被抹掉",
      after_row.get("weight") == before.get("weight"), (before.get("weight"), after_row.get("weight")))
check("医生没被抹掉",
      after_row.get("doctor") == before.get("doctor"), (before.get("doctor"), after_row.get("doctor")))

print("\n=== 6. 删除不存在的记录不能假成功 ===")
d = client.delete("/api/health/records/detail/999999")
check("删不存在返回 404", d.status_code == 404, d.status_code)
d2 = client.delete("/api/health/milestones/detail/999999")
check("里程碑删不存在返回 404", d2.status_code == 404, d2.status_code)
d3 = client.delete("/api/health/allergies/detail/999999")
check("过敏删不存在返回 404", d3.status_code == 404, d3.status_code)

print("\n=== 7. 空 body / 脏 body 不能 500 ===")
for method, path in (
    ("POST", f"/api/health/records/{BABY}"),
    ("POST", f"/api/health/milestones/{BABY}"),
    ("POST", f"/api/health/allergies/{BABY}"),
    ("POST", f"/api/health/screenings/{BABY}"),
    ("POST", f"/api/health/reminders/{BABY}"),
):
    try:
        rr = client.post(path, json={})
        check(f"{path} 空 body 不 5xx", rr.status_code < 500, rr.status_code)
    except Exception as e:
        check(f"{path} 空 body 不抛异常", False, repr(e))

rr = client.post(f"/api/health/records/{BABY}", data="not json", content_type="application/json")
check("非法 JSON 不 5xx", rr.status_code < 500, rr.status_code)
rr = client.post(f"/api/health/records/{BABY}", json=[])
check("数组 body（非 dict）不 5xx", rr.status_code < 500, rr.status_code)

print("\n=== 8. 缺失宝宝不能崩 ===")
for name, url in GET_ENDPOINTS[:15]:
    url404 = url.replace(f"/{BABY}", "/9999")
    try:
        rr = client.get(url404)
        if rr.status_code >= 500:
            check(f"{name} 不存在的宝宝不 5xx", False, rr.status_code)
    except Exception as e:
        check(f"{name} 不存在的宝宝不抛异常", False, repr(e))
check("不存在的宝宝所有接口都不 5xx", True)

print("\n=== 9. 两个疫苗计划接口必须给出同一份清单（不许有第二份表）===")
# 背景：blueprints/vaccines.py 原先在函数里**内联抄了一份**国家免疫规划表，
# 与 health_records.VACCINE_SCHEDULE 并存且已经漂移（副本缺「白破疫苗」、
# 脊灰拆名、日期用「月×30.44」近似）。同一件事的医学数据有两份副本，
# 改一边漏另一边就是静默给出错数据。现统一从权威常量派生，这条断言守住它。
_r_live = client.get(f"/api/health/vaccine/schedule/{BABY}").get_json() or {}
_r_old = client.get(f"/api/health/vaccines/schedule/{BABY}").get_json() or {}
_live = [(v.get("vaccine_name"), v.get("dose")) for v in (_r_live.get("schedule") or [])]
_old = [(v.get("vaccine_name"), v.get("dose")) for v in (_r_old.get("standard") or [])]
check("旧路径接口也返回清单", len(_old) > 0, f"standard 条数 {len(_old)}")
check("两接口的疫苗清单完全一致（名称+剂次）",
      _live == _old,
      f"live {len(_live)} 条 / old {len(_old)} 条；只在一边: "
      f"{sorted(set(_live) ^ set(_old))[:4]}")
# 2025-01-01 起，百白破程序改为 2/4/6/18 月龄 + 6 周岁共 5 剂（国疾控卫免发〔2024〕20 号），
# 6 周岁白破被百白破第 5 剂替代。所以"清单里必须含白破"这条旧断言本身过期了，
# 改成更强的版本断言：按出生日期选对版本，且两版各自自洽。
import datetime as _dt
import blueprints.health_records as _hrv
_new_sched = _hrv.vaccine_schedule_for("2025-06-01")
_old_sched = _hrv.vaccine_schedule_for("2024-06-01")
_legacy_sched = _hrv.vaccine_schedule_for("2018-06-01")
check("2025 年后出生用新版程序：百白破 2/4/6/18/72 月龄共 5 剂、无白破",
      sorted(v['months'] for v in _new_sched if v['name'] == '百白破疫苗') == [2, 4, 6, 18, 72]
      and not any(v['name'] == '白破疫苗' for v in _new_sched),
      [(v['name'], v['months']) for v in _new_sched if '百白破' in v['name'] or '白破' in v['name']])
# 衔接规则（国疾控卫免发〔2024〕20 号技术方案）：2025-01-01 起未满 7 周岁、尚未种白破的，
# 6 周岁改种百白破第 5 剂。所以"2025 年前出生 → 6 周岁一定是白破"是错的口径。
check("2019–2024 年出生：基础程序仍 3/4/5/18 月龄，但 6 周岁针改百白破第 5 剂（无白破）",
      sorted(v['months'] for v in _old_sched if v['name'] == '百白破疫苗') == [3, 4, 5, 18, 72]
      and not any(v['name'] == '白破疫苗' for v in _old_sched),
      [(v['name'], v['months']) for v in _old_sched if '百白破' in v['name'] or '白破' in v['name']])
check("2019 年前出生：6 周岁仍是白破 1 剂（旧程序下已种完）",
      len([v for v in _legacy_sched if v['name'] == '百白破疫苗']) == 4
      and [v['months'] for v in _legacy_sched if v['name'] == '白破疫苗'] == [72],
      [(v['name'], v['months']) for v in _legacy_sched if '百白破' in v['name'] or '白破' in v['name']])

# 计划日必须"满月龄之后"：用 28 天/月 作保守下限，独立于 add_calendar_months 实现。
_early = []
for _b, _tbl in (("2024-01-31", _old_sched), ("2025-03-31", _new_sched)):
    _bd = _dt.date.fromisoformat(_b)
    for _v in _tbl:
        _sd = _dt.date.fromisoformat(_v['scheduled_date'])
        if _sd < _bd + _dt.timedelta(days=28 * _v['months']):
            _early.append((_v['name'], _v['months'], _v['scheduled_date']))
check("每剂计划日都不早于满月龄的保守下限（月末生日含 1/31、3/31）",
      not _early, _early[:3])
_d_live = {v.get("vaccine_name"): v.get("scheduled_date") for v in (_r_live.get("schedule") or [])}
_d_old = {v.get("vaccine_name"): v.get("scheduled_date") for v in (_r_old.get("standard") or [])}
check("两接口同一天的日期也对得上（同源同算法）",
      all(_d_live.get(k) == v for k, v in _d_old.items() if k in _d_live),
      {k: (v, _d_live.get(k)) for k, v in _d_old.items() if k in _d_live and _d_live[k] != v})

# 更关键的一条：**写路径**。前端点「生成疫苗计划」调 /api/babies/<id>/vaccines/init，
# 它用 vaccines._get_standard_vaccine_schedule() 把计划**写进 vaccine_details**。
# 若那份表与权威常量不一致，用户点完生成、再回读接口看，同一天会出现两个日期。
import inspect as _inspect
import blueprints.vaccines as _vac
import blueprints.health_records as _hr
_w = [(v['vaccine_name'], v['dose_number'], v['scheduled_days'])
      for v in _vac._get_standard_vaccine_schedule()]
_c = [(v['name'], v['dose'], v['scheduled_days']) for v in _hr.VACCINE_SCHEDULE]
check("写路径（生成计划）的疫苗表与权威常量逐条一致（名称/剂次/天数）",
      _w == _c,
      f"写路径 {len(_w)} 条 / 权威 {len(_c)} 条；差异: {sorted(set(_w) ^ set(_c))[:3]}")
_src = _inspect.getsource(_vac._get_standard_vaccine_schedule)
check("写路径 helper 是派生实现（源码引用权威常量，不再内联一份表）",
      'VACCINE_SCHEDULE' in _src and 'scheduled_age_months' not in _src,
      "仍在内联抄表（源码里出现 scheduled_age_months）")
check("vaccines.py 里已无内联疫苗表副本",
      '脊灰灭活疫苗' not in open(_vac.__file__, encoding='utf-8').read(),
      "文件里仍出现副本专有名称「脊灰灭活疫苗」")

# ===== 自费苗（二类）表：时点口径与说明书一致 =====
# 免费表的硬规矩是「months 为权威、日期只按日历月推」。自费苗此前违背了这条：
# 只存天数（60/90/120…），入口再 round(days/30) 折回月龄 —— 等于自己造了一份 ×30 的口径。
print("\n=== 自费苗表：时点口径与说明书一致 ===")
_paid = {p['name']: p for p in _hr.PAID_VACCINES}
check("每条自费苗都用 months（月龄）表态时点，doses 由 months 派生（不再天数为源）",
      all(p.get('months') for p in _hr.PAID_VACCINES)
      and all(list(p['doses']) == [m * 30 for m in p['months']] for p in _hr.PAID_VACCINES),
      [(p['name'], p.get('months'), p.get('doses')) for p in _hr.PAID_VACCINES])
check("十三价肺炎按说明书 2/4/6 月龄基础 3 剂 + 12 月龄加强（不是 3/4/5）",
      _paid['十三价肺炎疫苗']['months'] == [2, 4, 6, 12],
      _paid['十三价肺炎疫苗']['months'])
check("水痘疫苗 12/36 月龄（中国疾控：第 2 剂 3 周岁），note 不再写「1岁+4岁」",
      _paid['水痘疫苗']['months'] == [12, 36]
      and '3 周岁' in _paid['水痘疫苗']['note']
      and '1岁+4岁' not in _paid['水痘疫苗']['note'],
      (_paid['水痘疫苗']['months'], _paid['水痘疫苗']['note']))
check("Hib 2/4/6 月龄基础 + 18 月龄加强，与 note 自洽",
      _paid['Hib疫苗']['months'] == [2, 4, 6, 18] and '2/4/6' in _paid['Hib疫苗']['note'],
      (_paid['Hib疫苗']['months'], _paid['Hib疫苗']['note']))
check("流感疫苗 note 标明 6 月龄~8 岁首次接种需 2 剂",
      '2 剂' in _paid['流感疫苗']['note'], _paid['流感疫苗']['note'])
import growth_utils as _gu
_bd = _dt.date(2025, 1, 31)
check("自费苗计划日仍按日历月推（1/31 出生满 2 月龄 = 3/31，而不是 +60 天 = 4/1）",
      _gu.add_calendar_months(_bd, 2) == _dt.date(2025, 3, 31)
      and _bd + _dt.timedelta(days=60) == _dt.date(2025, 4, 1),
      (_gu.add_calendar_months(_bd, 2), _bd + _dt.timedelta(days=60)))

# ---------------------------------------------------------------------------
# 概览的「是否发热」：is_fever 为空时原来写死 38.0，与写入侧的部位阈值脱节
print("\n=== 概览 has_fever 按测量部位判（不写死 38.0）===")
from blueprints.health import FEVER_THRESHOLDS as _FT2  # noqa: E402


def _put_temp(temp, method, is_fever="NULL"):
    """插一条体温；is_fever 给 NULL 是为了走「库里没有标记就现算」那条路。"""
    _c = sqlite3.connect(TMP_DB)
    _c.execute(
        "INSERT INTO temperature_records (baby_id, temperature, measure_time,"
        " measure_method, is_fever) VALUES (?,?,?,?,%s)" % is_fever,
        (BABY, temp, TODAY + " 09:00:00", method),
    )
    _c.commit()
    _c.close()


def _summary_fever():
    return (client.get(f"/api/health/summary/{BABY}").get_json() or {}).get("summary", {})


_put_temp(37.6, "armpit")
_s = _summary_fever()
check("37.6℃ 腋温、is_fever 为空 → 概览判发热（旧代码按 38.0 会判「不发热」）",
      _s.get("has_fever") is True,
      _s.get("has_fever"))
check("概览同时回传原始体温与部位，能对上号",
      _s.get("latest_temperature") == 37.6, _s.get("latest_temperature"))

_put_temp(37.6, "ear")
_s = _summary_fever()
check("37.6℃ 耳温（阈值 38.0）→ 概览判不发热（同值换部位结论就该变）",
      _s.get("has_fever") is False, _s.get("has_fever"))

_put_temp(38.1, "ear")
_s = _summary_fever()
check("38.1℃ 耳温 → 概览判发热", _s.get("has_fever") is True, _s.get("has_fever"))

_put_temp(37.9, "oral")
_s = _summary_fever()
check("37.9℃ 口温（阈值 37.8）→ 概览判发热", _s.get("has_fever") is True,
      _s.get("has_fever"))

# 库里已经有标记时以标记为准（不能因为现算逻辑改了就把写入侧的结论推翻）
_put_temp(36.5, "armpit", "1")
_s = _summary_fever()
check("is_fever=1 的 36.5℃ 记录仍按库里的标记判发热（现算只兜底，不覆盖标记）",
      _s.get("has_fever") is True, _s.get("has_fever"))

check("部位阈值仍是 2016 指南那四个值",
      _FT2 == {"armpit": 37.5, "ear": 38.0, "oral": 37.8, "rectal": 38.0}, _FT2)

print("\n" + "=" * 46)
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 46)

try:
    os.remove(TMP_DB)
except OSError:
    pass

sys.exit(1 if _failed else 0)
