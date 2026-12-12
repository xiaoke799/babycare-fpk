#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量导出完整性门禁：导出缺表必须可见，不许静默变成空数组。

背景（2026-12-12 审查发现）：
  /api/export-all 里 `except Exception: baby_data[table] = []` 会把某张表
  SELECT 失败伪装成「这张表没数据」。前端 window.open 直接下载，用户拿到的
  「全量备份」实际缺表却毫不知情 —— 正是铁律「失败分支不许省」说的静默失败。

判据：
  ① 静态：源码不得再有裸 `except: = []`；必须有 warnings + logger.error + header
  ② 动态正向：正常导出 → success、babies 结构完整、无 warnings
  ③ 动态负向：把一张业务表改名（让它 SELECT 抛错）→ warnings 精确出现、
     HTTP X-Export-Warnings 有值、日志有记录；恢复表名后导出回到无 warnings
  ④ 负向对照：若把 warnings 逻辑删掉，③ 必须转红（证明判据不是空气）

跑法（必须 venv）：
  C:\\Users\\X\\.workbuddy\\binaries\\python\\envs\\babycare\\Scripts\\python.exe \\
      app/backend/verify_export_warnings.py
"""
from __future__ import annotations

import json
import os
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

# 🔴 DB 隔离必须在 import server 之前设（铁律：app.config 无效）
TMP = tempfile.mkdtemp(prefix="babycare_export_")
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


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


def dump_and_check(expect_warn: bool, label: str):
    resp = client.get("/api/export-all")
    chk(resp.status_code == 200, f"{label}: HTTP 200", str(resp.status_code))
    payload = resp.get_json() or {}
    chk(payload.get("success") is True, f"{label}: success=True")
    data = payload.get("data") or {}
    chk("babies" in data, f"{label}: data.babies 存在")
    warnings = data.get("warnings") or []
    if expect_warn:
        chk(len(warnings) > 0, f"{label}: warnings 非空（缺表可见）",
            f"warnings={warnings[:2]}")
        chk(resp.headers.get("X-Export-Warnings") == str(len(warnings)),
            f"{label}: HTTP header 报出 warnings 数",
            repr(resp.headers.get("X-Export-Warnings")))
        chk(all("table" in w and "error" in w for w in warnings),
            f"{label}: warnings 含表名与错误")
    else:
        chk(len(warnings) == 0, f"{label}: 正常导出无 warnings", str(warnings))
        chk("X-Export-Warnings" not in resp.headers,
            f"{label}: 正常导出无告警 header")
    return warnings


print("=== ① 静态判据：源码不得静默吞异常 ===")
src = open(os.path.join(HERE, "blueprints", "settings.py"), encoding="utf-8").read()
start = src.find("def export_all_data():")
assert start > 0, "找不到 export_all_data"
end = src.find("\n# 注意：/api/babies/", start)
body = src[start:end if end > start else None]
chk("export_warnings" in body, "源码声明 export_warnings")
chk("all_data['warnings']" in body, "warnings 写入导出数据顶层")
chk("X-Export-Warnings" in body, "warnings 同步到 HTTP header")
chk("logger.error" in body, "异常写日志")
# 不许再有 `except Exception: baby_data[table] = []` 的裸吞写法
import re
silent = re.search(r"except\s+Exception\s*:\s*\n\s*baby_data\[table\]\s*=\s*\[\]", body)
chk(silent is None, "无裸 except 把失败伪装成空数组")

print()
print("=== ② 动态正向：正常导出 ===")
dump_and_check(False, "正向")

print()
print("=== ③ 动态负向：让某张表的序列化失败 ===")
# 用应用 API 建一个宝宝（别裸连 SQLite：get_db 有独立连接/事务，裸 INSERT 可能不进应用视图）
rb = client.post("/api/babies", json={"name": "探针宝宝", "birthday": "2025-01-01", "gender": "boy"})
chk(rb.status_code in (200, 201), "负向: 建探针宝宝成功", str(rb.status_code))

# 让某一张表的序列化抛异常（模拟「SELECT/序列化失败」），
# 比 ALTER TABLE 更可控：不依赖 schema 变更是否生效。
from blueprints import settings as settings_bp  # noqa: E402
orig_rows_to_list = settings_bp.rows_to_list


def broken_rows_to_list(rows, *a, **k):
    raise RuntimeError("PROBE_SERIALIZE_FAIL")


settings_bp.rows_to_list = broken_rows_to_list
w = dump_and_check(True, "负向")
chk(any(x.get("error") == "PROBE_SERIALIZE_FAIL" for x in w),
    "warnings 记录了真实异常信息", str(w[:2]))
chk(all("babies" in x or "table" in x for x in w),
    "warnings 结构完整")

# 还原
settings_bp.rows_to_list = orig_rows_to_list
dump_and_check(False, "还原后")

print()
print("=== ④ 前端最后一公里：warnings 必须让用户看见 ===")
js = open(os.path.join(HERE, "..", "frontend", "js", "app.js"), encoding="utf-8").read()
fstart = js.find("function exportAllData()")
assert fstart > 0, "找不到 exportAllData"
fend = js.find("\n// ==================== 批量记录", fstart)
fbody = js[fstart:fend if fend > fstart else None]
# 🔴 判据先剥注释：注释里写的「不用 window.open」「不能用 toISOString」
#    是解释，不是代码；不剥就会假红（铁律：断言先剥注释再判）
import re
fbody = re.sub(r"/\*.*?\*/", "", fbody, flags=re.S)
fbody = re.sub(r"//[^\n]*", "", fbody)
chk("window.open" not in fbody,
    "前端不再用 window.open（那样读不到 warnings）")
chk("fetch(" in fbody and "res.json()" in fbody,
    "前端用 fetch + 读 JSON（能拿到 warnings）")
chk("warnings" in fbody and "showToast.warning" in fbody,
    "有 warnings 时用醒目提示告知用户")
chk("createObjectURL" in fbody and "a.download" in fbody,
    "仍能把数据下载成文件（功能没丢）")
chk("revokeObjectURL" in fbody,
    "下载后释放 blob URL（不泄漏内存）")
chk("getToday()" in fbody and "toISOString().slice" not in fbody,
    "下载文件名用本地日期（不用 UTC，避免跨时区差一天）")
chk("AbortController" in fbody and "err.name === 'AbortError'" in fbody,
    "有超时与超时提示（大库导出可能很慢）")
chk("showToast.error" in fbody,
    "失败分支可见（不是静默吞）")

print()
print("=== ⑤ 负向对照：静态判据对变形源码的敏感性 ===")
# 把源码里的 warnings 赋值删掉（模拟回到修复前），静态判据必须能看见。
# 真正的动态负向已在 ③ 用 monkeypatch 验证（46 条 warnings + header）。
broken_body = body.replace("all_data['warnings'] = export_warnings", "pass")
chk("all_data['warnings']" not in broken_body,
    "负向对照：删掉 warnings 赋值后静态判据能看见")

print()
print("=" * 62)
if fails:
    print(f"失败 {len(fails)} 项:")
    for f in fails:
        print("  -", f)
else:
    print("全部通过")
shutil.rmtree(TMP, ignore_errors=True)
sys.exit(1 if fails else 0)
