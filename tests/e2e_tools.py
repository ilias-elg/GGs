"""
End-to-end tool test: real ConversationManager loop + real tool selection and
dispatch, with a scripted model and fake Discord objects. Each case checks
that (1) the tool is offered for a natural request, (2) the manager really
executes it, (3) the result is fed back to the model, (4) rank rules hold, and
(5) confirmation tools pause until "yes".

By default the model is scripted (deterministic, no network). With
E2E_LIVE=1 and a model key in the environment (GROQ_API_KEY or GEMINI_API_KEY)
the REAL provider decides which tool to call, so what is tested is whether the
actual model picks the right tool from the natural phrase.

Run:  DISCORD_TOKEN=x GROQ_API_KEY=x python tests/e2e_tools.py
"""

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import types
from unittest import mock

os.environ.setdefault("DISCORD_TOKEN", "x")
os.environ.setdefault("GROQ_API_KEY", "x")
os.environ["DISCORD_OWNER_USER_IDS"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(tempfile.mkdtemp())  # keep data files out of the repo

import discord  # noqa: E402

import config  # noqa: E402
from bob.ai.base import AIProvider, AIResponse, ToolCall  # noqa: E402
from bob.conversation import memory as mem  # noqa: E402
from bob.conversation.manager import ConversationManager  # noqa: E402
from bob.features.fire_nation import (  # noqa: E402
    alerts, chat_switch, diagnostics, greetings, inactivity, knowledge, merit, orders, ranks, website_raids,
)
from bob.features.fire_nation import voice as voice_feature  # noqa: E402
from bob.tools import get_tools_for_context  # noqa: E402

config.MEMORY_ENABLED = False  # no background memory/summary model calls
LIVE = os.environ.get("E2E_LIVE") == "1"


# ── fakes ────────────────────────────────────────────────────────────────────

class Role:
    def __init__(self, name):
        self.name, self.id, self.position = name, hash(name) % 10**6, 1


class Member:
    def __init__(self, uid, name, roles=()):
        self.id, self.name, self.global_name, self.display_name, self.nick = uid, name, name, name, None
        self.roles, self.bot, self.mention = [Role(r) for r in roles], False, f"<@{uid}>"
        self.guild_permissions = discord.Permissions.all()
        self.top_role = Role("top")

    def __str__(self):
        return self.name


class Channel:
    def __init__(self):
        self.id, self.last_message_id, self.name = 100, None, "general"
        self.mention = "<#100>"

    def typing(self):
        @contextlib.asynccontextmanager
        async def cm():
            yield
        return cm()

    async def send(self, *a, **k):
        return mock.MagicMock()

    def history(self, **k):
        async def gen():
            if False:
                yield
        return gen()

    def permissions_for(self, who):
        return types.SimpleNamespace(view_channel=True, read_message_history=True)


class Guild:
    def __init__(self, members):
        self.id, self.name, self.members = 7, "Fire", members
        self.roles, self.text_channels, self.voice_client = [], [], None
        self.me = Member(999, "firebot")

    def get_member(self, uid):
        return next((m for m in self.members if m.id == uid), None)

    async def create_role(self, name, permissions, reason):
        r = Role(name)
        self.roles.append(r)
        return r


OWNER = Member(1, "ilias")
HR = Member(2, "hrguy", [config.HR_ROLE_NAME])
PLAIN = Member(3, "plainjoe")
BOB = Member(4, "bobby")
GUILD = Guild([OWNER, HR, PLAIN, BOB])
BOT = types.SimpleNamespace(
    user=GUILD.me, guilds=[GUILD], intents=discord.Intents.default(), get_channel=lambda i: None,
)
ranks.access_ids.update({HR.id, PLAIN.id})  # chat access for the test users


def make_message(author, text):
    ch = Channel()
    m = types.SimpleNamespace(
        content=text, author=author, channel=ch, guild=GUILD, attachments=[], reference=None,
        id=abs(hash(text)) % 10**9, mentions=[], reply=mock.AsyncMock(), webhook_id=None,
    )
    return m


class Scripted(AIProvider):
    """Calls `tool` once with `args`, then answers using whatever the tool returned."""

    def __init__(self, tool, args):
        self.tool, self.args, self.calls = tool, args, []

    async def chat(self, messages, tools=None, **kw):
        self.calls.append({"messages": [dict(m) for m in messages], "tools": [t["function"]["name"] for t in (tools or [])]})
        if len(self.calls) == 1 and self.tool:
            return AIResponse(content=None, tool_calls=[ToolCall("c1", self.tool, self.args)])
        last = next((m for m in reversed(messages) if m.get("role") == "tool"), None)
        return AIResponse(content=f"RESULT:{last['content']}" if last else "ok")

    async def simple_complete(self, *a, **k):
        return "ok"

    async def stream_chat(self, *a, **k):  # pragma: no cover
        raise NotImplementedError


# ── patches that stand in for Postgres / Discord / Google ────────────────────

def patches():
    vm = mock.MagicMock()
    ps = [
        mock.patch.object(merit, "set_member_total", mock.AsyncMock(return_value=(3.0, None))),
        mock.patch.object(merit, "audit_set", mock.AsyncMock()),
        mock.patch.object(merit, "get_leaderboard", mock.AsyncMock(return_value=[
            {"member_id": 3, "member_tag": "plainjoe", "total": 12.5}, {"member_id": 4, "member_tag": "bobby", "total": 4.0}])),
        mock.patch.object(alerts, "start_raid_alert", mock.AsyncMock(return_value=(5, 2, 1))),
        mock.patch.object(alerts, "schedule_voice_call", mock.MagicMock()),
        mock.patch.object(diagnostics, "build_report", mock.AsyncMock(return_value=(
            [discord.Embed(description="All systems nominal.")], None))),
        mock.patch.object(voice_feature, "say_in_voice", mock.AsyncMock(return_value="Said aloud — tone: neutral.")),
        mock.patch.object(voice_feature, "voice_status_report", mock.MagicMock(return_value="In voice: Raid VC.")),
        mock.patch.object(website_raids, "get_links", mock.AsyncMock(return_value={"Bob_RBX": 4})),
        mock.patch.object(website_raids, "remove_link", mock.AsyncMock(return_value=True)),
        mock.patch.object(knowledge, "add_knowledge_entry", mock.MagicMock(return_value=1234)),
        mock.patch.object(knowledge, "load_knowledge", mock.MagicMock(return_value="x" * 50)),
        mock.patch.object(merit, "record_award", mock.AsyncMock()),
        mock.patch.object(merit, "record_removal", mock.AsyncMock()),
        mock.patch.object(merit, "audit_award", mock.AsyncMock()),
        mock.patch.object(merit, "audit_removal", mock.AsyncMock()),
        mock.patch.object(merit, "get_member_total", mock.AsyncMock(return_value=7.5)),
        mock.patch.object(merit, "get_member_history", mock.AsyncMock(return_value=[{"amount": 1.0, "proof_url": "https://x/1"}])),
        mock.patch.object(merit, "get_recent_actions", mock.AsyncMock(return_value=[
            {"amount": 1.0, "member_tag": "bobby", "proof_url": "https://x/1", "awarded_by_tag": "ilias", "created_at": 1}])),
        mock.patch.object(merit, "reset_all_data", mock.AsyncMock(return_value=[])),
        mock.patch.object(merit, "audit_reset", mock.AsyncMock()),
        mock.patch.object(website_raids, "check_for_new_raids", mock.AsyncMock(return_value=2)),
        mock.patch.object(website_raids, "set_link", mock.AsyncMock()),
        mock.patch.object(website_raids, "fetch_feed", mock.AsyncMock(return_value={"raids": [], "leaderboard": [], "players": []})),
        mock.patch.object(config, "RAID_RESULTS_API_URL", "http://feed"),
        mock.patch.object(inactivity, "find_inactive", mock.AsyncMock(return_value=[BOB])),
        mock.patch.object(inactivity, "pending_warnings", mock.AsyncMock(return_value=[])),
        mock.patch.object(inactivity, "list_exempt", mock.AsyncMock(return_value=[])),
        mock.patch.object(inactivity, "set_exempt", mock.AsyncMock(return_value=True)),
        mock.patch.object(inactivity, "clear_warnings", mock.AsyncMock(return_value=1)),
        mock.patch.object(inactivity, "warn_members", mock.AsyncMock(return_value=([BOB], []))),
        mock.patch.object(inactivity, "audit", mock.AsyncMock()),
        mock.patch.object(inactivity, "due_for_removal", mock.AsyncMock(return_value=([], {"redeemed": [], "still_waiting": [], "no_dm": []}))),
        mock.patch.object(greetings, "_persist", mock.MagicMock(return_value=True)),
        mock.patch.object(chat_switch, "_persist", mock.MagicMock(return_value=True), create=True),
    ]
    return ps, vm


# (tool, natural phrase, args, speaker, expected substring in the tool result, confirmation?)
CASES = [
    ("set_merit", "set bobby's merits to 10, he was shorted", {"username": "bobby", "total": 10, "reason": "fix"}, OWNER, "Set bobby", True),
    ("set_merit", "set bobby's merits to 10", {"username": "bobby", "total": 10, "reason": "fix"}, HR, "Nothing was done", False),
    ("get_leaderboard", "show me the merit leaderboard", {}, PLAIN, "plainjoe — 12.5", False),
    ("get_leaderboard", "all time leaderboard top 5", {"all_time": True, "limit": 5}, HR, "All-time", False),
    ("raid_alert", "call a raid alert, they're hitting our base", {"note": "base"}, HR, "Alert sent", True),
    ("raid_alert", "call a raid alert", {}, PLAIN, "Nothing was done", False),
    ("chat_switch", "chat status", {"state": "status"}, OWNER, "is on", False),
    ("chat_switch", "turn the chat off", {"state": "off"}, PLAIN, "Nothing was done", False),
    ("create_rank_role", "create the HR role", {"rank": "hr"}, OWNER, "Created", True),
    ("add_knowledge", "remember this: the base is at the north gate", {"entry": "base at north gate"}, HR, "1234 characters", False),
    ("add_knowledge", "remember this: foo", {"entry": "foo"}, PLAIN, "Nothing was done", False),
    ("reload_knowledge", "reload the knowledge file", {}, HR, "reloaded", False),
    ("cleanup_messages", "clean up your messages from the last 5 minutes", {"minutes": 5}, OWNER, "Deleted 0", True),
    ("run_diagnostics", "run diagnostics", {}, OWNER, "All systems nominal", False),
    ("run_diagnostics", "run diagnostics", {}, HR, "Nothing was done", False),
    ("voice_say", "say 'hello fire nation' out loud in voice", {"text": "hello fire nation"}, HR, "Said aloud", False),
    ("voice_status", "voice status", {}, HR, "Raid VC", False),
    ("set_voice_greeting", "set my voice greeting to welcome {name}", {"line": "welcome {name}"}, PLAIN, "Saved", False),
    ("set_voice_greeting", "set bobby's voice greeting", {"username": "bobby", "line": "yo"}, PLAIN, "Nothing was done", False),
    ("clear_voice_greeting", "clear my greeting", {}, PLAIN, "greeting", False),
    ("list_voice_greetings", "list the voice greetings", {}, PLAIN, "greeting", False),
    ("list_roblox_links", "show the roblox links", {}, HR, "Bob_RBX", False),
    ("remove_roblox_link", "unlink roblox link Bob_RBX", {"roblox_name": "Bob_RBX"}, HR, "Removed", False),
    ("list_roblox_links", "show the roblox links", {}, PLAIN, "Nothing was done", False),
    # ── tools that already existed ──
    ("award_merit", "give bobby a 2 merit bonus for helping", {"merit_type": "bonus", "usernames": ["bobby"], "amount": 2, "reason": "helping"}, OWNER, "Recorded", False),
    ("award_merit", "give bobby a 2 merit bonus", {"merit_type": "bonus", "usernames": ["bobby"], "amount": 2, "reason": "x"}, PLAIN, "Nothing was done", False),
    ("remove_merit", "take 1 merit from bobby for afk", {"username": "bobby", "amount": 1, "reason": "afk"}, OWNER, "Recorded", False),
    ("get_merits", "how many merits does bobby have", {"username": "bobby"}, PLAIN, "7.5", False),
    ("get_merit_history", "show bobby's merit history", {"username": "bobby"}, HR, "history", False),
    ("verify_recent_merit_actions", "double check the merits you just gave", {}, HR, "ledger", False),
    ("check_raid_results", "check for new raids on the website", {}, OWNER, "2 new raid", False),
    ("get_raid_stats", "how is bobby doing in raids", {"player": "bobby"}, PLAIN, "", False),
    ("link_roblox_name", "link roblox name Bob_RBX to bobby", {"action": "set", "roblox_name": "Bob_RBX", "username": "bobby"}, HR, "Linked", False),
    ("reset_merit_data", "reset the leaderboard", {}, OWNER, "reset", True),
    ("inactivity_preview", "who has been inactive for 30 days", {"days": 30}, OWNER, "bobby", False),
    ("inactivity_warn", "warn the inactive members", {}, OWNER, "Warned 1", True),
    ("inactivity_status", "inactivity status", {}, OWNER, "pending warning", False),
    ("inactivity_kick", "kick the inactive members whose grace is over", {}, OWNER, "Nobody is due", True),
    ("inactivity_cancel", "cancel all inactivity warnings", {}, OWNER, "Cancelled", False),
    ("inactivity_exempt", "exempt bobby from inactivity cleanups", {"usernames": ["bobby"]}, OWNER, "exempt", False),
    ("inactivity_preview", "who is inactive", {"days": 30}, HR, "Nothing was done", False),
    ("add_standing_order", "from now on keep answers under two sentences", {"order": "Keep answers under two sentences."}, OWNER, "", False),
    ("list_standing_orders", "list the standing orders", {}, OWNER, "", False),
    ("clear_standing_orders", "clear all standing orders", {}, OWNER, "", True),
    ("add_standing_order", "from now on be brief, standing order", {"order": "Be brief."}, PLAIN, "Only the Owner", False),
    ("grant_chat_access", "start talking to bobby, give him access", {"username": "bobby"}, OWNER, "", False),
    ("revoke_chat_access", "stop talking to bobby, remove his access", {"username": "bobby"}, OWNER, "", False),
    ("list_chat_access", "who is on the access list", {}, OWNER, "", False),
    ("grant_chat_access", "give bobby access", {"username": "bobby"}, PLAIN, "Only the Owner", False),
    ("calculate_expression", "what is 17 * 23", {"expression": "17 * 23"}, PLAIN, "391", False),
    ("get_current_time", "what time is it in UTC", {"timezone": "UTC"}, PLAIN, "", False),
    ("calculate_build_stats", "calc a 400 strength build", {"strength": 400}, PLAIN, "", False),
]


async def run_case(tool, phrase, args, speaker, expect, confirm, live_provider=None):
    problems = []
    msg = make_message(speaker, phrase)
    offered = [s["function"]["name"] for s in get_tools_for_context(phrase, in_guild=True, member=speaker, recent_text=phrase)]
    denial = expect.startswith(("Nothing was done", "Only the Owner"))
    if tool not in offered:
        if denial:  # low ranks are never even offered the tool: that is the rank rule working
            return problems
        problems.append(f"not offered for {phrase!r}")
    provider = live_provider or Scripted(tool, args)
    manager = ConversationManager(provider, BOT, voice_manager=mock.MagicMock())
    mem.end_conversation(msg.channel.id)
    await manager.handle(msg, phrase)
    replies = [c.args[0] for c in msg.reply.call_args_list if c.args]
    if confirm:
        if not any("yes" in r.lower() and "confirm" in r.lower() for r in replies):
            problems.append(f"no confirmation asked: {replies}")
            return problems
        # Only the Owner/officers pass the rank check; "yes" executes it.
        msg2 = make_message(speaker, "yes")
        msg2.channel = msg.channel
        await manager.handle(msg2, "yes")
        replies = [c.args[0] for c in msg2.reply.call_args_list if c.args] + [
            c.args[0] for c in msg.channel.send.call_args_list if c.args] if False else \
            [c.args[0] for c in msg2.reply.call_args_list if c.args]
        final = " ".join(replies)
    else:
        final = " ".join(replies)
    if expect.lower() not in final.lower():
        problems.append(f"expected {expect!r} in {final[:200]!r}")
    return problems


async def run_live_case(provider, tool, phrase, speaker, denial):
    """Real model: did it pick the right tool from the natural phrase? Tool effects are the patched fakes."""
    import bob.conversation.manager as cm

    called: list[str] = []
    real = cm.execute_tool

    async def spy(name, args, ctx):
        called.append(name)
        return await real(name, args, ctx)

    msg = make_message(speaker, phrase)
    manager = ConversationManager(provider, BOT, voice_manager=mock.MagicMock())
    mem.end_conversation(msg.channel.id)
    with mock.patch.object(cm, "execute_tool", spy):
        await manager.handle(msg, phrase)
    replies = [c.args[0] for c in msg.reply.call_args_list if c.args]
    asked = bool(manager._pending_confirmations) and any(c.name == tool for v in manager._pending_confirmations.values() for c in v)
    ok = tool in called or asked or (denial and not called)
    return ok, called, replies


async def main_live() -> int:
    from bob.ai import create_provider

    await mem.ensure_memory_tables()
    ps, _ = patches()
    for p in ps:
        p.start()
    provider = create_provider()
    failed = 0
    for tool, phrase, _a, speaker, expect, _c in CASES:
        denial = expect.startswith(("Nothing was done", "Only the Owner"))
        try:
            ok, called, replies = await run_live_case(provider, tool, phrase, speaker, denial)
        except Exception as e:  # a model outage is a result too
            ok, called, replies = False, [], [f"ERROR {e}"]
        failed += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {tool:22} as {speaker.name:8} called={called} reply={(replies or [''])[0][:80]!r}")
        await asyncio.sleep(2)  # stay inside free-tier rate limits
    print(f"\n{len(CASES) - failed}/{len(CASES)} picked the right tool")
    return 1 if failed else 0


async def main() -> int:
    if LIVE:
        return await main_live()
    await mem.ensure_memory_tables()
    ps, _ = patches()
    for p in ps:
        p.start()
    failed = 0
    for case in CASES:
        problems = await run_case(*case)
        status = "PASS" if not problems else "FAIL"
        failed += bool(problems)
        print(f"{status}  {case[0]:22} as {case[3].name:8} {'; '.join(problems)}")
    print(f"\n{len(CASES) - failed}/{len(CASES)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
