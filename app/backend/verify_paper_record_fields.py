#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：纸质育儿记录本新增字段完整落地（补剂种类 / 大便性状量 / 洗脸 / 16 项早教）。

背景（2026-12-14 用户上传两张纸质记录表，要求功能都要有）：
    纸质本上的「补充(AD/D3/DHA/…)、大便性状/量、洗脸、锻炼早教 16 项」，
    此前应用里要么没字段、要么没入口。本轮把它们落到既有表里：
      - care_events.substance        补剂种类（用户选「要统计」）
      - diaper_records.stool_texture / stool_amount  大便性状/量
      - care_events.event_type 扩展 wash_face + 16 项早教（打卡=记一条 care_event，进时间线）

判据（静态 + 动态 + 真负向对照）：
  ① 静态接线：白名单 / DDL / _ensure_column 迁移 / 写入端校验 / 时间线列映射 /
     CSV 列 / AI 补剂统计 / 前端下拉与提交 / 打卡弹窗入口；
  ② 动态正向：
     - 补剂 POST 带 substance=D3 → 200 且原样入库（大写缩写不能被 lower）；
     - 早教 roll_over / 洗脸 wash_face POST → 200 且进时间线；
     - 大便 POST 带性状/量 → 200、PUT 改性状/量 → 生效、时间线带新字段；
     - CSV 导出含「补剂种类 / 大便性状 / 大便量」中文表头与中文值；
     - AI analyze 的 care.sumplement_by_substance 统计正确（用户要统计）；
  ③ 动态负向：非法补剂种类 / 非法性状 / 非法量 → 400；
     非大便类型传性状 → 归一化成空（不脏写）；
  ④ 真负向对照（证明判据非恒真）：
     - 把 diaper 时间线列映射里的 stool_texture 抹掉 → 静态判据转红；
     - 把 CSV 里的 stool_texture 列抹掉 → 静态判据转红；
     - 把 AI 的 supplement_by_substance 统计抹掉 → 静态判据转红。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_paper_record_fields.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ROOT = os.path.abspath(os.path.join(HERE, '..', '..'))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

TMP = tempfile.mkdtemp(prefix="babycare_paper_")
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


def read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


print('=== ① 静态接线 ===')
val = read('app/backend/validators.py')
for name in ('VALID_SUPPLEMENT_SUBSTANCES', 'VALID_STOOL_TEXTURES', 'VALID_STOOL_AMOUNTS'):
    chk(f'{name} =' in val, f'白名单 {name} 存在')
from validators import (VALID_SUPPLEMENT_SUBSTANCES, VALID_STOOL_TEXTURES,
                        VALID_STOOL_AMOUNTS, VALID_CARE_EVENT_TYPES,
                        VALID_DOSE_UNITS)  # noqa: E402
chk({'AD', 'D3', 'DHA'} <= VALID_SUPPLEMENT_SUBSTANCES, '补剂白名单含大写缩写 AD/D3/DHA',
    VALID_SUPPLEMENT_SUBSTANCES)
chk({'稀水', '糊状', '软条', '干硬'} <= VALID_STOOL_TEXTURES, '性状白名单含纸质本取值')
chk({'少', '中', '多'} <= VALID_STOOL_AMOUNTS, '大便量白名单含纸质本取值')
chk('wash_face' in VALID_CARE_EVENT_TYPES and 'roll_over' in VALID_CARE_EVENT_TYPES,
    '照护白名单含洗脸与早教打卡类型')

srv = read('app/backend/server.py')
chk('substance TEXT DEFAULT' in srv, 'care_events DDL 有 substance 列')
chk('stool_texture TEXT DEFAULT' in srv and 'stool_amount TEXT DEFAULT' in srv,
    'diaper_records DDL 有性状/量列')
chk("_ensure_column('care_events', \"substance" in srv, '迁移兜底补 substance 列（老库不崩）')
chk("_ensure_column('diaper_records', 'stool_texture" in srv
    and "_ensure_column('diaper_records', 'stool_amount" in srv,
    '迁移兜底补性状/量列（老库不崩）')

ce = read('app/backend/blueprints/care_events.py')
# 补剂种类不能走 validate_enum：它 lower() 会把 D3 变 d3，合法值被 400
sub_block = ce.split('# 补剂种类：只对 supplement 有意义', 1)[-1].split('if "note" in data:', 1)[0]
# 判「函数调用」而不是关键词：注释里明确写了「不能用 validate_enum」，
# 搜裸词会被注释撞上（记忆里的子串误判坑）。必须带括号才是真调用。
chk('validate_enum(' not in sub_block and 'VALID_SUPPLEMENT_SUBSTANCES' in sub_block,
    '补剂种类用精确匹配白名单（不经过 validate_enum 的 lower，保住大写缩写）', sub_block[:120])
dia = read('app/backend/blueprints/diaper.py')
chk('stool_texture' in dia and 'stool_amount' in dia
    and dia.count('stool_texture, stool_amount') >= 2,
    '尿布写入端三处 INSERT/UPDATE 列清单都带性状/量（POST/PUT/批量）',
    dia.count('stool_texture, stool_amount'))

ana = read('app/backend/blueprints/analytics.py')
# 切片到「下一条数据源」为止，不能用 '),' —— 元组内部就有 '),'，会把切片截在第一列。
diaper_src = ana.split('("diaper", "diaper_records"', 1)[-1].split('("growth", "growth_records"', 1)[0]
care_src = ana.split('("care", "care_events"', 1)[-1].split('("teething", "teething_records"', 1)[0]
chk('stool_texture' in diaper_src and 'stool_amount' in diaper_src,
    '时间线 diaper 数据源带性状/量列（不加前端拿不到字段）', diaper_src)
chk('substance' in care_src, '时间线 care 数据源带 substance 列', care_src)

baby = read('app/backend/blueprints/babies.py')
chk("'stool_texture', '大便性状'" in baby and "'stool_amount', '大便量'" in baby,
    'CSV 尿布表加中文表头「大便性状/大便量」')
chk("('substance', '补剂种类')" in baby, 'CSV 照护表加中文表头「补剂种类」')

ai = read('app/backend/ai_tools.py')
chk('supplement_by_substance' in ai, 'AI analyze 输出补剂种类统计（用户选「要统计」）')

js = read('app/frontend/js/app.js')
idx = read('app/frontend/index.html')
chk('CARE_SUBSTANCES' in js and "id=\"careSubstance\"" in js, '前端补剂种类下拉存在')
chk('body.substance = document.getElementById(\'careSubstance\')' in js,
    '前端提交时收集 substance（只写表单不提交 = 白填）')
chk('id="diaperTexture"' in js and 'id="diaperAmount"' in js, '尿布新增表单有性状/量下拉')
chk('id="editDiaperTexture"' in js and 'id="editDiaperAmount"' in js, '尿布编辑表单有性状/量下拉')
chk(js.count('stool_texture:') >= 2 and js.count('stool_amount:') >= 2,
    '尿布新增+编辑提交都收集性状/量', (js.count('stool_texture:'), js.count('stool_amount:')))
chk('id="earlyLearnBtn"' in idx and 'function showEarlyLearnModal' in js
    and "body.querySelectorAll('.early-checkin-btn')" in js,
    '早教打卡入口 + 动态按钮在插入函数内绑定（铁律：别只写弹窗没有入口）')

# 下游可用性：记了还得「搜得到 / 看得到」，否则新字段等于白记
srch = read('app/backend/blueprints/search.py')
care_line = srch.split('("care", "care_events"', 1)[-1].split('),', 1)[0]
dia_line = srch.split('("diaper", "diaper_records"', 1)[-1].split('),', 1)[0]
chk('"substance"' in care_line, '搜索 care 文本列含 substance（否则搜「益生菌」搜不到补剂）', care_line)
chk('"stool_texture"' in dia_line and '"stool_amount"' in dia_line,
    '搜索 diaper 文本列含性状/量（否则搜「糊状」搜不到）', dia_line)
chk("id=\"careTodayEarly\"" in idx and "id=\"careTodaySupplement\"" in idx,
    '照护统计栏有早教/补剂 chip')
chk('careTodayEarly' in js and 'earlyCount' in js and 'careTodaySupplement' in js,
    'renderCareTodayStats 统计早教项数与补剂次数')
chk('function markEarlyCheckedToday' in js and "classList.add('checked')" in js
    and '.early-checkin-btn.checked' in read('app/frontend/css/main.css'),
    '早教弹窗回显今日已打卡（纸质本的打勾体验）')
# 进度可见：统计栏与弹窗都要显示「已完成 / 总数」，否则家长不知道还差几项
chk('id="careEarlyTotal"' in idx and 'careEarlyTotal' in js
    and "CARE_EVENT_TYPES.filter(t => t.group).length" in js,
    '早教总数从清单现算（不写死，加减项目自动跟着变）')
chk('id="earlyProgress"' in js and 'function updateEarlyProgress' in js
    and 'updateEarlyProgress()' in js,
    '早教弹窗显示今日进度并在打卡后即时刷新')

import re as _re  # noqa: E402  （本文件先做静态读取再判，此处集中放在使用点之前）


# 批量打卡：一次补 5 项不该发 5 轮请求。切出 submitEarlyBatch 函数体再判，
# 避免"函数名在旁边就算有"这种假绿。
_batch = js.split('function submitEarlyBatch', 1)[-1].split('\nfunction ', 1)[0]
_toggle = js.split('function toggleEarlySelect', 1)[-1].split('\nfunction ', 1)[0]
chk('id="earlySubmitBtn"' in js and 'function submitEarlyBatch' in js
    and "addEventListener('click', submitEarlyBatch)" in js,
    '早教弹窗有批量提交按钮并已绑定（写按钮不绑 = 死按钮）')
chk('Promise.all' in _batch and ".early-checkin-btn.selected" in _batch,
    '批量打卡一次并发提交全部选中项（而不是逐项串行）')
chk('failCount === 0' in _batch and "hideModal('recordModal')" in _batch,
    '有失败就不关窗，让家长看见哪几项没打上')
chk('api(' not in _toggle and 'fetch(' not in _toggle,
    '点选/取消只是本地状态，不发请求（省事的前提是不打服务器）', _toggle[:120])
chk("classList.toggle('selected')" in _toggle and 'function updateEarlySelection' in js
    and '.early-checkin-btn.selected' in read('app/frontend/css/main.css'),
    '选中态有独立样式并可取消（与已打卡的 checked 分开，否则分不清「选了」和「做过了」）')

# 报表页「照护」tab：照护/早教记了 30 天，报表页一条看不到 = 记了看不见
# ⚠ 不能只判 "case 'care':" —— 页面跳转那两处也有同样的 case（2598/7421 行），
# 那样判是恒真的假绿。必须判到「分支体内真的调了 loadCareReport」。
_care_branch = "case 'care':\n            loadCareReport(startStr, endStr);\n            break;"
chk('data-tab="care"' in idx, '报表页有「照护」tab（index.html）')
chk(_care_branch in js,
    '切到照护 tab 会真正加载照护报表（写 tab 不写分支 = 点了没反应）')
chk('function loadCareReport' in js,
    '照护报表有独立实现（否则上面那条只能靠 case 里一句不存在的调用成立）')
_care_rep = js.split('function loadCareReport', 1)[-1].split('\nfunction ', 1)[0]
_fetch_all = js.split('function fetchAllCareInRange', 1)[-1].split('\nfunction ', 1)[0]
chk('fetchAllCareInRange(startStr, endStr)' in _care_rep
    and 'start: startStr' in _fetch_all and 'end: endStr' in _fetch_all,
    '照护报表按 30 天区间拉 care-events（不是拉全量再前端筛）')
chk('new Set(earlyItems.map(t => t.value))' in _care_rep,
    '早教项目清单从类型真值源现算（不在报表里另抄一份 16 项）')
chk('earlyDone.size' in _care_rep and 'earlyRecords.length' in _care_rep,
    '早教同时给「覆盖几项」与「做了多少次」（只给一个会误读）')
chk("r.substance || '未填种类'" in _care_rep,
    '补剂按种类分（AD/D3/DHA 才是家长关心的颗粒度）')
chk('if (res.has_more && acc.length < maxRecords) return next(acc.length);' in _fetch_all
    and 'offset: String(offset)' in _fetch_all and 'acc.push' in _fetch_all,
    '超过单次 2000 条会翻页取全（截断会把总次数/覆盖/补剂全算小）', _fetch_all[:80])
chk('res.truncated' in _care_rep and '20000' in _fetch_all,
    '只有撞到兜底上限才提示（把「提示了但还是错的数字」换成取全）')
_draw_care = js.split('function drawCareTrendChart', 1)[-1].split('\n// 绘制成长趋势图', 1)[0]
chk('function drawCareTrendChart' in js and 'drawCareTrendChart(records, earlySet)' in _care_rep,
    '照护报表画每日趋势图（有卡片没图 = 看不出变化）')
chk('new Set([...Object.keys(earlyByDay), ...Object.keys(dailyByDay)])' in _draw_care,
    '趋势图日期取两边并集（只按一边取，只做早教的那天会从图上消失）')
chk(bool(_re.search(r'\.report-tabs \{[^}]*overflow-x:\s*auto', read('app/frontend/css/main.css'))),
    '报表 5 个 tab 在窄屏可横向滚动（否则最后一个 tab 被挤掉）')

# 早教 tab 必须由后端筛。前端在 500 条窗口里自己挑会漏记录：
# 洗澡/喝水记多了，早教就被挤出窗口，tab 显示「暂无记录」而记录还在库里。
_care_page = js.split('function loadCarePage', 1)[-1].split('\nfunction ', 1)[0]
chk("params.set('types', earlyKeys.join(','))" in _care_page,
    '早教 tab 用 types= 交给后端筛（16 项多类型）')
chk('earlySet.has(r.event_type)' not in _care_page,
    '早教 tab 不再前端过滤（前端过滤会漏记录、分页也算错）')
_care_src = read('app/backend/blueprints/care_events.py')
chk("request.args.get(\"types\")" in _care_src,
    '后端 list_care_events 认 types= 参数')
# 纯参数打出的 500：types 重复 4 万次时全部合法，拼出的 IN (?,?,…) 会撞 SQLite
# 变量上限 → 500「数据库操作失败」。去重后最多 25 个占位符（白名单本身 25 个）。
chk('if item not in seen:' in _care_src and 'seen.add(item)' in _care_src,
    'types 去重后再拼 IN（不去重能被纯参数打出 500）')
chk('item[:32]' in _care_src,
    '非法类型只回显前 32 字（4 万个值的回显会放大响应体）')
# 真分页：多少条都得翻得完，不能像原来那样「写死 500 + 按钮只弹一句话」
chk('CARE_PAGE_SIZE' in js and "params.set('limit', String(CARE_PAGE_SIZE))" in _care_page,
    '照护列表用页长常量，不再写死 500')
chk("params.set('offset', String(offset))" in _care_page and 'careRows.concat(rows)' in _care_page,
    '「加载更多」按 offset 翻页并把新一页拼在后面（不是重新拉一遍前 100 条）')
chk("loadCarePage(true)" in js and "showToast.info('已显示最近 500 条" not in js,
    '按钮真的去翻页，假提示已删除（假按钮比没有按钮更糟）')

# 翻页的两种事故：连点两次发同 offset（同一批 append 两遍）、翻页失败把整列表换成一行报错
_care_fail = _care_page.split('if (!res.success) {', 1)[-1].split('return;', 1)[0]
chk('if (append)' in _care_fail and 'showToast.error' in _care_fail,
    '翻页失败只提示不清空列表（清空等于把刚翻出来的 100 条全抹掉）', _care_fail[:160])
chk('if (append && careLoading) return;' in _care_page,
    '连点「加载更多」被拦住（同一 offset 发两次会让同一批记录重复堆叠）')
chk('.catch(' in _care_page and 'careLoading = false' in _care_page,
    '网络层异常也会解锁（否则 careLoading 卡住，按钮再也点不动）')
_early_empty = js.split('function careEmptyTip', 1)[-1].split('\nfunction ', 1)[0]
chk("carePageType === 'early'" in _early_empty and 'careEmptyTip()' in _care_page,
    '空态文案按当前 tab 说话（早教 tab 说「暂无照护记录、点上面的按钮」会让人找错按钮）')


def _js_array(name):
    m = _re.search(r'const %s = \[[^\]]*?\];' % name, js, _re.S)
    return set(_re.findall(r"'([^']+)'", m.group(0))) if m else None

fe_sub = _js_array('CARE_SUBSTANCES')
fe_unit = _js_array('CARE_DOSE_UNITS')
chk(fe_sub == set(VALID_SUPPLEMENT_SUBSTANCES),
    '前后端补剂种类白名单一致（否则前端能选、后端 400）',
    {'前端多': sorted((fe_sub or set()) - VALID_SUPPLEMENT_SUBSTANCES),
     '后端多': sorted(VALID_SUPPLEMENT_SUBSTANCES - (fe_sub or set()))})
chk(fe_unit == set(VALID_DOSE_UNITS),
    '前后端剂量单位白名单一致',
    {'前端多': sorted((fe_unit or set()) - VALID_DOSE_UNITS),
     '后端多': sorted(VALID_DOSE_UNITS - (fe_unit or set()))})
# 大便性状/量前端是模板内联的 option，逐值检查都在
chk(all(x in js for x in VALID_STOOL_TEXTURES) and all(x in js for x in VALID_STOOL_AMOUNTS),
    '前端尿布表单覆盖全部性状/量取值')

ana_src = read('app/backend/blueprints/analytics.py')
# 判「真的按 distinct 项统计」这段 SQL，而不是只判 'early_items' 这个键名
# （delta 元组里也有这个键名，判键名会被抹掉统计块后仍绿）。
chk('COUNT(DISTINCT event_type) FROM care_events' in ana_src
    and 'EARLY_TYPES_SQL' in ana_src and 'VALID_EARLY_LEARN_TYPES' in ana_src,
    '周期报告后端按 distinct 早教项统计（从 validators 单一真值源派生）')
chk("periodicCardHtml('早教'" in js and "periodicCardHtml('补剂'" in js,
    '周报前端渲染早教/补剂卡片')

print()
print('=== ② 动态正向 ===')
client = app.test_client()
with client.session_transaction() as sess:
    sess['authenticated'] = True
    sess['is_admin'] = True
    sess['user_id'] = 1

from utils import get_db  # noqa: E402
from datetime import datetime  # noqa: E402

today = datetime.now().strftime('%Y-%m-%d')
now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
with app.app_context():
    db = get_db()
    cur = db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?, ?, ?)",
                     ('纸质宝', '2023-01-01', 'other'))
    baby_id = cur.lastrowid
    db.commit()   # 不 commit 路由里 SELECT 看不到宝宝 → 全部 404

# 补剂种类：大写原样入库
r = client.post(f'/api/babies/{baby_id}/care-events', json={
    'event_type': 'supplement', 'start_time': now, 'substance': 'D3',
    'amount': 1, 'unit': '粒'})
sup = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200 and sup.get('substance') == 'D3',
    '补剂 POST 带 D3 → 200 且原样入库（小写化会在这里转红）', (r.status_code, sup.get('substance')))
# 洗脸 + 早教打卡
for t, label in [('wash_face', '洗脸'), ('roll_over', '翻身练习')]:
    r = client.post(f'/api/babies/{baby_id}/care-events', json={
        'event_type': t, 'start_time': now, 'duration_minutes': 5})
    chk(r.status_code == 200 and (r.get_json() or {}).get('data', {}).get('event_type') == t,
        f'{label} POST → 200', r.status_code)

# 再多记几条非早教，验证早教 tab 由后端筛（不是前端在 500 条窗口里挑）
for t in ('bath', 'water', 'outdoor'):
    client.post(f'/api/babies/{baby_id}/care-events', json={
        'event_type': t, 'start_time': now, 'amount': 100, 'unit': 'ml'})

# types= 多类型筛选：早教 tab 的数据来源
EARLY_KEYS = 'touch,feel_ball,passive_exercise,gas_exercise,roll_over,pull_sit,vestibular,' \
             'track_card,grasp,foot_piano,language_eye,reading,music_bell,peekaboo,mirror,head_butt'
r = client.get(f'/api/babies/{baby_id}/care-events?types={EARLY_KEYS}')
_rows = (r.get_json() or {}).get('data') or []
_early_set = set(EARLY_KEYS.split(','))
chk(r.status_code == 200 and bool(_rows) and all(x['event_type'] in _early_set for x in _rows),
    'types= 只回早教那几类（早教 tab 依赖它，前端挑窗口会漏记录）',
    sorted({x['event_type'] for x in _rows}))
chk(not any(x['event_type'] in ('bath', 'water', 'outdoor', 'supplement') for x in _rows),
    'types= 不把洗澡/喝水/补剂混进来', [x['event_type'] for x in _rows])
r = client.get(f'/api/babies/{baby_id}/care-events?types=touch,no_such_type')
chk(r.status_code == 400, 'types= 里拼错类型直接 400（静默少筛会混进别的类型）', r.status_code)
r = client.get(f'/api/babies/{baby_id}/care-events?type=bath&types=touch,roll_over')
chk(r.status_code == 400, 'type 与 types 同时传被拒（否则 AND 成空列表，看着像没记过）',
    r.status_code)
# 不带 types 时行为不变：所有类型都在
r = client.get(f'/api/babies/{baby_id}/care-events')
_all = (r.get_json() or {}).get('data') or []
chk(any(x['event_type'] == 'bath' for x in _all) and any(x['event_type'] in _early_set for x in _all),
    '不带 types 时仍是全类型列表（加筛选不能改默认行为）',
    sorted({x['event_type'] for x in _all}))

# 分页：照护页的「加载更多」原先只弹一句「已显示最近 500 条」，是个假按钮
_p0 = client.get(f'/api/babies/{baby_id}/care-events?limit=2').get_json() or {}
_p1 = client.get(f'/api/babies/{baby_id}/care-events?limit=2&offset=2').get_json() or {}
_ids0 = [x['id'] for x in (_p0.get('data') or [])]
_ids1 = [x['id'] for x in (_p1.get('data') or [])]
chk(len(_ids0) == 2 and _p0.get('has_more') is True,
    'limit=2 首页回两条且 has_more=true（加载更多的显示条件）',
    (len(_ids0), _p0.get('has_more')))
chk(bool(_ids1) and not (set(_ids0) & set(_ids1)),
    'offset=2 拿到的是下一批，与首页不重叠（否则「加载更多」重复堆同几条）', (_ids0, _ids1))
chk(_p0.get('total', 0) >= 4, 'total 回总数（按钮上「还有 N 条」用它算）', _p0.get('total'))
_over = client.get(f'/api/babies/{baby_id}/care-events?limit=2&offset=9999').get_json() or {}
chk((_over.get('data') or []) == [] and _over.get('has_more') is False,
    'offset 越过总数回空且 has_more=false（按钮该消失）',
    (_over.get('data'), _over.get('has_more')))

# 输入放大：重复 4 万个「合法」类型曾撞 SQLite 变量上限 → 500。
# 去重之后只 1 个占位符，行为必须与「只传一个 bath」完全一致。
_dup_types = client.get(f'/api/babies/{baby_id}/care-events?types=' + ','.join(['bath'] * 40000))
_j = _dup_types.get_json() or {}
_single = client.get(f'/api/babies/{baby_id}/care-events?types=bath').get_json() or {}
chk(_dup_types.status_code == 200
    and len(_j.get('data') or []) == len(_single.get('data') or [])
    and _j.get('total') == _single.get('total'),
    '重复 4 万个合法类型 = 只传一次的结果（去重生效，不撞变量上限）',
    (_dup_types.status_code, _j.get('total'), _single.get('total')))
_big_bad = client.get(f'/api/babies/{baby_id}/care-events?types=' + ','.join(['zzz'] * 40000))
_bad_msg = (_big_bad.get_json() or {}).get('message') or ''
chk(_big_bad.status_code == 400 and len(_bad_msg) < 80,
    '4 万个非法类型回 400 且回显被截断（响应体不放大）',
    (_big_bad.status_code, len(_bad_msg)))

# 大便性状/量：POST + PUT
r = client.post(f'/api/babies/{baby_id}/diaper', json={
    'change_time': now, 'diaper_type': 'dirty', 'stool_texture': '糊状', 'stool_amount': '中'})
chk(r.status_code == 200, '大便 POST 带性状/量 → 200', r.status_code)
with app.app_context():
    db = get_db()
    drow = db.execute("SELECT * FROM diaper_records WHERE baby_id = ? ORDER BY id DESC LIMIT 1",
                      (baby_id,)).fetchone()
did = drow['id']
chk(drow['stool_texture'] == '糊状' and drow['stool_amount'] == '中',
    '性状/量真正写进 diaper_records', (drow['stool_texture'], drow['stool_amount']))
r = client.put(f'/api/babies/{baby_id}/diaper/{did}', json={
    'change_time': now, 'diaper_type': 'dirty', 'stool_texture': '软条', 'stool_amount': '多'})
chk(r.status_code == 200, '大便 PUT 改性状/量 → 200', r.status_code)
with app.app_context():
    db = get_db()
    drow = db.execute("SELECT stool_texture, stool_amount FROM diaper_records WHERE id = ?",
                      (did,)).fetchone()
chk(drow['stool_texture'] == '软条' and drow['stool_amount'] == '多',
    'PUT 后性状/量真的改了', (drow['stool_texture'], drow['stool_amount']))

# 时间线：四类的新字段都要能读到（后端列映射断了这里就空）
# 搜索：补剂种类 / 大便性状要被搜到（只改静态文本列不写库验证 = 假判据）
def search_q(q):
    rr = client.get(f'/api/babies/{baby_id}/search?q={q}')
    jj = (rr.get_json() or {})
    return rr.status_code, (jj.get('data') or jj.get('hits') or [])


code, hs = search_q('D3')
chk(code == 200 and any(h.get('type') == 'care' for h in hs),
    '搜「D3」命中补剂记录（substance 已进搜索文本列）', hs[:2])
# 注意：上面 PUT 已把性状改成「软条」，搜旧值「糊状」必然落空，别拿它当判据
code, hs = search_q('软条')
dia_hs = [h for h in hs if h.get('type') == 'diaper']
chk(code == 200 and bool(dia_hs) and '软条' in (dia_hs[0].get('snippet') or ''),
    '搜「软条」命中大便记录且摘要含性状（性状已进搜索文本列）', hs[:2])

r = client.get(f'/api/babies/{baby_id}/timeline?type=care&from={today}&to={today}')
tl_care = (r.get_json() or {}).get('data') or []
sub_ev = [e for e in tl_care if e.get('event_type') == 'supplement']
chk(bool(sub_ev) and sub_ev[0].get('substance') == 'D3',
    '时间线 care 条目带 substance=D3', sub_ev[:1])
r = client.get(f'/api/babies/{baby_id}/timeline?type=diaper&from={today}&to={today}')
tl_dia = (r.get_json() or {}).get('data') or []
chk(bool(tl_dia) and tl_dia[0].get('stool_texture') == '软条'
    and tl_dia[0].get('stool_amount') == '多',
    '时间线 diaper 条目带性状/量', tl_dia[:1])

# CSV：中文表头 + 中文值，不露英文键
r = client.get(f'/api/babies/{baby_id}/export-table?table=diaper')
text = r.data.decode('utf-8-sig')
chk(r.status_code == 200 and '大便性状' in text and '软条' in text and '多' in text,
    '尿布 CSV 有中文表头与性状/量中文值', text.splitlines()[:2])
r = client.get(f'/api/babies/{baby_id}/export-table?table=care')
text_c = r.data.decode('utf-8-sig')
chk('补剂种类' in text_c and 'D3' in text_c and '洗脸' in text_c and '翻身练习' in text_c,
    '照护 CSV 有补剂种类/洗脸/早教中文标签', text_c.splitlines()[:2])

# 尿布报表要汇总性状/量（记了性状却看不到趋势 = 白记）
r = client.get(f'/api/babies/{baby_id}/diaper/report')
drep = (r.get_json() or {}).get('data') or {}
chk(r.status_code == 200 and (drep.get('stool_texture_distribution') or {}).get('软条') == 1,
    '尿布报表汇总大便性状（软条 1 次）', drep.get('stool_texture_distribution'))
chk((drep.get('stool_amount_distribution') or {}).get('多') == 1,
    '尿布报表汇总大便量（多 1 次）', drep.get('stool_amount_distribution'))
chk('stool_texture' in js and '大便性状' in js and 'textureText' in js,
    '前端尿布报表展示大便性状分布')

# 周报（家长最常看的「这周怎么样」）：早教/补剂必须进卡片，否则刚记的等于白记
r = client.get(f'/api/babies/{baby_id}/periodic-report?period=week')
per_cur = ((r.get_json() or {}).get('data') or {}).get('current') or {}
chk(r.status_code == 200 and per_cur.get('early_items') == 1,
    '周报 current.early_items = 1（本周完成 1 项早教，同项多次不重复计）', per_cur)
chk(per_cur.get('supplement_count') == 1,
    '周报 current.supplement_count = 1（本周补剂 1 次）', per_cur)

# AI 对话内记照护：用户说「刚洗澡了 / 喂了 D3」要能被识别成 care 并弹确认卡
import ai_writer  # noqa: E402
AW = read('app/backend/ai_writer.py')
chk("'care'," in AW.split('AUTO_RECORD_TYPES = (', 1)[-1].split(')', 1)[0],
    'AUTO_RECORD_TYPES 含 care（不在白名单会被当 none 静默丢掉）')
chk('{care_types}' in AW and 'def _care_type_hints' in AW
    and 'CARE_EVENT_TYPE_LABEL' in AW,
    '识别 prompt 的照护类型对照从标签真值源生成（不另抄一份）')

# AI 的中文统计（by_type_label / early.by_item）以中文标签为字典键：
# 两个类型一旦重名，两类计数会被静默并成一条（比如「抚触」既是 massage 又是 touch）。
from blueprints.care_events import CARE_EVENT_TYPE_LABEL  # noqa: E402
_dups = [k for k, n in Counter(CARE_EVENT_TYPE_LABEL.values()).items() if n > 1]
chk(not _dups, '照护中文标签互不重复（重名会让 AI 的中文统计并条）', _dups)
chk('CARE_EVENT_TYPE_LABEL.get(t, t)' in ai,
    'AI 统计用标签真值源翻中文（另抄一份迟早走岔）')
chk("care: {" in js and "label: '日常照护'" in js
    and "care-events`, {" in js,
    '前端 AIW_TYPES.care 存在且保存打到 care-events')

# 打桩 LLM：验证 type=care 真的能透传（白名单生效），而不是被降成 none
_orig_call = ai_writer._call_llm_for_generation
try:
    ai_writer._call_llm_for_generation = lambda prompt, max_tokens=0: (
        True, '{"type":"care","record":{"start_time":"2026-12-14 20:00:00","event_type":"roll_over","duration_minutes":5}}')
    ok_care, res_care = ai_writer.extract_auto_record('今天做了翻身练习')
finally:
    ai_writer._call_llm_for_generation = _orig_call
chk(ok_care and (res_care or {}).get('type') == 'care'
    and (res_care or {}).get('record', {}).get('event_type') == 'roll_over',
    'extract_auto_record 能把 care 识别结果透传给确认卡', res_care)

# 模型偶尔给中文类型「洗澡」：必须在识别层就翻成英文键，
# 否则用户点「记下来」才收到 400（确认卡上看不出来）
try:
    ai_writer._call_llm_for_generation = lambda prompt, max_tokens=0: (
        True, '{"type":"care","record":{"start_time":"2026-12-14 20:00:00","event_type":"洗澡"}}')
    ok_cn, res_cn = ai_writer.extract_auto_record('刚洗澡了')
finally:
    ai_writer._call_llm_for_generation = _orig_call
chk(ok_cn and (res_cn or {}).get('record', {}).get('event_type') == 'bath',
    '中文照护类型被归一成英文键（否则点「记下来」才 400）', res_cn)

# AI 能改/删照护：否则用户说「刚才那条洗澡改成 30 分钟」，小萌只能回「我改不了」
with app.app_context():
    db = get_db()
    cur = db.execute(
        "INSERT INTO care_events (baby_id, event_type, start_time, duration_minutes, note)"
        " VALUES (?, 'bath', ?, 15, '')", (baby_id, now))
    aid = cur.lastrowid
    db.commit()
    import ai_tools as _ai
    up = _ai.execute_tool('update_record', {
        'record_type': 'care', 'record_id': aid,
        'fields': {'duration_minutes': 30, 'event_type': 'wash_face'}}, db, baby_id)
    row_up = db.execute('SELECT event_type, duration_minutes FROM care_events WHERE id = ?',
                        (aid,)).fetchone()
    chk(up.get('success') and row_up['event_type'] == 'wash_face'
        and row_up['duration_minutes'] == 30,
        'AI update_record 能改照护类型与时长', (up, dict(row_up) if row_up else None))
    dl = _ai.execute_tool('delete_record', {
        'record_type': 'care', 'record_id': aid, 'confirm': True}, db, baby_id)
    gone = db.execute('SELECT 1 FROM care_events WHERE id = ?', (aid,)).fetchone()
    chk(dl.get('success') and not gone, 'AI delete_record 能删照护记录（需 confirm）', dl)

# AI 统计：补剂按种类计数（用户明确要统计）
import ai_tools  # noqa: E402
with app.app_context():
    report = ai_tools.execute_tool('analyze_baby_data', {'days': 7}, get_db(), baby_id)
sub_stats = (report.get('care') or {}).get('supplement_by_substance') or {}
chk(report.get('success') and sub_stats.get('D3') == 1,
    'AI 补剂种类统计：D3 计 1 次', (report.get('success'), sub_stats))

# 模型只会照着键名念。给英文键它答「bath 1 次」「track_card 1 次」，
# 家长看到的是天书；给中文标签它才答得出「洗澡 1 次」「翻身练习」。
label_stats = (report.get('care') or {}).get('by_type_label') or {}
chk(label_stats.get('洗澡') == 1 and label_stats.get('营养补剂') == 1,
    'AI 照护统计给中文标签（不是 bath/supplement 英文键）', label_stats)
chk(not any(k in label_stats for k in ('bath', 'supplement', 'roll_over')),
    'AI 照护统计里不残留英文键', sorted(label_stats))

# 早教要能回答「做了几项」（去重）与「做了几次」（总次数），只给一个会误读
early_stats = (report.get('care') or {}).get('early') or {}
chk(early_stats.get('items') == 1 and early_stats.get('times') == 1
    and early_stats.get('total_items') == 16,
    'AI 早教统计：项数/次数/总项数分开给（本门禁只打进过 1 项翻身练习）', early_stats)
chk((early_stats.get('by_item') or {}).get('翻身练习') == 1,
    'AI 早教明细按中文项目名统计', early_stats.get('by_item'))

print()
print('=== ③ 动态负向 ===')
r = client.post(f'/api/babies/{baby_id}/care-events', json={
    'event_type': 'supplement', 'start_time': now, 'substance': '维生素K',
    'amount': 1, 'unit': '粒'})
chk(r.status_code == 400, '非法补剂种类被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/diaper', json={
    'change_time': now, 'diaper_type': 'dirty', 'stool_texture': '液态'})
chk(r.status_code == 400, '非法大便性状被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/diaper', json={
    'change_time': now, 'diaper_type': 'dirty', 'stool_amount': '巨多'})
chk(r.status_code == 400, '非法大便量被拒 400', r.status_code)
r = client.post(f'/api/babies/{baby_id}/diaper', json={
    'change_time': now, 'diaper_type': 'wet', 'stool_texture': '糊状'})
chk(r.status_code == 200, '非大便类型传性状不报错', r.status_code)
with app.app_context():
    db = get_db()
    wrow = db.execute("SELECT stool_texture FROM diaper_records WHERE baby_id = ? "
                      "AND diaper_type = 'wet' ORDER BY id DESC LIMIT 1", (baby_id,)).fetchone()
chk(wrow and not wrow['stool_texture'], '非大便类型性状归一化成空（不脏写）',
    dict(wrow) if wrow else None)

print()
print('=== ④ 真负向对照：抹掉字段接线后判据必须转红 ===')
# 对照位置必须是判据真正读的那个切片，否则「对照绿」不能证明判据有效。
broken_diaper_src = diaper_src.replace('("stool_texture", "stool_texture"), ', '')
chk(broken_diaper_src != diaper_src, '对照：确实从时间线 diaper 切片抹掉了 stool_texture')
chk('stool_texture' not in broken_diaper_src,
    '抹掉后静态判据「时间线 diaper 带性状」转红（非恒真）')

broken_baby = baby.replace("('stool_texture', '大便性状'), ('stool_amount', '大便量'),\n", '')
chk(broken_baby != baby, '对照：确实从 CSV 配置抹掉了性状/量表头')
chk("'stool_texture', '大便性状'" not in broken_baby,
    '抹掉后静态判据「CSV 大便性状表头」转红（非恒真）')

broken_ai = ai.replace('"supplement_by_substance": care_supplement_by_substance,', '')
chk(broken_ai != ai, '对照：确实从 AI 返回体抹掉了补剂种类统计')
chk('"supplement_by_substance"' not in broken_ai,
    '抹掉后静态判据「AI 补剂统计」转红（非恒真）')

broken_care_line = care_line.replace(', "substance"', '')
chk(broken_care_line != care_line and '"substance"' not in broken_care_line,
    '对照：确实从搜索 care 文本列抹掉了 substance（静态判据会转红）')

# 抹掉「按项去重」这个实现（改成 COUNT(*)）——静态判据靠这段 SQL 特征，必须转红
broken_ana = ana.replace('SELECT COUNT(DISTINCT event_type) FROM care_events',
                         'SELECT COUNT(*) FROM care_events')
chk(broken_ana != ana and 'COUNT(DISTINCT event_type) FROM care_events' not in broken_ana,
    '对照：确实把周期报告早教统计退化成计次（静态判据会转红）')

broken_auto = AW.replace("    'care',\n", '', 1)
chk(broken_auto != AW and "'care'," not in broken_auto.split('AUTO_RECORD_TYPES = (', 1)[-1].split(')', 1)[0],
    '对照：确实把 care 从 AUTO_RECORD_TYPES 抹掉（静态判据会转红）')

# 新增的两组判据（批量打卡 / 照护报表）同样要有对照，否则只是「看着写了」
broken_branch = js.replace(_care_branch, '')
chk(broken_branch != js and _care_branch not in broken_branch,
    '对照：确实抹掉了照护 tab 的加载分支（静态判据会转红）')

broken_union = _draw_care.replace(
    'Array.from(new Set([...Object.keys(earlyByDay), ...Object.keys(dailyByDay)]))',
    'Object.keys(dailyByDay)')
chk(broken_union != _draw_care
    and 'new Set([...Object.keys(earlyByDay), ...Object.keys(dailyByDay)])' not in broken_union,
    '对照：确实把趋势图日期退化成只看日常照护（静态判据会转红）')

broken_batch = _batch.replace('Promise.all', 'for (const _x of picked) {}')
chk(broken_batch != _batch and 'Promise.all' not in broken_batch,
    '对照：确实把批量打卡退回逐项串行（静态判据会转红）')

# 退回「前端在 500 条窗口里自己挑早教」——判据必须转红
broken_page = _care_page.replace("params.set('types', earlyKeys.join(','))", '')
broken_page += "rows = rows.filter(r => earlySet.has(r.event_type));"
chk(broken_page != _care_page
    and "params.set('types', earlyKeys.join(','))" not in broken_page
    and 'earlySet.has(r.event_type)' in broken_page,
    '对照：确实退回前端过滤早教（两条静态判据都会转红）')

# 退回假分页（无 offset、按钮只弹提示）——判据必须转红
broken_paging = _care_page.replace("    if (offset) params.set('offset', String(offset));\n", '')
chk(broken_paging != _care_page and "params.set('offset', String(offset))" not in broken_paging,
    '对照：确实抹掉了 offset（分页判据会转红）')
broken_btn = js.replace("loadCarePage(true);", "showToast.info('已显示最近 500 条');")
chk(broken_btn != js and 'loadCarePage(true)' not in broken_btn
    and "showToast.info('已显示最近 500 条" in broken_btn,
    '对照：确实把按钮退回只弹提示（假按钮判据会转红）')

# AI 中文标签 / 早教统计：抹掉实现后对应判据必须转红
broken_label = ai.replace('"by_type_label": {', '"by_type_label_removed": {')
chk(broken_label != ai and '"by_type_label": {' not in broken_label,
    '对照：确实抹掉了 by_type_label（中文标签判据会转红）')
broken_early = ai.replace('"early": {', '"early_removed": {')
chk(broken_early != ai and '"early": {' not in broken_early,
    '对照：确实抹掉了 early 统计（早教项数/次数判据会转红）')

# 标签重名判据：造一个重名，判据必须就能抓出来
_dup_probe = dict(CARE_EVENT_TYPE_LABEL)
_dup_probe["bath"] = _dup_probe["touch"]          # 洗澡 与 抚触 同名
_probe_dups = [k for k, n in Counter(_dup_probe.values()).items() if n > 1]
chk(_dup_probe != CARE_EVENT_TYPE_LABEL and _probe_dups,
    '对照：造一个重名标签后判据能抓到（非恒真）', _probe_dups)

# 翻页健壮性判据的对照：把实现改坏，对应判据必须转红
_broken_fail = _care_page.replace(_care_fail, _care_fail.replace('showToast.error', 'console.log'))
_broken_fail_slice = _broken_fail.split('if (!res.success) {', 1)[-1].split('return;', 1)[0]
chk(_broken_fail != _care_page and 'showToast.error' not in _broken_fail_slice,
    '对照：翻页失败改成静默/清空后判据转红（非恒真）')
_broken_guard = _care_page.replace('if (append && careLoading) return;', '')
chk(_broken_guard != _care_page and 'if (append && careLoading) return;' not in _broken_guard,
    '对照：去掉连点拦截后判据转红（非恒真）')
_broken_catch = _care_page.replace('.catch(', '.then(')
chk(_broken_catch != _care_page and '.catch(' not in _broken_catch,
    '对照：去掉 catch 后解锁判据转红（非恒真）')
_broken_tip = js.replace('careEmptyTip()', '""')
chk(_broken_tip != js and 'careEmptyTip()' not in _broken_tip,
    '对照：空态改回写死文案后判据转红（非恒真）')

# types 去重/截断判据的对照
_broken_dedupe = _care_src.replace('if item not in seen:', 'if True:')
chk(_broken_dedupe != _care_src and 'if item not in seen:' not in _broken_dedupe,
    '对照：去掉去重后判据转红（非恒真）')
_broken_trim = _care_src.replace('item[:32]', 'item')
chk(_broken_trim != _care_src and 'item[:32]' not in _broken_trim,
    '对照：去掉回显截断后判据转红（非恒真）')

# ---------------------------------------------------------------------------
# ⑤ 改类型后的字段归一化（HTTP PUT 与 AI update_record 必须同一口径）
#
# 背景：把一条「喝水 150ml」改成「洗澡」时，库里旧的 amount/unit 不会因为
# 类型变了就自动作废 —— 列表于是显示「洗澡 · 150ml」。更恶劣的是 PUT 的
# 可改列白名单漏了 substance：改补剂种类返回 200「已更新」，库里还是旧值
# （静默失效，只有导出给医生看时才发现）。
# ---------------------------------------------------------------------------
print()
print('=== ⑤ 改类型归一化（PUT / AI 就地改） ===')

_care_put_src = _care_src.split('def update_care_event', 1)[-1]
_care_norm_line = 'normalized = ("duration_minutes", "amount", "unit", "substance")'
_care_vcf_src = _care_src.split('def validate_care_fields(', 1)[-1].split(
    'def _validate_care_payload(', 1)[0]
chk('def validate_care_fields(' in _care_src and 'jsonify' not in _care_vcf_src,
    '照护校验是纯函数（不掺 Flask response，换来的才是 AI 与 HTTP 能共用一份）',
    'jsonify' in _care_vcf_src)
chk(_care_norm_line in _care_src,
    '归一化列含 substance（漏了它，改补剂种类会静默不生效）', _care_norm_line)
chk('type_changed' in _care_put_src and 'write_keys |= set(normalized)' in _care_put_src,
    'PUT 改了 event_type 就整体重算剂量三件套（不残留旧值）')
_ai_update_src = ai.split('def _run_update_record', 1)[-1]
chk('if record_type == "care" and "event_type" in changed:' in _ai_update_src
    and 'from blueprints.care_events import validate_care_fields' in _ai_update_src,
    'AI update_record 改照护类型时复用同一校验重算', _ai_update_src[:120])

# 动态：water(150ml) → bath，前端不会传 amount/unit，残留必须被清掉
_r = client.post(f'/api/babies/{baby_id}/care-events', json={
    'event_type': 'water', 'start_time': now, 'amount': 150, 'unit': 'ml'})
_wid = ((_r.get_json() or {}).get('data') or {}).get('id')
_r = client.put(f'/api/babies/{baby_id}/care-events/{_wid}', json={
    'event_type': 'bath', 'start_time': now, 'duration_minutes': 20, 'note': ''})
_d = (_r.get_json() or {}).get('data') or {}
chk(_r.status_code == 200 and _d.get('amount') is None and _d.get('unit') == '',
    'water→bath：残留的 150ml 被清掉（否则列表显示「洗澡 · 150ml」）',
    {k: _d.get(k) for k in ('event_type', 'amount', 'unit', 'duration_minutes')})
chk(_d.get('duration_minutes') == 20, 'water→bath：时长写入', _d.get('duration_minutes'))

# 动态：改补剂种类必须真落库（白名单漏列时这里转红）
_r = client.post(f'/api/babies/{baby_id}/care-events', json={
    'event_type': 'supplement', 'start_time': now, 'amount': 1, 'unit': '粒', 'substance': 'AD'})
_sid = ((_r.get_json() or {}).get('data') or {}).get('id')
_r = client.put(f'/api/babies/{baby_id}/care-events/{_sid}', json={
    'event_type': 'supplement', 'start_time': now, 'amount': 1, 'unit': '粒', 'substance': 'D3'})
chk(((_r.get_json() or {}).get('data') or {}).get('substance') == 'D3',
    'PUT 改补剂种类 AD→D3 真落库（静默失效会在这里转红）',
    ((_r.get_json() or {}).get('data') or {}).get('substance'))

# 动态：supplement → massage，剂量与种类都要跟着类型作废
_r = client.put(f'/api/babies/{baby_id}/care-events/{_sid}', json={
    'event_type': 'massage', 'start_time': now, 'duration_minutes': 10, 'note': ''})
_d = (_r.get_json() or {}).get('data') or {}
chk(_d.get('substance') == '' and _d.get('amount') is None and _d.get('unit') == '',
    'supplement→massage：种类/剂量一起清空（否则显示「抚触 · AD」）',
    {k: _d.get(k) for k in ('event_type', 'substance', 'amount', 'unit')})

# 动态：只改备注不能顺手把剂量清掉（归一化只该在类型变化时做）
_r = client.put(f'/api/babies/{baby_id}/care-events/{_wid}', json={
    'event_type': 'bath', 'start_time': now, 'note': '水温合适'})
_d = (_r.get_json() or {}).get('data') or {}
chk(_d.get('duration_minutes') == 20 and _d.get('note') == '水温合适',
    '只改备注不动其它字段', {k: _d.get(k) for k in ('duration_minutes', 'note')})

# 动态：AI update_record 走同一口径
import ai_tools  # noqa: E402
with app.app_context():
    _db2 = get_db()
    _r2 = ai_tools.execute_tool('update_record', {
        'record_type': 'care', 'record_id': _wid,
        'fields': {'event_type': 'water', 'amount': 120, 'unit': 'ml'}}, _db2, baby_id)
    _row = dict(_db2.execute(
        "SELECT * FROM care_events WHERE id = ?", (_wid,)).fetchone())
    _r3 = ai_tools.execute_tool('update_record', {
        'record_type': 'care', 'record_id': _wid,
        'fields': {'event_type': 'bath'}}, _db2, baby_id)
    _row2 = dict(_db2.execute(
        "SELECT * FROM care_events WHERE id = ?", (_wid,)).fetchone())
chk(_r2.get('success') and _row['event_type'] == 'water' and _row['amount'] == 120,
    'AI 改 bath→water 写入剂量', {k: _row.get(k) for k in ('event_type', 'amount')})
chk(_r3.get('success') and _row2['duration_minutes'] == 0 and _row2['amount'] is None,
    'AI 改 water→bath 同样清空剂量（与 PUT 同口径）',
    {k: _row2.get(k) for k in ('event_type', 'duration_minutes', 'amount')})

# 动态：「今天 19:20」这类相对日期+时刻组合必须能解析（模型最常这么写）
from validators import validate_datetime  # noqa: E402
from datetime import date, timedelta  # noqa: E402
_ok, _val, _err = ai_tools._parse_datetime('今天 19:20', '照护时间')
_yest = (date.today() - timedelta(days=1)).strftime('%Y-%m-%d')
_ok_y, _val_y, _ = ai_tools._parse_datetime('昨天 19点30', '照护时间')
chk(_ok and _val.endswith('19:20:00') and _val.startswith(date.today().strftime('%Y-%m-%d')),
    '「今天 19:20」解析成今天的 19:20', (_ok, _val))
chk(_ok_y and _val_y == f'{_yest} 19:30:00', '「昨天 19点30」解析成昨天 19:30',
    (_ok_y, _val_y))
# 对照：严格校验器本来不认这种写法 —— 证明上面的绿是新分支带来的，不是恒真
_vok, _vval, _ = validate_datetime('今天 19:20', '时间')
chk(not _vok, '对照：validate_datetime 仍不认相对写法（判据非恒真）', (_vok, _vval))

# 对照：把纯校验临时换成「不做类型归一化」的旧行为 → 残留必须重新出现
import blueprints.care_events as care_mod  # noqa: E402
_orig_vcf = care_mod.validate_care_fields


def _no_type_normalize(data, require_type=True):
    v, err = _orig_vcf(data, require_type)
    if err:
        return None, err
    for k in ('amount', 'unit', 'substance', 'duration_minutes'):
        if k in data:                  # 旧行为：原样保留，不按新类型作废
            v[k] = data[k]
    return v, err


try:
    care_mod.validate_care_fields = _no_type_normalize
    _rc = client.post(f'/api/babies/{baby_id}/care-events', json={
        'event_type': 'water', 'start_time': now, 'amount': 150, 'unit': 'ml'})
    _cid = ((_rc.get_json() or {}).get('data') or {}).get('id')
    _rc = client.put(f'/api/babies/{baby_id}/care-events/{_cid}', json={
        'event_type': 'bath', 'start_time': now, 'duration_minutes': 20, 'note': ''})
    _cd = (_rc.get_json() or {}).get('data') or {}
finally:
    care_mod.validate_care_fields = _orig_vcf
chk(_cd.get('amount') is not None,
    '对照：去掉类型归一化后 150ml 残留确实出现（动态判据非恒真）',
    {k: _cd.get(k) for k in ('event_type', 'amount', 'unit')})

# 静态对照：判据读的那两行抹掉后必须转红
chk(_care_src.replace(_care_norm_line, 'normalized = ("duration_minutes",)') != _care_src
    and _care_norm_line not in _care_src.replace(_care_norm_line, 'normalized = ("duration_minutes",)'),
    '对照：归一化列去掉 substance 后判据转红（非恒真）')
chk(_ai_update_src.replace('if record_type == "care" and "event_type" in changed:', 'if False:')
    != _ai_update_src
    and 'if record_type == "care" and "event_type" in changed:' not in
    _ai_update_src.replace('if record_type == "care" and "event_type" in changed:', 'if False:'),
    '对照：AI 改类型不重算时判据转红（非恒真）')

# 照护报表翻页判据的对照：退回「只取一页」必须转红
_broken_fetch = _fetch_all.replace(
    'if (res.has_more && acc.length < maxRecords) return next(acc.length);', '')
chk(_broken_fetch != _fetch_all
    and 'return next(acc.length)' not in _broken_fetch,
    '对照：去掉翻页后判据转红（只取一页 = 数字偏小，非恒真）')

print()
if fails:
    print(f'FAIL: {len(fails)} 项')
    for f in fails:
        print('  -', f)
    sys.exit(1)
print('全部通过')
sys.exit(0)
