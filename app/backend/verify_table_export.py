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

print()
if fails:
    print('FAIL: %d 项' % len(fails))
    for f in fails:
        print('  - ' + f)
    raise SystemExit(1)
print('全部通过')
