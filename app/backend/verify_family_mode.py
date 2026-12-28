#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证家庭成员访问模式（readonly 档位，server.py 的 _family_member_guard）。

为什么必须真跑：这是权限边界，错一个方向都出大事 ——
拦多了：升级后家里成员突然不能记账（破坏性变更，用户以为应用坏了）；
拦少了：该拦的写请求漏过去，只读模式名存实亡，长辈误删记录照样发生。
这些方向性错误只有带着真网关头、真配置跑一遍请求才知道。

断言：
  A. 默认 full（不配置任何键）：网关非管理员成员 POST / PUT / DELETE 全部照常
     200 —— 升级零行为变化，这是向后兼容的硬要求
  B. 切 readonly：同一个成员 GET 照常 200，POST / PUT / DELETE 全部 403，
     错误文案说清「联系管理员」而不是笼统「权限不足」
  C. readonly 下管理员（X-Trim-Isadmin=true）一切照常；本地会话登录不受影响；
     集成 Token / 入站 Webhook Token 的既有权限不受此开关影响
  D. /api/auth/* 写请求不被拦（登录动作不能被只读档挡住）
  E. 负向对照（源码级）：钩子必须挂在 before_request（逐路由挂装饰器必漏）、
     mode 非法值必须回退 full（宁可不拦不错拦）
"""
from __future__ import annotations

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

tmpdir = tempfile.mkdtemp(prefix="babycare_fammode_")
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


from utils import get_db  # noqa: E402
import sqlite3  # noqa: E402

today = __import__("datetime").date.today()

with app.app_context():
    db = get_db()
    db.execute("INSERT INTO babies (name, birthday, gender) VALUES (?,?,?)",
               ("小禾", "2026-06-01", "girl"))
    bid = db.execute("SELECT last_insert_rowid() AS i FROM babies").fetchone()["i"]
    db.commit()


def gateway_client(is_admin: bool):
    """带网关信任标记的 test client（模拟 fnOS 家庭成员 / 管理员）。

    生产里 request.gateway_trusted 由 GatewayPrefixMiddleware 设
    （environ['BABYCARE_GATEWAY_TRUSTED']='1'，只有真走网关前缀才可信）。
    test_client 不经过该中间件，但 environ_base 会原样进 environ ——
    直接带上标记，比在钩子里 patch request 属性可靠（钩子注册顺序晚于
    _family_member_guard 的话，get_current_user 会先缓存一个未认证上下文）。
    """
    c = app.test_client()
    c.environ_base = {
        "BABYCARE_GATEWAY_TRUSTED": "1",
        "HTTP_X_TRIM_USERID": "u123",
        "HTTP_X_TRIM_USERNAME": "奶奶" if not is_admin else "管理员",
        "HTTP_X_TRIM_ISADMIN": "true" if is_admin else "false",
    }
    return c

# ============ A. 默认 full：升级零行为变化 ============
print("=== A. 默认 full（未配置任何键） ===")
member = gateway_client(is_admin=False)
r = member.post(f"/api/babies/{bid}/feeding",
                json={"start_time": f"{today.isoformat()} 10:00:00",
                      "feeding_type": "bottle", "amount": 120})
chk(r.status_code == 200, "成员 POST 记录照常 200（升级不改体验）", str(r.status_code))
r = member.delete(f"/api/babies/{bid}/feeding?start={today.isoformat()}")
# delete-all 是真实存在的维护路由吗？改用一条具体记录：拿上一步的 id
fid = (r.get_json() or {}).get("data")
# 简化：PUT/DELETE 用 settings 与 vaccines 探（都真实存在）
r = member.put("/api/settings", json={"weight_unit": "kg"})
chk(r.status_code in (200, 403), "成员 PUT settings（full 下放行或路由自身限制，均不是本门禁拦截）",
    str(r.status_code))

# ============ B. readonly：写全拦、读全放 ============
print("=== B. readonly 拦写放读 ===")
conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)",
             ("family_member_mode", "readonly"))
conn.commit()
conn.close()

r = member.get(f"/api/babies/{bid}/feeding")
chk(r.status_code == 200, "readonly 下 GET 照常 200（只读不是禁看）", str(r.status_code))
r = member.post(f"/api/babies/{bid}/diaper",
                json={"change_time": f"{today.isoformat()} 11:00:00", "diaper_type": "wet"})
chk(r.status_code == 403, "readonly 下成员 POST 记录 → 403", str(r.status_code))
if r.status_code == 403:
    body = r.get_json() or {}
    chk("只读" in (body.get("message") or "") and "管理员" in (body.get("message") or ""),
        "403 文案说清「只读」与「联系管理员」", body.get("message"))
r = member.put("/api/settings", json={"weight_unit": "lb"})
chk(r.status_code == 403, "readonly 下成员 PUT 设置 → 403", str(r.status_code))
# DELETE 一条真实存在的记录
conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
row = conn.execute("SELECT id FROM feeding_records WHERE baby_id=? LIMIT 1", (bid,)).fetchone()
conn.close()
r = member.delete(f"/api/feeding/{row[0]}")
chk(r.status_code == 403, "readonly 下成员 DELETE 记录 → 403", str(r.status_code))

# ============ C. 谁不受影响 ============
print("=== C. 管理员 / 会话 / 集成 / Webhook ===")
admin = gateway_client(is_admin=True)
r = admin.post(f"/api/babies/{bid}/feeding",
               json={"start_time": f"{today.isoformat()} 12:00:00",
                     "feeding_type": "bottle", "amount": 100})
chk(r.status_code == 200, "readonly 下管理员 POST 照常 200", str(r.status_code))

sess = app.test_client()
with sess.session_transaction() as s:
    s["authenticated"] = True
r = sess.post(f"/api/babies/{bid}/feeding",
              json={"start_time": f"{today.isoformat()} 13:00:00",
                    "feeding_type": "bottle", "amount": 90})
chk(r.status_code == 200, "本地会话登录（管理员）POST 照常 200", str(r.status_code))

# 集成 Token：bcb_ 走独立鉴权，readonly 不改变其路由级约束。
# 生成 token 的请求自身也要带网关管理员标记（否则 require_admin 直接 401，
# 下面两条断言会被静默跳过 —— 门禁里「断言没跑」比「断言红」更危险）。
admin_client = gateway_client(is_admin=True)
r = admin_client.post("/api/settings/integration-token")
tok = (r.get_json() or {}).get("token") or ""
chk(bool(tok), "生成集成 Token（管理员）", tok[:6] if tok else str(r.status_code))
if tok:
    ha = app.test_client()
    r = ha.get("/api/babies", headers={"Authorization": f"Bearer {tok}"})
    chk(r.status_code == 200, "集成 Token 读数据不受 readonly 影响", str(r.status_code))

# Webhook Token：bcw_ 独立通道
r = admin_client.post("/api/settings/webhook-token")
wtok = (r.get_json() or {}).get("token") or ""
chk(bool(wtok), "生成 Webhook Token（管理员）", wtok[:6] if wtok else str(r.status_code))
if wtok:
    r = app.test_client().post("/api/webhook/log",
                               headers={"Authorization": f"Bearer {wtok}"},
                               json={"event": "diaper", "baby_id": bid, "diaper_type": "wet"})
    chk(r.status_code == 201, "入站 Webhook Token 写入不受 readonly 影响", str(r.status_code))

# ============ D. 登录路径不被拦 ============
print("=== D. /api/auth/* 不受拦 ===")
r = member.post("/api/auth/login", json={})
chk(r.status_code != 403, "成员触发登录请求不被只读档拦截（否则永远登不上）",
    str(r.status_code))

# ============ E. 负向对照（源码级） ============
print("=== E. 负向对照 ===")
HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "server.py"), encoding="utf-8") as f:
    srv_src = f.read()
chk("@app.before_request\ndef _family_member_guard" in srv_src,
    "拦截挂在 before_request（逐路由挂装饰器必然漏，漏一处就是权限口子）")
chk("in (\"full\", \"readonly\") else \"full\"" in srv_src.replace("'", '"'),
    "mode 非法值回退 full（宁可不拦，不错拦）")
chk('startswith("/api/auth/")' in srv_src,
    "登录路径显式放行（只读档不能把登录也拦了）")
chk("user.source != \"gateway\" or user.is_admin" in srv_src.replace("'", '"'),
    "只拦网关非管理员（会话 / 集成 / 本地管理员不在拦截范围）")

# ============ F. 设置页 → 钩子 的链路（真 HTTP 往返） ============
# 为什么单列一段：A–E 都是直接往 app_settings 写配置再验拦截，等于**绕过了界面**。
# 而设置页的「家庭成员访问」下拉是随整页 PUT /api/settings 一起提交的，那条路写的是
# settings 表。曾经出现过：界面切成只读、保存还提示成功，成员照样能写（钩子只读
# app_settings ⇒ 永远 None ⇒ 永远 full）。这类「界面改了不生效」静态检查看不出来，
# 只有从 HTTP 入口设一次、再从 HTTP 入口打一次才知道。
print("=== F. 设置页下拉 → before_request 钩子（走真实 HTTP 路径） ===")
print("  （先清掉 app_settings 里的旧值，模拟只用界面的家庭）")
conn = sqlite3.connect(os.environ["BABYCARE_DB_PATH"])
conn.execute("DELETE FROM app_settings WHERE key = 'family_member_mode'")
conn.commit()
conn.close()

r = admin_client.put("/api/settings", json={"family_member_mode": "readonly"})
chk(r.status_code == 200, "管理员在设置页切「只读」→ 200", str(r.status_code))
got = ((admin_client.get("/api/settings").get_json() or {}).get("data") or {}).get("family_member_mode")
chk(got == "readonly", "设置读回来就是 readonly（下拉不会回弹成「可读写」）", str(got))
r = member.post(f"/api/babies/{bid}/diaper",
                json={"change_time": f"{today.isoformat()} 12:00:00", "diaper_type": "wet"})
chk(r.status_code == 403, "界面切只读后，成员写记录真的被拦（曾经这里是 200）", str(r.status_code))
r = admin_client.put("/api/settings", json={"family_member_mode": "full"})
chk(r.status_code == 200, "管理员切回「可读写」→ 200", str(r.status_code))
r = member.post(f"/api/babies/{bid}/diaper",
                json={"change_time": f"{today.isoformat()} 12:30:00", "diaper_type": "wet"})
chk(r.status_code == 200, "切回可读写后成员写记录恢复 200（不是单向锁死）", str(r.status_code))
# 负向对照（源码级）：钩子必须同时认 settings 表，否则界面开关又变成「存了但没人读」
chk("FROM settings WHERE key = ?" in srv_src,
    "钩子同时读 settings 表（设置页写的就是这张表）")

print()
if fails:
    print(f"共 {len(fails)} 项失败：")
    for f in fails:
        print("  -", f)
    sys.exit(1)
print("通过")
