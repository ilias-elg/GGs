"""
Conversational equivalents of the merit slash commands and the standing-order
controls. Every rank check, DB write, and audit log call goes through
features/fire_nation/merit.py and orders.py — the exact same functions the
slash-command handlers call — so the rules can't drift between the two entry
points.
"""

import re

import asyncpg
import discord

import config
from bob.features.fire_nation import inactivity, merit, orders, website_raids
from bob.features.fire_nation import ranks
from bob.features.fire_nation.ranks import RANK_ORDER, get_rank, rank_at_least

MERIT_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "award_merit",
            "description": (
                "Awards merits to one or more members. Use type 'bonus' for one or more named members, each "
                "receiving the same 0.1-50 amount (Advisor+ only); use 'exam'/'event' (HR+) with a required "
                "host — the person who receives the merit for running it — plus any participant usernames. "
                "A 'training' is recorded exactly like an 'event'. Raid merits are not awarded here: they come only from the website's raid results, which the "
                "officers approve. Exams and events can also have a cohost, who gets an "
                "extra 0.5 on top of their participant merit — list them in usernames too if they took part. "
                "For an 'exam', usernames are the guards and co-host only: never include the people who "
                "passed or took the exam, they earn no merit. Spectators of any exam/event go in spectators, "
                "not usernames: they get 1 merit each, whatever the activity pays."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "merit_type": {"type": "string", "enum": ["exam", "event", "training", "bonus"]},
                    "usernames": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Usernames/display names/IDs of participants to award. For 'bonus', all listed "
                            "members receive the same amount. For 'exam'/'event', these are additional "
                            "participants beyond the host; can be empty if only the host is being credited."
                        ),
                    },
                    "spectators": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional, 'exam'/'event' only: people who spectated. 1 merit each.",
                    },
                    "host": {
                        "type": "string",
                        "description": (
                            "Required for 'exam'/'event' — the username/display name/ID of whoever "
                            "hosted it. Never assume it is the person you are talking to."
                        ),
                    },
                    "cohost": {
                        "type": "string",
                        "description": "Optional, 'exam'/'event' only. Only set it when the user names a co-host.",
                    },
                    "amount": {
                        "type": "number",
                        "description": "Required only for 'bonus' — amount between 0.1 and 50.",
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Required only for 'bonus' — why it is being awarded, in the user's words. "
                            "Ask for it if they gave none; never invent one."
                        ),
                    },
                },
                "required": ["merit_type", "usernames"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_merit",
            "description": "Deducts merits from a member. Advisor and above only. Requires a reason.",
            "parameters": {
                "type": "object",
                "properties": {
                    "username": {"type": "string"},
                    "amount": {"type": "number", "description": "0.1-50"},
                    "reason": {"type": "string"},
                },
                "required": ["username", "amount", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_merits",
            "description": (
                "Reports a member's current and all-time merit totals, or the top-10 leaderboard if no username "
                "is given. The current leaderboard starts over at each reset; the all-time one never does."
            ),
            "parameters": {"type": "object", "properties": {
                "username": {"type": "string"},
                "all_time": {"type": "boolean", "description": "Leaderboard only: true for the all-time one."},
            }},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_raid_stats",
            "description": (
                "Reads the Fire Nation website's raid history (every recorded raid) and reports how a player has done: "
                "raids played, K/D, wins and losses, finish position, how they rank among Fire's fighters, and their "
                "latest raids. Use it for ANY question about how someone performs or has performed in raids, who the "
                "best or worst fighters are, or how the last raid went. Give the Discord name or the exact Roblox "
                "username; leave it empty for the overall best/worst fighters and the latest raid. Never say there are "
                "no raid results without calling this first."
            ),
            "parameters": {"type": "object", "properties": {
                "player": {"type": "string", "description": "Discord name, mention or Roblox username. Empty for an overview."},
            }},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_merit_history",
            "description": "Returns a member's 10 most recent merit awards with proof links. HR and above only.",
            "parameters": {"type": "object", "properties": {"username": {"type": "string"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_recent_merit_actions",
            "description": (
                "Reads the most recent merit ledger entries straight from the database. Use it whenever the "
                "user asks whether something went through, says you made a mistake, or you are unsure what "
                "was actually recorded. HR and above only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "only_mine": {
                        "type": "boolean",
                        "description": "true = only entries authorized by the person you're talking to (the default); false = anyone's.",
                    },
                    "limit": {"type": "integer", "description": "1-15, default 5."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_raid_results",
            "description": (
                "Checks the Fire Nation website for new raid results now and posts approval cards for them in "
                "the owner log channel. Same as /raidcheck. Advisor and above only."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "link_roblox_name",
            "description": (
                "Manages which member a Roblox username on the raid results site belongs to (same as /robloxlink). "
                "action 'set' needs roblox_name and username; 'remove' needs roblox_name; 'list' needs nothing. "
                "HR and above only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set", "remove", "list"]},
                    "roblox_name": {"type": "string", "description": "The Roblox username exactly as the raid site shows it."},
                    "username": {"type": "string", "description": "The Discord member it belongs to ('set' only)."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reset_merit_data",
            "description": (
                "Resets everyone's current merits to 0 after exporting a backup to the owner log channel. The "
                "all-time leaderboard keeps everything. Owner/Fire Lord only. The user is asked to confirm before it runs."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

INACTIVITY_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "inactivity_preview",
            "description": (
                "Lists members who have gained no merits in the last N days (default 30). Read-only. Always run "
                "this first and show the user who it found before warning or removing anyone. Owner/Fire Lord only."
            ),
            "parameters": {"type": "object", "properties": {"days": {"type": "integer", "description": "1-365, default 30"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inactivity_warn",
            "description": (
                "DMs every member who has gained no merits in the last N days a warning and starts a grace period "
                "(default 7 days). Nobody is removed by this. The user is asked to confirm first. Owner/Fire Lord only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "1-365, default 30"},
                    "grace_days": {"type": "integer", "description": "1-60, default 7"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inactivity_status",
            "description": "Shows who has been warned, when each grace period ends, and who is exempt. Owner/Fire Lord only.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inactivity_kick",
            "description": (
                "Removes warned members whose grace period is over and who still earned no merit. Run "
                "inactivity_status first so the user knows who is affected. The user is asked to confirm first. "
                "Owner/Fire Lord only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "The window they were warned with, default 30"},
                    "include_no_dm": {
                        "type": "boolean",
                        "description": "Also remove people whose DMs were closed. Only when the user explicitly says so.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inactivity_cancel",
            "description": "Cancels pending inactivity warnings — one member's if username is given, otherwise everyone's. Owner/Fire Lord only.",
            "parameters": {"type": "object", "properties": {"username": {"type": "string"}}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inactivity_exempt",
            "description": (
                "Protects one or more members from inactivity cleanups (e.g. on a break), or removes that "
                "protection. Put everyone the user names in ONE call. Owner/Fire Lord only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "usernames": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Usernames, display names or IDs of every member to change.",
                    },
                    "exempt": {"type": "boolean", "description": "true = protect (default), false = remove protection"},
                },
                "required": ["usernames"],
            },
        },
    },
]

ORDER_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "add_standing_order",
            "description": (
                "Saves a lasting behaviour rule the user gives you (e.g. 'from now on call Trey Your Majesty', "
                "'never use slang', 'always keep replies short'). Call this whenever the user tells you to "
                "change how you behave going forward — without it the change is NOT remembered. Write the "
                "order as a clear, self-contained instruction to yourself."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "order": {
                        "type": "string",
                        "description": "The rule, as an instruction to yourself, e.g. \"Address Trey as 'Your Majesty'.\"",
                    }
                },
                "required": ["order"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remove_standing_order",
            "description": (
                "Rescinds one standing order by its number (see Standing Orders in your instructions). Use "
                "when the user says to stop following a rule or drop an order."
            ),
            "parameters": {
                "type": "object",
                "properties": {"number": {"type": "integer", "description": "The order's number, starting at 1."}},
                "required": ["number"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_standing_orders",
            "description": "Lists all standing orders currently in force.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clear_standing_orders",
            "description": "Rescinds ALL standing orders. The user is asked to confirm before it runs.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

ACCESS_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "grant_chat_access",
            "description": (
                "Adds a member to your access list, so you will hold conversations with them (and they can use "
                "your voice). Use when the Owner or Fire Lord says to talk to, listen to or answer someone. "
                "Without this call the change is NOT made."
            ),
            "parameters": {
                "type": "object",
                "properties": {"username": {"type": "string", "description": "Username, display name, mention or ID."}},
                "required": ["username"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "revoke_chat_access",
            "description": (
                "Takes a member off your access list, so you stop responding to them. Use when the Owner or "
                "Fire Lord says to stop talking to or ignore someone."
            ),
            "parameters": {
                "type": "object",
                "properties": {"username": {"type": "string", "description": "Username, display name, mention or ID."}},
                "required": ["username"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_chat_access",
            "description": "Lists everyone on your access list — the people you talk to besides the Owner and Fire Lord.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

FIRE_NATION_TOOL_NAMES = frozenset(
    s["function"]["name"] for s in MERIT_SCHEMAS + INACTIVITY_SCHEMAS + ORDER_SCHEMAS + ACCESS_SCHEMAS
)

# ─── Tool selection ───────────────────────────────────────────────────────────
# get_merits is cheap and read-only, so it is always offered in a server.
# Everything else is only offered when the message is plausibly about it.

_MERIT_INTENT = re.compile(
    r"\b(merits?|bonus|award(ed|s)?|points?|deduct|dock|take away|leaderboard|ranking|top \d+"
    r"|raids?|roblox|training|verify|double.?check|went through|go through|did (it|that|you)|mistake|wrong|incorrect|messed up|undo)\b",
    re.IGNORECASE,
)
# Standing orders change Bob's behaviour for everyone, so only the Owner and
# Fire Lord are ever offered the tools that change them. The same goes for
# deciding who Bob talks to.
_ORDER_MIN_RANK = RANK_ORDER["second"]
_INACTIVITY_INTENT = re.compile(
    r"\b(inactiv\w*|kick(ed|ing)?|purge|prune|clear out|clean ?up|warn(ing|ed)?|grace|exempt|haven.?t (gained|earned)"
    r"|no merits|without merits|dead weight)\b",
    re.IGNORECASE,
)
_ACCESS_INTENT = re.compile(
    r"\b(access|talk(ing)? (to|with)|speak(ing)? (to|with)|listen(ing)? to|respond(ing)? to|repl(y|ying) to"
    r"|answer(ing)?|ignor(e|ing)|allow(ed)?|whitelist)\b",
    re.IGNORECASE,
)


_RAID_STATS_INTENT = re.compile(
    r"\b(raids?|raiding|k/?d|kills?|deaths?|stats?|performance|performing|perform|fighter|fighting|score|doing|"
    r"best|worst|good|bad|carry|carries|dogshit|trash|mvp|leaderboard)\b",
    re.IGNORECASE,
)


def get_fire_nation_schemas(text: str, member, offer_all: bool = False) -> list[dict]:
    rank = RANK_ORDER[get_rank(member)] if member else 0
    schemas = [s for s in MERIT_SCHEMAS if s["function"]["name"] == "get_merits"]
    if offer_all or _MERIT_INTENT.search(text):
        schemas = list(MERIT_SCHEMAS)
    if offer_all or (_RAID_STATS_INTENT.search(text) and "raid" in text.lower()) or "raid stats" in text.lower():
        schemas += [x for x in MERIT_SCHEMAS if x["function"]["name"] == "get_raid_stats" and x not in schemas]
    if rank >= _ORDER_MIN_RANK and (
        offer_all or orders.ORDER_INTENT.search(text) or orders.ORDER_LIST_INTENT.search(text)
    ):
        schemas += ORDER_SCHEMAS
    if rank >= _ORDER_MIN_RANK and (offer_all or _INACTIVITY_INTENT.search(text)):
        schemas += INACTIVITY_SCHEMAS
    if rank >= _ORDER_MIN_RANK and (offer_all or _ACCESS_INTENT.search(text)):
        schemas += ACCESS_SCHEMAS
    return schemas


# ─── Member resolution ────────────────────────────────────────────────────────


def find_member(guild: discord.Guild, query: str) -> discord.Member | str:
    """
    Resolve a member by mention, ID, username or display name. Returns the
    member, or an explanatory string. An abbreviation that matches several
    people is reported as ambiguous instead of guessing, so nobody gets
    merits meant for someone else.
    """
    query = query.strip().lstrip("@")
    mention = re.fullmatch(r"<@!?(\d+)>", query)
    if mention or query.isdigit():
        member = guild.get_member(int(mention.group(1) if mention else query))
        return member or f'I could not locate a member matching "{query}".'

    norm = query.lower()

    def names(m: discord.Member) -> list[str]:
        return [n.lower() for n in (m.name, m.global_name, m.display_name) if n]

    exact = [m for m in guild.members if norm in names(m)]
    if len(exact) == 1:
        return exact[0]
    candidates = exact or [m for m in guild.members if any(n.startswith(norm) for n in names(m))]
    if not candidates:
        return f'I could not locate a member matching "{query}".'
    if len(candidates) == 1:
        return candidates[0]
    shown = ", ".join(f"{m}" + (f" ({m.nick})" if m.nick else "") for m in candidates[:5])
    more = f", and {len(candidates) - 5} more" if len(candidates) > 5 else ""
    return f'I found multiple members matching "{query}" — did you mean: {shown}{more}? Be more specific.'


def _resolve_all(guild: discord.Guild, usernames: list) -> tuple[list[discord.Member], list[str], str | None]:
    """Returns (found, not_found_names, ambiguity_error)."""
    found: list[discord.Member] = []
    not_found: list[str] = []
    for username in usernames:
        result = find_member(guild, str(username))
        if isinstance(result, str):
            if result.startswith("I found multiple"):
                return [], [], result
            not_found.append(str(username))
        elif all(m.id != result.id for m in found):
            found.append(result)
    return found, not_found, None


def _not_found_note(not_found: list[str]) -> str:
    return f" ({len(not_found)} not found: {', '.join(not_found)} — skipped)" if not_found else ""


# ─── Handlers ─────────────────────────────────────────────────────────────────


async def _award_merit(args: dict, message: discord.Message, bot, actor_rank: str) -> str:
    guild, actor = message.guild, message.author
    merit_type = str(args.get("merit_type", "")).lower()
    if merit_type == "training":
        merit_type = "event"  # same rules as the /addmerit training command
    usernames = args.get("usernames") if isinstance(args.get("usernames"), list) else []
    merit.assert_can_award(actor_rank, merit_type)

    if merit_type == "bonus":
        if not usernames:
            raise merit.MeritError("I need at least one member to award.")
        amount = float(args.get("amount") or 0)
        merit.assert_valid_amount(amount)
        reason = " ".join(str(args.get("reason") or "").split())[:300]
        if not reason:
            raise merit.MeritError("I need a reason for the bonus.")
        recipients, not_found, ambiguous = _resolve_all(guild, usernames)
        if ambiguous:
            raise merit.MeritError(ambiguous)
        if not recipients:
            raise merit.MeritError("I could not locate any of the members named. Nothing was recorded.")
        for m in recipients:
            merit.assert_not_protected_owner(actor_rank, m.id)

        await merit.record_award(guild.id, recipients, amount, f"Bonus: {reason}", actor)
        await merit.audit_award(bot, [(m, amount) for m in recipients], "Bonus", actor, reason=reason)
        return (
            f"Recorded **+{merit.fmt_amount(amount)}** Bonus merit{merit.plural(amount)} for "
            f"**{len(recipients)}** member{'' if len(recipients) == 1 else 's'}"
            f"{_not_found_note(not_found)} — logged for owners."
        )

    if merit_type == "raid":
        raise merit.MeritError(
            "Raid merits aren't given by hand any more — they come from the website's raid results, "
            "as an approval card in the owner log channel."
        )

    # exam / event — host is required and is the one credited
    host_query = str(args.get("host") or "").strip()
    if not host_query:
        raise merit.MeritError("I need a host for that award — that's who receives the merit.")
    host = find_member(guild, host_query)
    if isinstance(host, str):
        raise merit.MeritError(host)
    cohost = None
    cohost_query = str(args.get("cohost") or "").strip()
    if cohost_query:
        cohost = find_member(guild, cohost_query)
        if isinstance(cohost, str):
            raise merit.MeritError(f"Co-host: {cohost}")

    recipients, not_found, ambiguous = _resolve_all(guild, usernames)
    if ambiguous:
        raise merit.MeritError(ambiguous)
    spectator_names = args.get("spectators") if isinstance(args.get("spectators"), list) else []
    watchers, spectators_not_found, ambiguous = _resolve_all(guild, spectator_names)
    if ambiguous:
        raise merit.MeritError(ambiguous)
    not_found = [*not_found, *spectators_not_found]
    # Listed as a participant too, or the host: they get the participant amount.
    taking_part = {m.id for m in recipients} | {host.id}
    watchers = [m for m in watchers if m.id not in taking_part]
    if cohost and (cohost.id == host.id or merit_type not in merit.COHOST_MERIT_TYPES):
        cohost = None
    if all(m.id != host.id for m in recipients):
        recipients.append(host)
    for m in [*recipients, *watchers, *([cohost] if cohost else [])]:
        merit.assert_not_protected_owner(actor_rank, m.id)

    amount = merit.fixed_merit_amount(merit_type)
    label = merit_type.capitalize()
    awards = [(m, amount) for m in recipients] + [(m, merit.SPECTATOR_AMOUNT) for m in watchers]
    # The co-host bonus is extra: it stacks with the participant merit they
    # get from being listed among the participants.
    if cohost:
        awards.append((cohost, merit.COHOST_BONUS_AMOUNT))
    await merit.record_awards(guild.id, awards, f"{label} (conversational)", actor)
    await merit.audit_award(
        bot, awards, label, actor, host=host, cohost=cohost, spectators=frozenset(m.id for m in watchers)
    )
    cohost_note = ""
    if cohost:
        listed = any(m.id == cohost.id for m in recipients)
        cohost_note = (
            f" Co-host {cohost} received a **+{merit.fmt_amount(merit.COHOST_BONUS_AMOUNT)}** bonus"
            + ("." if listed else " only — they weren't listed as a participant.")
        )
    return (
        f"Recorded **+{merit.fmt_amount(amount)}** {merit_type} merit{merit.plural(amount)} for "
        f"**{len(recipients)}** member{'' if len(recipients) == 1 else 's'} (Host: {host})"
        f"{_not_found_note(not_found)} — logged for owners.{cohost_note}"
        + (
            f" Plus **+{merit.fmt_amount(merit.SPECTATOR_AMOUNT)}** each for **{len(watchers)}** "
            f"spectator{'' if len(watchers) == 1 else 's'}."
            if watchers else ""
        )
    )


async def _remove_merit(args: dict, message: discord.Message, bot, actor_rank: str) -> str:
    merit.assert_can_remove(actor_rank)
    target = find_member(message.guild, str(args.get("username", "")))
    if isinstance(target, str):
        raise merit.MeritError(target)
    amount = float(args.get("amount") or 0)
    merit.assert_valid_amount(amount)
    reason = str(args.get("reason") or "").strip()
    if not reason:
        raise merit.MeritError("I need a reason for the removal.")
    merit.assert_not_protected_owner(actor_rank, target.id)

    await merit.record_removal(message.guild.id, target, amount, reason, message.author)
    await merit.audit_removal(bot, target, amount, reason, message.author)
    return f"Recorded **-{merit.fmt_amount(amount)}** merit{merit.plural(amount)} for {target} — logged for owners."


async def _get_merits(args: dict, message: discord.Message) -> str:
    username = str(args.get("username") or "").strip()
    if username:
        target = find_member(message.guild, username)
        if isinstance(target, str):
            raise merit.MeritError(target)
        total = await merit.get_member_total(target.id)
        all_time = await merit.get_member_total(target.id, all_time=True)
        return (
            f"{target} currently has **{merit.fmt_amount(total)}** merits "
            f"(**{merit.fmt_amount(all_time)}** all-time)."
        )
    all_time = args.get("all_time") is True
    leaderboard = await merit.get_leaderboard(10, all_time=all_time)
    if not leaderboard:
        return "No merits have been recorded yet." if all_time else "Nobody has earned merits since the last reset."
    lines = "\n".join(
        f"{i}. {e['member_tag']} — {merit.fmt_amount(e['total'])}" for i, e in enumerate(leaderboard, start=1)
    )
    return f"Top personnel by {'all-time' if all_time else 'current'} merits:\n{lines}"


async def _get_merit_history(args: dict, message: discord.Message, actor_rank: str) -> str:
    merit.assert_can_view_history(actor_rank)
    username = str(args.get("username") or "").strip()
    target = message.author
    if username:
        target = find_member(message.guild, username)
        if isinstance(target, str):
            raise merit.MeritError(target)
    history = await merit.get_member_history(target.id)
    if not history:
        return f"No merit history found for {target}."
    # Matches the tool description ("10 most recent") — /merithistory pages
    # through the full list.
    recent = history[:10]
    more = (
        f"\n…and {len(history) - len(recent)} older entries — use /merithistory for the full list."
        if len(history) > len(recent)
        else ""
    )
    lines = "\n".join(
        f"• {'+' if a['amount'] > 0 else ''}{merit.fmt_amount(a['amount'])} — {a['proof_url']}" for a in recent
    )
    return f"Most recent merit history for {target} ({len(history)} total):\n{lines}{more}"


async def _verify_recent(args: dict, message: discord.Message, actor_rank: str) -> str:
    merit.assert_can_view_history(actor_rank)
    try:
        limit = min(15, max(1, int(args.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    only_mine = args.get("only_mine") is not False
    rows = await merit.get_recent_actions(limit, message.author.id if only_mine else None)
    mine = " authorized by you" if only_mine else ""
    if not rows:
        return f"The ledger shows no merit entries{mine} — so nothing was recorded."
    lines = "\n".join(
        f"• {'+' if r['amount'] > 0 else ''}{merit.fmt_amount(r['amount'])} → {r['member_tag']} — "
        f"{r['proof_url']} (by {r['awarded_by_tag']}, <t:{r['created_at']}:R>)"
        for r in rows
    )
    noun = "entry" if len(rows) == 1 else "entries"
    return f"Latest {len(rows)} ledger {noun}{mine}, straight from the database:\n{lines}"


def _names(members: list[discord.Member], limit: int = 40) -> str:
    text = ", ".join(f"{m.display_name} ({m})" for m in members[:limit])
    return text + (f" …and {len(members) - limit} more" if len(members) > limit else "")


def _int(args: dict, key: str, default: int, low: int, high: int) -> int:
    try:
        value = int(args.get(key) or default)
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


async def _get_raid_stats(args: dict, message: discord.Message) -> str:
    from bob.features.fire_nation import raid_stats

    query = str(args.get("player", "") or "").strip()
    roblox_names: list[str] = []
    if query:
        member = find_member(message.guild, query)
        if isinstance(member, discord.Member):
            links = await website_raids.get_links()
            roblox_names = [n for n, member_id in links.items() if member_id == member.id]
            roblox_names += [w for w in (member.nick, member.global_name, member.name) if w]
    return await raid_stats.report_for(query, roblox_names)


async def _check_raid_results(bot, actor_rank: str) -> str:
    merit.assert_can_award(actor_rank, "raid")
    if not config.RAID_RESULTS_API_URL:
        return "Reading raid results from the website is turned off."
    posted = await website_raids.check_for_new_raids(bot)
    return (
        f"Posted {posted} new raid card{'' if posted == 1 else 's'} in the owner log channel for approval."
        if posted else "No new raids on the website."
    )


async def _link_roblox_name(args: dict, message: discord.Message) -> str:
    if not rank_at_least(message.author, "hr"):
        raise merit.MeritError("Access Denied — HR and above only.")
    action = str(args.get("action", "")).lower()
    name = str(args.get("roblox_name") or "").strip()
    if action == "list":
        links = await website_raids.get_links()
        if not links:
            return "No links yet — Roblox names are matched to Discord names automatically."
        return "\n".join(f"{n} -> <@{m}>" for n, m in sorted(links.items()))
    if not name:
        raise merit.MeritError("I need the Roblox username.")
    if action == "remove":
        return "Removed." if await website_raids.remove_link(name) else "That Roblox name wasn't linked."
    if action == "set":
        target = find_member(message.guild, str(args.get("username", "")))
        if isinstance(target, str):
            raise merit.MeritError(target)
        if target.bot:
            raise merit.MeritError("Bots don't earn merits.")
        await website_raids.set_link(name, target.id, message.author.id)
        return f"Linked — raid results for {name} now go to {target}."
    raise merit.MeritError("action must be set, remove or list.")


async def _inactivity(name: str, args: dict, message: discord.Message, bot) -> str:
    if not ranks.can_manage(message.author):
        raise merit.MeritError("Only the Owner or Fire Lord can manage inactive members.")
    guild, actor = message.guild, message.author
    if name == "inactivity_preview":
        days = _int(args, "days", inactivity.DEFAULT_DAYS, 1, 365)
        members = await inactivity.find_inactive(guild, days)
        return (
            f"{len(members)} member(s) have gained no merits in the last {days} days "
            f"(bots, rank holders, the exempt list and recent joiners are left out): {_names(members) or 'none'}"
        )
    if name == "inactivity_warn":
        days = _int(args, "days", inactivity.DEFAULT_DAYS, 1, 365)
        grace = _int(args, "grace_days", inactivity.DEFAULT_GRACE_DAYS, 1, 60)
        members = await inactivity.find_inactive(guild, days)
        if not members:
            return f"Nobody has gone {days} days without a merit. Nobody was warned."
        delivered, failed = await inactivity.warn_members(guild, members, days, grace, actor)
        await inactivity.audit(bot, "Inactivity warnings sent", delivered + failed, actor, f"Grace period {grace} days.")
        text = f"Warned {len(delivered)} member(s) by DM; they have {grace} days to earn a merit."
        if failed:
            text += (
                f" {len(failed)} have DMs closed, so they were not properly warned and won't be removed "
                f"unless include_no_dm is used: {_names(failed)}"
            )
        return text
    if name == "inactivity_status":
        rows = await inactivity.pending_warnings(guild.id)
        exempt = await inactivity.list_exempt(guild.id)
        lines = [
            f"<@{r['member_id']}> ends <t:{int(r['deadline'].timestamp())}:R>" + ("" if r["dm_delivered"] else " (DM not delivered)")
            for r in rows[:40]
        ]
        return (
            f"{len(rows)} pending warning(s): " + ("; ".join(lines) or "none")
            + ". Exempt: " + (" ".join(f"<@{i}>" for i in exempt) or "nobody")
        )
    if name == "inactivity_kick":
        days = _int(args, "days", inactivity.DEFAULT_DAYS, 1, 365)
        due, skipped = await inactivity.due_for_removal(guild, include_undelivered=bool(args.get("include_no_dm")))
        notes = (
            f" Cleared as redeemed: {len(skipped['redeemed'])}. Still in grace period: {len(skipped['still_waiting'])}. "
            f"Skipped, never got the DM: {len(skipped['no_dm'])}."
        )
        if not due:
            return "Nobody is due for removal." + notes
        removed, failed, no_dm = await inactivity.remove_members(guild, due, actor, days)
        await inactivity.audit(bot, "Inactive members removed", removed, actor)
        text = (
            f"Removed {len(removed)} inactive member(s): {_names(removed)}. Each was DMed how to get back in "
            "(DM an HR member)." + (f" Couldn't DM: {_names(no_dm)}." if no_dm else "") + notes
        )
        if failed:
            text += " Could not remove: " + "; ".join(f"{m} ({why})" for m, why in failed)
        return text
    if name == "inactivity_cancel":
        query = str(args.get("username") or "").strip()
        target = None
        if query:
            target = find_member(guild, query)
            if isinstance(target, str):
                raise merit.MeritError(target)
        count = await inactivity.clear_warnings(guild.id, target.id if target else None)
        return f"Cancelled {count} pending warning(s)."
    if name == "inactivity_exempt":
        names = args.get("usernames")
        if not isinstance(names, list):
            names = [args.get("usernames") or args.get("username") or ""]
        targets, not_found, ambiguous = _resolve_all(guild, [str(n) for n in names if str(n).strip()])
        if ambiguous:
            raise merit.MeritError(ambiguous)
        if not targets:
            raise merit.MeritError("I could not locate any of the members named. Nothing was changed.")
        exempt = args.get("exempt") is not False
        changed = []
        for target in targets:
            if await inactivity.set_exempt(guild.id, target.id, exempt, actor.id):
                changed.append(target)
            if exempt:
                await inactivity.clear_warnings(guild.id, target.id)
        verb = "now exempt from" if exempt else "no longer exempt from"
        text = f"{_names(targets)} {'is' if len(targets) == 1 else 'are'} {verb} inactivity cleanups."
        if len(changed) < len(targets):
            text += f" ({len(targets) - len(changed)} already were.)"
        return text + _not_found_note(not_found)
    raise merit.MeritError(f"Unknown tool {name}")


async def _reset_merit_data(message: discord.Message, bot, actor_rank: str) -> str:
    merit.assert_can_manage_data(actor_rank)
    entries = await merit.reset_all_data(message.guild.id)
    await merit.audit_reset(bot, entries, message.author)
    return (
        "The current leaderboard has been reset — the all-time leaderboard is unchanged. "
        "A backup of the current one was logged to the owner channel first."
    )


def _order_change(actor_rank: str, change) -> dict:
    if actor_rank not in ("owner", "second"):
        return {"error": "Only the Owner or Fire Lord can change standing orders."}
    ok, text = change()
    return {"success": True, "result": text} if ok else {"error": text}


def access_list_text(guild: discord.Guild) -> str:
    if not ranks.access_ids:
        return "Nobody is on the access list — I only talk to the Owner and Fire Lord."
    lines = "\n".join(
        f"• <@{user_id}>" + (f" ({member})" if (member := guild.get_member(user_id)) else "")
        for user_id in sorted(ranks.access_ids)
    )
    return f"On the access list ({len(ranks.access_ids)}):\n{lines}"


def change_access(actor: discord.abc.User, target: discord.Member, grant: bool) -> dict:
    """Shared by the chat tools and /access. Returns {"success", "result"} or {"error"}."""
    if not ranks.can_manage(actor):
        return {"error": "Only the Owner or Fire Lord can change who I talk to."}
    if target.bot:
        return {"error": "Bots can't be put on the access list."}
    if ranks.can_manage(target):
        return {"error": f"{target} is the Owner or Fire Lord — they always have access."}
    try:
        changed = ranks.grant_access(target.id) if grant else ranks.revoke_access(target.id)
    except OSError as e:
        return {"error": f"I couldn't save the access list ({e}). Nothing changed."}
    if grant:
        text = f"{target} is now on the access list — I'll talk to them." if changed else f"{target} already has access."
    else:
        text = f"{target} is off the access list — I'll stop responding to them." if changed else f"{target} wasn't on the access list."
    return {"success": True, "result": text}


async def execute_fire_nation_tool(name: str, args: dict, ctx: dict) -> dict:
    """Returns {"success": True, "result": text}, or {"error": reason} when nothing was done."""
    message: discord.Message = ctx["message"]
    if not message.guild:
        return {"error": "That only works inside a server."}
    actor_rank = get_rank(message.author)

    if name == "list_chat_access":
        if not ranks.can_manage(message.author):
            return {"error": "Only the Owner or Fire Lord can see the access list."}
        return {"success": True, "result": access_list_text(message.guild)}
    if name in ("grant_chat_access", "revoke_chat_access"):
        target = find_member(message.guild, str(args.get("username", "")))
        if isinstance(target, str):
            return {"error": f"Nothing was changed. {target}"}
        return change_access(message.author, target, name == "grant_chat_access")

    if name == "list_standing_orders":
        return {"success": True, "result": orders.format_order_list()}
    if name == "add_standing_order":
        return _order_change(actor_rank, lambda: orders.add_order(str(args.get("order", "")), str(message.author)))
    if name == "remove_standing_order":
        try:
            number = int(args.get("number"))
        except (TypeError, ValueError):
            return {"error": "I need the number of the order to remove."}
        return _order_change(actor_rank, lambda: orders.remove_order(number))
    if name == "clear_standing_orders":
        return _order_change(actor_rank, orders.clear_orders)

    try:
        if name == "award_merit":
            text = await _award_merit(args, message, ctx["bot"], actor_rank)
        elif name == "remove_merit":
            text = await _remove_merit(args, message, ctx["bot"], actor_rank)
        elif name == "get_merits":
            text = await _get_merits(args, message)
        elif name == "get_merit_history":
            text = await _get_merit_history(args, message, actor_rank)
        elif name == "verify_recent_merit_actions":
            text = await _verify_recent(args, message, actor_rank)
        elif name == "get_raid_stats":
            text = await _get_raid_stats(args, message)
        elif name == "check_raid_results":
            text = await _check_raid_results(ctx["bot"], actor_rank)
        elif name == "link_roblox_name":
            text = await _link_roblox_name(args, message)
        elif name.startswith("inactivity_"):
            text = await _inactivity(name, args, message, ctx["bot"])
        elif name == "reset_merit_data":
            text = await _reset_merit_data(message, ctx["bot"], actor_rank)
        else:
            return {"error": f"Unknown Fire Nation tool: {name}"}
    except merit.MeritError as e:
        return {"error": f"Nothing was done. {e}"}
    except (TypeError, ValueError) as e:
        return {"error": f"Nothing was done — bad arguments: {e}"}
    except discord.DiscordException as e:
        return {"error": f"Discord refused that ({str(e)[:150]}). I can't confirm it went through."}
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as e:
        return {"error": (
            f"The merit database failed ({str(e)[:150]}). I can't confirm whether it went through — "
            "verify before trying again, so nothing gets doubled."
        )}
    return {"success": True, "result": text}
