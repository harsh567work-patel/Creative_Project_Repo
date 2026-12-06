from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.google import GoogleOAuthClient
from app.core.logging import get_logger
from app.core.queue import queue_app
from app.core.vault import get_vault
from app.slices.reminders.service import (
    DiscordTokenDMTransport,
    register_account_cleanup,
    run_reminder_checks,
)
from app.slices.tasks.api import GoogleTasksClient
from app.slices.today.api import GoogleCalendarClient

logger = get_logger(__name__)
register_account_cleanup()


@queue_app.periodic(cron="0 * * * * *")
@queue_app.task(name="reminders.check_reminders")
async def check_reminders_job(timestamp: int) -> None:
    """Periodic Procrastinate job checking upcoming reminders and daily digests."""
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        summary = await run_reminder_checks(
            session,
            dm_transport=DiscordTokenDMTransport(settings.discord_token),
            calendar_client=GoogleCalendarClient(),
            tasks_client=GoogleTasksClient(),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    logger.debug(
        "Reminder check tick %s: sent=%s blocked=%s quiet=%s dup=%s",
        timestamp,
        summary.sent,
        summary.blocked,
        summary.skipped_quiet,
        summary.skipped_duplicate,
    )
