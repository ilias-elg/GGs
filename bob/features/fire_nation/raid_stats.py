"""
Raid history from the Fire Nation website, for answering "how is X doing in
raids?" in chat. Read-only: it only reads the website's raid feed
(website_raids.fetch_feed, with the X-Raid-Bot-Token header) and never changes
merits or posts anything.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import website_raids

RECENT_RAIDS = 6
MIN_CAREER_RAIDS = 3  # fewer raids than this and "overall" talk is not fair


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


def _when(raid: dict) -> str:
    stamp = website_raids._timestamp(raid)
    return datetime.fromtimestamp(stamp, tz=timezone.utc).strftime("%Y-%m-%d") if stamp else "?"


def _history(feed: dict) -> dict[str, list[tuple[dict, Line]]]:
    """Lower-cased Roblox name -> that player's raids on Fire's side, newest first."""
    out: dict[str, list[tuple[dict, Line]]] = defaultdict(list)
    raids = [r for r in feed.get("raids") or [] if isinstance(r, dict) and website_raids.fire_side(r) and not r.get("practice")]
    for raid in sorted(raids, key=lambda r: str(r.get("createdAt", "")), reverse=True):
        for line in _fire_lines(raid, feed):
            out[line.name.lower()].append((raid, line))
    return out


def _line_text(raid: dict, line: Line) -> str:
    result = {True: "Fire won", False: "Fire lost", None: "tie"}[line.won]
    return (
        f"{_when(raid)} vs {', '.join(raid.get('defenders') if website_raids.fire_side(raid) == 'Attackers' else raid.get('attackers') or ['?'])}"
        f" ({result}): {line.kills}K/{line.deaths}D (K/D {line.kd:.2f}), score {line.score:g}, "
        f"place {line.place}/{line.side_count} on Fire's side"
    )


def find_names(history: dict, wanted: list[str]) -> list[str]:
    """Roblox names (lower-cased) that match any of the wanted names exactly, else by a unique-ish prefix/substring."""
    wanted = [w.lower().strip().lstrip("@") for w in wanted if w and w.strip()]
    exact = [n for n in history if n in wanted]
    if exact:
        return exact
    loose = []
    for w in wanted:
        if len(w) >= 3:
            loose += [n for n in history if w in n]
    return list(dict.fromkeys(loose))


def player_report(feed: dict, names: list[str]) -> str:
    history = _history(feed)
    table = careers(feed)
    matches = find_names(history, names)
    if not matches:
        return (
            f"No Fire raid on the website lists a player matching {', '.join(names) or 'that name'}. "
            "The Roblox name may differ from the Discord name — ask for their exact Roblox username."
        )
    if len(matches) > 4:
        return "Several Roblox names match: " + ", ".join(matches[:10]) + ". Ask which one."
    blocks = []
    for name in matches:
        entries = history[name]
        c = table.get(name)
        shown = entries[0][1].name
        head = f"{shown}: {len(entries)} Fire raid(s) on record"
        if c and c.raids:
            head += (
                f", K/D {c.kd:.2f}, {c.wins}W-{c.losses}L, top of the raid {c.mvps} time(s), average finish in the "
                f"{round(c.avg_pct * 100)}th percentile (a LOWER percentile is BETTER: 0 = best, 100 = worst); {standing(shown, table)}"
            )
        recent = "\n".join("  - " + _line_text(r, l) for r, l in entries[:RECENT_RAIDS])
        blocks.append(f"{head}\nLatest raids:\n{recent}")
    return "\n\n".join(blocks)


def overview(feed: dict) -> str:
    """Fire's best and worst fighters overall, and the latest raid."""
    table = careers(feed)
    rated = sorted(((c.rating, n, c) for n, c in table.items() if c.raids >= 3), reverse=True)
    raids = sorted(
        (r for r in feed.get("raids") or [] if isinstance(r, dict) and website_raids.fire_side(r)),
        key=lambda r: str(r.get("createdAt", "")),
    )
    parts = [f"{len(raids)} Fire raid(s) on the website."]
    if raids:
        parts.append(f"Latest: {_when(raids[-1])}, {website_raids._title(raids[-1])}.")

    def row(item) -> str:
        _, n, c = item
        return f"{n} ({c.raids} raids, K/D {c.kd:.2f}, {c.wins}W-{c.losses}L)"

    if rated:
        parts.append("Best fighters (3+ raids): " + "; ".join(row(i) for i in rated[:5]))
        parts.append("Weakest fighters (3+ raids): " + "; ".join(row(i) for i in rated[-5:][::-1]))
    return "\n".join(parts)


async def report_for(query: str, member_names: list[str]) -> str:
    """The text the chat tool returns. `member_names` are the Roblox names linked to the member the query matched."""
    if not website_raids.config.RAID_RESULTS_API_URL:
        return "Reading raid results from the website is turned off."
    feed = await website_raids.fetch_feed()
    if feed is None:
        return f"Couldn't read the raid history: {website_raids.last_problem or 'the website is unavailable.'}"
    if not query.strip():
        return overview(feed)
    return player_report(feed, member_names + [query])
