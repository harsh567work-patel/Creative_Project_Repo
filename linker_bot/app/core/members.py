from datetime import UTC, datetime

from sqlalchemy import DateTime, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class Member(Base):
    """Discord member record shared across slices."""

    __tablename__ = "members"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    discord_user_id: Mapped[str] = mapped_column(
        String(32), unique=True, index=True, nullable=False
    )
    discord_display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), default="UTC", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )


async def get_member_by_discord_id(
    session: AsyncSession, discord_user_id: str
) -> Member | None:
    """Fetch a member by Discord user ID, or return None."""
    stmt = select(Member).where(Member.discord_user_id == discord_user_id)
    return await session.scalar(stmt)


async def get_or_create_member(
    session: AsyncSession, discord_user_id: str, discord_display_name: str
) -> Member:
    """Return an existing member or create one with updated display name."""
    member = await get_member_by_discord_id(session, discord_user_id)
    if member is not None:
        if member.discord_display_name != discord_display_name:
            member.discord_display_name = discord_display_name
        return member

    member = Member(
        discord_user_id=discord_user_id,
        discord_display_name=discord_display_name,
    )
    session.add(member)
    await session.flush()
    return member


async def delete_member(session: AsyncSession, member: Member) -> None:
    """Delete a member record (cascading to slice tables with FK ON DELETE CASCADE)."""
    await session.delete(member)
