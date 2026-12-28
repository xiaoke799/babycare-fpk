#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
集中管理所有魔法数字、配置常量和业务规则常量。
避免在代码中散落硬编码值，便于统一调整和维护。
"""

import os

# ==================== 路径配置 ====================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
VENDOR_DIR = os.path.join(BASE_DIR, "vendor")
DATA_DIR = os.environ.get("BABYCARE_DATA_DIR", "/var/apps/babycare-fpk/var")
CONFIG_DIR = os.environ.get("BABYCARE_CONFIG_DIR", "/var/apps/babycare-fpk/etc")
DB_PATH = os.environ.get("BABYCARE_DB_PATH", os.path.join(DATA_DIR, "babycare.db"))
WHO_DB_PATH = os.environ.get("BABYCARE_WHO_DB_PATH", os.path.join(BASE_DIR, "who_data.db"))

# ==================== 应用信息 ====================

def _read_manifest_version(base_dir=None, apps_dir="/var/apps"):
    """从包根 manifest 读 version —— **唯一真值来源**。

    ⚠ 别再写死一个版本字符串：以前这里硬编码 "0.0.1"、manifest 写 "0.0.2"，
    注释说"发布新版本时两处一起改"，结果两处立刻走岔 —— 设置页「系统诊断」里
    无论装的是哪个版本都恒显示「育儿宝 v0.0.1」，用户按版本号排查问题会被带偏。
    现在改成运行时读 manifest：官方件与源码树都读得到，不再有第二份事实。
    读不到（权限/路径异常）才退回空串，并且**不假装是某个真实版本号**。

    三种布局都要覆盖：
      · 源码树：<root>/manifest          （backend 在 <root>/app/backend，从 backend 往上找 3 层）
      · 便携解包：<app>/manifest          （backend 与 app.tgz 解出来的目录同级）
      · fnOS 应用中心安装：代码在 /vol1/@appcenter/<pkg>/backend，
        而 manifest 在 /var/apps/<pkg>/manifest（与 target 符号链接同级）。
        ⚠ 2026-12-19 真机复测：只沿代码所在路径往上找，真机上永远找不到 manifest，
        关于页一直显示「版本 —」。这里按包名 + target 符号链接反查补齐。
    """
    base = os.path.abspath(base_dir or BASE_DIR)
    start = os.path.dirname(base)
    candidates = []
    cur = start
    for _ in range(3):
        candidates.append(os.path.join(cur, "manifest"))
        candidates.append(os.path.join(cur, "app", "manifest"))
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    app_root = os.path.realpath(start)
    pkg_name = os.path.basename(app_root)
    if pkg_name:
        candidates.append(os.path.join(apps_dir, pkg_name, "manifest"))
    try:
        for entry in sorted(os.listdir(apps_dir)):
            base_app = os.path.join(apps_dir, entry)
            if os.path.realpath(os.path.join(base_app, "target")) == app_root:
                candidates.append(os.path.join(base_app, "manifest"))
    except OSError:
        pass
    for candidate in candidates:
        try:
            with open(candidate, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    # fnpack / 应用中心写出的 manifest 是 `version = 0.0.10`（等号两侧有空格），
                    # 不能再只认 `version=` 前缀，否则真机上照样读不到。
                    if "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    if k.strip() == "version":
                        v = v.strip()
                        if v:
                            return v
        except OSError:
            continue
    return ""


# 环境变量优先（CI 可注入）；否则读 manifest；都拿不到就是空串
APP_VERSION = os.environ.get("BABYCARE_APP_VERSION") or _read_manifest_version()
APP_NAME = "育儿宝"

# ==================== 数据库配置 ====================

DB_BUSY_TIMEOUT_MS = 5000
DB_MAX_RETRIES = 3
DB_RETRY_DELAY_BASE = 0.1

# ==================== 安全配置 ====================

SECRET_KEY = os.environ.get("BABYCARE_SECRET_KEY", "")
SESSION_LIFETIME_HOURS = 24
MAX_LOGIN_ATTEMPTS = 5
LOGIN_COOLDOWN_SECONDS = 30
BCRYPT_ROUNDS = 12
TOKEN_LENGTH = 32

# ==================== 分页与限制 ====================

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_UPLOAD_SIZE_MB = 10
MAX_TEXT_LENGTH = 5000

# ==================== 业务规则 ====================

MAX_BABIES_PER_USER = 10
MAX_PHOTOS_PER_BABY = 500
MAX_MILESTONES_PER_BABY = 200
FEEDING_MAX_DURATION_MIN = 180
SLEEP_MAX_DURATION_HOURS = 20

# ==================== WHO 生长标准 ====================

WHO_PERCENTILE_Z_SCORES = {
    "p3": -1.881,
    "p15": -1.036,
    "p50": 0.0,
    "p85": 1.036,
    "p97": 1.881,
}

WHO_AGE_MIN_DAYS = 0
WHO_AGE_MAX_DAYS = 1856

# ==================== 缓存配置 ====================

CACHE_DEFAULT_TTL = 300
AI_RESULT_CACHE_TTL = 3600

# ==================== AI 引擎配置 ====================

AI_TIMEOUT_SECONDS = 30
AI_MAX_RETRIES = 2
AI_RETRY_DELAY_SECONDS = 1
AI_MAX_TOKENS = 2048
AI_TEMPERATURE = 0.7

# ==================== 日志配置 ====================

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 3

# ==================== HTTP 状态码 ====================

HTTP_OK = 200
HTTP_CREATED = 201
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_METHOD_NOT_ALLOWED = 405
HTTP_CONFLICT = 409
HTTP_UNSUPPORTED_MEDIA_TYPE = 415
HTTP_REQUEST_ENTITY_TOO_LARGE = 413
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVER_ERROR = 500
HTTP_SERVICE_UNAVAILABLE = 503

# ==================== 数据导出 / 备份表清单 ====================
# 唯一事实来源（single source of truth）。备份蓝图（/api/backup/*）与
# 导出全部数据（/api/export-all）必须用同一份清单 —— 此前两处各写一份，
# 改了一边忘了另一边，结果「导出全部数据」少导 16 张表，用户换机后
# 记录静默消失。任何新增业务表都只改这里。
#
# 判断标准：**用户会产生/修改的数据**都要在里面。
# 有意排除的只有三类：种子内置内容（seed_data.py 每次启动重灌）、
# WHO 参考数据（随程序分发）、error_logs（运维日志，没必要跨机搬）。

EXPORT_TABLES = [
    # --- 宝宝主体 ---
    'babies',
    # --- 日常记录 ---
    'growth_records', 'feeding_records', 'sleep_records', 'diaper_records',
    'pumping_records', 'tummy_time_records', 'baby_tummytime',
    'temperature_records', 'medication_records', 'solid_food_records',
    'teething_records', 'baby_teeth', 'diary_entries', 'feeding_summary',
    # 日常照护：洗澡/按摩/玩耍/游泳/户外/喝水/营养补剂/其他
    'care_events',
    # --- 健康档案 ---
    'health_records', 'health_indicators', 'health_reminders',
    'checkup_records', 'vaccines', 'vaccine_details',
    'allergy_tests', 'allergy_history', 'screenings',
    'asq_screenings', 'leap_records', 'fontanelle_records',
    'milestones', 'milestone_details', 'medication_reminders',
    # --- 活动/知识使用痕迹 ---
    'activity_favorites', 'activity_logs', 'baby_activities',
    # --- 媒体 ---
    'photos', 'growth_photos',
    # --- 其他用户数据 ---
    'timers', 'diaper_prices', 'product_prices', 'expense_records',
    'baby_recipes', 'chat_history',
    # --- 知识库（全局参考表，管理员可维护）---
    # 注：knowledge_articles / baby_wiki 原来在「活动/知识使用痕迹」和这里各写了一遍，
    # 同一个 list 里出现两次。导出循环按 dict 赋值所以结果不错，但清单本身在骗人：
    # 数「有几张表」时多算两张，且以后有人按位置插入会插到那份重复的上去。
    'knowledge_articles', 'baby_wiki',
    # --- 用户配置（全局，不含 babies）---
    'settings', 'app_settings',
    # --- 对外入口审计 ---
    # webhook 是局域网内对外开放的网络入口，用户接入床头无线按钮后，
    # 「按了没反应」只能靠这张表判断到底调到了没有、被拒在哪一步。
    # 注意：HA 集成走的是集成 Token，其调用不进这张表。
    'webhook_logs',
    # --- 家庭成员：谁在记录（全局，不按宝宝分）---
    'family_members',
]

# 带 baby_id 外键、需要按宝宝筛选/恢复的表
BABY_SCOPED_TABLES = {
    'growth_records', 'feeding_records', 'sleep_records', 'diaper_records',
    'pumping_records', 'tummy_time_records', 'baby_tummytime',
    'temperature_records', 'medication_records', 'solid_food_records',
    'teething_records', 'baby_teeth', 'diary_entries', 'feeding_summary',
    'care_events',
    'health_records', 'health_indicators', 'health_reminders',
    'checkup_records', 'vaccines', 'vaccine_details',
    'allergy_tests', 'allergy_history', 'screenings',
    'asq_screenings', 'leap_records', 'fontanelle_records',
    'milestones', 'milestone_details', 'medication_reminders',
    'activity_favorites', 'activity_logs',
    'photos', 'growth_photos',
    'timers',
    'chat_history',
}

# ==================== 响应消息模板 ====================

MSG_SUCCESS = {"status": "ok"}
MSG_NOT_FOUND = {"status": "error", "message": "资源不存在"}
MSG_UNAUTHORIZED = {"status": "error", "message": "请先登录"}
MSG_FORBIDDEN = {"status": "error", "message": "无权访问"}
MSG_BAD_REQUEST = {"status": "error", "message": "请求参数错误"}
MSG_SERVER_ERROR = {"status": "error", "message": "服务器内部错误"}
MSG_SERVICE_UNAVAILABLE = {"status": "error", "message": "服务暂时不可用，请稍后重试"}
