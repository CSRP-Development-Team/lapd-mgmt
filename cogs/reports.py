"""`-report`: report a member to the Office of The Chief.

    -report @SomeOfficer Was speeding without lights and sirens.

The report lands in the report log with an **Open Ticket With User** button. Pressing it
opens a ticket holding the person who filed the report and the Office of The Chief, so
the conversation carries on somewhere private rather than in the log channel.
"""

import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    embed_description, error_embed, find_office_role, info_embed, is_office_of_the_chief,
    success_embed, user_tag, warning_embed,
)
from cogs.tickets import (
    add_to_ticket, create_ticket, get_ticket_by_channel,
)

REPORTS_FILE = Path(__file__).resolve().parent.parent / "reports.json"

# Reports have a log channel of their own rather than the shared management log.
REPORT_LOG_CHANNEL_ID = 1538042033581723749

NO_MENTIONS = discord.AllowedMentions.none()

MIN_REASON = 10
MAX_REASON = 1200

# How long somebody has to wait before filing another report against the same member.
COOLDOWN_SECONDS = 10 * 60


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(REPORTS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = REPORTS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(REPORTS_FILE)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("reports", {})
    bucket.setdefault("next_id", 1)
    return bucket


def create_report(guild_id: int, reporter_id: int, accused_id: int, reason: str, channel_id: int) -> dict:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    report = {
        "id": int(bucket["next_id"]),
        "guild_id": int(guild_id),
        "reporter_id": int(reporter_id),
        "accused_id": int(accused_id),
        "reason": reason,
        "channel_id": int(channel_id),
        "at": int(time.time()),
        "ticket_id": None,
    }
    bucket["next_id"] = report["id"] + 1
    bucket["reports"][str(report["id"])] = report
    _write_state(data)
    return report


def get_report(guild_id: int, report_id: int) -> Optional[dict]:
    return _guild_bucket(_read_state(), guild_id)["reports"].get(str(report_id))


def update_report(guild_id: int, report_id: int, **changes) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    report = bucket["reports"].get(str(report_id))
    if report is None:
        return None
    report.update(changes)
    _write_state(data)
    return report


def last_report_at(guild_id: int, reporter_id: int, accused_id: int) -> int:
    reports = _guild_bucket(_read_state(), guild_id)["reports"].values()
    return max(
        (
            int(report.get("at", 0))
            for report in reports
            if int(report["reporter_id"]) == int(reporter_id)
            and int(report["accused_id"]) == int(accused_id)
        ),
        default=0,
    )


# --- Report log ------------------------------------------------------------


def report_embed(guild: discord.Guild, report: dict) -> discord.Embed:
    embed = warning_embed(
        "Member Reported",
        embed_description(
            f"> **Report:** `RP-{report['id']}`",
            (
                f"> **Reported:** <@{report['accused_id']}>\n"
                f"> **Reported By:** <@{report['reporter_id']}>\n"
                f"> **Channel:** <#{report['channel_id']}>\n"
                f"> **Filed:** <t:{int(report.get('at', 0))}:F>"
            ),
            f"> **Reason:**\n> {report['reason'][:MAX_REASON]}",
        ),
    )
    if report.get("ticket_id"):
        embed.add_field(name="Ticket", value=f"`#{report['ticket_id']}`", inline=True)
    return embed


class OpenReportTicketButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"report:ticket:(?P<gid>\d+):(?P<rid>\d+)",
):
    """Opens a ticket between whoever filed the report and the Office of The Chief."""

    def __init__(self, guild_id: int, report_id: int, *, disabled: bool = False):
        self.guild_id = int(guild_id)
        self.report_id = int(report_id)
        super().__init__(
            discord.ui.Button(
                label="Open Ticket With User",
                style=discord.ButtonStyle.primary,
                emoji="🎫",
                custom_id=f"report:ticket:{guild_id}:{report_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["gid"]), int(match["rid"]))

    async def callback(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return

        if not is_office_of_the_chief(interaction.user):
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "> Only the Office of The Chief can open a ticket from a report."),
                ephemeral=True,
            )
            return

        report = get_report(guild.id, self.report_id)
        if report is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Report", "> That report is no longer on file."),
                ephemeral=True,
            )
            return
        if report.get("ticket_id"):
            await interaction.response.send_message(
                embed=info_embed(
                    "Already Open",
                    f"> A ticket was already opened for `RP-{self.report_id}` (`#{report['ticket_id']}`).",
                ),
                ephemeral=True,
            )
            return

        reporter = guild.get_member(int(report["reporter_id"]))
        if reporter is None:
            await interaction.response.send_message(
                embed=error_embed("Member Gone", "> The person who filed this report has left the server."),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        channel, message = await create_ticket(
            interaction.client,
            guild,
            reporter,
            None,
            subject=f"Report RP-{self.report_id} against <@{report['accused_id']}>",
        )
        if channel is None:
            await interaction.followup.send(embed=error_embed("Could Not Open Ticket", f"> {message}"), ephemeral=True)
            return

        ticket = get_ticket_by_channel(guild.id, channel.id)
        office_role = find_office_role(guild)
        if ticket is not None and office_role is not None:
            try:
                await add_to_ticket(channel, ticket, office_role, actor=interaction.user)
            except (discord.Forbidden, discord.HTTPException):
                logging.warning("Could not add the Office of The Chief to ticket %s", channel.id)

        update_report(guild.id, self.report_id, ticket_id=ticket["id"] if ticket else None)

        try:
            await channel.send(
                content=f"{reporter.mention}" + (f" {office_role.mention}" if office_role else ""),
                embed=report_embed(guild, get_report(guild.id, self.report_id) or report),
                allowed_mentions=discord.AllowedMentions(roles=True, users=True),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        # The button only ever opens one ticket, so retire it on the log message.
        if interaction.message is not None:
            view = discord.ui.View(timeout=None)
            view.add_item(OpenReportTicketButton(guild.id, self.report_id, disabled=True))
            try:
                await interaction.message.edit(
                    embed=report_embed(guild, get_report(guild.id, self.report_id) or report),
                    view=view,
                )
            except (discord.Forbidden, discord.HTTPException):
                pass

        await interaction.followup.send(
            embed=success_embed("Ticket Opened", f"> {channel.mention} is open with {reporter.mention}."),
            ephemeral=True,
        )


def report_view(guild_id: int, report_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(OpenReportTicketButton(guild_id, report_id))
    return view


class Reports(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(OpenReportTicketButton)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(OpenReportTicketButton)

    @commands.command(name="report", help="Report a member: -report @user <reason>")
    @commands.guild_only()
    async def report(self, ctx: commands.Context, member: discord.Member, *, reason: str):
        if member.bot:
            await ctx.send(embed=error_embed("Invalid Target", "> Bots cannot be reported."), ephemeral=True)
            return
        if member.id == ctx.author.id:
            await ctx.send(embed=error_embed("Invalid Target", "> You cannot report yourself."), ephemeral=True)
            return

        reason = reason.strip()
        if len(reason) < MIN_REASON:
            await ctx.send(
                embed=error_embed("Reason Too Short", f"> Give at least `{MIN_REASON}` characters explaining the report."),
                ephemeral=True,
            )
            return
        reason = reason[:MAX_REASON]

        last = last_report_at(ctx.guild.id, ctx.author.id, member.id)
        if last and int(time.time()) - last < COOLDOWN_SECONDS:
            await ctx.send(
                embed=error_embed(
                    "Too Soon",
                    f"> You already reported {member.mention} recently. Try again <t:{last + COOLDOWN_SECONDS}:R>.",
                ),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        log_channel = ctx.guild.get_channel(REPORT_LOG_CHANNEL_ID)
        if log_channel is None:
            await ctx.send(
                embed=error_embed(
                    "Reports Unavailable",
                    f"> The report log channel (`{REPORT_LOG_CHANNEL_ID}`) is missing. Tell an administrator.",
                ),
                ephemeral=True,
            )
            return

        report = create_report(ctx.guild.id, ctx.author.id, member.id, reason, ctx.channel.id)
        try:
            await log_channel.send(
                embed=report_embed(ctx.guild, report),
                view=report_view(ctx.guild.id, report["id"]),
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.Forbidden, discord.HTTPException):
            logging.warning("Unable to post report RP-%s in guild %s", report["id"], ctx.guild.id)
            await ctx.send(
                embed=error_embed("Reports Unavailable", "> I cannot post in the report log channel."),
                ephemeral=True,
            )
            return

        # Deleting the invocation keeps the reporter's name out of a public channel.
        try:
            await ctx.message.delete()
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            pass

        try:
            await ctx.author.send(
                embed=success_embed(
                    "Report Filed",
                    embed_description(
                        f"> **Report:** `RP-{report['id']}`",
                        (
                            f"> **Server:** {ctx.guild.name}\n"
                            f"> **Reported:** {member.mention} {user_tag(member)}\n"
                            f"> **Reason:** {reason}"
                        ),
                        "> The Office of The Chief will review this and may open a ticket with you.",
                    ),
                ),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await ctx.send(
            embed=success_embed(
                "Report Filed",
                f"> {ctx.author.mention}, your report was sent to the Office of The Chief as `RP-{report['id']}`.",
            ),
            allowed_mentions=NO_MENTIONS,
            delete_after=15,
        )

    @commands.command(name="reportlookup", help="Look a report up: -reportlookup RP-12")
    @commands.guild_only()
    async def reportlookup(self, ctx: commands.Context, reference: str):
        if not is_office_of_the_chief(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "> Only the Office of The Chief can look reports up."),
                ephemeral=True,
            )
            return

        digits = reference.strip().upper().removeprefix("RP-").strip("#")
        if not digits.isdigit():
            await ctx.send(embed=error_embed("Invalid Reference", "> Use a reference like `RP-12`."), ephemeral=True)
            return

        report = get_report(ctx.guild.id, int(digits))
        if report is None:
            await ctx.send(embed=error_embed("Unknown Report", f"> No report `RP-{digits}` exists."), ephemeral=True)
            return

        await ctx.send(embed=report_embed(ctx.guild, report), allowed_mentions=NO_MENTIONS)


async def setup(bot):
    await bot.add_cog(Reports(bot))
