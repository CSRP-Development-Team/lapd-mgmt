"""Server logging.

Everything that happens in the server is written to the log channel: messages edited
and deleted, reactions added and removed, members joining and leaving (with the roles
they held), nickname and role changes, channels, roles, emojis, threads, voice, invites,
bans and webhooks.

Two channels are configured through `-settings` → Channels:

* **Server Log Channel** — everything.
* **Member Log Channel** — optional. When set, member events go here instead, leaving
  the server log for everything else.

Losing a member who held a command role also pings Internal Affairs, in the channel
named by ``DEPARTURE_ALERT_CHANNEL_ID``, with every role they had before leaving.

Embeds are batched: a burst of events is sent ten to a message rather than one at a
time, so a raid cannot rate-limit the bot out of logging it.
"""

import logging
from collections import defaultdict
from datetime import datetime
from time import monotonic
from typing import Iterable, Optional

import discord
from discord.ext import commands, tasks
from discord.utils import utcnow

from cogs.helpers import BLANK_COLOR, LAPD_ICON, brand_footer
from cogs.settings import get_guild_settings

# Departures worth waking Internal Affairs up for.
DEPARTURE_ALERT_CHANNEL_ID = 1244251745362907217
DEPARTURE_ALERT_ROLE_NAMES = ("internal affairs division", "internal affairs")
WATCHED_DEPARTURE_ROLE_NAMES = (
    "los angeles police department",
    "department overseer",
    "csrp high rank",
)

MAX_FIELD = 1000
MAX_LISTED_ROLES = 40
# Embeds waiting to be sent, per channel, before the oldest are dropped.
MAX_PENDING = 300
FLUSH_SECONDS = 2.0
EMBEDS_PER_MESSAGE = 10
# How far back to look in the audit log for whoever caused an event.
AUDIT_WINDOW_SECONDS = 15
# How long a guild's configured log channels are reused before being re-read.
TARGET_CACHE_SECONDS = 30

NO_MENTIONS = discord.AllowedMentions.none()
PING_MENTIONS = discord.AllowedMentions(roles=True, users=True, everyone=False)


# --- formatting ------------------------------------------------------------

def truncate(value: str, limit: int = MAX_FIELD) -> str:
    value = value or ""
    return value if len(value) <= limit else value[: limit - 1] + "…"


def describe(user: Optional[discord.abc.User]) -> str:
    if user is None:
        return "`unknown`"
    return f"{user.mention} (`{user}` · `{user.id}`)"


def role_list(roles: Iterable[discord.Role]) -> str:
    """Roles newest-first as mentions, trimmed to fit inside an embed field."""
    ordered = [role for role in sorted(roles, key=lambda r: r.position, reverse=True) if not role.is_default()]
    if not ordered:
        return "`none`"
    shown = ordered[:MAX_LISTED_ROLES]
    text = ", ".join(role.mention for role in shown)
    if len(ordered) > len(shown):
        text += f" and `{len(ordered) - len(shown)}` more"
    return truncate(text)


def channel_of(channel) -> str:
    if channel is None:
        return "`unknown`"
    mention = getattr(channel, "mention", None)
    return f"{mention} (`{channel}`)" if mention else f"`{channel}`"


def log_embed(title: str, *, description: str = "", fields: Optional[list[tuple[str, str, bool]]] = None,
              author: Optional[discord.abc.User] = None, thumbnail: Optional[str] = None) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=truncate(description, 4000),
        color=BLANK_COLOR,
        timestamp=utcnow(),
    )
    for name, value, inline in fields or []:
        embed.add_field(name=name, value=truncate(value), inline=inline)
    if author is not None:
        embed.set_author(name=str(author), icon_url=author.display_avatar.url)
        embed.set_footer(text=f"User ID: {author.id} • LAPD Management", icon_url=LAPD_ICON)
    else:
        brand_footer(embed)
    if thumbnail:
        embed.set_thumbnail(url=thumbnail)
    return embed


def field(name: str, value: str, inline: bool = False) -> tuple[str, str, bool]:
    return name, value, inline


# --- cog -------------------------------------------------------------------

class ServerLogs(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # channel id -> embeds waiting to be sent
        self.pending: dict[int, list[discord.Embed]] = defaultdict(list)
        # guild id -> (read at, {setting key: channel id}). Every event asks where it
        # should be written, and the settings live on disk, so the answer is held
        # briefly rather than re-read once per reaction.
        self._targets: dict[int, tuple[float, dict[str, Optional[int]]]] = {}

    async def cog_load(self):
        self.flush_logs.start()

    async def cog_unload(self):
        self.flush_logs.cancel()

    # --- routing ---

    def targets(self, guild: discord.Guild) -> dict[str, Optional[int]]:
        cached = self._targets.get(guild.id)
        now = monotonic()
        if cached is not None and now - cached[0] < TARGET_CACHE_SECONDS:
            return cached[1]

        settings = get_guild_settings(guild.id)
        resolved = {
            key: int(settings[key]) if settings.get(key) else None
            for key in ("server_log_channel", "member_log_channel")
        }
        self._targets[guild.id] = (now, resolved)
        return resolved

    def channel_id_for(self, guild: discord.Guild, key: str) -> Optional[int]:
        targets = self.targets(guild)
        return targets.get(key) or targets.get("server_log_channel")

    def log_channel_ids(self, guild: discord.Guild) -> set[int]:
        """Every channel this cog writes to, so its own output is never logged."""
        return {
            channel_id for channel_id in self.targets(guild).values() if channel_id
        } | {DEPARTURE_ALERT_CHANNEL_ID}

    def submit(self, guild: Optional[discord.Guild], embed: discord.Embed, *, key: str = "server_log_channel"):
        if guild is None:
            return
        channel_id = self.channel_id_for(guild, key)
        if channel_id is None:
            return
        queue = self.pending[channel_id]
        if len(queue) >= MAX_PENDING:
            del queue[: len(queue) - MAX_PENDING + 1]
            logging.warning("Server log backlog full for channel %s; dropping oldest entries", channel_id)
        queue.append(embed)

    def member_log(self, guild: Optional[discord.Guild], embed: discord.Embed):
        self.submit(guild, embed, key="member_log_channel")

    @tasks.loop(seconds=FLUSH_SECONDS)
    async def flush_logs(self):
        for channel_id, queue in list(self.pending.items()):
            if not queue:
                continue
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                queue.clear()
                continue
            batch, self.pending[channel_id] = queue[:EMBEDS_PER_MESSAGE], queue[EMBEDS_PER_MESSAGE:]
            try:
                await channel.send(embeds=batch, allowed_mentions=NO_MENTIONS)
            except discord.HTTPException as error:
                logging.warning("Could not write %s log embed(s) to %s: %s", len(batch), channel_id, error)

    @flush_logs.before_loop
    async def before_flush(self):
        await self.bot.wait_until_ready()

    def ignored(self, guild: Optional[discord.Guild], channel) -> bool:
        """True for events inside the log channels themselves."""
        if guild is None:
            return True
        channel_id = getattr(channel, "id", channel)
        return channel_id in self.log_channel_ids(guild)

    async def audit_actor(
        self,
        guild: discord.Guild,
        action: discord.AuditLogAction,
        target_id: Optional[int] = None,
    ) -> Optional[discord.abc.User]:
        """Whoever just did this, if the audit log will say and we can read it."""
        if guild.me is None or not guild.me.guild_permissions.view_audit_log:
            return None
        cutoff = utcnow().timestamp() - AUDIT_WINDOW_SECONDS
        try:
            async for entry in guild.audit_logs(limit=6, action=action):
                if entry.created_at.timestamp() < cutoff:
                    return None
                if target_id is None or getattr(entry.target, "id", None) == target_id:
                    return entry.user
        except (discord.Forbidden, discord.HTTPException):
            return None
        return None

    # --- messages ---

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Our own messages are skipped: views and timers edit them constantly, and none
        # of it is somebody doing something in the server.
        if self.ignored(after.guild, after.channel) or after.author.id == self.bot.user.id:
            return
        if before.content == after.content:
            return  # embed unfurls and pin flags fire this too
        self.submit(after.guild, log_embed(
            "Message Edited",
            description=f"A message by {describe(after.author)} was edited in {channel_of(after.channel)}.",
            fields=[
                field("Before", f"```{truncate(before.content or '(empty)', 900)}```"),
                field("After", f"```{truncate(after.content or '(empty)', 900)}```"),
                field("Jump", f"[Go to message]({after.jump_url})"),
            ],
            author=after.author,
        ))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        # Only for messages too old to be cached; the cached path above says more.
        if payload.cached_message is not None or payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or self.ignored(guild, payload.channel_id):
            return
        content = (payload.data or {}).get("content")
        if content is None:
            return
        self.submit(guild, log_embed(
            "Message Edited",
            description=f"An uncached message was edited in <#{payload.channel_id}>.",
            fields=[
                field("New Content", f"```{truncate(content or '(empty)', 900)}```"),
                field("Jump", f"[Go to message](https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id})"),
            ],
        ))

    @commands.Cog.listener()
    async def on_message_delete(self, message: discord.Message):
        if self.ignored(message.guild, message.channel):
            return
        actor = await self.audit_actor(message.guild, discord.AuditLogAction.message_delete, message.author.id)
        fields = [
            field("Content", f"```{truncate(message.content or '(no text)', 900)}```"),
            field("Deleted By", describe(actor) if actor else "`the author, or not recorded`"),
        ]
        if message.attachments:
            fields.append(field("Attachments", "\n".join(f"`{a.filename}` — {a.url}" for a in message.attachments)))
        self.submit(message.guild, log_embed(
            "Message Deleted",
            description=f"A message by {describe(message.author)} was deleted in {channel_of(message.channel)}.",
            fields=fields,
            author=message.author,
        ))

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.cached_message is not None or payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or self.ignored(guild, payload.channel_id):
            return
        self.submit(guild, log_embed(
            "Message Deleted",
            description=f"An uncached message was deleted in <#{payload.channel_id}>.",
            fields=[field("Message ID", f"`{payload.message_id}`")],
        ))

    @commands.Cog.listener()
    async def on_bulk_message_delete(self, messages: list[discord.Message]):
        if not messages:
            return
        first = messages[0]
        if self.ignored(first.guild, first.channel):
            return
        lines = [
            f"**{message.author}**: {truncate(message.content or '(no text)', 120)}"
            for message in messages[:20]
        ]
        if len(messages) > 20:
            lines.append(f"...and `{len(messages) - 20}` more.")
        self.submit(first.guild, log_embed(
            "Messages Purged",
            description=f"`{len(messages)}` messages were deleted in {channel_of(first.channel)}.",
            fields=[field("Messages", "\n".join(lines))],
        ))

    # --- reactions ---

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self._log_reaction(payload, added=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self._log_reaction(payload, added=False)

    async def _log_reaction(self, payload: discord.RawReactionActionEvent, *, added: bool):
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or self.ignored(guild, payload.channel_id):
            return
        user = payload.member or self.bot.get_user(payload.user_id)
        if payload.user_id == self.bot.user.id:
            return
        link = f"https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id}"
        self.submit(guild, log_embed(
            "Reaction Added" if added else "Reaction Removed",
            description=(
                f"{describe(user) if user else f'<@{payload.user_id}>'} "
                f"{'reacted with' if added else 'removed their'} {payload.emoji} "
                f"in <#{payload.channel_id}>."
            ),
            fields=[field("Message", f"[Go to message]({link})")],
            author=user if isinstance(user, (discord.Member, discord.User)) else None,
        ))

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent):
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or self.ignored(guild, payload.channel_id):
            return
        link = f"https://discord.com/channels/{payload.guild_id}/{payload.channel_id}/{payload.message_id}"
        self.submit(guild, log_embed(
            "Reactions Cleared",
            description=f"Every reaction was cleared from a message in <#{payload.channel_id}>.",
            fields=[field("Message", f"[Go to message]({link})")],
        ))

    # --- members ---

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        created = int(member.created_at.timestamp())
        self.member_log(member.guild, log_embed(
            "Member Joined",
            description=f"{describe(member)} joined the server.",
            fields=[
                field("Account Created", f"<t:{created}:F> (<t:{created}:R>)"),
                field("Member Count", f"`{member.guild.member_count}`"),
            ],
            author=member,
            thumbnail=member.display_avatar.url,
        ))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        held = [role for role in member.roles if not role.is_default()]
        joined = int(member.joined_at.timestamp()) if member.joined_at else None
        fields = [
            field("Roles Held", role_list(held)),
            field("Role Count", f"`{len(held)}`", True),
            field("Member Count", f"`{member.guild.member_count}`", True),
        ]
        if joined:
            fields.insert(0, field("Joined", f"<t:{joined}:F> (<t:{joined}:R>)"))

        removal = await self.audit_actor(member.guild, discord.AuditLogAction.kick, member.id)
        if removal is not None:
            fields.append(field("Kicked By", describe(removal)))

        self.member_log(member.guild, log_embed(
            "Member Left",
            description=f"{describe(member)} left the server.",
            fields=fields,
            author=member,
            thumbnail=member.display_avatar.url,
        ))
        await self.alert_internal_affairs(member, held)

    async def alert_internal_affairs(self, member: discord.Member, held: list[discord.Role]):
        """Ping Internal Affairs when somebody with a command role leaves."""
        watched = [
            role for role in held
            if role.name.strip().lower() in WATCHED_DEPARTURE_ROLE_NAMES
        ]
        if not watched:
            return

        channel = member.guild.get_channel(DEPARTURE_ALERT_CHANNEL_ID)
        if channel is None:
            logging.warning("Departure alert channel %s is missing", DEPARTURE_ALERT_CHANNEL_ID)
            return

        by_name = {role.name.strip().lower(): role for role in member.guild.roles}
        ia_role = next((by_name[name] for name in DEPARTURE_ALERT_ROLE_NAMES if name in by_name), None)

        joined = int(member.joined_at.timestamp()) if member.joined_at else None
        embed = log_embed(
            "Member Left The Server",
            description=(
                f"{member.mention} (`{member}` · `{member.id}`) has left the server while holding "
                f"{', '.join(role.mention for role in watched)}."
            ),
            fields=[
                field("All Roles Before Leaving", role_list(held)),
                field("Role Count", f"`{len(held)}`", True),
                field("Joined", f"<t:{joined}:R>" if joined else "`unknown`", True),
            ],
            author=member,
            thumbnail=member.display_avatar.url,
        )

        content = f"{ia_role.mention} — " if ia_role else ""
        content += f"{member.mention} (`{member.id}`) has left the server."
        try:
            await channel.send(content=content, embed=embed, allowed_mentions=PING_MENTIONS)
        except discord.HTTPException as error:
            logging.warning("Could not send the departure alert: %s", error)

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if before.nick != after.nick:
            self.member_log(after.guild, log_embed(
                "Nickname Changed",
                description=f"{describe(after)} changed nickname.",
                fields=[
                    field("Before", f"`{before.nick or before.name}`", True),
                    field("After", f"`{after.nick or after.name}`", True),
                ],
                author=after,
            ))

        gained = [role for role in after.roles if role not in before.roles]
        lost = [role for role in before.roles if role not in after.roles]
        if gained or lost:
            actor = await self.audit_actor(after.guild, discord.AuditLogAction.member_role_update, after.id)
            fields = []
            if gained:
                fields.append(field("Added", role_list(gained)))
            if lost:
                fields.append(field("Removed", role_list(lost)))
            fields.append(field("Changed By", describe(actor) if actor else "`not recorded`"))
            self.member_log(after.guild, log_embed(
                "Roles Updated",
                description=f"{describe(after)} had their roles changed.",
                fields=fields,
                author=after,
            ))

        if before.timed_out_until != after.timed_out_until:
            until = after.timed_out_until
            self.member_log(after.guild, log_embed(
                "Timeout Applied" if until else "Timeout Removed",
                description=f"{describe(after)} was {'timed out' if until else 'released from timeout'}.",
                fields=[field("Until", f"<t:{int(until.timestamp())}:F>" if until else "`n/a`")],
                author=after,
            ))

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        changes = []
        if before.name != after.name:
            changes.append(field("Username", f"`{before.name}` → `{after.name}`"))
        if before.global_name != after.global_name:
            changes.append(field("Display Name", f"`{before.global_name}` → `{after.global_name}`"))
        if before.display_avatar.url != after.display_avatar.url:
            changes.append(field("Avatar", f"[New avatar]({after.display_avatar.url})"))
        if not changes:
            return
        for guild in self.bot.guilds:
            if guild.get_member(after.id) is not None:
                self.member_log(guild, log_embed(
                    "Profile Updated",
                    description=f"{describe(after)} updated their profile.",
                    fields=changes,
                    author=after,
                    thumbnail=after.display_avatar.url,
                ))

    @commands.Cog.listener()
    async def on_member_ban(self, guild: discord.Guild, user: discord.abc.User):
        actor = await self.audit_actor(guild, discord.AuditLogAction.ban, user.id)
        self.member_log(guild, log_embed(
            "Member Banned",
            description=f"{describe(user)} was banned.",
            fields=[field("Banned By", describe(actor) if actor else "`not recorded`")],
            author=user,
        ))

    @commands.Cog.listener()
    async def on_member_unban(self, guild: discord.Guild, user: discord.abc.User):
        actor = await self.audit_actor(guild, discord.AuditLogAction.unban, user.id)
        self.member_log(guild, log_embed(
            "Member Unbanned",
            description=f"{describe(user)} was unbanned.",
            fields=[field("Unbanned By", describe(actor) if actor else "`not recorded`")],
            author=user,
        ))

    # --- voice ---

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if before.channel != after.channel:
            if before.channel is None:
                title, description = "Voice Joined", f"{describe(member)} joined {channel_of(after.channel)}."
            elif after.channel is None:
                title, description = "Voice Left", f"{describe(member)} left {channel_of(before.channel)}."
            else:
                title = "Voice Moved"
                description = f"{describe(member)} moved from {channel_of(before.channel)} to {channel_of(after.channel)}."
            self.submit(member.guild, log_embed(title, description=description, author=member))
            return

        flags = [
            ("was server muted", "was server unmuted", before.mute, after.mute),
            ("was server deafened", "was server undeafened", before.deaf, after.deaf),
            ("muted themselves", "unmuted themselves", before.self_mute, after.self_mute),
            ("deafened themselves", "undeafened themselves", before.self_deaf, after.self_deaf),
            ("started streaming", "stopped streaming", before.self_stream, after.self_stream),
            ("turned their camera on", "turned their camera off", before.self_video, after.self_video),
        ]
        changed = [on if now else off for on, off, was, now in flags if was != now]
        if changed:
            self.submit(member.guild, log_embed(
                "Voice State Changed",
                description=f"{describe(member)} {', '.join(changed)} in {channel_of(after.channel)}.",
                author=member,
            ))

    # --- channels, roles and the guild itself ---

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel: discord.abc.GuildChannel):
        actor = await self.audit_actor(channel.guild, discord.AuditLogAction.channel_create, channel.id)
        self.submit(channel.guild, log_embed(
            "Channel Created",
            description=f"{channel_of(channel)} was created.",
            fields=[
                field("Type", f"`{channel.type}`", True),
                field("Category", f"`{channel.category}`" if channel.category else "`none`", True),
                field("Created By", describe(actor) if actor else "`not recorded`"),
            ],
        ))

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        actor = await self.audit_actor(channel.guild, discord.AuditLogAction.channel_delete, channel.id)
        self.submit(channel.guild, log_embed(
            "Channel Deleted",
            description=f"`#{channel}` (`{channel.id}`) was deleted.",
            fields=[
                field("Type", f"`{channel.type}`", True),
                field("Category", f"`{channel.category}`" if channel.category else "`none`", True),
                field("Deleted By", describe(actor) if actor else "`not recorded`"),
            ],
        ))

    @commands.Cog.listener()
    async def on_guild_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel):
        changes = []
        if before.name != after.name:
            changes.append(field("Name", f"`{before.name}` → `{after.name}`"))
        if getattr(before, "topic", None) != getattr(after, "topic", None):
            changes.append(field("Topic", f"```{truncate(getattr(after, 'topic', None) or '(none)', 900)}```"))
        if getattr(before, "nsfw", None) != getattr(after, "nsfw", None):
            changes.append(field("Age Restricted", f"`{getattr(after, 'nsfw', False)}`", True))
        if getattr(before, "slowmode_delay", None) != getattr(after, "slowmode_delay", None):
            changes.append(field("Slowmode", f"`{getattr(after, 'slowmode_delay', 0)}s`", True))
        if before.category != after.category:
            changes.append(field("Category", f"`{before.category}` → `{after.category}`"))
        if before.overwrites != after.overwrites:
            changes.append(field("Permissions", "The channel's permission overwrites were changed."))
        if not changes:
            return

        actor = await self.audit_actor(after.guild, discord.AuditLogAction.channel_update, after.id)
        changes.append(field("Changed By", describe(actor) if actor else "`not recorded`"))
        self.submit(after.guild, log_embed(
            "Channel Updated",
            description=f"{channel_of(after)} was updated.",
            fields=changes,
        ))

    @commands.Cog.listener()
    async def on_guild_channel_pins_update(self, channel, last_pin: Optional[datetime]):
        guild = getattr(channel, "guild", None)
        if self.ignored(guild, channel):
            return
        self.submit(guild, log_embed(
            "Pins Updated",
            description=f"The pinned messages in {channel_of(channel)} changed.",
        ))

    @commands.Cog.listener()
    async def on_guild_role_create(self, role: discord.Role):
        actor = await self.audit_actor(role.guild, discord.AuditLogAction.role_create, role.id)
        self.submit(role.guild, log_embed(
            "Role Created",
            description=f"{role.mention} (`{role.name}` · `{role.id}`) was created.",
            fields=[field("Created By", describe(actor) if actor else "`not recorded`")],
        ))

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role):
        actor = await self.audit_actor(role.guild, discord.AuditLogAction.role_delete, role.id)
        self.submit(role.guild, log_embed(
            "Role Deleted",
            description=f"`{role.name}` (`{role.id}`) was deleted.",
            fields=[
                field("Members Holding It", f"`{len(role.members)}`", True),
                field("Deleted By", describe(actor) if actor else "`not recorded`"),
            ],
        ))

    @commands.Cog.listener()
    async def on_guild_role_update(self, before: discord.Role, after: discord.Role):
        changes = []
        if before.name != after.name:
            changes.append(field("Name", f"`{before.name}` → `{after.name}`"))
        if before.colour != after.colour:
            changes.append(field("Colour", f"`{before.colour}` → `{after.colour}`", True))
        if before.hoist != after.hoist:
            changes.append(field("Displayed Separately", f"`{after.hoist}`", True))
        if before.mentionable != after.mentionable:
            changes.append(field("Mentionable", f"`{after.mentionable}`", True))
        if before.permissions != after.permissions:
            gained = [name for name, value in after.permissions if value and not getattr(before.permissions, name)]
            lost = [name for name, value in before.permissions if value and not getattr(after.permissions, name)]
            if gained:
                changes.append(field("Permissions Added", ", ".join(f"`{name}`" for name in gained)))
            if lost:
                changes.append(field("Permissions Removed", ", ".join(f"`{name}`" for name in lost)))
        if not changes:
            return

        actor = await self.audit_actor(after.guild, discord.AuditLogAction.role_update, after.id)
        changes.append(field("Changed By", describe(actor) if actor else "`not recorded`"))
        self.submit(after.guild, log_embed(
            "Role Updated",
            description=f"{after.mention} (`{after.id}`) was updated.",
            fields=changes,
        ))

    @commands.Cog.listener()
    async def on_guild_update(self, before: discord.Guild, after: discord.Guild):
        changes = []
        if before.name != after.name:
            changes.append(field("Name", f"`{before.name}` → `{after.name}`"))
        if before.icon != after.icon:
            changes.append(field("Icon", f"[New icon]({after.icon.url})" if after.icon else "`removed`"))
        if before.owner_id != after.owner_id:
            changes.append(field("Owner", f"<@{before.owner_id}> → <@{after.owner_id}>"))
        if before.verification_level != after.verification_level:
            changes.append(field("Verification Level", f"`{before.verification_level}` → `{after.verification_level}`"))
        if not changes:
            return
        self.submit(after, log_embed("Server Updated", description="The server settings changed.", fields=changes))

    @commands.Cog.listener()
    async def on_guild_emojis_update(self, guild: discord.Guild, before, after):
        await self._log_collection_change(guild, "Emojis", before, after)

    @commands.Cog.listener()
    async def on_guild_stickers_update(self, guild: discord.Guild, before, after):
        await self._log_collection_change(guild, "Stickers", before, after)

    async def _log_collection_change(self, guild: discord.Guild, label: str, before, after):
        added = [item for item in after if item not in before]
        removed = [item for item in before if item not in after]
        renamed = [
            f"`{old.name}` → `{new.name}`"
            for old in before for new in after
            if old.id == new.id and old.name != new.name
        ]
        if not (added or removed or renamed):
            return
        fields = []
        if added:
            fields.append(field("Added", ", ".join(f"`{item.name}`" for item in added)))
        if removed:
            fields.append(field("Removed", ", ".join(f"`{item.name}`" for item in removed)))
        if renamed:
            fields.append(field("Renamed", ", ".join(renamed)))
        self.submit(guild, log_embed(f"{label} Updated", description=f"The server's {label.lower()} changed.", fields=fields))

    # --- threads, invites and webhooks ---

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread):
        self.submit(thread.guild, log_embed(
            "Thread Created",
            description=f"{channel_of(thread)} was created in {channel_of(thread.parent)}.",
            fields=[field("Created By", f"<@{thread.owner_id}>" if thread.owner_id else "`unknown`")],
        ))

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread):
        self.submit(thread.guild, log_embed(
            "Thread Deleted",
            description=f"`{thread.name}` (`{thread.id}`) was deleted from {channel_of(thread.parent)}.",
        ))

    @commands.Cog.listener()
    async def on_thread_update(self, before: discord.Thread, after: discord.Thread):
        changes = []
        if before.name != after.name:
            changes.append(field("Name", f"`{before.name}` → `{after.name}`"))
        if before.archived != after.archived:
            changes.append(field("Archived", f"`{after.archived}`", True))
        if before.locked != after.locked:
            changes.append(field("Locked", f"`{after.locked}`", True))
        if not changes:
            return
        self.submit(after.guild, log_embed("Thread Updated", description=f"{channel_of(after)} was updated.", fields=changes))

    @commands.Cog.listener()
    async def on_invite_create(self, invite: discord.Invite):
        expires = invite.expires_at
        self.submit(invite.guild, log_embed(
            "Invite Created",
            description=f"`{invite.code}` was created for {channel_of(invite.channel)}.",
            fields=[
                field("Created By", describe(invite.inviter)),
                field("Max Uses", f"`{invite.max_uses or 'unlimited'}`", True),
                field("Expires", f"<t:{int(expires.timestamp())}:R>" if expires else "`never`", True),
            ],
        ))

    @commands.Cog.listener()
    async def on_invite_delete(self, invite: discord.Invite):
        self.submit(invite.guild, log_embed(
            "Invite Deleted",
            description=f"`{invite.code}` for {channel_of(invite.channel)} was deleted.",
        ))

    @commands.Cog.listener()
    async def on_webhooks_update(self, channel):
        self.submit(getattr(channel, "guild", None), log_embed(
            "Webhooks Updated",
            description=f"The webhooks in {channel_of(channel)} were changed.",
        ))

    # --- scheduled events ---

    @commands.Cog.listener()
    async def on_scheduled_event_create(self, event: discord.ScheduledEvent):
        self.submit(event.guild, log_embed(
            "Event Scheduled",
            description=f"**{event.name}** was scheduled by {describe(event.creator)}.",
            fields=[field("Starts", f"<t:{int(event.start_time.timestamp())}:F>")],
        ))

    @commands.Cog.listener()
    async def on_scheduled_event_delete(self, event: discord.ScheduledEvent):
        self.submit(event.guild, log_embed("Event Cancelled", description=f"**{event.name}** was cancelled."))

    @commands.Cog.listener()
    async def on_scheduled_event_update(self, before: discord.ScheduledEvent, after: discord.ScheduledEvent):
        changes = []
        if before.name != after.name:
            changes.append(field("Name", f"`{before.name}` → `{after.name}`"))
        if before.start_time != after.start_time:
            changes.append(field("Starts", f"<t:{int(after.start_time.timestamp())}:F>"))
        if before.status != after.status:
            changes.append(field("Status", f"`{before.status}` → `{after.status}`", True))
        if not changes:
            return
        self.submit(after.guild, log_embed("Event Updated", description=f"**{after.name}** was updated.", fields=changes))


async def setup(bot):
    await bot.add_cog(ServerLogs(bot))
