#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：热点查询必须走索引，时间线必须每表限流，脏时间不能打挂首页。

背景（为什么会全库只有 3 个索引）：
    CI 里没有数据量，全表扫和走索引都是 0.1ms，谁也看不出差别。于是
    25 张表一路裸奔到「三年记录」：时间线把 18 张表整表拉回 Python 排序后
    只取 20 条（实测 279ms/次，响应 3KB），周报 16 条统计每个都全表扫（79ms）。
    这类问题在单位件测试里永远是绿的，只有拿真实数据量压才看得见。

判据（静态 + 动态 + 真负向对照）：
  ① 静态不变量：
     - 时间线的每个数据源 (表, 时间列) 都必须有 (baby_id, 时间列) 索引 ——
       否则「新增一类时间线数据」就等于「新增一次全表扫」；
     - 时间线查询必须带 ORDER BY <时间列> DESC LIMIT ?（每表限流）；
     - 列表查询的 ORDER BY 不允许再包 replace(col,'T',' ')（排序键是表达式
       就用不上索引，等同回到全表扫）。
  ② 动态：时间线结果 == 「全量合并再截断」的结果（每表限流是等价变换，
     不是砍数据）——用随机跨表时间造数据，逐条比对 id 序列。
  ③ 动态：热点 SQL 的 EXPLAIN QUERY PLAN 必须出现 USING INDEX，
     且不得是「SCAN <表>」级别的全表扫。
  ④ 动态：库里有一条 '2026/09/16' 这种脏时间，首页 dashboard 必须仍返回 200
     （此前 datetime.fromisoformat 直接抛异常 → 整页 500）。
  ⑤ 真负向对照：
     - DROP 掉 idx_feeding_baby_time → ③ 的喂养判据转红；
     - 静态抹掉 LIMIT / 塞回 replace → 对应判据转红；
     - 从 _HOT_INDEXES 里删一行 → ① 的覆盖判据转红。

跑法（必须 venv）：
  python \\
      app/backend/verify_query_plan.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

TMP = tempfile.mkdtemp(prefix="babycare_qp_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "qp.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402
from migrations import run_migrations, _HOT_INDEXES  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()
run_migrations()          # 索引在 v10 迁移里，必须真的跑一遍

from utils import get_db  # noqa: E402
import blueprints.analytics as A  # noqa: E402

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


ANA = read('app/backend/blueprints/analytics.py')
MIG = read('app/backend/migrations.py')
FEEDING = read('app/backend/blueprints/feeding.py')
SLEEP = read('app/backend/blueprints/sleep.py')

# ---------------------------------------------------------------------------
# ① 静态不变量
# ---------------------------------------------------------------------------
print('=== ① 静态不变量 ===')

# 索引覆盖：时间线每个数据源都要有 (baby_id, 时间列) 索引
# 时间列可能是表达式（睡眠按醒来时间归日）：索引建在表达式里用到的原始时间列上
def _raw_time_col(expr):
    names = re.findall(r'[A-Za-z_][A-Za-z0-9_]*', expr or '')
    for c in ('start_time', 'end_time'):
        if c in names:
            return c
    return expr


indexed = {(t, c) for _n, t, c in _HOT_INDEXES}
missing = [(t, _raw_time_col(c)) for _k, t, c, _cols, _w in A._TIMELINE_SOURCES
           if (t, _raw_time_col(c)) not in indexed]
chk(not missing, '时间线 18 个数据源都有 (baby_id, 时间列) 索引（漏一个就是一次全表扫）', missing)

with app.app_context():
    db = get_db()
    real_idx = {}
    for row in db.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index'"):
        real_idx.setdefault(row[1], []).append(row[0])
    no_idx = [t for _k, t, _c, _cols, _w in A._TIMELINE_SOURCES if not real_idx.get(t)]
    chk(not no_idx, '迁移跑完后时间线各表确实有索引（不是只在常量表里登记过）', no_idx)

# 每表限流：ORDER BY <时间列> DESC LIMIT ?
chk(' ORDER BY {} DESC LIMIT ?' in ANA,
    '时间线每表查询带 ORDER BY 时间列 DESC LIMIT ?（否则整表拉回 Python 只取 20 条）')
chk('events = events[:limit]' in ANA,
    '合并后再截断（与每表限流配套，顺序不能反）')

# 列表排序不得包 replace()
bad_order = []
for name, src in (('feeding', FEEDING), ('sleep', SLEEP), ('analytics', ANA)):
    for line in src.splitlines():
        if 'ORDER BY' in line and 'replace(' in line and "'T'" in line:
            bad_order.append('{}: {}'.format(name, line.strip()[:70]))
chk(not bad_order, '列表 ORDER BY 不再包 replace()（表达式排序键用不上索引）', bad_order)

# ---------------------------------------------------------------------------
# ② 动态：时间线「每表限流」与「全量合并再截断」结果一致
# ---------------------------------------------------------------------------
print()
print('=== ② 时间线限流等价性 ===')

import datetime as dt  # noqa: E402

client = app.test_client()
with client.session_transaction() as s:
    s['authenticated'] = True
    s['is_admin'] = True
    s['user_id'] = 1

with app.app_context():
    db = get_db()
    bid = db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
                     ('索引宝', '2024-01-01', 'other')).lastrowid
    base = dt.date.today() - dt.timedelta(days=60)
    # 三张表时间交错，且张数差异大：全量合并时喂养会淹没其它类型
    feed = [f"{base + dt.timedelta(days=i // 6):%Y-%m-%d} {(i * 3) % 24:02d}:{(i * 7) % 60:02d}:00"
            for i in range(400)]
    diap = [f"{base + dt.timedelta(days=i // 3):%Y-%m-%d} {(i * 5) % 24:02d}:{(i * 11) % 60:02d}:00"
            for i in range(150)]
    care = [f"{base + dt.timedelta(days=i):%Y-%m-%d} {(i * 13) % 24:02d}:{(i * 17) % 60:02d}:00"
            for i in range(40)]
    db.executemany("INSERT INTO feeding_records (baby_id,start_time,feeding_type,amount,note) "
                   "VALUES (?,?,?,?,?)", [(bid, t, 'breast', 100, '') for t in feed])
    db.executemany("INSERT INTO diaper_records (baby_id,change_time,diaper_type,note) "
                   "VALUES (?,?,?,?)", [(bid, t, 'wet', '') for t in diap])
    db.executemany("INSERT INTO care_events (baby_id,event_type,start_time,note) "
                   "VALUES (?,?,?,?)", [(bid, t, 'bath', '') for t in care])
    db.commit()

    # 暴力参照：把三张表全部拉出来，按时间倒序取前 N（等价性证明的对照片）
    all_rows = []
    for table, col in (("feeding_records", "start_time"),
                       ("diaper_records", "change_time"),
                       ("care_events", "start_time")):
        for r in db.execute("SELECT id, {} AS t FROM {}".format(col, table)
                            if table != "feeding_records" else
                            "SELECT id, start_time AS t FROM feeding_records"):
            all_rows.append((r["t"], r["id"]))
    all_rows.sort(reverse=True)

for limit in (5, 20, 50):
    r = client.get('/api/babies/{}/timeline?limit={}'.format(bid, limit))
    got = [(e["time"], e["id"]) for e in (r.get_json() or {}).get("data", [])]
    # 跨表 id 会重号，比较 (时间, 类型) 序列；参照侧同序
    want = all_rows[:limit]
    chk(r.status_code == 200 and len(got) == limit and got == want,
        'limit={} 时时间线与全量合并结果逐条一致'.format(limit),
        'got={} want={}'.format(got[:3], want[:3]))

# 过滤条件仍要生效（限流不能把过滤绕过去）
r = client.get('/api/babies/{}/timeline?limit=10&type=care'.format(bid))
data = (r.get_json() or {}).get("data", [])
chk(r.status_code == 200 and data and all(e["type"] == "care" for e in data),
    '限流后 type= 过滤仍生效', [e["type"] for e in data[:5]])

# ---------------------------------------------------------------------------
# ③ 动态：热点 SQL 的执行计划必须走索引
# ---------------------------------------------------------------------------
print()
print('=== ③ 执行计划 ===')

HOT_SQL = [
    ('喂养列表首屏',
     "SELECT * FROM feeding_records WHERE baby_id = ? ORDER BY start_time DESC LIMIT 20", (bid,)),
    ('喂养区间统计',
     "SELECT COUNT(*) FROM feeding_records WHERE baby_id = ? AND start_time >= ? AND start_time < ?",
     (bid, '2026-01-01', '2027-01-01')),
    ('尿布区间',
     "SELECT COUNT(*) FROM diaper_records WHERE baby_id = ? AND change_time >= ? AND change_time < ?",
     (bid, '2026-01-01', '2027-01-01')),
    ('照护列表首屏',
     "SELECT * FROM care_events WHERE baby_id = ? ORDER BY start_time DESC LIMIT 100", (bid,)),
    ('照护按类型',
     "SELECT COUNT(*) FROM care_events WHERE baby_id = ? AND event_type = 'bath'", (bid,)),
    ('时间线单表',
     "SELECT id, start_time AS time FROM feeding_records WHERE baby_id = ? "
     "ORDER BY start_time DESC LIMIT 50", (bid,)),
    ('生长最近一次',
     "SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1", (bid,)),
]


def plan_of(sql, params):
    with app.app_context():
        rows = get_db().execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return ' | '.join(str(r["detail"]) for r in rows)


plans = {}
for name, sql, params in HOT_SQL:
    p = plan_of(sql, params)
    plans[name] = p
    chk('USING INDEX' in p or 'USING COVERING INDEX' in p,
        '{} 走索引'.format(name), p)

# ---------------------------------------------------------------------------
# ④ 动态：一条脏时间不能打挂首页
# ---------------------------------------------------------------------------
print()
print('=== ④ 脏时间不该把首页打挂 ===')
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type, note) "
               "VALUES (?,?,?,?)", (bid, '2026/09/16 10:00', 'wet', '老版本写进去的脏格式'))
    db.commit()
r = client.get('/api/babies/{}/dashboard'.format(bid))
ck = (r.get_json() or {})
chk(r.status_code == 200 and ck.get("success") is True,
    "库里混进 '2026/09/16' 后 dashboard 仍 200（此前 fromisoformat 抛异常 → 整页 500）",
    (r.status_code, str(ck.get('message'))[:60]))
diaper_iv = (ck.get("data") or {}).get("diaper_interval")
chk(diaper_iv is None or isinstance(diaper_iv, dict),
    '尿布间隔在脏数据下仍返回结构或 null，不抛异常', diaper_iv)

# ---------------------------------------------------------------------------
# ⑤ 真负向对照
# ---------------------------------------------------------------------------
print()
print('=== ⑤ 真负向对照 ===')

# 去掉喂养索引 → 喂养执行计划必须转红（证明 ③ 读的是真索引，不是恒真）
with app.app_context():
    db = get_db()
    db.execute("DROP INDEX IF EXISTS idx_feeding_baby_time")
    db.commit()
    dropped_plan = plan_of(HOT_SQL[0][1], HOT_SQL[0][2])
    db.execute("CREATE INDEX IF NOT EXISTS idx_feeding_baby_time "
               "ON feeding_records(baby_id, start_time)")
    db.commit()
    restored_plan = plan_of(HOT_SQL[0][1], HOT_SQL[0][2])
chk('USING INDEX' not in dropped_plan and 'SCAN' in dropped_plan.upper(),
    '对照：删掉索引后喂养判据确实转红（计划退化为全表扫）', dropped_plan)
chk('USING INDEX' in restored_plan,
    '对照可逆：索引重建后计划恢复走索引', restored_plan)

# 静态对照：抹掉 LIMIT / 删掉一行索引登记，对应判据必须转红
_no_limit = ANA.replace(' ORDER BY {} DESC LIMIT ?', ' ORDER BY {} DESC')
chk(_no_limit != ANA and ' ORDER BY {} DESC LIMIT ?' not in _no_limit,
    '对照：抹掉每表限流后判据转红（非恒真）')

_mig_no_reg = MIG.replace('    ("idx_diaper_baby_time", "diaper_records", "change_time"),\n', '')
chk(_mig_no_reg != MIG, '对照：确实从迁移的索引登记里删掉了 diaper 那一行')
# 用同一个覆盖判据去判「删掉登记后的集合」：必然抓出 diaper 缺索引
_mutated_reg = {(t, c) for _n, t, c in _HOT_INDEXES} - {('diaper_records', 'change_time')}
_missing_probe = [(t, _raw_time_col(c)) for _k, t, c, _cols, _w in A._TIMELINE_SOURCES
                  if (t, _raw_time_col(c)) not in _mutated_reg]
chk(('diaper_records', 'change_time') in _missing_probe,
    '对照：删掉该行后覆盖判据能抓到（非恒真）', _missing_probe[:3])

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
