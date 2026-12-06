import re
import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

import google_auth_httplib2
import httplib2
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol, InvalidGrantError
from app.core.vault import TokenVault
from app.slices.account import api as account_api

TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class InvalidDueDateError(Exception):
    """Raised when a due date is invalid or includes a time component."""


class TaskNotFoundError(Exception):
    """Raised when a task ID does not exist in Google Tasks."""


@dataclass(frozen=True)
class TaskItem:
    """Normalized Google Task item."""

    id: str
    title: str
    due_date: date | None
    completed: bool


@dataclass(frozen=True)
class TasksListResult:
    """Result of /tasks lookup."""

    tasks: list[TaskItem]
    auth_url: str | None = None
    notice: str | None = None

    def format_message(self) -> str:
        if self.auth_url:
            return (
                "Google Tasks permission is needed for `/tasks`. "
                f"Grant access here (single-use link):\n{self.auth_url}"
            )
        if self.notice:
            return self.notice
        if not self.tasks:
            return "**Tasks**\nNo open tasks."

        lines = ["**Open Tasks**"]
        for task in self.tasks:
            due_part = f" (due {task.due_date.isoformat()})" if task.due_date else ""
            lines.append(f"- `{task.id}` {task.title}{due_part}")
        return "\n".join(lines)


@dataclass(frozen=True)
class TaskActionResult:
    """Result of /addtask or /done."""

    task: TaskItem | None = None
    message: str = ""
    auth_url: str | None = None
    notice: str | None = None

    def format_message(self) -> str:
        if self.auth_url:
            return (
                "Google Tasks permission is needed. "
                f"Grant access here (single-use link):\n{self.auth_url}"
            )
        if self.notice:
            return self.notice
        return self.message


class TasksClientProtocol(Protocol):
    """Interface for Google Tasks v1 operations (real or fake)."""

    def list_tasks(
        self, access_token: str, *, show_completed: bool = False
    ) -> list[dict[str, Any]]: ...

    def insert_task(
        self, access_token: str, *, title: str, due_date: date | None = None
    ) -> dict[str, Any]: ...

    def complete_task(
        self, access_token: str, *, task_id: str
    ) -> dict[str, Any]: ...


class GoogleTasksClient:
    """Google Tasks v1 client with per-thread transport."""

    def __init__(self) -> None:
        self._thread_local = threading.local()

    def _get_http(self) -> httplib2.Http:
        http = getattr(self._thread_local, "http", None)
        if http is None:
            http = httplib2.Http(timeout=15)
            self._thread_local.http = http
        return http

    def _service(self, access_token: str) -> Any:
        creds = Credentials(token=access_token)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=self._get_http())
        return build("tasks", "v1", http=authed_http, cache_discovery=False)

    def _handle_http_error(self, exc: HttpError) -> None:
        if exc.resp.status == 401 or "invalid_grant" in str(exc).lower():
            raise InvalidGrantError("Google Tasks grant invalid") from exc
        if exc.resp.status == 404:
            raise TaskNotFoundError("Task not found.") from exc
        raise exc

    def list_tasks(
        self, access_token: str, *, show_completed: bool = False
    ) -> list[dict[str, Any]]:
        try:
            resp = (
                self._service(access_token)
                .tasks()
                .list(
                    tasklist="@default",
                    showCompleted=show_completed,
                    showHidden=False,
                )
                .execute(num_retries=2)
            )
        except HttpError as exc:
            self._handle_http_error(exc)
        return list(resp.get("items", []))

    def insert_task(
        self, access_token: str, *, title: str, due_date: date | None = None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if due_date is not None:
            body["due"] = f"{due_date.isoformat()}T00:00:00.000Z"
        try:
            return dict(
                self._service(access_token)
                .tasks()
                .insert(tasklist="@default", body=body)
                .execute(num_retries=2)
            )
        except HttpError as exc:
            self._handle_http_error(exc)
        return {}

    def complete_task(self, access_token: str, *, task_id: str) -> dict[str, Any]:
        try:
            return dict(
                self._service(access_token)
                .tasks()
                .patch(
                    tasklist="@default",
                    task=task_id,
                    body={
                        "status": "completed",
                        "completed": datetime.now(UTC).isoformat(),
                    },
                )
                .execute(num_retries=2)
            )
        except HttpError as exc:
            self._handle_http_error(exc)
        return {}


def parse_due_date(due_str: str | None) -> date | None:
    """Parse a strict YYYY-MM-DD due date; reject any time component."""
    if due_str is None or not due_str.strip():
        return None
    cleaned = due_str.strip()
    if not _DATE_ONLY_RE.fullmatch(cleaned):
        raise InvalidDueDateError(
            "Google Tasks stores due dates without times. "
            "Use `YYYY-MM-DD` (for example `2026-12-10`) without a time."
        )
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise InvalidDueDateError(
            f"Invalid calendar date `{cleaned}`. Use `YYYY-MM-DD`."
        ) from exc


def _parse_task(raw: dict[str, Any]) -> TaskItem:
    due_raw = raw.get("due")
    due_date: date | None = None
    if isinstance(due_raw, str) and len(due_raw) >= 10:
        due_date = date.fromisoformat(due_raw[:10])
    return TaskItem(
        id=str(raw.get("id", "")),
        title=str(raw.get("title") or "(Untitled)"),
        due_date=due_date,
        completed=str(raw.get("status", "")).lower() == "completed",
    )


async def list_open_tasks(
    session: AsyncSession,
    discord_user_id: str,
    *,
    tasks_client: TasksClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> list[TaskItem]:
    """Fetch open Google Tasks for a member (raises account errors on auth issues)."""
    member, access_token = await account_api.get_member_access_token(
        session,
        discord_user_id,
        required_scope=TASKS_SCOPE,
        google_client=google_client,
        vault=vault,
        now=now,
    )
    try:
        raw_items = tasks_client.list_tasks(access_token, show_completed=False)
    except InvalidGrantError as exc:
        should_notify = await account_api.mark_connection_broken(
            session, member.id, now=now
        )
        raise account_api.BrokenConnectionError(
            should_notify=should_notify
        ) from exc

    return [_parse_task(item) for item in raw_items if item.get("status") != "completed"]


async def get_tasks_view(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    *,
    tasks_client: TasksClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> TasksListResult:
    """Return open tasks for /tasks or an auth prompt."""
    try:
        tasks = await list_open_tasks(
            session,
            discord_user_id,
            tasks_client=tasks_client,
            google_client=google_client,
            vault=vault,
            now=now,
        )
    except account_api.NotLinkedError:
        return TasksListResult(
            tasks=[], notice="Please run `/link` first to connect your Google account."
        )
    except account_api.BrokenConnectionError as exc:
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if exc.should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TasksListResult(tasks=[], notice=msg)
    except account_api.MissingScopeError:
        auth_url = await account_api.start_incremental_link(
            session,
            discord_user_id,
            discord_display_name,
            scopes=[TASKS_SCOPE],
            google_client=google_client,
            now=now,
        )
        return TasksListResult(tasks=[], auth_url=auth_url)

    return TasksListResult(tasks=tasks)


async def add_task(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    title: str,
    due_str: str | None = None,
    *,
    tasks_client: TasksClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> TaskActionResult:
    """Create a Google Task with an optional date-only due date."""
    clean_title = title.strip()
    if not clean_title:
        return TaskActionResult(notice="Task title cannot be empty.")

    try:
        due_date = parse_due_date(due_str)
    except InvalidDueDateError as exc:
        return TaskActionResult(notice=str(exc))

    try:
        member, access_token = await account_api.get_member_access_token(
            session,
            discord_user_id,
            required_scope=TASKS_SCOPE,
            google_client=google_client,
            vault=vault,
            now=now,
        )
    except account_api.NotLinkedError:
        return TaskActionResult(
            notice="Please run `/link` first to connect your Google account."
        )
    except account_api.BrokenConnectionError as exc:
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if exc.should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TaskActionResult(notice=msg)
    except account_api.MissingScopeError:
        auth_url = await account_api.start_incremental_link(
            session,
            discord_user_id,
            discord_display_name,
            scopes=[TASKS_SCOPE],
            google_client=google_client,
            now=now,
        )
        return TaskActionResult(auth_url=auth_url)

    try:
        created = tasks_client.insert_task(
            access_token, title=clean_title, due_date=due_date
        )
    except InvalidGrantError:
        should_notify = await account_api.mark_connection_broken(
            session, member.id, now=now
        )
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TaskActionResult(notice=msg)

    item = _parse_task(created)
    due_note = f" (due {item.due_date.isoformat()})" if item.due_date else ""
    return TaskActionResult(
        task=item, message=f"Added task `{item.id}`: {item.title}{due_note}"
    )


async def complete_task(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    task_id: str,
    *,
    tasks_client: TasksClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> TaskActionResult:
    """Mark a Google Task completed by ID."""
    clean_id = task_id.strip()
    if not clean_id:
        return TaskActionResult(notice="Please provide a task ID.")

    try:
        member, access_token = await account_api.get_member_access_token(
            session,
            discord_user_id,
            required_scope=TASKS_SCOPE,
            google_client=google_client,
            vault=vault,
            now=now,
        )
    except account_api.NotLinkedError:
        return TaskActionResult(
            notice="Please run `/link` first to connect your Google account."
        )
    except account_api.BrokenConnectionError as exc:
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if exc.should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TaskActionResult(notice=msg)
    except account_api.MissingScopeError:
        auth_url = await account_api.start_incremental_link(
            session,
            discord_user_id,
            discord_display_name,
            scopes=[TASKS_SCOPE],
            google_client=google_client,
            now=now,
        )
        return TaskActionResult(auth_url=auth_url)

    try:
        updated = tasks_client.complete_task(access_token, task_id=clean_id)
    except InvalidGrantError:
        should_notify = await account_api.mark_connection_broken(
            session, member.id, now=now
        )
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TaskActionResult(notice=msg)
    except TaskNotFoundError:
        return TaskActionResult(notice=f"Task `{clean_id}` was not found.")

    item = _parse_task(updated)
    return TaskActionResult(task=item, message=f"Completed task `{item.id}`: {item.title}")
