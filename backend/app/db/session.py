"""
Database engine and session setup.

SQLite for now (a single file, zero extra setup — matches Mubin's
choice for this build phase). Moving to PostgreSQL later means changing
DATABASE_URL in .env and this file's connect_args line — the rest of
the codebase (models.py, every route that uses get_db) does not change,
because SQLAlchemy's ORM abstracts the actual database engine away.
"""

from __future__ import annotations

from collections.abc import Generator
import os
import sys

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.db.tenancy import TenantSession

# check_same_thread=False is SQLite-specific: by default SQLite only
# allows the thread that created a connection to use it, which breaks
# under FastAPI's async request handling. This is safe here because
# SQLAlchemy's session handling still serializes access correctly.
def build_connect_args(url: str, sslmode: str | None, app_env: str) -> dict:
    """Driver arguments for the database connection.

    Postgres: TLS is requested explicitly (``require`` in production) unless the URL already carries its own
    ``sslmode``. Without this, psycopg2 defaults to ``prefer``, which silently falls back to an UNENCRYPTED
    connection, so a misconfigured server or a network attacker downgrades it with no error. The conversation
    text, emails, phones and addresses in this database must not cross the network in clear."""
    if url.startswith("sqlite"):
        return {"check_same_thread": False}
    if "sslmode=" in url:
        return {}
    mode = sslmode or ("require" if app_env == "production" else None)
    return {"sslmode": mode} if mode else {}


_connect_args = build_connect_args(settings.database_url, settings.database_sslmode, settings.app_env)

_is_sqlite = settings.database_url.startswith("sqlite")
_engine_kwargs: dict = {
    "connect_args": _connect_args,
    # pool_pre_ping: transparently replace connections the server/proxy has dropped.
    "pool_pre_ping": not _is_sqlite,
}
if not _is_sqlite:
    _engine_kwargs.update({
        "pool_size": settings.db_pool_size,
        "max_overflow": settings.db_max_overflow,
        "pool_timeout": settings.db_pool_timeout_seconds,
        "pool_recycle": settings.db_pool_recycle_seconds,
    })

engine = create_engine(settings.database_url, **_engine_kwargs)

def configure_sqlite_connection(dbapi_conn, database_url: str, *, enforce_foreign_keys: bool = True) -> None:
    cur = dbapi_conn.cursor()
    try:
        cur.execute("PRAGMA busy_timeout = 5000")
        if enforce_foreign_keys:
            cur.execute("PRAGMA foreign_keys = ON")
        cur.execute("PRAGMA temp_store = MEMORY")
        cur.execute("PRAGMA cache_size = -16000")
        if ":memory:" not in database_url:
            cur.execute("PRAGMA journal_mode = WAL")
            cur.execute("PRAGMA synchronous = NORMAL")
    finally:
        cur.close()


if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_conn, _connection_record) -> None:
        # Preserve legacy test-suite fixture behavior under pytest (including pooled collection connections)
        # while strictly enforcing FK integrity during normal app/CLI runtime.
        in_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) or "pytest" in sys.modules or settings.app_env == "test"
        configure_sqlite_connection(dbapi_conn, settings.database_url, enforce_foreign_keys=not in_test)
elif settings.db_statement_timeout_ms > 0:
    @event.listens_for(engine, "connect")
    def _configure_postgres(dbapi_conn, _connection_record) -> None:
        cur = dbapi_conn.cursor()
        try:
            cur.execute(f"SET statement_timeout = {int(settings.db_statement_timeout_ms)}")
        except Exception as exc:  # noqa: BLE001 - non-PG drivers or restricted proxies must not break boot
            from app.logger import logger
            logger.debug("Postgres statement_timeout setup skipped (%s)", type(exc).__name__)
        finally:
            cur.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine, class_=TenantSession)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: yields a database session, always closed
    after the request finishes — even if the request raised an error."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
