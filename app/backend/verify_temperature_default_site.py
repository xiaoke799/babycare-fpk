#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""体温「测量部位」默认值三条录入路径一致性（第三十轮 · 全面检查）

写入端有三条路：手工表单（index.html 的 tempMethod 首项「耳温枪」）、
POST /api/babies/<id>/temperatures（health.add_temperature 缺省 'ear'）、
AI 录入（ai_writer 抽取 → 确认表单 → 同一 POST）。
此前 AI 路径的抽取默认与 app.js 确认表单 fallback 都写 'armpit'（阈值 37.5），
于是同一个 37.8℃ 读数：AI 记的判发热、手工表单记的不判发热；
ai_writer 的 prompt 枚举还多一个表里不存在的 forehead。

本脚本把三条路径的默认值钉在同一处（ear，阈值 38.0），并真跑接口验证。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import sqlite3

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_tempsite_verify_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB

_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402
import ai_writer  # noqa: E402

passed = 0
failed = 0


def chk(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("  [OK]   " + name)
    else:
        failed += 1
        print("  [XX]   " + name + (("  -> " + str(extra)) if extra else ""))


print("=== 0. 源码侧：三条路径的默认值 ===")
with open(os.path.join(BACKEND, "ai_writer.py"), encoding="utf-8") as fh:
    aw_src = fh.read()
with open(os.path.join(BACKEND, "blueprints", "health.py"), encoding="utf-8") as fh:
    hp_src = fh.read()
with open(os.path.join(BACKEND, "..", "frontend", "js", "app.js"), encoding="utf-8") as fh:
    js_src = fh.read()

chk("ai_writer 抽取缺省部位 = ear",
    "'measure_location': data.get('measure_location') or 'ear'," in aw_src)
chk("ai_writer 不再把 armpit 当缺省", "data.get('measure_location', 'armpit')" not in aw_src)
chk("抽取 prompt 枚举只剩 4 个部位（表里真实存在的）",
    '"ear|armpit|oral|rectal"' in aw_src and "forehead" not in aw_src)
chk("app.js 确认表单 fallback = ear", "fallback: 'ear'" in js_src)
chk("app.js 不再有 fallback: 'armpit'", "fallback: 'armpit'" not in js_src)
chk("app.js 保存时缺省 = ear（不再 || 'armpit'）",
    "v.measure_location || 'ear'" in js_src and "v.measure_location || 'armpit'" not in js_src)
chk("health.add_temperature 缺省 = ear",
    "validate_enum(data.get('measure_method') or 'ear'" in hp_src)
chk("health.update_temperature 缺省 = ear",
    hp_src.count("data.get('measure_method') or 'ear'") >= 2)

print("\n=== 1. AI 抽取函数行为：模型没给部位时落 ear ===")
orig = ai_writer._call_llm_for_generation
try:
    ai_writer._call_llm_for_generation = lambda *a, **k: (
        True, '{"measure_time": "2026-12-16 10:00:00", "temperature": 37.8, "note": ""}')
    ok, rec = ai_writer.extract_temperature_record("今天上午测了体温 37.8")
    chk("抽取成功", ok and isinstance(rec, dict))
    chk("缺省部位 = ear", (rec or {}).get("measure_location") == "ear", rec)
    ai_writer._call_llm_for_generation = lambda *a, **k: (
        True, '{"measure_time": "2026-12-16 10:00:00", "temperature": 37.8, "measure_location": "armpit"}')
    ok2, rec2 = ai_writer.extract_temperature_record("腋下测 37.8")
    chk("模型明确给 armpit 时仍保留 armpit", rec2.get("measure_location") == "armpit", rec2)
finally:
    ai_writer._call_llm_for_generation = orig

print("\n=== 2. 接口行为：不带 measure_method 的 POST 落 ear（阈值 38.0）===")
server.init_db()
try:
    server._run_migrations()
except Exception as e:  # noqa: BLE001
    print("  [警告] 迁移抛异常（继续）：%s" % e)

conn = sqlite3.connect(TMP_DB)
conn.execute("INSERT INTO babies (id, name, birthday, gender) VALUES (1, '部位宝宝', '2025-01-01', 'boy')")
conn.commit()
conn.close()

app = server.app
app.config["TESTING"] = True
client = app.test_client()
with client.session_transaction() as sess:
    sess["authenticated"] = True

# 37.9：耳温不发烧（38.0 阈值），若是旧默认 armpit（37.5）就会判发热
r = client.post("/api/babies/1/temperatures", json={"temperature": 37.9})
j = r.get_json() or {}
chk("37.9 不带部位 → 200 且不判发热（按耳温 38.0）",
    r.status_code == 200 and j.get("success") is True and j.get("is_fever") == 0, j)
row = sqlite3.connect(TMP_DB).execute(
    "SELECT measure_method, is_fever FROM temperature_records ORDER BY id DESC LIMIT 1").fetchone()
chk("入库部位 = ear、is_fever = 0", row == ("ear", 0), row)

# 38.0：耳温达到阈值 → 发热
r = client.post("/api/babies/1/temperatures", json={"temperature": 38.0})
j = r.get_json() or {}
chk("38.0 不带部位 → 判发热（耳温阈值 38.0）", j.get("is_fever") == 1, j)

# 显式 armpit 37.6 → 发热（阈值 37.5）
r = client.post("/api/babies/1/temperatures", json={"temperature": 37.6, "measure_method": "armpit"})
j = r.get_json() or {}
chk("显式 armpit 37.6 → 判发热", j.get("is_fever") == 1, j)

# 表里不支持的部位（forehead）→ 400，不能悄悄落库
r = client.post("/api/babies/1/temperatures", json={"temperature": 37.9, "measure_method": "forehead"})
chk("forehead 不在白名单 → 400 拒收", r.status_code == 400, r.status_code)

# 同一 37.8：AI 路径（默认 ear）与手工表单（默认 ear）结论一致 = 不发热
row = sqlite3.connect(TMP_DB).execute(
    "SELECT measure_method FROM temperature_records WHERE temperature = 37.9").fetchall()
chk("37.9 全部按 ear 入库", all(x[0] == "ear" for x in row), row)

print("\n" + "=" * 46)
print("通过 %d 项，失败 %d 项" % (passed, failed))
print("=" * 46)
sys.exit(1 if failed else 0)