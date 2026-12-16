# Fire Nation Bot

The Grand Archivist is a conversational Discord agent for the Fire Nation with:

- natural follow-up conversations for 20 minutes after he is addressed;
- short-term channel context plus persistent user/server memories;
- Roblox profile lookups, web search, webpage reading, vision, voice, and Discord tools;
- an automatic and manual merit system with current and all-time leaderboards;
- safe deterministic tools for calculations and current time;
- confirmation-gated Discord mutations and optional local workspace tasks.

He answers to **"archivist"** or **"grand archivist"** (set with `BOT_CALL_NAMES`), @mentions and DMs — and only from the Owner, the Fire Lord and his access list. "Dismissed" from any of them ends the conversation at once, even mid-reply.

## Layout

```
main.py            entry point the host runs — only starts bob/app.py
config.py          every setting, read from .env
requirements.txt   exact versions (the host reinstalls on every start)
bob/
  app.py           the Discord client: startup, and deciding which messages he answers
  owner_alerts.py  errors are DMed to the Owner instead of shown in the channel
  ai/              model providers (Gemini, Groq, OpenAI, Anthropic)
  conversation/    the chat pipeline: prompt building, tool loop, memory
  tools/           the functions the AI can call
  voice/           the voice connection and speech queue
  features/
    fire_nation/     merits, conclusions, ranks, knowledge base, standing orders, voice, tone, diagnostics
      commands/      slash commands, one cog per area: merits.py, admin.py, voice.py
docs/              reference material (damage calculator spreadsheet)
data/              runtime state and the local database, created on first run — not in git
```

To add a new area of slash commands, add a cog in `bob/features/fire_nation/commands/` that subclasses `FireNationCog` (it gets `self.bot`, `self.voice_manager` and the shared error handler) and list it in `COGS` in that folder's `__init__.py`.

## Optional local workspace tasks

Local execution is disabled by default. To enable it, add these values to `.env`:

```env
LOCAL_TASKS_ENABLED=true
LOCAL_TASK_USER_IDS=123456789012345678
LOCAL_TASK_WORKSPACE=C:\path\to\the\workspace
```

Only the listed Discord user IDs, or a server administrator, can request local tasks. Commands run without a shell, stay inside `LOCAL_TASK_WORKSPACE`, have a timeout, and require a follow-up `yes` confirmation from the requesting user. With this enabled, he also gets workspace tools for listing, reading, searching, writing, and deleting files; writes and deletes require confirmation.

## Conversation controls

```env
BOT_CALL_NAMES=grand archivist,archivist
AUTO_FOLLOW_UPS=true
CONVERSATION_TTL_SECONDS=1200
MAX_CONTEXT_MESSAGES=5
```

Set `AUTO_FOLLOW_UPS=false` if he should only answer DMs, mentions, or messages containing one of his call names.

`FULL_DISCORD_TOOLS=true` gives him the complete Discord toolset in server conversations, so natural requests such as “make a new VC” are routed to the real channel-management tools. `FULL_TOOLSET=true` exposes every built-in tool instead of choosing them by intent. Both are off by default; Discord permissions and confirmation gates apply either way.

## Merits, ranks, knowledge and voice

Slash commands:

| Command | Who | What |
| --- | --- | --- |
| `/merits` | everyone | A member's current and all-time totals, or the leaderboard |
| `/leaderboard board:` | everyone | The **Current** leaderboard (since the last reset) or the **All Time** one |
| `/addmerit exam` / `training` / `event` | HR+ | +1 to the host and the counted pings in the pasted conclusion; a co-host gets an extra 0.5; spectators get 1 |
| `/addmerit bonus` | HR+ | 0.1–50 bonus with a reason |
| `/removemerit` | Advisor+ | Remove merits |
| `/setmerit` | Owner / Fire Lord | Set a member's current merit total to an exact value (0 clears it); the difference is recorded in the ledger and logged |
| `/merithistory`, `/addknowledge`, `/reloadknowledge` | HR+ | Ledger history; knowledge base entries |
| `/robloxlink set` / `remove` / `list` | HR+ | Match Roblox names on the raid results site to members |
| `/raidcheck` | Advisor+ | Check the website for new raid results now |
| `/createhr`, `/createadvisor` | Royalty+ | Create the rank roles (no Discord permissions) |
| `/createroyalty`, `/resetdata`, `/diagnostics` | Owner / Fire Lord | Role, reset the current leaderboard (backup posted first), system check |
| `/access add` / `remove` / `list` | Owner / Fire Lord | Who he holds conversations with (also: "archivist, talk to @user") |
| `/cleanup` | Owner / Fire Lord | Delete his own messages from the last 10 minutes (or `minutes:`) in a channel, or with `server:` in every channel of any server he is in |
| `/inactivity preview` / `warn` / `status` / `kick` / `cancel` / `exempt` | Owner / Fire Lord | Find members with no merits gained in `days:` (default 30), DM them a warning with a `grace_days:` countdown (default 7), then remove those who still earned nothing (each removed member is DMed how to get back in). Warn and kick each need a button confirmation; bots, HR+ ranks, the exempt list and recent joiners are never touched; people whose DMs are closed are skipped unless `include_no_dm` |
| `/voice join` / `leave` / `say` / `status` / `greeting …` | Owner, Fire Lord, access list | Voice — works from any server he shares with you |

Ranks: Owner and Fire Lord come from the user IDs below; Royalty, Advisor and HR are Discord roles with exactly those names. Merits live in Postgres (`DATABASE_URL`, table `merit_awards`). Every award, removal and reset is posted to the owner log channel.

**Conclusion posts.** Posts titled "... Exam/Training/Event Concluded" in the channels listed in `MERIT_CONCLUSION_CHANNEL_IDS` are counted automatically: he posts an Approve / Reject card in the owner log channel and records it once someone with the rank approves. The author is the host. What counts:

| Post | Earns the merit | Gets nothing |
| --- | --- | --- |
| Exam / induction (1) | `Co-host:`, `Guards:` | `Passed:` |
| Training (1) | `Co-host:`, `Attendees:` | winners, teams |
| Event (1) | every ping | — |

Any post can also have a `Spectators:` line (or "thanks @a @b for spectating"): those people get **1 merit** whatever the activity pays. The person pinged after "Co-host" gets +0.5 on top. Anyone who is not a member of the home server is left out. `/addmerit` reads the pasted conclusion the same way, and its `spectated_by` option adds spectators that are not on the post.

**Website raids.** He reads the raid results feed (`RAID_RESULTS_API_URL`, the Fire Nation website's `/api/raids`) only when a raid has happened: a few minutes after a "Raid Concluded" post in a conclusion channel (at 2, 5, 10, 20 and 40 minutes, stopping once the raid appears), when an Advisor+ runs `/raidcheck`, at startup, and every 6 hours as a safety net — and never more than once a minute. Every request makes the website fetch from its own data source, which is why he doesn't poll. Each new raid Fire fought in becomes an approval card in the owner log channel: every Fire player on Fire's side gets **1 merit for attending, +1 if Fire won** (so 2 for a win, 1 for a loss or tie) once an Advisor or above approves; in an alliance only Fire's own players count. Roblox names are matched to Fire Nation Military members by any word of their nickname, display name or username; players who match nobody (or more than one person) are listed on the card instead. `/robloxlink set roblox_name member` (HR+) links a Roblox name that differs from someone's Discord name — approving re-reads the raid, so linking before approving is enough. Raids already on the site when the feature first runs are treated as handled, and each raid is recorded once at most.

**Roasting.** He is a roasting machine, but with fixed rules (`roast.py`): never the Owner, never the Fire Nation as a whole (members are fair game), never slurs or jokes about race or any other protected trait; roasts aim at gameplay, raid stats and what people say, must be original, and are sized to what they answer. He answers to "fire bot", "archivist" and "grand archivist", @mentions and replies to him, and several people can talk to him at once (each has their own follow-up window; messages aimed at someone else are ignored). Someone off the access list is only ever answered when they insult him while someone with access has a conversation open in that channel; each insult is answered once, and again only if they insult him again (25 s cooldown, 4 per 10 min). Insults that landed earlier are answered once when someone with access next calls him.

**Groq backup.** With `AI_PROVIDER=gemini`, setting `GROQ_API_KEY` turns on an automatic backup: when every Gemini model is overloaded or out of quota, that reply is written by Groq (`GROQ_BACKUP_MODEL`, default `llama-3.3-70b-versatile`) instead of not being written at all. Gemini is still tried first, with retries. The backup gets the same prompt plus a short note to act exactly like the usual bot. `AI_FORCE_BACKUP=true` is a test switch that makes Groq answer everything so the two can be compared; leave it off normally.

**Posting.** `/post [channel] [channel_id]` (Owner and Fire Lord) opens a text box and the bot posts whatever you type there, formatting intact (headings, bold, underline, code blocks, bullets, emojis, mentions of users and roles, @everyone and @here). Anything over 2000 characters is split at line breaks into several messages. Give `channel_id` to post in another server he is in.

**Conversation switch.** `/chat on|off|status` (Owner and Fire Lord) turns his conversation off and on: off, he answers no chat and no hecklers, and cuts off any reply in progress, typed or spoken in voice; slash commands, alerts, voice and the after-raid roasts keep working. It is saved in `data/chat-disabled`, so it survives restarts.

**After-raid roasts.** When a new website raid Fire fought in is posted in the log, he waits `RAID_ROAST_DELAY_SECONDS` (default 900), then in the military general channel (found by name, or `RAID_ROAST_CHANNEL_ID`) pings up to 6 of the worst Fire players one at a time and roasts them from their raid stats and whole raid history on the website, mixing in up to 2 shout-outs for the best. Gaps are 2.5 to 7 minutes, shorter in a busy channel and longer in a dead one. He remembers what he last said to each player (`raid_player_notes`) so he doesn't repeat himself. `RAID_ROASTS_ENABLED=false` turns it off.

**Raid and guard DMs.** `/raidalert [note]` (HR+) DMs everyone with the `RaidDm` role once, and DMs `SpamRaidDm` members every 2 minutes (max 30 minutes) until they press the button on the latest DM. Any message in the Guarding channel DMs everyone with the `GuardDm` role (optional `GUARDING_CHANNEL_ID`; otherwise the channel is found by name). 7 minutes after `/raidalert`, the bot joins the "general" voice channel of the "[TSB] Fire" server and sounds a war-herald call ("FIRE IS GETTING RAIDED!!!! JOIN THE SERVER AND DEFEND YOU PUNKS!") in a furious, booming voice, then does the same in the "raid" voice channel of the home server. Website raid wins now pay 3 merits (1 attending + 2 win).

**Leaderboards.** `/resetdata` starts the current leaderboard over; nothing is deleted — the rows are stamped with the reset time and stay on the all-time leaderboard. Once a day at midnight UTC, anyone who is no longer in the home server (`MERIT_HOME_GUILD_ID`, Fire Nation Military by default) is taken off both; their records move to `merit_awards_archive`.

The same merit actions work in conversation ("archivist, give narek 2 bonus merits for carrying the raid"), with the same rank checks. The Owner and Fire Lord can also give him standing orders ("from now on keep replies short"), which are saved and applied to every later conversation.

`bob/features/fire_nation/fire-nation-knowledge.txt` is the knowledge base; sections whose `ALIASES` match a message are added to that reply's context. Entries added with `/addknowledge` are stored in the data directory.

**Voice.** He greets the Owner, Fire Lord, access-list members and anyone given a custom greeting when they join his channel, reads announcement-channel posts aloud, and leaves after 15 minutes alone. `/voice say` picks its tone from how the text is written (capitals, `!!`, `...`, emoji, a leading `[whisper]` tag) unless a `tone:` is chosen. "archivist, join vc", "leave vc", "say that out loud" and "voice status" work from chat. "archivist, go to sleep" / "archivist, wake up" take him offline and back. Voice needs discord.py 2.7+ with `davey` (Discord's DAVE encryption) and libopus on the host — `/diagnostics` checks both.

```env
DISCORD_OWNER_USER_IDS=123456789012345678
DISCORD_SECOND_IN_COMMAND_USER_IDS=123456789012345678
DISCORD_OWNER_LOG_CHANNEL_ID=123456789012345678
DATABASE_URL=postgresql://user:password@host/dbname   # Neon, Supabase, Railway…
MERIT_CONCLUSION_CHANNEL_IDS=                # channels whose "... Concluded" posts are counted
MERIT_DRILL_CHANNEL_IDS=                     # drill log channel(s): Co-host / Attendees / Spectators posts are counted
MERIT_NF_GUILD_ID=                           # Northern Fleet server ID (/leaderboard division NF)
MERIT_EL_GUILD_ID=                           # Eastern Legion server ID (/leaderboard division EL)
MERIT_EVENT_CHANNEL_IDS=                     # events channel(s): same format
# Optional
MERIT_HOME_GUILD_ID=                         # default: Fire Nation Military
RAID_RESULTS_API_URL=                        # default: the Fire Nation website's /api/raids; set it empty to turn off
RAID_RESULTS_API_TOKEN=                      # secret the website's RAID_BOT_TOKEN must match; lets the bot past its /api/raids access check
RAID_RESULTS_POLL_SECONDS=21600              # safety-net check interval; 0 = none
DISCORD_HR_ROLE_IDS=                         # extra role IDs that count as HR
DISCORD_TEST_GUILD_ID=                       # register slash commands to one server instantly
GOOGLE_API_KEY=                              # Gemini chat and text-to-speech
AI_PROVIDER=gemini
GEMINI_MODEL=
GEMINI_FALLBACK_MODELS=                      # comma-separated; tried in order when a model is busy or out of quota
TTS_VOICE=Algenib                            # audition others with /diagnostics tts:True voice:<name>
TTS_MODEL=                                   # default: the first flash TTS model the key can see
TTS_DELIVERY=                                # default style direction placed before each spoken line
ANNOUNCEMENT_CHANNEL_IDS=                    # ordinary text channels to read aloud like announcement channels
AVATAR_URLS=                                 # image URLs to rotate the avatar through every 4 hours
BOT_DATA_DIR=                                # default: ./data
```

Runtime state lives in `data/`: `roblox_monitor.db` (chat history and memories; the name is historical — moved here automatically from the project folder by older versions), `bot-access.txt` (one user ID per line), `standing-orders.json`, `voice-greetings.json`, `knowledge-additions.txt` and cached voice clips. Optional artwork goes in `assets/`: `avatar-online.gif|png`, `avatar-offline.png` (shown while asleep or shut down) and `banner.gif|png`.

## Talking instead of typing
Every slash command also works in chat (`set_merit`, `get_leaderboard`, `raid_alert`, `chat_switch`, `create_rank_role`, `add_knowledge`, `reload_knowledge`, `cleanup_messages`, `run_diagnostics`, `voice_say`, `voice_status`, voice greetings, Roblox links, plus the tools that already existed). Same rank rules; risky ones (`set_merit`, `raid_alert`, `cleanup_messages`, `create_rank_role`) ask for a "yes" first, and someone who isn't allowed is refused without being asked.

Tests: `python tests/e2e_tools.py` runs the real conversation loop and tool dispatch with fake Discord and a scripted model (52 cases). Run `E2E_LIVE=1 python tests/e2e_tools.py` on the panel's Shell with the real keys set to check that the real Gemini/Groq picks the right tool for each phrase.
