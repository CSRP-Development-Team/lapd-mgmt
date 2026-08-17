"""Weekly quotas, and the panel that configures them.

A quota is what a rank has to do inside one quota week: claim a number of tickets, issue
a number of training or certification results, or both. Weeks run Friday 23:59 GMT to
Friday 23:59 GMT; nothing is zeroed on a timer, the counts are simply read back from the
timestamps claims and issued scores are already stored with, so a restart or an outage
over the boundary cannot lose or double a week.

Quotas are named sets: each one owns its roles and their requirements, its enforcement
channel, the wording of its notice and the commands it answers to, so a new division can
be added from Discord without touching this file.

* ``-quota`` — every quota on the server.
* ``-quota <name>`` — this week's standings for one quota.
* ``-quota manage`` — the panel: create, edit and delete quotas, roles, notices and
  commands.
* ``-quota enforce <name>`` — post that quota's enforcement notice.
* ``-IA quota`` / ``-IA quota enforcement`` — the Internal Affairs shorthand, which is
  itself only a custom command on the IA quota and can be renamed from the panel.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON,
    brand_footer, embed_description, error_embed, generalised_interaction_check_failure,
    info_embed, success_embed, warning_embed,
)
from cogs.settings import get_permission_role_ids, get_permission_user_ids
from cogs.tickets import (
    get_ticket_by_channel, set_quota_exclusion, week_claim_counts, week_period_start,
)
from cogs.training import week_score_counts
from config import is_bot_admin

QUOTA_FILE = Path(__file__).resolve().parent.parent / "quota.json"

# Where a quota posts its enforcement notice until it is pointed somewhere else.
DEFAULT_ENFORCEMENT_CHANNEL_ID = 1208526355613093980

# Internal Affairs ranks, highest first, with the tickets each must claim per week.
DEFAULT_IA_ROLES = {
    "1467390460275458185": 3,
    "1467390458669039858": 2,
    "1467390455472848977": 1,
    "1467390452247560361": 1,
    "1467390447516385362": 0,
}

DIVIDER = "<:DBL4:1532511128746463332>" * 15

IA_HEADER = "# <:iab:1508944838781829281> | IAD Quota Enforcement "
IA_NOTICE = (
    "*Those that have been demoted will be back at Trial Internal Affairs, failure to show "
    "activity will result in termination, if you think that this is a mistake kindly open a "
    "ticket in <#1140915873289355290> and request me.*"
)
IA_SIGNATURE = "*Signed,*\n*Internal Affairs Commander*"

DEFAULT_NOTICE = (
    "*Failure to meet quota again may result in a demotion. If you believe this is a "
    "mistake, open a ticket and quote this notice.*"
)
DEFAULT_SIGNATURE = "*Signed,*\n*LAPD Command*"

MESSAGE_LIMIT = 2000
MAX_CHOICES = 25

# What a quota can hold somebody to in a week. Ticket claims come from the ticket system;
# training results are the score sheets an officer has issued with `-training results`
# and `-certification result`.
METRICS = ("tickets", "trainings")
METRIC_LABELS = {"tickets": "Tickets", "trainings": "Training Results"}
METRIC_UNITS = {"tickets": "ticket(s) claimed", "trainings": "result(s) issued"}
EMPTY_REQUIREMENT = {metric: 0 for metric in METRICS}

# The subcommand a quota's custom command answers to, unless it is renamed.
DEFAULT_ENFORCE_COMMAND = "enforcement"

# The commands the seeded Internal Affairs quota starts with; `-IA quota` and, under it,
# `-IA quota enforcement`. Everything here is editable from `-quota manage` → Commands.
DEFAULT_IA_COMMANDS = ["IA quota"]

NO_MENTIONS = discord.AllowedMentions.none()
# The enforcement notice names people; it is not allowed to ping roles or everyone.
NAME_MENTIONS = discord.AllowedMentions(users=True, roles=False, everyone=False)


# --- Storage ---------------------------------------------------------------

def _read() -> dict:
    try:
        with open(QUOTA_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write(data: dict) -> None:
    tmp = QUOTA_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(QUOTA_FILE)


def requirement(value) -> dict[str, int]:
    """Normalise one role's requirement.

    The first version stored a bare number of tickets, so a plain integer is read as a
    ticket requirement with no training requirement.
    """
    if isinstance(value, dict):
        return {metric: max(0, int(value.get(metric) or 0)) for metric in METRICS}
    try:
        return {"tickets": max(0, int(value)), "trainings": 0}
    except (TypeError, ValueError):
        return dict(EMPTY_REQUIREMENT)


def requirement_total(required: dict[str, int]) -> int:
    return sum(int(required.get(metric) or 0) for metric in METRICS)


def active_metrics(required: dict[str, int]) -> tuple[str, ...]:
    """The metrics a requirement actually asks for; tickets when it asks for nothing."""
    wanted = tuple(metric for metric in METRICS if int(required.get(metric) or 0) > 0)
    return wanted or ("tickets",)


def new_quota(key: str, name: str, **overrides) -> dict:
    quota = {
        "key": key,
        "name": name,
        "description": "",
        "roles": {},
        "enforcement_channel": DEFAULT_ENFORCEMENT_CHANNEL_ID,
        "header": f"# {name} Quota Enforcement",
        "notice": DEFAULT_NOTICE,
        "signature": DEFAULT_SIGNATURE,
        "manager_roles": [],
        "commands": [],
        "enforce_command": DEFAULT_ENFORCE_COMMAND,
        "created_at": int(time.time()),
    }
    quota.update(overrides)
    return quota


def normalise_quota(quota: dict) -> dict:
    """Fill in whatever a stored quota predates, in place."""
    quota.setdefault("commands", DEFAULT_IA_COMMANDS[:] if quota.get("key") == "ia" else [])
    quota.setdefault("enforce_command", DEFAULT_ENFORCE_COMMAND)
    quota["roles"] = {
        str(role_id): requirement(value) for role_id, value in (quota.get("roles") or {}).items()
    }
    return quota


def _seed() -> dict:
    """The two quotas a fresh server starts with."""
    return {
        "ia": new_quota(
            "ia",
            "Internal Affairs",
            description="Tickets each Internal Affairs rank must claim per week.",
            roles={role_id: requirement(amount) for role_id, amount in DEFAULT_IA_ROLES.items()},
            header=IA_HEADER,
            notice=IA_NOTICE,
            signature=IA_SIGNATURE,
            commands=DEFAULT_IA_COMMANDS[:],
        ),
        "lapd": new_quota(
            "lapd",
            "LAPD",
            description="Tickets each LAPD rank must claim per week.",
        ),
    }


def _migrate(guild: dict) -> dict:
    """Bring a guild's stored quotas up to the named-set shape.

    The first version stored ``{division: {role_id: amount}}`` straight on the guild,
    with no name, channel or wording of its own.
    """
    quotas = _seed()
    for key, legacy in list(guild.items()):
        if key == "quotas" or not isinstance(legacy, dict):
            continue
        roles = {str(rid): requirement(amount) for rid, amount in legacy.items() if str(rid).isdigit()}
        if key in quotas:
            quotas[key]["roles"] = roles
        else:
            quotas[key] = new_quota(key, key.upper(), roles=roles)
    return {"quotas": quotas}


def _ensure(data: dict, guild_id: int) -> dict:
    guild = data.get(str(guild_id))
    if guild is None or not isinstance(guild.get("quotas"), dict):
        guild = _migrate(guild or {})
        data[str(guild_id)] = guild
    return guild


def _bucket(guild_id: int) -> dict:
    """Read access, persisting the seed or migration the first time it happens."""
    data = _read()
    stale = not isinstance((data.get(str(guild_id)) or {}).get("quotas"), dict)
    guild = _ensure(data, guild_id)
    if stale:
        _write(data)
    return guild


def list_quotas(guild_id: int) -> list[dict]:
    quotas = [normalise_quota(quota) for quota in _bucket(guild_id)["quotas"].values()]
    return sorted(quotas, key=lambda quota: quota.get("created_at") or 0)


def get_quota(guild_id: int, key: str) -> Optional[dict]:
    quota = _bucket(guild_id)["quotas"].get(key)
    return normalise_quota(quota) if quota is not None else None


def all_quotas() -> list[tuple[int, dict]]:
    """``(guild_id, quota)`` for every quota on file, for command registration."""
    rows = []
    for guild_id, guild in _read().items():
        if not str(guild_id).isdigit() or not isinstance(guild, dict):
            continue
        for quota in (guild.get("quotas") or {}).values():
            if isinstance(quota, dict):
                rows.append((int(guild_id), normalise_quota(quota)))
    return rows


def find_quota(guild_id: int, name: str) -> Optional[dict]:
    """Look a quota up the way somebody would type it: by key or by name."""
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    quotas = list_quotas(guild_id)
    for quota in quotas:
        if quota["key"] == wanted:
            return quota
    for quota in quotas:
        if quota["name"].strip().lower() == wanted:
            return quota
    return None


def save_quota(guild_id: int, quota: dict) -> dict:
    data = _read()
    guild = _ensure(data, guild_id)
    guild["quotas"][quota["key"]] = quota
    _write(data)
    return quota


def delete_quota(guild_id: int, key: str) -> bool:
    data = _read()
    guild = _ensure(data, guild_id)
    removed = guild["quotas"].pop(key, None) is not None
    _write(data)
    return removed


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug[:32] or "quota"


def create_quota(guild_id: int, name: str, description: str = "") -> dict:
    """A new quota, keyed on a slug of its name so ``-quota <key>`` reads well."""
    taken = {quota["key"] for quota in list_quotas(guild_id)}
    base = slugify(name)
    key, suffix = base, 2
    while key in taken:
        key = f"{base}-{suffix}"
        suffix += 1
    return save_quota(guild_id, new_quota(key, name.strip(), description=description.strip()))


def role_quotas(quota: dict) -> dict[int, dict[str, int]]:
    """Role ID -> what it must do per week, heaviest requirement first."""
    roles = {int(rid): requirement(value) for rid, value in (quota.get("roles") or {}).items()}
    return dict(sorted(roles.items(), key=lambda item: requirement_total(item[1]), reverse=True))


def set_role_quota(guild_id: int, key: str, role_id: int, amounts: dict[str, int]) -> Optional[dict]:
    quota = get_quota(guild_id, key)
    if quota is None:
        return None
    quota.setdefault("roles", {})[str(role_id)] = requirement(amounts)
    return save_quota(guild_id, quota)


def remove_role_quota(guild_id: int, key: str, role_id: int) -> Optional[dict]:
    quota = get_quota(guild_id, key)
    if quota is None:
        return None
    quota.setdefault("roles", {}).pop(str(role_id), None)
    return save_quota(guild_id, quota)


def update_quota(guild_id: int, key: str, **changes) -> Optional[dict]:
    quota = get_quota(guild_id, key)
    if quota is None:
        return None
    quota.update(changes)
    return save_quota(guild_id, quota)


def truncate(value: str, limit: int = 100) -> str:
    value = value or ""
    return value if len(value) <= limit else value[: limit - 1] + "…"


# --- Permissions -----------------------------------------------------------

def can_manage_quota(member: discord.Member, quota: Optional[dict] = None) -> bool:
    """Quota managers, plus whoever is already trusted to infract Internal Affairs.

    Grant it to anybody else through `-settings` → Permissions → Quotas, or per quota
    from the panel's Access page.
    """
    if not isinstance(member, discord.Member):
        return False
    if is_bot_admin(member) or member.guild_permissions.manage_guild:
        return True

    role_ids = {role.id for role in member.roles}
    if quota and role_ids & {int(rid) for rid in quota.get("manager_roles") or []}:
        return True

    for key in ("quota", "infract2_authorized"):
        if member.id in set(get_permission_user_ids(member.guild.id, key)):
            return True
        if role_ids & set(get_permission_role_ids(member.guild.id, key)):
            return True
    return False


def can_view_quota(member: discord.Member, quota: dict) -> bool:
    """Anybody the quota applies to can read the standings."""
    if can_manage_quota(member, quota):
        return True
    return bool({role.id for role in member.roles} & set(role_quotas(quota)))


# --- Standings -------------------------------------------------------------

def required_for(member: discord.Member, roles: dict[int, dict[str, int]]) -> Optional[dict[str, int]]:
    """The quota a member is held to: the highest requirement their roles carry, per metric."""
    held = [roles[role.id] for role in member.roles if role.id in roles]
    if not held:
        return None
    return {metric: max(int(req.get(metric) or 0) for req in held) for metric in METRICS}


def week_counts(guild: discord.Guild) -> dict[str, dict[int, int]]:
    """Everybody's totals for this quota week, one read per metric."""
    return {
        "tickets": week_claim_counts(guild.id),
        "trainings": week_score_counts(guild.id),
    }


def met_quota(done: dict[str, int], required: dict[str, int]) -> bool:
    return all(int(done.get(metric) or 0) >= int(required.get(metric) or 0) for metric in METRICS)


def shortfall(done: dict[str, int], required: dict[str, int]) -> int:
    """How far short a member is across every metric, as a number ≤ 0."""
    return sum(
        min(0, int(done.get(metric) or 0) - int(required.get(metric) or 0)) for metric in METRICS
    )


def standings(
    guild: discord.Guild, quota: dict
) -> list[tuple[discord.Member, dict[str, int], dict[str, int]]]:
    """``(member, done, required)`` for everyone this quota covers."""
    roles = role_quotas(quota)
    if not roles:
        return []

    counts = week_counts(guild)
    rows = []
    for role_id in roles:
        role = guild.get_role(role_id)
        if role is None:
            continue
        for member in role.members:
            if member.bot:
                continue
            required = required_for(member, roles)
            if required is None:
                continue
            done = {metric: counts[metric].get(member.id, 0) for metric in METRICS}
            rows.append((member, done, required))

    # A member holding two quota roles is listed once; `required_for` already picked
    # the higher of the two requirements for them.
    unique = {row[0].id: row for row in rows}
    return sorted(unique.values(), key=lambda row: (shortfall(row[1], row[2]), sum(row[1].values())))


def failed(rows: list[tuple[discord.Member, dict[str, int], dict[str, int]]]) -> list:
    return [row for row in rows if not met_quota(row[1], row[2])]


def progress_text(done: dict[str, int], required: dict[str, int], *, units: bool = False) -> str:
    """`2/3` tickets • `0/1` results — only the metrics this quota actually asks for."""
    parts = []
    for metric in active_metrics(required):
        label = METRIC_UNITS[metric] if units else METRIC_LABELS[metric].lower()
        parts.append(f"`{int(done.get(metric) or 0)}/{int(required.get(metric) or 0)}` {label}")
    return " • ".join(parts)


def requirement_text(required: dict[str, int]) -> str:
    return " • ".join(
        f"`{int(required.get(metric) or 0)}` {METRIC_UNITS[metric]}"
        for metric in active_metrics(required)
    )


def _period_text() -> str:
    start = week_period_start(datetime.now(timezone.utc))
    end = start.timestamp() + 7 * 24 * 60 * 60
    return f"> **Week Started:** <t:{int(start.timestamp())}:f>\n> **Resets:** <t:{int(end)}:R>"


def quota_table(guild: discord.Guild, quota: dict) -> str:
    lines = []
    for role_id, required in role_quotas(quota).items():
        role = guild.get_role(role_id)
        name = role.mention if role else f"`Deleted role ({role_id})`"
        lines.append(f"> {name} — {requirement_text(required)}")
    return "\n".join(lines) or "> `No roles have a quota yet`"


def command_table(quota: dict) -> str:
    """The custom commands a quota answers to, and their enforcement subcommand."""
    aliases = quota.get("commands") or []
    if not aliases:
        return "> `No custom commands`"
    enforce = quota.get("enforce_command") or DEFAULT_ENFORCE_COMMAND
    return "\n".join(f"> `-{alias}` • `-{alias} {enforce}`" for alias in aliases)


def display_channel(guild: discord.Guild, channel_id) -> str:
    channel = guild.get_channel(int(channel_id)) if channel_id else None
    return channel.mention if channel else "`Not set`"


def standings_embed(guild: discord.Guild, quota: dict) -> discord.Embed:
    roles = role_quotas(quota)
    if not roles:
        return info_embed(
            f"{quota['name']} Quota",
            embed_description(
                f"No roles have been given a **{quota['name']}** quota yet.",
                f"> Add them with `-quota manage {quota['key']}`.",
            ),
        )

    rows = standings(guild, quota)
    if not rows:
        return info_embed(
            f"{quota['name']} Quota",
            embed_description(
                "Nobody currently holds a role with a quota.",
                quota_table(guild, quota),
            ),
        )

    short = failed(rows)
    met_lines, failed_lines = [], []
    for member, done, required in rows:
        line = f"> {member.mention} — {progress_text(done, required)}"
        (failed_lines if not met_quota(done, required) else met_lines).append(line)

    sections = [
        embed_description(
            f"> **Members:** `{len(rows)}`\n"
            f"> **Met Quota:** `{len(rows) - len(short)}`\n"
            f"> **Failed Quota:** `{len(short)}`",
            _period_text(),
        )
    ]
    if failed_lines:
        sections.append("**Failed Quota**\n" + "\n".join(failed_lines[:30]))
    if met_lines:
        sections.append("**Met Quota**\n" + "\n".join(met_lines[:30]))

    embed = discord.Embed(
        title=f"{quota['name']} Weekly Quota",
        description=embed_description(*sections),
        color=BLANK_COLOR,
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    return brand_footer(embed)


# --- Enforcement notice ----------------------------------------------------

def enforcement_messages(quota: dict, rows: list) -> list[str]:
    """The notice, split into as few messages as Discord's 2000 character limit allows."""
    if rows:
        lines = [
            f"{member.mention} - {progress_text(done, required, units=True)}"
            for member, done, required in rows
        ]
    else:
        lines = ["*Everybody met quota this week.*"]

    header = f"{quota.get('header') or ''}\n\n{DIVIDER}\n\n".lstrip("\n")
    footer_parts = [DIVIDER]
    if quota.get("notice"):
        footer_parts += [quota["notice"], DIVIDER]
    if quota.get("signature"):
        footer_parts.append(quota["signature"])
    footer = "\n\n" + "\n\n".join(footer_parts)

    messages: list[str] = []
    current: list[str] = []
    length = len(header)
    for line in lines:
        addition = len(line) + (1 if current else 0)
        if current and length + addition > MESSAGE_LIMIT:
            messages.append(("" if messages else header) + "\n".join(current))
            current, length = [line], len(line)
        else:
            current.append(line)
            length += addition

    messages.append(("" if messages else header) + "\n".join(current))
    if len(messages[-1]) + len(footer) <= MESSAGE_LIMIT:
        messages[-1] += footer
    else:
        messages.append(footer.lstrip("\n"))
    return messages


async def post_enforcement(
    guild: discord.Guild, quota: dict
) -> tuple[Optional[discord.abc.GuildChannel], list, Optional[str]]:
    """Post the notice. Returns the channel, who was short, and an error if it failed."""
    channel = guild.get_channel(int(quota.get("enforcement_channel") or 0))
    if channel is None:
        return None, [], (
            f"The enforcement channel for **{quota['name']}** is not set or could not be found. "
            f"Set it with `-quota manage {quota['key']}` → Enforcement."
        )

    short = failed(standings(guild, quota))
    try:
        for content in enforcement_messages(quota, short):
            await channel.send(content, allowed_mentions=NAME_MENTIONS)
    except discord.HTTPException:
        logging.exception("Could not post the %s quota enforcement notice", quota["key"])
        return channel, short, "Discord rejected the enforcement notice."
    return channel, short, None


# --- Custom commands -------------------------------------------------------
#
# `-IA quota` is not written into this file. It is a custom command on the Internal
# Affairs quota, built at load time and rebuilt whenever the panel changes one, so any
# quota can answer to whatever a division actually calls it. A quota with the custom
# command `IA quota` answers `-IA quota` with its standings and `-IA quota enforcement`
# with its notice — and the `enforcement` half is renameable too.

GENERATED_FLAG = "__quota_generated__"

# Command names Discord users can actually type: words of letters, digits, - and _.
ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][\w-]*(?: [A-Za-z0-9][\w-]*)*$")

MAX_ALIAS_WORDS = 3


def clean_alias(raw: str) -> Optional[str]:
    """Tidy a typed command into `IA quota`, or ``None`` if it cannot be one."""
    # People type the prefix in as often as not, so a leading `-` is dropped.
    alias = " ".join((raw or "").split()).lstrip("-").strip()
    if not alias or len(alias) > 60 or len(alias.split()) > MAX_ALIAS_WORDS:
        return None
    return alias if ALIAS_PATTERN.match(alias) else None


def _mark(command: commands.Command) -> commands.Command:
    setattr(command, GENERATED_FLAG, True)
    return command


def _is_generated(command: commands.Command) -> bool:
    return bool(getattr(command, GENERATED_FLAG, False))


def remove_generated_commands(bot) -> None:
    for command in list(bot.commands):
        if _is_generated(command):
            bot.remove_command(command.name)


async def _generated_group_help(ctx: commands.Context):
    """What a generated parent group says when it is run on its own."""
    subcommands = sorted(command.name for command in ctx.command.commands)
    lines = [f"> `-{ctx.command.qualified_name} {name}`" for name in subcommands]
    await ctx.send(
        embed=info_embed(
            ctx.command.qualified_name,
            embed_description(*(lines or ["> Nothing is configured under this command yet."])),
        )
    )


def _build_quota_command(cog, quota: dict, alias: str, leaf: str) -> commands.Group:
    """The command a quota answers to: standings, with enforcement underneath it."""
    key = quota["key"]
    enforce_name = (quota.get("enforce_command") or DEFAULT_ENFORCE_COMMAND).split()[0]

    async def standings_callback(ctx: commands.Context):
        await cog.show_standings(ctx, key, alias)

    async def enforce_callback(ctx: commands.Context):
        await cog.run_enforcement(ctx, key, alias)

    group = commands.Group(
        standings_callback,
        name=leaf,
        invoke_without_command=True,
        help=f"This week's {quota['name']} quota standings.",
        extras={"access": f"Anybody held to the {quota['name']} quota"},
    )
    group.add_command(
        _mark(
            commands.Command(
                enforce_callback,
                name=enforce_name,
                aliases=[name for name in ("enforce", "enforcement") if name != enforce_name],
                help=f"Post the {quota['name']} quota enforcement notice.",
                extras={"access": "Quota managers"},
            )
        )
    )
    return _mark(group)


def _register_alias(bot, cog, quota: dict, alias: str) -> bool:
    words = alias.split()
    container = bot
    for word in words[:-1]:
        existing = container.get_command(word)
        if existing is None:
            group = _mark(
                commands.Group(
                    _generated_group_help,
                    name=word,
                    invoke_without_command=True,
                    help="Custom quota commands.",
                )
            )
            container.add_command(group)
            container = group
        elif isinstance(existing, commands.Group) and _is_generated(existing):
            container = existing
        else:
            logging.warning("Quota command %r clashes with the existing -%s command", alias, word)
            return False

    leaf = words[-1]
    if container.get_command(leaf) is not None:
        logging.warning("Quota command %r is already taken", alias)
        return False
    container.add_command(_build_quota_command(cog, quota, alias, leaf))
    return True


def register_quota_commands(bot, cog=None) -> None:
    """Rebuild every quota's custom commands from storage.

    The cog is passed in from ``cog_load``, which runs before the bot can look it up
    by name.
    """
    remove_generated_commands(bot)
    cog = cog or bot.get_cog("Quota")
    if cog is None:
        return
    # Custom commands are per quota but prefix commands are global, so the first guild
    # to claim a name keeps it; a second guild using the same wording is skipped.
    for _guild_id, quota in all_quotas():
        for alias in quota.get("commands") or []:
            _register_alias(bot, cog, quota, alias)


def alias_conflict(bot, alias: str) -> Optional[str]:
    """The word that stops ``alias`` being registered, if there is one."""
    words = alias.split()
    container = bot
    for word in words[:-1]:
        existing = container.get_command(word)
        if existing is None:
            return None
        if not (isinstance(existing, commands.Group) and _is_generated(existing)):
            return word
        container = existing
    return words[-1] if container.get_command(words[-1]) is not None else None


# --- Management panel ------------------------------------------------------

class BaseQuotaView(discord.ui.View):
    def __init__(self, guild: discord.Guild, author: discord.Member, *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.guild = guild
        self.author = author

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id or not can_manage_quota(interaction.user):
            await generalised_interaction_check_failure(interaction)
            return False
        return True

    def get_embed(self) -> discord.Embed:
        raise NotImplementedError


class QuotaView(BaseQuotaView):
    """A page that belongs to one quota, re-read on every render so it stays current."""

    def __init__(self, guild, author, key: str, *, timeout: float = 300):
        super().__init__(guild, author, timeout=timeout)
        self.key = key

    @property
    def quota(self) -> Optional[dict]:
        return get_quota(self.guild.id, self.key)


async def _render(interaction: discord.Interaction, view: BaseQuotaView):
    await interaction.response.edit_message(embed=view.get_embed(), view=view)


async def _render_missing(interaction: discord.Interaction, guild, author):
    view = QuotaHomeView(guild, author)
    await interaction.response.edit_message(
        embed=error_embed("Unknown Quota", "That quota no longer exists."),
        view=view,
    )


class CreateQuotaModal(discord.ui.Modal, title="Create Quota"):
    name = discord.ui.TextInput(label="Quota name", max_length=80, placeholder="Dispatch")
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
        placeholder="What this quota covers.",
    )

    def __init__(self, guild, author):
        super().__init__()
        self.guild = guild
        self.author = author

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        if find_quota(self.guild.id, name):
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"A quota named **{name}** already exists."),
                ephemeral=True,
            )
            return
        quota = create_quota(self.guild.id, name, self.description.value)
        view = QuotaManageView(self.guild, self.author, quota["key"])
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EditQuotaModal(discord.ui.Modal, title="Edit Quota"):
    name = discord.ui.TextInput(label="Quota name", max_length=80)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
    )

    def __init__(self, guild, author, quota: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.key = quota["key"]
        self.name.default = quota["name"]
        self.description.default = quota.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        existing = find_quota(self.guild.id, name)
        if existing and existing["key"] != self.key:
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"A quota named **{name}** already exists."),
                ephemeral=True,
            )
            return
        # The key is what `-quota <name>` is typed against, so a rename leaves it alone.
        if update_quota(self.guild.id, self.key, name=name, description=self.description.value.strip()) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        view = QuotaGeneralView(self.guild, self.author, self.key)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class QuotaHomeView(BaseQuotaView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        quotas = list_quotas(guild.id)
        if quotas:
            select = discord.ui.Select(
                placeholder="Select a quota to manage...",
                options=[
                    discord.SelectOption(
                        label=truncate(quota["name"], 100),
                        value=quota["key"],
                        description=truncate(
                            f"-quota {quota['key']} • {len(quota.get('roles') or {})} role(s)", 100
                        ),
                    )
                    for quota in quotas[:MAX_CHOICES]
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                view = QuotaManageView(self.guild, self.author, select.values[0])
                if view.quota is None:
                    await _render_missing(interaction, self.guild, self.author)
                    return
                await _render(interaction, view)

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        quotas = list_quotas(self.guild.id)
        if quotas:
            lines = "\n".join(
                f"> **{quota['name']}** — `{len(quota.get('roles') or {})}` role(s) • "
                f"`-quota {quota['key']}`"
                for quota in quotas[:MAX_CHOICES]
            )
        else:
            lines = "> No quotas have been created yet."

        embed = discord.Embed(
            title="Quotas",
            description=embed_description(
                "Create quotas, set what each role has to claim per week, and choose where "
                "and how the enforcement notice is posted.",
                lines,
                _period_text(),
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        return brand_footer(embed)

    @discord.ui.button(label="Create Quota", style=discord.ButtonStyle.green, row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreateQuotaModal(self.guild, self.author))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaHomeView(self.guild, self.author))


class QuotaManageView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")

        rows = standings(self.guild, quota)
        short = failed(rows)
        managers = quota.get("manager_roles") or []
        embed = discord.Embed(
            title=f"Manage: {quota['name']}",
            description=embed_description(
                quota.get("description") or "*No description set.*",
                (
                    f"> **Command:** `-quota {quota['key']}`\n"
                    f"> **Custom Commands:** `{len(quota.get('commands') or [])}`\n"
                    f"> **Roles With A Quota:** `{len(quota.get('roles') or {})}`\n"
                    f"> **Members Covered:** `{len(rows)}`\n"
                    f"> **Failing This Week:** `{len(short)}`\n"
                    f"> **Enforcement Channel:** {display_channel(self.guild, quota.get('enforcement_channel'))}\n"
                    f"> **Extra Managers:** `{len(managers)}` role(s)"
                ),
                "Use the dropdown below to configure this quota.",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        return brand_footer(embed)

    @discord.ui.select(
        placeholder="Choose a category...",
        options=[
            discord.SelectOption(label="General", value="general", description="Name, description, delete"),
            discord.SelectOption(label="Roles", value="roles", description="Add, edit and remove role quotas"),
            discord.SelectOption(label="Commands", value="commands", description="Rename the commands this quota answers to"),
            discord.SelectOption(label="Enforcement", value="enforcement", description="Channel, notice wording, post it"),
            discord.SelectOption(label="Access", value="access", description="Roles allowed to manage this quota"),
            discord.SelectOption(label="Standings", value="standings", description="This week's claims against the quota"),
        ],
        row=0,
    )
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        if self.quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        mapping = {
            "general": QuotaGeneralView,
            "roles": QuotaRolesView,
            "commands": QuotaCommandsView,
            "enforcement": QuotaEnforcementView,
            "access": QuotaAccessView,
            "standings": QuotaStandingsView,
        }
        await _render(interaction, mapping[select.values[0]](self.guild, self.author, self.key))

    @discord.ui.button(label="Back to Quotas", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaHomeView(self.guild, self.author))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class QuotaGeneralView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        return brand_footer(discord.Embed(
            title="Configure: General",
            description=embed_description(
                (
                    f"> **Name:** {quota['name']}\n"
                    f"> **Description:** {quota.get('description') or '`Not set`'}\n"
                    f"> **Command:** `-quota {quota['key']}`\n"
                    f"> **Created:** <t:{int(quota.get('created_at') or 0)}:f>"
                ),
                "Anybody holding a role with a quota can read the standings with the "
                "command above; renaming the quota does not change it.",
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quota = self.quota
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(EditQuotaModal(self.guild, self.author, quota))

    @discord.ui.button(label="Delete Quota", style=discord.ButtonStyle.danger, row=0)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, ConfirmDeleteQuotaView(self.guild, self.author, self.key))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class ConfirmDeleteQuotaView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        name = quota["name"] if quota else "this quota"
        return warning_embed(
            "Confirm Deletion",
            f"Are you sure you want to permanently delete the **{name}** quota?\n"
            "Its roles, requirements and notice wording go with it. Ticket claims "
            "themselves are untouched.",
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        delete_quota(self.guild.id, self.key)
        await _render(interaction, QuotaHomeView(self.guild, self.author))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaGeneralView(self.guild, self.author, self.key))


class RoleAmountModal(discord.ui.Modal):
    tickets = discord.ui.TextInput(
        label="Tickets per week", max_length=4, placeholder="3", required=False, default="0"
    )
    trainings = discord.ui.TextInput(
        label="Training results per week",
        max_length=4,
        placeholder="0",
        required=False,
        default="0",
    )

    def __init__(self, guild, author, key: str, role_ids: list[int], current: Optional[dict] = None):
        super().__init__(title="Set Quota")
        self.guild = guild
        self.author = author
        self.key = key
        self.role_ids = role_ids
        if current is not None:
            self.tickets.default = str(int(current.get("tickets") or 0))
            self.trainings.default = str(int(current.get("trainings") or 0))

    async def on_submit(self, interaction: discord.Interaction):
        amounts = {}
        for metric, field in (("tickets", self.tickets), ("trainings", self.trainings)):
            raw = (field.value or "0").strip() or "0"
            if not raw.isdigit():
                await interaction.response.send_message(
                    embed=error_embed(
                        "Invalid Quota",
                        f"**{METRIC_LABELS[metric]}** must be a whole number, `0` or more.",
                    ),
                    ephemeral=True,
                )
                return
            amounts[metric] = int(raw)

        for role_id in self.role_ids:
            if set_role_quota(self.guild.id, self.key, role_id, amounts) is None:
                await _render_missing(interaction, self.guild, self.author)
                return

        # One role came from its own edit page; several came from the add page.
        if len(self.role_ids) == 1:
            view = RoleQuotaEditView(self.guild, self.author, self.key, self.role_ids[0])
        else:
            view = QuotaRolesView(self.guild, self.author, self.key)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class QuotaRolesView(QuotaView):
    def __init__(self, guild, author, key):
        super().__init__(guild, author, key)
        quota = self.quota
        roles = role_quotas(quota) if quota else {}
        if roles:
            select = discord.ui.Select(
                placeholder="Select a role to edit...",
                options=[
                    discord.SelectOption(
                        label=truncate(
                            (guild.get_role(role_id).name if guild.get_role(role_id) else f"Deleted role {role_id}"),
                            100,
                        ),
                        value=str(role_id),
                        description=truncate(
                            " • ".join(
                                f"{int(required.get(metric) or 0)} {metric}"
                                for metric in active_metrics(required)
                            )
                            + " per week",
                            100,
                        ),
                    )
                    for role_id, required in list(roles.items())[:MAX_CHOICES]
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                view = RoleQuotaEditView(self.guild, self.author, self.key, int(select.values[0]))
                if view.quota is None:
                    await _render_missing(interaction, self.guild, self.author)
                    return
                await _render(interaction, view)

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        return brand_footer(discord.Embed(
            title=f"Configure: Roles — {quota['name']}",
            description=embed_description(
                quota_table(self.guild, quota),
                "Add roles to hold them to a weekly quota of tickets claimed, training "
                "results issued, or both. A member holding two quota roles is held to the "
                "higher of the two for each.",
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.button(label="Add Roles", style=discord.ButtonStyle.green, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, AddRoleQuotaView(self.guild, self.author, self.key))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class AddRoleQuotaView(QuotaView):
    def __init__(self, guild, author, key):
        super().__init__(guild, author, key)
        self.selected: list[int] = []

    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        chosen = "\n".join(f"> <@&{role_id}>" for role_id in self.selected) or "> `None selected`"
        return brand_footer(discord.Embed(
            title=f"Add Roles — {quota['name']}",
            description=embed_description(
                "Pick the roles to hold to this quota, then press **Set Quota** to give "
                "them all the same weekly requirement. Editing one afterwards is fine.",
                f"**Selected**\n{chosen}",
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select roles...", min_values=1, max_values=25, row=0)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected = [role.id for role in select.values]
        await _render(interaction, self)

    @discord.ui.button(label="Set Quota", style=discord.ButtonStyle.green, row=1)
    async def set_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected:
            await interaction.response.send_message(
                embed=error_embed("No Roles Selected", "Select at least one role first."),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            RoleAmountModal(self.guild, self.author, self.key, self.selected)
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaRolesView(self.guild, self.author, self.key))


class RoleQuotaEditView(QuotaView):
    def __init__(self, guild, author, key, role_id: int):
        super().__init__(guild, author, key)
        self.role_id = role_id

    def _amount(self) -> Optional[dict]:
        quota = self.quota
        return role_quotas(quota).get(self.role_id) if quota else None

    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        required = self._amount()
        if required is None:
            return error_embed("No Quota", "That role no longer has a quota here.")

        role = self.guild.get_role(self.role_id)
        holders = len([m for m in role.members if not m.bot]) if role else 0
        return brand_footer(discord.Embed(
            title=f"Edit Role Quota — {quota['name']}",
            description=(
                f"> **Role:** {role.mention if role else f'`Deleted role ({self.role_id})`'}\n"
                f"> **Tickets:** `{int(required.get('tickets') or 0)}` per week\n"
                f"> **Training Results:** `{int(required.get('trainings') or 0)}` per week\n"
                f"> **Members:** `{holders}`"
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.button(label="Edit Amount", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(
            RoleAmountModal(self.guild, self.author, self.key, [self.role_id], self._amount())
        )

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger, row=0)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if remove_role_quota(self.guild.id, self.key, self.role_id) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, QuotaRolesView(self.guild, self.author, self.key))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaRolesView(self.guild, self.author, self.key))


class AddCommandModal(discord.ui.Modal, title="Add Quota Command"):
    command = discord.ui.TextInput(
        label="Command",
        max_length=60,
        placeholder="IA quota",
    )

    def __init__(self, guild, author, key: str):
        super().__init__()
        self.guild = guild
        self.author = author
        self.key = key

    async def on_submit(self, interaction: discord.Interaction):
        alias = clean_alias(self.command.value)
        if alias is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "Invalid Command",
                    "Use up to three words of letters, numbers, `-` or `_`, like `IA quota`.",
                ),
                ephemeral=True,
            )
            return

        quota = get_quota(self.guild.id, self.key)
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return

        existing = [name for name in (quota.get("commands") or [])]
        if any(name.lower() == alias.lower() for name in existing):
            await interaction.response.send_message(
                embed=error_embed("Already Set", f"This quota already answers to `-{alias}`."),
                ephemeral=True,
            )
            return

        clash = alias_conflict(interaction.client, alias)
        if clash is not None:
            await interaction.response.send_message(
                embed=error_embed(
                    "Command Taken",
                    f"`-{clash}` is already a command in the bot, so `-{alias}` cannot be used.",
                ),
                ephemeral=True,
            )
            return

        update_quota(self.guild.id, self.key, commands=existing + [alias])
        register_quota_commands(interaction.client)
        view = QuotaCommandsView(self.guild, self.author, self.key)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EnforceCommandModal(discord.ui.Modal, title="Rename Enforcement Command"):
    name = discord.ui.TextInput(label="Enforcement subcommand", max_length=32, placeholder="enforcement")

    def __init__(self, guild, author, quota: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.key = quota["key"]
        self.name.default = quota.get("enforce_command") or DEFAULT_ENFORCE_COMMAND

    async def on_submit(self, interaction: discord.Interaction):
        alias = clean_alias(self.name.value)
        if alias is None or len(alias.split()) != 1:
            await interaction.response.send_message(
                embed=error_embed("Invalid Name", "The enforcement subcommand has to be a single word."),
                ephemeral=True,
            )
            return
        if update_quota(self.guild.id, self.key, enforce_command=alias) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        register_quota_commands(interaction.client)
        view = QuotaCommandsView(self.guild, self.author, self.key)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class QuotaCommandsView(QuotaView):
    """Which commands this quota answers to, on top of `-quota <key>`."""

    def __init__(self, guild, author, key):
        super().__init__(guild, author, key)
        quota = self.quota
        aliases = (quota.get("commands") or []) if quota else []
        if aliases:
            select = discord.ui.Select(
                placeholder="Remove a command...",
                options=[
                    discord.SelectOption(label=truncate(f"-{alias}", 100), value=alias)
                    for alias in aliases[:MAX_CHOICES]
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                current = (self.quota or {}).get("commands") or []
                remaining = [alias for alias in current if alias != select.values[0]]
                if update_quota(self.guild.id, self.key, commands=remaining) is None:
                    await _render_missing(interaction, self.guild, self.author)
                    return
                register_quota_commands(interaction.client)
                await _render(interaction, QuotaCommandsView(self.guild, self.author, self.key))

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        enforce = quota.get("enforce_command") or DEFAULT_ENFORCE_COMMAND
        return brand_footer(discord.Embed(
            title=f"Configure: Commands — {quota['name']}",
            description=embed_description(
                f"**{quota['name']}** always answers to `-quota {quota['key']}`. Anything "
                "added here is an extra command for the same quota, with the enforcement "
                "notice sitting underneath it.",
                command_table(quota),
                (
                    f"> **Enforcement Subcommand:** `{enforce}`\n"
                    "> Commands can be up to three words, like `IA quota`."
                ),
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.button(label="Add Command", style=discord.ButtonStyle.green, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(AddCommandModal(self.guild, self.author, self.key))

    @discord.ui.button(label="Rename Enforcement", style=discord.ButtonStyle.primary, row=1)
    async def enforce_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quota = self.quota
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(EnforceCommandModal(self.guild, self.author, quota))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class NoticeModal(discord.ui.Modal, title="Edit Enforcement Notice"):
    header = discord.ui.TextInput(
        label="Header",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=200,
        placeholder="# LAPD Quota Enforcement",
    )
    notice = discord.ui.TextInput(
        label="Notice",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
        placeholder="What happens to those who missed quota.",
    )
    signature = discord.ui.TextInput(
        label="Signature",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=200,
        placeholder="*Signed,*\n*LAPD Command*",
    )

    def __init__(self, guild, author, quota: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.key = quota["key"]
        self.header.default = quota.get("header") or ""
        self.notice.default = quota.get("notice") or ""
        self.signature.default = quota.get("signature") or ""

    async def on_submit(self, interaction: discord.Interaction):
        updated = update_quota(
            self.guild.id,
            self.key,
            header=self.header.value.strip(),
            notice=self.notice.value.strip(),
            signature=self.signature.value.strip(),
        )
        if updated is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        view = QuotaEnforcementView(self.guild, self.author, self.key)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class QuotaEnforcementView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        short = failed(standings(self.guild, quota))
        return brand_footer(discord.Embed(
            title=f"Configure: Enforcement — {quota['name']}",
            description=embed_description(
                (
                    f"> **Channel:** {display_channel(self.guild, quota.get('enforcement_channel'))}\n"
                    f"> **Header:** {quota.get('header') or '`Not set`'}\n"
                    f"> **Notice:** {'`Set`' if quota.get('notice') else '`Not set`'}\n"
                    f"> **Signature:** {'`Set`' if quota.get('signature') else '`Not set`'}\n"
                    f"> **Failing Right Now:** `{len(short)}`"
                ),
                "**Preview** shows the notice only to you; **Post Now** sends it to the channel.",
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Select the enforcement channel...",
        channel_types=[discord.ChannelType.text],
        row=0,
    )
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        if update_quota(self.guild.id, self.key, enforcement_channel=select.values[0].id) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, QuotaEnforcementView(self.guild, self.author, self.key))

    @discord.ui.button(label="Edit Notice", style=discord.ButtonStyle.primary, row=1)
    async def notice_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quota = self.quota
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(NoticeModal(self.guild, self.author, quota))

    @discord.ui.button(label="Preview", style=discord.ButtonStyle.secondary, row=1)
    async def preview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quota = self.quota
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        messages = enforcement_messages(quota, failed(standings(self.guild, quota)))
        await interaction.response.send_message(messages[0], ephemeral=True, allowed_mentions=NO_MENTIONS)
        for content in messages[1:]:
            await interaction.followup.send(content, ephemeral=True, allowed_mentions=NO_MENTIONS)

    @discord.ui.button(label="Post Now", style=discord.ButtonStyle.danger, row=1)
    async def post_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        quota = self.quota
        if quota is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        channel, short, problem = await post_enforcement(self.guild, quota)
        if problem:
            await interaction.followup.send(embed=error_embed("Not Posted", problem), ephemeral=True)
            return
        await interaction.followup.send(
            embed=success_embed(
                "Enforcement Issued",
                f"`{len(short)}` member(s) failed quota this week. Notice posted in {channel.mention}.",
            ),
            ephemeral=True,
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class QuotaAccessView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        managers = quota.get("manager_roles") or []
        listed = "\n".join(f"> <@&{role_id}>" for role_id in managers) or "> `None set`"
        return brand_footer(discord.Embed(
            title=f"Configure: Access — {quota['name']}",
            description=embed_description(
                "Roles listed here can manage and enforce **this** quota, on top of "
                "server managers and anybody granted the Quotas permission in `-settings`.",
                f"**Managers**\n{listed}",
            ),
            color=BLANK_COLOR,
        ))

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select manager roles...", min_values=0, max_values=25, row=0)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        if update_quota(self.guild.id, self.key, manager_roles=[role.id for role in select.values]) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, QuotaAccessView(self.guild, self.author, self.key))

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if update_quota(self.guild.id, self.key, manager_roles=[]) is None:
            await _render_missing(interaction, self.guild, self.author)
            return
        await _render(interaction, QuotaAccessView(self.guild, self.author, self.key))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


class QuotaStandingsView(QuotaView):
    def get_embed(self) -> discord.Embed:
        quota = self.quota
        if quota is None:
            return error_embed("Unknown Quota", "That quota no longer exists.")
        return standings_embed(self.guild, quota)

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=0)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaStandingsView(self.guild, self.author, self.key))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=0)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuotaManageView(self.guild, self.author, self.key))


# --- Commands --------------------------------------------------------------

class Quota(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        register_quota_commands(self.bot, self)

    async def cog_unload(self):
        remove_generated_commands(self.bot)

    async def _deny(self, ctx: commands.Context, message: str) -> None:
        await ctx.send(embed=error_embed("Not Permitted", message), ephemeral=True)

    async def _unknown(self, ctx: commands.Context, name: str) -> None:
        known = ", ".join(f"`{quota['key']}`" for quota in list_quotas(ctx.guild.id)) or "`none`"
        await ctx.send(
            embed=error_embed(
                "Unknown Quota",
                embed_description(
                    f"There is no quota called **{name}**.",
                    f"> **Available:** {known}",
                    "> Create one with `-quota manage`.",
                ),
            )
        )

    # --- custom commands ---
    #
    # `-IA quota` and anything else set up under `-quota manage` → Commands lands here.

    def _custom_quota(self, ctx: commands.Context, key: str, alias: str) -> Optional[dict]:
        """The quota a custom command belongs to, if it belongs to this guild at all."""
        if ctx.guild is None:
            return None
        quota = get_quota(ctx.guild.id, key)
        if quota is None or alias not in (quota.get("commands") or []):
            return None
        return quota

    async def show_standings(self, ctx: commands.Context, key: str, alias: str) -> None:
        quota = self._custom_quota(ctx, key, alias)
        if quota is None:
            return
        if not can_view_quota(ctx.author, quota):
            await self._deny(ctx, f"You are not held to the **{quota['name']}** quota.")
            return
        await ctx.send(embed=standings_embed(ctx.guild, quota), allowed_mentions=NO_MENTIONS)

    async def run_enforcement(self, ctx: commands.Context, key: str, alias: str) -> None:
        quota = self._custom_quota(ctx, key, alias)
        if quota is None:
            return
        await self._enforce(ctx, quota)

    # --- -quota ---

    @commands.group(
        name="quota",
        aliases=["Quota"],
        invoke_without_command=True,
        help="Show a quota's standings, or every quota. Try -quota manage.",
    )
    @commands.guild_only()
    async def quota_group(self, ctx: commands.Context, *, name: Optional[str] = None):
        quotas = list_quotas(ctx.guild.id)
        if name:
            quota = find_quota(ctx.guild.id, name)
            if quota is None:
                await self._unknown(ctx, name)
                return
            if not can_view_quota(ctx.author, quota):
                await self._deny(ctx, f"You are not held to the **{quota['name']}** quota.")
                return
            await ctx.send(embed=standings_embed(ctx.guild, quota), allowed_mentions=NO_MENTIONS)
            return

        sections = [
            f"**{quota['name']}** — `-quota {quota['key']}`\n{quota_table(ctx.guild, quota)}"
            for quota in quotas
        ] or ["No quotas have been created yet."]
        sections.append(_period_text())
        sections.append("> `-quota manage` to create or change these.")
        await ctx.send(
            embed=info_embed("Weekly Quotas", embed_description(*sections)),
            allowed_mentions=NO_MENTIONS,
        )

    @quota_group.command(
        name="manage",
        aliases=["settings", "config", "edit"],
        help="Open the quota management panel. Optionally jump straight to one: -quota manage ia.",
    )
    @commands.guild_only()
    async def quota_manage(self, ctx: commands.Context, *, name: Optional[str] = None):
        if not can_manage_quota(ctx.author):
            await self._deny(ctx, "You do not have permission to manage quotas.")
            return

        if name:
            # The old syntax was `-quota manage ia @role 3`; take the quota out of it
            # rather than answering muscle memory with an error.
            quota = find_quota(ctx.guild.id, name) or find_quota(ctx.guild.id, name.split()[0])
            if quota is None:
                await self._unknown(ctx, name)
                return
            view = QuotaManageView(ctx.guild, ctx.author, quota["key"])
        else:
            view = QuotaHomeView(ctx.guild, ctx.author)

        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=NO_MENTIONS)

    @quota_group.command(
        name="exclude",
        help="Run inside a ticket to stop it counting towards anybody's quota.",
    )
    @commands.guild_only()
    async def quota_exclude(self, ctx: commands.Context):
        await self._set_ticket_exclusion(ctx, excluded=True)

    @quota_group.command(
        name="include",
        help="Run inside a ticket to put it back on the claimer's quota.",
    )
    @commands.guild_only()
    async def quota_include(self, ctx: commands.Context):
        await self._set_ticket_exclusion(ctx, excluded=False)

    async def _set_ticket_exclusion(self, ctx: commands.Context, *, excluded: bool) -> None:
        if not can_manage_quota(ctx.author):
            await self._deny(ctx, "You do not have permission to change what counts for quota.")
            return

        ticket = get_ticket_by_channel(ctx.guild.id, ctx.channel.id)
        if ticket is None:
            await ctx.send(
                embed=error_embed(
                    "Not A Ticket",
                    "> Run this inside the ticket you want left out of quota.",
                ),
                ephemeral=True,
            )
            return

        claimer_id = ticket.get("claimed_by")
        if not set_quota_exclusion(ticket, excluded=excluded):
            state = "already excluded from" if excluded else "already counting towards"
            await ctx.send(
                embed=error_embed("No Change", f"> Ticket `#{ticket['id']}` is {state} quota."),
                ephemeral=True,
            )
            return

        claimer = f"<@{claimer_id}>" if claimer_id else "`Nobody — the ticket is unclaimed`"
        if excluded:
            embed = success_embed(
                "Excluded From Quota",
                embed_description(
                    f"> **Ticket:** `#{ticket['id']}`\n"
                    f"> **Claimed By:** {claimer}\n"
                    f"> **By:** {ctx.author.mention}",
                    "> This claim no longer counts towards any quota. Put it back with "
                    "`-quota include`.",
                ),
            )
        else:
            embed = success_embed(
                "Counting For Quota",
                f"> **Ticket:** `#{ticket['id']}`\n"
                f"> **Claimed By:** {claimer}\n"
                f"> **By:** {ctx.author.mention}",
            )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @quota_group.command(
        name="enforce",
        aliases=["enforcement"],
        help="Post a quota's enforcement notice: -quota enforce ia.",
    )
    @commands.guild_only()
    async def quota_enforce(self, ctx: commands.Context, *, name: str):
        quota = find_quota(ctx.guild.id, name)
        if quota is None:
            await self._unknown(ctx, name)
            return
        await self._enforce(ctx, quota)

    async def _enforce(self, ctx: commands.Context, quota: dict) -> None:
        if not can_manage_quota(ctx.author, quota):
            await self._deny(ctx, "You do not have permission to issue quota enforcement.")
            return

        channel, short, problem = await post_enforcement(ctx.guild, quota)
        if problem:
            title = "Channel Not Found" if channel is None else "Not Posted"
            await ctx.send(embed=error_embed(title, problem))
            return

        # The command is run out of sight of the notice; tidy it away like `-say` does.
        if ctx.message and ctx.channel.permissions_for(ctx.guild.me).manage_messages:
            try:
                await ctx.message.delete()
            except (discord.NotFound, discord.Forbidden):
                pass

        if ctx.channel.id != channel.id:
            await ctx.send(
                embed=success_embed(
                    "Enforcement Issued",
                    f"`{len(short)}` member(s) failed the **{quota['name']}** quota this week. "
                    f"Notice posted in {channel.mention}.",
                ),
                allowed_mentions=NO_MENTIONS,
            )


async def setup(bot):
    await bot.add_cog(Quota(bot))
