from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.schema import CreateColumn
from sqlalchemy import event, inspect
from app.config import get_settings
import logging
import os
import re

logger = logging.getLogger(__name__)

class Base(DeclarativeBase):
    pass

# Why the last init_db() failed, or None. Reported by /api/health.
migration_error: str | None = None

def enable_sqlite_pragmas(target: AsyncEngine, foreign_keys: bool = False) -> None:
    """Let readers and writers coexist, and wait for locks instead of failing."""
    @event.listens_for(target.sync_engine, "connect")
    def _on_connect(dbapi_connection, _record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA journal_mode=WAL")
        if foreign_keys:
            cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

def get_engine():
    settings = get_settings()
    db_url = settings.database_url
    
    # In container with /data mount, ensure absolute path so sqlite uses /data/scheduler.db
    if os.path.exists("/data") and ":///data/" in db_url:
        db_url = db_url.replace(":///data/", ":////data/")
        
    # Extract file path and ensure directory exists
    if "sqlite" in db_url:
        match = re.search(r"sqlite(?:\+aiosqlite)?:///(.+)$", db_url)
        if match:
            db_path = match.group(1)
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            
    new_engine = create_async_engine(db_url, echo=False)
    if "sqlite" in db_url:
        enable_sqlite_pragmas(new_engine, foreign_keys=True)
    return new_engine

engine = get_engine()
AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()

def migrate_schema(sync_conn) -> list[str]:
    """
    Create missing tables and add missing columns; nothing is ever altered or removed.

    Each statement stands on its own and is skipped when already applied, so a migration
    that was interrupted simply continues on the next start. Returns what was added.
    """
    Base.metadata.create_all(sync_conn)
    inspector = inspect(sync_conn)
    added = []
    for table in Base.metadata.sorted_tables:
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            definition = CreateColumn(column).compile(dialect=sync_conn.dialect)
            sync_conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {definition}')
            added.append(f"{table.name}.{column.name}")
    return added

async def init_db(target: AsyncEngine | None = None) -> bool:
    """Bring the schema up to date. Returns False, and records why, if that failed."""
    from app import models  # noqa: F401  (registers the tables)
    global migration_error
    try:
        async with (target or engine).begin() as conn:
            added = await conn.run_sync(migrate_schema)
    except Exception as e:
        migration_error = f"{type(e).__name__}: {e}"
        logger.critical("DATABASE MIGRATION FAILED - schedules may not run", exc_info=True)
        return False
    migration_error = None
    if added:
        logger.info(f"Database schema updated: {', '.join(added)}")
    return True
