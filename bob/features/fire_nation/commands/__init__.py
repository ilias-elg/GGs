"""
Slash commands and gateway listeners for the Fire Nation features, one cog per
area. Every rule lives in the feature modules (merit.py, ranks.py, voice.py);
the handlers here only parse options, call those, and format the reply.
"""

from .admin import AdminCommands
from .alerts import AlertCommands
from .chat import ChatCommands
from .inactivity import InactivityCommands
from .merits import MeritCommands
from .post import PostCommands
from .raids import RaidResultsCommands
from .voice import VoiceCommands

COGS = (AlertCommands, MeritCommands, InactivityCommands, RaidResultsCommands, AdminCommands, VoiceCommands, ChatCommands, PostCommands)
