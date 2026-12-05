from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.members import Member
from app.slices.account.models import Connection

CleanupCallback = Callable[[AsyncSession, int], Awaitable[None]]

_cleanup_callbacks: list[CleanupCallback] = []


def register_cleanup(callback: CleanupCallback) -> None:
    """Register a slice cleanup callback invoked during /unlink."""
    if callback not in _cleanup_callbacks:
        _cleanup_callbacks.append(callback)


def get_cleanup_callbacks() -> tuple[CleanupCallback, ...]:
    """Return registered slice cleanup callbacks."""
    return tuple(_cleanup_callbacks)


def clear_cleanup_callbacks() -> None:
    """Reset registered cleanup callbacks (primarily for tests)."""
    _cleanup_callbacks.clear()


async def get_active_connection(
    session: AsyncSession, discord_user_id: str
) -> Connection | None:
    """Return the active Google Connection for a Discord user, if any."""
    stmt = (
        select(Connection)
        .join(Member, Member.id == Connection.member_id)
        .where(Member.discord_user_id == discord_user_id, Connection.status == "active")
    )
    return await session.scalar(stmt)


async def mark_connection_broken(
    session: AsyncSession,
    member_id: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Mark a member's connection broken and return True only for the first notice."""
    ts = now or datetime.now(UTC)
    stmt = (
        update(Connection)
        .where(
            Connection.member_id == member_id,
            Connection.relink_notified_at.is_(None),
        )
        .values(status="broken", relink_notified_at=ts, updated_at=ts)
    )
    result = await session.execute(stmt)
    if (result.rowcount or 0) > 0:
        await session.commit()
        return True

    await session.execute(
        update(Connection)
        .where(Connection.member_id == member_id)
        .values(status="broken", updated_at=ts)
    )
    await session.commit()
    return False
