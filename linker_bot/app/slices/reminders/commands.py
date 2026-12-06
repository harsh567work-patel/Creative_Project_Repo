import discord
from discord import app_commands

from app.core.db import get_session_factory
from app.core.discord_ui import defer_private, send_private
from app.slices.reminders.service import (
    InvalidReminderConfigError,
    configure_reminders,
)


async def handle_reminders_command(
    interaction: discord.Interaction,
    *,
    enabled: bool | None = None,
    lead_minutes: int | None = None,
    quiet_hours: str | None = None,
    digest_time: str | None = None,
) -> None:
    """Handle /reminders by updating and displaying reminder settings privately."""
    await defer_private(interaction)
    factory = get_session_factory()
    try:
        async with factory() as session:
            settings = await configure_reminders(
                session,
                str(interaction.user.id),
                interaction.user.display_name,
                enabled=enabled,
                lead_minutes=lead_minutes,
                quiet_hours=quiet_hours,
                digest_time=digest_time,
            )
    except InvalidReminderConfigError as exc:
        await send_private(interaction, str(exc))
        return

    quiet_str = (
        f"{settings.quiet_start}-{settings.quiet_end}"
        if settings.quiet_start and settings.quiet_end
        else "off"
    )
    digest_str = (
        settings.digest_time
        if settings.digest_enabled and settings.digest_time
        else "off"
    )
    status_str = "enabled" if settings.enabled else "disabled"
    dm_note = (
        "\n- Note: DMs were blocked on an earlier attempt; enable server DMs to receive reminders."
        if settings.dm_blocked
        else ""
    )
    await send_private(
        interaction,
        f"**Reminder Settings ({status_str})**\n"
        f"- Lead time: {settings.lead_minutes} minutes\n"
        f"- Quiet hours: `{quiet_str}`\n"
        f"- Daily digest: `{digest_str}`{dm_note}",
    )


def register_commands(tree: app_commands.CommandTree) -> None:
    """Register reminders slice slash commands on the Discord command tree."""

    @tree.command(
        name="reminders",
        description="Configure event reminders, quiet hours, and daily digest.",
    )
    @app_commands.describe(
        enabled="Turn reminders on or off",
        lead_minutes="Minutes before an event to remind (1-180)",
        quiet_hours="Quiet window HH:MM-HH:MM (e.g. 22:00-08:00) or 'off'",
        digest_time="Daily digest time HH:MM (e.g. 08:30) or 'off'",
    )
    async def reminders_command(
        interaction: discord.Interaction,
        enabled: bool | None = None,
        lead_minutes: int | None = None,
        quiet_hours: str | None = None,
        digest_time: str | None = None,
    ) -> None:
        await handle_reminders_command(
            interaction,
            enabled=enabled,
            lead_minutes=lead_minutes,
            quiet_hours=quiet_hours,
            digest_time=digest_time,
        )
