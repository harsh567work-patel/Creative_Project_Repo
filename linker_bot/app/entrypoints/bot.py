import discord
from discord import app_commands

from app.core.config import get_settings
from app.core.logging import configure_logging, get_logger
from app.slices.account.commands import register_commands as register_account_commands
from app.slices.reminders.commands import (
    register_commands as register_reminders_commands,
)
from app.slices.status.commands import register_commands as register_status_commands
from app.slices.tasks.commands import register_commands as register_tasks_commands
from app.slices.today.commands import register_commands as register_today_commands

logger = get_logger(__name__)


class LinkerBot(discord.Client):
    """Discord bot client hosting slash commands across vertical slices."""

    def __init__(self, *, guild_id: int | None = None) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self._guild_id = guild_id

    async def setup_hook(self) -> None:
        register_status_commands(self.tree)
        register_account_commands(self.tree)
        register_today_commands(self.tree)
        register_tasks_commands(self.tree)
        register_reminders_commands(self.tree)

        if self._guild_id is not None:
            guild = discord.Object(id=self._guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info("Synced slash commands to guild %s", self._guild_id)
        else:
            await self.tree.sync()
            logger.info("Synced global slash commands")


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.discord_token:
        raise RuntimeError("DISCORD_TOKEN must be set before starting the bot")

    bot = LinkerBot(guild_id=settings.discord_guild_id)
    bot.run(settings.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
