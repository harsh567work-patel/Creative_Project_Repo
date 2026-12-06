from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urlencode

from app.core.google import GoogleTokens, InvalidGrantError
from app.slices.tasks.service import TaskNotFoundError


@dataclass
class FakeDiscordUser:
    """Minimal fake Discord user for testing slash commands."""

    id: int = 123456789
    display_name: str = "harsh#0001"


class FakeInteractionResponse:
    """Tracks defer and direct responses on a fake Discord interaction."""

    def __init__(self) -> None:
        self._done = False
        self.deferred = False
        self.ephemeral: bool | None = None
        self.messages: list[dict[str, object]] = []

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        self._done = True
        self.deferred = True
        self.ephemeral = ephemeral

    async def send_message(
        self, content: str, *, ephemeral: bool = False, embed: object = None
    ) -> None:
        self._done = True
        self.ephemeral = ephemeral
        self.messages.append({"content": content, "ephemeral": ephemeral, "embed": embed})


class FakeInteractionFollowup:
    """Tracks followup messages on a fake Discord interaction."""

    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(
        self, content: str, *, ephemeral: bool = False, embed: object = None
    ) -> None:
        self.messages.append({"content": content, "ephemeral": ephemeral, "embed": embed})


@dataclass
class FakeDiscordInteraction:
    """Fake Discord Interaction for testing commands without Discord."""

    user: FakeDiscordUser = field(default_factory=FakeDiscordUser)
    response: FakeInteractionResponse = field(default_factory=FakeInteractionResponse)
    followup: FakeInteractionFollowup = field(default_factory=FakeInteractionFollowup)

    @property
    def all_messages(self) -> list[dict[str, object]]:
        return [*self.response.messages, *self.followup.messages]


class FakeGoogleOAuthClient:
    """Fake Google OAuth client for testing without network calls."""

    def __init__(self, *, scopes: Sequence[str] | None = None) -> None:
        self.revoked_tokens: list[str] = []
        self.fail_with_invalid_grant = False
        self.exchanged_codes: list[str] = []
        self.default_scopes = list(scopes or ["openid", "email"])

    def build_authorization_url(
        self, state: str, scopes: Sequence[str] | None = None
    ) -> str:
        params = urlencode(
            {
                "state": state,
                "scope": " ".join(scopes or ["openid", "email"]),
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        return f"https://accounts.google.com/o/oauth2/auth?{params}"

    def exchange_code(self, code: str) -> GoogleTokens:
        if self.fail_with_invalid_grant:
            raise InvalidGrantError("Google grant revoked or expired")
        self.exchanged_codes.append(code)
        return GoogleTokens(
            access_token=f"access-for-{code}",
            refresh_token=f"refresh-for-{code}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes=list(self.default_scopes),
            subject="google-sub-123",
            email="harsh@example.com",
        )

    def refresh_access_token(self, refresh_token: str) -> GoogleTokens:
        if self.fail_with_invalid_grant:
            raise InvalidGrantError("Google grant revoked or expired")
        return GoogleTokens(
            access_token=f"refreshed-{refresh_token}",
            refresh_token=refresh_token,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            scopes=list(self.default_scopes),
            subject="google-sub-123",
            email="harsh@example.com",
        )

    def revoke_token(self, token: str) -> None:
        self.revoked_tokens.append(token)


class FakeGoogleCalendarClient:
    """Fake Google Calendar v3 client for testing Slice 2 and Slice 4."""

    def __init__(self, events: list[dict[str, object]] | None = None) -> None:
        self.events: list[dict[str, object]] = list(events or [])
        self.calls: list[dict[str, object]] = []

    def list_events(
        self,
        access_token: str,
        *,
        time_min: datetime,
        time_max: datetime,
        time_zone: str,
    ) -> list[dict[str, object]]:
        self.calls.append(
            {
                "access_token": access_token,
                "time_min": time_min,
                "time_max": time_max,
                "time_zone": time_zone,
            }
        )
        return list(self.events)


class FakeGoogleTasksClient:
    """Fake Google Tasks v1 client for testing Slice 3 and Slice 4."""

    def __init__(self, initial_tasks: list[dict[str, object]] | None = None) -> None:
        self.tasks: list[dict[str, object]] = [dict(t) for t in (initial_tasks or [])]
        self._next_id = len(self.tasks) + 1

    def list_tasks(
        self, access_token: str, *, show_completed: bool = False
    ) -> list[dict[str, object]]:
        if show_completed:
            return [dict(t) for t in self.tasks]
        return [dict(t) for t in self.tasks if t.get("status") != "completed"]

    def insert_task(
        self, access_token: str, *, title: str, due_date: date | None = None
    ) -> dict[str, object]:
        task_id = f"task-{self._next_id}"
        self._next_id += 1
        item: dict[str, object] = {
            "id": task_id,
            "title": title,
            "status": "needsAction",
        }
        if due_date is not None:
            item["due"] = f"{due_date.isoformat()}T00:00:00.000Z"
        self.tasks.append(item)
        return dict(item)

    def complete_task(self, access_token: str, *, task_id: str) -> dict[str, object]:
        for task in self.tasks:
            if task.get("id") == task_id:
                task["status"] = "completed"
                return dict(task)
        raise TaskNotFoundError(f"Task {task_id} not found")
