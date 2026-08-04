"""Database engine and session factory.

Schema creation runs on startup (`create_all`) rather than through Alembic.
Rationale in DECISIONS.md: acceptance gate G2 forbids a manual migration step,
the schema ships with the code and is never migrated in place during the
exercise, and a migration tool that a reviewer has to invoke is exactly the
failure mode the gate is guarding against. The moment this system had real
history to preserve, Alembic goes in.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base

log = logging.getLogger(__name__)

_url = settings.database_url
if _url.startswith("postgres://"):           # some hosts still hand out the old scheme
    _url = _url.replace("postgres://", "postgresql+asyncpg://", 1)
elif _url.startswith("postgresql://"):
    _url = _url.replace("postgresql://", "postgresql+asyncpg://", 1)

if _url.startswith("sqlite"):
    Path(_url.split("///")[-1]).parent.mkdir(parents=True, exist_ok=True)

engine = create_async_engine(
    _url,
    echo=False,
    pool_pre_ping=True,
    # SQLite has no pooling story worth configuring; Postgres does.
    **({"pool_size": 10, "max_overflow": 20} if not _url.startswith("sqlite") else {}),
)

SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    if _url.startswith("sqlite"):
        # WAL keeps the ingest writer from blocking the API readers.
        async with engine.begin() as conn:
            from sqlalchemy import text
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.execute(text("PRAGMA synchronous=NORMAL"))
    log.info("database ready: %s", _url.split("@")[-1])


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
