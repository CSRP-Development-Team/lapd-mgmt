import discord
from discord.ext import commands
from discord import app_commands
import asyncio
import copy
import csv
import io
import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON, CHECK, CROSS,
    brand_footer, success_embed, error_embed, warning_embed, info_embed,
    embed_description, user_tag, generalised_interaction_check_failure,
)
from cogs.settings import get_permission_role_ids, get_permission_user_ids

APPLICATIONS_FILE = Path(__file__).resolve().parent.parent / "applications.json"
SUBMISSIONS_FILE = Path(__file__).resolve().parent.parent / "application_submissions.json"

NO_MENTIONS = discord.AllowedMentions.none()
PING_MENTIONS = discord.AllowedMentions(roles=True, users=True)

ANSWER_TIMEOUT = 900
SESSION_TIMEOUT = 3600

QUESTION_TYPES = {
    "text": "Short Text",
    "paragraph": "Paragraph",
    "choice": "Multiple Choice",
}

ON_LEAVE_ACTIONS = {
    "nothing": "Nothing",
    "deny": "Deny application",
}

MAX_QUESTIONS = 50
MAX_CHOICES = 25

DEFAULT_FORM = {
    "id": "",
    "name": "",
    "description": "",
    "enabled": False,
    "questions": [],
    "review_channel": None,
    "log_channel": None,
    "required_roles": [],
    "restricted_roles": [],
    "manager_roles": [],
    "ping_roles": [],
    "accept_add_roles": [],
    "accept_remove_roles": [],
    "deny_add_roles": [],
    "deny_remove_roles": [],
    "accept_message": (
        "Congratulations {user}, your application for **{application}** in **{server}** has been accepted!"
    ),
    "deny_message": (
        "Hello {user}, unfortunately your application for **{application}** in **{server}** has been denied."
    ),
    "submitted_message": (
        "Thank you {user}! Your application for **{application}** has been submitted and is now awaiting review."
    ),
    "cooldown": 0,
    "on_leave": "nothing",
    "max_pending": 1,
    "created_at": 0,
}

DEFAULT_PANEL = {
    "id": "",
    "name": "",
    "description": "",
    "channel": None,
    "forms": [],
    "style": "button",
    "image": None,
    "footer": None,
    "message_id": None,
    "message_channel_id": None,
    "created_at": 0,
}


# --- Storage ---------------------------------------------------------------

def _read_json(path: Path) -> dict:
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_json(path: Path, data: dict):
    with open(path, "w") as f:
        json.dump(data, f, indent=4)


def load_applications() -> dict:
    return _read_json(APPLICATIONS_FILE)


def save_applications(data: dict):
    _write_json(APPLICATIONS_FILE, data)


def load_submissions() -> dict:
    return _read_json(SUBMISSIONS_FILE)


def save_submissions(data: dict):
    _write_json(SUBMISSIONS_FILE, data)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    key = str(guild_id)
    bucket = data.setdefault(key, {})
    bucket.setdefault("forms", {})
    bucket.setdefault("panels", {})
    return bucket


def new_id() -> str:
    return secrets.token_hex(4)


def list_forms(guild_id: int) -> list[dict]:
    data = load_applications()
    bucket = _guild_bucket(data, guild_id)
    forms = []
    for form in bucket["forms"].values():
        merged = copy.deepcopy(DEFAULT_FORM)
        merged.update(form)
        forms.append(merged)
    forms.sort(key=lambda f: f.get("name", "").lower())
    return forms


def get_form(guild_id: int, form_id: str) -> Optional[dict]:
    data = load_applications()
    raw = _guild_bucket(data, guild_id)["forms"].get(form_id)
    if raw is None:
        return None
    merged = copy.deepcopy(DEFAULT_FORM)
    merged.update(raw)
    return merged


def find_form_by_name(guild_id: int, name: str) -> Optional[dict]:
    lowered = name.strip().lower()
    for form in list_forms(guild_id):
        if form["name"].lower() == lowered:
            return form
    return None


def save_form(guild_id: int, form: dict):
    data = load_applications()
    _guild_bucket(data, guild_id)["forms"][form["id"]] = form
    save_applications(data)


def delete_form(guild_id: int, form_id: str):
    data = load_applications()
    bucket = _guild_bucket(data, guild_id)
    bucket["forms"].pop(form_id, None)
    for panel in bucket["panels"].values():
        if form_id in panel.get("forms", []):
            panel["forms"] = [fid for fid in panel["forms"] if fid != form_id]
    save_applications(data)


def create_form(guild_id: int, name: str, description: str) -> dict:
    form = copy.deepcopy(DEFAULT_FORM)
    form["id"] = new_id()
    form["name"] = name
    form["description"] = description
    form["created_at"] = int(time.time())
    save_form(guild_id, form)
    return form


def list_panels(guild_id: int) -> list[dict]:
    data = load_applications()
    panels = []
    for panel in _guild_bucket(data, guild_id)["panels"].values():
        merged = copy.deepcopy(DEFAULT_PANEL)
        merged.update(panel)
        panels.append(merged)
    panels.sort(key=lambda p: p.get("name", "").lower())
    return panels


def get_panel(guild_id: int, panel_id: str) -> Optional[dict]:
    data = load_applications()
    raw = _guild_bucket(data, guild_id)["panels"].get(panel_id)
    if raw is None:
        return None
    merged = copy.deepcopy(DEFAULT_PANEL)
    merged.update(raw)
    return merged


def save_panel(guild_id: int, panel: dict):
    data = load_applications()
    _guild_bucket(data, guild_id)["panels"][panel["id"]] = panel
    save_applications(data)


def delete_panel(guild_id: int, panel_id: str):
    data = load_applications()
    _guild_bucket(data, guild_id)["panels"].pop(panel_id, None)
    save_applications(data)


def create_panel(guild_id: int, name: str, description: str) -> dict:
    panel = copy.deepcopy(DEFAULT_PANEL)
    panel["id"] = new_id()
    panel["name"] = name
    panel["description"] = description
    panel["created_at"] = int(time.time())
    save_panel(guild_id, panel)
    return panel


def save_submission(guild_id: int, submission: dict):
    data = load_submissions()
    data.setdefault(str(guild_id), {})[submission["id"]] = submission
    save_submissions(data)


def get_submission(guild_id: int, submission_id: str) -> Optional[dict]:
    return load_submissions().get(str(guild_id), {}).get(submission_id)


def list_submissions(
    guild_id: int,
    *,
    form_id: str | None = None,
    user_id: int | None = None,
    status: str | None = None,
) -> list[dict]:
    entries = list(load_submissions().get(str(guild_id), {}).values())
    if form_id is not None:
        entries = [e for e in entries if e.get("form_id") == form_id]
    if user_id is not None:
        entries = [e for e in entries if e.get("user_id") == user_id]
    if status is not None:
        entries = [e for e in entries if e.get("status") == status]
    entries.sort(key=lambda e: e.get("submitted_at", 0), reverse=True)
    return entries


# --- Formatting helpers ----------------------------------------------------

def format_message(template: str, **values) -> str:
    result = template or ""
    for key, value in values.items():
        result = result.replace("{" + key + "}", str(value))
    return result


def _display_channel(guild: discord.Guild, channel_id: int | None) -> str:
    if not channel_id:
        return "`Not set`"
    return f"<#{channel_id}>"


def _display_roles(guild: discord.Guild, role_ids: list[int]) -> str:
    if not role_ids:
        return "`Not set`"
    parts = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        parts.append(role.mention if role else f"`Deleted role ({role_id})`")
    return ", ".join(parts)


def _duration_text(seconds: int) -> str:
    if not seconds:
        return "`None`"
    units = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))
    remaining = int(seconds)
    parts = []
    for label, size in units:
        if remaining >= size:
            value, remaining = divmod(remaining, size)
            parts.append(f"{value}{label}")
    return "`" + " ".join(parts) + "`"


DURATION_PATTERN = re.compile(r"(\d+)\s*([smhdw]?)", re.IGNORECASE)
DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(value: str) -> Optional[int]:
    value = (value or "").strip().lower()
    if not value or value in {"0", "none", "off"}:
        return 0
    total = 0
    matched = False
    for amount, unit in DURATION_PATTERN.findall(value):
        matched = True
        total += int(amount) * DURATION_UNITS[unit]
    return total if matched else None


def truncate(value: str, limit: int) -> str:
    value = value or ""
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


# --- Permissions -----------------------------------------------------------

def can_manage_applications(member: discord.Member) -> bool:
    if member.guild_permissions.manage_guild:
        return True
    if member.id in set(get_permission_user_ids(member.guild.id, "applications")):
        return True
    role_ids = {role.id for role in member.roles}
    return bool(role_ids & set(get_permission_role_ids(member.guild.id, "applications")))


def can_review_form(member: discord.Member, form: dict) -> bool:
    manager_role_ids = {int(role_id) for role_id in form.get("manager_roles", [])}
    if manager_role_ids and {role.id for role in member.roles} & manager_role_ids:
        return True
    return can_manage_applications(member)


# --- Embed builders --------------------------------------------------------

def form_summary_embed(guild: discord.Guild, form: dict) -> discord.Embed:
    status = f"{CHECK} Enabled" if form.get("enabled") else f"{CROSS} Disabled"
    embed = discord.Embed(
        title=f"Application: {form['name']}",
        description=embed_description(
            form.get("description") or "*No description set.*",
            (
                f"> **Status:** {status}\n"
                f"> **Questions:** `{len(form.get('questions', []))}`\n"
                f"> **Review Channel:** {_display_channel(guild, form.get('review_channel'))}\n"
                f"> **Cooldown:** {_duration_text(form.get('cooldown', 0))}"
            ),
        ),
        color=BLANK_COLOR,
    )
    embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
    brand_footer(embed)
    return embed


def build_submission_content(form: dict, submission: dict) -> str:
    lines = []
    for index, entry in enumerate(submission.get("answers", []), start=1):
        lines.append(f"{index}. {entry['question']}\n{entry['answer'] or 'No response'}\n")
    return "\n".join(lines)


def build_submission_embed(
    guild: discord.Guild,
    form: dict,
    submission: dict,
    applicant: discord.abc.User | None,
) -> tuple[discord.Embed, Optional[discord.File]]:
    status = submission.get("status", "pending")
    status_text = {
        "pending": "Pending Review",
        "accepted": "Accepted",
        "denied": "Denied",
    }.get(status, status.title())

    applicant_id = submission["user_id"]
    applicant_text = user_tag(applicant) if applicant else f"`@unknown-user | {applicant_id}`"

    header = (
        f"> **Applicant:** <@{applicant_id}>\n"
        f"> **Account:** {applicant_text}\n"
        f"> **Application:** `{form['name']}`\n"
        f"> **Submitted:** <t:{submission.get('submitted_at', int(time.time()))}:f>\n"
        f"> **Status:** `{status_text}`\n"
        f"> **Reference ID:** `{submission['id']}`"
    )

    if status != "pending":
        reviewer_id = submission.get("reviewed_by")
        header += f"\n> **Reviewed By:** <@{reviewer_id}>" if reviewer_id else ""
        if submission.get("reviewed_at"):
            header += f"\n> **Reviewed:** <t:{submission['reviewed_at']}:f>"
        if submission.get("reason"):
            header += f"\n> **Reason:** {truncate(submission['reason'], 500)}"

    embed = discord.Embed(
        title="Application Submission",
        description=header,
        color=BLANK_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    if applicant:
        embed.set_thumbnail(url=applicant.display_avatar.url)
    brand_footer(embed)

    answers = submission.get("answers", [])
    attachment: Optional[discord.File] = None
    overflow = False
    used = len(header) + len(embed.title or "")

    for index, entry in enumerate(answers, start=1):
        if len(embed.fields) >= 20:
            overflow = True
            break
        name = truncate(f"{index}. {entry['question']}", 256)
        value = truncate(entry["answer"] or "*No response*", 1024)
        if used + len(name) + len(value) > 5500:
            overflow = True
            break
        embed.add_field(name=name, value=value, inline=False)
        used += len(name) + len(value)

    if overflow:
        embed.add_field(
            name="Full Responses",
            value="This application is too large to display in full. The complete responses are attached below.",
            inline=False,
        )
        buffer = io.BytesIO(build_submission_content(form, submission).encode("utf-8"))
        attachment = discord.File(buffer, filename=f"application-{submission['id']}.txt")

    return embed, attachment


# --- Review interactions ---------------------------------------------------

class ReviewReasonModal(discord.ui.Modal):
    reason = discord.ui.TextInput(
        label="Reason (optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Shown to the applicant in their DM.",
        required=False,
        max_length=1000,
    )

    def __init__(self, submission_id: str, action: str):
        super().__init__(title=f"{action.title()} Application")
        self.submission_id = submission_id
        self.action = action

    async def on_submit(self, interaction: discord.Interaction):
        await process_review(interaction, self.submission_id, self.action, self.reason.value.strip())


class ReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"appy:rev:(?P<action>accept|deny):(?P<sid>[a-f0-9]+)"):
    def __init__(self, action: str, submission_id: str, *, disabled: bool = False):
        self.action = action
        self.submission_id = submission_id
        super().__init__(
            discord.ui.Button(
                label="Accept" if action == "accept" else "Deny",
                style=discord.ButtonStyle.green if action == "accept" else discord.ButtonStyle.danger,
                custom_id=f"appy:rev:{action}:{submission_id}",
                disabled=disabled,
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["action"], match["sid"])

    async def callback(self, interaction: discord.Interaction):
        submission = get_submission(interaction.guild_id, self.submission_id)
        if submission is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Application", "This application no longer exists."),
                ephemeral=True,
            )
            return

        form = get_form(interaction.guild_id, submission["form_id"])
        if form is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Application", "The application form for this submission has been deleted."),
                ephemeral=True,
            )
            return

        if not can_review_form(interaction.user, form):
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Permitted",
                    "You do not have permission to review applications for this form.",
                ),
                ephemeral=True,
            )
            return

        if submission.get("status") != "pending":
            await interaction.response.send_message(
                embed=warning_embed(
                    "Already Reviewed",
                    f"This application was already **{submission['status']}**.",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(ReviewReasonModal(self.submission_id, self.action))


def review_view(submission_id: str, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ReviewButton("accept", submission_id, disabled=disabled))
    view.add_item(ReviewButton("deny", submission_id, disabled=disabled))
    return view


async def apply_review_roles(member: discord.Member, form: dict, action: str, reason: str) -> list[str]:
    warnings: list[str] = []
    add_ids = form.get(f"{action}_add_roles", [])
    remove_ids = form.get(f"{action}_remove_roles", [])

    guild = member.guild
    to_add = [guild.get_role(int(rid)) for rid in add_ids]
    to_remove = [guild.get_role(int(rid)) for rid in remove_ids]

    missing = [rid for rid, role in zip(add_ids + remove_ids, to_add + to_remove) if role is None]
    if missing:
        warnings.append("Some configured roles no longer exist: " + ", ".join(f"`{rid}`" for rid in missing))

    member_role_ids = {role.id for role in member.roles}
    to_add = [role for role in to_add if role is not None and role.id not in member_role_ids]
    to_remove = [role for role in to_remove if role is not None and role.id in member_role_ids]

    try:
        if to_add:
            await member.add_roles(*to_add, reason=reason)
        if to_remove:
            await member.remove_roles(*to_remove, reason=reason)
    except discord.Forbidden:
        warnings.append("I am missing permission to manage one or more of the configured roles.")
    except discord.HTTPException:
        warnings.append("Discord rejected the role update.")

    return warnings


async def finalise_submission(
    bot: commands.Bot,
    guild: discord.Guild,
    submission: dict,
    form: dict,
    action: str,
    *,
    reviewer: discord.Member | None,
    reason: str = "",
    notify: bool = True,
) -> list[str]:
    """Mark a submission accepted/denied, apply roles, DM the applicant, update the review message."""
    warnings: list[str] = []
    submission["status"] = "accepted" if action == "accept" else "denied"
    submission["reviewed_by"] = reviewer.id if reviewer else None
    submission["reviewed_at"] = int(time.time())
    submission["reason"] = reason
    save_submission(guild.id, submission)

    member = guild.get_member(submission["user_id"])
    if member is not None:
        audit_reason = f"Application {submission['status']} by {reviewer}" if reviewer else f"Application {submission['status']}"
        warnings.extend(await apply_review_roles(member, form, action, audit_reason[:512]))

    applicant = member or bot.get_user(submission["user_id"])
    if applicant is None and notify:
        try:
            applicant = await bot.fetch_user(submission["user_id"])
        except discord.HTTPException:
            applicant = None

    if notify and applicant is not None:
        template = form["accept_message"] if action == "accept" else form["deny_message"]
        description = format_message(
            template,
            user=applicant.display_name,
            user_mention=applicant.mention,
            user_id=applicant.id,
            server=guild.name,
            application=form["name"],
            reason=reason or "No reason provided",
            reviewer=reviewer.display_name if reviewer else "a reviewer",
        )
        dm_embed = discord.Embed(
            title="Application Accepted" if action == "accept" else "Application Denied",
            description=embed_description(
                description,
                f"> **Reason:** {truncate(reason, 500)}" if reason else "",
            ),
            color=BLANK_COLOR,
        )
        dm_embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
        brand_footer(dm_embed)
        try:
            await applicant.send(embed=dm_embed)
        except (discord.Forbidden, discord.HTTPException):
            warnings.append("The applicant has DMs closed, so they were not notified.")

    await update_review_message(bot, guild, submission, form, applicant)
    await post_review_log(bot, guild, submission, form, applicant, reviewer)
    return warnings


async def update_review_message(bot, guild, submission, form, applicant):
    channel_id = submission.get("channel_id")
    message_id = submission.get("message_id")
    if not channel_id or not message_id:
        return
    channel = bot.get_channel(channel_id)
    if channel is None:
        return
    try:
        message = await channel.fetch_message(message_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return

    embed, _ = build_submission_embed(guild, form, submission, applicant)
    try:
        await message.edit(embed=embed, view=review_view(submission["id"], disabled=True))
    except discord.HTTPException:
        pass


async def post_review_log(bot, guild, submission, form, applicant, reviewer):
    channel_id = form.get("log_channel")
    if not channel_id:
        return
    channel = bot.get_channel(channel_id)
    if channel is None:
        return

    embed = discord.Embed(
        title="Application Reviewed",
        description=embed_description(
            (
                f"> **Applicant:** <@{submission['user_id']}>\n"
                f"> **Application:** `{form['name']}`\n"
                f"> **Decision:** `{submission['status'].title()}`"
            ),
            (
                f"> **Reviewed By:** {user_tag(reviewer) if reviewer else '`Automatic`'}\n"
                f"> **Reference ID:** `{submission['id']}`\n"
                f"> **Date:** <t:{submission.get('reviewed_at', int(time.time()))}:f>"
            ),
            f"> **Reason:** {truncate(submission.get('reason', ''), 500)}" if submission.get("reason") else "",
        ),
        color=BLANK_COLOR,
        timestamp=discord.utils.utcnow(),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    if applicant:
        embed.set_thumbnail(url=applicant.display_avatar.url)
    brand_footer(embed)
    try:
        await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        pass


async def process_review(interaction: discord.Interaction, submission_id: str, action: str, reason: str):
    await interaction.response.defer(ephemeral=True)

    submission = get_submission(interaction.guild_id, submission_id)
    if submission is None or submission.get("status") != "pending":
        await interaction.followup.send(
            embed=warning_embed("Already Reviewed", "This application has already been handled."),
            ephemeral=True,
        )
        return

    form = get_form(interaction.guild_id, submission["form_id"])
    if form is None:
        await interaction.followup.send(
            embed=error_embed("Unknown Application", "The application form for this submission has been deleted."),
            ephemeral=True,
        )
        return

    warnings = await finalise_submission(
        interaction.client,
        interaction.guild,
        submission,
        form,
        action,
        reviewer=interaction.user,
        reason=reason,
    )

    verb = "accepted" if action == "accept" else "denied"
    embed = success_embed(
        f"Application {verb.title()}",
        f"<@{submission['user_id']}>'s application for **{form['name']}** has been {verb}.",
    )
    if warnings:
        embed.add_field(name="Warnings", value="\n".join(f"> {warning}" for warning in warnings), inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


# --- Application (apply) flow ----------------------------------------------

active_sessions: dict[int, "ApplicationSession"] = {}


class CancelApplicationView(discord.ui.View):
    def __init__(self, session: "ApplicationSession", *, timeout: float | None = ANSWER_TIMEOUT, cancel_row: int = 0):
        super().__init__(timeout=timeout)
        self.session = session
        cancel = discord.ui.Button(label="Cancel Application", style=discord.ButtonStyle.danger, row=cancel_row)
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.session.member.id:
            await generalised_interaction_check_failure(interaction)
            return False
        return True

    async def _cancel(self, interaction: discord.Interaction):
        self.session.cancelled = True
        await interaction.response.edit_message(view=None)
        self.stop()


class ChoiceAnswerView(CancelApplicationView):
    def __init__(self, session: "ApplicationSession", question: dict):
        super().__init__(session, cancel_row=1)
        self.value: Optional[str] = None

        options = [
            discord.SelectOption(label=truncate(choice, 100), value=str(index))
            for index, choice in enumerate(question.get("choices", [])[:MAX_CHOICES])
        ]
        select = discord.ui.Select(placeholder="Select an answer...", options=options, min_values=1, max_values=1, row=0)

        async def on_select(interaction: discord.Interaction):
            self.value = question["choices"][int(select.values[0])]
            await interaction.response.edit_message(view=None)
            self.stop()

        select.callback = on_select
        self.add_item(select)

        if not question.get("required", True):
            skip = discord.ui.Button(label="Skip", style=discord.ButtonStyle.secondary)

            async def on_skip(interaction: discord.Interaction):
                self.value = ""
                await interaction.response.edit_message(view=None)
                self.stop()

            skip.row = 1
            skip.callback = on_skip
            self.add_item(skip)


class ApplicationSession:
    """Runs an application interview in the applicant's DMs, one question at a time."""

    def __init__(self, bot: commands.Bot, guild: discord.Guild, member: discord.Member, form: dict):
        self.bot = bot
        self.guild = guild
        self.member = member
        self.form = form
        self.answers: list[dict] = []
        self.cancelled = False
        self.started_at = time.time()

    @property
    def dm_colour(self) -> int:
        return BLANK_COLOR

    def _question_embed(self, question: dict, index: int, total: int) -> discord.Embed:
        optional = "" if question.get("required", True) else " *(optional — reply `skip` to skip)*"
        embed = discord.Embed(
            title=f"Question {index}/{total}",
            description=embed_description(
                f"**{question['text']}**{optional}",
                "> Reply with your answer in this DM.\n> Reply with `cancel` at any time to cancel this application.",
            ),
            color=self.dm_colour,
        )
        embed.set_author(name=self.guild.name, icon_url=self.guild.icon.url if self.guild.icon else LAPD_ICON)
        brand_footer(embed)
        return embed

    async def _ask_text(self, dm: discord.DMChannel, question: dict, index: int, total: int) -> Optional[str]:
        view = CancelApplicationView(self)
        prompt = await dm.send(embed=self._question_embed(question, index, total), view=view)

        def check(message: discord.Message) -> bool:
            return (
                message.author.id == self.member.id
                and isinstance(message.channel, discord.DMChannel)
                and message.channel.id == dm.id
            )

        message_task = asyncio.create_task(self.bot.wait_for("message", check=check))
        view_task = asyncio.create_task(view.wait())
        done, pending = await asyncio.wait(
            {message_task, view_task},
            timeout=ANSWER_TIMEOUT,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()

        try:
            await prompt.edit(view=None)
        except discord.HTTPException:
            pass

        if not done:
            raise asyncio.TimeoutError

        if message_task not in done:
            return None

        message = message_task.result()
        content = (message.content or "").strip()

        if content.lower() == "cancel":
            self.cancelled = True
            return None

        if not content and message.attachments:
            content = "\n".join(attachment.url for attachment in message.attachments)

        if content.lower() == "skip" and not question.get("required", True):
            return ""

        while not content:
            await dm.send(
                embed=warning_embed("Empty Answer", "Your answer cannot be empty. Please reply with your answer."),
            )
            retry = await self.bot.wait_for("message", check=check, timeout=ANSWER_TIMEOUT)
            content = (retry.content or "").strip()
            if content.lower() == "cancel":
                self.cancelled = True
                return None
            if content.lower() == "skip" and not question.get("required", True):
                return ""

        return truncate(content, 1900)

    async def _ask_choice(self, dm: discord.DMChannel, question: dict, index: int, total: int) -> Optional[str]:
        view = ChoiceAnswerView(self, question)
        prompt = await dm.send(embed=self._question_embed(question, index, total), view=view)
        timed_out = await view.wait()
        try:
            await prompt.edit(view=None)
        except discord.HTTPException:
            pass
        if timed_out:
            raise asyncio.TimeoutError
        return view.value

    async def run(self, dm: discord.DMChannel):
        questions = self.form.get("questions", [])
        total = len(questions)

        intro = discord.Embed(
            title=f"Application: {self.form['name']}",
            description=embed_description(
                self.form.get("description") or "You are about to start an application.",
                (
                    f"> **Server:** {self.guild.name}\n"
                    f"> **Questions:** `{total}`\n"
                    f"> **Time per question:** `15 minutes`"
                ),
                "Reply with `cancel` at any point to cancel this application.",
            ),
            color=self.dm_colour,
        )
        intro.set_author(name=self.guild.name, icon_url=self.guild.icon.url if self.guild.icon else LAPD_ICON)
        brand_footer(intro)
        await dm.send(embed=intro)

        for index, question in enumerate(questions, start=1):
            if question.get("type") == "choice" and question.get("choices"):
                answer = await self._ask_choice(dm, question, index, total)
            else:
                answer = await self._ask_text(dm, question, index, total)

            if self.cancelled or answer is None:
                self.cancelled = True
                return None

            self.answers.append({"question": question["text"], "answer": answer})

        return self.answers


async def submit_application(
    bot: commands.Bot,
    guild: discord.Guild,
    member: discord.Member,
    form: dict,
    answers: list[dict],
    dm: discord.DMChannel,
):
    submission = {
        "id": new_id(),
        "form_id": form["id"],
        "form_name": form["name"],
        "user_id": member.id,
        "user_name": str(member),
        "answers": answers,
        "status": "pending",
        "submitted_at": int(time.time()),
        "reviewed_by": None,
        "reviewed_at": None,
        "reason": "",
        "channel_id": None,
        "message_id": None,
    }

    channel = bot.get_channel(form.get("review_channel")) if form.get("review_channel") else None
    if channel is None:
        await dm.send(
            embed=error_embed(
                "Invalid Application Logging Channel",
                "Your application could not be submitted because the review channel is misconfigured. "
                "Please contact a server administrator.",
            )
        )
        return None

    embed, attachment = build_submission_embed(guild, form, submission, member)
    ping_roles = form.get("ping_roles", [])
    content = " ".join(f"<@&{role_id}>" for role_id in ping_roles) if ping_roles else None

    try:
        kwargs = {"embed": embed, "view": review_view(submission["id"]), "allowed_mentions": PING_MENTIONS}
        if attachment is not None:
            kwargs["file"] = attachment
        message = await channel.send(content=content, **kwargs)
    except discord.Forbidden:
        await dm.send(
            embed=error_embed(
                "Invalid Permissions",
                "Your application could not be submitted because I cannot post in the review channel. "
                "Please contact a server administrator.",
            )
        )
        return None
    except discord.HTTPException:
        await dm.send(
            embed=error_embed(
                "Submission Failed",
                "Your application could not be submitted due to a Discord error. Please try again later.",
            )
        )
        return None

    submission["channel_id"] = channel.id
    submission["message_id"] = message.id
    save_submission(guild.id, submission)

    confirmation = discord.Embed(
        title="Application Submitted",
        description=embed_description(
            format_message(
                form["submitted_message"],
                user=member.display_name,
                user_mention=member.mention,
                user_id=member.id,
                server=guild.name,
                application=form["name"],
            ),
            f"> **Reference ID:** `{submission['id']}`\n> **Submitted:** <t:{submission['submitted_at']}:f>",
        ),
        color=BLANK_COLOR,
    )
    confirmation.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    brand_footer(confirmation)
    await dm.send(embed=confirmation)
    return submission


async def eligibility_error(member: discord.Member, form: dict) -> Optional[discord.Embed]:
    """Return an error embed if the member may not apply, otherwise None."""
    if not form.get("enabled"):
        return error_embed("Disabled Application", "This application is not currently accepting submissions.")

    if not form.get("questions"):
        return error_embed("Unknown Application", "This application has no questions configured yet.")

    if not form.get("review_channel"):
        return error_embed(
            "Invalid Application Logging Channel",
            "This application has no review channel configured. Please contact a server administrator.",
        )

    member_role_ids = {role.id for role in member.roles}

    restricted = {int(role_id) for role_id in form.get("restricted_roles", [])}
    if restricted & member_role_ids:
        return error_embed("Not Permitted", "You are not allowed to apply for this application.")

    required = {int(role_id) for role_id in form.get("required_roles", [])}
    if required and not (required & member_role_ids):
        return error_embed(
            "Missing Required Role",
            "You do not have the roles required to apply for this application.",
        )

    submissions = list_submissions(member.guild.id, form_id=form["id"], user_id=member.id)

    max_pending = form.get("max_pending", 1)
    if max_pending:
        pending = [entry for entry in submissions if entry.get("status") == "pending"]
        if len(pending) >= max_pending:
            return warning_embed(
                "Application Pending",
                "You already have an application awaiting review for this form.",
            )

    cooldown = form.get("cooldown", 0)
    if cooldown:
        reviewed = [entry for entry in submissions if entry.get("reviewed_at")]
        if reviewed:
            last = max(entry["reviewed_at"] for entry in reviewed)
            available_at = last + cooldown
            if available_at > time.time():
                return warning_embed(
                    "On Cooldown",
                    f"You cannot apply for this application again until <t:{int(available_at)}:R>.",
                )

    if member.id in active_sessions:
        return warning_embed(
            "Application In Progress",
            "You already have an application in progress. Check your DMs to continue it.",
        )

    return None


async def begin_application(bot: commands.Bot, guild: discord.Guild, member: discord.Member, form: dict, respond):
    """Validate eligibility then run the application interview in the member's DMs.

    ``respond`` is an async callable taking an embed, used to reply wherever the
    application was started from (slash command, prefix command, or panel).
    """
    problem = await eligibility_error(member, form)
    if problem is not None:
        await respond(problem)
        return

    try:
        dm = await member.create_dm()
        await dm.send(
            embed=info_embed(
                "Starting Application",
                f"You are applying for **{form['name']}** in **{guild.name}**.",
            )
        )
    except discord.Forbidden:
        await respond(
            error_embed(
                "Closed DMs",
                "I could not DM you. Enable **Direct Messages** for this server and try again.",
            )
        )
        return

    await respond(
        success_embed("Check Your DMs", f"Your application for **{form['name']}** has started in your DMs.")
    )

    session = ApplicationSession(bot, guild, member, form)
    active_sessions[member.id] = session

    async def runner():
        try:
            answers = await asyncio.wait_for(session.run(dm), timeout=SESSION_TIMEOUT)
        except asyncio.TimeoutError:
            try:
                await dm.send(
                    embed=warning_embed(
                        "Application Canceled",
                        "You took too long to respond, so this application was canceled. You can start again at any time.",
                    )
                )
            except discord.HTTPException:
                pass
            return
        except discord.HTTPException:
            return
        except Exception:
            logging.exception("Application session failed for %s", member.id)
            return
        finally:
            active_sessions.pop(member.id, None)

        if answers is None:
            try:
                await dm.send(
                    embed=info_embed("Application Canceled", "Your application has been canceled. Nothing was submitted.")
                )
            except discord.HTTPException:
                pass
            return

        current = get_form(guild.id, form["id"])
        if current is None or not current.get("enabled"):
            await dm.send(
                embed=error_embed(
                    "Disabled Application",
                    "This application was closed while you were completing it, so it could not be submitted.",
                )
            )
            return

        await submit_application(bot, guild, member, current, answers, dm)

    asyncio.create_task(runner())


async def start_application(interaction: discord.Interaction, form: dict):
    async def respond(embed: discord.Embed):
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    await begin_application(interaction.client, interaction.guild, interaction.user, form, respond)


class ApplySelectView(discord.ui.View):
    """Ephemeral picker shown by ``/apply`` when no application name is given."""

    def __init__(self, bot: commands.Bot, member: discord.Member, forms: list[dict]):
        super().__init__(timeout=120)
        self.bot = bot
        self.member = member

        select = discord.ui.Select(
            placeholder="Make a selection...",
            options=[
                discord.SelectOption(
                    label=truncate(form["name"], 100),
                    value=form["id"],
                    description=truncate(form.get("description") or "", 100) or None,
                )
                for form in forms[:MAX_CHOICES]
            ],
        )

        async def on_select(interaction: discord.Interaction):
            form = get_form(interaction.guild_id, select.values[0])
            if form is None:
                await interaction.response.send_message(
                    embed=error_embed("Unknown Application", "This application no longer exists."),
                    ephemeral=True,
                )
                return
            await start_application(interaction, form)

        select.callback = on_select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.member.id:
            await generalised_interaction_check_failure(interaction)
            return False
        return True


# --- Panels ----------------------------------------------------------------

class PanelApplyButton(discord.ui.DynamicItem[discord.ui.Button], template=r"appy:apply:(?P<fid>[a-f0-9]+)"):
    def __init__(self, form_id: str, label: str):
        self.form_id = form_id
        super().__init__(
            discord.ui.Button(
                label=truncate(label, 80),
                style=discord.ButtonStyle.primary,
                custom_id=f"appy:apply:{form_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["fid"], item.label or "Apply")

    async def callback(self, interaction: discord.Interaction):
        form = get_form(interaction.guild_id, self.form_id)
        if form is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Application", "This application no longer exists."),
                ephemeral=True,
            )
            return
        await start_application(interaction, form)


class PanelSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"appy:panel:(?P<pid>[a-f0-9]+)"):
    def __init__(self, panel_id: str, options: list[discord.SelectOption]):
        self.panel_id = panel_id
        super().__init__(
            discord.ui.Select(
                placeholder="Make a selection...",
                options=options,
                min_values=1,
                max_values=1,
                custom_id=f"appy:panel:{panel_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match: re.Match[str]):
        return cls(match["pid"], item.options)

    async def callback(self, interaction: discord.Interaction):
        form_id = self.item.values[0]
        form = get_form(interaction.guild_id, form_id)
        if form is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Application", "This application no longer exists."),
                ephemeral=True,
            )
            return
        await start_application(interaction, form)


def build_panel_view(guild: discord.Guild, panel: dict) -> Optional[discord.ui.View]:
    forms = [get_form(guild.id, form_id) for form_id in panel.get("forms", [])]
    forms = [form for form in forms if form is not None]
    if not forms:
        return None

    view = discord.ui.View(timeout=None)
    if panel.get("style") == "dropdown":
        options = [
            discord.SelectOption(
                label=truncate(form["name"], 100),
                value=form["id"],
                description=truncate(form.get("description") or "", 100) or None,
            )
            for form in forms[:MAX_CHOICES]
        ]
        view.add_item(PanelSelect(panel["id"], options))
    else:
        for form in forms[:25]:
            view.add_item(PanelApplyButton(form["id"], form["name"]))
    return view


def build_panel_embed(guild: discord.Guild, panel: dict) -> discord.Embed:
    forms = [get_form(guild.id, form_id) for form_id in panel.get("forms", [])]
    forms = [form for form in forms if form is not None]

    listing = "\n".join(
        f"> **{form['name']}** — {'`Open`' if form.get('enabled') else '`Closed`'}"
        for form in forms
    ) or "> No applications are attached to this panel."

    embed = discord.Embed(
        title=panel["name"],
        description=embed_description(
            panel.get("description") or "Select an application below to apply.",
            listing,
        ),
        color=BLANK_COLOR,
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    if panel.get("image"):
        embed.set_image(url=panel["image"])
    if panel.get("footer"):
        embed.set_footer(text=panel["footer"], icon_url=LAPD_ICON)
    else:
        brand_footer(embed)
    return embed


async def send_panel(bot: commands.Bot, guild: discord.Guild, panel: dict) -> tuple[bool, str]:
    channel = bot.get_channel(panel.get("channel")) if panel.get("channel") else None
    if channel is None:
        return False, "This panel has no valid channel configured."

    view = build_panel_view(guild, panel)
    if view is None:
        return False, "Attach at least one application to this panel before sending it."

    previous_message_id = panel.get("message_id")
    previous_channel_id = panel.get("message_channel_id") or panel.get("channel")

    embed = build_panel_embed(guild, panel)
    try:
        message = await channel.send(embed=embed, view=view)
    except discord.Forbidden:
        return False, f"I do not have permission to send messages in {channel.mention}."
    except discord.HTTPException:
        return False, "Discord rejected the panel message."

    if previous_message_id and previous_channel_id:
        old = bot.get_channel(previous_channel_id)
        if old is not None:
            try:
                previous = await old.fetch_message(previous_message_id)
                await previous.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    panel["message_id"] = message.id
    panel["message_channel_id"] = channel.id
    save_panel(guild.id, panel)
    return True, f"Panel sent to {channel.mention}."


# --- Management UI ---------------------------------------------------------

FORM_CHANNEL_SETTINGS = {
    "review_channel": "Review Channel",
    "log_channel": "Decision Log Channel",
}

FORM_ROLE_SETTINGS = {
    "required_roles": "Required Roles",
    "restricted_roles": "Restricted Roles",
    "manager_roles": "Application Managers",
    "ping_roles": "Submission Ping Roles",
    "accept_add_roles": "Roles Added On Accept",
    "accept_remove_roles": "Roles Removed On Accept",
    "deny_add_roles": "Roles Added On Deny",
    "deny_remove_roles": "Roles Removed On Deny",
}

FORM_ROLE_DESCRIPTIONS = {
    "required_roles": "Members must have one of these roles to apply.",
    "restricted_roles": "Members with any of these roles cannot apply.",
    "manager_roles": "These roles can accept and deny submissions for this application.",
    "ping_roles": "These roles are pinged when a new submission arrives.",
    "accept_add_roles": "These roles are given to the applicant when accepted.",
    "accept_remove_roles": "These roles are removed from the applicant when accepted.",
    "deny_add_roles": "These roles are given to the applicant when denied.",
    "deny_remove_roles": "These roles are removed from the applicant when denied.",
}

FORM_MESSAGE_SETTINGS = {
    "submitted_message": "Submitted Message",
    "accept_message": "Accepted Message",
    "deny_message": "Denied Message",
}

PLACEHOLDER_HELP = (
    "Available placeholders: `{user}`, `{user_mention}`, `{user_id}`, "
    "`{server}`, `{application}`, `{reason}`, `{reviewer}`"
)


def update_form_field(guild_id: int, form_id: str, key: str, value) -> Optional[dict]:
    form = get_form(guild_id, form_id)
    if form is None:
        return None
    form[key] = value
    save_form(guild_id, form)
    return form


class BaseAppView(discord.ui.View):
    def __init__(self, guild: discord.Guild, author: discord.Member, *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.guild = guild
        self.author = author

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await generalised_interaction_check_failure(interaction)
            return False
        return True

    def get_embed(self) -> discord.Embed:
        raise NotImplementedError


class BaseFormView(BaseAppView):
    def __init__(self, guild, author, form_id: str, *, timeout: float = 300):
        super().__init__(guild, author, timeout=timeout)
        self.form_id = form_id

    @property
    def form(self) -> Optional[dict]:
        return get_form(self.guild.id, self.form_id)


async def _render(interaction: discord.Interaction, view: BaseAppView):
    await interaction.response.edit_message(embed=view.get_embed(), view=view)


async def _render_deleted(interaction: discord.Interaction, guild, author):
    view = ApplicationsHomeView(guild, author)
    await interaction.response.edit_message(
        embed=error_embed("Unknown Application", "That application no longer exists."),
        view=view,
    )


class CreateFormModal(discord.ui.Modal, title="Create Application"):
    name = discord.ui.TextInput(label="Application name", max_length=80, placeholder="Police Officer Application")
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
        placeholder="Shown to applicants and on panels.",
    )

    def __init__(self, guild, author):
        super().__init__()
        self.guild = guild
        self.author = author

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        if find_form_by_name(self.guild.id, name):
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"An application named **{name}** already exists."),
                ephemeral=True,
            )
            return
        form = create_form(self.guild.id, name, self.description.value.strip())
        view = FormManageView(self.guild, self.author, form["id"])
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EditFormDetailsModal(discord.ui.Modal, title="Edit Application"):
    name = discord.ui.TextInput(label="Application name", max_length=80)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    def __init__(self, guild, author, form: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.form_id = form["id"]
        self.name.default = form["name"]
        self.description.default = form.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        existing = find_form_by_name(self.guild.id, name)
        if existing and existing["id"] != self.form_id:
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"An application named **{name}** already exists."),
                ephemeral=True,
            )
            return
        form = get_form(self.guild.id, self.form_id)
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        form["name"] = name
        form["description"] = self.description.value.strip()
        save_form(self.guild.id, form)
        view = FormGeneralView(self.guild, self.author, self.form_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class ApplicationsHomeView(BaseAppView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        forms = list_forms(guild.id)
        if forms:
            select = discord.ui.Select(
                placeholder="Select an application to manage...",
                options=[
                    discord.SelectOption(
                        label=truncate(form["name"], 100),
                        value=form["id"],
                        description=truncate(
                            f"{'Enabled' if form.get('enabled') else 'Disabled'} • "
                            f"{len(form.get('questions', []))} question(s)",
                            100,
                        ),
                    )
                    for form in forms[:MAX_CHOICES]
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                view = FormManageView(self.guild, self.author, select.values[0])
                if view.form is None:
                    await _render_deleted(interaction, self.guild, self.author)
                    return
                await _render(interaction, view)

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        forms = list_forms(self.guild.id)
        panels = list_panels(self.guild.id)
        if forms:
            lines = "\n".join(
                f"> **{form['name']}** — {CHECK if form.get('enabled') else CROSS} "
                f"`{len(form.get('questions', []))}` question(s)"
                for form in forms[:MAX_CHOICES]
            )
        else:
            lines = "> No applications have been created yet."

        embed = discord.Embed(
            title="Applications",
            description=embed_description(
                "Create application forms, configure their questions and settings, "
                "and post panels so members can apply.",
                lines,
                f"> **Panels:** `{len(panels)}`",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Create Application", style=discord.ButtonStyle.green, row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreateFormModal(self.guild, self.author))

    @discord.ui.button(label="Panels", style=discord.ButtonStyle.primary, row=1)
    async def panels_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelsHomeView(self.guild, self.author))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, ApplicationsHomeView(self.guild, self.author))


class FormManageView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")

        status = f"{CHECK} Enabled" if form.get("enabled") else f"{CROSS} Disabled"
        pending = len(list_submissions(self.guild.id, form_id=form["id"], status="pending"))
        embed = discord.Embed(
            title=f"Manage: {form['name']}",
            description=embed_description(
                form.get("description") or "*No description set.*",
                (
                    f"> **Status:** {status}\n"
                    f"> **Questions:** `{len(form.get('questions', []))}`\n"
                    f"> **Pending Submissions:** `{pending}`\n"
                    f"> **Review Channel:** {_display_channel(self.guild, form.get('review_channel'))}\n"
                    f"> **Cooldown:** {_duration_text(form.get('cooldown', 0))}\n"
                    f"> **On Applicant Leave:** `{ON_LEAVE_ACTIONS.get(form.get('on_leave', 'nothing'))}`"
                ),
                "Use the dropdown below to configure this application.",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Choose a category...",
        options=[
            discord.SelectOption(label="General", value="general", description="Name, description, enable/disable, delete"),
            discord.SelectOption(label="Questions", value="questions", description="Add, edit, reorder and remove questions"),
            discord.SelectOption(label="Channels", value="channels", description="Review channel and decision log channel"),
            discord.SelectOption(label="Roles", value="roles", description="Requirements, managers, pings and role rewards"),
            discord.SelectOption(label="Messages", value="messages", description="Submitted, accepted and denied messages"),
            discord.SelectOption(label="Advanced", value="advanced", description="Cooldown, pending limit, on-leave action"),
        ],
        row=0,
    )
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        if self.form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        mapping = {
            "general": FormGeneralView,
            "questions": QuestionsListView,
            "channels": FormChannelsView,
            "roles": FormRolesView,
            "messages": FormMessagesView,
            "advanced": FormAdvancedView,
        }
        view = mapping[select.values[0]](self.guild, self.author, self.form_id)
        await _render(interaction, view)

    @discord.ui.button(label="Back to Applications", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, ApplicationsHomeView(self.guild, self.author))


class FormGeneralView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        status = f"{CHECK} Enabled" if form.get("enabled") else f"{CROSS} Disabled"
        embed = discord.Embed(
            title="Configure: General",
            description=(
                f"> **Name:** {form['name']}\n"
                f"> **Description:** {form.get('description') or '`Not set`'}\n"
                f"> **Status:** {status}\n\n"
                "An application must be **enabled** before members can apply."
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(EditFormDetailsModal(self.guild, self.author, form))

    @discord.ui.button(label="Enable", style=discord.ButtonStyle.green, row=0)
    async def enable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        if not form.get("questions"):
            await interaction.response.send_message(
                embed=error_embed("No Questions", "Add at least one question before enabling this application."),
                ephemeral=True,
            )
            return
        if not form.get("review_channel"):
            await interaction.response.send_message(
                embed=error_embed("No Review Channel", "Set a review channel before enabling this application."),
                ephemeral=True,
            )
            return
        update_form_field(self.guild.id, self.form_id, "enabled", True)
        await _render(interaction, FormGeneralView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.danger, row=0)
    async def disable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_form_field(self.guild.id, self.form_id, "enabled", False)
        await _render(interaction, FormGeneralView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Delete Application", style=discord.ButtonStyle.danger, row=1)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        view = ConfirmDeleteFormView(self.guild, self.author, self.form_id)
        await _render(interaction, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


class ConfirmDeleteFormView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        name = form["name"] if form else "this application"
        return warning_embed(
            "Confirm Deletion",
            f"Are you sure you want to permanently delete **{name}**?\n"
            "Its questions and settings will be removed, and it will be detached from any panels. "
            "Existing submissions are kept for records.",
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        delete_form(self.guild.id, self.form_id)
        await _render(interaction, ApplicationsHomeView(self.guild, self.author))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormGeneralView(self.guild, self.author, self.form_id))


class QuestionModal(discord.ui.Modal):
    text = discord.ui.TextInput(
        label="Question",
        style=discord.TextStyle.paragraph,
        max_length=300,
        placeholder="Why do you want to join the department?",
    )
    kind = discord.ui.TextInput(
        label="Type (text / paragraph / choice)",
        max_length=20,
        default="paragraph",
    )
    required = discord.ui.TextInput(label="Required? (yes / no)", max_length=5, default="yes")
    choices = discord.ui.TextInput(
        label="Choices (one per line, choice type only)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
    )

    def __init__(self, guild, author, form_id: str, index: Optional[int] = None, question: Optional[dict] = None):
        super().__init__(title="Edit Question" if question else "Add Question")
        self.guild = guild
        self.author = author
        self.form_id = form_id
        self.index = index
        if question:
            self.text.default = question["text"]
            self.kind.default = question.get("type", "paragraph")
            self.required.default = "yes" if question.get("required", True) else "no"
            self.choices.default = "\n".join(question.get("choices", []))

    async def on_submit(self, interaction: discord.Interaction):
        kind = self.kind.value.strip().lower()
        aliases = {
            "short": "text", "short text": "text", "text": "text",
            "long": "paragraph", "paragraph": "paragraph",
            "choice": "choice", "multiple choice": "choice", "select": "choice",
        }
        kind = aliases.get(kind)
        if kind is None:
            await interaction.response.send_message(
                embed=error_embed("Invalid Type", "Type must be one of `text`, `paragraph`, or `choice`."),
                ephemeral=True,
            )
            return

        choices = [line.strip() for line in self.choices.value.splitlines() if line.strip()][:MAX_CHOICES]
        if kind == "choice" and len(choices) < 2:
            await interaction.response.send_message(
                embed=error_embed("Missing Choices", "Multiple choice questions need at least two choices."),
                ephemeral=True,
            )
            return

        form = get_form(self.guild.id, self.form_id)
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        question = {
            "id": new_id(),
            "text": self.text.value.strip(),
            "type": kind,
            "required": self.required.value.strip().lower() not in {"no", "false", "n", "0", "optional"},
            "choices": choices if kind == "choice" else [],
        }

        questions = form.get("questions", [])
        if self.index is None:
            if len(questions) >= MAX_QUESTIONS:
                await interaction.response.send_message(
                    embed=error_embed("Limit Reached", f"An application can have at most {MAX_QUESTIONS} questions."),
                    ephemeral=True,
                )
                return
            questions.append(question)
        elif 0 <= self.index < len(questions):
            question["id"] = questions[self.index].get("id", question["id"])
            questions[self.index] = question
        else:
            await interaction.response.send_message(
                embed=error_embed("Unknown Question", "That question was removed while you were editing it."),
                ephemeral=True,
            )
            return

        form["questions"] = questions
        save_form(self.guild.id, form)

        view = QuestionsListView(self.guild, self.author, self.form_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class QuestionsListView(BaseFormView):
    def __init__(self, guild, author, form_id):
        super().__init__(guild, author, form_id)
        form = self.form
        questions = form.get("questions", []) if form else []
        if questions:
            select = discord.ui.Select(
                placeholder="Select a question to edit...",
                options=[
                    discord.SelectOption(
                        label=truncate(f"{index + 1}. {question['text']}", 100),
                        value=str(index),
                        description=truncate(
                            f"{QUESTION_TYPES.get(question.get('type', 'paragraph'))} • "
                            f"{'Required' if question.get('required', True) else 'Optional'}",
                            100,
                        ),
                    )
                    for index, question in enumerate(questions[:MAX_CHOICES])
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                view = QuestionEditView(self.guild, self.author, self.form_id, int(select.values[0]))
                await _render(interaction, view)

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        questions = form.get("questions", [])
        if questions:
            lines = "\n".join(
                f"> `{index + 1}.` {truncate(question['text'], 120)}\n"
                f"> ⤷ *{QUESTION_TYPES.get(question.get('type', 'paragraph'))}"
                f"{'' if question.get('required', True) else ' • optional'}*"
                for index, question in enumerate(questions)
            )
        else:
            lines = "> No questions have been added yet."
        embed = discord.Embed(
            title="Configure: Questions",
            description=embed_description(
                "Applicants are asked these questions one at a time in their DMs.",
                truncate(lines, 3500),
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Add Question", style=discord.ButtonStyle.green, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(QuestionModal(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


class QuestionEditView(BaseFormView):
    def __init__(self, guild, author, form_id, index: int):
        super().__init__(guild, author, form_id)
        self.index = index

    def _question(self) -> Optional[dict]:
        form = self.form
        if form is None:
            return None
        questions = form.get("questions", [])
        if 0 <= self.index < len(questions):
            return questions[self.index]
        return None

    def get_embed(self) -> discord.Embed:
        question = self._question()
        if question is None:
            return error_embed("Unknown Question", "That question no longer exists.")
        choices = "\n".join(f"> `{index + 1}.` {choice}" for index, choice in enumerate(question.get("choices", [])))
        embed = discord.Embed(
            title=f"Question {self.index + 1}",
            description=embed_description(
                f"**{question['text']}**",
                (
                    f"> **Type:** `{QUESTION_TYPES.get(question.get('type', 'paragraph'))}`\n"
                    f"> **Required:** {CHECK if question.get('required', True) else CROSS}"
                ),
                f"**Choices**\n{choices}" if choices else "",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    def _move(self, offset: int) -> bool:
        form = self.form
        if form is None:
            return False
        questions = form.get("questions", [])
        target = self.index + offset
        if not (0 <= target < len(questions)) or not (0 <= self.index < len(questions)):
            return False
        questions[self.index], questions[target] = questions[target], questions[self.index]
        form["questions"] = questions
        save_form(self.guild.id, form)
        self.index = target
        return True

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        question = self._question()
        if question is None:
            await _render(interaction, QuestionsListView(self.guild, self.author, self.form_id))
            return
        await interaction.response.send_modal(
            QuestionModal(self.guild, self.author, self.form_id, self.index, question)
        )

    @discord.ui.button(label="Move Up", style=discord.ButtonStyle.secondary, row=0)
    async def up_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self._move(-1)
        await _render(interaction, self)

    @discord.ui.button(label="Move Down", style=discord.ButtonStyle.secondary, row=0)
    async def down_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self._move(1)
        await _render(interaction, self)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, row=1)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is not None:
            questions = form.get("questions", [])
            if 0 <= self.index < len(questions):
                questions.pop(self.index)
                form["questions"] = questions
                save_form(self.guild.id, form)
        await _render(interaction, QuestionsListView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, QuestionsListView(self.guild, self.author, self.form_id))


class FormChannelsView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        lines = "\n".join(
            f"> **{label}:** {_display_channel(self.guild, form.get(key))}"
            for key, label in FORM_CHANNEL_SETTINGS.items()
        )
        embed = discord.Embed(
            title="Configure: Channels",
            description=embed_description(
                "Submissions are posted in the **review channel** where staff accept or deny them. "
                "The **decision log channel** receives a record of every accept and deny.",
                lines,
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a channel to configure...",
        options=[discord.SelectOption(label=label, value=key) for key, label in FORM_CHANNEL_SETTINGS.items()],
        row=0,
    )
    async def channel_setting_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        view = AppChannelConfigView(self.guild, self.author, self.form_id, key, FORM_CHANNEL_SETTINGS[key])
        await _render(interaction, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


class AppChannelConfigView(BaseFormView):
    def __init__(self, guild, author, form_id, setting_key, label):
        super().__init__(guild, author, form_id, timeout=180)
        self.setting_key = setting_key
        self.label = label
        form = self.form
        self.selected_channel = form.get(setting_key) if form else None

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Configure: {self.label}",
            description=f"Current: {_display_channel(self.guild, self.selected_channel)}\n\nSelect a channel below, then press **Save**.",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select a channel...", channel_types=[discord.ChannelType.text], row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.selected_channel = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.selected_channel is None:
            await interaction.response.send_message(
                embed=error_embed("No Channel", "Select a channel first."), ephemeral=True
            )
            return
        update_form_field(self.guild.id, self.form_id, self.setting_key, self.selected_channel)
        await _render(interaction, FormChannelsView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_form_field(self.guild.id, self.form_id, self.setting_key, None)
        if self.setting_key == "review_channel":
            update_form_field(self.guild.id, self.form_id, "enabled", False)
        await _render(interaction, FormChannelsView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormChannelsView(self.guild, self.author, self.form_id))


class FormRolesView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        lines = "\n".join(
            f"> **{label}:** {truncate(_display_roles(self.guild, form.get(key, [])), 200)}"
            for key, label in FORM_ROLE_SETTINGS.items()
        )
        embed = discord.Embed(
            title="Configure: Roles",
            description=embed_description("Select a role setting to configure.", lines),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a role setting...",
        options=[
            discord.SelectOption(label=label, value=key, description=truncate(FORM_ROLE_DESCRIPTIONS[key], 100))
            for key, label in FORM_ROLE_SETTINGS.items()
        ],
        row=0,
    )
    async def role_setting_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        view = AppRoleConfigView(self.guild, self.author, self.form_id, key, FORM_ROLE_SETTINGS[key])
        await _render(interaction, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


class AppRoleConfigView(BaseFormView):
    def __init__(self, guild, author, form_id, setting_key, label):
        super().__init__(guild, author, form_id, timeout=180)
        self.setting_key = setting_key
        self.label = label
        form = self.form
        self.selected_roles = list(form.get(setting_key, [])) if form else []

        current = [guild.get_role(int(role_id)) for role_id in self.selected_roles]
        current = [role for role in current if role is not None][:25]
        for child in self.children:
            if isinstance(child, discord.ui.RoleSelect):
                child.default_values = current
                break

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Configure: {self.label}",
            description=embed_description(
                FORM_ROLE_DESCRIPTIONS.get(self.setting_key, "Select the roles below."),
                f"> **Current:** {truncate(_display_roles(self.guild, self.selected_roles), 500)}",
                "Select roles below, then press **Save**.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select roles...", min_values=0, max_values=25, row=0)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_roles = [role.id for role in select.values]
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_form_field(self.guild.id, self.form_id, self.setting_key, self.selected_roles)
        await _render(interaction, FormRolesView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_form_field(self.guild.id, self.form_id, self.setting_key, [])
        await _render(interaction, FormRolesView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormRolesView(self.guild, self.author, self.form_id))


class MessageModal(discord.ui.Modal):
    message = discord.ui.TextInput(
        label="Message",
        style=discord.TextStyle.paragraph,
        max_length=1500,
    )

    def __init__(self, guild, author, form_id, setting_key, label, current):
        super().__init__(title=truncate(f"Edit: {label}", 45))
        self.guild = guild
        self.author = author
        self.form_id = form_id
        self.setting_key = setting_key
        self.message.default = current

    async def on_submit(self, interaction: discord.Interaction):
        if update_form_field(self.guild.id, self.form_id, self.setting_key, self.message.value.strip()) is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        view = FormMessagesView(self.guild, self.author, self.form_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class FormMessagesView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        lines = "\n".join(
            f"> **{label}:**\n> {truncate(form.get(key) or 'Not set', 300)}"
            for key, label in FORM_MESSAGE_SETTINGS.items()
        )
        embed = discord.Embed(
            title="Configure: Messages",
            description=embed_description(
                "These messages are DMed to the applicant when they submit, are accepted, or are denied.",
                lines,
                PLACEHOLDER_HELP,
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a message to edit...",
        options=[discord.SelectOption(label=label, value=key) for key, label in FORM_MESSAGE_SETTINGS.items()],
        row=0,
    )
    async def message_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(
            MessageModal(self.guild, self.author, self.form_id, key, FORM_MESSAGE_SETTINGS[key], form.get(key) or "")
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


class CooldownModal(discord.ui.Modal, title="Set Reapplication Cooldown"):
    duration = discord.ui.TextInput(
        label="Cooldown (e.g. 7d, 12h, 30m, 0)",
        max_length=20,
        placeholder="0 for no cooldown",
    )

    def __init__(self, guild, author, form_id, current: int):
        super().__init__()
        self.guild = guild
        self.author = author
        self.form_id = form_id
        self.duration.default = str(current)

    async def on_submit(self, interaction: discord.Interaction):
        seconds = parse_duration(self.duration.value)
        if seconds is None:
            await interaction.response.send_message(
                embed=error_embed("Invalid Duration", "Use a duration like `7d`, `12h`, `30m`, or `0`."),
                ephemeral=True,
            )
            return
        update_form_field(self.guild.id, self.form_id, "cooldown", seconds)
        view = FormAdvancedView(self.guild, self.author, self.form_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class MaxPendingModal(discord.ui.Modal, title="Set Pending Limit"):
    limit = discord.ui.TextInput(
        label="Max pending applications per member",
        max_length=3,
        placeholder="0 for unlimited",
    )

    def __init__(self, guild, author, form_id, current: int):
        super().__init__()
        self.guild = guild
        self.author = author
        self.form_id = form_id
        self.limit.default = str(current)

    async def on_submit(self, interaction: discord.Interaction):
        value = self.limit.value.strip()
        if not value.isdigit():
            await interaction.response.send_message(
                embed=error_embed("Invalid Number", "Enter a whole number, or `0` for unlimited."),
                ephemeral=True,
            )
            return
        update_form_field(self.guild.id, self.form_id, "max_pending", int(value))
        view = FormAdvancedView(self.guild, self.author, self.form_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class FormAdvancedView(BaseFormView):
    def get_embed(self) -> discord.Embed:
        form = self.form
        if form is None:
            return error_embed("Unknown Application", "That application no longer exists.")
        max_pending = form.get("max_pending", 1)
        embed = discord.Embed(
            title="Configure: Advanced",
            description=(
                f"> **Reapplication Cooldown:** {_duration_text(form.get('cooldown', 0))}\n"
                f"> **Pending Limit:** `{max_pending or 'Unlimited'}`\n"
                f"> **On Applicant Leave:** `{ON_LEAVE_ACTIONS.get(form.get('on_leave', 'nothing'))}`\n\n"
                "The cooldown starts when a member's application is reviewed. "
                "The pending limit caps how many unreviewed applications a member may have at once."
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Action when an applicant leaves the server...",
        options=[discord.SelectOption(label=label, value=key) for key, label in ON_LEAVE_ACTIONS.items()],
        row=0,
    )
    async def on_leave_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        update_form_field(self.guild.id, self.form_id, "on_leave", select.values[0])
        await _render(interaction, FormAdvancedView(self.guild, self.author, self.form_id))

    @discord.ui.button(label="Set Cooldown", style=discord.ButtonStyle.primary, row=1)
    async def cooldown_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(
            CooldownModal(self.guild, self.author, self.form_id, form.get("cooldown", 0))
        )

    @discord.ui.button(label="Set Pending Limit", style=discord.ButtonStyle.primary, row=1)
    async def pending_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        form = self.form
        if form is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(
            MaxPendingModal(self.guild, self.author, self.form_id, form.get("max_pending", 1))
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, FormManageView(self.guild, self.author, self.form_id))


# --- Panel management UI ---------------------------------------------------

class CreatePanelModal(discord.ui.Modal, title="Create Panel"):
    name = discord.ui.TextInput(label="Panel name", max_length=80, placeholder="LAPD Applications")
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1000,
        placeholder="Shown above the application list.",
    )

    def __init__(self, guild, author):
        super().__init__()
        self.guild = guild
        self.author = author

    async def on_submit(self, interaction: discord.Interaction):
        panel = create_panel(self.guild.id, self.name.value.strip(), self.description.value.strip())
        view = PanelManageView(self.guild, self.author, panel["id"])
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EditPanelModal(discord.ui.Modal, title="Edit Panel"):
    name = discord.ui.TextInput(label="Panel name", max_length=80)
    description = discord.ui.TextInput(label="Description", style=discord.TextStyle.paragraph, required=False, max_length=1000)
    image = discord.ui.TextInput(label="Image URL", required=False, max_length=400)
    footer = discord.ui.TextInput(label="Footer text", required=False, max_length=100)

    def __init__(self, guild, author, panel: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.panel_id = panel["id"]
        self.name.default = panel["name"]
        self.description.default = panel.get("description") or ""
        self.image.default = panel.get("image") or ""
        self.footer.default = panel.get("footer") or ""

    async def on_submit(self, interaction: discord.Interaction):
        panel = get_panel(self.guild.id, self.panel_id)
        if panel is None:
            await _render(interaction, PanelsHomeView(self.guild, self.author))
            return
        image = self.image.value.strip()
        if image and not image.lower().startswith(("http://", "https://")):
            await interaction.response.send_message(
                embed=error_embed("Invalid Image", "The image URL must start with `http://` or `https://`."),
                ephemeral=True,
            )
            return
        panel["name"] = self.name.value.strip()
        panel["description"] = self.description.value.strip()
        panel["image"] = image or None
        panel["footer"] = self.footer.value.strip() or None
        save_panel(self.guild.id, panel)
        view = PanelManageView(self.guild, self.author, self.panel_id)
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class PanelsHomeView(BaseAppView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        panels = list_panels(guild.id)
        if panels:
            select = discord.ui.Select(
                placeholder="Select a panel to manage...",
                options=[
                    discord.SelectOption(
                        label=truncate(panel["name"], 100),
                        value=panel["id"],
                        description=truncate(f"{len(panel.get('forms', []))} application(s)", 100),
                    )
                    for panel in panels[:MAX_CHOICES]
                ],
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                await _render(interaction, PanelManageView(self.guild, self.author, select.values[0]))

            select.callback = on_select
            self.add_item(select)

    def get_embed(self) -> discord.Embed:
        panels = list_panels(self.guild.id)
        if panels:
            lines = "\n".join(
                f"> **{panel['name']}** — {_display_channel(self.guild, panel.get('channel'))} "
                f"• `{len(panel.get('forms', []))}` application(s)"
                for panel in panels
            )
        else:
            lines = "> No panels have been created yet."
        embed = discord.Embed(
            title="Application Panels",
            description=embed_description(
                "A panel is a message members can use to pick an application and apply, "
                "without needing the `/apply` command.",
                lines,
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Create Panel", style=discord.ButtonStyle.green, row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatePanelModal(self.guild, self.author))

    @discord.ui.button(label="Back to Applications", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, ApplicationsHomeView(self.guild, self.author))


class PanelManageView(BaseAppView):
    def __init__(self, guild, author, panel_id: str):
        super().__init__(guild, author)
        self.panel_id = panel_id
        panel = self.panel
        forms = list_forms(guild.id)
        if panel is not None and forms:
            attached = set(panel.get("forms", []))
            options = [
                discord.SelectOption(
                    label=truncate(form["name"], 100),
                    value=form["id"],
                    default=form["id"] in attached,
                )
                for form in forms[:MAX_CHOICES]
            ]
            select = discord.ui.Select(
                placeholder="Select the applications shown on this panel...",
                options=options,
                min_values=0,
                max_values=len(options),
                row=0,
            )

            async def on_select(interaction: discord.Interaction):
                current = self.panel
                if current is None:
                    await _render(interaction, PanelsHomeView(self.guild, self.author))
                    return
                current["forms"] = list(select.values)
                save_panel(self.guild.id, current)
                await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))

            select.callback = on_select
            self.add_item(select)

    @property
    def panel(self) -> Optional[dict]:
        return get_panel(self.guild.id, self.panel_id)

    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That panel no longer exists.")
        forms = [get_form(self.guild.id, form_id) for form_id in panel.get("forms", [])]
        forms = [form for form in forms if form is not None]
        attached = "\n".join(
            f"> {CHECK if form.get('enabled') else CROSS} **{form['name']}**" for form in forms
        ) or "> No applications attached."

        embed = discord.Embed(
            title=f"Panel: {panel['name']}",
            description=embed_description(
                panel.get("description") or "*No description set.*",
                (
                    f"> **Channel:** {_display_channel(self.guild, panel.get('channel'))}\n"
                    f"> **Style:** `{'Dropdown' if panel.get('style') == 'dropdown' else 'Buttons'}`\n"
                    f"> **Posted:** {'`Yes`' if panel.get('message_id') else '`No`'}"
                ),
                f"**Applications**\n{attached}",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render(interaction, PanelsHomeView(self.guild, self.author))
            return
        await interaction.response.send_modal(EditPanelModal(self.guild, self.author, panel))

    @discord.ui.button(label="Set Channel", style=discord.ButtonStyle.primary, row=1)
    async def channel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelChannelView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Toggle Style", style=discord.ButtonStyle.secondary, row=1)
    async def style_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render(interaction, PanelsHomeView(self.guild, self.author))
            return
        panel["style"] = "dropdown" if panel.get("style") != "dropdown" else "button"
        save_panel(self.guild.id, panel)
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Send Panel", style=discord.ButtonStyle.green, row=2)
    async def send_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render(interaction, PanelsHomeView(self.guild, self.author))
            return
        ok, message = await send_panel(interaction.client, self.guild, panel)
        await interaction.response.send_message(
            embed=success_embed("Panel Sent", message) if ok else error_embed("Panel Not Sent", message),
            ephemeral=True,
        )

    @discord.ui.button(label="Delete Panel", style=discord.ButtonStyle.danger, row=2)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        delete_panel(self.guild.id, self.panel_id)
        await _render(interaction, PanelsHomeView(self.guild, self.author))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelsHomeView(self.guild, self.author))


class PanelChannelView(BaseAppView):
    def __init__(self, guild, author, panel_id: str):
        super().__init__(guild, author, timeout=180)
        self.panel_id = panel_id
        panel = get_panel(guild.id, panel_id)
        self.selected_channel = panel.get("channel") if panel else None

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title="Configure: Panel Channel",
            description=(
                f"Current: {_display_channel(self.guild, self.selected_channel)}\n\n"
                "Select the channel the panel should be posted in, then press **Save**."
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select a channel...", channel_types=[discord.ChannelType.text], row=0)
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.selected_channel = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = get_panel(self.guild.id, self.panel_id)
        if panel is None:
            await _render(interaction, PanelsHomeView(self.guild, self.author))
            return
        if self.selected_channel is None:
            await interaction.response.send_message(
                embed=error_embed("No Channel", "Select a channel first."), ephemeral=True
            )
            return
        panel["channel"] = self.selected_channel
        save_panel(self.guild.id, panel)
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))


# --- Cog -------------------------------------------------------------------

class Applications(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(PanelApplyButton, PanelSelect, ReviewButton)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(PanelApplyButton, PanelSelect, ReviewButton)

    @commands.command(name="apply", help="Apply for an application.")
    @commands.guild_only()
    async def apply(self, ctx: commands.Context, *, application: Optional[str] = None):
        forms = [form for form in list_forms(ctx.guild.id) if form.get("enabled")]
        if not forms:
            await ctx.send(
                embed=error_embed("No Applications", "This server has no applications open right now."),
                ephemeral=True,
            )
            return

        if application is None:
            view = ApplySelectView(self.bot, ctx.author, forms)
            embed = info_embed(
                "Apply",
                "Select the application you would like to apply for.",
            )
            await ctx.send(embed=embed, view=view, ephemeral=True)
            return

        form = find_form_by_name(ctx.guild.id, application)
        if form is None:
            await ctx.send(
                embed=error_embed("Unknown Application", f"No application named **{application}** exists."),
                ephemeral=True,
            )
            return

        async def respond(embed: discord.Embed):
            await ctx.send(embed=embed, ephemeral=True)

        await begin_application(self.bot, ctx.guild, ctx.author, form, respond)

    @commands.hybrid_command(name="applications", description="Create and manage application forms and panels.")
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def applications(self, ctx: commands.Context):
        if not can_manage_applications(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "You do not have permission to manage applications."),
                ephemeral=True,
            )
            return
        view = ApplicationsHomeView(ctx.guild, ctx.author)
        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=NO_MENTIONS)

    @commands.command(name="export_applications", help="Export application submissions to CSV.")
    @commands.guild_only()
    async def export_applications(
        self,
        ctx: commands.Context,
        application: Optional[str] = None,
        status: Optional[str] = "all",
    ):
        if not can_manage_applications(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "You do not have permission to export applications."),
                ephemeral=True,
            )
            return

        form = None
        if application:
            form = find_form_by_name(ctx.guild.id, application)
            if form is None:
                await ctx.send(
                    embed=error_embed("Unknown Application", f"No application named **{application}** exists."),
                    ephemeral=True,
                )
                return

        submissions = list_submissions(
            ctx.guild.id,
            form_id=form["id"] if form else None,
            status=None if status in (None, "all") else status,
        )
        if not submissions:
            await ctx.send(
                embed=warning_embed("Nothing To Export", "No submissions matched that query."),
                ephemeral=True,
            )
            return

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        max_answers = max(len(entry.get("answers", [])) for entry in submissions)
        header = [
            "reference_id", "application", "user_id", "user_name", "status",
            "submitted_at", "reviewed_by", "reviewed_at", "reason",
        ]
        for index in range(max_answers):
            header.extend([f"question_{index + 1}", f"answer_{index + 1}"])
        writer.writerow(header)

        for entry in submissions:
            row = [
                entry.get("id", ""),
                entry.get("form_name", ""),
                entry.get("user_id", ""),
                entry.get("user_name", ""),
                entry.get("status", ""),
                entry.get("submitted_at", ""),
                entry.get("reviewed_by") or "",
                entry.get("reviewed_at") or "",
                entry.get("reason", ""),
            ]
            answers = entry.get("answers", [])
            for index in range(max_answers):
                if index < len(answers):
                    row.extend([answers[index].get("question", ""), answers[index].get("answer", "")])
                else:
                    row.extend(["", ""])
            writer.writerow(row)

        data = io.BytesIO(buffer.getvalue().encode("utf-8-sig"))
        filename = f"applications-{form['name'] if form else 'all'}-{int(time.time())}.csv".replace(" ", "-").lower()
        await ctx.send(
            embed=success_embed("Export Ready", f"Exported `{len(submissions)}` submission(s)."),
            file=discord.File(data, filename=filename),
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        pending = list_submissions(member.guild.id, user_id=member.id, status="pending")
        if not pending:
            return

        for submission in pending:
            form = get_form(member.guild.id, submission["form_id"])
            if form is None or form.get("on_leave") != "deny":
                continue
            try:
                await finalise_submission(
                    self.bot,
                    member.guild,
                    submission,
                    form,
                    "deny",
                    reviewer=None,
                    reason="The applicant left the server.",
                    notify=False,
                )
            except Exception:
                logging.exception("Failed to auto-deny application %s", submission["id"])


async def setup(bot):
    await bot.add_cog(Applications(bot))
