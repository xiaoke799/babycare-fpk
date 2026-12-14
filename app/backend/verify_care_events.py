#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：日常照护记录（洗澡/按摩/…/洗脸 + 16 项早教打卡）。

背景（2026-12-14 用户反馈）：
    竞品底栏有洗澡/按摩/玩耍/游泳/喝水/补剂等入口，本产品此前只有日记能凑合记。
    新增 care_events 表承接这些事件（不进 feeding_records —— 那里的 amount 一列
    存两种量纲，混进去会把「今日奶量」算错）。

判据：
  ① 静态接线：建表/蓝图注册/导出清单（EXPORT_TABLES+BABY_SCOPED_TABLES）/CSV 表配置/
     时间线数据源/校验白名单/前端类型清单/筛选 tab/快捷按钮/首页入口/时间线分支；
  ② 双语一致：前端 CARE_EVENT_TYPES 的 value+label 与后端 CARE_EVENT_TYPE_LABEL 完全一致
     （两处各写一份，走岔了就会出现「后端存 bath、前端显示成其他事件」）；
  ③ 动态正向：新增洗澡/喝水/补剂 → 列表/按类型筛/时间线/CSV 导出/改/删 全部正确；
     喝水单位强制 ml（前端传「滴」也不许混进水量）；
  ④ 动态负向：非法类型、超范围时长、乱写时间、补剂缺单位、别的宝宝取不到；
  ⑤ 静态负向对照：把导出清单里的 care_events 抹掉后，静态判据必须转红（判据非恒真）。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_care_events.py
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

# 🔴 DB 隔离必须在 import server 之前设
TMP = tempfile.mkdtemp(prefix="babycare_care_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(p):
    with open(p, encoding='utf-8') as f:
        return f.read()


print('=== ① 静态接线 ===')
server_src = read(os.path.join(HERE, 'server.py'))
chk('CREATE TABLE IF NOT EXISTS care_events' in server_src, 'server.py 建 care_events 表')
chk('idx_care_events_baby_time' in server_src, 'care_events 有 (baby_id, start_time) 索引')

bp_init = read(os.path.join(HERE, 'blueprints', '__init__.py'))
chk('care_events_bp' in bp_init, '蓝图已注册（未注册 = 路由全 404）')

consts = read(os.path.join(HERE, 'constants.py'))
chk("'care_events'" in consts, '导出清单含 care_events（换机/备份不丢照护记录）')
chk(consts.count("'care_events'") >= 2, 'EXPORT_TABLES 与 BABY_SCOPED_TABLES 两处都有')

babies_src = read(os.path.join(HERE, 'blueprints', 'babies.py'))
chk("'care': ('日常照护'" in babies_src, 'CSV 导出有「日常照护」表配置')
chk("'care': 'care_events'" in babies_src, 'CSV 导出表名映射正确')

ana = read(os.path.join(HERE, 'blueprints', 'analytics.py'))
chk('("care", "care_events", "start_time"' in ana, '时间线数据源含 care_events')

val = read(os.path.join(HERE, 'validators.py'))
chk('VALID_CARE_EVENT_TYPES' in val, '校验白名单 VALID_CARE_EVENT_TYPES 存在')
chk('VALID_DOSE_UNITS' in val, '剂量单位白名单 VALID_DOSE_UNITS 存在')

js = read(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'))
idx = read(os.path.join(ROOT, 'app', 'frontend', 'index.html'))
css = read(os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css'))

chk('id="page-care"' in idx, '前端有照护页 page-care')
chk('data-action="care"' in idx, '首页快捷栏有「照护」入口')
chk('id="icon-care"' in idx, '照护图标 symbol 存在（缺了按钮是空白方块）')
chk('id="careTypeTabs"' in idx and 'data-care-tab=' in idx, '照护页有类型筛选 tab')
chk('id="careList"' in idx and 'id="careQuickActions"' in idx, '照护页有列表与快捷按钮')
chk("case 'care':" in js, 'loadPageData 分发到照护页')
chk('function loadCarePage' in js, 'loadCarePage 存在')
chk("type === 'care'" in js, 'showRecordModal 支持 care（首页按钮能开表单）')
chk("case 'care':" in js and 'CARE_EVENT_LABEL' in js, '时间线渲染含 care 分支')
chk('care: { icon:' in js, 'TIMELINE_TYPE_MAP 含 care（否则退化成「记录」）')
chk('.care-tabs-wrap' in css, '9 个筛选 tab 的折行样式存在')

print()
print('=== ② 双语一致：前端类型清单 == 后端标签表 ===')
from blueprints.care_events import CARE_EVENT_TYPE_LABEL  # noqa: E402
from validators import VALID_CARE_EVENT_TYPES  # noqa: E402

chk(set(CARE_EVENT_TYPE_LABEL) == set(VALID_CARE_EVENT_TYPES),
    '后端标签表与校验白名单一一对应',
    (set(CARE_EVENT_TYPE_LABEL) ^ set(VALID_CARE_EVENT_TYPES)))
chk(len(VALID_CARE_EVENT_TYPES) == 25,
    '类型数量为 25（洗澡/按摩/玩耍/游泳/户外/喝水/补剂/洗脸/其他 + 16 项早教）',
    len(VALID_CARE_EVENT_TYPES))

care_block = js.split('const CARE_EVENT_TYPES = [', 1)[-1].split('];', 1)[0]
fe_pairs = dict(re.findall(r"\{ value: '(\w+)', label: '([^']+)'", care_block))
chk(fe_pairs, '前端 CARE_EVENT_TYPES 可解析', len(fe_pairs))
only_fe = set(fe_pairs) - set(CARE_EVENT_TYPE_LABEL)
only_be = set(CARE_EVENT_TYPE_LABEL) - set(fe_pairs)
chk(not only_fe and not only_be, '前后端类型集合一致', (only_fe, only_be))
label_diff = {k: (fe_pairs.get(k), CARE_EVENT_TYPE_LABEL.get(k))
              for k in fe_pairs if CARE_EVENT_TYPE_LABEL.get(k) != fe_pairs.get(k)}
chk(not label_diff, '前后端中文标签一致（同一类型不能两处叫法不同）', label_diff)
# 9 个日常类型（含 wash_face）走快捷按钮；16 项早教走「早教打卡」弹窗，
# 不在快捷区平铺（16 个按钮会把常用入口挤没）。两类入口分别守住。
daily_types = {t for t, v in CARE_EVENT_TYPE_LABEL.items() if t in
               {'bath', 'massage', 'play', 'swim', 'outdoor', 'water', 'supplement', 'wash_face', 'other'}}
missing_btns = [t for t in daily_types if f'data-care="{t}"' not in idx]
chk(not missing_btns, '照护页快捷按钮覆盖全部日常类型', missing_btns)
chk('id="earlyLearnBtn"' in idx, '早教打卡入口存在（16 项早教不挤占快捷区）')
early_block = care_block
fe_early = {k for k in fe_pairs if k not in daily_types}
chk(len(fe_early) == 16, '前端早教打卡类型为 16 项', fe_early)
# group 是前端区分「早教 vs 日常」的唯一标记：漏写一个 group，那一项就会从早教
# 打卡弹窗和「早教」tab 里静默消失（记录本身还在，只是打不了卡、筛不出来）。
# 后端有 VALID_EARLY_LEARN_TYPES 真值源，两边必须相等。
from validators import VALID_EARLY_LEARN_TYPES  # noqa: E402
fe_grouped = {k for k in re.findall(r"\{ value: '(\w+)'[^}]*group: '", early_block)}
chk(fe_grouped == set(VALID_EARLY_LEARN_TYPES),
    '前端带 group 的项 == 后端 VALID_EARLY_LEARN_TYPES（漏标 group 会在早教里消失）',
    {'前端多': sorted(fe_grouped - set(VALID_EARLY_LEARN_TYPES)),
     '后端多': sorted(set(VALID_EARLY_LEARN_TYPES) - fe_grouped)})
chk('function showEarlyLearnModal' in js and "t.group" in js and ".early-checkin-btn" in js,
    '早教打卡弹窗按 group 渲染并绑定按钮（动态控件在插入函数内绑定）')
chk('data-care-tab="early"' in idx, '照护页有「早教」筛选 tab')

print()
print('=== ③ 动态正向 ===')
client = app.test_client()
with client.session_transaction() as sess:
    sess['authenticated'] = True
    sess['is_admin'] = True
    sess['user_id'] = 1

today = __import__('datetime').date.today().isoformat()
from utils import get_db  # noqa: E402

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday) VALUES ('护宝', '2026-01-01')")
    db.commit()
    baby_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.execute("INSERT INTO babies (name, birthday) VALUES ('别家宝', '2026-02-01')")
    db.commit()
    other_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]

r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'bath', 'start_time': f'{today}T09:00',
                      'duration_minutes': 15, 'note': '水温38'})
bath = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200 and bath.get('id'), '新增洗澡记录 200', r.status_code)
chk(bath.get('start_time', '').startswith(today) and 'T' not in bath.get('start_time', ''),
    '时间归一化成 YYYY-MM-DD HH:MM:SS', bath.get('start_time'))

r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'water', 'start_time': f'{today}T10:00',
                      'amount': 60, 'unit': '滴'})
water = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200, '新增喝水记录 200', r.status_code)
chk(water.get('unit') == 'ml', '喝水单位强制 ml（「滴」不许混进水量）', water.get('unit'))

r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'supplement', 'start_time': f'{today}T11:00',
                      'amount': 1, 'unit': '粒'})
sup = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200 and sup.get('unit') == '粒', '新增补剂（粒）200', r.status_code)

r = client.get(f'/api/babies/{baby_id}/care-events')
rows = (r.get_json() or {}).get('data') or []
chk(r.status_code == 200 and len(rows) == 3, '列表返回 3 条', len(rows))
r = client.get(f'/api/babies/{baby_id}/care-events?type=bath')
rows_bath = (r.get_json() or {}).get('data') or []
chk(len(rows_bath) == 1 and rows_bath[0]['event_type'] == 'bath', '按类型筛选生效', len(rows_bath))

# 时间线必须带上照护事件（否则记了在时间线里看不见）
r = client.get(f'/api/babies/{baby_id}/timeline?type=care&from={today}&to={today}')
tl = (r.get_json() or {}).get('data') or []
chk(r.status_code == 200 and len(tl) == 3, '时间线 type=care 返回 3 条', len(tl))
chk(all(e.get('type') == 'care' and 'event_type' in e for e in tl),
    '时间线条目带 type=care 与 event_type', tl[:1])

# CSV 导出（枚举翻译 + 中文表头）
r = client.get(f'/api/babies/{baby_id}/export-table?table=care')
raw = r.data
chk(r.status_code == 200 and raw.startswith(b'\xef\xbb\xbf'), 'CSV 导出 200 且带 BOM', r.status_code)
text = raw.decode('utf-8-sig')
chk('照护类型' in text and '洗澡' in text and '喝水' in text,
    'CSV 中文表头与类型翻译生效', text.splitlines()[:2])

# 改备注 + 删
r = client.put(f'/api/babies/{baby_id}/care-events/{bath["id"]}',
               json={'note': '水温39，很开心'})
chk(r.status_code == 200 and (r.get_json().get('data') or {}).get('note') == '水温39，很开心',
    'PUT 改备注生效', r.status_code)
r = client.delete(f'/api/care-events/{bath["id"]}')
chk(r.status_code == 200, 'DELETE 生效', r.status_code)
r = client.get(f'/api/babies/{baby_id}/care-events')
chk(len((r.get_json() or {}).get('data') or []) == 2, '删除后剩 2 条')

print()
print('=== ④ 动态负向 ===')
r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'sleep', 'start_time': f'{today}T12:00'})
chk(r.status_code == 400, '非法类型被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'bath', 'start_time': f'{today}T12:00', 'duration_minutes': 5000})
chk(r.status_code == 400, '超范围时长被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'bath', 'start_time': '不是时间'})
chk(r.status_code == 400, '非法时间被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/care-events',
                json={'event_type': 'supplement', 'start_time': f'{today}T13:00', 'amount': 1})
chk(r.status_code == 400, '补剂填剂量不填单位被拒 400', r.status_code)
r = client.get(f'/api/babies/{other_id}/care-events')
chk(r.status_code == 200 and len((r.get_json() or {}).get('data') or []) == 0,
    '别的宝宝看不到本宝宝的照护记录（隔离）')
r = client.post('/api/babies/999999/care-events',
                json={'event_type': 'bath', 'start_time': f'{today}T14:00'})
chk(r.status_code == 404, '不存在的宝宝被拒 404（不写孤儿记录）', r.status_code)

print()
print('=== ⑤ 静态负向对照：抹掉导出清单后必须转红 ===')
mutated = consts.replace("    'care_events',\n", '', 1)
chk(mutated.count("'care_events'") < consts.count("'care_events'"), '对照：确实抹掉了一处')
chk(mutated.count("'care_events'") < 2, '抹掉后清单不足两处 → 前台判据会转红（非恒真）',
    mutated.count("'care_events'"))

# 早教 group 判据的对照：抹掉一项的 group，集合必须真的变小（判据会转红）
broken_early = early_block.replace("{ value: 'roll_over', label: '翻身练习', emoji: '🔄', group: '大动作' }",
                                   "{ value: 'roll_over', label: '翻身练习', emoji: '🔄' }")
chk(broken_early != early_block, '对照：确实抹掉了一项早教的 group')
broken_grouped = {k for k in re.findall(r"\{ value: '(\w+)'[^}]*group: '", broken_early)}
chk(broken_grouped != fe_grouped and 'roll_over' not in broken_grouped,
    '抹掉 group 后集合判据转红（非恒真）', sorted(fe_grouped - broken_grouped))

print()
if fails:
    print(f'FAIL: {len(fails)} 项')
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
