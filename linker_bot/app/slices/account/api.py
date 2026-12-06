from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol, InvalidGrantError
from app.core.members import Member, get_member_by_discord_id
from app.core.vault import TokenVault
from app.slices.account.models import Connection

CleanupCallback = Callable[[AsyncSession, int], Awaitable[None]]

_cleanup_callbacks: list[CleanupCallback] = []


class NotLinkedError(Exception):
    """Raised when a Discord member has not linked a Google account."""


class BrokenConnectionError(Exception):
    """Raised when a member's Google connection is broken or revoked."""

    def __init__(self, *, should_notify: bool = False) -> None:
        super().__init__("Google connection is broken and needs relinking.")
        self.should_notify = should_notify


class MissingScopeError(Exception):
    """Raised when a member has not yet granted a slice's required Google scope."""

    def __init__(self, required_scope: str) -> None:
        super().__init__(f"Missing required Google scope: {required_scope}")
        self.required_scope = required_scope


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


async def start_incremental_link(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    *,
    scopes: Sequence[str],
    google_client: GoogleOAuthClientProtocol,
    ttl_seconds: int = 600,
    now: datetime | None = None,
) -> str:
    """Generate an incremental OAuth URL requesting additional slice scopes."""
    from app.slices.account.service import start_link

    return await start_link(
        session,
        discord_user_id,
        discord_display_name,
        google_client=google_client,
        scopes=scopes,
        ttl_seconds=ttl_seconds,
        now=now,
    )


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def get_member_access_token(
    session: AsyncSession,
    discord_user_id: str,
    *,
    required_scope: str,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> tuple[Member, str]:
    """Return (Member, access_token) for a required scope, refreshing if needed."""
    ts = _as_utc(now) or datetime.now(UTC)
    member = await get_member_by_discord_id(session, discord_user_id)
    if member is None:
        raise NotLinkedError("Member is not linked.")

    conn = await session.scalar(
        select(Connection).where(Connection.member_id == member.id)
    )
    if conn is None:
        raise NotLinkedError("Member has no Google connection.")
    if conn.status != "active":
        raise BrokenConnectionError(should_notify=False)

    granted = set(conn.scopes.split())
    if required_scope not in granted:
        raise MissingScopeError(required_scope)

    expiry = _as_utc(conn.token_expiry)
    needs_refresh = expiry is not None and expiry <= ts + timedelta(seconds=60)
    if not needs_refresh:
        return member, vault.decrypt(conn.encrypted_access_token)

    if not conn.encrypted_refresh_token:
        should_notify = await mark_connection_broken(session, member.id, now=ts)
        raise BrokenConnectionError(should_notify=should_notify)

    refresh_token = vault.decrypt(conn.encrypted_refresh_token)
    try:
        refreshed = google_client.refresh_access_token(refresh_token)
    except InvalidGrantError as exc:
        should_notify = await mark_connection_broken(session, member.id, now=ts)
        raise BrokenConnectionError(should_notify=should_notify) from exc

    conn.encrypted_access_token = vault.encrypt(refreshed.access_token)
    conn.token_expiry = refreshed.expires_at
    conn.updated_at = ts
    await session.commit()
    return member, refreshed.access_token
