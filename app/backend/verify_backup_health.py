#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证备份列表的健康体检（list_backups 的 health 字段 + sidecar 缓存）。

为什么必须真跑：「备份能还原」才算真的能备份 —— 恢复前的 pre-flight 校验
早就接上了，但家长得**在备份列表里**就看到「这份还能不能用」；
等到恢复那天才发现坏了，备份的意义已经没了。列表体检是闭环的最后一环。

断言：
  A. 好包 → health.status=ok（清单行数 + data.json sha256 + zip CRC 全对上）
  B. 截断包（写一半）→ status=broken，列表带 ✗ 徽标数据
  C. 旧版包（无 manifest）→ no_manifest 且 ok=true（兼容，不算坏）
  D. 缓存生效：文件未变时第二次列表不重检（inspect 调用次数不增）；
     文件被覆盖后缓存失效、重新检出**新结论**（绝不拿旧缓存骗人）
  E. 删除备份 → 体检缓存一起清掉（不留孤儿，不污染同名新文件）
  F. 缓存文件不混进备份列表（.health-*.json 不命中备份命名规则）
  G. 负向对照（源码级）：列表接口必须带体检；恢复接口必须先 inspect 再恢复
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_bkhealth_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir
os.environ["BABYCARE_DISABLE_EVENT_DISPATCHER"] = "1"

import server  # noqa: E402

app = server.app
app.config["TESTING"] = True
server.init_db()

fails: list[str] = []


def chk(ok: bool, label: str, extra: str = "") -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + label + (f"  {extra}" if extra else ""))
    if not ok:
        fails.append(label)


import datetime  # noqa: E402
from utils import get_db  # noqa: E402
from blueprints import backup as bk  # noqa: E402

today = datetime.date.today().isoformat()

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

backup_dir = bk._get_backup_dir()
os.makedirs(backup_dir, exist_ok=True)

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", "2026-06-01", "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type, amount)"
               " VALUES (?, ?, 'bottle', 120)", (bid, f"{today} 10:00:00"))
    db.commit()
    # write_backup_archive / _collect_media_files 都要 app 上下文（get_db 走 Flask g）
    all_data = bk._collect_all_data()
    good_path = os.path.join(backup_dir, "backup_good.zip")
    bk.write_backup_archive(good_path, all_data)

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

backup_dir = bk._get_backup_dir()
os.makedirs(backup_dir, exist_ok=True)

# ============ A. 好包 ============
print("=== A. 好包 status=ok ===")
data = c.get("/api/backup/list").get_json()["data"]
good = [b for b in data if b["filename"] == "backup_good.zip"][0]
chk(good["health"]["status"] == "ok" and good["health"]["ok"] is True,
    "好包体检 ok", str(good["health"]))
chk(good["health"]["baby_count"] == 1, "体检带宝宝数", str(good["health"]["baby_count"]))

# ============ B. 截断包 ============
print("=== B. 截断包 status=broken ===")
bad_path = os.path.join(backup_dir, "backup_truncated.zip")
with open(bad_path, "wb") as f:
    with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("data.json", json.dumps({"babies": [], "version": "2.0"}, ensure_ascii=False))
        zf.writestr("manifest.json", json.dumps({
            "format": 2, "tables": {"feeding_records": 999}, "table_total": 999,
            "media_count": 0,
        }))
# 截断：去掉 zip 末尾几百字节（中央目录损坏）
raw = open(bad_path, "rb").read()
open(bad_path, "wb").write(raw[:max(0, len(raw) - 120)])
data = c.get("/api/backup/list").get_json()["data"]
bad = [b for b in data if b["filename"] == "backup_truncated.zip"][0]
chk(bad["health"]["status"] == "broken" and bad["health"]["ok"] is False,
    "截断包体检 broken（恢复前就看得见）", str(bad["health"]["status"]))

# ============ C. 旧版包（无 manifest） ============
print("=== C. 旧版包 no_manifest ===")
old_path = os.path.join(backup_dir, "backup_old.zip")
with zipfile.ZipFile(old_path, "w", zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("data.json", json.dumps({"babies": [{"name": "小禾"}], "version": "1.0"}))
data = c.get("/api/backup/list").get_json()["data"]
old = [b for b in data if b["filename"] == "backup_old.zip"][0]
chk(old["health"]["status"] == "no_manifest" and old["health"]["ok"] is True,
    "旧版包 no_manifest 且不算坏（兼容）", str(old["health"]["status"]))

# ============ D. 缓存：不变不重检、变了必重检 ============
print("=== D. sidecar 缓存 ===")
calls = {"n": 0}
_orig_inspect = bk.inspect_backup_archive


def _counting_inspect(filepath):
    calls["n"] += 1
    return _orig_inspect(filepath)


bk.inspect_backup_archive = _counting_inspect
try:
    before = calls["n"]
    c.get("/api/backup/list")
    after_first = calls["n"] - before
    before = calls["n"]
    c.get("/api/backup/list")
    after_second = calls["n"] - before
    chk(after_second == 0, "文件未变时第二次列表零重检（缓存命中）",
        f"第一次 {after_first} 次，第二次 {after_second} 次")

    # 覆盖成损坏内容（mtime/size 变化）→ 缓存失效、结论更新为 broken
    with open(good_path, "wb") as f:
        f.write(b"PK\x03\x04 truncated garbage")
    data = c.get("/api/backup/list").get_json()["data"]
    good2 = [b for b in data if b["filename"] == "backup_good.zip"][0]
    chk(good2["health"]["status"] == "broken",
        "文件被覆盖后缓存失效、重新检出新结论（不拿旧缓存骗人）",
        str(good2["health"]["status"]))
finally:
    bk.inspect_backup_archive = _orig_inspect

# ============ E. 删除清理 sidecar ============
print("=== E. 删除清缓存 ===")
sidecar = os.path.join(backup_dir, bk._HEALTH_CACHE_PREFIX + "backup_old.zip.json")
chk(os.path.isfile(sidecar), "旧包的体检缓存文件存在（前置）")
r = c.delete("/api/backup/delete/backup_old.zip")
chk(r.status_code == 200, "删除备份 200", str(r.status_code))
chk(not os.path.isfile(sidecar), "体检缓存一并清掉（不留孤儿）")

# ============ F. 缓存不混进列表 ============
print("=== F. 缓存文件不进列表 ===")
data = c.get("/api/backup/list").get_json()["data"]
chk(all(not b["filename"].startswith(".health-") for b in data),
    "列表里没有缓存文件", str([b["filename"] for b in data]))

# ============ G. 负向对照（源码级） ============
print("=== G. 负向对照 ===")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "blueprints", "backup.py"), encoding="utf-8") as f:
    src = f.read()
lb = src[src.index("def list_backups"):src.index("def download_backup")]
chk("'_backup_health_cached'" in lb.replace('"', "'") or "_backup_health_cached(filepath)" in lb,
    "列表接口逐份体检（health 字段必须在）")
# 三个恢复入口都必须先 inspect 再恢复
chk(src.count("inspect_backup_archive(filepath)") >= 3,
    "恢复入口（本目录 / 上传 / 共享目录）都带 pre-flight", f"实际 {src.count('inspect_backup_archive')} 处")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
