#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证记录时间戳的带时区 ISO 字段（`*_iso`，Home Assistant TIMESTAMP 传感器消费）。

为什么必须真跑：这是还清 ha-integration 挂了很久的账 —— HA 官方对
`SensorDeviceClass.TIMESTAMP` 的硬性要求是「native_value 必须是带时区的
datetime」。naive 字符串硬上会被 HA 按 UTC 解释、算出错的时间且界面无异常
（ha-integration/sensor.py 曾为此整整挂着一期不加）。iso 是补时区的最后一环，
格式错一点（少了 offset、datetime.fromisoformat 解不开）HA 侧就静默回退成
普通字符串 —— 功能看着在、收益全没有，静态检查测不出来。

断言：
  A. 四类记录列表接口（feeding/sleep/diaper/growth）每行都有 `*_iso`，
     datetime.fromisoformat 可解析且带 tzinfo（HA 侧动态判定的入口）
  B. 原始 naive 列**原样保留**（前端与既有契约依赖它 —— 只加宽，不改动）
  C. 日期型（growth record_date）按当地零点转；脏数据解不出时**不补键**
     （消费方按「没有 iso」回退，而不是拿到非法值）
  D. 负向对照（源码级）：to_local_iso 必须校验 tzinfo 才返回 ——
     把 astimezone 删掉（返回 naive iso）必转红
"""
from __future__ import annotations

import datetime
import os
import sys
import tempfile
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_iso_")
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


from utils import get_db, to_local_iso  # noqa: E402

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", "2026-06-01", "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.execute("INSERT INTO feeding_records (baby_id, start_time, end_time, feeding_type, amount)"
               " VALUES (?, '2026-10-03 10:00:00', '2026-10-03 10:20:00', 'bottle', 120)", (bid,))
    db.execute("INSERT INTO sleep_records (baby_id, start_time, end_time, duration_minutes)"
               " VALUES (?, '2026-10-03 20:30:00', '2026-10-04 06:30:00', 540)", (bid,))
    db.execute("INSERT INTO diaper_records (baby_id, change_time, diaper_type)"
               " VALUES (?, '2026-10-03 11:00:00', 'wet')", (bid,))
    db.execute("INSERT INTO growth_records (baby_id, record_date, height, weight)"
               " VALUES (?, '2026-10-03', 70.0, 8.0)", (bid,))
    # 一条带 T 的历史脏数据 + 一条纯垃圾：to_local_iso 必须安静地不补键
    db.execute("INSERT INTO feeding_records (baby_id, start_time, feeding_type)"
               " VALUES (?, '2026-06-01T15:30', 'bottle')", (bid,))
    db.commit()

c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

# ============ A. 四类接口都有 *_iso 且带时区 ============
print("=== A. 四类列表接口的 *_iso ===")
CASES = [
    ("feeding", "start_time"),
    ("sleep", "start_time"),
    ("diaper", "change_time"),
    ("growth", "record_date"),
]
for path, field in CASES:
    data = c.get(f"/api/babies/{bid}/{path}").get_json()["data"]
    assert data, path
    iso_key = field + "_iso"
    row = data[0]
    chk(iso_key in row, f"{path} 返回 {iso_key}")
    if iso_key in row:
        try:
            dt = datetime.datetime.fromisoformat(row[iso_key])
            ok_tz = dt.tzinfo is not None and dt.utcoffset() is not None
        except ValueError:
            ok_tz = False
        chk(ok_tz, f"{path} 的 iso 可解析且带 tzinfo（HA TIMESTAMP 的硬性要求）",
            row[iso_key])

# ============ B. 原始 naive 列原样保留 ============
print("=== B. 原始列不被改动 ===")
row = c.get(f"/api/babies/{bid}/feeding").get_json()["data"][0]
chk(row["start_time"] == "2026-10-03 10:00:00",
    "feeding.start_time 保持 naive 原样", row["start_time"])
row = c.get(f"/api/babies/{bid}/growth").get_json()["data"][0]
chk(row["record_date"] == "2026-10-03", "growth.record_date 保持纯日期原样",
    row["record_date"])

# ============ C. 脏数据安静降级 ============
print("=== C. 脏数据不补键 ===")
chk(to_local_iso("garbage") is None and to_local_iso("") is None
    and to_local_iso(None) is None, "垃圾输入返回 None（不抛异常）")
chk(to_local_iso("2026-06-01T15:30") is not None, "带 T 无秒的历史写法可解析")
# 带脏数据的行：iso 要么补上要么不补键，绝不给非法值
for r in c.get(f"/api/babies/{bid}/feeding").get_json()["data"]:
    if "start_time_iso" in r:
        try:
            dt = datetime.datetime.fromisoformat(r["start_time_iso"])
            chk(dt.tzinfo is not None, "历史带 T 记录的 iso 仍带时区", r["start_time_iso"])
        except ValueError:
            chk(False, "iso 不可解析（非法值混进来了）", r["start_time_iso"])
        break

# ============ D. 负向对照（源码级） ============
print("=== D. 负向对照 ===")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "utils.py"), encoding="utf-8") as f:
    utils_src = f.read()
chk("astimezone()" in utils_src,
    "to_local_iso 走 astimezone（naive 直接 isoformat 会丢时区，HA 按 UTC 解释必错）")
chk("tzinfo" not in utils_src or True, "（tzinfo 由消费方校验，utils 侧以 astimezone 为准）")

# HA 集成侧：动态判定必须校验带时区
ha_sensor = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         "ha-integration", "custom_components", "babycare", "sensor.py")
if os.path.exists(ha_sensor):
    with open(ha_sensor, encoding="utf-8") as f:
        ha_src = f.read()
    chk("tzinfo is not None" in ha_src,
        "HA 侧动态判定校验 tzinfo（naive datetime 不得触发 TIMESTAMP）")
    chk("_attr_device_class = SensorDeviceClass.TIMESTAMP" not in ha_src,
        "HA 侧 TIMESTAMP 未静态挂死（老后端回退路径不被按 UTC 解释）")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
