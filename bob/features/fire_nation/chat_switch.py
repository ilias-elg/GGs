"""
The on/off switch for his conversation (/chat on, /chat off).

Off: he doesn't answer chat at all — not when called by name, @mentioned or
messaged, and not the heckle replies either. Slash commands, the raid alerts,
voice and the automatic features keep working. The setting is saved in the data
folder, so it survives restarts.
"""

import logging
import os

import config

logger = logging.getLogger("discord")

_PATH = os.path.join(config.DATA_DIR, "chat-disabled")
_enabled = not os.path.exists(_PATH)


def is_enabled() -> bool:
    return _enabled


def set_enabled(value: bool) -> None:
    global _enabled
    _enabled = value
    try:
        if value:
            if os.path.exists(_PATH):
                os.remove(_PATH)
        else:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            open(_PATH, "w").close()
    except OSError as e:
        logger.warning(f"Could not save the chat switch ({'on' if value else 'off'}): {e}")
