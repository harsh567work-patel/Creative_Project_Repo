import discord
from discord import app_commands

from app.core.config import get_settings
from app.core.db import get_session_factory
from app.core.discord_ui import defer_private, send_private
from app.core.google import GoogleOAuthClient
from app.core.vault import get_vault
from app.slices.tasks.service import (
    GoogleTasksClient,
    add_task,
    complete_task,
    get_tasks_view,
)


async def handle_tasks_command(interaction: discord.Interaction) -> None:
    """Handle /tasks by listing open Google Tasks privately."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        result = await get_tasks_view(
            session,
            str(interaction.user.id),
            interaction.user.display_name,
            tasks_client=GoogleTasksClient(),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    await send_private(interaction, result.format_message())


async def handle_addtask_command(
    interaction: discord.Interaction, title: str, due: str | None = None
) -> None:
    """Handle /addtask with strict date-only due validation."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        result = await add_task(
            session,
            str(interaction.user.id),
            interaction.user.display_name,
            title,
            due,
            tasks_client=GoogleTasksClient(),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    await send_private(interaction, result.format_message())


async def handle_done_command(
    interaction: discord.Interaction, task_id: str
) -> None:
    """Handle /done by marking a Google Task completed."""
    await defer_private(interaction)
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        result = await complete_task(
            session,
            str(interaction.user.id),
            interaction.user.display_name,
            task_id,
            tasks_client=GoogleTasksClient(),
            google_client=GoogleOAuthClient(settings),
            vault=get_vault(),
        )
    await send_private(interaction, result.format_message())


def register_commands(tree: app_commands.CommandTree) -> None:
    """Register tasks slice slash commands on the Discord command tree."""

    @tree.command(name="tasks", description="List your open Google Tasks.")
    async def tasks_command(interaction: discord.Interaction) -> None:
        await handle_tasks_command(interaction)

    @tree.command(name="addtask", description="Add a Google Task (date-only due).")
    @app_commands.describe(
        title="Task title",
        due="Optional due date in YYYY-MM-DD format (no time)",
    )
    async def addtask_command(
        interaction: discord.Interaction, title: str, due: str | None = None
    ) -> None:
        await handle_addtask_command(interaction, title, due)

    @tree.command(name="done", description="Mark a Google Task as completed.")
    @app_commands.describe(task_id="Task ID shown in /tasks")
    async def done_command(interaction: discord.Interaction, task_id: str) -> None:
        await handle_done_command(interaction, task_id)
