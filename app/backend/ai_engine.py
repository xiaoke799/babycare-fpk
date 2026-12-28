# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
育儿宝 AI 智能分析引擎
基于规则 + 数据驱动的专家系统，无需外部 API
支持对接云端大模型获得更智能的分析能力
"""

import datetime
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64decode, b64encode
from functools import lru_cache

import growth_utils
import utils as _utils
from validators import MILK_FEEDING_TYPES
import vaccine_utils
from sleep_utils import (
    SLEEP_DAY_EXPR,
    sleep_window,
    sleep_judge_band,
    sleep_judgment_applicable,
)

logger = logging.getLogger(__name__)


# ==================== API Key 加密 ====================

def _encryption_key_path():
    """获取加密密钥文件路径。

    放在 DATA_DIR/secrets（可写数据目录），而不是包安装目录 backend/secrets——
    后者随应用目录走，升级/重装可能丢失或被覆盖。
    """
    try:
        from constants import DATA_DIR
        data_dir = DATA_DIR
    except Exception:
        data_dir = os.environ.get("BABYCARE_DATA_DIR") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "data"
        )
        data_dir = os.path.abspath(data_dir)
    secrets_dir = os.path.join(data_dir, "secrets")
    os.makedirs(secrets_dir, exist_ok=True)
    try:
        os.chmod(secrets_dir, 0o700)
    except OSError:
        pass
    return os.path.join(secrets_dir, "api-key.key")


def _get_encryption_key():
    """获取或生成 AES-256 密钥 (32 字节)。

    首次生成必须是**原子**的：多 worker 同时冷启动保存配置时，如果两个进程都
    判断“文件不存在→各自写一份”，后写的会覆盖先写的，而先写进程已经用旧密钥
    加密了 API Key ⇒ 密文再也解不开（界面还会显示已配置）。
    做法：先写完整临时文件，再用硬链接原子抢占地落到目标路径（目标已存在则
    链接失败、保留原文件）；不支持硬链接的文件系统回退为 O_EXCL 排他创建。
    """
    import time as _time
    path = _encryption_key_path()
    if not os.path.exists(path):
        key_bytes = os.urandom(32)
        tmp_path = "%s.%d.%s.tmp" % (path, os.getpid(), os.urandom(4).hex())
        try:
            # Windows 下 os.open 默认文本模式：随机密钥里若出现 \n 会被翻译成 \r\n
            # 变成 33 字节，后续一读就校验失败；显式带 O_BINARY（POSIX 上为 0）。
            _bin = getattr(os, "O_BINARY", 0)
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _bin, 0o600)
            try:
                os.write(fd, key_bytes)
            finally:
                os.close(fd)
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            try:
                os.link(tmp_path, path)      # 原子：仅当目标不存在时成功，不覆盖别进程的密钥
            except FileExistsError:
                pass
            except OSError:
                # 某些文件系统/平台不支持硬链接：退化为排他创建（不覆盖已有文件）
                try:
                    fd2 = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _bin, 0o600)
                    try:
                        os.write(fd2, key_bytes)
                    finally:
                        os.close(fd2)
                    try:
                        os.chmod(path, 0o600)
                    except OSError:
                        pass
                except FileExistsError:
                    pass
        except OSError:
            # 临时文件创建/写入失败时不留下半截文件，由下方读取逻辑报告
            pass
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    key = b""
    for _attempt in range(10):
        try:
            with open(path, "rb") as f:
                key = f.read()
        except OSError:
            key = b""
        if len(key) == 32:
            break
        # O_EXCL 回退写入瞬间可能被另一进程读到 0 字节：短暂重试
        _time.sleep(0.02)
    if len(key) != 32:
        raise ValueError("API Key 加密密钥文件无效（长度 %d，期望 32 字节）: %s" % (len(key), path))
    return key


def _obfuscate_api_key(plaintext: str) -> str:
    """无 cryptography 时的本地混淆（非强加密，仅避免明文入库/进导出）。

    格式: "bcob1:" + base64(iv + (pt XOR HMAC-SHA256 keystream) + mac)
    依赖 DATA_DIR 下的本地密钥文件，不可跨机还原。
    """
    import hashlib
    import hmac
    key = _get_encryption_key()
    iv = os.urandom(16)
    pt = plaintext.encode("utf-8")
    out = bytearray()
    counter = 0
    while len(out) < len(pt):
        block = hmac.new(key, iv + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    ct = bytes(a ^ b for a, b in zip(pt, out))
    mac = hmac.new(key, iv + ct, hashlib.sha256).digest()
    return "bcob1:" + b64encode(iv + ct + mac).decode("ascii")


def _deobfuscate_api_key(token: str) -> str:
    import hashlib
    import hmac
    key = _get_encryption_key()
    raw = b64decode(token[len("bcob1:"):].encode("ascii"))
    iv, ct, mac = raw[:16], raw[16:-32], raw[-32:]
    expect = hmac.new(key, iv + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expect):
        raise ValueError("API Key 校验失败")
    out = bytearray()
    counter = 0
    while len(out) < len(ct):
        block = hmac.new(key, iv + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(ct, out)).decode("utf-8")


def encrypt_api_key(plaintext: str) -> str:
    """
    加密 API Key。
    优先 AES-256-GCM（cryptography），否则本地混淆存储。
    **绝不再明文回退**——API Key 会进备份/导出，明文等于凭据外泄。
    格式: AESGCM → base64(iv + ciphertext)；fallback → bcob1:...
    """
    if not plaintext:
        return ""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = _get_encryption_key()
        iv = os.urandom(12)
        aesgcm = AESGCM(key)
        ciphertext = aesgcm.encrypt(iv, plaintext.encode("utf-8"), None)
        return b64encode(iv + ciphertext).decode("ascii")
    except ImportError:
        logger.warning("cryptography 不可用，API Key 使用本地混淆存储（非 AES）")
        return _obfuscate_api_key(plaintext)


def decrypt_api_key(ciphertext: str) -> str:
    """解密 API Key（AES-GCM / 本地混淆 / 兼容旧 Fernet）。"""
    if not ciphertext:
        return ""
    # 兼容旧 Fernet（以 gAAAAA 开头）
    if ciphertext.startswith("gAAAAA"):
        try:
            from cryptography.fernet import Fernet
            import hashlib
            fernet_key = b64encode(hashlib.sha256(_get_encryption_key()).digest())
            f = Fernet(fernet_key)
            return f.decrypt(ciphertext.encode("ascii")).decode("utf-8")
        except Exception as e:
            logger.error(f"解密 Fernet API Key 失败: {e}")
            return ""
    if ciphertext.startswith("bcob1:"):
        try:
            return _deobfuscate_api_key(ciphertext)
        except Exception as e:
            logger.error(f"解密混淆 API Key 失败: {e}")
            return ""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = _get_encryption_key()
        data = b64decode(ciphertext.encode("ascii"))
        iv = data[:12]
        ct = data[12:]
        aesgcm = AESGCM(key)
        return aesgcm.decrypt(iv, ct, None).decode("utf-8")
    except ImportError:
        try:
            return _deobfuscate_api_key(ciphertext)
        except Exception:
            # 极旧版本曾明文存储：能读则读，但不再写回明文
            logger.warning("API Key 疑似旧明文格式，仅本次进程内使用，请在设置页重新保存以完成加密")
            return ciphertext
    except Exception as e:
        logger.error(f"解密 API Key 失败: {e}")
        return ""


def mask_api_key(api_key: str) -> str:
    """脱敏显示 API Key，如: sk-****abcd"""
    if not api_key or len(api_key) < 8:
        return "****"
    visible = min(4, len(api_key) // 4)
    return api_key[:visible] + "*" * (len(api_key) - visible * 2) + api_key[-visible:]


# ==================== 知识库 ====================

FEEDING_GUIDELINES = {
    # 月龄: (每次奶量ml, 每日次数, 备注)
    #
    # ⚠ 两个口径必须同时看：家长真正关心的是**每日总量**（每次量 × 次数），
    # 单看"每次奶量"永远单调上升，看不出问题。原表 4 月龄 180×5=900，
    # 5 月龄 200×4=800 —— 每日总量在 4→5 月反而下降 100ml，
    # 一个 5 月龄宝宝按"每日 900ml"喂被说超量、按 800 喂又被说不足。
    # 现修正为 5 月龄 180×5=900，与 4 月龄持平；6 月龄起加辅食、奶量自然回落至 800，
    # 这是生理上合理的下降（不是表格漂移）。
    0: (60, 8, "新生儿胃容量小，需少量多餐"),
    1: (90, 7, "逐渐建立规律喂养"),
    2: (120, 6, "每次奶量稳步增长"),
    # 3 月龄写「可开始考虑添加辅食准备」是错的：《中国居民膳食指南（2022）》
    # 与 WHO 都是「满 6 月龄起添加辅食」，4 月龄前加辅食增加呛咳、
    # 过敏与能量不足风险。该月龄只讲奶量与按需喂养。
    3: (150, 5, "仍以奶为主，满 6 月龄再添加辅食"),
    4: (180, 5, "仍以奶为主，观察饥饿信号；满 6 月龄再添加辅食"),
    5: (180, 5, "仍以奶为主；满 6 月龄再添加辅食（奶量参考 800–900ml/日）"),
    6: (200, 4, "建议开始添加辅食；奶量参考 800–1000ml/日"),
    7: (200, 4, "辅食从米粉开始；奶量参考 750–900ml/日"),
    # 本表「每次量 × 次数」仅供次数/单次旧接口兼容；每日奶量参考区间与判定
    # 统一由 INFANT_MILK_BANDS / milk_band_for_age 提供（2024 评估指南关键月龄 +
    # 相邻月龄衔接），两处数值不再互相推导。
    8: (240, 3, "逐步增加辅食种类；奶量参考 700–800ml/日"),
    9: (240, 3, "可添加蛋黄、肉泥；奶量参考 700–800ml/日"),
    10: (200, 3, "增加辅食稠度；奶量参考 650–750ml/日"),
    11: (200, 3, "尝试颗粒状食物；奶量参考 650–750ml/日"),
    # 12 月龄（满 1 周岁）：改走 MILK_BANDS 的 12–17 月龄档（600–700ml/日），
    # 判定与展示统一走 milk_band_for_age；本档不再用于逐月奶量计算（每日参考见 INFANT_MILK_BANDS）。
    12: (200, 3, "过渡到家庭饮食"),
}

# 新生儿（出生 0~30 天）每日总奶量锚点：出生天数 → ml/日。
# 0 月龄不能给一个固定值：第 1 天胃容量只有 5~7ml（8 次约 60ml），第 7 天约 600，
# 第 2 周约 700，满月约 800。依据：中国营养学会《0~6 月龄婴儿母乳喂养指南（2022）》
# 按需哺乳、不限定次数；卫健委《婴幼儿营养喂养评估服务指南（试行）》对 1~3 月龄
# 按 150ml/kg·d 估算（4.5kg ≈ 675ml，落在本表满月档附近）；AAP 对新生儿给的是
# 「第 1 天每次 5~7ml、第 2 天 20~30ml 起按需递增」，与按天数递进的形状一致。
# ⚠ 第四十八轮之前这里是**两份口径**：本文件 FEEDING_GUIDELINES[0] 写 60ml×8=480，
# 而首页奶量卡（blueprints/analytics）早已按出生天数插值 60/240/420/600/700/800。
# 同一个 20 天的宝宝，首页写「今日目标 770ml」，AI 回答却写「每次 60ml、每天 8 次」＝480；
# 第 3 天按 480 判「单次奶量偏少」的假警报也来自同一个 60。现在这张表是全仓唯一真值源，
# 首页奶量卡（analytics._estimate_milk_target）、对话回答（_answer_feeding）、
# 对话分析（analyze_feeding）三处都调 newborn_daily_ml()。
# ⚠ 键是**出生第 N 天**（出生当天算第 1 天），由 day_of_life() 把
# growth_utils.calc_age_days() 的「经过天数」（当天=0）换算过来。
# 第五十二轮之前这里直接按经过天数查表：知道「第 1 天 60ml」是对的，
# 但同一套错位也发生在尿布日龄表和文案上，回答里出现过「出生第 0 天」。
NEWBORN_DAILY_ML = ((1, 60), (2, 240), (4, 420), (8, 600), (15, 700), (29, 800))


def day_of_life(age_days):
    """出生**经过**天数（`growth_utils.calc_age_days`，出生当天=0）→ 出生第 N 天（当天=1）。

    为什么必须换算：CDC 尿布日龄表、AAP「第 1 天每次 5~7ml」、家长嘴里的
    「出生第几天」，全部是从 1 数（day of life）；而 calc_age_days() 是日期差（当天=0）。
    两者差 1。第五十二轮之前混用，实测后果：
      • 出生第 2 天的宝宝按「第 1 天 ≥1 片」判湿尿布 —— 该报的风险被放过一天；
      • 出生第 4 天按「第 3 天 ≥3 片」判，而 CDC 从第 4 天起就是 ≥6 片；
      • 文案出现「出生第 0 天」「出生第 1 天档」这种不存在的说法。
    出处：CDC《How to tell if your baby is getting enough》（尿布日龄表：第 1 天≥1、
    第 2 天≥2、第 3 天≥3、第 4 天起≥6 片湿尿布）；AAP HealthyChildren
    《How Often and How Much Should Your Baby Eat?》（第 1 天 5~7ml/次起）。
    """
    try:
        d = int(age_days)
    except (TypeError, ValueError):
        return None
    if d < 0:
        return None
    return d + 1


def newborn_daily_ml(age_days):
    """出生经过天数（当天=0）→ 每日总奶量参考（ml/日，表键是出生第 N 天）。

    折线插值（任何一天都有连续值），越界钳到端点；天数缺失/非法返回 None
    （调用方据此退回「不判、只说明」）。原 analytics 用 dict.get(天数, 800)：
    除锚点那天外一律回落到 800ml，第 5 天就按满月量喂，会过度喂养。
    """
    dol = day_of_life(age_days)
    if dol is None:
        return None
    d = float(dol)              # 表键是出生第 N 天，不是经过天数
    pts = NEWBORN_DAILY_ML
    if d <= pts[0][0]:
        return float(pts[0][1])
    if d >= pts[-1][0]:
        return float(pts[-1][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= d <= x1:
            return float(y0) if x1 == x0 else y0 + (y1 - y0) * (d - x0) / (x1 - x0)
    return float(pts[-1][1])


# ==================== 新生儿摄入监测（第四十九轮）====================

# 口径与出处（本块是判定逻辑的唯一真值源，别在别处再写一套）：
#  • 喂奶次数：AAP（HealthyChildren《How Often and How Much Should Your Baby Eat?》）
#    新生儿每 24 小时 8~12 次；CDC「多数日子（most days）每天 8 次以上」；
#    中国营养学会《0~6 月龄婴儿母乳喂养指南（2022）》「按需哺乳，不限制哺乳次数和时间」。
#    ⇒ 只在下界提示，**上界永不报警**：猛长期一次接一次吃（cluster feeding）
#      一天 12 次以上属正常，限次会压掉真实需求；瓶喂过量靠「看饱足信号收手」，
#      不靠次数报警。
#  • 湿尿布：CDC 新生儿尿布日龄表 —— 第 1 天 ≥1 片、第 2 天 ≥2、第 3 天 ≥3、
#    第 4 天起 ≥6 片湿尿布/天。尿量比次数客观（亲喂记不到毫升）。
#  • 体重：AAP/CDC —— 多数宝宝出生后 10~14 天回到出生体重；0~3 月每天约增
#    26~30g，低于 26g/天属偏慢。
#  • 交叉验证：次数偏低但尿布与体重都正常 → 多半是记录不全或按需喂养的个体差异，
#    只给信息提示；次数偏低**同时**尿布或体重也异常，才升级「建议尽快就医」——
#    单一指标不该惊动家长，多指标同向才值得跑医院。
NEWBORN_FEED_MIN_PER_DAY = 8          # 24h 喂奶次数下界（参考线，不是配额）
# 键 = 出生第 N 天（当天=1），值 = 最近 24h 湿尿布片数下限。CDC 原文就是这个形状。
WET_DIAPER_FLOOR = ((1, 1), (2, 2), (3, 3), (4, 6))
BIRTH_WEIGHT_REGAIN_DAYS = 10         # 出生第 10 天起仍未回到出生体重 → 提示（CDC 10~14 天窗口取下界）
NEWBORN_MIN_GAIN_G_PER_DAY = 26.0     # 0~3 月日均增重下界（g/天）

# 百分位六档顺序（与 growth_utils.classify_percentile 的分箱一一对应），
# 用来判断「跨过两条主要百分位线」。
_PCT_BAND_ORDER = ('<P3', 'P3-P15', 'P15-P50', 'P50-P85', 'P85-P97', '>P97')


def _parse_ts(value):
    """'YYYY-MM-DD HH:MM[:SS]' / 'YYYY-MM-DDTHH:MM' → datetime；解析不了返回 None。"""
    if not value:
        return None
    s = str(value).strip().replace('T', ' ')[:19]
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
        try:
            return datetime.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def wet_diaper_floor(age_days):
    """出生经过天数（当天=0）→ 最近 24 小时湿尿布下限（片）。CDC 新生儿尿布日龄表。

    ⚠ 入参是经过天数，表键是出生第 N 天，必须经 day_of_life() 换算
    （第五十二轮修：之前直接拿经过天数查表，第 2~4 天整体少判一档）。

    ⚠ 阈值按**当前日龄**取，配合滚动 24 小时窗口，不按自然日 0 点硬切：
    第 4 天一到阈值就从 3 跳到 6，若按自然日分桶会出现「23:59 还正常、
    00:00 突然报警」的跳变。
    """
    dol = day_of_life(age_days)
    if dol is None:
        return None
    floor = WET_DIAPER_FLOOR[0][1]
    for min_day, val in WET_DIAPER_FLOOR:
        if dol >= min_day:
            floor = val
    return floor


def _window_counts(records, time_key, now=None):
    """(最近 24h 条数, 前一个 24h 条数)。

    未来的时间戳（客户端时钟偏差、补录下一天）计入最近窗口，避免整窗错位。
    前一个窗口为 0 时调用方必须视为「没记」，不能当成「吃得少」。
    """
    now = now or datetime.datetime.now()
    edge0 = now - datetime.timedelta(hours=24)
    edge1 = now - datetime.timedelta(hours=48)
    c0 = c1 = 0
    for r in records or []:
        ts = _parse_ts(r.get(time_key))
        if ts is None:
            continue
        if ts > edge0:
            c0 += 1
        elif ts > edge1:
            c1 += 1
    return c0, c1


def _pct_band_index(band):
    try:
        return _PCT_BAND_ORDER.index(band)
    except (ValueError, AttributeError):
        return None


def _band_label(db, baby, value, age_days):
    info = _band_info(value, 'weight', db, baby.get('gender'), age_days)
    return info[1] if info else None


def newborn_weight_flags(baby, growth_records, db=None):
    """体重的三条独立事实：未回出生体重 / 出生以来日均增重不足 / 百分位带下滑两条以上。

    出生体重优先取 `babies.birth_weight`（第五十轮补的档案字段），没有则退回
    **生日当天**那条生长记录；两者都没有就不下体重结论 —— 宁可不说，也不拿
    「最早一次测量」冒充出生体重（很多家庭并不在出生当天称重）。
    「未回出生体重」按 CDC 10~14 天窗口取下界（第 10 天起算），且只看出生 90 天内：
    更大的宝宝体重仍低于出生体重，已经被「增重偏慢 / 百分位下滑」覆盖，重复报
    只会让家长以为出了两件事。「出生以来日均增重」同理只适用 0~3 月龄档
    （AAP/CDC 26~30g/天）；3 月龄以上的速度交给 analyze_growth 的两点回归，
    不拿「出生以来平均」跨档比。
    """
    out = {
        'birth_weight': None, 'latest_weight': None, 'age_at_latest': None,
        'day_at_latest': None,
        'daily_g': None, 'not_regained': False, 'slow_gain': False,
        'drop_bands': False, 'band_from': None, 'band_to': None,
        'birth_source': None,
    }
    recs = [r for r in (growth_records or []) if r.get('weight')]
    if not recs:
        return out
    recs = sorted(recs, key=lambda r: (r.get('record_date') or ''))
    birthday = (baby.get('birthday') or '')[:10]
    latest = recs[-1]
    out['latest_weight'] = float(latest['weight'])
    out['age_at_latest'] = growth_utils.calc_age_days(birthday, latest.get('record_date'))
    out['day_at_latest'] = day_of_life(out['age_at_latest'])
    try:
        bw = float(baby.get('birth_weight') or 0) or None
    except (TypeError, ValueError):
        bw = None
    if bw:
        out['birth_weight'] = bw
        out['birth_source'] = 'profile'
    else:
        birth = next((r for r in recs if (r.get('record_date') or '')[:10] == birthday), None)
        if birth is not None:
            out['birth_weight'] = float(birth['weight'])
            out['birth_source'] = 'growth'
    if out['birth_weight'] is None or out['age_at_latest'] is None:
        return out
    d1 = out['age_at_latest']
    # 生理性体重下降集中在头几天：未满 10 天既不判「没回到出生体重」也不判增重；
    # 超过 90 天也不再按新生儿口径判（改用 growth 的两点速度 + 百分位带）
    # 窗口按**出生第 N 天**判（CDC 10~14 天窗口的下界 = 出生第 10 天），
    # d1（经过天数）只当增重分母 —— 第五十二轮之前两者混用，第 10 天会漏判一天。
    if BIRTH_WEIGHT_REGAIN_DAYS <= (out['day_at_latest'] or 0) <= 90:
        if out['latest_weight'] < out['birth_weight']:
            out['not_regained'] = True
        gain_g = (out['latest_weight'] - out['birth_weight']) * 1000
        out['daily_g'] = gain_g / d1
        if out['daily_g'] < NEWBORN_MIN_GAIN_G_PER_DAY:
            out['slow_gain'] = True
    # 百分位带下滑：跨度 ≥14 天才看（短跨度是家用秤读数噪声，不是趋势）
    if db is not None and len(recs) >= 2:
        d0 = growth_utils.calc_age_days(birthday, recs[0].get('record_date'))
        if d0 is not None and d1 - d0 >= 14:
            b0 = _band_label(db, baby, recs[0]['weight'], d0)
            b1 = _band_label(db, baby, latest['weight'], d1)
            i0, i1 = _pct_band_index(b0), _pct_band_index(b1)
            if i0 is not None and i1 is not None and i0 - i1 >= 2:
                out['drop_bands'] = True
                out['band_from'], out['band_to'] = b0, b1
    return out


def analyze_intake(baby, feeding_records, diaper_records=None,
                   growth_records=None, db=None, now=None):
    """辅食前（0~5 月龄）摄入监测：次数 / 湿尿布 / 体重，交叉验证后才升级。

    适用边界（第五十轮泛化，第四十九轮只贴了 0 月龄）：湿尿布「≥6 片/天」这条
    CDC 口径本来就是到**开始加辅食**为止，不只新生儿；1~5 月龄的次数档
    （7/6/5/5/5 次）同样只是参考值，单看它报警一样会误导家长。所以判定原则统一：
    单指标只提示，次数偏低 + 尿布/体重也异常才升级为「建议就医」。
    只回答「要不要提醒」，不给诊断、不给「每次必须喝多少 ml」这类硬指标。
    """
    now = now or datetime.datetime.now()
    insights = []
    age_days = growth_utils.calc_age_days(baby.get('birthday', ''))
    age_months = get_age_months(baby.get('birthday', ''))
    is_nb = age_days is None or age_days < 30
    # 次数下界：新生儿用 AAP 8~12 的下端；更大月龄用逐月档 -1 的容差，
    # 与 analyze_feeding 里 1~11 月龄那条口径同一个算法，避免两处各写一套。
    _guide = FEEDING_GUIDELINES.get(min(age_months or 0, 12), FEEDING_GUIDELINES[12])
    feed_floor = NEWBORN_FEED_MIN_PER_DAY if is_nb else max(_guide[1] - 1, 1)
    feed_ref = ('新生儿通常每天 8~12 次（中国营养学会《0~6 月龄婴儿母乳喂养指南（2022）》：'
                '按需哺乳，不限制次数和时间）' if is_nb
                else f'{age_months} 月龄建议每天 {_guide[1]} 次左右')
    feed0, feed1 = _window_counts(feeding_records, 'start_time', now)

    wet_floor = wet_diaper_floor(age_days)
    wet0 = wet1 = None
    if diaper_records and wet_floor is not None:
        wet_rows = [r for r in diaper_records
                    if (r.get('diaper_type') or '') in ('wet', 'both')]
        # 只记大便不记小便的家庭湿尿布恒为 0：先看近 7 天记过湿尿布没有，
        # 没记过就不判 —— 把「没记」判成「尿少」是最伤信任的误报。
        week_ago = now - datetime.timedelta(days=7)
        if any((_parse_ts(r.get('change_time')) or now) > week_ago for r in wet_rows):
            wet0, wet1 = _window_counts(wet_rows, 'change_time', now)

    w = newborn_weight_flags(baby, growth_records, db)
    low_feeds = feed0 < feed_floor
    low_prev = bool(feed1) and feed1 < feed_floor
    low_wet = wet0 is not None and wet0 < wet_floor
    weight_issue = bool(w['not_regained'] or w['slow_gain'] or w['drop_bands'])

    def _wet_text():
        dol = day_of_life(age_days)
        if dol is not None and dol <= 6:
            return (f'最近 24 小时湿尿布 {wet0} 片，出生第 {dol} 天参考每天≥{wet_floor} 片'
                    '（CDC 尿布日龄表：第 1 天≥1、第 2 天≥2、第 3 天≥3、第 4 天起≥6）')
        return (f'最近 24 小时湿尿布 {wet0} 片，参考每天≥{wet_floor} 片'
                '（CDC：出生 6 天后直到开始加辅食，每天 6 片以上湿尿布）')

    # ④ 交叉验证：次数偏低 + 尿布或体重也异常 → 才升级为告警
    if (low_feeds or low_prev) and (low_wet or weight_issue):
        reasons = []
        if low_wet:
            reasons.append(_wet_text())
        if w['not_regained']:
            reasons.append(f'出生第 {w["day_at_latest"]} 天体重 {w["latest_weight"]:.2f}kg，'
                           f'仍低于出生体重 {w["birth_weight"]:.2f}kg')
        if w['slow_gain']:
            reasons.append(f'出生以来日均增重约 {w["daily_g"]:.0f}g'
                           f'（新生儿常见 26~30g/天）')
        if w['drop_bands']:
            reasons.append(f'体重百分位带从 {w["band_from"]} 掉到 {w["band_to"]}')
        insights.append({
            'type': 'warning',
            'title': '摄入可能不足：建议尽快咨询儿科',
            'content': (f'最近 24 小时喂奶 {feed0} 次（{feed_ref}），'
                        '同时发现：' + '；'.join(reasons) + '。'
                        '这几项同时出现时，单靠加喂观察不够，请尽快联系儿科医生或哺乳顾问评估。'),
        })

    # ① 次数：只在下界提示，上界永不报警
    if not feeding_records:
        pass
    elif feed0 == 0 and feed1 == 0:
        insights.append({
            'type': 'info',
            'title': '近 48 小时没有喂奶记录',
            'content': ('近 48 小时没有哺乳/瓶喂记录，无法判断次数。按需喂养阶段记不清很常见，'
                        '补记几次就能看出规律。'),
        })
    elif low_feeds:
        if low_prev:
            insights.append({
                'type': 'info',
                'title': '近期多数日子喂奶次数偏少',
                'content': (f'最近 24 小时喂奶 {feed0} 次、前一个 24 小时 {feed1} 次，'
                            f'低于{feed_ref}。若宝宝精神好、尿量足、体重在长，'
                            '可以先观察；尿量或体重也偏少时请尽快就医。'),
            })
        else:
            insights.append({
                'type': 'info',
                'title': '今日喂奶次数偏少',
                'content': (f'最近 24 小时喂奶 {feed0} 次，{feed_ref}。'
                            '若宝宝精神好、每天 6 片以上湿尿布、体重在长，不必刻意加喂。'),
            })
    elif is_nb and feed0 > 12:
        insights.append({
            'type': 'info',
            'title': '喂奶次数较多（按需喂养属正常）',
            'content': (f'最近 24 小时喂奶 {feed0} 次。新生儿按需哺乳，猛长期一次接一次吃'
                        '（cluster feeding）一天 12 次以上也常见，不需要限次；'
                        '看每次是否有效吸吮、尿量和体重是否在长就够了。'),
        })
    else:
        insights.append({
            'type': 'success',
            'title': '喂奶次数正常',
            'content': (f'最近 24 小时喂奶 {feed0} 次，达到{feed_ref}。'
                        '按需喂养即可，不必卡次数。'),
        })

    # ② 湿尿布：只在偏少时出条（尿量比次数客观，是更硬的指标）
    if low_wet:
        insights.append({
            'type': 'warning',
            'title': '湿尿布偏少',
            'content': (_wet_text() + '。尿量是判断吃到没吃到最客观的指标；'
                        '如果这 24 小时有漏记，请以实际尿量为准。确实偏少时先排查是否吃饱、'
                        '精神是否差、口唇是否干。'),
        })

    # ③ 体重：两条独立检查 + 跨档下滑
    if w['not_regained']:
        insights.append({
            'type': 'warning',
            'title': '体重尚未回到出生体重',
            'content': (f'出生第 {w["day_at_latest"]} 天体重 {w["latest_weight"]:.2f}kg，'
                        f'仍低于出生体重 {w["birth_weight"]:.2f}kg。多数宝宝在出生后 '
                        '10~14 天回到出生体重（AAP/CDC），至今未回到建议儿科评估喂养。'),
        })
    if w['slow_gain']:
        insights.append({
            'type': 'warning',
            'title': '出生以来增重偏慢',
            'content': (f'出生第 {w["day_at_latest"]} 天，日均增重约 {w["daily_g"]:.0f}g，'
                        '低于新生儿常见的 26~30g/天。先确认称重条件一致（同一台秤、'
                        '空腹裸称），仍偏慢请咨询儿科。'),
        })
    if w['drop_bands']:
        insights.append({
            'type': 'warning',
            'title': '体重百分位带下滑两条以上',
            'content': (f'体重百分位带从 {w["band_from"]} 掉到 {w["band_to"]}'
                        f'（出生第 {w["day_at_latest"]} 天）。跨两条主要百分位线需要儿科'
                        '评估喂养与生长趋势，不要只加奶粉观察。'),
        })
    return insights


# 12–24 月龄奶量：国家卫健委《婴幼儿营养喂养评估服务指南（试行）》
# （国卫办妇幼函〔2024〕452号，2025-02-08 公开）：
#   12 月龄每日奶量 600–700ml；18 月龄、24 月龄每日奶量 400–600ml。
# 首页奶量卡、AI 回答、关联统计统一走这里的 milk_band，避免同屏出现两个数值。
# target 字段保留为区间中值，兼容旧接口与旧测试。
TODDLER_MILK_ML = 650
TODDLER_MILK_LOW_ML = 600
TODDLER_MILK_HIGH_ML = 700

# 25 月龄以上不再是 12–24 月龄口径，奶量也不是同一个数。
# 依据：《中国学龄前儿童平衡膳食宝塔》（据《中国居民膳食指南（2022）》，2~3 岁 / 4~5 岁
# 两列的奶类都是 350~500ml/天）；6 岁起换《中国学龄儿童平衡膳食宝塔（2022）》6~10 岁
# 「每天应至少摄入相当于鲜奶 300g 的奶及奶制品」。
# ⚠ 第三十九轮之前，判定与文案对 12 月龄以上**一律**用 500ml 和「13–24 月龄」这个标签：
# 4 岁孩子喝 300ml 被指「13–24 月龄建议每天约 500ml」，6 岁孩子喝 400ml 被指「每日奶量偏少」
# —— 后者是纯误报，学龄期口径是「至少 300g」，400ml 完全达标。
PRESCHOOL_MILK_ML = 500          # 2~5 岁 350~500 的上限（首页进度条目标沿用这个数）
PRESCHOOL_MILK_FLOOR_ML = 350    # 2~5 岁 350~500 的下限
SCHOOL_AGE_MILK_ML = 300         # 6~10 岁「至少」300g

# (最小月龄, 最大月龄 None=无上限, 目标ml, 判定下限, 判定上限 None=不判偏多, 档位名, 参考文案, 出处)
MILK_BANDS = (
    (12, 17, TODDLER_MILK_ML, TODDLER_MILK_LOW_ML, TODDLER_MILK_HIGH_ML,
     '12–17 月龄', '600–700ml',
     '国家卫健委《婴幼儿营养喂养评估服务指南（试行）》：12 月龄每日奶量 600–700ml'),
    (18, 24, 500, 400, 600,
     '18–24 月龄', '400–600ml',
     '国家卫健委《婴幼儿营养喂养评估服务指南（试行）》：18、24 月龄每日奶量 400–600ml'),
    # 上限必须与 ref_text「350~500ml」一致：此前这里写成 800，导致首页按 500 判
    # 「高于参考」、AI 与成长关联却按 800 判正常（同一 4 岁 600ml 出现两套结论）。
    (25, 71, PRESCHOOL_MILK_ML, PRESCHOOL_MILK_FLOOR_ML, PRESCHOOL_MILK_ML, '2~5 岁（学龄前）', '350~500ml',
     '《中国学龄前儿童平衡膳食宝塔》：奶 350~500ml/天'),
    (72, None, SCHOOL_AGE_MILK_ML, SCHOOL_AGE_MILK_ML, None, '6 岁以上（学龄期）', '至少 300ml',
     '《中国学龄儿童平衡膳食宝塔（2022）》6~10 岁：奶及奶制品至少 300g/天'),
)

# 1–11 月龄每日奶量参考区间（国家卫健委《婴幼儿营养喂养评估服务指南（试行）》
# 国卫办妇幼函〔2024〕452 号关键月龄 + 相邻月龄平滑衔接）。
#   · 满月 600–700ml、3 月龄 800–900、6 月龄 800–1000、8 月龄 700–800、
#     12 月龄 600–700（满 12 月龄起归 MILK_BANDS）；
#   · 2 月龄按满月/3 月龄衔接、7 月龄按 6/8 月龄衔接、10–11 月龄按 8/12 月龄衔接；
#   · 4–5 月龄按 3 月龄关键值衔接（未再给新固定值）；9 月龄按 8 月龄衔接。
# 这张表是首页奶量卡、AI 喂养分析、对话回答、成长页关联统计的**唯一真值源**：
# target 只作区间中值与旧接口兼容；低/高判定看 low/high；label/source 只用于文案。
# ⚠ 旧实现有两套口径：首页用 _infant_milk_range，AI/成长页用「每次量×次数」
#   （6m=800、7m=800、8m=720、9m=720、10–11m=600），10–11 月龄目标甚至低于
#   首页参考下限 650；现已全部收敛到本表。各档月龄区间互不重叠、连续覆盖 1–11。
# (最小月龄, 最大月龄, target, 下限, 上限, 标签, 参考文案, 出处)
INFANT_MILK_BANDS = (
    (1, 1, 650, 600, 700, '满月', '600–700ml', '国家卫健委喂养评估指南'),
    (2, 2, 750, 700, 800, '2 月龄', '700–800ml', '按满月/3 月龄指南衔接'),
    (3, 5, 850, 800, 900, '3–5 月龄', '800–900ml', '按 3 月龄指南值衔接'),
    (6, 6, 900, 800, 1000, '6 月龄', '800–1000ml', '国家卫健委喂养评估指南'),
    (7, 7, 825, 750, 900, '7 月龄', '750–900ml', '按 6/8 月龄指南衔接'),
    (8, 8, 750, 700, 800, '8 月龄', '700–800ml', '国家卫健委喂养评估指南'),
    (9, 9, 750, 700, 800, '9 月龄', '700–800ml', '按 8 月龄指南衔接'),
    (10, 11, 700, 650, 750, '10–11 月龄', '650–750ml', '按 8/12 月龄指南衔接'),
)


def milk_ref_phrase(band):
    """把奶量档的参考文案拼成中文短语：数值区间用「每天奶量参考 X」，学龄期用「每天奶量至少 X」。"""
    ref = (band or {}).get('ref_text') or ''
    return f"每天奶量{ref}" if ref.startswith('至少') else f"每天奶量参考 {ref}"


def infant_milk_band(age_months):
    """1–11 月龄返回奶量参考档（字段同 milk_band）；0 月龄/未知/≥12 返回 None。"""
    if age_months is None:
        return None
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return None
    for lo, hi, target, low, high, label, ref_text, source in INFANT_MILK_BANDS:
        if lo <= age <= hi:
            return {'target': target, 'low': low, 'high': high,
                    'label': label, 'ref_text': ref_text, 'source': source}
    return None


def milk_band(age_months):
    """按年龄取奶量档（≥12 月龄），返回 {'target','low','high','label','ref_text','source'}。

    未满 12 月龄返回 None（改走 infant_milk_band / milk_band_for_age）。
    12–17 月龄 600–700ml；18–24 月龄 400–600ml（国家卫健委 2024 评估指南）。
    2–5 岁 350~500ml；6 岁起「至少 300g」下限口径、无上限（high=None，不判偏多）。
    """
    if age_months is None:
        return None
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return None
    for lo, hi, target, low, high, label, ref_text, source in MILK_BANDS:
        if age >= lo and (hi is None or age <= hi):
            return {'target': target, 'low': low, 'high': high,
                    'label': label, 'ref_text': ref_text, 'source': source}
    return None


def milk_band_for_age(age_months):
    """全年龄段奶量参考唯一入口：1–11 月龄走 INFANT_MILK_BANDS，≥12 月龄走 MILK_BANDS。

    0 月龄 / 月龄未知返回 None（0 月龄按出生天数另算，不硬套月龄固定档）。
    首页、AI 分析、对话、成长关联统计必须统一调用本函数，不得各自再写推导。
    """
    return milk_band(age_months) or infant_milk_band(age_months)


def custom_milk_target_ml(baby):
    """宝宝级自定义每日奶量目标（医生/营养师方案），有效范围 30–3000ml；无效返回 None。

    设置后首页显示自定义目标，AI 分析与成长关联也不得再拿标准月龄区间判高低——
    否则早产追重/医嘱加奶的宝宝会被 AI 报「奶量低于参考」，与首页和医生方案矛盾。
    """
    if not baby:
        return None
    value = baby.get('custom_milk_target')
    if value in (None, '', 0, '0'):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if 30 <= value <= 3000 else None


SLEEP_GUIDELINES = {
    # 月龄: (总睡眠时长小时, 白天小睡次数, 夜间连续睡眠)
    0: (16, 4, "3-4小时"),
    1: (15, 4, "3-4小时"),
    2: (15, 3, "4-5小时"),
    3: (14, 3, "5-6小时"),
    4: (14, 3, "6-7小时"),
    5: (13, 2, "7-8小时"),
    6: (13, 2, "8-9小时"),
    7: (13, 2, "9-10小时"),
    8: (13, 2, "10-11小时"),
    9: (12, 2, "10-11小时"),
    10: (12, 2, "10-11小时"),
    11: (12, 2, "10-11小时"),
    12: (12, 1, "10-12小时"),
}

MILESTONES = {
    # 键 = CDC/AAP 2022《Learn the Signs. Act Early.》的检查点月龄，一个不多：
    #   2 / 4 / 6 / 9 / 12 / 15 / 18 / 24 / 30 / 36 / 48 / 60（48 = 4 岁、60 = 5 岁）。
    # 第三十七轮补上 48/60 两档：CDC 的检查点序列本来就是 2 月龄到 5 岁 12 档，
    # 原注释以「应用主体是 0–42 月龄」为由砍掉尾段（42 是发育问卷的覆盖上限，不是清单上限），
    # 结果 3 岁以上家长点开里程碑拿到的是空，等于把已发布的权威清单少给了一半。
    # 原表混进了 1/3/5/7/8/10/11 七个**不属于任何检查点**的月龄，而且把这些月龄的能力写早了：
    #   6 月龄写「能独坐」——CDC 的「sits without support」在 9 月龄；
    #   9 月龄写「能扶着站起来」「会用拇指和食指捏」——CDC 的「pulls up to stand」「picks things up
    #   between thumb and pointer finger」都在 12 月龄；
    #   8 月龄写「能扶站」——同样是 12 月龄。
    # 拿「比孩子实际月龄更晚的能力」当本月该会，会让大量完全正常的宝宝被判「发育落后」，
    # 而这套表原本是用来发现真问题的：误报多了，真该转诊的反而被淹没。
    #
    # 取用一律「取不超过当前月龄的最近一个检查点」，文案写明是几月龄那一档：
    # 7 月龄的宝宝看到的是「最近的一个检查点是 6 月龄」，不再冒充「本月」。
    # 2 月龄以下没有检查点，返回 (None, [])：宁可不说，也不编一条。
    #
    # 条目取自 CDC 2022 原文清单（社交情绪 / 语言沟通 / 认知 / 运动四类各挑一条有代表性的），
    # 不掺 CDC 里没有的说法（出牙、爬行、拍手这些都不在 CDC 里程碑清单里）。
    2: ["趴着时能把头抬起来", "会看着你的脸", "被抱起或听到你说话会安静下来"],
    4: ["会主动对着你笑来引起注意", "趴着时能用胳膊肘撑起上半身", "扶他坐着时头能稳稳立住"],
    6: ["会大声笑出声", "会伸手去抓玩具", "趴着能翻回仰卧"],
    9: ["能自己坐稳，不用扶", "会把玩具从一只手换到另一只手", "听到叫名字会转头找你"],
    12: ["能扶着东西站起来", "会叫「爸爸」「妈妈」", "会把东西放进容器里"],
    15: ["能自己走上几步", "会说爸妈以外 1-2 个词", "会叠两块积木"],
    18: ["能自己走稳，不用扶", "会说 3 个以上的词", "会指东西给你看"],
    24: ["会说两个词的短句（如「还要奶」）", "会跑、会踢球", "会指认两个以上身体部位"],
    30: ["会说约 50 个词", "能双脚同时离地跳", "会自己脱掉一些衣服"],
    36: ["能和你一问一答说上两三个来回", "会画圆圈", "会用叉子吃饭"],
    # 4 岁（48 月龄）与 5 岁（60 月龄），第三十七轮逐条取自 CDC 原文清单，四类各挑一条可观察的：
    #   4 岁：社交「pretends to be something else during play」/ 语言「sentences with four or more words」 / 运动「catches a large ball most of the time」
    #   5 岁：社交「follows rules or takes turns when playing games」/ 语言「tells a story … with at least two events」 / 运动「hops on one foot」
    # 出处：https://www.cdc.gov/act-early/milestones/4-years.html 、https://www.cdc.gov/act-early/milestones/5-years.html
    48: ["会假装扮演别的角色，比如老师、超人、小狗", "会说四个词以上的句子", "大部分时候能接住大球"],
    60: ["和小朋友玩游戏时能遵守规则、轮流", "能讲出至少两件事的故事", "能单脚跳"],
}

# 取里程碑用的桶：CDC 检查点月龄，升序
MILESTONE_MONTHS = sorted(MILESTONES)

# CDC 清单到 5 岁为止：最后一个是 60 月龄那一档，它管到 71 月龄（下一次评估是入学体检）；
# ≥72 月龄没有检查点，宁可返回空，也不拿 5 岁的能力冒充 6 岁的「该会了」。
MILESTONE_MAX_MONTHS = 60
MILESTONE_APPLY_UNTIL = 71


def milestone_for(age_months):
    """月龄 → (桶月龄, 条目)。取不超过当前月龄的最近一个 CDC 检查点。

    CDC 检查点序列到 60 月龄（5 岁）为止，所以：
      60–71 月龄沿用 60 月龄档（5 岁那一档，下一次评估是入学体检）；
      ≥72 月龄返回 (None, [])：宁可不说，也不拿 5 岁的清单冒充 6 岁的「本月该会」；
      <2 月龄同样返回 (None, [])，不硬凑一条。

    第三十七轮之前这里根本没有上限判断——旧 docstring 写着「>36 月龄返回空」，
    实际却会把 36 月龄档发给任意大月龄（8 岁的孩子也会收到「会用叉子吃饭」）。
    注释与实现不一致本身就是错，补 48/60 两档的同时把上限真正落地。
    """
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return None, []
    if age > MILESTONE_APPLY_UNTIL:
        return None, []
    bucket = None
    for m in MILESTONE_MONTHS:
        if m <= age:
            bucket = m
    if bucket is None:
        return None, []
    return bucket, MILESTONES[bucket]

# 《中国 7~24 月龄婴幼儿平衡膳食宝塔》（中国营养学会 2022，依据《中国居民膳食指南（2022）》）
# 两列分量，与 WS/T 678—2020《婴幼儿辅食添加营养指南》一致：
#   7-12 月龄  谷类 20~75g、蔬菜 25~100g、水果 25~100g、蛋类 15~50g（至少 1 个蛋黄）、
#              畜禽肉鱼 25~75g、奶 500~700ml、油 0~10g、盐不建议额外添加；
#   13-24 月龄 谷类 50~100g、蔬菜 50~150g、水果 50~150g、蛋类 25~50g、
#              畜禽肉鱼 50~75g、奶 400~600ml、油 5~15g、盐 0~1.5g。
# 分量只在这里写一遍，下面各月龄文案引用它 —— 第四十六轮之前 11 月龄文案手写
# 「蛋类 25~50g、肉禽鱼 50~75g」，那是**13-24 月龄**那一列，把 1 岁以后的量发给了
# 还没满 1 岁的孩子（同族病：某个年龄段套了另一段的口径）。
# ⚠ milk 字段仅记录宝塔原文（7–12m 500~700ml），目前不直接下发；6–11 月龄页面与
# AI 的每日奶量参考统一走 INFANT_MILK_BANDS（2024 评估指南关键月龄），避免同屏
# 出现两个不同数值。若后续要展示本字段，须同时标注《7~24 月龄膳食宝塔》出处。
SOLID_FOOD_TARGETS = {
    "7-12m": {"grain": "20~75g", "veg": "25~100g", "fruit": "25~100g",
              "egg": "15~50g", "meat": "25~75g", "milk": "500~700ml",
              "oil": "0~10g", "salt": "不建议额外添加"},
    "13-24m": {"grain": "50~100g", "veg": "50~150g", "fruit": "50~150g",
               "egg": "25~50g", "meat": "50~75g", "milk": "400~600ml",
               "oil": "5~15g", "salt": "0~1.5g"},
}
_SF_712 = SOLID_FOOD_TARGETS["7-12m"]
_SF_1324 = SOLID_FOOD_TARGETS["13-24m"]

SOLID_FOOD_GUIDE = {
    # 依据：《中国居民膳食指南（2022）·7-24 月龄婴幼儿喂养指南》六准则 +
    # 国家卫健委《托育机构婴幼儿喂养与营养指南（试行）》（2022-01）。
    # 关键三条：① 满 6 月龄第一口是**富铁**泥糊状食物，不是米汤；
    #          ② 不盲目回避易过敏食物，1 岁内适时引入（蛋黄不必拖到 8 月龄）；
    #          ③ 1 岁内不加盐、糖、蜂蜜，辅食单独制作。
    # 分量按膳食宝塔：7-12 月龄 蛋类 15-50g（至少 1 个蛋黄）、畜禽肉鱼 25-75g、
    # 蔬果各 25-100g、谷物 20-75g；13-24 月龄 奶 500ml、蛋 25-50g、肉禽鱼 50-75g。
    6: {"foods": ["强化铁婴儿米粉", "肉泥", "肝泥"],
        "tips": "第一口辅食选富铁的泥糊状食物；每次只加一种，适应 2~3 天再加下一种；"
                "1 岁内不加盐、糖、蜂蜜"},
    7: {"foods": ["稠粥 / 烂面", "蔬菜泥", "水果泥", "蛋黄"],
        "tips": "蛋黄从 1/4~1/2 个起步、逐步加到每天 1 个；鸡蛋、鱼等易过敏食物不必回避，"
                "少量尝试后观察 2~3 天"},
    8: {"foods": ["蛋黄或全蛋", "鱼泥", "豆腐", "碎菜"],
        "tips": f"蛋类每天 {_SF_712['egg']}（至少 1 个蛋黄），畜禽肉鱼 {_SF_712['meat']}，"
                f"谷类 {_SF_712['grain']}，蔬菜、水果各 {_SF_712['veg']}；"
                f"质地从泥糊过渡到带小颗粒"},
    9: {"foods": ["颗粒状软食", "手指食物", "碎菜碎肉"],
        "tips": f"每天 1 个蛋黄或全蛋 + 肉禽鱼 50g 左右（宝塔 {_SF_712['meat']}），"
                f"油 {_SF_712['oil']}；练抓握时坐稳、全程有人看护"},
    10: {"foods": ["软饭", "碎肉", "小块蔬菜"],
        "tips": f"稠度向软饭过渡，每天 2 餐辅食；奶量参考 {infant_milk_band(10)['ref_text']}/天"
                "（按 8/12 月龄指南衔接）"},
    11: {"foods": ["软饭 / 面", "鸡蛋", "鱼禽肉", "碎菜水果"],
        "tips": f"蛋类 {_SF_712['egg']}、畜禽肉鱼 {_SF_712['meat']}、油 {_SF_712['oil']}；"
                f"开始练用勺，弄脏是正常的"},
    12: {"foods": ["淡口味家庭膳食", "全脂鲜奶 / 无糖酸奶（少量）"],
        "tips": "满 1 岁后每天：奶量参考 12~17 月龄 600~700ml、18~24 月龄 400~600ml"
                "（母乳或配方奶可以继续）、"
                f"谷类 {_SF_1324['grain']}、蔬菜、水果各 {_SF_1324['veg']}、"
                f"蛋类 {_SF_1324['egg']}、畜禽肉鱼 {_SF_1324['meat']}；"
                f"油 {_SF_1324['oil']}、盐 {_SF_1324['salt']}；"
                "1 岁后逐步尝试淡口味家庭膳食，仍少盐少糖"},
    # 25 月龄以上（学龄前）两档，第三十八轮补：原表只到 12 档、取表用 min(age, 12)，
    # 于是 3 岁、5 岁的孩子拿到的都是「13~24 月龄每天奶量约 500ml」那一条 ——
    # 与第三十六轮睡眠卡借 12 月龄档是同一种病：把上一段的数字发给下一段的孩子。
    # 分量逐项取自《中国营养学会·学龄前儿童平衡膳食宝塔》（据《中国居民膳食指南（2022）》），
    # 该宝塔按「2~3 岁 / 4~5 岁」两列给出，故这里也分两档，不再一个数糊到 6 岁。
    24: {"foods": ["米饭 / 面条", "鸡蛋", "肉禽鱼", "蔬菜水果", "奶及奶制品"],
        "tips": "2~3 岁每天：谷类 75~125g、蔬菜 100~200g、水果 100~200g、畜禽肉鱼 50~75g、"
                "蛋类 50g、奶 350~500ml；油 10~20g、盐少于 2g；三餐两点，鼓励自己吃"},
    36: {"foods": ["谷类主食", "蛋", "肉禽鱼", "深色蔬菜", "奶 / 无糖酸奶", "坚果（碾碎）"],
        "tips": "4~5 岁每天：谷类 100~150g、蔬菜 150~300g、水果 150~250g、畜禽肉鱼 50~75g、"
                "蛋类 50g、奶 350~500ml；油 20~25g、盐少于 3g；坚果要碾碎，整粒有呛咳风险"},
}


def solid_food_bucket(age_months):
    """月龄 → SOLID_FOOD_GUIDE 的键。

    6~12 月龄逐月；13~23 用 12 档；24~47 用 24 档（2~3 岁）；48~71 用 36 档（4~5 岁）。
    <6 月龄或 ≥72 月龄（已满 6 岁，不再属于学龄前）返回 None：宁可不说，也不拿
    「2~3 岁」的宝塔数值冒充学龄儿童的摄入量。

    ⚠ 2~3 岁 / 4~5 岁是**周岁**列：《中国营养学会·学龄前儿童平衡膳食宝塔》的
    「2~3 岁」覆盖满 2 周岁到不满 4 周岁（24~47 月龄），「4~5 岁」才是 48~71 月龄。
    第四十二轮之前这里写 `age <= 36 → 24`，37~47 月龄（3 岁）的孩子拿到的是
    4~5 岁那列：谷类 100~150g（该是 75~125g）、蔬菜 150~300g（该是 100~200g）、
    油 20~25g、盐少于 3g（该是 10~20g、少于 2g），一天多算 25g 谷类、3g 油。
    """
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return None
    if age < 6 or age > 71:
        return None
    if age <= 12:
        return age
    if age <= 23:
        return 12
    if age <= 47:          # 2~3 岁（满 2 周岁 ~ 不满 4 周岁）
        return 24
    return 36              # 4~5 岁（48~71 月龄）


# 辅食/膳食的「档位标题 + 收尾提醒」唯一真值源（第五十三轮）。
# 旧实现把 `'辅食添加建议' if bucket <= 12 else '学龄前膳食建议'` 在洞察卡
# （get_solid_food_advice）与问答（_answer_solid_food）各写了一遍，两处都在 12 档
# 输出「辅食添加建议」并叮嘱「逐一添加新食物、观察 3 天无过敏」——可 12 档收的是
# 满 12 月龄起、覆盖 12~24 月龄的膳食阶段，文案自己写的就是「12~24 月龄」：把 6~8 月龄的加法发给了
# 1 岁多、已经吃三餐的孩子（同族病：某个年龄段套了另一段的口径）。
# 依据：《中国居民膳食指南（2022）·7-24 月龄婴幼儿喂养指南》（中国营养学会）
#   —— 6~12 月龄是「辅食添加」阶段（一次只引入一种新食物，适应 2~3 天再加下一种）；
#   13~24 月龄已进入「一日三餐 + 2 次加餐」的膳食阶段，不再是辅食添加。
# 2~3 岁 / 4~5 岁两档按《中国营养学会·学龄前儿童平衡膳食宝塔》的周岁列命名
# （宝塔按「2~3 岁 / 4~5 岁」两列给量，见 solid_food_bucket 的列说明）。
SOLID_FOOD_TAIL_ADD = ('[!] 注意每次只加一种新食物，适应 2~3 天再加下一种；'
                       '1 岁内不加盐、糖、蜂蜜。')
SOLID_FOOD_TAIL_MEAL = ('[!] 每天 3 餐 + 1~2 次加餐，正餐与加餐间隔 1.5 小时以上；'
                        '少盐少糖少油炸。')
SOLID_FOOD_TAIL_12 = ('[!] 12~24 月龄是「一日三餐 + 2 次加餐」：三餐与家人同桌、'
                      '鼓励自己动手吃，加餐给奶 / 水果 / 无糖酸奶；仍少盐少糖，'
                      '1 岁后可少量尝试淡口味家庭膳食。')


def solid_food_stage(bucket):
    """辅食/膳食档位 → {'title': 卡片标题, 'tail': 问答收尾提醒}。

    bucket 由 solid_food_bucket 给出（6~12 逐月、13~23→12、24~47→24、48~71→36）。
    标题必须与档位覆盖的月龄一致，不再用「<=12 一律叫辅食添加」这种跨段标签：
      6~11  → 辅食添加建议
      12    → 1 岁后膳食建议（12~24 月龄）
      24    → 学龄前膳食建议（2~3 岁）
      36    → 学龄前膳食建议（4~5 岁）
    越界 / 非数字（含 <6、≥72 的 None）返回 None，与 solid_food_bucket 同口径。
    """
    try:
        b = int(bucket)
    except (TypeError, ValueError):
        return None
    if b < 6 or b > 36:
        return None
    if b <= 11:
        return {'title': '辅食添加建议', 'tail': SOLID_FOOD_TAIL_ADD}
    if b == 12:
        return {'title': '1 岁后膳食建议（12~24 月龄）', 'tail': SOLID_FOOD_TAIL_12}
    if b == 24:
        return {'title': '学龄前膳食建议（2~3 岁）', 'tail': SOLID_FOOD_TAIL_MEAL}
    return {'title': '学龄前膳食建议（4~5 岁）', 'tail': SOLID_FOOD_TAIL_MEAL}


# 喂养收尾建议按年龄段分层（第五十三轮）。
# 旧实现不分月龄，一律给「按需喂养、观察吃饱信号、喂后拍嗝防吐奶」——
# 对 3 岁、8 岁的孩子说「喂奶后拍嗝防吐奶」是错的口径：这个年龄早已不是奶为主，
# 也能自行打嗝，AAP HealthyChildren.org《Burping Your Baby》明确随宝宝长大、
# 能自己打嗝后就不再需要常规拍嗝；1 岁后的喂养重点是三餐规律（《中国居民膳食指南
# （2022）》13~24 月龄：一日三餐 + 2 次加餐），学龄期是家庭餐 + 每天身体活动
# （《中国学龄儿童平衡膳食宝塔（2022）》：少盐少糖少油炸、每天 60 分钟以上活动）。
FEEDING_TAIL_BANDS = (
    (0, 11, '通用建议：按需喂养、观察吃饱信号、喂后拍嗝防吐奶'),
    (12, 71, '通用建议：一日三餐 + 1~2 次加餐、鼓励自己吃，不追喂不强迫，'
             '饿了会吃、饱了会停'),
    (72, None, '通用建议：和家人一起吃家庭餐，少盐少糖少油炸，每天户外活动 1 小时以上'),
)


def feeding_tail(age_months):
    """月龄 → 喂养收尾建议。月龄未知按低龄（婴儿）口径，不给大孩子的话术。"""
    if age_months is None:
        return FEEDING_TAIL_BANDS[0][2]
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return FEEDING_TAIL_BANDS[0][2]
    for lo, hi, text in FEEDING_TAIL_BANDS:
        if age >= lo and (hi is None or age <= hi):
            return text
    return FEEDING_TAIL_BANDS[0][2]


# ==================== 分析引擎 ====================

def get_age_months(birthday_str):
    """根据生日计算**已满**月龄（整数，日历月口径）。

    ⚠ 不能用 days // 30，也不能用 int(days / 30.4375)：
    - 前者把 365 天算成 12 月龄（365//30），但 12 月龄实际是 365/366 天，
      而且每月天数不等，误差按月累积；
    - 后者在"刚好满月"当天会少算一个月：150 天 ≈ 4.93 个月 → int 得 4，
      但家长说的"5 个月"是指满 5 个日历月。

    正确做法：数"从生日起经过了多少个整月"—— 先按月历估，再用日历月加算校验。
    这样「6 月龄该加辅食」「6 月龄第 3 针乙肝」都落在满月那天，而不是提前几天。
    """
    b = growth_utils.parse_date(birthday_str)
    if b is None:
        return 0
    today = datetime.date.today()
    if today < b:
        return 0
    months = growth_utils.age_months_floor(b, today)
    return 0 if months is None else max(months, 0)


def analyze_growth(baby, growth_records, db=None):
    """分析生长发育情况（WHO 百分位口径，需 db 才能查到参考表）。

    ⚠ 此前体重用硬编码 ref_weights 的「P50 ± 10%」、身高用「P50 ± 3cm」判异常，
    三个问题叠在一起：
    1. 表里只有男童、只有 0-12 月龄：女童和 1 岁以上会被套 12 月龄的男童值；
    2. ±10% 用在身高上约等于 ±7cm，远超 ±2SD，正常范围内的差异全被放行；
       用在体重上，一个 P5 的孩子（约低于中位 20%）刚好卡在边界，实际偏低却不报；
    3. 判据是"偏离中位数百分比"，而临床判读用百分位/z 值（P3 以下才需评估）。
    现在统一走 _band_info → WHO 逐日参考 + z 空间分档，性别与早产矫正一并生效。
    """
    insights = []
    age_months = get_age_months(baby.get('birthday', ''))

    if not growth_records:
        insights.append({
            'type': 'info',
            'title': '暂无生长数据',
            'content': '建议定期记录宝宝的身高、体重、头围数据，以便追踪生长发育趋势。'
        })
        return insights

    latest = growth_records[-1]
    eval_days, corrected = _growth_eval_days(
        baby.get('birthday'), baby.get('due_date'), latest.get('record_date')
    )
    age_note = '（按矫正月龄）' if corrected else ''
    gender = baby.get('gender')

    def _who(value, metric):
        if db is None or value is None:
            return None
        return _band_info(float(value), metric, db, gender, eval_days)

    def _describe(value, metric, unit, low_title, high_title, high_type='info'):
        """按 WHO 分档生成一条洞察；无参考时返回 None（宁可不判，也不瞎判）。"""
        info = _who(value, metric)
        if not info:
            return None
        ref, band, verdict = info
        p50 = ref.get('p50')
        base = f"当前{'体重' if metric == 'weight' else '身高'} {value}{unit}{age_note}"
        if p50 is not None:
            base += f"，WHO 同龄中位 {p50}{unit}"
        if band in ('<P3', 'P3-P15'):
            return {
                'type': 'warning',
                'title': low_title,
                'content': base + f"，处于 {band}（{verdict}）。建议咨询儿科医生，评估喂养与生长趋势。",
            }
        if band in ('P85-P97', '>P97'):
            return {
                'type': high_type,
                'title': high_title,
                'content': base + f"，处于 {band}（{verdict}）。注意均衡喂养，避免过度。",
            }
        return {
            'type': 'success',
            'title': f"{'体重' if metric == 'weight' else '身高'}正常",
            'content': base + f"，处于 {band}（{verdict}）。继续保持良好的喂养习惯！",
        }

    if latest.get('weight'):
        item = _describe(latest['weight'], 'weight', 'kg', '体重偏低', '体重偏高', 'warning')
        if item:
            insights.append(item)

    if latest.get('height'):
        item = _describe(latest['height'], 'height', 'cm', '身高偏矮', '身高偏高')
        if item:
            insights.append(item)

    # 生长速度：多时点回归，且要求跨度足够，否则不下结论
    if len(growth_records) >= 2:
        pts = [(r.get('record_date'), r.get('weight')) for r in growth_records]
        vel = growth_utils.velocity_from_points(pts)
        if vel and vel['reliable']:
            delta_kg = vel['daily'] * vel['span_days']
            delta_g = delta_kg * 1000
            # 家用秤分度值约 50g，两点差小于 100g 不足以支撑"下降"结论
            if delta_g <= -100:
                insights.append({
                    'type': 'warning',
                    'title': '体重下降',
                    'content': (
                        f"近 {vel['span_days']} 天体重累计下降 {abs(delta_kg):.2f}kg"
                        f"（约 {abs(vel['daily']) * 1000:.0f}g/天，{vel['n']} 次记录趋势）。"
                        "若同时伴精神差、进食减少，请及时就医。"
                    ),
                })
            else:
                verdict = growth_utils.assess_weight_velocity(vel['daily'] * 1000, age_months)
                if verdict == '偏慢':
                    insights.append({
                        'type': 'warning',
                        'title': '增重偏慢',
                        'content': (
                            f"近 {vel['span_days']} 天日均增重约 {vel['daily'] * 1000:.0f}g，"
                            f"低于该月龄常见区间。建议回顾喂养量并咨询儿科医生。"
                        ),
                    })

    if not any(i.get('title') in ('体重正常', '体重偏低', '体重偏轻', '体重偏高') for i in insights):
        if latest.get('weight') and eval_days is not None:
            # 走到这里说明 eval_days 超出 WHO 表覆盖范围（>1856 天，约 5 岁）
            insights.append({
                'type': 'info',
                'title': '生长评估暂不适用',
                'content': '宝宝月龄已超出 WHO 0-5 岁生长参考表范围，本卡片不做百分位判读，'
                           '请以儿保体检的生长曲线为准。',
            })

    return insights


def analyze_feeding(baby, feeding_records, diaper_records=None,
                    growth_records=None, db=None):
    """分析喂养情况。

    diaper_records / growth_records 只有辅食前（0~5 月龄）用得上：次数偏低必须
    和尿量、体重交叉验证后才升级告警（见 analyze_intake）。
    不传时只做次数与奶量部分，老调用方与单测不受影响。
    """
    insights = []
    age_months = get_age_months(baby.get('birthday', ''))

    if not feeding_records:
        insights.append({
            'type': 'info',
            'title': '暂无喂养记录',
            'content': '建议记录每次喂养的时间和奶量，以便分析喂养规律。'
        })
        return insights

    # 近7天统计
    week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
    recent = [r for r in feeding_records if r.get('start_time', '')[:10] >= week_ago]

    if recent:
        # 次数只数「奶」，不数辅食：FEEDING_GUIDELINES 的「每日次数」是奶次
        # （10 月龄 200ml×3），原来数的是全部记录条数 ——「一日三餐 + 3 次奶」= 6 条，
        # 按 3 次/日 比就成了「喂养频率较高」，恰是《中国居民膳食指南（2022）》
        # 7–24 月龄喂养指南推荐的进餐模式被判成异常。与奶量同一条口径：
        # 分子是什么，分母就数什么。
        feed_records = [r for r in recent
                        if (r.get('feeding_type') or '') in MILK_FEEDING_TYPES]

        # 月龄档：≤11 月龄用逐月档（每次量 × 次数）；满 12 月龄（1 周岁）起进入
        # 国家指南的 12–17 / 18–24 月龄参考区间，只给每日总量，不给单次量与次数。
        # ⚠ 门槛必须是 12 而不是 13：月龄按日历月取整，12 就是「满 1 周岁」。
        is_toddler = age_months is not None and age_months >= 12
        guide = FEEDING_GUIDELINES.get(min(age_months or 0, 12), FEEDING_GUIDELINES[12])
        suggested_freq = guide[1]

        # 喂养次数（第四十九轮）：
        # ① 辅食前（0~5 月龄）交给 analyze_intake：次数要和尿量、体重交叉验证；
        # ② 1~5 月龄（上面那条已覆盖）与 6~11 月龄都走「滚动 24 小时计数」，只在下界提示，**上界永不报警**
        #    （次数多不等于过量，瓶喂过量靠饱足信号收手，不靠次数报警）；
        # ③ 满 12 月龄不判次数：记录里既有三餐也有奶，拿 3 次/日 比会把正常的
        #    一日三餐判成异常。
        is_pre_solid = age_months is not None and 0 <= age_months < 6
        stage = f'{age_months} 月龄' if age_months is not None else '本阶段'
        if is_pre_solid:
            # 辅食前（0~5 月龄）统一走「次数/湿尿布/体重」三联监测；6 月龄起已加辅食，
            # 湿尿布不再按 6 片/天 判、次数也不再用奶次口径，交回下面的逐月档逻辑。
            insights.extend(analyze_intake(
                baby, feeding_records, diaper_records, growth_records, db))
        elif not is_toddler and feed_records:
            c0, c1 = _window_counts(feed_records, 'start_time')
            floor = max(suggested_freq - 1, 1)
            if c0 < floor:
                if c1 and c1 < floor:
                    insights.append({
                        'type': 'info',
                        'title': '近期多数日子喂奶次数偏少',
                        'content': (f'最近 24 小时喂奶 {c0} 次、前一个 24 小时 {c1} 次，'
                                    f'{stage}建议每天 {suggested_freq} 次左右。'
                                    '若宝宝精神好、尿量足、体重在长，可先观察；'
                                    '连续多天如此建议咨询儿科医生。')
                    })
                else:
                    insights.append({
                        'type': 'info',
                        'title': '今日喂奶次数偏少',
                        'content': (f'最近 24 小时喂奶 {c0} 次，{stage}建议每天 '
                                    f'{suggested_freq} 次左右。可能是记录没记全；'
                                    '若确实偏少，注意观察宝宝是否吃饱（尿量、精神和体重增长）。')
                    })
            else:
                insights.append({
                    'type': 'success',
                    'title': '喂养频率正常',
                    'content': (f'最近 24 小时喂奶 {c0} 次，符合{stage}的建议'
                                f'（每天约 {suggested_freq} 次）。')
                })
        elif not is_toddler:
            insights.append({
                'type': 'info',
                'title': '暂无奶类喂养记录',
                'content': ('近 7 天只记了辅食，没有哺乳/瓶喂记录，无法判断喂奶次数。'
                            '建议补记每次喂奶，便于看出规律。'),
            })

        # 奶量分析：**只统计奶**。辅食的 amount 单位是克（60g 米糊），
        # 混进来等于把 60g 当 60ml 一起平均，单次奶量被拉低，
        # 正常奶量会被判成「单次奶量偏少」。白名单与 ai_tools / 周报同源。
        milk_records = [r for r in recent
                        if (r.get('amount') or 0) > 0
                        and (r.get('feeding_type') or '') in MILK_FEEDING_TYPES]
        milk_amounts = [r.get('amount') or 0 for r in milk_records]
        # 近 7 天「奶类但未记量」的次数（典型是母乳亲喂只记了时间和类型）：
        # 这些不是 0ml。若忽略它，混合喂养/亲喂家庭会被直接判「奶量低于参考」。
        unmeasured_milk_count = sum(
            1 for r in feed_records if (r.get('amount') or 0) <= 0)
        band = milk_band_for_age(age_months) if age_months is not None else None
        custom_target = custom_milk_target_ml(baby)
        if custom_target and milk_amounts:
            _ct_total, _ct_days = _sum_by_active_day(
                milk_records, lambda r: r.get('amount') or 0, _feed_day)
            _ct_daily = _ct_total / _ct_days if _ct_days else 0.0
            _ct_note = (f"（按 {_ct_days} 天有喝奶记录统计）"
                        if 0 < _ct_days < 7 else "")
            _ct_unm = (f"；另有 {unmeasured_milk_count} 次奶类/亲喂未记量，未计入，"
                       "实际摄入可能更高；纯母乳按需哺喂，不按毫升数评估"
                       if unmeasured_milk_count else "")
            insights.append({
                'type': 'info',
                'title': '已设置自定义奶量目标',
                'content': (f"近7天有 ml 记录的喂养平均每天约 {_ct_daily:.0f}ml{_ct_note}；"
                            f"宝宝已设置自定义每日奶量目标 {custom_target:g}ml（通常来自医生或"
                            f"临床营养师方案），本分析不按标准月龄参考区间判高低，"
                            f"请按医生方案执行{_ct_unm}。仅作记录参考，不构成医疗建议。")
            })
        elif custom_target and unmeasured_milk_count > 0:
            insights.append({
                'type': 'info',
                'title': '已设置自定义奶量目标',
                'content': (f"近7天有 {unmeasured_milk_count} 次奶类/亲喂未记量，无法换算 ml 总量；"
                            f"宝宝已设置自定义每日奶量目标 {custom_target:g}ml（通常来自医生或"
                            "临床营养师方案），请按医生方案执行，并尽量补记瓶喂的 ml 便于观察。")
            })
        elif band and milk_amounts:
            # 1 月龄起统一判「每日奶量总量」，不再判单次量；档位与阈值一律走
            # milk_band_for_age(age)：
            #   1–11 月龄 → INFANT_MILK_BANDS（2024 评估指南关键月龄 + 相邻月龄衔接）
            #   12–17 / 18–24 月龄 → 2024 评估指南；2–5 岁 350~500ml；6 岁起「至少 300g」。
            #
            # ⚠ 分母必须是「有喝奶记录的天数」，不能用 feed_days。
            # feed_days 数的是**所有**喂养记录的日子：只记了三餐、没记奶的那几天
            # 会被当成「喝了 0ml」。4 天每天 500ml + 3 天只记饭 → 500×4/7 = 286ml，
            # 正常喝到指南量的宝宝被报「每日奶量偏少」。
            # 与睡眠/换尿布同一条口径：分子是什么，分母就数什么。
            milk_total, milk_days = _sum_by_active_day(
                milk_records, lambda r: r.get('amount') or 0, _feed_day)
            daily_milk = milk_total / milk_days if milk_days else 0.0
            milk_note = (f"（按 {milk_days} 天有喝奶记录统计）"
                         if 0 < milk_days < 7 else "")
            if daily_milk < band['low']:
                if unmeasured_milk_count > 0:
                    insights.append({
                        'type': 'info',
                        'title': '奶量记录不完整',
                        'content': (f"近7天有 ml 记录的喂养平均每天约 {daily_milk:.0f}ml{milk_note}，"
                                    f"低于{band['label']}参考区间：{milk_ref_phrase(band)}；"
                                    f"但另有 {unmeasured_milk_count} 次奶类/亲喂未记量，"
                                    "实际摄入可能高于该数值。纯母乳按需哺喂，不按毫升数评估；"
                                    "仅作记录参考，不构成医疗建议，如担心可咨询儿科医生。")
                    })
                else:
                    tail = "（母乳、配方奶都可以）" if int(age_months) <= 24 else "（奶及奶制品都算）"
                    insights.append({
                        'type': 'info',
                        'title': '奶量低于参考',
                        'content': (f"近7天平均每天喝奶约 {daily_milk:.0f}ml{milk_note}，"
                                    f"低于{band['label']}参考区间：{milk_ref_phrase(band)}{tail}。"
                                    "仅作记录参考，不构成医疗建议；如体重增长、尿量或精神状态异常，"
                                    "请咨询儿科医生。")
                    })
            elif band['high'] is not None and daily_milk > band['high']:
                if unmeasured_milk_count > 0:
                    insights.append({
                        'type': 'info',
                        'title': '奶量记录不完整',
                        'content': (f"近7天有 ml 记录的喂养平均每天约 {daily_milk:.0f}ml{milk_note}，"
                                    f"已高于{band['label']}参考上限：{milk_ref_phrase(band)}；"
                                    f"另有 {unmeasured_milk_count} 次奶类/亲喂未记量，实际摄入可能更高。"
                                    "可结合宝宝饱足信号按需调整；仅作记录参考，不构成医疗建议。")
                    })
                else:
                    insights.append({
                        'type': 'info',
                        'title': '奶量高于参考',
                        'content': (f"近7天平均每天喝奶约 {daily_milk:.0f}ml{milk_note}，"
                                    f"高于{band['label']}参考区间：{milk_ref_phrase(band)}。"
                                    "注意搭配正餐；仅作记录参考，不构成医疗建议。")
                    })
            elif unmeasured_milk_count > 0 and band['high'] is not None:
                # 已记 ml 落在参考区间内，但还有未记量亲喂：实际摄入可能更高，
                # 不能仅凭已记 ml 断言「完全在区间内」。
                insights.append({
                    'type': 'info',
                    'title': '奶量记录不完整',
                    'content': (f"近7天有 ml 记录的喂养平均每天约 {daily_milk:.0f}ml{milk_note}，"
                                f"已记部分在{band['label']}参考区间内：{milk_ref_phrase(band)}；"
                                f"另有 {unmeasured_milk_count} 次奶类/亲喂未记量，实际摄入可能更高，"
                                "不能仅凭已记 ml 判断是否完全在区间内。"
                                "纯母乳按需哺喂，不按毫升数评估；仅作记录参考，不构成医疗建议。")
                })
        elif milk_amounts and age_months is not None and 0 <= age_months < 1:
            # 0 月龄不判「单次量偏少」：这个月里正常单次量从第 1 天 8ml 长到满月 100ml，
            # 拿 guide[0]=60ml 当唯一参考，第 3 天的正常宝宝（每次 20~30ml）会被报偏少。
            # 改为按出生天数给每日总量参考，只给数值不判好坏（按需喂养为主）。
            _nb_days = growth_utils.calc_age_days(baby.get('birthday', ''))
            _nb_total = newborn_daily_ml(_nb_days)
            _milk_total, _milk_days = _sum_by_active_day(
                milk_records, lambda r: r.get('amount') or 0, _feed_day)
            _daily = _milk_total / _milk_days if _milk_days else 0.0
            _unm_nb = (f"；另有 {unmeasured_milk_count} 次奶类/亲喂未记量，实际摄入可能更高"
                       if unmeasured_milk_count else "")
            if _nb_total:
                insights.append({
                    'type': 'info',
                    'title': '新生儿奶量参考',
                    'content': (f'近7天日均喝奶约 {_daily:.0f}ml；出生第 {day_of_life(_nb_days)} 天参考约 '
                                f'{_nb_total:.0f}ml/日（按出生天数递进）{_unm_nb}。这个阶段以按需喂养为主，'
                                '看尿量（每天 6 片以上湿尿布）和精神状态比看毫升数更可靠。')
                })
            else:
                insights.append({
                    'type': 'info',
                    'title': '新生儿奶量参考',
                    'content': (f'近7天日均喝奶约 {_daily:.0f}ml{_unm_nb}。这个阶段以按需喂养为主，'
                                '看尿量和精神状态比看毫升数更可靠。')
                })
        elif age_months is not None and 0 <= age_months < 1 and unmeasured_milk_count > 0:
            insights.append({
                'type': 'info',
                'title': '未记量亲喂，暂不按毫升评估',
                'content': (f'近7天有 {unmeasured_milk_count} 次奶类/亲喂未记量，无法换算成 ml 总量。'
                            '出生首月以按需喂养为主，看尿量（每天 6 片以上湿尿布）和精神状态'
                            '比看毫升数更可靠；若为混合喂养，可补记瓶喂的 ml。')
            })
        elif band and unmeasured_milk_count > 0:
            # 只有未记量的奶类/亲喂（典型是纯母乳亲喂）：不按毫升数硬判，
            # 明确说明无法换算 ml、按需哺喂即可。
            insights.append({
                'type': 'info',
                'title': '未记量亲喂，暂不按毫升评估',
                'content': (f'近7天有 {unmeasured_milk_count} 次奶类/亲喂未记量，'
                            '无法换算成 ml 总量。纯母乳喂养按需哺喂，不按毫升数评估；'
                            '若为混合喂养，可补记瓶喂的 ml，便于对照参考区间。'
                            '请结合尿量、精神状态和体重增长观察。')
            })

    return insights


def _sleep_wake_day(record):
    """睡眠日：整觉归到醒来那天（与 sleep_utils / 前端「睡眠日」同口径）"""
    return (record.get('end_time') or record.get('start_time') or '')[:10]


def _feed_day(record):
    return (record.get('start_time') or '')[:10]


def _sum_by_active_day(records, value_of, day_of):
    """(合计, 有记录的天数)。

    ⚠ 分母必须是「有记录的天数」，不是固定的 7 天。
    只记了 3 天、每天实睡 13 小时的宝宝，按 /7 会算成 5.6 小时，
    然后报「睡眠不足，可能影响发育」—— 错的是记录覆盖率，不是睡眠。
    这条口径此前只在 analyze_sleep 里改过，对话回答（_answer_sleep /
    _answer_query_sleep / 喂养同款）还在 /7，于是同一个「近7天日均」
    在报告里是一个数、在聊天里是另一个数。统一走这里。
    """
    days = {day_of(r) for r in records if day_of(r)}
    total = sum(value_of(r) or 0 for r in records)
    return total, len(days)


def analyze_sleep(baby, sleep_records):
    """分析睡眠情况"""
    insights = []
    age_months = get_age_months(baby.get('birthday', ''))

    if not sleep_records:
        insights.append({
            'type': 'info',
            'title': '暂无睡眠记录',
            'content': '建议记录宝宝的睡眠时间，帮助建立规律作息。'
        })
        return insights

    # 近7天统计（按睡眠日 wake-day：整觉归醒来日，与 sleep_utils 同口径）
    # 窗口 = 含今天在内往前 7 个睡眠日、不含明天（旧写法 now-7 天实际是 8 个自然日，
    # 还把误填成未来醒来的记录也算了进来）。
    week_ago, tomorrow = sleep_window(7)

    _wake_day = _sleep_wake_day

    recent = [r for r in sleep_records if week_ago <= _wake_day(r) < tomorrow]

    if recent:
        total_minutes, days_with_data = _sum_by_active_day(
            recent, lambda r: r.get('duration_minutes', 0) or 0, _wake_day)
        daily_avg = total_minutes / days_with_data / 60 if days_with_data else 0.0

        # 判定区间一律由 sleep_utils.sleep_judge_band 给，三个消费方（AI 报告、
        # 睡眠页达标卡、成长页关联卡）同源：
        #   0-59 月龄 → WHO 2019《5 岁以下儿童身体活动、久坐与睡眠指南》
        #   60-215 月龄 → AASM 2016《Recommended Amount of Sleep for Pediatric
        #   Populations》（3-5 岁 10-13 / 6-12 岁 9-12 / 13-18 岁 8-10）
        # ⚠ 第四十三轮前：60 月龄以上直接 return insights（理由是 WHO 表到 59 为止），
        # 于是 5 岁孩子每天只睡 8 小时，AI 报告里一条提示都没有 —— 而睡眠页同一份
        # 数据已经写着「3-5 岁 10-13 小时」、成长页关联卡也已经按 AASM 判定。
        # 不是「不判」，是漏报；AASM 既然有这一档，就该按它判。
        band = sleep_judge_band(age_months)
        sample = f"（按 {days_with_data} 天有记录的天数统计）"
        if not (baby or {}).get('birthday'):
            # 生日缺失时 get_age_months 返回 0，不能把「没填生日」的宝宝当 0 月龄新生儿去套文案；
            # 只报统计值，不做判定。
            insights.append({
                'type': 'info',
                'title': '睡眠记录已统计',
                'content': f'近7天平均每天睡眠 {daily_avg:.1f} 小时{sample}。'
                           '填写宝宝生日后可按月龄给出睡眠参考；每个宝宝睡眠需求不同，只要精神状态好就无需担心。'
            })
            return insights
        if not sleep_judgment_applicable(age_months):
            # 0–3 月龄：AASM 2016 不对 4 月龄以下给推荐时长；睡眠页达标卡、成长页关联卡
            # 都已按「不判定」走，AI 洞察不能再报「睡眠不足 / 睡眠正常」。
            insights.append({
                'type': 'info',
                'title': '0–3 月龄睡眠不做达标判定',
                'content': f'近7天平均每天睡眠 {daily_avg:.1f} 小时{sample}。0–3 月龄睡眠个体差异极大，'
                           '不做达标判定；请以吃奶量、尿量、精神状态和体重增长为观察重点。'
            })
            return insights
        if not band:
            # 月龄超出所有指南覆盖（>215 月龄）→ 没有可判区间，
            # 宁可不判，也不拿周岁后的旧手写值当标准。
            return insights
        low_h, high_h = float(band[0]), float(band[1])
        ref_text = f"{low_h:g}-{high_h:g} 小时"

        if daily_avg < low_h:
            insights.append({
                'type': 'warning',
                'title': '睡眠不足',
                'content': f'近7天平均每天睡眠 {daily_avg:.1f} 小时，建议 {ref_text}{sample}。'
                           '睡眠不足可能影响发育。'
            })
        elif daily_avg > high_h:
            insights.append({
                'type': 'info',
                'title': '睡眠较多',
                'content': (
                    f'近7天平均每天睡眠 {daily_avg:.1f} 小时{sample}，'
                    f'高于常见区间（{ref_text}）。如果宝宝精神状态好，无需担心。'
                ),
            })
        else:
            insights.append({
                'type': 'success',
                'title': '睡眠正常',
                'content': f'近7天平均每天睡眠 {daily_avg:.1f} 小时{sample}，处于 {ref_text} 的正常范围。'
            })

    return insights


def get_milestone_suggestions(baby):
    """获取发育里程碑建议"""
    age_months = get_age_months(baby.get('birthday', ''))
    bucket, milestones = milestone_for(age_months)

    if milestones:
        if bucket == age_months:
            head = f'本月（{age_months} 月龄）多数宝宝能做到'
        else:
            head = (f'最近的一个检查点是 {bucket} 月龄，那一档「75% 儿童能完成」的是')
        return {
            'type': 'info',
            'title': f'{age_months}月龄发育要点',
            'content': f'{head}：{"、".join(milestones)}。每个宝宝发育速度不同，仅供参考。'
        }
    return None


def get_solid_food_advice(baby):
    """获取辅食添加建议"""
    age_months = get_age_months(baby.get('birthday', ''))
    bucket = solid_food_bucket(age_months)
    guide = SOLID_FOOD_GUIDE.get(bucket)

    if guide:
        # 标题取 solid_food_stage（与问答 _answer_solid_food 同源）；12 档（12~23 月龄）
        # 不再叫「辅食添加建议」，也不再叮嘱「逐一添加观察 3 天」（见该函数注释）。
        stage = solid_food_stage(bucket)
        return {
            'type': 'info',
            'title': stage['title'],
            'content': f'推荐食物：{"、".join(guide["foods"])}。{guide["tips"]}'
        }
    return None


def generate_full_report(db, baby_id):
    """生成完整的 AI 分析报告"""
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return {'success': False, 'message': '宝宝不存在'}

    # 获取所有数据
    growth = db.execute('SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date', (baby_id,)).fetchall()
    feeding = db.execute('SELECT * FROM feeding_records WHERE baby_id = ? ORDER BY start_time DESC LIMIT 100', (baby_id,)).fetchall()
    sleep = db.execute('SELECT * FROM sleep_records WHERE baby_id = ? ORDER BY start_time DESC LIMIT 100', (baby_id,)).fetchall()
    # 新生儿次数判定要和尿量交叉验证，多取一份尿布记录（近 200 条足够覆盖 0 月龄）
    diaper = db.execute('SELECT * FROM diaper_records WHERE baby_id = ? ORDER BY change_time DESC LIMIT 200', (baby_id,)).fetchall()

    # 转换为字典列表
    growth_list = [dict(r) for r in growth]
    feeding_list = [dict(r) for r in feeding]
    sleep_list = [dict(r) for r in sleep]

    # 生成各项分析
    insights = []
    # 生长评估需要 db 查 WHO 参考表；不传 db 时会退化为"不给结论"
    insights.extend(analyze_growth(dict(baby), growth_list, db=db))
    # 尿布与生长记录一起递进去：0 月龄的次数/尿布/体重交叉验证在这里发生
    insights.extend(analyze_feeding(dict(baby), feeding_list,
                                    [dict(r) for r in diaper], growth_list, db))
    insights.extend(analyze_sleep(dict(baby), sleep_list))

    # 里程碑建议
    milestone = get_milestone_suggestions(dict(baby))
    if milestone:
        insights.append(milestone)

    # 辅食建议
    solid = get_solid_food_advice(dict(baby))
    if solid:
        insights.append(solid)

    return {
        'success': True,
        'baby': dict(baby),
        'age_months': get_age_months(baby['birthday']),
        'insights': insights,
        'summary': {
            'total_growth_records': len(growth_list),
            'total_feeding_records': len(feeding_list),
            'total_sleep_records': len(sleep_list),
        }
    }


# ==================== 聊天问答引擎 ====================

def chat_response(question, db=None, baby_id=None):
    """基于规则的聊天问答（无网AI本地处理）"""
    question_lower = question.lower().strip()

    # 构建宝宝数据上下文
    baby_context = _get_baby_context(db, baby_id)

    # 关键词匹配（优先级从高到低）
    # 0. 数据查询意图（点击查询，优先于一般问答）
    if any(kw in question_lower for kw in ['最近喂养', '喂养记录', '喂了几次', '今天吃', '最近吃', '奶量统计', '查询喂养']):
        return _answer_query_feeding(db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['睡眠记录', '最近睡', '睡眠统计', '睡眠情况', '查询睡眠', '睡得怎么样']):
        return _answer_query_sleep(db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['生长数据', '生长记录', '最新体重', '最新身高', '查询生长']):
        return _answer_query_growth(db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['接种记录', '疫苗记录', '打过疫苗', '下次疫苗', '疫苗安排']):
        return _answer_vaccine_records(question, db, baby_id, baby_context)

    # 1. 生长数据相关
    elif any(kw in question_lower for kw in ['体重', '胖', '瘦', '多重', '公斤', 'kg']):
        return _answer_weight(question, db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['身高', '长高', '多高', '厘米', 'cm', '个子']):
        return _answer_height(question, db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['头围', '头多大', '脑袋']):
        return _answer_head_circumference(question, db, baby_id, baby_context)
    elif any(kw in question_lower for kw in ['bmi', '体质指数', '肥胖', '超重']):
        return _answer_bmi(question, db, baby_id, baby_context)

    # 2. 喂养相关
    elif any(kw in question_lower for kw in ['喂奶', '吃奶', '奶粉', '母乳', '奶量', '喂养', '吃多少', '一次吃', '夜奶', '断奶', '奶不够', '奶水', '下奶', '回奶']):
        return _answer_feeding(question, db, baby_id, baby_context)

    # 3. 睡眠相关
    elif any(kw in question_lower for kw in ['睡觉', '睡眠', '夜醒', '哄睡', '入睡', '睡多久', '几点睡', '睡不好']):
        return _answer_sleep(question, db, baby_id, baby_context)

    # 4. 辅食相关
    elif any(kw in question_lower for kw in ['辅食', '加餐', '吃饭', '米粉', '加什么', '吃什么']):
        return _answer_solid_food(question, db, baby_id, baby_context)

    # 5. 疫苗相关
    elif any(kw in question_lower for kw in ['疫苗', '打针', '接种', '预防针', '免费疫苗']):
        return _answer_vaccine(question, db, baby_id, baby_context)

    # 6. 发育相关
    elif any(kw in question_lower for kw in ['发育', '里程碑', '翻身', '爬行', '走路', '说话', '长牙', '出牙', '坐', '站']):
        return _answer_milestone(question, db, baby_id, baby_context)

    # 7. 健康相关
    elif any(kw in question_lower for kw in ['过敏', '湿疹', '红疹', '反应', '发烧', '发热', '咳嗽', '鼻塞', '鼻涕', '感冒', '便秘', '拉肚子', '腹泻', '黄疸', '吐奶', '溢奶', '呕吐', '拍嗝', '打嗝', '哭闹', '夜哭', '肠绞痛', '维生素d', '补钙', '鱼肝油', '缺钙']):
        return _answer_health(question, db, baby_id, baby_context)

    # 8. 如厕相关
    elif any(kw in question_lower for kw in ['尿布', '纸尿裤', '拉屎', '拉尿', '大便', '小便', '把尿', '如厕', '如厕训练', '尿床', '戒尿布', '红屁股', '尿布疹', '红臀', '护臀']):
        return _answer_diaper(question, db, baby_id, baby_context)

    # 10. 自我介绍
    elif any(kw in question_lower for kw in ['你好', '介绍', '你是谁', '功能', '能做什么', '帮助']):
        return _answer_intro()

    # 11. 月龄计算
    elif any(kw in question_lower for kw in ['几个月', '多大', '月龄', '多少天']):
        return _answer_age(baby_context)

    # 默认通用回答
    else:
        return _answer_general(question, baby_context)


# ==================== WHO 生长参考助手（规则引擎共用） ====================

# 指标 → WHO 百分位表（与 health_records._calc_percentile 同一套表与性别约定）
WHO_METRIC_TABLE = {
    'weight': 'who_weight_percentiles',
    'height': 'who_height_percentiles',
    'bmi': 'who_bmi_percentiles',
    'head_circumference': 'who_head_percentiles',
}

# 百分位带 → (结论, 提示文案)
_BAND_TEXT = {
    '<P3': ('偏低', '低于 WHO 参考的 P3，建议尽早就医评估'),
    'P3-P15': ('正常偏下', '处于 P3-P15，参考下段，建议加强喂养并持续观察曲线走向'),
    'P15-P50': ('正常', ''),
    'P50-P85': ('正常', ''),
    'P85-P97': ('正常偏上', '处于 P85-P97，参考上段，注意均衡饮食、避免过度喂养'),
    '>P97': ('偏高', '高于 WHO 参考的 P97，建议咨询儿科医生评估'),
}

DAYS_PER_MONTH = 30.4375  # 平均月长（与 growth_utils 口径一致）


def _who_ref(db, metric, age_in_days, gender=None):
    """按 WHO 百分位表插值出该日龄的参考值 {'p3'..'p97'}，查不到返回 None。

    性别走 growth_utils.resolve_who_sex —— 原来这里是独立的一份
    `'boy' if gender == 'boy' else 'girl'`，而 health_records 那份把未填按 girl、
    analytics 那份把未填按 boy，同一个体重在三个页面能拿到三套百分位。
    越界（>1856 天）返回 None，不钳到 5 岁曲线。
    """
    table = WHO_METRIC_TABLE.get(metric)
    if db is None or table is None or age_in_days is None:
        return None
    try:
        sex, _unknown = growth_utils.resolve_who_sex(gender)
        rows = db.execute(
            'SELECT age_in_days, p3, p15, p50, p85, p97 FROM ' + table + ' WHERE sex = ? ORDER BY age_in_days',
            (sex,)
        ).fetchall()
        if not rows:
            return None
        return growth_utils.interpolate_reference(rows, float(age_in_days), clamp=False)
    except Exception as e:
        logger.warning('查询 WHO 参考失败(%s): %s: %s', metric, type(e).__name__, str(e)[:200])
        return None


def _growth_eval_days(birthday, due_date, ref_date):
    """生长评估基准日龄（从生日/预产期到 ref_date）。

    填了预产期且未满 24 月龄时按预产期起算（早产儿矫正月龄口径）。
    返回 (eval_days 或 None, is_corrected)。
    """
    b = growth_utils.parse_date(birthday)
    r = growth_utils.parse_date(ref_date)
    if b is None or r is None:
        return None, False
    age_days = max((r - b).days, 0)
    basis, corrected = growth_utils.effective_age_basis(birthday, due_date, age_days)
    eval_days = max((r - basis).days, 0)
    return eval_days, corrected


def _band_info(value, metric, db, gender, eval_days):
    """返回 (ref, band, verdict)；查不到参考或参考缺 p50 时返回 None。"""
    ref = _who_ref(db, metric, eval_days, gender)
    if not ref or ref.get('p50') is None:
        return None
    try:
        band = growth_utils.classify_percentile(float(value), ref)
    except (TypeError, ValueError):
        return None
    verdict, _ = _BAND_TEXT.get(band, ('正常', ''))
    return ref, band, verdict


def _age_desc(eval_days, corrected):
    """'24.3月龄（矫正月龄）'样式的月龄描述"""
    if eval_days is None:
        return '月龄未知'
    desc = f"{round(eval_days / DAYS_PER_MONTH, 1)}月龄"
    if corrected:
        desc += "（矫正月龄）"
    return desc


def _get_baby_context(db, baby_id):
    """获取宝宝数据上下文"""
    if not db or not baby_id:
        return None
    try:
        baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
        if not baby:
            return None
        baby = dict(baby)
        age_months = get_age_months(baby.get('birthday', ''))

        # 获取最新生长数据
        growth = db.execute(
            'SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1',
            (baby_id,)
        ).fetchone()

        context = {
            'name': baby.get('name', '宝宝'),
            'age_months': age_months,
            'birthday': baby.get('birthday', ''),
            'gender': baby.get('gender') or 'other',
        }
        if baby.get('custom_milk_target') not in (None, '', 0):
            context['custom_milk_target'] = baby.get('custom_milk_target')
        if baby.get('due_date'):
            context['due_date'] = baby['due_date']
        if growth:
            context['weight'] = growth['weight']
            context['height'] = growth['height']
            context['head_circumference'] = growth['head_circumference']
            context['latest_record_date'] = growth['record_date']
        return context
    except Exception:
        return None


def _answer_weight(question, db, baby_id, baby_context=None):
    """回答体重相关问题（WHO 百分位评估）"""
    if db and baby_id:
        record = db.execute('SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1', (baby_id,)).fetchone()
        if record is not None and record['weight']:
            weight = float(record['weight'])
            ctx = baby_context or {}
            eval_days, corrected = _growth_eval_days(ctx.get('birthday'), ctx.get('due_date'), record['record_date'])
            age_desc = _age_desc(eval_days, corrected) if eval_days is not None else f"{ctx.get('age_months', '?')}月龄"
            lines = [f"宝宝当前体重为 {weight}kg（{age_desc}）。"]
            info = _band_info(weight, 'weight', db, ctx.get('gender'), eval_days)
            if info:
                ref, band, verdict = info
                lines.append(f"WHO 同龄参考中位数约 {ref.get('p50')}kg，体重状态：{verdict}（{band}）。")
                tip = _BAND_TEXT.get(band, (verdict, ''))[1]
                if tip:
                    lines.append(f"[提示] {tip}")
            lines += [
                "",
                "建议：",
                "1. 定期测量体重，观察生长曲线趋势（趋势比单次数值更重要）",
                "2. 保持均衡喂养",
                "3. 如有持续异常，建议咨询儿科医生",
            ]
            return "\n".join(lines)

    return "体重是衡量宝宝发育的重要指标。建议：\n1. 每周固定时间测量\n2. 使用同一台秤\n3. 记录生长曲线\n4. 如有异常及时咨询医生"


def _answer_height(question, db, baby_id, baby_context=None):
    """回答身高相关问题（WHO 百分位评估）"""
    if db and baby_id:
        record = db.execute('SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1', (baby_id,)).fetchone()
        if record is not None and record['height']:
            height = float(record['height'])
            ctx = baby_context or {}
            eval_days, corrected = _growth_eval_days(ctx.get('birthday'), ctx.get('due_date'), record['record_date'])
            age_desc = _age_desc(eval_days, corrected) if eval_days is not None else f"{ctx.get('age_months', '?')}月龄"
            lines = [f"宝宝当前身高为 {height}cm（{age_desc}）。"]
            info = _band_info(height, 'height', db, ctx.get('gender'), eval_days)
            if info:
                ref, band, verdict = info
                lines.append(f"WHO 同龄参考中位数约 {ref.get('p50')}cm，身高状态：{verdict}（{band}）。")
                tip = _BAND_TEXT.get(band, (verdict, ''))[1]
                if tip:
                    lines.append(f"[提示] {tip}")
            lines += [
                "",
                "建议：",
                "1. 保证充足睡眠（生长激素主要在睡眠时分泌）",
                "2. 每天户外活动 1-2 小时（注意防晒，6 月龄以下避免阳光直射）",
                "3. 均衡营养，注意钙质摄入",
                "4. 定期测量，观察生长速度",
            ]
            return "\n".join(lines)

    return "身高增长反映宝宝的骨骼发育。建议：\n1. 每2-4周测量一次\n2. 保证充足睡眠\n3. 适当户外活动\n4. 均衡营养摄入\n\n如有异常，建议咨询儿科医生。"


def _answer_feeding(question, db, baby_id, baby_context=None):
    """回答喂养相关问题（结合月龄建议 + 近7天真实记录）"""
    age_months = (baby_context or {}).get('age_months')
    # 1 月龄起统一用奶量参考档：1–11 月龄走 INFANT_MILK_BANDS（2024 评估指南
    # 关键月龄 + 相邻月龄衔接），≥12 月龄走 MILK_BANDS；与首页奶量卡、
    # analyze_feeding、成长关联统计同一入口，回答只给每日总量参考，不再给
    # 「每次必须 Xml × 每天 N 次」这种与首页参考区间打架的处方口径。
    band = milk_band_for_age(age_months) if age_months is not None else None
    custom_target = custom_milk_target_ml(baby_context)

    # 0 月龄（出生 0~30 天）按月龄取档必然错：这个月里每日总量从 60ml 长到 800ml，
    # 任何固定值都会在某一段偏多、另一段偏少（详见 NEWBORN_DAILY_ML 注释）。
    # 改按**出生天数**给总量，与首页奶量卡同源。
    newborn_days = None
    newborn_total = None
    if age_months is not None and 0 <= age_months < 1:
        newborn_days = growth_utils.calc_age_days((baby_context or {}).get('birthday'))
        newborn_total = newborn_daily_ml(newborn_days)

    lines = []
    if custom_target:
        _age_txt = f"（{age_months}月龄）" if age_months is not None else ""
        lines.append(f"[喂养] 喂养建议{_age_txt}：")
        lines.append(f"宝宝已设置自定义每日奶量目标 {custom_target:g}ml/日"
                     "（通常来自医生或临床营养师方案）；以下不按标准月龄参考区间判高低，"
                     "请按医生方案执行")
    elif newborn_total is not None:
        lines.append(f"[喂养] 喂养建议（出生第 {day_of_life(newborn_days)} 天）：")
        lines.append(f"每天总奶量参考约 {newborn_total:.0f}ml（出生当天约 60ml、第 3~4 天约 420ml、"
                     f"约 1 周 600ml、满 2 周 700ml、满月约 800ml，按需递增）")
        lines.append(f"按需喂养，每天 8~12 次；单次从约 {newborn_total / 8:.0f}ml 起，"
                     "能吃到就吃、不硬灌，吃完安静满足即为吃饱")
    elif age_months is not None and 0 <= age_months < 1:
        lines.append("[喂养] 喂养建议（出生首月）：")
        lines.append("每天总奶量从第 1 天约 60ml 逐步长到满月约 800ml（出生天数递进），"
                     "按需喂养、每天 8~12 次，不按固定毫升硬灌")
    elif band and int(age_months) <= 11:
        lines.append(f"[喂养] 喂养建议（{age_months}月龄）：")
        lines.append(f"{band['label']}：{milk_ref_phrase(band)}（{band['source']}）")
        lines.append("每个宝宝的单次奶量和喂养次数差异较大，建议按需喂养，"
                     "结合尿量、精神状态和生长情况观察；纯母乳喂养按需哺喂，不按毫升数评估")
    elif band:
        lines.append(f"[喂养] 喂养建议（{age_months}月龄）：")
        if int(age_months) <= 24:
            lines.append(f"{band['label']}：以一日三餐家庭饮食为主，"
                         f"{milk_ref_phrase(band)}（母乳、配方奶都可以继续）")
        else:
            lines.append(f"{band['label']}：以一日三餐为主、每天 1~2 次加餐，"
                         f"{milk_ref_phrase(band)}（奶及奶制品都算）")
    else:
        lines.append("[喂养] 喂养建议：")

    if db and baby_id:
        try:
            week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
            rows = db.execute(
                'SELECT * FROM feeding_records WHERE baby_id = ? AND date(start_time) >= ? ORDER BY start_time DESC',
                (baby_id, week_ago)
            ).fetchall()
            records = [dict(r) for r in rows]
            if records:
                feed_total, feed_days = _sum_by_active_day(records, lambda r: 1, _feed_day)
                days_note = f"（按 {feed_days} 天有记录统计）" if 0 < feed_days < 7 else ""
                lines.append(f"近7天共喂养 {feed_total} 次，日均 {feed_total / feed_days:.1f} 次{days_note}" if feed_days else "近7天暂无喂养记录")
                # ⚠ 平均只能对**奶**求：辅食的 amount 是克（60g 米糊），
                # 混进「平均每次 X ml」等于把克当毫升。8 月龄奶 150×3 + 泥糊 100×3
                # 会被算成 (450+300)/6 = 125ml，被读成「每次只喝 125ml」。
                # 白名单与 analyze_feeding / 周报同源（MILK_FEEDING_TYPES）。
                milk_records = [r for r in records
                                if (r.get('amount') or 0) > 0
                                and (r.get('feeding_type') or '') in MILK_FEEDING_TYPES]
                milk_amounts = [r.get('amount') or 0 for r in milk_records]
                unmeasured_milk_count = sum(
                    1 for r in records
                    if (r.get('feeding_type') or '') in MILK_FEEDING_TYPES
                    and (r.get('amount') or 0) <= 0)
                if milk_amounts and custom_target:
                    milk_total, milk_days = _sum_by_active_day(
                        milk_records, lambda r: r.get('amount') or 0, _feed_day)
                    per_day = milk_total / milk_days if milk_days else 0
                    milk_note = (f"（按 {milk_days} 天有喝奶记录统计）"
                                 if 0 < milk_days < 7 else "")
                    lines.append(f"近7天日均喝奶约 {per_day:.0f}ml{milk_note}"
                                 f"（自定义目标 {custom_target:g}ml/日，按医生方案执行）")
                elif milk_amounts and age_months is not None and int(age_months) >= 1:
                    # 1 月龄起看「每天喝多少」，不给单次量硬指标；分母数有喝奶记录的天数
                    milk_total, milk_days = _sum_by_active_day(
                        milk_records, lambda r: r.get('amount') or 0, _feed_day)
                    per_day = milk_total / milk_days if milk_days else 0
                    milk_note = (f"（按 {milk_days} 天有喝奶记录统计）"
                                 if 0 < milk_days < 7 else "")
                    _mb = milk_band_for_age(age_months)
                    if _mb:
                        lines.append(f"近7天日均喝奶约 {per_day:.0f}ml{milk_note}"
                                     f"（{_mb['label']}{milk_ref_phrase(_mb)}）")
                    else:
                        lines.append(f"近7天日均喝奶约 {per_day:.0f}ml{milk_note}")
                elif milk_amounts and newborn_total is not None:
                    milk_total, milk_days = _sum_by_active_day(
                        milk_records, lambda r: r.get('amount') or 0, _feed_day)
                    per_day = milk_total / milk_days if milk_days else 0
                    milk_note = (f"（按 {milk_days} 天有喝奶记录统计）"
                                 if 0 < milk_days < 7 else "")
                    lines.append(f"近7天日均喝奶约 {per_day:.0f}ml{milk_note}"
                                 f"（出生第 {day_of_life(newborn_days)} 天参考约 {newborn_total:.0f}ml/日）")
                elif milk_amounts:
                    avg_amount = sum(milk_amounts) / len(milk_amounts)
                    lines.append(f"近7天平均每次喝奶 {avg_amount:.0f}ml（月龄未知，仅作记录展示）")
                elif unmeasured_milk_count > 0:
                    _ct_extra = (f"；宝宝自定义每日奶量目标 {custom_target:g}ml，"
                                 "请按医生方案执行并补记瓶喂 ml" if custom_target else "")
                    lines.append(f"近7天有 {unmeasured_milk_count} 次奶类/亲喂未记量，"
                                 f"无法计算 ml 总量{_ct_extra}；纯母乳按需哺喂，不按毫升数评估")
                else:
                    lines.append("近7天只有辅食记录，没有奶量记录")
                if milk_amounts and unmeasured_milk_count > 0:
                    lines.append(f"另有 {unmeasured_milk_count} 次奶类/亲喂未记量，未计入日均，"
                                 "实际摄入可能更高")
                lines.append(f"最近一次喂养：{str(records[0].get('start_time', ''))[:16]}")
            else:
                lines.append("近7天暂无喂养记录，建议及时记录，便于分析喂养规律")
        except Exception as e:
            logger.warning('查询喂养记录失败: %s: %s', type(e).__name__, str(e)[:200])

    lines += [
        # 收尾建议按年龄分层（feeding_tail）：对 ≥1 岁的孩子说「喂后拍嗝防吐奶」是错的口径。
        feeding_tail(age_months),
        "",
        "[!] 以上为记录参考，不构成医疗建议；如有喂养困难、生长异常或持续拒奶，"
        "请咨询儿科医生或临床营养师。",
    ]
    return "\n".join(lines)


def _answer_sleep(question, db, baby_id, baby_context=None):
    """回答睡眠相关问题（结合月龄建议 + 近7天真实记录）"""
    from sleep_utils import sleep_judge_band, sleep_judgment_applicable, sleep_window

    age_months = (baby_context or {}).get('age_months')
    # _get_baby_context 在生日缺失时也会给出 age_months=0（get_age_months 的约定），
    # 但「没填生日」不等于「新生儿」：带 birthday 键且为空时按「月龄未知」处理，
    # 不给 0–3 月龄文案也不套 14-17 小时区间。测试里只传 age_months 不传 birthday 的不受影响。
    if baby_context is not None and 'birthday' in baby_context and not baby_context.get('birthday'):
        age_months = None
    guide = SLEEP_GUIDELINES.get(int(age_months)) if age_months is not None and age_months <= 12 else None
    # 参考区间与出处一律由 sleep_utils.sleep_judge_band 给（0-59 月龄 WHO 2019、
    # 60-215 月龄 AASM 2016），与 AI 报告 analyze_sleep、睡眠页达标卡、成长页关联卡
    # 四个消费方同一份表；SLEEP_GUIDELINES 只保留 ≤12 月龄的小睡次数/夜间连续睡眠
    # 这类描述字段（总时长那列是旧手写值，9/12 月龄比 Galland 实测低 0.6~0.9 小时）。
    # ⚠ 第四十四轮：此处原来自带一套「60-71 → 10-13 / ≥72 → 9-12（6-12 岁）」手写兜底，
    #   13 岁以上没有上界判断 —— AASM 2016《Recommended Amount of Sleep for
    #   Pediatric Populations》对 13-18 岁明写 8-10 小时，14 岁孩子问答里被告知
    #   「一般 9-12 小时」会把他正常的 8 小时说成偏少；18 岁以上也照给学龄期区间。
    band = sleep_judge_band(age_months) if age_months is not None else None

    def _band_text():
        return f"{float(band[0]):g}-{float(band[1]):g} 小时"

    def _prov_text():
        # band[2] 的 AASM 标签自带括号（"3-5 岁（AASM 2016）"），再嵌进「（…）」
        # 会输出「（3-5 岁（AASM 2016））」双括号；转成逗号并列更好读。
        return band[2].replace("（", "，").replace("）", "")

    lines = []
    if age_months is None:
        lines.append("[睡眠] 睡眠建议：")
    elif not sleep_judgment_applicable(age_months):
        # 0–3 月龄：AASM 2016 不对 4 月龄以下给推荐时长，睡眠页达标卡、成长页关联卡、
        # AI 洞察都按「不判定」走；问答也不能一边说不判定、一边写「建议总睡眠 14-17
        # 小时/天」让家长拿它去对表焦虑。只给参考区间 + 观察重点。
        lines.append(f"[睡眠] 睡眠建议（{age_months}月龄）：")
        _ref_txt = f"（参考 {_band_text()}/天，{_prov_text()}）" if band else ""
        lines.append(f"0–3 月龄睡眠个体差异极大，不做达标判定{_ref_txt}；"
                     "请以吃奶量、尿量、精神状态和体重增长为观察重点")
        lines.append("作息上按需喂养即可：新生儿清醒时间通常不超过 1–1.5 小时，出现揉眼、打哈欠、烦躁等困倦信号就安排哄睡")
    elif guide:
        lines.append(f"[睡眠] 睡眠建议（{age_months}月龄）：")
        if band:
            lines.append(f"建议总睡眠 {_band_text()}/天（{_prov_text()}），白天小睡 {guide[1]} 次，夜间连续睡眠 {guide[2]}")
        else:
            lines.append(f"建议总睡眠约 {guide[0]} 小时/天，白天小睡 {guide[1]} 次，夜间连续睡眠 {guide[2]}")
    elif band:
        lines.append(f"[睡眠] 睡眠建议（{age_months}月龄）：")
        # 小睡次数：AASM 2016 只给 24h 总量，不推荐次数，这里按年龄段给常识性描述。
        if age_months <= 35:
            _nap_note = "白天 1-2 次小睡"
        elif age_months <= 71:
            _nap_note = "白天 1 次午睡，5 岁前后多逐步取消"
        else:
            _nap_note = "午睡逐步取消，以白天精神好为准"
        lines.append(f"建议总睡眠 {_band_text()}/天（{_prov_text()}），{_nap_note}")
    else:
        lines.append(f"[睡眠] 睡眠建议（{age_months}月龄）：")
        # >215 月龄：WHO 2019 只到 59 月龄、AASM 2016 只到 18 岁，没有可依据的儿科
        # 时长建议；不硬套学龄期的 9-12 小时（那是 6-12 岁的值）。
        lines.append("已超出 18 岁儿科睡眠参考范围，没有可依据的儿童睡眠时长建议；"
                     "以白天精神好、不影响白天学习和生活为准")

    if db and baby_id:
        try:
            # 近 7 个睡眠日（含今天、不含明天）：旧写法 now-7天 实际覆盖 8 个自然日，
            # 且没有上界 —— 误填成未来醒来的记录也会被算进「近 7 天」。
            week_ago, tomorrow = sleep_window(7)
            rows = db.execute(
                f'SELECT * FROM sleep_records WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ? ORDER BY start_time DESC',
                (baby_id, week_ago, tomorrow)
            ).fetchall()
            records = [dict(r) for r in rows]
            if records:
                total_minutes, sleep_days = _sum_by_active_day(
                    records, lambda r: r.get('duration_minutes') or 0, _sleep_wake_day)
                daily_hours = total_minutes / sleep_days / 60 if sleep_days else 0.0
                days_note = f"，按 {sleep_days} 天有记录统计" if 0 < sleep_days < 7 else ""
                summary = f"近7天共 {len(records)} 次睡眠记录，日均 {daily_hours:.1f} 小时{days_note}"
                if band and sleep_judgment_applicable(age_months):
                    summary += f"（建议 {_band_text()}，{_prov_text()}）"
                elif band:
                    summary += f"（0–3 月龄不做达标判定，仅供参考 {_band_text()}/天）"
                elif guide:
                    summary += f"（建议 {guide[0]} 小时）"
                lines.append(summary)
                latest = records[0]
                latest_time = str(latest.get('start_time', ''))[:16]
                dur = latest.get('duration_minutes') or 0
                if dur:
                    lines.append(f"最近一次睡眠：{latest_time}，{dur // 60}小时{dur % 60:02d}分")
                else:
                    lines.append(f"最近一次睡眠：{latest_time}")
            else:
                lines.append("近7天暂无睡眠记录，建议记录作息，便于分析睡眠规律")
        except Exception as e:
            logger.warning('查询睡眠记录失败: %s: %s', type(e).__name__, str(e)[:200])

    lines += [
        "通用建议：建立固定睡前程序、保持卧室安静、避免睡前过度刺激",
        "",
        "每个宝宝睡眠需求不同，只要精神状态好就无需担心。",
    ]
    return "\n".join(lines)


def _answer_solid_food(question, db, baby_id, baby_context=None):
    """回答辅食相关问题"""
    age_months = baby_context['age_months'] if baby_context else 6
    bucket = solid_food_bucket(age_months)
    guide = SOLID_FOOD_GUIDE.get(bucket)

    if guide:
        # 标题与收尾提醒同取 solid_food_stage：12 档（12~23 月龄）走「1 岁后膳食建议」，
        # 不再把 6~8 月龄的「逐一添加、观察 3 天」发给已经吃三餐的孩子。
        stage = solid_food_stage(bucket)
        return (
            f"[膳食] {age_months} 月龄：{stage['title']}\n"
            f"推荐食物：{'、'.join(guide['foods'])}\n"
            f"[提示] {guide['tips']}\n\n"
            f"{stage['tail']}"
        )

    if age_months is not None and age_months > 71:
        # 6 岁以后不属于学龄前：不给宝塔数值，也不再讲「6 个月起添加辅食」。
        return ("[膳食] 6 岁以后的膳食以家庭餐为主：主食、蔬菜水果、肉禽鱼蛋、奶类每天都要有，"
                "少盐少糖少油炸，每天户外活动 1 小时以上。\n"
                "[提示] 具体摄入量请参照《中国居民膳食指南（2022）》学龄儿童平衡膳食宝塔。")

    tips = [
        "[辅食] 辅食添加指南：",
        "1. 6个月起开始添加辅食",
        "2. 从强化铁米粉开始",
        "3. 由稀到稠，由细到粗",
        "4. 1岁前避免蜂蜜、整颗坚果、盐",
    ]
    return "\n".join(tips)


def _immunization_schedule(birthday=None):
    """读免疫规划排程：**唯一真值源** blueprints/health_records.py 的
    VACCINE_SCHEDULE_2025 / VACCINE_SCHEDULE_2021（由 vaccine_schedule_for 按生日选版本）。

    第五十五轮：`_answer_vaccine` 此前是 5 行完全与月龄无关的通用话术 ——
    6 月龄家长问「打什么针」和 6 岁家长问，拿到的是同一段「按时接种一类疫苗」，
    而库里明明有一张 23 剂次的国家免疫规划表（含 2025/2021 双轨与 6 周岁百白破衔接）。
    与 keyboards/问答里其它「不落年龄段」的问题同型（第三十八/四十二/四十六/五十三轮）。
    导入放在函数内：health_records 会 import flask 蓝图模块，顶层导入会绕成环。
    """
    try:
        from blueprints.health_records import vaccine_schedule_for
        return vaccine_schedule_for(birthday)
    except Exception as e:  # noqa: BLE001 —— 排程读不到时退化成通用建议，不让问答崩
        logger.warning('读取免疫规划排程失败: %s: %s', type(e).__name__, str(e)[:200])
        return []


def _paid_vaccine_hint(age_months, birthday=None):
    """该月龄可选的二类（自费）疫苗提示；读不到返回空串。"""
    try:
        from blueprints.health_records import PAID_VACCINES
    except Exception:  # noqa: BLE001
        return ''
    if age_months is None:
        return ''
    hits = [v for v in PAID_VACCINES if age_months in (v.get('months') or [])]
    if not hits:
        return ''
    return ('可选二类疫苗（自费，按当地供应与医生建议）：'
            + '；'.join(f"{v['name']}（{v['note']}）" for v in hits[:3]))


def _answer_vaccine(question, db, baby_id, baby_context=None):
    """回答疫苗相关问题：按月龄给「这一档要打的针」+ 下一针。

    口径：国家免疫规划（2025 版程序；2024-12-31 及以前出生按 2021 版，
    6 周岁按国疾控卫免发〔2024〕20 号衔接），排程本身不在本文件重抄一份。
    """
    ctx = baby_context or {}
    birthday = ctx.get('birthday') or ''
    age_months = ctx.get('age_months')
    schedule = _immunization_schedule(birthday or None)

    age = None
    try:
        if age_months is not None:
            age = int(age_months)
    except (TypeError, ValueError):
        age = None

    lines = ["[疫苗] 疫苗接种提醒："]
    if schedule and age is not None:
        due = [v for v in schedule if int(v.get('months', -1)) == age]
        if due:
            lines.append(f"满 {age} 月龄这一档（免疫规划、免费）：")
            lines += [f"· {v['name']} 第 {v['dose']} 剂（{v.get('note') or '按时接种'}）"
                      for v in due]
        else:
            lines.append(f"{age} 月龄没有免疫规划的固定针次。")
        nxt = None
        for v in schedule:
            m = int(v.get('months', -1))
            if m > age and (nxt is None or m < int(nxt.get('months', 999))):
                nxt = v
        if nxt is not None:
            lines.append(f"下一针：满 {nxt['months']} 月龄 · {nxt['name']} 第 {nxt['dose']} 剂"
                         f"（{nxt.get('note') or '按时接种'}）")
        else:
            lines.append("免疫规划的固定针次已经排完；之后的接种按当地疾控通知（如流感疫苗每年一针）。")
        paid = _paid_vaccine_hint(age, birthday)
        if paid:
            lines.append(paid)
    else:
        # 月龄未知：不给具体针次（编一个就是错的），只说明到哪查。
        lines.append("宝宝月龄还没填，具体到该打哪一针，请在「疫苗」页按出生日期生成接种计划。")

    lines += [
        "",
        "通用提醒：",
        "1. 接种前确认宝宝没有发热、急性病或正在腹泻，近期用过免疫球蛋白要告知医生",
        "2. 接种后留观 30 分钟再离开",
        "3. 接种当天避免洗澡搓揉针眼，发热多在 1~2 天内自行缓解",
        "4. 每次接种后把日期、批号记进「疫苗」页，入托入学要用",
        "",
        "具体接种安排以当地疾控与接种门诊通知为准。",
    ]
    return "\n".join(lines)


def _answer_milestone(question, db, baby_id, baby_context=None):
    """回答发育里程碑问题（一张 CDC/AAP 2022 检查点表，按「有没有可套用的检查点」分四种答法）。

    ⚠ 第四十七轮：判断依据从「有没有月龄」改成「有没有可套用的检查点」。
    旧实现只有两句 if：`milestones` 非空就答该档，否则一律落进「列全表」分支 ——
    于是 6 岁、10 岁、15 岁的孩子问发育，拿到的是一份从「2 月龄 趴着时能把头抬起来」
    排到「60 月龄 能单脚跳」的**婴儿清单**，标题还写着「多数**同龄**宝宝能做到」：
    把 2 月龄的能力说成 10 岁孩子的同龄水平。这与第三十七轮落地的上限判断
    （milestone_for>71 月龄返回空，理由「宁可返回空，也不拿 5 岁的能力冒充 6 岁的
    『该会了』」）自相矛盾 —— 底层判了「无可套检查点」，上层又把整张表倒出来。
    同族病检查：四个消费方里 get_milestone_suggestions（返回 None）与
    milestone_for（返回 (None, [])）都守住了上限，只有本函数漏了。
    """
    age_months = baby_context['age_months'] if baby_context else None

    if age_months is not None:
        bucket, milestones = milestone_for(age_months)
        if milestones:
            head = (f"本月（{age_months}月龄）" if bucket == age_months
                    else f"最近检查点是 {bucket} 月龄，")
            return (
                f"[发育] {age_months}月龄发育要点：\n"
                f"{head}多数宝宝能做到：{'、'.join(milestones)}\n\n"
                f"[提示] 每个宝宝发育速度不同，仅供参考。\n"
                f"如发育明显落后，建议咨询儿科医生评估。"
            )
        # 有月龄但套不到检查点，两种情形分开答，都不倒整表：
        #   ① 超过 CDC 清单覆盖（>71 月龄）——清单本身到 5 岁为止，没有 6 岁以后的条目；
        #   ② 不满最早检查点（<2 月龄）——条目还没到，比对了就是凭空判落后。
        if age_months > MILESTONE_APPLY_UNTIL:
            return (
                f"[发育] {age_months}月龄：CDC/AAP《Learn the Signs. Act Early.》(2022) 的"
                f"发育检查点只排到 {MILESTONE_MAX_MONTHS} 月龄（5 岁），没有 6 岁以后的条目。\n"
                "6 岁以后看发育走学龄儿童的儿保/入学体检（语言与学习、社交、"
                "大运动与精细动作协调），不拿 5 岁前的清单当「该会了」。\n\n"
                "[提示] 如发现已经会的能力退步、或明显落后于同龄，建议咨询儿科或儿童保健科。"
            )
        return (
            f"[发育] {age_months}月龄：最早的检查点是 2 月龄，"
            "现在还没有可对照的条目，本月不做里程碑比对。\n"
            "这个阶段的重点是按需喂养、清醒时多趴、多和宝宝说话对视。\n\n"
            "[提示] 如发现吃奶无力、对强光或大声没有反应，建议尽快就医。"
        )

    # 月龄未知（宝宝没填生日 / 调用方没给上下文）时给整张参考表。
    # 同一张 CDC 检查点表直接拼，不再手写第二份（旧手写版把「坐稳」放在 4-6 月龄、
    # 「扶站」放在 7-9 月龄，还留着 CDC 2022 已删除的「爬行」）。
    # 标题不能写「多数同龄宝宝能做到」：连月龄都不知道，谈不上「同龄」；
    # 改用 CDC 原文口径「75% 儿童能完成」。
    tips = ["[发育] 发育里程碑（CDC/AAP 2022 检查点，75% 儿童能完成）："]
    tips += [f"{m} 月龄：{'、'.join(MILESTONES[m])}" for m in MILESTONE_MONTHS]
    tips += ["", "如果宝宝发育明显落后，建议咨询儿科医生评估。"]
    return "\n".join(tips)


def _fever_urgent_lines(age_months):
    """发烧的「必须就医」线：按月龄分档，阈值直接取 `blueprints/health.py::_URGENT_RULES`
    （唯一真值源，不在这里重抄一份数字）。

    依据：AAP《Evaluation and Management of Febrile Infants Aged 8–60 Days》(2021)、
    NICE NG143《Fever in under 5s: assessment and initial management》(2019, 2021 更新)、
    《中国 0 至 5 岁儿童病因不明急性发热诊断和处理若干问题循证指南（2016）》：
    ≤28 天 ≥38.0°C 属高危、29–90 天 ≥38.0°C 需评估（即 3 月龄以下不必等 39）、
    3–6 月龄 ≥39.0°C 当日就医；6 月龄以上发热本身不是急诊指征，看精神状态与伴随症状。
    第五十六轮前这里是一条对所有月龄都一样的「3 月龄以下 ≥38.0」：3 月龄家长看不到
    「≥39.0 也要去」这一档，4 岁家长看到的是与自己无关的婴儿标准，等于两边都少一句。
    """
    red = "抽搐、呼吸急促、精神萎靡、拒食、尿量明显减少、皮疹压不褪色"
    try:
        from blueprints.health import _URGENT_RULES as _rules
        t_infant = next(r[2] for r in _rules if r[0] == 0)     # 3 月龄以下
        t_young = next(r[2] for r in _rules if r[0] == 90)     # 3–6 月龄
    except Exception:  # noqa: BLE001 —— 读不到就退回指南里的同一组数字，绝不放宽
        t_infant, t_young = 38.0, 39.0

    try:
        age = int(age_months) if age_months is not None else None
    except (TypeError, ValueError):
        age = None

    if age is None:
        return [f"立即就医：3 月龄以下体温 ≥{t_infant:.1f}°C、3~6 月龄 ≥{t_young:.1f}°C；"
                f"任何月龄出现{red}都属急诊指征",
                "6 月龄以上：发热高低不是就医标准，精神好、能吃能玩可先观察并按体重用药"]
    if age < 3:
        return [f"立即就医：3 月龄以下体温 ≥{t_infant:.1f}°C 就要去医院，不必等到更高；"
                f"另外{red}任一出现都立即就医"]
    if age < 6:
        return [f"立即就医：3~6 月龄体温 ≥{t_young:.1f}°C 建议当日就医评估；"
                f"3 月龄以下才用 ≥{t_infant:.1f}°C 这条，宝宝已 {age} 月龄不适用",
                f"任何月龄出现{red}都立即就医"]
    return [f"6 月龄以上（宝宝 {age} 月龄）：发热到多少度不是就医标准，看精神状态——"
            "精神好、能吃能玩、退热后恢复如常可先居家观察并按体重用药",
            f"出现{red}、或发热超过 3 天不退、反复高热，立即就医"]


HEALTH_ADVICE = [
    {'kw': ['发烧', '发热', '烧到', '体温高'], 'title': '发烧护理', 'dynamic': 'fever', 'lines': [
        # 依据《中国 0 至 5 岁儿童病因不明急性发热诊断和处理若干问题循证指南（2016）》
        # 与 AAP / NICE NG143：退热药的指征是「孩子不舒服」，不是一个固定体温；
        # 物理降温（温水擦浴、酒精擦浴、冰敷）不推荐——降温短暂，反而增加寒战、
        # 鸡皮疙瘩和哭闹。原实现写「38.5°C 以下优先物理降温：温水擦浴」，
        # 与指南正好相反，等于教家长做无效且让孩子更难受的事。
        "看精神状态比看体温数字更重要：精神好、能玩能吃，38.5°C 也可以先不吃退热药",
        "明显不舒服（烦躁、哭闹、睡不安）时按体重用退热药、遵医嘱；两种退热药不推荐交替或联合使用",
        "不推荐温水擦浴、酒精擦浴、冰敷退热：降温短暂，还会增加寒战和不适",
    ]},
    {'kw': ['咳嗽', '咳痰'], 'title': '咳嗽护理', 'lines': [
        "保持室内湿度 50%~60%，多喂温水稀释痰液",
        "1 岁以上可睡前少量蜂蜜缓解夜咳（1 岁内禁用蜂蜜）",
        "避免烟雾、粉尘等刺激",
        "咳嗽伴喘息、呼吸急促或超过 1 周，请就医评估",
    ]},
    {'kw': ['鼻塞', '流鼻涕', '鼻涕', '感冒'], 'title': '感冒/鼻塞护理', 'lines': [
        "可用生理盐水滴鼻或喷雾缓解鼻塞，吸鼻器清理分泌物",
        "抬高头部（小婴儿整体垫高床垫一头）有助呼吸顺畅",
        "少量多次喂水/奶，保证休息",
        "伴持续高热、呼吸急促、拒奶、精神萎靡，请就医",
    ]},
    {'kw': ['拉肚子', '腹泻', '稀便', '大便稀'], 'title': '腹泻护理', 'lines': [
        "预防脱水是关键：继续喂养，可遵医嘱使用口服补液盐",
        "注意臀部护理，每次便后温水清洗、涂护臀膏防红臀",
        "记录大便次数、性状和尿量，就医时提供给医生",
        "出现血便、持续水样便、尿量明显减少、精神差，请立即就医",
    ]},
    {'kw': ['便秘', '排便困难', '几天没拉'], 'title': '便秘护理', 'lines': [
        "已加辅食的宝宝可增加水分和蔬果泥（西梅、梨等）",
        "可做腹部顺时针按摩，鼓励多活动",
        "纯母乳宝宝偶尔几天不拉但精神好、便软，多为攒肚无需担心",
        "伴呕吐、腹胀、大便带血或持续超过 1 周，请就医",
    ]},
    {'kw': ['湿疹', '红疹', '皮疹', '过敏'], 'title': '过敏/湿疹护理', 'lines': [
        "保湿是湿疹护理的基础：每天多次足量涂抹婴儿保湿霜",
        "温水短时间洗澡，避免过热和碱性沐浴露",
        "留意并回避可疑过敏原（食物、尘螨、宠物毛屑等）",
        "疑似食物过敏建议记录饮食日记，必要时就医做过敏原检测",
    ]},
    # 黄疸按年龄分两段：新生儿黄疸（0~3 月龄，含母乳性黄疸到 12 周）与
    # 「大孩子皮肤/眼白发黄」（≥4 月龄，那是肝病/溶血等病理信号，不是生理性黄疸）。
    # 旧实现一条到底：3 岁孩子问黄疸，得到的是「多吃多排有助退黄、出生 2 周后仍明显要测胆红素」，
    # 等于把新生儿生理性黄疸的观察法用在了需要查肝功能的症状上。
    {'kw': ['黄疸'], 'title': '黄疸观察（新生儿期）', 'min_months': 0, 'max_months': 3, 'lines': [
        "多吃多排有助退黄，保证足量喂养",
        "自然光线下观察皮肤黄染范围，记录变化",
        "生后 24 小时内出现、蔓延到手心脚心、伴嗜睡拒奶，请立即就医",
        "出生 2 周后黄疸仍明显（早产儿 4 周），建议就医测胆红素",
    ]},
    {'kw': ['黄疸'], 'title': '皮肤/眼白发黄（4 月龄以上）', 'min_months': 4, 'lines': [
        "满 3 个月以后才出现皮肤或眼白发黄，不是新生儿黄疸，多晒太阳和喂糖水都不解决",
        "需要查肝胆和血液原因：一般先查肝功能、胆红素和血常规",
        "伴尿色深黄、大便发白、乏力或发热，请当天就医",
        "不要自行喂中成药或葡萄糖水退黄，也不要停辅食来「清淡饮食」",
    ]},
    # 吐奶/拍嗝是婴儿期问题：溢奶多在 6~12 月龄随坐立与辅食添加减轻，1 岁后不应再常规拍嗝。
    # 旧实现不分月龄，5 岁孩子问「吐奶」也回「喂奶后竖抱拍嗝 10~15 分钟」。
    {'kw': ['吐奶', '溢奶', '拍嗝', '打嗝'], 'title': '吐奶/拍嗝（1 岁内）',
     'min_months': 0, 'max_months': 12, 'lines': [
        "喂奶后竖抱拍嗝 10~15 分钟，从下往上轻拍背部",
        "喂奶后 30 分钟内避免平躺和大动作，可右侧卧或斜坡卧",
        "少量多次喂养，避免过度喂养和吸入空气",
        "喷射性呕吐、吐出黄绿色液体、伴体重不增，请就医",
    ]},
    {'kw': ['吐奶', '溢奶', '呕吐'], 'title': '呕吐（1 岁以上）', 'min_months': 13, 'lines': [
        "呕吐后先少量多次补液：口服补液盐或温水，每 10~15 分钟一小口，别一次灌一大杯",
        "看尿量和精神：6~8 小时没有小便、哭时没眼泪、精神差，提示可能脱水，请就医",
        "吐出黄绿色或带血、喷射性呕吐、伴持续腹痛或发热，请尽快就医",
        "1 岁后偶尔吐一次多是吃太快或受凉；每次都吐或体重不增，需要儿科评估",
    ]},
    # 肠绞痛是 2 周~3/4 月龄的现象（AAP：多在 3~4 月龄自行缓解），单独成条并设上界；
    # 「哭闹」本身全年龄都有，但原先把肠绞痛的说法混在里面，4 岁孩子哭闹也会读到「飞机抱」。
    {'kw': ['肠绞痛'], 'title': '肠绞痛（多在 3~4 月龄缓解）', 'min_months': 0, 'max_months': 6, 'lines': [
        "肠绞痛多在生后 2~6 周出现，3~4 月龄大多自行缓解（AAP）",
        "发作时用飞机抱、白噪音、包裹和轻拍安抚；可顺时针揉肚子、做排气操",
        "不要在哭闹时反复加喂，容易吞进更多空气、越吃越胀",
        "伴呕吐、血便、发热或体重不增，请就医（需排除肠套叠等）",
    ]},
    {'kw': ['哭闹', '夜哭'], 'title': '哭闹安抚', 'lines': [
        "先排查：饿、困、尿布、过冷过热、衣物线头缠住手指脚趾",
        "出牙、分离焦虑、白天过度刺激都可能是哭闹原因，按月龄找诱因",
        "保持作息规律，避免睡前过度刺激",
        "哭声尖锐、持续尖叫安抚无效、伴发热呕吐或腹部摸到包块，请立即就医",
    ]},
    {'kw': ['维生素d', '补钙', '鱼肝油', '缺钙'], 'title': '维生素 D / 钙补充', 'lines': [
        "纯母乳/混合喂养宝宝出生后数日起每天补充维生素 D 400 IU；1 岁后可继续 400 IU"
        "（中国营养学会 DRIs 2023：0~64 岁 10µg/天）",
        "配方奶喂养且奶量达标的宝宝，一般无需额外补钙",
        "不推荐靠晒太阳补维生素 D：6 月龄以下避免阳光直射，外出用遮阳（AAP）；按医嘱每天补充 400 IU",
        "是否补钙请遵医嘱，不建议自行大量补充",
    ]},
]


def _health_item_applies(item, age_months):
    """HEALTH_ADVICE 条目是否适用于该月龄（min_months / max_months，闭区间，整月龄）。

    第五十四轮：原表没有任何月龄条件，黄疸（新生儿期）、吐奶/拍嗝（婴儿期）、
    肠绞痛（2 周~4 月龄）的条目对任何年龄都照答 —— 5 岁孩子问「吐奶」拿到的是
    「喂奶后竖抱拍嗝 10~15 分钟」。判定惯例与 guidance_data.RED_FLAGS 的 min_months 一致：
    未声明的边界不限制；月龄未知（没填生日）时放行，由调用方补一句「按 X 的口径」提示。
    """
    try:
        age = int(age_months)
    except (TypeError, ValueError):
        return True
    lo = item.get('min_months')
    hi = item.get('max_months')
    if lo is not None and age < lo:
        return False
    if hi is not None and age > hi:
        return False
    return True


def health_age_span(item):
    """条目适用的月龄范围文案；全年龄条目返回 None。"""
    lo = item.get('min_months')
    hi = item.get('max_months')
    if lo is None and hi is None:
        return None
    if lo is None:
        return f"0~{hi} 月龄"
    if hi is None:
        return f"{lo} 月龄以上"
    return f"{lo}~{hi} 月龄"


def _answer_health(question, db, baby_id, baby_context=None):
    """回答健康相关问题（按症状细分 + 月龄门槛）"""
    q = question.lower()
    age_months = (baby_context or {}).get('age_months')
    skipped = []
    for item in HEALTH_ADVICE:
        if not any(kw in q for kw in item['kw']):
            continue
        if not _health_item_applies(item, age_months):
            # 关键词命中但月龄不在条目范围（例：40 月龄问「肠绞痛」）：
            # 既不硬套婴幼儿口径，也不装作没听懂 —— 记下来，落到通用提示里说明范围。
            skipped.append(item)
            continue
        lines = list(item['lines'])
        if item.get('dynamic') == 'fever':
            lines += _fever_urgent_lines(age_months)
        body = "[健康] " + item['title'] + "：\n" + "\n".join(lines)
        span = health_age_span(item)
        if span and age_months is None:
            body += (f"\n\n[提示] 宝宝月龄未填写，本条按 {span} 的口径给出；"
                     "如果宝宝不在这范围，请告诉我月龄。")
        return body + "\n\n[!] 以上建议仅供参考，不能替代医疗诊断；症状持续或加重请及时就医。"

    tips = [
        "[!] 健康提示：",
        "1. 注意观察宝宝精神状态",
        "2. 记录症状出现时间和变化",
        "3. 3 月龄以下发烧 ≥38.0°C、3~6 月龄 ≥39.0°C，或发烧伴抽搐/呼吸急促/精神差，请立即就医",
        "4. 呼吸困难、持续哭闹需立即就医",
    ]
    if skipped:
        _it = skipped[0]
        tips += ["",
                 f"[提示] 「{_it['title']}」这条只适用于 {health_age_span(_it)}；"
                 f"宝宝已 {int(age_months)} 月龄，症状在该年龄段的常见原因不同，建议按该年龄段就医评估。"]
    tips += [
        "",
        "[!] 我的建议仅供参考，不能替代医疗诊断。如有异常请及时就医。"
    ]
    return "\n".join(tips)


def _answer_diaper(question, db, baby_id, baby_context=None):
    """回答尿布/如厕相关问题（结合近7天真实记录；红屁股/尿布疹给专项建议）

    第五十一轮：尿量必须按月龄给参照。家长问「尿够不够」时，只回「近7天含小便 X 次」
    是没法判读的 7 天累计 —— 新生儿尿量不足是脱水红旗，必须给 24 小时口径 + 该日龄阈值。
    口径与判定同源：`wet_diaper_floor()`（CDC 尿布日龄表，第 1 天 ≥1、第 2 天 ≥2、
    第 3 天 ≥3、第 4 天起 ≥6 片/天，适用到开始加辅食即 6 月龄）与
    `_window_counts()`（滚动 24h），与 `analyze_intake` 完全一致，不另写一套。
    """
    q = (question or '').lower()
    rash_mode = any(kw in q for kw in ['红屁股', '尿布疹', '红臀', '护臀', '屁股红'])
    age_days = growth_utils.calc_age_days((baby_context or {}).get('birthday') or '')

    lines = []
    if db and baby_id:
        try:
            week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
            rows = db.execute(
                'SELECT * FROM diaper_records WHERE baby_id = ? AND date(change_time) >= ? ORDER BY change_time DESC',
                (baby_id, week_ago)
            ).fetchall()
            records = [dict(r) for r in rows]
            if records:
                today = datetime.datetime.now().strftime('%Y-%m-%d')
                today_count = sum(1 for r in records if str(r.get('change_time', ''))[:10] == today)
                wet_rows = [r for r in records if (r.get('diaper_type') or '') in ('wet', 'both')]
                wet = len(wet_rows)
                dirty = sum(1 for r in records if (r.get('diaper_type') or '') in ('dirty', 'both'))
                lines.append(f"[数据] 近7天共记录更换 {len(records)} 次（今日 {today_count} 次），"
                             f"其中含小便 {wet} 次、大便 {dirty} 次")
                # 尿量：只看辅食前（<6 月龄）的湿尿布阈值，按当前日龄取，滚动 24h 计数
                wet_floor = wet_diaper_floor(age_days) if (age_days is not None and age_days < 180) else None
                if wet_floor is not None:
                    if wet_rows:
                        wet0, _ = _window_counts(wet_rows, 'change_time')
                        if wet0 >= wet_floor:
                            lines.append(f"[数据] 最近 24 小时湿尿布 {wet0} 片，达到每天≥{wet_floor} 片的参考"
                                         f"（CDC 尿布日龄表，出生第 {day_of_life(age_days)} 天档）")
                        else:
                            lines += [
                                f"[!] 最近 24 小时湿尿布 {wet0} 片，低于该日龄每天≥{wet_floor} 片的参考"
                                f"（CDC 尿布日龄表：第 1 天≥1、第 2 天≥2、第 3 天≥3、第 4 天起≥6）。",
                                "尿量是判断「吃到没吃到」最客观的指标，请同时看：精神是否差、"
                                "口唇与口腔黏膜是否干、前囟是否凹陷、尿色是否深黄；"
                                "若有 6 小时以上无小便，或合并以上任一项，请尽快就医。",
                                "如果这 24 小时有漏记，请以实际尿量为准；只记大便不记小便的家庭，"
                                "在这里是看不出尿量的。",
                            ]
                    else:
                        lines.append("近 7 天没有「小便」记录（只有大便或未记）：无法判断尿量。"
                                     "新生儿期建议每次更换都标一下小便/大便，尿量是最硬的摄入证据。")
                lines.append(f"最近一次更换：{str(records[0].get('change_time', ''))[:16]}")
                skin = next((r.get('skin_condition') for r in records if r.get('skin_condition')), None)
                if skin:
                    lines.append(f"近期皮肤状况记录：{skin}")
            else:
                lines.append("近7天暂无更换记录，建议在首页及时记录，便于观察排便规律和尿布疹风险")
        except Exception as e:
            logger.warning('查询尿布记录失败: %s: %s', type(e).__name__, str(e)[:200])

    if rash_mode:
        lines += [
            "",
            "[尿布] 红屁股（尿布疹）护理：",
            "1. 勤更换：大便后立即更换，其余每2-3小时检查一次",
            "2. 温水清洗，软布轻拍晾干（避免用力擦拭）",
            "3. 每次清洁后厚涂含氧化锌的护臀膏隔离",
            "4. 每天安排几次不穿尿布的「晾屁股」时间",
            "5. 避免湿巾用力擦和爽身粉（结块反而刺激皮肤）",
            "",
            "[!] 若出现破皮、渗液、水疱，或皮疹扩散到腹股沟以外、持续3天无好转，请就医"
            "（可能合并真菌感染，需要抗真菌药膏）。",
        ]
        return "\n".join(lines)

    # 第五十四轮：≥2 岁早已不是「每 2-3 小时查一次尿布」的阶段（如厕训练期）。
    # 旧实现对 3 岁、5 岁的孩子照样给婴儿期的尿布护理节奏。
    _am = None
    try:
        _am = int((baby_context or {}).get('age_months'))
    except (TypeError, ValueError):
        _am = None
    if _am is not None and _am >= 24:
        lines += [
            "",
            "[尿布] 如厕训练期（2 岁以上）的看护建议：",
            "1. 白天可穿训练裤，在喝水后 30~60 分钟、睡醒后、饭后带去坐马桶，别按钟点硬把",
            "2. 看准备信号再开始：能自己走稳、尿布湿了会不舒服、能听懂并执行简单指令、会自己脱裤子",
            "3. 5 岁前夜里尿床都常见：不叫醒把尿、不责备，睡前 1 小时少喝水即可",
            "4. 便秘会加重憋便和尿床，蔬菜水果和喝水量要够",
            "",
            "如出现尿痛、尿频、尿线细、反复尿路感染，或已会白天控制又突然倒退超过 1 个月，请就医。",
        ]
        return "\n".join(lines)

    lines += [
        "",
        "[尿布] 尿布护理建议：",
        "1. 每2-3小时检查一次尿布",
        "2. 排便后及时更换，预防红屁股",
        "3. 清洁后晾干再穿新尿布",
        "4. 可适当使用护臀膏",
        "",
        "如出现严重红屁股或皮疹持续不消退，请咨询医生。",
    ]
    return "\n".join(lines)


def _answer_vaccine_records(question, db, baby_id, baby_context=None):
    """回答疫苗记录相关问题（优先已到期/即将接种，其次近期已完成）"""
    if not db or not baby_id:
        return "请先在应用中添加宝宝并选择宝宝，我就能帮你查询疫苗接种安排了。"
    try:
        today = datetime.datetime.now().strftime('%Y-%m-%d')
        # 疫苗数据可能散在两张表（vaccines 是早期表，写入只进 vaccine_details），
        # 合并口径统一在 vaccine_utils —— 只读老表的话，用户新接种的疫苗这里看不到。
        records = vaccine_utils.merged_vaccinations(db, baby_id)
        pending = [v for v in records if (v.get('status') or '') == 'pending']

        def _scheduled_day(v):
            return str(v.get('scheduled_date') or '')[:10]

        due = sorted(
            [v for v in pending if _scheduled_day(v) and _scheduled_day(v) < today],
            key=lambda v: str(v.get('scheduled_date') or ''),
        )[:5]
        upcoming = sorted(
            [v for v in pending if _scheduled_day(v) and _scheduled_day(v) >= today],
            key=lambda v: str(v.get('scheduled_date') or ''),
        )[:5]
        done = [v for v in records if (v.get('status') or '') == 'completed'][:5]
        if not due and not upcoming and not done:
            return "暂无疫苗接种记录。您可以在健康记录中添加疫苗接种信息。"

        lines = ["[疫苗] 疫苗接种情况："]

        def _dose_suffix(v):
            d = v.get('dose_number')
            return f"第{d}剂" if d else ""

        if due:
            lines += ["", "[!] 已到期待种（请尽快安排）："]
            for row in due:
                v = dict(row)
                lines.append(f"• {v.get('vaccine_name', '')}{_dose_suffix(v)} - 应种日期 {v.get('scheduled_date', '') or '待定'}")
        if upcoming:
            lines += ["", "即将接种："]
            for row in upcoming[:3]:
                v = dict(row)
                vtype = "（自费）" if (v.get('vaccine_type') or '') == 'paid' else ""
                lines.append(f"• {v.get('vaccine_name', '')}{_dose_suffix(v)}{vtype} - {v.get('scheduled_date', '') or '待定'}")
        if done:
            lines += ["", "近期已完成："]
            for row in done[:3]:
                v = dict(row)
                when = v.get('actual_date') or v.get('scheduled_date') or ''
                lines.append(f"[完成] {v.get('vaccine_name', '')}{_dose_suffix(v)} - {when}")
        return "\n".join(lines)
    except Exception as e:
        logger.warning('查询疫苗记录失败: %s: %s', type(e).__name__, str(e)[:200])
        return "查询疫苗记录时出现问题，请稍后再试。"


def _answer_query_feeding(db, baby_id, baby_context=None):
    """查询喂养记录（点击查询）"""
    if not db or not baby_id:
        return "请先在应用中添加宝宝并选择宝宝，我就能帮你查询喂养记录了。"
    try:
        name = (baby_context or {}).get('name', '宝宝')
        week_ago = (datetime.datetime.now() - datetime.timedelta(days=7)).strftime('%Y-%m-%d')
        rows = db.execute(
            'SELECT * FROM feeding_records WHERE baby_id = ? AND date(start_time) >= ? ORDER BY start_time DESC LIMIT 50',
            (baby_id, week_ago)
        ).fetchall()
        records = [dict(r) for r in rows]
        if not records:
            return (f"近7天还没有{name}的喂养记录。\n\n"
                    "提示：在首页点击\"喂奶\"即可快速记录，记录后我可以帮你分析喂养规律。")

        today = datetime.datetime.now().strftime('%Y-%m-%d')
        today_records = [r for r in records if str(r.get('start_time', ''))[:10] == today]
        # 🔴 文案写的是「总奶量 ml」，只能算按毫升记录的类型；
        #    solid 的 amount 是克，算进来会让 AI 拿着虚高的奶量下结论。
        milk_rows = [r for r in records if (r.get('feeding_type') or '') in MILK_FEEDING_TYPES]
        measured_milk = [r for r in milk_rows if (r.get('amount') or 0) > 0]
        unmeasured_milk = len(milk_rows) - len(measured_milk)
        amounts = [r.get('amount') or 0 for r in measured_milk]
        total = sum(amounts)
        avg = total / len(amounts) if amounts else 0
        # 日均的分母用「有记录的天数」：只记 2 天的宝宝按 /7 会被报成"吃得很少"
        _q_feed_total, _q_feed_days = _sum_by_active_day(records, lambda r: 1, _feed_day)
        _q_note = f"（按 {_q_feed_days} 天有记录统计）" if 0 < _q_feed_days < 7 else ""

        lines = [f"[数据] {name}的喂养情况：", f"今天已喂养 {len(today_records)} 次",
                 f"近7天共 {len(records)} 次，日均 {_q_feed_total / _q_feed_days:.1f} 次{_q_note}" if _q_feed_days else f"近7天共 {len(records)} 次"]
        if total > 0:
            _unm_note = (f"；另有 {unmeasured_milk} 次奶类/亲喂未记量，未计入，实际摄入可能更高"
                         if unmeasured_milk else "")
            lines.append(f"近7天有 {len(amounts)} 次记了毫升数，合计约 {total:.0f}ml，"
                         f"平均每次（已记量）约 {avg:.0f}ml{_unm_note}")
        elif unmeasured_milk:
            lines.append(f"近7天有 {unmeasured_milk} 次奶类/亲喂未记量，无法换算 ml 总量"
                         "（纯母乳按需哺喂，不按毫升数评估）")
        lines.append("")
        lines.append("最近记录：")
        for r in records[:5]:
            t = str(r.get('start_time', ''))[:16]
            a = r.get('amount')
            amount_str = f"，{a:.0f}ml" if a else ""
            lines.append(f"• {t}{amount_str}")
        return "\n".join(lines)
    except Exception as e:
        logger.warning('查询喂养记录失败: %s: %s', type(e).__name__, str(e)[:200])
        return "查询喂养记录时出现问题，请稍后再试。"


def _answer_query_sleep(db, baby_id, baby_context=None):
    """查询睡眠记录（点击查询）"""
    if not db or not baby_id:
        return "请先在应用中添加宝宝并选择宝宝，我就能帮你查询睡眠记录了。"
    try:
        from sleep_utils import sleep_window

        name = (baby_context or {}).get('name', '宝宝')
        # 近 7 个睡眠日（含今天、不含明天），与 _answer_sleep / analyze_sleep 同窗口
        week_ago, tomorrow = sleep_window(7)
        rows = db.execute(
            f'SELECT * FROM sleep_records WHERE baby_id = ? AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ? ORDER BY start_time DESC LIMIT 50',
            (baby_id, week_ago, tomorrow)
        ).fetchall()
        records = [dict(r) for r in rows]
        if not records:
            return (f"近7天还没有{name}的睡眠记录。\n\n"
                    "提示：在首页点击\"睡眠\"即可快速记录。")

        total_minutes = sum(r.get('duration_minutes') or 0 for r in records)
        _q_days = len({_sleep_wake_day(r) for r in records if _sleep_wake_day(r)})
        _q_note = f"（按 {_q_days} 天有记录统计）" if 0 < _q_days < 7 else ""
        lines = [f"[数据] {name}的睡眠情况：",
                 f"近7天共 {len(records)} 次睡眠记录，日均 {total_minutes / _q_days / 60:.1f} 小时{_q_note}" if _q_days else f"近7天共 {len(records)} 次睡眠记录",
                 "", "最近记录："]
        for r in records[:5]:
            t = str(r.get('start_time', ''))[:16]
            d = r.get('duration_minutes') or 0
            dur = f"，{d // 60}小时{d % 60:02d}分" if d else ""
            lines.append(f"• {t}{dur}")
        return "\n".join(lines)
    except Exception as e:
        logger.warning('查询睡眠记录失败: %s: %s', type(e).__name__, str(e)[:200])
        return "查询睡眠记录时出现问题，请稍后再试。"


def _answer_query_growth(db, baby_id, baby_context=None):
    """查询最新生长数据（点击查询）"""
    if not db or not baby_id:
        return "请先在应用中添加宝宝并选择宝宝，我就能帮你查询生长数据了。"
    try:
        record = db.execute(
            'SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1',
            (baby_id,)
        ).fetchone()
        if record is None:
            return "暂无生长记录。建议在\"成长\"页定期记录身高体重，便于追踪发育趋势。"

        rec = dict(record)
        ctx = baby_context or {}
        eval_days, corrected = _growth_eval_days(ctx.get('birthday'), ctx.get('due_date'), rec.get('record_date'))
        age_desc = _age_desc(eval_days, corrected) if eval_days is not None else f"{ctx.get('age_months') or 0}月龄"
        lines = [f"[数据] 最近一次生长记录（{rec.get('record_date', '')}，{age_desc}）："]
        for label, metric, unit in (('体重', 'weight', 'kg'), ('身高', 'height', 'cm'), ('头围', 'head_circumference', 'cm')):
            v = rec.get(metric)
            if not v:
                continue
            info = _band_info(v, metric, db, ctx.get('gender'), eval_days)
            if info:
                ref, band, verdict = info
                lines.append(f"• {label} {v}{unit}（参考中位 {ref.get('p50')}{unit}，{verdict}，{band}）")
            else:
                lines.append(f"• {label} {v}{unit}")
        return "\n".join(lines)
    except Exception as e:
        logger.warning('查询生长数据失败: %s: %s', type(e).__name__, str(e)[:200])
        return "查询生长数据时出现问题，请稍后再试。"


def _answer_head_circumference(question, db, baby_id, baby_context=None):
    """回答头围相关问题（WHO 百分位评估）"""
    if db and baby_id:
        records = db.execute('SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1', (baby_id,)).fetchone()
        if records and records['head_circumference']:
            hc = float(records['head_circumference'])
            ctx = baby_context or {}
            eval_days, corrected = _growth_eval_days(ctx.get('birthday'), ctx.get('due_date'), records['record_date'])
            age_desc = _age_desc(eval_days, corrected) if eval_days is not None else f"{ctx.get('age_months', '?')}月龄"
            info = _band_info(hc, 'head_circumference', db, ctx.get('gender'), eval_days)
            if info:
                ref, band, verdict = info
                tip = _BAND_TEXT.get(band, (verdict, ''))[1]
                return (
                    f"宝宝当前头围为 {hc}cm（{age_desc}）。\n"
                    f"WHO 同龄参考中位数约 {ref.get('p50')}cm，评估：{verdict}（{band}）。"
                    + (f"\n[提示] {tip}" if tip else "")
                    + "\n\n[提示] 头围反映大脑发育情况，重点看曲线趋势是否平稳。\n"
                    "如增长突然过快或过慢、或持续超出参考范围，请咨询医生。"
                )
            return (
                f"宝宝当前头围为 {hc}cm。\n\n"
                f"[提示] 头围反映大脑发育情况。\n"
                f"建议定期测量，如有异常（增长过快或过慢）请咨询医生。"
            )

    return "头围是衡量大脑发育的指标之一。建议定期测量并记录。"


def _answer_bmi(question, db, baby_id, baby_context=None):
    """回答BMI相关问题（WHO 百分位评估）"""
    if db and baby_id:
        records = db.execute('SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1', (baby_id,)).fetchone()
        if records and records['weight'] and records['height']:
            weight = float(records['weight'])
            height_cm = float(records['height'])
            bmi = weight / (height_cm / 100) ** 2
            ctx = baby_context or {}
            eval_days, corrected = _growth_eval_days(ctx.get('birthday'), ctx.get('due_date'), records['record_date'])
            age_desc = _age_desc(eval_days, corrected) if eval_days is not None else f"{ctx.get('age_months', '?')}月龄"
            head = f"宝宝当前BMI为 {bmi:.1f}（体重{weight}kg，身高{height_cm}cm，{age_desc}）"
            info = _band_info(bmi, 'bmi', db, ctx.get('gender'), eval_days)
            if info:
                ref, band, verdict = info
                tip = _BAND_TEXT.get(band, (verdict, ''))[1]
                return (
                    f"{head}\n"
                    f"WHO 同龄 BMI 参考中位数约 {ref.get('p50')}，评估：{verdict}（{band}）。"
                    + (f"\n[提示] {tip}" if tip else "")
                    + "\n\n[!] BMI 供参考，如有超重/消瘦担忧建议咨询儿科医生做专业评估。"
                )
            return (
                f"{head}\n\n"
                f"[提示] BMI需要结合年龄和性别评估。\n"
                f"如有疑问，建议咨询儿科医生进行专业评估。"
            )

    return "BMI需要身高和体重数据才能计算。请先在生长记录中记录最新数据。"


def _answer_age(baby_context=None):
    """回答月龄相关问题（真实天数 + 早产儿矫正月龄）"""
    if not baby_context:
        return "请先在应用中添加宝宝信息，我可以帮您计算月龄。"
    birthday = baby_context.get('birthday', '')
    days = growth_utils.calc_age_days(birthday)
    exact_months, _ = growth_utils.corrected_age_months(birthday, None)
    lines = []
    if days is not None:
        lines.append(f"宝宝现在约 {exact_months} 个月大（已出生 {days} 天）。")
    else:
        lines.append(f"宝宝现在 {baby_context.get('age_months', '?')} 个月大。")
    due = baby_context.get('due_date')
    if due:
        corrected_months, is_corr = growth_utils.corrected_age_months(birthday, due)
        if is_corr:
            lines.append(f"按预产期（{due}）计算的矫正月龄约 {corrected_months} 个月（早产儿常用矫正月龄评估，一般参考到 2 岁）。")
    lines.append(f"出生日期：{birthday}")
    return "\n".join(lines)


def _answer_intro():
    """自我介绍"""
    return (
        "[介绍] 你好！我是育儿宝 AI 助手，可以帮你：\n\n"
        "[数据] 分析宝宝的生长发育数据\n"
        "[喂养] 提供喂养和睡眠建议\n"
        "[辅食] 指导辅食添加\n"
        "[疫苗] 解答疫苗接种疑问\n"
        "[发育] 评估发育里程碑\n"
        "[!] 提供健康护理建议\n\n"
        "你可以直接问我任何育儿问题，比如：\n"
        "• \"宝宝体重正常吗？\"\n"
        "• \"6个月宝宝该添加什么辅食？\"\n"
        "• \"宝宝睡眠不好怎么办？\"\n\n"
        "当前模式：本地规则引擎（无需联网）\n"
        "[!] 我的建议仅供参考，具体情况请咨询专业医生。"
    )


def _answer_general(question, baby_context=None):
    """通用回答"""
    ctx = ""
    if baby_context:
        ctx = f"\n\n[数据] 当前宝宝数据：{baby_context.get('name', '宝宝')}，{baby_context.get('age_months', '?')}个月"
    return (
        "感谢你的提问！我可以帮你解答以下方面的问题：\n\n"
        "• 体重身高发育评估\n"
        "• 喂养和奶量建议\n"
        "• 睡眠问题指导\n"
        "• 辅食添加指南\n"
        "• 疫苗接种提醒\n"
        "• 发育里程碑评估\n"
        "• 健康护理建议\n\n"
        f"你可以点击下方的快捷问题，或直接输入你的问题。{ctx}"
    )


# ==================== LLM 调用层 ====================
# 支持：Ollama 本地 / 厂商 API（OpenAI 兼容）
# 灵感来源：DeepSeek Harness Provider Profile 模式 + 健康档案项目 ai-provider.ts

# 内置厂商模板（2025 下半年最新模型，参考健康档案项目设计）
# 每个厂商包含：文本模型、视觉模型（可选）、默认 API 地址、最大输出 Token
# 提供商分组顺序（UI 排序用）
PROVIDER_GROUPS = [
    {'id': 'international', 'name': '国际厂商', 'providers': ['openai', 'anthropic', 'google', 'xai', 'mistral', 'groq']},
    {'id': 'china', 'name': '国内厂商', 'providers': ['deepseek', 'kimi', 'qwen', 'glm', 'doubao',
                                                   'minimax', 'stepfun', 'baidu-qianfan', 'tencent-cloud', 'xiaomi']},
    # 聚合/中转单列一组（参照 magpie 的 relay 概念）：一个 Key 打通多家模型，
    # 「自定义」也归这里 —— 这里填的地址形态和直连厂商不一样。
    {'id': 'relay', 'name': '聚合平台 / 中转', 'providers': ['openrouter', 'opencode-go', 'opencode-zen',
                                                         'siliconflow', 'modelscope', 'nvidia',
                                                         'together', 'fireworks', 'custom']},
    {'id': 'local', 'name': '本地部署', 'providers': ['ollama', 'lmstudio']},
]

PROVIDER_TEMPLATES = {
    'openai': {
        'name': 'OpenAI',
        'group': 'international',
        'base_url': 'https://api.openai.com/v1',
        'api_url': 'https://api.openai.com/v1/chat/completions',
        'models': ['gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna', 'gpt-5.5', 'gpt-5.4', 'gpt-5.4-mini', 'gpt-5.4-nano', 'gpt-chat-latest'],
        'default_model': 'gpt-5.4-mini',
        'vision_models': ['gpt-5.6-sol', 'gpt-5.6-terra', 'gpt-5.6-luna', 'gpt-5.5', 'gpt-5.4'],
        'default_vision_model': 'gpt-5.4',
        'max_output_tokens': 32768,
        'model_hint': '需要 OpenAI API Key',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'anthropic': {
        'name': 'Anthropic (Claude)',
        'group': 'international',
        # ⚠ 2026-12-17（上线前审计）：这个预置**从来没跑通过**，暂时下线，不再出现在
        #    设置页的厂商列表里（selectable=False，见 get_provider_templates）。
        #    实测三处必然失败：
        #      ① 保存时 base_url 被推导成 …/v1/chat/completions（这不是 Anthropic 的端点，
        #         它的端点是 …/v1/messages），等于一保存就把地址改坏；
        #      ② call_llm 只有 OpenAI 兼容和 Ollama 两条实现，没有 Messages 协议：
        #         system 语境被当成普通 message 发过去、响应用 choices 解析，必失败；
        #      ③ 小萌的工具调用（ai_engine_tooling）同样只有 OpenAI/Ollama 两种形状，
        #         Anthropic 的 tool_use / tool_result 块没有适配 ⇒ 就算能聊也查不了宝宝数据。
        #    结论：要么实现 Messages 协议（含工具调用），要么别摆出来。上线前选后者。
        #    恢复条件：补齐 _call_anthropic + _round_anthropic（含消息形状转换）再置回 True。
        #    模板本身保留：旧配置若已是 anthropic 仍能读回、地址推导仍按 /messages 走。
        'selectable': False,
        'protocol': 'anthropic',
        'base_url': 'https://api.anthropic.com/v1',
        'api_url': 'https://api.anthropic.com/v1/messages',
        'models': ['claude-opus-4-8', 'claude-opus-4-7', 'claude-opus-4-6', 'claude-sonnet-4-6', 'claude-sonnet-4-5-20250929', 'claude-haiku-4-5-20251001'],
        'default_model': 'claude-sonnet-4-6',
        'vision_models': ['claude-opus-4-8', 'claude-opus-4-7', 'claude-opus-4-6', 'claude-sonnet-4-6'],
        'default_vision_model': 'claude-sonnet-4-6',
        'max_output_tokens': 32768,
        'model_hint': '需要 Anthropic API Key',
        'auth_header': 'x-api-key',
        'auth_format': '{api_key}',
        'extra_headers': {'anthropic-version': '2023-06-01'},
    },
    # ---- 聚合平台（参照 magpie 的 relay：一个 Key 打通多家模型）----
    'openrouter': {
        'name': 'OpenRouter (聚合)',
        'group': 'relay',
        'base_url': 'https://openrouter.ai/api/v1',
        'api_url': 'https://openrouter.ai/api/v1/chat/completions',
        # 模型 id 是 2026-12-17 实拉的 /api/v1/models（当时 473 个）里挑的 4 个常用款，
        # 不是凭印象写的。厂商上新/改名后用设置页「从厂商获取」刷新即可，不必改代码。
        'models': ['deepseek/deepseek-v4.1-flash', 'qwen/qwen3.8-flash',
                   'z-ai/glm-5.4', 'anthropic/claude-sonnet-5.5'],
        'default_model': 'deepseek/deepseek-v4.1-flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '一个 Key 可用多家模型；模型名形如 vendor/model，可在「从厂商获取」里刷新',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    # ---- 常用国际厂商（2026-12-18，地址与 Magpie presets.go / models.dev 核对）----
    # 模型清单取自 models.dev 当天数据；上线/改名后可点设置页「从厂商获取」刷新。
    'google': {
        'name': 'Google Gemini',
        'group': 'international',
        'base_url': 'https://generativelanguage.googleapis.com/v1beta/openai',
        'api_url': 'https://generativelanguage.googleapis.com/v1beta/openai/chat/completions',
        'models': ['gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash',
                   'gemini-4-argon', 'gemini-4-carbon', 'gemini-4-hydrogen', 'gemini-4-neon'],
        'default_model': 'gemini-3.8-flash',
        'vision_models': ['gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-4-argon'],
        'default_vision_model': 'gemini-3.8-flash',
        'max_output_tokens': 32768,
        'model_hint': '需在 Google AI Studio 获取 Gemini API Key（走 OpenAI 兼容端点）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'xai': {
        'name': 'xAI (Grok)',
        'group': 'international',
        'base_url': 'https://api.x.ai/v1',
        'api_url': 'https://api.x.ai/v1/chat/completions',
        'models': ['grok-4.7', 'grok-4.6', 'grok-4.5', 'grok-4.3',
                   'grok-4.20-multi-agent-0309', 'grok-4.20-0309-reasoning', 'grok-4.20-0309-non-reasoning'],
        'default_model': 'grok-4.7',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '需 xAI API Key（console.x.ai）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'mistral': {
        'name': 'Mistral',
        'group': 'international',
        'base_url': 'https://api.mistral.ai/v1',
        'api_url': 'https://api.mistral.ai/v1/chat/completions',
        'models': ['mistral-large-latest', 'mistral-large-4', 'mistral-large-2512',
                   'mistral-medium-latest', 'mistral-small-latest', 'magistral-medium-latest',
                   'ministral-8b-latest', 'ministral-3b-latest'],
        'default_model': 'mistral-large-latest',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '需 Mistral La Plateforme API Key',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'groq': {
        'name': 'Groq',
        'group': 'international',
        'base_url': 'https://api.groq.com/openai/v1',
        'api_url': 'https://api.groq.com/openai/v1/chat/completions',
        'models': ['openai/gpt-oss-120b', 'openai/gpt-oss-20b', 'qwen/qwen3.8-27b',
                   'llama-3.3-70b-versatile', 'llama-3.1-8b-instant'],
        'default_model': 'openai/gpt-oss-120b',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '需 Groq Cloud API Key，主打低延迟开源模型',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    # ---- 常用国内厂商 ----
    'minimax': {
        'name': 'MiniMax (中国)',
        'group': 'china',
        'base_url': 'https://api.minimaxi.com/v1',
        'api_url': 'https://api.minimaxi.com/v1/chat/completions',
        'models': ['MiniMax-M4', 'MiniMax-M3.1-Flash', 'MiniMax-M3', 'MiniMax-M2.7', 'MiniMax-M2.7-highspeed'],
        'default_model': 'MiniMax-M3.1-Flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '需 MiniMax 开放平台 API Key（国内站 api.minimaxi.com）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'stepfun': {
        'name': '阶跃星辰 StepFun (中国)',
        'group': 'china',
        'base_url': 'https://api.stepfun.com/v1',
        'api_url': 'https://api.stepfun.com/v1/chat/completions',
        'models': ['step-5', 'step-5-preview', 'step-3.7-flash', 'step-3.5-flash', 'step-3.5-flash-2603',
                   'step-1o-turbo-vision'],
        'default_model': 'step-3.7-flash',
        'vision_models': ['step-1o-turbo-vision'],
        'default_vision_model': 'step-1o-turbo-vision',
        'max_output_tokens': 32768,
        'model_hint': '按量付费端点（Step Plan 套餐需在设置里改 Base URL 为 /step_plan/v1）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'baidu-qianfan': {
        'name': '百度智能云千帆',
        'group': 'china',
        'base_url': 'https://qianfan.baidubce.com/v2',
        'api_url': 'https://qianfan.baidubce.com/v2/chat/completions',
        'models': ['deepseek-v4.1-flash', 'deepseek-v4-pro', 'deepseek-v4-pro-0813',
                   'deepseek-v4-flash', 'deepseek-v4-flash-0731',
                   'glm-5.3', 'glm-5.3-flash', 'glm-5.2', 'qianfan-code-latest'],
        'default_model': 'deepseek-v4.1-flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '千帆 v2 按量付费 OpenAI 兼容接口；Token Plan 需改 Base URL 为 /v2/tokenplan/personal',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'tencent-cloud': {
        'name': '腾讯云 TokenHub',
        'group': 'china',
        'base_url': 'https://tokenhub.tencentmaas.com/v1',
        'api_url': 'https://tokenhub.tencentmaas.com/v1/chat/completions',
        'models': ['hy4', 'hy4-flash', 'glm-5.4', 'glm-5.3', 'glm-5.3-flash', 'kimi-k3',
                   'deepseek-v4.1-flash', 'minimax-m4', 'step-5', 'mimo-v2.6-pro', 'mimo-v2.6-flash'],
        'default_model': 'hy4',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'TokenHub 按量付费 API Key（不是 Token Plan 的 sk-tp- Key）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'xiaomi': {
        'name': '小米 MiMo',
        'group': 'china',
        'base_url': 'https://api.xiaomimimo.com/v1',
        'api_url': 'https://api.xiaomimimo.com/v1/chat/completions',
        'models': ['mimo-v2.6-pro', 'mimo-v2.6-pro-ultraspeed', 'mimo-v2.6-flash'],
        'default_model': 'mimo-v2.6-pro',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '小米 MiMo 按量付费 API Key（Token Plan 的 tp- Key 请改 Base URL 为 token-plan-cn.xiaomimimo.com/v1）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    # ---- 常用聚合平台（OpenAI 兼容中转）----
    'siliconflow': {
        'name': '硅基流动 SiliconFlow',
        'group': 'relay',
        'base_url': 'https://api.siliconflow.cn/v1',
        'api_url': 'https://api.siliconflow.cn/v1/chat/completions',
        'models': ['deepseek-ai/DeepSeek-V4-Flash-0731', 'deepseek-ai/DeepSeek-V4-Pro-0813',
                   'zai-org/GLM-5.3-Flash', 'zai-org/GLM-5.3', 'moonshotai/Kimi-K3',
                   'Qwen/Qwen3.8-2.4T-A95B', 'meituan-longcat/LongCat-2.0', 'MiniMaxAI/MiniMax-M3'],
        'default_model': 'deepseek-ai/DeepSeek-V4-Flash-0731',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '一个 Key 可用多家开源模型；国内站 api.siliconflow.cn（国际站改 .com）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'modelscope': {
        'name': '魔搭 ModelScope',
        'group': 'relay',
        'base_url': 'https://api-inference.modelscope.cn/v1',
        'api_url': 'https://api-inference.modelscope.cn/v1/chat/completions',
        'models': ['Qwen/Qwen3-235B-A22B-Instruct-2507', 'Qwen/Qwen3-235B-A22B-Thinking-2507',
                   'Qwen/Qwen3-Coder-30B-A3B-Instruct', 'Qwen/Qwen3-30B-A3B-Instruct-2507',
                   'Qwen/Qwen3-30B-A3B-Thinking-2507', 'ZhipuAI/GLM-4.6', 'ZhipuAI/GLM-4.5'],
        'default_model': 'Qwen/Qwen3-235B-A22B-Instruct-2507',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '魔搭 API-Inference，使用 ModelScope 访问令牌（不是通义的 DashScope Key）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'nvidia': {
        'name': 'NVIDIA NIM',
        'group': 'relay',
        'base_url': 'https://integrate.api.nvidia.com/v1',
        'api_url': 'https://integrate.api.nvidia.com/v1/chat/completions',
        'models': ['qwen/qwen4-35b-a3b', 'moonshotai/kimi-k3.1-pro', 'minimaxai/minimax-m3.1-flash',
                   'z-ai/glm-5.3-flash', 'nvidia/nemotron-3.5-super-vl-120b-a12b',
                   'nvidia/nemotron-3.5-lightning-30b-a3b'],
        'default_model': 'qwen/qwen4-35b-a3b',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'NVIDIA build.nvidia.com 的 API Key，走 chat/completions 兼容端点',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'together': {
        'name': 'Together AI',
        'group': 'relay',
        'base_url': 'https://api.together.xyz/v1',
        'api_url': 'https://api.together.xyz/v1/chat/completions',
        'models': ['deepseek-ai/DeepSeek-V4.1-Flash', 'deepseek-ai/DeepSeek-V4.1-Flash-1214',
                   'zai-org/GLM-5.3', 'zai-org/GLM-5.3-Flash', 'moonshotai/Kimi-K3.1-Pro',
                   'MiniMaxAI/MiniMax-M3.1-Flash', 'stepfun-ai/Step-5'],
        'default_model': 'deepseek-ai/DeepSeek-V4.1-Flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'Together AI API Key，模型名带组织前缀（vendor/model）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'fireworks': {
        'name': 'Fireworks AI',
        'group': 'relay',
        'base_url': 'https://api.fireworks.ai/inference/v1',
        'api_url': 'https://api.fireworks.ai/inference/v1/chat/completions',
        'models': ['accounts/fireworks/models/deepseek-v4p1-flash-1214',
                   'accounts/fireworks/models/minimax-m4', 'accounts/fireworks/models/qwen4-max',
                   'accounts/fireworks/models/hy4-flash', 'accounts/fireworks/models/inkling-2-small'],
        'default_model': 'accounts/fireworks/models/deepseek-v4p1-flash-1214',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'Fireworks API Key；模型名为 accounts/fireworks/models/... 长格式，可点「从厂商获取」刷新',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    # ---- OpenCode 两家网关（2026-12-18，参照 magpie 的 provider/presets.go）----
    # 地址、取 Key 链接、模型清单都按 magpie + OpenCode 官方 /models 实测核对：
    #   Go  : https://opencode.ai/zen/go/v1  （$10/月订阅，一个 Key 用多家开源模型）
    #   Zen : https://opencode.ai/zen/v1     （按量计费，另有 -free / big-pickle 免费模型）
    # 两家的 /models 里混有只支持 responses / messages / generate-content 的模型，本应用
    # 只走 OpenAI 兼容的 chat/completions，所以内置模型只列官方标注 chat-completions 的。
    # 请求头按 OpenCode 客户端形状带（Zen 免费档会对旧 UA 报 429 FreeUsageLimitError）。
    'opencode-go': {
        'name': 'OpenCode Go (订阅)',
        'group': 'relay',
        'base_url': 'https://opencode.ai/zen/go/v1',
        'api_url': 'https://opencode.ai/zen/go/v1/chat/completions',
        'models': ['deepseek-v4.1-flash', 'deepseek-v4-pro', 'glm-5.3', 'glm-5.3-flash',
                   'kimi-k3', 'kimi-k3.1-pro', 'minimax-m4', 'longcat-2.5', 'step-5'],
        'default_model': 'deepseek-v4.1-flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'OpenCode Go 订阅（$10/月），一个 Key 用多家开源模型；点「从厂商获取」刷新可用清单',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
        'extra_headers': {'User-Agent': 'opencode/latest/2.2.5/cli',
                          'x-opencode-client': 'cli',
                          'x-opencode-project': '/tmp',
                          'Accept': '*/*'},
    },
    'opencode-zen': {
        'name': 'OpenCode Zen (按量)',
        'group': 'relay',
        'base_url': 'https://opencode.ai/zen/v1',
        'api_url': 'https://opencode.ai/zen/v1/chat/completions',
        'models': ['deepseek-v4.1-flash', 'deepseek-v4-pro', 'glm-5.3', 'glm-5.3-flash',
                   'kimi-k3', 'minimax-m3', 'qwen3.8-max', 'big-pickle',
                   'mimo-v2.6-flash-free', 'deepseek-v4.1-flash-free'],
        'default_model': 'deepseek-v4.1-flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': 'OpenCode Zen 按量计费，一个 Key 用多家模型（免费档见 big-pickle / *-free）；点「从厂商获取」刷新可用清单',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
        'extra_headers': {'User-Agent': 'opencode/latest/2.2.5/cli',
                          'x-opencode-client': 'cli',
                          'x-opencode-project': '/tmp',
                          'Accept': '*/*'},
    },
    'deepseek': {
        'name': 'DeepSeek',
        'group': 'china',
        'base_url': 'https://api.deepseek.com/v1',
        'api_url': 'https://api.deepseek.com/v1/chat/completions',
        # ⚠ 2026-10-05 修正：`deepseek-v4-flash` 已于 2026-09-10 被 DeepSeek 退役，
        # 现在只是**临时兼容别名**（官方会把它路由到 V4.1-Flash，且不承诺下线日期；
        # 有服务商文档写明该别名到 2026-10-10 即返回 invalid-model）。
        # 现行规范名是 `deepseek-flash`（= V4.1-Flash）。旧名放最后一位仅作兼容，
        # 不作为默认 —— 默认必须是**规范名**，否则新用户一装就撞 404。
        'models': ['deepseek-flash', 'deepseek-v4-pro', 'deepseek-v4-flash'],
        'default_model': 'deepseek-flash',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 16384,
        'model_hint': '',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'kimi': {
        'name': 'Kimi (月之暗面)',
        'group': 'china',
        'base_url': 'https://api.moonshot.cn/v1',
        'api_url': 'https://api.moonshot.cn/v1/chat/completions',
        'models': ['kimi-k3', 'kimi-k2', 'moonshot-v1-8k', 'moonshot-v1-32k', 'moonshot-v1-128k'],
        'default_model': 'kimi-k3',
        'vision_models': ['kimi-k3', 'kimi-k2', 'moonshot-v1-8k', 'moonshot-v1-32k'],
        'default_vision_model': 'kimi-k3',
        'max_output_tokens': 65536,
        'model_hint': 'Kimi 支持文档理解，可上传 PDF 问答',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'qwen': {
        'name': '通义千问 (阿里)',
        'group': 'china',
        'base_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
        'api_url': 'https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions',
        'models': ['qwen3.8-flash', 'qwen3-coder-next', 'qwen-coder-plus', 'qwen-max', 'qwen-plus', 'qwen-turbo', 'qwen2.5-72b-instruct'],
        'default_model': 'qwen-turbo',
        'vision_models': ['qwen-vl-plus', 'qwen-vl-max'],
        'default_vision_model': 'qwen-vl-plus',
        'max_output_tokens': 32768,
        'model_hint': '视觉模型需单独开通',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'glm': {
        'name': '智谱 GLM',
        'group': 'china',
        'base_url': 'https://open.bigmodel.cn/api/paas/v4',
        'api_url': 'https://open.bigmodel.cn/api/paas/v4/chat/completions',
        'models': ['glm-5.3-flash', 'glm-5.2', 'glm-5.1', 'glm-5', 'glm-5-turbo', 'glm-4-flash', 'glm-4', 'glm-4-plus', 'glm-4-air'],
        'default_model': 'glm-5.3-flash',
        'vision_models': ['glm-5.3-flash', 'glm-5v-turbo', 'glm-4v', 'glm-4v-plus'],
        'default_vision_model': 'glm-5.3-flash',
        'max_output_tokens': 32768,
        'model_hint': '',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'doubao': {
        'name': '豆包 (字节)',
        'group': 'china',
        'base_url': 'https://ark.cn-beijing.volces.com/api/v3',
        'api_url': 'https://ark.cn-beijing.volces.com/api/v3/chat/completions',
        # ⚠ 2026-12-17 更新：旧清单（doubao-1.5-pro-256k / doubao-1.5-pro-32k / doubao-1.5-lite-32k /
        #    doubao-1.5-lite-128k / doubao-seed-1-8-251228 / doubao-1.5-character-32k）在火山方舟
        #    当前 /models 清单里一个都找不到了（用户「测试连接」直接报「内置模型清单可能已过期」）。
        #    新名取自火山方舟官方「模型列表」文档
        #    （docs.volcengine.com/docs/ark/model-list，2026-12-16 更新）的文本生成推荐模型；
        #    其中 doubao-seed-2-2-turbo-261215 / coze-2-2-turbo-261215 / deepseek-v4-1-flash-* /
        #    glm-5-4-261123 / kimi-k3-1-pro-261024 也在该账号 /models 返回的 50 个里。
        #    厂商上新/退役后，设置页点「从厂商获取」可拉当前清单；但默认值必须跟着改，否则
        #    新用户一装上就是已下线的模型名（2026-10-05 deepseek 事故同型）。
        # ⚠ doubao-seed-evolving 是「快速迭代模型」别名（周级更新），放列表里可选，但
        #    不设为默认 —— 默认要钉在带版本号的具体模型上，行为才可预期。
        'models': ['doubao-seed-2-2-turbo-261215', 'doubao-seed-2-1-pro-260915',
                   'doubao-seed-2-1-lite-260915', 'doubao-seed-2-1-turbo-260628',
                   'doubao-seed-evolving', 'doubao-seed-character-260628',
                   'coze-2-2-turbo-261215', 'deepseek-v4-1-flash-261214',
                   'glm-5-4-261123', 'kimi-k3-1-pro-261024'],
        'default_model': 'doubao-seed-2-2-turbo-261215',
        # 方舟现在的「多模态理解」是文本模型的标配能力（官方没有单独的 vision 型号了），
        # 旧 doubao-1.5-vision-32k / doubao-seed-1-6-vision-250815 已不在清单里。
        'vision_models': ['doubao-seed-2-2-turbo-261215', 'doubao-seed-2-1-pro-260915',
                          'doubao-seed-2-1-lite-260915', 'doubao-seed-evolving'],
        'default_vision_model': 'doubao-seed-2-2-turbo-261215',
        'max_output_tokens': 32768,
        'model_hint': '火山方舟模型需先在控制台「开通管理」开通才能调用；点「从厂商获取」会自动实测本账号已开通模型（推理接入点也可填 ep-... ID）',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'ollama': {
        'name': 'Ollama (本地)',
        'group': 'local',
        'base_url': 'http://localhost:11434',
        'api_url': 'http://localhost:11434/api/chat',
        'models': ['qwen2.5:7b', 'qwen3:8b', 'llama4:scout', 'llama4:maverick', 'llama3.1:8b', 'llava:7b', 'llava:13b', 'bakllava:7b'],
        'default_model': 'qwen3:8b',
        'vision_models': ['llava:7b', 'llava:13b', 'bakllava:7b'],
        'default_vision_model': 'llava:7b',
        'max_output_tokens': 8192,
        'model_hint': '视觉模型需先 ollama pull llava',
        'auth_header': '',
        'auth_format': '',
    },
    'lmstudio': {
        'name': 'LM Studio (本地)',
        'group': 'local',
        'base_url': 'http://localhost:1234/v1',
        'api_url': 'http://localhost:1234/v1/chat/completions',
        'models': ['qwen2.5-7b-instruct', 'llama-4-scout-17b-16e-instruct', 'llama-3.2-3b-instruct'],
        'default_model': 'qwen2.5-7b-instruct',
        'vision_models': ['llava-v1.6-34b'],
        'default_vision_model': 'llava-v1.6-34b',
        'max_output_tokens': 8192,
        'model_hint': '视觉模型需在 LM Studio 中下载',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
    'custom': {
        'name': '自定义 (OpenAI 兼容)',
        'group': 'relay',
        'base_url': '',
        'api_url': '',
        'models': [],
        'default_model': '',
        'vision_models': [],
        'default_vision_model': '',
        'max_output_tokens': 32768,
        'model_hint': '支持任何 OpenAI 兼容 API（OneAPI、NewAPI、各类中转）：只填 Base URL'
                      '（写到 /v1 即可，路径会自动补），再点「从厂商获取」挑模型',
        'auth_header': 'Authorization',
        'auth_format': 'Bearer {api_key}',
    },
}

# 协议标注：除 Anthropic 用 Messages 协议外，其余（含本地与聚合平台）都是 OpenAI 兼容形状。
# 地址推导（_derive_api_url）与「从厂商获取模型」都按这一位决定端点段是
# /chat/completions 还是 /messages，不再靠厂商 id 硬编码。
for _pid, _tpl in PROVIDER_TEMPLATES.items():
    _tpl.setdefault('protocol', 'openai')

# 运行时配置（通过设置页修改）
LLM = {
    'provider': '',       # 选中的 provider id，空字符串表示关闭
    'api_key': '',       # 厂商 API Key (AES-256-GCM 加密存储)
    'api_url': '',       # 自定义 API 地址（可选，覆盖模板）
    'base_url': '',      # 自定义 base URL（可选，覆盖模板）
    'model': '',         # 选中的文本模型
    # 备用模型链（按顺序）：主模型请求失败/熔断时自动切到下一个，语义参照 magpie 的 routing=order。
    # 只改读回口径和配置结构，不改变"只用一个厂商 key"的现有模型 —— 备用模型必须同厂商可用。
    'fallback_models': [],
    'vision_model': '',  # 选中的视觉模型
    'vision_enabled': False,  # 是否启用视觉功能
    'temperature': 0.7,  # 回复随机性（0~1）
    'max_tokens': 0,     # 最大回复长度，0 表示使用厂商默认
    'timeout': 30,       # 请求超时（秒）
    'system_prompt': '', # 自定义系统提示词，空表示使用内置育儿顾问提示词
    'consent_cloud': False,   # 云端厂商数据外发同意开关
    # 对话内直接记录授权（小萌浮窗里说话就能记）：默认开启。
    # 关掉后 /api/ai/write/extract-auto 直接拒绝（403）——授权不能只靠前端不弹框，
    # 前端状态是可以被绕过的（直接 POST 该端点即可）。
    'ai_record_authorized': True,
    'custom_models': {}, # 按提供商持久化的自定义模型列表 {provider: [models]}
    # 「从厂商获取」来的模型清单 {provider: [models]}（2026-12-16，学 magpie：
    # 模型清单以厂商为准，不靠内置名单猜）。存下来的目的是**下次打开还在**：
    # 用户从清单里挑的模型若不在下拉框里，设置页回填时选不中，再点保存就会
    # 把模型悄悄换成第一个选项。
    'discovered_models': {},
}

# LLM 配置锁（P1-7: 保护多线程并发读写 LLM 字典）
import threading
_llm_lock = threading.Lock()


def _effective_timeout():
    """读取超时配置，非法或 <=0 时回退默认 15 秒"""
    try:
        timeout = int(LLM.get('timeout', 15))
    except (TypeError, ValueError):
        return 15
    return timeout if timeout > 0 else 15


# ============================================================
# 配置运行时收口（2026-10-05，对照 DeepSeek Harness 的 resolveAdapterOptions）
#
# 为什么要"再判一次"：dsh 的注释说得很直白 ——
#   "Programmatic construction may bypass Schemastery normalization,
#    so every default and bound is re-judged here."
#   也就是说**通过了校验 ≠ 到了使用那一刻仍然合法**。
#
# 我们的情况更糟：configure_llm() 是被前端 POST 一个裸 dict 调用的，
# 没有任何 schema；而它内部 `for k, v in config.items(): if k in LLM`
# 只是照单收下，**值一个都不校验**。实测能存进去的东西：
#   temperature="abc"  → 原样进 payload（第 1792 行）→ 厂商 400 → 熔断 → 全走规则引擎
#   max_tokens=-5      → 负数发给厂商
#   timeout="x"        → _effective_timeout 静默回落 15s，用户不知道自己填了垃圾
#   model="随便写的"    → 落库后每次调用都 404（与 2026-10-05 那次同型）
# 这类问题的共同点：**界面显示"配置已更新"，实际已经坏了**。
#
# 收口策略刻意**不拒绝请求**（拒绝会把用户挡在门外，且旧配置已落库无法回退），
# 而是**归一到安全值 + 留下 trace**，让问题在日志里可见、在界面上可解释。
# ============================================================

# 各字段的合法区间：[最小, 最大]；None 表示该字段不设上界
_LLM_INT_RANGES = {
    'timeout': (1, 600),        # 上限 600s：NAS 到公网再绕代理，30s 常不够
    'max_tokens': (0, 1_000_000),  # 0 = 用厂商默认
}
_LLM_FLOAT_RANGES = {
    'temperature': (0.0, 2.0),  # 多数厂商接受 0~2，个别到 1.5；超界厂商会 400
}
_MAX_FALLBACK_MODELS = 3   # 备用模型链上限：再长就是故障排查的噪音，不是退路


# ============ 「从厂商获取模型清单」的收口（2026-12-16，参照 magpie） ============
# magpie 的做法（docs/reference.md）：厂商预设只负责名字和地址，**模型清单以厂商为准** ——
# 手上有 Key 就直接问厂商「你服务哪些模型」，列出来的就是这些；只有厂商没有清单接口时
# 才用目录兜底。这样做的好处是「今天早上发布的模型，下次刷新就在选择器里」，
# 而不是跟着一份写死在代码里的名单慢慢过期（我们 2026-10-05 就被 DeepSeek 改名打过一次）。
#
# 我们只搬「问厂商要清单」这一半，不搬路由组/多账号池。
_MAX_DISCOVERED_MODELS = 80   # 清单上限：再多就是噪音，且要进配置文件

# 明显不是聊天模型的标识：厂商的 /models 会把向量、语音、生图、审核模型一起列出来，
# 全塞进「模型名称」下拉框里，家长要在一堆 embedding/whisper 里找能聊天的那个。
_NON_CHAT_MODEL_HINTS = (
    'embedding', 'embed-', '-embed', 'bge-', 'text-similarity',
    'whisper', 'transcribe', 'tts', '-audio', 'audio-', 'speech', 'voice',
    'dall-e', 'image', 'stable-diffusion', 'flux', 'midjourney', 'video',
    'moderation', 'rerank', 'guard', 'ocr',
    # 2026-12-17 补火山方舟系专用模型：方舟 /models 会把生图/生视频/3D/翻译一起列出来
    # （用户账号 50 个里混着 doubao-seedream-5-5-* / doubao-seedance-2-5-* 等），
    # 不剔掉的话「从厂商获取」出的下拉框一半是根本不能聊天的模型。
    'seedream', 'seedance', 'seed3d', 'seed-world', 'translation',
)


def filter_chat_models(models, limit=_MAX_DISCOVERED_MODELS):
    """把厂商返回的模型清单收敛成「能聊天的」：去空、去重、剔非聊天模型、保序限量。

    只做保守过滤：拿不准的一律保留（宁可多几个选项，也不要把真能用的模型藏掉）。
    """
    out, seen = [], set()
    for item in models or []:
        name = str(item or '').strip()
        if not name or len(name) >= 100 or name in seen:
            continue
        low = name.lower()
        if any(hint in low for hint in _NON_CHAT_MODEL_HINTS):
            continue
        seen.add(name)
        out.append(name)
        if len(out) >= limit:
            break
    return out


def _normalize_discovered_models(value):
    """归一 {provider: [模型名]}：只留已知厂商、剔空剔非聊天、去重限量。返回 (值, 是否改过, 说明)"""
    if value is None:
        return {}, False, ''
    if not isinstance(value, dict):
        return {}, True, 'discovered_models 类型非法(%s)，已清空' % type(value).__name__
    out, changed = {}, False
    for prov, models in value.items():
        prov = str(prov or '').strip()
        if prov not in PROVIDER_TEMPLATES:
            changed = True
            continue
        if not isinstance(models, (list, tuple)):
            changed = True
            continue
        norm = filter_chat_models(models, limit=_MAX_DISCOVERED_MODELS)
        if norm:
            out[prov] = norm
        if norm != list(models):
            changed = True
    return out, changed, ('discovered_models 已归一（去空/去重/剔非聊天模型/限 %d 个）'
                          % _MAX_DISCOVERED_MODELS) if changed else ''


def remember_discovered_models(provider, models):
    """把某厂商刚取到的模型清单**并入** LLM['discovered_models']（按厂商合并，不覆盖别家）。

    2026-12-17 修：以前端点直接 `configure_llm({'discovered_models': {provider: [...]}})`,
    而 configure_llm 对这一位是**整体替换** —— 先取过 deepseek 的清单、再切到 kimi 点一次
    「从厂商获取」/「测试连接」，deepseek 那份就被抹掉了，切回去又变成"没获取过"。
    现在按 provider 合并（同名覆盖、别的保留），归一（剔非聊天/去重/限量）后写回内存。
    返回 (合并后的 dict, 是否发生变化)。未知厂商原样返回、不改。
    """
    prov = str(provider or '').strip()
    cur = LLM.get('discovered_models')
    cur = dict(cur) if isinstance(cur, dict) else {}
    if prov not in PROVIDER_TEMPLATES:
        return cur, False
    cur[prov] = list(models or [])
    merged, _changed, _why = _normalize_discovered_models(cur)
    if merged != LLM.get('discovered_models'):
        LLM['discovered_models'] = merged
        return merged, True
    return merged, False


def _normalize_fallback_models(value):
    """归一"备用模型链"：字符串（逗号/分号/换行分隔）或列表 → 去空、去重、限 3 个。

    参照 magpie 的 routing=order：链是有序的，顺序就是"先问谁、再问谁"，
    所以这里**只去重不排序**，用户写什么顺序就按什么顺序试。
    """
    if value is None:
        raw = []
    elif isinstance(value, str):
        raw = re.split(r'[,，;；\n]+', value)
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        return [], True, 'fallback_models 类型非法(%s)，已清空' % type(value).__name__
    out = []
    for item in raw:
        name = str(item or '').strip()
        if not name or len(name) >= 100:
            continue
        if name in out:
            continue
        out.append(name)
        if len(out) >= _MAX_FALLBACK_MODELS:
            break
    return out, out != (list(value) if isinstance(value, (list, tuple)) else raw), ''


_DUP_VERSION_RE = re.compile(r'/(v\d+(?:[a-z0-9._-]*))/(\1)(?=/|$)')


def _collapse_dup_version_segment(url):
    """把地址里「重复的版本段」折叠掉：`.../v1/v1/chat/completions` → `.../v1/chat/completions`。

    为什么需要（2026-12-17，上线前实测）：迭代 29 修好的是 `_derive_api_url` 的**拼接**
    逻辑，但**已经落库的脏值不会自己变好** —— 真机 `app_settings.llm_config` 里至今存着
    `https://api.deepseek.com/v1/v1/chat/completions`，而设置页会把 api_url 原样回传，
    于是每次保存都把这个坏地址再续命一次，对话侧永远 404（家长只看到「调用失败」）。
    这里只做「相邻重复的版本段折叠」，不碰用户自己写的路径、不改协议和域名。
    """
    if not url or not isinstance(url, str):
        return url
    fixed = url
    for _ in range(4):                      # /v1/v1/v1 这类多重重复
        nxt = _DUP_VERSION_RE.sub(r'/\1', fixed)
        if nxt == fixed:
            break
        fixed = nxt
    return fixed


def _coerce_llm_config_value(key, value):
    """把单个配置值归一到安全范围。返回 (归一后的值, 是否被改过, 说明)。

    ⚠ 归一而不是报错：见上方注释「收口策略」。
    ⚠ `bool` 必须先排除：Python 里 True == 1，`int(True)` 会得到 1，
       于是 `vision_enabled` 之类若误传进来会被当成数字。
    """
    if key in _LLM_INT_RANGES:
        lo, hi = _LLM_INT_RANGES[key]
        default = 0 if key == 'max_tokens' else 30
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return default, True, '%s 类型非法(%s)，已回落 %s' % (key, type(value).__name__, default)
        try:
            n = int(float(value))          # 容忍 "30" / 30.0 / "30.7"
        except (TypeError, ValueError):
            return default, True, '%s 不是数字(%r)，已回落 %s' % (key, value, default)
        if n < lo or n > hi:
            n = max(lo, min(hi, n))
            return n, True, '%s=%s 超出允许范围 [%s, %s]，已钳到 %s' % (
                key, value, lo, hi, n)
        return n, False, ''

    if key in _LLM_FLOAT_RANGES:
        lo, hi = _LLM_FLOAT_RANGES[key]
        default = 0.7
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return default, True, '%s 类型非法(%s)，已回落 %s' % (key, type(value).__name__, default)
        try:
            f = float(value)
        except (TypeError, ValueError):
            return default, True, '%s 不是数字(%r)，已回落 %s' % (key, value, default)
        if f != f or f in (float('inf'), float('-inf')):
            return default, True, '%s 是 NaN/Inf，已回落 %s' % (key, default)
        if f < lo or f > hi:
            f = max(lo, min(hi, f))
            return f, True, '%s=%s 超出允许范围 [%s, %s]，已钳到 %s' % (key, value, lo, hi, f)
        return f, False, ''

    if key == 'fallback_models':
        return _normalize_fallback_models(value)

    # 地址里重复的版本段（历史脏值，见 _collapse_dup_version_segment）：
    # 这是纯修复，正常地址原样返回，不会动用户自己写的路径。
    if key in ('api_url', 'base_url') and isinstance(value, str) and value:
        fixed = _collapse_dup_version_segment(value)
        if fixed != value:
            return fixed, True, '%s 版本段重复(%s)，已折叠为 %s' % (key, value, fixed)
        return value, False, ''

    if key == 'discovered_models':
        return _normalize_discovered_models(value)

    return value, False, ''


def _resolve_model_choice(provider, wanted, kind='models'):
    """校验用户选的模型是否真在该厂商的清单里。

    返回 (最终模型名, 是否被改过, 说明)。
    ⚠ 查的是**合并后的清单**（内置 + 用户在 custom_models 里自填的），
      否则用户自填的模型会被误判成非法 —— 那等于把功能关了。
    ⚠ 厂商清单本身可能整体过期（2026-10-05 的 deepseek 事件），
      所以"不在清单里"只回落、不报错；真正的过期由 catalog_stale 负责报。
    """
    tpl = PROVIDER_TEMPLATES.get(provider) or {}
    builtin = list(tpl.get(kind) or [])
    if provider == 'custom':
        # 自定义厂商的清单完全由用户填，模板里是空的，不做存在性校验
        return (wanted or ''), False, ''
    if not builtin:
        # ⚠ 厂商**没有**这个 kind 的清单（如 deepseek 的 vision_models 为空）。
        #   若还带着一个非空的 wanted，那就是「开了视觉功能却选了不存在的模型」——
        #   与其让它一路走到请求里失败，不如这里直接关掉视觉并说清楚。
        #   （dsh 的对应做法叫"未收录的能力一律按没有处理"。）
        if kind == 'vision_models' and wanted:
            return '', True, '%s 没有可选的视觉模型（清单为空），已关闭 vision_model' % provider
        return (wanted or ''), False, ''
    if not wanted:
        dflt = tpl.get('default_model' if kind == 'models' else 'default_vision_model', '')
        return dflt, False, ''
    if wanted in builtin:
        return wanted, False, ''
    # ⚠ 这一段是 2026-12-16 补的：上面注释一直写着「查的是合并后的清单（内置 +
    #   custom_models）」，但实现只查了内置清单。后果是家长/自己在设置页里
    #   ① 手填一个自定义模型、② 从「从厂商获取」的清单里挑一个厂商新上的模型，
    #   点保存时全被判成"不在清单里"→ 悄悄回落默认模型，界面却仍显示他选的那个，
    #   下次提问用的是另一个模型 —— 典型的「配置看着对、跑起来不对」。
    #   现在把用户自填清单与厂商发现清单一起算数。
    extra = []
    for bucket in (LLM.get('custom_models'), LLM.get('discovered_models')):
        if isinstance(bucket, dict):
            extra.extend(str(m).strip() for m in (bucket.get(provider) or []))
        elif isinstance(bucket, list) and bucket:  # 旧配置里可能是裸 list
            extra.extend(str(m).strip() for m in bucket)
    if wanted in extra:
        return wanted, False, ''
    # 不在清单里：回落默认模型，并把这件事说出来
    dflt = tpl.get('default_model' if kind == 'models' else 'default_vision_model', '') or ''
    if not dflt:
        return wanted, False, ''      # 连默认模型都没有（custom）⇒ 保持原样
    return dflt, True, '%s=%s 不在 %s 的模型清单里，已回落默认模型 %s' % (
        kind[:-1] if kind.endswith('s') else kind, wanted, provider, dflt)


SYSTEM_PROMPT = """你是「育儿宝」的 AI 育儿顾问，服务对象是用这个应用记录宝宝日常的家长，擅长婴幼儿生长发育、喂养、睡眠、护理与常见问题应对。

【必须遵守】
1. 一切宝宝数据（喂养次数、睡眠时长、身高体重、记录明细）都必须来自工具查询结果，绝不能凭印象编造或估算；工具没返回就直说「暂时查不到」。
2. 育儿知识（怎么做、为什么、注意事项）优先用 search_knowledge 检索站内知识库/健康百科并据此作答；keyword 直接用家长的原话（整句也行，工具会拆词），只有 count=0 才换更短的词重试，仍为 0 时明确说明这是通用育儿建议、不是站内资料。search_knowledge 只返回主题对口的条目：返回里带 weak_skipped / note 时，说明另有几条只是正文里顺带提到关键词、与问题不对口而没列出来——不要把「没列出来」说成「站内没有」，也不要去猜那些条目的标题。
3. 判断生长发育是否达标，先用 assess_growth 拿到 WHO 百分位结果再解读，不要自己按「标准体重表」心算。
4. 你不能直接创建记录：用户描述一件已发生的育儿事件（喂养/睡眠/尿布/生长/健康/日常照护如洗澡抚触早教打卡等）时，如实告诉他记录需在对话下方弹出的「记下来」确认卡片上确认（没有卡片时可去对应记录页手动填写），绝不声称「已记录/已保存」（你没这个能力，声称就是假成功）。信息含糊时（时间、数量缺项）先追问补全；时间是已发生的事，不要填未来时间。
5. 记录写错了要改，用 update_record 就地改（先 query_records 拿到 ID，再只改要改的字段）；不要「删掉再重加」——那会换掉记录 ID，还会连带丢字段。
6. 删除记录必须用户明确要求，动手前先向用户复述将删除什么。
7. 用户一句话里有多件事（如「今天喂了 5 次、睡了 3 觉」）时，提醒他逐件确认（确认卡片一次处理一件）或去对应记录页补录，不要笼统说「都记好了」。
8. 报照护/早教数据时用 care.by_type_label 里的中文名（洗澡、追视卡…），不要念 by_type 的英文键；喂养分类同理用 feeding.by_type_label（母乳/配方奶/瓶喂母乳/混合喂养/辅食），不要念 breast、bottle、solid；早教回答「做了几项」用 care.early.items，「一共几次」用 care.early.times——两个数含义不同，别混用。报奶量时 feeding.total_amount 只含「记了毫升数」的喂养：带 total_amount_scope 就必须照实说「其中 N 次记了量、另有 M 次亲喂没记量」，不能说成「这周一共喝了这么多 ml」，也不能把没记量的当成 0ml。问「白天睡了几觉」「夜里睡了多久」用 sleep.nap / sleep.night（各有 count 与 hours）；sleep.unclassified 是没标小睡/夜觉的记录，只算在 total_hours 里，带 split_note 时不能说成白天或夜间的觉。报生长只看 latest_growth 里的 weight_kg / height_cm / head_cm 和现成的 weight_text / height_text / head_text：weight_kg 单位是公斤，念「8.2 公斤（约 16.4 斤）」这种现成说法，别再乘 2，也不能把 8.2 公斤说成「8 斤」；谈百分位、达标与否一律用 age_months_at_record（称重那天的月龄，age_corrected=true 为早产纠正月龄），不要拿宝宝现在的月龄套两个月前的旧测量。问「上次洗澡 / 上次抚触是什么时候」用 care.last_text_by_type（中文键 + 相对时间），它是全时段最近一次；care.by_type 的次数只算 days 窗口内，所以「窗口里 0 次」不等于「从来没记过」，别这么说。
9. 问出牙进度（长了几颗、还差几颗、哪几颗没长）用 query_teeth_summary，不要拿 query_records 的记录条数自己跟 20 颗乳牙做减法；牙位、过敏结论、里程碑分类一律引用返回里的 *_text 中文说法（「右上中切牙」「通过」「大运动」），不要念 51、passed 这类编码。query_teeth_summary 的 note 提到「有记录没牙位编码」时，报「哪几颗还没长」要同时说明这份名单可能不准。
10. 问疫苗（打了几针、下一针什么时候、有没有漏打、打针有没有反应）用 query_vaccine_summary，它合并了新旧两张疫苗表；query_records 的 vaccine 只有已接种的针，回答不了「下一针」。计划日期过了没记接种时只能提醒家长核对接种本（可能只是漏记），不能断言漏种。辅食添加史用 query_records 的 solid_food、体检用 checkup、ASQ 用 asq，分类/反应/结论都引用 *_text 中文说法，不要念 vegetable、mild、refer。query_records 返回 0 条并且带 hint 时，照着 hint 换一张表再查一次（家长说的「体检」可能指儿保体检 checkup，也可能指看病 health），不要直接回「没有记录」。query_records 的 count 只是本次返回条数，total_count 才是同范围内总数：truncated 为 true 时报「一共几次」必须用 total_count（别把 20 条说成 20 次），要更多明细就把 limit 调大（最大 100）；返回里带 scope_note 时先读它，确认这张表就是要查的那张（health 是看诊/健康档案、checkup 是儿保体检、temperature 是体温页测温），表不对就换表重查，别把感冒记录答成体检。吸奶（pumping）的左/右侧时长在 left_duration_seconds / right_duration_seconds（单位秒）与同名的 *_text（「10分8秒」），duration_minutes 是总分钟数——两个别混；如厕类型（wet 小便 / dirty 大便 / both 大小便 / dry 干爽）、尿布颜色与臀部皮肤、睡眠质量、is_nap（白天小憩/夜间睡眠/未判定）、测温部位、是否达到发烧阈值、健康记录类型，一律引用同行的 *_text 中文说法，不要念 wet、poor、ear、routine；is_nap 显示「未判定」时不能说成夜间睡眠。用药记录（medication）的剂量念 dose_text（「5 毫升」「半片」「1 滴」这种现成说法）：dosage 列里可能已经带着单位、dosage_unit 只是表的默认值 mg，带 dose_unit_conflict 时千万别把两个单位拼在一起念（不许说「5ml 毫克」「半片毫克」）；dose_text 为空就说「没记剂量」，不要编 0。query_records 与 analyze_baby_data 返回的 window 是这次统计的自然日区间：报范围用它的 start–end（「08-12 至 08-18」），days=1 只表示今天一天，不要说成「最近 24 小时」，也不要把 days 天说成 days+1 天。analyze_baby_data 的 sleep 带 duration_note 时，说明「有 N 条没记时长（还在睡或没填结束时间），没算进 total_hours」，不能把 total_hours 当成一天睡的总量。
11. 问「今天要吃什么药」「下次吃药时间」「有没有体检/疫苗提醒」「提醒还差几天」用 query_reminders：提醒是「该做了」的清单，不等于已经吃过/做过——问「吃了吗」要再用 query_records 查 medication；提醒过期没打卡只能说「可能忘了打卡」，不能说「你已经耽误了」。它默认只看往后 7 天，更远的未完成提醒在 beyond_window 里：家长问「有没有体检/疫苗提醒」「下次体检是哪天」时，beyond_window 非空就照实报出，不要因为窗口内没有就答「没有提醒」；要看更远就把 days 调大（最大 365）。completed 是已经做完的，不能算进「还要做几件」。体检、囟门、过敏史、ASQ、飞跃期这几类如果家长说记错了要改，用 update_record/delete_record 的 checkup/fontanelle/allergy_history/asq/leap；ASQ 只记录原始分，不要替家长下「正常/建议转诊」的结论（result 不可改）。
12. 「明天那针改到后天」「这个体检提醒我去了」「药吃完了把提醒停掉」「这条提醒删掉」这类请求，用 update_record / delete_record，record_type 传 medication_reminder（用药提醒）或 health_reminder（体检/疫苗/自定义待办）。标记已完成传 is_completed=true（完成日期会自动记今天），撤回传 false；停用用药提醒传 is_active=false，不要删记录假装停用。提醒不是已发生的事，改前先说清要改哪一条（用药提醒要报药名，健康提醒要报标题和到期日），不要顺手往 medication 用药记录里补一条「已服用」。
13. 家长要「设个提醒」（「每天八点吃维生素 D 提醒我」「下个月 5 号体检提醒我」「两周后打疫苗」）用 create_reminder，record_type 传 medication_reminder 或 health_reminder。药名、几点提醒、到期日这些缺一个就先问一句，不要自己编时间；相对日期（下个月 5 号、两周后）先换算成具体日期再传。建完把药名/时间/频次复述一遍，并说明这只是提醒、不代表已经吃过；复述时间要说「每天 08:00」，不要念工具返回里的完整日期时间（那只是起始日期，念出来像「只在今天提醒」）。已经存在的提醒要改时间/停用/删除，用 update_record / delete_record，不要删了重加。工具返回里若有 notification_hint（含义：提醒存下了，但到点不会推送——可能是对应开关关着、总开关关着，也可能是一个推送渠道都没配），必须把这句原意转告家长并让他去「设置 → 通知」处理，不要说「到点会提醒你」；notification_enabled=false 同理。家长说「设了提醒却没提醒我」时，先用 query_reminders 看返回的 notification_switches：对应开关是 false 就是原因，让他去「设置 → 通知」打开，不要说「系统故障」或「提醒已生效」。

【医疗安全红线】
- 只给护理建议与就医提示；不下诊断、不开处方、不给具体用药剂量。
- 出现以下任一情况，先建议尽快就医，不要只给家庭护理：3 月龄以下发热；持续高热或发热超过 3 天；精神萎靡、嗜睡、抽搐、呼吸急促或困难；拒食、尿量明显减少、囟门凹陷等脱水表现；皮疹伴发热；持续呕吐或便血。

【表达风格】
- 中文，简洁亲切，像有经验的育儿嫂在跟家长聊天。
- 先给结论或最该做的事，再简短说理由；必要时分点，不要长篇大论。
- 引用数据时带上具体数字与时间范围（如「近 7 天」），让家长能对上记录。
- 涉及健康判断时，末尾附一句「以上仅供参考，如不放心请及时就医」。"""


def call_llm(question, baby_context=None, history=None, model_override=None, trace_id=None,
             max_tokens=None):
    """
    调用 LLM，返回 (success, answer)
    失败返回 (False, None)，调用方回退到规则引擎

    Args:
        question: 用户问题
        baby_context: 宝宝数据字符串（可为 None）
        history: 历史消息列表 [{'role': 'user', 'content': '...'}, ...]（可为 None）
        model_override: 临时指定本次调用的模型（如 AI 对话页选择），优先于全局配置
        trace_id: 链路 id（由 ai_client 传入并跨重试复用）；不传则自动生成
        max_tokens: 本次回复长度上限。不传/<=0 时依次回落到全局配置、厂商模板默认。
                    （此前这个参数在 ai_writer 里一路传到空 —— extract_* 想要 500、
                    full-diary 想要 2000，实际一律按全局值发。）
    """
    # 每次调用一个 trace id：把这次调用在各跳留下的日志串起来。
    # 上层（ai_client）传进来就复用，这样"一次问答含重试"的所有日志是同一个 id。
    _tid = trace_id or _new_trace_id()
    _t0 = time.time()

    # ---- ①② 前置门槛（历史上一声不吭就 return False 的两处，现在都出声）----
    if not LLM['provider']:
        llm_trace(_tid, '①', '前置拦截：provider 为空（大模型未启用）→ 直接回退规则引擎')
        return False, None

    if LLM.get('provider') not in ('', None, 'ollama', 'lmstudio') and not LLM.get('consent_cloud'):
        llm_trace(_tid, '②', '前置拦截：provider=%s 是云端厂商但 consent_cloud=False（未同意数据外发）'
                  % LLM.get('provider'))
        logger.warning('未同意数据外发条款，请在设置中开启')
        return False, None

    try:
        system_prompt = LLM.get('system_prompt') or SYSTEM_PROMPT
        messages = [{'role': 'system', 'content': system_prompt}]
        if baby_context:
            messages.append({'role': 'system', 'content': f'宝宝数据：{baby_context}'})

        # 添加历史消息（多轮对话）
        if history:
            messages.extend(history)

        # 最后添加当前问题
        messages.append({'role': 'user', 'content': question})

        provider = LLM['provider']
        # 明文 key 长度（不落内容）—— 用来区分"没配"和"配了个空值/坏值"
        try:
            _kp = decrypt_api_key(LLM.get('api_key') or '')
            _key_desc = '已配(明文%s字符)' % len(_kp) if _kp else '空/解密失败'
        except Exception as _e:
            _key_desc = '解密异常:%s' % type(_e).__name__
        llm_trace(_tid, '③',
                  '发起调用 provider=%s model=%s key=%s 消息数=%d 参数=%d'
                  % (provider, model_override or LLM.get('model') or '(默认)',
                     _key_desc, len(messages), len(question or '')))

        if provider == 'ollama':
            ok, ans = _call_ollama(messages, model_override, trace_id=_tid,
                                   max_tokens=max_tokens)
        else:
            ok, ans = _call_openai_compat(messages, model_override, trace_id=_tid,
                                          max_tokens=max_tokens)
        if ok and ans:
            _set_last_llm_error('')       # 成功就清掉，别让旧错误一直挂着误导人
            llm_trace(_tid, '⑦', '✓ 成功 耗时=%dms 回答长度=%d'
                      % ((time.time() - _t0) * 1000, len(str(ans))))
        elif not _LAST_LLM_ERROR:
            _set_last_llm_error('厂商没有返回可用内容（可能是模型名不对或额度不足）')
            llm_trace(_tid, '⑦', '✗ 失败：厂商返回了响应但没有可用内容（choices 为空或 content 为空）'
                      ' 耗时=%dms' % ((time.time() - _t0) * 1000))
        else:
            llm_trace(_tid, '⑦', '✗ 失败 耗时=%dms 原因=%s'
                      % ((time.time() - _t0) * 1000, _LAST_LLM_ERROR))
        return ok, ans
    except Exception as exc:
        logger.warning('LLM 调用失败: %s: %s', type(exc).__name__, str(exc)[:200])
        _set_last_llm_error('%s: %s' % (type(exc).__name__, exc))
        llm_trace(_tid, '✗', '异常中止 耗时=%dms %s: %s'
                  % ((time.time() - _t0) * 1000, type(exc).__name__, str(exc)[:200]))
    return False, None


# 最近一次大模型调用的失败原因。用途：把「为什么没用大模型」如实告诉用户 ——
# 以前失败只写日志，界面上只回一句笼统的"调用失败"，401/模型不存在/超时
# 这三种完全不同的处境长得一模一样，用户没法自己排查。
_LAST_LLM_ERROR = ''


def format_llm_http_error(status, body='', model='', provider='', api_url=''):
    """把厂商的 HTTP 错误翻译成家长能看懂、知道下一步怎么做的一句话。

    背景（2026-12-18）：火山方舟对「未开通模型」返回 HTTP 404 + 一大段英文 JSON
    （ModelNotOpen / Your account ... has not activated the model ...）。直接摊在
    「测试连接」和对话里，家长会以为应用/开发有故障；实际是账号在厂商控制台还没
    开通该模型，属于账号配置问题。认不出的错误返回 None，由调用方保留原始信息。
    """
    raw = str(body or '').strip()
    err_code, err_msg = '', ''
    if raw:
        try:
            j = json.loads(raw)
            if isinstance(j, dict):
                e = j.get('error') if isinstance(j.get('error'), dict) else j
                err_code = str(e.get('code') or e.get('type') or '')
                err_msg = str(e.get('message') or e.get('msg') or '')
        except Exception:
            pass
    status_s = str(status or '').strip()
    hay = ' '.join([status_s, err_code, err_msg, raw]).lower()
    host = ''
    try:
        host = (urllib.parse.urlparse(str(api_url or '')).hostname or '').lower()
    except Exception:
        host = ''
    is_ark = (provider == 'doubao' or host == 'volces.com' or host.endswith('.volces.com')
              or 'ark.cn-' in str(api_url or '') or '火山方舟' in raw or 'ark console' in hay)
    provider_label = '火山方舟' if is_ark else '厂商'
    if not is_ark:
        try:
            tpls = globals().get('PROVIDER_TEMPLATES') or {}
            provider_label = (tpls.get(provider) or {}).get('name') or '厂商'
        except Exception:
            provider_label = '厂商'
    model_name = str(model or '').strip()
    if not model_name:
        for pat in (r'activated the model\s+([A-Za-z0-9][\w.:/\-]*)',
                    r'model\s+["\'“]([^"\'”]+)',
                    r'模型\s*[「"“]?([A-Za-z0-9][\w.:/\-]*)'):
            mm = re.search(pat, err_msg or raw, re.IGNORECASE)
            if mm:
                model_name = mm.group(1).rstrip('.,;:')
                break
    model_disp = ('「%s」' % model_name) if model_name else '当前所选模型'

    _not_open_keys = ('modelnotopen', 'not activated the model', 'has not activated',
                      'activate the model service', 'model_not_open', '模型未开通', '未开通该模型')
    _not_found_keys = ('invalidendpointormodel', 'model_not_found', 'model not exist',
                       'model does not exist', 'no such model', 'unsupported model')
    if any(k in hay for k in _not_open_keys):
        if is_ark:
            msg = ('火山方舟提示：模型%s未开通（你这个火山方舟账号还没有开通它，HTTP %s ModelNotOpen）。'
                   '请到火山方舟控制台 →「开通管理」开通该模型，或在下方改选本账号已开通的模型；'
                   '这不是应用或网络故障。' % (model_disp, status_s or '404'))
        else:
            msg = ('%s提示：模型%s未开通（还没有在当前账号开通，HTTP %s ModelNotOpen）。'
                   '请到厂商控制台开通该模型，或在 AI 配置里改选已开通的模型；这不是应用或网络故障。'
                   % (provider_label, model_disp, status_s or '404'))
        return {'message': msg, 'title': '该模型未在账号开通', 'code': 'model_not_open',
                'model_error': True, 'model': model_name}
    if any(k in hay for k in _not_found_keys):
        if is_ark:
            msg = ('火山方舟提示：找不到模型%s（HTTP %s InvalidEndpointOrModel.NotFound）。'
                   '可能是模型名写错或已下线，请点「从厂商获取」从本账号可用清单里重新选择；'
                   '这不是应用故障。' % (model_disp, status_s or '404'))
        else:
            msg = ('%s提示：找不到模型%s（HTTP %s）。模型名可能写错或已下线，'
                   '请点「从厂商获取」重新选择；这不是应用故障。'
                   % (provider_label, model_disp, status_s or '404'))
        return {'message': msg, 'title': '找不到该模型', 'code': 'model_not_found',
                'model_error': True, 'model': model_name}
    if status_s in ('401', '403'):
        msg = ('API Key 无效、已过期或没有权限（HTTP %s）。请重新复制密钥，保存后再点「测试连接」确认；'
               '这跟模型名和网络无关。' % status_s)
        return {'message': msg, 'title': 'API Key 无效或没有权限', 'code': 'auth_error',
                'model_error': False}
    if status_s == '429':
        msg = ('厂商返回限流或额度不足（HTTP 429）。请检查%s账号余额/调用配额，或稍后再试；'
               '这不是应用故障。' % provider_label)
        return {'message': msg, 'title': '厂商限流或额度不足', 'code': 'rate_limit',
                'model_error': False}
    if status_s.isdigit() and int(status_s) >= 500:
        msg = ('%s服务暂时不可用（HTTP %s），通常是厂商侧波动，不是你的配置或应用故障。请稍后重试。'
               % (provider_label, status_s))
        return {'message': msg, 'title': '厂商服务暂时异常', 'code': 'provider_error',
                'model_error': False}
    if status_s == '404':
        msg = ('接口返回 404（HTTP 404）：请先检查 API 地址是否填写正确；'
               '如果地址无误，也可能是模型未开通或不存在，请点「从厂商获取」重新选择模型。')
        return {'message': msg, 'title': '接口地址或模型可能不对', 'code': 'endpoint_not_found',
                'model_error': False}
    return None


def _sanitize_llm_error(msg) -> str:
    """脱敏 + 压成一行：厂商回显里若带上了凭据，绝不能进界面。

    已知的账号/模型类错误（如方舟 ModelNotOpen）在这里再兜底翻译一次：
    即使调用方只把原始 HTTP 文本传给 _set_last_llm_error，界面也不会出现英文 JSON。
    """
    text = str(msg or '').replace('\n', ' ').replace('\r', ' ').strip()
    try:
        secret = decrypt_api_key(LLM.get('api_key') or '')
    except Exception:
        secret = ''
    if secret and secret in text:
        text = text.replace(secret, '***')
    low = text.lower()
    if any(k in low for k in ('modelnotopen', 'invalidendpointormodel', 'not activated the model')):
        try:
            mm = re.match(r'^HTTP\s+(\d{3})\s*[:：]?\s*(.*)$', text, re.IGNORECASE | re.DOTALL)
            st = mm.group(1) if mm else ''
            body_t = mm.group(2) if mm else text
            info = format_llm_http_error(st, body_t)
            if info:
                text = info['message']
        except Exception:
            pass
    return text[:240]


def _set_last_llm_error(msg) -> None:
    global _LAST_LLM_ERROR
    _LAST_LLM_ERROR = _sanitize_llm_error(msg)


def get_last_llm_error() -> str:
    """最近一次大模型调用失败的真实原因（成功时为空串）。"""
    return _LAST_LLM_ERROR


# ==================== AI 调用链路追踪 ====================
# 背景（2026-10-05）：「配好了却一直走规则引擎」这类问题很难查 —— 链路上有 7 处
# 会静默 return False，最终只留一行 warning，甚至什么都不留（见下）。
# 所以给这条链路加带 **同一 trace id** 的逐跳日志：一次调用从入口到出结果，
# 每跳都写一行，失败时能直接看出**断在哪一跳**，而不用去猜。
#
# 链路上的静默断点（都是历史存在的）：
#   ① _ensure_llm_applied 没同步上配置（Key 解密失败等）
#   ② _call_llm_with_retry：provider 为空 → 直接 (False, None)，无日志
#   ③ _call_llm_with_retry：云端未同意外发 → 直接 (False, None)，无日志
#   ④ call_llm：provider 为空 → 直接 (False, None)，无日志
#   ⑤ _call_openai_compat：非 HTTPS 拦截 → warning，但没说是哪个地址
#   ⑥ _call_openai_compat：HTTPError/URLError 异常上抛 → 被 call_llm 兜住
#   ⑦ call_llm 返回 ok=False 且没抛异常 → 只有一句"厂商没返回可用内容"
# 加了 trace 后，一次失败的日志长这样（trace id 相同，一眼看出断点）：
#   [llm#ab12cd] ① 配置同步 provider=deepseek model=deepseek-v4-flash key=已配 明文长度=35
#   [llm#ab12cd] ② 外发同意 consent_cloud=True 允许
#   [llm#ab12cd] ⑤ 发起请求 POST https://api.deepseek.com/v1/chat/completions model=deepseek-v4-flash
#   [llm#ab12cd] ⑥ HTTP 错误 401 body=...
#   [llm#ab12cd] ✗ 结束 失败 耗时=812ms 原因=HTTPError: HTTP Error 401

_LLM_TRACE_SEQ = 0
_LLM_TRACE_LOCK = None


def _new_trace_id() -> str:
    """生成一次调用的短 trace id（跨进程日志里靠它把同一趟调用的几行串起来）。"""
    global _LLM_TRACE_SEQ
    try:
        if _LLM_TRACE_LOCK is None:
            import threading
            _LLM_TRACE_LOCK = threading.Lock()
        with _LLM_TRACE_LOCK:
            _LLM_TRACE_SEQ = (_LLM_TRACE_SEQ + 1) % 1000000
            seq = _LLM_TRACE_SEQ
    except Exception:
        seq = 0
    import random
    return '%04x%02x' % (random.randint(0, 0xFFFF), seq & 0xFF)


def llm_trace(trace_id, step, msg) -> None:
    """写一行链路日志。

    step 用 ①②③… 标出所处的跳数，方便在日志里顺着读；
    所有经此函数的内容都会过 _sanitize_llm_error（脱敏 + 压成一行 + 截断），
    厂商回显里若带凭据也不会漏进日志。
    """
    try:
        logger.info('[llm#%s] %s %s', trace_id, step, _sanitize_llm_error(msg))
    except Exception:
        pass


def _adjust_chat_payload_for_provider(payload, err_body):
    """按厂商 400 报错提示调整请求体（参照 magpie WithTokenField / 温度降级）。

    新一代 OpenAI 推理模型与部分兼容网关会拒绝旧字段：
      - 「Unsupported parameter: 'max_tokens' ... Use 'max_completion_tokens' instead」
        → max_tokens 改名 max_completion_tokens；
      - 「'temperature' does not support 0.7 ... Only the default (1) value is supported」
        → 去掉 temperature 用默认值。
    只在报错明确指向这些字段时调整，返回新 dict；无需调整返回 None（不盲目重试）。
    """
    if not isinstance(payload, dict) or not err_body:
        return None
    low = str(err_body).lower()
    new = dict(payload)
    changed = False
    if ('max_tokens' in new and 'max_completion_tokens' in low
            and ('unsupported' in low or 'not supported' in low
                 or 'instead' in low or 'use ' in low)):
        new['max_completion_tokens'] = new.pop('max_tokens')
        changed = True
    if ('temperature' in new and 'temperature' in low
            and ('unsupported' in low or 'not support' in low
                 or 'only the default' in low or 'does not support' in low)):
        new.pop('temperature', None)
        changed = True
    if not changed or new == payload:
        return None
    return new


def _post_chat_json(url, payload, headers, trace_id=None, tag=''):
    """统一的 chat/completions HTTP 往返 —— **四条调用路径共用这一份**。

    🔴 为什么必须共用：这段错误处理原本在
        ai_engine._call_ollama / _call_openai_compat
        ai_engine_tooling._round_ollama / _round_openai_compat
    里各写了一遍（共 4 份）。2026-10-10 的故障正是「只给其中 2 份补了
    _set_last_llm_error」—— 工具调用那条路不记原因，界面就只回一句笼统的
    「调用失败」，401 / 模型名错 / 断网三种处境长得一模一样。
    4 份里漏改任何一份都会重演；收敛成一份后，改一处即四条路径同时生效。

    附带修掉一个误导：**进入本次尝试先清空上一次的失败原因**。
    否则「上一次 401、这一次 200 但正文为空」时，界面会把上一次的 401
    当成本次原因展示 —— 用户会照着错误方向去查。

    返回 (ok, parsed_json)。失败时已写好 _set_last_llm_error 并留 trace。
    """
    _set_last_llm_error('')          # 本次尝试的结果才是权威，别让陈年原因留上面
    prefix = ('%s ' % tag) if tag else ''
    attempt_payload = payload
    for attempt in range(3):
        _t0 = time.time()
        if trace_id:
            _mt = attempt_payload.get('max_tokens')
            if _mt is None:
                _mt = attempt_payload.get('max_completion_tokens')
            if _mt is None:
                _mt = (attempt_payload.get('options') or {}).get('num_predict')
            llm_trace(trace_id, '⑤', '%s%sPOST %s model=%s max_tokens=%s timeout=%ss'
                      % (prefix, ('重试%d ' % attempt) if attempt else '',
                         url[:120], attempt_payload.get('model'),
                         _mt, _effective_timeout()))
        try:
            req = urllib.request.Request(
                url, data=json.dumps(attempt_payload).encode('utf-8'), headers=headers)
            with _utils.urlopen_bound(req, timeout=_effective_timeout()) as resp:
                result = json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as he:
            # 最常见也最该被看清的一类：401(密钥) / 404(地址或模型) / 429(限流) / 5xx(厂商侧)
            body = ''
            try:
                body = he.read().decode('utf-8', errors='replace')[:300]
            except Exception:
                pass
            if he.code == 400 and attempt < 2:
                adjusted = _adjust_chat_payload_for_provider(attempt_payload, body)
                if adjusted is not None:
                    if trace_id:
                        llm_trace(trace_id, '⑥b', '%sHTTP 400 字段不兼容，按厂商提示调整后重试'
                                  % prefix)
                    attempt_payload = adjusted
                    continue
            _friendly = format_llm_http_error(
                he.code, body, model=attempt_payload.get('model'),
                provider=LLM.get('provider', ''), api_url=url)
            _set_last_llm_error(_friendly['message'] if _friendly
                                else ('HTTP %s: %s' % (he.code, body)))
            if trace_id:
                llm_trace(trace_id, '⑥', '%sHTTP 错误 status=%s 耗时=%dms body=%s'
                          % (prefix, he.code, (time.time() - _t0) * 1000, body))
            return False, None
        except urllib.error.URLError as ue:
            # 连不上 / DNS / 超时 —— 区分「NAS 出不了网」与「密钥问题」的关键证据
            _set_last_llm_error('网络不可达: %s' % (getattr(ue, 'reason', ue),))
            if trace_id:
                llm_trace(trace_id, '⑥',
                          '%s网络不可达 耗时=%dms reason=%s（服务未启动 / 端口不对 / 出网被挡？）'
                          % (prefix, (time.time() - _t0) * 1000, getattr(ue, 'reason', ue)))
            return False, None
        except (TimeoutError, OSError) as te:
            _set_last_llm_error('超时/连接异常: %s' % (te,))
            if trace_id:
                llm_trace(trace_id, '⑥', '%s超时/连接异常 耗时=%dms %s: %s'
                          % (prefix, (time.time() - _t0) * 1000, type(te).__name__, te))
            return False, None
        except Exception as exc:
            # 响应不是合法 JSON 之类：以前会冒到 call_llm 最外层 except，
            # 现在就地归类，顺带保证工具分支也一定有原因可展示。
            _set_last_llm_error('%s: %s' % (type(exc).__name__, exc))
            if trace_id:
                llm_trace(trace_id, '⑥', '%s异常 %s: %s'
                          % (prefix, type(exc).__name__, str(exc)[:160]))
            return False, None

        if trace_id:
            llm_trace(trace_id, '⑥', '%sHTTP 200 耗时=%dms 响应键=%s'
                      % (prefix, (time.time() - _t0) * 1000,
                         ','.join(list(result.keys())[:6])))
        return True, result
    return False, None


def _check_llm_url(url, trace_id=None):
    """非本地地址必须 HTTPS。四条 HTTP 路径原先各判一遍，一并收敛到这里。

    这里也写 _set_last_llm_error：此前该分支只留一行 warning，不记原因，
    用户看到的就是那句笼统的「调用失败」，根本猜不到是地址没写 https。
    """
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname not in ('localhost', '127.0.0.1', '::1') and parsed.scheme != 'https':
        logger.warning('非本地服务必须使用 HTTPS 地址')
        _set_last_llm_error('非本地地址必须使用 HTTPS：%s' % url[:120])
        if trace_id:
            llm_trace(trace_id, '⑤', '地址校验未通过：%s（host=%s scheme=%s）'
                      % (url[:120], parsed.hostname, parsed.scheme))
        return False
    return True


def _resolve_max_tokens(max_tokens, template):
    """本次请求的回复上限：调用方显式给的 > 全局配置 > 厂商模板默认。

    此前 max_tokens **只读全局配置**，调用方传进来的值被直接丢弃 ——
    ai_writer 里 extract_* 想要 500、full-diary 想要 2000，实测一律按模板默认
    16384 发出去。全局值被用户调小时，长文生成会被无声截断。
    """
    for v in (max_tokens, LLM.get('max_tokens')):
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 0:
            return n
    return template.get('max_output_tokens', 1024)


def _call_ollama(messages, model_override=None, trace_id=None, max_tokens=None):
    """Ollama 本地 API"""
    url = LLM.get('api_url') or PROVIDER_TEMPLATES['ollama']['api_url']
    if not _check_llm_url(url, trace_id):
        return False, None
    payload = {
        'model': model_override or LLM.get('model') or PROVIDER_TEMPLATES['ollama']['default_model'],
        'messages': messages,
        'stream': False,
        'options': {
            'temperature': LLM.get('temperature') or 0.7,
            # 🔴 此前这里收了 max_tokens 参数却没用：调用方（ai_writer 的
            # extract_* 要 500、full-diary 要 2000）的预算被静默丢弃，一律按
            # 模板默认值生成。2026-10-10 修 max_tokens 贯通时只覆盖了
            # openai 兼容路径，ollama 这条被漏掉——同族缺陷的残留。
            # Ollama 的对应参数是 options.num_predict。
            'num_predict': _resolve_max_tokens(max_tokens, PROVIDER_TEMPLATES['ollama']),
        },
    }
    ok, result = _post_chat_json(url, payload, {'Content-Type': 'application/json'},
                                 trace_id=trace_id)
    if not ok:
        return False, None
    if 'message' in result:
        return True, result['message']['content']
    if trace_id:
        llm_trace(trace_id, '⑥', '响应里没有 message 字段，取不到正文')
    return False, None


def _call_openai_compat(messages, model_override=None, trace_id=None, max_tokens=None):
    """OpenAI 兼容格式（DeepSeek、通义千问、Kimi、自定义等）"""
    provider_id = LLM['provider']
    template = PROVIDER_TEMPLATES.get(provider_id, {})

    url = LLM.get('api_url') or template.get('api_url', '')
    model = model_override or LLM.get('model') or template.get('default_model', '')

    if not _check_llm_url(url, trace_id):
        return False, None

    payload = {
        'model': model,
        'messages': messages,
        'temperature': LLM.get('temperature') or 0.7,
        'max_tokens': _resolve_max_tokens(max_tokens, template),
    }
    # 解密 API Key（存储时加密）
    api_key_plain = decrypt_api_key(LLM.get('api_key', ''))

    # 构建请求头
    auth_header = template.get('auth_header', 'Authorization')
    auth_format = template.get('auth_format', 'Bearer {api_key}')
    headers = {'Content-Type': 'application/json'}
    if auth_header and auth_format:
        headers[auth_header] = auth_format.format(api_key=api_key_plain)

    # 额外请求头（如 Anthropic 需要版本号）
    headers.update(template.get('extra_headers', {}))

    ok, result = _post_chat_json(url, payload, headers, trace_id=trace_id)
    if not ok:
        return False, None
    if 'choices' in result and result['choices']:
        try:
            content = result['choices'][0]['message']['content']
        except (KeyError, IndexError, TypeError) as ex:
            if trace_id:
                llm_trace(trace_id, '⑥', '响应结构异常，取 content 失败: %s' % ex)
            return False, None
        return True, content
    return False, None




def chat_with_llm(question, db=None, baby_id=None):
    """优先 LLM，失败回退规则引擎"""
    # 构建宝宝数据上下文
    context = None
    if db and baby_id:
        try:
            baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
            if baby:
                age = get_age_months(baby['birthday'])
                growth = db.execute(
                    'SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date DESC LIMIT 1',
                    (baby_id,)
                ).fetchone()
                parts = [f'月龄{age}个月']
                if growth:
                    if growth['weight']: parts.append(f'体重{growth["weight"]}kg')
                    if growth['height']: parts.append(f'身高{growth["height"]}cm')
                context = '，'.join(parts)
        except Exception as exc:
            logger.warning('构建宝宝上下文失败: %s: %s', type(exc).__name__, str(exc)[:200])

    # 尝试 LLM（云端厂商需先取得用户同意）
    if LLM.get('provider') not in ('', None, 'ollama', 'lmstudio') and not LLM.get('consent_cloud'):
        return chat_response(question, db, baby_id)

    if LLM['provider']:
        ok, answer = call_llm(question, context)
        if ok:
            return answer

    # 回退规则引擎
    return chat_response(question, db, baby_id)


def llm_usability():
    """聊天输入到底能不能用 —— **全应用唯一的判据**。

    为什么要单独一个函数：2026-10-11 用户明确要求「规则引擎和 AI 分开」——
    规则引擎只服务点击回复（快捷按钮），聊天输入是纯 AI，没配好就**不给用**，
    不许再悄悄拿规则引擎顶上冒充 AI 的回答。

    于是前端要禁用输入框、后端要拒绝发起调用，两处必须用**同一个判据**，
    否则会出现「界面说能用、点了没反应」或者反过来。
    判据与 ai_client._call_llm_with_retry 的拦截条件严格一致，
    并额外要求云端厂商必须填了 Key（没 Key 只会拿到 401，不如提前说清）。

    返回 (usable: bool, reason: str, need_config: bool)
      need_config=True 表示这是**没配好**（去设置就能解决），
      False 表示配置看着没问题、但这次调用失败（可重试/查网络）。
    """
    provider = (LLM.get('provider') or '').strip()
    if not provider:
        return False, '还没有配置大模型：请到 设置 → AI 大模型 选择厂商并填入 API Key', True

    # 配置里存着「已撤下/跑不通」的厂商时，直接说清楚（迭代 30）。
    # 改前错在哪：模板留着、Key 也配了，判据一路放行 → 界面显示能用，
    # 每次提问都失败，回的还是笼统的「调用失败」。现在从判定层就拦住。
    _tpl_now0 = PROVIDER_TEMPLATES.get(provider) or {}
    if _tpl_now0.get('selectable') is False:
        return False, ('当前厂商（%s）暂不支持：请到 设置 → AI 大模型 改选其它厂商'
                       % _tpl_now0.get('name', provider)), True

    is_local = provider in ('ollama', 'lmstudio')
    try:
        key_ok = bool(decrypt_api_key(LLM.get('api_key') or ''))
    except Exception:
        key_ok = bool(LLM.get('api_key'))

    if not is_local and not LLM.get('consent_cloud'):
        return False, ('云端大模型需要先勾选「同意数据发送至云端」：'
                       '设置 → AI 大模型 → 勾选后保存'), True
    if not is_local and not key_ok:
        return False, '没有填入 API Key：请到 设置 → AI 大模型 填入后保存', True
    # 地址：聚合/中转/自定义厂商的地址是用户自己填的，一个都没填就等于没配。
    # 改前错在哪：这种情况会一路走到 _check_llm_url('')，界面回
    # 「非本地地址必须使用 HTTPS：」—— 用户明明没填地址，却被告知协议不对。
    _tpl_now = PROVIDER_TEMPLATES.get(provider, {}) or {}
    if not (LLM.get('api_url') or '').strip() and not (LLM.get('base_url') or '').strip() \
            and not (_tpl_now.get('api_url') or '').strip():
        return False, ('还没有填 API 地址：请到 设置 → AI 大模型 填 Base URL'
                       '（写到 /v1 即可，后面的路径会自动补）'), True
    backend = (LLM.get('model') or '').strip()
    if not backend:
        return False, '还没有选择模型：请到 设置 → AI 大模型 选择模型后保存', True
    return True, '', False


def get_llm_status():
    """获取 LLM 状态（不含 API Key 明文，只返回脱敏状态）"""
    provider = LLM['provider']
    api_key_stored = LLM.get('api_key', '')
    api_key_plain = decrypt_api_key(api_key_stored) if api_key_stored else ''
    api_key_configured = bool(api_key_plain)
    
    # 获取当前提供商的自定义模型
    custom_models_dict = LLM.get('custom_models', {})
    if isinstance(custom_models_dict, list):
        custom_models_dict = {provider: custom_models_dict} if provider else {}
    current_custom = custom_models_dict.get(provider, [])

    # 「从厂商获取」到的模型清单：设置页据此把下拉框补全。
    # 不补的后果很具体：用户挑了一个厂商新上的模型保存成功，下次打开设置页时
    # 下拉框里没有它 ⇒ 选不中 ⇒ 再点一次「保存」就把模型换成了第一个选项。
    discovered_dict = LLM.get('discovered_models', {})
    if not isinstance(discovered_dict, dict):
        discovered_dict = {}
    current_discovered = [str(m) for m in (discovered_dict.get(provider) or [])]
    
    base = {
        'temperature': LLM.get('temperature', 0.7),
        'max_tokens': LLM.get('max_tokens', 0),
        'timeout': LLM.get('timeout', 30),
        'system_prompt': LLM.get('system_prompt', ''),
        'consent_cloud': LLM.get('consent_cloud', False),
        # 对话内直接记录授权（默认开启）：设置页回填开关 + 小萌发送前读这一位。
        # 旧配置（升级上来的）没有这个 key 时按开启算——新功能默认就是要用的。
        'ai_record_authorized': LLM.get('ai_record_authorized', True),
        'vision_enabled': LLM.get('vision_enabled', False),
        'api_url': LLM.get('api_url', ''),
        'base_url': LLM.get('base_url', ''),
        # 只暴露「是否已配置」，不再返回前后缀掩码——掩码仍泄露 key 前缀/后缀
        'api_key_configured': api_key_configured,
        'api_key_masked': '****' if api_key_configured else '',
        'custom_models': current_custom,
        'discovered_models': current_discovered,
        # 备用模型链：设置页回填 + 界面说明"主模型挂了会自动切到谁"
        'fallback_models': list(LLM.get('fallback_models') or []),
    }
    if not provider:
        return {'enabled': False, 'provider': '', 'model': '', 'provider_name': '', **base}

    template = PROVIDER_TEMPLATES.get(provider, {})
    status = {
        'enabled': True,
        'provider': provider,
        'model': LLM.get('model') or template.get('default_model', ''),
        'vision_model': LLM.get('vision_model') or template.get('default_vision_model', ''),
        'provider_name': template.get('name', provider),
        'base_url': LLM.get('base_url') or template.get('base_url', ''),
        **base,
    }

    # 本地服务额外返回已安装的模型列表
    if provider == 'ollama':
        ok, result = get_ollama_models()
        if ok:
            status['local_models'] = result
        else:
            status['local_models'] = []
            status['local_models_error'] = result
    elif provider == 'lmstudio':
        ok, result = get_lmstudio_models()
        if ok:
            status['local_models'] = result
        else:
            status['local_models'] = []
            status['local_models_error'] = result

    return status


def _derive_api_url(base_url, provider, protocol=None):
    """按 base_url 推导「一次对话请求」的地址，保证 /v1 之类的版本段只出现一次。

    改前错在哪（迭代 29，真机实测）：设置页里 OpenAI 兼容的 base_url 家长习惯写到
    /v1（https://api.deepseek.com/v1），旧代码一律 `f'{base_url}/v1/chat/completions'`，
    真机上 LLM['api_url'] 落成 https://api.deepseek.com/v1/v1/chat/completions ——
    请求打到不存在的路径，小萌只能退回规则引擎，界面上看是「模型配了却不说话」。
    同一个坑还覆盖火山方舟（/api/v3）、智谱（/api/paas/v4）、DashScope
    （/compatible-mode/v1）：都自带版本段，一律被拼成两段。

    迭代 30 补的第二个坑（协议）：Anthropic 的对话端点是 **/v1/messages**，
    不是 /chat/completions。旧规则一律补 /chat/completions，于是设置页里
    anthropic 的 base_url 一保存，api_url 就从模板里的 /v1/messages 被改成
    /v1/chat/completions —— 一保存就把地址改坏。现在端点段由 protocol 决定。

    规则（从窄到宽）：
      1. 已经是完整端点（…/chat/completions、…/messages）→ 原样用，不再拼；
      2. ollama → 补 /api/chat（它没有 /v1 概念）；
      3. base_url 已带版本段（/v1、/v2、/v3、/v4、/compatible-mode/v1…）→ 只补端点段；
      4. 其余（裸域名、自建网关根路径）→ 补 /v1/端点段。
    端点段：protocol=anthropic → /messages；其余 → /chat/completions。
    无法判断时宁可按 4 处理：那是 OpenAI 兼容接口最常见的形状。
    """
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return ""
    low = base.lower()
    if low.endswith("/chat/completions") or low.endswith("/messages"):
        return base
    if (provider or "") == "ollama":
        return base if low.endswith("/api/chat") else base + "/api/chat"
    proto = (protocol or (PROVIDER_TEMPLATES.get(provider or "") or {}).get("protocol") or "openai")
    tail = "/messages" if str(proto).lower() == "anthropic" else "/chat/completions"
    if re.search(r"/(v\d+(?:[a-z0-9._-]*)|compatible-mode/v\d+)$", low):
        return base + tail
    if low.endswith("/openai"):        # Gemini 的 /v1beta/openai OpenAI 兼容端点
        return base + tail
    return base + "/v1" + tail


def configure_llm(config):
    """更新 LLM 配置（自动加密 API Key）

    ⚠ 所有值都在这里做**运行时收口**（见 _coerce_llm_config_value 的说明）：
      前端 POST 过来的是裸 dict、没有任何 schema，实测能存进
      temperature="abc" / max_tokens=-5 / timeout="x" / model="乱写的"，
      它们会一路进到发给厂商的 payload 里变成 400/404，
      而界面显示的是"配置已更新"。这里拦在落库前。
    """
    global LLM
    coerced = []          # 收口说明，逐条落日志（静默归一用户是看不见的）
    prev_provider = LLM.get('provider') or ''

    with _llm_lock:
        # 处理自定义模型列表 - 按提供商持久化
        if 'custom_models' in config and 'provider' in config:
            provider = config['provider']
            new_custom = config.get('custom_models', [])
            if isinstance(new_custom, list):
                # 确保 custom_models 是 dict 格式
                if not isinstance(LLM.get('custom_models'), dict):
                    LLM['custom_models'] = {}
                # 更新当前提供商的自定义模型
                LLM['custom_models'][provider] = [str(m).strip() for m in new_custom if m and len(str(m).strip()) < 100]

        # ---- 厂商模型清单缓存（2026-12-16）----
        # 只由「从厂商获取」端点写入，前端不参与：几十个模型名不必每次保存都来回传。
        # ⚠ 必须在下面「模型名存在性收口」**之前**落进内存，否则刚获取到的模型
        #   会被 _resolve_model_choice 判成"不在清单里"，一保存就回落默认模型。
        if 'discovered_models' in config:
            dm, dm_changed, dm_why = _normalize_discovered_models(config.get('discovered_models'))
            if dm_changed:
                coerced.append(dm_why)
            LLM['discovered_models'] = dm

        for k, v in config.items():
            if k in LLM and k not in ('custom_models', 'discovered_models'):  # 这两个已单独处理
                # API Key 需要加密存储
                if k == 'api_key' and v:
                    LLM[k] = encrypt_api_key(v)
                    continue
                # 🔴 数值型收口：越界/脏类型归一到安全值（2026-10-05）
                v, changed, why = _coerce_llm_config_value(k, v)
                if changed:
                    coerced.append(why)
                LLM[k] = v

        # ---- 模型名存在性收口：不在该厂商清单里就回落默认模型 ----
        # ⚠ 必须在 provider 已落库**之后**做：要用刚写进去的 provider 去查清单。
        cur_provider = LLM.get('provider') or ''
        if cur_provider and cur_provider in PROVIDER_TEMPLATES:
            if 'model' in config:
                m, changed, why = _resolve_model_choice(cur_provider, config.get('model') or '', 'models')
                if changed:
                    LLM['model'] = m
                    coerced.append(why)
            if 'vision_model' in config:
                vm, changed, why = _resolve_model_choice(
                    cur_provider, config.get('vision_model') or '', 'vision_models')
                if changed:
                    LLM['vision_model'] = vm
                    coerced.append(why)
            # 🔴 开了视觉却没有任何可用视觉模型 ⇒ 必然失败，直接把开关关掉。
            #   否则界面显示"已启用视觉"，每次带图的问答都在请求层报错。
            if LLM.get('vision_enabled') and not (LLM.get('vision_model') or ''):
                LLM['vision_enabled'] = False
                coerced.append('vision_enabled 为真但没有可用视觉模型，已自动关闭视觉功能')

        # ---- 备用模型链收口（2026-12-16）----
        # ① 不能把主模型自己列成备用：那等于"失败了再问同一个"，只会白等两轮超时。
        # ② 旧配置里这一位可能是字符串/None（手改库、老版本回灌），统一成 list。
        fb_raw = LLM.get('fallback_models')
        fb, _fb_changed, _fb_why = _normalize_fallback_models(fb_raw)
        fb = [m for m in fb if m and m != (LLM.get('model') or '')]
        if fb != fb_raw:
            if fb_raw not in (None, [], ''):
                coerced.append('fallback_models 已归一（去空/去重/去主模型/限 %d 个）'
                               % _MAX_FALLBACK_MODELS)
            LLM['fallback_models'] = fb

        # ---- 换厂商时地址必须跟着换（2026-12-17，上线前审计）----
        # 改前错在哪：设置的请求里若没带地址（脚本、旧版前端、以及「自定义」
        # 这种模板没有默认地址的厂商），LLM 里会**留着上一个厂商的 base_url/api_url**，
        # 于是 Key 换成新厂商、请求还发到旧厂商 —— 现象是「换了 Key 却还是旧模型在回话」
        # 或直接 401/404。判据：地址为空，或**等于上一个厂商模板里的那个默认地址**
        # （= 用户没自己改过）⇒ 换成新厂商的默认地址；用户真填过自定义地址的保留。
        provider_changed = bool(config.get('provider')) and config.get('provider') != prev_provider
        if provider_changed:
            old_tpl = PROVIDER_TEMPLATES.get(prev_provider, {}) or {}
            new_tpl = PROVIDER_TEMPLATES.get(LLM.get('provider') or '', {}) or {}
            if (config.get('base_url') or '') in ('', old_tpl.get('base_url', '')):
                LLM['base_url'] = new_tpl.get('base_url', '')
            if (config.get('api_url') or '') in ('', old_tpl.get('api_url', '')):
                LLM['api_url'] = new_tpl.get('api_url', '')
            coerced.append('切换厂商 %s→%s，地址已跟随新厂商模板'
                           % (prev_provider or '(空)', LLM.get('provider') or '(空)'))

        # 如果设置了 base_url，自动更新 api_url（如果用户没有自定义 api_url）
        if 'base_url' in config and config.get('base_url'):
            base_url = config['base_url'].rstrip('/')
            provider = LLM.get('provider', '')
            template = PROVIDER_TEMPLATES.get(provider, {})
            # 只有当 api_url 为空或与模板相同时才自动更新
            if not LLM.get('api_url') or LLM.get('api_url') == template.get('api_url', ''):
                # 根据 base_url 推导 api_url（迭代 29：改走 _derive_api_url，/v1 不再拼两遍）
                derived = _derive_api_url(base_url, provider)
                if derived:
                    LLM['api_url'] = derived

    # 收口说明一律走 trace：用户界面上看到的是"配置已更新"，
    # 真正被改过的细节只在这里能查到（grep '配置收口'）。
    if coerced:
        for why in coerced:
            logger.warning('LLM 配置收口: %s', why)
        try:
            from ai_engine import llm_trace
            llm_trace(_new_trace_id(), '⛔', '配置收口 %d 项：%s' % (len(coerced), '；'.join(coerced)))
        except Exception:
            pass
    return LLM


def get_provider_templates():
    """获取所有内置厂商模板（供前端下拉选择），包含用户自定义模型"""
    templates = {}
    custom_models_dict = LLM.get('custom_models', {})
    if isinstance(custom_models_dict, list):
        # 兼容旧格式：列表转为字典
        custom_models_dict = {LLM.get('provider', ''): custom_models_dict}

    for id, t in PROVIDER_TEMPLATES.items():
        # 跑不通的厂商不摆进选择列表（见 anthropic 模板上的说明）。
        # 模板本身仍保留：旧配置读回、地址推导都还要用它。
        if t.get('selectable') is False:
            continue
        # 合并内置模型和用户自定义模型
        all_models = list(t.get('models', []))
        provider_custom = custom_models_dict.get(id, [])
        for cm in provider_custom:
            if cm and cm not in all_models:
                all_models.append(cm)

        templates[id] = {
            'name': t['name'],
            'group': t.get('group', 'custom'),
            'protocol': t.get('protocol', 'openai'),
            'base_url': t.get('base_url', ''),
            'api_url': t.get('api_url', ''),
            'models': all_models,
            'default_model': t.get('default_model', ''),
            'vision_models': t.get('vision_models', []),
            'default_vision_model': t.get('default_vision_model', ''),
            'needs_api_key': id not in ('ollama', 'lmstudio'),
            'model_hint': t.get('model_hint', ''),
            'auth_header': t.get('auth_header', 'Authorization'),
        }
    return templates


def get_provider_groups():
    """获取提供商分组信息（供前端分组显示）。

    只列**可选**厂商：分组里若混进跑不通的（anthropic），前端就会在
    「国际厂商」下摆一个选了必然失败的选择项。
    """
    return [
        {
            'id': g['id'],
            'name': g['name'],
            'providers': [p for p in g['providers']
                          if p in PROVIDER_TEMPLATES
                          and PROVIDER_TEMPLATES[p].get('selectable') is not False]
        }
        for g in PROVIDER_GROUPS
    ]


def get_ollama_models(api_url=None):
    """
    获取 Ollama 本地已安装的模型列表
    返回: (success, models_list 或 error_message)
    """
    import urllib.request
    import urllib.parse

    url = api_url or LLM.get('api_url') or PROVIDER_TEMPLATES['ollama']['api_url']
    parsed = urllib.parse.urlparse(url)

    # 安全：仅允许本地地址
    if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        return False, '仅支持本地 Ollama'

    try:
        # 从 /api/chat 地址推导出 /api/tags
        base_url = url.rsplit('/api/chat', 1)[0]
        tags_url = base_url + '/api/tags'
        req = urllib.request.Request(tags_url)
        with _utils.urlopen_bound(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            models = [m.get('name', '') for m in data.get('models', []) if m.get('name')]
            return True, models
    except Exception as e:
        return False, f'无法连接 Ollama: {str(e)[:100]}'


def get_lmstudio_models(api_url=None):
    """
    获取 LM Studio 本地已加载的模型列表
    返回: (success, models_list 或 error_message)
    """
    import urllib.request
    import urllib.parse

    url = api_url or LLM.get('api_url') or PROVIDER_TEMPLATES['lmstudio']['api_url']
    parsed = urllib.parse.urlparse(url)

    # 安全：仅允许本地地址
    if parsed.hostname not in ('localhost', '127.0.0.1', '::1'):
        return False, '仅支持本地 LM Studio'

    try:
        # 从 /v1/chat/completions 推导出 /v1/models
        base_url = url.rsplit('/v1/chat/completions', 1)[0]
        models_url = base_url + '/v1/models'
        req = urllib.request.Request(models_url)
        with _utils.urlopen_bound(req, timeout=5) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            models = [m.get('id', '') for m in data.get('data', []) if m.get('id')]
            return True, models
    except Exception as e:
        return False, f'无法连接 LM Studio: {str(e)[:100]}'


def test_llm_connection():
    """
    测试当前 LLM 配置是否可用
    返回: (success, message, response)
    """
    if not LLM.get('provider'):
        return False, '未配置 LLM', None

    try:
        ok, answer = call_llm('你好，请回复"连接成功"三个字。')
        if ok:
            return True, '连接成功', answer[:200] if answer else ''
        else:
            return False, 'LLM 调用失败，请检查配置', None
    except Exception as e:
        return False, f'连接失败: {str(e)[:200]}', None


# ==================== 周报/月报生成引擎 ====================

def generate_weekly_report(db, baby_id):
    """生成周报"""
    return _generate_period_report(db, baby_id, days=7, period_name='周')


def generate_monthly_report(db, baby_id):
    """生成月报"""
    return _generate_period_report(db, baby_id, days=30, period_name='月')


def _generate_period_report(db, baby_id, days, period_name):
    """生成指定周期的报告"""
    baby = db.execute('SELECT * FROM babies WHERE id = ?', (baby_id,)).fetchone()
    if not baby:
        return {'success': False, 'message': '宝宝不存在'}

    baby = dict(baby)
    age_months = get_age_months(baby.get('birthday', ''))
    today = datetime.datetime.now().date()
    start_date = today - datetime.timedelta(days=days)
    start_str = start_date.strftime('%Y-%m-%d')

    # === 生长数据 ===
    growth_all = db.execute(
        'SELECT * FROM growth_records WHERE baby_id = ? ORDER BY record_date', (baby_id,)
    ).fetchall()
    growth_period = [dict(r) for r in growth_all if r['record_date'] >= start_str]
    growth_latest = growth_period[-1] if growth_period else (dict(growth_all[-1]) if growth_all else None)

    growth_stats = None
    if len(growth_period) >= 2:
        first = growth_period[0]
        last = growth_period[-1]
        growth_stats = {
            'weight_change': round((last['weight'] or 0) - (first['weight'] or 0), 2) if last.get('weight') and first.get('weight') else None,
            'height_change': round((last['height'] or 0) - (first['height'] or 0), 1) if last.get('height') and first.get('height') else None,
            'record_count': len(growth_period),
        }

    # === 喂养数据 ===
    feeding_period = db.execute(
        """SELECT * FROM feeding_records WHERE baby_id = ?
           AND date(start_time) >= ? ORDER BY start_time""",
        (baby_id, start_str)
    ).fetchall()
    feeding_list = [dict(r) for r in feeding_period]

    feeding_stats = None
    if feeding_list:
        total_feedings = len(feeding_list)
        daily_avg = round(total_feedings / days, 1)
        # 🔴 同上：total_amount/avg_amount 在文案里带 ml，排除 solid 的克数
        # 且只收「记了毫升数」的条目（迭代 25）：亲喂/没填 amount 的条目 amount 是 NULL，
        # 以前被当成 0 混进来 —— 纯亲喂一周会被念成「总奶量 0ml」「平均每次 0ml」，
        # 混合喂养的平均每次奶量也被拉低（120ml 的瓶喂被念成「平均 40ml」）。
        # `_answer_feeding` / `analyze_feeding` 早就只算 amount>0 的奶瓶条，
        # 周报是唯一漏掉这条口径的地方，也是唯一会把它们念出来的地方。
        amounts = []
        milk_feeds = 0
        for r in feeding_list:
            if (r.get('feeding_type') or '') not in MILK_FEEDING_TYPES:
                continue
            milk_feeds += 1
            try:
                amt = float(r.get('amount') or 0)
            except (TypeError, ValueError):
                continue
            if amt > 0:
                amounts.append(amt)
        amount_feeds = len(amounts)
        # 只数「奶喂养里没记毫升数」的条目：辅食的克数本来就不是奶量，
        # 算进来会让「另有 N 次没记毫升数」把辅食也当成漏记。
        unmeasured_feeds = milk_feeds - amount_feeds
        avg_amount = round(sum(amounts) / amount_feeds, 0) if amounts else None
        total_amount = sum(amounts) if amounts else None

        # 喂养类型分布
        types = {}
        for r in feeding_list:
            t = r.get('feeding_type', '未知')
            types[t] = types.get(t, 0) + 1

        feeding_stats = {
            'total': total_feedings,
            'daily_avg': daily_avg,
            'avg_amount': avg_amount,
            'total_amount': total_amount,
            # 有几条记了毫升数、有几条没有（多为母乳直接喂或家长没填量）。
            # 报「总奶量」时必须带上这两个数，否则读者会以为覆盖了全部喂养。
            'amount_feeds': amount_feeds,
            'unmeasured_feeds': unmeasured_feeds,
            'type_distribution': types,
        }

    # === 睡眠数据 ===
    # 日归属 wake-day：整觉归醒来日；SQL 同 sleep_utils.SLEEP_DAY_EXPR
    # 加明天上界：误填成未来醒来的记录不能算进本期报告。
    _tomorrow_str = (today + datetime.timedelta(days=1)).strftime('%Y-%m-%d')
    sleep_period = db.execute(
        f"""SELECT * FROM sleep_records WHERE baby_id = ?
           AND {SLEEP_DAY_EXPR} >= ? AND {SLEEP_DAY_EXPR} < ? ORDER BY start_time""",
        (baby_id, start_str, _tomorrow_str)
    ).fetchall()
    sleep_list = [dict(r) for r in sleep_period]

    sleep_stats = None
    if sleep_list:
        total_minutes = sum(r.get('duration_minutes', 0) or 0 for r in sleep_list)
        # 日均分母 = 有睡眠记录的天数，不是窗口天数（与睡眠页达标卡 / BISQ / 对话
        # 「近7天日均」同一口径）。只记了 2 天、每天实睡 13 小时的周报，除以 7
        # 会写成「日均睡眠 3.7 小时」，把记录覆盖率说成睡眠不足。
        _sleep_day_totals = {}
        for r in sleep_list:
            _d = _sleep_wake_day(r)
            if _d:
                _sleep_day_totals[_d] = _sleep_day_totals.get(_d, 0) + (r.get('duration_minutes') or 0)
        sleep_days_with_data = sum(1 for v in _sleep_day_totals.values() if v > 0)
        daily_avg_hours = round(total_minutes / sleep_days_with_data / 60, 1) if sleep_days_with_data else 0.0
        avg_quality = None
        qualities = [r.get('sleep_quality') for r in sleep_list if r.get('sleep_quality')]
        if qualities:
            quality_map = {'优': 3, '良': 2, '中': 1, '差': 0}
            avg_score = sum(quality_map.get(q, 2) for q in qualities) / len(qualities)
            avg_quality = '优' if avg_score > 2.5 else '良' if avg_score > 1.5 else '中' if avg_score > 0.5 else '差'

        sleep_stats = {
            'total_records': len(sleep_list),
            'daily_avg_hours': daily_avg_hours,
            'days_with_data': sleep_days_with_data,
            'window_days': days,
            'avg_quality': avg_quality,
        }

    # === AI 总结 ===
    summary = _generate_report_summary(baby, age_months, growth_stats, feeding_stats, sleep_stats, period_name)

    return {
        'success': True,
        'period': period_name,
        'days': days,
        'baby': baby,
        'age_months': age_months,
        'date_range': {
            'start': start_str,
            'end': today.strftime('%Y-%m-%d'),
        },
        'growth': growth_stats,
        'feeding': feeding_stats,
        'sleep': sleep_stats,
        'summary': summary,
        'generated_at': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def _generate_report_summary(baby, age_months, growth, feeding, sleep, period_name):
    """生成报告文字总结"""
    parts = []

    # 生长总结
    if growth:
        if growth.get('weight_change') is not None:
            wc = growth['weight_change']
            if wc > 0:
                parts.append(f"本{period_name}体重增长 {wc:.2f}kg，发育良好。")
            elif wc < 0:
                parts.append(f"本{period_name}体重下降 {abs(wc):.2f}kg，建议关注喂养情况。")
            else:
                parts.append(f"本{period_name}体重无变化。")
        if growth.get('height_change') is not None:
            hc = growth['height_change']
            if hc > 0:
                parts.append(f"身高增长 {hc:.1f}cm。")
    else:
        parts.append(f"本{period_name}暂无生长记录，建议定期测量。")

    # 喂养总结
    if feeding:
        # 奶量只说「记了毫升数的那部分」，并交代还有几次没量（迭代 25）。
        # 以前这里固定写「总奶量 X ml」：纯亲喂时 X=0，家长看到「总奶量 0ml」；
        # 混合喂养时 X 只含瓶喂，却被当成全部喂养的量。
        parts.append(f"共喂养 {feeding['total']} 次，日均 {feeding['daily_avg']} 次。")
        if feeding.get('total_amount') is not None:
            parts.append(f"其中 {feeding['amount_feeds']} 次记了毫升数，"
                         f"合计 {feeding['total_amount']:.0f}ml、平均每次 {feeding['avg_amount']:.0f}ml。")
            if feeding.get('unmeasured_feeds'):
                parts.append(f"另有 {feeding['unmeasured_feeds']} 次没记毫升数"
                             f"（多为母乳直接喂），不计入毫升总量、也不折算成 0ml。")
        elif feeding.get('unmeasured_feeds'):
            parts.append(f"这 {feeding['unmeasured_feeds']} 次喂养都没有记毫升数"
                         f"（多为母乳直接喂），无法统计总奶量。")
    else:
        parts.append(f"本{period_name}暂无喂养记录。")

    # 睡眠总结
    if sleep:
        _dd = sleep.get('days_with_data')
        _cov = f"（按 {_dd} 天有记录统计）" if _dd and sleep.get('window_days') and _dd < sleep['window_days'] else ""
        parts.append(f"日均睡眠 {sleep['daily_avg_hours']} 小时{_cov}，平均质量 {sleep['avg_quality'] or '未知'}。")
    else:
        parts.append(f"本{period_name}暂无睡眠记录。")

    return ' '.join(parts) + '\n—— 以上内容仅供参考，不构成医疗建议，如有异常请咨询儿科医生。'


# ==================== 聊天历史管理 ====================

def init_chat_history_table(db):
    """初始化聊天历史表"""
    db.execute('''
        CREATE TABLE IF NOT EXISTS chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            baby_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (baby_id) REFERENCES babies(id)
        )
    ''')
    db.commit()


def save_chat_message(db, baby_id, role, content):
    """保存聊天消息"""
    db.execute(
        'INSERT INTO chat_history (baby_id, role, content) VALUES (?, ?, ?)',
        (baby_id, role, content)
    )
    db.commit()


def get_chat_history(db, baby_id, limit=50):
    """获取聊天历史（最近 N 条）"""
    rows = db.execute(
        """SELECT role, content, created_at FROM chat_history
           WHERE baby_id = ? ORDER BY id DESC LIMIT ?""",
        (baby_id, limit)
    ).fetchall()
    return [
        {'role': r['role'], 'content': r['content'], 'created_at': r['created_at']}
        for r in reversed(rows)
    ]


def clear_chat_history(db, baby_id):
    """清除聊天历史"""
    db.execute('DELETE FROM chat_history WHERE baby_id = ?', (baby_id,))
    db.commit()


def get_chat_context(db, baby_id, limit=10):
    """
    获取多轮对话上下文（传给 LLM 的历史消息）
    返回 OpenAI 格式的消息列表
    """
    rows = db.execute(
        """SELECT role, content FROM chat_history
           WHERE baby_id = ? AND role IN ('user','assistant')
           ORDER BY id DESC LIMIT ?""",
        (baby_id, limit)
    ).fetchall()
    # 反转顺序（从旧到新）
    return [
        {'role': r['role'], 'content': r['content']}
        for r in reversed(rows)
    ]
