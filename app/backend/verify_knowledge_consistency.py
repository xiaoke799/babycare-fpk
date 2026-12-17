#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识库口径一致性（第三十轮 · 全面检查）

背景：同一个育儿口径在仓里有多个副本——ai_engine 的算法表、blueprints 的阈值、
seeds/knowledge_articles.json（知识库文章）、seeds/baby_wiki.json（育儿百科）、
seeds/expand_knowledge_seed.py（生成器）。前面几轮已修过里程碑与发热两族，
本轮把其余几处仍与权威口径冲突的文案逐条钉住，防止改一处漏一处：

  - 腹泻：WHO/AAP 首选口服补液盐，不推荐用果汁替代（高糖反而加重）
  - 屏幕：WHO 2019 —— <1 岁不建议，1 岁不建议，2-4 岁每天 ≤1 小时
  - 睡眠：WHO 2019 分段 0-3 月 14-17h / 4-11 月 12-16h / 1-2 岁 11-14h
          （与 sleep_utils.who_24h_band 同源）
  - 牙膏：ADA/AAP 3 岁以下米粒、3-6 岁豌豆
  - 免疫程序：与 blueprints.health_records.VACCINE_SCHEDULE_2025 / 2021 双轨一致
  - 热性惊厥：AAP/NICE —— 退热药不能预防热性惊厥
  - 水痘：中国疾控程序 12 月龄第 1 剂、3 周岁第 2 剂
  - 维生素 D：AAP —— 不靠晒太阳补，6 月龄以下避免直射阳光
  - 文案错字：宝宝便秘対策 → 宝宝便秘对策
  - 钙与维生素 D：出牙晚/囟门闭合晚不是缺钙的可靠指标（第三十一轮）；
    晒太阳补的是维生素 D 之外的误解——AAP 立场是不靠晒太阳补，且晒不补钙
"""
from __future__ import annotations

import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import sleep_utils  # noqa: E402
import ai_engine  # noqa: E402

SEEDS = os.path.join(HERE, "seeds")
passed = 0
failed = 0


def chk(name, cond, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print("  [OK]   " + name)
    else:
        failed += 1
        print("  [XX]   " + name + (("  -> " + str(extra)) if extra else ""))


def _load(name):
    with open(os.path.join(SEEDS, name), encoding="utf-8") as fh:
        return json.load(fh)


arts = {a["title"]: a for a in _load("knowledge_articles.json")}
wiki = {w["title"]: w for w in _load("baby_wiki.json")}
with open(os.path.join(SEEDS, "expand_knowledge_seed.py"), encoding="utf-8") as fh:
    expand_src = fh.read()
with open(os.path.join(HERE, "ai_engine.py"), encoding="utf-8") as fh:
    engine_src = fh.read()

print("=== A. 腹泻：口服补液盐，不推荐果汁 ===")
d = arts.get("宝宝腹泻护理", {}).get("content", "")
chk("腹泻文章在", bool(d))
chk("不再写「或稀释的果汁」", "稀释的果汁" not in d)
chk("明确首选口服补液盐", "首选口服补液盐" in d)
chk("明确不要用果汁/含糖饮料代替", "不要用果汁" in d and "含糖饮料" in d)

print("\n=== B. 屏幕时间：对齐 WHO 2019 ===")
s = arts.get("屏幕时间管理", {}).get("content", "")
chk("屏幕文章在", bool(s))
chk("不再写「1-2岁仅限高质量陪伴观看」", "仅限高质量陪伴观看" not in s)
chk("写明 1 岁以内不建议", "1 岁以内不建议任何屏幕时间" in s)
chk("写明 2-4 岁每天不超过 1 小时", "2-4 岁每天累计不超过 1 小时" in s)
chk("写明越少越好/家长陪伴", "越少越好" in s and "家长陪伴" in s)

print("\n=== C. 睡眠时长：对齐 WHO 2019 分段（与 sleep_utils 同源）===")
sl = arts.get("宝宝睡眠安全", {}).get("content", "")
chk("睡眠文章在", bool(sl))
chk("4-11 月龄写 12-16 小时（不是 12-15）", "4-11 个月 12-16 小时" in sl and "12-15" not in sl)
chk("0-3 月龄写 14-17 小时", "0-3 个月每天 14-17 小时" in sl)
chk("1-2 岁写 11-14 小时", "1-2 岁 11-14 小时" in sl)
chk("sleep_utils.who_24h_band(6) 仍是 (12,16)", sleep_utils.who_24h_band(6) == (12.0, 16.0),
    sleep_utils.who_24h_band(6))
chk("sleep_utils.who_24h_band(2) 仍是 (14,17)", sleep_utils.who_24h_band(2) == (14.0, 17.0),
    sleep_utils.who_24h_band(2))
chk("sleep_utils.who_24h_band(18) 仍是 (11,14)", sleep_utils.who_24h_band(18) == (11.0, 14.0),
    sleep_utils.who_24h_band(18))
chk("文章里 4-11 月区间 == who_24h_band(6)",
    "4-11 个月 12-16 小时" in sl and sleep_utils.who_24h_band(6) == (12.0, 16.0))

print("\n=== D. 牙膏用量：ADA/AAP 3 岁以下米粒、3-6 岁豌豆 ===")
o = arts.get("宝宝口腔护理", {}).get("content", "")
chk("口腔文章在", bool(o))
chk("米粒大小仍在", "米粒大小" in o)
chk("写 3 岁后改为豌豆大小（不再写 2 岁后）", "3岁后使用豌豆大小" in o and "2岁后使用豌豆" not in o)

print("\n=== E. 语言：修病句「50 个左右的双词句」 ===")
lang = arts.get("1-2岁的语言发展", {}).get("content", "")
chk("不再写「50个左右的双词句」", "50个左右的双词句" not in lang)
chk("改写为 50 个左右的词 + 两词短句", "50个左右的词" in lang and "两个词的短句" in lang)

print("\n=== F. 免疫程序：与 VACCINE_SCHEDULE_2025 双轨一致 ===")
v = arts.get("疫苗接种时间表", {}).get("content", "")
chk("疫苗时间表在", bool(v))
chk("写明 2025 版：2月龄百白破第1剂", "2月龄-脊灰第1剂、百白破第1剂" in v)
chk("写明 2025 版：4/6 月龄百白破", "4月龄-脊灰第3剂、百白破第2剂" in v and "6月龄-百白破第3剂" in v)
chk("写明 18 月龄百白破第4剂", "18月龄-百白破第4剂" in v)
chk("写明 4 岁脊灰第 4 剂", "4岁-脊灰第4剂" in v)
chk("写明 6 周岁百白破第 5 剂 + 流脑第2剂", "6周岁-百白破第5剂" in v and "A群C群流脑第2剂" in v)
chk("旧程序（2024年底前出生）单独说明", "2024 年底以前出生" in v and "白破疫苗" in v)
chk("不再把旧程序「5月龄-百白破」当唯一程序", "5月龄-百白破" not in v)
chk("年龄范围改 0-6岁", arts.get("疫苗接种时间表", {}).get("age_range") == "0-6岁",
    arts.get("疫苗接种时间表", {}).get("age_range"))
# 与表逐条互证：文字里的 6 周岁项与代码表月龄 72 一致
try:
    import blueprints.health_records as hr
    tbl = hr.VACCINE_SCHEDULE_2025
    names72 = {x["name"] for x in tbl if x["months"] == 72}
    chk("代码表 6 周岁项 = 百白破 + A群C群流脑", names72 == {"百白破疫苗", "A群C群流脑多糖疫苗"}, names72)
    dt = [x["months"] for x in tbl if x["name"] == "百白破疫苗"]
    chk("代码表百白破月龄 = [2,4,6,18,72]", dt == [2, 4, 6, 18, 72], dt)
    chk("代码表 4 岁项 = 脊灰第 4 剂",
        any(x["name"] == "脊灰疫苗" and x["months"] == 48 for x in tbl))
    old_tbl = hr.VACCINE_SCHEDULE_2021
    old_dt = [x["months"] for x in old_tbl if x["name"] == "百白破疫苗"]
    chk("2021 版百白破月龄 = [3,4,5,18]", old_dt == [3, 4, 5, 18], old_dt)
except Exception as e:  # noqa: BLE001
    chk("导入 blueprints.health_records 对照疫苗表", False, repr(e))

print("\n=== G. 宝宝便秘：标题错字（日文汉字 対策） ===")
chk("标题已改为「宝宝便秘对策」", "宝宝便秘对策" in arts)
chk("不再有「宝宝便秘対策」", "宝宝便秘対策" not in arts)

print("\n=== H. 热性惊厥：退热药不能预防（AAP / NICE NG143） ===")
j = wiki.get("发热惊厥", {})
prev = j.get("prevention", "")
chk("发热惊厥条目在", bool(prev))
chk("不再写「体温超过38°C即开始退热」防惊厥", "体温超过38°C即开始退热" not in prev)
chk("明确退热药不能预防热性惊厥", "退热药不能预防热性惊厥" in prev)
chk("说明体温高低不能预测是否发作", "不能预测" in prev)
chk("护理部分仍在（侧卧/清理口腔/记录时间）",
    "侧卧" in j.get("treatment", "") and "记录抽搐时间" in j.get("treatment", ""))

print("\n=== I. 水痘疫苗：中国疾控程序 12 月龄 + 3 周岁 ===")
w = wiki.get("水痘", {}).get("prevention", "")
chk("水痘条目预防段在", bool(w))
chk("写明 12 月龄第 1 剂、3 周岁第 2 剂", "12 月龄第 1 剂" in w and "3 周岁第 2 剂" in w)
chk("不再写美式 4-6 岁第 2 剂", "4-6岁第二剂" not in w)
chk("写明两剂至少间隔 3 个月", "至少间隔 3 个月" in w)

print("\n=== J. 维生素 D：不靠晒太阳补（AAP） ===")
vd_block = [b for b in ai_engine.HEALTH_ADVICE if "维生素d" in b["kw"]]
chk("HEALTH_ADVICE 有维生素 D 条目", bool(vd_block))
vd_text = "\n".join(vd_block[0]["lines"]) if vd_block else ""
chk("不再写「多晒太阳有助合成维生素 D」", "多晒太阳有助自身合成" not in vd_text)
chk("改写成不推荐靠晒太阳补", "不推荐靠晒太阳补维生素 D" in vd_text)
chk("保留 400 IU 与 6 月龄以下避免直射", "400 IU" in vd_text and "6 月龄以下避免阳光直射" in vd_text)

print("\n=== K. 生成器副本同步（expand_knowledge_seed.py） ===")
chk("生成器屏幕文案与 JSON 一致", arts.get("屏幕时间管理", {}).get("content", "") in expand_src)
chk("生成器独站独走文案与 JSON 一致",
    arts.get("独站与独走训练", {}).get("content", "") in expand_src)
chk("生成器里不再有旧屏幕口径", "1-2岁仅限高质量陪伴观看" not in expand_src)

print("\n=== L. 晒太阳 / 补钙：出牙晚囟门晚不是缺钙指标（第三十一轮） ===")
app_js_path = os.path.join(HERE, "..", "frontend", "js", "app.js")
with open(app_js_path, encoding="utf-8") as fh:
    app_src = fh.read()
# a) 身高建议不再把「晒太阳」当长高手段
chk("_answer_height 不再写「适当户外活动晒太阳」", "适当户外活动晒太阳" not in engine_src)
chk("改成户外活动 1-2 小时 + 防晒",
    "每天户外活动 1-2 小时" in engine_src and "避免阳光直射" in engine_src)
# b) 小萌每日提示不再写「晒太阳补钙」
chk("小萌提示不再写「晒晒太阳补钙」", "晒晒太阳补钙" not in app_src)
chk("小萌提示改成避开烈日出门", "避开烈日" in app_src)
# c) 育儿百科「钙与骨骼发育」整条口径
ca = wiki.get("钙与骨骼发育", {})
chk("钙与骨骼发育条目在", bool(ca))
chk("不再把出牙晚/囟门闭合晚写成缺钙表现",
    "缺钙可能导致出牙晚" not in ca.get("symptoms", ""))
chk("明写出牙晚/囟门闭合晚不能当判断依据",
    "不能作为缺钙的判断依据" in ca.get("symptoms", ""))
chk("写明严重缺乏时的骨骼改变（方颅/肋骨串珠/O 型腿）",
    "方颅" in ca.get("symptoms", "") and "肋骨串珠" in ca.get("symptoms", ""))
chk("处理段不再串台「添加含铁辅食」", "添加含铁辅食" not in ca.get("treatment", ""))
chk("处理段改成富含钙的辅食", "富含钙的辅食" in ca.get("treatment", ""))
chk("处理段保留 400 IU 与「不建议自行补钙」",
    "400 IU" in ca.get("treatment", "") and "不建议自行补钙" in ca.get("treatment", ""))
chk("预防段写明不靠晒太阳补维生素 D", "不推荐靠晒太阳补维生素 D" in ca.get("prevention", ""))
chk("就医段改成「不建议自行补钙」", "不建议自行补钙" in ca.get("when_to_see_doctor", ""))
# d) 全仓口径互证：HEALTH_ADVICE 与百科条目结论一致
chk("HEALTH_ADVICE 与百科条目都不靠晒太阳补 VD",
    "不推荐靠晒太阳补维生素 D" in vd_text and
    "不推荐靠晒太阳补维生素 D" in ca.get("prevention", ""))

print("\n" + "=" * 46)

print("通过 %d 项，失败 %d 项" % (passed, failed))
print("=" * 46)
sys.exit(1 if failed else 0)