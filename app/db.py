"""Database engine/session. Postgres (Neon) in production, SQLite for local dev and tests."""
from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


def _normalise_url(url: str) -> str:
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def make_engine(url: str | None = None) -> Engine:
    url = _normalise_url(url or get_settings().database_url)
    if url.startswith("sqlite"):
        path = url.split("///", 1)[-1]
        if path and path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        eng = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(eng, "connect")
        def _pragmas(dbapi_conn, _):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")  # readers never block on the worker's writes
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

        return eng
    # Neon's pooler runs PgBouncer in transaction mode -> disable server-side prepared statements.
    return create_engine(
        url,
        pool_pre_ping=True,
        pool_recycle=280,  # Neon suspends idle compute after ~5 min
        pool_size=5,
        max_overflow=5,
        connect_args={"prepare_threshold": None},
    )


engine: Engine = make_engine()
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def rebind(url: str) -> None:
    """Used by tests to point the whole app at an isolated database."""
    global engine
    engine = make_engine(url)
    SessionLocal.configure(bind=engine)


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def is_postgres() -> bool:
    return engine.dialect.name == "postgresql"


def init_db() -> None:
    from sqlalchemy import text
    from . import models  # noqa: F401  (register tables)

    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            # Transaction-scoped advisory lock (PgBouncer-safe) serializes concurrent API + worker cold boots.
            conn.execute(text("SELECT pg_advisory_xact_lock(78602026)"))
            Base.metadata.create_all(bind=conn)
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_chunks_tsv ON document_chunks "
                    "USING GIN (to_tsvector('english', coalesce(section_title, '') || ' ' || content))"
                )
            )
        else:
            Base.metadata.create_all(bind=conn)
            conn.execute(
                text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                    "chunk_id UNINDEXED, firm_id UNINDEXED, client_id UNINDEXED, "
                    "document_id UNINDEXED, section_title, content)"
                )
            )
