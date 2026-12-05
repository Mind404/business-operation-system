# SQLite 数据库连接、表结构初始化
import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, declarative_base

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 经典版数据目录由插件显式指定，避免与平台主库/原生插件库混用
DB_PATH = os.environ.get("QT_CLASSIC_DB") or os.path.join(
    os.path.dirname(BASE_DIR), "data", "quality_testing_classic.db")

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()

# 业务模型重构版本：旧版业务表在启动时整体重建，用户表保留
SCHEMA_VERSION = "2"
LEGACY_BUSINESS_TABLES = (
    "iteration_cases", "test_executions", "test_points", "iteration_requirements",
    "requirement_items", "transfer_orders", "test_reports", "test_cases",
    "rounds", "campaigns", "requirement_docs",
)


def get_db():
    """每个请求一个数据库会话"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _schema_version() -> str:
    with engine.connect() as conn:
        exists = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if not exists:
            return ""
        row = conn.exec_driver_sql(
            "SELECT value FROM schema_meta WHERE key='version'").fetchone()
        return row[0] if row else ""


def _rebuild_business_tables():
    """旧版业务表清空重建（用户与登录数据不动）"""
    with engine.connect() as conn:
        for table in LEGACY_BUSINESS_TABLES:
            conn.exec_driver_sql(f"DROP TABLE IF EXISTS {table}")
        conn.exec_driver_sql(
            "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.exec_driver_sql(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', ?)",
            (SCHEMA_VERSION,))
        conn.commit()


def _ensure_columns():
    """增量迁移：为旧业务表补充新增字段，保留存量数据"""
    with engine.connect() as conn:
        cols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(requirement_items)").fetchall()}
        if "developer" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE requirement_items ADD COLUMN developer VARCHAR(50) DEFAULT ''")
        if "tester" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE requirement_items ADD COLUMN tester VARCHAR(50) DEFAULT ''")
        if "source" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE requirement_items ADD COLUMN source VARCHAR(50) DEFAULT '新增设计'")
        if "system_type" not in cols:
            conn.exec_driver_sql(
                "ALTER TABLE requirement_items ADD COLUMN system_type VARCHAR(50) DEFAULT ''")
        # 软删除字段（回收站）
        for col, ddl in (("deleted_at", "DATETIME"), ("deleted_by", "INTEGER")):
            if col not in cols:
                conn.exec_driver_sql(
                    f"ALTER TABLE requirement_items ADD COLUMN {col} {ddl}")
        # 用例评审字段
        tcols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(test_cases)").fetchall()}
        if "review_status" not in tcols:
            conn.exec_driver_sql(
                "ALTER TABLE test_cases ADD COLUMN review_status VARCHAR(20) DEFAULT 'draft'")
        if "final_reviewed_at" not in tcols:
            conn.exec_driver_sql(
                "ALTER TABLE test_cases ADD COLUMN final_reviewed_at DATETIME")
        if "test_env" not in tcols:
            conn.exec_driver_sql(
                "ALTER TABLE test_cases ADD COLUMN test_env VARCHAR(50) DEFAULT ''")
        if "requirement_id" not in tcols:
            conn.exec_driver_sql(
                "ALTER TABLE test_cases ADD COLUMN requirement_id INTEGER")
        if "ref_code" not in tcols:
            conn.exec_driver_sql(
                "ALTER TABLE test_cases ADD COLUMN ref_code VARCHAR(100) DEFAULT ''")
        for col, ddl in (("deleted_at", "DATETIME"), ("deleted_by", "INTEGER")):
            if col not in tcols:
                conn.exec_driver_sql(
                    f"ALTER TABLE test_cases ADD COLUMN {col} {ddl}")
        # 测试点软删除字段
        pcols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(test_points)").fetchall()}
        for col, ddl in (("deleted_at", "DATETIME"), ("deleted_by", "INTEGER")):
            if col not in pcols:
                conn.exec_driver_sql(
                    f"ALTER TABLE test_points ADD COLUMN {col} {ddl}")
        # 转测单新增字段
        ocols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(transfer_orders)").fetchall()}
        for col, ddl in (
            ("product_manager", "VARCHAR(100) DEFAULT ''"),
            ("test_manager", "VARCHAR(100) DEFAULT ''"),
            ("new_features", "TEXT DEFAULT ''"),
            ("new_feature_req_ids", "TEXT DEFAULT ''"),
            ("regression_defects", "TEXT DEFAULT ''"),
            ("regression_defect_nos", "TEXT DEFAULT ''"),
            ("basic_features", "TEXT DEFAULT ''"),
            ("basic_feature_req_ids", "TEXT DEFAULT ''"),
            ("focus_points", "TEXT DEFAULT ''"),
        ):
            if col not in ocols:
                conn.exec_driver_sql(
                    f"ALTER TABLE transfer_orders ADD COLUMN {col} {ddl}")
        # 执行记录：缺陷编号放宽 + 原始记录附件
        ecols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(test_executions)").fetchall()}
        for col, ddl in (
            ("attachment_name", "VARCHAR(200) DEFAULT ''"),
            ("attachment_path", "VARCHAR(300) DEFAULT ''"),
            ("defect_status", "VARCHAR(20) DEFAULT '待修复'"),
        ):
            if col not in ecols:
                conn.exec_driver_sql(
                    f"ALTER TABLE test_executions ADD COLUMN {col} {ddl}")
        # 缺陷：新增关联测试点
        dcols = {row[1] for row in conn.exec_driver_sql(
            "PRAGMA table_info(defects)").fetchall()}
        if dcols and "test_point_id" not in dcols:
            conn.exec_driver_sql(
                "ALTER TABLE defects ADD COLUMN test_point_id INTEGER")
        # 一次性重建：测试范围改由「转测单新增设计 + 手动增补」推导，
        # 旧的手工覆盖勾选与已继承用例全部清空（执行记录保留）
        rebuilt = conn.exec_driver_sql(
            "SELECT value FROM schema_meta WHERE key='scope_rebuild'").fetchone()
        if not rebuilt:
            conn.exec_driver_sql("DELETE FROM iteration_requirements")
            conn.exec_driver_sql("DELETE FROM iteration_cases")
            conn.exec_driver_sql(
                "INSERT OR REPLACE INTO schema_meta (key, value) "
                "VALUES ('scope_rebuild', '1')")
        # 需求类别选项更名：设计 → 新增设计，存量数据同步（幂等）
        conn.exec_driver_sql(
            "UPDATE requirement_items SET source='新增设计' WHERE source='设计'")
        conn.commit()


def _migrate_legacy_defects():
    """把历史执行记录中的缺陷描述迁移到独立缺陷库（幂等，已关联的不重复迁移）"""
    with engine.connect() as conn:
        exists = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='defects'"
        ).fetchone()
        if not exists:
            return
        conn.exec_driver_sql(
            "INSERT INTO defects (campaign_id, round_id, case_id, description, "
            "status, exec_id, created_at, updated_at) "
            "SELECT r.campaign_id, e.round_id, e.case_id, e.bug_no, "
            "COALESCE(NULLIF(e.defect_status, ''), '待修复'), e.id, "
            "e.updated_at, e.updated_at "
            "FROM test_executions e LEFT JOIN rounds r ON r.id = e.round_id "
            "WHERE e.bug_no IS NOT NULL AND TRIM(e.bug_no) <> '' "
            "AND e.id NOT IN (SELECT exec_id FROM defects WHERE exec_id IS NOT NULL)")
        conn.commit()


def _migrate_legacy_attachments():
    """把历史单文件附件迁移到 execution_attachments（幂等）"""
    with engine.connect() as conn:
        exists = conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='execution_attachments'"
        ).fetchone()
        if not exists:
            return
        conn.exec_driver_sql(
            "INSERT INTO execution_attachments (exec_id, file_name, original_name, stored_name, size, created_at) "
            "SELECT e.id, COALESCE(NULLIF(e.attachment_name,''), e.attachment_path, '原始记录'), "
            "COALESCE(NULLIF(e.attachment_name,''), e.attachment_path, '原始记录'), e.attachment_path, 0, "
            "COALESCE(e.updated_at, datetime('now')) "
            "FROM test_executions e "
            "WHERE e.attachment_path IS NOT NULL AND TRIM(e.attachment_path) <> '' "
            "AND e.id NOT IN (SELECT exec_id FROM execution_attachments)")
        conn.commit()


def init_db():
    """建表并创建默认管理员账号"""
    from models import User
    from security import hash_password

    Base.metadata.create_all(bind=engine)
    if _schema_version() != SCHEMA_VERSION:
        _rebuild_business_tables()
        Base.metadata.create_all(bind=engine)
    _ensure_columns()
    _migrate_legacy_defects()
    _migrate_legacy_attachments()

    db = SessionLocal()
    try:
        if not db.query(User).filter(User.username == "admin").first():
            db.add(User(
                username="admin",
                password_hash=hash_password("admin123"),
                display_name="管理员",
                role="admin",
                active=True,
            ))
            db.commit()
    finally:
        db.close()
