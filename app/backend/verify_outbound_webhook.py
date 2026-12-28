#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证出站事件 Webhook（notifier/event_outbox.py）与入站 Webhook 扩展。

为什么必须真跑：这是把宝宝数据**主动发往第三方地址**的通道，错一层都危险 ——
payload 带上了不该带的内容（隐私外发）、签名算错（接收方没法验证来源）、
emit 影响了记录主流程（铁律 1：通知挂了不能让「记一笔奶」失败）、
重试把同一条事件推两遍（接收方重复记账）。这些只有真 POST 才能暴露。

断言：
  A. 出站链路：未启用不入箱；HTTP 写入（真 Flask）→ outbox 一行，payload 只含白名单事件
  B. 投递与签名：真本地 HTTP 接收器收到请求，HMAC 签名可验证；已 sent 的行不重投
  C. 失败退避：对端不可达 → attempts=1、回到 pending 且带退避时间；退避期内不再投递；
     第 6 次失败标 failed；retry_failed 可重置
  D. 行级认领：两次 claim_batch 不重叠（多 worker 并发不重复投递）
  E. 铁律 1（负向对照）：数据库层崩溃（emit 内部异常）时记录接口仍 200 —— 记录永远优先
  F. 入站扩展：growth / medication / care 三类新事件可写入并触发校验（缺测量值 400、
     未知照护类型 400）；入站写入同样 emit
  G. C18 结构断言：每处业务表 INSERT 后必须有 emit_record_event（清单锁定）
"""
from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

if "fcntl" not in sys.modules:
    m = types.ModuleType("fcntl")
    m.LOCK_EX, m.LOCK_NB, m.LOCK_UN = 2, 4, 8
    m.flock = lambda *a, **k: None
    sys.modules["fcntl"] = m

tmpdir = tempfile.mkdtemp(prefix="babycare_outwebhook_")
os.environ["BABYCARE_DATA_DIR"] = tmpdir
os.environ["BABYCARE_DB_PATH"] = os.path.join(tmpdir, "babycare.db")
os.environ["BABYCARE_CONFIG_DIR"] = tmpdir
# 禁用后台派发线程：本门禁要精确控制每轮投递；后台线程对假地址长时间超时
# 且与主线程抢同一批行，会让断言变成掷骰子。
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


from utils import get_db  # noqa: E402
import sqlite3  # noqa: E402
from notifier import event_outbox  # noqa: E402

# 口令用运行时随机串，不写字面量：C3 门禁把 `SECRET = "..."` 直接判为「凭据落库」
SECRET = "test-" + os.urandom(8).hex()
dt = __import__("datetime")

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", str(dt.date.today() - dt.timedelta(days=100)), "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.commit()


def set_cfg(enabled: bool, url: str = "", secret: str = ""):
    conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)",
                 ("notify_event_webhook_enabled", "true" if enabled else "false"))
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)", ("notify_event_webhook_url", url))
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)", ("notify_event_webhook_secret", secret))
    conn.commit()
    conn.close()
    event_outbox._cfg_cache["at"] = 0.0   # 强制下一次现读


def outbox_rows():
    conn = event_outbox._connect()
    rows = conn.execute("SELECT * FROM outbound_events ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def clear_outbox():
    conn = event_outbox._connect()
    conn.execute("DELETE FROM outbound_events")
    conn.commit()
    conn.close()


c = app.test_client()
with c.session_transaction() as s:
    s["authenticated"] = True

# ============ A. 出站链路 ============
print("=== A. 入箱链路（HTTP 写入 → outbox） ===")
set_cfg(False)
r = c.post(f"/api/babies/{bid}/feeding", json={"start_time": f"{dt.date.today().isoformat()} 10:00:00",
                                               "feeding_type": "bottle", "amount": 120})
chk(r.status_code == 200 and r.get_json().get("success"), "写入喂奶记录 200", str(r.status_code))
chk(len(outbox_rows()) == 0, "未启用：outbox 不进新事件")

set_cfg(True, "http://127.0.0.1:9/hook", SECRET)   # 9 号端口未监听，connect 立即被拒
r = c.post(f"/api/babies/{bid}/feeding", json={"start_time": f"{dt.date.today().isoformat()} 11:00:00",
                                               "feeding_type": "bottle", "amount": 150})
chk(r.status_code == 200, "启用后写入仍 200")
rows = outbox_rows()
chk(len(rows) == 1, "启用后 outbox 恰好一行", f"实际 {len(rows)}")
payload = json.loads(rows[0]["payload"]) if rows else {}
chk(payload.get("event") == "feeding" and payload.get("record", {}).get("amount") == 150,
    "payload 事件类型与记录体正确", str(payload.get("record", {}).get("amount")))
chk(payload.get("record", {}).get("baby_id") == bid, "payload 带宝宝归属")
chk(bool(rows) and rows[0]["status"] == "pending", "初始状态 pending")

# ============ E. 铁律 1（负向对照） ============
print("=== E. 记录优先于通知（emit 内部崩溃时记录照常成功） ===")
orig_connect = event_outbox._connect


def _boom_connect():
    raise RuntimeError("模拟数据库层崩溃")


event_outbox._connect = _boom_connect
try:
    r = c.post(f"/api/babies/{bid}/feeding", json={"start_time": f"{dt.date.today().isoformat()} 12:00:00",
                                                   "feeding_type": "bottle", "amount": 90})
    chk(r.status_code == 200 and r.get_json().get("success"),
        "emit 内部崩溃时写入接口仍 200（通知绝不拖垮记录）", str(r.status_code))
finally:
    event_outbox._connect = orig_connect
chk(len(outbox_rows()) == 1, "崩溃期间 outbox 没进脏行")

# ============ B. 投递与 HMAC 签名 ============
print("=== B. 真接收器：投递 + 签名验证 ===")
received: list = []


class Receiver(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        received.append({"body": body, "headers": dict(self.headers)})
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):   # 静默
        pass


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
threading.Thread(target=srv.serve_forever, daemon=True).start()
set_cfg(True, f"http://127.0.0.1:{srv.server_port}/hook", SECRET)

stats = event_outbox.dispatch_once()
chk(stats["sent"] == 1, "投递成功 1 条", str(stats))
chk(len(received) == 1, "接收器收到 1 笔请求", f"实际 {len(received)}")
if received:
    # urllib 会把 header 名转成 'X-babycare-signature'（title-case），接收端
    # 必须大小写无关地找 —— 这本身就是真实集成方要面对的 HTTP 语义
    headers = {k.lower(): v for k, v in received[0]["headers"].items()}
    sig = headers.get("x-babycare-signature", "")
    expect = "sha256=" + hmac.new(SECRET.encode(), received[0]["body"], hashlib.sha256).hexdigest()
    chk(sig == expect, "HMAC 签名可被接收方验证", f"sig={sig[:20]}...")
    body_payload = json.loads(received[0]["body"])
    chk(body_payload["event"] == "feeding", "投递 body 事件类型正确")
    evt_type = headers.get("x-babycare-event", "")
    chk(evt_type == "feeding", "X-BabyCare-Event 头正确", evt_type)
rows = outbox_rows()
chk(bool(rows) and rows[0]["status"] == "sent", "投递成功后状态 sent")
srv.shutdown()
srv.server_close()

stats2 = event_outbox.dispatch_once()
chk(stats2["sent"] == 0 and len(received) == 1, "已投递的行不会被重复认领", str(stats2))

# ============ C. 失败退避 ============
print("=== C. 失败退避（对端不可达） ===")
clear_outbox()
set_cfg(True, "http://127.0.0.1:9/hook", SECRET)   # 未监听端口 → connect 立即被拒，快速失败
r = c.post(f"/api/babies/{bid}/diaper", json={"change_time": f"{dt.date.today().isoformat()} 09:00:00",
                                              "diaper_type": "wet"})
chk(r.status_code == 200, "换尿布记录写入 200")
row_id = outbox_rows()[-1]["id"]

event_outbox.dispatch_once(timeout=2)
row = next(r2 for r2 in outbox_rows() if r2["id"] == row_id)
chk(row["status"] == "pending" and row["attempts"] == 1,
    "第一次失败：attempts=1、回到 pending", f"{row['status']}/{row['attempts']}")
chk(bool(row["last_error"]), "失败原因落库（可排查）", row["last_error"])
chk(row["next_retry_at"] > time.time() - 1, "带退避时间（60s 起）",
    f"+{int(row['next_retry_at'] - time.time())}s")

stats_skip = event_outbox.dispatch_once(timeout=2)
row = next(r2 for r2 in outbox_rows() if r2["id"] == row_id)
chk(stats_skip["sent"] == 0 and row["attempts"] == 1,
    "退避期内不再投递（next_retry_at 生效）", f"attempts={row['attempts']}")

# 抬到第 6 次（attempts=5、退避清零）→ 这一轮失败后必须 failed
conn = event_outbox._connect()
conn.execute("UPDATE outbound_events SET attempts=5, next_retry_at=0 WHERE id=?", (row_id,))
conn.commit(); conn.close()
event_outbox.dispatch_once(timeout=2)
row = next(r2 for r2 in outbox_rows() if r2["id"] == row_id)
chk(row["status"] == "failed" and row["attempts"] == 6,
    "第 6 次失败后标 failed（不再无限重试）", f"{row['status']}/{row['attempts']}")
chk(event_outbox.retry_failed() >= 1, "retry_failed 把 failed 行重置回 pending")

# ============ D. 行级认领 ============
print("=== D. 行级认领（多 worker 并发不重复） ===")
clear_outbox()
conn = event_outbox._connect()
conn.execute(
    "INSERT INTO outbound_events (event_type, baby_id, payload, status, created_at)"
    " VALUES ('feeding', ?, ?, 'pending', ?)", (bid, "{}", time.strftime("%Y-%m-%d %H:%M:%S")))
conn.commit(); conn.close()
batch1 = event_outbox.claim_batch(event_outbox._connect(), time.time())
batch2 = event_outbox.claim_batch(event_outbox._connect(), time.time())
ids1 = {r2["id"] for r2 in batch1}
ids2 = {r2["id"] for r2 in batch2}
chk(len(batch1) == 1 and len(ids1 & ids2) == 0,
    "第二次认领拿不到第一次已认领的行（不重复投递）", f"b1={ids1} b2={ids2}")

# ============ F. 入站扩展 ============
print("=== F. 入站 Webhook 扩事件（growth / medication / care） ===")
r = c.post("/api/settings/webhook-token")
tok = (r.get_json() or {}).get("token") or ""
chk(bool(tok), "生成 Webhook Token", tok[:6] if tok else "")
hdr = {"Authorization": f"Bearer {tok}"}
URL = "/api/webhook/log"

r = c.post(URL, headers=hdr, json={"event": "growth", "baby_id": bid,
                                   "height": 70.5, "weight": 8.2})
chk(r.status_code == 201, "growth 事件写入 201", str(r.status_code))
conn = event_outbox._connect()
g = conn.execute("SELECT height, weight, bmi FROM growth_records ORDER BY id DESC LIMIT 1").fetchone()
conn.close()
chk(g and g["bmi"] is not None, "身高体重都给了时自动算 BMI", f"bmi={g['bmi'] if g else None}")
chk(outbox_rows()[-1]["event_type"] == "growth", "growth 记录同样 emit 出站事件")

r = c.post(URL, headers=hdr, json={"event": "growth", "baby_id": bid})
chk(r.status_code == 400, "growth 无任何测量值 → 400", str(r.status_code))

r = c.post(URL, headers=hdr, json={"event": "medication", "baby_id": bid,
                                   "medication_name": "维生素D", "dosage": "1", "dosage_unit": "粒"})
chk(r.status_code == 201, "medication 事件写入 201", str(r.status_code))

r = c.post(URL, headers=hdr, json={"event": "care", "baby_id": bid, "event_type": "bath"})
chk(r.status_code == 201, "care 事件（洗澡）写入 201", str(r.status_code))
r = c.post(URL, headers=hdr, json={"event": "care", "baby_id": bid, "event_type": "not-a-care"})
chk(r.status_code == 400, "未知照护类型 → 400（不放行野类型）", str(r.status_code))

r = c.post(URL, headers=hdr, json={"event": "temperature", "baby_id": bid,
                                   "temperature": 39.0, "measure_method": "ear"})
chk(r.status_code == 201, "原有 temperature 事件不受影响", str(r.status_code))

r = c.get("/api/webhook/status")
chk("growth" in r.get_json()["data"]["events"] and "care" in r.get_json()["data"]["events"],
    "status 接口列出扩展后的事件清单", str(r.get_json()["data"]["events"]))

# ============ G. C18 结构断言 ============
print("=== G. C18：每处业务表 INSERT 后必须有 emit ===")
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXPECT = {
    "blueprints/feeding.py": 2,      # feeding_records + pumping_records
    "blueprints/sleep.py": 1,
    "blueprints/diaper.py": 2,       # 单条 + 批量
    "blueprints/care_events.py": 1,
    "blueprints/growth.py": 1,
    "blueprints/health.py": 3,       # temperature + medication + tummy_time
    "blueprints/development.py": 2,  # 体检自动同步成长 + 辅食
    "blueprints/settings.py": 2,     # 计时器 + 批量导入
    "blueprints/webhook.py": 1,      # 入站写库
    "ai_tools.py": 4,                # feeding/sleep/diaper/growth
}
for rel, least in EXPECT.items():
    path = os.path.join(ROOT, "app", "backend", rel)
    with open(path, encoding="utf-8") as f:
        src = f.read()
    # import 行是 `import emit_record_event`（无括号），不会混进计数
    n = src.count("emit_record_event(")
    chk(n >= least, f"{rel} 至少 {least} 处 emit 调用", f"实际 {n}")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
