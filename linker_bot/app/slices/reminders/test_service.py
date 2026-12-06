from collections.abc import AsyncIterator
from datetime import UTC, datetime, time
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base
from app.core.vault import TokenVault
from app.slices.account.service import complete_link, start_link, unlink
from app.slices.reminders import commands as reminders_commands
from app.slices.reminders.models import ReminderSettings, SentReminder
from app.slices.reminders.service import (
    DMBlockedError,
    configure_reminders,
    is_in_quiet_hours,
    run_reminder_checks,
)
from app.slices.tasks.api import TASKS_SCOPE
from app.slices.today.api import CALENDAR_READONLY_SCOPE
from tests.fakes import (
    FakeDiscordInteraction,
    FakeGoogleCalendarClient,
    FakeGoogleOAuthClient,
    FakeGoogleTasksClient,
)


def _extract_state(auth_url: str) -> str:
    return parse_qs(urlparse(auth_url).query)["state"][0]


class FakeDMTransport:
    """Fake DM sender that can simulate blocked DMs or a mid-run worker crash."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.block_dms = False
        self.crash_after_calls: int | None = None

    async def send_dm(self, discord_user_id: str, message: str) -> None:
        if self.crash_after_calls is not None and len(self.sent) >= self.crash_after_calls:
            raise RuntimeError("Simulated worker crash")
        if self.block_dms:
            raise DMBlockedError("User has DMs disabled")
        self.sent.append((discord_user_id, message))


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


async def _link_member(
    session: AsyncSession,
    vault: TokenVault,
    discord_id: str = "123",
    display_name: str = "Alice",
) -> FakeGoogleOAuthClient:
    google = FakeGoogleOAuthClient(
        scopes=["openid", "email", CALENDAR_READONLY_SCOPE, TASKS_SCOPE]
    )
    url = await start_link(session, discord_id, display_name, google_client=google)
    await complete_link(
        session, _extract_state(url), "code-1", google_client=google, vault=vault
    )
    return google


def test_quiet_hours_handles_overnight_and_same_day() -> None:
    assert is_in_quiet_hours(time(23, 0), "22:00", "08:00") is True
    assert is_in_quiet_hours(time(7, 30), "22:00", "08:00") is True
    assert is_in_quiet_hours(time(8, 0), "22:00", "08:00") is False
    assert is_in_quiet_hours(time(12, 0), "22:00", "08:00") is False
    assert is_in_quiet_hours(time(13, 0), "12:00", "14:00") is True


async def test_worker_restart_causes_no_lost_or_duplicate_reminders(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    now = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    calendar = FakeGoogleCalendarClient(
        events=[
            {
                "id": "ev-1",
                "summary": "Design Review",
                "status": "confirmed",
                "start": {"dateTime": "2026-12-06T10:10:00Z"},
                "end": {"dateTime": "2026-12-06T10:40:00Z"},
            },
            {
                "id": "ev-2",
                "summary": "Standup",
                "status": "confirmed",
                "start": {"dateTime": "2026-12-06T10:12:00Z"},
                "end": {"dateTime": "2026-12-06T10:25:00Z"},
            },
        ]
    )
    tasks_client = FakeGoogleTasksClient()
    dm = FakeDMTransport()
    dm.crash_after_calls = 1  # Crash right before sending the 2nd reminder

    async with session_factory() as session:
        google = await _link_member(session, vault)
        await configure_reminders(session, "123", "Alice", enabled=True, lead_minutes=15)

        with pytest.raises(RuntimeError, match="Simulated worker crash"):
            await run_reminder_checks(
                session,
                dm_transport=dm,
                calendar_client=calendar,
                tasks_client=tasks_client,
                google_client=google,
                vault=vault,
                now=now,
            )

    assert len(dm.sent) == 1
    assert "Design Review" in dm.sent[0][1]

    # Worker restarts and re-runs the periodic check
    dm.crash_after_calls = None
    async with session_factory() as session:
        summary = await run_reminder_checks(
            session,
            dm_transport=dm,
            calendar_client=calendar,
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
            now=now,
        )

    assert summary.sent == 1
    assert summary.skipped_duplicate == 1
    assert len(dm.sent) == 2
    assert "Standup" in dm.sent[1][1]


async def test_unique_constraint_rejects_duplicate_sent_reminder(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    now = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    async with session_factory() as session:
        await _link_member(session, vault)
        await configure_reminders(session, "123", "Alice", enabled=True)
        session.add(
            SentReminder(
                member_id=1, kind="event", target_key="ev-1:t1", status="sent", sent_at=now
            )
        )
        await session.commit()

        session.add(
            SentReminder(
                member_id=1, kind="event", target_key="ev-1:t1", status="sent", sent_at=now
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()


async def test_blocked_dm_is_recorded_and_quiet_hours_suppress_sends(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    calendar = FakeGoogleCalendarClient(
        events=[
            {
                "id": "ev-1",
                "summary": "Late Call",
                "status": "confirmed",
                "start": {"dateTime": "2026-12-06T23:10:00Z"},
                "end": {"dateTime": "2026-12-06T23:30:00Z"},
            }
        ]
    )
    tasks_client = FakeGoogleTasksClient()
    dm = FakeDMTransport()
    dm.block_dms = True

    async with session_factory() as session:
        google = await _link_member(session, vault)
        await configure_reminders(
            session,
            "123",
            "Alice",
            enabled=True,
            lead_minutes=15,
            quiet_hours="22:00-08:00",
        )

        # During quiet hours (23:00 UTC) -> suppressed
        quiet_summary = await run_reminder_checks(
            session,
            dm_transport=dm,
            calendar_client=calendar,
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
            now=datetime(2026, 12, 6, 23, 0, tzinfo=UTC),
        )
        assert quiet_summary.skipped_quiet == 1
        assert quiet_summary.sent == 0

        # Outside quiet hours (after updating quiet hours to off) with blocked DMs
        await configure_reminders(session, "123", "Alice", quiet_hours="off")
        blocked_summary = await run_reminder_checks(
            session,
            dm_transport=dm,
            calendar_client=calendar,
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
            now=datetime(2026, 12, 6, 23, 0, tzinfo=UTC),
        )
        assert blocked_summary.blocked == 1

        settings = await session.get(ReminderSettings, 1)
        assert settings is not None
        assert settings.dm_blocked is True

        sent_row = await session.scalar(select(SentReminder))
        assert sent_row is not None
        assert sent_row.status == "blocked"


async def test_daily_digest_and_unlink_cleanup(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    calendar = FakeGoogleCalendarClient(events=[])
    tasks_client = FakeGoogleTasksClient(
        initial_tasks=[{"id": "t1", "title": "Submit PR", "status": "needsAction"}]
    )
    dm = FakeDMTransport()
    now = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)

    async with session_factory() as session:
        google = await _link_member(session, vault)
        await configure_reminders(
            session, "123", "Alice", enabled=True, digest_time="08:30"
        )
        s1 = await run_reminder_checks(
            session,
            dm_transport=dm,
            calendar_client=calendar,
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
            now=now,
        )
        s2 = await run_reminder_checks(
            session,
            dm_transport=dm,
            calendar_client=calendar,
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
            now=now,
        )
        assert s1.sent == 1
        assert s2.skipped_duplicate == 1
        assert "Open tasks: 1" in dm.sent[0][1]

        await unlink(session, "123", google_client=google, vault=vault)
        assert await session.scalar(select(ReminderSettings)) is None
        assert await session.scalar(select(SentReminder)) is None


async def test_reminders_command_replies_privately(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reminders_commands, "get_session_factory", lambda: session_factory)
    interaction = FakeDiscordInteraction()
    await reminders_commands.handle_reminders_command(
        interaction,  # type: ignore[arg-type]
        enabled=True,
        lead_minutes=10,
        quiet_hours="22:00-07:30",
        digest_time="08:00",
    )
    assert interaction.response.ephemeral is True
    msg = str(interaction.all_messages[0]["content"])
    assert "Lead time: 10 minutes" in msg
    assert "22:00-07:30" in msg
    assert "08:00" in msg
