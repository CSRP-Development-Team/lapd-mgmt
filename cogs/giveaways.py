"""Giveaways.

    -giveaway Custom Role 7d

The last word is the duration, everything before it is the prize. Entrants press the
**Enter Giveaway** button; when the timer runs out the bot rolls the winners, edits the
giveaway message and announces them. Entries live on disk, so a restart mid-giveaway
loses nothing.

`/giveaway` takes the same thing as separate options, plus a winner count and channel.
"""

import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.helpers import brand_footer, error_embed, info_embed, success_embed
from cogs.settings import member_has_permission
from config import is_bot_admin

GIVEAWAYS_FILE = Path(__file__).resolve().parent.parent / "giveaways.json"

GIVEAWAY_COLOR = 0x5865F2
ENDED_COLOR = 0x2B2D31

NO_MENTIONS = discord.AllowedMentions.none()
PING_MENTIONS = discord.AllowedMentions(users=True, roles=False, everyone=False)

DURATION_RE = re.compile(r"(\d+)\s*([smhdw])", re.IGNORECASE)
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

MIN_DURATION = 10
MAX_DURATION = 60 * 60 * 24 * 60  # 60 days
MAX_WINNERS = 20

# Seconds between entry-count edits on a giveaway message. See refresh_giveaway_message.
REFRESH_THROTTLE = 10.0
_last_refresh: dict[int, float] = {}


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(GIVEAWAYS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = GIVEAWAYS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(GIVEAWAYS_FILE)


def save_giveaway(guild_id: int, message_id: int, record: dict) -> None:
    data = _read_state()
    data.setdefault(str(guild_id), {})[str(message_id)] = record
    _write_state(data)


def get_giveaway(guild_id: int, message_id: int) -> Optional[dict]:
    return (_read_state().get(str(guild_id)) or {}).get(str(message_id))


def update_giveaway(guild_id: int, message_id: int, **changes) -> Optional[dict]:
    data = _read_state()
    record = (data.get(str(guild_id)) or {}).get(str(message_id))
    if record is None:
        return None
    record.update(changes)
    _write_state(data)
    return record


def add_entry(guild_id: int, message_id: int, user_id: int) -> tuple[bool, int]:
    """Add an entrant. Returns (newly added, total entries)."""
    data = _read_state()
    record = (data.get(str(guild_id)) or {}).get(str(message_id))
    if record is None:
        return False, 0
    entries = record.setdefault("entries", [])
    if user_id in entries:
        return False, len(entries)
    entries.append(user_id)
    _write_state(data)
    return True, len(entries)


def remove_entry(guild_id: int, message_id: int, user_id: int) -> int:
    data = _read_state()
    record = (data.get(str(guild_id)) or {}).get(str(message_id))
    if record is None:
        return 0
    entries = record.setdefault("entries", [])
    if user_id in entries:
        entries.remove(user_id)
        _write_state(data)
    return len(entries)


def due_giveaways(now: Optional[float] = None) -> list[tuple[int, int, dict]]:
    now = now or time.time()
    due = []
    for guild_id, bucket in _read_state().items():
        for message_id, record in bucket.items():
            if not record.get("ended") and record.get("ends_at", 0) <= now:
                due.append((int(guild_id), int(message_id), record))
    return due


# --- Helpers ---------------------------------------------------------------


def parse_duration(raw: str) -> Optional[int]:
    """`7d`, `12h`, `1d12h` -> seconds. ``None`` if it is not a duration at all."""
    matches = DURATION_RE.findall(raw.strip())
    if not matches:
        return None
    # Reject "Role 7" style leftovers: the whole string has to be duration parts.
    if DURATION_RE.sub("", raw.strip()).strip():
        return None
    total = sum(int(amount) * DURATION_UNITS[unit.lower()] for amount, unit in matches)
    return total or None


def can_host_giveaways(member: discord.Member) -> bool:
    if is_bot_admin(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild:
        return True
    return member_has_permission(member, role_keys=["giveaways"], user_keys=["giveaways"])


def giveaway_embed(record: dict, *, entries: Optional[int] = None) -> discord.Embed:
    entry_count = len(record.get("entries", [])) if entries is None else entries
    winners = int(record.get("winners", 1))

    if record.get("ended"):
        winner_ids = record.get("winner_ids") or []
        winner_text = ", ".join(f"<@{user_id}>" for user_id in winner_ids) if winner_ids else "`No valid entries`"
        description = (
            f"> **Prize:** {record['prize']}\n"
            f"> **Winner{'s' if len(winner_ids) != 1 else ''}:** {winner_text}\n"
            f"> **Entries:** `{entry_count}`\n"
            f"> **Hosted By:** <@{record['host_id']}>\n"
            f"> **Ended:** <t:{int(record.get('ended_at') or record['ends_at'])}:R>"
        )
        embed = discord.Embed(title="🎉 Giveaway Ended", description=description, color=ENDED_COLOR)
    else:
        description = (
            f"> **Prize:** {record['prize']}\n"
            f"> **Winners:** `{winners}`\n"
            f"> **Entries:** `{entry_count}`\n"
            f"> **Hosted By:** <@{record['host_id']}>\n"
            f"> **Ends:** <t:{int(record['ends_at'])}:R> (<t:{int(record['ends_at'])}:f>)\n\n"
            "> Press **Enter Giveaway** below to take part."
        )
        embed = discord.Embed(title="🎉 Giveaway", description=description, color=GIVEAWAY_COLOR)

    brand_footer(embed)
    return embed


def pick_winners(guild: discord.Guild, record: dict, *, exclude: Optional[set[int]] = None) -> list[int]:
    """Roll winners, skipping anybody who has since left the server."""
    exclude = exclude or set()
    pool = [
        user_id
        for user_id in record.get("entries", [])
        if user_id not in exclude and guild.get_member(user_id) is not None
    ]
    if not pool:
        return []
    return random.sample(pool, k=min(int(record.get("winners", 1)), len(pool)))


# --- Entry button ----------------------------------------------------------


class GiveawayEnterButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"gw:enter:(?P<mid>\d+)",
):
    def __init__(self, message_id: int, *, entries: int = 0, disabled: bool = False):
        self.message_id = int(message_id)
        super().__init__(
            discord.ui.Button(
                label=f"Enter Giveaway ({entries})" if entries else "Enter Giveaway",
                style=discord.ButtonStyle.success,
                emoji="🎉",
                custom_id=f"gw:enter:{message_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["mid"]))

    async def callback(self, interaction: discord.Interaction):
        record = get_giveaway(interaction.guild_id, self.message_id)
        if record is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Giveaway", "> This giveaway is no longer tracked."),
                ephemeral=True,
            )
            return
        if record.get("ended"):
            await interaction.response.send_message(
                embed=error_embed("Giveaway Ended", "> This giveaway has already finished."),
                ephemeral=True,
            )
            return

        added, total = add_entry(interaction.guild_id, self.message_id, interaction.user.id)
        if not added:
            await interaction.response.send_message(
                embed=info_embed(
                    "Already Entered",
                    "> You are already in this giveaway. Press the button again from the message "
                    "below to leave it.",
                ),
                view=LeaveGiveawayView(self.message_id),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            embed=success_embed("Entered", f"> You are in the giveaway for **{record['prize']}**. Good luck!"),
            ephemeral=True,
        )
        await refresh_giveaway_message(interaction.client, interaction.guild, self.message_id, record, total)


class LeaveGiveawayView(discord.ui.View):
    """Attached to the ephemeral "already entered" reply, so it needs no persistence."""

    def __init__(self, message_id: int):
        super().__init__(timeout=120)
        self.message_id = message_id

    @discord.ui.button(label="Leave Giveaway", style=discord.ButtonStyle.danger)
    async def leave(self, interaction: discord.Interaction, button: discord.ui.Button):
        record = get_giveaway(interaction.guild_id, self.message_id)
        if record is None or record.get("ended"):
            await interaction.response.edit_message(
                embed=error_embed("Giveaway Ended", "> This giveaway has already finished."),
                view=None,
            )
            return
        total = remove_entry(interaction.guild_id, self.message_id, interaction.user.id)
        await interaction.response.edit_message(
            embed=info_embed("Left Giveaway", "> You are no longer entered."),
            view=None,
        )
        await refresh_giveaway_message(interaction.client, interaction.guild, self.message_id, record, total)


def giveaway_view(message_id: int, *, entries: int = 0, ended: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(GiveawayEnterButton(message_id, entries=entries, disabled=ended))
    return view


async def fetch_giveaway_message(
    bot: commands.Bot,
    guild: discord.Guild,
    record: dict,
    message_id: int,
) -> Optional[discord.Message]:
    channel = guild.get_channel(int(record.get("channel_id", 0)))
    if channel is None:
        return None
    try:
        return await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def refresh_giveaway_message(
    bot: commands.Bot,
    guild: discord.Guild,
    message_id: int,
    record: dict,
    entries: int,
) -> None:
    """Keep the entry count on the message and the button in step with the store.

    Throttled: a busy giveaway would otherwise edit the message once per entrant and
    burn through the channel's edit rate limit. The count is cosmetic, and the roll
    reads the entry list off disk, so a slightly stale label costs nothing.
    """
    now = time.monotonic()
    if now - _last_refresh.get(message_id, 0.0) < REFRESH_THROTTLE:
        return
    _last_refresh[message_id] = now

    message = await fetch_giveaway_message(bot, guild, record, message_id)
    if message is None:
        return
    try:
        await message.edit(
            embed=giveaway_embed(record, entries=entries),
            view=giveaway_view(message_id, entries=entries, ended=bool(record.get("ended"))),
        )
    except discord.HTTPException:
        logging.warning("Could not refresh giveaway message %s", message_id)


async def end_giveaway(
    bot: commands.Bot,
    guild: discord.Guild,
    message_id: int,
    record: dict,
    *,
    reroll: bool = False,
) -> list[int]:
    """Roll the winners, close the giveaway and announce the result."""
    exclude = set(record.get("winner_ids") or []) if reroll else set()
    winner_ids = pick_winners(guild, record, exclude=exclude)
    record = update_giveaway(
        guild.id,
        message_id,
        ended=True,
        ended_at=int(time.time()),
        winner_ids=winner_ids,
    ) or record

    message = await fetch_giveaway_message(bot, guild, record, message_id)
    if message is not None:
        try:
            await message.edit(
                embed=giveaway_embed(record),
                view=giveaway_view(message_id, entries=len(record.get("entries", [])), ended=True),
            )
        except discord.HTTPException:
            logging.warning("Could not close giveaway message %s", message_id)

    channel = guild.get_channel(int(record.get("channel_id", 0)))
    if channel is None:
        return winner_ids

    if winner_ids:
        mentions = ", ".join(f"<@{user_id}>" for user_id in winner_ids)
        content = f"🎉 {mentions} — you won **{record['prize']}**!"
        if message is not None:
            content += f"\n{message.jump_url}"
    else:
        content = f"🎉 Nobody entered the giveaway for **{record['prize']}**, so there is no winner."

    try:
        await channel.send(content=content, allowed_mentions=PING_MENTIONS)
    except discord.HTTPException:
        logging.warning("Could not announce giveaway %s", message_id)
    return winner_ids


class Giveaways(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(GiveawayEnterButton)
        self.giveaway_loop.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(GiveawayEnterButton)
        self.giveaway_loop.cancel()

    async def _require_permission(self, ctx: commands.Context) -> bool:
        if can_host_giveaways(ctx.author):
            return True
        await ctx.send(
            embed=error_embed("Not Permitted", "> You do not have permission to run giveaways."),
            ephemeral=True,
        )
        return False

    @commands.hybrid_command(name="giveaway", description="Start a giveaway.")
    @commands.guild_only()
    @app_commands.describe(
        entry="The prize followed by the duration, e.g. Custom Role 7d",
        winners="How many winners to draw (default 1)",
        channel="Where to post it (defaults to here)",
    )
    async def giveaway(
        self,
        ctx: commands.Context,
        winners: Optional[int] = None,
        channel: Optional[discord.TextChannel] = None,
        *,
        entry: str,
    ):
        if not await self._require_permission(ctx):
            return

        # The prize can be any number of words, so the duration is read off the end:
        # `-giveaway Custom Role 7d` -> prize "Custom Role", duration "7d".
        words = entry.strip().split()
        seconds = parse_duration(words[-1]) if words else None
        if seconds is None:
            await ctx.send(
                embed=error_embed(
                    "Invalid Duration",
                    "> End the command with a duration such as `7d`, `12h` or `30m`.\n"
                    "> Example: `-giveaway Custom Role 7d`",
                ),
                ephemeral=True,
            )
            return

        prize_text = " ".join(words[:-1]).strip()
        if not prize_text:
            await ctx.send(
                embed=error_embed("No Prize", "> Say what the prize is: `-giveaway Custom Role 7d`."),
                ephemeral=True,
            )
            return

        if not MIN_DURATION <= seconds <= MAX_DURATION:
            await ctx.send(
                embed=error_embed(
                    "Invalid Duration",
                    f"> A giveaway has to run between `{MIN_DURATION}s` and `60d`.",
                ),
                ephemeral=True,
            )
            return

        winners = max(1, min(int(winners or 1), MAX_WINNERS))
        target = channel or ctx.channel

        record = {
            "prize": prize_text[:200],
            "host_id": ctx.author.id,
            "channel_id": target.id,
            "created_at": int(time.time()),
            "ends_at": int(time.time()) + seconds,
            "winners": winners,
            "entries": [],
            "ended": False,
            "winner_ids": [],
        }

        try:
            message = await target.send(embed=giveaway_embed(record), allowed_mentions=NO_MENTIONS)
        except discord.Forbidden:
            await ctx.send(
                embed=error_embed("Cannot Post", f"> I cannot post in {target.mention}."),
                ephemeral=True,
            )
            return

        save_giveaway(ctx.guild.id, message.id, record)
        # The button carries the message ID, which only exists once it has been sent.
        try:
            await message.edit(view=giveaway_view(message.id))
        except discord.HTTPException:
            logging.warning("Could not attach the entry button to giveaway %s", message.id)

        if ctx.interaction or target.id != ctx.channel.id:
            await ctx.send(
                embed=success_embed(
                    "Giveaway Started",
                    f"> **{prize_text}** — `{winners}` winner(s), ending <t:{record['ends_at']}:R> in {target.mention}.",
                ),
                ephemeral=True,
            )

    @commands.command(name="gend", help="End a running giveaway now.")
    @commands.guild_only()
    async def gend(self, ctx: commands.Context, message_id: str):
        if not await self._require_permission(ctx):
            return
        record = get_giveaway(ctx.guild.id, int(message_id)) if message_id.isdigit() else None
        if record is None:
            await ctx.send(embed=error_embed("Unknown Giveaway", "> No giveaway with that message ID."), ephemeral=True)
            return
        if record.get("ended"):
            await ctx.send(embed=error_embed("Already Ended", "> That giveaway has already finished."), ephemeral=True)
            return

        await ctx.defer(ephemeral=True)
        await end_giveaway(self.bot, ctx.guild, int(message_id), record)
        await ctx.send(embed=success_embed("Giveaway Ended", "> The winners have been drawn."), ephemeral=True)

    @commands.command(name="greroll", help="Draw a new winner for a finished giveaway.")
    @commands.guild_only()
    async def greroll(self, ctx: commands.Context, message_id: str):
        if not await self._require_permission(ctx):
            return
        record = get_giveaway(ctx.guild.id, int(message_id)) if message_id.isdigit() else None
        if record is None:
            await ctx.send(embed=error_embed("Unknown Giveaway", "> No giveaway with that message ID."), ephemeral=True)
            return
        if not record.get("ended"):
            await ctx.send(embed=error_embed("Still Running", "> That giveaway has not ended yet."), ephemeral=True)
            return

        await ctx.defer(ephemeral=True)
        winner_ids = await end_giveaway(self.bot, ctx.guild, int(message_id), record, reroll=True)
        await ctx.send(
            embed=success_embed(
                "Giveaway Rerolled",
                "> A new winner has been drawn." if winner_ids else "> There was nobody left to draw.",
            ),
            ephemeral=True,
        )

    @tasks.loop(seconds=15)
    async def giveaway_loop(self):
        for guild_id, message_id, record in due_giveaways():
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            try:
                await end_giveaway(self.bot, guild, message_id, record)
            except Exception:
                logging.exception("Failed to end giveaway %s", message_id)

    @giveaway_loop.before_loop
    async def before_giveaway_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Giveaways(bot))
