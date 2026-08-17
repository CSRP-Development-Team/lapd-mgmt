import discord
from discord.ext import commands
from discord import app_commands
import json
import copy
from pathlib import Path

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON, CHECK, CROSS,
    brand_footer,
)

SETTINGS_FILE = Path(__file__).resolve().parent.parent / "guild_settings.json"
SETTINGS_ALLOWED_MENTIONS = discord.AllowedMentions.none()


def _display_role(guild: discord.Guild, role_id: int | None) -> str:
    if not role_id:
        return "`Not set`"
    role = guild.get_role(int(role_id))
    return role.mention if role else f"`Deleted role ({role_id})`"


def _display_role_list(guild: discord.Guild, role_ids: list[int]) -> str:
    if not role_ids:
        return "`Not set`"
    return ", ".join(_display_role(guild, role_id) for role_id in role_ids)


def _display_channel(guild: discord.Guild, channel_id: int | None) -> str:
    if not channel_id:
        return "`Not set`"
    return f"<#{channel_id}>"

DEFAULT_PERMISSION_ROLE_SETTINGS = {
    "moderation": [
        1137117556348567614,
        1131166127964291172,
        1157648329619021844,
        985228543191548004,
        968847690286903318,
        1331830954972549153,
        1320942467880583259,
        1337512102977605663,
        1337511934769234051,
    ],
    "bot_dev": [1340433106217205903, 968847690286903318, 985228543191548004, 1374173264330625155],
    "role_authorized": [
        1137117556348567614,
        1131166127964291172,
        1157648329619021844,
        985228543191548004,
        968847690286903318,
        1331830954972549153,
    ],
    "support": [1341282970966954024, 1323534294240727131, 1331830954972549153, 1323534294257500161, 1374173264330625155, 1362304603445657611, 1432238694626230283, 946398082462011403, 1220440120658890792, 1458893408151277844],
    "infract_authorized": [],
    "infract2_authorized": [],
    "promote_authorized": [],
    "promote2_authorized": [],
    "deploy_authorized": [],
    "applications": [],
    "tickets": [],
    "quarantine": [],
    "embeds": [],
    "giveaways": [],
    "economy": [],
    "quota": [],
    "documents": [],
}

DEFAULT_PERMISSION_USER_SETTINGS = {
    "moderation": [],
    "bot_dev": [],
    "role_authorized": [],
    "support": [
        1213915425369227334,
        1218053009834246156,
        736978544869113927,
        826930759016120331,
        1220440120658890792,
        1109142957866619013,
        614895781832556585,
        946398082462011403,
        1224798895129890957,
        654110914311618561,
    ],
    "infract_authorized": [],
    "infract2_authorized": [],
    "promote_authorized": [],
    "promote2_authorized": [],
    "deploy_authorized": [],
    "applications": [],
    "tickets": [],
    "quarantine": [],
    "embeds": [],
    "giveaways": [],
    "economy": [],
    "quota": [],
    "documents": [],
}

PERMISSION_ROLE_LABELS = {
    "moderation": "Moderation",
    "bot_dev": "Bot Developers",
    "role_authorized": "Authorized Roles",
    "support": "Support Roles",
    "infract_authorized": "Infractions (/infract)",
    "infract2_authorized": "IA Infractions (/infract2)",
    "promote_authorized": "Promotions (/promote)",
    "promote2_authorized": "IA Promotions (/promote2)",
    "deploy_authorized": "Deployments (/deploy)",
    "applications": "Applications (/applications)",
    "tickets": "Tickets (/tickets)",
    "quarantine": "Quarantine (/quarantine)",
    "embeds": "Embed Builder (/embed)",
    "giveaways": "Giveaways (/giveaway)",
    "economy": "Economy (-payout/-tax)",
    "quota": "Quotas (-quota manage)",
    "documents": "Document Register (-document manage)",
}

PERMISSION_USER_LABELS = {
    "moderation": "Moderation Users",
    "bot_dev": "Bot Developer Users",
    "role_authorized": "Authorized Role Bypass Users",
    "support": "Support Users",
    "infract_authorized": "Infraction Users",
    "infract2_authorized": "IA Infraction Users",
    "promote_authorized": "Promotion Users",
    "promote2_authorized": "IA Promotion Users",
    "deploy_authorized": "Deployment Users",
    "applications": "Application Manager Users",
    "tickets": "Ticket Manager Users",
    "quarantine": "Quarantine Users",
    "embeds": "Embed Builder Users",
    "giveaways": "Giveaway Users",
    "economy": "Economy Users",
    "quota": "Quota Manager Users",
    "documents": "Document Register Users",
}

DEFAULT_SETTINGS = {
    "staff_roles": [],
    "retirement_log_channel": None,
    "infraction_channel": 1160348145989988535,
    "ia_infraction_channel": None,
    "promotion_channel": None,
    "ia_promotion_channel": None,
    "deploy_channel": None,
    "deploy_ping_role": 1208529244255158372,
    "fto_role": None,
    "server_log_channel": None,
    "member_log_channel": None,
    "discord_checks_enabled": True,
    "feedback_enabled": False,
    "feedback_questions": ["Why did you decide to leave?"],
    "retire_allowed_roles": [],
    "rank_roles": {
        "Chief of Police": None,
        "Assistant Chief of Police": None,
        "Deputy Chief of Police": None,
        "Commander": None,
        "Assistant Commander": None,
        "Captain III": None,
        "Captain II": None,
        "Captain I": None,
        "Lieutenant II": None,
        "Lieutenant I": None,
        "Sergeant II": None,
        "Sergeant I": None,
        "Police Officer III+I": None,
        "Police Officer III": None,
        "Police Officer II": None,
        "Police Officer I": None,
    },
    "permission_roles": copy.deepcopy(DEFAULT_PERMISSION_ROLE_SETTINGS),
    "permission_users": copy.deepcopy(DEFAULT_PERMISSION_USER_SETTINGS),
}

RANK_ORDER = list(DEFAULT_SETTINGS["rank_roles"].keys())

CHANNEL_SETTINGS = {
    "retirement_log_channel": "Retirement Log Channel",
    "infraction_channel": "Infraction Channel",
    "ia_infraction_channel": "IA Infraction Channel",
    "promotion_channel": "Promotion Channel",
    "ia_promotion_channel": "IA Promotion Channel",
    "deploy_channel": "Deploy Channel",
    "server_log_channel": "Server Log Channel",
    "member_log_channel": "Member Log Channel",
}

ROLE_LIST_SETTINGS = {
    "staff_roles": "Staff Roles",
    "retire_allowed_roles": "Retire/Reinstate/Demote Permissions",
}

SINGLE_ROLE_SETTINGS = {
    "deploy_ping_role": "Deploy Ping Role",
    "fto_role": "Field Training Officer Role",
}


def _merge_defaults(target: dict, defaults: dict) -> bool:
    changed = False
    for key, value in defaults.items():
        if key not in target:
            target[key] = copy.deepcopy(value)
            changed = True
            continue
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            changed = _merge_defaults(target[key], value) or changed
    return changed


def load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_settings(data: dict):
    with open(SETTINGS_FILE, "w") as f:
        json.dump(data, f, indent=4)


def get_guild_settings(guild_id: int) -> dict:
    data = load_settings()
    key = str(guild_id)
    if key not in data:
        data[key] = copy.deepcopy(DEFAULT_SETTINGS)
        save_settings(data)
    settings = data[key]
    if _merge_defaults(settings, DEFAULT_SETTINGS):
        save_settings(data)
    return settings


def update_guild_setting(guild_id: int, key: str, value):
    data = load_settings()
    gkey = str(guild_id)
    if gkey not in data:
        data[gkey] = copy.deepcopy(DEFAULT_SETTINGS)
    data[gkey][key] = value
    save_settings(data)


def update_rank_role(guild_id: int, rank_name: str, role_id):
    data = load_settings()
    gkey = str(guild_id)
    if gkey not in data:
        data[gkey] = copy.deepcopy(DEFAULT_SETTINGS)
    if "rank_roles" not in data[gkey]:
        data[gkey]["rank_roles"] = copy.deepcopy(DEFAULT_SETTINGS["rank_roles"])
    data[gkey]["rank_roles"][rank_name] = role_id
    save_settings(data)


def has_setting_permission(guild_id: int, setting_key: str, member: discord.Member) -> bool:
    settings = get_guild_settings(guild_id)
    allowed = settings.get(setting_key, [])
    if not allowed:
        return False
    member_role_ids = {r.id for r in member.roles}
    return bool(member_role_ids & set(allowed))


def get_permission_role_ids(guild_id: int, permission_key: str) -> list[int]:
    settings = get_guild_settings(guild_id)
    role_ids = settings.get("permission_roles", {}).get(permission_key, [])
    return [int(role_id) for role_id in role_ids if str(role_id).strip()]


def get_permission_user_ids(guild_id: int, permission_key: str) -> list[int]:
    settings = get_guild_settings(guild_id)
    user_ids = settings.get("permission_users", {}).get(permission_key, [])
    return [int(user_id) for user_id in user_ids if str(user_id).strip()]


def update_permission_role_setting(guild_id: int, permission_key: str, role_ids: list[int]):
    data = load_settings()
    gkey = str(guild_id)
    if gkey not in data:
        data[gkey] = copy.deepcopy(DEFAULT_SETTINGS)
    if "permission_roles" not in data[gkey]:
        data[gkey]["permission_roles"] = copy.deepcopy(DEFAULT_PERMISSION_ROLE_SETTINGS)
    data[gkey]["permission_roles"][permission_key] = sorted({int(role_id) for role_id in role_ids})
    save_settings(data)


def update_permission_user_setting(guild_id: int, permission_key: str, user_ids: list[int]):
    data = load_settings()
    gkey = str(guild_id)
    if gkey not in data:
        data[gkey] = copy.deepcopy(DEFAULT_SETTINGS)
    if "permission_users" not in data[gkey]:
        data[gkey]["permission_users"] = copy.deepcopy(DEFAULT_PERMISSION_USER_SETTINGS)
    data[gkey]["permission_users"][permission_key] = sorted({int(user_id) for user_id in user_ids})
    save_settings(data)


def member_has_permission(member: discord.Member, *, role_keys: list[str] | None = None, user_keys: list[str] | None = None) -> bool:
    settings = get_guild_settings(member.guild.id)
    if user_keys:
        configured_users = settings.get("permission_users", {})
        if any(member.id in {int(user_id) for user_id in configured_users.get(user_key, [])} for user_key in user_keys):
            return True
    if role_keys:
        member_role_ids = {role.id for role in member.roles}
        configured_roles = settings.get("permission_roles", {})
        if any(member_role_ids & {int(role_id) for role_id in configured_roles.get(role_key, [])} for role_key in role_keys):
            return True
    return False


def get_member_highest_rank(member: discord.Member) -> str | None:
    settings = get_guild_settings(member.guild.id)
    role_to_rank = {
        int(role_id): rank
        for rank, role_id in settings.get("rank_roles", {}).items()
        if role_id is not None
    }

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


def member_has_rank_or_higher(member: discord.Member, minimum_rank: str) -> bool:
    if minimum_rank not in RANK_ORDER:
        return False

    highest_rank = get_member_highest_rank(member)
    if highest_rank not in RANK_ORDER:
        return False

    return RANK_ORDER.index(highest_rank) <= RANK_ORDER.index(minimum_rank)


def dashboard_embed(guild: discord.Guild) -> discord.Embed:
    embed = discord.Embed(
        title="Server Settings",
        description=(
            "Use the dropdown below to pick a category, then configure each setting.\n\n"
            "> **Channels** — infraction, promotion, retirement log, and deploy channels\n"
            "> **Roles & Ranks** — staff roles, retire permissions, deploy ping role, rank role mapping\n"
            "> **Permission Checks** — who can use each restricted command\n"
            "> **General** — leave feedback and Discord check toggles"
        ),
        color=BLANK_COLOR,
    )
    embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
    brand_footer(embed)
    return embed


class BaseSettingsView(discord.ui.View):
    def __init__(self, guild: discord.Guild, author: discord.Member, *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.guild = guild
        self.author = author

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("You cannot use this.", ephemeral=True)
            return False
        return True

    def get_embed(self) -> discord.Embed:
        raise NotImplementedError


async def render(response, view: BaseSettingsView):
    await response.edit_message(embed=view.get_embed(), view=view)


class DashboardView(BaseSettingsView):
    def get_embed(self) -> discord.Embed:
        return dashboard_embed(self.guild)

    @discord.ui.select(
        placeholder="Choose a category...",
        options=[
            discord.SelectOption(label="Channels", value="channels", description="Infraction, promotion, log, and deploy channels"),
            discord.SelectOption(label="Roles & Ranks", value="roles", description="Staff roles, retire permissions, rank mapping"),
            discord.SelectOption(label="Permission Checks", value="permissions", description="Who can use each restricted command"),
            discord.SelectOption(label="General", value="general", description="Leave feedback and Discord check toggles"),
        ],
    )
    async def select_category(self, interaction: discord.Interaction, select: discord.ui.Select):
        choice = select.values[0]
        if choice == "channels":
            view = ChannelsMenuView(self.guild, self.author)
        elif choice == "roles":
            view = RolesMenuView(self.guild, self.author)
        elif choice == "permissions":
            view = PermissionConfigMenuView(self.guild, self.author)
        else:
            view = GeneralMenuView(self.guild, self.author)
        await render(interaction.response, view)


class ChannelsMenuView(BaseSettingsView):
    def get_embed(self) -> discord.Embed:
        settings = get_guild_settings(self.guild.id)
        lines = [f"> **{label}:** {_display_channel(self.guild, settings.get(key))}" for key, label in CHANNEL_SETTINGS.items()]
        embed = discord.Embed(
            title="Configure: Channels",
            description="Select a channel setting to configure.\n\n" + "\n".join(lines),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a channel to configure...",
        options=[discord.SelectOption(label=label, value=key) for key, label in CHANNEL_SETTINGS.items()],
    )
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        view = ChannelConfigView(self.guild, self.author, key, CHANNEL_SETTINGS[key], parent=self)
        embed = discord.Embed(title=f"Configure: {CHANNEL_SETTINGS[key]}", description="Select the channel below.", color=BLANK_COLOR)
        brand_footer(embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back to Settings", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, DashboardView(self.guild, self.author))


class RolesMenuView(BaseSettingsView):
    def get_embed(self) -> discord.Embed:
        settings = get_guild_settings(self.guild.id)
        lines = [f"> **{label}:** {_display_role_list(self.guild, settings.get(key, []))}" for key, label in ROLE_LIST_SETTINGS.items()]
        lines.extend(f"> **{label}:** {_display_role(self.guild, settings.get(key))}" for key, label in SINGLE_ROLE_SETTINGS.items())
        embed = discord.Embed(
            title="Configure: Roles & Ranks",
            description="Select a setting to configure.\n\n" + "\n".join(lines),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a setting to configure...",
        options=[
            *[discord.SelectOption(label=label, value=f"list::{key}") for key, label in ROLE_LIST_SETTINGS.items()],
            *[discord.SelectOption(label=label, value=f"single::{key}") for key, label in SINGLE_ROLE_SETTINGS.items()],
            discord.SelectOption(label="Rank Role Mapping", value="rank_roles", description="Map ranks to Discord roles"),
        ],
    )
    async def select_setting(self, interaction: discord.Interaction, select: discord.ui.Select):
        choice = select.values[0]
        if choice == "rank_roles":
            view = RankRolesMenuView(self.guild, self.author)
            await render(interaction.response, view)
            return

        kind, key = choice.split("::", 1)
        if kind == "list":
            label = ROLE_LIST_SETTINGS[key]
            view = RoleConfigView(self.guild, self.author, key, label, parent=self)
            descs = {
                "staff_roles": "Select all roles considered **staff**. These are removed when a user is retired.",
                "retire_allowed_roles": "Select the roles allowed to use **/retire**, **/reinstate**, and **/demote**.",
            }
            embed = discord.Embed(title=f"Configure: {label}", description=descs.get(key, "Select the roles below."), color=BLANK_COLOR)
        else:
            label = SINGLE_ROLE_SETTINGS[key]
            view = SingleRoleConfigView(self.guild, self.author, key, label, parent=self)
            embed = discord.Embed(title=f"Configure: {label}", description="Select the role below.", color=BLANK_COLOR)
        brand_footer(embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back to Settings", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, DashboardView(self.guild, self.author))


class GeneralMenuView(BaseSettingsView):
    def get_embed(self) -> discord.Embed:
        settings = get_guild_settings(self.guild.id)
        discord_checks_on = f"{CHECK} Enabled" if settings.get("discord_checks_enabled", True) else f"{CROSS} Disabled"
        fb_on = f"{CHECK} Enabled" if settings.get("feedback_enabled") else f"{CROSS} Disabled"
        questions = settings.get("feedback_questions", [])
        q_text = "\n".join(f"> `{i + 1}.` {q}" for i, q in enumerate(questions)) or "> None"
        embed = discord.Embed(
            title="Configure: General",
            description=(
                f"> **Discord Checks:** {discord_checks_on}\n"
                f"> **Leave Feedback:** {fb_on}\n"
                f"> **Questions:**\n{q_text}"
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Choose a setting to configure...",
        options=[
            discord.SelectOption(label="Discord Checks Toggle", value="discord_checks_enabled", description="Toggle the automated Discord check loop"),
            discord.SelectOption(label="Leave Feedback Toggle", value="feedback_enabled", description="Toggle leave feedback DMs"),
            discord.SelectOption(label="Leave Feedback Questions", value="feedback_questions", description="Edit the leave feedback questions"),
        ],
    )
    async def select_setting(self, interaction: discord.Interaction, select: discord.ui.Select):
        choice = select.values[0]
        if choice in ("feedback_enabled", "discord_checks_enabled"):
            settings = get_guild_settings(self.guild.id)
            current = settings.get(choice, False if choice == "feedback_enabled" else True)
            view = ToggleView(self.guild, self.author, choice, parent=self)
            status = f"{CHECK} Enabled" if current else f"{CROSS} Disabled"
            title = "Configure: Leave Feedback" if choice == "feedback_enabled" else "Configure: Discord Checks"
            description = (
                f"Currently: **{status}**\n\nWhen enabled, users who leave the server will be DMed feedback questions."
                if choice == "feedback_enabled"
                else f"Currently: **{status}**\n\nWhen enabled, the automated Discord check loop will continue running for this server."
            )
            embed = discord.Embed(title=title, description=description, color=BLANK_COLOR)
            brand_footer(embed)
            await interaction.response.edit_message(embed=embed, view=view)
        else:
            settings = get_guild_settings(self.guild.id)
            questions = settings.get("feedback_questions", [])
            q_text = "\n".join(f"`{i + 1}.` {q}" for i, q in enumerate(questions)) or "None"
            view = QuestionsView(self.guild, self.author, parent=self)
            embed = discord.Embed(
                title="Configure: Leave Feedback Questions",
                description=f"Current questions:\n{q_text}\n\nClick **Edit** to modify (one question per line).",
                color=BLANK_COLOR,
            )
            brand_footer(embed)
            await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back to Settings", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, DashboardView(self.guild, self.author))


class PermissionConfigMenuView(BaseSettingsView):
    def get_embed(self):
        settings = get_guild_settings(self.guild.id)
        role_lines = []
        for key, label in PERMISSION_ROLE_LABELS.items():
            role_count = len(settings.get("permission_roles", {}).get(key, []))
            role_lines.append(f"> **{label}:** `{role_count}` role(s)")
        user_lines = []
        for key, label in PERMISSION_USER_LABELS.items():
            user_count = len(settings.get("permission_users", {}).get(key, []))
            user_lines.append(f"> **{label}:** `{user_count}` user(s)")
        embed = discord.Embed(
            title="Configure: Permission Checks",
            description=(
                "Select a permission rule below to edit who can pass that check.\n\n"
                "**Role-based checks**\n"
                + "\n".join(role_lines)
                + "\n\n**User-based checks**\n"
                + "\n".join(user_lines)
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a permission rule...",
        options=[
            *[discord.SelectOption(label=label, value=f"role::{key}", description=f"Configure roles for {label.lower()} checks") for key, label in PERMISSION_ROLE_LABELS.items()],
            *[discord.SelectOption(label=label, value=f"user::{key}", description=f"Configure users for {label.lower()} checks") for key, label in PERMISSION_USER_LABELS.items()],
        ],
    )
    async def permission_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        choice = select.values[0]
        kind, key = choice.split("::", 1)
        if kind == "role":
            view = PermissionRoleConfigView(self.guild, self.author, key, PERMISSION_ROLE_LABELS[key])
            embed = discord.Embed(
                title=f"Configure Roles: {PERMISSION_ROLE_LABELS[key]}",
                description="Select the roles that should satisfy this permission check.",
                color=BLANK_COLOR,
            )
        else:
            view = PermissionUsersView(self.guild, self.author, key, PERMISSION_USER_LABELS[key])
            embed = view.get_embed()
        brand_footer(embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back to Settings", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, DashboardView(self.guild, self.author))


class PermissionRoleConfigView(BaseSettingsView):
    def __init__(self, guild, author, permission_key, label):
        super().__init__(guild, author, timeout=120)
        self.permission_key = permission_key
        self.label = label
        self.selected_roles = list(get_permission_role_ids(guild.id, permission_key))

        current_roles = [guild.get_role(role_id) for role_id in self.selected_roles]
        current_roles = [role for role in current_roles if role is not None][:25]
        for child in self.children:
            if isinstance(child, discord.ui.RoleSelect):
                child.default_values = current_roles
                break

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Configure Roles: {self.label}",
            description="Select the roles that should satisfy this permission check.",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select roles...", min_values=0, max_values=25)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_roles = [role.id for role in select.values]
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=2)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_permission_role_setting(self.guild.id, self.permission_key, self.selected_roles)
        view = PermissionConfigMenuView(self.guild, self.author)
        await render(interaction.response, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = PermissionConfigMenuView(self.guild, self.author)
        await render(interaction.response, view)


class PermissionUsersModal(discord.ui.Modal):
    user_ids = discord.ui.TextInput(
        label="Discord user IDs",
        style=discord.TextStyle.paragraph,
        placeholder="One user ID per line or comma-separated",
        required=False,
        max_length=1000,
    )

    def __init__(self, guild, author, permission_key, label, original_message):
        super().__init__(title=f"Edit Users: {label}")
        self.guild = guild
        self.author = author
        self.permission_key = permission_key
        self.label = label
        self.original_message = original_message
        current_users = get_permission_user_ids(guild.id, permission_key)
        self.user_ids.default = "\n".join(str(user_id) for user_id in current_users)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.user_ids.value.replace(",", "\n")
        parsed_user_ids = []
        for value in raw.splitlines():
            value = value.strip()
            if not value:
                continue
            if not value.isdigit():
                await interaction.response.send_message(f"`{value}` is not a valid Discord user ID.", ephemeral=True)
                return
            parsed_user_ids.append(int(value))
        update_permission_user_setting(self.guild.id, self.permission_key, parsed_user_ids)
        await interaction.response.defer()
        view = PermissionConfigMenuView(self.guild, self.author)
        await self.original_message.edit(embed=view.get_embed(), view=view)


class PermissionUsersView(BaseSettingsView):
    def __init__(self, guild, author, permission_key, label):
        super().__init__(guild, author, timeout=120)
        self.permission_key = permission_key
        self.label = label

    def get_embed(self):
        current_users = get_permission_user_ids(self.guild.id, self.permission_key)
        description = "\n".join(f"> `{user_id}`" for user_id in current_users) or "> None"
        embed = discord.Embed(
            title=f"Configure Users: {self.label}",
            description=f"Current allowed users:\n{description}\n\nClick **Edit Users** to update the list.",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Users", style=discord.ButtonStyle.primary)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = PermissionUsersModal(self.guild, self.author, self.permission_key, self.label, interaction.message)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = PermissionConfigMenuView(self.guild, self.author)
        await render(interaction.response, view)


class RoleConfigView(BaseSettingsView):
    def __init__(self, guild, author, setting_key, label, parent: BaseSettingsView | None = None):
        super().__init__(guild, author, timeout=120)
        self.setting_key = setting_key
        self.label = label
        self.parent = parent
        settings = get_guild_settings(guild.id)
        self.selected_roles = list(settings.get(setting_key, []))

        current_roles = [guild.get_role(role_id) for role_id in self.selected_roles]
        current_roles = [role for role in current_roles if role is not None][:25]
        for child in self.children:
            if isinstance(child, discord.ui.RoleSelect):
                child.default_values = current_roles
                break

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"Configure: {self.label}", description="Select the roles below.", color=BLANK_COLOR)
        brand_footer(embed)
        return embed

    def _parent_view(self) -> BaseSettingsView:
        return self.parent or RolesMenuView(self.guild, self.author)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select roles...", min_values=1, max_values=25)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_roles = [r.id for r in select.values]
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=2)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.selected_roles:
            await interaction.response.send_message("Select at least one role first.", ephemeral=True)
            return
        update_guild_setting(self.guild.id, self.setting_key, self.selected_roles)
        await render(interaction.response, self._parent_view())

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, self._parent_view())


class SingleRoleConfigView(BaseSettingsView):
    def __init__(self, guild, author, setting_key, label, parent: BaseSettingsView | None = None):
        super().__init__(guild, author, timeout=120)
        self.setting_key = setting_key
        self.label = label
        self.parent = parent
        settings = get_guild_settings(guild.id)
        self.selected_role = settings.get(setting_key)

        current_role = guild.get_role(self.selected_role) if self.selected_role else None
        for child in self.children:
            if isinstance(child, discord.ui.RoleSelect):
                child.default_values = [current_role] if current_role is not None else []
                break

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"Configure: {self.label}", description="Select the role below.", color=BLANK_COLOR)
        brand_footer(embed)
        return embed

    def _parent_view(self) -> BaseSettingsView:
        return self.parent or RolesMenuView(self.guild, self.author)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select a role...", min_values=1, max_values=1)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_role = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=2)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.selected_role is None:
            await interaction.response.send_message("Select a role first.", ephemeral=True)
            return
        update_guild_setting(self.guild.id, self.setting_key, self.selected_role)
        await render(interaction.response, self._parent_view())

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, self._parent_view())


class ChannelConfigView(BaseSettingsView):
    def __init__(self, guild, author, setting_key, label, parent: BaseSettingsView | None = None):
        super().__init__(guild, author, timeout=120)
        self.setting_key = setting_key
        self.label = label
        self.parent = parent
        self.selected_channel = None

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"Configure: {self.label}", description="Select the channel below.", color=BLANK_COLOR)
        brand_footer(embed)
        return embed

    def _parent_view(self) -> BaseSettingsView:
        return self.parent or ChannelsMenuView(self.guild, self.author)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Select a channel...", channel_types=[discord.ChannelType.text])
    async def channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        self.selected_channel = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=2)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.selected_channel is None:
            await interaction.response.send_message("Select a channel first.", ephemeral=True)
            return
        update_guild_setting(self.guild.id, self.setting_key, self.selected_channel)
        await render(interaction.response, self._parent_view())

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, self._parent_view())


class ToggleView(BaseSettingsView):
    def __init__(self, guild, author, setting_key, parent: BaseSettingsView | None = None):
        super().__init__(guild, author, timeout=120)
        self.setting_key = setting_key
        self.parent = parent

    def get_embed(self) -> discord.Embed:
        settings = get_guild_settings(self.guild.id)
        current = settings.get(self.setting_key, False if self.setting_key == "feedback_enabled" else True)
        status = f"{CHECK} Enabled" if current else f"{CROSS} Disabled"
        embed = discord.Embed(title="Configure Toggle", description=f"Currently: **{status}**", color=BLANK_COLOR)
        brand_footer(embed)
        return embed

    def _parent_view(self) -> BaseSettingsView:
        return self.parent or GeneralMenuView(self.guild, self.author)

    @discord.ui.button(label="Enable", style=discord.ButtonStyle.green)
    async def enable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_guild_setting(self.guild.id, self.setting_key, True)
        await render(interaction.response, self._parent_view())

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.danger)
    async def disable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_guild_setting(self.guild.id, self.setting_key, False)
        await render(interaction.response, self._parent_view())

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, self._parent_view())


class QuestionsModal(discord.ui.Modal, title="Edit Feedback Questions"):
    questions_input = discord.ui.TextInput(
        label="Questions (one per line)",
        style=discord.TextStyle.paragraph,
        placeholder="Why did you decide to leave?\nWhat could we improve?\nWould you consider returning?",
        required=True,
        max_length=1000,
    )

    def __init__(self, guild, author, current_questions, original_message, parent: BaseSettingsView | None = None):
        super().__init__()
        self.guild = guild
        self.author = author
        self.original_message = original_message
        self.parent = parent
        if current_questions:
            self.questions_input.default = "\n".join(current_questions)

    async def on_submit(self, interaction: discord.Interaction):
        questions = [q.strip() for q in self.questions_input.value.split("\n") if q.strip()]
        update_guild_setting(self.guild.id, "feedback_questions", questions)
        await interaction.response.defer()
        view = self.parent or GeneralMenuView(self.guild, self.author)
        await self.original_message.edit(embed=view.get_embed(), view=view)


class QuestionsView(BaseSettingsView):
    def __init__(self, guild, author, parent: BaseSettingsView | None = None):
        super().__init__(guild, author, timeout=120)
        self.parent = parent

    def get_embed(self) -> discord.Embed:
        settings = get_guild_settings(self.guild.id)
        questions = settings.get("feedback_questions", [])
        q_text = "\n".join(f"`{i + 1}.` {q}" for i, q in enumerate(questions)) or "None"
        embed = discord.Embed(
            title="Configure: Leave Feedback Questions",
            description=f"Current questions:\n{q_text}\n\nClick **Edit** to modify (one question per line).",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    def _parent_view(self) -> BaseSettingsView:
        return self.parent or GeneralMenuView(self.guild, self.author)

    @discord.ui.button(label="Edit Questions", style=discord.ButtonStyle.primary)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        settings = get_guild_settings(self.guild.id)
        questions = settings.get("feedback_questions", [])
        modal = QuestionsModal(self.guild, self.author, questions, interaction.message, parent=self._parent_view())
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, self._parent_view())


class RankRolesMenuView(BaseSettingsView):
    def get_embed(self):
        settings = get_guild_settings(self.guild.id)
        rank_roles = settings.get("rank_roles", {})
        lines = []
        for rank in RANK_ORDER:
            rid = rank_roles.get(rank)
            lines.append(f"> **{rank}:** {_display_role(self.guild, rid)}")
        embed = discord.Embed(
            title="Configure: Rank Roles",
            description="Select a rank below to assign its Discord role.\n\n" + "\n".join(lines),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a rank to configure...",
        options=[discord.SelectOption(label=rank, value=rank) for rank in RANK_ORDER],
    )
    async def rank_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        rank = select.values[0]
        view = SingleRankRoleView(self.guild, self.author, rank)
        embed = discord.Embed(
            title=f"Set Role for: {rank}",
            description="Select the Discord role that corresponds to this rank.",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="Back to Roles & Ranks", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, RolesMenuView(self.guild, self.author))


class SingleRankRoleView(BaseSettingsView):
    def __init__(self, guild, author, rank_name):
        super().__init__(guild, author, timeout=120)
        self.rank_name = rank_name
        settings = get_guild_settings(guild.id)
        rank_roles = settings.get("rank_roles", {})
        self.selected_role = rank_roles.get(rank_name)

        current_role = guild.get_role(self.selected_role) if self.selected_role else None
        for child in self.children:
            if isinstance(child, discord.ui.RoleSelect):
                child.default_values = [current_role] if current_role is not None else []
                break

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(title=f"Set Role for: {self.rank_name}", description="Select the Discord role that corresponds to this rank.", color=BLANK_COLOR)
        brand_footer(embed)
        return embed

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Select the role for this rank...", min_values=1, max_values=1)
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        self.selected_role = select.values[0].id
        await interaction.response.defer()

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=2)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.selected_role is None:
            await interaction.response.send_message("Select a role first.", ephemeral=True)
            return
        update_rank_role(self.guild.id, self.rank_name, self.selected_role)
        await render(interaction.response, RankRolesMenuView(self.guild, self.author))

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=2)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        update_rank_role(self.guild.id, self.rank_name, None)
        await render(interaction.response, RankRolesMenuView(self.guild, self.author))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction.response, RankRolesMenuView(self.guild, self.author))


class Settings(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @commands.hybrid_command(name="setup", description="Run the initial server setup wizard.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def setup_cmd(self, ctx: commands.Context):
        get_guild_settings(ctx.guild.id)

        view = DashboardView(ctx.guild, ctx.author)
        embed = discord.Embed(
            title="Server Setup",
            description=(
                "Welcome to the setup wizard! Use the dropdown below to configure each setting, "
                "organized by category.\n\n"
                "You should configure the following for all features to work:\n"
                "> `1.` **Channels** — infraction, IA infraction, promotion, IA promotion, deploy, and retirement log channels\n"
                "> `2.` **Roles & Ranks** — staff roles, retire/reinstate/demote permissions, deploy ping role, rank role mapping\n"
                "> `3.` **Permission Checks** — who can use each restricted command\n"
                "> `4.` **General** — leave feedback and Discord check toggles\n"
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name="LAPD Management", icon_url=LAPD_ICON)
        brand_footer(embed)
        await ctx.send(embed=embed, view=view, allowed_mentions=SETTINGS_ALLOWED_MENTIONS)

    @commands.hybrid_command(name="settings", description="View and manage server settings.")
    @commands.has_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def settings_cmd(self, ctx: commands.Context):
        view = DashboardView(ctx.guild, ctx.author)
        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=SETTINGS_ALLOWED_MENTIONS)


async def setup(bot):
    await bot.add_cog(Settings(bot))
