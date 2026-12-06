import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import discord
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.google import GoogleOAuthClientProtocol
from app.core.logging import get_logger
from app.core.members import Member, get_or_create_member
from app.core.vault import TokenVault
from app.slices.account import api as account_api
from app.slices.reminders.models import ReminderSettings, SentReminder
from app.slices.tasks import api as tasks_api
from app.slices.today import api as today_api

logger = get_logger(__name__)
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class DMBlockedError(Exception):
    """Raised when Discord rejects a DM because the user blocked DMs."""


class InvalidReminderConfigError(Exception):
    """Raised when reminder settings input is invalid."""


class DMTransportProtocol(Protocol):
    """Interface for sending a Discord DM (real or fake)."""

    async def send_dm(self, discord_user_id: str, message: str) -> None: ...


class DiscordTokenDMTransport:
    """Sends Discord DMs from the worker process using the bot token."""

    def __init__(self, token: str) -> None:
        self._token = token

    async def send_dm(self, discord_user_id: str, message: str) -> None:
        if not self._token:
            raise RuntimeError("DISCORD_TOKEN is not configured")
        intents = discord.Intents.none()
        client = discord.Client(intents=intents)
        try:
            await client.login(self._token)
            user = await client.fetch_user(int(discord_user_id))
            await user.send(message)
        except discord.Forbidden as exc:
            raise DMBlockedError("User has DMs disabled") from exc
        finally:
            await client.close()


@dataclass(frozen=True)
class ReminderRunSummary:
    """Counts from one reminder check pass."""

    sent: int = 0
    blocked: int = 0
    skipped_quiet: int = 0
    skipped_duplicate: int = 0


async def cleanup_member_reminders(session: AsyncSession, member_id: int) -> None:
    """Erase reminder settings and sent logs when a member unlinks."""
    await session.execute(
        delete(SentReminder).where(SentReminder.member_id == member_id)
    )
    await session.execute(
        delete(ReminderSettings).where(ReminderSettings.member_id == member_id)
    )


def register_account_cleanup() -> None:
    """Register reminders cleanup hook with the account slice."""
    account_api.register_cleanup(cleanup_member_reminders)


def _parse_hhmm(value: str) -> time:
    match = _HHMM_RE.fullmatch(value.strip())
    if not match:
        raise InvalidReminderConfigError(
            f"Invalid time `{value}`. Use 24-hour `HH:MM` format (e.g. `08:30`)."
        )
    return time(int(match.group(1)), int(match.group(2)))


def parse_quiet_hours(value: str | None) -> tuple[str | None, str | None]:
    """Parse 'HH:MM-HH:MM' or 'off' into (quiet_start, quiet_end)."""
    if value is None:
        return None, None
    cleaned = value.strip().lower()
    if cleaned in {"off", "none", "clear"}:
        return None, None
    parts = [p.strip() for p in cleaned.split("-")]
    if len(parts) != 2:
        raise InvalidReminderConfigError(
            "Quiet hours must be `HH:MM-HH:MM` (e.g. `22:00-08:00`) or `off`."
        )
    _parse_hhmm(parts[0])
    _parse_hhmm(parts[1])
    return parts[0], parts[1]


def is_in_quiet_hours(
    local_time: time, quiet_start: str | None, quiet_end: str | None
) -> bool:
    """Return True if local_time falls inside [quiet_start, quiet_end)."""
    if not quiet_start or not quiet_end:
        return False
    start_t = _parse_hhmm(quiet_start)
    end_t = _parse_hhmm(quiet_end)
    if start_t == end_t:
        return False
    if start_t < end_t:
        return start_t <= local_time < end_t
    # Overnight window (e.g. 22:00-08:00)
    return local_time >= start_t or local_time < end_t


async def configure_reminders(
    session: AsyncSession,
    discord_user_id: str,
    discord_display_name: str,
    *,
    enabled: bool | None = None,
    lead_minutes: int | None = None,
    quiet_hours: str | None = None,
    digest_time: str | None = None,
) -> ReminderSettings:
    """Create or update reminder settings for a Discord member."""
    register_account_cleanup()
    member = await get_or_create_member(session, discord_user_id, discord_display_name)
    settings = await session.get(ReminderSettings, member.id)
    if settings is None:
        settings = ReminderSettings(member_id=member.id)
        session.add(settings)

    if enabled is not None:
        settings.enabled = enabled
    if lead_minutes is not None:
        if lead_minutes < 1 or lead_minutes > 180:
            raise InvalidReminderConfigError(
                "Lead time must be between 1 and 180 minutes."
            )
        settings.lead_minutes = lead_minutes
    if quiet_hours is not None:
        q_start, q_end = parse_quiet_hours(quiet_hours)
        settings.quiet_start = q_start
        settings.quiet_end = q_end
    if digest_time is not None:
        cleaned_digest = digest_time.strip().lower()
        if cleaned_digest in {"off", "none", "clear"}:
            settings.digest_enabled = False
            settings.digest_time = None
        else:
            _parse_hhmm(cleaned_digest)
            settings.digest_enabled = True
            settings.digest_time = cleaned_digest

    settings.updated_at = datetime.now(UTC)
    await session.commit()
    return settings


async def _already_recorded(
    session: AsyncSession, member_id: int, kind: str, target_key: str
) -> bool:
    stmt = select(SentReminder.id).where(
        SentReminder.member_id == member_id,
        SentReminder.kind == kind,
        SentReminder.target_key == target_key,
    )
    return (await session.scalar(stmt)) is not None


async def _record_sent_reminder(
    session: AsyncSession,
    *,
    member_id: int,
    kind: str,
    target_key: str,
    status: str,
    sent_at: datetime,
) -> bool:
    """Insert a SentReminder row idempotently; returns True if newly inserted."""
    values = {
        "member_id": member_id,
        "kind": kind,
        "target_key": target_key,
        "status": status,
        "sent_at": sent_at,
    }
    dialect = session.bind.dialect.name if session.bind is not None else ""
    if dialect == "postgresql":
        stmt = (
            pg_insert(SentReminder)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["member_id", "kind", "target_key"]
            )
        )
        result = await session.execute(stmt)
        await session.commit()
        return (result.rowcount or 0) > 0
    if dialect == "sqlite":
        stmt = (
            sqlite_insert(SentReminder)
            .values(**values)
            .on_conflict_do_nothing(
                index_elements=["member_id", "kind", "target_key"]
            )
        )
        result = await session.execute(stmt)
        await session.commit()
        return (result.rowcount or 0) > 0

    session.add(SentReminder(**values))
    await session.commit()
    return True


async def _deliver_once(
    session: AsyncSession,
    *,
    settings: ReminderSettings,
    discord_user_id: str,
    kind: str,
    target_key: str,
    message: str,
    dm_transport: DMTransportProtocol,
    now: datetime,
) -> str:
    if await _already_recorded(session, settings.member_id, kind, target_key):
        return "duplicate"

    try:
        await dm_transport.send_dm(discord_user_id, message)
        status = "sent"
    except DMBlockedError:
        status = "blocked"
        settings.dm_blocked = True
        settings.updated_at = now

    inserted = await _record_sent_reminder(
        session,
        member_id=settings.member_id,
        kind=kind,
        target_key=target_key,
        status=status,
        sent_at=now,
    )
    if not inserted:
        return "duplicate"
    return status


async def run_reminder_checks(
    session: AsyncSession,
    *,
    dm_transport: DMTransportProtocol,
    calendar_client: today_api.CalendarClientProtocol,
    tasks_client: tasks_api.TasksClientProtocol,
    google_client: GoogleOAuthClientProtocol,
    vault: TokenVault,
    now: datetime | None = None,
) -> ReminderRunSummary:
    """Check upcoming events and daily digests for all enabled members."""
    register_account_cleanup()
    ref_now = (now or datetime.now(UTC)).astimezone(UTC)

    stmt = (
        select(ReminderSettings, Member)
        .join(Member, Member.id == ReminderSettings.member_id)
        .where(ReminderSettings.enabled.is_(True))
    )
    rows = (await session.execute(stmt)).all()

    sent = 0
    blocked = 0
    skipped_quiet = 0
    skipped_duplicate = 0

    for settings, member in rows:
        tz = ZoneInfo(member.timezone)
        local_now = ref_now.astimezone(tz)
        if is_in_quiet_hours(
            local_now.time(), settings.quiet_start, settings.quiet_end
        ):
            skipped_quiet += 1
            continue

        # 1. Upcoming event reminders within lead_minutes
        window_end = ref_now + timedelta(minutes=settings.lead_minutes)
        try:
            events = await today_api.list_upcoming_events(
                session,
                member.discord_user_id,
                start=ref_now,
                end=window_end,
                calendar_client=calendar_client,
                google_client=google_client,
                vault=vault,
                now=ref_now,
            )
        except (
            account_api.NotLinkedError,
            account_api.BrokenConnectionError,
            account_api.MissingScopeError,
        ):
            events = []

        for ev in events:
            if ev.is_cancelled or ev.is_all_day or ev.start is None:
                continue
            if ev.start < ref_now or ev.start > window_end:
                continue
            target_key = f"{ev.id}:{ev.start.astimezone(UTC).isoformat()}"
            local_start = ev.start.astimezone(tz).strftime("%H:%M")
            outcome = await _deliver_once(
                session,
                settings=settings,
                discord_user_id=member.discord_user_id,
                kind="event",
                target_key=target_key,
                message=f"Reminder: **{ev.summary}** starts at {local_start} ({member.timezone}).",
                dm_transport=dm_transport,
                now=ref_now,
            )
            if outcome == "sent":
                sent += 1
            elif outcome == "blocked":
                blocked += 1
            else:
                skipped_duplicate += 1

        # 2. Optional daily digest
        if settings.digest_enabled and settings.digest_time:
            digest_t = _parse_hhmm(settings.digest_time)
            if local_now.time() >= digest_t:
                digest_key = f"digest:{local_now.date().isoformat()}"
                if await _already_recorded(
                    session, settings.member_id, "digest", digest_key
                ):
                    skipped_duplicate += 1
                else:
                    day_start = datetime.combine(
                        local_now.date(), time.min, tzinfo=tz
                    )
                    day_end = day_start + timedelta(days=1)
                    try:
                        day_events = await today_api.list_upcoming_events(
                            session,
                            member.discord_user_id,
                            start=day_start,
                            end=day_end,
                            calendar_client=calendar_client,
                            google_client=google_client,
                            vault=vault,
                            now=ref_now,
                        )
                    except (
                        account_api.NotLinkedError,
                        account_api.BrokenConnectionError,
                        account_api.MissingScopeError,
                    ):
                        day_events = []

                    try:
                        open_tasks = await tasks_api.list_open_tasks(
                            session,
                            member.discord_user_id,
                            tasks_client=tasks_client,
                            google_client=google_client,
                            vault=vault,
                            now=ref_now,
                        )
                    except (
                        account_api.NotLinkedError,
                        account_api.BrokenConnectionError,
                        account_api.MissingScopeError,
                    ):
                        open_tasks = []

                    active_events = [e for e in day_events if not e.is_cancelled]
                    digest_msg = (
                        f"**Daily Digest ({local_now.date().isoformat()})**\n"
                        f"- Events today: {len(active_events)}\n"
                        f"- Open tasks: {len(open_tasks)}"
                    )
                    outcome = await _deliver_once(
                        session,
                        settings=settings,
                        discord_user_id=member.discord_user_id,
                        kind="digest",
                        target_key=digest_key,
                        message=digest_msg,
                        dm_transport=dm_transport,
                        now=ref_now,
                    )
                    if outcome == "sent":
                        sent += 1
                    elif outcome == "blocked":
                        blocked += 1
                    else:
                        skipped_duplicate += 1

    return ReminderRunSummary(
        sent=sent,
        blocked=blocked,
        skipped_quiet=skipped_quiet,
        skipped_duplicate=skipped_duplicate,
    )
