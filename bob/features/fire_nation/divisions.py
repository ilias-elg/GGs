"""Which division a server or channel belongs to, and the big title + logo that goes with it."""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import discord

import config

LOGO_DIR = Path(__file__).resolve().parents[3] / "assets" / "logos"


@dataclass(frozen=True)
class Division:
    key: str
    name: str  # the big title
    logo: str  # file in assets/logos


DIVISIONS = {
    "main": Division("main", "FIRE NATION", "fire.png"),
    "nf": Division("nf", "NORTHERN FLEET", "nf.png"),
    "el": Division("el", "EASTERN LEGION", "el.png"),
    "mtr": Division("mtr", "MILITARY TRAINING REGIMENT", "mtr.png"),
}

_MTR_NAME = re.compile(r"\bMTR\b", re.IGNORECASE)


def division_of(guild: discord.Guild | None, channel=None) -> str:
    """"nf", "el", "mtr" or "main". A known log channel wins, since a hand-copied server ID can be off."""
    channel_id = getattr(channel, "id", None)
    if channel_id in config.MERIT_EVENT_CHANNEL_IDS:
        return "nf"
    if channel_id in config.MERIT_DRILL_CHANNEL_IDS:
        return "el"
    if guild is None:
        return "main"
    if guild.id == config.MERIT_NF_GUILD_ID:
        return "nf"
    if guild.id == config.MERIT_EL_GUILD_ID:
        return "el"
    if _MTR_NAME.search(guild.name or ""):
        return "mtr"
    return "main"


def logo_file(key: str) -> discord.File:
    """A fresh file each time: a discord.File can only be sent once."""
    logo = DIVISIONS[key].logo
    return discord.File(LOGO_DIR / logo, filename=logo)


def big_embed(
    key: str,
    headline: str,
    details: str,
    color: int,
    *,
    guild: discord.Guild | None = None,
    footer: str | None = None,
) -> tuple[discord.Embed, list[discord.File]]:
    """
    An embed whose first line is the division's name in the largest text Discord
    allows, then the key fact in large text, with the logo top right.
    Returns the embed and the files that must be sent with it.
    """
    division = DIVISIONS[key]
    embed = discord.Embed(
        description=f"# {division.name}\n## {headline}\n{details}".rstrip(),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    files: list[discord.File] = []
    embed.set_thumbnail(url=f"attachment://{division.logo}")
    files.append(logo_file(key))
    embed.set_footer(text=footer or "FIRE NATION • OWNER AUDIT CHANNEL")
    return embed, files


async def close_card(
    interaction: discord.Interaction, note: str, card: tuple[discord.Embed, list[discord.File]] | None = None
) -> None:
    """
    Ends an approval card: no more buttons, plus a line saying how it ended.
    A card closed without a new one keeps its logo file attached and points the
    embed back at it — otherwise Discord also shows the file as a big image.
    """
    if card:
        embed, files = card
        attachments = files
    else:
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        kept = list(interaction.message.attachments)
        if embed and kept:
            embed.set_thumbnail(url=f"attachment://{kept[0].filename}")
        attachments = kept
    if embed:
        embed.add_field(name="Outcome", value=note, inline=False)
        await interaction.edit_original_response(embed=embed, view=None, attachments=attachments)
    else:
        await interaction.edit_original_response(content=note, view=None)
