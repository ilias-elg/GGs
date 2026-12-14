"""/raidalert and the Guarding channel listener."""

import logging

import discord
from discord import app_commands
from discord.ext import commands

import config

from .. import alerts
from ..ranks import rank_at_least
from .base import FireNationCog

logger = logging.getLogger("discord")


class AlertCommands(FireNationCog):
    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(alerts.AckButton)

    @app_commands.command(name="raidalert", description="DM everyone with the RaidDm and SpamRaidDm roles. HR and above.")
    @app_commands.describe(note="Optional short detail, e.g. the target or where to join")
    @app_commands.guild_only()
    async def raidalert(self, interaction: discord.Interaction, note: app_commands.Range[str, 1, 200] | None = None) -> None:
        if not rank_at_least(interaction.user, "hr"):
            await interaction.response.send_message("HR and above can call a raid alert.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        sent, spam, failed = await alerts.start_raid_alert(interaction.guild, interaction.user, note)
        text = f"🚨 Alert sent. **{sent}** DM'd once, **{spam}** on repeat (every 2 min, up to 30 min)."
        if failed:
            text += f" {failed} had DMs closed."
        try:
            voice = await alerts.voice_announce(self.voice_manager, interaction.guild, interaction.user)
        except Exception as e:
            logger.warning(f"Raid voice announcement failed: {e}", exc_info=True)
            voice = "🔇 Voice announcement failed."
        if voice:
            text += f"\n{voice}"
        await interaction.edit_original_response(content=text)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or message.guild.id != config.MERIT_HOME_GUILD_ID:
            return
        if not alerts.is_guarding_channel(message.channel):
            return
        try:
            count = await alerts.guard_alert(message)
            logger.info(f"Guard call DM'd to {count} member(s)")
        except Exception as e:
            logger.error(f"Guard call failed: {e}", exc_info=True)
