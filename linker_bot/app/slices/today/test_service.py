from collections.abc import AsyncIterator
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base
from app.core.members import get_member_by_discord_id
from app.core.vault import TokenVault
from app.slices.account.service import complete_link, start_link
from app.slices.today import commands as today_commands
from app.slices.today.service import (
    CALENDAR_READONLY_SCOPE,
    InvalidTimezoneError,
    get_today_schedule,
    set_timezone,
)
from tests.fakes import (
    FakeDiscordInteraction,
    FakeGoogleCalendarClient,
    FakeGoogleOAuthClient,
)


def _extract_state(auth_url: str) -> str:
    return parse_qs(urlparse(auth_url).query)["state"][0]


@pytest.fixture
async def session_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def vault() -> TokenVault:
    return TokenVault([Fernet.generate_key().decode("utf-8")])


async def test_set_timezone_valid_and_invalid(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        saved = await set_timezone(session, "123", "Alice", "Asia/Kolkata")
        assert saved == "Asia/Kolkata"
        member = await get_member_by_discord_id(session, "123")
        assert member is not None
        assert member.timezone == "Asia/Kolkata"

        with pytest.raises(InvalidTimezoneError):
            await set_timezone(session, "123", "Alice", "Mars/Olympus")


async def test_today_requests_calendar_scope_on_first_use(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email"])
    calendar = FakeGoogleCalendarClient()

    async with session_factory() as session:
        url = await start_link(session, "123", "Alice", google_client=google)
        await complete_link(
            session, _extract_state(url), "c1", google_client=google, vault=vault
        )

        schedule = await get_today_schedule(
            session,
            "123",
            "Alice",
            calendar_client=calendar,
            google_client=google,
            vault=vault,
        )

    assert schedule.auth_url is not None
    scopes = parse_qs(urlparse(schedule.auth_url).query)["scope"][0].split()
    assert CALENDAR_READONLY_SCOPE in scopes
    assert calendar.calls == []


async def test_today_formats_all_day_recurring_and_cancelled_in_timezone(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email", CALENDAR_READONLY_SCOPE])
    calendar = FakeGoogleCalendarClient(
        events=[
            {
                "id": "ev-allday",
                "summary": "Company Holiday",
                "status": "confirmed",
                "start": {"date": "2026-12-06"},
                "end": {"date": "2026-12-07"},
            },
            {
                "id": "ev-rec-1",
                "summary": "Daily Standup",
                "status": "confirmed",
                "recurringEventId": "ev-rec-master",
                "start": {"dateTime": "2026-12-06T04:00:00Z"},
                "end": {"dateTime": "2026-12-06T04:30:00Z"},
            },
            {
                "id": "ev-cancel",
                "summary": "1:1 Sync",
                "status": "cancelled",
                "start": {"dateTime": "2026-12-06T06:00:00Z"},
                "end": {"dateTime": "2026-12-06T06:30:00Z"},
            },
        ]
    )
    now = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)

    async with session_factory() as session:
        await set_timezone(session, "123", "Alice", "Asia/Kolkata")
        url = await start_link(session, "123", "Alice", google_client=google, now=now)
        await complete_link(
            session,
            _extract_state(url),
            "c1",
            google_client=google,
            vault=vault,
            now=now,
        )

        schedule = await get_today_schedule(
            session,
            "123",
            "Alice",
            calendar_client=calendar,
            google_client=google,
            vault=vault,
            now=now,
        )

    text = schedule.format_message()
    assert "Asia/Kolkata" in text
    assert "[All day] Company Holiday" in text
    # 04:00Z–04:30Z -> 09:30–10:00 IST
    assert "09:30–10:00 Daily Standup (recurring)" in text
    # 06:00Z–06:30Z -> 11:30–12:00 IST
    assert "11:30–12:00 1:1 Sync (Cancelled)" in text


async def test_today_and_timezone_commands_reply_privately(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email", CALENDAR_READONLY_SCOPE])
    calendar = FakeGoogleCalendarClient(events=[])

    monkeypatch.setattr(today_commands, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(today_commands, "GoogleCalendarClient", lambda: calendar)
    monkeypatch.setattr(today_commands, "GoogleOAuthClient", lambda _s: google)
    monkeypatch.setattr(today_commands, "get_vault", lambda: vault)

    tz_interaction = FakeDiscordInteraction()
    await today_commands.handle_timezone_command(
        tz_interaction, "America/New_York"  # type: ignore[arg-type]
    )
    assert tz_interaction.response.ephemeral is True
    assert "America/New_York" in str(tz_interaction.all_messages[0]["content"])

    today_interaction = FakeDiscordInteraction()
    await today_commands.handle_today_command(today_interaction)  # type: ignore[arg-type]
    assert today_interaction.response.ephemeral is True
    assert len(today_interaction.all_messages) == 1
