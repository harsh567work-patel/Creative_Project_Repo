from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base, get_db_session
from app.core.members import Member, get_member_by_discord_id
from app.core.vault import TokenVault
from app.slices.account import api as account_api
from app.slices.account import commands as account_commands
from app.slices.account import routes as account_routes
from app.slices.account.models import Connection, OAuthState
from app.slices.account.service import (
    StateAlreadyUsedError,
    StateExpiredError,
    complete_link,
    get_pending_link,
    start_link,
    unlink,
)
from tests.fakes import FakeDiscordInteraction, FakeGoogleOAuthClient


def _extract_state(auth_url: str) -> str:
    query = parse_qs(urlparse(auth_url).query)
    return query["state"][0]


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    account_api.clear_cleanup_callbacks()
    await engine.dispose()


@pytest.fixture
def vault() -> TokenVault:
    key1 = Fernet.generate_key().decode("utf-8")
    key2 = Fernet.generate_key().decode("utf-8")
    return TokenVault([key1, key2])


async def test_link_encrypts_tokens_and_supports_multifernet_rotation(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient()
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    async with session_factory() as session:
        auth_url = await start_link(
            session,
            "111222333",
            "Alice#1234",
            google_client=google,
            ttl_seconds=600,
            now=now,
        )
        state = _extract_state(auth_url)

        pending = await get_pending_link(
            session, state, now=now + timedelta(seconds=30)
        )
        assert pending.discord_display_name == "Alice#1234"

        result = await complete_link(
            session,
            state,
            "auth-code-1",
            google_client=google,
            vault=vault,
            now=now + timedelta(seconds=35),
        )
        assert result.google_email == "harsh@example.com"

        conn = await account_api.get_active_connection(session, "111222333")
        assert conn is not None
        assert conn.encrypted_access_token != "access-for-auth-code-1"
        assert conn.encrypted_refresh_token is not None
        assert conn.encrypted_refresh_token != "refresh-for-auth-code-1"
        assert vault.decrypt(conn.encrypted_access_token) == "access-for-auth-code-1"
        assert vault.decrypt(conn.encrypted_refresh_token) == "refresh-for-auth-code-1"

        rotated = vault.rotate(conn.encrypted_refresh_token)
        assert vault.decrypt(rotated) == "refresh-for-auth-code-1"


async def test_reused_link_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient()
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    async with session_factory() as session:
        auth_url = await start_link(
            session, "111222333", "Alice#1234", google_client=google, now=now
        )
        state = _extract_state(auth_url)

        await complete_link(
            session,
            state,
            "code-1",
            google_client=google,
            vault=vault,
            now=now + timedelta(seconds=5),
        )

        with pytest.raises(StateAlreadyUsedError):
            await get_pending_link(session, state, now=now + timedelta(seconds=10))

        with pytest.raises(StateAlreadyUsedError):
            await complete_link(
                session,
                state,
                "code-2",
                google_client=google,
                vault=vault,
                now=now + timedelta(seconds=15),
            )


async def test_expired_link_is_rejected(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient()
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    async with session_factory() as session:
        auth_url = await start_link(
            session,
            "111222333",
            "Alice#1234",
            google_client=google,
            ttl_seconds=60,
            now=now,
        )
        state = _extract_state(auth_url)

        expired_at = now + timedelta(seconds=61)
        with pytest.raises(StateExpiredError):
            await get_pending_link(session, state, now=expired_at)

        with pytest.raises(StateExpiredError):
            await complete_link(
                session,
                state,
                "code-1",
                google_client=google,
                vault=vault,
                now=expired_at,
            )


async def test_invalid_grant_produces_single_relink_notice(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient()
    now = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)

    async with session_factory() as session:
        auth_url = await start_link(
            session, "111222333", "Alice#1234", google_client=google, now=now
        )
        await complete_link(
            session,
            _extract_state(auth_url),
            "code-1",
            google_client=google,
            vault=vault,
            now=now + timedelta(seconds=5),
        )
        member = await get_member_by_discord_id(session, "111222333")
        assert member is not None

        first_notice = await account_api.mark_connection_broken(session, member.id)
        second_notice = await account_api.mark_connection_broken(session, member.id)

        assert first_notice is True
        assert second_notice is False
        assert await account_api.get_active_connection(session, "111222333") is None


async def test_unlink_revokes_token_runs_cleanups_and_erases_data(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient()
    cleaned_member_ids: list[int] = []

    async def fake_slice_cleanup(session: AsyncSession, member_id: int) -> None:
        cleaned_member_ids.append(member_id)

    account_api.register_cleanup(fake_slice_cleanup)

    async with session_factory() as session:
        auth_url = await start_link(
            session, "111222333", "Alice#1234", google_client=google
        )
        await complete_link(
            session,
            _extract_state(auth_url),
            "code-1",
            google_client=google,
            vault=vault,
        )
        member = await get_member_by_discord_id(session, "111222333")
        assert member is not None
        expected_member_id = member.id

        removed = await unlink(
            session, "111222333", google_client=google, vault=vault
        )
        assert removed is True
        assert google.revoked_tokens == ["refresh-for-code-1"]
        assert cleaned_member_ids == [expected_member_id]
        assert await session.scalar(select(Member)) is None
        assert await session.scalar(select(Connection)) is None
        assert await session.scalar(select(OAuthState)) is None


async def test_confirmation_page_names_discord_account_and_rejects_reuse(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = FakeGoogleOAuthClient()
    app = FastAPI()
    app.include_router(account_routes.router)

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db_session] = _override_db
    monkeypatch.setattr(account_routes, "GoogleOAuthClient", lambda: google)
    monkeypatch.setattr(account_routes, "get_vault", lambda: vault)

    async with session_factory() as session:
        auth_url = await start_link(
            session, "999", "Bob#4321", google_client=google
        )
    state = _extract_state(auth_url)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        callback_resp = await client.get(
            "/oauth/google/callback", params={"state": state, "code": "abc"}
        )
        assert callback_resp.status_code == 200
        assert "Bob#4321" in callback_resp.text

        confirm_resp = await client.post(
            "/oauth/google/confirm", data={"state": state, "code": "abc"}
        )
        assert confirm_resp.status_code == 200
        assert "Bob#4321" in confirm_resp.text

        reused_resp = await client.post(
            "/oauth/google/confirm", data={"state": state, "code": "abc"}
        )
        assert reused_resp.status_code == 400
        assert "already been used" in reused_resp.text


async def test_link_and_unlink_discord_commands(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = FakeGoogleOAuthClient()
    monkeypatch.setattr(account_commands, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(account_commands, "GoogleOAuthClient", lambda _s: google)
    monkeypatch.setattr(account_commands, "get_vault", lambda: vault)

    link_interaction = FakeDiscordInteraction()
    await account_commands.handle_link_command(link_interaction)  # type: ignore[arg-type]
    assert link_interaction.response.ephemeral is True
    assert "https://accounts.google.com/o/oauth2/auth" in str(
        link_interaction.all_messages[0]["content"]
    )

    unlink_interaction = FakeDiscordInteraction()
    await account_commands.handle_unlink_command(unlink_interaction)  # type: ignore[arg-type]
    assert unlink_interaction.response.ephemeral is True
    assert "erased" in str(unlink_interaction.all_messages[0]["content"]).lower()
