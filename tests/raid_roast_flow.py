"""
After-raid roasts, end to end with fakes: queue, wait, channel lookup, pings one at a time,
restart resume, and the Owner being told when nothing could be posted.

Run:  DISCORD_TOKEN=x GROQ_API_KEY=x python tests/raid_roast_flow.py
"""

import asyncio
import os
import sys
import types
from unittest import mock

os.environ.setdefault("DISCORD_TOKEN", "x")
os.environ.setdefault("GROQ_API_KEY", "x")
os.environ["DISCORD_OWNER_USER_IDS"] = "1"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord  # noqa: E402

import config  # noqa: E402
from bob.features.fire_nation import raid_roast, website_raids  # noqa: E402

config.MERIT_HOME_GUILD_ID = 7
NOW = "2026-12-22T10:00:00Z"
PLAYERS = [
    {"name": f"P{i}", "side": "Attackers", "score": 1000 - i * 90, "kills": max(0, 12 - i * 2), "deaths": 1 + i, "assists": 1, "bestStreak": 2, "objectives": 0}
    for i in range(8)
]
RAID = {"id": "r1", "createdAt": NOW, "attackers": [website_raids.FIRE], "defenders": ["Enemy"], "winner": "Attackers",
        "gamemode": "Raid", "players": PLAYERS + [{"name": "E1", "side": "Defenders", "score": 5, "kills": 1, "deaths": 1}]}
FEED = {"raids": [RAID], "leaderboard": [{"name": p["name"]} for p in PLAYERS], "players": []}


class Chan:
    def __init__(self):
        self.id, self.name, self.sent = 55, "fire-nation-military-general", []

    def permissions_for(self, who):
        return types.SimpleNamespace(view_channel=True, send_messages=True)

    async def send(self, text, **k):
        self.sent.append(text)


class Guild:
    def __init__(self, ch):
        self.id, self.chunked, self.members, self.text_channels = 7, True, [], [ch]
        self.me = object()

    def get_channel(self, i):
        return None


class AI:
    def __init__(self, fail=False):
        self.fail = fail

    async def simple_complete(self, **k):
        if self.fail:
            raise RuntimeError("503 overloaded")
        return "that was a performance, and not the good kind."


async def go(ai, resume_sent=()):
    ch = Chan()
    guild = Guild(ch)
    bot = types.SimpleNamespace(get_guild=lambda i: guild)
    told = []
    states = {}

    async def set_state(rid, state, detail=""):
        states[rid] = (state, detail)

    async def tell(bot_, rid, why):
        told.append(why)

    real_sleep = asyncio.sleep
    with mock.patch.object(raid_roast, "_set_state", set_state), \
         mock.patch.object(raid_roast, "_tell_owner", tell), \
         mock.patch.object(raid_roast, "_mark_sent", mock.AsyncMock()), \
         mock.patch.object(raid_roast, "_already_sent", mock.AsyncMock(return_value=set(resume_sent))), \
         mock.patch.object(raid_roast, "_notes", mock.AsyncMock(return_value={})), \
         mock.patch.object(raid_roast, "_remember", mock.AsyncMock()), \
         mock.patch.object(website_raids, "get_links", mock.AsyncMock(return_value={})), \
         mock.patch("bob.app.get_manager", lambda: types.SimpleNamespace(ai=ai)), \
         mock.patch.object(raid_roast, "_wait_for_quiet", mock.AsyncMock()), \
         mock.patch("asyncio.sleep", lambda s: real_sleep(0)):
        await raid_roast.run(bot, RAID, FEED, delay=0)
    return ch.sent, told, states


async def main() -> int:
    bad = 0

    def check(name, ok, info=""):
        nonlocal bad
        bad += not ok
        print(("PASS" if ok else "FAIL"), name, info)

    sent, told, states = await go(AI())
    check("posts several roasts", len(sent) >= 3, f"{len(sent)} sent: {sent[:2]}")
    check("marks done", states.get("r1", ("",))[0] == "done", str(states))
    check("no owner alert on success", not told)

    sent, told, states = await go(AI(fail=True))
    check("AI down: nothing posted, owner told why", not sent and told and "AI" in told[0], str(told))
    check("AI down: marked failed", states["r1"][0] == "failed")

    sent, told, states = await go(AI(), resume_sent={"p7"})
    check("resume skips players already pinged", all("P7" not in m for m in sent))
    print(f"\n{'all passed' if not bad else str(bad) + ' failed'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
