"""`-commands`: every prefix command in the bot, and who is allowed to run it.

The list is built from the command tree at the moment it is asked for, so a command
added tomorrow — or a quota command renamed from `-quota manage` — shows up without
anything here being edited.

Who may run a command is read back off its checks where the check is one of ours:
`config.is_moderation()` and friends all close over the permission key they look up, so
the key can be pulled out of the closure and named. Commands that check permission in
their body instead have their answer written down in ``ACCESS_OVERRIDES``.

* ``-commands`` — the paginated list, grouped by category.
* ``-commands post [#channel]`` — post the full list, access included, as plain
  messages. Defaults to the command list channel.
"""

import logging
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    PaginatorView, embed_description, error_embed, info_embed, success_embed,
)
from cogs.settings import PERMISSION_ROLE_LABELS
from config import is_bot_admin

# Where `-commands post` puts the list when it is not told otherwise.
COMMAND_LIST_CHANNEL_ID = 1277122412885971095

MESSAGE_LIMIT = 1900
PAGE_SIZE = 12

NO_MENTIONS = discord.AllowedMentions.none()

# Commands that decide permission inside their body, where nothing can be read off the
# checks. Keyed by the command's full name. A command can also carry its own answer as
# `extras={"access": "..."}`, which is what the generated quota commands do.
ECONOMY_ACCESS = "Economy permission, or the Office of The Chief"
SHOP_ACCESS = "Shop manager role"
TICKET_SUPPORT_ACCESS = "Ticket support team"
TICKET_ADMIN_ACCESS = "Tickets permission, or Manage Server"
OFFICE_ACCESS = "Office of The Chief"

ACCESS_OVERRIDES = {
    # command list
    "commands post": "Server managers",
    # training
    "training results": "Anybody, in the training results channel only",
    # deployments and appeals
    "deployment request": "Deployment requester roles, in the request channel only",
    "overrule": "Commander and the Office of The Chief",
    # quotas
    "quota manage": "Quota managers",
    "quota enforce": "Quota managers",
    "quota exclude": "Quota managers, inside a ticket",
    "quota include": "Quota managers, inside a ticket",
    # economy
    "payout": ECONOMY_ACCESS,
    "tax": ECONOMY_ACCESS,
    "payment manage": ECONOMY_ACCESS,
    "income set": ECONOMY_ACCESS,
    "income remove": ECONOMY_ACCESS,
    "reset money": ECONOMY_ACCESS,
    "payraise": ECONOMY_ACCESS,
    "removeraise": ECONOMY_ACCESS,
    "shop manage": SHOP_ACCESS,
    "shop addsection": SHOP_ACCESS,
    "shop removesection": SHOP_ACCESS,
    "shop additem": SHOP_ACCESS,
    "shop removeitem": SHOP_ACCESS,
    "shop setprice": SHOP_ACCESS,
    "restock": SHOP_ACCESS,
    "removestock": SHOP_ACCESS,
    # documents
    "document manage": "Document Register permission, or Manage Server",
    "document post": "Document Register permission, or Manage Server",
    # afk
    "afk": "Command Staff, Office of The Chief, Department Oversight, CSRP High Rank",
    # staff management
    "retire": "Retire-allowed roles (-settings → Roles)",
    "reinstate": "Retire-allowed roles (-settings → Roles)",
    "demote": "Retire-allowed roles (-settings → Roles)",
    # applications
    "applications": "Applications permission, or Manage Server",
    "export_applications": "Applications permission, or Manage Server",
    # quarantine
    "quarantine": "Quarantine permission",
    "unquarantine": "Quarantine permission",
    "quarantined": "Quarantine permission",
    "quarantinesetup": "Quarantine permission",
    # giveaways
    "giveaway": "Giveaways permission",
    "gend": "Giveaways permission",
    "greroll": "Giveaways permission",
    # embeds
    "embed": "Embed Builder permission",
    # inactivity
    "inactivity": "Server managers",
    "inactivity list": "Server managers",
    "inactivity check": "Server managers",
    # suggestions and reports
    "approved": OFFICE_ACCESS,
    "reject": OFFICE_ACCESS,
    "reportlookup": OFFICE_ACCESS,
    # tickets
    "tickets": TICKET_ADMIN_ACCESS,
    "ticketblacklist": TICKET_ADMIN_ACCESS,
    "autoclose": TICKET_ADMIN_ACCESS,
    "autoclose exclude": TICKET_ADMIN_ACCESS,
    "autoclose include": TICKET_ADMIN_ACCESS,
    "ticketlist": TICKET_SUPPORT_ACCESS,
    "ticket lookup": TICKET_SUPPORT_ACCESS,
    "claim": TICKET_SUPPORT_ACCESS,
    "unclaim": TICKET_SUPPORT_ACCESS,
    "transfer": TICKET_SUPPORT_ACCESS,
    "inactive": TICKET_SUPPORT_ACCESS,
    "add": TICKET_SUPPORT_ACCESS,
    "remove": TICKET_SUPPORT_ACCESS,
    "rename": TICKET_SUPPORT_ACCESS,
    "transcript": TICKET_SUPPORT_ACCESS,
    "stats": TICKET_SUPPORT_ACCESS,
    "close": "The ticket opener, or the support team",
    "closerequest": "The ticket opener, or the support team",
    # roles
    "role": "Anybody, for roles below their own",
}

# Cogs whose commands are not part of the department's command list.
SKIPPED_COGS = {"Jishaku"}


def command_access(command: commands.Command) -> str:
    """A short line naming who may run ``command``."""
    # A command generated at runtime cannot be listed by name, so it carries its answer.
    declared = (getattr(command, "extras", None) or {}).get("access")
    if declared:
        return declared

    override = ACCESS_OVERRIDES.get(command.qualified_name)
    if override:
        return override

    labels: list[str] = []
    for check in getattr(command, "checks", []):
        qualname = getattr(check, "__qualname__", "")
        code = getattr(check, "__code__", None)
        closure = getattr(check, "__closure__", None) or ()
        freevars = {}
        if code is not None:
            freevars = dict(zip(code.co_freevars, (cell.cell_contents for cell in closure)))

        key = freevars.get("permission_key")
        if key:
            labels.append(f"{PERMISSION_ROLE_LABELS.get(key, key.replace('_', ' ').title())} permission")
        elif "is_owner" in qualname:
            labels.append("Bot owner")
        elif "has_permissions" in qualname or "has_guild_permissions" in qualname:
            perms = freevars.get("perms") or {}
            named = ", ".join(perm.replace("_", " ").title() for perm, wanted in perms.items() if wanted)
            labels.append(f"Members with {named}" if named else "Members with the right permissions")
        elif "bot_has" in qualname or "guild_only" in qualname or "dm_only" in qualname:
            continue

    return ", ".join(dict.fromkeys(labels)) or "Anybody"


def command_description(command: commands.Command) -> str:
    text = (command.short_doc or getattr(command, "description", "") or "").strip()
    text = " ".join(text.split())
    if not text:
        return "No description."
    return text if len(text) <= 150 else text[:149] + "…"


def visible_commands(bot) -> list[commands.Command]:
    """Every prefix command in the bot, subcommands included, sorted by name."""
    found = []
    for command in bot.walk_commands():
        if command.hidden or command.cog_name in SKIPPED_COGS:
            continue
        found.append(command)
    return sorted(found, key=lambda command: command.qualified_name.lower())


def group_commands(bot) -> dict[str, list[commands.Command]]:
    grouped: dict[str, list[commands.Command]] = {}
    for command in visible_commands(bot):
        grouped.setdefault(command.cog_name or "Other", []).append(command)
    return dict(sorted(grouped.items()))


def chunk_lines(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Pack lines into as few messages as Discord's length limit allows."""
    messages: list[str] = []
    current: list[str] = []
    length = 0
    for line in lines:
        addition = len(line) + 1
        if current and length + addition > limit:
            messages.append("\n".join(current))
            current, length = [line], len(line) + 1
        else:
            current.append(line)
            length += addition
    if current:
        messages.append("\n".join(current))
    return messages


class CommandList(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.group(
        name="commands",
        aliases=["cmds", "commandlist"],
        invoke_without_command=True,
        help="Every command in the bot, with what it does.",
    )
    async def commands_group(self, ctx: commands.Context):
        grouped = group_commands(self.bot)
        total = sum(len(items) for items in grouped.values())

        pages: list[discord.Embed] = []
        for category, items in grouped.items():
            for start in range(0, len(items), PAGE_SIZE):
                chunk = items[start : start + PAGE_SIZE]
                lines = [
                    f"> `-{command.qualified_name}` — {command_description(command)}"
                    for command in chunk
                ]
                pages.append(
                    info_embed(
                        f"Commands — {category}",
                        embed_description(
                            "\n".join(lines),
                            f"> **Commands:** `{total}` • **Prefix:** `-`\n"
                            "> `-commands post` puts the full list, with who can run each "
                            "one, in the command list channel.",
                        ),
                    )
                )

        if not pages:
            await ctx.send(embed=error_embed("No Commands", "> The bot has no commands loaded."))
            return
        if len(pages) == 1:
            await ctx.send(embed=pages[0])
            return

        view = PaginatorView(pages, ctx.author)
        view.message = await ctx.send(embed=pages[0], view=view)

    @commands_group.command(
        name="post",
        help="Post the full command list, with who can run each command.",
    )
    @commands.guild_only()
    async def commands_post(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        if not (is_bot_admin(ctx.author) or ctx.author.guild_permissions.manage_guild):
            await ctx.send(
                embed=error_embed("Not Permitted", "> Only server managers can post the command list."),
                ephemeral=True,
            )
            return

        target = channel or self.bot.get_channel(COMMAND_LIST_CHANNEL_ID)
        if target is None:
            await ctx.send(
                embed=error_embed(
                    "Channel Not Found",
                    f"> <#{COMMAND_LIST_CHANNEL_ID}> could not be found. Name a channel instead.",
                )
            )
            return

        grouped = group_commands(self.bot)
        total = sum(len(items) for items in grouped.values())

        lines = [
            "# LAPD Management — Command List",
            "",
            f"Every command in the bot, and who can run it. Prefix: `-` • `{total}` commands.",
            "",
        ]
        for category, items in grouped.items():
            lines.append(f"## {category}")
            for command in items:
                lines.append(
                    f"- `-{command.qualified_name}` — {command_description(command)} "
                    f"**Access:** {command_access(command)}"
                )
            lines.append("")

        try:
            for content in chunk_lines(lines):
                await target.send(content, allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Could not post the command list to %s", target.id)
            await ctx.send(
                embed=error_embed("Not Posted", f"> I could not post in {target.mention}."),
            )
            return

        await ctx.send(
            embed=success_embed(
                "Command List Posted",
                f"> `{total}` command(s) posted in {target.mention}.",
            )
        )


async def setup(bot):
    await bot.add_cog(CommandList(bot))
