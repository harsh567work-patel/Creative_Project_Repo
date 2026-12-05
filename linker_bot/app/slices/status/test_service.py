from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base
from app.slices.status import commands as status_commands
from app.slices.status.service import get_status, record_worker_heartbeat
from tests.fakes import FakeDiscordInteraction


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def test_status_without_heartbeat_reports_worker_down(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        status = await get_status(session, ttl_seconds=45)

    assert status.db_ok is True
    assert status.worker_ok is False
    assert status.worker_last_seen is None
    assert "Database: OK" in status.format_message()
    assert "Worker: DOWN" in status.format_message()


async def test_status_with_fresh_and_stale_heartbeat(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    async with session_factory() as session:
        await record_worker_heartbeat(session, "default", now=now)
        # Safe to run twice (idempotent upsert)
        await record_worker_heartbeat(
            session, "default", now=now + timedelta(seconds=10)
        )

        fresh = await get_status(
            session, ttl_seconds=45, now=now + timedelta(seconds=30)
        )
        stale = await get_status(
            session, ttl_seconds=45, now=now + timedelta(seconds=120)
        )

    assert fresh.is_healthy is True
    assert fresh.worker_ok is True
    assert stale.db_ok is True
    assert stale.worker_ok is False


async def test_status_command_uses_private_reply(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with session_factory() as session:
        await record_worker_heartbeat(session, "default")

    monkeypatch.setattr(status_commands, "get_session_factory", lambda: session_factory)
    interaction = FakeDiscordInteraction()
    await status_commands.handle_status_command(interaction)  # type: ignore[arg-type]

    assert interaction.response.deferred is True
    assert interaction.response.ephemeral is True
    assert len(interaction.all_messages) == 1
    assert interaction.all_messages[0]["ephemeral"] is True
    assert "Database: OK" in str(interaction.all_messages[0]["content"])
