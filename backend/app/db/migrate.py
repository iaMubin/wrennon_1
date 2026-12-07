"""Advisory-locked Alembic migration runner for safe multi-instance container boots."""

from __future__ import annotations

from pathlib import Path
import sys

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

from app.config import settings
from app.db.session import build_connect_args
from app.logger import logger

_MIGRATION_LOCK_KEY = 74829104


def run_migrations() -> None:
    backend_root = Path(__file__).resolve().parents[2]
    alembic_cfg = Config(str(backend_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(backend_root / "alembic"))

    url = settings.database_url
    if url.startswith("postgresql"):
        connect_args = build_connect_args(url, settings.database_sslmode, settings.app_env)
        engine = create_engine(url, connect_args=connect_args, pool_pre_ping=True)
        try:
            with engine.connect() as conn:
                logger.info("Acquiring PostgreSQL advisory lock before running Alembic migrations...")
                conn.execute(text(f"SELECT pg_advisory_lock({_MIGRATION_LOCK_KEY})"))
                try:
                    command.upgrade(alembic_cfg, "head")
                finally:
                    conn.execute(text(f"SELECT pg_advisory_unlock({_MIGRATION_LOCK_KEY})"))
                    conn.commit()
        finally:
            engine.dispose()
    else:
        command.upgrade(alembic_cfg, "head")


def main() -> int:
    try:
        run_migrations()
        return 0
    except Exception as exc:
        logger.error("Database migration failed: %s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
