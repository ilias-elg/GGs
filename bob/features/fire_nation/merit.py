"""
Merit business logic — the single place rank rules, DB writes, and audit
logging live. Both the slash commands (commands/merits.py) and the AI chat tools
(bob/tools/fire_nation_tools.py) call into this file rather than each
re-implementing the rules, so a rule only ever needs to change in one place.
"""

import logging
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg
import discord

import config

from . import divisions

from .ranks import RANK_ORDER, is_protected_owner

logger = logging.getLogger("discord")

MERIT_TYPES = ("exam", "event", "raid", "bonus")


class MeritError(Exception):
    pass


def fmt_amount(amount: float) -> str:
    """1.0 → "1", 0.5 → "0.5" — merits are stored to one decimal place."""
    return f"{round(amount, 1):g}"


def plural(amount: float) -> str:
    return "" if amount == 1 else "s"


def fixed_merit_amount(merit_type: str) -> float:
    """
    exam/event = 1. Bonus has no fixed amount — it's user-supplied — and raid
    merits come only from the website's raid results, which set their own
    (website_raids.raid_amount).
    """
    return 1


# Exams and events only: a co-host earns this on top of the participant merit
# they get for being pinged in the announcement.
COHOST_BONUS_AMOUNT = 0.5
# Watching an exam, training or event is worth this, whatever the
# activity itself pays. Someone listed as both a participant and a
# spectator gets the participant amount.
SPECTATOR_AMOUNT = 1
COHOST_MERIT_TYPES = ("exam", "event")


def assert_can_award(actor_rank: str, merit_type: str) -> None:
    if merit_type not in MERIT_TYPES:
        raise MeritError(f"Unknown merit type '{merit_type}'.")
    if RANK_ORDER[actor_rank] < RANK_ORDER["hr"]:
        raise MeritError("Access Denied — HR and above only.")
    if merit_type == "raid" and RANK_ORDER[actor_rank] < RANK_ORDER["advisor"]:
        raise MeritError("Only Advisors and above can award Raid merits.")


def assert_can_remove(actor_rank: str) -> None:
    if RANK_ORDER[actor_rank] < RANK_ORDER["advisor"]:
        raise MeritError("Access Denied — Advisor and above only.")


def assert_can_view_history(actor_rank: str) -> None:
    if RANK_ORDER[actor_rank] < RANK_ORDER["hr"]:
        raise MeritError("Access Denied — HR and above only.")


def assert_can_manage_data(actor_rank: str) -> None:
    if actor_rank not in ("owner", "second"):
        raise MeritError("Access Denied — only the Owner or Fire Lord can reset system data.")


def assert_not_protected_owner(actor_rank: str, target_id: int) -> None:
    """The Fire Lord (second in command) cannot award/remove merits affecting the Owner."""
    if is_protected_owner(actor_rank, target_id):
        raise MeritError("Fire Lord cannot award or remove merits that affect the Owner.")


def assert_valid_amount(amount: float | None) -> None:
    """Bonus awards and removals both use the same 0.1–50 range."""
    if not amount or amount < 0.1 or amount > 50:
        raise MeritError("Amount must be between 0.1 and 50.")


# ─── Database ─────────────────────────────────────────────────────────────────
# Postgres, with the same merit_awards table Jarvis uses — so both bots can
# share one database, and Jarvis's existing ledger carries straight over.

_pool: asyncpg.Pool | None = None


def _dsn() -> str:
    """DATABASE_URL minus libpq-only options that asyncpg would pass to the server as settings."""
    parts = urlsplit(config.DATABASE_URL)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "channel_binding"]
    return urlunsplit(parts._replace(query=urlencode(query)))


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        if not config.DATABASE_URL:
            raise MeritError("DATABASE_URL is not set, so the merit database is unavailable.")
        _pool = await asyncpg.create_pool(
            _dsn(),
            min_size=0,
            max_size=5,
            # Hosted Postgres (Neon, Supabase) drops idle connections and often
            # sits behind a pooler that can't keep prepared statements.
            max_inactive_connection_lifetime=60,
            statement_cache_size=0,
            timeout=15,
        )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def ensure_merit_tables() -> None:
    pool = await get_pool()
    async with pool.acquire() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS merit_awards (
                id serial PRIMARY KEY NOT NULL,
                guild_id text NOT NULL,
                member_id text NOT NULL,
                member_tag text NOT NULL,
                amount numeric(4, 1) NOT NULL,
                proof_url text NOT NULL,
                awarded_by_id text NOT NULL,
                awarded_by_tag text NOT NULL,
                created_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        await db.execute(
            "CREATE INDEX IF NOT EXISTS merit_awards_guild_member_idx ON merit_awards (guild_id, member_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS merit_awards_guild_created_idx ON merit_awards (guild_id, created_at)"
        )
        # Where the rows of members who left the home server go, so the daily
        # cleanup never destroys anything.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS merit_awards_archive (
                id integer NOT NULL,
                guild_id text NOT NULL,
                member_id text NOT NULL,
                member_tag text NOT NULL,
                amount numeric(4, 1) NOT NULL,
                proof_url text NOT NULL,
                awarded_by_id text NOT NULL,
                awarded_by_tag text NOT NULL,
                created_at timestamp with time zone NOT NULL,
                archived_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        # /resetdata no longer deletes anything: it stamps every current row
        # with the time of the reset. Rows with no stamp make up the current
        # leaderboard; every row, stamped or not, makes up the all-time one.
        for table in ("merit_awards", "merit_awards_archive"):
            await db.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS reset_at timestamp with time zone")
        # Roblox username → Discord member, for raids read from the website
        # when someone's Discord name isn't their Roblox name.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS roblox_links (
                roblox_name text PRIMARY KEY NOT NULL,
                member_id text NOT NULL,
                linked_by_id text NOT NULL,
                linked_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        # Website raids already turned into an approval card (or skipped), so
        # each one is only ever offered once.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS website_raids_seen (
                raid_id text PRIMARY KEY NOT NULL,
                seen_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        # After-raid roasts: raids already roasted (once each), and what he last
        # said to each player so he remembers them and never repeats himself.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS raid_roast_done (
                raid_id text PRIMARY KEY NOT NULL,
                done_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        # Roasts waiting for their delay or part-way through, so a restart carries on instead of dropping them.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS raid_roast_queue (
                raid_id text PRIMARY KEY NOT NULL,
                due_at timestamp with time zone NOT NULL,
                state text DEFAULT 'pending' NOT NULL,
                detail text DEFAULT '' NOT NULL,
                sent text DEFAULT '' NOT NULL,
                created_at timestamp with time zone DEFAULT now() NOT NULL,
                updated_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS raid_player_notes (
                roblox_name text PRIMARY KEY NOT NULL,
                roasts integer DEFAULT 0 NOT NULL,
                praises integer DEFAULT 0 NOT NULL,
                last_lines text DEFAULT '' NOT NULL,
                updated_at timestamp with time zone DEFAULT now() NOT NULL
            )
        """)


_INSERT = (
    "INSERT INTO merit_awards (guild_id, member_id, member_tag, amount, proof_url, "
    "awarded_by_id, awarded_by_tag) VALUES ($1, $2, $3, $4, $5, $6, $7)"
)


def _numeric(amount: float) -> Decimal:
    return Decimal(str(round(amount, 1)))


async def record_award(
    guild_id: int,
    recipients: list[discord.Member],
    amount: float,
    proof_url: str,
    actor: discord.abc.User,
) -> None:
    await record_awards(guild_id, [(m, amount) for m in recipients], proof_url, actor)


async def record_awards(
    guild_id: int,
    awards: list[tuple[discord.Member, float]],
    proof_url: str,
    actor: discord.abc.User,
) -> None:
    """Records (member, amount) pairs that belong to one action — e.g. participants plus a co-host."""
    logger.info(
        f"Recording merit award: {len(awards)} entries totalling "
        f"+{fmt_amount(sum(a for _, a in awards))} in guild {guild_id} by {actor.id}"
    )
    pool = await get_pool()
    async with pool.acquire() as db:
        # One transaction, so an award to several people is all-or-nothing.
        async with db.transaction():
            await db.executemany(
                _INSERT,
                [
                    (str(guild_id), str(m.id), str(m), _numeric(amount), proof_url, str(actor.id), str(actor))
                    for m, amount in awards
                ],
            )


async def record_removal(
    guild_id: int,
    target: discord.Member,
    amount: float,
    reason: str,
    actor: discord.abc.User,
) -> None:
    logger.info(f"Recording merit removal: -{amount} for {target.id} in guild {guild_id}")
    pool = await get_pool()
    async with pool.acquire() as db:
        await db.execute(
            _INSERT,
            str(guild_id), str(target.id), str(target), _numeric(-amount), reason, str(actor.id), str(actor),
        )


MAX_ROW_AMOUNT = 999.9  # the ledger column is numeric(4, 1)
MAX_SET_TOTAL = 10000


def assert_can_set(actor_rank: str) -> None:
    if actor_rank not in ("owner", "second"):
        raise MeritError("Access Denied — only the Owner or Fire Lord can set merit totals.")


def assert_valid_total(total: float) -> None:
    if total < 0 or total > MAX_SET_TOTAL:
        raise MeritError(f"The new total must be between 0 and {MAX_SET_TOTAL}.")


async def set_member_total(
    guild_id: int, target: discord.Member, new_total: float, reason: str, actor: discord.abc.User
) -> tuple[float, float]:
    """
    Sets a member's CURRENT total to new_total by recording the difference as
    ledger row(s), so history and the all-time total stay intact. Returns
    (old_total, delta). Differences over the column limit are split across rows.
    """
    new_total = round(new_total, 1)
    pool = await get_pool()
    async with pool.acquire() as db:
        async with db.transaction():
            old = await db.fetchval(
                f"SELECT COALESCE(SUM(amount), 0) FROM merit_awards WHERE member_id = $1 AND {_CURRENT}",
                str(target.id),
            )
            old = round(float(old), 1)
            delta = round(new_total - old, 1)
            remaining = abs(delta)
            sign = 1 if delta > 0 else -1
            rows = []
            while remaining > 0:
                part = min(remaining, MAX_ROW_AMOUNT)
                rows.append((
                    str(guild_id), str(target.id), str(target), _numeric(sign * part),
                    f"Set to {fmt_amount(new_total)}: {reason}", str(actor.id), str(actor),
                ))
                remaining = round(remaining - part, 1)
            if rows:
                await db.executemany(_INSERT, rows)
    logger.info(f"Merit total for {target.id} set {old} -> {new_total} by {actor.id}")
    return old, delta


_CURRENT = "reset_at IS NULL"


async def get_member_total(member_id: int, all_time: bool = False) -> float:
    """
    Merit is one shared ledger across every server the bot is in — not filtered
    by guild. The current total counts only what was earned since the last
    /resetdata; the all-time total counts everything.
    """
    pool = await get_pool()
    async with pool.acquire() as db:
        total = await db.fetchval(
            "SELECT COALESCE(SUM(amount), 0) FROM merit_awards WHERE member_id = $1"
            + ("" if all_time else f" AND {_CURRENT}"),
            str(member_id),
        )
    return round(float(total), 1)


def _leaderboard_where(all_time: bool, guild_id: int | None) -> str:
    conditions = ([] if all_time else [_CURRENT]) + (["guild_id = $1"] if guild_id else [])
    return " WHERE " + " AND ".join(conditions) if conditions else ""


async def get_leaderboard(
    limit: int | None = None, all_time: bool = False, guild_id: int | None = None
) -> list[dict]:
    # Grouping by member_id alone (and taking the most recently recorded tag)
    # avoids splitting one person into two leaderboard lines whenever they
    # change their Discord username.
    query = (
        "SELECT member_id, (array_agg(member_tag ORDER BY created_at DESC))[1] AS member_tag, "
        "SUM(amount) AS total FROM merit_awards"
        + _leaderboard_where(all_time, guild_id)
        + " GROUP BY member_id ORDER BY SUM(amount) DESC"
    )
    args = [str(guild_id)] if guild_id else []
    pool = await get_pool()
    async with pool.acquire() as db:
        if limit:
            rows = await db.fetch(query + f" LIMIT ${len(args) + 1}", *args, int(limit))
        else:
            rows = await db.fetch(query, *args)
    return [
        {"member_id": int(r["member_id"]), "member_tag": r["member_tag"], "total": round(float(r["total"]), 1)}
        for r in rows
    ]


async def get_member_history(member_id: int) -> list[dict]:
    pool = await get_pool()
    async with pool.acquire() as db:
        rows = await db.fetch(
            "SELECT amount, proof_url, created_at FROM merit_awards WHERE member_id = $1 "
            "ORDER BY created_at DESC, id DESC",
            str(member_id),
        )
    return [
        {"amount": float(r["amount"]), "proof_url": r["proof_url"], "created_at": int(r["created_at"].timestamp())}
        for r in rows
    ]


async def get_recent_actions(limit: int, awarded_by_id: int | None = None) -> list[dict]:
    """
    The latest ledger rows, newest first — optionally only those authorized by
    one person. Lets Bob check what really got written instead of trusting
    his own memory of the conversation.
    """
    columns = "SELECT member_tag, amount, proof_url, awarded_by_tag, created_at FROM merit_awards"
    order = " ORDER BY created_at DESC, id DESC LIMIT "
    pool = await get_pool()
    async with pool.acquire() as db:
        if awarded_by_id:
            rows = await db.fetch(
                columns + " WHERE awarded_by_id = $1" + order + "$2", str(awarded_by_id), int(limit)
            )
        else:
            rows = await db.fetch(columns + order + "$1", int(limit))
    return [
        {
            "member_tag": r["member_tag"],
            "amount": float(r["amount"]),
            "proof_url": r["proof_url"],
            "awarded_by_tag": r["awarded_by_tag"],
            "created_at": int(r["created_at"].timestamp()),
        }
        for r in rows
    ]


async def proof_recorded(proof_url: str) -> bool:
    """True when something was already recorded against this proof link."""
    pool = await get_pool()
    async with pool.acquire() as db:
        return await db.fetchval("SELECT EXISTS (SELECT 1 FROM merit_awards WHERE proof_url = $1)", proof_url)


async def count_entries() -> int:
    pool = await get_pool()
    async with pool.acquire() as db:
        return await db.fetchval("SELECT COUNT(*) FROM merit_awards")


async def in_home_server(bot: discord.Client, user_id: int) -> bool:
    """
    Whether this user is in the home server (Fire Nation Military) — only its
    members earn merits. True when that can't be checked, so an outage never
    silently drops people from an award.
    """
    guild = bot.get_guild(config.MERIT_HOME_GUILD_ID)
    if guild is None or guild.unavailable:
        return True
    if guild.get_member(user_id):
        return True
    try:
        await guild.fetch_member(user_id)
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True


async def archive_members(member_ids: list[int]) -> None:
    """Moves every ledger row of these members into merit_awards_archive, taking them off the leaderboard."""
    ids = [str(i) for i in member_ids]
    pool = await get_pool()
    async with pool.acquire() as db:
        async with db.transaction():
            await db.execute(
                "INSERT INTO merit_awards_archive (id, guild_id, member_id, member_tag, amount, proof_url, "
                "awarded_by_id, awarded_by_tag, created_at, reset_at) "
                "SELECT id, guild_id, member_id, member_tag, amount, proof_url, awarded_by_id, awarded_by_tag, "
                "created_at, reset_at FROM merit_awards WHERE member_id = ANY($1::text[])",
                ids,
            )
            await db.execute("DELETE FROM merit_awards WHERE member_id = ANY($1::text[])", ids)
    logger.info(f"Archived the merit records of {len(ids)} departed member(s)")


async def prune_departed_members(bot: discord.Client) -> list[dict]:
    """
    Takes everyone who is no longer in the home server off the leaderboard and
    returns their final leaderboard entries. Does nothing when the member list
    can't be trusted — a wrong "not here" would wipe someone's merits.
    """
    guild = bot.get_guild(config.MERIT_HOME_GUILD_ID)
    if guild is None or guild.unavailable:
        logger.warning(f"Merit cleanup skipped — home server {config.MERIT_HOME_GUILD_ID} is not available")
        return []
    if not guild.chunked:
        await guild.chunk()

    departed = []
    # Everyone with any record at all, so someone who left keeps nothing on
    # either leaderboard.
    for entry in await get_leaderboard(all_time=True):
        if guild.get_member(entry["member_id"]):
            continue
        # The cache says they're gone; ask Discord directly before acting on it.
        try:
            await guild.fetch_member(entry["member_id"])
        except discord.NotFound:
            departed.append(entry)
        except discord.HTTPException as e:
            logger.warning(f"Merit cleanup could not check member {entry['member_id']}: {e}")
    if departed:
        await archive_members([e["member_id"] for e in departed])
    return departed


async def reset_all_data(guild_id: int) -> list[dict]:
    """
    Starts the current leaderboard over (all servers) and returns it as it
    stood, as a backup. Nothing is deleted: the rows are stamped with the
    reset time and stay on the all-time leaderboard. Callers are responsible
    for confirming with the user first.
    """
    entries = await get_leaderboard()
    pool = await get_pool()
    async with pool.acquire() as db:
        await db.execute(f"UPDATE merit_awards SET reset_at = now() WHERE {_CURRENT}")
    logger.info(f"Current merit leaderboard reset from guild {guild_id} — {len(entries)} members exported")
    return entries


# ─── Audit logging — every merit action is logged here, and only here ────────


async def _fetch_log_channel(bot: discord.Client):
    if not config.OWNER_LOG_CHANNEL_ID:
        logger.warning("No DISCORD_OWNER_LOG_CHANNEL_ID configured — action was not logged")
        return None
    channel = bot.get_channel(config.OWNER_LOG_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(config.OWNER_LOG_CHANNEL_ID)
        except discord.HTTPException:
            channel = None
    if channel is None or not hasattr(channel, "send"):
        logger.warning(f"Owner log channel {config.OWNER_LOG_CHANNEL_ID} not found or not writable")
        return None
    return channel


def _audit_embed(
    headline: str, details: str, color: int, division: str = "main", guild: discord.Guild | None = None
) -> tuple[discord.Embed, list[discord.File]]:
    """A log embed: the division's name and the key fact in big text, its logo top right. Returns it with the files to send."""
    return divisions.big_embed(division, headline, details, color, guild=guild)


def _who(user: discord.abc.User) -> str:
    """Mention plus username: the mention is clickable, the username survives if the mention can't resolve."""
    return f"<@{user.id}> {discord.utils.escape_markdown(str(user))}"


def _chunk_lines(lines: list[str], limit: int = 1024) -> list[str]:
    """Packs lines into as few embed-field values as fit Discord's per-field limit."""
    chunks, current = [], ""
    for line in lines:
        if current and len(current) + 1 + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


def role_tag(member_id: int, host_id, cohost_id, spectators) -> str:
    """The " · host" / " · co-host" / " · spectator" marker on a recipient line."""
    if member_id == host_id:
        return " · **host**"
    if member_id == cohost_id:
        return " · **co-host**"
    return " · spectator" if member_id in spectators else ""


async def audit_award(
    bot: discord.Client,
    awards: list[tuple[discord.Member, float]],
    merit_type: str,
    actor: discord.abc.User,
    proof_url: str | None = None,
    host: discord.Member | None = None,
    cohost: discord.Member | None = None,
    reason: str | None = None,
    spectators: set[int] | frozenset[int] = frozenset(),
    division: str | None = None,
) -> None:
    """One embed per action: who got how much in total, with the host, co-host and spectators marked."""
    channel = await _fetch_log_channel(bot)
    if not channel:
        return

    totals: dict[int, float] = {}
    members: dict[int, discord.Member] = {}
    for member, amount in awards:
        totals[member.id] = totals.get(member.id, 0) + amount
        members[member.id] = member
    host_id, cohost_id = getattr(host, "id", None), getattr(cohost, "id", None)

    def line(member_id: int) -> str:
        return f"`+{fmt_amount(totals[member_id]):<3}` {_who(members[member_id])}" + role_tag(
            member_id, host_id, cohost_id, spectators
        )

    # Host first, then co-host, then everyone else by name.
    order = sorted(
        totals,
        key=lambda i: (i != host_id, i != cohost_id, str(members[i]).lower()),
    )
    grand_total = sum(totals.values())
    count = len(totals)
    guild = getattr(actor, "guild", None) or getattr(next(iter(members.values())), "guild", None)
    embed, files = _audit_embed(
        f"{merit_type} merits recorded",
        f"### {fmt_amount(grand_total)} merit{plural(grand_total)} · {count} member{'' if count == 1 else 's'}",
        config.FIRE_ORANGE,
        division or divisions.division_of(guild),
        guild,
    )
    for index, chunk in enumerate(_chunk_lines([line(i) for i in order])[:20]):
        embed.add_field(name="Recipients" if index == 0 else "​", value=chunk, inline=False)
    if reason:
        embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.add_field(name="Authorized by", value=_who(actor), inline=True)
    if proof_url:
        embed.add_field(name="Proof", value=f"[Open the message]({proof_url})", inline=True)

    try:
        await channel.send(embed=embed, files=files)
        # Ping @everyone when a Bonus of more than 3 is awarded — flags it for owner review
        largest = max(totals.values())
        if merit_type == "Bonus" and largest > 3:
            await channel.send(
                f"@everyone — **{discord.utils.escape_markdown(str(actor))}** has awarded a "
                f"**+{fmt_amount(largest)} Bonus**. Owner review requested.",
                allowed_mentions=discord.AllowedMentions(everyone=True),
            )
    except discord.HTTPException as e:
        logger.error(f"Merit award audit log send failed: {e}")


async def audit_removal(
    bot: discord.Client,
    target: discord.Member,
    amount: float,
    reason: str,
    actor: discord.abc.User,
) -> None:
    channel = await _fetch_log_channel(bot)
    if not channel:
        return

    guild = getattr(target, "guild", None)
    embed, files = _audit_embed(
        "Merits removed",
        f"### -{fmt_amount(amount)} merit{plural(amount)}\n{_who(target)}",
        config.FIRE_RED,
        divisions.division_of(guild),
        guild,
    )
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.add_field(name="Authorized by", value=_who(actor), inline=True)
    try:
        await channel.send(embed=embed, files=files)
    except discord.HTTPException as e:
        logger.error(f"Merit removal audit log send failed: {e}")


async def audit_set(
    bot: discord.Client, target: discord.Member, old: float, new: float, reason: str, actor: discord.abc.User
) -> None:
    channel = await _fetch_log_channel(bot)
    if not channel:
        return
    guild = getattr(target, "guild", None)
    embed, files = _audit_embed(
        "Merit total set",
        f"### {fmt_amount(old)} → {fmt_amount(new)}\n{_who(target)}",
        config.FIRE_RED,
        divisions.division_of(guild),
        guild,
    )
    embed.add_field(name="Reason", value=reason[:1024], inline=False)
    embed.add_field(name="Authorized by", value=_who(actor), inline=True)
    try:
        await channel.send(embed=embed, files=files)
    except discord.HTTPException as e:
        logger.error(f"Merit set audit log send failed: {e}")


async def audit_prune(bot: discord.Client, departed: list[dict]) -> None:
    channel = await _fetch_log_channel(bot)
    if not channel:
        return
    count = len(departed)
    embed, files = _audit_embed(
        "Departed members removed",
        f"### {count} member{'' if count == 1 else 's'} left the server · records archived",
        config.FIRE_RED,
    )
    lines = [
        f"`{fmt_amount(e['total']):<4}` <@{e['member_id']}> {discord.utils.escape_markdown(e['member_tag'])}"
        for e in departed
    ]
    for index, chunk in enumerate(_chunk_lines(lines)[:20]):
        embed.add_field(name="Final totals" if index == 0 else "​", value=chunk, inline=False)
    try:
        await channel.send(embed=embed, files=files)
    except discord.HTTPException as e:
        logger.error(f"Merit cleanup audit log send failed: {e}")


async def audit_reset(
    bot: discord.Client, entries: list[dict], actor: discord.abc.User
) -> discord.Embed:
    """Posts the pre-reset backup embed to the owner log channel and returns it."""
    backup_lines = "\n".join(
        f"`[ID: {e['member_id']}]` **#{i}** {e['member_tag']} — **{fmt_amount(e['total'])}** merits"
        for i, e in enumerate(entries, start=1)
    ) or "No data recorded prior to reset."

    embed = discord.Embed(
        title="FIRE NATION // CURRENT LEADERBOARD RESET",
        description=(
            "**CURRENT LEADERBOARD AT RESET** — the all-time leaderboard keeps all of it.\n\n"
            f"{backup_lines[:3900]}"
        ),
        color=config.FIRE_RED,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text=f"RESET EXECUTED BY {actor}")

    channel = await _fetch_log_channel(bot)
    if channel:
        try:
            await channel.send(embed=embed)
        except discord.HTTPException as e:
            logger.warning(f"Backup send failed: {e}")
    return embed
