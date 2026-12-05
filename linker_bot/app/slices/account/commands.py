import discord
from discord import app_commands

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.discord_ui import defer_private, send_private
from app.core.google import GoogleOAuthClient
from app.core.vault import get_vault
from app.slices.account.service import start_link, unlink


async def handle_link_command(interaction: discord.Interaction) -> None:
    """Handle /link by generating a single-use Google OAuth URL."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        auth_url = await start_link(
            session,
            str(interaction.user.id),
            interaction.user.display_name,
            google_client=GoogleOAuthClient(settings),
            ttl_seconds=settings.oauth_state_ttl_seconds,
        )
    await send_private(
        interaction,
        f"Click here to link your Google account (single-use, expires in "
        f"{settings.oauth_state_ttl_seconds // 60} minutes):\n{auth_url}",
    )


async def handle_unlink_command(interaction: discord.Interaction) -> None:
    """Handle /unlink by revoking access and erasing member data."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        removed = await unlink(
            session,
            str(interaction.user.id),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    if removed:
        await send_private(
            interaction, "Your Google account has been unlinked and all data erased."
        )
    else:
        await send_private(interaction, "No linked Google account was found.")


def register_commands(tree: app_commands.CommandTree) -> None:
    """Register account slice slash commands on the Discord command tree."""

    @tree.command(name="link", description="Link your Google account.")
    async def link_command(interaction: discord.Interaction) -> None:
        await handle_link_command(interaction)

    @tree.command(
        name="unlink", description="Unlink your Google account and erase your data."
    )
    async def unlink_command(interaction: discord.Interaction) -> None:
        await handle_unlink_command(interaction)
