import discord
from discord import app_commands

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.discord_ui import defer_private, send_private
from app.core.google import GoogleOAuthClient
from app.core.vault import get_vault
from app.slices.today.service import (
    GoogleCalendarClient,
    InvalidTimezoneError,
    get_today_schedule,
    set_timezone,
)


async def handle_timezone_command(
    interaction: discord.Interaction, timezone: str
) -> None:
    """Handle /timezone by validating and saving the member's IANA timezone."""
    await defer_private(interaction)
    factory = get_session_factory()
    try:
        async with factory() as session:
            saved = await set_timezone(
                session,
                str(interaction.user.id),
                interaction.user.display_name,
                timezone,
            )
    except InvalidTimezoneError as exc:
        await send_private(interaction, str(exc))
        return

    await send_private(interaction, f"Timezone updated to `{saved}`.")


async def handle_today_command(interaction: discord.Interaction) -> None:
    """Handle /today by showing today's Calendar events privately."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        schedule = await get_today_schedule(
            session,
            str(interaction.user.id),
            interaction.user.display_name,
            calendar_client=GoogleCalendarClient(),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    await send_private(interaction, schedule.format_message())


def register_commands(tree: app_commands.CommandTree) -> None:
    """Register today slice slash commands on the Discord command tree."""

    @tree.command(
        name="timezone",
        description="Set your IANA timezone (e.g. Asia/Kolkata, America/New_York).",
    )
    @app_commands.describe(timezone="IANA timezone name")
    async def timezone_command(
        interaction: discord.Interaction, timezone: str
    ) -> None:
        await handle_timezone_command(interaction, timezone)

    @tree.command(name="today", description="Show today's Google Calendar events.")
    async def today_command(interaction: discord.Interaction) -> None:
        await handle_today_command(interaction)
