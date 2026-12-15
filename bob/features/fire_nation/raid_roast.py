"""
After-raid roasts and praise.

When a new website raid Fire fought in is posted in the log channel, Bob waits
(config.RAID_ROAST_DELAY_SECONDS, 15 minutes by default), then goes through the
raid's results and, one player at a time and minutes apart, pings the Fire
players who did worst and roasts them, and the ones who did best and tells them
so. Everything is judged on the real numbers from the website's raid feed — the
raid itself and each player's whole raid history — never on guesses.

- The Owner is never roasted. Fire as a nation is never roasted. Players are
  roasted for what they did in the raid, never for who they are (ROAST_RULES).
- Messages are written one at a time by the AI from that player's numbers, what
  Bob last said to them and what he has already said in this run, so they don't
  repeat. If the AI can't write one, that player is skipped: nothing canned.
- The gap between pings is a few minutes, shorter when the channel is busy and
  longer when it is dead. He holds off while he is mid-conversation there.
- Each raid is roasted at most once. A restart during the run drops the rest.
"""

import asyncio
import logging
import random
import re
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field

import discord

import config

from . import merit, roast, website_raids

logger = logging.getLogger("discord")

MAX_ROASTS = 6
MAX_PRAISES = 2
MAX_RAID_AGE_SECONDS = 3 * 3600   # never roast a raid that is already old news
MIN_CAREER_RAIDS = 3              # fewer raids than this and "overall" talk is not fair
GAP_MIN_SECONDS = 150
GAP_MAX_SECONDS = 420

_scheduled: set[str] = set()
_activity: dict[int, deque] = defaultdict(lambda: deque(maxlen=40))


def note_message(channel_id: int) -> None:
    """Called for every chat message, so the pace can follow how busy the channel is."""
    _activity[channel_id].append(time.time())


def _recent(channel_id: int, seconds: int) -> int:
    cutoff = time.time() - seconds
    return sum(1 for t in _activity[channel_id] if t >= cutoff)


# ─── Numbers ──────────────────────────────────────────────────────────────────


@dataclass
class Line:
    """One player's showing in one raid."""
    name: str
    score: float = 0.0
    kills: int = 0
    deaths: int = 0
    assists: int | None = None
    streak: int | None = None
    place: int = 0        # 1 = best score on Fire's side
    side_count: int = 0
    won: bool | None = None  # None = tie

    @property
    def kd(self) -> float:
        return self.kills / self.deaths if self.deaths else float(self.kills)

    @property
    def pct(self) -> float:
        """0.0 = best on the side, 1.0 = worst."""
        return (self.place - 1) / (self.side_count - 1) if self.side_count > 1 else 0.5


def _fire_lines(raid: dict, feed: dict) -> list[Line]:
    """Every Fire player's line in this raid, with their place among Fire's side."""
    names = {n.lower() for n in website_raids.fire_players(raid, feed)}
    side = website_raids.fire_side(raid)
    if not names or side is None:
        return []
    winner = raid.get("winner")
    won = None if winner == "Tie" else winner == side
    players = [p for p in raid.get("players") or [] if str(p.get("name", "")).lower() in names and p.get("side") == side]
    players.sort(key=lambda p: -(p.get("score") or 0))
    return [
        Line(
            name=str(p["name"]),
            score=float(p.get("score") or 0),
            kills=int(p.get("kills") or 0),
            deaths=int(p.get("deaths") or 0),
            assists=None if raid.get("assistsMissing") or p.get("assists") is None else int(p["assists"]),
            streak=None if raid.get("streakMissing") else int(p.get("bestStreak") or 0),
            place=i,
            side_count=len(players),
            won=won,
        )
        for i, p in enumerate(players, start=1)
    ]


@dataclass
class Career:
    raids: int = 0
    kills: int = 0
    deaths: int = 0
    wins: int = 0
    losses: int = 0
    mvps: int = 0
    pct_sum: float = 0.0
    score_sum: float = 0.0
    recent_pcts: list[float] = field(default_factory=list)  # newest first

    @property
    def kd(self) -> float:
        return self.kills / self.deaths if self.deaths else float(self.kills)

    @property
    def avg_pct(self) -> float:
        return self.pct_sum / self.raids if self.raids else 0.5

    @property
    def rating(self) -> float:
        """0..1, higher is better: mostly where they finish on Fire's side, partly their K/D."""
        return 0.65 * (1 - self.avg_pct) + 0.35 * min(self.kd, 3.0) / 3.0


def careers(feed: dict, exclude_raid_id: str | None = None) -> dict[str, Career]:
    """Each Fire player's record across every earlier raid in the feed (lower-cased name -> Career)."""
    out: dict[str, Career] = defaultdict(Career)
    raids = [r for r in feed.get("raids") or [] if isinstance(r, dict) and r.get("id") != exclude_raid_id]
    for raid in sorted(raids, key=lambda r: str(r.get("createdAt", "")), reverse=True):
        if raid.get("practice"):
            continue
        for line in _fire_lines(raid, feed):
            c = out[line.name.lower()]
            c.raids += 1
            c.kills += line.kills
            c.deaths += line.deaths
            c.pct_sum += line.pct
            c.score_sum += line.score
            c.wins += line.won is True
            c.losses += line.won is False
            c.mvps += line.place == 1
            c.recent_pcts.append(line.pct)
    return out


def standing(name: str, table: dict[str, Career]) -> str:
    """Where this player sits among every Fire player with enough raids, in words."""
    mine = table.get(name.lower())
    if not mine or mine.raids < MIN_CAREER_RAIDS:
        return "too few raids on record to judge overall"
    rated = sorted((c.rating for c in table.values() if c.raids >= MIN_CAREER_RAIDS), reverse=True)
    rank = rated.index(mine.rating) + 1
    share = rank / len(rated)
    verdict = (
        "one of Fire's best fighters" if share <= 0.2
        else "a solid above-average fighter" if share <= 0.4
        else "middle of the pack" if share <= 0.7
        else "below average" if share <= 0.85
        else "one of Fire's weakest fighters"
    )
    return f"{verdict} (#{rank} of {len(rated)} Fire players with {MIN_CAREER_RAIDS}+ raids)"


def _bad_streak(c: Career | None) -> int:
    """How many of their latest raids in a row they finished in the bottom third."""
    n = 0
    for pct in (c.recent_pcts if c else []):
        if pct < 0.67:
            break
        n += 1
    return n


def facts_for(line: Line, table: dict[str, Career]) -> str:
    c = table.get(line.name.lower())
    parts = [
        f"this raid: {line.kills} kills, {line.deaths} deaths (K/D {line.kd:.2f}), score {line.score:g}, "
        f"place {line.place} of {line.side_count} on Fire's side"
    ]
    if line.assists is not None:
        parts.append(f"{line.assists} assists")
    if line.streak:
        parts.append(f"best streak {line.streak}")
    if line.kills == 0 and line.deaths == 0 and line.score == 0:
        parts.append("did literally nothing: no kills, no deaths, no score (AFK or absent)")
    if c and c.raids:
        parts.append(
            f"career before this raid: {c.raids} raids, K/D {c.kd:.2f}, {c.wins}W-{c.losses}L, "
            f"top of the raid {c.mvps} time(s), average finish in the {round(c.avg_pct * 100)}th percentile "
            "(0 = best, 100 = worst); " + standing(line.name, table)
        )
        streak = _bad_streak(c)
        if streak >= 2:
            parts.append(f"has finished in the bottom third of their last {streak} raids in a row")
    else:
        parts.append("no earlier raids on record: new face")
    return "; ".join(parts)


def pick_targets(lines: list[Line], table: dict[str, Career]) -> list[tuple[str, Line]]:
    """(kind, line): the ones who did worst to roast and the ones who did best to praise, in the order they are called out."""
    if len(lines) < 2:
        return []
    n = len(lines)
    # Someone only "did bad" if the numbers say so, not just because someone has to finish last.
    median_score = sorted(l.score for l in lines)[n // 2]
    bad = [l for l in reversed(lines) if not (l.kd >= 1.5 and l.score >= median_score)]
    bad = [l for l in bad if l.pct >= 0.5 or l.kd < 1.0]
    bad = bad[: min(MAX_ROASTS, max(1, n // 2))]
    good = [l for l in lines if l.place == 1 or (l.kd >= 2.0 and l.pct <= 0.25)]
    good = [l for l in good if l not in bad and (l.kills > 0 or l.score > 0)][:MAX_PRAISES]

    order: list[tuple[str, Line]] = []
    praises = list(good)
    for i, line in enumerate(bad):
        order.append(("roast", line))
        if i % 2 == 1 and praises:
            order.append(("praise", praises.pop(0)))
    order.extend(("praise", l) for l in praises)
    return order


# ─── Memory of what he said ───────────────────────────────────────────────────


async def _notes(names: list[str]) -> dict[str, dict]:
    pool = await merit.get_pool()
    async with pool.acquire() as db:
        rows = await db.fetch(
            "SELECT roblox_name, roasts, praises, last_lines FROM raid_player_notes WHERE roblox_name = ANY($1::text[])",
            [n.lower() for n in names],
        )
    return {r["roblox_name"]: dict(r) for r in rows}


async def _remember(name: str, kind: str, text: str) -> None:
    pool = await merit.get_pool()
    async with pool.acquire() as db:
        row = await db.fetchrow("SELECT last_lines FROM raid_player_notes WHERE roblox_name = $1", name.lower())
        lines = [l for l in (row["last_lines"].split("\n") if row and row["last_lines"] else []) if l]
        lines = (lines + [text.replace("\n", " ")[:300]])[-3:]
        await db.execute(
            """
            INSERT INTO raid_player_notes (roblox_name, roasts, praises, last_lines)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (roblox_name) DO UPDATE SET
                roasts = raid_player_notes.roasts + $2,
                praises = raid_player_notes.praises + $3,
                last_lines = $4,
                updated_at = now()
            """,
            name.lower(), int(kind == "roast"), int(kind == "praise"), "\n".join(lines),
        )


async def _claim(raid_id: str) -> bool:
    """True the first time a raid is claimed, so one raid is never roasted twice."""
    pool = await merit.get_pool()
    async with pool.acquire() as db:
        row = await db.fetchrow(
            "INSERT INTO raid_roast_done (raid_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING raid_id", raid_id
        )
    return row is not None


# ─── Writing the lines ────────────────────────────────────────────────────────

_SYSTEM = (
    "You are the Grand Archivist, the Fire Nation's Discord bot (also called Fire Bot), calling out players in the "
    "Fire Nation military general channel after a raid, judging them only on the stats you are given.\n\n"
    + roast.ROAST_RULES
    + "\n\nYou write ONE message for ONE player. The player's @mention is added in front of your text automatically, "
    "so do not write their name or any @ yourself; start straight into the line, as if the sentence continues after "
    "'@name, '. No emojis, no quotation marks around the whole thing, no label, no explanation."
)


def _prompt(kind: str, line: Line, raid: dict, table: dict[str, Career], notes: dict | None, said: list[str], mention_style: str) -> str:
    result = {True: "Fire WON", False: "Fire LOST", None: "it was a tie"}[line.won]
    task = (
        "ROAST this player for how badly they did. Use their actual numbers, the sharpest one or two, and one clear "
        "punchline. If their record shows a pattern (a streak of bad raids, a bad K/D over many raids, doing nothing), "
        "use it like you remember them. 1 to 3 sentences, 15 to 45 words."
        if kind == "roast"
        else "PRAISE this player for how well they did, with their real numbers. Be genuinely hyped and respectful "
        "(you can still be cocky and funny, never insulting). 1 or 2 sentences, 10 to 30 words."
    )
    out = [
        f"Raid: {website_raids._title(raid)} ({result}); mode {raid.get('gamemode') or 'Raid'}.",
        f"Player: {mention_style}",
        f"Their stats: {facts_for(line, table)}",
        task,
    ]
    if notes and notes.get("last_lines"):
        out.append(
            f"You have called them out {notes['roasts']} time(s) and praised them {notes['praises']} time(s) before. "
            "What you last said to them (do not reuse any of its jokes or its structure, a callback is fine):\n"
            + notes["last_lines"]
        )
    if said:
        out.append(
            "Already said to others in this same run (use a different angle, structure and opening; never start "
            "the same way):\n" + "\n".join(f"- {s}" for s in said[-5:])
        )
    return "\n".join(out)


async def _write(ai, kind: str, line: Line, raid: dict, table: dict, notes: dict | None, said: list[str], who: str) -> str | None:
    try:
        text = await ai.simple_complete(
            system=_SYSTEM + roast.used_lines_block(), user=_prompt(kind, line, raid, table, notes, said, who), max_tokens=200, temperature=0.95
        )
    except Exception as e:
        logger.info(f"Raid roast line for {line.name} skipped: {e}")
        return None
    text = roast.clean_reply(text)
    if not text:
        return None
    text = re.sub(r"^@?\S+,\s+", "", text, count=1) if text.startswith("@") else text
    roast.remember_line(text)
    return text


# ─── Posting ──────────────────────────────────────────────────────────────────


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_channel(guild: discord.Guild) -> discord.TextChannel | None:
    if config.RAID_ROAST_CHANNEL_ID:
        channel = guild.get_channel(config.RAID_ROAST_CHANNEL_ID)
        return channel if isinstance(channel, discord.TextChannel) else None
    text = guild.text_channels
    return (
        next((c for c in text if "militarygeneral" in _norm(c.name)), None)
        or next((c for c in text if "military" in _norm(c.name) and "general" in _norm(c.name)), None)
    )


def _gap(channel_id: int) -> float:
    base = random.uniform(GAP_MIN_SECONDS, GAP_MAX_SECONDS)
    busy = _recent(channel_id, 180)
    if busy >= 8:
        return base * 0.5
    if busy >= 3:
        return base * 0.75
    if _recent(channel_id, 600) == 0:
        return base * 1.4
    return base


async def _wait_for_quiet(channel_id: int) -> None:
    """Don't cut across a conversation he is in right now."""
    from bob.conversation import memory as mem

    for _ in range(6):
        if not mem.conversation_open(channel_id):
            return
        await asyncio.sleep(30)


async def run(bot: discord.Client, raid: dict, feed: dict) -> None:
    raid_id = str(raid["id"])
    try:
        await asyncio.sleep(max(0, config.RAID_ROAST_DELAY_SECONDS))
        guild = bot.get_guild(config.MERIT_HOME_GUILD_ID)
        channel = find_channel(guild) if guild else None
        if guild is None or channel is None:
            logger.warning("Raid roasts: no military general channel found (set RAID_ROAST_CHANNEL_ID).")
            return
        if not await _claim(raid_id):
            return

        lines = _fire_lines(raid, feed)
        table = careers(feed, exclude_raid_id=raid_id)
        order = pick_targets(lines, table)
        if not order:
            return
        if not guild.chunked:
            await guild.chunk()
        matched, _ = website_raids.match_members(guild, [l.name for _, l in order], await website_raids.get_links())
        notes = await _notes([l.name for _, l in order])

        from bob.app import get_manager
        ai = get_manager().ai

        said: list[str] = []
        first = True
        for kind, line in order:
            member = matched.get(line.name)
            if kind == "roast" and member and member.id in config.OWNER_USER_IDS:
                continue  # the Owner is never roasted
            if not first:
                await asyncio.sleep(_gap(channel.id))
            await _wait_for_quiet(channel.id)
            who = f"{line.name}" + (f" (Discord: {member.display_name})" if member else "")
            text = await _write(ai, kind, line, raid, table, notes.get(line.name.lower()), said, who)
            if not text:
                continue
            first = False
            ping = member.mention if member else f"**{line.name}**"
            try:
                await channel.send(
                    f"{ping}, {text}",
                    allowed_mentions=discord.AllowedMentions(users=[member] if member else [], roles=False, everyone=False),
                )
            except discord.HTTPException as e:
                logger.warning(f"Raid roast message failed: {e}")
                continue
            said.append(text)
            await _remember(line.name, kind, text)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Raid roasts for {raid_id} failed: {e}", exc_info=True)
    finally:
        _scheduled.discard(raid_id)


def schedule(bot: discord.Client, raid: dict, feed: dict) -> None:
    """Starts the roasts for a raid that has just been posted in the log. Old raids and repeats are ignored."""
    if not config.RAID_ROASTS_ENABLED or not website_raids.fire_side(raid):
        return
    raid_id = str(raid.get("id", ""))
    stamp = website_raids._timestamp(raid)
    if not raid_id or raid_id in _scheduled or (stamp and time.time() - stamp > MAX_RAID_AGE_SECONDS):
        return
    _scheduled.add(raid_id)
    asyncio.create_task(run(bot, raid, feed))
