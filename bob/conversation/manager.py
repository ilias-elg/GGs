"""
ConversationManager — the agentic core of Bob.

Full pipeline per message:
  1. Build token-efficient context (history + memories + Discord metadata).
  2. Call AI with all tool schemas.
  3. Execute tool calls — up to MAX_TOOL_ROUNDS rounds.
  4. Send final response to Discord (splitting if > 2000 chars).
  5. Background: extract memories, optionally summarise channel.

Key improvements over the original:
  - Per-channel asyncio.Lock prevents race conditions in busy channels.
  - Up to 10 tool rounds (was 3).
  - Full async — no run_in_executor for AI calls.
  - Proper assistant message reconstruction for multi-round tool loops.
  - Long responses split at natural newline boundaries.
  - show_memories / forget are now handled naturally by the AI.
"""

import json
import time
import asyncio
import logging
from collections import defaultdict

import discord

import config
from bob.ai.base import AIProvider, AIResponse, ToolCall
from bob.ai.gemini_provider import AIBusy, AIQuotaExhausted
from bob.conversation import memory as mem
from bob.conversation.context import build_context
from bob.features.fire_nation import chat_switch, roast
from bob.owner_alerts import report_error
from bob.tools.command_tools import rank_denied
from bob.tools import get_tools_for_context, execute_tool

logger = logging.getLogger("discord")

# ---------------------------------------------------------------------------
# Background AI provider (cheap/fast model for memory extraction + summaries)
# ---------------------------------------------------------------------------

_bg_provider: AIProvider | None = None

# These tools can create irreversible or externally visible side effects.
# The model may propose them, but the manager—not the model—owns confirmation.
_CONFIRMATION_TOOLS = frozenset({
    "create_channel", "delete_channel", "rename_channel", "edit_channel",
    "create_category", "set_channel_permissions", "create_role", "delete_role",
    "edit_role", "kick_member", "ban_member", "unban_member", "timeout_member",
    "remove_timeout", "assign_role", "remove_role", "change_nickname",
    "send_message", "delete_message", "bulk_delete_messages", "pin_message",
    "run_local_task", "write_workspace_file", "delete_workspace_file",
    "reset_merit_data", "clear_standing_orders", "inactivity_warn", "inactivity_kick",
    "set_merit", "raid_alert", "cleanup_messages", "create_rank_role",
})
_YES_WORDS = frozenset({"yes", "y", "yeah", "yep", "sure", "confirm", "confirmed", "do it", "go ahead", "proceed"})
_NO_WORDS = frozenset({"no", "n", "nope", "cancel", "stop", "don't", "do not"})

# Said in the channel when a reply could not be produced. The reason goes to
# the Owner by DM; the person asking is never left talking to nobody.
_FAILED_REPLY = "Lost my train of thought there. Give me a moment and say that again."
_OUT_OF_QUOTA_REPLY = "I've got nothing left in the tank for now. Slash commands still work; I'll be back to talking later."
_NO_ANSWER_REPLY = "I've got nothing on that one. Put it another way?"
# Sent as one more turn when the model came back with no text at all.
_ANSWER_NUDGE = "(Reply to the last message now, in plain words, in character. Do not call a tool.)"


def _get_bg_provider() -> AIProvider:
    """
    Return a lazy-initialized background AI provider using the cheap model.
    Groq: llama-3.1-8b-instant — very fast, uses almost no quota.
    """
    global _bg_provider
    if _bg_provider is None:
        try:
            # Reuse the configured provider so OpenAI and Anthropic installs
            # do not unexpectedly attempt a Groq request in the background.
            from bob.ai import create_provider
            _bg_provider = create_provider()
            _bg_provider.model = config.get_background_model()
            # Background work stays on the lite models: falling back onto a
            # chat model would spend the requests the next reply needs.
            if hasattr(_bg_provider, "fallbacks"):
                _bg_provider.fallbacks = [
                    m for m in _bg_provider.fallbacks if "lite" in m and m != _bg_provider.model
                ]
        except Exception:
            # If background provider fails, fall back to None (caller will skip)
            pass
    return _bg_provider



# ---------------------------------------------------------------------------
# Background helpers
# ---------------------------------------------------------------------------


async def _extract_memories(
    ai: AIProvider, user_id: int, username: str, guild_id: int | None, snippet: str
) -> None:
    """
    Ask the AI whether anything in the last exchange is worth remembering.
    Uses the cheap background model to preserve main quota.
    Runs in the background after each response is sent.
    """
    bg = _get_bg_provider() or ai  # fall back to main provider if bg fails
    try:
        raw = await bg.simple_complete(
            system=(
                "Extract memories from this conversation. "
                "Return ONLY JSON: "
                '{\"user_memory\": \"...\", \"server_memory\": \"...\", \"importance\": 1-10}\n'
                "user_memory: fact about this specific user worth remembering long-term.\n"
                "server_memory: server/project fact worth remembering (decisions, setups, plans).\n"
                "importance: 1-10. Set a field to null if nothing worth saving.\n"
                "Do NOT save: greetings, small talk, live Roblox counts, one-off commands."
            ),
            user=snippet,
            max_tokens=150,
            temperature=0.1,
        )

        # Strip markdown fences if present
        raw = raw.strip()
        if raw.startswith("```"):
            lines = raw.split("\n")
            raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])

        data = json.loads(raw)
        importance = max(1, min(10, int(data.get("importance", 5))))

        if data.get("user_memory"):
            await mem.save_user_memory(user_id, data["user_memory"], importance)
            logger.info(f"Saved user memory for {username}: {data['user_memory']}")

        if data.get("server_memory") and guild_id:
            await mem.save_server_memory(guild_id, data["server_memory"], importance)
            logger.info(f"Saved server memory for guild {guild_id}: {data['server_memory']}")

    except Exception as e:
        logger.debug(f"Memory extraction skipped: {e}")


SUMMARY_INTERVAL_SECONDS = 10 * 60
_last_summary: dict[int, float] = {}


async def _maybe_summarise(ai: AIProvider, channel_id: int) -> None:
    """
    If channel history is near the cap, generate a compressed summary
    of the oldest messages and save it. Uses the cheap background model.
    """
    history = mem.get_history(channel_id)
    if len(history) < 18:
        return
    # A busy channel is always over the cap, so without this every single
    # reply cost an extra AI request to re-summarise almost the same text.
    now = time.monotonic()
    if now - _last_summary.get(channel_id, -SUMMARY_INTERVAL_SECONDS) < SUMMARY_INTERVAL_SECONDS:
        return
    _last_summary[channel_id] = now

    bg = _get_bg_provider() or ai
    text = "\n".join(
        f"{h.get('username', h['role'])}: {h['content']}"
        for h in history[:10]  # Summarize the oldest 10
    )
    try:
        summary = await bg.simple_complete(
            system=(
                "Summarize this Discord conversation in 2-3 sentences. "
                "Key topics, decisions, relevant facts only. Be concise."
            ),
            user=text,
            max_tokens=120,
            temperature=0.2,
        )
        if summary:
            await mem.save_channel_summary(channel_id, summary)
            logger.info(f"Saved channel summary for {channel_id}")
    except Exception as e:
        logger.debug(f"Summarization skipped: {e}")


# ---------------------------------------------------------------------------
# Message formatting
# ---------------------------------------------------------------------------


def _build_assistant_message(response: AIResponse) -> dict:
    """Convert an AIResponse back to OpenAI-format assistant message for next round."""
    msg: dict = {"role": "assistant", "content": response.content or ""}
    if response.tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {
                    "name": tc.name,
                    "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                },
                **({"extra_content": tc.extra} if tc.extra else {}),
            }
            for tc in response.tool_calls
        ]
    return msg


async def _send_response(message: discord.Message, text: str) -> None:
    """Send a response, splitting at 2000 chars on natural newline boundaries."""
    if not text:
        return

    if len(text) <= 1990:
        await message.reply(text)
        return

    # Split on newlines, reassembling into ≤1990-char chunks
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = (current + "\n" + line).lstrip() if current else line
        if len(candidate) > 1990:
            if current:
                chunks.append(current)
            # If a single line itself is too long, hard-split it
            while len(line) > 1990:
                chunks.append(line[:1990])
                line = line[1990:]
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)

    for i, chunk in enumerate(chunks):
        if i == 0:
            await message.reply(chunk)
        else:
            await message.channel.send(chunk)


# ---------------------------------------------------------------------------
# ConversationManager
# ---------------------------------------------------------------------------


class ConversationManager:
    def __init__(self, ai_provider: AIProvider, bot, voice_manager=None) -> None:
        self.ai = ai_provider
        self.bot = bot
        self.voice_manager = voice_manager
        # Per-channel lock ensures messages in the same channel are processed
        # one at a time, preventing context corruption from concurrent requests.
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pending_confirmations: dict[tuple[int, int], list[ToolCall]] = {}
        # Replies being worked on (or waiting their turn) per channel, so
        # "dismissed" can stop them on the spot, typing indicator included.
        self._replies: dict[int, set[asyncio.Task]] = defaultdict(set)
        # Replies in the middle of running a tool. Those are left to finish
        # the tool, so an award or a role change is never cut in half, and
        # are dropped straight after it.
        self._in_tool: set[asyncio.Task] = set()

    @staticmethod
    def _is_confirmation(content: str, words: frozenset[str]) -> bool:
        normalized = " ".join(content.lower().strip().split())
        return normalized in words or any(normalized.startswith(f"{word} ") for word in words if " " in word)

    @staticmethod
    def _describe_pending(calls: list[ToolCall]) -> str:
        descriptions = []
        for call in calls:
            if call.name == "run_local_task":
                descriptions.append(f"run `{call.arguments.get('command', '')}` locally")
            else:
                args = ", ".join(f"{key}={value}" for key, value in call.arguments.items() if key != "reason")
                descriptions.append(f"{call.name.replace('_', ' ')}" + (f" ({args})" if args else ""))
        return "; ".join(descriptions)

    async def _execute_confirmed(
        self, message: discord.Message, calls: list[ToolCall], tool_ctx: dict
    ) -> None:
        results = []
        for call in calls:
            result = await execute_tool(call.name, call.arguments, tool_ctx)
            if result.get("success") or result.get("sent"):
                results.append(f"{call.name.replace('_', ' ')}: {result.get('result', 'completed')}")
            else:
                results.append(f"{call.name.replace('_', ' ')}: failed — {result.get('error', 'unknown error')}")
        answer = "Done — " + "\n".join(results)
        await _send_response(message, answer)
        mem.add_to_history(message.channel.id, "assistant", answer)
        mem.activate_conversation(message.channel.id, message.author.id)

    def stand_down(self, channel_id: int) -> int:
        """Stops every reply in progress or queued in this channel. Returns how many were stopped."""
        stopped = 0
        for task in list(self._replies.get(channel_id, ())):
            if task not in self._in_tool and not task.done():
                task.cancel()
                stopped += 1
        for key in [k for k in self._pending_confirmations if k[0] == channel_id]:
            self._pending_confirmations.pop(key, None)
        return stopped

    async def heckle(self, message: discord.Message) -> bool:
        """
        Answers an insult from someone he doesn't talk to, once. Waits its turn
        behind the replies already in progress in the channel, so several people
        talking to him at once never overlap. Returns True when he replied.
        """
        from bob.features.fire_nation import roast

        channel_id = message.channel.id
        if not roast.can_answer(message):
            return False
        started = time.time()
        task = asyncio.current_task()
        self._replies[channel_id].add(task)
        try:
            async with self._locks[channel_id]:
                if mem.ended_since(channel_id, started) or not chat_switch.is_enabled() or not roast.can_answer(message):
                    return False
                async with message.channel.typing():
                    reply = await roast.write_heckle_reply(self.ai, message)
                if not reply or mem.ended_since(channel_id, started) or not chat_switch.is_enabled():
                    return False
                reply = roast.one_voice(
                    reply, message.author.display_name, {h.get("username") for h in mem.get_history(channel_id)}
                ) or reply
                roast.remember_line(reply)
                await message.reply(reply)
                roast.mark_answered(message)
                mem.add_to_history(channel_id, "assistant", reply)
                return True
        except asyncio.CancelledError:
            return False
        finally:
            self._replies[channel_id].discard(task)

    async def answer_pending_heckles(self, channel_id: int, exclude_ids: set[int]) -> None:
        """Insults that landed while he was busy: each is answered once, after the conversation reply."""
        from bob.features.fire_nation import roast

        for insult in roast.take_pending(channel_id, exclude_ids):
            await self.heckle(insult)

    async def handle(self, message: discord.Message, content: str) -> None:
        """Entry point — acquires per-channel lock, then runs the agent loop."""
        task = asyncio.current_task()
        replies = self._replies[message.channel.id]
        replies.add(task)
        try:
            await self._handle(message, content)
        except asyncio.CancelledError:
            logger.info(f"Reply in channel {message.channel.id} stopped: dismissed")
        finally:
            replies.discard(task)
            self._in_tool.discard(task)

    async def _handle(self, message: discord.Message, content: str) -> None:
        channel_id = message.channel.id
        started = time.time()
        async with self._locks[channel_id]:
            # Dismissed while this message was waiting its turn.
            if mem.ended_since(channel_id, started) or not chat_switch.is_enabled():
                return
            key = (channel_id, message.author.id)
            pending = self._pending_confirmations.get(key)
            if pending:
                if self._is_confirmation(content, _YES_WORDS):
                    self._pending_confirmations.pop(key, None)
                    tool_ctx = {
                        "message": message,
                        "bot": self.bot,
                        "voice_manager": self.voice_manager,
                        "channel_id": channel_id,
                    }
                    async with message.channel.typing():
                        await self._execute_confirmed(message, pending, tool_ctx)
                    return
                if self._is_confirmation(content, _NO_WORDS):
                    self._pending_confirmations.pop(key, None)
                    await message.reply("Canceled — I didn’t change anything.")
                    return
                # A new request supersedes an unanswered confirmation.
                self._pending_confirmations.pop(key, None)
            await self._agent_loop(message, content, started)

    async def _agent_loop(self, message: discord.Message, content: str, started: float) -> None:
        """Full agentic pipeline: context → AI → tools → AI → ... → respond."""
        channel_id = message.channel.id

        def stood_down() -> bool:
            # "Dismissed" arrived while this reply was being worked on.
            return mem.ended_since(channel_id, started) or not chat_switch.is_enabled()
        user_id = message.author.id
        username = message.author.display_name
        guild_id = message.guild.id if message.guild else None

        # Build context
        ctx_data = await build_context(message, content, self.ai)
        messages: list[dict] = ctx_data["messages"]
        in_guild: bool = ctx_data["in_guild"]

        # Tool schemas — intent-based selection saves ~2,000 tokens per request
        has_image = bool(
            message.attachments and
            any(a.content_type and a.content_type.startswith("image/") for a in message.attachments)
        )
        tool_schemas = get_tools_for_context(
            content,
            in_guild=in_guild,
            has_image=has_image,
            member=message.author,
            recent_text=ctx_data["recent_user_text"],
        )
        logger.debug(f"Selected {len(tool_schemas)} tools for: {content[:60]!r}")

        # Tool execution context passed to discord_tools
        tool_ctx = {
            "message": message,
            "bot": self.bot,
            "voice_manager": self.voice_manager,
            "channel_id": channel_id,
        }

        async with message.channel.typing():
            try:
                # ── First AI call ────────────────────────────────────────────
                response = await self.ai.chat(
                    messages=messages,
                    tools=tool_schemas,
                    tool_choice="auto",
                    temperature=0.75,
                    max_tokens=1024,
                )

                # ── Agentic tool loop ────────────────────────────────────────
                rounds = 0
                dashboard_sent = False
                while response.has_tool_calls and rounds < config.MAX_TOOL_ROUNDS:
                    if stood_down():
                        return
                    rounds += 1
                    logger.info(
                        f"Tool round {rounds}: calling {[tc.name for tc in response.tool_calls]}"
                    )

                    # Execute all tool calls in this round
                    tool_results: list[dict] = []
                    for tc in response.tool_calls:
                        if tc.name in _CONFIRMATION_TOOLS and not rank_denied(tc.name, message.author):
                            key = (channel_id, user_id)
                            self._pending_confirmations[key] = list(response.tool_calls)
                            prompt = self._describe_pending(response.tool_calls)
                            await message.reply(
                                f"I’m ready to {prompt}. This will make a real change. "
                                "Reply **yes** to confirm or **no** to cancel."
                            )
                            mem.add_to_history(channel_id, "assistant", f"Confirmation requested: {prompt}")
                            return
                        logger.info(f"Executing tool: {tc.name} args={tc.arguments}")
                        self._in_tool.add(asyncio.current_task())
                        try:
                            result = await execute_tool(tc.name, tc.arguments, tool_ctx)
                        finally:
                            self._in_tool.discard(asyncio.current_task())
                        logger.info(f"Tool result [{tc.name}]: {json.dumps(result)[:200]}")

                        if tc.name == "send_dashboard" and result.get("sent"):
                            dashboard_sent = True

                        tool_results.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result, ensure_ascii=False),
                        })

                    # send_dashboard already delivered the user-visible
                    # response. A second model call adds latency and can hit
                    # Groq's RPM/TPM limit for no benefit.
                    if dashboard_sent and all(
                        tc.name == "send_dashboard" for tc in response.tool_calls
                    ):
                        response = AIResponse(content=None)
                        break

                    # Append assistant's tool call message + results
                    messages.append(_build_assistant_message(response))
                    messages.extend(tool_results)

                    # Next AI call to evaluate results and decide next action
                    response = await self.ai.chat(
                        messages=messages,
                        tools=tool_schemas,
                        tool_choice="auto",
                        temperature=0.75,
                        max_tokens=1024,
                    )

                if stood_down():
                    return

                # ── Extract final text ───────────────────────────────────────
                answer = response.content or ""

                # If the dashboard embed was already sent, don't also send a text wall
                if dashboard_sent:
                    answer = ""
                elif not answer.strip():
                    # The model returned no words: it ran out of tool rounds,
                    # spent its output on thinking, or balked at an odd
                    # question. Ask once more with tools off the table.
                    logger.info(f"Empty AI reply (finish_reason={response.finish_reason}); asking again without tools.")
                    retry = await self.ai.chat(
                        messages=messages + [{"role": "user", "content": _ANSWER_NUDGE}],
                        tools=None,
                        temperature=0.75,
                        max_tokens=2048,
                    )
                    answer = (retry.content or "").strip() or _NO_ANSWER_REPLY
                    if stood_down():
                        return

                answer = roast.one_voice(
                    answer, message.author.display_name, {h.get("username") for h in mem.get_history(channel_id)}
                ) if answer else answer
                # Same joke as one he already told: one rewrite with the repeats named.
                repeats = roast.repeated_words(answer, content) if answer and not response.has_tool_calls else set()
                if len(repeats) >= 2:
                    try:
                        again = await self.ai.chat(
                            messages=messages + [
                                {"role": "assistant", "content": answer},
                                {"role": "user", "content": (
                                    f"(That reuses words from jokes you already told: {', '.join(sorted(repeats))}. "
                                    "Rewrite the reply with a completely different joke and different imagery; same facts, "
                                    "same length or shorter. Reply only with the new text.)")},
                            ],
                            tools=None, temperature=0.95, max_tokens=1024,
                        )
                        answer = roast.one_voice(
                            (again.content or "").strip() or answer, message.author.display_name,
                            {h.get("username") for h in mem.get_history(channel_id)},
                        )
                    except Exception as e:
                        logger.info(f"Rewrite skipped: {e}")
                roast.remember_line(answer)

                # ── Send response ────────────────────────────────────────────
                if answer.strip():
                    await _send_response(message, answer)
                    mem.activate_conversation(channel_id, user_id)

                # ── Update history ───────────────────────────────────────────
                # An empty turn would read back to the model as "I answered
                # that with nothing", so say what was actually sent.
                mem.add_to_history(
                    channel_id, "assistant",
                    answer or "[Posted the live dashboard embed because it was asked for.]",
                )

                # ── Background tasks (non-blocking) ─────────────────────────
                snippet = f"{username}: {content}\nGrand Archivist: {answer}"
                # A one-liner has nothing in it worth an AI request to remember.
                if config.MEMORY_ENABLED and len(content) >= 25:
                    asyncio.create_task(
                        _extract_memories(self.ai, user_id, username, guild_id, snippet)
                    )
                asyncio.create_task(_maybe_summarise(self.ai, channel_id))

            except Exception as e:
                logger.error(f"ConversationManager error: {e}", exc_info=True)
                # The Owner gets what went wrong privately; the channel only
                # gets a line saying to ask again, never the error itself.
                await report_error(self.bot, e, what="replying in chat", message=message)
                # An overloaded AI is said nowhere public, ever: the Owner's DM above is the only notice.
                if not stood_down() and not isinstance(e, AIBusy):
                    try:
                        await message.reply(
                            _OUT_OF_QUOTA_REPLY if isinstance(e, AIQuotaExhausted)
                            else getattr(e, "user_message", None) or _FAILED_REPLY
                        )
                    except discord.HTTPException as send_error:
                        logger.warning(f"Could not send the fallback reply: {send_error}")
