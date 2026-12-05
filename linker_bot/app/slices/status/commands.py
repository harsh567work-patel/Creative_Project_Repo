import discord
from discord import app_commands

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.discord_ui import defer_private, send_private
from app.slices.status.service import get_status


async def handle_status_command(interaction: discord.Interaction) -> None:
    """Handle /status by checking database and worker health."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        status = await get_status(
            session, ttl_seconds=settings.worker_heartbeat_ttl_seconds
        )
    await send_private(interaction, status.format_message())


def register_commands(tree: app_commands.CommandTree) -> None:
    """Register status slice slash commands on the Discord command tree."""

    @tree.command(name="status", description="Check database and worker health.")
    async def status_command(interaction: discord.Interaction) -> None:
        await handle_status_command(interaction)
