"""Quarantine: strip a member down to a single visible channel.

A quarantined member loses every role they hold and gains the quarantine role, which
is denied `View Channel` everywhere except the quarantine channel. Their old roles are
kept on disk so `-unquarantine` can hand every one of them back.

The bot also quarantines on its own. Two families of trip wire run automatically:

* Mass mentions — pinging people in bursts, pinging @everyone/@here, or pinging the
  FTO role outside its own channel. Department Overseers ride these out.
* Raid behaviour — deleting, editing or creating roles and channels in bulk, or
  clearing members out. Nobody rides these out except Jensyy.
"""

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON,
    success_embed, error_embed, warning_embed, info_embed, embed_description, user_tag,
)
from cogs.settings import get_permission_role_ids, get_permission_user_ids
from cogs.training import find_fto_role
from config import JENSYY_ID, is_bot_admin

QUARANTINE_FILE = Path(__file__).resolve().parent.parent / "quarantine.json"

QUARANTINE_ROLE_ID = 1537661587668602890
# The one channel a quarantined member can still see. Nothing about the quarantine is
# posted here — the member being punished is sitting in it.
QUARANTINE_CHANNEL_ID = 1140915873289355290
# Where every quarantine and release is logged, out of sight of quarantined members.
QUARANTINE_LOG_CHANNEL_ID = 1538636949445935175

# Roles allowed to quarantine and unquarantine. Matched by name so the command works
# without hard-coding IDs; extra roles and users can be added through
# `-settings` → Permissions → Quarantine.
QUARANTINE_STAFF_ROLE_NAMES = frozenset({
    "office of the chief",
    "department overseer",
    "csrp high rank",
    "csrp leadership team",
})

# Holders of these roles can only be quarantined by a bot administrator, so the Office
# of The Chief cannot quarantine them. Releasing them is not restricted.
PROTECTED_ROLE_NAMES = frozenset({"department overseer"})

# Roles the automatic trip wires never fire on. Department Overseers run the server, so
# they are not auto-quarantined; the destructive-action wires below ignore this list and
# only ever spare Jensyy.
AUTO_EXEMPT_ROLE_NAMES = frozenset({"department overseer"})
AUTO_EXEMPT_ROLE_IDS = frozenset({
    1498651691699015833,  # exempt from the mass-mention wire specifically
})

# Anti-ping trip wires. Both windows run at once and the pings do not have to be at the
# same person: a burst rule catches somebody spraying pings, and a slower rule catches
# somebody spreading the same behaviour out over the hour.
MENTION_WINDOWS = (
    (6, 7 * 60),    # 6+ pings inside 7 minutes
    (8, 45 * 60),   # 8+ pings inside 45 minutes
)
MENTION_RETENTION = max(window for _, window in MENTION_WINDOWS)

# The FTO role may only be pinged here. Anywhere else is a quarantine.
FTO_PING_CHANNEL_ID = 1171708947485446144

# Pinging a role that reaches more than this many people is treated the same way as an
# @everyone: one message is enough to be quarantined for it, no burst required. Bots do
# not count towards the total, so a role full of integrations is not a trap.
BIG_ROLE_MEMBER_LIMIT = 10

# Announcement channels where pinging a long list of people is the entire point —
# pass results, quota enforcement, promotions. Nothing said here counts towards the
# mass-mention wire.
MENTION_EXEMPT_CHANNEL_IDS = frozenset({1208526355613093980})

# Raid trip wires. Somebody tearing the server apart is quarantined no matter what they
# hold — only Jensyy is spared — so a compromised high-rank account cannot delete its
# way through the server. Roles and channels are counted together: two deletions is the
# allowance, the third trips the wire.
DESTRUCTIVE_WINDOW = 60 * 60  # seconds

DESTRUCTIVE_LIMITS = {
    "delete": (3, "deleted `{count}` roles/channels"),
    "edit": (3, "edited `{count}` roles/channels"),
    "create": (6, "created `{count}` roles/channels"),
    "purge": (3, "banned or kicked `{count}` members"),
}

# How long to wait for Discord to write the audit log entry for an action.
AUDIT_LOOKUP_DELAY = 1.5
AUDIT_WINDOW_SECONDS = 15

NO_MENTIONS = discord.AllowedMentions.none()


# --- Storage ---------------------------------------------------------------

def _read_state() -> dict:
    try:
        with open(QUARANTINE_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = QUARANTINE_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(QUARANTINE_FILE)


def save_quarantine(guild_id: int, user_id: int, role_ids: list[int], *, actor_id: int, reason: str) -> None:
    data = _read_state()
    data.setdefault(str(guild_id), {})[str(user_id)] = {
        "roles": [int(role_id) for role_id in role_ids],
        "actor_id": actor_id,
        "reason": reason,
        "at": int(time.time()),
    }
    _write_state(data)


def pop_quarantine(guild_id: int, user_id: int) -> Optional[dict]:
    data = _read_state()
    guild_bucket = data.get(str(guild_id)) or {}
    record = guild_bucket.pop(str(user_id), None)
    if record is not None:
        _write_state(data)
    return record


def get_quarantine(guild_id: int, user_id: int) -> Optional[dict]:
    return (_read_state().get(str(guild_id)) or {}).get(str(user_id))


# --- Permissions -----------------------------------------------------------

def can_quarantine(member: discord.Member) -> bool:
    if not isinstance(member, discord.Member):
        return False
    if is_bot_admin(member):
        return True
    if member.id in set(get_permission_user_ids(member.guild.id, "quarantine")):
        return True

    role_ids = {role.id for role in member.roles}
    if role_ids & set(get_permission_role_ids(member.guild.id, "quarantine")):
        return True
    return any(role.name.strip().lower() in QUARANTINE_STAFF_ROLE_NAMES for role in member.roles)


def is_quarantine_immune(member: discord.Member) -> bool:
    """Only Jensyy is exempt from being quarantined."""
    return member.id == JENSYY_ID


def is_protected_target(member: discord.Member) -> bool:
    """True for members only a bot administrator may quarantine."""
    if not isinstance(member, discord.Member):
        return False
    return any(role.name.strip().lower() in PROTECTED_ROLE_NAMES for role in member.roles)


def is_auto_exempt(member: discord.Member) -> bool:
    """True for members the mass-mention wire leaves alone."""
    if not isinstance(member, discord.Member):
        return False
    if is_quarantine_immune(member):
        return True
    return any(
        role.id in AUTO_EXEMPT_ROLE_IDS or role.name.strip().lower() in AUTO_EXEMPT_ROLE_NAMES
        for role in member.roles
    )


def restorable_roles(guild: discord.Guild, member: discord.Member) -> list[discord.Role]:
    """The member's roles that the bot is actually able to take away and give back.

    Managed roles (bot roles, the booster role) and anything at or above the bot's own
    top role are left alone — Discord refuses those edits, and trying would abort the
    whole quarantine.
    """
    top = guild.me.top_role
    return [
        role
        for role in member.roles
        if not role.is_default() and not role.managed and role < top
    ]


# --- Channel isolation -----------------------------------------------------

async def ensure_isolation(guild: discord.Guild, role: discord.Role) -> int:
    """Deny the quarantine role every channel except the quarantine channel.

    Overwrites are set on categories rather than each channel, so a normal server
    costs a handful of API calls. Channels that already read correctly are skipped,
    which makes repeat runs almost free.
    """
    updated = 0
    targets: list[discord.abc.GuildChannel] = [
        *guild.categories,
        *[channel for channel in guild.channels if channel.category is None and not isinstance(channel, discord.CategoryChannel)],
    ]

    for channel in targets:
        if channel.id == QUARANTINE_CHANNEL_ID:
            continue
        current = channel.overwrites_for(role)
        if current.view_channel is False:
            continue
        current.update(view_channel=False)
        try:
            await channel.set_permissions(role, overwrite=current, reason="Quarantine isolation")
            updated += 1
        except discord.HTTPException as error:
            logging.warning("Quarantine isolation failed for #%s: %s", channel, error)

    quarantine_channel = guild.get_channel(QUARANTINE_CHANNEL_ID)
    if quarantine_channel is not None:
        current = quarantine_channel.overwrites_for(role)
        if not (current.view_channel and current.send_messages and current.read_message_history):
            current.update(view_channel=True, send_messages=True, read_message_history=True)
            try:
                await quarantine_channel.set_permissions(role, overwrite=current, reason="Quarantine isolation")
                updated += 1
            except discord.HTTPException as error:
                logging.warning("Could not open the quarantine channel to the role: %s", error)
    return updated


# --- Cog -------------------------------------------------------------------

class Quarantine(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # guild id -> user id -> timestamps of recent user pings
        self.ping_history: dict[int, dict[int, deque[float]]] = defaultdict(lambda: defaultdict(deque))
        # (guild id, user id, kind) -> timestamps of recent destructive changes
        self.destructive_history: dict[tuple[int, int, str], deque[float]] = defaultdict(deque)
        # Guards against a burst of messages quarantining the same person twice over.
        self.in_progress: set[tuple[int, int]] = set()

    def quarantine_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        return guild.get_role(QUARANTINE_ROLE_ID)

    # --- core actions ---

    async def apply_quarantine(
        self,
        member: discord.Member,
        *,
        actor: discord.abc.User,
        reason: str,
        force: bool = False,
    ) -> tuple[bool, str]:
        """Strip every role and isolate ``member``. Returns (ok, message).

        ``force`` skips the Department Overseer protection, for the destructive-action
        wires that are meant to catch a high rank going rogue. Jensyy is never caught.
        """
        guild = member.guild
        role = self.quarantine_role(guild)
        if role is None:
            return False, f"The quarantine role (`{QUARANTINE_ROLE_ID}`) does not exist in this server."
        if role >= guild.me.top_role:
            return False, "The quarantine role is above my highest role, so I cannot assign it."
        if role in member.roles:
            return False, f"{member.mention} is already quarantined."
        if is_quarantine_immune(member):
            return False, f"{member.mention} cannot be quarantined."
        if not force and is_protected_target(member) and not is_bot_admin(actor):
            return False, (
                f"{member.mention} is a Department Overseer, so only <@{JENSYY_ID}> can quarantine them. "
                "Releasing them is not restricted."
            )
        if member.id == guild.owner_id:
            return False, "The server owner cannot be quarantined."
        if member.top_role >= guild.me.top_role:
            return False, f"{member.mention} has a role above mine, so I cannot change their roles."

        await ensure_isolation(guild, role)

        removable = restorable_roles(guild, member)
        # Record the roles first: if the edit half-applies, unquarantine can still
        # put the member back together.
        save_quarantine(guild.id, member.id, [r.id for r in removable], actor_id=actor.id, reason=reason)

        try:
            await member.edit(roles=[role], reason=f"Quarantined by {actor}: {reason}")
        except discord.Forbidden:
            pop_quarantine(guild.id, member.id)
            return False, "I do not have permission to edit that member's roles."
        except discord.HTTPException as error:
            pop_quarantine(guild.id, member.id)
            return False, f"Discord rejected the role update: `{error}`"

        await self.notify_member(member, actor=actor, reason=reason)

        kept = [r for r in member.roles if r not in removable and not r.is_default() and r.id != role.id]
        note = f" `{len(kept)}` role(s) could not be removed." if kept else ""
        return True, f"Removed `{len(removable)}` role(s) and quarantined {member.mention}.{note}"

    async def notify_member(self, member: discord.Member, *, actor: discord.abc.User, reason: str) -> bool:
        """Tell a quarantined member why. Closed DMs are not an error."""
        embed = warning_embed(
            "You Have Been Quarantined",
            embed_description(
                f"You have been quarantined in **{member.guild.name}**. Every role you held has "
                "been removed and saved, and they are given back when you are released.",
                (
                    f"> **Reason:** {reason}\n"
                    f"> **Quarantined By:** {'the automatic protection system' if actor.bot else user_tag(actor)}\n"
                    f"> **Date:** <t:{int(time.time())}:f>"
                ),
                f"You can still speak in <#{QUARANTINE_CHANNEL_ID}>. Appeal there if you believe "
                "this was a mistake.",
            ),
        )
        embed.set_author(name=member.guild.name, icon_url=member.guild.icon.url if member.guild.icon else LAPD_ICON)
        try:
            await member.send(embed=embed)
            return True
        except (discord.Forbidden, discord.HTTPException):
            logging.info("Could not DM quarantine notice to %s", member)
            return False

    async def lift_quarantine(self, member: discord.Member, *, actor: discord.abc.User) -> tuple[bool, str]:
        guild = member.guild
        role = self.quarantine_role(guild)
        record = get_quarantine(guild.id, member.id)
        if role is None:
            return False, f"The quarantine role (`{QUARANTINE_ROLE_ID}`) does not exist in this server."
        if role not in member.roles and record is None:
            return False, f"{member.mention} is not quarantined."

        saved_ids = [int(role_id) for role_id in (record or {}).get("roles", [])]
        restore, missing = [], 0
        for role_id in saved_ids:
            saved = guild.get_role(role_id)
            if saved is None or saved.managed or saved >= guild.me.top_role:
                missing += 1
                continue
            restore.append(saved)

        # Everything they hold now, minus the quarantine role, plus what they had before.
        keep = [r for r in member.roles if r.id != role.id and not r.is_default()]
        try:
            await member.edit(roles=list({r.id: r for r in keep + restore}.values()), reason=f"Unquarantined by {actor}")
        except discord.Forbidden:
            return False, "I do not have permission to edit that member's roles."
        except discord.HTTPException as error:
            return False, f"Discord rejected the role update: `{error}`"

        pop_quarantine(guild.id, member.id)
        note = f" `{missing}` saved role(s) no longer exist or are above me." if missing else ""
        return True, f"Restored `{len(restore)}` role(s) to {member.mention} and removed the quarantine role.{note}"

    async def log_action(self, guild: discord.Guild, embed: discord.Embed) -> None:
        # Never the quarantine channel itself: the member being punished can read it.
        channel = guild.get_channel(QUARANTINE_LOG_CHANNEL_ID)
        if channel is None or channel.id == QUARANTINE_CHANNEL_ID:
            return
        try:
            await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
        except discord.HTTPException:
            pass

    # --- commands ---

    async def _require_permission(self, ctx: commands.Context) -> bool:
        if can_quarantine(ctx.author):
            return True
        await ctx.send(
            embed=error_embed(
                "Not Permitted",
                "Only the Office of The Chief, Department Overseer, CSRP High Rank, and CSRP Leadership Team can use this command.",
            ),
            ephemeral=True,
        )
        return False

    @commands.hybrid_command(name="quarantine", description="Remove every role from a member and isolate them.")
    @app_commands.describe(member="The member to quarantine.", reason="Why they are being quarantined.")
    @commands.guild_only()
    async def quarantine(self, ctx: commands.Context, member: discord.Member, *, reason: str = "No reason provided"):
        if not await self._require_permission(ctx):
            return

        await ctx.defer()
        ok, message = await self.apply_quarantine(member, actor=ctx.author, reason=reason)
        if not ok:
            await ctx.send(embed=error_embed("Quarantine Failed", f"> {message}"), allowed_mentions=NO_MENTIONS)
            return

        embed = success_embed(
            "Member Quarantined",
            embed_description(
                f"> {message}",
                (
                    f"> **Member:** {user_tag(member)}\n"
                    f"> **Moderator:** {user_tag(ctx.author)}\n"
                    f"> **Reason:** {reason}\n"
                    f"> **Restore With:** `-unq {member.id}`"
                ),
            ),
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        await self.log_action(ctx.guild, embed)

    @commands.hybrid_command(
        name="unquarantine",
        aliases=["unq"],
        description="Restore every role a quarantined member had.",
    )
    @app_commands.describe(member="The member to release from quarantine.")
    @commands.guild_only()
    async def unquarantine(self, ctx: commands.Context, member: discord.Member):
        if not await self._require_permission(ctx):
            return

        await ctx.defer()
        ok, message = await self.lift_quarantine(member, actor=ctx.author)
        if not ok:
            await ctx.send(embed=error_embed("Unquarantine Failed", f"> {message}"), allowed_mentions=NO_MENTIONS)
            return

        embed = success_embed(
            "Member Released",
            embed_description(
                f"> {message}",
                f"> **Member:** {user_tag(member)}\n> **Moderator:** {user_tag(ctx.author)}",
            ),
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)
        await self.log_action(ctx.guild, embed)

    @commands.command(name="quarantinesetup", help="Reapply the quarantine role's channel restrictions.")
    @commands.guild_only()
    async def quarantinesetup(self, ctx: commands.Context):
        if not await self._require_permission(ctx):
            return
        role = self.quarantine_role(ctx.guild)
        if role is None:
            await ctx.send(embed=error_embed("Missing Role", f"> The quarantine role (`{QUARANTINE_ROLE_ID}`) does not exist."))
            return

        await ctx.defer()
        updated = await ensure_isolation(ctx.guild, role)
        await ctx.send(
            embed=success_embed(
                "Quarantine Configured",
                embed_description(
                    f"> Updated `{updated}` channel permission set(s).",
                    f"> Quarantined members can only see <#{QUARANTINE_CHANNEL_ID}>.",
                ),
            )
        )

    @commands.command(name="quarantined", help="List everyone currently quarantined.")
    @commands.guild_only()
    async def quarantined(self, ctx: commands.Context):
        if not await self._require_permission(ctx):
            return
        records = _read_state().get(str(ctx.guild.id)) or {}
        if not records:
            await ctx.send(embed=info_embed("Quarantine", "> Nobody is currently quarantined."))
            return

        lines = [
            f"> <@{user_id}> — `{len(record.get('roles', []))}` role(s) held, "
            f"<t:{int(record.get('at', 0))}:R> by <@{record.get('actor_id')}>"
            for user_id, record in list(records.items())[:25]
        ]
        embed = info_embed("Quarantine", embed_description(f"> `{len(records)}` member(s) quarantined.", "\n".join(lines)))
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    # --- anti mass ping ---

    def _record_pings(self, message: discord.Message) -> deque[float]:
        """Add this message's user pings to the sender's window and return the window."""
        pings = [
            user
            for user in message.mentions
            if not user.bot and user.id != message.author.id
        ]
        # Replies ping the author automatically; don't punish someone for replying.
        if message.reference is not None and message.type is discord.MessageType.reply:
            replied = getattr(message.reference.resolved, "author", None)
            if replied is not None and not message.mention_everyone:
                pings = [user for user in pings if user.id != replied.id]

        now = time.monotonic()
        history = self.ping_history[message.guild.id][message.author.id]
        history.extend([now] * len(pings))
        while history and now - history[0] > MENTION_RETENTION:
            history.popleft()
        return history

    def _mention_trigger(self, message: discord.Message) -> Optional[str]:
        """The mass-mention rule this message breaks, if it breaks one."""
        # Pass pings, quota enforcement and the like live in the exempt channels, and
        # they are meant to name a lot of people at once.
        if message.channel.id in MENTION_EXEMPT_CHANNEL_IDS:
            return None

        # `mention_everyone` is only true when the ping actually went out, so somebody
        # typing @everyone without the permission to use it is not punished for it.
        if message.mention_everyone:
            return "Pinged @everyone or @here"

        # `find_fto_role` reads the settings file, so it is only consulted when the
        # message actually pings a role — otherwise it would run on every message sent.
        if message.role_mentions:
            in_fto_channel = message.channel.id == FTO_PING_CHANNEL_ID
            fto_role = find_fto_role(message.guild)
            if not in_fto_channel and fto_role is not None and fto_role in message.role_mentions:
                return f"Pinged the {fto_role.name} role outside <#{FTO_PING_CHANNEL_ID}>"

            for role in message.role_mentions:
                # The FTO role is allowed in its own channel; every other big role is not
                # allowed anywhere outside the exempt announcement channels.
                if in_fto_channel and fto_role is not None and role.id == fto_role.id:
                    continue
                reach = sum(1 for member in role.members if not member.bot)
                if reach > BIG_ROLE_MEMBER_LIMIT:
                    return f"Pinged the {role.name} role, which reaches `{reach}` members"

        history = self._record_pings(message)
        now = time.monotonic()
        for threshold, window in MENTION_WINDOWS:
            recent = sum(1 for stamp in history if now - stamp <= window)
            if recent >= threshold:
                return f"Mass ping: `{recent}` pings within {window // 60} minutes"
        return None

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or not isinstance(message.author, discord.Member):
            return

        # Counting pings is in-memory and runs on every message, so the role lookup is
        # deferred until a wire is actually tripped.
        reason = self._mention_trigger(message)
        if reason is None:
            return
        # Department Overseers and the exempt role are the only ones who ride out a mass
        # mention. Every other wire in this cog still applies to them.
        if is_auto_exempt(message.author):
            return

        key = (message.guild.id, message.author.id)
        if key in self.in_progress:
            return
        self.in_progress.add(key)
        try:
            member = message.author
            role = self.quarantine_role(message.guild)
            if role is None or role in member.roles:
                return

            ok, detail = await self.apply_quarantine(member, actor=self.bot.user, reason=reason)
            if not ok:
                logging.warning("Auto-quarantine of %s failed: %s", member, detail)
                return

            self.ping_history[message.guild.id].pop(member.id, None)
            embed = warning_embed(
                "Member Auto-Quarantined",
                embed_description(
                    f"> {detail}",
                    (
                        f"> **Member:** {user_tag(member)}\n"
                        f"> **Trigger:** {reason}\n"
                        f"> **Channel:** {message.channel.mention}\n"
                        f"> **Restore With:** `-unq {member.id}`"
                    ),
                ),
            )
            await self.log_action(message.guild, embed)
            if message.channel.id != QUARANTINE_CHANNEL_ID:
                try:
                    await message.channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
                except discord.HTTPException:
                    pass
        finally:
            self.in_progress.discard(key)

    # --- destructive action wires ---

    async def _audit_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: Optional[int] = None,
    ) -> Optional[discord.Member]:
        """Whoever just did this, if the audit log will say and we can read it."""
        if guild.me is None or not guild.me.guild_permissions.view_audit_log:
            return None

        # Discord writes the audit entry a moment after the gateway event arrives.
        await asyncio.sleep(AUDIT_LOOKUP_DELAY)
        cutoff = time.time() - AUDIT_WINDOW_SECONDS
        try:
            async for entry in guild.audit_logs(limit=8, action=action):
                if entry.created_at.timestamp() < cutoff:
                    return None
                if target_id is not None and getattr(entry.target, "id", None) != target_id:
                    continue
                user = entry.user
                if user is None:
                    return None
                return guild.get_member(user.id)
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    def _record_destructive(self, guild_id: int, user_id: int, kind: str) -> int:
        now = time.monotonic()
        history = self.destructive_history[(guild_id, user_id, kind)]
        history.append(now)
        while history and now - history[0] > DESTRUCTIVE_WINDOW:
            history.popleft()
        return len(history)

    async def _handle_destructive(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        kind: str,
        detail: str,
        *,
        target_id: Optional[int] = None,
    ) -> None:
        """Count a destructive change and quarantine whoever is stacking them up."""
        member = await self._audit_actor(guild, action, target_id)
        if member is None or member.bot:
            return
        # Nobody is spared here except Jensyy: rank is exactly what an attacker takes.
        if is_quarantine_immune(member):
            return

        threshold, template = DESTRUCTIVE_LIMITS[kind]
        count = self._record_destructive(guild.id, member.id, kind)
        if count < threshold:
            return

        key = (guild.id, member.id)
        if key in self.in_progress:
            return
        self.in_progress.add(key)
        try:
            role = self.quarantine_role(guild)
            if role is None or role in member.roles:
                return

            reason = f"Server protection: {template.format(count=count)} within {DESTRUCTIVE_WINDOW // 60} minutes"
            ok, message = await self.apply_quarantine(member, actor=self.bot.user, reason=reason, force=True)
            if not ok:
                logging.warning("Protection quarantine of %s failed: %s", member, message)
                return

            self.destructive_history.pop((guild.id, member.id, kind), None)
            embed = warning_embed(
                "Member Auto-Quarantined",
                embed_description(
                    f"> {message}",
                    (
                        f"> **Member:** {user_tag(member)}\n"
                        f"> **Trigger:** {reason}\n"
                        f"> **Last Action:** {detail}\n"
                        f"> **Restore With:** `-unq {member.id}`"
                    ),
                ),
            )
            await self.log_action(guild, embed)
        finally:
            self.in_progress.discard(key)

    # Deletions, edits and creations are each pooled across roles and channels, so
    # somebody alternating between the two still trips the same wire.

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        await self._handle_destructive(
            role.guild,
            discord.AuditLogAction.role_delete,
            "delete",
            f"Deleted role `{role.name}`",
            target_id=role.id,
        )

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        await self._handle_destructive(
            channel.guild,
            discord.AuditLogAction.channel_delete,
            "delete",
            f"Deleted channel `{channel.name}`",
            target_id=channel.id,
        )

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        await self._handle_destructive(
            role.guild,
            discord.AuditLogAction.role_create,
            "create",
            f"Created role `{role.name}`",
            target_id=role.id,
        )

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        await self._handle_destructive(
            channel.guild,
            discord.AuditLogAction.channel_create,
            "create",
            f"Created channel `{channel.name}`",
            target_id=channel.id,
        )

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        if before.name != after.name:
            detail = f"Renamed role `{before.name}` to `{after.name}`"
        elif (
            before.permissions != after.permissions
            or before.colour != after.colour
            or before.hoist != after.hoist
            or before.mentionable != after.mentionable
        ):
            detail = f"Edited role `{after.name}`"
        else:
            # Position shuffles fire this event constantly; they are not an edit.
            return

        await self._handle_destructive(
            after.guild,
            discord.AuditLogAction.role_update,
            "edit",
            detail,
            target_id=after.id,
        )

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        if before.name != after.name:
            detail = f"Renamed channel `{before.name}` to `{after.name}`"
        elif before.overwrites != after.overwrites:
            detail = f"Changed permissions on `{after.name}`"
        else:
            return

        await self._handle_destructive(
            after.guild,
            discord.AuditLogAction.channel_update,
            "edit",
            detail,
            target_id=after.id,
        )

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User):
        await self._handle_destructive(
            guild,
            discord.AuditLogAction.ban,
            "purge",
            f"Banned {user_tag(user)}",
            target_id=user.id,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Only counts when the audit log says somebody was kicked, not on a leave."""
        await self._handle_destructive(
            member.guild,
            discord.AuditLogAction.kick,
            "purge",
            f"Kicked {user_tag(member)}",
            target_id=member.id,
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """Rejoining does not wash off a quarantine."""
        record = get_quarantine(member.guild.id, member.id)
        if record is None:
            return
        role = self.quarantine_role(member.guild)
        if role is None or role >= member.guild.me.top_role:
            return
        try:
            await member.add_roles(role, reason="Rejoined while quarantined")
        except discord.HTTPException as error:
            logging.warning("Could not re-apply quarantine to %s: %s", member, error)


async def setup(bot):
    await bot.add_cog(Quarantine(bot))
