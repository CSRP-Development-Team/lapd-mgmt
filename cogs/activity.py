"""Officer inactivity watch.

Every message an officer sends refreshes their activity clock. When somebody holding
the Los Angeles Police Department role has gone two weeks without saying anything,
Internal Affairs is pinged in the departure alert channel — the same place they are
told about somebody leaving.

Members the bot has never seen speak are given a baseline the first time they are
scanned rather than being reported straight away, so turning this on does not fire a
fortnight's worth of alerts at once. An officer who stays quiet is re-reported weekly.
"""

import json
import logging
import time
from pathlib import Path
from typing import Iterable, Optional

import discord
from discord.ext import commands, tasks

from cogs.helpers import BLANK_COLOR, LAPD_ICON, brand_footer, embed_description, error_embed, user_tag
from config import is_bot_admin

ACTIVITY_FILE = Path(__file__).resolve().parent.parent / "activity.json"

# Where Internal Affairs is told about inactive officers.
ALERT_CHANNEL_ID = 1244251745362907217
ALERT_ROLE_NAMES = ("internal affairs division", "internal affairs")

# Whose silence is worth reporting.
WATCHED_ROLE_NAMES = ("los angeles police department",)

INACTIVE_AFTER = 14 * 24 * 60 * 60
# How long before an officer who is still quiet is reported again.
REALERT_AFTER = 7 * 24 * 60 * 60

SCAN_INTERVAL_HOURS = 6
FLUSH_MINUTES = 5
# Officers per alert message, so a backlog cannot produce a 40-embed wall.
ALERTS_PER_MESSAGE = 20

PING_MENTIONS = discord.AllowedMentions(roles=True, users=False, everyone=False)
NO_MENTIONS = discord.AllowedMentions.none()


# --- Storage ---------------------------------------------------------------

def _read() -> dict:
    try:
        with open(ACTIVITY_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write(data: dict) -> None:
    tmp = ACTIVITY_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    tmp.replace(ACTIVITY_FILE)


def last_seen(guild_id: int, user_id: int) -> Optional[int]:
    entry = (_read().get(str(guild_id)) or {}).get(str(user_id))
    if not entry:
        return None
    return int(entry.get("last") or 0) or None


def find_alert_role(guild: discord.Guild) -> Optional[discord.Role]:
    by_name = {role.name.strip().lower(): role for role in guild.roles}
    for name in ALERT_ROLE_NAMES:
        if name in by_name:
            return by_name[name]
    return None


def watched_roles(guild: discord.Guild) -> list[discord.Role]:
    return [role for role in guild.roles if role.name.strip().lower() in WATCHED_ROLE_NAMES]


class Activity(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.state = _read()
        self.dirty = False

    async def cog_load(self):
        self.flush_activity.start()
        self.inactivity_scan.start()

    async def cog_unload(self):
        self.flush_activity.cancel()
        self.inactivity_scan.cancel()
        self._flush()

    # --- state ---

    def _bucket(self, guild_id: int) -> dict:
        return self.state.setdefault(str(guild_id), {})

    def _entry(self, guild_id: int, user_id: int) -> dict:
        return self._bucket(guild_id).setdefault(str(user_id), {})

    def _flush(self) -> None:
        if not self.dirty:
            return
        try:
            _write(self.state)
            self.dirty = False
        except OSError:
            logging.exception("Could not write the activity file")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Anything an officer says resets their clock. Writes are batched."""
        if message.guild is None or message.author.bot:
            return
        self._entry(message.guild.id, message.author.id)["last"] = int(time.time())
        self.dirty = True

    @tasks.loop(minutes=FLUSH_MINUTES)
    async def flush_activity(self):
        self._flush()

    @flush_activity.before_loop
    async def before_flush(self):
        await self.bot.wait_until_ready()

    # --- scanning ---

    def inactive_officers(self, guild: discord.Guild) -> list[tuple[discord.Member, int]]:
        """``(member, last seen)`` for officers past the inactivity threshold."""
        roles = watched_roles(guild)
        if not roles:
            return []

        now = int(time.time())
        seen: set[int] = set()
        inactive: list[tuple[discord.Member, int]] = []
        for role in roles:
            for member in role.members:
                if member.bot or member.id in seen:
                    continue
                seen.add(member.id)

                entry = self._entry(guild.id, member.id)
                last = int(entry.get("last") or 0)
                if not last:
                    # First sighting: start their clock rather than report silence we
                    # were never watching for.
                    entry["last"] = now
                    self.dirty = True
                    continue
                if now - last < INACTIVE_AFTER:
                    continue

                alerted = int(entry.get("alerted") or 0)
                if alerted and now - alerted < REALERT_AFTER:
                    continue
                inactive.append((member, last))
        return inactive

    async def report(self, guild: discord.Guild, officers: list[tuple[discord.Member, int]]) -> int:
        channel = guild.get_channel(ALERT_CHANNEL_ID)
        if channel is None:
            logging.warning("Inactivity alert channel %s is unreachable in %s", ALERT_CHANNEL_ID, guild.id)
            return 0

        role = find_alert_role(guild)
        content = role.mention if role else None
        now = int(time.time())
        sent = 0

        for index in range(0, len(officers), ALERTS_PER_MESSAGE):
            batch = officers[index : index + ALERTS_PER_MESSAGE]
            lines = [
                f"> {member.mention} {user_tag(member)} — last spoke <t:{last}:R> (<t:{last}:d>)"
                for member, last in batch
            ]
            embed = discord.Embed(
                title="Officer Inactivity",
                description=embed_description(
                    f"`{len(batch)}` officer(s) have not sent a message in **2+ weeks**.",
                    "\n".join(lines),
                    "> They are reported again in a week if they stay quiet.",
                ),
                color=BLANK_COLOR,
                timestamp=discord.utils.utcnow(),
            )
            embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
            brand_footer(embed)
            try:
                await channel.send(content=content, embed=embed, allowed_mentions=PING_MENTIONS)
            except discord.HTTPException:
                logging.exception("Could not post an inactivity alert in %s", guild.id)
                break

            for member, _ in batch:
                self._entry(guild.id, member.id)["alerted"] = now
                self.dirty = True
            sent += len(batch)

        self._flush()
        return sent

    @tasks.loop(hours=SCAN_INTERVAL_HOURS)
    async def inactivity_scan(self):
        for guild in self.bot.guilds:
            officers = self.inactive_officers(guild)
            if officers:
                await self.report(guild, officers)
        self._flush()

    @inactivity_scan.before_loop
    async def before_scan(self):
        await self.bot.wait_until_ready()

    @inactivity_scan.error
    async def scan_error(self, error: Exception):
        logging.exception("Inactivity scan failed: %s", error)

    # --- commands ---

    @commands.group(
        name="inactivity",
        aliases=["Inactivity"],
        invoke_without_command=True,
        help="Officer inactivity tools. Try -inactivity list.",
    )
    @commands.guild_only()
    async def inactivity_group(self, ctx: commands.Context):
        await ctx.send(
            embed=discord.Embed(
                title="Officer Inactivity",
                description=embed_description(
                    "> `-inactivity list` — officers who have not spoken in 2+ weeks.",
                    "> `-inactivity check <member>` — when one officer last spoke.",
                    f"> Internal Affairs is pinged in <#{ALERT_CHANNEL_ID}> automatically.",
                ),
                color=BLANK_COLOR,
            )
        )

    @inactivity_group.command(name="list", help="Show officers who have not spoken in 2+ weeks.")
    @commands.guild_only()
    async def inactivity_list(self, ctx: commands.Context):
        if not (is_bot_admin(ctx.author) or ctx.author.guild_permissions.manage_guild):
            await ctx.send(embed=error_embed("Not Permitted", "You do not have permission to use this command."))
            return

        # Listing must not consume the weekly re-alert window, so read without marking.
        now = int(time.time())
        officers = [
            (member, int(self._entry(ctx.guild.id, member.id).get("last") or 0))
            for member in self._watched_members(ctx.guild)
        ]
        overdue = sorted(
            [(member, last) for member, last in officers if last and now - last >= INACTIVE_AFTER],
            key=lambda row: row[1],
        )
        if not overdue:
            await ctx.send(
                embed=discord.Embed(
                    title="Officer Inactivity",
                    description="> Every officer has spoken within the last 2 weeks.",
                    color=BLANK_COLOR,
                )
            )
            return

        lines = [f"> {member.mention} — last spoke <t:{last}:R>" for member, last in overdue[:30]]
        embed = discord.Embed(
            title="Officer Inactivity",
            description=embed_description(f"`{len(overdue)}` officer(s) are inactive.", "\n".join(lines)),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @inactivity_group.command(name="check", help="Show when one officer last sent a message.")
    @commands.guild_only()
    async def inactivity_check(self, ctx: commands.Context, member: discord.Member):
        last = int(self._entry(ctx.guild.id, member.id).get("last") or 0)
        description = (
            f"> {member.mention} last spoke <t:{last}:R> (<t:{last}:f>)."
            if last
            else f"> {member.mention} has not been seen speaking since tracking began."
        )
        embed = discord.Embed(title="Officer Activity", description=description, color=BLANK_COLOR)
        brand_footer(embed)
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    def _watched_members(self, guild: discord.Guild) -> Iterable[discord.Member]:
        seen: set[int] = set()
        for role in watched_roles(guild):
            for member in role.members:
                if member.bot or member.id in seen:
                    continue
                seen.add(member.id)
                yield member


async def setup(bot):
    await bot.add_cog(Activity(bot))
