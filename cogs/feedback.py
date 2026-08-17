"""Officer feedback: rate an officer out of ten and say why.

    -feedback @NotJensyy 9 Handled my traffic stop professionally.

Every rating is stored so an officer's running average travels with them, posted to the
management log, and DM'd to the officer so they actually see it.
"""

import json
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    embed_description, error_embed, info_embed, send_management_log, success_embed, user_tag,
)

FEEDBACK_FILE = Path(__file__).resolve().parent.parent / "feedback.json"

# Every rating is posted here in full — officer, score, reason and reference — so a
# name or an `FB-` reference can be searched for and found in one place.
FEEDBACK_LOG_CHANNEL_ID = 1241589710208368701

NO_MENTIONS = discord.AllowedMentions.none()

MIN_RATING = 1
MAX_RATING = 10
MIN_REASON = 5
MAX_REASON = 900

# How long somebody has to wait before rating the same officer again.
COOLDOWN_SECONDS = 60 * 60


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(FEEDBACK_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = FEEDBACK_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(FEEDBACK_FILE)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("entries", [])
    bucket.setdefault("next_id", 1)
    return bucket


def add_feedback(guild_id: int, officer_id: int, author_id: int, rating: int, reason: str) -> dict:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    entry = {
        "id": int(bucket["next_id"]),
        "officer_id": int(officer_id),
        "author_id": int(author_id),
        "rating": int(rating),
        "reason": reason,
        "at": int(time.time()),
    }
    bucket["next_id"] = entry["id"] + 1
    bucket["entries"].append(entry)
    _write_state(data)
    return entry


def feedback_for(guild_id: int, officer_id: int) -> list[dict]:
    entries = _guild_bucket(_read_state(), guild_id)["entries"]
    return [entry for entry in entries if int(entry["officer_id"]) == int(officer_id)]


def last_rating_at(guild_id: int, officer_id: int, author_id: int) -> int:
    """When ``author_id`` last rated ``officer_id``, or 0 if they never have."""
    times = [
        int(entry.get("at", 0))
        for entry in feedback_for(guild_id, officer_id)
        if int(entry["author_id"]) == int(author_id)
    ]
    return max(times, default=0)


def average_rating(entries: list[dict]) -> Optional[float]:
    if not entries:
        return None
    return sum(int(entry["rating"]) for entry in entries) / len(entries)


def rating_bar(rating: int) -> str:
    filled = max(0, min(MAX_RATING, int(rating)))
    return "🟩" * filled + "⬛" * (MAX_RATING - filled)


class Feedback(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.command(
        name="feedback",
        aliases=["officerfeedback"],
        help="Rate an officer out of 10: -feedback @user 9 <reason>",
    )
    @commands.guild_only()
    async def feedback(
        self,
        ctx: commands.Context,
        officer: discord.Member,
        rating: int,
        *,
        reason: str,
    ):
        if officer.bot:
            await ctx.send(embed=error_embed("Invalid Officer", "> Bots cannot be given feedback."), ephemeral=True)
            return
        if officer.id == ctx.author.id:
            await ctx.send(embed=error_embed("Invalid Officer", "> You cannot leave feedback on yourself."), ephemeral=True)
            return
        if not MIN_RATING <= rating <= MAX_RATING:
            await ctx.send(
                embed=error_embed("Invalid Rating", f"> Rate between `{MIN_RATING}` and `{MAX_RATING}`."),
                ephemeral=True,
            )
            return

        reason = reason.strip()
        if len(reason) < MIN_REASON:
            await ctx.send(
                embed=error_embed("Reason Too Short", f"> Give at least `{MIN_REASON}` characters of reasoning."),
                ephemeral=True,
            )
            return
        reason = reason[:MAX_REASON]

        last = last_rating_at(ctx.guild.id, officer.id, ctx.author.id)
        if last and int(time.time()) - last < COOLDOWN_SECONDS:
            await ctx.send(
                embed=error_embed(
                    "Too Soon",
                    f"> You already rated {officer.mention} recently. Try again <t:{last + COOLDOWN_SECONDS}:R>.",
                ),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        entry = add_feedback(ctx.guild.id, officer.id, ctx.author.id, rating, reason)
        entries = feedback_for(ctx.guild.id, officer.id)
        average = average_rating(entries)

        detail = (
            f"> **Officer:** {officer.mention} {user_tag(officer)}\n"
            f"> **Rating:** `{rating}/{MAX_RATING}`\n"
            f"> **From:** {ctx.author.mention} {user_tag(ctx.author)}\n"
            f"> **Reason:** {reason}"
        )
        summary = (
            f"> **Average:** `{average:.1f}/{MAX_RATING}` across `{len(entries)}` rating(s)\n"
            f"> **Reference:** `FB-{entry['id']}`"
        )

        await ctx.send(
            embed=success_embed(
                "Feedback Submitted",
                embed_description(f"> {rating_bar(rating)}", detail, summary),
            ),
            allowed_mentions=NO_MENTIONS,
        )

        await send_management_log(
            ctx.guild,
            info_embed(
                "Officer Feedback",
                embed_description(f"> {rating_bar(rating)}", detail, summary),
            ),
            channel_id=FEEDBACK_LOG_CHANNEL_ID,
        )

        try:
            await officer.send(
                embed=info_embed(
                    "You Received Feedback",
                    embed_description(
                        f"> {rating_bar(rating)}",
                        (
                            f"> **Server:** {ctx.guild.name}\n"
                            f"> **Rating:** `{rating}/{MAX_RATING}`\n"
                            f"> **Reason:** {reason}"
                        ),
                        summary,
                    ),
                )
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    @commands.command(name="feedbacks", aliases=["myfeedback"], help="Show an officer's feedback history.")
    @commands.guild_only()
    async def feedbacks(self, ctx: commands.Context, officer: Optional[discord.Member] = None):
        officer = officer or ctx.author
        entries = feedback_for(ctx.guild.id, officer.id)
        if not entries:
            await ctx.send(
                embed=info_embed("No Feedback", f"> {officer.mention} has no feedback yet."),
                allowed_mentions=NO_MENTIONS,
            )
            return

        average = average_rating(entries)
        recent = sorted(entries, key=lambda entry: -int(entry.get("at", 0)))[:10]
        lines = [
            f"> `FB-{entry['id']}` — `{entry['rating']}/{MAX_RATING}` from <@{entry['author_id']}> "
            f"<t:{int(entry.get('at', 0))}:R>\n> {entry['reason'][:150]}"
            for entry in recent
        ]

        await ctx.send(
            embed=info_embed(
                "Officer Feedback",
                embed_description(
                    (
                        f"> **Officer:** {officer.mention} {user_tag(officer)}\n"
                        f"> **Average:** `{average:.1f}/{MAX_RATING}` across `{len(entries)}` rating(s)"
                    ),
                    "\n\n".join(lines),
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )


async def setup(bot):
    await bot.add_cog(Feedback(bot))
