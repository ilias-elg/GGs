"""
DM alerts for raids and guarding in the home server.

- /raidalert: members with the RaidDm role get one DM; members with SpamRaidDm
  get a DM every 2 minutes until they press the button, for at most 30 minutes.
- A message in the Guarding channel DMs everyone with the GuardDm role.
- A private server code posted in the Guarding channel (or given to /raidalert or
  /pslink) becomes a clickable Roblox join link.
Roles are matched by name (case and spaces ignored); the channel by name
containing "guarding", or by GUARDING_CHANNEL_ID.
"""

import asyncio
import logging
import re
import time
from urllib.parse import quote

import discord

import config

logger = logging.getLogger("discord")

SPAM_INTERVAL_SECONDS = 120
SPAM_MAX_SECONDS = 30 * 60

RAID_ROLE = "raiddm"
SPAM_ROLE = "spamraiddm"
GUARD_ROLE = "guarddm"

ROBLOX_PLACE_ID = 79669834155516
RAID_CHANNEL_URL = "https://discord.com/channels/1528551123240095854/1554196255876452392"
DEPLOYMENT_CHANNEL_ID = 1554196255876452392
HR_CHANNEL_ID = 1528555314998149231
HR_CHANNEL_NAMES = ("high-rank", "highrank")

_CODE_RE = re.compile(r"^[A-Za-z0-9_\-]{3,64}$")
_LINK_CODE_RE = re.compile(r"(?:launchData|privateServerLinkCode)=([A-Za-z0-9_\-]+)")


def parse_ps_code(text: str | None) -> str | None:
    """A private server code from `text`: either a bare code or a Roblox link that carries one."""
    if not text:
        return None
    text = text.strip().strip("`<>")
    m = _LINK_CODE_RE.search(text)
    if m:
        return m.group(1)
    return text if _CODE_RE.match(text) and any(c.isdigit() for c in text) else None


def ps_link(code: str) -> str:
    return f"https://www.roblox.com/games/start?placeId={ROBLOX_PLACE_ID}&launchData={quote(code, safe='')}"


def _link_view(code: str | None, channel_url: str | None = None, channel_label: str = "Go to raid channel") -> discord.ui.View | None:
    items = []
    if code:
        items.append(discord.ui.Button(label="Join private server", emoji="🎮", url=ps_link(code)))
    if channel_url:
        items.append(discord.ui.Button(label=channel_label, url=channel_url))
    if not items:
        return None
    view = discord.ui.View()
    for item in items:
        view.add_item(item)
    return view


class _Alert:
    """Who got an alert and how they answered. Kept in memory only."""

    def __init__(self, guild_id: int, mode: str, code: str | None, targets: list[discord.Member]) -> None:
        self.guild_id = guild_id
        self.mode = mode
        self.code = code
        self.names = {m.id: m.display_name for m in targets}
        self.answers: dict[int, bool] = {}  # user id -> coming?

    def summary(self) -> str:
        coming = [self.names.get(u, str(u)) for u, ok in self.answers.items() if ok]
        no = [self.names.get(u, str(u)) for u, ok in self.answers.items() if not ok]
        waiting = [n for u, n in self.names.items() if u not in self.answers]
        fmt = lambda xs: ", ".join(xs) if xs else "nobody"  # noqa: E731
        return (
            f"✅ Coming ({len(coming)}): {fmt(coming)}\n"
            f"❌ Can't come ({len(no)}): {fmt(no)}\n"
            f"⏳ No answer yet ({len(waiting)}): {fmt(waiting)}"
        )


# alert id -> state. Only the newest few are kept.
_alerts: dict[int, _Alert] = {}
_acked: dict[int, set[int]] = {}
_active: asyncio.Task | None = None
_active_id = 0
_counter = 0


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", name).lower()


def members_with_role(guild: discord.Guild, role_name: str) -> list[discord.Member]:
    # "SpamRaidDm" and "SpamRaidDms" both count; so do several roles with that name.
    roles = [r for r in guild.roles if _norm(r.name) in (role_name, role_name + "s")]
    found = {m.id: m for r in roles for m in r.members if not m.bot}
    return list(found.values())


def is_guarding_channel(channel: discord.abc.GuildChannel) -> bool:
    if config.GUARDING_CHANNEL_ID:
        return channel.id == config.GUARDING_CHANNEL_ID
    return "guarding" in _norm(getattr(channel, "name", ""))


def raid_embed(guild: discord.Guild, by: str, note: str | None, repeat: bool, mode: str = "raided") -> discord.Embed:
    if mode == "raiding":
        embed = discord.Embed(
            title="⚔️ FIRE NATION IS RAIDING SOON",
            description="**We are raiding in a bit. Get ready and head to the raid channel.**" + (f"\n> {note}" if note else ""),
            color=0xEA580C,
        )
    else:
        embed = discord.Embed(
            title="🚨 RAID ALERT",
            description="**We are being raided. Join now.**" + (f"\n> {note}" if note else ""),
            color=0xDC2626,
        )
    embed.add_field(name="Server", value=guild.name, inline=True)
    embed.add_field(name="Called by", value=by, inline=True)
    if repeat:
        embed.set_footer(text="Press a button to stop these reminders.")
    return embed


class AckView(discord.ui.View):
    def __init__(self, alert_id: int, code: str | None = None, channel_url: str | None = None) -> None:
        super().__init__(timeout=None)
        self.add_item(AckButton(alert_id))
        self.add_item(NoButton(alert_id))
        if code:
            self.add_item(discord.ui.Button(label="Join private server", emoji="🎮", url=ps_link(code)))
        if channel_url:
            self.add_item(discord.ui.Button(label="Go to raid channel", url=channel_url))


def _find_hr_channel(bot: discord.Client, guild_id: int) -> discord.TextChannel | None:
    guild = bot.get_guild(guild_id)
    if not guild:
        return None
    return guild.get_channel(HR_CHANNEL_ID) or next(
        (c for c in guild.text_channels if any(n in _norm(c.name) for n in HR_CHANNEL_NAMES)), None
    )


async def _answer(interaction: discord.Interaction, alert_id: int, coming: bool) -> None:
    _acked.setdefault(alert_id, set()).add(interaction.user.id)
    state = _alerts.get(alert_id)
    if state:
        state.answers[interaction.user.id] = coming
        state.names.setdefault(interaction.user.id, interaction.user.display_name)
    headline = "✅ On your way" if coming else "❌ Can't come"
    embed = discord.Embed(
        title=headline,
        description=("Reminders stopped. See you in the raid." if coming else "Noted. Reminders stopped."),
        color=0x16A34A if coming else 0x6B7280,
    )
    if state:
        embed.add_field(name="Right now", value=state.summary(), inline=False)
    view = _link_view(state.code if state and coming else None)
    await interaction.response.edit_message(embed=embed, view=view)
    guild_id = state.guild_id if state else config.MERIT_HOME_GUILD_ID
    channel = _find_hr_channel(interaction.client, guild_id)
    if channel:
        verb = "is **coming** to the raid" if coming else "**can't come** to the raid"
        text = f"{'✅' if coming else '❌'} **{interaction.user.display_name}** {verb}."
        if state:
            text += "\n" + state.summary()
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            logger.warning(f"Couldn't post raid answer in HR chat: {e}")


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
        await _answer(interaction, self.alert_id, True)


class NoButton(discord.ui.DynamicItem[discord.ui.Button], template=r"raidno:(?P<id>\d+)"):
    def __init__(self, alert_id: int) -> None:
        super().__init__(
            discord.ui.Button(label="Can't come", emoji="❌", style=discord.ButtonStyle.danger,
                              custom_id=f"raidno:{alert_id}")
        )
        self.alert_id = alert_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match):
        return cls(int(match["id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _answer(interaction, self.alert_id, False)


_dm_slots = asyncio.Semaphore(10)  # at most 10 DMs in flight, so a big alert doesn't hammer Discord


async def _dm(member: discord.Member, **kwargs) -> bool:
    async with _dm_slots:
        try:
            await member.send(**kwargs)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False


async def _spam(alert_id: int, guild: discord.Guild, by: str, note: str | None, targets: list[discord.Member],
                mode: str, code: str | None) -> None:
    deadline = time.monotonic() + SPAM_MAX_SECONDS
    channel_url = RAID_CHANNEL_URL if mode == "raiding" else None
    try:
        while True:
            pending = [m for m in targets if m.id not in _acked.get(alert_id, set())]
            if not pending or time.monotonic() >= deadline:
                return
            await asyncio.gather(*(
                _dm(m, embed=raid_embed(guild, by, note, repeat=True, mode=mode),
                    view=AckView(alert_id, code, channel_url)) for m in pending
            ))
            await asyncio.sleep(SPAM_INTERVAL_SECONDS)
    finally:
        _acked.pop(alert_id, None)


async def post_deployment_link(guild: discord.Guild, code: str) -> bool:
    """Posts just the join link in the deployment channel. False when there is no such channel or the post failed."""
    channel = guild.get_channel(DEPLOYMENT_CHANNEL_ID) or next(
        (c for c in guild.text_channels if "deploy" in _norm(c.name)), None
    )
    if not channel:
        logger.warning("Raid alert: no deployment channel found to post the join link in")
        return False
    try:
        await channel.send(ps_link(code))
        return True
    except discord.HTTPException as e:
        logger.warning(f"Raid alert: couldn't post the join link in {channel.name}: {e}")
        return False


async def start_raid_alert(guild: discord.Guild, by: discord.abc.User, note: str | None,
                           mode: str = "raided", code: str | None = None) -> tuple[int, int, int]:
    """Sends the alert. mode is "raided" (we are being raided) or "raiding" (we are about to raid).
    Returns (single DMs sent, spam members, DMs that failed)."""
    global _active, _active_id, _counter
    if _active and not _active.done():  # a new alert replaces the previous spam run
        _active.cancel()
    _counter += 1
    alert_id = int(time.time()) * 100 + _counter % 100
    _active_id = alert_id

    spam = members_with_role(guild, SPAM_ROLE)
    spam_ids = {m.id for m in spam}
    single = [m for m in members_with_role(guild, RAID_ROLE) if m.id not in spam_ids]

    _alerts[alert_id] = _Alert(guild.id, mode, code, spam)
    while len(_alerts) > 5:
        _alerts.pop(next(iter(_alerts)))

    # The deployment post goes out at the same moment as the DMs, not before them.
    if code and mode == "raided":
        asyncio.create_task(post_deployment_link(guild, code))

    channel_url = RAID_CHANNEL_URL if mode == "raiding" else None
    sent = await asyncio.gather(*(
        _dm(m, embed=raid_embed(guild, by.display_name, note, repeat=False, mode=mode),
            **({"view": v} if (v := _link_view(code, channel_url)) else {})) for m in single
    ))
    if spam:
        _active = asyncio.create_task(_spam(alert_id, guild, by.display_name, note, spam, mode, code))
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
    code = parse_ps_code(message.content)
    if code:
        embed.description = "**Come guard now. Tap the button to join the private server.**"
    view = discord.ui.View()
    if code:
        view.add_item(discord.ui.Button(label="Join private server", emoji="🎮", url=ps_link(code)))
    view.add_item(discord.ui.Button(label="Go to message", url=message.jump_url))
    results = await asyncio.gather(*(_dm(m, embed=embed, view=view) for m in members))
    return sum(results)


VOICE_DELAY_SECONDS = 7 * 60
VOICE_LINE = "FIRE IS GETTING RAIDED!!!! JOIN THE SERVER AND DEFEND YOU PUNKS!"
VOICE_DELIVERY = (
    "Speak as a man with a low, powerful voice. Deliver this line in a furious, booming, shouted voice, like a "
    "commander screaming a call to arms: explosive on the first sentence, then snarling and contemptuous on "
    "'you punks'. Loud, angry and urgent from start to finish. Read this line:"
)
# (server name, voice channel name), in the order they are announced in.
VOICE_TARGETS = (("[tsb] fire", "general"), (None, "raid"))  # None = the home server

_voice_task: asyncio.Task | None = None


def _find_voice_channel(bot, server: str | None, channel: str):
    guild = bot.get_guild(config.MERIT_HOME_GUILD_ID) if server is None else next(
        (g for g in bot.guilds if _norm(g.name) == _norm(server)), None
    )
    if not guild:
        return None
    channels = guild.voice_channels + guild.stage_channels
    plain = lambda c: re.sub(r"[^a-z0-9]", "", c.name.lower())  # noqa: E731 - drops emoji and separators
    return next((c for c in channels if plain(c) == channel), None) or next(
        (c for c in channels if channel in plain(c)), None
    )


async def _announce_in(vm, channel) -> str:
    guild = channel.guild
    perms = channel.permissions_for(guild.me)
    if not (perms.view_channel and perms.connect and perms.speak):
        return f"missing permissions in {guild.name} / {channel.name}"
    joined = await vm.join(guild, channel)
    if "error" in joined:
        return f"couldn't join {guild.name} / {channel.name}: {joined['error']}"
    ok, reason = await vm.speak(guild, VOICE_LINE, cache=True, label="raid alert", delivery=VOICE_DELIVERY)
    return "" if ok else f"couldn't speak in {guild.name} / {channel.name}: {reason}"


async def _voice_run(bot, vm) -> None:
    await asyncio.sleep(VOICE_DELAY_SECONDS)
    for server, name in VOICE_TARGETS:
        channel = _find_voice_channel(bot, server, name)
        if not channel:
            logger.warning(f"Raid voice call: no '{name}' voice channel found in {server or 'the home server'}")
            continue
        try:
            problem = await _announce_in(vm, channel)
        except Exception as e:
            problem = str(e)
        if problem:
            logger.warning(f"Raid voice call: {problem}")


def schedule_voice_call(bot, vm) -> None:
    """7 minutes from now: join [TSB] Fire's general VC and shout the call, then do the same in the raid VC here."""
    global _voice_task
    if _voice_task and not _voice_task.done():
        _voice_task.cancel()
    _voice_task = asyncio.create_task(_voice_run(bot, vm))
