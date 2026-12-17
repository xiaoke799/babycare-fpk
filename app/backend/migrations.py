#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 xiaoke799
"""
数据库迁移系统。
提供版本化的 schema 升级，支持：
- 自动检测当前版本并执行待处理迁移
- 迁移前自动备份
- 幂等迁移（可安全重试）
- 迁移历史记录
"""

import os
import sqlite3
import shutil
import logging
import time
from datetime import datetime
from typing import List, Callable, Optional

from constants import DB_PATH, DATA_DIR

logger = logging.getLogger("babycare.migrations")

# ==================== 迁移注册表 ====================

# 迁移函数列表，按版本号排序
# 每个函数接收 sqlite3.Connection 参数，在事务中执行
_MIGRATIONS: List[tuple] = []


def migration(version: int, description: str = ""):
    """装饰器：注册迁移函数"""
    def decorator(func: Callable[[sqlite3.Connection], None]):
        _MIGRATIONS.append((version, description, func))
        _MIGRATIONS.sort(key=lambda x: x[0])  # 按版本排序
        func._migration_version = version
        func._migration_desc = description
        return func
    return decorator


# ==================== 迁移管理 ====================

MIGRATION_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS _schema_migrations (
    version INTEGER PRIMARY KEY,
    description TEXT DEFAULT '',
    applied_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    execution_time_ms INTEGER DEFAULT 0
);
"""


def _get_current_version(conn: sqlite3.Connection) -> int:
    """获取当前数据库 schema 版本"""
    try:
        row = conn.execute(
            "SELECT MAX(version) FROM _schema_migrations"
        ).fetchone()
        return row[0] if row[0] else 0
    except sqlite3.OperationalError:
        # 表不存在，说明是初始版本
        return 0


def _backup_db() -> Optional[str]:
    """迁移前自动备份数据库"""
    if not os.path.exists(DB_PATH):
        return None
    
    backup_dir = os.path.join(DATA_DIR, "backups", "db")
    os.makedirs(backup_dir, exist_ok=True)
    
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(backup_dir, f"pre-migration-{timestamp}.db")
    
    try:
        # 使用 SQLite 的 VACUUM INTO 进行热备份
        conn = sqlite3.connect(DB_PATH)
        conn.execute("VACUUM INTO ?", (backup_path,))
        conn.close()
        logger.info("数据库已备份到: %s", backup_path)
        return backup_path
    except Exception as e:
        logger.warning("数据库备份失败: %s", e)
        return None


def _cleanup_old_backups(keep: int = 5) -> None:
    """清理旧备份，只保留最近 N 个"""
    backup_dir = os.path.join(DATA_DIR, "backups", "db")
    if not os.path.isdir(backup_dir):
        return
    
    backups = sorted([
        os.path.join(backup_dir, f)
        for f in os.listdir(backup_dir)
        if f.startswith("pre-migration-") and f.endswith(".db")
    ])
    
    # 删除旧备份
    for old_backup in backups[:-keep]:
        try:
            os.remove(old_backup)
            logger.debug("删除旧备份: %s", old_backup)
        except OSError:
            pass


def run_migrations(conn: Optional[sqlite3.Connection] = None) -> dict:
    """
    执行所有待处理的迁移。
    
    Args:
        conn: 可选的数据库连接。如果为 None，自动创建。
    
    Returns:
        迁移结果统计
    """
    result = {
        "current_version": 0,
        "target_version": 0,
        "applied_count": 0,
        "applied_versions": [],
        "backup_path": None,
        "errors": [],
    }
    
    should_close = False
    if conn is None:
        conn = sqlite3.connect(DB_PATH)
        try:
            # WAL 是数据库级持久设置，设一次即可。并发启动时另一个进程可能正持锁，
            # 这里失败不影响正确性（先到的进程会设好），所以只吞掉不中断。
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass
        conn.execute("PRAGMA foreign_keys=ON")
        should_close = True
    
    try:
        # 确保迁移表存在
        conn.executescript(MIGRATION_TABLE_SQL)
        
        current = _get_current_version(conn)
        result["current_version"] = current
        
        # 找到最新迁移版本
        latest = _MIGRATIONS[-1][0] if _MIGRATIONS else 0
        result["target_version"] = latest
        
        if current >= latest:
            logger.info("数据库已是最新版本 (v%d)", current)
            return result
        
        logger.info("数据库迁移: v%d → v%d", current, latest)
        
        # 迁移前备份
        result["backup_path"] = _backup_db()
        
        # 执行待处理迁移
        for version, description, func in _MIGRATIONS:
            if version <= current:
                continue  # 已应用的跳过
            
            start_time = time.time()
            try:
                # 在事务中执行迁移
                conn.execute("BEGIN IMMEDIATE")

                # 拿到锁后再确认一次版本。gunicorn 是多 worker 进程，两个 worker 会各自
                # 跑到这里；外面的 current 是抢锁前读的，可能已经过期。不复查会导致
                # 重复执行（v2 有幂等保护还好）并撞 _schema_migrations 主键报错。
                already = conn.execute(
                    "SELECT 1 FROM _schema_migrations WHERE version = ?", (version,)
                ).fetchone()
                if already:
                    conn.rollback()
                    continue  # 别的进程已经应用过了，不算失败

                func(conn)
                conn.execute(
                    "INSERT INTO _schema_migrations (version, description, execution_time_ms) VALUES (?, ?, ?)",
                    (version, description, int((time.time() - start_time) * 1000))
                )
                conn.commit()

                result["applied_count"] += 1
                result["applied_versions"].append(version)
                logger.info("迁移 v%d 应用成功: %s", version, description)

            except Exception as e:
                conn.rollback()
                error_msg = f"迁移 v%d 失败: %s" % (version, e)
                result["errors"].append(error_msg)
                logger.error(error_msg)
                # 迁移失败不继续（避免级联错误）
                break
        
        # 清理旧备份
        _cleanup_old_backups()
        
    finally:
        if should_close:
            conn.close()
    
    return result


def get_migration_history(conn: Optional[sqlite3.Connection] = None) -> List[dict]:
    """获取迁移历史记录"""
    should_close = False
    if conn is None:
        conn = sqlite3.connect(DB_PATH)
        should_close = True
    
    try:
        conn.executescript(MIGRATION_TABLE_SQL)
        rows = conn.execute(
            "SELECT version, description, applied_at, execution_time_ms "
            "FROM _schema_migrations ORDER BY version"
        ).fetchall()
        return [
            {
                "version": r[0],
                "description": r[1],
                "applied_at": r[2],
                "execution_time_ms": r[3],
            }
            for r in rows
        ]
    except sqlite3.OperationalError:
        return []
    finally:
        if should_close:
            conn.close()


# ==================== 迁移定义 ====================
# 在此处定义所有迁移，按版本号排序

@migration(1, "初始 schema（由 init_db 创建）")
def _migration_v1(conn: sqlite3.Connection):
    """v1 是初始版本，由 init_db() 创建。此迁移仅作为占位。"""
    pass


@migration(2, "里程碑表增加 is_first 字段，区分「第一次」与普通里程碑")
def _migration_v2(conn: sqlite3.Connection):
    """
    里程碑与「第一次」共用 milestones 表，此前两者无法区分。
    新增 is_first 标记，并把标题以「第一次」开头的历史记录自动回填为 1，
    这样老数据不需要手工整理就能落到正确的页面里。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(milestones)").fetchall()}
    if "is_first" not in cols:
        conn.execute("ALTER TABLE milestones ADD COLUMN is_first INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "UPDATE milestones SET is_first = 1 "
        "WHERE is_first = 0 AND (title LIKE '第一次%' OR title LIKE '首次%')"
    )
    # 归一化历史分类：早期「第一次」页用过 physical / 精细动作 等写法，
    # 统一收敛到 motor/language/social/cognitive/other，避免筛选时掉进「其他」。
    for legacy in ("physical", "精细动作", "大运动", "运动"):
        conn.execute(
            "UPDATE milestones SET category = 'motor' WHERE category = ?",
            (legacy,)
        )
    conn.execute(
        "UPDATE milestones SET category = 'other' "
        "WHERE category NOT IN ('motor', 'language', 'social', 'cognitive', 'other')"
    )


@migration(3, "知识库、食谱、活动页面补全所需字段")
def _migration_v3(conn: sqlite3.Connection):
    """
    为知识文章、辅食食谱、亲子活动页面补充前端展示与筛选所需字段：
    - knowledge_articles.age_range：文章适用月龄范围
    - baby_recipes.icon/cook_time/servings/nutrition/tips/difficulty：食谱卡片与详情
    - baby_activities.icon/summary/duration/tips：活动卡片与详情
    """
    def add_column(table: str, ddl: str):
        col_name = ddl.split()[0]
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col_name not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    add_column('knowledge_articles', "age_range TEXT DEFAULT ''")
    add_column('baby_recipes', "icon TEXT DEFAULT ''")
    add_column('baby_recipes', "cook_time TEXT DEFAULT ''")
    add_column('baby_recipes', "servings TEXT DEFAULT ''")
    add_column('baby_recipes', "nutrition TEXT DEFAULT ''")
    add_column('baby_recipes', "tips TEXT DEFAULT ''")
    add_column('baby_recipes', "difficulty TEXT DEFAULT '简单'")
    add_column('baby_activities', "icon TEXT DEFAULT ''")
    add_column('baby_activities', "summary TEXT DEFAULT ''")
    add_column('baby_activities', "duration TEXT DEFAULT ''")
    add_column('baby_activities', "tips TEXT DEFAULT ''")


@migration(4, "比价记账：用品价格表 product_prices + 支出记账表 expense_records，并迁移旧纸尿裤价格数据")
def _migration_v4(conn: sqlite3.Connection):
    """
    将纸尿裤比价泛化为多品类育儿用品比价，并新增记账功能：
    - product_prices：用品价格记录（品类/品牌/规格/包装量/单价），替代单品的 diaper_prices
    - expense_records：支出记账记录（分类/金额/品名/渠道/日期）
    - 旧 diaper_prices 数据一次性搬迁到 product_prices（category='diaper'），保留原表不删
    """
    conn.execute('''
        CREATE TABLE IF NOT EXISTS product_prices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'diaper',
            brand TEXT NOT NULL,
            series TEXT DEFAULT '',
            spec TEXT DEFAULT '',
            package_size REAL DEFAULT 0,
            unit TEXT DEFAULT '片',
            price REAL DEFAULT 0,
            purchase_channel TEXT DEFAULT '',
            purchase_date TEXT DEFAULT '',
            note TEXT DEFAULT '',
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    ''')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS expense_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL DEFAULT 'other',
            amount REAL NOT NULL DEFAULT 0,
            item_name TEXT DEFAULT '',
            purchase_channel TEXT DEFAULT '',
            expense_date TEXT NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now', 'localtime'))
        )
    ''')
    conn.execute("CREATE INDEX IF NOT EXISTS idx_product_prices_cat ON product_prices(category, spec)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_expense_records_date ON expense_records(expense_date)")

    # 一次性搬迁旧纸尿裤价格记录（product_prices 为空且旧表存在时执行）
    has_old = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'diaper_prices'"
    ).fetchone()
    if has_old:
        new_count = conn.execute("SELECT COUNT(*) FROM product_prices").fetchone()[0]
        old_count = conn.execute("SELECT COUNT(*) FROM diaper_prices").fetchone()[0]
        if new_count == 0 and old_count > 0:
            conn.execute('''
                INSERT INTO product_prices (category, brand, series, spec, package_size, unit,
                                            price, purchase_channel, purchase_date, note, updated_at)
                SELECT 'diaper', brand, series, spec,
                       CASE WHEN count_per_pack > 0 THEN count_per_pack ELSE 0 END,
                       '片', price, source, '', '',
                       updated_at
                FROM diaper_prices
            ''')


@migration(5, "疫苗详情表补全字段：不良反应追踪/接种单位/批号/抗体检测/接种部位/医生")

def _migration_v5(conn: sqlite3.Connection):
    """
    vaccine_details 表早期版本缺少完整追踪字段。
    补齐：manufacturer/batch_number/hospital/doctor/injection_site/
          has_reaction/reaction_detail/reaction_severity/next_dose_date/
          antibody_test_date/antibody_result。
    """
    def add_column(table: str, ddl: str):
        col_name = ddl.split()[0]
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if col_name not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")

    add_column('vaccine_details', "manufacturer TEXT DEFAULT ''")
    add_column('vaccine_details', "batch_number TEXT DEFAULT ''")
    add_column('vaccine_details', "hospital TEXT DEFAULT ''")
    add_column('vaccine_details', "doctor TEXT DEFAULT ''")
    add_column('vaccine_details', "injection_site TEXT DEFAULT ''")
    add_column('vaccine_details', "has_reaction INTEGER DEFAULT 0")
    add_column('vaccine_details', "reaction_detail TEXT DEFAULT ''")
    add_column('vaccine_details', "reaction_severity TEXT DEFAULT 'none'")
    add_column('vaccine_details', "next_dose_date TEXT DEFAULT NULL")
    add_column('vaccine_details', "antibody_test_date TEXT DEFAULT NULL")
    add_column('vaccine_details', "antibody_result TEXT DEFAULT ''")
    add_column('vaccine_details', "created_at TEXT DEFAULT (datetime('now', 'localtime'))")

    # 为疫苗详情表创建索引
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vaccine_details_baby ON vaccine_details(baby_id, scheduled_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vaccine_details_status ON vaccine_details(baby_id, status)")

    # 将旧 vaccines 表数据迁移到 vaccine_details（如果 vaccine_details 为空）
    has_old_vaccines = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vaccines'"
    ).fetchone()
    if has_old_vaccines:
        new_count = conn.execute("SELECT COUNT(*) FROM vaccine_details").fetchone()[0]
        old_count = conn.execute("SELECT COUNT(*) FROM vaccines").fetchone()[0]
        if new_count == 0 and old_count > 0:
            conn.execute('''
                INSERT INTO vaccine_details
                    (baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date,
                     actual_date, status, note, created_at)
                SELECT baby_id, vaccine_name, vaccine_type, dose_number, scheduled_date,
                       actual_date, status, note, created_at
                FROM vaccines
            ''')


@migration(6, "错误日志表 error_logs：创建表 + 索引，用于错误聚合统计和排查")
def _migration_v6(conn: sqlite3.Connection):
    """
    error_logs 表用于持久化记录应用错误。
     indexer 让管理员可以按模块/时间/级别聚合查看错误。
    """
    # 表已在 init_db 中创建，迁移仅补建索引
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_logs_timestamp ON error_logs(timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_logs_level ON error_logs(level)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_logs_module ON error_logs(module)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_error_logs_path ON error_logs(path)")


@migration(7, "出牙记录表补 tooth_code：出牙页与 teething_records 统一数据源")
def _migration_v7(conn: sqlite3.Connection):
    """
    出牙记录页（page-teeth）的牙位图需要按牙位编码（FDI 乳牙 51~85）定位每颗牙，
    而 teething_records 原本只有 tooth_name —— 中文牙名不唯一（「中切牙」有 4 颗，
    「第一乳磨牙」有 4 颗），仅凭名字无法判断点的是哪一颗。

    背景：出牙页此前调的是 /api/babies/<id>/teeth（写 baby_teeth 表），该路由在
    7e2ba58 被当作「前端从未接入的死接口」移除，实际移除的是**页面唯一在用的数据层**
    ⇒ 出牙页从那时起整页失效（列表空、点牙位图静默无反应、删除假装成功）。
    现统一到已存在的 /api/babies/<id>/teething（teething_records），这里补 tooth_code。

    baby_teeth 表本身保留不删（历史备份/导出里可能有它，删表会影响旧备份恢复）。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(teething_records)").fetchall()}
    if "tooth_code" not in cols:
        conn.execute("ALTER TABLE teething_records ADD COLUMN tooth_code TEXT DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_teething_baby ON teething_records(baby_id, erupt_date)")


@migration(8, "健康随访规划表 + 自定义倒计时表 + babies.is_premature 标记")
def _migration_v8(conn: sqlite3.Connection):
    """
    补三项能力：
    1. babies.is_premature —— 早产儿标记（用户手填开关），健康随访按它决定
       是否展示「高危早产儿增加的随访」档（0-6 岁儿童健康随访预约卡的灰色行）。
    2. followup_plans —— 0-6 岁健康随访的预约日期管理（每次随访一条，
       UNIQUE(baby_id, age_months) 保证同档不重复；就诊完成后仍走既有
       health_records 记录，本表只管「约了哪天」）。
    3. countdowns —— 通用自定义倒计时（生日旅行等任意事件）。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(babies)").fetchall()}
    if "is_premature" not in cols:
        conn.execute("ALTER TABLE babies ADD COLUMN is_premature INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS followup_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            baby_id INTEGER NOT NULL,
            age_months REAL NOT NULL,
            planned_date TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'planned',
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            UNIQUE(baby_id, age_months),
            FOREIGN KEY (baby_id) REFERENCES babies(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_followup_baby ON followup_plans(baby_id, age_months)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS countdowns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            baby_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            target_date TEXT NOT NULL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (baby_id) REFERENCES babies(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_countdowns_baby ON countdowns(baby_id, target_date)"
    )


@migration(9, "babies.custom_milk_target：宝宝级自定义每日奶量目标（空 = 自动估算）")
def _migration_v9(conn: sqlite3.Connection):
    """
    自动估算（日龄分段 × 体重）覆盖不了医生给了定制方案的宝宝（早产追重、
    医嘱加奶等）。加一列宝宝级自定义目标：有值时优先于自动估算，
    空则回落自动 —— 无需另建配置表，宝宝资料跟着宝宝走。
    """
    cols = {r[1] for r in conn.execute("PRAGMA table_info(babies)").fetchall()}
    if "custom_milk_target" not in cols:
        conn.execute("ALTER TABLE babies ADD COLUMN custom_milk_target REAL DEFAULT NULL")


# 热点查询索引：建表时全库 53 张表只有 3 个 UNIQUE 自动索引，
# 其余一律全表扫。三年数据实测：时间线 273ms、首页 129ms、周报 96ms
#（每个都要扫几万行）。索引列不是拍脑袋写的，而是按真实查询形状取
# 「WHERE baby_id = ? ORDER BY <时间列>」里的 (baby_id, 时间列)：
#   · 复合索引把 baby_id 放左边，多宝宝共用一张表时也不会退化成全扫；
#   · 时间列放右边才能同时服务 ORDER BY（列表首屏）与范围筛选（报表）。
# 时间线那 18 张表来自 blueprints/analytics.py::_TIMELINE_SOURCES —— 
# 新增数据源若忘了建索引，时间线就会重新变成全表扫（有门禁盯着）。
_HOT_INDEXES = (
    # (索引名, 表, 列)   —— 时间线 18 个数据源 + 各自页面列表
    ("idx_feeding_baby_time", "feeding_records", "start_time"),
    ("idx_sleep_baby_time", "sleep_records", "start_time"),
    ("idx_diaper_baby_time", "diaper_records", "change_time"),
    ("idx_care_baby_time", "care_events", "start_time"),
    ("idx_growth_baby_date", "growth_records", "record_date"),
    ("idx_milestone_baby_date", "milestones", "achieved_date"),
    ("idx_pumping_baby_time", "pumping_records", "pump_time"),
    ("idx_solidfood_baby_date", "solid_food_records", "first_try_date"),
    ("idx_tummy_baby_time", "tummy_time_records", "start_time"),
    ("idx_teething_baby_date", "teething_records", "erupt_date"),
    ("idx_fontanelle_baby_date", "fontanelle_records", "check_date"),
    ("idx_leap_baby_date", "leap_records", "start_date"),
    ("idx_diary_baby_date", "diary_entries", "entry_date"),
    ("idx_photo_baby_date", "photos", "photo_date"),
    ("idx_temp_baby_time", "temperature_records", "measure_time"),
    ("idx_medication_baby_time", "medication_records", "measure_time"),
    ("idx_allergy_baby_date", "allergy_tests", "test_date"),
    ("idx_checkup_baby_date", "checkup_records", "checkup_date"),
    # 健康档案主表与提醒：随访列表、提醒调度器每分钟都要查
    ("idx_health_baby_date", "health_records", "record_date"),
    ("idx_health_reminder_baby", "health_reminders", "baby_id"),
    ("idx_med_reminder_baby", "medication_reminders", "baby_id"),
    # 小萌对话历史按倒序翻页
    ("idx_chat_baby_id", "chat_history", "id"),
    # 计时器与活动记录
    ("idx_timers_baby_time", "timers", "start_time"),
    ("idx_activity_logs_baby", "activity_logs", "baby_id"),
    ("idx_activity_fav_baby", "activity_favorites", "baby_id"),
    # 疫苗按宝宝+计划日期（v5 已建过，这里兜底老库）；
    # 另建一条 actual_date 的：时间线只收「已接种」的，排序键是 actual_date，
    # 没有这条索引时时间线里的疫苗一类仍是全表扫（verify_query_plan 会抓出来）。
    ("idx_vaccine_baby_sched", "vaccine_details", "scheduled_date"),
    ("idx_vaccine_baby_actual", "vaccine_details", "actual_date"),
)


@migration(10, "热点查询索引：按 baby_id + 时间列建复合索引（此前全表扫）")
def _migration_v10(conn: sqlite3.Connection):
    """见上方 _HOT_INDEXES 的注释。

    逐条 try：老库可能缺某张表或某个列（历史版本删过表），
    一条建不上不该把整个迁移连同其它索引一起回滚 —— 少一个索引只是慢，
    迁移失败会让应用起不来。
    """
    created, skipped = 0, []
    for name, table, col in _HOT_INDEXES:
        if col == "baby_id":
            ddl = "CREATE INDEX IF NOT EXISTS {} ON {}(baby_id)".format(name, table)
        else:
            ddl = "CREATE INDEX IF NOT EXISTS {} ON {}(baby_id, {})".format(name, table, col)
        try:
            conn.execute(ddl)
            created += 1
        except sqlite3.Error as e:
            skipped.append("{}: {}".format(name, e))
    if skipped:
        print("[migration v10] 跳过 {} 个索引：{}".format(len(skipped), "; ".join(skipped[:3])))
    return None


@migration(11, "里程碑模板月龄对齐 CDC/AAP 2022：独走 12→18、独站 11→12、跑 18→24")
def _migration_v11(conn: sqlite3.Connection):
    """修正已生成里程碑的预期月龄。

    只改未达成（pending）的行：achieved 行里的 expected_age_months 是当时用来判
    "按时/落后"的口径，事后回改会把已经达成的记录变成"延迟"，制造假报警。
    老库缺表/缺列时逐条跳过 —— 新生成的模板本来就用新值。
    """
    pairs = (("motor_walk", 18), ("motor_stand_alone", 12), ("motor_run", 24))
    updated = 0
    for code, months in pairs:
        try:
            cur = conn.execute(
                "UPDATE milestone_details SET expected_age_months = ? "
                "WHERE milestone_code = ? AND COALESCE(status, 'pending') = 'pending' "
                "AND (expected_age_months IS NULL OR expected_age_months <> ?)",
                (months, code, months),
            )
            updated += cur.rowcount or 0
        except sqlite3.Error as e:
            print("[migration v11] 跳过 {}：{}".format(code, e))
    if updated:
        print("[migration v11] 更新 {} 条里程碑预期月龄".format(updated))
    return None
