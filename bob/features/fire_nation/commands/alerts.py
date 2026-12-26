"""/raidalert and the Guarding channel listener."""

import logging

import discord
from discord import app_commands
from discord.ext import commands

import config

from .. import alerts
from bob.owner_alerts import report_error
from ..ranks import has_access, rank_at_least
from .base import FireNationCog

logger = logging.getLogger("discord")


class AlertCommands(FireNationCog):
    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(alerts.AckButton, alerts.NoButton)

    @app_commands.command(name="raidalert", description="DM everyone with the RaidDm and SpamRaidDm roles. HR and above.")
    @app_commands.describe(
        mode="Are we getting raided, or are we raiding?",
        ps_code="Private server code (optional). It becomes a join button in the DM.",
        note="Optional short detail, e.g. the target or where to join",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="Getting raided", value="raided"),
        app_commands.Choice(name="Raiding", value="raiding"),
    ])
    @app_commands.guild_only()
    async def raidalert(
        self,
        interaction: discord.Interaction,
        mode: app_commands.Choice[str],
        ps_code: app_commands.Range[str, 1, 300] | None = None,
        note: app_commands.Range[str, 1, 200] | None = None,
    ) -> None:
        if not rank_at_least(interaction.user, "hr"):
            await interaction.response.send_message("HR and above can call a raid alert.", ephemeral=True)
            return
        code = alerts.parse_ps_code(ps_code) if ps_code else None
        if ps_code and not code:
            await interaction.response.send_message("That doesn't look like a private server code.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        sent, spam, failed = await alerts.start_raid_alert(
            interaction.guild, interaction.user, note, mode=mode.value, code=code
        )
        text = f"🚨 Alert sent. **{sent}** DM'd once, **{spam}** on repeat (every 2 min, up to 30 min)."
        if failed:
            text += f" {failed} had DMs closed."
        if code:
            text += f"\n🎮 Join link: {alerts.ps_link(code)}"
        if mode.value == "raided":
            alerts.schedule_voice_call(self.bot, self.voice_manager)
            text += "\n🔊 Voice call in [TSB] Fire and the raid VC in 7 minutes."
        await interaction.edit_original_response(content=text)

    @app_commands.command(name="pslink", description="Turn a private server code into a clickable join link.")
    @app_commands.describe(code="The private server code, e.g. ZWXR_9053")
    async def pslink(self, interaction: discord.Interaction, code: app_commands.Range[str, 1, 300]) -> None:
        if not has_access(interaction.user):
            await interaction.response.send_message("Only people with bot access can use this.", ephemeral=True)
            return
        parsed = alerts.parse_ps_code(code)
        if not parsed:
            await interaction.response.send_message("That doesn't look like a private server code.", ephemeral=True)
            return
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Join private server", emoji="🎮", url=alerts.ps_link(parsed)))
        await interaction.response.send_message(f"🎮 Private server: {alerts.ps_link(parsed)}", view=view)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or message.guild.id != config.MERIT_HOME_GUILD_ID:
            return
        if not alerts.is_guarding_channel(message.channel):
            return
        try:
            sent, tried = await alerts.guard_alert(message)
            code = alerts.parse_ps_code(message.content)
            logger.info(
                f"Guard call from {message.author} ({'code ' + code if code else 'no code'}): DM'd {sent} of {tried} member(s)"
            )
            if tried == 0 or (code and sent == 0):
                # Nobody got it. Tell the Owner why instead of failing silently.
                reason = "no member has the GuardDm role" if tried == 0 else f"all {tried} DMs failed (closed DMs or blocked?)"
                await report_error(self.bot, RuntimeError(reason), what="sending the guard call", message=message)
        except Exception as e:
            logger.error(f"Guard call failed: {e}", exc_info=True)
