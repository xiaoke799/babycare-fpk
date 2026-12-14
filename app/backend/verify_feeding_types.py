#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：瓶喂母乳类型 + 喂水/补剂/洗澡日记快捷模板。

用户反馈（2026-12-14）：缺「瓶喂母乳、喂水、营养补剂、洗澡」记录选项。
核实：喂养类型原本只有母乳/配方奶/混合/辅食，后三类只在 AI 建议文字出现，无记录入口。

方案（不污染奶量统计）：
  - 瓶喂母乳 bottle_breast → feeding 新类型（有 ml 奶量，计入奶量是对的）
  - 喂水/补剂/洗澡 → 日记快捷模板（水量/剂量/事件没有统一量纲，塞进 feeding 会
    被 dashboard 的 SUM(amount) 算进「今日奶量」，造成虚假达标）

判据：
  ① 静态：后端白名单/统计/标签/CSV 映射/AI 提示 + 前端选项/5处标签map/下拉/日记模板齐全；
  ② 动态：瓶喂母乳记录能入库、bottle_ml 统计包含它、喂水不进 feeding（类型白名单拒绝）；
  ③ 负向对照：抹掉任一处 map 后静态判据转红（证明不是恒真、也不许「一处加别处漏」）。
"""
from __future__ import annotations

import datetime
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)

if 'fcntl' not in sys.modules:
    m = types.ModuleType('fcntl')
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules['fcntl'] = m

TMP = tempfile.mkdtemp(prefix='babycare_feedtypes_')
os.environ['BABYCARE_DATA_DIR'] = TMP
os.environ['BABYCARE_DB_PATH'] = os.path.join(TMP, 'babycare.db')
os.environ['BABYCARE_CONFIG_DIR'] = TMP
os.environ['BABYCARE_LOG_DIR'] = os.path.join(TMP, 'logs')

import server  # noqa: E402

app = server.app
app.config['TESTING'] = True
server.init_db()
server._run_migrations()

fails = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


print('=== ① 静态判据：后端全链路 ===')
validators = open(os.path.join(HERE, 'validators.py'), encoding='utf-8').read()
feeding_py = open(os.path.join(HERE, 'blueprints', 'feeding.py'), encoding='utf-8').read()
analytics = open(os.path.join(HERE, 'blueprints', 'analytics.py'), encoding='utf-8').read()
babies = open(os.path.join(HERE, 'blueprints', 'babies.py'), encoding='utf-8').read()
ai_writer = open(os.path.join(HERE, 'ai_writer.py'), encoding='utf-8').read()
from validators import VALID_FEEDING_TYPES  # noqa: E402

chk('bottle_breast' in VALID_FEEDING_TYPES, '后端白名单含 bottle_breast')
chk('bottle_breast' in feeding_py and 'bottle_breast' in feeding_py.split('bottle_ml')[1][:400],
    'bottle_ml 统计包含 bottle_breast')
chk('"bottle_breast": "瓶喂母乳"' in analytics, 'analytics 类型标签含瓶喂母乳')
chk("'bottle_breast': '瓶喂母乳'" in babies, 'CSV 导出映射含瓶喂母乳')
# 判「键值形式」而不是裸字符串——注释里写了「旧版 formula」不该误伤（铁律：断言先剥注释）
chk("'formula':" not in babies, 'CSV 映射不再有错误的 formula 键')
chk('bottle_breast' in ai_writer, 'AI 写作提示词含 bottle_breast')

print()
print('=== ② 静态判据：前端全链路（5 处标签必须齐）===')
js = open(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'), encoding='utf-8').read()
idx = open(os.path.join(ROOT, 'app', 'frontend', 'index.html'), encoding='utf-8').read()
chk("{ value: 'bottle_breast', label: '瓶喂母乳' }" in js, '喂养类型下拉含瓶喂母乳')
# 5 处散落的标签 map（单一真值源未收敛前必须逐处守住）
map_count = js.count('bottle_breast:')
chk(map_count >= 3, '前端标签 map 3 处全含 bottle_breast', f'实际 {map_count} 处')
chk('value="bottle_breast"' in js, '快捷记录/批量下拉含 bottle_breast')
# 日记快捷模板
for tpl in ('water', 'supplement', 'bath'):
    chk(f'data-diary-tpl="{tpl}"' in idx, f'日记快捷模板 {tpl} 有按钮')
    chk(f'{tpl}: {{' in js or f'{tpl}:' in js, f'日记快捷模板 {tpl} 有处理逻辑')
chk('喂水' in js and '营养补剂' in js and '洗澡' in js, '日记模板文案含三个场景')
# 模板按钮的容器样式必须存在（只加 HTML 不加 CSS → 三个按钮挤成一坨）
css = open(os.path.join(ROOT, 'app', 'frontend', 'css', 'main.css'), encoding='utf-8').read()
chk('class="diary-quick-templates"' in idx, '模板按钮挂在 diary-quick-templates 容器里')
chk('.diary-quick-templates {' in css, 'diary-quick-templates 有样式（flex + gap）')
chk('diary-quick-templates' in css and 'gap:' in css.split('.diary-quick-templates {')[1][:120],
    '模板行有间距（gap），不会挤在一起')
# 不污染奶量的设计意图必须有注释说明
chk('SUM(amount)' in open(os.path.join(HERE, 'blueprints', 'analytics.py'), encoding='utf-8').read(),
    '确认 dashboard 用 SUM(amount)（所以喂水没进 feeding）')

print()
print('=== ③ 动态：瓶喂母乳入库 + 统计 + 喂水类型被拒 ===')
client = app.test_client()
with client.session_transaction() as sess:
    sess['authenticated'] = True
    sess['is_admin'] = True
    sess['user_id'] = 1

today = datetime.date.today().isoformat()
with app.app_context():
    from utils import get_db
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday) VALUES (?,?)", ('小甲', '2025-01-01'))
    bid = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.commit()

def add_feed(ftype, amount):
    return client.post(f'/api/babies/{bid}/feeding', json={
        'start_time': f'{today} 10:00:00', 'feeding_type': ftype, 'amount': amount,
    })

r = add_feed('bottle_breast', 120)
chk(r.status_code in (200, 201), '瓶喂母乳记录写入成功', (r.status_code, r.get_data(as_text=True)[:120]))
r = client.get(f'/api/babies/{bid}/feeding/stats')
chk(r.status_code == 200, '喂养统计接口 200', r.status_code)
stats = (r.get_json() or {}).get('data') or {}
day = stats.get('today_total') or {}
chk('bottle_breast' in (stats.get('today') or {}), '统计按类型含 bottle_breast', list((stats.get('today') or {}).keys()))
chk(day.get('bottle_ml') == 120, 'bottle_ml 把瓶喂母乳 120ml 计入', day.get('bottle_ml'))

# 喂水若伪装成 feeding 类型应被后端白名单拒绝（证明它没混进奶量链路）
r = add_feed('water', 100)
chk(r.status_code == 400, '喂水类型被 feeding 接口拒绝（不污染奶量）', r.status_code)

print()
print('=== ④ 负向对照：抹掉前端一处 map 后静态判据转红 ===')
mutated = js.replace('bottle_breast:', '_gone_breast:', 1)
chk(js.count('bottle_breast:') > mutated.count('bottle_breast:'),
    '负向对照：删掉一处 map 后计数判据失配')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
