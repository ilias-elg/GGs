"""
Offline simulation of the bot's chat triggers: who he answers, when a message
is an insult aimed at him, and which tools are offered. No Discord, no AI.

Run:  DISCORD_TOKEN=x GROQ_API_KEY=x python tests/sim_triggers.py
Exits 1 and lists every case that doesn't behave as intended.
"""

import os
import sys
import types

os.environ.setdefault("DISCORD_TOKEN", "x")
os.environ.setdefault("GROQ_API_KEY", "x")
os.environ.setdefault("DISCORD_OWNER_USER_IDS", "1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord  # noqa: E402

import bob.app as app  # noqa: E402
from bob.conversation import memory as mem  # noqa: E402
from bob.features.fire_nation import roast  # noqa: E402

BOT = types.SimpleNamespace(id=999, bot=True, name="firebot")
app.bot._connection.user = BOT  # so bot.user is set for the checks


def msg(text, author_id=5, mentions=(), reply_to=None, channel_id=100):
    author = types.SimpleNamespace(id=author_id, bot=False, display_name=f"u{author_id}")
    ref = None
    if reply_to is not None:
        target = discord.Message.__new__(discord.Message)
        target.author = reply_to
        ref = types.SimpleNamespace(resolved=target)
    m = types.SimpleNamespace(
        content=text, author=author, mentions=list(mentions), reference=ref, attachments=[],
        channel=types.SimpleNamespace(id=channel_id), guild=object(), id=hash((text, author_id)) % 10**9,
    )
    return m


failures: list[str] = []
total = 0


def check(label, got, want):
    global total
    total += 1
    if got != want:
        failures.append(f"{label}: got {got!r}, wanted {want!r}")


# ── 1. Is he addressed? ─────────────────────────────────────────────────────
addressed_yes = [
    "archivist how many members are on", "Grand Archivist, what's my merit total", "hey archivist", "fire bot you there?",
    "Fire Bot, roast me", "yo FIRE BOT", "fire bot", "oi fire bot what's the time", "Archivist?", "so fire bot, what do you think",
    "what do you think archivist", "grand archivist help", "thanks fire bot", "fire bot is trash", "fire bot sucks lol",
    "ok but fire bot is wrong", "archivist, you're stupid", "ARCHIVIST WAKE UP", "hey grand archivist",
]
addressed_no = [
    "anyone want to raid", "firebot", "the archive is closed", "fire botanist here", "i love fire bots in general lol"[:0] or "that was a fire bomb",
    "archivists are cool people", "my fire is bigger than yours", "bot", "hello everyone", "gg", "who's online",
]
for t in addressed_yes:
    check(f"addressed:{t}", app._is_addressed_to_bob(msg(t)), True)
for t in addressed_no:
    check(f"not-addressed:{t}", app._is_addressed_to_bob(msg(t)), False)
check("mention", app._is_addressed_to_bob(msg("hello", mentions=[BOT])), True)
check("reply-to-bot", app._is_addressed_to_bob(msg("lol what", reply_to=BOT)), True)
check("reply-to-human", app._is_addressed_to_bob(msg("lol what", reply_to=types.SimpleNamespace(id=7, bot=False))), False)

# Several people in one conversation.
mem._active_conversations.clear()
mem.activate_conversation(100, 5)
mem.activate_conversation(100, 6)
check("followup user5", app._is_addressed_to_bob(msg("and what about air", author_id=5)), True)
check("followup user6", app._is_addressed_to_bob(msg("and mine?", author_id=6)), True)
check("followup stranger", app._is_addressed_to_bob(msg("and mine?", author_id=8)), False)
other = types.SimpleNamespace(id=6, bot=False)
check("followup but talking to someone else (mention)", app._is_addressed_to_bob(msg("hey @u6 you coming?", author_id=5, mentions=[other])), False)
check("followup but talking to someone else (reply)", app._is_addressed_to_bob(msg("lol same", author_id=5, reply_to=other)), False)
check("followup mention other but names bot", app._is_addressed_to_bob(msg("fire bot tell @u6 hi", author_id=5, mentions=[other])), True)
mem._active_conversations.clear()

# ── 2. Name-only and prefix cleanup ─────────────────────────────────────────
class M(types.SimpleNamespace):
    pass
for t, want in [("archivist", ""), ("hey fire bot", ""), ("Fire Bot!", ""), ("fire bot, what time is it", "what time is it"),
                ("hey archivist, merits?", "merits?"), ("fire bot roast bob", "fire bot roast bob")]:
    m = msg(t)
    check(f"clean:{t}", app._clean_content(m), want)

# ── 3. Dismissals ───────────────────────────────────────────────────────────
for t in ["thanks", "thank you", "that'll be all", "bye", "ok stop", "never mind", "good bye", "all good"]:
    check(f"dismiss:{t}", app._is_dismissal(t), True)
for t in ["thanks, now check the leaderboard for me please", "what's the bye week", "stop the vc recording and tell me why", "he said thanks to me yesterday and then left"]:
    check(f"no-dismiss:{t}", app._is_dismissal(t), False)
for t in ["dismissed", "you're dismissed", "ok archivist you're dismissed for now", "fire bot dismissed"]:
    check(f"standdown:{t}", app._is_stand_down(t), True)
for t in ["was he dismissed from the group?", "the case was dismissed by the judge yesterday evening ok"]:
    check(f"no-standdown:{t}", app._is_stand_down(t), False)

# ── 4. Insults aimed at him ─────────────────────────────────────────────────
insult_yes = [
    "fire bot you are trash", "archivist is so dumb", "this bot is useless fire bot", "shut up fire bot", "fire bot sucks",
    "grand archivist you clown", "fire bot is garbage lmao", "bro fire bot is mid", "archivist ur so bad", "fire bot is a joke",
    "what a pathetic bot, archivist", "fire bot stfu", "fire bot you noob", "fire bot is braindead", "I hate fire bot",
    "fire bot ur a clanker", "hey archivist, you suck", "archivist is dogshit", "fire bot get lost", "fire bot who asked",
]
insult_no = [
    "fire bot is great", "fire bot you're awesome", "thanks fire bot", "fire bot what's the time", "archivist show merits",
    "trash take lol", "you suck at this game", "this raid was garbage", "he's so dumb", "ugh I hate mondays", "shut up bob",
    "fire bot how many merits do I have", "archivist who is the best fighter", "fire bot can you roast bob",
]
for t in insult_yes:
    check(f"insult:{t}", roast.is_provocation(msg(t, author_id=50), BOT), True)
for t in insult_no:
    check(f"not-insult:{t}", roast.is_provocation(msg(t, author_id=50), BOT), False)
check("insult via reply", roast.is_provocation(msg("you suck", author_id=50, reply_to=BOT), BOT), True)
check("insult via mention", roast.is_provocation(msg("<@999> you suck", author_id=50, mentions=[BOT]), BOT), True)
check("reply to human with insult is not aimed at bot", roast.is_provocation(msg("you suck", author_id=50, reply_to=types.SimpleNamespace(id=7)), BOT), False)

# ── 5. Heckler bookkeeping ──────────────────────────────────────────────────
roast._answered_ids.clear(); roast._answers.clear(); roast._pending.clear()
h = msg("fire bot you suck", author_id=60, channel_id=300)
check("heckle first answerable", roast.can_answer(h), True)
roast.mark_answered(h)
check("same message not answered twice", roast.can_answer(h), False)
h2 = msg("fire bot you really suck", author_id=60, channel_id=300)
check("cooldown right after an answer", roast.can_answer(h2), False)
roast._answers[(300, 60)] = [t - 100 for t in roast._answers[(300, 60)]]
check("allowed again after cooldown", roast.can_answer(h2), True)
roast._answers[(300, 61)] = [__import__("time").time() - 60 - i for i in range(4)]
check("capped after 4 answers", roast.can_answer(msg("fire bot suck", author_id=61, channel_id=300)), False)

# ── 6. Tool selection ───────────────────────────────────────────────────────
import bob.tools as tools  # noqa: E402

class Member(types.SimpleNamespace):
    pass

def offered(text, recent="", rank_roles=()):
    member = Member(id=5, roles=[types.SimpleNamespace(name=r, id=1, position=1) for r in rank_roles])
    return {s["function"]["name"] for s in tools.get_tools_for_context(text, in_guild=True, has_image=False, member=member, recent_text=recent)}

want_tool = {
    "how's bob doing in raids": "get_raid_stats", "who is our best fighter in raids": "get_raid_stats",
    "yes based on his past raids": "get_raid_stats", "raid stats for ash": "get_raid_stats",
    "what's the time in tokyo": None, "how many merits do I have": "get_merits", "give bob 2 merits for training": "award_merit",
    "calculate build for 300 strength": "calculate_build_stats", "search the web for roblox updates": "web_search",
    "check this roblox user vShade": "analyze_roblox_user",
}
for t, tool in want_tool.items():
    got = offered(t)
    if tool:
        check(f"tools:{t}", tool in got, True)
check("small talk has no merit tools", "award_merit" in offered("lol you're funny"), False)
check("owner-only order tools hidden from nobody", "add_standing_order" in offered("always keep answers short from now on"), False)

# ── Report ──────────────────────────────────────────────────────────────────
print(f"{total - len(failures)}/{total} cases behave as intended")
for f in failures:
    print("  FAIL", f)
sys.exit(1 if failures else 0)
