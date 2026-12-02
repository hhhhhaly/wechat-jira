import time
from collections.abc import Callable, Generator

from sqlalchemy import create_engine, event  # <--- 修改点1：导入 event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()

# 修改点2：增加 timeout 参数，遇到锁定时等待 30 秒而不是直接报错
if settings.database_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False, "timeout": 30}
else:
    connect_args = {}

engine = create_engine(settings.database_url, connect_args=connect_args)

# 修改点3：监听连接事件，开启 WAL 模式，彻底解决并发读写锁死问题
if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def commit_with_retry(
    db: Session,
    apply: Callable[[], None] | None = None,
    attempts: int = 6,
    delay: float = 2.0,
) -> None:
    """提交事务，遇到 SQLite "database is locked" 时自动重试。

    apply: 可选回调，在每次重试前重新应用待写变更——rollback 会丢弃
    ORM 对象的待写状态，重试必须重新赋值才有内容可提交。
    总等待约 attempts*delay 秒，叠加 sqlite busy_timeout(30s) 足够
    跨过并发方偶发的长事务。
    """
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            if apply is not None:
                apply()
            db.commit()
            return
        except OperationalError as exc:
            last_exc = exc
            db.rollback()
            if "database is locked" not in str(exc) or attempt == attempts - 1:
                raise
            time.sleep(delay)
    raise last_exc  # pragma: no cover - 理论不可达


def ensure_schema() -> None:
    """Apply tiny additive migrations for the single-user SQLite collector."""
    if not settings.database_url.startswith("sqlite"):
        return
    # db.py loads before main.py imports the ORM classes. Importing models here
    # registers all tables with Base so a brand-new SQLite file is complete.
    from . import models  # noqa: F401

    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        migrations = {
            "group_ingestion_states": {
                "last_saved_sort_seq": "INTEGER NOT NULL DEFAULT 0",
                "last_message_time": "DATETIME",
                "last_ingested_at": "DATETIME",
                "backlog_count": "INTEGER NOT NULL DEFAULT 0",
                "last_error": "TEXT NOT NULL DEFAULT ''",
                "max_capture_delay_seconds": "FLOAT NOT NULL DEFAULT 0",
                "updated_at": "DATETIME",
            },
            "group_members": {
                "display_name_source": "VARCHAR(30) NOT NULL DEFAULT 'contact'",
                "jira_account": "VARCHAR(255) NOT NULL DEFAULT ''",
            },
            "wechat_messages": {
                "raw_content": "TEXT NOT NULL DEFAULT ''",
                "raw_local_type": "INTEGER",
                "sort_seq": "INTEGER",
                "parse_status": "VARCHAR(30) NOT NULL DEFAULT 'parsed'",
                "mentioned_names": "TEXT NOT NULL DEFAULT '[]'",
                "mentioned_member_ids": "TEXT NOT NULL DEFAULT '[]'",
                "mentioned_roles": "TEXT NOT NULL DEFAULT '[]'",
                "mention_status": "VARCHAR(30) NOT NULL DEFAULT 'none'",
                "requirement_evaluation": "BOOLEAN NOT NULL DEFAULT 0",
                "evaluation_reason": "TEXT NOT NULL DEFAULT ''",
                "message_time_missing": "BOOLEAN NOT NULL DEFAULT 0",
                "message_time_note": "TEXT NOT NULL DEFAULT ''",
                "capture_delay_seconds": "FLOAT",
            },
            "wechat_attachments": {
                "thumbnail_path": "TEXT",
                "original_path": "TEXT",
                "width": "INTEGER",
                "height": "INTEGER",
                "is_original": "BOOLEAN NOT NULL DEFAULT 0",
                "file_size": "INTEGER",
                "source_md5": "VARCHAR(64)",
            },
            "requirement_jira_links": {
                "jira_status": "VARCHAR(120) NOT NULL DEFAULT ''",
                "internal_replies_synced_at": "DATETIME",
            },
            "requirements": {
                "ticket_number": "INTEGER",
                "requirement_type": "VARCHAR(30) NOT NULL DEFAULT 'requirement_candidate'",
                "category": "VARCHAR(30) NOT NULL DEFAULT 'new_requirement'",
                "jira_issue_type": "VARCHAR(40) NOT NULL DEFAULT 'New Feature'",
                "urgency": "VARCHAR(10) NOT NULL DEFAULT 'medium'",
                "missing_information": "TEXT NOT NULL DEFAULT ''",
                "trigger_text": "TEXT NOT NULL DEFAULT ''",
                "internal_reply_ids": "TEXT NOT NULL DEFAULT '[]'",
                "merge_count": "INTEGER NOT NULL DEFAULT 0",
                "first_reported_at": "DATETIME",
                "last_activity_at": "DATETIME",
                "context_summary": "TEXT NOT NULL DEFAULT ''",
                "merge_reason": "TEXT NOT NULL DEFAULT ''",
                "decision_note": "TEXT NOT NULL DEFAULT ''",
                "related_requirement_id": "INTEGER",
            },
        }
        for table, fields in migrations.items():
            columns = {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
            for name, definition in fields.items():
                if name not in columns:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        # 固定单号回填：按创建顺序给存量需求编 1..N，此后永不改变
        pending = conn.exec_driver_sql(
            "SELECT id FROM requirements WHERE ticket_number IS NULL ORDER BY created_at, id"
        ).fetchall()
        for order, (rid,) in enumerate(pending, start=1):
            conn.exec_driver_sql(
                "UPDATE requirements SET ticket_number = ? WHERE id = ?", (order, rid)
            )


ensure_schema()


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()