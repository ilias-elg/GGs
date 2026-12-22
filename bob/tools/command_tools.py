"""
Conversational twins of the slash commands that had no chat tool.

Every function here calls the same feature code the slash command calls and
enforces the same rank rule, so "do X" in chat and `/x` behave identically.
High-impact ones are listed in the manager's confirmation set.
"""

import logging
import re
from datetime import datetime, timedelta, timezone

import discord

import config
from bob.features.fire_nation import (
    alerts, chat_switch, diagnostics, greetings, knowledge, merit, ranks, website_raids,
)
from bob.features.fire_nation import voice as voice_feature
from bob.features.fire_nation.ranks import can_manage, get_rank, has_access, rank_at_least

logger = logging.getLogger("discord")


def _fn(name: str, description: str, properties: dict | None = None, required: list | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties or {}, "required": required or []},
        },
    }


_STR = {"type": "string"}

COMMAND_SCHEMAS = [
    _fn("set_merit", "Sets a member's CURRENT merit total to an exact number (0 clears it). Owner / Fire Lord only. Same as /setmerit.",
        {"username": {**_STR, "description": "Who."}, "total": {"type": "number", "description": "New current total, 0-10000."},
         "reason": {**_STR, "description": "Why. Required."}}, ["username", "total", "reason"]),
    _fn("get_leaderboard", "Shows the merit leaderboard, current (since the last reset) or all-time. Same as /leaderboard.",
        {"all_time": {"type": "boolean", "description": "true for the all-time board."},
         "limit": {"type": "integer", "description": "How many rows, default 15, max 40."}}),
    _fn("raid_alert", "Sends the raid alert: DMs everyone with the raid roles and calls the voice channel. HR and above. Same as /raidalert.",
        {"mode": {**_STR, "enum": ["raided", "raiding"], "description": "raided = we are being raided (default); raiding = Fire Nation is about to raid."},
         "ps_code": {**_STR, "description": "Optional private server code; becomes a join button."},
         "note": {**_STR, "description": "Optional short detail, e.g. where to join. Max 200 chars."}}),
    _fn("chat_switch", "Turns his own conversation on or off, or reports whether it is on. Owner / Fire Lord only. Same as /chat.",
        {"state": {**_STR, "enum": ["on", "off", "status"]}}, ["state"]),
    _fn("create_rank_role", "Creates the HR, Advisor or Royalty rank role with no Discord permissions. ",
        {"rank": {**_STR, "enum": ["hr", "advisor", "royalty"]}}, ["rank"]),
    _fn("add_knowledge", "Adds an entry to the Fire Nation knowledge base. HR and above. Same as /addknowledge.",
        {"entry": {**_STR, "description": "The text to remember."}, "keywords": {**_STR, "description": "Optional comma-separated trigger words."}},
        ["entry"]),
    _fn("reload_knowledge", "Reloads the knowledge file from disk. HR and above. Same as /reloadknowledge."),
    _fn("cleanup_messages", "Deletes his own recent messages in this channel (or all servers). Owner / Fire Lord only. Same as /cleanup.",
        {"minutes": {"type": "integer", "description": "How far back, 1-120, default 10."},
         "all_servers": {"type": "boolean", "description": "true to clean every server he is in."}}),
    _fn("run_diagnostics", "Checks his AI access, server permissions, voice and database and reports. Owner / Fire Lord only. Same as /diagnostics."),
    _fn("voice_say", "Says something aloud in the voice channel he is in. Same as /voice say.",
        {"text": {**_STR, "description": "What to say, max 600 chars."}, "tone": {**_STR, "description": "Optional tone name."}}, ["text"]),
    _fn("voice_status", "Reports where he is in voice and what happened recently. Same as /voice status."),
    _fn("set_voice_greeting", "Sets what he says when someone joins his voice channel. Your own, or anyone's if Owner / Fire Lord.",
        {"username": {**_STR, "description": "Whose greeting. Empty means the speaker."},
         "line": {**_STR, "description": "The greeting; {name} becomes their name."}}, ["line"]),
    _fn("clear_voice_greeting", "Goes back to the default greeting for someone.",
        {"username": {**_STR, "description": "Whose. Empty means the speaker."}}),
    _fn("list_voice_greetings", "Lists everyone's custom voice greeting."),
    _fn("list_roblox_links", "Lists every Roblox-username to member link used for raid results. HR and above."),
    _fn("remove_roblox_link", "Removes a Roblox-username link. HR and above.",
        {"roblox_name": {**_STR, "description": "The Roblox username."}}, ["roblox_name"]),
]

COMMAND_TOOL_NAMES = frozenset(s["function"]["name"] for s in COMMAND_SCHEMAS)

COMMAND_INTENT = re.compile(
    r"\b(set (his|her|their|[\w.]+'?s?) (merits?|total)|set merits?|leaderboard|ranking|top \d+|alert|raid ?alert|call (a )?raid"
    r"|chat|conversation|talk(ing)?|quiet|shut up|mute yourself|turn (it |yourself )?(on|off)|switch (on|off)"
    r"|create (the )?(hr|advisor|royalty)|rank role|knowledge|remember (this|that)|reload|clean ?up|delete your (own )?messages"
    r"|diagnos\w*|health ?check|status|voice|say (this |that )?(aloud|out loud)|greeting|greet|roblox link\w*|unlink|link(s|ed)?)\b",
    re.IGNORECASE,
)


def get_command_schemas(text: str, offer_all: bool = False) -> list[dict]:
    if offer_all or COMMAND_INTENT.search(text):
        return list(COMMAND_SCHEMAS)
    return []


def rank_denied(name: str, author) -> bool:
    """True when this person may not run the tool at all, so there is nothing to ask them to confirm."""
    if name in ("set_merit", "cleanup_messages"):
        return not can_manage(author)
    if name == "raid_alert":
        return not rank_at_least(author, "hr")
    if name == "create_rank_role":
        return not rank_at_least(author, "royalty")
    return False


def _deny(who: str) -> dict:
    return {"error": f"Nothing was done. {who}"}


async def execute_command_tool(name: str, args: dict, ctx: dict) -> dict:
    from bob.tools.fire_nation_tools import find_member

    message: discord.Message = ctx["message"]
    bot = ctx.get("bot")
    vm = ctx.get("voice_manager")
    author = message.author
    guild = message.guild
    if not guild:
        return {"error": "That only works inside a server."}
    actor_rank = get_rank(author)

    def member_arg(key: str = "username"):
        text = str(args.get(key) or "").strip()
        if not text:
            return author
        return find_member(guild, text)

    try:
        if name == "set_merit":
            target = member_arg()
            if isinstance(target, str):
                return _deny(target)
            total = float(args.get("total"))
            reason = " ".join(str(args.get("reason") or "").split())
            merit.assert_can_set(actor_rank)
            merit.assert_valid_total(total)
            merit.assert_not_protected_owner(actor_rank, target.id)
            if not reason:
                raise merit.MeritError("A reason is required.")
            old, _ = await merit.set_member_total(guild.id, target, total, reason, author)
            await merit.audit_set(bot, target, old, round(total, 1), reason, author)
            return {"success": True, "result": (
                f"Set {target}'s current merits from {merit.fmt_amount(old)} to {merit.fmt_amount(total)} — logged for owners."
            )}

        if name == "get_leaderboard":
            all_time = bool(args.get("all_time"))
            limit = max(1, min(40, int(args.get("limit") or 15)))
            rows = await merit.get_leaderboard(limit=limit, all_time=all_time)
            label = "All-time" if all_time else "Current"
            if not rows:
                return {"success": True, "result": "No merit data recorded yet." if all_time else "Nobody has earned merits since the last reset."}
            lines = "\n".join(f"{i}. {r['member_tag']} — {merit.fmt_amount(r['total'])}" for i, r in enumerate(rows, 1))
            return {"success": True, "result": f"{label} merit leaderboard (top {len(rows)}):\n{lines}"}

        if name == "raid_alert":
            if not rank_at_least(author, "hr"):
                return _deny("HR and above can call a raid alert.")
            note = " ".join(str(args.get("note") or "").split())[:200] or None
            mode = "raiding" if args.get("mode") == "raiding" else "raided"
            code = alerts.parse_ps_code(str(args.get("ps_code") or "")) if args.get("ps_code") else None
            sent, spam, failed = await alerts.start_raid_alert(guild, author, note, mode=mode, code=code)
            if mode == "raiding":
                return {"success": True, "result": f"Raiding alert sent. {sent} DM'd once, {spam} on repeat."
                        + (f" {failed} had DMs closed." if failed else "")}
            alerts.schedule_voice_call(bot, vm)
            text = f"Alert sent. {sent} DM'd once, {spam} on repeat (every 2 min, up to 30 min)."
            if failed:
                text += f" {failed} had DMs closed."
            return {"success": True, "result": text + " Voice call in [TSB] Fire and the raid VC in 7 minutes."}

        if name == "chat_switch":
            if not can_manage(author):
                return _deny("Only the Owner and the Fire Lord can switch his conversation.")
            state = str(args.get("state") or "").lower()
            if state == "status":
                return {"success": True, "result": f"His conversation is {'on' if chat_switch.is_enabled() else 'off'}."}
            if state not in ("on", "off"):
                return _deny("State must be on, off or status.")
            chat_switch.set_enabled(state == "on")
            if state == "off":
                from bob.app import get_manager
                from bob.conversation import memory as mem
                manager = get_manager()
                for channel_id in list(manager._replies):
                    mem.end_conversation(channel_id)
                    manager.stand_down(channel_id)
                for g in bot.guilds:
                    if g.voice_client and g.voice_client.is_playing():
                        g.voice_client.stop()
            logger.info(f"Conversation switched {state} by {author} ({author.id}) via chat")
            return {"success": True, "result": f"Conversation is now {state}."}

        if name == "create_rank_role":
            rank = str(args.get("rank") or "").lower()
            table = {
                "hr": (config.HR_ROLE_NAME, rank_at_least(author, "royalty")),
                "advisor": (config.ADVISOR_ROLE_NAME, rank_at_least(author, "royalty")),
                "royalty": (config.ROYALTY_ROLE_NAME, can_manage(author)),
            }
            if rank not in table:
                return _deny("Rank must be hr, advisor or royalty.")
            role_name, allowed = table[rank]
            if not allowed:
                return _deny("Royalty and above only." if rank != "royalty" else "Only the Owner or Fire Lord can create the Royalty role.")
            existing = discord.utils.get(guild.roles, name=role_name)
            if existing:
                return {"success": True, "result": f"The {role_name} role already exists ({existing.name}). Nothing to create."}
            role = await guild.create_role(
                name=role_name, permissions=discord.Permissions.none(),
                reason=f"{role_name} rank created by an authorized administrator",
            )
            return {"success": True, "result": f"Created the {role.name} role with no elevated permissions."}

        if name == "add_knowledge":
            if not rank_at_least(author, "hr"):
                return _deny("HR and above only.")
            entry = str(args.get("entry") or "").strip()
            if not entry:
                return _deny("The entry is empty.")
            keywords = str(args.get("keywords") or "").strip() or None
            size = knowledge.add_knowledge_entry(entry, keywords, str(author))
            return {"success": True, "result": f"Knowledge base updated. Entry added and reloaded ({size} characters total)."}

        if name == "reload_knowledge":
            if not rank_at_least(author, "hr"):
                return _deny("HR and above only.")
            before = len(knowledge.cached_knowledge)
            after = len(knowledge.load_knowledge())
            if after <= 0:
                return {"error": "Knowledge base reload failed — the file could not be read."}
            return {"success": True, "result": f"Knowledge base reloaded ({before} → {after} characters)."}

        if name == "cleanup_messages":
            if not can_manage(author):
                return _deny("Only the Owner or Fire Lord can clean up my messages.")
            minutes = max(1, min(120, int(args.get("minutes") or 10)))
            since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
            targets = (
                [c for g in bot.guilds for c in g.text_channels
                 if c.permissions_for(g.me).view_channel and c.permissions_for(g.me).read_message_history]
                if args.get("all_servers") else [message.channel]
            )
            deleted = failed = 0
            for channel in targets:
                if channel.last_message_id and discord.utils.snowflake_time(channel.last_message_id) < since:
                    continue
                try:
                    async for m in channel.history(after=since, limit=None):
                        if m.author.id != bot.user.id:
                            continue
                        try:
                            await m.delete()
                            deleted += 1
                        except discord.HTTPException:
                            failed += 1
                except discord.HTTPException:
                    pass
            return {"success": True, "result": (
                f"Deleted {deleted} of my messages from the last {minutes} minute(s)." + (f" {failed} could not be deleted." if failed else "")
            )}

        if name == "run_diagnostics":
            if not can_manage(author):
                return _deny("Only the Owner or Fire Lord can run diagnostics.")
            embeds, _ = await diagnostics.build_report(guild, message.channel, vm, False, None)
            parts = []
            for e in embeds:
                if e.description:
                    parts.append(e.description)
                parts.extend(f"{f.name}: {f.value}" for f in e.fields)
            return {"success": True, "result": "\n".join(parts)[:3500]}

        if name == "voice_say":
            if not has_access(author):
                return _deny("Only people with access can control his voice.")
            text = " ".join(str(args.get("text") or "").split())[:600]
            if not text:
                return _deny("There's nothing to say.")
            reply = await voice_feature.say_in_voice(vm, author, text, str(args.get("tone") or "") or None)
            return {"success": True, "result": reply}

        if name == "voice_status":
            if not has_access(author):
                return _deny("Only people with access can control his voice.")
            return {"success": True, "result": voice_feature.voice_status_report(vm, guild, author)}

        if name in ("set_voice_greeting", "clear_voice_greeting"):
            if not has_access(author):
                return _deny("Only people with access can change greetings.")
            target = member_arg()
            if isinstance(target, str):
                return _deny(target)
            if target.id != author.id and not can_manage(author):
                return _deny("You can only change your own greeting — the Owner and Fire Lord can change anyone's.")
            if name == "clear_voice_greeting":
                done = greetings.clear_greeting(target.id)
                return {"success": True, "result": "Cleared — default greeting again." if done else f"{target.display_name} has no custom greeting."}
            if target.bot:
                return _deny("Bots aren't greeted.")
            line = " ".join(str(args.get("line") or "").split())[: greetings.MAX_GREETING_LENGTH]
            if not line:
                return _deny("The greeting can't be empty.")
            if not greetings.set_greeting(target.id, line):
                return {"error": "I couldn't save that to disk."}
            return {"success": True, "result": f'Saved. {target.display_name} will hear: "{greetings.greeting_for(target.id, target.display_name)}"'}

        if name == "list_voice_greetings":
            entries = greetings.list_greetings()
            if not entries:
                return {"success": True, "result": f'No custom greetings; everyone gets "{greetings.DEFAULT_GREETING}"'}
            lines = "\n".join(f'• <@{uid}> — "{line}"' for uid, line in entries)
            return {"success": True, "result": f"Custom greetings:\n{lines}"}

        if name in ("list_roblox_links", "remove_roblox_link"):
            if not rank_at_least(author, "hr"):
                return _deny("HR and above only.")
            if name == "remove_roblox_link":
                removed = await website_raids.remove_link(str(args.get("roblox_name") or "").strip())
                return {"success": True, "result": "Removed." if removed else "That Roblox name wasn't linked."}
            links = await website_raids.get_links()
            if not links:
                return {"success": True, "result": "No links yet; names are matched to Discord names automatically."}
            return {"success": True, "result": "\n".join(f"• {n} → <@{i}>" for n, i in sorted(links.items()))}

    except merit.MeritError as e:
        return {"error": f"Nothing was done. {e}"}
    except (TypeError, ValueError) as e:
        return {"error": f"Nothing was done — bad arguments: {e}"}
    except discord.DiscordException as e:
        return {"error": f"Discord refused that ({str(e)[:150]})."}
    except OSError as e:
        return {"error": f"That failed ({str(e)[:150]})."}
    return {"error": f"Unknown tool: {name}"}
