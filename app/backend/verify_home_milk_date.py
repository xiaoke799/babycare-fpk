#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：首页奶量卡必须跟着顶部所选日期走（历史数据顶着「今日」= 静默误导）。

背景（2026-12-25）：
    首页顶部有日期条（今天 / 昨天 / 任选一天），选到过去某天时概览三卡会重算，
    但奶量卡从来不动：标题还是「今日奶量」，数字还是今天的，参考区间还是今天的
    月龄档。等于在一份历史日期下面摆今天的结论 —— 6 月龄那天的记录拿 1 岁后的
    参考区间去比，家长只会得出「那天奶量严重不足」的错误结论。
    修法：后端新增 /api/babies/<id>/milk-target?date=YYYY-MM-DD（与 dashboard 的
    milk_target 共用 _milk_target_payload），月龄/日龄/体重一律按那一天算；
    前端回看态带 date 请求，标题换成「8月15日奶量」，收起「调整」，说明弹窗的
    「今日统计」改称「当日统计」。

判据：
  ① 静态：首页奶量卡标题是独立节点（#homeMilkTitleText），标题由 milkCardTitle()
     按日期生成；回看分支必须带 date 请奶量数据并把 date 传给渲染函数；回看态
     隐藏「调整」（只读视图不许改当前目标）；说明弹窗统计块带 id 可改称谓。
  ② 动态正向：同一宝宝今天 100ml、30 天前 500ml + 200g 辅食，
     ?date=<30天前> 必须得 500（既不是今天的 100，也没把 200g 当毫升）；
  ③ 动态正向：参考区间按**那天的月龄**取档（4 月龄 800–900 vs 今天 8 月龄 700–800），
     两边必须不等，证明不是"照抄今天"；
  ④ 动态一致性：不带 date 的 /milk-target 与 dashboard.milk_target 同日同值（同源）；
  ⑤ 动态负向：date 早于生日 → data 为 null（整块隐藏，不硬编）；非法日期 400；
     宝宝不存在 404；
  ⑥ 静态负向对照：把回看分支的 date 传参抹掉后，审计函数必须报红（判据非恒真）。

跑法（必须 venv）：
  python app/backend/verify_home_milk_date.py
"""
from __future__ import annotations

import datetime
import os
import re
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
FRONTEND = os.path.join(ROOT, 'app', 'frontend')

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

# 🔴 DB 隔离必须在 import server 之前设
TMP = tempfile.mkdtemp(prefix="babycare_milkdate_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402
import growth_utils  # noqa: E402
from ai_engine import infant_milk_band  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()

client = app.test_client()
with client.session_transaction() as sess:
    sess["authenticated"] = True
    sess["is_admin"] = True
    sess["user_id"] = 1

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


def audit_frontend(idx: str, js: str) -> list[str]:
    """审计首页奶量卡的日期跟随。返回问题列表（空 = 通过）。

    只认「行为」不认注释：滑窗能对上注释里的旧写法就等于没修，
    所以每条判据都要求在调用语句上命中，而不是在文件里出现过某个词。
    """
    bad = []
    if 'id="homeMilkTitleText"' not in idx:
        bad.append('index.html: 奶量卡标题没有独立节点 #homeMilkTitleText')
    if 'milkInfoTodayLabel' not in idx:
        bad.append('index.html: 说明弹窗「今日统计」标签没有 id，回看态改不了称谓')

    if not re.search(r"function\s+milkCardTitle\s*\(\s*dateStr\s*\)", js):
        bad.append('app.js: 缺 milkCardTitle(dateStr)，标题不随日期变')
    if not re.search(r"setText\(\s*'homeMilkTitleText'\s*,\s*milkCardTitle\(", js):
        bad.append('app.js: 标题没有走 milkCardTitle()')

    # 回看分支：必须请求带 date 的奶量接口
    if not re.search(r"/milk-target\?date=\$\{\s*encodeURIComponent\(\s*dateStr\s*\)\s*\}", js):
        bad.append('app.js: 回看分支没有按 date 请求 /milk-target')
    # 回看分支：必须把 date 传给渲染函数（否则标题/状态又退回「今日」）
    if not re.search(r"renderHomeMilkTarget\(\s*mt\s*,\s*\{\s*date:\s*dateStr\s*\}\s*\)", js):
        bad.append('app.js: 回看分支没有把 date 传给 renderHomeMilkTarget')
    # 只读视图不许出现「调整」：回看态必须收起来
    if not re.search(r"editBtn\.style\.display\s*=\s*isPast\s*\?", js):
        bad.append('app.js: 回看态没有收起「调整」按钮')
    # 回看空日不能写「待记录」
    if '无记录' not in js:
        bad.append('app.js: 回看态空日没有「无记录」文案')
    return bad


print('=== ① 静态：标题/请求/只读态三处都要跟着日期走 ===')
idx_src = read(os.path.join(FRONTEND, 'index.html'))
js_src = read(os.path.join(FRONTEND, 'js', 'app.js'))
problems = audit_frontend(idx_src, js_src)
chk(not problems, '前端回看分支完整跟随日期', problems[:4])
chk('function renderHomeMilkTarget(mt, opts)' in js_src,
    '渲染函数接受 opts（日期上下文）')

print()
print('=== ② 动态：只看所选那一天的奶量 ===')
from utils import get_db  # noqa: E402

today = datetime.date.today()
past = today - datetime.timedelta(days=30)
# 今天 8 月龄、30 天前 7 月龄；再造一个"4 月龄时"的对照日
birthday = growth_utils.add_calendar_months(today, -8)
birthday_str = birthday.strftime('%Y-%m-%d')

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday) VALUES (?, ?)", ('日期奶量宝宝', birthday_str))
    baby_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    rows = [
        (f'{today.strftime("%Y-%m-%d")} 08:00:00', 'bottle', 100, '今天 100ml'),
        (f'{past.strftime("%Y-%m-%d")} 07:00:00', 'bottle', 300, '那天 300ml'),
        (f'{past.strftime("%Y-%m-%d")} 15:00:00', 'bottle_breast', 200, '那天 200ml'),
        (f'{past.strftime("%Y-%m-%d")} 12:00:00', 'solid', 200, '辅食 200g'),
    ]
    for st, ft, amt, note in rows:
        db.execute(
            "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount, note)"
            " VALUES (?,?,?,?,?)", (baby_id, st, ft, amt, note))
    db.commit()

past_str = past.strftime('%Y-%m-%d')
r = client.get(f'/api/babies/{baby_id}/milk-target?date={past_str}')
chk(r.status_code == 200, 'GET /milk-target?date 200', r.status_code)
body = r.get_json() or {}
payload = body.get('data') or {}
chk(body.get('date') == past_str, '返回体回显请求日期', body.get('date'))
chk(payload.get('today_amount') == 500, '那天奶量 = 500（不是今天的 100）', payload.get('today_amount'))
chk(payload.get('today_count') == 2, '那天奶量条数 = 2（辅食不算）', payload.get('today_count'))
chk(payload.get('date') == past_str, 'payload.date = 请求日期', payload.get('date'))

print()
print('=== ③ 动态：参考区间按那天的月龄取档，不是照抄今天 ===')
r_today = client.get(f'/api/babies/{baby_id}/milk-target')
p_today = (r_today.get_json() or {}).get('data') or {}
band_7 = infant_milk_band(7)
band_8 = infant_milk_band(8)
chk(p_today.get('min_ml') == band_8['low'] and p_today.get('max_ml') == band_8['high'],
    f'今天（8 月龄）区间 {band_8["low"]}–{band_8["high"]}',
    (p_today.get('min_ml'), p_today.get('max_ml')))
chk(payload.get('min_ml') == band_7['low'] and payload.get('max_ml') == band_7['high'],
    f'30 天前（7 月龄）区间 {band_7["low"]}–{band_7["high"]}',
    (payload.get('min_ml'), payload.get('max_ml')))
chk(payload.get('min_ml') != p_today.get('min_ml'),
    '两天的参考下限不同（证明按 as_of 月龄估，不是复制今天）',
    (payload.get('min_ml'), p_today.get('min_ml')))

# 跨年龄段：4 月龄那天必须落 3–5 月龄档（800–900），不能被今天 8 月龄档覆盖
four_ago = growth_utils.add_calendar_months(today, -4).strftime('%Y-%m-%d')
r_four = client.get(f'/api/babies/{baby_id}/milk-target?date={four_ago}')
p_four = (r_four.get_json() or {}).get('data') or {}
band_4 = infant_milk_band(4)
chk(p_four.get('min_ml') == band_4['low'] and p_four.get('max_ml') == band_4['high'],
    f'4 月龄那天区间 {band_4["low"]}–{band_4["high"]}（跨档正确）',
    (p_four.get('min_ml'), p_four.get('max_ml')))
chk(p_four.get('today_amount') == 0, '4 月龄那天无记录 → 奶量 0', p_four.get('today_amount'))

print()
print('=== ④ 动态一致性：不带 date 时与 dashboard.milk_target 同源同值 ===')
dash = (client.get(f'/api/babies/{baby_id}/dashboard').get_json() or {}).get('data') or {}
mt = dash.get('milk_target') or {}
chk(mt.get('today_amount') == p_today.get('today_amount') == 100,
    'dashboard 与 /milk-target 今天的奶量一致（都是 100）',
    (mt.get('today_amount'), p_today.get('today_amount')))
chk(mt.get('min_ml') == p_today.get('min_ml') and mt.get('max_ml') == p_today.get('max_ml'),
    '两个接口的参考区间一致（同源，不走岔）',
    ((mt.get('min_ml'), mt.get('max_ml')), (p_today.get('min_ml'), p_today.get('max_ml'))))

print()
print('=== ⑤ 动态负向：早于生日 / 非法日期 / 宝宝不存在 ===')
before_birth = (birthday - datetime.timedelta(days=1)).strftime('%Y-%m-%d')
r_before = client.get(f'/api/babies/{baby_id}/milk-target?date={before_birth}')
chk(r_before.status_code == 200 and (r_before.get_json() or {}).get('data') is None,
    '早于生日的日期 → data 为 null（整块隐藏，不硬编）', r_before.get_json())
r_bad = client.get(f'/api/babies/{baby_id}/milk-target?date=2026-13-99')
chk(r_bad.status_code == 400, '非法日期 → 400', r_bad.status_code)
r_404 = client.get('/api/babies/999999/milk-target?date=' + past_str)
chk(r_404.status_code == 404, '宝宝不存在 → 404', r_404.status_code)

print()
print('=== ⑥ 静态负向对照：抹掉 date 传参后审计必须报红 ===')
mutated = js_src.replace('renderHomeMilkTarget(mt, { date: dateStr })', 'renderHomeMilkTarget(mt)')
mutated = mutated.replace('?date=${encodeURIComponent(dateStr)}', '')
bad_after = audit_frontend(idx_src, mutated)
chk(len(bad_after) >= 2, '抹掉日期上下文后审计转红（判据非恒真）', bad_after)
chk(not audit_frontend(idx_src, js_src), '原源码审计 0 条（对照成立）',
    audit_frontend(idx_src, js_src)[:3])

print()
if fails:
    print(f'FAIL: {len(fails)} 项')
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
