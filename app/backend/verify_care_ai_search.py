#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：日常照护接入 AI 问答（query_records / analyze_baby_data）与全局搜索。

背景（2026-12-14）：
    照护事件（洗澡/抚触/喝水/补剂…）落入 care_events 后，若 AI 小萌与全局搜索
    都看不见它，用户就会遇到「明明记了，问它却说不知道 / 搜却搜不到」。本门禁
    守住整条接入链：AI 工具定义 → 查询实现 → 上下文统计 → 搜索数据源 →
    中文标签翻译 → 前端标题翻译与跳转。

判据：
  ① 静态接线：
     - ai_tools: query_records 的 description 主文 + enum 含 care；
       _run_query_records 的 table_map 有 care→care_events；
       analyze_baby_data 的 description 提照护、函数体查 care_events、
       返回体带 care_summary。
     - search:  import CARE_EVENT_TYPE_LABEL / _SEARCH_SOURCES 含 care 行 /
       中文标签匹配（q in v）/ event_type IN 构造 / 后端标题翻译。
     - 前端:   SEARCH_JUMP_PAGE.care / 搜索结果标题 CARE_EVENT_LABEL 翻译 /
       TIMELINE_TYPE_MAP.care / index.html 的 page-care。
  ② 动态正向：播种洗澡/喝水(150ml)/抚触 + 另一宝宝隔离记录 →
     query_records(care) 命中且字段来自 care_events；
     analyze_baby_data 的 care_summary（count/by_type/water_ml/last_time）正确；
     全局搜索中文「洗澡」「抚触」命中 care 且标题是中文；搜英文 bath 也命中且翻中文。
  ③ 动态负向（真负向对照）：破坏 search 模块的 CARE_EVENT_TYPE_LABEL 映射
     （模拟中文标签翻译被删）→ 搜「洗澡」从命中转零命中；证明中文命中确实依赖
     翻译实现，而不是靠 note 里恰好写了「洗澡」。
  ④ 静态负向对照：抹掉 AI 的 care 映射行 / search 的中文匹配行 /
     前端跳转行后，对应静态判据必须转红（判据非恒真、非注释命中）。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_care_ai_search.py
"""
from __future__ import annotations

import os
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

# 🔴 DB 隔离必须在 import server 之前设（get_db 只认 import 时的模块级 DB_PATH）
TMP = tempfile.mkdtemp(prefix="babycare_careai_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
server._run_migrations()

import ai_tools  # noqa: E402
import blueprints.search as search_mod  # noqa: E402
from utils import get_db  # noqa: E402

fails: list[str] = []


def chk(ok, label, extra=''):
    print('  [%s] %s%s' % ('ok' if ok else 'FAIL', label, ('' if ok else ' <-- ' + str(extra))))
    if not ok:
        fails.append(label)
    return ok


def read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


AI = read('app/backend/ai_tools.py')
SEARCH = read('app/backend/blueprints/search.py')
JS = read('app/frontend/js/app.js')
HTML = read('app/frontend/index.html')

# ---------------------------------------------------------------------------
# ① 静态接线（判据写成可复用的裸表达式，负向对照时直接喂修改后的源码）
# ---------------------------------------------------------------------------
print('=== ① 静态接线 ===')


def _query_records_block(src):
    """只取 query_records 这一个工具的定义段。

    以前判据直接在整个 ai_tools.py 里找字面量，后来给 query_records 加了
    体温/用药/疫苗/吸奶四类后，那句「整段枚举字面量」还在**修改/删除**工具的定义里，
    判据就变成了「只要改/删工具还有 care 就算过」——测错了对象。这里按工具切段。
    """
    seg = src.split('"name": "query_records"', 1)
    if len(seg) < 2:
        return ''
    return seg[1].split('"name": "create_feeding_record"', 1)[0]


def ai_static(src):
    qblock = _query_records_block(src)
    return {
        'query description 主文提到 care': 'care(日常照护' in qblock,
        'query enum 含 care': '"care"' in qblock,
        'table_map 有 care→care_events': '"care": ("care_events", "start_time"),' in src,
        'analyze description 提照护': '生成包含生长、喂养、睡眠、日常照护' in src,
        'analyze 查 care_events': 'FROM care_events WHERE baby_id = ? AND start_time >= ?' in src,
        'analyze 返回体带 care_summary': '"care": care_summary,' in src,
    }


def search_static(src):
    return {
        'search import 中文标签': 'from blueprints.care_events import CARE_EVENT_TYPE_LABEL' in src,
        # 文本列加了 substance（搜「益生菌」要能命中补剂），别把列清单写死成 ["note"]
        'search 源含 care': '("care", "care_events", "start_time", "event_type"' in src,
        'search 中文标签匹配(q in v)': 'if q in v]' in src,
        '通用: 枚举反查构造 <列> IN': 'where_sql, title_col, ",".join("?" * len(matched))' in src,
        '通用: 枚举标题翻中文': 'title = label_map.get(str(title), title)' in src,
        '_ENUM_LABELS 含 feeding_type': '"feeding_type": {' in src,
        '_ENUM_LABELS 含 diaper_type': '"diaper_type": {' in src,
        '_ENUM_LABELS 含 sleep_quality': '"sleep_quality": {' in src,
        '_ENUM_LABELS 复用照护真值源': '"event_type": CARE_EVENT_TYPE_LABEL' in src,
    }


def front_static():
    return {
        '前端 SEARCH_JUMP_PAGE.care': "    care: 'care'," in JS,
        '前端 搜索标题翻译': 'CARE_EVENT_LABEL[raw]' in JS,
        '前端 TIMELINE_TYPE_MAP.care': "care: { icon: '护'" in JS,
        'index.html 有 page-care': 'id="page-care"' in HTML,
    }


ai_ok = ai_static(AI)
se_ok = search_static(SEARCH)
fr_ok = front_static()
for name, ok in {**ai_ok, **se_ok, **fr_ok}.items():
    chk(ok, name)

# ---------------------------------------------------------------------------
# ② 动态正向：播种 + 三条链路
# ---------------------------------------------------------------------------
print()
print('=== ② 动态正向 ===')
from datetime import datetime, timedelta  # noqa: E402

today = datetime.now().strftime('%Y-%m-%d')
now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

with app.app_context():
    db = get_db()
    cur = db.execute(
        "INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
        ("照护AI测试宝", "2023-01-01", "other"),
    )
    baby_id = cur.lastrowid
    cur2 = db.execute(
        "INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
        ("隔离宝", "2023-01-01", "other"),
    )
    other_id = cur2.lastrowid
    # note 刻意不写「洗澡」「抚触」——负向对照要靠标签映射命中，不能靠 note 蒙对
    db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, duration_minutes, amount, unit, note) "
        "VALUES (?,?,?,?,?,?,?)",
        (baby_id, 'bath', f'{today} 19:00:00', 20, None, '', '水温合适'),
    )
    db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, duration_minutes, amount, unit, note) "
        "VALUES (?,?,?,?,?,?,?)",
        (baby_id, 'water', f'{today} 18:00:00', 0, 150, 'ml', '喝完了'),
    )
    db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, duration_minutes, amount, unit, note) "
        "VALUES (?,?,?,?,?,?,?)",
        (baby_id, 'massage', f'{today} 17:00:00', 15, None, '', '睡前做的'),
    )
    # 喂养/尿布/睡眠：标题列存英文键，中文搜索与标题翻译都要覆盖
    db.execute(
        "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount, note) "
        "VALUES (?,?,?,?,?)", (baby_id, f'{today} 15:00:00', 'breast', 120, ''))
    db.execute(
        "INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount, note) "
        "VALUES (?,?,?,?,?)", (baby_id, f'{today} 15:30:00', 'bottle', 90, ''))
    db.execute(
        "INSERT INTO diaper_records (baby_id, change_time, diaper_type, note) "
        "VALUES (?,?,?,?)", (baby_id, f'{today} 14:00:00', 'wet', ''))
    db.execute(
        "INSERT INTO diaper_records (baby_id, change_time, diaper_type, note) "
        "VALUES (?,?,?,?)", (baby_id, f'{today} 14:30:00', 'dirty', ''))
    db.execute(
        "INSERT INTO sleep_records (baby_id, start_time, duration_minutes, sleep_quality, is_nap, note) "
        "VALUES (?,?,?,?,?,?)", (baby_id, f'{today} 13:00:00', 60, 'good', 1, ''))
    cur_other = db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, note) VALUES (?,?,?,?)",
        (other_id, 'bath', f'{today} 16:00:00', '别家宝宝'),
    )
    other_bath_id = cur_other.lastrowid
    # 脏数据宝宝：SQLite 弱类型下 amount 列混入非数字文本（老库迁移/手工改库可达）
    dirty_id = db.execute(
        "INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
        ("脏数据宝", "2023-01-01", "other"),
    ).lastrowid
    db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, amount, unit) VALUES (?,?,?,?,?)",
        (dirty_id, 'water', f'{today} 10:00:00', 'abc', 'ml'),
    )
    db.commit()

with app.app_context():
    db = get_db()

    # AI 查询：query_records(care)
    qr = ai_tools.execute_tool('query_records',
                               {'record_type': 'care', 'days': 7, 'limit': 20}, db, baby_id)
    chk(qr.get('success') is True and qr.get('count') == 3,
        'query_records(care) 命中 3 条', qr)
    rec_types = sorted((r.get('event_type') for r in qr.get('records', [])))
    chk(rec_types == ['bath', 'massage', 'water'],
        '返回字段来自 care_events（event_type 正确）', rec_types)
    q_other = ai_tools.execute_tool('query_records',
                                    {'record_type': 'care', 'days': 7}, db, other_id)
    chk(q_other.get('count') == 1, 'query_records 按宝宝隔离', q_other.get('count'))

    # AI 分析：analyze_baby_data 的 care_summary
    an = ai_tools.execute_tool('analyze_baby_data', {'days': 7}, db, baby_id)
    cs = an.get('care') or {}
    chk(an.get('success') is True and cs.get('count') == 3,
        'analyze 的 care_summary.count=3', cs)
    chk(cs.get('by_type') == {'bath': 1, 'water': 1, 'massage': 1},
        'care_summary.by_type 各类型计数正确', cs.get('by_type'))
    chk(cs.get('water_ml') == 150, 'care_summary.water_ml=150', cs.get('water_ml'))
    chk(cs.get('last_time_by_type', {}).get('bath', '').startswith(today),
        'care_summary.last_time_by_type 带最近时间', cs.get('last_time_by_type'))

    # 脏数据抗崩：amount 混入非数字文本时，analyze 不能整工具崩掉，脏值按 0 计。
    # 修复前 float('abc') 抛 ValueError，被 execute_tool 吞成 success=False。
    dirty = ai_tools.execute_tool('analyze_baby_data', {'days': 7}, db, dirty_id)
    dirty_cs = dirty.get('care') or {}
    chk(dirty.get('success') is True and dirty_cs.get('count') == 1,
        '脏数据下 analyze 不崩、照护记录仍统计', dirty)
    chk(dirty_cs.get('water_ml') == 0,
        '脏水量不计入 water_ml（按 0）', dirty_cs.get('water_ml'))

client = app.test_client()
with client.session_transaction() as s:
    s['authenticated'] = True

URL = '/api/babies/%d/search' % baby_id


def search_hits(q, baby=None):
    url = '/api/babies/%d/search' % (baby or baby_id)
    r = client.get(url + '?q=' + q)
    js = r.get_json() or {}
    return r.status_code, (js.get('data') or []), js


# 中文标签命中：title 由后端翻成中文
code, hits, _ = search_hits('洗澡')
care_hits = [h for h in hits if h['type'] == 'care']
chk(code == 200 and len(care_hits) == 1, '搜「洗澡」命中 1 条 care',
    [(h['type'], h['title']) for h in hits])
chk(bool(care_hits) and care_hits[0]['title'] == '洗澡',
    '搜索结果标题是中文「洗澡」', care_hits[:1])

code, hits, _ = search_hits('抚触')
care_hits2 = [h for h in hits if h['type'] == 'care']
chk(len(care_hits2) == 1 and care_hits2[0]['title'] == '抚触按摩',
    '搜「抚触」命中 massage 且翻中文', care_hits2[:1])

# 英文键命中（LIKE title_col=event_type），后端同样翻中文
code, hits, _ = search_hits('bath')
care_hits3 = [h for h in hits if h['type'] == 'care']
chk(len(care_hits3) == 1 and care_hits3[0]['title'] == '洗澡',
    '搜英文 bath 命中本宝 1 条且标题翻中文', care_hits3)

# 搜索隔离：主宝宝与隔离宝各自只看到自己那条，互不串数据
code, hits, _ = search_hits('bath', baby=other_id)
other_care = [h for h in hits if h['type'] == 'care']
chk(code == 200 and len(other_care) == 1 and other_care[0]['id'] == other_bath_id,
    '隔离宝搜 bath 只命中自己的记录', other_care)
code, hits, _ = search_hits('bath')
chk(all(h.get('id') != other_bath_id for h in hits), '主宝宝搜索不含隔离宝记录')

# --- 喂养/尿布/睡眠：中文命中 + 标题翻中文 ---
for kw, want_type, want_title in [
    ('母乳', 'feeding', '母乳'), ('配方奶', 'feeding', '配方奶'),
    ('小便', 'diaper', '小便'), ('大便', 'diaper', '大便'),
    ('好', 'sleep', '睡眠·好'),
]:
    code, hs, _ = search_hits(kw)
    matched = [h for h in hs if h['type'] == want_type]
    chk(code == 200 and len(matched) == 1 and matched[0]['title'] == want_title,
        '搜中文「%s」命中 %s 且标题中文' % (kw, want_type), matched)

# 英文键命中同样翻中文（不外露 breast/wet/good）
for kw, want_type, want_title in [
    ('breast', 'feeding', '母乳'), ('wet', 'diaper', '小便'),
    ('good', 'sleep', '睡眠·好'),
]:
    code, hs, _ = search_hits(kw)
    matched = [h for h in hs if h['type'] == want_type]
    chk(len(matched) == 1 and matched[0]['title'] == want_title,
        '搜英文键「%s」命中且标题翻中文' % kw, matched)

# ---------------------------------------------------------------------------
# ③ 动态负向对照：破坏中文标签翻译 → 中文搜索必须从命中转零命中
# ---------------------------------------------------------------------------
print()
print('=== ③ 动态负向对照（破坏中文标签翻译实现） ===')
orig_map = search_mod.CARE_EVENT_TYPE_LABEL
orig_enum = search_mod._ENUM_LABELS
try:
    mutated = dict(orig_map)
    mutated['bath'] = 'MUTATED_BATH'      # 模拟 bath 的中文标签被删/改坏
    search_mod.CARE_EVENT_TYPE_LABEL = mutated
    # _ENUM_LABELS 的 event_type 指向 orig_map，改 CARE_EVENT_TYPE_LABEL 不影响它；
    # 要同时把 event_type 槽位也换成 mutated，才算真正破坏照护的中文反查。
    mut_enum = dict(orig_enum)
    mut_enum['event_type'] = mutated
    mut_enum['feeding_type'] = {'breast': 'MUTATED'}   # 破坏喂养中文标签
    search_mod._ENUM_LABELS = mut_enum
    code, hits_mut, _ = search_hits('洗澡')
    care_mut = [h for h in hits_mut if h['type'] == 'care']
    chk(code == 200 and len(care_mut) == 0,
        '翻译被破坏后搜「洗澡」零命中（判据非恒真）',
        [(h['type'], h['title']) for h in hits_mut])
    code, hs_mut, _ = search_hits('母乳')
    feed_mut = [h for h in hs_mut if h['type'] == 'feeding']
    chk(len(feed_mut) == 0,
        '喂养标签被破坏后搜「母乳」零命中（判据非恒真）', feed_mut)
finally:
    search_mod.CARE_EVENT_TYPE_LABEL = orig_map
    search_mod._ENUM_LABELS = orig_enum

code, hits_back, _ = search_hits('洗澡')
chk(any(h['type'] == 'care' for h in hits_back),
    '恢复映射后重新命中（对照可逆，非副作用）')
code, hs_back, _ = search_hits('母乳')
chk(any(h['type'] == 'feeding' for h in hs_back),
    '恢复喂养映射后重新命中（对照可逆）')

# ---------------------------------------------------------------------------
# ④ 静态负向对照：抹掉实现行 → 静态判据必须转红（不是注释假阳性）
# ---------------------------------------------------------------------------
print()
print('=== ④ 静态负向对照 ===')
ai_mut = AI.replace('"care": ("care_events", "start_time"),', '', 1)
chk(ai_mut != AI, '对照：AI 的 care 映射行确实被抹掉')
chk(not ai_static(ai_mut)['table_map 有 care→care_events'],
    '抹掉后 table_map 判据转红')

# query_records 枚举里第一处 "care" 被抹掉后，枚举判据必须转红
ai_mut2 = AI.replace('"care"', '', 1)
chk(ai_mut2 != AI and not ai_static(ai_mut2)['query enum 含 care'],
    '对照：抹掉 query 枚举里的 care 后判据转红')

se_mut = SEARCH.replace('if q in v]', 'if False]', 1)
chk(se_mut != SEARCH, '对照：search 的中文匹配行确实被抹掉')
chk(not search_static(se_mut)['search 中文标签匹配(q in v)'],
    '抹掉后中文匹配判据转红')

fr_mut = JS.replace("    care: 'care',", '', 1)
chk(fr_mut != JS, '对照：前端跳转行确实被抹掉')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
