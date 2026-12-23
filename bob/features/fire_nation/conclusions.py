"""
Automatic merit counting from conclusion posts.

When someone posts a "... Concluded" message in a watched channel, Bob works
out who earned what and posts a card with Approve / Reject buttons in the owner
log channel. Nothing is recorded until someone with the rank to award that
merit type approves it.

The buttons carry the conclusion's channel and message ID, and approving
re-reads that message — so they keep working across restarts, and an edit made
before approval is what gets counted.
"""

import asyncio
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import timedelta

import discord

import config

from . import divisions, merit
from .ranks import get_rank

logger = logging.getLogger("discord")

_MENTION = re.compile(r"<@!?(\d+)>")
_COHOST_LINE = re.compile(r"co[\s-]?host", re.IGNORECASE)
_TITLE_NOISE = re.compile(r"<a?:\w+:\d+>|[#*_`『』]")
# The title's wording varies with what was hosted ("Soldier Exam Concluded",
# "Recruit Induction Concluded"), so the type comes from a keyword in it.
# (keyword, merit type whose rules apply, name shown on the card, the labelled
# lines whose pings earn the merit — None means every ping in the post)
_COHOST = r"co[\s-]?host"
_EXAM_LABELS = rf"{_COHOST}|guards?"
_TRAINING_LABELS = rf"{_COHOST}|attendees?"
# Any conclusion can have a "Spectators:" line. Those pings get
# merit.SPECTATOR_AMOUNT instead of what the activity pays.
_SPECTATOR_LABELS = r"spectators?|spectating"
# Hosts also write the same thing as a sentence — "Thanks to @a @b for
# spectating", "Shoutout to @c for guarding" — so the pings before these
# phrases count exactly like the labelled line would.
_SENTENCE_ROLES = {
    _EXAM_LABELS: r"co[\s-]?hosting|hosting with (?:me|us)|guarding",
    _TRAINING_LABELS: r"co[\s-]?hosting|hosting with (?:me|us)|coming|attending|participating",
    _SPECTATOR_LABELS: r"spectating",
}
_SPECTATING_SENTENCE = re.compile(r"[^.!?\n]*\bfor\s+spectating\b", re.IGNORECASE)
# For /addmerit, which reads the same lines: activity → (labels, how to name them in a reply).
# Events count every ping, so they have no entry.
COUNTED_LINES = {
    "exam": (_EXAM_LABELS, "**Co-host**, **Guards** and **Spectators**"),
    "training": (_TRAINING_LABELS, "**Co-host**, **Attendees** and **Spectators**"),
}
_TYPE_KEYWORDS = (
    # Merits are for running or watching an exam, not for passing it: the
    # people on the "Passed:" line get nothing.
    ("exam", "exam", "Exam", _EXAM_LABELS),
    ("induction", "exam", "Exam", _EXAM_LABELS),
    # A training is worth the same as an event. Its post also pings winners
    # and teams, which don't count.
    ("training", "event", "Training", _TRAINING_LABELS),
    ("event", "event", "Event", None),
)
# "Something:" anywhere in the text. The lookarounds keep timestamps (<t:1:R>),
# emoji (<:name:1>, :name:) and links (https://) from counting as labels.
# A bold or underlined heading counts as a label with or without its colon
# ("**Spectators**", "__FFA__").
_LABEL = re.compile(
    r"(?P<mark>\*\*|__)\s*(?P<bold>[A-Za-z][A-Za-z -]{0,30}?)\s*(?:(?::\s*(?P=mark)?:?)|(?P=mark):?)"
    r"|(?<![\w<:@/*])(?P<plain>[A-Za-z][A-Za-z -]{0,30}):(?!\d|//)"
)

# Drill-log and events channels: no title, just these lines.
_LOG_LABEL_RE = re.compile(rf"\b(?:{_TRAINING_LABELS}|{_SPECTATOR_LABELS})\b", re.IGNORECASE)


_MTR_SERVER = re.compile(r"\bMTR\b", re.IGNORECASE)
_PLURAL_PAREN = re.compile(r"(?<=[A-Za-z])\((s|es)\)", re.IGNORECASE)


def _plain(text: str) -> str:
    """Fancy-font letters (𝐭𝐫𝐚𝐢𝐧𝐢𝐧𝐠𝐬, ｔｒａｉｎｉｎｇｓ) folded to plain ones, lowercased."""
    return unicodedata.normalize("NFKC", text or "").lower()


def clean_post(content: str) -> str:
    """"Spectator(s):" and "Attendee(s):" read as "Spectators:" and "Attendees:"."""
    return _PLURAL_PAREN.sub(lambda m: m.group(1), content)


def log_label(channel) -> str | None:
    """"Drill" / "Event" / "Training" when this channel is one of the merit-log channels."""
    channel_id = channel.id
    if channel_id in config.MERIT_DRILL_CHANNEL_IDS:
        return "Drill"
    if channel_id in config.MERIT_EVENT_CHANNEL_IDS:
        return "Event"
    if channel_id in config.MERIT_TRAINING_CHANNEL_IDS:
        return "Training"
    # MTR's trainings channel is found by name, only inside the server whose
    # name contains "MTR" — a "trainings" channel elsewhere never counts.
    guild = getattr(channel, "guild", None)
    if (
        guild is not None
        and _MTR_SERVER.search(_plain(guild.name))
        and "trainings" in _plain(getattr(channel, "name", ""))
    ):
        return "Training"
    return None


def read_log_post(content: str, channel):
    """Like read_title, for a post in a merit-log channel — which has no "Concluded" title."""
    label = log_label(channel)
    if label is None:
        return None
    content = clean_post(content)
    # Chatter in these channels is ignored unless it uses the log format.
    if not any(_LABEL_FOUND(m) for m in _LABEL.finditer(content)):
        return None
    return "event", label, _TRAINING_LABELS, f"{label} log"


def _LABEL_FOUND(match: re.Match) -> bool:
    return bool(_LOG_LABEL_RE.search(match["bold"] or match["plain"] or ""))


# Two people pressing Approve at once must not both get past the duplicate check.
_approval_lock = asyncio.Lock()


@dataclass
class Plan:
    merit_type: str
    label: str
    title: str
    host: discord.Member
    cohost: discord.Member | None
    awards: list[tuple[discord.Member, float]]
    skipped: int
    outside: int = 0
    spectators: frozenset[int] = frozenset()


def read_title(content: str) -> tuple[str, str, str | None, str] | None:
    """(merit type, card label, counted labels, cleaned title) when the post opens with a recognised "... Concluded" line."""
    for line in [l for l in content.splitlines() if l.strip()][:3]:
        lowered = line.lower()
        if "concluded" not in lowered:
            continue
        for keyword, merit_type, label, counted in _TYPE_KEYWORDS:
            if keyword in lowered:
                return merit_type, label, counted, " ".join(_TITLE_NOISE.sub("", line).split())
        return None
    return None


def counted_text(content: str, labels: str) -> str:
    """
    Only the sections of a post whose label matches (e.g. "Co-host:" and
    "Guards:"), one per line with its label. A section runs from its label to
    the next "Something:" label or blank line, so a long list can wrap over
    several lines — and it still works on text pasted into a slash command,
    where the whole post arrives as a single line. Sentences such as
    "Thanks to @a @b for spectating" are kept too, rewritten as a labelled line.
    """
    kept = [f"{name}: {' '.join(content[start:end].split())}" for name, _, start, end in _sections(content, labels)]

    roles = _SENTENCE_ROLES.get(labels)
    if roles:
        # The pings a sentence credits are the ones since the previous
        # sentence ended, so this also works when the post is one long line.
        previous_end = 0
        for phrase in re.finditer(rf"\bfor\s+(?P<role>{roles})\b", content, re.IGNORECASE):
            sentence = re.split(r"[.!?\n]", content[previous_end:phrase.start()])[-1]
            previous_end = phrase.end()
            pings = " ".join(f"<@{user_id}>" for user_id in _MENTION.findall(sentence))
            if pings:
                role = "Co-host" if "host" in phrase["role"].lower() else phrase["role"].capitalize()
                kept.append(f"{role}: {pings}")
    return "\n".join(kept)


def _sections(content: str, labels: str) -> list[tuple[str, int, int, int]]:
    """(label, label start, text start, text end) for each section whose label matches `labels`."""
    counted = re.compile(rf"\b(?:{labels})\b", re.IGNORECASE)
    found = list(_LABEL.finditer(content))
    sections = []
    for index, label in enumerate(found):
        name = label["bold"] or label["plain"]
        if not counted.search(name):
            continue
        end = found[index + 1].start() if index + 1 < len(found) else len(content)
        section = re.split(r"\n\s*\n", content[label.end():end], maxsplit=1)[0]
        sections.append((name, label.start(), label.end(), label.end() + len(section)))
    return sections


def _ids(text: str) -> list[int]:
    return list(dict.fromkeys(int(i) for i in _MENTION.findall(text)))


def split_counted(content: str, labels: str | None) -> tuple[str, list[int], list[int]]:
    """
    (participant text, participant IDs, spectator IDs) for a conclusion.
    `labels` are the lines whose pings take part (exams, trainings); None
    means every ping outside the Spectators line (events). Someone on
    both lists counts as a participant.
    """
    if labels:
        participant_text = counted_text(content, labels)
    else:
        participant_text = content
        for _, start, _, end in reversed(_sections(content, _SPECTATOR_LABELS)):
            participant_text = participant_text[:start] + "\n" + participant_text[end:]
        participant_text = _SPECTATING_SENTENCE.sub("", participant_text)
    participants = _ids(participant_text)
    spectators = [i for i in _ids(counted_text(content, _SPECTATOR_LABELS)) if i not in participants]
    return participant_text, participants, spectators


def labels_for(activity: str) -> str | None:
    """The participant lines /addmerit counts for an activity — None for every ping."""
    return COUNTED_LINES[activity][0] if activity in COUNTED_LINES else None


async def _member(guild: discord.Guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def build_plan(bot: discord.Client, message: discord.Message) -> Plan | None:
    """Who gets what for this conclusion post, or None when it isn't one."""
    if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
        return None
    title = read_title(message.content) or read_log_post(message.content, message.channel)
    if not title:
        return None
    merit_type, label, counted, title_text = title
    host = message.author
    content, participant_ids, spectator_ids = split_counted(clean_post(message.content), counted)
    # The host is credited as the host, even if they also wrote themselves under Spectators.
    spectator_ids = [i for i in spectator_ids if i != host.id]

    mention_ids = participant_ids + spectator_ids
    found = [await _member(message.guild, user_id) for user_id in mention_ids]
    recipients = [m for m in found if m and not m.bot]
    # The host always receives the merit, pinged in their own post or not.
    if all(m.id != host.id for m in recipients):
        recipients.append(host)
    # Only members of the home server earn merits; anyone else is left out.
    in_home = [m for m in recipients if await merit.in_home_server(bot, m.id)]
    outside = len(recipients) - len(in_home)
    recipients = in_home

    cohost = None
    if merit_type in merit.COHOST_MERIT_TYPES:
        for line in content.splitlines():
            # The co-host is the first person pinged after the word itself, so
            # "thanks @a @b and co-host @c" picks c, not a.
            marker = _COHOST_LINE.search(line)
            ids = _MENTION.findall(line[marker.end():]) if marker else []
            if ids:
                cohost = next((m for m in recipients if m.id == int(ids[0])), None)
                break
        if cohost and cohost.id == host.id:
            cohost = None

    amount = merit.fixed_merit_amount(merit_type)
    watching = frozenset(spectator_ids)
    awards = [(m, merit.SPECTATOR_AMOUNT if m.id in watching else amount) for m in recipients]
    if cohost:
        awards.append((cohost, merit.COHOST_BONUS_AMOUNT))
    return Plan(
        merit_type, label, title_text, host, cohost, awards,
        len(mention_ids) - len([m for m in found if m]), outside, watching,
    )


def _card(
    plan: Plan, message: discord.Message, heading: str, color: int
) -> tuple[discord.Embed, list[discord.File]]:
    totals: dict[int, float] = {}
    members: dict[int, discord.Member] = {}
    for member, amount in plan.awards:
        totals[member.id] = totals.get(member.id, 0) + amount
        members[member.id] = member
    host_id, cohost_id = plan.host.id, getattr(plan.cohost, "id", None)
    order = sorted(totals, key=lambda i: (i != host_id, i != cohost_id, str(members[i]).lower()))
    lines = [
        f"`+{merit.fmt_amount(totals[i]):<3}` {merit._who(members[i])}"
        + merit.role_tag(i, host_id, cohost_id, plan.spectators)
        for i in order
    ]
    grand_total = sum(totals.values())
    embed, files = merit._audit_embed(
        heading,
        f"### {merit.fmt_amount(grand_total)} merit{merit.plural(grand_total)} · "
        f"{len(totals)} member{'' if len(totals) == 1 else 's'}\n{plan.title}",
        color,
        divisions.division_of(message.guild, message.channel),
        message.guild,
    )
    for index, chunk in enumerate(merit._chunk_lines(lines)[:20]):
        embed.add_field(name="Recipients" if index == 0 else "​", value=chunk, inline=False)
    notes = []
    if plan.outside:
        notes.append(f"{plan.outside} not in the military server")
    if plan.skipped:
        notes.append(f"{plan.skipped} pinged user(s) no longer in this server")
    if notes:
        embed.add_field(name="Skipped", value=" · ".join(notes), inline=False)
    embed.add_field(name="Proof", value=f"[Open the message]({message.jump_url})", inline=True)
    return embed, files


class ConclusionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"conclusion:(?P<action>approve|reject):(?P<channel>\d+):(?P<message>\d+)",
):
    def __init__(self, action: str, channel_id: int, message_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Approve" if action == "approve" else "Reject",
                style=discord.ButtonStyle.success if action == "approve" else discord.ButtonStyle.danger,
                custom_id=f"conclusion:{action}:{channel_id}:{message_id}",
            )
        )
        self.action, self.channel_id, self.message_id = action, channel_id, message_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match):
        return cls(match["action"], int(match["channel"]), int(match["message"]))

    async def _close(
        self, interaction: discord.Interaction, note: str, card: tuple[discord.Embed, list[discord.File]] | None = None
    ) -> None:
        await divisions.close_card(interaction, note, card)

    async def callback(self, interaction: discord.Interaction) -> None:
        actor = interaction.user
        if not isinstance(actor, discord.Member):
            await interaction.response.send_message("This only works inside the server.", ephemeral=True)
            return
        actor_rank = get_rank(actor)
        await interaction.response.defer()

        channel = interaction.client.get_channel(self.channel_id)
        try:
            message = await channel.fetch_message(self.message_id) if channel else None
        except discord.HTTPException:
            message = None
        plan = await build_plan(interaction.client, message) if message else None
        if plan is not None and not plan.awards:
            await self._close(interaction, "Nobody in this post is in the military server — nothing recorded.")
            return
        if plan is None:
            await self._close(
                interaction, "The conclusion post was deleted or is no longer a conclusion — nothing recorded."
            )
            return

        try:
            merit.assert_can_award(actor_rank, plan.merit_type)
            if self.action == "reject":
                await self._close(interaction, f"Rejected by {merit._who(actor)} — nothing recorded.")
                return
            for member, _ in plan.awards:
                merit.assert_not_protected_owner(actor_rank, member.id)
            async with _approval_lock:
                if await merit.proof_recorded(message.jump_url):
                    await self._close(interaction, "Already recorded — nothing was added twice.")
                    return
                await merit.record_awards(message.guild.id, plan.awards, message.jump_url, actor)
        except merit.MeritError as e:
            await interaction.followup.send(f"Could not do that: {e}", ephemeral=True)
            return

        await self._close(
            interaction,
            f"Approved by {merit._who(actor)}",
            _card(plan, message, f"{plan.label} merits recorded", config.FIRE_ORANGE),
        )


async def _card_exists(bot: discord.Client, message: discord.Message) -> bool:
    """Whether the owner log channel already holds a card for this post (approved, rejected or still pending)."""
    channel = await merit._fetch_log_channel(bot)
    if channel is None:
        return False
    async for logged in channel.history(limit=200):
        for embed in logged.embeds:
            if any(message.jump_url in (field.value or "") for field in embed.fields):
                return True
    return False


CATCH_UP_MAX_AGE = timedelta(days=3)


async def catch_up(bot: discord.Client) -> None:
    """
    After a restart, reads back the most recent post in the training format in
    each trainings channel and posts its approval card if it never got one —
    so a post made while the bot was off, or before logging existed, still
    counts. Restarting again doesn't repeat it: a post that already has a card
    or was recorded is skipped.
    """
    for channel_id in config.MERIT_TRAINING_CHANNEL_IDS:
        try:
            channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
            seen = 0
            async for message in channel.history(limit=50):
                seen += 1
                preview = " ".join(message.content.split())[:50]
                where = f"{message.author} {message.created_at:%m-%d %H:%M} {message.jump_url}"
                if message.author.bot:
                    logger.info(f"Merit catch-up: skipped (bot author) {where}")
                    continue
                if read_log_post(message.content, message.channel) is None:
                    if seen <= 8:
                        logger.info(f"Merit catch-up: not in the training format: {where} '{preview}'")
                    continue
                if discord.utils.utcnow() - message.created_at > CATCH_UP_MAX_AGE:
                    logger.info(f"Merit catch-up: newest training post is older than 3 days, left alone: {where}")
                    break
                # This is the newest post in the format: it is the one that counts. It is
                # never swapped for an older one, whatever happens to it below.
                if await merit.proof_recorded(message.jump_url):
                    logger.info(f"Merit catch-up: newest training post already recorded: {where}")
                elif await _card_exists(bot, message):
                    logger.info(f"Merit catch-up: newest training post already has a card: {where}")
                else:
                    logger.info(f"Merit catch-up: posting a card for {where}")
                    plan = await build_plan(bot, message)
                    if plan is None or not plan.awards:
                        logger.warning(
                            f"Merit catch-up: no card — nobody to credit in {where} "
                            f"(plan={'none' if plan is None else 'empty'})"
                        )
                    else:
                        await handle_message(bot, message)
                break
        except Exception as e:
            logger.error(f"Merit catch-up failed for channel {channel_id}: {e}", exc_info=True)


async def handle_message(bot: discord.Client, message: discord.Message) -> None:
    """Posts an approval card for a conclusion written in a watched channel."""
    if message.channel.id not in config.MERIT_CONCLUSION_CHANNEL_IDS and log_label(message.channel) is None:
        guild = message.guild
        if guild and "mtr" in _plain(guild.name) and _LOG_LABEL_RE.search(clean_post(message.content)):
            logger.warning(
                f"Merit log: post in MTR channel '{message.channel.name}' ({message.channel.id}) "
                f"not counted — the channel isn't recognised as the trainings channel."
            )
        return
    plan = await build_plan(bot, message)
    if plan is None or not plan.awards:
        logger.info(f"Merit log: nothing to count in {message.jump_url} (plan={'none' if plan is None else 'empty'})")
        return
    channel = await merit._fetch_log_channel(bot)
    if channel is None:
        return
    view = discord.ui.View(timeout=None)
    view.add_item(ConclusionButton("approve", message.channel.id, message.id))
    view.add_item(ConclusionButton("reject", message.channel.id, message.id))
    try:
        embed, files = _card(plan, message, f"{plan.label} conclusion — awaiting approval", config.FIRE_RED)
        await channel.send(embed=embed, files=files, view=view)
    except discord.HTTPException as e:
        logger.error(f"Conclusion approval card send failed: {e}")
