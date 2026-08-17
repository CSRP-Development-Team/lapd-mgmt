"""Embed builder.

`/embed` and `-embed` build the same embed: a hex colour, a title, a body, an author
heading with its own icon, a large image, a thumbnail, a footer with a footer image, a
timestamp, and up to 25 fields. The prefix form takes every option as a flag:

    -embed title: Server Rules colour: #ff0000 description: Be nice to each other.
    -embed title: Notice colour: #1a3d7c footer: LAPD footer_icon: https://.../badge.png

Fields are written as `fields: Name | Value ;; Other Name | Other Value`, up to 25 of
them, and `inline_fields: true` sits them side by side.
"""

import re
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.helpers import BLANK_COLOR, brand_footer, error_embed, success_embed
from cogs.settings import member_has_permission
from config import is_bot_admin

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
MAX_FIELDS = 25


def parse_colour(value: Optional[str]) -> Optional[int]:
    """`#ff0000`, `ff0000` and `f00` all mean the same thing. ``None`` if unparseable."""
    if not value:
        return None
    match = HEX_RE.match(value.strip())
    if match is None:
        return None
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(char * 2 for char in digits)
    return int(digits, 16)


def _is_image_url(value: Optional[str]) -> bool:
    """Discord rejects the whole embed for a bad image URL, so catch it here instead."""
    return bool(value) and value.strip().lower().startswith(("http://", "https://"))


def _split_fields(raw: Optional[str]) -> list[str]:
    """`Name | Value ;; Other | Value` -> one entry per field."""
    if not raw:
        return []
    return [part.strip() for part in re.split(r";;|\n", raw) if part.strip()]


def can_send_embeds(member: discord.Member) -> bool:
    if is_bot_admin(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_messages:
        return True
    return member_has_permission(member, role_keys=["embeds"], user_keys=["embeds"])


class EmbedFlags(commands.FlagConverter, delimiter=":", prefix=""):
    """Hybrid flags: these become the slash command's options as well."""

    title: Optional[str] = commands.flag(default=None, description="The embed title")
    description: Optional[str] = commands.flag(
        default=None, description="The embed body. Use \\n for a new line."
    )
    colour: Optional[str] = commands.flag(
        aliases=["color"], default=None, description="Hex colour, e.g. #ED4245"
    )
    channel: Optional[discord.TextChannel] = commands.flag(
        default=None, description="Where to post it (defaults to here)"
    )
    author: Optional[str] = commands.flag(default=None, description="Small heading above the title")
    author_icon: Optional[str] = commands.flag(
        aliases=["authoricon", "author_image"],
        default=None,
        description="Image URL beside the author heading",
    )
    author_url: Optional[str] = commands.flag(
        aliases=["authorurl"], default=None, description="Makes the author heading a link"
    )
    url: Optional[str] = commands.flag(default=None, description="Makes the title a link")
    image: Optional[str] = commands.flag(default=None, description="Large image URL")
    thumbnail: Optional[str] = commands.flag(default=None, description="Small corner image URL")
    footer: Optional[str] = commands.flag(default=None, description="Footer text")
    footer_icon: Optional[str] = commands.flag(
        aliases=["footericon", "footer_image"],
        default=None,
        description="Image URL beside the footer text",
    )
    timestamp: Optional[bool] = commands.flag(
        aliases=["time"], default=False, description="Stamp the footer with the current time"
    )
    content: Optional[str] = commands.flag(
        aliases=["message"], default=None, description="Plain text sent above the embed"
    )
    fields: Optional[str] = commands.flag(
        default=None, description="Fields as 'Name | Value', separated by ';;'"
    )
    inline_fields: Optional[bool] = commands.flag(
        aliases=["inline"], default=False, description="Sit fields side by side"
    )
    ping: Optional[discord.Role] = commands.flag(default=None, description="Role to ping with the embed")


class Embeds(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="embed", description="Build and send an embed.")
    @commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    async def embed(self, ctx: commands.Context, *, options: EmbedFlags):
        if not can_send_embeds(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "> You do not have permission to send embeds."),
                ephemeral=True,
            )
            return

        if not any([options.title, options.description, options.image, options.fields, options.author]):
            await ctx.send(
                embed=error_embed(
                    "Nothing To Send",
                    "> Give me at least a `title`, a `description`, an `image` or a `field`.\n"
                    "> Example: `-embed title: Notice colour: #ED4245 description: Read the rules.`",
                ),
                ephemeral=True,
            )
            return

        colour = BLANK_COLOR
        if options.colour:
            parsed = parse_colour(options.colour)
            if parsed is None:
                await ctx.send(
                    embed=error_embed(
                        "Invalid Colour",
                        f"> `{options.colour}` is not a hex colour. Use something like `#ED4245`.",
                    ),
                    ephemeral=True,
                )
                return
            colour = parsed

        channel = options.channel or ctx.channel
        permissions = channel.permissions_for(ctx.author)
        if not (permissions.view_channel and permissions.send_messages):
            await ctx.send(
                embed=error_embed("Not Permitted", f"> You cannot send messages in {channel.mention}."),
                ephemeral=True,
            )
            return

        for label, value in (
            ("image", options.image),
            ("thumbnail", options.thumbnail),
            ("footer_icon", options.footer_icon),
            ("author_icon", options.author_icon),
        ):
            if value and not _is_image_url(value):
                await ctx.send(
                    embed=error_embed(
                        "Invalid Image",
                        f"> `{label}` has to be a `http://` or `https://` link. Discord will not "
                        "accept anything else.",
                    ),
                    ephemeral=True,
                )
                return

        embed = discord.Embed(
            title=options.title,
            description=options.description.replace("\\n", "\n") if options.description else None,
            colour=colour,
            url=options.url or None,
            timestamp=discord.utils.utcnow() if options.timestamp else None,
        )
        if options.author or options.author_icon:
            embed.set_author(
                name=(options.author or ctx.guild.name)[:256],
                icon_url=options.author_icon or None,
                url=options.author_url or None,
            )
        if options.image:
            embed.set_image(url=options.image)
        if options.thumbnail:
            embed.set_thumbnail(url=options.thumbnail)
        if options.footer or options.footer_icon:
            embed.set_footer(text=(options.footer or "")[:2048], icon_url=options.footer_icon or None)
        else:
            brand_footer(embed)

        for raw_field in _split_fields(options.fields)[:MAX_FIELDS]:
            name, _, value = raw_field.partition("|")
            embed.add_field(
                name=(name.strip() or "​")[:256],
                value=(value.strip().replace("\\n", "\n") or "​")[:1024],
                inline=bool(options.inline_fields),
            )

        # The ping and any free text share the one message above the embed.
        content_parts = [options.ping.mention] if options.ping else []
        if options.content:
            content_parts.append(options.content.replace("\\n", "\n"))

        try:
            await channel.send(
                content=" ".join(content_parts) or None,
                embed=embed,
                allowed_mentions=discord.AllowedMentions(roles=[options.ping] if options.ping else False),
            )
        except discord.Forbidden:
            await ctx.send(
                embed=error_embed("Cannot Post", f"> I do not have permission to post in {channel.mention}."),
                ephemeral=True,
            )
            return
        except discord.HTTPException as error:
            await ctx.send(
                embed=error_embed("Rejected", f"> Discord rejected that embed: `{error}`"),
                ephemeral=True,
            )
            return

        if ctx.interaction or channel.id != ctx.channel.id:
            await ctx.send(
                embed=success_embed("Embed Sent", f"> Your embed has been posted in {channel.mention}."),
                ephemeral=True,
            )


async def setup(bot):
    await bot.add_cog(Embeds(bot))
