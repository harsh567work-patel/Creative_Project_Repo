import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.fernet import InvalidToken
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol
from app.core.logging import get_logger
from app.core.members import (
    delete_member,
    get_member_by_discord_id,
    get_or_create_member,
)
from app.core.vault import TokenVault
from app.slices.account.api import get_cleanup_callbacks
from app.slices.account.models import Connection, OAuthState

logger = get_logger(__name__)


class AccountError(Exception):
    """Base error for account linking operations."""


class StateNotFoundError(AccountError):
    """Raised when an OAuth state token does not exist."""


class StateAlreadyUsedError(AccountError):
    """Raised when a single-use OAuth state token has already been consumed."""


class StateExpiredError(AccountError):
    """Raised when an OAuth state token has expired."""


@dataclass(frozen=True)
class PendingLink:
    """Validated pending OAuth link details for the confirmation page."""

    state: str
    discord_user_id: str
    discord_display_name: str
    expires_at: datetime


@dataclass(frozen=True)
class LinkResult:
    """Result returned after completing a Google account link."""

    discord_user_id: str
    discord_display_name: str
    google_email: str


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def start_link(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    *,
    google_client: GoogleOAuthClientProtocol,
    scopes: Sequence[str] | None = None,
    ttl_seconds: int = 600,
    now: datetime | None = None,
) -> str:
    """Create a single-use expiring OAuth state and return the Google auth URL."""
    ts = _as_utc(now or datetime.now(UTC))
    member = await get_or_create_member(session, discord_user_id, discord_display_name)
    state_token = secrets.token_urlsafe(32)
    oauth_state = OAuthState(
        state=state_token,
        member_id=member.id,
        discord_user_id=discord_user_id,
        discord_display_name=discord_display_name,
        expires_at=ts + timedelta(seconds=ttl_seconds),
        created_at=ts,
    )
    session.add(oauth_state)
    await session.commit()
    return google_client.build_authorization_url(state_token, scopes=scopes)


async def get_pending_link(
    session: AsyncSession,
    state: str,
    *,
    now: datetime | None = None,
) -> PendingLink:
    """Validate an OAuth state without consuming it, for rendering confirmation UI."""
    ts = _as_utc(now or datetime.now(UTC))
    record = await session.get(OAuthState, state)
    if record is None:
        raise StateNotFoundError("Invalid or unknown link token.")
    if record.used_at is not None:
        raise StateAlreadyUsedError("This link has already been used.")
    if _as_utc(record.expires_at) <= ts:
        raise StateExpiredError("This link has expired. Please run /link again.")

    return PendingLink(
        state=record.state,
        discord_user_id=record.discord_user_id,
        discord_display_name=record.discord_display_name,
        expires_at=_as_utc(record.expires_at),
    )


async def complete_link(
    session: AsyncSession,
    state: str,
    code: str,
    *,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> LinkResult:
    """Atomically consume OAuth state, exchange code, and store encrypted tokens."""
    ts = _as_utc(now or datetime.now(UTC))

    claim_stmt = (
        update(OAuthState)
        .where(
            OAuthState.state == state,
            OAuthState.used_at.is_(None),
            OAuthState.expires_at > ts,
        )
        .values(used_at=ts)
    )
    claim_result = await session.execute(claim_stmt)
    if (claim_result.rowcount or 0) == 0:
        record = await session.get(OAuthState, state)
        if record is None:
            raise StateNotFoundError("Invalid or unknown link token.")
        if record.used_at is not None:
            raise StateAlreadyUsedError("This link has already been used.")
        raise StateExpiredError("This link has expired. Please run /link again.")

    record = await session.get(OAuthState, state)
    assert record is not None

    tokens = google_client.exchange_code(code)
    encrypted_access = vault.encrypt(tokens.access_token)
    encrypted_refresh = (
        vault.encrypt(tokens.refresh_token) if tokens.refresh_token else None
    )
    scopes_str = " ".join(tokens.scopes)

    existing_conn = await session.scalar(
        select(Connection).where(Connection.member_id == record.member_id)
    )
    if existing_conn is None:
        session.add(
            Connection(
                member_id=record.member_id,
                google_subject=tokens.subject,
                google_email=tokens.email,
                encrypted_access_token=encrypted_access,
                encrypted_refresh_token=encrypted_refresh,
                token_expiry=tokens.expires_at,
                scopes=scopes_str,
                status="active",
                relink_notified_at=None,
                created_at=ts,
                updated_at=ts,
            )
        )
    else:
        existing_conn.google_subject = tokens.subject
        existing_conn.google_email = tokens.email
        existing_conn.encrypted_access_token = encrypted_access
        if encrypted_refresh is not None:
            existing_conn.encrypted_refresh_token = encrypted_refresh
        existing_conn.token_expiry = tokens.expires_at
        merged_scopes = sorted(set(existing_conn.scopes.split()) | set(tokens.scopes))
        existing_conn.scopes = " ".join(merged_scopes)
        existing_conn.status = "active"
        existing_conn.relink_notified_at = None
        existing_conn.updated_at = ts

    await session.commit()
    return LinkResult(
        discord_user_id=record.discord_user_id,
        discord_display_name=record.discord_display_name,
        google_email=tokens.email,
    )


async def unlink(
    session: AsyncSession,
    discord_user_id: str,
    *,
    google_client: GoogleOAuthClientProtocol | None = None,
    vault: TokenVault | None = None,
) -> bool:
    """Revoke Google access, run slice cleanups, and erase all member data."""
    member = await get_member_by_discord_id(session, discord_user_id)
    if member is None:
        return False

    conn = await session.scalar(
        select(Connection).where(Connection.member_id == member.id)
    )
    if conn is not None and google_client is not None and vault is not None:
        token_to_revoke = conn.encrypted_refresh_token or conn.encrypted_access_token
        try:
            google_client.revoke_token(vault.decrypt(token_to_revoke))
        except InvalidToken as exc:
            logger.warning("Skipping token revocation: %s", type(exc).__name__)

    for callback in get_cleanup_callbacks():
        await callback(session, member.id)

    await session.execute(delete(OAuthState).where(OAuthState.member_id == member.id))
    await session.execute(delete(Connection).where(Connection.member_id == member.id))
    await delete_member(session, member)
    await session.commit()
    return True
