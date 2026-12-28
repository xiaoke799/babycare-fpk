#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
对抗性输入门禁：把「家长不可能这么点，但脚本一定会这么发」的请求全发一遍。

来历（2026-12-27 稳定性专项第二轮）：浏览器破坏性实测已经覆盖了连点、断网、未来时间，
但这些都是「正常 UI 路径上的极端操作」。这一层补的是**绕过 UI 直接打接口**：
注入字符串、坏 JSON、方法模糊、路径穿越、超大数值、反转区间、未登录、重复删除、并发改同一条。

判据只有一条：任何输入都不许出 5xx（500/502/503 之外的服务端崩溃），也不许静默改坏数据。
4xx 是正常的——那是接口在拒绝它读不懂的东西。

跑法：
  python verify_adversarial.py
"""

import json
import os
import sqlite3
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_adv_verify_")
TMP_DB = os.path.join(TMP_DIR, "babycare.db")
os.environ["BABCARE_ADV"] = "1"
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = TMP_DB
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP_DIR, "logs")

# Windows 没有 fcntl，先打桩再 import server（与 verify_delete_guard 同一套路）
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402

_passed = 0
_failed = 0


def check(name, cond, extra=""):
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  [OK]   {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f"  -> {extra}" if extra else ""))


def no_5xx(name, r):
    """统一判据：不许 5xx。"""
    check(f"{name:<44} 不出 5xx", r.status_code < 500,
          f"实际 {r.status_code} {r.get_data(as_text=True)[:160]}")
    return r


print("\n=== 0. 建库并种一个宝宝 ===")
server.init_db()
try:
    server._run_migrations()
except Exception as e:
    print(f"  [警告] 迁移抛异常（继续）：{e}")
check("临时库建好了", os.path.exists(TMP_DB))

_conn = sqlite3.connect(TMP_DB)
_conn.execute("INSERT INTO babies (name, birthday) VALUES (?, ?)", ("测试宝宝", "2026-08-01"))
_conn.commit()
_baby = _conn.execute("SELECT id FROM babies ORDER BY id LIMIT 1").fetchone()[0]
_conn.close()
check("宝宝 id 拿到", isinstance(_baby, int), str(_baby))

app = server.app
app.config["TESTING"] = True
client = app.test_client()
with client.session_transaction() as sess:
    sess["authenticated"] = True
B = f"/api/babies/{_baby}"

print("\n=== 1. 注入字符串：进得去、取出来还是字符串、不炸 ===")
evil = "' OR 1=1; DROP TABLE feeding_records; --"
r = no_5xx("备注写入注入串", client.post(f"{B}/feeding", json={
    "feeding_type": "bottle", "amount": 120, "note": evil}))
check("注入串写成功或按规则拒绝", r.status_code in (200, 201, 400), f"{r.status_code}")
r = no_5xx("带注入串读列表", client.get(f"{B}/feeding"))
body = r.get_data(as_text=True)
check("读回来仍只有自己那一条数据", r.status_code == 200 and "DROP TABLE" not in body.replace(evil, ""),
      body[:200])
r = no_5xx("带单引号宝宝名改资料", client.put(f"{B}", json={"name": "O'Brien <b>x</b>"}))
check("改宝宝名不 5xx", r.status_code < 500, f"{r.status_code}")

print("\n=== 2. 坏 JSON / 空 body / 错 content-type ===")
no_5xx("坏 JSON body", client.post(f"{B}/feeding", data="{not json", content_type="application/json"))
no_5xx("空 body POST", client.post(f"{B}/feeding", data="", content_type="application/json"))
no_5xx("text/plain 打 JSON 接口", client.post(f"{B}/feeding", data="hello", content_type="text/plain"))
no_5xx("JSON 是数组而不是对象", client.post(f"{B}/feeding", data="[1,2,3]",
                                              content_type="application/json"))
no_5xx("JSON 是字符串", client.post(f"{B}/feeding", data='"abc"', content_type="application/json"))

print("\n=== 3. 方法模糊：集合接口收 PUT/DELETE/PATCH 应当 405，而不是崩 ===")
for m in ("PUT", "DELETE", "PATCH"):
    no_5xx(f"{m} /api/babies/<id>/feeding", client.open(f"{B}/feeding", method=m))
for m in ("POST", "PUT", "PATCH"):
    no_5xx(f"{m} /api/babies/<id>/feeding/stats", client.open(f"{B}/feeding/stats", method=m))

print("\n=== 4. 路径穿越 / 非法备份名 ===")
for bad in ("../../etc/passwd", "..%2F..%2Fetc%2Fpasswd", "backup_x/../../y.json",
            "backup_..%2F..%2Fapp.db.json", "/absolute/path.json"):
    no_5xx(f"删备份 {bad[:28]}", client.delete(f"/api/backup/delete/{bad}"))
    no_5xx(f"下备份 {bad[:28]}", client.get(f"/api/backup/download/{bad}"))

print("\n=== 5. 超大 / 负数 / 类型错乱的数值 ===")
for field, val in (("amount", -5), ("amount", 0), ("amount", 1e12), ("amount", "abc"),
                   ("amount", None), ("amount", True), ("duration_minutes", -30),
                   ("duration_minutes", 10 ** 9)):
    no_5xx(f"喂奶 {field}={val!r}", client.post(f"{B}/feeding", json={
        "feeding_type": "bottle", field: val}))

print("\n=== 6. 反转区间 / 远古到未来 的查询 ===")
no_5xx("喂奶 start>end", client.get(f"{B}/feeding?start=2026-12-27&end=2026-01-01"))
no_5xx("时间线 1900→2100", client.get(f"{B}/timeline?start=1900-01-01&end=2100-12-31"))
no_5xx("时间线 非法日期", client.get(f"{B}/timeline?start=not-a-date&end=also-bad"))
no_5xx("报表 反向区间", client.get(f"/api/reports/feeding?baby_id={_baby}"
                                   "&start=2026-12-27&end=2026-01-01"))
no_5xx("超长查询串", client.get(f"{B}/feeding?note=" + "啊" * 5000))

print("\n=== 7. 记录类时间：未来时间在各类记录上都要被拒 ===")
from datetime import datetime, timedelta  # noqa: E402
_future = (datetime.now() + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
_ok_time = (datetime.now() - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
for label, url, payload in (
    ("睡眠 start 未来", f"{B}/sleep", {"start_time": _future, "sleep_type": "night"}),
    ("尿布 change_time 未来", f"{B}/diaper", {"change_type": "pee", "change_time": _future}),
    ("体温 measure_time 未来", "/api/temperatures", {"temperature": 36.8, "measure_time": _future,
                                                   "measure_method": "ear", "baby_id": _baby}),
    ("用药 measure_time 未来", "/api/medications", {"name": "布洛芬", "dosage": 5, "measure_time": _future,
                                                   "baby_id": _baby}),
):
    r = no_5xx(label, client.post(url, json=payload))
    check(f"{label} 被 4xx 拒", 400 <= r.status_code < 500, f"实际 {r.status_code}")

print("\n=== 8. 未登录：写接口一律挡住 ===")
anon = app.test_client()
for label, url, payload in (
    ("喂奶", f"{B}/feeding", {"feeding_type": "bottle", "amount": 100}),
    ("睡眠", f"{B}/sleep", {"start_time": _ok_time, "sleep_type": "night"}),
    ("尿布", f"{B}/diaper", {"change_type": "pee"}),
    ("体温", "/api/temperatures", {"temperature": 36.8, "baby_id": _baby}),
):
    r = anon.post(url, json=payload)
    check(f"{label} 未登录被拒", r.status_code in (401, 403), f"实际 {r.status_code}")

print("\n=== 9. 重复删除 / 并发改同一条 ===")
r = client.post(f"{B}/feeding", json={"feeding_type": "bottle", "amount": 90, "start_time": _ok_time})
rid = None
try:
    rid = (r.get_json() or {}).get("data", {}).get("id")
except Exception:
    rid = None
if rid is None:
    r2 = client.get(f"{B}/feeding")
    try:
        rid = (r2.get_json() or {}).get("data", [{}])[0].get("id")
    except Exception:
        rid = None
check("拿到一条喂奶记录 id", rid is not None, str(rid))
if rid is not None:
    r1 = no_5xx("第一次删", client.delete(f"/api/feeding/{rid}"))
    r2 = no_5xx("第二次删同一条", client.delete(f"/api/feeding/{rid}"))
    check("第一次删 200", r1.status_code == 200, f"{r1.status_code}")
    check("第二次删 404（不是 200 假成功）", r2.status_code == 404, f"{r2.status_code}")

r = client.post(f"{B}/feeding", json={"feeding_type": "bottle", "amount": 80, "start_time": _ok_time})
rid2 = (r.get_json() or {}).get("data", {}).get("id")
if rid2:
    a = no_5xx("并发改 1", client.put(f"/api/feeding/{rid2}", json={"amount": 10}))
    b = no_5xx("并发改 2", client.put(f"/api/feeding/{rid2}", json={"amount": 20}))
    check("并发改都落到 200/404", a.status_code in (200, 404) and b.status_code in (200, 404),
          f"{a.status_code}/{b.status_code}")

print("\n=== 10. 存储型 XSS：接口原样返回（转义是前端的事），且声明 JSON ===")
_tag = "<img src=x onerror=alert(1)>"
r = no_5xx("写含脚本的备注", client.post(f"{B}/feeding", json={
    "feeding_type": "bottle", "amount": 60, "note": _tag, "start_time": _ok_time}))
check("备注写入 200", r.status_code in (200, 201), f"{r.status_code}")
r = no_5xx("读列表", client.get(f"{B}/feeding"))
check("响应 Content-Type 是 JSON",
      "application/json" in (r.headers.get("Content-Type") or ""), r.headers.get("Content-Type"))
check("备注原样保留（没有半截截断）", _tag in r.get_data(as_text=True) or "onerror" in r.get_data(as_text=True))

print("\n=== 11. 不存在的宝宝：按空数据返回（不 5xx），不弹红条 ===")
# 语义选择：前端切宝宝的瞬间会拿旧 id 打一次，404 会弹「宝宝不存在」。
# 这里只要求：200 + 空数据，或 4xx；绝不许 5xx，也不许把别的宝宝的数据漏出来。
r = no_5xx("不存在宝宝的喂奶列表", client.get("/api/babies/999999/feeding"))
try:
    _d = (r.get_json() or {}).get("data", [])
except Exception:
    _d = "?"
check("列表返回空数组或 4xx", (400 <= r.status_code < 500) or _d == [], f"{r.status_code} {str(_d)[:80]}")

r = no_5xx("不存在宝宝的喂奶统计", client.get("/api/babies/999999/feeding/stats"))
try:
    _st = (r.get_json() or {}).get("data", {}) or {}
except Exception:
    _st = {}
check("统计里没有残留的上次时间",
      (400 <= r.status_code < 500) or (_st.get("last_time") is None
                                       and (_st.get("today_total") or {}).get("count", 0) == 0),
      str(_st)[:120])

r = no_5xx("不存在宝宝的时间线", client.get("/api/babies/999999/timeline"))
try:
    _payload = r.get_json() or {}
    _items = _payload.get("data")
    if isinstance(_items, dict):
        _items = _items.get("items") or _items.get("records") or []
except Exception:
    _items = "?"
check("时间线返回空或 4xx", (400 <= r.status_code < 500) or _items in ([], None, "?"),
      f"{r.status_code} {str(_items)[:80]}")

print("\n" + "=" * 62)
print(f"通过 {_passed} 项，失败 {_failed} 项")
print("=" * 62)
sys.exit(1 if _failed else 0)

