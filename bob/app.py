"""
The Discord client: startup, and deciding which messages Bob answers.

Bob responds — only to the Owner, the Fire Lord and the standing-access
list (see features/fire_nation/ranks.py) — to:
  - @mentions in any channel
  - Messages containing one of config.CALL_NAMES ("archivist", case-insensitive)
  - DMs

No hardcoded channel IDs. Bot works server-wide.
"""

import logging
import re
from logging.handlers import RotatingFileHandler
import discord
from discord.ext import commands

import config

# ── Validate config before anything else ─────────────────────────────────────
errors = config.validate()
if errors:
    for err in errors:
        print(f"[CONFIG ERROR] {err}")
    raise SystemExit(1)

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        # The host has 512 MB of disk: keep at most 3 MB of log.
        RotatingFileHandler("bot.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"),
    ]
)
# One line per AI request adds nothing the provider's own logging doesn't say.
for noisy in ("httpx", "httpx2", "httpcore"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
logger = logging.getLogger("discord")

# ── Discord intents ───────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.members = True  # required for member resolution in admin tools

bot = commands.Bot(command_prefix="!", intents=intents)

# ── Lazy-initialized components ───────────────────────────────────────────────
_manager = None
_voice_manager = None


def get_manager():
    global _manager, _voice_manager
    if _manager is None:
        from bob.ai import create_provider
        from bob.conversation.manager import ConversationManager
        from bob.voice.manager import get_voice_manager

        ai = create_provider()
        _voice_manager = get_voice_manager(bot)
        _manager = ConversationManager(ai, bot, voice_manager=_voice_manager)
        logger.info(f"ConversationManager initialized (provider={config.AI_PROVIDER}, model={config.get_model()})")
    return _manager


# ── Setup hook — runs before the bot connects ─────────────────────────────────
async def setup_hook():
    # Initialize DB tables
    from bob.conversation.memory import ensure_memory_tables
    await ensure_memory_tables()

    # Merits, ranks, knowledge base, standing orders, voice lines, diagnostics
    try:
        await bot.load_extension("bob.features.fire_nation")
        logger.info("Fire Nation features loaded")
    except Exception as e:
        logger.error(f"Failed to load fire_nation: {e}", exc_info=True)

    # Sync slash commands. A failure here must not stop the bot from starting.
    try:
        if config.TEST_GUILD_ID:
            # Guild-scoped commands propagate almost instantly — use this while
            # testing so you don't have to wait up to an hour.
            guild = discord.Object(id=config.TEST_GUILD_ID)
            bot.tree.copy_global_to(guild=guild)
            synced = await bot.tree.sync(guild=guild)
        else:
            synced = await bot.tree.sync()
        logger.info(f"Slash commands synced: {[c.name for c in synced]}")
    except discord.HTTPException as e:
        logger.error(
            f"Failed to sync slash commands: {e}. Check that the bot was invited with the "
            "'applications.commands' scope and, if DISCORD_TEST_GUILD_ID is set, that the bot is in that guild."
        )


bot.setup_hook = setup_hook


# ── Address detection ─────────────────────────────────────────────────────────

def _is_addressed_to_bob(message: discord.Message) -> bool:
    """Determine if Bob should respond to this message."""
    # Always respond to DMs
    if isinstance(message.channel, discord.DMChannel):
        return True
    # @mention
    if bot.user and bot.user in message.mentions:
        return True
    from bob.conversation import memory as mem
    ref = message.reference.resolved if message.reference else None
    if isinstance(ref, discord.Message) and bot.user and ref.author.id == bot.user.id:
        return True  # a reply to one of his messages
    if mem.is_conversation_active(message.channel.id, message.author.id):
        # With several people in the chat, a message aimed at someone else (a
        # reply to them, or an @mention of them) is not for him.
        others = [u for u in message.mentions if u != bot.user and not u.bot]
        talking_to_someone_else = bool(others) or (
            isinstance(ref, discord.Message) and ref.author.id not in (message.author.id,)
        )
        if talking_to_someone_else and not _CALLED.search(message.content.lower()):
            return False
        return True
    # Name mention (case-insensitive, word boundary)
    content_lower = message.content.lower()
    if _CALLED.search(content_lower):
        return True
    return False


_NAME = config.CALL_NAME_PATTERN
_CALLED = re.compile(rf"\b{_NAME}\b", re.IGNORECASE)
# Just his name, with or without a greeting: "archivist", "hey archivist?", "yo archivist!".
_NAME_ONLY = re.compile(rf"^\W*(?:(?:hey|hi|yo|hello|ok|okay|oi|ay)\W+)?{_NAME}\W*$", re.IGNORECASE)
# "hey archivist, ..." / "archivist, ..." in front of the actual request.
_NAME_PREFIX = re.compile(rf"^(?:hey\s+{_NAME}\b,?|{_NAME}\s*,)\s*", re.IGNORECASE)


def _clean_content(message: discord.Message) -> str:
    """Remove @mention and 'hey archivist' preamble from message content."""
    content = message.content
    if bot.user:
        content = content.replace(f"<@{bot.user.id}>", "").strip()
        content = content.replace(f"<@!{bot.user.id}>", "").strip()

    # Calling his name is not a request. Answered directly instead of being
    # sent to the AI, which is slow and, with nothing to go on, picks a tool
    # to run on its own.
    if _NAME_ONLY.match(content) and not message.attachments:
        return ""

    content = _NAME_PREFIX.sub("", content, count=1).strip()

    # Attach image URLs to content so the AI is aware of them
    if message.attachments:
        img_urls = [
            att.url for att in message.attachments
            if att.content_type and att.content_type.startswith("image/")
        ]
        if img_urls:
            content += "\n\n[Attached Images: " + ", ".join(img_urls) + "]"

    return content.strip()


_DISMISSAL = re.compile(
    rf"^((ok(ay)?|please|{_NAME})[, ]+)*(stop|quit)\b"
    r"|\b(shut up|be quiet|go away|leave me alone|end (the )?conversation|never ?mind)\b"
    r"|\bthank(s| you)\b|\bthat'?(s|ll be) all\b|\bthat'?s enough\b|\bgood ?bye\b|(^|[,.!]\s*)bye\b|\bbye[.! ]*$"
    r"|\byou'?re free\b|\ball good\b",
    re.IGNORECASE,
)

# Words that may sit around "dismissed" without making it a sentence about
# something else: "ok archivist, you're dismissed for now" is the order, "was he
# dismissed from the group?" is a question for the AI.
_STAND_DOWN_FILLER = frozenset(
    "ok okay alright right bob you you're youre your ur u are r is be consider yourself now for "
    "that's thats that will all thanks thank good work and so then just please grand archivist "
    "soldier go on off can may i'm im done we're were here it".split()
)


def _is_stand_down(content: str) -> bool:
    """True for the order "dismissed", however it is dressed up."""
    if "?" in content:
        return False
    words = re.findall(r"[a-z']+", content.lower().replace("’", "'"))
    orders = [w for w in words if w in ("dismissed", "dismiss")]
    # His call names may be any words, so they count as filler too.
    filler = _STAND_DOWN_FILLER | {w for name in config.CALL_NAMES for w in name.split()}
    return bool(orders) and len(words) <= 10 and all(w in filler for w in words if w not in orders)


def _is_dismissal(content: str) -> bool:
    """
    True for a short message that only ends the conversation ("thanks",
    "stop responding to me", "that'll be all"). Longer messages are left to
    the AI, so "thanks — now check the leaderboard" still gets answered.
    """
    if _is_stand_down(content):
        return True
    words = content.split()
    return 0 < len(words) <= 6 and bool(_DISMISSAL.search(content))


_PINGED_ANSWERED: set[int] = set()


async def _answer_pinged_message(message: discord.Message, content: str) -> bool:
    """True when `message` pinged him on someone else's message and that message got its answer."""
    from bob.features.fire_nation.ranks import has_access

    if not message.reference or not bot.user:
        return False
    pinged = bot.user in message.mentions or bool(_CALLED.search(message.content.lower()))
    if not pinged:
        return False
    ref = message.reference.resolved
    if not isinstance(ref, discord.Message):
        try:
            ref = await message.channel.fetch_message(message.reference.message_id)
        except discord.HTTPException:
            return False
    if ref.author.bot or ref.author.id == message.author.id or has_access(ref.author):
        return False  # his own messages and people he talks to take the normal route
    if ref.id in _PINGED_ANSWERED:
        return True
    _PINGED_ANSWERED.add(ref.id)
    if len(_PINGED_ANSWERED) > 500:
        _PINGED_ANSWERED.clear()
    target = (ref.content or "").strip() or "[no text]"
    framed = (
        f"{message.author.display_name} (someone you talk to) pinged you on this message and said: "
        f"\"{content or 'answer this'}\". Answer {ref.author.display_name}'s message below, in reply to "
        f"{ref.author.display_name}, following any instruction {message.author.display_name} gave.\n{target}"
    )
    await get_manager().handle(ref, framed)
    return True


# ── Events ────────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    print(f"🔥 {bot.user.name} is online")
    print(f"   Provider: {config.AI_PROVIDER} | Model: {config.get_model()}")
    print(f"   Guilds: {len(bot.guilds)}")
    logger.info(f"Bot ready. Provider={config.AI_PROVIDER}, model={config.get_model()}")


@bot.event
async def on_message(message: discord.Message):
    # Never respond to bots (including ourselves)
    if message.author.bot:
        return

    content = _clean_content(message)

    # Log every message to short-term channel memory
    from bob.conversation import memory as mem
    mem.add_to_history(
        message.channel.id,
        "user",
        content or message.content,
        message.author.display_name,
        message.author.id,
    )

    # "archivist, go to sleep" / "archivist, wake up" — while asleep, chat is ignored entirely.
    from bob.features.fire_nation import chat_hooks
    sleep_state = await chat_hooks.handle_sleep_wake(message, bot)
    if sleep_state == "handled":
        return

    # Bob only converses with the Owner, the Fire Lord and anyone on the
    # standing-access list. Everyone else still has the slash commands.
    from bob.features.fire_nation.ranks import has_access
    from bob.features.fire_nation import chat_switch, raid_roast, roast

    if message.guild:
        raid_roast.note_message(message.channel.id)
    # Asleep, or switched off with /chat off: no conversation at all.
    if sleep_state == "asleep" or not chat_switch.is_enabled():
        await bot.process_commands(message)
        return
    if not has_access(message.author):
        # He doesn't talk to this person, unless they insult him while someone
        # he does talk to has a conversation open here. Then he answers once.
        if message.guild and roast.is_provocation(message, bot.user):
            if mem.conversation_open(message.channel.id):
                await get_manager().heckle(message)
            else:
                roast.note_provocation(message)
        await bot.process_commands(message)
        return

    # Someone he talks to replies to a message from someone he doesn't talk to
    # and pings him on it: he answers that message, as a reply to it.
    if message.guild and await _answer_pinged_message(message, content):
        return

    addressed = _is_addressed_to_bob(message)

    # "Dismissed" from anyone he answers to ends the conversation in this
    # channel, whoever started it, and drops any reply still being written.
    # The softer endings ("thanks", "bye") only count from the person he is
    # talking with, so two members thanking each other don't cut him off.
    if (_is_stand_down(content) and (addressed or mem.conversation_open(message.channel.id))) or (
        addressed and _is_dismissal(content)
    ):
        mem.end_conversation(message.channel.id)
        # Cut off anything he is still typing, not just what he would send next.
        if _manager is not None:
            _manager.stand_down(message.channel.id)
        await message.reply("Understood. Standing down.")
        return

    if not addressed:
        await bot.process_commands(message)
        return

    mem.activate_conversation(message.channel.id, message.author.id)

    # "join vc" / "leave vc" / "say that out loud" / "voice status"
    from bob.voice.manager import get_voice_manager
    if await chat_hooks.handle_voice_phrase(message, content, get_voice_manager(bot)):
        return

    if not content:
        await message.reply("Yeah? What's up?")
        return

    manager = get_manager()
    await manager.handle(message, content)
    # Anyone who insulted him while he was busy gets one answer, after this reply.
    if message.guild:
        await manager.answer_pending_heckles(message.channel.id, {message.id})


# ── Run ───────────────────────────────────────────────────────────────────────
def run() -> None:
    bot.run(config.DISCORD_TOKEN, log_handler=None)
