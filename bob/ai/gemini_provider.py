"""Gemini provider — Google AI Studio's OpenAI-compatible endpoint (what Jarvis used)."""
import asyncio
import logging
import re
import time

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI

import config
from .base import AIResponse
from .openai_provider import OpenAIProvider

logger = logging.getLogger("discord")

_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"

# Model → monotonic time it can be used again. Shared by every provider
# instance (chat and background), since the quota is per API key and model.
_unavailable_until: dict[str, float] = {}


class AIQuotaExhausted(Exception):
    """Every configured model is out of quota. `user_message` is safe to show in chat."""

    status_code = 429

    def __init__(self, wait_seconds: float) -> None:
        hours, minutes = divmod(int(wait_seconds) // 60, 60)
        when = f"{hours}h {minutes}m" if hours else f"{max(minutes, 1)}m"
        self.user_message = (
            f"I'm out of Google AI quota on every model I can use — it resets in about {when}. "
            "Slash commands still work in the meantime."
        )
        super().__init__(self.user_message)


class AIBusy(Exception):
    """Every model was busy or slow just now. Never shown in chat: only the Owner is told, privately."""

    status_code = 503


class _DailyQuota(Exception):
    """A 429 for a per-day quota: waiting a few seconds and retrying cannot help."""

    def __init__(self, wait_seconds: float) -> None:
        self.wait_seconds = wait_seconds
        super().__init__(f"daily quota exhausted for {wait_seconds:.0f}s")


def _daily_quota_wait(exc: Exception) -> float | None:
    """Seconds until a daily quota resets, or None if `exc` isn't a daily-quota 429."""
    if getattr(exc, "status_code", None) != 429:
        return None
    text = str(exc)
    delay = re.search(r"retryDelay['\"]?: ?['\"]?(\d+(?:\.\d+)?)s", text)
    wait = float(delay.group(1)) if delay else None
    if "PerDay" in text or (wait is not None and wait > 300):
        return wait or 3600.0
    return None


# How long one model gets to answer before the next one is tried. Measured on
# the free tier: a healthy model answers in 1-5 seconds, an overloaded one can
# sit for half a minute.
REQUEST_TIMEOUT_SECONDS = 20.0
# How long a model is left alone after it was overloaded or timed out.
BUSY_COOLDOWN_SECONDS = 15.0
# After this long spent on models that failed, no further model is started:
# five slow models in a row would otherwise keep someone waiting 100 seconds.
MAX_TOTAL_SECONDS = 45.0
# When every model comes back overloaded, the whole list is tried again after
# these pauses (seconds) before the reply is given up on.
SWEEP_RETRY_DELAYS = (2.0, 5.0)
MAX_SWEEPS = 3


def _short_wait(exc: Exception) -> float:
    """Seconds a per-minute 429 asks us to wait, capped — the next model is used meanwhile."""
    delay = re.search(r"retryDelay['\"]?: ?['\"]?(\d+(?:\.\d+)?)s", str(exc))
    return min(max(float(delay.group(1)), 5.0), 60.0) if delay else BUSY_COOLDOWN_SECONDS


# Added to the system prompt when Groq writes the reply, so it sounds and acts like the usual bot.
BACKUP_STYLE_NOTE = (
    "## Important\n"
    "Everything above applies exactly as written. Answer exactly the way the same assistant would: same personality, "
    "same tone, same length and formatting, same rules. Never mention which model or service is writing this. "
    "Call tools only through the tool-call interface, never by writing a call out as text, and never invent a tool "
    "result: if no tool was run, do not claim anything was done."
)


class GeminiProvider(OpenAIProvider):
    def __init__(self) -> None:
        self.client = AsyncOpenAI(
            base_url=_GEMINI_BASE_URL,
            api_key=config.GOOGLE_API_KEY,
            max_retries=0,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        self.model = config.get_model()
        # Tried in order after self.model. Background work narrows this to
        # the lite models so it never spends the chat models' quota.
        self.fallbacks: list[str] = list(config.GEMINI_FALLBACK_MODELS)
        self._backup = None  # a GroqProvider, created on first use
        logger.info(
            f"GeminiProvider initialized with model: {self.model} "
            f"(fallbacks: {', '.join(self.fallbacks) or 'none'})"
        )

    async def request_with_retries(self, operation, label="AI request", max_retries=3):
        # A spent daily quota can't be waited out, so it is surfaced at once.
        async def guarded():
            try:
                return await operation()
            except Exception as exc:
                wait = _daily_quota_wait(exc)
                if wait is not None:
                    raise _DailyQuota(wait) from exc
                raise

        # With other models to fall back on, waiting and retrying the same
        # one is the slow option: a busy model stays busy for a while, and the
        # next model usually answers within a second or two.
        if self.fallbacks:
            max_retries = 0
        return await super().request_with_retries(guarded, label, max_retries)

    async def chat(
        self,
        messages: list[dict],
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
        temperature: float = 0.75,
        max_tokens: int = 1024,
    ) -> AIResponse:
        """
        Chat on the configured model, moving straight down the fallbacks when
        one is out of quota, rate-limited, overloaded, slow or retired.
        """
        if config.AI_FORCE_BACKUP and config.GROQ_API_KEY:
            # Test switch: Groq answers everything, so its replies can be compared with Gemini's.
            forced = await self._backup_chat(messages, tools, tool_choice, temperature, max_tokens)
            if forced is not None:
                return forced
        candidates = list(dict.fromkeys([self.model, *self.fallbacks]))
        started = time.monotonic()
        last_error: Exception | None = None
        # Models this request marked busy because of a 5xx or a timeout. These
        # blips usually clear within seconds, so a retry pass is allowed to try
        # them again instead of giving up on the first sweep.
        transient: set[str] = set()

        for sweep in range(MAX_SWEEPS):
            now = time.monotonic()
            ready = [m for m in candidates if _unavailable_until.get(m, 0) <= now]
            if not ready:
                # Everything is cooling down. A short cool-down is only a guess
                # that the model is still busy, so the soonest one is tried
                # anyway rather than failing the reply outright.
                soonest = min(candidates, key=lambda m: _unavailable_until.get(m, 0))
                if _unavailable_until[soonest] - now <= 2 * 60:
                    ready = [soonest]

            for model in ready:
                if last_error is not None and time.monotonic() - started > MAX_TOTAL_SECONDS:
                    break
                try:
                    return await self._complete(model, messages, tools, tool_choice, temperature, max_tokens)
                except _DailyQuota as exc:
                    _unavailable_until[model] = time.monotonic() + exc.wait_seconds
                    logger.warning(
                        f"Gemini model {model} is out of daily quota for {exc.wait_seconds / 3600:.1f}h; trying the next model."
                    )
                except Exception as exc:
                    status = getattr(exc, "status_code", None)
                    is_transient = False
                    if status == 404:
                        # Retired or not available to this key.
                        cooldown, why = 24 * 3600, "is not available"
                    elif status == 429:
                        cooldown, why = _short_wait(exc), "is rate-limited"
                    elif status in {500, 502, 503, 504}:
                        cooldown, why, is_transient = BUSY_COOLDOWN_SECONDS, f"is overloaded (HTTP {status})", True
                    elif isinstance(exc, (APITimeoutError, APIConnectionError)):
                        cooldown, why, is_transient = BUSY_COOLDOWN_SECONDS, "did not answer in time", True
                    else:
                        raise
                    _unavailable_until[model] = time.monotonic() + cooldown
                    if is_transient:
                        transient.add(model)
                    last_error = exc
                    logger.warning(f"Gemini model {model} {why}; trying the next model.")

            # Every model that was tried just failed. If that was overload (not
            # quota), wait a moment and sweep again: 503s tend to clear in seconds.
            delay = SWEEP_RETRY_DELAYS[min(sweep, len(SWEEP_RETRY_DELAYS) - 1)]
            if (
                sweep + 1 >= MAX_SWEEPS
                or not transient
                or time.monotonic() - started + delay > MAX_TOTAL_SECONDS
            ):
                break
            logger.info(f"Every Gemini model was busy; trying again in {delay:.0f}s.")
            await asyncio.sleep(delay)
            for model in transient:
                _unavailable_until.pop(model, None)
            transient.clear()

        waits = [until - time.monotonic() for m, until in _unavailable_until.items() if m in candidates]
        if last_error is not None and (not waits or min(waits) <= 2 * 60):
            failure: Exception = AIBusy()
            failure.__cause__ = last_error
        else:
            failure = AIQuotaExhausted(max(min(waits), 60) if waits else 3600)

        backup = await self._backup_chat(messages, tools, tool_choice, temperature, max_tokens)
        if backup is not None:
            return backup
        raise failure

    async def _backup_chat(self, messages, tools, tool_choice, temperature, max_tokens) -> AIResponse | None:
        """The reply from the Groq backup when a key is set and Gemini has nothing to give; None otherwise."""
        if not config.GROQ_API_KEY:
            return None
        try:
            if self._backup is None:
                from .groq_provider import GroqProvider

                self._backup = GroqProvider()
                self._backup.model = config.GROQ_BACKUP_MODEL
            # Gemini's tool-call bookkeeping (thought signatures) means nothing to Groq.
            clean = []
            for m in messages:
                if m.get("tool_calls"):
                    m = {**m, "tool_calls": [{k: v for k, v in tc.items() if k != "extra_content"} for tc in m["tool_calls"]]}
                if m.get("role") == "system":
                    m = {**m, "content": f"{m['content']}\n\n{BACKUP_STYLE_NOTE}"}
                clean.append(m)
            try:
                response = await self._backup.chat(clean, tools, tool_choice, temperature, max_tokens)
            except Exception as exc:
                # Llama sometimes writes a tool call it can't format; asking again usually fixes it.
                if getattr(exc, "status_code", None) == 400 and tools:
                    response = await self._backup.chat(clean, tools, tool_choice, temperature, max_tokens)
                else:
                    raise
            logger.warning(f"Gemini had nothing to give; answered with Groq ({config.GROQ_BACKUP_MODEL}).")
            return response
        except Exception as exc:
            logger.warning(f"Groq backup failed too: {exc}")
            return None
