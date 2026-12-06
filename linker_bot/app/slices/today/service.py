import threading
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import google_auth_httplib2
import httplib2
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol, InvalidGrantError
from app.core.members import get_member_by_discord_id, get_or_create_member
from app.core.vault import TokenVault
from app.slices.account import api as account_api

CALENDAR_READONLY_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"


class InvalidTimezoneError(Exception):
    """Raised when an IANA timezone name is invalid."""


@dataclass(frozen=True)
class CalendarEvent:
    """Normalized Google Calendar event (never persisted)."""

    id: str
    summary: str
    start: datetime | None
    end: datetime | None
    all_day_date: date | None
    is_all_day: bool
    is_cancelled: bool
    is_recurring: bool


@dataclass(frozen=True)
class TodaySchedule:
    """Result of /today lookup for a member."""

    timezone: str
    local_date: date
    events: list[CalendarEvent]
    auth_url: str | None = None
    notice: str | None = None

    def format_message(self) -> str:
        if self.auth_url:
            return (
                "Calendar read-only permission is needed for `/today`. "
                f"Grant access here (single-use link):\n{self.auth_url}"
            )
        if self.notice:
            return self.notice
        if not self.events:
            return f"**Today ({self.local_date.isoformat()}, {self.timezone})**\nNo events scheduled."

        lines = [f"**Today ({self.local_date.isoformat()}, {self.timezone})**"]
        for ev in self.events:
            tags: list[str] = []
            if ev.is_cancelled:
                tags.append("Cancelled")
            if ev.is_recurring:
                tags.append("recurring")
            suffix = f" ({', '.join(tags)})" if tags else ""

            if ev.is_all_day:
                lines.append(f"- [All day] {ev.summary}{suffix}")
            elif ev.start is not None and ev.end is not None:
                lines.append(
                    f"- {ev.start.strftime('%H:%M')}–{ev.end.strftime('%H:%M')} {ev.summary}{suffix}"
                )
            else:
                lines.append(f"- {ev.summary}{suffix}")
        return "\n".join(lines)


class CalendarClientProtocol(Protocol):
    """Interface for Google Calendar reads (real or fake)."""

    def list_events(
        self,
        access_token: str,
        *,
        time_min: datetime,
        time_max: datetime,
        time_zone: str,
    ) -> list[dict[str, Any]]: ...


class GoogleCalendarClient:
    """Google Calendar v3 read-only client with per-thread transport."""

    def __init__(self) -> None:
        self._thread_local = threading.local()

    def _get_http(self) -> httplib2.Http:
        http = getattr(self._thread_local, "http", None)
        if http is None:
            http = httplib2.Http(timeout=15)
            self._thread_local.http = http
        return http

    def list_events(
        self,
        access_token: str,
        *,
        time_min: datetime,
        time_max: datetime,
        time_zone: str,
    ) -> list[dict[str, Any]]:
        creds = Credentials(token=access_token)
        authed_http = google_auth_httplib2.AuthorizedHttp(creds, http=self._get_http())
        service = build(
            "calendar", "v3", http=authed_http, cache_discovery=False
        )
        try:
            resp = (
                service.events()
                .list(
                    calendarId="primary",
                    timeMin=time_min.isoformat(),
                    timeMax=time_max.isoformat(),
                    timeZone=time_zone,
                    singleEvents=True,
                    showDeleted=True,
                    orderBy="startTime",
                )
                .execute(num_retries=2)
            )
        except HttpError as exc:
            if exc.resp.status == 401 or "invalid_grant" in str(exc).lower():
                raise InvalidGrantError("Google Calendar grant invalid") from exc
            raise
        return list(resp.get("items", []))


async def set_timezone(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    tz_name: str,
) -> str:
    """Validate and persist an IANA timezone on the member record."""
    cleaned = tz_name.strip()
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidTimezoneError(
            f"Unknown timezone `{cleaned}`. Use an IANA name like `Asia/Kolkata` or `America/New_York`."
        ) from exc

    member = await get_or_create_member(session, discord_user_id, discord_display_name)
    member.timezone = cleaned
    await session.commit()
    return cleaned


def _parse_event(raw: dict[str, Any], tz: ZoneInfo) -> CalendarEvent:
    status = str(raw.get("status", "confirmed")).lower()
    is_cancelled = status == "cancelled"
    is_recurring = bool(raw.get("recurringEventId"))
    summary = str(raw.get("summary") or "(No title)")

    start_raw = raw.get("start") or {}
    end_raw = raw.get("end") or {}

    if "date" in start_raw:
        all_day_date = date.fromisoformat(str(start_raw["date"]))
        return CalendarEvent(
            id=str(raw.get("id", "")),
            summary=summary,
            start=None,
            end=None,
            all_day_date=all_day_date,
            is_all_day=True,
            is_cancelled=is_cancelled,
            is_recurring=is_recurring,
        )

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    if "dateTime" in start_raw:
        start_dt = datetime.fromisoformat(str(start_raw["dateTime"])).astimezone(tz)
    if "dateTime" in end_raw:
        end_dt = datetime.fromisoformat(str(end_raw["dateTime"])).astimezone(tz)

    return CalendarEvent(
        id=str(raw.get("id", "")),
        summary=summary,
        start=start_dt,
        end=end_dt,
        all_day_date=None,
        is_all_day=False,
        is_cancelled=is_cancelled,
        is_recurring=is_recurring,
    )


async def get_events_in_window(
    session: AsyncSession,
    discord_user_id: str,
    *,
    start: datetime,
    end: datetime,
    calendar_client: CalendarClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> list[CalendarEvent]:
    """Fetch and normalize Calendar events for a member within [start, end)."""
    member, access_token = await account_api.get_member_access_token(
        session,
        discord_user_id,
        required_scope=CALENDAR_READONLY_SCOPE,
        google_client=google_client,
        vault=vault,
        now=now,
    )
    tz = ZoneInfo(member.timezone)
    try:
        raw_events = calendar_client.list_events(
            access_token, time_min=start, time_max=end, time_zone=member.timezone
        )
    except InvalidGrantError as exc:
        should_notify = await account_api.mark_connection_broken(
            session, member.id, now=now
        )
        raise account_api.BrokenConnectionError(
            should_notify=should_notify
        ) from exc

    return [_parse_event(raw, tz) for raw in raw_events]


async def get_today_schedule(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    *,
    calendar_client: CalendarClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> TodaySchedule:
    """Return today's schedule in the member's timezone, or an auth prompt."""
    ref_now = now or datetime.now(UTC)
    member = await get_member_by_discord_id(session, discord_user_id)
    tz_name = member.timezone if member is not None else "UTC"
    tz = ZoneInfo(tz_name)
    local_date = ref_now.astimezone(tz).date()
    day_start = datetime.combine(local_date, time.min, tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    try:
        events = await get_events_in_window(
            session,
            discord_user_id,
            start=day_start,
            end=day_end,
            calendar_client=calendar_client,
            google_client=google_client,
            vault=vault,
            now=ref_now,
        )
    except account_api.NotLinkedError:
        return TodaySchedule(
            timezone=tz_name,
            local_date=local_date,
            events=[],
            notice="Please run `/link` first to connect your Google account.",
        )
    except account_api.BrokenConnectionError as exc:
        msg = (
            "Your Google access was revoked. Please run `/link` to reconnect."
            if exc.should_notify
            else "Your Google connection needs relinking. Please run `/link`."
        )
        return TodaySchedule(
            timezone=tz_name, local_date=local_date, events=[], notice=msg
        )
    except account_api.MissingScopeError:
        auth_url = await account_api.start_incremental_link(
            session,
            discord_user_id,
            discord_display_name,
            scopes=[CALENDAR_READONLY_SCOPE],
            google_client=google_client,
            now=ref_now,
        )
        return TodaySchedule(
            timezone=tz_name,
            local_date=local_date,
            events=[],
            auth_url=auth_url,
        )

    return TodaySchedule(timezone=tz_name, local_date=local_date, events=events)
