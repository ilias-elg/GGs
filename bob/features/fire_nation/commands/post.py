"""/post: the bot sends a formatted announcement into any channel he can see."""

import logging

import discord
from discord import app_commands

from ..ranks import can_manage
from .base import FireNationCog

logger = logging.getLogger("discord")

LIMIT = 2000


def split_message(text: str, limit: int = LIMIT) -> list[str]:
    """
    Cuts text into Discord-sized messages at line breaks. A code block that
    straddles a cut is closed at the end of one message and reopened in the next.
    """
    chunks: list[str] = []
    current = ""
    fence: str | None = None  # the opening ``` line while inside a code block

    def flush() -> None:
        nonlocal current
        if current.strip():
            chunks.append(current.rstrip("\n") + ("\n```" if fence else ""))
        current = fence + "\n" if fence else ""

    for line in text.split("\n"):
        while len(line) > limit - 8:  # a single line too long: hard cut
            room = limit - 8 - len(current)
            if room <= 0:
                flush()
                continue
            current += line[:room]
            line = line[room:]
            flush()
        if len(current) + len(line) + 1 > limit - 8:
            flush()
        current += line + "\n"
        if line.strip().startswith("```"):
            fence = None if fence else line.strip()
    if current.strip() and current.strip() != (fence or ""):
        chunks.append(current.rstrip("\n"))
    return chunks


class PostModal(discord.ui.Modal, title="Post a message"):
    body = discord.ui.TextInput(
        label="Message (Discord markdown works)",
        style=discord.TextStyle.paragraph,
        placeholder="# Title\n**bold**, __underline__, `code`, ```blocks```, - bullets, emojis",
        max_length=4000,
    )

    def __init__(self, cog: "PostCommands", channel: discord.abc.Messageable) -> None:
        super().__init__()
        self.cog = cog
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        parts = split_message(str(self.body))
        first = None
        try:
            for part in parts:
                sent = await self.channel.send(
                    part, allowed_mentions=discord.AllowedMentions(everyone=False, users=True, roles=True)
                )
                first = first or sent
        except discord.Forbidden:
            await interaction.followup.send("I'm not allowed to post in that channel.", ephemeral=True)
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"Discord refused it: {e.text or e}", ephemeral=True)
            return
        logger.info(f"/post by {interaction.user} ({interaction.user.id}) into {self.channel} ({len(parts)} message(s))")
        link = f" {first.jump_url}" if first else ""
        await interaction.followup.send(f"Posted in {len(parts)} message(s).{link}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await self.cog.cog_app_command_error(interaction, app_commands.CommandInvokeError(interaction.command, error))


class PostCommands(FireNationCog):
    @app_commands.command(
        name="post",
        description="Make the bot post a formatted message in a channel. Owner and Fire Lord only.",
    )
    @app_commands.describe(
        channel="A channel in this server.",
        channel_id="For another server: the channel's ID (right-click it with Developer Mode on). Overrides channel.",
    )
    async def post(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | discord.Thread | None = None,
        channel_id: str | None = None,
    ) -> None:
        if not can_manage(interaction.user):
            await interaction.response.send_message("Only the Owner and the Fire Lord can make me post.", ephemeral=True)
            return
        target: discord.abc.Messageable | None = channel
        if channel_id:
            try:
                cid = int(channel_id.strip())
            except ValueError:
                await interaction.response.send_message("That channel ID isn't a number.", ephemeral=True)
                return
            target = self.bot.get_channel(cid)
            if target is None:
                try:
                    target = await self.bot.fetch_channel(cid)
                except discord.HTTPException:
                    target = None
            if not isinstance(target, discord.abc.Messageable):
                await interaction.response.send_message("I can't see a channel with that ID. Am I in that server?", ephemeral=True)
                return
        if target is None:
            target = interaction.channel
        if target is None:
            await interaction.response.send_message("Pick a channel.", ephemeral=True)
            return
        await interaction.response.send_modal(PostModal(self, target))
