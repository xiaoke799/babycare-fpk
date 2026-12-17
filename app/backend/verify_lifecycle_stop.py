#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生命周期脚本门禁（2026-12-18，0.0.8）。

覆盖：
  A. cmd/* 全部 bash 语法合法
  B. cmd/main：
     - is_our_pid 必须同时校验「是后端进程」+「属于 babycare-fpk」，
       不能按 server.py 泛匹配（NAS 上其他 Python 应用可能也叫 server.py）；
     - start 必须先判断 already running，再清理残留（否则 start 会先杀掉自己再重启）；
     - stop / status 对 PID 文件里指向无关进程（PID 复用）时不能误杀；
  C. uninstall_init / upgrade_init 复用 main stop（身份校验 + 优雅停止 + 限定清理），
     只停进程/写停止标记，不删数据库与密钥；
  D. upgrade_callback 会生成真实可用的 SQLite 热备份，且把 root 新建的备份路径
     归属修回应用用户（避免升级后应用无法写备份）。

跑法：python verify_lifecycle_stop.py
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(BACKEND))

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


def read(p):
    return io.open(p, encoding="utf-8").read()


def wsl_path(p):
    p = os.path.abspath(p)
    return "/mnt/" + p[0].lower() + "/" + p[2:].replace("\\", "/")


# ---------- A/B/C/D 静态契约 ----------
cmd_dir = os.path.join(ROOT, "cmd")
main_src = read(os.path.join(cmd_dir, "main"))
uninit_src = read(os.path.join(cmd_dir, "uninstall_init"))
upinit_src = read(os.path.join(cmd_dir, "upgrade_init"))
upcb_src = read(os.path.join(cmd_dir, "upgrade_callback"))

chk("B1 cmd/main 的 is_our_pid 同时要求后端特征 + babycare-fpk 归属",
    '*"server:app"*|*"start_server.py"*|*"server.py"*' in main_src
    and "*babycare-fpk*" in main_src
    and "BABYCARE_DATA_DIR" in main_src
    and "BABYCARE_SOCKET_PATH" in main_src)

chk("B2 kill_all_residuals 只清理通过 is_our_pid 校验的进程（ps 回退也带 babycare-fpk 过滤）",
    'if is_our_pid "$pid"; then' in main_src
    and 'grep "babycare-fpk"' in main_src)

start_body = main_src.split("start() {", 1)[1].split("\nstop() {", 1)[0] \
    if "start() {" in main_src and "\nstop() {" in main_src else ""
_start_running_pos = start_body.find('echo "$APP_NAME is already running')
_start_kill_pos = start_body.find("\n    kill_all_residuals")
chk("B3 start 先判断 already running 再 kill_all_residuals（不会把正在运行的自己先杀掉）",
    bool(start_body) and _start_running_pos >= 0 and _start_kill_pos >= 0
    and _start_running_pos < _start_kill_pos,
    (_start_running_pos, _start_kill_pos))

chk("C1 uninstall_init 复用 cmd/main stop，不删数据",
    'bash "$SCRIPT_DIR/main" stop' in uninit_src
    and "rm -rf" not in uninit_src
    and "babycare.db" not in uninit_src)

chk("C2 upgrade_init 复用 cmd/main stop，不删数据",
    'bash "$SCRIPT_DIR/main" stop' in upinit_src
    and "rm -rf" not in upinit_src
    and "babycare.db" not in upinit_src)

chk("D1 upgrade_callback 备份后把新建备份路径 chown 回应用用户",
    'chown "$_OWNER:$_GROUP"' in upcb_src
    and "backups/db/pre-upgrade-*.db" in upcb_src)

chk("D3 upgrade_callback chown 覆盖 babycare.db-wal/-shm，避免 root 热备份留下错属主附属文件",
    '"$DATA_DIR/babycare.db"' in upcb_src
    and '"$DATA_DIR/babycare.db-wal"' in upcb_src
    and '"$DATA_DIR/babycare.db-shm"' in upcb_src)

# ---------- 运行时（WSL bash）真实进程验证 ----------
RUN_SCRIPT = r'''set -u
BASE="$(mktemp -d /tmp/bc_lifecycle_XXXXXX)"
ROOT="$PWD"
FOREIGN_PID=""
OWN_PID=""
OWN2_PID=""
UP_PID=""
cleanup() {
  for p in "$FOREIGN_PID" "$OWN_PID" "$OWN2_PID" "$UP_PID"; do
    [ -n "$p" ] && kill -9 "$p" 2>/dev/null || true
  done
  rm -rf "$BASE"
}
trap cleanup EXIT

for f in "$ROOT"/cmd/*; do
  bash -n "$f" || { echo "FAIL_BASH_SYNTAX:$f"; exit 10; }
done
echo "MARK bash_syntax_ok"

mkdir -p "$BASE/foreign" "$BASE/fake-babycare-fpk/backend" "$BASE/appdest" "$BASE/etc"
printf 'import time\ntime.sleep(60)\n' > "$BASE/foreign/server.py"
printf 'import time\ntime.sleep(60)\n' > "$BASE/fake-babycare-fpk/backend/server.py"
( cd "$ROOT" && exec python3 "$BASE/foreign/server.py" ) &
FOREIGN_PID=$!
sleep 0.5

run_main() {
  TRIM_PKGVAR="$1" TRIM_APPDEST="$BASE/appdest" TRIM_PKGETC="$BASE/etc" \
    TRIM_TEMP_LOGFILE="$BASE/main.log" bash "$ROOT/cmd/main" "${@:2}"
}

# 1) PID 文件指向无关 server.py：status 必须判未运行，stop 不能杀它
mkdir -p "$BASE/data1"
echo "$FOREIGN_PID" > "$BASE/data1/babycare-fpk.pid"
OUT=$(run_main "$BASE/data1" status 2>&1); RC=$?
if [ "$RC" -eq 3 ] && kill -0 "$FOREIGN_PID" 2>/dev/null; then
  echo "MARK foreign_status_rejected"
else
  echo "FAIL_FOREIGN_STATUS rc=$RC out=$OUT"; exit 1
fi
OUT=$(run_main "$BASE/data1" stop 2>&1); RC=$?
if [ "$RC" -eq 0 ] && kill -0 "$FOREIGN_PID" 2>/dev/null; then
  echo "MARK foreign_stop_safe"
else
  echo "FAIL_FOREIGN_STOP rc=$RC out=$OUT"; exit 1
fi

# 2) 本应用进程已在运行：start 必须直接报 already running，不能杀掉它
( cd "$BASE/fake-babycare-fpk/backend" && exec python3 "$BASE/fake-babycare-fpk/backend/server.py" ) &
OWN_PID=$!
sleep 0.4
mkdir -p "$BASE/data2"
echo "$OWN_PID" > "$BASE/data2/babycare-fpk.pid"
OUT=$(run_main "$BASE/data2" start 2>&1); RC=$?
if [ "$RC" -eq 0 ] && kill -0 "$OWN_PID" 2>/dev/null && echo "$OUT" | grep -q "already running"; then
  echo "MARK start_already_running_safe"
else
  echo "FAIL_START_RUNNING rc=$RC out=$OUT"; exit 1
fi

# 3) stop 应停止本应用后端进程（通过 babycare-fpk 路径校验）
OUT=$(run_main "$BASE/data2" stop 2>&1); RC=$?
wait "$OWN_PID" 2>/dev/null || true
if [ "$RC" -eq 0 ] && ! kill -0 "$OWN_PID" 2>/dev/null; then
  echo "MARK own_stop_killed"
else
  echo "FAIL_OWN_STOP rc=$RC out=$OUT"; exit 1
fi
OWN_PID=""

# 4) uninstall_init：停本应用进程、保留数据库、写停止标记、不碰无关进程
( cd "$BASE/fake-babycare-fpk/backend" && exec python3 "$BASE/fake-babycare-fpk/backend/server.py" ) &
OWN2_PID=$!
sleep 0.4
mkdir -p "$BASE/data4"
echo "$OWN2_PID" > "$BASE/data4/babycare-fpk.pid"
printf 'keepme' > "$BASE/data4/babycare.db"
OUT=$(TRIM_PKGVAR="$BASE/data4" TRIM_APPDEST="$BASE/appdest" TRIM_PKGETC="$BASE/etc" bash "$ROOT/cmd/uninstall_init" 2>&1); RC=$?
wait "$OWN2_PID" 2>/dev/null || true
if [ "$RC" -eq 0 ] && [ "$(cat "$BASE/data4/babycare.db")" = "keepme" ] \
   && [ -f "$BASE/data4/.stop_requested" ] && ! kill -0 "$OWN2_PID" 2>/dev/null \
   && kill -0 "$FOREIGN_PID" 2>/dev/null; then
  echo "MARK uninstall_init_ok"
else
  echo "FAIL_UNINSTALL_INIT rc=$RC out=$OUT"; exit 1
fi
OWN2_PID=""

# 5) upgrade_init：停本应用进程、保留数据库
( cd "$BASE/fake-babycare-fpk/backend" && exec python3 "$BASE/fake-babycare-fpk/backend/server.py" ) &
UP_PID=$!
sleep 0.4
mkdir -p "$BASE/data5"
echo "$UP_PID" > "$BASE/data5/babycare-fpk.pid"
printf 'db5' > "$BASE/data5/babycare.db"
OUT=$(TRIM_PKGVAR="$BASE/data5" TRIM_APPDEST="$BASE/noapp" TRIM_PKGETC="$BASE/etc" TRIM_TEMP_LOGFILE="$BASE/upgrade.log" bash "$ROOT/cmd/upgrade_init" 2>&1); RC=$?
wait "$UP_PID" 2>/dev/null || true
if [ "$RC" -eq 0 ] && [ "$(cat "$BASE/data5/babycare.db")" = "db5" ] \
   && ! kill -0 "$UP_PID" 2>/dev/null; then
  echo "MARK upgrade_init_ok"
else
  echo "FAIL_UPGRADE_INIT rc=$RC out=$OUT"; exit 1
fi
UP_PID=""

# 6) upgrade_callback：真实生成 pre-upgrade SQLite 热备份，不损坏原库
mkdir -p "$BASE/data6" "$BASE/fakeapp/backend"
printf '# placeholder\n' > "$BASE/fakeapp/backend/server.py"
python3 - "$BASE/data6/babycare.db" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('PRAGMA journal_mode=WAL')
c.execute('create table t(x)')
c.execute('insert into t values(7)')
c.commit()
c.close()
PY
OUT=$(TRIM_PKGVAR="$BASE/data6" TRIM_APPDEST="$BASE/fakeapp" TRIM_APPVER="0.0.8" bash "$ROOT/cmd/upgrade_callback" 2>&1); RC=$?
BACKUP_COUNT=$(ls "$BASE/data6"/backups/db/pre-upgrade-*.db 2>/dev/null | wc -l)
if [ "$RC" -eq 0 ] && [ "$BACKUP_COUNT" -ge 1 ] \
   && [ -s "$BASE/data6/babycare.db" ] && echo "$OUT" | grep -q "备份完成"; then
  echo "MARK upgrade_callback_backup_ok"
else
  echo "FAIL_UPGRADE_CALLBACK rc=$RC backups=$BACKUP_COUNT out=$OUT"; exit 1
fi

echo "ALL_OK"
'''

tmp_dir = tempfile.mkdtemp(prefix="babycare_lifecycle_")
script_path = os.path.join(tmp_dir, "run_test.sh")
io.open(script_path, "w", encoding="utf-8", newline="\n").write(RUN_SCRIPT)
try:
    res = subprocess.run(
        ["bash", wsl_path(script_path)],
        cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120)
    out = res.stdout.decode("utf-8", "replace")
    rc = res.returncode
finally:
    shutil.rmtree(tmp_dir, ignore_errors=True)

if rc != 0 or "ALL_OK" not in out:
    print(out.strip())
chk("A1 cmd/* 全部 bash 语法合法", "MARK bash_syntax_ok" in out, out[-500:])
chk("B4 无关 server.py 的 PID 被拒绝（status=3）",
    "MARK foreign_status_rejected" in out, out)
chk("B5 stop 不会误杀无关 server.py 进程", "MARK foreign_stop_safe" in out, out)
chk("B6 start 遇到本应用已在运行时直接返回，不杀正在运行的进程",
    "MARK start_already_running_safe" in out, out)
chk("B7 stop 能正确停止本应用后端进程", "MARK own_stop_killed" in out, out)
chk("C3 uninstall_init 停进程/保留数据库/写停止标记，且不误杀无关进程",
    "MARK uninstall_init_ok" in out, out)
chk("C4 upgrade_init 停进程且保留数据库", "MARK upgrade_init_ok" in out, out)
chk("D2 upgrade_callback 生成真实可用的升级前 SQLite 热备份",
    "MARK upgrade_callback_backup_ok" in out, out)
chk("运行脚本整体返回 0", rc == 0 and "ALL_OK" in out, (rc, out[-500:]))

print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
if FAILED:
    print("FAILED: " + "; ".join(FAILED))
    sys.exit(1)