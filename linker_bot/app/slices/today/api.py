from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol
from app.core.vault import TokenVault
from app.slices.today.service import (
    CALENDAR_READONLY_SCOPE,
    CalendarClientProtocol,
    CalendarEvent,
    GoogleCalendarClient,
    get_events_in_window,
)

__all__ = [
    "CALENDAR_READONLY_SCOPE",
    "CalendarClientProtocol",
    "CalendarEvent",
    "GoogleCalendarClient",
    "get_events_in_window",
]


async def list_upcoming_events(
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
    """Public slice interface for reading Calendar events in a window."""
    return await get_events_in_window(
        session,
        discord_user_id,
        start=start,
        end=end,
        calendar_client=calendar_client,
        google_client=google_client,
        vault=vault,
        now=now,
    )
