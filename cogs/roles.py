"""`-role`: hand a role out, or take it back, the way Circle's `c!role` does.

    -role @NotJensyy Police Officer I

The command toggles: if the member already holds the role it comes off, otherwise it
goes on. Anybody may use it, but only for roles below their own highest role, so nobody
can promote themselves or anyone else past where they already sit. Jensyy owns the bot
and is the exception — he can hand out anything below LAPD Management's own top role.
"""

import logging
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    embed_description, error_embed, info_embed, send_management_log, success_embed, user_tag,
)
from cogs.quarantine import QUARANTINE_ROLE_ID
from config import JENSYY_ID, is_bot_admin

NO_MENTIONS = discord.AllowedMentions.none()


def grant_ceiling(actor: discord.Member) -> discord.Role:
    """The role an actor must stay strictly below when handing roles out."""
    if actor.id == JENSYY_ID or is_bot_admin(actor):
        # The bot's own top role — everything LAPD Management is able to touch.
        return actor.guild.me.top_role
    return actor.top_role


def resolve_role(guild: discord.Guild, query: str) -> Optional[discord.Role]:
    """Find a role by mention, ID, exact name, or the start of its name."""
    query = query.strip()
    if not query:
        return None

    cleaned = query.strip("<@&>")
    if cleaned.isdigit():
        role = guild.get_role(int(cleaned))
        if role is not None:
            return role

    lowered = query.lower()
    exact = [role for role in guild.roles if role.name.lower() == lowered]
    if exact:
        return exact[0]

    partial = [role for role in guild.roles if role.name.lower().startswith(lowered)]
    if not partial:
        partial = [role for role in guild.roles if lowered in role.name.lower()]
    if len(partial) == 1:
        return partial[0]
    if partial:
        # Ambiguous by name: prefer the highest match rather than guessing at random.
        return max(partial, key=lambda role: role.position)
    return None


class Roles(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    def _refuse(self, actor: discord.Member, target: discord.Member, role: discord.Role) -> Optional[str]:
        """Why this role change is not allowed, or ``None`` when it is."""
        guild = actor.guild
        ceiling = grant_ceiling(actor)

        if role.is_default():
            return "`@everyone` is not a role you can hand out."
        if role.managed:
            return f"{role.mention} is managed by an integration, so nobody can hand it out."
        if role.id == QUARANTINE_ROLE_ID:
            return "The quarantine role is handled by `-quarantine` and `-unq`."
        if role >= guild.me.top_role:
            return f"{role.mention} is above my highest role, so I cannot manage it."
        if role >= ceiling:
            if actor.id == JENSYY_ID or is_bot_admin(actor):
                return f"{role.mention} is not below LAPD Management's highest role."
            return (
                f"{role.mention} is not below your highest role ({ceiling.mention}), "
                "so you cannot hand it out."
            )
        if target.id == guild.owner_id and actor.id != guild.owner_id:
            return "The server owner's roles cannot be changed with this command."
        return None

    @commands.command(
        name="role",
        aliases=["giverole", "addrole"],
        help="Give or take a role: -role @user <role>",
    )
    @commands.guild_only()
    async def role(self, ctx: commands.Context, member: discord.Member, *, role_query: str):
        role = resolve_role(ctx.guild, role_query)
        if role is None:
            await ctx.send(
                embed=error_embed("Unknown Role", f"> No role matches `{role_query[:80]}`."),
                ephemeral=True,
            )
            return

        refusal = self._refuse(ctx.author, member, role)
        if refusal is not None:
            await ctx.send(
                embed=error_embed("Not Permitted", f"> {refusal}"),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        removing = role in member.roles
        try:
            if removing:
                await member.remove_roles(role, reason=f"-role by {ctx.author} ({ctx.author.id})")
            else:
                await member.add_roles(role, reason=f"-role by {ctx.author} ({ctx.author.id})")
        except discord.Forbidden:
            await ctx.send(
                embed=error_embed("Failed", "> I do not have permission to change that member's roles."),
                ephemeral=True,
            )
            return
        except discord.HTTPException as error:
            logging.warning("-role failed for %s in %s: %s", member, ctx.guild.id, error)
            await ctx.send(
                embed=error_embed("Failed", f"> Discord rejected the role change: `{error}`"),
                ephemeral=True,
            )
            return

        action = "Removed" if removing else "Added"
        preposition = "from" if removing else "to"
        embed = success_embed(
            "Role Updated",
            f"> {action} {role.mention} {preposition} {member.mention}.",
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

        await send_management_log(
            ctx.guild,
            info_embed(
                "Role Updated",
                embed_description(
                    f"> **Action:** `{action}`",
                    (
                        f"> **Member:** {member.mention} {user_tag(member)}\n"
                        f"> **Role:** {role.mention} `{role.id}`\n"
                        f"> **By:** {ctx.author.mention} {user_tag(ctx.author)}\n"
                        f"> **Channel:** {ctx.channel.mention}"
                    ),
                ),
            ),
        )

    @commands.command(name="roleinfo", help="Show who can hand out a role: -roleinfo <role>")
    @commands.guild_only()
    async def roleinfo(self, ctx: commands.Context, *, role_query: str):
        role = resolve_role(ctx.guild, role_query)
        if role is None:
            await ctx.send(
                embed=error_embed("Unknown Role", f"> No role matches `{role_query[:80]}`."),
                ephemeral=True,
            )
            return

        ceiling = grant_ceiling(ctx.author)
        allowed = self._refuse(ctx.author, ctx.author, role) is None
        await ctx.send(
            embed=info_embed(
                "Role Information",
                (
                    f"> **Role:** {role.mention} `{role.id}`\n"
                    f"> **Members:** `{len(role.members)}`\n"
                    f"> **Position:** `{role.position}`\n"
                    f"> **Your Ceiling:** {ceiling.mention}\n"
                    f"> **You Can Hand It Out:** `{'Yes' if allowed else 'No'}`"
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )


async def setup(bot):
    await bot.add_cog(Roles(bot))
