"""异步数据库引擎与会话管理（SQLAlchemy 2.0 + aiosqlite）。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
import os
from pathlib import Path
import sys

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    """所有 ORM 模型的声明式基类。"""


_settings = get_settings()
_db_path = Path(_settings.data_dir) / "mediaflow.db"
_prod_db_path = (Path(__file__).resolve().parent.parent / "data" / "mediaflow.db").resolve()
_cmd_str = " ".join(sys.argv).lower()
_is_test_runner = (
    "pytest" in sys.modules
    or "pytest" in _cmd_str
    or "unittest" in _cmd_str
    or os.path.basename(sys.argv[0]).lower().startswith("test_")
)
if (
    _is_test_runner
    and _db_path.resolve() == _prod_db_path
    and os.environ.get("MF_ALLOW_PROD_DB_IN_TEST") != "1"
):
    raise RuntimeError(
        "安全护栏拦截：测试进程禁止连接生产数据库 data/mediaflow.db！"
        "请在导入 app.database 前设置临时 MF_DATA_DIR（或设置 MF_ALLOW_PROD_DB_IN_TEST=1）。"
    )

_db_url = f"sqlite+aiosqlite:///{_db_path}"

engine = create_async_engine(_db_url, echo=_settings.debug, connect_args={"timeout": 30})


@event.listens_for(engine.sync_engine, "connect")
def _configure_sqlite_connection(connection, _record):
    cursor = connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()

async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI 依赖注入：提供异步数据库会话，请求结束后自动关闭。"""
    async with async_session() as session:
        yield session


def _migrate_legacy_columns(sync_conn) -> None:
    """为历史 SQLite 表按需幂等补齐新增列（防止升级后 no such column 报错）。"""
    migrations: dict[str, list[tuple[str, str]]] = {
        "gap_fill_episodes": [("submitted_at", "DATETIME")],
        "gap_fill_site_rules": [("mp_origin", "VARCHAR(256) DEFAULT ''")],
        "external_directory_issues": [
            ("webhook_target_url", "TEXT DEFAULT ''"),
            ("requested_scope", "VARCHAR(32) DEFAULT 'legacy'"),
            ("requested_show_path", "TEXT DEFAULT ''"),
            ("expected_directory_id", "VARCHAR(256)"),
            ("observed_directory_id", "VARCHAR(256)"),
            ("policy_snapshot_json", "TEXT DEFAULT '{}'"),
            ("inspection_summary_json", "TEXT DEFAULT '{}'"),
            ("worker_lease_owner", "VARCHAR(128)"),
            ("worker_lease_until", "DATETIME"),
            ("worker_generation", "INTEGER DEFAULT 0"),
            ("state_version", "INTEGER DEFAULT 1"),
        ],
        "open_pt_search_jobs": [("webhook_target_url", "TEXT DEFAULT ''")],
        "season_records": [
            ("evidence_json", "TEXT"),
            ("conflict_json", "TEXT"),
            ("mapping_json", "TEXT"),
            ("last_checked_at", "DATETIME"),
        ],
        "transfer_repair_baselines": [
            ("mp_origin", "VARCHAR(256) DEFAULT ''"),
            ("mp_version", "VARCHAR(64) DEFAULT ''"),
            ("baseline_status", "VARCHAR(32) DEFAULT 'pending_confirm'"),
            ("baseline_date", "VARCHAR(64) DEFAULT ''"),
            ("last_scan_truncated", "BOOLEAN DEFAULT 0"),
            ("last_scan_summary_json", "TEXT DEFAULT '{}'"),
        ],
        "transfer_repair_items": [
            ("src_storage", "VARCHAR(64) DEFAULT 'local'"),
            ("dest_storage", "VARCHAR(64) DEFAULT ''"),
            ("failure_group_key", "VARCHAR(256) DEFAULT ''"),
            ("mp_title", "VARCHAR(512) DEFAULT ''"),
            ("mp_seasons", "VARCHAR(64) DEFAULT ''"),
            ("mp_episodes", "VARCHAR(128) DEFAULT ''"),
            ("mp_mode", "VARCHAR(32) DEFAULT ''"),
            ("mp_date", "VARCHAR(64) DEFAULT ''"),
            ("src_fileitem_json", "TEXT DEFAULT '{}'"),
            ("dest_fileitem_json", "TEXT DEFAULT '{}'"),
            ("evidence_json", "TEXT DEFAULT '{}'"),
            ("target_verify_json", "TEXT DEFAULT '{}'"),
            ("preview_json", "TEXT DEFAULT '{}'"),
            ("idempotency_key", "VARCHAR(128) DEFAULT ''"),
            ("submitted_at", "DATETIME"),
            ("resolved_at", "DATETIME"),
        ],
    }
    for table_name, columns in migrations.items():
        rows = sync_conn.exec_driver_sql(f"PRAGMA table_info({table_name})").fetchall()
        existing = {row[1] for row in rows}
        for col_name, col_type in columns:
            if col_name not in existing:
                sync_conn.exec_driver_sql(
                    f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}"
                )

    # 整剧活动单部分唯一索引（仅约束 requested_scope='show_tree'，不触碰历史 legacy 存量重复记录）
    sync_conn.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_active_show_tree_issue "
        "ON external_directory_issues (api_key_id, storage_zone, requested_show_path, requested_scope) "
        "WHERE requested_scope = 'show_tree' AND status IN ('queued', 'processing', 'pending_internal')"
    )
    # 统一历史秒级文本时间戳精度（补齐 .000000），修复 SQLite updated_after 同秒边界漏单
    for ts_col in ("created_at", "updated_at", "finished_at"):
        sync_conn.exec_driver_sql(
            f"UPDATE external_directory_issues SET {ts_col} = {ts_col} || '.000000' "
            f"WHERE {ts_col} IS NOT NULL AND length({ts_col}) = 19 AND instr({ts_col}, '.') = 0"
        )


async def init_db() -> None:
    """根据 Base.metadata 创建所有尚不存在的表并补齐历史迁移列。"""
    import app.models  # noqa: F401 - 确保所有 ORM 模型已注册到 Base.metadata

    Path(_settings.data_dir).mkdir(parents=True, exist_ok=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_migrate_legacy_columns)
