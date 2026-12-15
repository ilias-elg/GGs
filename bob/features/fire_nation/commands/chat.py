"""/chat: turns his conversation on or off."""

import logging

import discord
from discord import app_commands

from .. import chat_switch
from ..ranks import can_manage
from .base import FireNationCog

logger = logging.getLogger("discord")


class ChatCommands(FireNationCog):
    @app_commands.command(name="chat", description="Turn the bot's conversation on or off. Owner and Fire Lord only.")
    @app_commands.describe(state="on: he talks again. off: he stops answering chat. status: show the current setting.")
    @app_commands.choices(state=[
        app_commands.Choice(name="on", value="on"),
        app_commands.Choice(name="off", value="off"),
        app_commands.Choice(name="status", value="status"),
    ])
    async def chat(self, interaction: discord.Interaction, state: app_commands.Choice[str]) -> None:
        if not can_manage(interaction.user):
            await interaction.response.send_message("Only the Owner and the Fire Lord can switch his conversation.", ephemeral=True)
            return
        if state.value == "status":
            now = "on" if chat_switch.is_enabled() else "off"
            await interaction.response.send_message(f"His conversation is **{now}**.", ephemeral=True)
            return
        turn_on = state.value == "on"
        chat_switch.set_enabled(turn_on)
        if not turn_on:
            from bob.app import get_manager
            from bob.conversation import memory as mem

            manager = get_manager()
            for channel_id in list(manager._replies):
                mem.end_conversation(channel_id)
                manager.stand_down(channel_id)
            # Cut off anything he is saying out loud right now, too.
            for guild in self.bot.guilds:
                if guild.voice_client and guild.voice_client.is_playing():
                    guild.voice_client.stop()
        logger.info(f"Conversation switched {state.value} by {interaction.user} ({interaction.user.id})")
        await interaction.response.send_message(
            "Conversation is back **on**. He answers chat again." if turn_on
            else "Conversation is **off**. He won't answer chat (or hecklers) until you run `/chat on`. "
                 "Anything he was saying or typing was cut off. Slash commands, alerts and the automatic voice calls still work.",
            ephemeral=True,
        )
