from collections.abc import AsyncIterator
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.db import Base
from app.core.vault import TokenVault
from app.slices.account.service import complete_link, start_link
from app.slices.tasks import commands as tasks_commands
from app.slices.tasks.service import (
    TASKS_SCOPE,
    add_task,
    complete_task,
    get_tasks_view,
)
from tests.fakes import (
    FakeDiscordInteraction,
    FakeGoogleOAuthClient,
    FakeGoogleTasksClient,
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


async def test_tasks_requests_scope_on_first_use(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email"])
    tasks_client = FakeGoogleTasksClient()

    async with session_factory() as session:
        url = await start_link(session, "123", "Alice", google_client=google)
        await complete_link(
            session, _extract_state(url), "c1", google_client=google, vault=vault
        )

        view = await get_tasks_view(
            session,
            "123",
            "Alice",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )

    assert view.auth_url is not None
    scopes = parse_qs(urlparse(view.auth_url).query)["scope"][0].split()
    assert TASKS_SCOPE in scopes


async def test_addtask_rejects_time_and_accepts_date_only(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email", TASKS_SCOPE])
    tasks_client = FakeGoogleTasksClient()

    async with session_factory() as session:
        url = await start_link(session, "123", "Alice", google_client=google)
        await complete_link(
            session, _extract_state(url), "c1", google_client=google, vault=vault
        )

        rejected = await add_task(
            session,
            "123",
            "Alice",
            "Pay rent",
            "2026-12-10 14:30",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert "without times" in rejected.format_message()
        assert tasks_client.tasks == []

        rejected_iso = await add_task(
            session,
            "123",
            "Alice",
            "Pay rent",
            "2026-12-10T14:30:00Z",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert "without times" in rejected_iso.format_message()
        assert tasks_client.tasks == []

        created = await add_task(
            session,
            "123",
            "Alice",
            "Pay rent",
            "2026-12-10",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert created.task is not None
        assert created.task.title == "Pay rent"
        assert created.task.due_date == date(2026, 12, 10)
        assert len(tasks_client.tasks) == 1
        assert tasks_client.tasks[0]["due"] == "2026-12-10T00:00:00.000Z"


async def test_complete_task_from_either_side(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email", TASKS_SCOPE])
    # Pre-existing task created directly in Google
    tasks_client = FakeGoogleTasksClient(
        initial_tasks=[
            {
                "id": "google-side-1",
                "title": "Buy groceries",
                "status": "needsAction",
                "due": "2026-12-07T00:00:00.000Z",
            }
        ]
    )

    async with session_factory() as session:
        url = await start_link(session, "123", "Alice", google_client=google)
        await complete_link(
            session, _extract_state(url), "c1", google_client=google, vault=vault
        )

        # Add task from Discord
        added = await add_task(
            session,
            "123",
            "Alice",
            "Send report",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert added.task is not None

        # Complete the Google-created task from Discord
        done_google = await complete_task(
            session,
            "123",
            "Alice",
            "google-side-1",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert done_google.task is not None
        assert done_google.task.completed is True

        # Simulate completing the Discord-created task from Google side
        tasks_client.complete_task("tok", task_id=added.task.id)

        remaining = await get_tasks_view(
            session,
            "123",
            "Alice",
            tasks_client=tasks_client,
            google_client=google,
            vault=vault,
        )
        assert remaining.tasks == []


async def test_tasks_commands_reply_privately(
    session_factory: async_sessionmaker[AsyncSession],
    vault: TokenVault,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = FakeGoogleOAuthClient(scopes=["openid", "email", TASKS_SCOPE])
    tasks_client = FakeGoogleTasksClient()

    async with session_factory() as session:
        url = await start_link(session, "123456789", "harsh#0001", google_client=google)
        await complete_link(
            session, _extract_state(url), "c1", google_client=google, vault=vault
        )

    monkeypatch.setattr(tasks_commands, "get_session_factory", lambda: session_factory)
    monkeypatch.setattr(tasks_commands, "GoogleTasksClient", lambda: tasks_client)
    monkeypatch.setattr(tasks_commands, "GoogleOAuthClient", lambda _s: google)
    monkeypatch.setattr(tasks_commands, "get_vault", lambda: vault)

    add_interaction = FakeDiscordInteraction()
    await tasks_commands.handle_addtask_command(
        add_interaction, "Write docs", "2026-12-08"  # type: ignore[arg-type]
    )
    assert add_interaction.response.ephemeral is True
    assert "Write docs" in str(add_interaction.all_messages[0]["content"])

    list_interaction = FakeDiscordInteraction()
    await tasks_commands.handle_tasks_command(list_interaction)  # type: ignore[arg-type]
    assert list_interaction.response.ephemeral is True
    assert "Write docs" in str(list_interaction.all_messages[0]["content"])

    done_interaction = FakeDiscordInteraction()
    await tasks_commands.handle_done_command(
        done_interaction, "task-1"  # type: ignore[arg-type]
    )
    assert done_interaction.response.ephemeral is True
    assert "Completed task" in str(done_interaction.all_messages[0]["content"])
