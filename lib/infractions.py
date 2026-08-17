"""Infractions, and the appeal flow that hangs off them.

Every infraction gets a reference ID that appears on the public embed, in the DM the
member receives, and on every message the appeal produces, so one number follows a case
from start to finish.

The DM carries an **Appeal** button. Pressing it opens a modal asking for the reason the
infraction should be revoked and the evidence behind it; the answers are posted to the
appeals channel with the issuing officer pinged, alongside Accept and Reject buttons.

Records live in ``infractions.json`` and the buttons are dynamic items rather than a
live ``View``, so an appeal filed today can still be decided after a restart next week.
"""

import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Optional

import discord

from cogs.helpers import (
    BLANK_COLOR, GREEN_COLOR, LAPD_ICON, OFFICE_OF_THE_CHIEF_ROLE_NAMES, RED_COLOR,
    brand_footer, embed_description, error_embed, success_embed, user_tag,
)

INFRACTIONS_FILE = Path(__file__).resolve().parent.parent / "infractions.json"

INFRACTION_THUMBNAIL_URL = LAPD_ICON

# A deeper navy than discord.Color.blue(), to sit closer to the department badge.
INFRACTION_COLOR = 0x1A3D7C

# Where filed appeals land for review, and where the outcome is announced.
APPEAL_CHANNEL_ID = 1538406658022318090
APPEAL_ANNOUNCE_CHANNEL_ID = 1208526355613093980

# An appeal reads its outcome off its colour: green once accepted, red once denied.
DECISION_COLORS = {"Accepted": GREEN_COLOR, "Denied": RED_COLOR}

NO_MENTIONS = discord.AllowedMentions.none()
PING_MENTIONS = discord.AllowedMentions(users=True, roles=True, everyone=False)

MAX_FIELD = 1024


# --- Storage ---------------------------------------------------------------

def _load() -> dict:
    try:
        with open(INFRACTIONS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(data: dict) -> None:
    tmp = INFRACTIONS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(INFRACTIONS_FILE)


def new_ref_id() -> int:
    """A six digit reference that is not already in use."""
    data = _load()
    for _ in range(50):
        ref_id = random.randint(100000, 999999)
        if str(ref_id) not in data:
            return ref_id
    return random.randint(100000, 999999)


def get_infraction(ref_id: int) -> Optional[dict]:
    return _load().get(str(ref_id))


def save_infraction(record: dict) -> dict:
    data = _load()
    data[str(record["ref_id"])] = record
    _save(data)
    return record


def update_infraction(ref_id: int, **changes) -> Optional[dict]:
    data = _load()
    record = data.get(str(ref_id))
    if record is None:
        return None
    record.update(changes)
    _save(data)
    return record


def truncate(value: str, limit: int = MAX_FIELD) -> str:
    value = value or ""
    return value if len(value) <= limit else value[: limit - 1] + "…"


# --- Embeds ----------------------------------------------------------------

def build_infraction_embed(
    user: discord.abc.User,
    action: str,
    reason: str,
    signed_by: discord.Member,
    ref_id: Optional[int] = None,
) -> discord.Embed:
    divider = "**━━━━━━━━━━━━━━━━━━━━━**"
    sections = [
        divider,
        f"**User:** {user.mention}",
        divider,
        f"**Action:** {action}",
        divider,
        f"**Reason:** {reason}",
    ]
    sections.append(divider)

    infraction_embed = discord.Embed(
        color=INFRACTION_COLOR,
        title="__LAPD Infraction__",
        description="\n\n".join(sections),
    )
    # The ID rides on the far end of the footer line, opposite the signature.
    footer = f"Signed By: {signed_by}"
    if ref_id is not None:
        footer += f"  •  Infraction ID: {ref_id}"
    infraction_embed.set_footer(text=footer, icon_url=signed_by.display_avatar.url)
    infraction_embed.set_thumbnail(url=INFRACTION_THUMBNAIL_URL)
    return infraction_embed


def build_infraction_dm(record: dict) -> discord.Embed:
    embed = discord.Embed(
        title="Infraction Notice",
        description=embed_description(
            "You have been infracted in **the Los Angeles Police Department**.",
            (
                f"> **Punishment:** {record['action']}\n"
                f"> **Reason:** {record['reason']}\n"
                f"> **Infraction ID:** `{record['ref_id']}`"
            ),
            "If you believe this infraction was issued in error, press **Appeal** below.",
        ),
        color=BLANK_COLOR,
    )
    embed.set_author(name="Los Angeles Police Department", icon_url=LAPD_ICON)
    embed.set_thumbnail(url=LAPD_ICON)
    return brand_footer(embed)


def decision_color(status: Optional[str]):
    """Green for an accepted appeal, red for a denied one, brand colour while open."""
    return DECISION_COLORS.get(status or "", BLANK_COLOR)


def appeal_review_embed(record: dict) -> discord.Embed:
    appeal = record.get("appeal") or {}
    status = record.get("status")
    embed = discord.Embed(
        title=f"Infraction Appeal {status}" if status else "Infraction Appeal Submitted",
        description=embed_description(
            f"> **Infraction ID:** `{record['ref_id']}`\n"
            f"> **Appealing:** <@{record['user_id']}>\n"
            f"> **Issued By:** <@{record['issuer_id']}>\n"
            f"> **Punishment:** {record['action']}\n"
            f"> **Original Reason:** {truncate(record['reason'], 500)}",
            f"> **Filed:** <t:{int(appeal.get('at') or time.time())}:f>",
        ),
        color=decision_color(status),
    )
    embed.add_field(name="Why This Should Be Revoked", value=truncate(appeal.get("reason") or "None given"), inline=False)
    embed.add_field(name="Evidence", value=truncate(appeal.get("evidence") or "None given"), inline=False)
    if record.get("message_url"):
        embed.add_field(name="Original Infraction", value=f"[Jump to message]({record['message_url']})", inline=False)
    embed.set_author(name="Los Angeles Police Department", icon_url=LAPD_ICON)
    return brand_footer(embed)


# --- Permissions -----------------------------------------------------------

def can_review_appeal(member: discord.Member, record: dict) -> bool:
    """The issuing officer decides their own appeals; management can step in."""
    from config import is_bot_admin  # imported late: config pulls in the cogs package

    if not isinstance(member, discord.Member):
        return False
    if member.id == int(record.get("issuer_id") or 0):
        return True
    if is_bot_admin(member):
        return True
    return bool(member.guild_permissions.manage_guild)


# --- Buttons and modals ----------------------------------------------------

class AppealModal(discord.ui.Modal, title="Appeal Infraction"):
    reason = discord.ui.TextInput(
        label="Reason on why this should be revoked",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )
    evidence = discord.ui.TextInput(
        label="Evidence to support your claims",
        style=discord.TextStyle.paragraph,
        placeholder="Links to screenshots, clips, or message links.",
        max_length=1000,
        required=True,
    )

    def __init__(self, ref_id: int):
        super().__init__()
        self.ref_id = ref_id

    async def on_submit(self, interaction: discord.Interaction):
        record = get_infraction(self.ref_id)
        if record is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Infraction", f"Infraction `{self.ref_id}` is no longer on file."),
                ephemeral=True,
            )
            return
        if record.get("appeal"):
            await interaction.response.send_message(
                embed=error_embed("Already Appealed", "An appeal for this infraction has already been filed."),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # The appeal is only filed once it is actually in front of a reviewer, so a
        # delivery failure leaves the member free to try again.
        appeal = {
            "reason": str(self.reason),
            "evidence": str(self.evidence),
            "at": int(time.time()),
        }

        channel = interaction.client.get_channel(APPEAL_CHANNEL_ID)
        if channel is None:
            logging.warning("Appeal channel %s is unreachable", APPEAL_CHANNEL_ID)
            await interaction.followup.send(
                embed=error_embed(
                    "Appeal Not Delivered",
                    "The appeals channel could not be reached, so your appeal was not filed. "
                    f"Contact a supervisor and quote infraction ID `{self.ref_id}`.",
                ),
                ephemeral=True,
            )
            return

        view = discord.ui.View(timeout=None)
        view.add_item(AppealDecisionButton("accept", self.ref_id))
        view.add_item(AppealDecisionButton("reject", self.ref_id))
        view.add_item(CopyIdButton(self.ref_id))
        try:
            message = await channel.send(
                content=f"<@{record['issuer_id']}>",
                embed=appeal_review_embed({**record, "appeal": appeal}),
                view=view,
                allowed_mentions=PING_MENTIONS,
            )
        except discord.HTTPException:
            logging.exception("Could not post appeal for infraction %s", self.ref_id)
            await interaction.followup.send(
                embed=error_embed("Appeal Not Delivered", "Discord rejected the appeal message. Please try again."),
                ephemeral=True,
            )
            return

        update_infraction(self.ref_id, appeal=appeal, appeal_message_id=message.id)

        await interaction.followup.send(
            embed=success_embed(
                "Appeal Submitted",
                embed_description(
                    f"Your appeal for infraction `{self.ref_id}` has been sent for review.",
                    "> You will be messaged here with the outcome.",
                ),
            ),
            ephemeral=True,
        )


class RejectReasonModal(discord.ui.Modal, title="Reject Appeal"):
    reason = discord.ui.TextInput(
        label="Reason for rejecting this appeal",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=True,
    )

    def __init__(self, ref_id: int, message: Optional[discord.Message] = None):
        super().__init__()
        self.ref_id = ref_id
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        record = get_infraction(self.ref_id)
        if record is None or record.get("status"):
            await interaction.response.send_message(
                embed=error_embed("Already Decided", "This appeal has already been decided."),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        record = update_infraction(
            self.ref_id,
            status="Denied",
            reviewer_id=interaction.user.id,
            decision_reason=str(self.reason),
            decided_at=int(time.time()),
        )

        denied = discord.Embed(
            title="Appeal Denied",
            description=embed_description(
                f"Your appeal has been denied for: {self.reason}",
                (
                    f"> **Infraction ID:** `{self.ref_id}`\n"
                    f"> **Punishment:** {record['action']}\n"
                    f"> **Reviewed By:** {user_tag(interaction.user)}"
                ),
            ),
            color=decision_color("Denied"),
        )
        denied.set_author(name="Los Angeles Police Department", icon_url=LAPD_ICON)
        brand_footer(denied)

        delivered = await _dm_user(interaction.client, int(record["user_id"]), denied, copy_id_view(self.ref_id))
        await _mark_decided(interaction, record, "Denied", str(self.reason), self.message)
        await interaction.followup.send(
            embed=success_embed(
                "Appeal Rejected",
                f"Infraction `{self.ref_id}` stands."
                + ("" if delivered else " The member's DMs are closed, so they were not notified."),
            ),
            ephemeral=True,
        )


class AppealButton(discord.ui.DynamicItem[discord.ui.Button], template=r"inf:appeal:(?P<ref>\d+)"):
    """The red Appeal button on the infraction DM."""

    def __init__(self, ref_id: int):
        self.ref_id = int(ref_id)
        super().__init__(
            discord.ui.Button(
                label="Appeal",
                style=discord.ButtonStyle.danger,
                emoji="⚖️",
                custom_id=f"inf:appeal:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["ref"]))

    async def callback(self, interaction: discord.Interaction):
        record = get_infraction(self.ref_id)
        if record is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Infraction", f"Infraction `{self.ref_id}` is no longer on file."),
                ephemeral=True,
            )
            return
        if interaction.user.id != int(record["user_id"]):
            await interaction.response.send_message(
                embed=error_embed("Not Your Infraction", "Only the infracted member can appeal this infraction."),
                ephemeral=True,
            )
            return
        if record.get("status"):
            await interaction.response.send_message(
                embed=error_embed("Already Decided", f"This appeal was already **{record['status']}**."),
                ephemeral=True,
            )
            return
        if record.get("appeal"):
            await interaction.response.send_message(
                embed=error_embed("Already Appealed", "Your appeal is already with the reviewing officer."),
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(AppealModal(self.ref_id))


class CopyIdButton(discord.ui.DynamicItem[discord.ui.Button], template=r"inf:copy:(?P<ref>\d+)"):
    """Puts the infraction ID one click away from the clipboard.

    Discord will not copy text straight out of an embed, so the button hands the ID back
    in a code block, which every client does give a copy control for.
    """

    def __init__(self, ref_id: int):
        self.ref_id = int(ref_id)
        super().__init__(
            discord.ui.Button(
                label=f"Copy ID: {ref_id}",
                style=discord.ButtonStyle.secondary,
                emoji="📋",
                custom_id=f"inf:copy:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["ref"]))

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            content=f"**Infraction ID**\n```\n{self.ref_id}\n```",
            ephemeral=True,
        )


def copy_id_view(ref_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CopyIdButton(ref_id))
    return view


class AppealDecisionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"inf:dec:(?P<action>accept|reject):(?P<ref>\d+)",
):
    """Accept Appeal / Reject Appeal, on the message in the appeals channel."""

    def __init__(self, action: str, ref_id: int):
        self.action = action
        self.ref_id = int(ref_id)
        super().__init__(
            discord.ui.Button(
                label="Accept Appeal" if action == "accept" else "Reject Appeal",
                style=discord.ButtonStyle.success if action == "accept" else discord.ButtonStyle.danger,
                custom_id=f"inf:dec:{action}:{ref_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["action"], int(match["ref"]))

    async def callback(self, interaction: discord.Interaction):
        record = get_infraction(self.ref_id)
        if record is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Infraction", f"Infraction `{self.ref_id}` is no longer on file."),
                ephemeral=True,
            )
            return
        if not can_review_appeal(interaction.user, record):
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Permitted",
                    f"Only <@{record['issuer_id']}>, who issued this infraction, can decide the appeal.",
                ),
                ephemeral=True,
            )
            return
        if record.get("status"):
            await interaction.response.send_message(
                embed=error_embed("Already Decided", f"This appeal was already **{record['status']}**."),
                ephemeral=True,
            )
            return

        if self.action == "reject":
            await interaction.response.send_modal(RejectReasonModal(self.ref_id, interaction.message))
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        record = update_infraction(
            self.ref_id,
            status="Accepted",
            reviewer_id=interaction.user.id,
            decided_at=int(time.time()),
        )
        await _announce_accepted(interaction.client, record)
        await _mark_decided(interaction, record, "Accepted", None)

        accepted = discord.Embed(
            title="Appeal Accepted",
            description=embed_description(
                f"Your appeal has been accepted and infraction `{self.ref_id}` has been revoked.",
                (
                    f"> **Punishment:** {record['action']}\n"
                    f"> **Reviewed By:** {user_tag(interaction.user)}"
                ),
            ),
            color=decision_color("Accepted"),
        )
        accepted.set_author(name="Los Angeles Police Department", icon_url=LAPD_ICON)
        brand_footer(accepted)
        delivered = await _dm_user(interaction.client, int(record["user_id"]), accepted, copy_id_view(self.ref_id))

        await interaction.followup.send(
            embed=success_embed(
                "Appeal Accepted",
                f"Infraction `{self.ref_id}` has been revoked."
                + ("" if delivered else " The member's DMs are closed, so they were not notified."),
            ),
            ephemeral=True,
        )


# --- Decision plumbing -----------------------------------------------------

async def _dm_user(
    client: discord.Client,
    user_id: int,
    embed: discord.Embed,
    view: Optional[discord.ui.View] = None,
) -> bool:
    try:
        user = client.get_user(user_id) or await client.fetch_user(user_id)
        await user.send(embed=embed, view=view or discord.utils.MISSING)
        return True
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        return False


async def _mark_decided(
    interaction: discord.Interaction,
    record: dict,
    status: str,
    decision_reason: Optional[str],
    message: Optional[discord.Message] = None,
) -> None:
    """Retire the buttons on the appeal message and note who decided it.

    A modal submitted from a button does not reliably carry the message it came from,
    so the reject path hands it over explicitly.
    """
    message = message or interaction.message
    if message is None:
        return
    embed = appeal_review_embed(record)
    embed.add_field(
        name=f"Appeal {status}",
        value=embed_description(
            f"> **Reviewed By:** {interaction.user.mention}\n> **Decided:** <t:{int(time.time())}:f>",
            f"> **Reason:** {truncate(decision_reason, 500)}" if decision_reason else "",
        ),
        inline=False,
    )
    # The decision buttons go, but the ID stays copyable.
    try:
        await message.edit(embed=embed, view=copy_id_view(record["ref_id"]))
    except discord.HTTPException:
        logging.warning("Could not update appeal message for infraction %s", record["ref_id"])


def _revocation_notice(record: dict, overruled_by: Optional[discord.abc.User] = None) -> str:
    """The message the infracted member is pinged with when their infraction goes away.

    An overrule says so on a subtext line, naming the officer by username rather than
    pinging them.
    """
    lines = [
        f"<@{record['user_id']}> 's infraction has successfully been appealed",
        f"**Infraction ID:** `{record['ref_id']}`",
    ]
    if overruled_by is not None:
        lines.append(f"-# Overruling issued by {overruled_by.name}")
    return "\n".join(lines)


async def _announce_accepted(
    client: discord.Client,
    record: dict,
    overruled_by: Optional[discord.abc.User] = None,
) -> None:
    """Announce a revoked infraction, replying to the original where we can."""
    channel = client.get_channel(APPEAL_ANNOUNCE_CHANNEL_ID)
    if channel is None:
        logging.warning("Appeal announcement channel %s is unreachable", APPEAL_ANNOUNCE_CHANNEL_ID)
        return

    content = _revocation_notice(record, overruled_by)

    original = None
    if record.get("channel_id") and record.get("message_id"):
        # A reply has to live in the same channel as the message it answers, so IA
        # infractions — which are logged elsewhere — get a jump link instead.
        if int(record["channel_id"]) == channel.id:
            original = discord.MessageReference(
                message_id=int(record["message_id"]),
                channel_id=channel.id,
                guild_id=record.get("guild_id"),
                fail_if_not_exists=False,
            )
        elif record.get("message_url"):
            content += f"\n**Original Infraction:** {record['message_url']}"

    try:
        await channel.send(content=content, reference=original, allowed_mentions=PING_MENTIONS)
    except discord.HTTPException:
        logging.exception("Could not announce accepted appeal for infraction %s", record["ref_id"])

    # When the infraction was logged somewhere else, leave the outcome on the original
    # message too, so the log reads correctly on its own.
    if original is None and record.get("channel_id") and record.get("message_id"):
        source = client.get_channel(int(record["channel_id"]))
        if source is None:
            return
        try:
            message = await source.fetch_message(int(record["message_id"]))
            await message.reply(
                content=_revocation_notice(record, overruled_by),
                allowed_mentions=PING_MENTIONS,
            )
        except (discord.HTTPException, discord.NotFound):
            pass


# --- Overruling ------------------------------------------------------------
#
# An appeal is normally decided by the officer who issued the infraction. `-overrule`
# lets command replace that decision: the record, the message in the appeals channel and
# the member's DM all move to the new outcome, and the old one is kept on the record.

# Only Commander and the Office of The Chief may overrule a decision. Matched by name
# so the check survives a role being recreated, with the Commander rank role from
# `-settings` → Roles & Ranks honoured as well.
OVERRULE_ROLE_NAMES = frozenset({"commander", *OFFICE_OF_THE_CHIEF_ROLE_NAMES})


def can_overrule(member: discord.Member) -> bool:
    from config import is_bot_admin  # imported late: config pulls in the cogs package
    from cogs.settings import get_guild_settings

    if not isinstance(member, discord.Member):
        return False
    if is_bot_admin(member):
        return True

    if any(role.name.strip().lower() in OVERRULE_ROLE_NAMES for role in member.roles):
        return True

    commander_role_id = (get_guild_settings(member.guild.id).get("rank_roles") or {}).get("Commander")
    return bool(commander_role_id) and any(
        role.id == int(commander_role_id) for role in member.roles
    )


async def overrule_appeal(
    client: discord.Client,
    *,
    ref_id: int,
    status: str,
    reason: str,
    actor: discord.Member,
) -> tuple[Optional[dict], Optional[str], bool]:
    """Force an appeal to ``status``.

    Returns the updated record, whatever the decision was before, and whether the member
    was successfully DMed. The record is ``None`` when the infraction is not on file.
    """
    record = get_infraction(ref_id)
    if record is None:
        return None, None, False

    previous = record.get("status")
    record = update_infraction(
        ref_id,
        status=status,
        reviewer_id=actor.id,
        decision_reason=reason,
        decided_at=int(time.time()),
        overruled={
            "previous_status": previous,
            "by": actor.id,
            "reason": reason,
            "at": int(time.time()),
        },
    )

    await _update_appeal_message(client, record, actor, previous)

    outcome = discord.Embed(
        title="Infraction Decision Overruled",
        description=embed_description(
            (
                f"The decision on your appeal has been overruled by command, and infraction "
                f"`{ref_id}` is now **{status}**."
                if previous
                else (
                    f"Infraction `{ref_id}` has been **revoked** by command."
                    if status == "Accepted"
                    else f"Infraction `{ref_id}` has been **upheld** by command."
                )
            ),
            (
                f"> **Infraction ID:** `{ref_id}`\n"
                f"> **Punishment:** {record['action']}\n"
                + (f"> **Previous Decision:** {previous}\n" if previous else "")
                + f"> **New Decision:** {status}\n"
                f"> **Reason:** {truncate(reason, 500)}\n"
                f"> **Overruled By:** {user_tag(actor)}"
            ),
        ),
        color=decision_color(status),
    )
    outcome.set_author(name="Los Angeles Police Department", icon_url=LAPD_ICON)
    brand_footer(outcome)
    delivered = await _dm_user(client, int(record["user_id"]), outcome, copy_id_view(ref_id))

    if status == "Accepted":
        await _announce_accepted(client, record, overruled_by=actor)

    return record, previous, delivered


async def _update_appeal_message(
    client: discord.Client,
    record: dict,
    actor: discord.Member,
    previous: Optional[str],
) -> None:
    """Move the message in the appeals channel over to the overruled outcome."""
    message_id = record.get("appeal_message_id")
    channel = client.get_channel(APPEAL_CHANNEL_ID)
    if not message_id or channel is None:
        return

    embed = appeal_review_embed(record)
    embed.add_field(
        name="Appeal Overruled",
        value=embed_description(
            f"> **Overruled By:** {actor.mention}\n"
            f"> **Decided:** <t:{int(time.time())}:f>\n"
            + (f"> **Previous Decision:** {previous}\n" if previous else "")
            + f"> **New Decision:** {record['status']}",
            f"> **Reason:** {truncate(record.get('decision_reason'), 500)}",
        ),
        inline=False,
    )
    try:
        message = await channel.fetch_message(int(message_id))
        await message.edit(embed=embed, view=copy_id_view(record["ref_id"]))
    except (discord.HTTPException, discord.NotFound):
        logging.warning("Could not update the appeal message for infraction %s", record["ref_id"])


# --- Issuing ---------------------------------------------------------------

async def issue_infraction(
    bot,
    *,
    guild: discord.Guild,
    channel: discord.abc.Messageable,
    target: discord.abc.User,
    punishment: str,
    reason: str,
    issuer: discord.Member,
) -> tuple[dict, bool]:
    """Post an infraction, file it, and DM the member an appeal button.

    Returns the stored record and whether the DM was delivered.
    """
    ref_id = new_ref_id()
    record = {
        "ref_id": ref_id,
        "guild_id": guild.id,
        "user_id": target.id,
        "user_name": str(target),
        "action": punishment,
        "reason": reason,
        "issuer_id": issuer.id,
        "issuer_name": str(issuer),
        "channel_id": getattr(channel, "id", None),
        "message_id": None,
        "message_url": None,
        "created_at": int(time.time()),
        "appeal": None,
        "status": None,
        "reviewer_id": None,
        "decision_reason": None,
    }

    message = None
    try:
        message = await channel.send(
            f"<@{target.id}>",
            embed=build_infraction_embed(target, punishment, reason, issuer, ref_id),
            view=copy_id_view(ref_id),
            allowed_mentions=PING_MENTIONS,
        )
    except discord.HTTPException:
        logging.exception("Could not post infraction %s", ref_id)

    if message is not None:
        record["message_id"] = message.id
        record["message_url"] = message.jump_url
    save_infraction(record)

    view = discord.ui.View(timeout=None)
    view.add_item(AppealButton(ref_id))
    view.add_item(CopyIdButton(ref_id))
    delivered = False
    try:
        user = target if isinstance(target, (discord.Member, discord.User)) else await bot.fetch_user(target.id)
        await user.send(embed=build_infraction_dm(record), view=view)
        delivered = True
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        delivered = False

    return record, delivered


def register_dynamic_items(bot) -> None:
    bot.add_dynamic_items(AppealButton, AppealDecisionButton, CopyIdButton)


def unregister_dynamic_items(bot) -> None:
    bot.remove_dynamic_items(AppealButton, AppealDecisionButton, CopyIdButton)
