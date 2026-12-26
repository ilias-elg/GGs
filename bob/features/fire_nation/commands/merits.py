"""Merit commands: awarding, removing, looking up and resetting merits."""

import logging
import re
from datetime import datetime, time, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config

from .. import conclusions, divisions, merit
from ..ranks import can_manage, get_rank
from .base import FireNationCog
from .paging import send_paged

logger = logging.getLogger("discord")

_MENTION = re.compile(r"<@!?(\d+)>")


def extract_mention_ids(text: str) -> list[int]:
    """Every unique user ID from a blob containing <@ID> or <@!ID> mentions."""
    return list(dict.fromkeys(int(m) for m in _MENTION.findall(text)))


async def _fetch_member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def _fetch_members(guild: discord.Guild, user_ids: list[int]) -> list[discord.Member]:
    """Resolves IDs to members, silently skipping anyone who left the server."""
    members = [await _fetch_member(guild, user_id) for user_id in user_ids]
    return [m for m in members if m]


def _skipped_note(skipped: int) -> str:
    if skipped <= 0:
        return ""
    return f" ({skipped} mention{'' if skipped == 1 else 's'} not found in server — skipped)"


LEADERBOARD_PAGE_SIZE = 15

# board value → server-ID setting. The main board is every server together.
BOARDS = {"main": None, "nf": "MERIT_NF_GUILD_ID", "el": "MERIT_EL_GUILD_ID"}


def build_leaderboard_embed(
    rows: list[dict], page: int, total_pages: int, all_time: bool = False, division: str = "main"
) -> discord.Embed:
    start = page * LEADERBOARD_PAGE_SIZE
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [
        f"{medals.get(start + i + 1, f'`{start + i + 1:02d}`')}  **{row['member_tag'][:45]}**  —  "
        f"**{merit.fmt_amount(row['total'])}**"
        for i, row in enumerate(rows[start:start + LEADERBOARD_PAGE_SIZE])
    ]
    embed, _ = divisions.big_embed(
        division,
        "ALL-TIME LEADERBOARD" if all_time else "CURRENT LEADERBOARD",
        "\n" + "\n".join(lines),
        config.FIRE_RED,
        footer=f"FIRE NATION • MERIT SYSTEM • Page {page + 1}/{total_pages} • {len(rows)} total",
    )
    return embed


class ResetConfirmView(discord.ui.View):
    def __init__(self, bot: commands.Bot, interaction: discord.Interaction) -> None:
        super().__init__(timeout=30)
        self.bot = bot
        self.interaction = interaction
        self.done = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.interaction.user.id

    @discord.ui.button(label="Yes, Reset the Current Leaderboard", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.done = True
        self.stop()
        await interaction.response.defer()
        try:
            merit.assert_can_manage_data(get_rank(interaction.user))
            entries = await merit.reset_all_data(interaction.guild.id)
            backup = await merit.audit_reset(self.bot, entries, interaction.user)
            await interaction.edit_original_response(
                content="✅ **THE CURRENT LEADERBOARD HAS BEEN RESET.** The all-time leaderboard is unchanged.",
                embed=backup, view=None,
            )
        except Exception as e:
            logger.error(f"Error during merit data reset: {e}", exc_info=True)
            await interaction.edit_original_response(
                content="❌ An error occurred during the data reset.", view=None
            )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.done = True
        self.stop()
        await interaction.response.edit_message(content="❌ Data reset cancelled.", view=None)

    async def on_timeout(self) -> None:
        if self.done:
            return
        try:
            await self.interaction.edit_original_response(
                content="⏱️ Confirmation timed out. Data reset cancelled.", view=None
            )
        except discord.HTTPException:
            pass


class MeritCommands(FireNationCog):
    """/addmerit, /removemerit, /setmerit, /merits, /leaderboard, /resetdata, plus conclusion cards."""

    async def cog_load(self) -> None:
        self.prune_departed.start()
        self.catch_up_trainings.start()
        self.bot.add_dynamic_items(conclusions.ConclusionButton)

    async def cog_unload(self) -> None:
        self.prune_departed.cancel()

    @tasks.loop(time=time(0, 0, tzinfo=timezone.utc))
    async def prune_departed(self) -> None:
        """Midnight UTC: take everyone who left the home server off the leaderboard."""
        try:
            departed = await merit.prune_departed_members(self.bot)
            if departed:
                await merit.audit_prune(self.bot, departed)
        except Exception as e:
            logger.error(f"Daily merit cleanup failed: {e}", exc_info=True)

    @tasks.loop(count=1)
    async def catch_up_trainings(self) -> None:
        """Once per start: count the latest training post if it never got a card."""
        await conclusions.catch_up(self.bot)

    @catch_up_trainings.before_loop
    async def _before_catch_up(self) -> None:
        await self.bot.wait_until_ready()

    @prune_departed.before_loop
    async def _before_prune(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        # Includes bot/webhook posts — announcements followed from another
        # server arrive as webhook messages.
        await conclusions.handle_message(self.bot, message)

    # ── /addmerit ────────────────────────────────────────────────────────────

    addmerit = app_commands.Group(
        name="addmerit", description="Award merits based on activity type.", guild_only=True
    )

    @addmerit.command(
        name="bonus", description="Award 0.1–50 bonus merits to one or more members. HR and above only."
    )
    @app_commands.describe(
        users="@mention one or more members to award, e.g. @Alice @Bob.",
        amount="Merit amount (0.1–50).",
        reason="Why this bonus is being awarded.",
    )
    async def addmerit_bonus(
        self, interaction: discord.Interaction, users: str, amount: app_commands.Range[float, 0.1, 50.0],
        reason: app_commands.Range[str, 1, 300],
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        guild, actor = interaction.guild, interaction.user
        try:
            actor_rank = get_rank(actor)
            merit.assert_can_award(actor_rank, "bonus")
            merit.assert_valid_amount(amount)

            mention_ids = extract_mention_ids(users)
            if not mention_ids:
                raise merit.MeritError("No @mentions found. Make sure you @mention one or more members.")
            for user_id in mention_ids:
                merit.assert_not_protected_owner(actor_rank, user_id)
            recipients = await _fetch_members(guild, mention_ids)
            if not recipients:
                raise merit.MeritError("None of the mentioned members were found in this server.")

            reason = " ".join(reason.split())
            if not reason:
                raise merit.MeritError("A reason is required for a bonus.")
            await merit.record_award(guild.id, recipients, amount, f"Bonus: {reason}", actor)
            await merit.audit_award(self.bot, [(m, amount) for m in recipients], "Bonus", actor, reason=reason)
            await interaction.edit_original_response(content=(
                f"Recorded **+{merit.fmt_amount(amount)}** Bonus merit{merit.plural(amount)} for "
                f"**{len(recipients)}** member{'' if len(recipients) == 1 else 's'}"
                f"{_skipped_note(len(mention_ids) - len(recipients))} — logged for owners."
                f"\n• **Reason:** {discord.utils.escape_markdown(reason)}"
            ))
        except merit.MeritError as e:
            logger.warning(f"Merit award rejected for {actor.id}: {e}")
            await interaction.edit_original_response(content=f"Could not record the award: {e}")

    # ── /removemerit ─────────────────────────────────────────────────────────

    @app_commands.command(name="removemerit", description="Remove merits from a member. Advisor and above only.")
    @app_commands.guild_only()
    @app_commands.describe(
        user="The member to deduct merits from.",
        amount="Merit amount to remove (0.1–50).",
        reason="Reason for the removal.",
    )
    async def removemerit(
        self, interaction: discord.Interaction, user: discord.Member,
        amount: app_commands.Range[float, 0.1, 50.0], reason: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        actor = interaction.user
        try:
            actor_rank = get_rank(actor)
            merit.assert_can_remove(actor_rank)
            merit.assert_valid_amount(amount)
            merit.assert_not_protected_owner(actor_rank, user.id)

            await merit.record_removal(interaction.guild.id, user, amount, reason, actor)
            await merit.audit_removal(self.bot, user, amount, reason, actor)
            await interaction.edit_original_response(content=(
                f"Recorded **-{merit.fmt_amount(amount)}** merit{merit.plural(amount)} for {user} — logged for owners."
            ))
        except merit.MeritError as e:
            logger.warning(f"Merit removal rejected for {actor.id}: {e}")
            await interaction.edit_original_response(content=f"Could not remove merits: {e}")

    # ── /setmerit ────────────────────────────────────────────────────────────

    @app_commands.command(
        name="setmerit", description="Set a member's current merit total (0 clears it). Owner / Fire Lord only."
    )
    @app_commands.guild_only()
    @app_commands.describe(
        user="The member whose current merits to set.",
        total="The new current total — 0 clears it.",
        reason="Reason for the change.",
        division="Set their total on a division leaderboard instead. Leave empty for the main total.",
    )
    @app_commands.choices(
        division=[
            app_commands.Choice(name="NF — Northern Fleet", value="nf"),
            app_commands.Choice(name="EL — Eastern Legion", value="el"),
        ],
    )
    async def setmerit(
        self, interaction: discord.Interaction, user: discord.Member,
        total: app_commands.Range[float, 0, merit.MAX_SET_TOTAL], reason: app_commands.Range[str, 1, 300],
        division: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        actor = interaction.user
        try:
            actor_rank = get_rank(actor)
            merit.assert_can_set(actor_rank)
            merit.assert_valid_total(total)
            merit.assert_not_protected_owner(actor_rank, user.id)

            reason = " ".join(reason.split())
            if not reason:
                raise merit.MeritError("A reason is required.")
            guild_id = interaction.guild.id
            if division:
                guild_id = self._division_guild_id(division)
                if not guild_id:
                    raise merit.MeritError(f"The {division.upper()} server isn't set up yet ({BOARDS[division]}).")
            old, _ = await merit.set_member_total(
                guild_id, user, total, reason, actor, board_only=bool(division)
            )
            await merit.audit_set(self.bot, user, old, round(total, 1), reason, actor, division=division)
            board = f"{division.upper()} leaderboard" if division else "current"
            await interaction.edit_original_response(content=(
                f"Set {user}'s {board} merits from **{merit.fmt_amount(old)}** to "
                f"**{merit.fmt_amount(total)}** — logged for owners."
            ))
        except merit.MeritError as e:
            logger.warning(f"Merit set rejected for {actor.id}: {e}")
            await interaction.edit_original_response(content=f"Could not set merits: {e}")

    # ── /merits, /leaderboard ─────────────────────────────────

    def _division_guild_id(self, division: str) -> int:
        """
        The division's server. Taken from its logging channel when the bot can
        see it — more reliable than a hand-copied server ID, which can get
        rounded — otherwise the configured ID.
        """
        setting = BOARDS[division]
        configured = getattr(config, setting)
        channels = config.MERIT_EVENT_CHANNEL_IDS if division == "nf" else config.MERIT_DRILL_CHANNEL_IDS
        for channel_id in channels:
            channel = self.bot.get_channel(channel_id)
            if channel is not None and getattr(channel, "guild", None):
                if channel.guild.id != configured:
                    logger.warning(
                        f"{setting}={configured} doesn't match the {division.upper()} log channel's server "
                        f"{channel.guild.id}; using the channel's server."
                    )
                return channel.guild.id
        return configured

    async def _send_leaderboard(
        self, interaction: discord.Interaction, all_time: bool = False, division: str = "main"
    ) -> None:
        setting = BOARDS[division]
        guild_id = self._division_guild_id(division) if setting else None
        if setting and not guild_id:
            await interaction.edit_original_response(content=f"The {division.upper()} server isn't set up yet ({setting}).")
            return
        rows = await merit.get_leaderboard(all_time=all_time, guild_id=guild_id)
        if not rows:
            await interaction.edit_original_response(
                content="No merit data recorded yet." if all_time else "Nobody has earned merits since the last reset."
            )
            return
        await send_paged(
            interaction, len(rows), LEADERBOARD_PAGE_SIZE,
            lambda page, total: build_leaderboard_embed(rows, page, total, all_time, division),
            files=[divisions.logo_file(division)],
        )

    @app_commands.command(name="merits", description="View a member's merit total or the full leaderboard.")
    @app_commands.guild_only()
    @app_commands.describe(user="The member to look up. Leave empty for the leaderboard.")
    async def merits(self, interaction: discord.Interaction, user: discord.User | None = None) -> None:
        await interaction.response.defer()
        if user is None:
            await self._send_leaderboard(interaction)
            return
        total = await merit.get_member_total(user.id)
        all_time = await merit.get_member_total(user.id, all_time=True)
        embed = discord.Embed(
            title="FIRE NATION // MERIT INQUIRY",
            description=(
                f"**PERSONNEL:** {user}\n**CURRENT MERITS:** **{merit.fmt_amount(total)}**"
                f"\n**ALL-TIME MERITS:** **{merit.fmt_amount(all_time)}**"
            ),
            color=config.FIRE_RED,
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_footer(text="FIRE NATION • MERIT SYSTEM • VERIFIED DATA")
        await interaction.edit_original_response(embed=embed)

    @app_commands.command(name="leaderboard", description="View every member ranked by merits — current or all-time.")
    @app_commands.guild_only()
    @app_commands.describe(
        board="Current (since the last reset, the default) or All Time (never reset).",
        division="Everyone (default), Northern Fleet (NF) or Eastern Legion (EL) merits.",
    )
    @app_commands.choices(
        board=[
            app_commands.Choice(name="Current", value="current"),
            app_commands.Choice(name="All Time", value="all_time"),
        ],
        division=[
            app_commands.Choice(name="All (Fire Nation)", value="main"),
            app_commands.Choice(name="NF — Northern Fleet", value="nf"),
            app_commands.Choice(name="EL — Eastern Legion", value="el"),
        ],
    )
    async def leaderboard(self, interaction: discord.Interaction, board: str = "current", division: str = "main") -> None:
        await interaction.response.defer()
        await self._send_leaderboard(interaction, all_time=board == "all_time", division=division)

    # ── /resetdata ───────────────────────────────────────────────────────────

    @app_commands.command(
        name="resetdata", description="Reset the current leaderboard. The all-time leaderboard is kept."
    )
    @app_commands.guild_only()
    async def resetdata(self, interaction: discord.Interaction) -> None:
        if not can_manage(interaction.user):
            await interaction.response.send_message(
                "Access Denied — only the Owner or Fire Lord can reset system data.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            "⚠️ **ARE YOU SURE?** This sets everyone's **current** merits back to 0. The **all-time** "
            "leaderboard keeps everything, and a backup of the current one is posted first.",
            view=ResetConfirmView(self.bot, interaction),
            ephemeral=True,
        )
