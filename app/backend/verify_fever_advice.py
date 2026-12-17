#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""发热护理口径门禁：建议文案必须和分级函数、就医指征讲同一件事。

缺陷（2026-12-16 第二十四轮）：同一套发热知识在四处各说一套。

1. `ai_engine.HEALTH_ADVICE` 发烧护理第一条写「38.5°C 以下优先物理降温：温水擦浴」。
   《中国 0 至 5 岁儿童病因不明急性发热诊断和处理若干问题循证指南（2016）》与
   AAP、NICE NG143 都**不推荐**温水擦浴退热：降温短暂，反而明显增加寒战、
   鸡皮疙瘩与哭闹。等于教家长做一件指南明确不建议、且让孩子更难受的事。
2. 同一条把「38.5°C」当成用药门槛。指南的指征是「孩子不舒服」，不是某个数字：
   精神好、没有不适，超过 38.5°C 也可以不用药；精神差、明显不适，不到 38.5°C
   也可以用。
3. `_answer_health` 兜底文案写「发烧超过38.5°C建议就医」，与 `health.py` 的
   月龄分层指征（3 月龄以下 ≥38.0°C 必须就医）冲突：3 月龄以下 38.2°C 照着
   这句就是「没超过 38.5，不用去」，正好漏掉最该去的那一档。
4. 种子文章《宝宝发烧护理》把分度写成「37.5 低热 / 38.5 以上高热」，与
   `health._FEVER_LEVELS`（37.5 低热 / 38.1 中等热 / 39.0 高热）对不上，
   同一 App 里两套分度。

修法：四处统一到 2016 指南口径（分级用 `health._FEVER_LEVELS`，就医用
`health.urgent_referral`），并删掉所有「擦浴/冰敷」的正面推荐。

用法：python app/backend/verify_fever_advice.py
退出码 0=通过，1=不通过，2=跑不起来。
"""

import os
import sys
import json
import tempfile

BACKEND = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BACKEND)

TMP_DIR = tempfile.mkdtemp(prefix="babycare_fever_verify_")
os.environ["BABYCARE_DATA_DIR"] = TMP_DIR
os.environ["BABYCARE_DB_PATH"] = os.path.join(TMP_DIR, "babycare.db")

# Windows 没有 fcntl，先打桩再 import server
_fcntl = type(sys)("fcntl")
for _n in ("LOCK_EX", "LOCK_SH", "LOCK_NB", "LOCK_UN"):
    setattr(_fcntl, _n, 0)
_fcntl.flock = lambda *a, **k: None
_fcntl.lockf = lambda *a, **k: None
sys.modules["fcntl"] = _fcntl

import server  # noqa: E402,F401
import ai_engine  # noqa: E402
from blueprints import health as health_mod  # noqa: E402

_passed = 0
_failed = 0


def check(name, ok, detail=""):
    global _passed, _failed
    if ok:
        _passed += 1
        print(f"  [PASS] {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name}" + (f" — {detail}" if detail else ""))


def _fever_item():
    for item in ai_engine.HEALTH_ADVICE:
        if item["title"] == "发烧护理":
            return item
    return None


item = _fever_item()
check("发烧护理条目存在", item is not None)
lines = item["lines"] if item else []
text = "\n".join(lines)

# ---- 1. 不再推荐物理降温 ----
check("发烧护理不再出现「优先物理降温」", "优先物理降温" not in text, text[:120])
check("发烧护理提到擦浴时必须是不推荐的口径",
      all(("不推荐" in ln) for ln in lines if "擦浴" in ln) and any("擦浴" in ln for ln in lines),
      [ln for ln in lines if "擦浴" in ln])
check("发烧护理不再把温水擦浴当护理手段",
      "温水擦浴、减少衣物、多喂水" not in text)

# ---- 2. 用药指征是「不舒服」，不是固定体温 ----
check("用药指征改写为「按不适/精神」而不是「38.5 以上」",
      "38.5°C 以上或精神差，可在医生指导下使用退烧药" not in text)
check("明确写出「精神好时 38.5°C 也可以不用退热药」",
      any("38.5" in ln and ("也可以" in ln or "也可以先不吃退热药" in ln) for ln in lines), lines[:2])
check("退热药按体重、不推荐交替或联合",
      any("按体重" in ln for ln in lines) and any("交替" in ln for ln in lines))

# ---- 3. 就医指征与 urgent_referral 对齐 ----
# 第五十六轮：这句改成按月龄动态生成（_fever_urgent_lines），所以不能再看静态 lines，
# 要按真实月龄取输出：3 月龄以下给 ≥38.0 那一档、3~6 月龄给 ≥39.0 那一档。
_f1 = ai_engine._answer_health("宝宝发烧了", None, None, {"age_months": 1}).split("\n")
_f4 = ai_engine._answer_health("宝宝发烧了", None, None, {"age_months": 4}).split("\n")
check("发烧护理写明月龄分层立即就医（1 月龄 ≥38.0 / 4 月龄 ≥39.0）",
      any("立即就医" in ln and "3 月龄以下" in ln and "38.0" in ln for ln in _f1)
      and any("3~6 月龄" in ln and "39.0" in ln for ln in _f4))
_fallback = ai_engine._answer_health("怎么护理比较好", None, None)
check("兜底健康文案不再用「38.5 建议就医」",
      "发烧超过38.5°C建议就医" not in _fallback, _fallback)
check("兜底健康文案改成月龄/危险信号口径",
      "3 月龄以下" in _fallback, _fallback)

# ---- 4. 分级函数自身不再夹带物理降温 ----
check("中等热建议不再写物理降温",
      "物理降温" not in health_mod.classify_fever(38.5)["advice"],
      health_mod.classify_fever(38.5)["advice"])
for _t in (37.5, 38.0, 38.5, 39.0, 41.0):
    _a = health_mod.classify_fever(_t)["advice"]
    check(f"{_t}°C 的建议不含「擦浴/冰敷」", ("擦浴" not in _a) and ("冰敷" not in _a), _a)

# ---- 5. 分度边界固定（种子文案要与它一致）----
check("37.5 低热", health_mod.classify_fever(37.5)["code"] == "low")
check("38.1 中等热", health_mod.classify_fever(38.1)["code"] == "moderate")
check("39.0 高热", health_mod.classify_fever(39.0)["code"] == "high")
check("41.0 超高热", health_mod.classify_fever(41.0)["code"] == "super_high")
check("3 月龄以下 38.0°C 属必须就医（文案说的就是这个门槛）",
      health_mod.urgent_referral(60, 38.0)[0] is True)

# ---- 6. 种子文章同一套口径 ----
SEED = os.path.join(BACKEND, "seeds", "knowledge_articles.json")
with open(SEED, encoding="utf-8") as f:
    arts = json.load(f)
fever_art = next((a for a in arts if a.get("title") == "宝宝发烧护理"), None)
check("种子文章《宝宝发烧护理》存在", fever_art is not None)
c = (fever_art or {}).get("content", "")
check("种子文章不再推荐温水擦浴", "低热时可物理降温" not in c and "（温水擦浴" not in c, c[:80])
check("种子文章写明不推荐擦浴/酒精/冰敷", "不推荐温水擦浴" in c and "酒精擦浴" in c)
check("种子文章分度与分级函数一致（37.5/38.1/39.0 三档都在）",
      "37.5" in c and "38.1" in c and "39.0" in c, c[:80])
check("种子文章不再出现「38.5 以上为高热」",
      "38.5°C以上为高热" not in c)
check("种子文章写明 3 月龄以下 38.0 立即就医",
      "3 月龄以下" in c and "38.0" in c)

# ---- 7. 接种后反应文案也走同一套口径 ----
# 同一类错误：把 38.5 当唯一就医门槛，就把 3 月龄以下 38.0 那档急诊指征漏掉了。
vac_art = next((a for a in arts if a.get("title") == "接种后常见反应处理"), None)
check("种子文章《接种后常见反应处理》存在", vac_art is not None)
vc = (vac_art or {}).get("content", "")
check("接种后反应不再把 38.5 以下一律叫「低热」",
      "低热（一般不超过38.5℃）" not in vc, vc[:100])
check("接种后反应不再用「发热超过38.5℃」当唯一就医门槛",
      "发热超过38.5℃或持续超过48小时" not in vc)
check("接种后反应写明 3 月龄以下 ≥38.0 不按疫苗反应居家观察",
      "3 月龄以下" in vc and "38.0" in vc, vc[:100])
check("接种后反应的低热界值与分级函数一致（37.5~38.0，38.1 起中等热）",
      "37.5" in vc and "38.1" in vc)
check("接种后反应写明不推荐温水/酒精擦浴",
      "不推荐温水擦浴" in vc and "酒精擦浴" in vc)
check("接种后反应的就医条件含抽搐", "抽搐" in vc)
check("接种后反应不再写「适当减少衣物」（改为少包裹，避免捂热）",
      "适当减少衣物" not in vc)
note_art = next((a for a in arts if a.get("title") == "疫苗接种注意事项"), None)
nc = (note_art or {}).get("content", "") if note_art else ""
check("《疫苗接种注意事项》补上 3 月龄以下 38.0 红线",
      "3 月龄以下" in nc and "38.0" in nc, nc[-60:])

print("\n%d/%d 通过" % (_passed, _passed + _failed))
sys.exit(0 if _failed == 0 else 1)
