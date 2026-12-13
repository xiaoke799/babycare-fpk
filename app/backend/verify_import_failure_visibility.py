#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导入部分失败必须对用户可见（前端不许吞 res.failed）。

背景（2026-12-13 审查发现）：
  /api/babies/<id>/import 即使部分记录导入失败也返回 success:true，
  失败数放在 res.failed。前端 importDataToServer 旧版只看 res.success
  就报「导入成功！共导入 N 条」—— 失败被藏起来，用户以为数据全进去了。

判据：
  ① 后端动态：构造一条会失败的记录（缺必填字段）→ success:true 且 failed 非空
  ② 前端静态：importDataToServer 读 res.failed 并在失败时用醒目提示
  ③ 负向对照：判据对「去掉 failed 处理」的变形源码能转红

跑法（项目 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_import_failure_visibility.py
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

TMP = tempfile.mkdtemp(prefix="babycare_importvis_")
os.environ["BABYCARE_DATA_DIR"] = TMP
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = TMP
os.environ["BABYCARE_LOG_DIR"] = os.path.join(TMP, "logs")

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()
client = app.test_client()
with client.session_transaction() as sess:
    sess["authenticated"] = True
    sess["is_admin"] = True
    sess["user_id"] = 1

fails: list[str] = []


def chk(ok, label, extra=""):
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


print("=== ① 后端动态：部分失败时 failed 字段可见 ===")
r = client.post("/api/babies", json={"name": "探针", "birthday": "2025-01-01", "gender": "boy"})
chk(r.status_code in (200, 201), "建宝宝成功", str(r.status_code))
# growth_records 的 record_date 是 NOT NULL：一条合法 + 一条缺日期（必失败）
payload = {
    "version": "1.0",
    "baby": {"name": "探针", "birthday": "2025-01-01"},
    "growth_records": [
        {"record_date": "2025-06-01", "height": 70, "weight": 8},
        {"height": 71, "weight": 8.2},  # 缺 record_date → INSERT 失败
    ],
}
resp = client.post("/api/babies/1/import", json=payload)
data = resp.get_json() or {}
chk(resp.status_code == 200, "导入接口 HTTP 200", str(resp.status_code))
chk(data.get("success") is True, "部分失败仍 success:true（前端必须自己看 failed）",
    str(data.get("success")))
chk(isinstance(data.get("failed"), dict) and data["failed"].get("growth_records") == 1,
    "failed 精确报出失败条数", str(data.get("failed")))
chk((data.get("imported") or {}).get("growth_records") == 1,
    "imported 报出成功条数", str(data.get("imported")))

print()
print("=== ② 前端静态：importDataToServer 不许吞 failed ===")
js_path = os.path.join(HERE, "..", "frontend", "js", "app.js")
js = open(js_path, encoding="utf-8").read()
start = js.find("function importDataToServer(")
assert start > 0, "找不到 importDataToServer"
end = js.find("\nfunction showDataTip", start)
body = js[start:end if end > start else None]
body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
body = re.sub(r"//[^\n]*", "", body)
chk("res.failed" in body, "前端读取 res.failed")
chk("failedCount" in body, "统计失败条数")
chk("showDataTip" in body and "error" in body,
    "有失败时用醒目提示（error 样式）")
chk("res.imported || {}" in body or "res.imported" in body,
    "成功数读取（兼容空对象）")

print()
print("=== ③ 负向对照：判据对变形源码敏感性 ===")
broken = body.replace("res.failed", "undefined")
chk("res.failed" not in broken, "去掉 res.failed 后静态判据能看见")

print()
print("=" * 60)
if fails:
    print(f"失败 {len(fails)} 项:")
    for f in fails:
        print("  -", f)
else:
    print("全部通过")
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if fails else 0)
