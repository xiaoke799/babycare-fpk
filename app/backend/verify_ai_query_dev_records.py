#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""「小萌能查出牙 / 里程碑 / 过敏测试」+「这三类按状态清单查全量历史」门禁。

背景（2026-12-16，0.0.6 口径本轮）：
  A. query_records 的 table_map 只有 10 类，没有出牙 / 里程碑 / 过敏测试。
     家长问「宝宝长了几颗牙」「他会走路了吗」「鸡蛋过敏过了吗」，小萌只能回
     「不支持的记录类型: teething」——而这三张表在库里一直是有的
     （teething_records / milestones / allergy_tests）。
  B. 就算接进去，直接套 query_records 的 days 窗口也是错的：出牙、里程碑、
     过敏结论都是**长期状态**，不是「近 7 天发生过的事」。家长问「长了几颗牙」时
     7 天窗口里一条都没有，小萌会答「近 7 天没有出牙记录」——事实上他长了 6 颗。
  C. 这三类的库值是给界面用的编码：牙位是 FDI 编码（51~85）、过敏结论是
     has_reaction(0/1) + status(testing/passed/failed)、里程碑分类是
     motor/language/social/cognitive/other。直接把编码丢给模型，它会照念 "51"
     或者把 status=passed 理解成「通过了什么」。（同型教训：哺乳时长 608 秒被
     答成 608 分钟。）

判据：
  A 静态：schema enum / 描述 / table_map / history_types 都到位
  B 功能：三类都能查到，且不受 days 限制（300 天前的记录照样返回）
  C 口径：牙位编码、过敏结论、里程碑分类都有中文 *_text
  D 负向对照：普通类型（feeding）的 days 窗口**没有**被改坏；limit 仍生效；
     不认识的类型仍明确报错；只有名字没有编码时不会拼出「牙位 None」
"""
import datetime
import io
import os
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PASSED, FAILED = [], []


def chk(name, cond, detail=None):
    (PASSED if cond else FAILED).append(name)
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else "   <- %s" % (detail,)))


src = io.open(os.path.join(HERE, "ai_tools.py"), encoding="utf-8").read()


def _query_block():
    """截出 query_records 的 schema 段与 _run_query_records 实现段。"""
    start = src.index('"name": "query_records"')
    end = src.index('"name": "query_baby_info"', start) if '"name": "query_baby_info"' in src[start:] else -1
    schema = src[start:start + 2000]
    impl_start = src.index("def _run_query_records(")
    impl_end = src.index("def _run_create_feeding_record(", impl_start)
    return schema, src[impl_start:impl_end]


SCHEMA, IMPL = _query_block()

# ---------- A 静态 ----------
for t in ("teething", "milestone", "allergy"):
    chk("A1 query_records enum 含 %s" % t, '"%s"' % t in SCHEMA, t)
chk("A2 描述里说明这三类是长期状态、不受 days 限制",
    "不受 days 限制" in SCHEMA, SCHEMA[:200])
chk("A3 描述里点名 teething/milestone/allergy 三类",
    all(k in SCHEMA for k in ("teething(出牙)", "milestone(成长里程碑", "allergy(辅食过敏")))
chk("A4 table_map 接出牙表", '"teething": ("teething_records", "erupt_date")' in IMPL)
chk("A5 table_map 接里程碑表", '"milestone": ("milestones", "achieved_date")' in IMPL)
chk("A6 table_map 接过敏测试表", '"allergy": ("allergy_tests", "test_date")' in IMPL)
_hist = IMPL.split("history_types = ")[1].split("}")[0].replace("\n", "")
chk("A7 history_types 明确列出三类（后续追加的长期档案类不冲突）",
    all(('"%s"' % t) in _hist or ("'%s'" % t) in _hist
        for t in ("teething", "milestone", "allergy"))
    and "feeding" not in _hist, _hist)

chk("A8 历史类型走不带 since 的分支（全量）",
    'if record_type in history_types:' in IMPL and "WHERE baby_id = ? ORDER BY" in IMPL)
chk("A9 返回体带 time_scope，模型知道窗口口径", '"time_scope"' in IMPL)

# ---------- 造内存库 ----------
conn = sqlite3.connect(":memory:")
conn.row_factory = sqlite3.Row
conn.executescript("""
CREATE TABLE feeding_records (id INTEGER PRIMARY KEY, baby_id INTEGER, start_time TEXT,
    feeding_type TEXT, left_duration INTEGER, right_duration INTEGER, note TEXT);
CREATE TABLE teething_records (id INTEGER PRIMARY KEY, baby_id INTEGER, tooth_name TEXT,
    erupt_date TEXT, position TEXT, side TEXT, note TEXT, tooth_code TEXT);
CREATE TABLE milestones (id INTEGER PRIMARY KEY, baby_id INTEGER, title TEXT, description TEXT,
    achieved_date TEXT, category TEXT, is_first INTEGER, photo_path TEXT);
CREATE TABLE allergy_tests (id INTEGER PRIMARY KEY, baby_id INTEGER, food_name TEXT,
    test_date TEXT, day_number INTEGER, has_reaction INTEGER, reaction_detail TEXT,
    status TEXT, note TEXT);
""")

from ai_tools import _run_query_records  # noqa: E402

NOW = datetime.datetime.now().replace(microsecond=0)
old = (NOW - datetime.timedelta(days=300)).strftime("%Y-%m-%d")
recent = (NOW - datetime.timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")

conn.execute("INSERT INTO feeding_records (id,baby_id,start_time,feeding_type,left_duration,right_duration)"
             " VALUES (1,1,?,'breast',608,260)", (old + " 08:00:00",))
conn.execute("INSERT INTO feeding_records (id,baby_id,start_time,feeding_type,left_duration,right_duration)"
             " VALUES (2,1,?,'breast',300,0)", (recent,))
# 6 颗牙，全是几百天前长的（这是常态：牙长出来就一直在）
for i, (code, name) in enumerate([("51", "右上中切牙"), ("61", "左上中切牙"), ("52", "右上侧切牙"),
                                  ("62", "左上侧切牙"), ("71", "左下中切牙"), ("81", "右下中切牙")]):
    conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
                 " VALUES (?,1,?,?,'','','',?)", (i + 1, name, old, code))
# 一条显式填了 position 的记录：显式值要优先于编码推导
conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
             " VALUES (20,1,'右上中切牙',?,'lower','left','补记的', '51')", (old,))
# 一条只有名字、没有编码的老记录（migrations v7 之前）
conn.execute("INSERT INTO teething_records (id,baby_id,tooth_name,erupt_date,position,side,note,tooth_code)"
             " VALUES (21,1,'下面第一颗牙',?,'','','', '')", (old,))

conn.execute("INSERT INTO milestones (id,baby_id,title,description,achieved_date,category,is_first,photo_path)"
             " VALUES (1,1,'会独走','自己走了三步',?,'motor',1,'')", (old,))
conn.execute("INSERT INTO milestones (id,baby_id,title,description,achieved_date,category,is_first,photo_path)"
             " VALUES (2,1,'叫妈妈','有意识叫',?,'language',0,'')", (old,))

conn.execute("INSERT INTO allergy_tests (id,baby_id,food_name,test_date,day_number,has_reaction,"
             "reaction_detail,status,note) VALUES (1,1,'鸡蛋',?,2,0,'','passed','三天没事')", (old,))
conn.execute("INSERT INTO allergy_tests (id,baby_id,food_name,test_date,day_number,has_reaction,"
             "reaction_detail,status,note) VALUES (2,1,'虾',?,1,1,'嘴边起红点','failed','先停')", (old,))

# ---------- B 功能 ----------
r = _run_query_records({"record_type": "teething", "days": 7}, conn, 1)
chk("B1 出牙能查（不再报不支持）", r.get("success") is True, r)
chk("B2 300 天前的牙照样返回（不受 days=7 限制）", r.get("count") == 8, r.get("count"))
r_m = _run_query_records({"record_type": "milestone", "days": 7}, conn, 1)
chk("B3 里程碑能查且取全量历史", r_m.get("success") is True and r_m.get("count") == 2, r_m)
r_a = _run_query_records({"record_type": "allergy", "days": 7}, conn, 1)
chk("B4 过敏测试能查且取全量历史", r_a.get("success") is True and r_a.get("count") == 2, r_a)
chk("B5 三类都回 time_scope=全部历史",
    all("全部历史" in (x.get("time_scope") or "") for x in (r, r_m, r_a)),
    [x.get("time_scope") for x in (r, r_m, r_a)])
chk("B6 时间列正确回传",
    r.get("time_field") == "erupt_date" and r_m.get("time_field") == "achieved_date"
    and r_a.get("time_field") == "test_date")

# ---------- C 中文口径 ----------
by_id = {row["id"]: row for row in r["records"]}
chk("C1 牙位翻成「名字（编码）」", by_id[1]["tooth_text"] == "右上中切牙（51）", by_id[1]["tooth_text"])
chk("C2 位置/左右由 FDI 编码补出（51 → 上颌/右侧）",
    by_id[1]["position_text"] == "上颌" and by_id[1]["side_text"] == "右侧",
    (by_id[1]["position_text"], by_id[1]["side_text"]))
chk("C3 编码 7x 段判成下颌/左侧", by_id[5]["position_text"] == "下颌" and by_id[5]["side_text"] == "左侧",
    (by_id[5]["position_text"], by_id[5]["side_text"]))
chk("C4 显式 position/side 优先于编码推导",
    by_id[20]["position_text"] == "下颌" and by_id[20]["side_text"] == "左侧",
    (by_id[20]["position_text"], by_id[20]["side_text"]))
amap = {row["id"]: row for row in r_a["records"]}
chk("C5 过敏结论翻中文（无反应 / 通过）",
    amap[1]["reaction_text"] == "无反应" and "通过" in amap[1]["status_text"],
    (amap[1]["reaction_text"], amap[1]["status_text"]))
chk("C6 过敏结论翻中文（有反应 / 未通过）",
    amap[2]["reaction_text"] == "有反应" and "未通过" in amap[2]["status_text"],
    (amap[2]["reaction_text"], amap[2]["status_text"]))
mmap = {row["id"]: row for row in r_m["records"]}
chk("C7 里程碑分类翻中文", mmap[1]["category_text"] == "大运动" and mmap[2]["category_text"] == "语言",
    (mmap[1]["category_text"], mmap[2]["category_text"]))
chk("C8 「第一次」单独标出来",
    "第一次" in mmap[1]["first_text"] and "第一次" not in mmap[2]["first_text"],
    (mmap[1]["first_text"], mmap[2]["first_text"]))

# ---------- D 负向对照 ----------
r_f = _run_query_records({"record_type": "feeding", "days": 7}, conn, 1)
chk("D1 普通类型仍按 days 过滤：300 天前的喂养查不到",
    r_f.get("count") == 1, r_f.get("count"))
chk("D2 普通类型 time_scope 带自然日区间（迭代 29 改口径）", "近 7 个日历日" in (r_f.get("time_scope") or "") and "含今天" in (r_f.get("time_scope") or ""),
    r_f.get("time_scope"))
chk("D3 limit 对历史类型同样生效",
    _run_query_records({"record_type": "teething", "limit": 3}, conn, 1).get("count") == 3)
chk("D4 不认识的类型仍明确报错",
    _run_query_records({"record_type": "asq"}, conn, 1).get("success") is False)
chk("D5 只有名字没编码时不拼出「牙位 None」",
    by_id[21]["tooth_text"] == "下面第一颗牙", by_id[21]["tooth_text"])
chk("D6 跨宝宝查不到别人的记录",
    _run_query_records({"record_type": "teething"}, conn, 2).get("count") == 0)

print("\n%d/%d passed" % (len(PASSED), len(PASSED) + len(FAILED)))
if FAILED:
    print("FAILED: " + ", ".join(FAILED))
    sys.exit(1)
