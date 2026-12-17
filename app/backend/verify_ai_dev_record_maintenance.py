#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能改/删出牙、里程碑、过敏测试」+「能答长了几颗牙」门禁。

背景（2026-12-16，0.0.6 迭代 9）：
  A. 上一轮让小萌**查**得到出牙/里程碑/过敏测试，但 update_record / delete_record
     的枚举还是原来 10 类。家长说「这颗牙记错了，是左上不是右上」「这条过敏记录
     删掉」，小萌只能回「不支持修改的类型」——查得到、改不了。
  B. tooth_text 上一轮只拼了「名字（编码）」，而出牙页存的 tooth_name 是**裸名**
     （「中切牙」，见前端 TEETH_DATA），中切牙一共 4 颗，只念「中切牙（51）」
     家长分不清是哪颗。改成用 FDI 首位补象限：「右上中切牙（51）」。
  C. 「长了几颗牙」「还差几颗」需要的是相对 20 颗乳牙的补集，query_records 只能回
     一串记录，模型拿 6 条记录跟 20 颗比会数错、也说不清哪几颗没长。新增
     query_teeth_summary 直接给出 erupted_count / remaining_count / missing_teeth。

判据：
  A 静态：三处类型清单都补上三类；牙名映射与前端 TEETH_DATA 逐字一致
  B 出牙口径：裸名补象限、已带方位不重复、只有编码也能读出牙名
  C 改出牙：改编码自动同步牙名、改日期、清空编码、非法编码/方位被拦
  D 改里程碑：分类、第一次标记、标题不能改空
  E 改过敏：有无反应、第几天 1~3、状态枚举
  F 删：三类都能删、无 confirm 不删、跨宝宝删不到（负向对照）
  G 出牙进度：颗数/还差/缺哪几颗/分象限，且与 query_records 的条数一致
"""
import datetime
import io
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


src = io.open(os.path.join(HERE, "ai_tools.py"), encoding="utf-8").read()
app_js_path = os.path.join(os.path.dirname(HERE), "frontend", "js", "app.js")
app_js = io.open(app_js_path, encoding="utf-8").read()

# ---------- A 静态 ----------
for t, tbl in (("teething", "teething_records"), ("milestone", "milestones"), ("allergy", "allergy_tests")):
    chk("A1 _RECORD_TABLES 含 %s（删除路径共用）" % t, '"%s": "%s"' % (t, tbl) in src)
    chk("A2 _UPDATE_FIELDS 含 %s" % t, '"%s": {' % t in src)

upd_start = src.index('"name": "update_record"')
upd_end = src.index('"name": "delete_record"', upd_start)
del_end = src.index('"name": "analyze_baby_data"', upd_end)
UPD_SCHEMA, DEL_SCHEMA = src[upd_start:upd_end], src[upd_end:del_end]
chk("A3 update_record 枚举含三类", all('"%s"' % t in UPD_SCHEMA for t in ("teething", "milestone", "allergy")))
chk("A4 delete_record 枚举含三类", all('"%s"' % t in DEL_SCHEMA for t in ("teething", "milestone", "allergy")))
chk("A5 update_record 字段说明点名三类可改字段",
    "teething（出牙）: erupt_date/tooth_code" in UPD_SCHEMA
    and "milestone（里程碑）" in UPD_SCHEMA and "allergy（过敏测试）: food_name" in UPD_SCHEMA)
chk("A6 新增 query_teeth_summary 工具定义", '"name": "query_teeth_summary"' in src)
chk("A7 query_teeth_summary 已挂到调度表",
    '"query_teeth_summary": _run_query_teeth_summary' in src)
chk("A8 牙位编码白名单取自 blueprints.development（不另抄一份）",
    "from blueprints.development import VALID_TOOTH_CODES" in src)

# 牙名映射 vs 前端 TEETH_DATA：逐字一致（那边是唯一真值源，出牙页从 code 反查名字）
teeth_block = app_js[app_js.index("TEETH_DATA = {"):]
teeth_block = teeth_block[:teeth_block.index("};")]
js_pairs = dict((c, n) for c, n in re.findall(r"code: '(\d{2})', name: '([^']+)'", teeth_block))
m = re.search(r"_FDI_TOOTH_NAME = \{(.*?)\n\}", src, re.S)
py_pairs = dict((c, n) for c, n in re.findall(r'"(\d{2})": "([^"]+)"', m.group(1))) if m else {}
chk("A9 前端 TEETH_DATA 解析到 20 个牙位", len(js_pairs) == 20, len(js_pairs))
chk("A10 后端牙名映射与前端 TEETH_DATA 完全相同（%d 码）" % len(js_pairs),
    py_pairs == js_pairs, set(py_pairs.items()) ^ set(js_pairs.items()))

# ---------- 造内存库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE teething_records (id INTEGER PRIMARY KEY, baby_id INTEGER, tooth_name TEXT,
    erupt_date TEXT, position TEXT, side TEXT, note TEXT, tooth_code TEXT);
CREATE TABLE milestones (id INTEGER PRIMARY KEY, baby_id INTEGER, title TEXT, description TEXT,
    achieved_date TEXT, category TEXT, is_first INTEGER, photo_path TEXT);
CREATE TABLE allergy_tests (id INTEGER PRIMARY KEY, baby_id INTEGER, food_name TEXT,
    test_date TEXT, day_number INTEGER, has_reaction INTEGER, reaction_detail TEXT,
    status TEXT, note TEXT);
""")

from ai_tools import (  # noqa: E402
    _run_query_records, _run_query_teeth_summary,
    _run_update_record, _run_delete_record, _teething_row_for_ai,
)

NOW = datetime.datetime.now().replace(microsecond=0)
old = (NOW - datetime.timedelta(days=200)).strftime("%Y-%m-%d")
today = NOW.strftime("%Y-%m-%d")

for i, code in enumerate(["51", "61", "71", "81", "52", "62"]):
    conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
                 " VALUES (?,1,?,?,'','','',?)", (i + 1, "", old, code))
conn.execute("UPDATE teething_records SET tooth_name = (SELECT CASE WHEN 1 THEN '中切牙' END) WHERE id IN (1,2,3,4)")
conn.execute("UPDATE teething_records SET tooth_name = '侧切牙' WHERE id IN (5,6)")
# 手填的老记录：名字自带方位、无编码
conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
             " VALUES (30,1,'下面第一颗牙',?,'','','', '')", (old,))
# 只有编码、没有名字（AI 提取没填名字）
conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
             " VALUES (31,1,?,?,'','','', '85')", ("", old))
# 别的宝宝的牙
conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
             " VALUES (50,2,'中切牙',?,'','','', '55')", (old,))

conn.execute("INSERT INTO milestones (id,baby_id,title,description,achieved_date,category,is_first,photo_path)"
             " VALUES (1,1,'会独走','走了三步',?,'motor',1,'')", (old,))
conn.execute("INSERT INTO allergy_tests (id,baby_id,food_name,test_date,day_number,has_reaction,"
             "reaction_detail,status,note) VALUES (1,1,'鸡蛋',?,2,0,'','passed','')", (old,))
conn.execute("INSERT INTO allergy_tests (id,baby_id,food_name,test_date,day_number,has_reaction,"
             "reaction_detail,status,note) VALUES (2,2,'虾',?,1,1,'红点','failed','')", (old,))

# ---------- B 出牙口径 ----------
row1 = _teething_row_for_ai(dict(conn.execute("SELECT * FROM teething_records WHERE id=1").fetchone()))
chk("B1 裸名补象限：中切牙 + 51 → 右上中切牙（51）", row1["tooth_text"] == "右上中切牙（51）", row1["tooth_text"])
row30 = _teething_row_for_ai(dict(conn.execute("SELECT * FROM teething_records WHERE id=30").fetchone()))
chk("B2 名字自带方位时不重复加前缀", row30["tooth_text"] == "下面第一颗牙", row30["tooth_text"])
row31 = _teething_row_for_ai(dict(conn.execute("SELECT * FROM teething_records WHERE id=31").fetchone()))
chk("B3 只有编码也能读出牙名（85 → 右下第二乳磨牙（85））",
    row31["tooth_text"] == "右下第二乳磨牙（85）", row31["tooth_text"])
row2 = _teething_row_for_ai(dict(conn.execute("SELECT * FROM teething_records WHERE id=2").fetchone()))
chk("B4 6x 段判成左上（61 → 左上中切牙）", row2["tooth_text"] == "左上中切牙（61）", row2["tooth_text"])

# ---------- C 改出牙 ----------
r = _run_update_record({"record_type": "teething", "record_id": 1, "fields": {"tooth_code": "52"}}, conn, 1)
after1 = dict(conn.execute("SELECT * FROM teething_records WHERE id=1").fetchone())
chk("C1 改牙位编码成功", r.get("success") is True, r)
chk("C2 改编码后牙名自动同步（中切牙 → 侧切牙）", after1["tooth_name"] == "侧切牙", after1["tooth_name"])
chk("C3 变更回报里带牙名旧值→新值",
    (r.get("changed") or {}).get("tooth_name", {}).get("新") == "侧切牙", r.get("changed"))
r = _run_update_record({"record_type": "teething", "record_id": 1,
                        "fields": {"erupt_date": today, "position": "upper", "side": "right"}}, conn, 1)
after1 = dict(conn.execute("SELECT * FROM teething_records WHERE id=1").fetchone())
chk("C4 改萌出日期/上下颌/左右侧", r.get("success") is True and after1["erupt_date"] == today
    and after1["position"] == "upper" and after1["side"] == "right", after1)
r_bad = _run_update_record({"record_type": "teething", "record_id": 1, "fields": {"tooth_code": "99"}}, conn, 1)
chk("C5 非法牙位编码被拦（99）", r_bad.get("success") is False, r_bad)
chk("C6 拦下后库里没被写脏",
    (conn.execute("SELECT tooth_code FROM teething_records WHERE id=1").fetchone()["tooth_code"]) == "52")
r_bad2 = _run_update_record({"record_type": "teething", "record_id": 1, "fields": {"position": "香蕉"}}, conn, 1)
chk("C7 非法上下颌被拦", r_bad2.get("success") is False, r_bad2)
r_clear = _run_update_record({"record_type": "teething", "record_id": 30,
                              "fields": {"tooth_code": "74"}}, conn, 1)
chk("C8 给无编码的老记录补编码", r_clear.get("success") is True
    and conn.execute("SELECT tooth_code FROM teething_records WHERE id=30").fetchone()["tooth_code"] == "74",
    r_clear)
r_clr2 = _run_update_record({"record_type": "teething", "record_id": 30, "fields": {"tooth_code": ""}}, conn, 1)
row30b = dict(conn.execute("SELECT * FROM teething_records WHERE id=30").fetchone())
chk("C9 清空编码时牙名一起清空（不留假装知道牙位的名字）",
    r_clr2.get("success") is True and row30b["tooth_code"] == "" and row30b["tooth_name"] == "", row30b)

# ---------- D 改里程碑 ----------
r = _run_update_record({"record_type": "milestone", "record_id": 1,
                        "fields": {"category": "language", "is_first": False, "title": "会叫妈妈"}}, conn, 1)
ms = dict(conn.execute("SELECT * FROM milestones WHERE id=1").fetchone())
chk("D1 改分类/第一次标记/标题", r.get("success") is True and ms["category"] == "language"
    and ms["is_first"] == 0 and ms["title"] == "会叫妈妈", ms)
chk("D2 里程碑分类非法值被拦",
    _run_update_record({"record_type": "milestone", "record_id": 1,
                        "fields": {"category": "banana"}}, conn, 1).get("success") is False)
chk("D3 里程碑标题不能改空",
    _run_update_record({"record_type": "milestone", "record_id": 1,
                        "fields": {"title": "  "}}, conn, 1).get("success") is False)
chk("D4 里程碑遇到不存在的字段只跳过并告知，不写库",
    (lambda r: r.get("success") is True and "忽略了未知字段" in (r.get("message") or "")
     and r.get("changed", {}).get("note") is None)(
        _run_update_record({"record_type": "milestone", "record_id": 1,
                            "fields": {"note": "x", "title": "会叫妈妈"}}, conn, 1)))


# ---------- E 改过敏 ----------
r = _run_update_record({"record_type": "allergy", "record_id": 1,
                        "fields": {"has_reaction": True, "day_number": 3,
                                   "reaction_detail": "嘴边红", "status": "failed"}}, conn, 1)
al = dict(conn.execute("SELECT * FROM allergy_tests WHERE id=1").fetchone())
chk("E1 改有无反应/第几天/反应详情/状态",
    r.get("success") is True and al["has_reaction"] == 1 and al["day_number"] == 3
    and al["status"] == "failed", al)
chk("E2 第几天超范围被拦（4）",
    _run_update_record({"record_type": "allergy", "record_id": 1,
                        "fields": {"day_number": 4}}, conn, 1).get("success") is False)
chk("E3 第几天为 0 被拦",
    _run_update_record({"record_type": "allergy", "record_id": 1,
                        "fields": {"day_number": 0}}, conn, 1).get("success") is False)
chk("E4 状态枚举非法被拦（banana）",
    _run_update_record({"record_type": "allergy", "record_id": 1,
                        "fields": {"status": "banana"}}, conn, 1).get("success") is False)
chk("E5 食物名不能改空",
    _run_update_record({"record_type": "allergy", "record_id": 1,
                        "fields": {"food_name": ""}}, conn, 1).get("success") is False)

# 回滚这次改动，方便后面验证删除与进度
_run_update_record({"record_type": "allergy", "record_id": 1,
                    "fields": {"has_reaction": False, "day_number": 2,
                               "reaction_detail": "", "status": "passed"}}, conn, 1)

# ---------- F 删除 ----------
for t, rid, tbl in (("teething", 31, "teething_records"),
                    ("allergy", 1, "allergy_tests")):
    before_n = conn.execute("SELECT COUNT(*) FROM %s" % tbl).fetchone()[0]
    r = _run_delete_record({"record_type": t, "record_id": rid, "confirm": True}, conn, 1)
    after_n = conn.execute("SELECT COUNT(*) FROM %s" % tbl).fetchone()[0]
    chk("F1 %s 能删（confirm=True）" % t, r.get("success") is True and after_n == before_n - 1, r)
conn.execute("INSERT INTO milestones (id,baby_id,title,description,achieved_date,category,is_first,photo_path)"
             " VALUES (2,1,'会拍手','',?,'social',0,'')", (old,))
r = _run_delete_record({"record_type": "milestone", "record_id": 2, "confirm": True}, conn, 1)
chk("F2 milestone 能删", r.get("success") is True
    and conn.execute("SELECT COUNT(*) FROM milestones WHERE id=2").fetchone()[0] == 0, r)

r = _run_delete_record({"record_type": "allergy", "record_id": 2, "confirm": False}, conn, 1)
chk("F3 不带 confirm 不删（负向）", r.get("success") is False
    and conn.execute("SELECT COUNT(*) FROM allergy_tests WHERE id=2").fetchone()[0] == 1, r)
chk("F4 confirm 写成字符串 'false' 也不删",
    _run_delete_record({"record_type": "allergy", "record_id": 2, "confirm": "false"}, conn, 1).get("success") is False
    and conn.execute("SELECT COUNT(*) FROM allergy_tests WHERE id=2").fetchone()[0] == 1)
chk("F5 跨宝宝删不到（id=50 属于宝宝 2）",
    _run_delete_record({"record_type": "teething", "record_id": 50, "confirm": True}, conn, 1).get("success") is False
    and conn.execute("SELECT COUNT(*) FROM teething_records WHERE id=50").fetchone()[0] == 1)
chk("F6 不认识的类型仍明确报错",
    _run_delete_record({"record_type": "asq", "record_id": 1, "confirm": True}, conn, 1).get("success") is False)

# ---------- G 出牙进度 ----------
summ = _run_query_teeth_summary({}, conn, 1)
n_rows = _run_query_records({"record_type": "teething"}, conn, 1)["count"]
chk("G1 已长颗数 = 出牙记录条数（口径一致）",
    summ.get("success") is True and summ["erupted_count"] == n_rows, (summ.get("erupted_count"), n_rows))
chk("G2 总数 20 颗、还差 = 20 - 已长",
    summ["total_teeth"] == 20 and summ["remaining_count"] == 20 - n_rows, summ)
chk("G3 「还没长」名单 = 20 - 能对上牙位的颗数",
    len(summ["missing_teeth"]) == 20 - summ["mapped_count"] == len(summ["missing_detail"]), summ["mapped_count"])
chk("G4 已录入的牙位编码不出现在「还没长」里",
    not ({m["tooth_code"] for m in summ["missing_detail"]}
         & {r["tooth_code"] for r in conn.execute(
             "SELECT tooth_code FROM teething_records WHERE baby_id=1 AND tooth_code != ''").fetchall()}),
    summ["missing_teeth"])
chk("G4b 有记录没编码时，名单与还差颗数会不一致这件事被说清楚",
    summ["unmapped_count"] == 2 and "别把名单当成绝对结论" in (summ.get("note") or ""), summ.get("note"))
chk("G5 分象限统计：右上 1 颗（51 已改 52，仍在右上）",
    summ["by_quadrant"].get("右上") == 1, summ["by_quadrant"])
chk("G6 有老记录缺编码时给出提示",
    "没有牙位编码" in (summ.get("note") or ""), summ.get("note"))
empty = _run_query_teeth_summary({}, conn, 99)
chk("G7 没有任何记录时不声称「一颗都没长」（负向）",
    empty["erupted_count"] == 0 and "不能推断" in (empty.get("note") or ""), empty)

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
