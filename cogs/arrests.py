"""Arrest logs.

    -arrest NotJensyy Evaded police, shooting at an officer.

The first word is the arrested player's username, everything after it is the charges,
split on commas. Every arrest is given a case number and posted to the arrest log
channel; `-arrests <username>` shows what somebody has been booked for before.
"""

import json
import logging
import time
from pathlib import Path

import discord
from discord.ext import commands

from cogs.helpers import brand_footer, error_embed, info_embed

ARREST_LOG_CHANNEL_ID = 1537946098281480354
ARRESTS_FILE = Path(__file__).resolve().parent.parent / "arrests.json"

ARREST_COLOR = 0x1F6FEB
NO_MENTIONS = discord.AllowedMentions.none()

MAX_CHARGE_LENGTH = 900


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(ARRESTS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = ARRESTS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(ARRESTS_FILE)


def record_arrest(guild_id: int, record: dict) -> int:
    """Store an arrest and return its case number."""
    data = _read_state()
    bucket = data.setdefault(str(guild_id), {"next_id": 1, "records": []})
    case_id = int(bucket.get("next_id", 1))
    record["case_id"] = case_id
    bucket["next_id"] = case_id + 1
    bucket.setdefault("records", []).append(record)
    _write_state(data)
    return case_id


def arrests_for(guild_id: int, username: str) -> list[dict]:
    bucket = _read_state().get(str(guild_id)) or {}
    target = username.strip().lower()
    return [
        record
        for record in bucket.get("records", [])
        if str(record.get("username", "")).strip().lower() == target
    ]


def split_charges(raw: str) -> list[str]:
    """`Evaded police, shooting at an officer.` -> two charges."""
    parts = [part.strip(" .;") for part in raw.replace("\n", ",").split(",")]
    return [part for part in parts if part][:25]


class Arrests(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(name="arrest", help="Log an arrest: -arrest <username> <charges>")
    @commands.guild_only()
    async def arrest(self, ctx: commands.Context, username: str, *, charges: str):
        charge_list = split_charges(charges)
        if not charge_list:
            await ctx.send(
                embed=error_embed(
                    "No Charges",
                    "> List at least one charge.\n"
                    "> Example: `-arrest NotJensyy Evaded police, shooting at an officer.`",
                ),
                ephemeral=True,
            )
            return

        # A mention is accepted too, but the log should read as a name either way.
        username = username.strip()
        mentioned = ctx.message.mentions[0] if getattr(ctx, "message", None) and ctx.message.mentions else None
        if mentioned is not None and username.startswith("<@"):
            username = mentioned.display_name

        record = {
            "username": username,
            "charges": charge_list,
            "officer_id": ctx.author.id,
            "channel_id": ctx.channel.id,
            "at": int(time.time()),
        }
        case_id = record_arrest(ctx.guild.id, record)

        charge_text = "\n".join(f"> `{index}.` {charge}" for index, charge in enumerate(charge_list, start=1))
        embed = discord.Embed(
            title=f"Arrest Log — Case #{case_id}",
            description=(
                f"> **Arrested:** `{username}`\n"
                f"> **Officer:** {ctx.author.mention}\n"
                f"> **Time:** <t:{record['at']}:F>\n"
                f"> **Charges:** `{len(charge_list)}`\n\n"
                f"{charge_text[:MAX_CHARGE_LENGTH]}"
            ),
            color=ARREST_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        brand_footer(embed)

        log_channel = ctx.guild.get_channel(ARREST_LOG_CHANNEL_ID)
        logged = False
        if log_channel is not None:
            try:
                await log_channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
                logged = True
            except discord.HTTPException:
                logging.warning("Unable to post to the arrest log channel in guild %s", ctx.guild.id)

        if log_channel is not None and log_channel.id == ctx.channel.id:
            if not logged:
                await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
            return

        confirmation = info_embed(
            "Arrest Logged",
            f"> Case **#{case_id}** filed against `{username}` with `{len(charge_list)}` charge(s)."
            + ("" if logged else "\n> I could not reach the arrest log channel."),
        )
        await ctx.send(embed=confirmation, allowed_mentions=NO_MENTIONS)

    @commands.command(name="arrests", help="Show a player's arrest history.")
    @commands.guild_only()
    async def arrests(self, ctx: commands.Context, *, username: str):
        records = arrests_for(ctx.guild.id, username)
        if not records:
            await ctx.send(
                embed=info_embed("Arrest History", f"> `{username.strip()}` has no arrests on record."),
                ephemeral=True,
            )
            return

        lines = []
        for record in records[-15:]:
            charges = ", ".join(record.get("charges", [])) or "No charges listed"
            lines.append(
                f"> **#{record.get('case_id')}** — <t:{int(record.get('at', 0))}:d> "
                f"by <@{record.get('officer_id')}>\n> {charges}"
            )

        embed = discord.Embed(
            title=f"Arrest History — {username.strip()}",
            description=f"> **Total Arrests:** `{len(records)}`\n\n" + "\n\n".join(lines),
            color=ARREST_COLOR,
        )
        brand_footer(embed)
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Arrests(bot))
