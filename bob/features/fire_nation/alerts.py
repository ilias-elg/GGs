"""
DM alerts for raids and guarding in the home server.

- /raidalert: members with the RaidDm role get one DM; members with SpamRaidDm
  get a DM every 2 minutes until they press the button, for at most 30 minutes.
- A message in the Guarding channel DMs everyone with the GuardDm role.
Roles are matched by name (case and spaces ignored); the channel by name
containing "guarding", or by GUARDING_CHANNEL_ID.
"""

import asyncio
import logging
import re
import time

import discord

import config

logger = logging.getLogger("discord")

SPAM_INTERVAL_SECONDS = 120
SPAM_MAX_SECONDS = 30 * 60

RAID_ROLE = "raiddm"
SPAM_ROLE = "spamraiddm"
GUARD_ROLE = "guarddm"

# alert id -> user ids who pressed the button. Cleared when the spam run ends.
_acked: dict[int, set[int]] = {}
_active: asyncio.Task | None = None
_active_id = 0
_counter = 0


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


def members_with_role(guild: discord.Guild, role_name: str) -> list[discord.Member]:
    role = next((r for r in guild.roles if _norm(r.name) == role_name), None)
    return [m for m in role.members if not m.bot] if role else []


def is_guarding_channel(channel: discord.abc.GuildChannel) -> bool:
    if config.GUARDING_CHANNEL_ID:
        return channel.id == config.GUARDING_CHANNEL_ID
    return "guarding" in _norm(getattr(channel, "name", ""))


def raid_embed(guild: discord.Guild, by: str, note: str | None, repeat: bool) -> discord.Embed:
    embed = discord.Embed(
        title="🚨 RAID ALERT",
        description="**Join the raid now.**" + (f"\n> {note}" if note else ""),
        color=0xDC2626,
    )
    embed.add_field(name="Server", value=guild.name, inline=True)
    embed.add_field(name="Called by", value=by, inline=True)
    if repeat:
        embed.set_footer(text="Press the button to stop these reminders.")
    return embed


class AckView(discord.ui.View):
    def __init__(self, alert_id: int) -> None:
        super().__init__(timeout=None)
        self.add_item(AckButton(alert_id))


class AckButton(discord.ui.DynamicItem[discord.ui.Button], template=r"raidack:(?P<id>\d+)"):
    def __init__(self, alert_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="I'm on my way", emoji="✅", style=discord.ButtonStyle.success,
                              custom_id=f"raidack:{alert_id}")
        )
        self.alert_id = alert_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        _acked.setdefault(self.alert_id, set()).add(interaction.user.id)
        embed = discord.Embed(title="✅ Confirmed", description="Reminders stopped. See you in the raid.", color=0x16A34A)
        await interaction.response.edit_message(embed=embed, view=None)


async def _dm(member: discord.Member, **kwargs) -> bool:
    try:
        await member.send(**kwargs)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def _spam(alert_id: int, guild: discord.Guild, by: str, note: str | None, targets: list[discord.Member]) -> None:
    deadline = time.monotonic() + SPAM_MAX_SECONDS
    try:
        while True:
            pending = [m for m in targets if m.id not in _acked.get(alert_id, set())]
            if not pending or time.monotonic() >= deadline:
                return
            await asyncio.gather(*(
                _dm(m, embed=raid_embed(guild, by, note, repeat=True), view=AckView(alert_id)) for m in pending
            ))
            await asyncio.sleep(SPAM_INTERVAL_SECONDS)
    finally:
        _acked.pop(alert_id, None)


async def start_raid_alert(guild: discord.Guild, by: discord.abc.User, note: str | None) -> tuple[int, int, int]:
    """Sends the alert. Returns (single DMs sent, spam members, DMs that failed)."""
    global _active, _active_id, _counter
    if _active and not _active.done():  # a new alert replaces the previous spam run
        _active.cancel()
    _counter += 1
    alert_id = int(time.time()) * 100 + _counter % 100
    _active_id = alert_id

    spam = members_with_role(guild, SPAM_ROLE)
    spam_ids = {m.id for m in spam}
    single = [m for m in members_with_role(guild, RAID_ROLE) if m.id not in spam_ids]

    sent = await asyncio.gather(*(
        _dm(m, embed=raid_embed(guild, by.display_name, note, repeat=False)) for m in single
    ))
    if spam:
        _active = asyncio.create_task(_spam(alert_id, guild, by.display_name, note, spam))
    return sum(sent), len(spam), len(sent) - sum(sent)


async def guard_alert(message: discord.Message) -> int:
    members = [m for m in members_with_role(message.guild, GUARD_ROLE) if m.id != message.author.id]
    embed = discord.Embed(
        title="🛡️ GUARD CALL",
        description="**Come guard now.**\n" + (f"> {message.content[:300]}" if message.content else ""),
        color=0x2563EB,
        url=message.jump_url,
    )
    embed.add_field(name="Posted by", value=message.author.display_name, inline=True)
    embed.add_field(name="Channel", value=message.channel.mention, inline=True)
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Go to message", url=message.jump_url))
    results = await asyncio.gather(*(_dm(m, embed=embed, view=view) for m in members))
    return sum(results)


RAID_VOICE_LINE = "Raid alert. Raid alert. Everyone, join the raid now."


async def voice_announce(vm, guild: discord.Guild, caller: discord.abc.User) -> str:
    """
    Speaks the raid call in voice. Uses the channel Bob is already in, else the
    caller's voice channel, else RAID_ALERT_VOICE_CHANNEL_ID. Returns a short
    status for the caller, or "" when there was no channel to use.
    """
    channel = vm.current_channel(guild)
    if not channel:
        channel = getattr(getattr(caller, "voice", None), "channel", None)
    if not channel and config.RAID_ALERT_VOICE_CHANNEL_ID:
        channel = guild.get_channel(config.RAID_ALERT_VOICE_CHANNEL_ID)
    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)) or channel.guild.id != guild.id:
        return ""
    perms = channel.permissions_for(guild.me)
    if not (perms.view_channel and perms.connect and perms.speak):
        return f"🔇 Can't speak in **{channel.name}** (missing permissions)."
    joined = await vm.join(guild, channel)
    if "error" in joined:
        return f"🔇 Couldn't join **{channel.name}**: {joined['error']}"
    ok, reason = await vm.speak(guild, RAID_VOICE_LINE, cache=True, label="raid alert")
    if ok:
        ok, reason = await vm.speak(guild, RAID_VOICE_LINE, cache=True, label="raid alert")
    return f"🔊 Announced in **{channel.name}**." if ok else f"🔇 Couldn't speak: {reason}"
