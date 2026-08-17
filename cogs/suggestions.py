"""Suggestions, the way a suggestions bot does them.

    -suggest Give the motor pool a second garage.

The suggestion is posted in the suggestions channel with an ID and up/down vote
reactions. The Office of The Chief rules on it with:

    -approved 12 Building it this weekend.
    -reject 12 Not enough demand for it.
"""

import json
import logging
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    embed_description, error_embed, info_embed, is_office_of_the_chief,
    send_management_log, success_embed, user_tag,
)

SUGGESTIONS_FILE = Path(__file__).resolve().parent.parent / "suggestions.json"

SUGGESTION_CHANNEL_ID = 1210582193395732510

# Where every approval and rejection is logged. The same channel the suggestions
# themselves live in, so a ruling can be found next to what it ruled on.
SUGGESTION_LOG_CHANNEL_ID = 1210582193395732510

UPVOTE = "⬆️"
DOWNVOTE = "⬇️"

NO_MENTIONS = discord.AllowedMentions.none()

MIN_LENGTH = 10
MAX_LENGTH = 1500
MAX_DECISION_REASON = 900

PENDING_COLOR = 0x2B2D31
APPROVED_COLOR = 0x57F287
REJECTED_COLOR = 0xED4245

STATUS_COLORS = {
    "pending": PENDING_COLOR,
    "approved": APPROVED_COLOR,
    "rejected": REJECTED_COLOR,
}

STATUS_LABELS = {
    "pending": "Pending",
    "approved": "Approved",
    "rejected": "Rejected",
}


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(SUGGESTIONS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = SUGGESTIONS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(SUGGESTIONS_FILE)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("suggestions", {})
    bucket.setdefault("next_id", 1)
    return bucket


def create_suggestion(guild_id: int, author_id: int, text: str) -> dict:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    suggestion = {
        "id": int(bucket["next_id"]),
        "guild_id": int(guild_id),
        "author_id": int(author_id),
        "text": text,
        "status": "pending",
        "at": int(time.time()),
        "message_id": None,
        "actor_id": None,
        "decided_at": None,
        "decision_reason": None,
    }
    bucket["next_id"] = suggestion["id"] + 1
    bucket["suggestions"][str(suggestion["id"])] = suggestion
    _write_state(data)
    return suggestion


def get_suggestion(guild_id: int, suggestion_id: int) -> Optional[dict]:
    return _guild_bucket(_read_state(), guild_id)["suggestions"].get(str(suggestion_id))


def update_suggestion(guild_id: int, suggestion_id: int, **changes) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    suggestion = bucket["suggestions"].get(str(suggestion_id))
    if suggestion is None:
        return None
    suggestion.update(changes)
    _write_state(data)
    return suggestion


# --- Presentation ----------------------------------------------------------


def parse_reference(raw: str) -> Optional[int]:
    """Accept `12`, `#12` and `S-12` for a suggestion ID."""
    digits = raw.strip().upper().removeprefix("S-").strip("#").strip()
    return int(digits) if digits.isdigit() else None


def suggestion_embed(guild: discord.Guild, suggestion: dict) -> discord.Embed:
    status = suggestion.get("status", "pending")
    author = guild.get_member(int(suggestion["author_id"]))

    lines = [
        f"> **Suggested By:** <@{suggestion['author_id']}>",
        f"> **Submitted:** <t:{int(suggestion.get('at', 0))}:F>",
        f"> **Status:** `{STATUS_LABELS[status]}`",
    ]
    if status != "pending":
        lines.append(
            f"> **{STATUS_LABELS[status]} By:** <@{suggestion['actor_id']}> — "
            f"<t:{int(suggestion.get('decided_at') or 0)}:R>"
        )
        if suggestion.get("decision_reason"):
            lines.append(f"> **Response:** {suggestion['decision_reason']}")

    embed = discord.Embed(
        title=f"Suggestion #{suggestion['id']}",
        description=embed_description(suggestion["text"][:MAX_LENGTH], "\n".join(lines)),
        color=STATUS_COLORS[status],
    )
    if author is not None:
        embed.set_author(name=str(author), icon_url=author.display_avatar.url)
    embed.set_footer(text=f"Suggestion ID: {suggestion['id']}")
    return embed


class Suggestions(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _refresh_message(self, guild: discord.Guild, suggestion: dict) -> None:
        """Rewrite the posted suggestion so it shows its new status."""
        if not suggestion.get("message_id"):
            return
        channel = guild.get_channel(SUGGESTION_CHANNEL_ID)
        if channel is None:
            return
        try:
            message = await channel.fetch_message(int(suggestion["message_id"]))
            await message.edit(embed=suggestion_embed(guild, suggestion))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logging.warning("Unable to refresh suggestion #%s in guild %s", suggestion["id"], guild.id)

    @commands.command(name="suggest", aliases=["suggestion"], help="Make a suggestion: -suggest <your idea>")
    @commands.guild_only()
    @commands.cooldown(3, 600, commands.BucketType.user)
    async def suggest(self, ctx: commands.Context, *, text: str):
        text = text.strip()
        if len(text) < MIN_LENGTH:
            await ctx.send(
                embed=error_embed("Suggestion Too Short", f"> Write at least `{MIN_LENGTH}` characters."),
                ephemeral=True,
            )
            return
        text = text[:MAX_LENGTH]

        channel = ctx.guild.get_channel(SUGGESTION_CHANNEL_ID)
        if channel is None:
            await ctx.send(
                embed=error_embed(
                    "Suggestions Unavailable",
                    f"> The suggestions channel (`{SUGGESTION_CHANNEL_ID}`) is missing. Tell an administrator.",
                ),
                ephemeral=True,
            )
            return

        suggestion = create_suggestion(ctx.guild.id, ctx.author.id, text)
        try:
            message = await channel.send(embed=suggestion_embed(ctx.guild, suggestion), allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.HTTPException):
            logging.warning("Unable to post suggestion #%s in guild %s", suggestion["id"], ctx.guild.id)
            await ctx.send(
                embed=error_embed("Suggestions Unavailable", "> I cannot post in the suggestions channel."),
                ephemeral=True,
            )
            return

        suggestion = update_suggestion(ctx.guild.id, suggestion["id"], message_id=message.id) or suggestion
        for emoji in (UPVOTE, DOWNVOTE):
            try:
                await message.add_reaction(emoji)
            except (discord.Forbidden, discord.HTTPException):
                break

        await ctx.send(
            embed=success_embed(
                "Suggestion Submitted",
                embed_description(
                    f"> **Suggestion:** `#{suggestion['id']}`",
                    f"> Posted in {channel.mention}. The Office of The Chief will review it.",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    async def _decide(self, ctx: commands.Context, reference: str, status: str, reason: Optional[str]):
        if not is_office_of_the_chief(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "> Only the Office of The Chief can rule on suggestions."),
                ephemeral=True,
            )
            return

        suggestion_id = parse_reference(reference)
        if suggestion_id is None:
            await ctx.send(
                embed=error_embed("Invalid Suggestion ID", "> Use the ID shown on the suggestion, for example `12`."),
                ephemeral=True,
            )
            return

        suggestion = get_suggestion(ctx.guild.id, suggestion_id)
        if suggestion is None:
            await ctx.send(
                embed=error_embed("Unknown Suggestion", f"> No suggestion `#{suggestion_id}` exists."),
                ephemeral=True,
            )
            return
        if suggestion.get("status") != "pending":
            await ctx.send(
                embed=error_embed(
                    "Already Decided",
                    f"> Suggestion `#{suggestion_id}` was already **{STATUS_LABELS[suggestion['status']].lower()}**.",
                ),
                ephemeral=True,
            )
            return

        reason = (reason or "").strip()[:MAX_DECISION_REASON] or None
        suggestion = update_suggestion(
            ctx.guild.id,
            suggestion_id,
            status=status,
            actor_id=ctx.author.id,
            decided_at=int(time.time()),
            decision_reason=reason,
        )
        await self._refresh_message(ctx.guild, suggestion)

        label = STATUS_LABELS[status]
        detail = (
            f"> **Suggestion:** `#{suggestion_id}`\n"
            f"> **By:** <@{suggestion['author_id']}>\n"
            f"> **{label} By:** {ctx.author.mention} {user_tag(ctx.author)}"
            + (f"\n> **Response:** {reason}" if reason else "")
        )

        await ctx.send(
            embed=success_embed(f"Suggestion {label}", detail),
            allowed_mentions=NO_MENTIONS,
        )
        # Rulings are logged in the suggestions channel itself, so the decision sits
        # alongside the suggestion it settles rather than in a separate log.
        await send_management_log(
            ctx.guild,
            info_embed(
                f"Suggestion {label}",
                embed_description(detail, f"> **Suggestion Text:**\n> {suggestion['text'][:600]}"),
            ),
            channel_id=SUGGESTION_LOG_CHANNEL_ID,
        )

        author = ctx.guild.get_member(int(suggestion["author_id"]))
        if author is not None:
            try:
                await author.send(
                    embed=info_embed(
                        f"Your Suggestion Was {label}",
                        embed_description(
                            f"> **Suggestion:** `#{suggestion_id}`\n> **Server:** {ctx.guild.name}",
                            f"> {suggestion['text'][:600]}",
                            f"> **Response:** {reason}" if reason else "",
                        ),
                    )
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

    @commands.command(name="approved", aliases=["approve"], help="Approve a suggestion: -approved 12 [response]")
    @commands.guild_only()
    async def approved(self, ctx: commands.Context, reference: str, *, reason: Optional[str] = None):
        await self._decide(ctx, reference, "approved", reason)

    @commands.command(name="reject", aliases=["rejected", "deny"], help="Reject a suggestion: -reject 12 [response]")
    @commands.guild_only()
    async def reject(self, ctx: commands.Context, reference: str, *, reason: Optional[str] = None):
        await self._decide(ctx, reference, "rejected", reason)

    @commands.command(name="suggestion_info", aliases=["suggestinfo"], help="Look a suggestion up: -suggestinfo 12")
    @commands.guild_only()
    async def suggestion_info(self, ctx: commands.Context, reference: str):
        suggestion_id = parse_reference(reference)
        suggestion = get_suggestion(ctx.guild.id, suggestion_id) if suggestion_id is not None else None
        if suggestion is None:
            await ctx.send(
                embed=error_embed("Unknown Suggestion", f"> No suggestion `{reference[:20]}` exists."),
                ephemeral=True,
            )
            return
        await ctx.send(embed=suggestion_embed(ctx.guild, suggestion), allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Suggestions(bot))
