import discord
from discord.ext import commands
from discord import app_commands
import json
import time
from typing import Optional

from config import is_infract2_authorized, is_promote_authorized, is_promote2_authorized
from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON,
    brand_footer, success_embed, error_embed, warning_embed, embed_description, user_tag,
)
from cogs.moderation import resolve_infraction_target
from lib.infractions import (
    build_infraction_embed, copy_id_view, issue_infraction, new_ref_id, save_infraction,
)
from cogs.settings import get_guild_settings, has_setting_permission, RANK_ORDER

RETIREMENTS_FILE = "retirements.json"
BASE_ROLE_BY_RANK = {}
EXTRA_ROLE_IDS_BY_RANK = {}

MANAGE_MINIMUM_RANK = {}

DEMOTION_MAP = {}
for i in range(len(RANK_ORDER) - 1):
    DEMOTION_MAP[RANK_ORDER[i]] = RANK_ORDER[i + 1]

RANK_CHOICES = [app_commands.Choice(name=rank, value=rank) for rank in RANK_ORDER]
OLD_RANK_CHOICES = RANK_CHOICES + [app_commands.Choice(name="N/A", value="N/A")]


def load_retirements() -> dict:
    try:
        with open(RETIREMENTS_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_retirements(data: dict):
    with open(RETIREMENTS_FILE, "w") as f:
        json.dump(data, f, indent=4)


def save_retirement(guild_id: int, user_id: int, entry: dict):
    data = load_retirements()
    gkey = str(guild_id)
    if gkey not in data:
        data[gkey] = {}
    data[gkey][str(user_id)] = entry
    save_retirements(data)


def get_retirement(guild_id: int, user_id: int):
    data = load_retirements()
    gkey = str(guild_id)
    if gkey in data:
        return data[gkey].get(str(user_id))
    return None


def remove_retirement(guild_id: int, user_id: int) -> bool:
    data = load_retirements()
    gkey = str(guild_id)
    if gkey in data and str(user_id) in data[gkey]:
        del data[gkey][str(user_id)]
        save_retirements(data)
        return True
    return False


def _get_target_role_ids(
    settings: dict,
    retirement: dict,
    highest_rank: str,
    demoted_rank: str,
) -> tuple[list[int], list[str]]:
    rank_roles = settings.get("rank_roles", {})
    target_role_ids: list[int] = []
    warnings: list[str] = []

    previous_roles = retirement.get("previous_roles", [])
    previous_highest_role_id = rank_roles.get(highest_rank)
    target_role_ids.extend(
        role_id for role_id in previous_roles
        if role_id and role_id != previous_highest_role_id
    )

    demoted_role_id = rank_roles.get(demoted_rank)
    if demoted_role_id:
        target_role_ids.append(demoted_role_id)
    else:
        warnings.append(f"The configured rank role for **{demoted_rank}** is missing.")

    base_role_id = BASE_ROLE_BY_RANK.get(demoted_rank)
    if base_role_id:
        target_role_ids.append(base_role_id)

    target_role_ids.extend(EXTRA_ROLE_IDS_BY_RANK.get(demoted_rank, []))

    unique_role_ids: list[int] = []
    seen = set()
    for role_id in target_role_ids:
        if role_id and role_id not in seen:
            unique_role_ids.append(role_id)
            seen.add(role_id)

    return unique_role_ids, warnings


def _get_member_highest_rank(member: discord.Member, settings: dict) -> Optional[str]:
    rank_roles = settings.get("rank_roles", {})
    role_to_rank = {role_id: rank for rank, role_id in rank_roles.items() if role_id is not None}

    highest_rank = None
    highest_rank_index = len(RANK_ORDER)
    for role in member.roles:
        rank = role_to_rank.get(role.id)
        if rank is None:
            continue
        idx = RANK_ORDER.index(rank)
        if idx < highest_rank_index:
            highest_rank = rank
            highest_rank_index = idx

    return highest_rank


def _can_manage_rank(actor_rank: Optional[str], target_rank: Optional[str]) -> bool:
    if target_rank is None or target_rank not in RANK_ORDER:
        return True
    if actor_rank is None or actor_rank not in RANK_ORDER:
        return False
    if RANK_ORDER.index(actor_rank) >= RANK_ORDER.index(target_rank):
        return False
    required_rank = MANAGE_MINIMUM_RANK.get(target_rank)
    if required_rank and required_rank in RANK_ORDER:
        if RANK_ORDER.index(actor_rank) > RANK_ORDER.index(required_rank):
            return False
    return True


def _rank_related_role_ids(settings: dict, rank: str) -> set[int]:
    rank_roles = settings.get("rank_roles", {})
    role_ids = set()
    configured_role_id = rank_roles.get(rank)
    if configured_role_id:
        role_ids.add(int(configured_role_id))

    base_role_id = BASE_ROLE_BY_RANK.get(rank)
    if base_role_id:
        role_ids.add(base_role_id)

    role_ids.update(EXTRA_ROLE_IDS_BY_RANK.get(rank, []))
    return role_ids


def _rank_display(guild: discord.Guild, settings: dict, rank: str) -> str:
    if rank == "N/A":
        return "N/A"
    role_id = settings.get("rank_roles", {}).get(rank)
    role = guild.get_role(role_id) if role_id else None
    return role.mention if role else f"**{rank}**"


class StaffManagement(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _infract(self, ctx: commands.Context, member: str, punishment: str, reason: str, *, channel_setting_key: str, not_found_label: str):
        settings = get_guild_settings(ctx.guild.id)
        channel_id = settings.get(channel_setting_key)
        infract_channel = self.bot.get_channel(channel_id) if channel_id else None
        if infract_channel is None:
            await ctx.send(embed=error_embed("Channel Not Found", f"The {not_found_label} channel could not be found."))
            return

        try:
            target = await resolve_infraction_target(self.bot, ctx.guild, member)
        except commands.BadArgument as exc:
            await ctx.send(embed=error_embed("User Not Found", str(exc)))
            return

        record, delivered = await issue_infraction(
            self.bot,
            guild=ctx.guild,
            channel=infract_channel,
            target=target,
            punishment=punishment,
            reason=reason,
            issuer=ctx.author,
        )

        if ctx.message:
            try:
                await ctx.message.delete()
            except (discord.NotFound, discord.Forbidden):
                pass

        if delivered:
            await ctx.send(
                embed=success_embed(
                    "User Infracted",
                    f"The user has been successfully infracted. Infraction ID: `{record['ref_id']}`.",
                ),
                delete_after=10,
            )
            return

        await ctx.send(
            embed=warning_embed(
                "DM Failed",
                f"Infraction `{record['ref_id']}` has been posted, but the user could not be DM'd, "
                "so they have no appeal button.",
            ),
            ephemeral=True,
        )

    async def _promote(self, ctx: commands.Context, user: discord.Member, new_rank: str, old_rank: str, reason: str, *, channel_setting_key: str):
        settings = get_guild_settings(ctx.guild.id)

        current_role_ids = _rank_related_role_ids(settings, old_rank)
        target_role_ids = _rank_related_role_ids(settings, new_rank)

        if not target_role_ids:
            await ctx.send(embed=error_embed("Role Not Configured", f"No role mapping exists for **{new_rank}**."))
            return

        missing_role_ids = []
        target_roles = []
        for role_id in target_role_ids:
            role = ctx.guild.get_role(role_id)
            if role is None:
                missing_role_ids.append(role_id)
                continue
            target_roles.append(role)

        if missing_role_ids:
            missing_text = ", ".join(f"`{role_id}`" for role_id in missing_role_ids)
            await ctx.send(embed=error_embed("Role Not Found", f"These promotion roles no longer exist in this server: {missing_text}"))
            return

        removable_role_ids = current_role_ids - target_role_ids
        roles_to_remove = [role for role in user.roles if role.id in removable_role_ids]
        roles_to_add = [role for role in target_roles if role not in user.roles]

        if not roles_to_remove and not roles_to_add:
            await ctx.send(embed=warning_embed(
                "No Role Changes",
                f"{user.mention} already has the expected roles for **{new_rank}**.",
            ))
            return

        try:
            if roles_to_add:
                await user.add_roles(*roles_to_add, reason=f"Promoted by {ctx.author.name}: {reason}")
            if roles_to_remove:
                await user.remove_roles(*roles_to_remove, reason=f"Promoted by {ctx.author.name}: {reason}")
        except discord.Forbidden:
            await ctx.send(embed=error_embed("Missing Permissions", "I don't have permission to update roles for this user."))
            return

        log_embed = discord.Embed(
            title="Police Officer Promoted",
            description=embed_description(
                (
                    f"> **User:** {user_tag(user)}\n"
                    f"> **Promoted By:** {user_tag(ctx.author)}"
                ),
                (
                    f"> **Previous Rank:** {_rank_display(ctx.guild, settings, old_rank)}\n"
                    f"> **New Rank:** {_rank_display(ctx.guild, settings, new_rank)}\n"
                    f"> **Reason:** {reason}"
                ),
                f"> **Date:** <t:{int(time.time())}:f>",
            ),
            color=BLANK_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        log_embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else LAPD_ICON)
        log_embed.set_thumbnail(url=user.display_avatar.url)
        brand_footer(log_embed)

        channel_id = settings.get(channel_setting_key)
        if channel_id:
            promo_channel = self.bot.get_channel(channel_id)
            if promo_channel:
                try:
                    await promo_channel.send(content=user.mention, embed=log_embed)
                except discord.HTTPException:
                    pass

        await ctx.send(embed=success_embed(
            "Promotion Processed",
            f"{user.mention} has been promoted from **{old_rank}** to **{new_rank}**.",
        ))

    @commands.hybrid_command(name="retire", description="Retire a police officer, removing their staff roles.")
    @app_commands.describe(user="The police officer to retire")
    async def retire(self, ctx: commands.Context, user: discord.Member):
        settings = get_guild_settings(ctx.guild.id)

        if not has_setting_permission(ctx.guild.id, "retire_allowed_roles", ctx.author):
            await ctx.send(embed=error_embed("Not Permitted", "You do not have permission to use this command."))
            return

        staff_role_ids = set(settings.get("staff_roles", []))
        if not staff_role_ids:
            await ctx.send(embed=error_embed("Not Configured", "Staff roles have not been configured. Use `/settings` to set them up."))
            return

        user_staff_roles = [r for r in user.roles if r.id in staff_role_ids]
        if not user_staff_roles:
            await ctx.send(embed=error_embed("Not Staff", f"{user.mention} does not have any staff roles."))
            return

        actor_rank = _get_member_highest_rank(ctx.author, settings)
        highest_rank = _get_member_highest_rank(user, settings)

        if not _can_manage_rank(actor_rank, highest_rank):
            await ctx.send(embed=error_embed(
                "Insufficient Rank",
                f"You cannot retire {user.mention} because their rank (**{highest_rank}**) is higher than yours.",
            ))
            return

        entry = {
            "previous_roles": [r.id for r in user_staff_roles],
            "highest_rank": highest_rank,
            "retired_by": ctx.author.id,
            "retired_at": int(time.time()),
        }
        save_retirement(ctx.guild.id, user.id, entry)

        try:
            await user.remove_roles(*user_staff_roles, reason=f"Retired by {ctx.author.name}")
        except discord.Forbidden:
            await ctx.send(embed=error_embed("Missing Permissions", "I don't have permission to remove roles from this user."))
            return

        removed_text = ", ".join(r.mention for r in user_staff_roles)
        log_embed = discord.Embed(
            title="Police Officer Retired",
            description=embed_description(
                (
                    f"> **User:** {user_tag(user)}\n"
                    f"> **Retired By:** {user_tag(ctx.author)}\n"
                    f"> **Highest Rank:** `{highest_rank or 'Unknown'}`"
                ),
                f"> **Roles Removed:** {removed_text}",
                f"> **Date:** <t:{int(time.time())}:f>",
            ),
            color=BLANK_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        log_embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else LAPD_ICON)
        log_embed.set_thumbnail(url=user.display_avatar.url)
        brand_footer(log_embed)

        log_channel_id = settings.get("retirement_log_channel")
        if log_channel_id:
            log_channel = self.bot.get_channel(log_channel_id)
            if log_channel:
                try:
                    await log_channel.send(embed=log_embed)
                except discord.HTTPException:
                    pass

        await ctx.send(embed=success_embed(
            "Retirement Processed",
            f"{user_tag(user)} has been retired. Their roles have been saved for potential reinstatement.",
        ))

    @commands.hybrid_command(name="reinstate", description="Reinstate a retired police officer with a one-rank demotion.")
    @app_commands.describe(user="The retired police officer to reinstate")
    async def reinstate(self, ctx: commands.Context, user: discord.Member):
        settings = get_guild_settings(ctx.guild.id)

        if not has_setting_permission(ctx.guild.id, "retire_allowed_roles", ctx.author):
            await ctx.send(embed=error_embed("Not Permitted", "You do not have permission to use this command."))
            return

        retirement = get_retirement(ctx.guild.id, user.id)
        if not retirement:
            await ctx.send(embed=error_embed("No Record", f"{user_tag(user)} does not have a retirement record."))
            return

        highest_rank = retirement.get("highest_rank")
        rank_roles = settings.get("rank_roles", {})
        actor_rank = _get_member_highest_rank(ctx.author, settings)

        if not _can_manage_rank(actor_rank, highest_rank):
            await ctx.send(embed=error_embed(
                "Insufficient Rank",
                f"You cannot reinstate {user_tag(user)} because their saved rank (**{highest_rank or 'Unknown'}**) is higher than yours.",
            ))
            return

        if not highest_rank or highest_rank not in RANK_ORDER:
            await ctx.send(embed=warning_embed(
                "Manual Handling Required",
                f"{user_tag(user)}'s previous rank (`{highest_rank or 'Unknown'}`) is not in the standard hierarchy. Reinstatement requires further handling.",
            ))
            return

        if highest_rank not in DEMOTION_MAP:
            await ctx.send(embed=warning_embed(
                "Manual Handling Required",
                f"{user_tag(user)}'s previous rank was **{highest_rank}** (lowest in hierarchy). Reinstatement requires further handling.",
            ))
            return

        demoted_rank = DEMOTION_MAP[highest_rank]
        target_role_ids, config_warnings = _get_target_role_ids(settings, retirement, highest_rank, demoted_rank)
        if config_warnings:
            await ctx.send(embed=error_embed("Role Not Configured", " ".join(config_warnings)))
            return

        roles_to_add = []
        missing_role_ids = []
        for role_id in target_role_ids:
            role = ctx.guild.get_role(role_id)
            if role is None:
                missing_role_ids.append(role_id)
                continue
            roles_to_add.append(role)

        if missing_role_ids:
            missing_text = ", ".join(f"`{role_id}`" for role_id in missing_role_ids)
            await ctx.send(embed=error_embed("Role Not Found", f"These reinstatement roles no longer exist in this server: {missing_text}"))
            return

        demoted_role_id = rank_roles.get(demoted_rank)
        demoted_role = ctx.guild.get_role(demoted_role_id) if demoted_role_id else None
        if not demoted_role:
            await ctx.send(embed=error_embed("Role Not Found", f"The role for **{demoted_rank}** no longer exists in this server."))
            return

        try:
            await user.add_roles(*roles_to_add, reason=f"Reinstated by {ctx.author.name} (demoted from {highest_rank})")
        except discord.Forbidden:
            await ctx.send(embed=error_embed("Missing Permissions", "I don't have permission to assign roles to this user."))
            return

        remove_retirement(ctx.guild.id, user.id)

        log_embed = discord.Embed(
            title="Police Officer Reinstated",
            description=embed_description(
                (
                    f"> **User:** {user_tag(user)}\n"
                    f"> **Reinstated By:** {user_tag(ctx.author)}"
                ),
                (
                    f"> **Previous Rank:** `{highest_rank}`\n"
                    f"> **Reinstated As:** {demoted_role.mention} (`{demoted_rank}`)"
                ),
                f"> **Date:** <t:{int(time.time())}:f>",
            ),
            color=BLANK_COLOR,
            timestamp=discord.utils.utcnow(),
        )
        log_embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else LAPD_ICON)
        log_embed.set_thumbnail(url=user.display_avatar.url)
        brand_footer(log_embed)

        log_channel_id = settings.get("retirement_log_channel")
        if log_channel_id:
            log_channel = self.bot.get_channel(log_channel_id)
            if log_channel:
                try:
                    await log_channel.send(embed=log_embed)
                except discord.HTTPException:
                    pass

        await ctx.send(embed=success_embed(
            "Reinstatement Processed",
            (
                f"{user.mention} has been reinstated as {demoted_role.mention} (**{demoted_rank}**), "
                f"demoted from **{highest_rank}**. Roles restored: {', '.join(role.mention for role in roles_to_add)}."
            ),
        ))

    @commands.hybrid_command(name="demote", description="Demote a police officer by one rank.")
    @app_commands.describe(user="The police officer to demote", reason="The reason for the demotion")
    async def demote(self, ctx: commands.Context, user: discord.Member, *, reason: str):
        settings = get_guild_settings(ctx.guild.id)

        if not has_setting_permission(ctx.guild.id, "retire_allowed_roles", ctx.author):
            await ctx.send(embed=error_embed("Not Permitted", "You do not have permission to use this command."))
            return

        channel_id = settings.get("infraction_channel")
        infract_channel = self.bot.get_channel(channel_id) if channel_id else None
        if infract_channel is None:
            await ctx.send(embed=error_embed("Channel Not Found", "The infraction channel could not be found."))
            return

        actor_rank = _get_member_highest_rank(ctx.author, settings)
        highest_rank = _get_member_highest_rank(user, settings)

        if not highest_rank:
            await ctx.send(embed=error_embed("Rank Not Found", f"{user.mention} does not have a configured staff rank."))
            return

        if not _can_manage_rank(actor_rank, highest_rank):
            await ctx.send(embed=error_embed(
                "Insufficient Rank",
                f"You cannot demote {user.mention} because their rank (**{highest_rank}**) is higher than yours.",
            ))
            return

        if highest_rank not in DEMOTION_MAP:
            await ctx.send(embed=warning_embed(
                "Cannot Demote",
                f"{user.mention} is already at the lowest configured rank (**{highest_rank}**).",
            ))
            return

        demoted_rank = DEMOTION_MAP[highest_rank]
        current_role_ids = _rank_related_role_ids(settings, highest_rank)
        target_role_ids = _rank_related_role_ids(settings, demoted_rank)

        if not target_role_ids:
            await ctx.send(embed=error_embed("Role Not Configured", f"No role mapping exists for **{demoted_rank}**."))
            return

        missing_role_ids = []
        target_roles = []
        for role_id in target_role_ids:
            role = ctx.guild.get_role(role_id)
            if role is None:
                missing_role_ids.append(role_id)
                continue
            target_roles.append(role)

        removable_role_ids = current_role_ids - target_role_ids
        roles_to_remove = [role for role in user.roles if role.id in removable_role_ids]
        roles_to_add = [role for role in target_roles if role not in user.roles]

        if missing_role_ids:
            missing_text = ", ".join(f"`{role_id}`" for role_id in missing_role_ids)
            await ctx.send(embed=error_embed("Role Not Found", f"These demotion roles no longer exist in this server: {missing_text}"))
            return

        if not roles_to_remove and not roles_to_add:
            await ctx.send(embed=warning_embed(
                "No Role Changes",
                f"{user.mention} already has the expected roles for **{demoted_rank}**.",
            ))
            return

        try:
            if roles_to_add:
                await user.add_roles(*roles_to_add, reason=f"Demoted by {ctx.author.name}: {reason}")
            if roles_to_remove:
                await user.remove_roles(*roles_to_remove, reason=f"Demoted by {ctx.author.name}: {reason}")
        except discord.Forbidden:
            await ctx.send(embed=error_embed("Missing Permissions", "I don't have permission to update roles for this user."))
            return

        # Demotions are filed like any other infraction so `-lookup` can find them by ID.
        ref_id = new_ref_id()
        message = await infract_channel.send(
            f"<@{user.id}>",
            embed=build_infraction_embed(user, "Demote", reason, ctx.author, ref_id),
            view=copy_id_view(ref_id),
        )
        save_infraction({
            "ref_id": ref_id,
            "guild_id": ctx.guild.id,
            "user_id": user.id,
            "user_name": str(user),
            "action": "Demote",
            "reason": reason,
            "issuer_id": ctx.author.id,
            "issuer_name": str(ctx.author),
            "channel_id": infract_channel.id,
            "message_id": message.id,
            "message_url": message.jump_url,
            "created_at": int(time.time()),
            "appeal": None,
            "status": None,
            "reviewer_id": None,
            "decision_reason": None,
        })

        await ctx.send(embed=success_embed(
            "Demotion Processed",
            f"{user.mention} has been demoted from **{highest_rank}** to **{demoted_rank}**.",
        ))

    @commands.hybrid_command(name="infract2", description="Infracts an Internal Affairs member.")
    @is_infract2_authorized()
    @app_commands.describe(member="The user to infract. Supports a member, user ID, or mention.")
    async def infract2(self, ctx: commands.Context, member: str, punishment: str, *, reason: str):
        await self._infract(ctx, member, punishment, reason, channel_setting_key="ia_infraction_channel", not_found_label="IA infraction")

    @commands.hybrid_command(name="promote", description="Promote a police officer to a new rank.")
    @is_promote_authorized()
    @app_commands.describe(
        user="The police officer to promote",
        new_rank="The rank being promoted to",
        old_rank="The police officer's current rank",
        reason="The reason for the promotion",
    )
    @app_commands.choices(new_rank=RANK_CHOICES, old_rank=OLD_RANK_CHOICES)
    async def promote(self, ctx: commands.Context, user: discord.Member, new_rank: str, old_rank: str, *, reason: str):
        await self._promote(ctx, user, new_rank, old_rank, reason, channel_setting_key="promotion_channel")

    @commands.hybrid_command(name="promote2", description="Promote an Internal Affairs member to a new rank.")
    @is_promote2_authorized()
    @app_commands.describe(
        user="The Internal Affairs member to promote",
        new_rank="The rank being promoted to",
        old_rank="The police officer's current rank",
        reason="The reason for the promotion",
    )
    @app_commands.choices(new_rank=RANK_CHOICES, old_rank=OLD_RANK_CHOICES)
    async def promote2(self, ctx: commands.Context, user: discord.Member, new_rank: str, old_rank: str, *, reason: str):
        await self._promote(ctx, user, new_rank, old_rank, reason, channel_setting_key="ia_promotion_channel")


async def setup(bot):
    await bot.add_cog(StaffManagement(bot))
