"""Training requests, training results and certification results.

`-training request` posts a request for a Field Training Officer: who asked, when, and
a ping for the Field Training Officer role. Trainers answer with the **Accept** and
**Reject** buttons on the request; rejecting always requires a reason, which is DMed
back to the requester.

`-training results` (and `/training results`) posts a trainee's scores as a plain
message in the training results channel, and `-certification result` does the same for
a certification, DMing the officer their result. Both are counted per issuer, so a quota
can hold trainers to a number of scores issued per week — see `cogs/quota.py`.

The role is looked up by name so no ID has to be hard-coded, and can be overridden per
guild through `-settings` → Roles → Field Training Officer Role.
"""

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from cogs.helpers import brand_footer, error_embed, success_embed
from cogs.settings import get_guild_settings
from cogs.tickets import week_period_start
from config import is_bot_admin

# Matched case-insensitively against every role in the guild, in this order.
FTO_ROLE_NAMES = (
    "field training officer",
    "field training officers",
    "fto",
)

PING_MENTIONS = discord.AllowedMentions(roles=True, users=True, everyone=False)
NO_MENTIONS = discord.AllowedMentions.none()

# Every request and every decision is posted here.
TRAINING_LOG_CHANNEL_ID = 1537944209250590790

# `-training results` only works here; scores are not posted anywhere else.
TRAINING_RESULTS_CHANNEL_ID = 1217926853621186640

# The four graded categories, with the score each one is out of. A score above the
# maximum is rejected rather than clamped, so a typo cannot quietly pass somebody.
TRAINING_CATEGORIES = (
    ("traffic_stop", "Traffic Stop", 25),
    ("code_5_stop", "Code 5 Stop", 35),
    ("legal_rto", "Legal and RTO Assessment", 30),
    ("professionalism", "Professionalism and Tactical Mindset", 20),
)
TRAINING_TOTAL = sum(maximum for _, _, maximum in TRAINING_CATEGORIES)

# The certification sheet: three sections out of ten, and a timed run out of 180s.
CERTIFICATION_SECTIONS = (
    ("driving", "Driving", 10),
    ("vehicle_control", "Vehicle Control", 10),
    ("section_1_score", "Section 1 score", 10),
)
CERTIFICATION_TOTAL = sum(maximum for _, _, maximum in CERTIFICATION_SECTIONS)
CERTIFICATION_MAX_TIME = 180

RESULT_CHOICES = [
    app_commands.Choice(name="Passed", value="Passed"),
    app_commands.Choice(name="Failed", value="Failed"),
]

PENDING_COLOR = 0xFEE75C
ACCEPTED_COLOR = 0x57F287
REJECTED_COLOR = 0xED4245

STATUS_COLORS = {
    "pending": PENDING_COLOR,
    "accepted": ACCEPTED_COLOR,
    "rejected": REJECTED_COLOR,
}

STATE_FILE = Path(__file__).resolve().parent.parent / "training_requests.json"
RESULTS_FILE = Path(__file__).resolve().parent.parent / "training_results.json"

# How many issued scores are kept per guild. Quotas only ever look a week back, so this
# is history for `-training scores`, not something the counting depends on.
MAX_STORED_SCORES = 5000


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(STATE_FILE)


def save_request(guild_id: int, message_id: int, record: dict) -> None:
    data = _read_state()
    data.setdefault(str(guild_id), {})[str(message_id)] = record
    _write_state(data)


def get_request(guild_id: int, message_id: int) -> Optional[dict]:
    return (_read_state().get(str(guild_id)) or {}).get(str(message_id))


def update_request(guild_id: int, message_id: int, **changes) -> Optional[dict]:
    """Apply ``changes`` to a stored request and return the updated record."""
    data = _read_state()
    record = (data.get(str(guild_id)) or {}).get(str(message_id))
    if record is None:
        return None
    record.update(changes)
    _write_state(data)
    return record


# --- Issued scores ---------------------------------------------------------
#
# Every training result and certification result is filed against the officer who issued
# it, so a quota can hold trainers to a number of scores per week the same way it holds
# staff to a number of ticket claims.


def _read_scores() -> dict:
    try:
        with open(RESULTS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_scores(data: dict) -> None:
    tmp = RESULTS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(RESULTS_FILE)


def record_score(guild_id: int, record: dict) -> dict:
    data = _read_scores()
    scores = data.setdefault(str(guild_id), [])
    scores.append(record)
    data[str(guild_id)] = scores[-MAX_STORED_SCORES:]
    _write_scores(data)
    return record


def list_scores(guild_id: int) -> list[dict]:
    scores = _read_scores().get(str(guild_id))
    return scores if isinstance(scores, list) else []


def week_score_counts(guild_id: int) -> dict[int, int]:
    """Issuer ID -> scores issued in the current quota week.

    The week is the one ticket claims are counted over, so a quota can mix the two
    without them drifting apart.
    """
    since = week_period_start(datetime.now(timezone.utc)).timestamp()
    counts: dict[int, int] = {}
    for record in list_scores(guild_id):
        issued_at = record.get("at")
        if not isinstance(issued_at, (int, float)) or issued_at < since:
            continue
        issuer_id = record.get("issuer_id")
        if issuer_id is None:
            continue
        counts[int(issuer_id)] = counts.get(int(issuer_id), 0) + 1
    return counts


def normalise_result(raw: str) -> Optional[str]:
    """`passed`, `Pass`, `f`, `FAILED` — all the ways somebody types a verdict."""
    value = (raw or "").strip().lower().rstrip(".")
    if value in {"p", "pass", "passed"}:
        return "Passed"
    if value in {"f", "fail", "failed"}:
        return "Failed"
    return None


def training_results_message(
    officer: discord.abc.User,
    instructor: discord.abc.User,
    scores: dict[str, int],
    result: str,
) -> str:
    lines = [
        "# Training Results",
        "",
        f"**Officer:** {officer.mention}",
        f"**Instructor:** {instructor.mention}",
        "",
    ]
    lines += [f"**{label}:** {scores[key]}/{maximum}" for key, label, maximum in TRAINING_CATEGORIES]
    lines += [
        "",
        f"**Total:** {sum(scores.values())}/{TRAINING_TOTAL}",
        f"**Result:** {result}.",
    ]
    return "\n".join(lines)


def certification_results_message(
    certification: str,
    officer: discord.abc.User,
    instructor: discord.abc.User,
    scores: dict[str, int],
    time_taken: int,
    result: str,
) -> str:
    lines = [
        f"# {certification}",
        "",
        f"**Officer:** {officer.mention}",
        f"**Result:** {result}",
    ]
    lines += [f"**{label}:** {scores[key]}/{maximum}" for key, label, maximum in CERTIFICATION_SECTIONS]
    lines += [
        f"**Section 1 time:** {time_taken}/{CERTIFICATION_MAX_TIME}s.",
        f"**Overall Score:** {sum(scores.values())}/{CERTIFICATION_TOTAL}.",
        f"**Instructor:** {instructor.mention}",
    ]
    return "\n".join(lines)


# --- Helpers ---------------------------------------------------------------


def find_fto_role(guild: discord.Guild) -> discord.Role | None:
    """The Field Training Officer role: the configured one, else by name."""
    configured = get_guild_settings(guild.id).get("fto_role")
    if configured:
        role = guild.get_role(int(configured))
        if role is not None:
            return role

    by_name = {role.name.strip().lower(): role for role in guild.roles}
    for name in FTO_ROLE_NAMES:
        if name in by_name:
            return by_name[name]
    return None


def is_trainer(member: discord.Member) -> bool:
    """Who may accept or reject a request: an FTO, an administrator, or a bot admin."""
    if not isinstance(member, discord.Member):
        return False
    if is_bot_admin(member) or member.guild_permissions.manage_guild:
        return True
    role = find_fto_role(member.guild)
    return role is not None and role in member.roles


def request_embed(
    guild: discord.Guild,
    requester: discord.abc.User,
    role: Optional[discord.Role],
    record: dict,
) -> discord.Embed:
    """The request embed, coloured for whatever state the request is in."""
    status = record.get("status", "pending")
    requested_at = int(record.get("requested_at", time.time()))

    lines = [
        f"> **User:** <@{record['requester_id']}>",
        f"> **Requested:** <t:{requested_at}:R>",
    ]
    if role is not None:
        lines.append(f"> **Ping:** {role.mention}")

    if status == "pending":
        lines.append("> **Status:** `Pending`")
    elif status == "accepted":
        lines.append("> **Status:** `Accepted`")
        lines.append(f"> **Accepted By:** <@{record['actor_id']}> — <t:{int(record['decided_at'])}:R>")
    else:
        lines.append("> **Status:** `Rejected`")
        lines.append(f"> **Rejected By:** <@{record['actor_id']}> — <t:{int(record['decided_at'])}:R>")
        lines.append(f"> **Reason:** {record.get('reason') or 'No reason provided'}")

    embed = discord.Embed(
        title="Training Request",
        description="\n".join(lines),
        color=STATUS_COLORS.get(status, PENDING_COLOR),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else "")
    avatar = getattr(requester, "display_avatar", None)
    if avatar is not None:
        embed.set_thumbnail(url=avatar.url)
    brand_footer(embed)
    return embed


async def log_training_event(guild: discord.Guild, embed: discord.Embed) -> None:
    channel = guild.get_channel(TRAINING_LOG_CHANNEL_ID)
    if channel is None:
        return
    try:
        await channel.send(embed=embed, allowed_mentions=NO_MENTIONS)
    except discord.HTTPException:
        logging.warning("Unable to post to the training log channel in guild %s", guild.id)


# --- Decision buttons ------------------------------------------------------


class RejectReasonModal(discord.ui.Modal, title="Reject Training Request"):
    reason = discord.ui.TextInput(
        label="Reason",
        style=discord.TextStyle.paragraph,
        placeholder="Why is this training request being rejected?",
        required=True,
        max_length=900,
    )

    def __init__(self, message_id: int):
        super().__init__()
        self.message_id = message_id

    async def on_submit(self, interaction: discord.Interaction):
        await resolve_request(
            interaction,
            self.message_id,
            status="rejected",
            reason=self.reason.value.strip(),
        )


class TrainingDecisionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"trn:(?P<action>accept|reject):(?P<mid>\d+)",
):
    def __init__(self, action: str, message_id: int):
        self.action = action
        self.message_id = int(message_id)
        super().__init__(
            discord.ui.Button(
                label="Accept" if action == "accept" else "Reject",
                style=discord.ButtonStyle.success if action == "accept" else discord.ButtonStyle.danger,
                custom_id=f"trn:{action}:{message_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["action"], int(match["mid"]))

    async def callback(self, interaction: discord.Interaction):
        record = get_request(interaction.guild_id, self.message_id)
        if record is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Request", "> This training request is no longer tracked."),
                ephemeral=True,
            )
            return
        if record.get("status", "pending") != "pending":
            await interaction.response.send_message(
                embed=error_embed(
                    "Already Answered",
                    f"> This request was already **{record['status']}** by <@{record.get('actor_id')}>.",
                ),
                ephemeral=True,
            )
            return
        if not is_trainer(interaction.user):
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Permitted",
                    "> Only Field Training Officers can accept or reject training requests.",
                ),
                ephemeral=True,
            )
            return

        if self.action == "reject":
            await interaction.response.send_modal(RejectReasonModal(self.message_id))
            return

        await resolve_request(interaction, self.message_id, status="accepted", reason=None)


def decision_view(message_id: int, *, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ("accept", "reject"):
        item = TrainingDecisionButton(action, message_id)
        item.item.disabled = disabled
        view.add_item(item)
    return view


async def resolve_request(
    interaction: discord.Interaction,
    message_id: int,
    *,
    status: str,
    reason: Optional[str],
) -> None:
    """Mark a request accepted or rejected, update the message, DM, and log it."""
    record = update_request(
        interaction.guild_id,
        message_id,
        status=status,
        actor_id=interaction.user.id,
        decided_at=int(time.time()),
        reason=reason,
    )
    if record is None:
        await interaction.response.send_message(
            embed=error_embed("Unknown Request", "> This training request is no longer tracked."),
            ephemeral=True,
        )
        return

    guild = interaction.guild
    requester = guild.get_member(record["requester_id"])
    if requester is None:
        try:
            requester = await interaction.client.fetch_user(record["requester_id"])
        except discord.HTTPException:
            requester = None

    embed = request_embed(guild, requester, find_fto_role(guild), record)

    # The modal path has no message attached to the interaction, so the original
    # request message is edited directly.
    try:
        message = interaction.message
        if message is None or message.id != message_id:
            message = await interaction.channel.fetch_message(message_id)
        await message.edit(embed=embed, view=decision_view(message_id, disabled=True))
    except discord.HTTPException:
        logging.warning("Could not update training request message %s", message_id)

    verb = "accepted" if status == "accepted" else "rejected"
    await interaction.response.send_message(
        embed=success_embed("Training Request", f"> You have **{verb}** this training request."),
        ephemeral=True,
    )

    dm_failed = False
    if status == "rejected" and requester is not None:
        dm = discord.Embed(
            title="Training Request Rejected",
            description=(
                f"> Your training request in **{guild.name}** was rejected.\n"
                f"> **Rejected By:** {interaction.user.mention}\n"
                f"> **Reason:** {reason or 'No reason provided'}"
            ),
            color=REJECTED_COLOR,
        )
        brand_footer(dm)
        try:
            await requester.send(embed=dm)
        except (discord.Forbidden, discord.HTTPException):
            dm_failed = True

    log_lines = [
        f"> **Request:** [Jump]({_message_link(guild.id, record.get('channel_id'), message_id)})",
        f"> **Requested By:** <@{record['requester_id']}>",
        f"> **{verb.capitalize()} By:** {interaction.user.mention}",
    ]
    if status == "rejected":
        log_lines.append(f"> **Reason:** {reason or 'No reason provided'}")
        if dm_failed:
            log_lines.append("> **DM:** `Could not be delivered`")

    log_embed = discord.Embed(
        title=f"Training Request {verb.capitalize()}",
        description="\n".join(log_lines),
        color=STATUS_COLORS[status],
    )
    log_embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else "")
    brand_footer(log_embed)
    await log_training_event(guild, log_embed)


def _message_link(guild_id: int, channel_id: Optional[int], message_id: int) -> str:
    return f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"


class Training(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(TrainingDecisionButton)

    async def cog_unload(self):
        self.bot.remove_dynamic_items(TrainingDecisionButton)

    @commands.hybrid_group(name="training", description="Training commands.", invoke_without_command=True)
    @commands.guild_only()
    async def training(self, ctx: commands.Context):
        """Running `-training` on its own requests training, same as `-training request`."""
        await self.send_request(ctx)

    @training.command(name="request", description="Request a Field Training Officer.")
    @commands.guild_only()
    async def training_request(self, ctx: commands.Context):
        await self.send_request(ctx)

    @training.command(
        name="results",
        description="Post a trainee's training scores.",
        help=(
            "Post a trainee's training scores: "
            "-training results @officer <traffic stop> <code 5 stop> <legal and RTO> "
            "<professionalism> <passed|failed>"
        ),
    )
    @commands.guild_only()
    @app_commands.describe(
        officer="The officer who was trained.",
        traffic_stop="Traffic Stop score, out of 25.",
        code_5_stop="Code 5 Stop score, out of 35.",
        legal_rto="Legal and RTO assessment score, out of 30.",
        professionalism="Professionalism and tactical mindset score, out of 20.",
        result="Whether the officer passed or failed.",
    )
    @app_commands.choices(result=RESULT_CHOICES)
    async def training_results(
        self,
        ctx: commands.Context,
        officer: discord.Member,
        traffic_stop: commands.Range[int, 0, 25],
        code_5_stop: commands.Range[int, 0, 35],
        legal_rto: commands.Range[int, 0, 30],
        professionalism: commands.Range[int, 0, 20],
        result: str,
    ):
        if ctx.channel.id != TRAINING_RESULTS_CHANNEL_ID:
            await ctx.send(
                embed=error_embed(
                    "Wrong Channel",
                    f"> Training results can only be posted in <#{TRAINING_RESULTS_CHANNEL_ID}>.",
                ),
                ephemeral=True,
            )
            return

        verdict = normalise_result(result)
        if verdict is None:
            await ctx.send(
                embed=error_embed("Invalid Result", "> The result has to be either `Passed` or `Failed`."),
                ephemeral=True,
            )
            return

        scores = {
            "traffic_stop": int(traffic_stop),
            "code_5_stop": int(code_5_stop),
            "legal_rto": int(legal_rto),
            "professionalism": int(professionalism),
        }
        content = training_results_message(officer, ctx.author, scores, verdict)
        await self._post_scores(
            ctx,
            content,
            record={
                "kind": "training",
                "name": "Training",
                "issuer_id": ctx.author.id,
                "officer_id": officer.id,
                "scores": scores,
                "total": sum(scores.values()),
                "max": TRAINING_TOTAL,
                "result": verdict,
                "at": int(time.time()),
            },
        )

    @commands.hybrid_group(
        name="certification",
        description="Certification commands.",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def certification(self, ctx: commands.Context):
        await ctx.send(
            embed=error_embed(
                "Certification",
                "> Post a certification result with `-certification result`.",
            ),
            ephemeral=True,
        )

    @certification.command(
        name="result",
        description="Post a certification result and DM it to the officer.",
        help=(
            "Post a certification result: "
            '-certification result @officer "Motorcycle Certification" <driving> '
            "<vehicle control> <section 1 score> <section 1 time> <passed|failed>"
        ),
    )
    @commands.guild_only()
    @app_commands.describe(
        officer="The officer being certified. They are pinged and DMed the result.",
        certification="The name of the certification, used as the heading.",
        driving="Driving score, out of 10.",
        vehicle_control="Vehicle Control score, out of 10.",
        section_1_score="Section 1 score, out of 10.",
        section_1_time="Section 1 time in seconds, out of 180.",
        result="Whether the officer passed or failed.",
    )
    @app_commands.choices(result=RESULT_CHOICES)
    async def certification_result(
        self,
        ctx: commands.Context,
        officer: discord.Member,
        certification: str,
        driving: commands.Range[int, 0, 10],
        vehicle_control: commands.Range[int, 0, 10],
        section_1_score: commands.Range[int, 0, 10],
        section_1_time: commands.Range[int, 0, 180],
        result: str,
    ):
        verdict = normalise_result(result)
        if verdict is None:
            await ctx.send(
                embed=error_embed("Invalid Result", "> The result has to be either `Passed` or `Failed`."),
                ephemeral=True,
            )
            return

        name = certification.strip()[:100] or "Certification"
        scores = {
            "driving": int(driving),
            "vehicle_control": int(vehicle_control),
            "section_1_score": int(section_1_score),
        }
        content = certification_results_message(
            name, officer, ctx.author, scores, int(section_1_time), verdict
        )
        message = await self._post_scores(
            ctx,
            content,
            record={
                "kind": "certification",
                "name": name,
                "issuer_id": ctx.author.id,
                "officer_id": officer.id,
                "scores": scores,
                "time": int(section_1_time),
                "total": sum(scores.values()),
                "max": CERTIFICATION_TOTAL,
                "result": verdict,
                "at": int(time.time()),
            },
        )

        # The officer keeps a copy of the sheet, with a link back to the posted one.
        dm_lines = [content]
        if message is not None:
            dm_lines.append(f"\n[Jump to your result]({message.jump_url})")
        try:
            await officer.send("\n".join(dm_lines), allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.HTTPException):
            await ctx.send(
                embed=error_embed(
                    "DM Not Delivered",
                    f"> {officer.mention}'s DMs are closed, so their result was posted but not sent to them.",
                ),
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )

    async def _post_scores(
        self, ctx: commands.Context, content: str, *, record: dict
    ) -> Optional[discord.Message]:
        """Post a score sheet as a plain message and file it against its issuer."""
        message = await ctx.channel.send(content, allowed_mentions=PING_MENTIONS)
        record_score(ctx.guild.id, record)
        await self._log_result(ctx, message, record)

        # The sheet reads as a posted result, so the command that produced it is tidied
        # away the way `-quota enforce` tidies its own.
        if ctx.message and ctx.channel.permissions_for(ctx.guild.me).manage_messages:
            try:
                await ctx.message.delete()
            except (discord.NotFound, discord.Forbidden):
                pass

        if ctx.interaction:
            await ctx.send(
                embed=success_embed("Result Posted", f"> The result has been posted in {ctx.channel.mention}."),
                ephemeral=True,
            )
        return message

    async def _log_result(
        self, ctx: commands.Context, message: Optional[discord.Message], record: dict
    ) -> None:
        """File a posted score sheet in the training log, next to the requests."""
        lines = [
            f"> **Type:** {record.get('name') or 'Training'}",
            f"> **Officer:** <@{record['officer_id']}>",
            f"> **Instructor:** <@{record['issuer_id']}>",
            f"> **Score:** `{record['total']}/{record['max']}`",
            f"> **Result:** `{record['result']}`",
        ]
        if record.get("time") is not None:
            lines.append(f"> **Section 1 Time:** `{record['time']}/{CERTIFICATION_MAX_TIME}s`")
        if message is not None:
            lines.append(f"> **Posted:** [Jump]({message.jump_url})")

        kind = "Certification Result" if record.get("kind") == "certification" else "Training Result"
        log_embed = discord.Embed(
            title=f"{kind} Issued",
            description="\n".join(lines),
            color=ACCEPTED_COLOR if record["result"] == "Passed" else REJECTED_COLOR,
        )
        log_embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        brand_footer(log_embed)
        await log_training_event(ctx.guild, log_embed)

    @training.command(
        name="scores",
        help="How many training and certification results somebody has issued this week.",
        with_app_command=False,
    )
    @commands.guild_only()
    async def training_scores(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        member = member or ctx.author
        counts = week_score_counts(ctx.guild.id)
        await ctx.send(
            embed=success_embed(
                "Scores Issued",
                f"> **Officer:** {member.mention}\n"
                f"> **Issued This Week:** `{counts.get(member.id, 0)}`",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    async def send_request(self, ctx: commands.Context):
        role = find_fto_role(ctx.guild)
        if role is None:
            await ctx.send(
                embed=error_embed(
                    "Role Not Found",
                    "> I could not find the **Field Training Officer** role in this server.\n"
                    "> Set it with `-settings` → Roles → Field Training Officer Role.",
                ),
                ephemeral=True,
            )
            return

        record = {
            "requester_id": ctx.author.id,
            "channel_id": ctx.channel.id,
            "requested_at": int(time.time()),
            "status": "pending",
            "actor_id": None,
            "decided_at": None,
            "reason": None,
        }

        # The buttons carry the message ID, which only exists once the message has
        # been sent, so the view is attached in a follow-up edit.
        message = await ctx.channel.send(
            content=f"{role.mention} — {ctx.author.mention} has requested training.",
            embed=request_embed(ctx.guild, ctx.author, role, record),
            allowed_mentions=PING_MENTIONS,
        )
        save_request(ctx.guild.id, message.id, record)
        try:
            await message.edit(view=decision_view(message.id))
        except discord.HTTPException:
            logging.warning("Could not attach decision buttons to training request %s", message.id)

        if ctx.interaction:
            await ctx.send(
                embed=success_embed("Training Requested", f"> Your request has been posted in {ctx.channel.mention}."),
                ephemeral=True,
            )

        log_embed = discord.Embed(
            title="Training Requested",
            description=(
                f"> **Request:** [Jump]({_message_link(ctx.guild.id, ctx.channel.id, message.id)})\n"
                f"> **Requested By:** {ctx.author.mention}\n"
                f"> **Channel:** {ctx.channel.mention}\n"
                f"> **Status:** `Pending`"
            ),
            color=PENDING_COLOR,
        )
        log_embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        brand_footer(log_embed)
        await log_training_event(ctx.guild, log_embed)


async def setup(bot):
    await bot.add_cog(Training(bot))
