#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：「奶量(ml)」统计不得把辅食克数混进来（量纲污染类静默缺陷）。

背景（2026-12-14）：
    feeding_records.amount 一列存两种量纲：奶量(ml) 与 辅食(g)。
    早期多处 `SUM(amount)` 不分类型，导致：
      · 首页「今日奶量目标」进度虚高（辅食克数被当毫升加分）；
      · today-summary 的 feeding_ml、喂奶趋势图（tooltip 写「共 X ml」）虚高；
      · 周期报告 feeding_ml / 逐日 feeding_ml 虚高；
      · 月汇总 feeding_summary.avg_daily_ml（单位就是 ml）被写成含克数的值 —— 落库污染。
    修法：所有「以 ml 计量」的聚合只取按毫升记录的类型
          （MILK_TYPES_SQL = breast/bottle/bottle_breast/mixed），
          计数类（次数/活跃天数）保持统计全部喂养记录。

判据：
  ① 静态审计：任何对 feeding_records 求 SUM/AVG(amount) 的语句，同一个调用内必须出现
     `feeding_type IN (`（含 CASE WHEN 同款）或 `GROUP BY feeding_type`（按类型分组=安全）；
  ② 动态正向：临时库播 bottle 100ml + bottle_breast 50ml + solid 200g，
     today-summary / dashboard / 周期报告 / 月汇总 的奶量必须都是 150（不是 350）；
  ③ 动态对照：同一份数据用「不加类型过滤」的 SQL 直接查，必须得到 350
     （证明污染是真实差值，判据不是空转）；
  ④ 静态负向对照：把源码里的类型过滤抹掉后重新审计，必须报出问题（证明判据非恒真）。

跑法（必须 venv）：
  python \\
      app/backend/verify_milk_amount_units.py
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
BP = os.path.join(HERE, 'blueprints')

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

# 🔴 DB 隔离必须在 import server 之前设
TMP = tempfile.mkdtemp(prefix="babycare_milkunits_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()  # 两步都要跑，否则缺列（铁律）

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


def audit_queries(src):
    """审计一份 Python 源码，返回未受保护的「奶量」聚合 [(行号, 片段)]。

    只认三种安全形态（都要求在**同一个调用表达式**内才认）：
      · feeding_type IN           —— 显式类型白名单（值为 `(` 字面量或 `{MILK_TYPES_SQL}` 模板都算）
      · GROUP BY feeding_type     —— 按类型分组，各组各算，天然不混量纲
    非 feeding_records 表（如 expense_records.amount）不在判据范围。
    """
    bad = []
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return [('<parse>', str(e))]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        seg = ast.get_source_segment(src, node) or ''
        if 'feeding_records' not in seg:
            continue
        if 'SUM(amount)' not in seg and 'AVG(amount)' not in seg:
            continue
        if 'feeding_type IN' in seg or 'GROUP BY feeding_type' in seg:
            continue
        first = seg.strip().splitlines()[0][:78]
        bad.append((getattr(node, 'lineno', '?'), first))
    return bad


print('=== ① 静态审计：feeding_records 的 SUM/AVG(amount) 必须限定量纲 ===')
targets = ['analytics.py', 'growth.py', 'health_records.py', 'feeding.py', 'babies.py']
all_bad = []
for name in targets:
    p = os.path.join(BP, name)
    if not os.path.exists(p):
        continue
    bad = audit_queries(read(p))
    all_bad.extend([(name,) + b for b in bad])
    chk(not bad, f'{name}: 无未受保护的奶量聚合', bad[:3])

print()
print('=== ② 静态判据：奶量白名单单一真值源 ===')
ana = read(os.path.join(BP, 'analytics.py'))
chk('MILK_TYPES_SQL' in ana, 'analytics 定义 MILK_TYPES_SQL 常量')
milk_in_ana = ana.count('MILK_TYPES_SQL')
chk(milk_in_ana >= 7, '奶量查询各处复用 MILK_TYPES_SQL（≥7 处引用）', milk_in_ana)
import validators  # noqa: E402
milk_set = set(getattr(validators, 'MILK_FEEDING_TYPES', set()))
chk(milk_set == {'breast', 'bottle', 'bottle_breast', 'mixed'},
    'validators.MILK_FEEDING_TYPES 正确（含瓶喂母乳、不含 solid）', milk_set)
chk('MILK_FEEDING_TYPES' in ana and 'sorted(MILK_FEEDING_TYPES)' in ana,
    'analytics 的 SQL 白名单从 validators 派生（不另抄一份）')
# SQL 白名单必须覆盖四种奶类型（拼出来的字符串里逐个出现）
sql_lit = "(" + ",".join("'%s'" % t for t in sorted(milk_set)) + ")"
chk(all(("'%s'" % t) in sql_lit for t in milk_set), 'SQL 白名单覆盖全部奶类型', sql_lit)
chk("'solid'" not in sql_lit, 'SQL 白名单不含 solid（克不是毫升）', sql_lit)

# AI 侧（文案写「总奶量 ml」）同样必须过滤
for mod, label in [('ai_engine.py', 'ai_engine'), ('ai_tools.py', 'ai_tools')]:
    src = read(os.path.join(HERE, mod))
    chk('MILK_FEEDING_TYPES' in src, f'{label}: 奶量求和按 MILK_FEEDING_TYPES 过滤')

print()
print('=== ③ 动态：播 ml + g 混合数据，各接口奶量必须是 150 ===')
today = __import__('datetime').date.today().strftime('%Y-%m-%d')
from utils import get_db  # noqa: E402

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday) VALUES (?, ?)", ('量纲宝宝', '2025-06-01'))
    baby_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    rows = [
        (f'{today} 08:00:00', 'bottle', 100, '配方奶 100ml'),
        (f'{today} 10:00:00', 'bottle_breast', 50, '瓶喂母乳 50ml'),
        (f'{today} 12:00:00', 'solid', 200, '辅食 200g'),
    ]
    for st, ft, amt, note in rows:
        db.execute(
            "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount, note)"
            " VALUES (?,?,?,?,?)", (baby_id, st, ft, amt, note))
    db.commit()

r = client.get(f'/api/babies/{baby_id}/today-summary')
data = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200, 'today-summary 200', r.status_code)
chk(data.get('feeding_ml') == 150, 'today-summary.feeding_ml = 150（不含辅食 200g）',
    data.get('feeding_ml'))

r = client.get(f'/api/babies/{baby_id}/dashboard')
d = (r.get_json() or {}).get('data') or {}
tf = d.get('today_feeding') or {}
chk(tf.get('total_amount') == 150, 'dashboard.today_feeding.total_amount = 150', tf.get('total_amount'))
mt = d.get('milk_target')
if mt:
    chk(mt.get('today_amount') == 150, '首页奶量目标 today_amount = 150（进度不虚高）',
        mt.get('today_amount'))
else:
    chk(True, '首页奶量目标为 null（未估算，跳过数值判据）')

r = client.get(f'/api/babies/{baby_id}/periodic-report?period=week')
pd = (r.get_json() or {}).get('data') or {}
cur = pd.get('current') or {}
chk(cur.get('feeding_ml') == 150, '周期报告 current.feeding_ml = 150', cur.get('feeding_ml'))
day_today = [x for x in (pd.get('daily') or []) if x.get('date') == today]
chk(bool(day_today) and day_today[0].get('feeding_ml') == 150,
    '周期报告逐日今日 feeding_ml = 150', day_today[:1])

r = client.get(f'/api/babies/{baby_id}/record-growth-correlation')
gd = (r.get_json() or {}).get('data') or {}
gfeed = gd.get('feeding_30d') or {}
chk(gfeed.get('total_amount') == 150, '近30天喂养统计 total_amount = 150', gfeed.get('total_amount'))

# Round 11：成长关联也必须尊重自定义奶量目标，不能与首页/AI 冲突
r = client.put(f'/api/babies/{baby_id}', json={'custom_milk_target': 500})
chk(r.status_code == 200, '设置自定义奶量目标 500ml 成功', r.status_code)
r = client.get(f'/api/babies/{baby_id}/record-growth-correlation')
gfeed_c = ((r.get_json() or {}).get('data') or {}).get('feeding_30d') or {}
chk(gfeed_c.get('assessment') == '自定义目标'
    and '500' in (gfeed_c.get('reference') or ''),
    '成长关联有自定义目标时标「自定义目标 500 ml/日」，不再判低于参考', gfeed_c)
r = client.put(f'/api/babies/{baby_id}', json={'custom_milk_target': 5})
chk(r.status_code == 400, '自定义目标 5ml 被接口校验拒绝', r.status_code)
r = client.put(f'/api/babies/{baby_id}', json={'custom_milk_target': None})
chk(r.status_code == 200, '清除自定义目标成功', r.status_code)
r = client.get(f'/api/babies/{baby_id}/record-growth-correlation')
gfeed_s = ((r.get_json() or {}).get('data') or {}).get('feeding_30d') or {}
chk(gfeed_s.get('assessment') in ('低于参考', '记录不完整'),
    '清除自定义目标后恢复标准月龄区间判定', gfeed_s)

r = client.post(f'/api/health/feeding_summary/generate/{baby_id}')
chk(r.status_code == 200, '月汇总生成接口 200', r.status_code)
r = client.get(f'/api/health/feeding_summary/{baby_id}')
sums = (r.get_json() or {}).get('data') or []
cur_month = [s for s in sums if (s.get('record_month') or '') == today[:7]]
import calendar  # noqa: E402
days_in_month = calendar.monthrange(int(today[:4]), int(today[5:7]))[1]
expect_avg = round(150 / days_in_month, 1)
chk(bool(cur_month) and abs(float(cur_month[0].get('avg_daily_ml') or 0) - expect_avg) < 0.15,
    f'月汇总 avg_daily_ml = {expect_avg}（150ml/当月{days_in_month}天，不含辅食克数）',
    (cur_month or [{}])[0].get('avg_daily_ml'))

print()
print('=== ④ 动态对照：同一数据不加类型过滤必须得 350 ===')
with app.app_context():
    raw = get_db().execute(
        "SELECT COALESCE(SUM(amount),0) FROM feeding_records"
        " WHERE baby_id = ? AND date(start_time) = ?", (baby_id, today)).fetchone()[0]
chk(raw == 350, '不加过滤的 SUM(amount) = 350（污染真实存在，判据非空转）', raw)

print()
print('=== ⑤ 静态负向对照：抹掉类型过滤后审计必须报问题 ===')
mutated = ana.replace('AND feeding_type IN {MILK_TYPES_SQL}', '')
bad_after = audit_queries(mutated)
chk(len(bad_after) >= 5, '抹掉过滤后静态审计转红（判据非恒真）', len(bad_after))
# 反向确认：未抹掉前同一审计函数为 0 条（否则上面的「转红」不能归因于过滤）
chk(not audit_queries(ana), '原源码审计 0 条（对照成立）', audit_queries(ana)[:3])

print()
if fails:
    print(f'FAIL: {len(fails)} 项')
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
