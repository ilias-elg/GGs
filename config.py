"""
Central configuration — reads all environment variables in one place.
Never import secrets from here into AI context.
"""
import os
import re
from dotenv import load_dotenv

load_dotenv()

# ─── Discord ──────────────────────────────────────────────────────────────────
DISCORD_TOKEN: str = os.getenv("DISCORD_TOKEN", "")

# ─── AI Provider ──────────────────────────────────────────────────────────────
# AI_PROVIDER: groq | openai | anthropic | gemini
AI_PROVIDER: str = os.getenv("AI_PROVIDER", "groq").lower()
# AI_MODEL: leave empty to use the provider default
AI_MODEL: str = os.getenv("AI_MODEL", "")

GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "")
# With AI_PROVIDER=gemini, a GROQ_API_KEY also turns on an automatic backup: when
# every Gemini model is overloaded or out of quota, the reply is written by this
# Groq model instead of not being written at all.
# Test switch: AI_FORCE_BACKUP=true makes Groq answer every message (Gemini is
# only used if Groq fails), to compare the two. Leave it off normally.
AI_FORCE_BACKUP: bool = os.getenv("AI_FORCE_BACKUP", "false").lower() == "true"
GROQ_BACKUP_MODEL: str = os.getenv("GROQ_BACKUP_MODEL", "llama-3.3-70b-versatile")
OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")

# ─── Conversation ─────────────────────────────────────────────────────────────
# What people call him in chat to get his attention ("archivist, how many air
# are on?"), comma-separated. @mentions and DMs always work as well.
CALL_NAMES: list[str] = [
    n.strip().lower() for n in os.getenv("BOT_CALL_NAMES", "grand archivist,archivist").split(",") if n.strip()
]
# "fire bot" always counts as his name, even when BOT_CALL_NAMES is set without it.
if "fire bot" not in CALL_NAMES:
    CALL_NAMES.insert(0, "fire bot")
# The same names as one regex alternative, longest first, any spacing allowed.
CALL_NAME_PATTERN: str = "(?:" + "|".join(
    r"\s+".join(re.escape(word) for word in name.split())
    for name in sorted(CALL_NAMES or ["archivist"], key=len, reverse=True)
) + ")"
# How replies refer to calling him, e.g. 'say "archivist, join vc"'.
CALL_NAME: str = (CALL_NAMES or ["archivist"])[-1]
# Roasting: after a website raid card is posted, he waits this long, then
# pings the worst (and best) Fire players one at a time in the military
# general channel. RAID_ROAST_CHANNEL_ID overrides the channel lookup by name.
RAID_ROASTS_ENABLED: bool = os.getenv("RAID_ROASTS_ENABLED", "true").lower() == "true"
RAID_ROAST_DELAY_SECONDS: int = int(os.getenv("RAID_ROAST_DELAY_SECONDS", "900"))
RAID_ROAST_CHANNEL_ID: int = int(os.getenv("RAID_ROAST_CHANNEL_ID", "0") or 0)
MAX_CONTEXT_MESSAGES: int = int(os.getenv("MAX_CONTEXT_MESSAGES", "5"))
MAX_TOOL_ROUNDS: int = int(os.getenv("MAX_TOOL_ROUNDS", "5"))
MEMORY_ENABLED: bool = os.getenv("MEMORY_ENABLED", "true").lower() == "true"
# After Bob is addressed, keep the conversation open for natural follow-ups
# from the same person. This avoids requiring "Bob" in every message while
# preventing the bot from replying to every message in a busy channel.
AUTO_FOLLOW_UPS: bool = os.getenv("AUTO_FOLLOW_UPS", "true").lower() == "true"
CONVERSATION_TTL_SECONDS: int = int(os.getenv("CONVERSATION_TTL_SECONDS", "1200"))
# Expose every Discord tool in guild conversations so natural language such as
# "delete the raid VC" cannot be blocked by a brittle keyword classifier.
# Tool calls are still permission-checked and mutation calls are confirmed.
FULL_DISCORD_TOOLS: bool = os.getenv("FULL_DISCORD_TOOLS", "false").lower() == "true"
# When true, Bob receives every tool that is available for the current
# conversation instead of relying on keyword intent detection.
FULL_TOOLSET: bool = os.getenv("FULL_TOOLSET", "false").lower() == "true"

# ─── General outside-Discord tasks ───────────────────────────────────────────
# Disabled by default. When enabled, only the listed Discord user IDs may ask
# Bob to run a single, non-shell command inside the configured workspace.
LOCAL_TASKS_ENABLED: bool = os.getenv("LOCAL_TASKS_ENABLED", "false").lower() == "true"
LOCAL_TASK_WORKSPACE: str = os.getenv(
    "LOCAL_TASK_WORKSPACE",
    os.path.dirname(os.path.abspath(__file__)),
)
LOCAL_TASK_USER_IDS: frozenset[int] = frozenset(
    int(value.strip())
    for value in os.getenv("LOCAL_TASK_USER_IDS", "").split(",")
    if value.strip().isdigit()
)
LOCAL_TASK_TIMEOUT_SECONDS: int = int(os.getenv("LOCAL_TASK_TIMEOUT_SECONDS", "30"))

# ─── Web Search ───────────────────────────────────────────────────────────────
WEB_SEARCH_ENABLED: bool = os.getenv("WEB_SEARCH_ENABLED", "true").lower() == "true"
# Optional: set to "brave" or "serpapi" with WEB_SEARCH_API_KEY for better results
SEARCH_ENGINE: str = os.getenv("SEARCH_ENGINE", "duckduckgo").lower()
WEB_SEARCH_API_KEY: str = os.getenv("WEB_SEARCH_API_KEY", "")

# ─── Voice ────────────────────────────────────────────────────────────────────
VOICE_JOIN_SOUND_ENABLED: bool = os.getenv("VOICE_JOIN_SOUND_ENABLED", "false").lower() == "true"
VOICE_JOIN_SOUND_PATH: str = os.getenv("VOICE_JOIN_SOUND_PATH", "")
TTS_ENABLED: bool = os.getenv("TTS_ENABLED", "false").lower() == "true"

# ─── Fire Nation ranks, merits, knowledge, voice (ported from Jarvis) ────────
# Env names match Jarvis's where they mean the same thing, so its values can
# be copied straight across.

def _first_env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _id_set(*names: str) -> frozenset[int]:
    return frozenset(
        int(value.strip())
        for value in _first_env(*names).split(",")
        if value.strip().isdigit()
    )


HR_ROLE_NAME = "HR"
ADVISOR_ROLE_NAME = "Advisor"
ROYALTY_ROLE_NAME = "Royalty"

FIRE_RED = 0xB91C1C
FIRE_ORANGE = 0xF97316

# Discord roles that make someone an HR of the Fire Nation itself — Captain /
# Commander and everything above. Bob addresses these people by their rank.
# Matched by name, so it works in any server that uses the same role names.
HR_TITLE_ROLE_NAMES: frozenset[str] = frozenset(
    name.strip().lower()
    for name in (
        _first_env("HR_TITLE_ROLE_NAMES")
        or "Lead,Lord,Royalty,Prince,Princess,Advisor,General,Admiral,Captain,Commander"
    ).split(",")
    if name.strip()
)

OWNER_USER_IDS: frozenset[int] = _id_set("DISCORD_OWNER_USER_IDS")
SECOND_IN_COMMAND_USER_IDS: frozenset[int] = _id_set("DISCORD_SECOND_IN_COMMAND_USER_IDS")
HR_ROLE_IDS: frozenset[int] = _id_set("DISCORD_HR_ROLE_IDS")
# Every merit action is audit-logged to this channel.
OWNER_LOG_CHANNEL_ID: int = int(_first_env("DISCORD_OWNER_LOG_CHANNEL_ID") or 0)
# Fire Nation Military. Once a day, anyone no longer in this server is taken
# off the leaderboard.
MERIT_HOME_GUILD_ID: int = int(_first_env("MERIT_HOME_GUILD_ID") or 1528551123240095854)
# Channels where "... Concluded" posts are read and turned into an approval
# card in the owner log channel. Empty = automatic counting is off.
MERIT_CONCLUSION_CHANNEL_IDS: frozenset[int] = _id_set("MERIT_CONCLUSION_CHANNEL_IDS")
# Drill log and events channels (can be in other servers). Posts there need no
# "Concluded" title: the author is the host, and "Co-host:", "Attendees:" and
# "Spectators:" lines are counted. Empty = off.
# Division servers, for the /leaderboard NF and EL boards (merits are filtered
# by the server they were logged in). Northern Fleet / Eastern Legion.
MERIT_NF_GUILD_ID: int = int(_first_env("MERIT_NF_GUILD_ID") or 1548830086827090000)
MERIT_EL_GUILD_ID: int = int(_first_env("MERIT_EL_GUILD_ID") or 1529805326994509967)
MERIT_DRILL_CHANNEL_IDS: frozenset[int] = _id_set("MERIT_DRILL_CHANNEL_IDS") or frozenset({1529805328865296421})  # EL
# MTR trainings channel. Found automatically (a "trainings" channel in the server named MTR); set the ID only to override.
MERIT_TRAINING_CHANNEL_IDS: frozenset[int] = _id_set("MERIT_TRAINING_CHANNEL_IDS")
MERIT_EVENT_CHANNEL_IDS: frozenset[int] = _id_set("MERIT_EVENT_CHANNEL_IDS") or frozenset({1548830091306467345})  # NF
# The Fire Nation website's raid results feed. Each new raid Fire fought in
# becomes an approval card for raid merits. Empty = turned off.
RAID_RESULTS_API_URL: str = _first_env("RAID_RESULTS_API_URL") if "RAID_RESULTS_API_URL" in os.environ else (
    "https://fire-nation-website.vercel.app/api/raids"
)
# Secret the website accepts (X-Raid-Bot-Token header) in place of a same-origin
# page request, so the bot can read /api/raids. Must match the website's RAID_BOT_TOKEN.
RAID_RESULTS_API_TOKEN: str = _first_env("RAID_RESULTS_API_TOKEN")
# The page people open to check a raid; used as the proof link.
RAID_RESULTS_PAGE_URL: str = _first_env("RAID_RESULTS_PAGE_URL") or "https://fire-nation-website.vercel.app/src/pages/raids"
# Every request makes the website fetch from its own data source, so the feed
# is mainly checked after a "Raid Concluded" post or /raidcheck. This is only
# the safety-net interval (0 = no timer at all; never below 10 minutes).
RAID_RESULTS_POLL_SECONDS: int = int(_first_env("RAID_RESULTS_POLL_SECONDS") or 6 * 3600)
# Slash commands registered to one guild appear instantly; global ones can
# take up to an hour.
# Optional: exact ID of the Guarding channel; otherwise any channel named like "guarding" in the home server is used.
GUARDING_CHANNEL_ID: int = int(_first_env("GUARDING_CHANNEL_ID") or 1528554465060327474)
TEST_GUILD_ID: int = int(_first_env("DISCORD_TEST_GUILD_ID") or 0)

# Models to fall back to, in order, when the chat model runs out of its
# daily free-tier quota (each model has its own). 3.6 comes before 3.7
# because it answers in about a second where 3.7 often takes ten or more.
GEMINI_FALLBACK_MODELS: list[str] = [
    m.strip()
    for m in (
        _first_env("GEMINI_FALLBACK_MODELS")
        or "gemini-3.6-flash,gemini-3.7-flash,gemini-flash-latest,gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    ).split(",")
    if m.strip()
]

# Postgres connection string for the merit ledger (Neon, Supabase, Railway…).
# Pointing this at Jarvis's database carries its merit data over as-is.
DATABASE_URL: str = _first_env("DATABASE_URL")

# Runtime state (access list, standing orders, greetings, added knowledge,
# cached voice clips). Must survive restarts and redeploys.
DATA_DIR: str = _first_env("BOT_DATA_DIR", "JARVIS_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data"
)

# Google AI Studio key. Spoken voice lines use Gemini text-to-speech (without
# a key Bob can still join voice, he just can't talk), and AI_PROVIDER=gemini
# uses the same key for chat.
GOOGLE_API_KEY: str = _first_env("GOOGLE_API_KEY")
TTS_MODEL: str = _first_env("TTS_MODEL", "JARVIS_TTS_MODEL")
TTS_VOICE: str = _first_env("TTS_VOICE", "JARVIS_TTS_VOICE") or "Algenib"
TTS_DELIVERY: str = _first_env("TTS_DELIVERY") or (
    "Speak in a low, calm, dry and confident male voice. Read this line:"
)
# Ordinary text channels to treat as announcement channels (read aloud in voice).
ANNOUNCEMENT_CHANNEL_IDS: frozenset[int] = _id_set(
    "ANNOUNCEMENT_CHANNEL_IDS", "JARVIS_ANNOUNCEMENT_CHANNEL_IDS"
)
# Comma-separated direct image URLs to cycle the avatar through every 4 hours.
AVATAR_URLS: list[str] = [
    url.strip()
    for url in _first_env("AVATAR_URLS", "JARVIS_AVATAR_URLS").split(",")
    if url.strip()
]

# ─── Default models per provider ──────────────────────────────────────────────
_PROVIDER_DEFAULTS: dict[str, str] = {
    "groq": "groq/compound",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-5-haiku-20241022",
    "gemini": "gemini-3.8-flash",
}


def get_model() -> str:
    """Return the configured model, falling back to the provider's recommended default."""
    if AI_PROVIDER == "gemini" and not AI_MODEL:
        # Jarvis's variable name, so its settings carry over unchanged.
        return _first_env("GEMINI_MODEL") or _PROVIDER_DEFAULTS["gemini"]
    return AI_MODEL or _PROVIDER_DEFAULTS.get(AI_PROVIDER, "groq/compound")


# Fast/cheap model used for background tasks (memory extraction, summarization).
# Keeps the main quota free for real conversations.
AI_BACKGROUND_MODEL: str = os.getenv("AI_BACKGROUND_MODEL", "")

_BACKGROUND_DEFAULTS: dict[str, str] = {
    "groq": "groq/compound-mini",   # smaller/faster model for cheap background calls
    "openai": "gpt-4o-mini",
    "anthropic": "claude-3-haiku-20240307",
}
# Each Gemini model has its own free-tier quota, so background tasks get a
# lite model of their own instead of spending the chat model's requests.
_BACKGROUND_DEFAULTS["gemini"] = "gemini-3.5-flash-lite"


def get_background_model() -> str:
    """Return the lightweight model for background AI tasks."""
    return AI_BACKGROUND_MODEL or _BACKGROUND_DEFAULTS.get(AI_PROVIDER, get_model())


def validate() -> list[str]:
    """Return a list of configuration error messages. Empty = all good."""
    errors: list[str] = []

    if not DISCORD_TOKEN:
        errors.append("DISCORD_TOKEN is missing from .env")

    if AI_PROVIDER == "groq" and not GROQ_API_KEY:
        errors.append("GROQ_API_KEY is missing (required when AI_PROVIDER=groq)")
    elif AI_PROVIDER == "openai" and not OPENAI_API_KEY:
        errors.append("OPENAI_API_KEY is missing (required when AI_PROVIDER=openai)")
    elif AI_PROVIDER == "gemini" and not GOOGLE_API_KEY:
        errors.append("GOOGLE_API_KEY is missing (required when AI_PROVIDER=gemini)")
    elif AI_PROVIDER == "anthropic" and not ANTHROPIC_API_KEY:
        errors.append("ANTHROPIC_API_KEY is missing (required when AI_PROVIDER=anthropic)")
    elif AI_PROVIDER not in _PROVIDER_DEFAULTS:
        errors.append(
            f"Unknown AI_PROVIDER '{AI_PROVIDER}'. Valid options: groq, openai, anthropic, gemini"
        )

    return errors
