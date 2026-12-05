from typing import Any


async def defer_private(interaction: Any) -> None:
    """Acknowledge a Discord interaction within 3 seconds as an ephemeral reply."""
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)


async def send_private(
    interaction: Any, content: str, *, embed: Any = None
) -> None:
    """Send an ephemeral response or followup so personal replies stay private."""
    kwargs: dict[str, Any] = {"ephemeral": True}
    if embed is not None:
        kwargs["embed"] = embed

    if interaction.response.is_done():
        await interaction.followup.send(content, **kwargs)
    else:
        await interaction.response.send_message(content, **kwargs)
