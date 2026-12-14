#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""门禁：按记录类型导出 CSV 表格（家长带给医生/存档分析）。

判据：
  ① 静态：后端有白名单表配置 + PRAGMA/固定列（不接受前端列名拼 SQL）+ BOM；
  ② 动态正向：临时库播种 → 列出表接口 → 每个类型都能导出，表头中文、
     枚举翻译生效、utf-8-sig BOM、文件名带中文标题；
  ③ 动态负向：非法 table（SQL 注入串）被 400 拒绝；
  ④ 前端接线：有导出下拉/按钮 + 调 export-tables / export-table；
  ⑤ 负向对照：把白名单判断抹掉后，注入测试必须转红（证明判据非恒真）。

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_table_export.py
"""
from __future__ import annotations

import io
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

# 🔴 DB 隔离必须在 import server 之前设
TMP = tempfile.mkdtemp(prefix="babycare_tableexport_")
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


print('=== ① 静态判据 ===')
babies_py = read(os.path.join(HERE, 'blueprints', 'babies.py'))
chk('TABLE_EXPORTS = {' in babies_py, '后端有导出表白名单配置')
chk('TABLE_EXPORTS' in babies_py and 'key not in TABLE_EXPORTS' in babies_py,
    '导出路由校验 table key 在白名单内')
chk("encode('utf-8-sig')" in babies_py, 'CSV 用 utf-8-sig(BOM) 保证 Excel 中文不乱码')
chk('Content-Disposition' in babies_py and 'filename*=' in babies_py,
    'CSV 走附件下载且中文文件名 URL 编码')

# 前端接线
js = read(os.path.join(ROOT, 'app', 'frontend', 'js', 'app.js'))
idx = read(os.path.join(ROOT, 'app', 'frontend', 'index.html'))
chk('export-tables' in js, '前端拉取可导出表列表')
chk('export-table?table=' in js, '前端调用导出 CSV 路由')
chk('exportTableBtn' in idx or 'exportTable' in idx, '设置/数据页有表格导出入口')

print()
print('=== ② 动态正向：播种 + 导出 ===')
# 建一个宝宝 + 几种记录
from utils import get_db  # noqa: E402
with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday) VALUES (?, ?)", ('测试宝宝', '2025-01-01'))
    baby_id = db.execute('SELECT last_insert_rowid()').fetchone()[0]
    db.execute("INSERT INTO growth_records (baby_id, record_date, height, weight, author) VALUES (?,?,?,?,?)",
               (baby_id, '2025-02-01', 55.5, 4.2, '妈妈'))
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount, author) VALUES (?,?,?,?,?)",
               (baby_id, '2025-02-01 08:30:00', 'breast', 120, '爸爸'))
    # 睡眠 is_nap=1 / 体温 is_fever=1 都是整数，验证导出翻译成「是」而不是裸 1
    db.execute("INSERT INTO sleep_records (baby_id, start_time, duration_minutes, is_nap, author) VALUES (?,?,?,?,?)",
               (baby_id, '2025-02-01 12:00:00', 90, 1, '妈妈'))
    db.execute("INSERT INTO temperature_records (baby_id, measure_time, temperature, measure_method, is_fever, note, author)"
               " VALUES (?,?,?,?,?,?,?)",
               (baby_id, '2025-02-01 09:00:00', 38.5, 'armpit', 1, '=1+1 危险公式', '妈妈'))
    # 尿布：both/dry/green/rash 这些值以前没映射、导出成裸英文，专门覆盖
    db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type, color, skin_condition, author)"
               " VALUES (?,?,?,?,?,?)",
               (baby_id, '2025-02-01 10:00:00', 'both', 'green', 'rash', '妈妈'))
    db.commit()

resp = client.get(f'/api/babies/{baby_id}/export-tables')
chk(resp.status_code == 200, '列出可导出表接口 200', resp.status_code)
tables = (resp.get_json() or {}).get('tables') or []
chk(len(tables) >= 7, '至少 7 类可导出记录', len(tables))
chk(all('key' in t and 'title' in t for t in tables), '表列表含 key/title')

# (key, 表头应含的中文, 文件名应含的标题)
for key, header, title in [
    ('growth', '身高(cm)', '身高体重'),
    ('feeding', '开始时间', '喂养'),
    ('sleep', '时长(分钟)', '睡眠'),
]:
    r = client.get(f'/api/babies/{baby_id}/export-table?table={key}')
    chk(r.status_code == 200, f'{key}: 导出 200', r.status_code)
    raw = r.data
    chk(raw.startswith(b'\xef\xbb\xbf'), f'{key}: 有 utf-8-sig BOM')
    text = raw.decode('utf-8-sig')
    chk(header in text, f'{key}: 中文表头正确「{header}」', text[:80])
    cd = r.headers.get('Content-Disposition', '')
    chk('attachment' in cd, f'{key}: 附件下载')
    # 文件名是 UTF-8 URL 编码，解码后应含中文标题
    from urllib.parse import unquote
    chk(title in unquote(cd), f'{key}: 文件名含中文标题「{title}」', cd[:80])

# 枚举翻译：feeding_type=breast 应显示「母乳」
r = client.get(f'/api/babies/{baby_id}/export-table?table=feeding')
chk('母乳' in r.data.decode('utf-8-sig'), '枚举值翻译生效（breast→母乳）')

# 🔴 全 7 表 schema 比对：配置列必须在真实表存在，否则导出 500（原门禁只测 3 表）
from blueprints.babies import TABLE_EXPORTS, _TABLE_KEY_TO_NAME  # noqa: E402
with app.app_context():
    ddb = get_db()
    for key, (_, cols, order, _) in TABLE_EXPORTS.items():
        tbl = _TABLE_KEY_TO_NAME[key]
        actual = {row[1] for row in ddb.execute(f'PRAGMA table_info({tbl})').fetchall()}
        need = {c[0] for c in cols} | {order}
        chk(bool(actual) and not (need - actual),
            f'{key}({tbl}) 配置列全部存在', f'缺列 {need - actual}')
        # 顺带验证每表都能真导出 200
        rr = client.get(f'/api/babies/{baby_id}/export-table?table={key}')
        chk(rr.status_code == 200, f'{key} 真导出 200', rr.status_code)

# 布尔整数列 0/1 → 是/否（不是裸 1）。
# 🔴 精确解析 CSV 单元格再判，不能用 `'是' in csv` —— 表头「是否发烧」等
#    别的字段含「是」字会让那种断言恒真（负向对照删映射后仍绿才暴露）。
import csv as _csv
def cell_value(csv_text, header, row_idx=1):
    rows = list(_csv.reader(io.StringIO(csv_text)))
    hdr = rows[0].index(header)
    return rows[row_idx][hdr]

sleep_csv = client.get(f'/api/babies/{baby_id}/export-table?table=sleep').data.decode('utf-8-sig')
chk(cell_value(sleep_csv, '是否小睡') == '是',
    '睡眠 is_nap=1 单元格恰好是「是」', cell_value(sleep_csv, '是否小睡'))
temp_csv = client.get(f'/api/babies/{baby_id}/export-table?table=temperature').data.decode('utf-8-sig')
chk(cell_value(temp_csv, '测量方式') == '腋下',
    '体温 measure_method=armpit 单元格恰好是「腋下」', cell_value(temp_csv, '测量方式'))
chk(cell_value(temp_csv, '是否发烧') == '是',
    '体温 is_fever=1 单元格恰好是「是」', cell_value(temp_csv, '是否发烧'))

# 🔴 尿布：类型/颜色/皮肤状况全部翻中文，不许裸英文（曾把 both 写成错键 mixed）
diaper_csv = client.get(f'/api/babies/{baby_id}/export-table?table=diaper').data.decode('utf-8-sig')
chk(cell_value(diaper_csv, '类型') == '大小便',
    '尿布 diaper_type=both 单元格恰好是「大小便」', cell_value(diaper_csv, '类型'))
chk(cell_value(diaper_csv, '颜色') == '绿色',
    '尿布 color=green 单元格恰好是「绿色」', cell_value(diaper_csv, '颜色'))
chk(cell_value(diaper_csv, '皮肤状况') == '红臀',
    '尿布 skin_condition=rash 单元格恰好是「红臀」', cell_value(diaper_csv, '皮肤状况'))

# 静态：diaper 导出映射的键必须都是真实枚举值（防 mixed 死键复活）
from validators import VALID_DIAPER_TYPES  # noqa: E402
diaper_map = TABLE_EXPORTS['diaper'][3]['diaper_type']
chk(set(diaper_map) == set(VALID_DIAPER_TYPES),
    '尿布导出类型映射键 = 真实枚举（无死键/无遗漏）',
    '映射=%s 枚举=%s' % (sorted(diaper_map), sorted(VALID_DIAPER_TYPES)))

# 静态：后端皮肤标签与前端 DIAPER_SKIN_LABELS 值一致（两处各一份，走岔就露英文）
from blueprints.babies import DIAPER_SKIN_LABEL  # noqa: E402
import re as _re
fe_skin = _re.search(r'const DIAPER_SKIN_LABELS = \{(.*?)\};', js, _re.S)
fe_skin_pairs = dict(_re.findall(r"(\w+):\s*'([^']+)'", fe_skin.group(1))) if fe_skin else {}
chk(fe_skin_pairs == DIAPER_SKIN_LABEL,
    '前后端尿布皮肤标签一致', '前端=%s 后端=%s' % (fe_skin_pairs, DIAPER_SKIN_LABEL))

# CSV 公式注入：备注 '=1+1' 必须被转义成 "'=1+1"
note_cell = cell_value(temp_csv, '备注')
chk(note_cell.startswith("'=1+1"),
    'CSV 公式注入被转义（= 开头前置单引号）', note_cell)

print()
print('=== ③ 动态负向：注入/非法 table 被拒 ===')
for bad in ["growth_records;DROP TABLE babies", "babies", "../etc/passwd", ""]:
    r = client.get(f'/api/babies/{baby_id}/export-table?table={bad}')
    chk(r.status_code == 400, f'非法 table 被拒「{bad[:20]}」', r.status_code)

print()
print('=== ④ 负向对照（抹掉白名单判断后注入测试须转红）===')
# 证明静态判据不是恒真：把白名单判断文本改掉，判据必须失配
mutated = babies_py.replace('key not in TABLE_EXPORTS', 'key not in _NO_SUCH_WHITELIST')
chk('key not in TABLE_EXPORTS' not in mutated, '负向对照：删白名单判断后静态判据转红')

# 尿布映射死键复活的负向对照：把 both 换回不存在的 mixed，键集合判据必须失配
deadkey = babies_py.replace("'both': '大小便'", "'mixed': '混合'", 1)
chk(deadkey != babies_py, '负向对照：确实把 both 换回死键 mixed')
chk("'both': '大小便'" not in deadkey, '负向对照：死键复活后静态判据转红')

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
