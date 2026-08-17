import boto3
import discord
from discord.ext import commands, tasks
from discord import app_commands
import asyncio
import copy
import html
import io
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Union

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON, MANAGEMENT_LOG_CHANNEL_ID,
    brand_footer, success_embed, error_embed, warning_embed, info_embed,
    embed_description, user_tag, generalised_interaction_check_failure,
)
from cogs.settings import get_permission_role_ids, get_permission_user_ids
from lib.transcript_host import read_archive, store_archive, store_transcript, transcript_url

# Imported lazily-ish: config imports cogs.settings, never cogs.tickets, so this is safe.
from config import (
    AWS_ACCESS_KEY_ID, AWS_REGION, AWS_SECRET_ACCESS_KEY, S3_BUCKET_NAME,
    is_bot_admin,
)

TICKETS_FILE = Path(__file__).resolve().parent.parent / "tickets.json"
TICKET_DATA_FILE = Path(__file__).resolve().parent.parent / "ticket_data.json"

NO_MENTIONS = discord.AllowedMentions.none()
PING_MENTIONS = discord.AllowedMentions(roles=True, users=True)

MAX_FORM_QUESTIONS = 5
MAX_PANEL_BUTTONS = 25
CLOSE_DELETE_DELAY = 5
TRANSCRIPT_MESSAGE_LIMIT = 5000

DEFAULT_NAMING_SCHEME = "ticket-{id}"
NAMING_PLACEHOLDERS = "`{id}`, `{username}`, `{nickname}`, `{panel}`"

MAX_CHANNEL_NAME = 100
# Discord strips these from channel names, so drop them rather than let the stored
# name drift away from what the channel is actually called.
CHANNEL_NAME_BANNED = frozenset('@#:`"\'\\?%*<>|~^{}[]()!$&=+,.;\x00')
CHANNEL_NAME_SPACE_RE = re.compile(r"[\s/]+")
# Zero-width joiner, variation selectors, and skin-tone modifiers: the glue inside
# multi-codepoint emoji such as 👩‍🚒 or 👍🏽.
CHANNEL_NAME_JOINERS = frozenset(
    "\u200d\ufe0f\ufe0e" + "".join(chr(code) for code in range(0x1F3FB, 0x1F400))
)

DEFAULT_WELCOME_MESSAGE = (
    "Thank you for contacting support, {user_mention}.\n"
    "Please describe your issue and a member of our team will be with you shortly."
)

BUTTON_STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}

BUTTON_STYLE_LABELS = {
    "primary": "Blurple",
    "secondary": "Grey",
    "success": "Green",
    "danger": "Red",
}

QUESTION_STYLES = {
    "short": "Short Text",
    "paragraph": "Paragraph",
}

DEFAULT_CONFIG = {
    "support_roles": [],
    "support_users": [],
    "admin_roles": [],
    "blacklisted_roles": [],
    "blacklisted_users": [],
    "category": None,
    "transcript_channel": None,
    "log_channel": None,
    "naming_scheme": DEFAULT_NAMING_SCHEME,
    "max_open_per_user": 3,
    "close_confirmation": True,
    "dm_transcript": True,
    "claim_restricts": False,
    "open_command_enabled": True,
    "auto_close_after": 0,
}

DEFAULT_PANEL = {
    "id": "",
    "name": "",
    "title": "Support Ticket",
    "description": "Click the button below to open a ticket.",
    "colour": BLANK_COLOR,
    "channel": None,
    "message_id": None,
    "message_channel_id": None,
    "category": None,
    "support_roles": [],
    "support_users": [],
    "ping_roles": [],
    "mention_opener": True,
    "welcome_message": DEFAULT_WELCOME_MESSAGE,
    "naming_scheme": None,
    "max_open_per_user": None,
    "transcript_channel": None,
    "form": [],
    "button_label": "Open Ticket",
    "button_emoji": None,
    "button_style": "primary",
    "image": None,
    "footer": None,
    "disabled": False,
    "created_at": 0,
}

DEFAULT_MULTIPANEL = {
    "id": "",
    "name": "",
    "description": "Select an option below to open a ticket.",
    "channel": None,
    "panels": [],
    "style": "button",
    "message_id": None,
    "message_channel_id": None,
    "image": None,
    "footer": None,
    "created_at": 0,
}

DEFAULT_TICKET = {
    "id": 0,
    "guild_id": 0,
    "channel_id": 0,
    "panel_id": None,
    "opener_id": 0,
    "open": True,
    "created_at": 0,
    "closed_at": None,
    "closed_by": None,
    "close_reason": None,
    "claimed_by": None,
    "claimed_at": None,
    "quota_excluded": False,
    "subject": None,
    "message_id": None,
    "added_users": [],
    "added_roles": [],
    "removed_users": [],
    "removed_roles": [],
    "form_answers": [],
    "close_request": None,
    "channel_name": "",
    "last_activity": 0,
    "speakers": [],
    "transcript_url": None,
    "transcript_archive": None,
    "message_count": 0,
    "autoclose_exempt": False,
}

FRIDAY = 4  # datetime.weekday() index, for the weekly stats reset

# How long a ticket may sit without anybody speaking before it closes itself. Guilds
# can override the wait through `auto_close_after`; `-autoclose exclude` opts a single
# ticket out of it entirely.
DEFAULT_AUTO_CLOSE_AFTER = 48 * 60 * 60
AUTO_CLOSE_REASON = "Autoclosed due to inactivity"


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


def load_tickets() -> dict:
    return _read_json(TICKETS_FILE)


def save_tickets(data: dict):
    _write_json(TICKETS_FILE, data)


def load_ticket_data() -> dict:
    return _read_json(TICKET_DATA_FILE)


def save_ticket_data(data: dict):
    _write_json(TICKET_DATA_FILE, data)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("config", {})
    bucket.setdefault("panels", {})
    bucket.setdefault("multipanels", {})
    return bucket


def _data_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("tickets", {})
    bucket.setdefault("channels", {})
    bucket.setdefault("counter", 0)
    bucket.setdefault("stats", {})
    # Channel ID -> ticket ID, for transcripts that are currently reopened read-only.
    bucket.setdefault("transcript_views", {})
    return bucket


# --- Staff statistics ------------------------------------------------------
#
# Weekly and monthly figures are never zeroed on a timer. Instead every claim and
# every first message in a ticket is stored with its timestamp, and a lookup counts
# the events that fall after the current period's start. A restart, an outage, or a
# late-running task therefore cannot lose or double-count a reset, and the all-time
# totals — kept as plain counters — carry on regardless.

STATS_RETENTION = 60 * 60 * 24 * 45  # long enough to cover any monthly window


def _stats_entry(bucket: dict, user_id: int) -> dict:
    entry = bucket["stats"].setdefault(str(user_id), {})
    entry.setdefault("claims", [])
    entry.setdefault("claims_all", 0)
    entry.setdefault("speaks", [])
    entry.setdefault("speaks_all", 0)
    # `-quota exclude` files the excluded claim's own timestamp here rather than editing
    # the claim list, so the claim still shows in `-stats` while the quota ignores it.
    entry.setdefault("excluded", [])
    entry.setdefault("excluded_all", 0)
    return entry


def _prune_events(timestamps: list, now: int) -> list:
    cutoff = now - STATS_RETENTION
    return [stamp for stamp in timestamps if isinstance(stamp, (int, float)) and stamp >= cutoff]


def record_claim(guild_id: int, user_id: int, *, excluded: bool = False) -> int:
    """Count a ticket claim against ``user_id``. Returns when it was counted.

    A claim on a ticket that has already been excluded from quota is filed as excluded
    straight away, so re-claiming an excluded ticket cannot quietly put it back on
    somebody's quota.
    """
    now = int(time.time())
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    entry = _stats_entry(bucket, user_id)
    entry["claims"] = _prune_events(entry["claims"], now) + [now]
    entry["claims_all"] = int(entry["claims_all"]) + 1
    if excluded:
        entry["excluded"] = _prune_events(entry["excluded"], now) + [now]
        entry["excluded_all"] = int(entry["excluded_all"]) + 1
    save_ticket_data(data)
    return now


def set_quota_exclusion(ticket: dict, *, excluded: bool) -> bool:
    """Take one ticket off — or put it back on — the claimer's quota.

    Returns ``False`` when nothing changed, which is what happens if the ticket is
    already in the state asked for.
    """
    if bool(ticket.get("quota_excluded")) == excluded:
        return False

    now = int(time.time())
    claimed_at = int(ticket.get("claimed_at") or ticket.get("created_at") or now)
    claimer_id = ticket.get("claimed_by")

    data = load_ticket_data()
    bucket = _data_bucket(data, int(ticket["guild_id"]))
    if claimer_id:
        entry = _stats_entry(bucket, int(claimer_id))
        events = list(entry["excluded"])
        if excluded:
            events.append(claimed_at)
            entry["excluded_all"] = int(entry["excluded_all"]) + 1
        elif claimed_at in events:
            events.remove(claimed_at)
            entry["excluded_all"] = max(0, int(entry["excluded_all"]) - 1)
        entry["excluded"] = _prune_events(events, now)

    ticket["quota_excluded"] = excluded
    stored = bucket["tickets"].get(str(ticket["id"]))
    if stored is not None:
        stored["quota_excluded"] = excluded
    save_ticket_data(data)
    return True


def _net_claims(entry: dict, since: Optional[float] = None) -> int:
    """Claims that count towards quota: everything claimed, less what was excluded."""
    if since is None:
        return max(0, int(entry.get("claims_all") or 0) - int(entry.get("excluded_all") or 0))
    claims = sum(
        1 for stamp in entry.get("claims") or [] if isinstance(stamp, (int, float)) and stamp >= since
    )
    excluded = sum(
        1 for stamp in entry.get("excluded") or [] if isinstance(stamp, (int, float)) and stamp >= since
    )
    return max(0, claims - excluded)


def record_speaker(ticket: dict, user_id: int) -> bool:
    """Count the first time ``user_id`` speaks in ``ticket``. Returns False if already counted."""
    speakers = ticket.setdefault("speakers", [])
    if user_id in speakers:
        return False
    speakers.append(user_id)

    now = int(time.time())
    data = load_ticket_data()
    bucket = _data_bucket(data, ticket["guild_id"])
    entry = _stats_entry(bucket, user_id)
    entry["speaks"] = _prune_events(entry["speaks"], now) + [now]
    entry["speaks_all"] = int(entry["speaks_all"]) + 1

    # Persist the ticket's speaker list in the same write, so a crash can never leave
    # the counter incremented for a ticket that does not remember being spoken in.
    stored = bucket["tickets"].get(str(ticket["id"]))
    if stored is not None:
        stored["speakers"] = speakers
    save_ticket_data(data)
    return True


def week_period_start(now: datetime) -> datetime:
    """Start of the current stats week: the most recent Friday 23:59 GMT.

    Quota weeks run Friday 23:59 to Friday 23:59, so everything claimed before the
    cut-off belongs to the week that is ending.
    """
    start = now.replace(hour=23, minute=59, second=0, microsecond=0)
    start -= timedelta(days=(now.weekday() - FRIDAY) % 7)
    if start > now:
        start -= timedelta(days=7)
    return start


def month_period_start(now: datetime) -> datetime:
    """Start of the current stats month: the most recent 1st of the month, 22:00 GMT."""
    start = now.replace(day=1, hour=22, minute=0, second=0, microsecond=0)
    if start > now:
        start = (start - timedelta(days=1)).replace(day=1)
    return start


def month_period_end(start: datetime) -> datetime:
    """When the month starting at ``start`` rolls over — the next 1st, 22:00 GMT."""
    return (start + timedelta(days=32)).replace(day=1)


def get_staff_stats(guild_id: int, user_id: int) -> dict:
    """Claim and participation counts for one member, by period."""
    bucket = _data_bucket(load_ticket_data(), guild_id)
    entry = bucket["stats"].get(str(user_id)) or {}
    speaks = entry.get("speaks") or []

    now = datetime.now(timezone.utc)
    week_start = week_period_start(now)
    month_start = month_period_start(now)
    week, month = week_start.timestamp(), month_start.timestamp()

    return {
        "week_claims": _net_claims(entry, week),
        "week_speaks": sum(1 for stamp in speaks if stamp >= week),
        "month_claims": _net_claims(entry, month),
        "month_speaks": sum(1 for stamp in speaks if stamp >= month),
        "all_claims": _net_claims(entry),
        "all_speaks": int(entry.get("speaks_all") or 0),
        "week_start": week_start,
        "month_start": month_start,
        "week_reset": week_start + timedelta(days=7),
        "month_reset": month_period_end(month_start),
    }


def week_claim_counts(guild_id: int) -> dict[int, int]:
    """Every member's claim count for the current quota week, in one read.

    ``get_staff_stats`` re-reads the whole file per member, which is far too much work
    for a quota sweep over a division.
    """
    bucket = _data_bucket(load_ticket_data(), guild_id)
    week = week_period_start(datetime.now(timezone.utc)).timestamp()
    return {int(user_id): _net_claims(entry, week) for user_id, entry in bucket["stats"].items()}


def new_id() -> str:
    return secrets.token_hex(4)


def _merged(defaults: dict, stored: dict) -> dict:
    merged = copy.deepcopy(defaults)
    merged.update(stored or {})
    return merged


# --- Config ----------------------------------------------------------------

def get_config(guild_id: int) -> dict:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    return _merged(DEFAULT_CONFIG, bucket["config"])


def update_config(guild_id: int, key: str, value) -> dict:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    config = _merged(DEFAULT_CONFIG, bucket["config"])
    config[key] = value
    bucket["config"] = config
    save_tickets(data)
    return config


# --- Panels ----------------------------------------------------------------

def list_panels(guild_id: int) -> list[dict]:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    panels = [_merged(DEFAULT_PANEL, panel) for panel in bucket["panels"].values()]
    panels.sort(key=lambda panel: panel.get("created_at", 0))
    return panels


def get_panel(guild_id: int, panel_id: str) -> Optional[dict]:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    panel = bucket["panels"].get(panel_id)
    if panel is None:
        return None
    return _merged(DEFAULT_PANEL, panel)


def find_panel_by_name(guild_id: int, name: str) -> Optional[dict]:
    lowered = (name or "").strip().lower()
    for panel in list_panels(guild_id):
        if panel["name"].lower() == lowered:
            return panel
    return None


def save_panel(guild_id: int, panel: dict):
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    bucket["panels"][panel["id"]] = panel
    save_tickets(data)


def delete_panel(guild_id: int, panel_id: str):
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    bucket["panels"].pop(panel_id, None)
    for multipanel in bucket["multipanels"].values():
        if panel_id in multipanel.get("panels", []):
            multipanel["panels"] = [pid for pid in multipanel["panels"] if pid != panel_id]
    save_tickets(data)


def create_panel(guild_id: int, name: str) -> dict:
    panel = copy.deepcopy(DEFAULT_PANEL)
    panel["id"] = new_id()
    panel["name"] = name
    panel["title"] = name
    panel["created_at"] = int(time.time())
    save_panel(guild_id, panel)
    return panel


def update_panel_field(guild_id: int, panel_id: str, key: str, value) -> Optional[dict]:
    panel = get_panel(guild_id, panel_id)
    if panel is None:
        return None
    panel[key] = value
    save_panel(guild_id, panel)
    return panel


# --- Multi-panels ----------------------------------------------------------

def list_multipanels(guild_id: int) -> list[dict]:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    panels = [_merged(DEFAULT_MULTIPANEL, panel) for panel in bucket["multipanels"].values()]
    panels.sort(key=lambda panel: panel.get("created_at", 0))
    return panels


def get_multipanel(guild_id: int, multipanel_id: str) -> Optional[dict]:
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    multipanel = bucket["multipanels"].get(multipanel_id)
    if multipanel is None:
        return None
    return _merged(DEFAULT_MULTIPANEL, multipanel)


def save_multipanel(guild_id: int, multipanel: dict):
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    bucket["multipanels"][multipanel["id"]] = multipanel
    save_tickets(data)


def delete_multipanel(guild_id: int, multipanel_id: str):
    data = load_tickets()
    bucket = _guild_bucket(data, guild_id)
    bucket["multipanels"].pop(multipanel_id, None)
    save_tickets(data)


def create_multipanel(guild_id: int, name: str) -> dict:
    multipanel = copy.deepcopy(DEFAULT_MULTIPANEL)
    multipanel["id"] = new_id()
    multipanel["name"] = name
    multipanel["created_at"] = int(time.time())
    save_multipanel(guild_id, multipanel)
    return multipanel


# --- Tickets ---------------------------------------------------------------

def next_ticket_id(guild_id: int) -> int:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    bucket["counter"] = int(bucket.get("counter", 0)) + 1
    save_ticket_data(data)
    return bucket["counter"]


def save_ticket(ticket: dict):
    data = load_ticket_data()
    bucket = _data_bucket(data, ticket["guild_id"])
    bucket["tickets"][str(ticket["id"])] = ticket
    channel_key = str(ticket["channel_id"])
    if ticket.get("open"):
        bucket["channels"][channel_key] = ticket["id"]
    else:
        bucket["channels"].pop(channel_key, None)
    save_ticket_data(data)


def get_ticket(guild_id: int, ticket_id: int) -> Optional[dict]:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    ticket = bucket["tickets"].get(str(ticket_id))
    if ticket is None:
        return None
    return _merged(DEFAULT_TICKET, ticket)


def get_ticket_by_channel(guild_id: int, channel_id: int) -> Optional[dict]:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    ticket_id = bucket["channels"].get(str(channel_id))
    if ticket_id is None:
        return None
    ticket = bucket["tickets"].get(str(ticket_id))
    if ticket is None:
        return None
    return _merged(DEFAULT_TICKET, ticket)


def list_tickets(
    guild_id: int,
    *,
    opener_id: Optional[int] = None,
    only_open: Optional[bool] = None,
) -> list[dict]:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    tickets = []
    for stored in bucket["tickets"].values():
        ticket = _merged(DEFAULT_TICKET, stored)
        if opener_id is not None and ticket["opener_id"] != opener_id:
            continue
        if only_open is not None and bool(ticket.get("open")) is not only_open:
            continue
        tickets.append(ticket)
    tickets.sort(key=lambda ticket: ticket.get("id", 0))
    return tickets


def count_open_tickets(guild_id: int, opener_id: int, panel_id: Optional[str] = None) -> int:
    total = 0
    for ticket in list_tickets(guild_id, opener_id=opener_id, only_open=True):
        if panel_id is not None and ticket.get("panel_id") != panel_id:
            continue
        total += 1
    return total


# --- Formatting helpers ----------------------------------------------------

def format_message(template: str, **values) -> str:
    result = template or ""
    for key, value in values.items():
        result = result.replace("{" + key + "}", str(value))
    return result


def truncate(value: str, limit: int) -> str:
    value = value or ""
    if len(value) <= limit:
        return value
    return value[: limit - 3] + "..."


def _display_channel(guild: discord.Guild, channel_id: int | None) -> str:
    if not channel_id:
        return "`Not set`"
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return f"`Deleted channel ({channel_id})`"
    if isinstance(channel, discord.CategoryChannel):
        return f"`{channel.name}`"
    return channel.mention


def _display_roles(guild: discord.Guild, role_ids: list[int]) -> str:
    if not role_ids:
        return "`Not set`"
    parts = []
    for role_id in role_ids:
        role = guild.get_role(int(role_id))
        parts.append(role.mention if role else f"`Deleted role ({role_id})`")
    return ", ".join(parts)


def _display_users(user_ids: list[int]) -> str:
    if not user_ids:
        return "`Not set`"
    return ", ".join(f"<@{user_id}>" for user_id in user_ids)


def _duration_text(seconds: int) -> str:
    seconds = int(seconds or 0)
    if seconds <= 0:
        return "0s"
    units = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))
    parts = []
    for label, size in units:
        if seconds >= size:
            value, seconds = divmod(seconds, size)
            parts.append(f"{value}{label}")
    return " ".join(parts)


DURATION_PATTERN = re.compile(r"(\d+)\s*([smhdw]?)", re.IGNORECASE)
DURATION_UNITS = {"": 60, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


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


def sanitize_channel_name(raw: str) -> str:
    """Turn free text into a channel name, keeping emoji and non-Latin scripts.

    Discord lowercases channel names and swaps spaces for dashes itself, so we do the
    same up front to make `-rename` show exactly what the channel will end up called.
    Everything else — emoji, accents, Cyrillic, CJK — is legal in a channel name and is
    left alone; only the handful of characters Discord rejects outright get dropped.
    """
    cleaned = "".join(char for char in (raw or "") if char not in CHANNEL_NAME_BANNED)
    cleaned = CHANNEL_NAME_SPACE_RE.sub("-", cleaned.lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)

    if len(cleaned) > MAX_CHANNEL_NAME:
        cleaned = cleaned[:MAX_CHANNEL_NAME]
        # Never cut an emoji apart: drop any joiner/modifier left dangling on the end.
        while cleaned and cleaned[-1] in CHANNEL_NAME_JOINERS:
            cleaned = cleaned[:-1]
        cleaned = cleaned.strip("-")
    return cleaned


def has_speakable_name(value: str) -> bool:
    """True when a sanitized name has any real content, emoji included."""
    return any(not char.isspace() and char not in "-_" for char in value)


def format_channel_name(scheme: str, *, ticket_id: int, member: discord.abc.User, panel: Optional[dict]) -> str:
    raw = format_message(
        scheme or DEFAULT_NAMING_SCHEME,
        id=ticket_id,
        username=getattr(member, "name", "user"),
        nickname=getattr(member, "display_name", getattr(member, "name", "user")),
        panel=panel["name"] if panel else "ticket",
    )
    return sanitize_channel_name(raw) or f"ticket-{ticket_id}"


def panel_colour(panel: Optional[dict]) -> int:
    if not panel:
        return BLANK_COLOR
    try:
        return int(panel.get("colour") or BLANK_COLOR)
    except (TypeError, ValueError):
        return BLANK_COLOR


# --- Permissions -----------------------------------------------------------

def can_manage_tickets(member: discord.Member) -> bool:
    """Ticket administrators: manage panels, settings and every ticket."""
    if not isinstance(member, discord.Member):
        return False
    if is_bot_admin(member):
        return True
    if member.guild_permissions.manage_guild:
        return True
    if member.id in set(get_permission_user_ids(member.guild.id, "tickets")):
        return True
    role_ids = {role.id for role in member.roles}
    if role_ids & set(get_permission_role_ids(member.guild.id, "tickets")):
        return True
    config = get_config(member.guild.id)
    return bool(role_ids & {int(role_id) for role_id in config.get("admin_roles", [])})


def is_support(member: discord.Member, panel: Optional[dict] = None) -> bool:
    """Support representatives: server-wide support plus per-panel support."""
    if not isinstance(member, discord.Member):
        return False
    if can_manage_tickets(member):
        return True

    config = get_config(member.guild.id)
    if member.id in {int(user_id) for user_id in config.get("support_users", [])}:
        return True

    role_ids = {role.id for role in member.roles}
    if role_ids & {int(role_id) for role_id in config.get("support_roles", [])}:
        return True

    if panel:
        if member.id in {int(user_id) for user_id in panel.get("support_users", [])}:
            return True
        if role_ids & {int(role_id) for role_id in panel.get("support_roles", [])}:
            return True
    return False


def is_blacklisted(member: discord.Member) -> bool:
    if can_manage_tickets(member):
        return False
    config = get_config(member.guild.id)
    if member.id in {int(user_id) for user_id in config.get("blacklisted_users", [])}:
        return True
    role_ids = {role.id for role in member.roles}
    return bool(role_ids & {int(role_id) for role_id in config.get("blacklisted_roles", [])})


def support_targets(guild: discord.Guild, panel: Optional[dict]) -> tuple[list[discord.Role], list[discord.Member]]:
    config = get_config(guild.id)
    role_ids: list[int] = []
    user_ids: list[int] = []
    for source in (config, panel or {}):
        role_ids.extend(int(role_id) for role_id in source.get("support_roles", []))
        user_ids.extend(int(user_id) for user_id in source.get("support_users", []))
    role_ids.extend(int(role_id) for role_id in config.get("admin_roles", []))

    roles = []
    for role_id in dict.fromkeys(role_ids):
        role = guild.get_role(role_id)
        if role is not None:
            roles.append(role)

    members = []
    for user_id in dict.fromkeys(user_ids):
        member = guild.get_member(user_id)
        if member is not None:
            members.append(member)
    return roles, members


# --- Transcripts -----------------------------------------------------------

TRANSCRIPT_STYLE = """
:root { --bg: #313338; --bg-alt: #2b2d31; --text: #dbdee1; --muted: #949ba4; --bright: #f2f3f5;
        --line: #3f4147; --link: #00a8fc; --blurple: #5865f2; }
* { box-sizing: border-box; }
body { background: var(--bg); color: var(--text); margin: 0; padding: 0 0 40px 0;
       font-family: 'gg sans', 'Noto Sans', 'Segoe UI', Helvetica, Arial, sans-serif; font-size: 16px;
       line-height: 1.375; }
.header { background: var(--bg-alt); border-bottom: 1px solid var(--line); padding: 24px 32px; margin-bottom: 16px; }
.header h1 { margin: 0 0 10px 0; font-size: 22px; color: var(--bright); }
.meta { color: var(--muted); font-size: 13px; line-height: 1.8; }
.meta b { color: var(--text); font-weight: 600; }
.chat { padding: 0 32px; }
.message { display: flex; padding: 4px 8px 4px 0; margin-top: 14px; border-radius: 4px; }
.message.grouped { margin-top: 0; padding-top: 1px; }
.message:hover { background: #2e3035; }
.gutter { width: 56px; flex-shrink: 0; display: flex; justify-content: flex-start; }
.avatar { width: 40px; height: 40px; border-radius: 50%; }
.gutter .hover-time { display: none; font-size: 11px; color: var(--muted); width: 100%;
                      text-align: left; padding-top: 4px; }
.message.grouped:hover .hover-time { display: block; }
.body { flex: 1; min-width: 0; }
.author { font-weight: 500; color: var(--bright); font-size: 16px; }
.bot-tag { background: var(--blurple); color: #fff; font-size: 10px; font-weight: 600; border-radius: 3px;
           padding: 1px 4px; margin-left: 4px; vertical-align: middle; text-transform: uppercase; }
.timestamp { color: var(--muted); font-size: 12px; margin-left: 8px; }
.content { white-space: pre-wrap; word-wrap: break-word; overflow-wrap: anywhere; margin-top: 2px; }
.content code { background: var(--bg-alt); border-radius: 3px; padding: 1px 4px; font-size: 85%;
                font-family: Consolas, 'Courier New', monospace; }
.content pre { background: #2b2d31; border: 1px solid #232428; border-radius: 4px; padding: 8px;
               overflow-x: auto; font-family: Consolas, 'Courier New', monospace; font-size: 14px; }
.mention { background: rgba(88,101,242,0.3); color: #c9cdfb; border-radius: 3px; padding: 0 2px; font-weight: 500; }
.reply { display: flex; align-items: center; gap: 6px; color: var(--muted); font-size: 13px; margin-bottom: 2px; }
.reply .avatar-small { width: 16px; height: 16px; border-radius: 50%; }
.reply .author { font-size: 13px; color: var(--text); }
.embed { display: grid; grid-template-columns: 4px auto; margin-top: 8px; max-width: 520px;
         border-radius: 4px; overflow: hidden; }
.embed-bar { background: var(--blurple); }
.embed-inner { background: var(--bg-alt); padding: 10px 14px 14px 12px; }
.embed-author { display: flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600;
                color: var(--bright); margin-bottom: 6px; }
.embed-author img { width: 24px; height: 24px; border-radius: 50%; }
.embed-title { font-weight: 600; color: var(--bright); margin-bottom: 4px; }
.embed-fields { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.embed-field { min-width: 100%; }
.embed-field.inline { min-width: 0; flex: 1 1 30%; }
.embed-field-name { font-weight: 600; font-size: 14px; color: var(--bright); margin-bottom: 2px; }
.embed-image img { max-width: 100%; border-radius: 4px; margin-top: 8px; }
.embed-footer { display: flex; align-items: center; gap: 8px; color: var(--muted); font-size: 12px; margin-top: 8px; }
.embed-footer img { width: 20px; height: 20px; border-radius: 50%; }
.attachment { margin-top: 4px; font-size: 14px; }
.attachment img { max-width: 400px; border-radius: 4px; display: block; margin-top: 4px; }
a { color: var(--link); text-decoration: none; }
a:hover { text-decoration: underline; }
.system { color: var(--muted); font-style: italic; }
"""

# Two messages from the same author within this many seconds are shown as one block,
# the way Discord groups them.
TRANSCRIPT_GROUP_WINDOW = 420

MENTION_RE = re.compile(r"<(@!?|@&|#)(\d+)>")
CODE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9+-]*\n)?(.*?)```", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
URL_RE = re.compile(r"(https?://[^\s<>\"]+)")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def _escape(value: Optional[str]) -> str:
    return html.escape(value or "")


def _render_mentions(text: str, guild: Optional[discord.Guild]) -> str:
    """Turn raw `<@123>` / `<#123>` / `<@&123>` into readable, highlighted names."""

    def replace(match: re.Match[str]) -> str:
        kind, raw_id = match.group(1), int(match.group(2))
        name = None
        if guild is not None:
            if kind == "#":
                channel = guild.get_channel(raw_id)
                name = f"#{channel.name}" if channel else None
            elif kind == "@&":
                role = guild.get_role(raw_id)
                name = f"@{role.name}" if role else None
            else:
                member = guild.get_member(raw_id)
                name = f"@{member.display_name}" if member else None
        if name is None:
            name = f"{'#' if kind == '#' else '@'}{raw_id}"
        return f'<span class="mention">{_escape(name)}</span>'

    return MENTION_RE.sub(replace, text)


def _render_content(text: Optional[str], guild: Optional[discord.Guild]) -> str:
    """Escape message text, then restore the small subset of markdown Discord shows."""
    if not text:
        return ""
    rendered = _escape(text)
    rendered = CODE_BLOCK_RE.sub(lambda m: f"<pre>{m.group(1)}</pre>", rendered)
    rendered = INLINE_CODE_RE.sub(lambda m: f"<code>{m.group(1)}</code>", rendered)
    rendered = URL_RE.sub(lambda m: f'<a href="{m.group(1)}" target="_blank">{m.group(1)}</a>', rendered)
    return _render_mentions(rendered, guild)


def _render_embed(embed: discord.Embed, guild: Optional[discord.Guild]) -> str:
    colour = f"#{embed.colour.value:06x}" if embed.colour else "#5865f2"
    parts = [
        '<div class="embed">',
        f'<div class="embed-bar" style="background:{colour}"></div>',
        '<div class="embed-inner">',
    ]
    if embed.author and embed.author.name:
        icon = f'<img src="{_escape(embed.author.icon_url)}" alt="">' if embed.author.icon_url else ""
        parts.append(f'<div class="embed-author">{icon}{_escape(embed.author.name)}</div>')
    if embed.title:
        parts.append(f'<div class="embed-title">{_render_content(embed.title, guild)}</div>')
    if embed.description:
        parts.append(f'<div class="content">{_render_content(embed.description, guild)}</div>')
    if embed.fields:
        parts.append('<div class="embed-fields">')
        for field in embed.fields:
            parts.append(
                f'<div class="embed-field{" inline" if field.inline else ""}">'
                f'<div class="embed-field-name">{_render_content(field.name, guild)}</div>'
                f'<div class="content">{_render_content(field.value, guild)}</div>'
                "</div>"
            )
        parts.append("</div>")
    if embed.image and embed.image.url:
        parts.append(f'<div class="embed-image"><img src="{_escape(embed.image.url)}" alt=""></div>')
    if embed.footer and embed.footer.text:
        icon = f'<img src="{_escape(embed.footer.icon_url)}" alt="">' if embed.footer.icon_url else ""
        parts.append(f'<div class="embed-footer">{icon}{_escape(embed.footer.text)}</div>')
    parts.append("</div></div>")
    return "".join(parts)


def _render_message(message: discord.Message, previous: Optional[discord.Message]) -> str:
    guild = message.guild
    author = message.author
    avatar = author.display_avatar.url if author else ""
    display_name = getattr(author, "display_name", None) or str(author) if author else "Unknown User"
    created = message.created_at
    full_time = created.strftime("%d/%m/%Y %H:%M") if created else ""
    short_time = created.strftime("%H:%M") if created else ""

    reply_html = ""
    reference = message.reference.resolved if message.reference else None
    if isinstance(reference, discord.Message):
        reply_author = getattr(reference.author, "display_name", "Unknown User")
        reply_avatar = reference.author.display_avatar.url if reference.author else ""
        snippet = _render_content(truncate(reference.content or "Click to see attachment", 120), guild)
        reply_html = (
            '<div class="reply">'
            f'<img class="avatar-small" src="{_escape(reply_avatar)}" alt="">'
            f'<span class="author">{_escape(reply_author)}</span>'
            f"<span>{snippet}</span>"
            "</div>"
        )

    # Grouped: same author, close in time, and not answering a different message.
    grouped = (
        previous is not None
        and not reply_html
        and previous.author is not None
        and author is not None
        and previous.author.id == author.id
        and created is not None
        and previous.created_at is not None
        and (created - previous.created_at).total_seconds() <= TRANSCRIPT_GROUP_WINDOW
    )

    parts = [f'<div class="message{" grouped" if grouped else ""}">']
    if grouped:
        parts.append(f'<div class="gutter"><span class="hover-time">{_escape(short_time)}</span></div>')
        parts.append('<div class="body">')
    else:
        parts.append(f'<div class="gutter"><img class="avatar" src="{_escape(avatar)}" alt=""></div>')
        parts.append('<div class="body">')
        parts.append(reply_html)
        bot_tag = '<span class="bot-tag">Bot</span>' if getattr(author, "bot", False) else ""
        parts.append(
            f'<div><span class="author">{_escape(display_name)}</span>{bot_tag}'
            f'<span class="timestamp">{_escape(full_time)}</span></div>'
        )

    if message.content:
        parts.append(f'<div class="content">{_render_content(message.content, guild)}</div>')
    for embed in message.embeds:
        parts.append(_render_embed(embed, guild))
    for attachment in message.attachments:
        if attachment.filename.lower().endswith(IMAGE_SUFFIXES):
            parts.append(
                f'<div class="attachment"><a href="{_escape(attachment.url)}" target="_blank">'
                f'<img src="{_escape(attachment.url)}" alt="{_escape(attachment.filename)}"></a></div>'
            )
        else:
            parts.append(
                f'<div class="attachment">📎 <a href="{_escape(attachment.url)}" target="_blank">'
                f"{_escape(attachment.filename)}</a></div>"
            )
    parts.append("</div></div>")
    return "".join(parts)


def _timestamp_text(value: Optional[int]) -> str:
    if not value:
        return "Unknown"
    return time.strftime("%d/%m/%Y %H:%M UTC", time.gmtime(int(value)))


def _participant_name(guild: discord.Guild, user_id: Optional[int]) -> str:
    if not user_id:
        return "N/A"
    member = guild.get_member(int(user_id))
    return f"{member.display_name} ({user_id})" if member else str(user_id)


def archive_records(messages: list[discord.Message]) -> list[dict]:
    """Boil a ticket's history down to what it takes to replay it back into Discord.

    Only what a webhook can reproduce is kept — who said it, when, the text, the embeds
    and links to any attachments — so the archive stays small and has no live objects
    in it that could go stale.
    """
    records = []
    for message in messages:
        author = message.author
        records.append(
            {
                "author": (getattr(author, "display_name", None) or str(author))[:80]
                if author
                else "Unknown User",
                "avatar": author.display_avatar.url if author else None,
                "bot": bool(getattr(author, "bot", False)),
                "at": int(message.created_at.timestamp()) if message.created_at else 0,
                "content": message.content or "",
                "embeds": [embed.to_dict() for embed in message.embeds[:10]],
                "attachments": [
                    {"filename": attachment.filename, "url": attachment.url}
                    for attachment in message.attachments
                ],
            }
        )
    return records


async def collect_messages(channel: discord.TextChannel, ticket: dict) -> list[discord.Message]:
    messages: list[discord.Message] = []
    try:
        async for message in channel.history(limit=TRANSCRIPT_MESSAGE_LIMIT, oldest_first=True):
            messages.append(message)
    except (discord.Forbidden, discord.HTTPException):
        logging.exception("Failed to read history for ticket transcript %s", ticket.get("id"))
    return messages


async def build_transcript(
    channel: discord.TextChannel, ticket: dict
) -> tuple[str, int, list[dict]]:
    """Render every message in a ticket channel into a standalone HTML document.

    Also hands back the replayable archive, so the history is only read once.
    """
    messages = await collect_messages(channel, ticket)

    rendered = "\n".join(
        _render_message(message, messages[index - 1] if index else None)
        for index, message in enumerate(messages)
    )
    guild = channel.guild

    document = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>Ticket #{ticket['id']} — {_escape(channel.name)}</title>"
        f"<style>{TRANSCRIPT_STYLE}</style></head><body>"
        '<div class="header">'
        f"<h1>Ticket #{ticket['id']} — {_escape(channel.name)}</h1>"
        '<div class="meta">'
        f"<b>Server:</b> {_escape(guild.name)}<br>"
        f"<b>Opened by:</b> {_escape(_participant_name(guild, ticket.get('opener_id')))}<br>"
        f"<b>Opened at:</b> {_escape(_timestamp_text(ticket.get('created_at')))}<br>"
        f"<b>Claimed by:</b> {_escape(_participant_name(guild, ticket.get('claimed_by')))}<br>"
        f"<b>Closed by:</b> {_escape(_participant_name(guild, ticket.get('closed_by')))}<br>"
        f"<b>Close reason:</b> {_escape(ticket.get('close_reason') or 'No reason provided')}<br>"
        f"<b>Messages:</b> {len(messages)}"
        "</div></div>"
        f'<div class="chat">{rendered}</div>'
        "</body></html>"
    )
    return document, len(messages), archive_records(messages)


def transcript_file(document: str, ticket: dict, channel_name: str) -> discord.File:
    """A ``discord.File`` can only be sent once, so build a fresh one per destination."""
    buffer = io.BytesIO(document.encode("utf-8"))
    filename = truncate(f"transcript-{ticket['id']}-{channel_name}", 76) + ".html"
    return discord.File(buffer, filename=filename)


async def _upload_to_s3(document: str, ticket: dict) -> Optional[str]:
    if not (S3_BUCKET_NAME and AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY):
        return None

    object_key = f"transcripts/{ticket.get('guild_id', 0)}/{ticket['id']}-{secrets.token_hex(8)}.html"
    try:
        client = boto3.client(
            "s3",
            region_name=AWS_REGION,
            aws_access_key_id=AWS_ACCESS_KEY_ID,
            aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
        )
        await asyncio.to_thread(
            client.put_object,
            Bucket=S3_BUCKET_NAME,
            Key=object_key,
            Body=document.encode("utf-8"),
            ContentType="text/html; charset=utf-8",
        )
    except Exception:
        logging.exception("Failed to upload transcript for ticket %s to S3", ticket["id"])
        return None

    return f"https://{S3_BUCKET_NAME}.s3.{AWS_REGION}.amazonaws.com/{object_key}"


async def upload_transcript(document: str, ticket: dict) -> Optional[str]:
    """Host the transcript and return the URL that opens it in a browser.

    S3 is used when it is configured. Otherwise the transcript is written next to the
    bot and served by the transcript server, so the link button always has somewhere
    real to point — Discord will not open an HTML attachment in the browser.
    """
    hosted = await _upload_to_s3(document, ticket)
    if hosted:
        return hosted

    try:
        token = await asyncio.to_thread(
            store_transcript, document, int(ticket.get("guild_id", 0)), int(ticket["id"])
        )
    except OSError:
        logging.exception("Failed to store transcript for ticket %s", ticket["id"])
        return None
    return transcript_url(token)


async def store_ticket_archive(records: list[dict], ticket: dict) -> Optional[str]:
    """Save the replayable archive for a ticket and return its token."""
    if not records:
        return None
    try:
        return await asyncio.to_thread(
            store_archive, records, int(ticket.get("guild_id", 0)), int(ticket["id"])
        )
    except OSError:
        logging.exception("Failed to store the message archive for ticket %s", ticket["id"])
        return None


def transcript_view(url: Optional[str], ticket_id: Optional[int] = None) -> Optional[discord.ui.View]:
    """The buttons under a closed ticket's summary.

    **View Transcript** reopens the ticket read-only under the Transcripts category,
    which is the readable way to go through one. The browser link is kept alongside it
    for anybody who wants the rendered page instead. A DM gets the link only — reopening
    a channel needs a guild to do it in.
    """
    view = discord.ui.View(timeout=None)
    if ticket_id is not None:
        view.add_item(TranscriptViewButton(int(ticket_id)))
    if url:
        view.add_item(
            discord.ui.Button(
                label="Open In Browser", style=discord.ButtonStyle.link, url=url, emoji="🌐"
            )
        )
    return view if view.children else None


# --- Reopening a transcript ------------------------------------------------
#
# `View Transcript` builds the ticket back as a channel under the Transcripts category
# and replays its messages through a webhook, so it reads exactly as it did when it was
# open. Nobody can speak in it, and nothing said in it is ever saved: closing the
# transcript deletes the channel and that is the end of it.

TRANSCRIPT_CATEGORY_NAME = "Transcripts"

# How many messages are replayed. Every one is an API call, so a very long ticket shows
# its most recent stretch and points at the browser copy for the rest.
TRANSCRIPT_REPLAY_LIMIT = 200


async def ensure_transcript_category(guild: discord.Guild) -> Optional[discord.CategoryChannel]:
    for category in guild.categories:
        if category.name.strip().lower() == TRANSCRIPT_CATEGORY_NAME.lower():
            return category
    try:
        return await guild.create_category(
            TRANSCRIPT_CATEGORY_NAME,
            overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False)},
            reason="Ticket transcripts",
        )
    except (discord.Forbidden, discord.HTTPException):
        logging.warning("Could not create the %s category in %s", TRANSCRIPT_CATEGORY_NAME, guild.id)
        return None


def transcript_overwrites(guild: discord.Guild, viewer: discord.Member) -> dict:
    """Read-only for the viewer, invisible to everybody else."""
    return {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_webhooks=True,
            embed_links=True,
        ),
        viewer: discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=False,
            add_reactions=False,
            create_public_threads=False,
            create_private_threads=False,
            send_messages_in_threads=False,
        ),
    }


def register_transcript_channel(guild_id: int, channel_id: int, ticket_id: int) -> None:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    bucket["transcript_views"][str(channel_id)] = int(ticket_id)
    save_ticket_data(data)


def pop_transcript_channel(guild_id: int, channel_id: int) -> Optional[int]:
    data = load_ticket_data()
    bucket = _data_bucket(data, guild_id)
    ticket_id = bucket["transcript_views"].pop(str(channel_id), None)
    if ticket_id is not None:
        save_ticket_data(data)
    return ticket_id


def open_transcript_channel(guild_id: int, ticket_id: int) -> Optional[int]:
    """The channel a transcript is already open in, if it is."""
    bucket = _data_bucket(load_ticket_data(), guild_id)
    for channel_id, stored in bucket["transcript_views"].items():
        if int(stored) == int(ticket_id):
            return int(channel_id)
    return None


def _replay_content(record: dict) -> str:
    content = record.get("content") or ""
    for attachment in record.get("attachments") or []:
        content += f"\n📎 [{attachment.get('filename') or 'attachment'}]({attachment.get('url')})"
    return content.strip()


def _replay_embeds(record: dict) -> list[discord.Embed]:
    embeds = []
    for raw in (record.get("embeds") or [])[:10]:
        try:
            embeds.append(discord.Embed.from_dict(raw))
        except (TypeError, ValueError, KeyError):
            continue
    return embeds


async def replay_transcript(
    channel: discord.TextChannel, records: list[dict]
) -> tuple[int, int]:
    """Play an archive back into ``channel``. Returns (replayed, skipped)."""
    shown = records[-TRANSCRIPT_REPLAY_LIMIT:]
    skipped = len(records) - len(shown)

    webhook = None
    try:
        webhook = await channel.create_webhook(name="Ticket Transcript")
    except (discord.Forbidden, discord.HTTPException):
        logging.info("No webhook for transcript channel %s; falling back to plain messages", channel.id)

    replayed = 0
    for record in shown:
        content = _replay_content(record)
        embeds = _replay_embeds(record)
        if not content and not embeds:
            continue
        try:
            if webhook is not None:
                await webhook.send(
                    content=content[:2000] or None,
                    embeds=embeds,
                    username=(record.get("author") or "Unknown User")[:80],
                    avatar_url=record.get("avatar") or discord.utils.MISSING,
                    allowed_mentions=NO_MENTIONS,
                    wait=False,
                )
            else:
                header = f"**{record.get('author') or 'Unknown User'}** — <t:{int(record.get('at') or 0)}:f>"
                await channel.send(
                    content=f"{header}\n{content}"[:2000],
                    embeds=embeds,
                    allowed_mentions=NO_MENTIONS,
                )
        except (discord.Forbidden, discord.HTTPException):
            continue
        replayed += 1

    if webhook is not None:
        try:
            await webhook.delete()
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass
    return replayed, skipped


class TranscriptViewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tkt:view:(?P<tid>\d+)"):
    """Reopens a closed ticket, read-only, under the Transcripts category."""

    def __init__(self, ticket_id: int):
        self.ticket_id = int(ticket_id)
        super().__init__(
            discord.ui.Button(
                label="View Transcript",
                style=discord.ButtonStyle.secondary,
                emoji="📄",
                custom_id=f"tkt:view:{ticket_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["tid"]))

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message(
                embed=error_embed("Not Available Here", "Transcripts can only be opened in the server."),
                ephemeral=True,
            )
            return

        ticket = get_ticket(interaction.guild.id, self.ticket_id)
        if ticket is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Ticket", f"Ticket `#{self.ticket_id}` is no longer on file."),
                ephemeral=True,
            )
            return

        panel = get_panel(interaction.guild.id, ticket["panel_id"]) if ticket.get("panel_id") else None
        viewer = interaction.user
        if not (
            can_manage_tickets(viewer)
            or is_support(viewer, panel)
            or viewer.id == int(ticket.get("opener_id") or 0)
        ):
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "Only the support team and the ticket opener can open this transcript."),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # Already open: let them back in rather than building a second copy.
        existing_id = open_transcript_channel(interaction.guild.id, self.ticket_id)
        existing = interaction.guild.get_channel(existing_id) if existing_id else None
        if existing is not None:
            try:
                await existing.set_permissions(
                    viewer,
                    overwrite=transcript_overwrites(interaction.guild, viewer)[viewer],
                    reason=f"Viewing transcript for ticket #{self.ticket_id}",
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
            await interaction.followup.send(
                embed=info_embed(
                    "Transcript Already Open",
                    f"> Ticket `#{self.ticket_id}` is open in {existing.mention}.",
                ),
                ephemeral=True,
            )
            return
        if existing_id:
            pop_transcript_channel(interaction.guild.id, existing_id)

        records = read_archive(ticket.get("transcript_archive") or "") or []
        if not records:
            await interaction.followup.send(
                embed=error_embed(
                    "No Transcript",
                    embed_description(
                        f"> Ticket `#{self.ticket_id}` has no replayable transcript on file.",
                        "> It closed before transcripts were archived this way."
                        + (
                            f" The rendered copy is still at [this link]({ticket['transcript_url']})."
                            if ticket.get("transcript_url")
                            else ""
                        ),
                    ),
                ),
                ephemeral=True,
            )
            return

        category = await ensure_transcript_category(interaction.guild)
        try:
            channel = await interaction.guild.create_text_channel(
                name=truncate(f"transcript-{self.ticket_id}", MAX_CHANNEL_NAME),
                category=category,
                overwrites=transcript_overwrites(interaction.guild, viewer),
                topic=f"Read-only transcript of ticket #{self.ticket_id}. Nothing said here is saved.",
                reason=f"Transcript opened by {viewer}",
            )
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Could not create a transcript channel for ticket %s", self.ticket_id)
            await interaction.followup.send(
                embed=error_embed("Could Not Open", "> I could not create the transcript channel."),
                ephemeral=True,
            )
            return

        register_transcript_channel(interaction.guild.id, channel.id, self.ticket_id)

        opened = ticket.get("created_at") or 0
        closed = ticket.get("closed_at") or 0
        header = info_embed(
            f"Transcript — Ticket #{self.ticket_id}",
            embed_description(
                f"> **Opened By:** <@{ticket['opener_id']}>\n"
                f"> **Claimed By:** "
                + (f"<@{ticket['claimed_by']}>" if ticket.get("claimed_by") else "`Unclaimed`")
                + f"\n> **Panel:** {(panel or {}).get('name') or 'Default'}\n"
                f"> **Opened:** <t:{int(opened)}:f>\n"
                f"> **Closed:** <t:{int(closed)}:f>\n"
                f"> **Reason:** {truncate(ticket.get('close_reason') or 'No reason provided', 500)}",
                "> This channel is read-only and **nothing said here is saved**. Press "
                "**Close Transcript** when you are finished and it is deleted.",
            ),
        )
        try:
            await channel.send(embed=header, allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.HTTPException):
            pass

        replayed, skipped = await replay_transcript(channel, records)

        footer_lines = [f"> `{replayed}` message(s) replayed."]
        if skipped:
            footer_lines.append(
                f"> The first `{skipped}` message(s) are only in the browser copy."
            )
        close_view = discord.ui.View(timeout=None)
        close_view.add_item(TranscriptCloseButton(self.ticket_id))
        if ticket.get("transcript_url"):
            close_view.add_item(
                discord.ui.Button(
                    label="Open In Browser",
                    style=discord.ButtonStyle.link,
                    url=ticket["transcript_url"],
                    emoji="🌐",
                )
            )
        try:
            await channel.send(
                embed=info_embed("End Of Transcript", embed_description(*footer_lines)),
                view=close_view,
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

        await interaction.followup.send(
            embed=success_embed(
                "Transcript Opened",
                f"> Ticket `#{self.ticket_id}` has been reopened read-only in {channel.mention}.",
            ),
            ephemeral=True,
        )


class TranscriptCloseButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tkt:vclose:(?P<tid>\d+)"):
    """Closes a reopened transcript. The channel is deleted; nothing in it is kept."""

    def __init__(self, ticket_id: int):
        self.ticket_id = int(ticket_id)
        super().__init__(
            discord.ui.Button(
                label="Close Transcript",
                style=discord.ButtonStyle.danger,
                custom_id=f"tkt:vclose:{ticket_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(int(match["tid"]))

    async def callback(self, interaction: discord.Interaction):
        channel = interaction.channel
        await interaction.response.send_message(
            embed=success_embed(
                "Closing Transcript",
                "> This channel is being deleted. Nothing said in it has been saved.",
            ),
            ephemeral=True,
        )
        pop_transcript_channel(interaction.guild.id, channel.id)
        try:
            await channel.delete(reason=f"Transcript for ticket #{self.ticket_id} closed by {interaction.user}")
        except (discord.Forbidden, discord.NotFound, discord.HTTPException):
            logging.warning("Could not delete transcript channel %s", channel.id)


# --- Ticket lifecycle ------------------------------------------------------

_closing_channels: set[int] = set()


def ticket_overwrites(
    guild: discord.Guild,
    opener: discord.Member,
    panel: Optional[dict],
) -> dict:
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            manage_channels=True,
            manage_messages=True,
            embed_links=True,
            attach_files=True,
        ),
        opener: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            read_message_history=True,
            embed_links=True,
            attach_files=True,
        ),
    }
    roles, members = support_targets(guild, panel)
    support_overwrite = discord.PermissionOverwrite(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        embed_links=True,
        attach_files=True,
        manage_messages=True,
    )
    for role in roles:
        overwrites[role] = support_overwrite
    for member in members:
        overwrites[member] = support_overwrite
    return overwrites


def ticket_embed(guild: discord.Guild, ticket: dict, panel: Optional[dict], opener: discord.abc.User) -> discord.Embed:
    welcome = (panel or {}).get("welcome_message") or DEFAULT_WELCOME_MESSAGE
    description = format_message(
        welcome,
        user=getattr(opener, "display_name", str(opener)),
        user_mention=getattr(opener, "mention", f"<@{ticket['opener_id']}>"),
        user_id=ticket["opener_id"],
        server=guild.name,
        panel=(panel or {}).get("name", "Ticket"),
        ticket_id=ticket["id"],
        subject=ticket.get("subject") or "No subject provided",
    )

    embed = discord.Embed(
        title=f"{(panel or {}).get('title') or 'Support Ticket'} — #{ticket['id']}",
        description=description,
        color=panel_colour(panel),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)

    if ticket.get("subject"):
        embed.add_field(name="Subject", value=truncate(ticket["subject"], 1024), inline=False)

    for answer in ticket.get("form_answers", []):
        embed.add_field(
            name=truncate(answer.get("question", "Question"), 256),
            value=truncate(answer.get("answer") or "No response", 1024),
            inline=False,
        )

    brand_footer(embed)
    return embed


async def log_ticket_event(
    guild: discord.Guild,
    embed: discord.Embed,
    file: Optional[discord.File] = None,
    view: Optional[discord.ui.View] = None,
):
    config = get_config(guild.id)
    channel_id = config.get("log_channel") or MANAGEMENT_LOG_CHANNEL_ID
    channel = guild.get_channel(int(channel_id))
    if channel is None:
        return
    try:
        await channel.send(
            embed=embed,
            file=file or discord.utils.MISSING,
            view=view or discord.utils.MISSING,
            allowed_mentions=NO_MENTIONS,
        )
    except (discord.Forbidden, discord.HTTPException):
        logging.warning("Unable to send ticket log message in guild %s", guild.id)


async def create_ticket(
    bot: commands.Bot,
    guild: discord.Guild,
    opener: discord.Member,
    panel: Optional[dict],
    *,
    subject: Optional[str] = None,
    form_answers: Optional[list[dict]] = None,
) -> tuple[Optional[discord.TextChannel], str]:
    config = get_config(guild.id)

    if is_blacklisted(opener):
        return None, "You are blacklisted from opening tickets in this server."

    if panel and panel.get("disabled"):
        return None, "This ticket panel is currently disabled."

    limit = (panel or {}).get("max_open_per_user")
    if limit is None:
        limit = config.get("max_open_per_user", 3)
    limit = int(limit or 0)
    if limit > 0 and count_open_tickets(guild.id, opener.id) >= limit:
        return None, f"You already have **{limit}** open ticket(s). Close one before opening another."

    category = None
    category_id = (panel or {}).get("category") or config.get("category")
    if category_id:
        category = guild.get_channel(int(category_id))
        if not isinstance(category, discord.CategoryChannel):
            category = None
    if category is not None and len(category.channels) >= 50:
        return None, "The ticket category is full. Ask an administrator to free up space."

    ticket_id = next_ticket_id(guild.id)
    scheme = (panel or {}).get("naming_scheme") or config.get("naming_scheme") or DEFAULT_NAMING_SCHEME
    channel_name = format_channel_name(scheme, ticket_id=ticket_id, member=opener, panel=panel)

    try:
        channel = await guild.create_text_channel(
            name=channel_name,
            category=category,
            overwrites=ticket_overwrites(guild, opener, panel),
            topic=f"Ticket #{ticket_id} • Opened by {opener} ({opener.id})",
            reason=f"Ticket #{ticket_id} opened by {opener}",
        )
    except discord.Forbidden:
        return None, "I do not have permission to create ticket channels."
    except discord.HTTPException:
        return None, "Discord rejected the ticket channel creation."

    ticket = copy.deepcopy(DEFAULT_TICKET)
    ticket.update(
        {
            "id": ticket_id,
            "guild_id": guild.id,
            "channel_id": channel.id,
            "panel_id": (panel or {}).get("id"),
            "opener_id": opener.id,
            "open": True,
            "created_at": int(time.time()),
            "subject": subject,
            "form_answers": form_answers or [],
            "channel_name": channel.name,
            "last_activity": int(time.time()),
        }
    )
    save_ticket(ticket)

    mentions = []
    if (panel or {}).get("mention_opener", True):
        mentions.append(opener.mention)
    for role_id in (panel or {}).get("ping_roles", []):
        role = guild.get_role(int(role_id))
        if role is not None:
            mentions.append(role.mention)

    view = ticket_controls_view(ticket_id)
    try:
        message = await channel.send(
            content=" ".join(mentions) or None,
            embed=ticket_embed(guild, ticket, panel, opener),
            view=view,
            allowed_mentions=PING_MENTIONS,
        )
        ticket["message_id"] = message.id
        save_ticket(ticket)
        try:
            await message.pin(reason="Ticket controls")
        except (discord.Forbidden, discord.HTTPException):
            pass
    except discord.HTTPException:
        logging.exception("Failed to send ticket welcome message for ticket %s", ticket_id)

    log_embed = info_embed(
        "Ticket Opened",
        embed_description(
            f"> **Ticket:** #{ticket_id}",
            f"> **Channel:** {channel.mention}\n"
            f"> **Opened By:** {opener.mention} {user_tag(opener)}\n"
            f"> **Panel:** {(panel or {}).get('name', 'Default')}",
        ),
    )
    await log_ticket_event(guild, log_embed)
    return channel, f"Your ticket has been created: {channel.mention}"


async def close_ticket(
    bot: commands.Bot,
    channel: discord.TextChannel,
    ticket: dict,
    closer: Optional[discord.abc.User],
    reason: Optional[str],
    *,
    delay: int = CLOSE_DELETE_DELAY,
) -> bool:
    if channel.id in _closing_channels:
        return False
    _closing_channels.add(channel.id)

    guild = channel.guild
    panel = get_panel(guild.id, ticket["panel_id"]) if ticket.get("panel_id") else None
    reason = (reason or "").strip() or "No reason provided"

    ticket["open"] = False
    ticket["closed_at"] = int(time.time())
    ticket["closed_by"] = getattr(closer, "id", None)
    ticket["close_reason"] = reason
    ticket["close_request"] = None
    save_ticket(ticket)

    config = get_config(guild.id)
    duration = _duration_text(ticket["closed_at"] - int(ticket.get("created_at") or ticket["closed_at"]))
    opener = guild.get_member(ticket["opener_id"])
    closer_display = closer.mention if closer else "`System`"

    summary = discord.Embed(
        title=f"Ticket #{ticket['id']} Closed",
        description=(
            f"> **Channel:** #{channel.name}\n"
            f"> **Opened By:** <@{ticket['opener_id']}>\n"
            f"> **Closed By:** {closer_display}\n"
            f"> **Panel:** {(panel or {}).get('name') or 'Default'}\n"
            f"> **Open For:** {duration}\n"
            f"> **Reason:** {truncate(reason, 900)}"
        ),
        color=panel_colour(panel),
    )
    brand_footer(summary)

    try:
        await channel.send(
            embed=warning_embed(
                "Closing Ticket",
                f"This ticket was closed by {closer_display}.\n"
                f"> **Reason:** {truncate(reason, 900)}\n\n"
                f"This channel will be deleted in **{delay}** seconds.",
            ),
            allowed_mentions=NO_MENTIONS,
        )
    except (discord.Forbidden, discord.HTTPException):
        pass

    # The transcript is always built and hosted, whether or not anywhere is configured
    # to receive it, so `-ticket lookup` can hand it back later.
    document = None
    hosted_url = None
    try:
        document, message_count, records = await build_transcript(channel, ticket)
        summary.add_field(name="Messages", value=f"`{message_count}`", inline=True)
        hosted_url = await upload_transcript(document, ticket)
        ticket["message_count"] = message_count
        ticket["transcript_url"] = hosted_url
        # The archive is what `View Transcript` replays; the HTML is the browser copy.
        ticket["transcript_archive"] = await store_ticket_archive(records, ticket)
        save_ticket(ticket)
    except Exception:
        logging.exception("Failed to build transcript for ticket %s", ticket["id"])

    if hosted_url:
        summary.add_field(name="Transcript", value=f"[Open in browser]({hosted_url})", inline=True)

    transcript_channel_id = (panel or {}).get("transcript_channel") or config.get("transcript_channel")
    wants_dm = bool(config.get("dm_transcript")) and opener is not None

    if transcript_channel_id:
        archive = guild.get_channel(int(transcript_channel_id))
        if archive is not None:
            try:
                await archive.send(
                    embed=summary,
                    file=transcript_file(document, ticket, channel.name) if document else None,
                    view=transcript_view(hosted_url, ticket["id"]),
                    allowed_mentions=NO_MENTIONS,
                )
            except (discord.Forbidden, discord.HTTPException):
                logging.warning("Unable to post transcript for ticket %s", ticket["id"])

    if wants_dm:
        try:
            # A DM has no guild to reopen the transcript in, so the opener gets the
            # rendered copy and the attachment instead.
            await opener.send(
                embed=summary,
                file=transcript_file(document, ticket, channel.name) if document else None,
                view=transcript_view(hosted_url),
            )
        except (discord.Forbidden, discord.HTTPException):
            pass

    await log_ticket_event(guild, summary, view=transcript_view(hosted_url, ticket["id"]))

    if delay > 0:
        await asyncio.sleep(delay)
    try:
        await channel.delete(reason=f"Ticket #{ticket['id']} closed by {closer or 'system'}: {truncate(reason, 200)}")
    except (discord.Forbidden, discord.NotFound, discord.HTTPException):
        logging.warning("Unable to delete ticket channel %s", channel.id)
    finally:
        _closing_channels.discard(channel.id)
    return True


# --- Membership operations -------------------------------------------------

MEMBER_OVERWRITE_FLAGS = {
    "view_channel": True,
    "send_messages": True,
    "read_message_history": True,
    "embed_links": True,
    "attach_files": True,
}

TicketTarget = Union[discord.Member, discord.Role]


def _target_keys(target: TicketTarget) -> tuple[str, str]:
    if isinstance(target, discord.Role):
        return "added_roles", "removed_roles"
    return "added_users", "removed_users"


async def add_to_ticket(channel: discord.TextChannel, ticket: dict, target: TicketTarget, *, actor: discord.Member):
    overwrite = channel.overwrites_for(target)
    overwrite.update(**MEMBER_OVERWRITE_FLAGS)
    await channel.set_permissions(
        target,
        overwrite=overwrite,
        reason=f"Added to ticket #{ticket['id']} by {actor}",
    )

    added_key, removed_key = _target_keys(target)
    ticket[added_key] = list(dict.fromkeys([*ticket.get(added_key, []), target.id]))
    ticket[removed_key] = [stored for stored in ticket.get(removed_key, []) if int(stored) != target.id]
    save_ticket(ticket)


async def remove_from_ticket(channel: discord.TextChannel, ticket: dict, target: TicketTarget, *, actor: discord.Member):
    """Explicitly deny access so role-granted access cannot let the target back in."""
    overwrite = channel.overwrites_for(target)
    overwrite.update(view_channel=False, send_messages=False, read_message_history=False)
    await channel.set_permissions(
        target,
        overwrite=overwrite,
        reason=f"Removed from ticket #{ticket['id']} by {actor}",
    )

    added_key, removed_key = _target_keys(target)
    ticket[removed_key] = list(dict.fromkeys([*ticket.get(removed_key, []), target.id]))
    ticket[added_key] = [stored for stored in ticket.get(added_key, []) if int(stored) != target.id]
    save_ticket(ticket)


async def set_claim_restrictions(channel: discord.TextChannel, ticket: dict, claimer: Optional[discord.Member]):
    """When claim restrictions are on, only the claimer keeps write access."""
    config = get_config(channel.guild.id)
    if not config.get("claim_restricts"):
        return

    panel = get_panel(channel.guild.id, ticket["panel_id"]) if ticket.get("panel_id") else None
    roles, members = support_targets(channel.guild, panel)
    targets: list[TicketTarget] = [*roles, *members]

    for target in targets:
        if claimer is not None and isinstance(target, discord.Member) and target.id == claimer.id:
            continue
        overwrite = channel.overwrites_for(target)
        overwrite.update(send_messages=None if claimer is None else False)
        try:
            await channel.set_permissions(
                target,
                overwrite=overwrite,
                reason=f"Claim restrictions for ticket #{ticket['id']}",
            )
        except (discord.Forbidden, discord.HTTPException):
            logging.warning("Unable to apply claim restrictions in channel %s", channel.id)

    if claimer is not None:
        overwrite = channel.overwrites_for(claimer)
        overwrite.update(**MEMBER_OVERWRITE_FLAGS)
        try:
            await channel.set_permissions(claimer, overwrite=overwrite, reason="Ticket claimed")
        except (discord.Forbidden, discord.HTTPException):
            pass


async def refresh_ticket_controls(channel: discord.TextChannel, ticket: dict):
    """Keep the pinned control message in sync with the claim state."""
    if not ticket.get("message_id"):
        return
    try:
        message = await channel.fetch_message(int(ticket["message_id"]))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return
    try:
        await message.edit(view=ticket_controls_view(ticket["id"], claimed=bool(ticket.get("claimed_by"))))
    except (discord.Forbidden, discord.HTTPException):
        pass


# --- Close requests --------------------------------------------------------

async def send_close_request(
    channel: discord.TextChannel,
    ticket: dict,
    requester: discord.Member,
    reason: Optional[str],
    delay: int,
) -> discord.Message:
    reason = (reason or "").strip() or "No reason provided"
    expires_at = int(time.time()) + delay if delay > 0 else None

    description = [
        f"{requester.mention} has requested that this ticket be closed.",
        f"> **Reason:** {truncate(reason, 900)}",
    ]
    if expires_at:
        description.append(
            f"If no response is given, this ticket will close automatically <t:{expires_at}:R>."
        )

    embed = discord.Embed(
        title="Close Request",
        description="\n".join(description),
        color=BLANK_COLOR,
    )
    brand_footer(embed)

    view = discord.ui.View(timeout=None)
    view.add_item(CloseRequestButton("accept", ticket["id"]))
    view.add_item(CloseRequestButton("deny", ticket["id"]))

    message = await channel.send(
        content=f"<@{ticket['opener_id']}>",
        embed=embed,
        view=view,
        allowed_mentions=PING_MENTIONS,
    )

    ticket["close_request"] = {
        "requested_by": requester.id,
        "reason": reason,
        "expires_at": expires_at,
        "message_id": message.id,
    }
    save_ticket(ticket)
    return message


async def clear_close_request(channel: discord.TextChannel, ticket: dict, *, disable_message: bool = True):
    request = ticket.get("close_request") or {}
    ticket["close_request"] = None
    save_ticket(ticket)

    if not disable_message or not request.get("message_id"):
        return
    try:
        message = await channel.fetch_message(int(request["message_id"]))
        await message.edit(view=None)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        pass


# --- Ticket channel interactions -------------------------------------------

ACTION_META = {
    "close": ("Close", discord.ButtonStyle.danger, "🔒"),
    "closereason": ("Close With Reason", discord.ButtonStyle.secondary, None),
    "claim": ("Claim", discord.ButtonStyle.primary, None),
    "unclaim": ("Unclaim", discord.ButtonStyle.secondary, None),
}


class CloseReasonModal(discord.ui.Modal, title="Close Ticket"):
    reason = discord.ui.TextInput(
        label="Reason",
        style=discord.TextStyle.paragraph,
        placeholder="Why is this ticket being closed?",
        required=False,
        max_length=1000,
    )

    def __init__(self, ticket_id: int):
        super().__init__()
        self.ticket_id = ticket_id

    async def on_submit(self, interaction: discord.Interaction):
        ticket = get_ticket(interaction.guild_id, self.ticket_id)
        if ticket is None or not ticket.get("open"):
            await interaction.response.send_message(
                embed=error_embed("Unknown Ticket", "This ticket is no longer open."),
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=info_embed("Closing Ticket", "This ticket is being closed."),
            ephemeral=True,
        )
        await close_ticket(
            interaction.client,
            interaction.channel,
            ticket,
            interaction.user,
            self.reason.value.strip(),
        )


class ConfirmCloseView(discord.ui.View):
    def __init__(self, ticket_id: int, author: discord.Member):
        super().__init__(timeout=60)
        self.ticket_id = ticket_id
        self.author = author

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await generalised_interaction_check_failure(interaction)
            return False
        return True

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        ticket = get_ticket(interaction.guild_id, self.ticket_id)
        if ticket is None or not ticket.get("open"):
            await interaction.response.edit_message(
                embed=error_embed("Unknown Ticket", "This ticket is no longer open."),
                view=None,
            )
            return
        await interaction.response.edit_message(
            embed=info_embed("Closing Ticket", "This ticket is being closed."),
            view=None,
        )
        await close_ticket(interaction.client, interaction.channel, ticket, interaction.user, None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            embed=info_embed("Cancelled", "This ticket was not closed."),
            view=None,
        )
        self.stop()


class TicketActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tkt:act:(?P<action>close|closereason|claim|unclaim):(?P<tid>\d+)",
):
    def __init__(self, action: str, ticket_id: int):
        self.action = action
        self.ticket_id = int(ticket_id)
        label, style, emoji = ACTION_META[action]
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"tkt:act:{action}:{ticket_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["action"], int(match["tid"]))

    async def callback(self, interaction: discord.Interaction):
        ticket = get_ticket(interaction.guild_id, self.ticket_id)
        if ticket is None or not ticket.get("open"):
            await interaction.response.send_message(
                embed=error_embed("Unknown Ticket", "This ticket is no longer open."),
                ephemeral=True,
            )
            return

        panel = get_panel(interaction.guild_id, ticket["panel_id"]) if ticket.get("panel_id") else None
        support = is_support(interaction.user, panel)
        is_opener = interaction.user.id == ticket["opener_id"]

        if self.action in {"claim", "unclaim"} and not support:
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "Only support team members can claim tickets."),
                ephemeral=True,
            )
            return

        if self.action in {"close", "closereason"} and not (support or is_opener):
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "Only the ticket opener or support team can close this ticket."),
                ephemeral=True,
            )
            return

        if self.action == "closereason":
            await interaction.response.send_modal(CloseReasonModal(self.ticket_id))
            return

        if self.action == "close":
            if get_config(interaction.guild_id).get("close_confirmation"):
                await interaction.response.send_message(
                    embed=warning_embed("Close Ticket", "Are you sure you want to close this ticket?"),
                    view=ConfirmCloseView(self.ticket_id, interaction.user),
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                embed=info_embed("Closing Ticket", "This ticket is being closed."),
                ephemeral=True,
            )
            await close_ticket(interaction.client, interaction.channel, ticket, interaction.user, None)
            return

        await handle_claim(interaction, ticket, claim=self.action == "claim")


async def handle_claim(interaction: discord.Interaction, ticket: dict, *, claim: bool):
    channel = interaction.channel
    if claim:
        if ticket.get("claimed_by"):
            await interaction.response.send_message(
                embed=warning_embed(
                    "Already Claimed",
                    f"This ticket is already claimed by <@{ticket['claimed_by']}>.",
                ),
                ephemeral=True,
            )
            return
        ticket["claimed_by"] = interaction.user.id
        ticket["claimed_at"] = record_claim(
            ticket["guild_id"], interaction.user.id, excluded=bool(ticket.get("quota_excluded"))
        )
    else:
        claimer_id = ticket.get("claimed_by")
        if not claimer_id:
            await interaction.response.send_message(
                embed=warning_embed("Not Claimed", "This ticket is not claimed."),
                ephemeral=True,
            )
            return
        if claimer_id != interaction.user.id and not can_manage_tickets(interaction.user):
            await interaction.response.send_message(
                embed=error_embed(
                    "Not Permitted",
                    f"This ticket is claimed by <@{claimer_id}>. Only they or an administrator can unclaim it.",
                ),
                ephemeral=True,
            )
            return
        ticket["claimed_by"] = None

    save_ticket(ticket)
    await set_claim_restrictions(channel, ticket, interaction.user if claim else None)

    embed = success_embed(
        "Ticket Claimed" if claim else "Ticket Unclaimed",
        f"{interaction.user.mention} has {'claimed' if claim else 'unclaimed'} this ticket.",
    )
    await interaction.response.send_message(embed=embed, allowed_mentions=NO_MENTIONS)
    await refresh_ticket_controls(channel, ticket)


class CloseRequestButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"tkt:req:(?P<action>accept|deny):(?P<tid>\d+)",
):
    def __init__(self, action: str, ticket_id: int):
        self.action = action
        self.ticket_id = int(ticket_id)
        super().__init__(
            discord.ui.Button(
                label="Close Ticket" if action == "accept" else "Keep Open",
                style=discord.ButtonStyle.danger if action == "accept" else discord.ButtonStyle.secondary,
                custom_id=f"tkt:req:{action}:{ticket_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        return cls(match["action"], int(match["tid"]))

    async def callback(self, interaction: discord.Interaction):
        ticket = get_ticket(interaction.guild_id, self.ticket_id)
        if ticket is None or not ticket.get("open"):
            await interaction.response.send_message(
                embed=error_embed("Unknown Ticket", "This ticket is no longer open."),
                ephemeral=True,
            )
            return

        panel = get_panel(interaction.guild_id, ticket["panel_id"]) if ticket.get("panel_id") else None
        if interaction.user.id != ticket["opener_id"] and not is_support(interaction.user, panel):
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "Only the ticket opener can respond to this close request."),
                ephemeral=True,
            )
            return

        request = ticket.get("close_request") or {}
        if self.action == "deny":
            await clear_close_request(interaction.channel, ticket, disable_message=False)
            await interaction.response.edit_message(
                embed=info_embed(
                    "Close Request Denied",
                    f"{interaction.user.mention} wants to keep this ticket open.",
                ),
                view=None,
            )
            return

        await interaction.response.edit_message(
            embed=info_embed("Close Request Accepted", "This ticket is being closed."),
            view=None,
        )
        ticket["close_request"] = None
        save_ticket(ticket)
        await close_ticket(
            interaction.client,
            interaction.channel,
            ticket,
            interaction.user,
            request.get("reason"),
        )


def ticket_controls_view(ticket_id: int, *, claimed: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TicketActionButton("close", ticket_id))
    view.add_item(TicketActionButton("closereason", ticket_id))
    view.add_item(TicketActionButton("unclaim" if claimed else "claim", ticket_id))
    return view


# --- Panel interactions ----------------------------------------------------

class TicketFormModal(discord.ui.Modal):
    def __init__(self, panel: dict):
        super().__init__(title=truncate(panel.get("title") or panel["name"] or "Open Ticket", 45))
        self.panel_id = panel["id"]
        self.questions = panel.get("form", [])[:MAX_FORM_QUESTIONS]
        self.inputs: list[discord.ui.TextInput] = []
        for question in self.questions:
            text_input = discord.ui.TextInput(
                label=truncate(question.get("label", "Question"), 45),
                style=(
                    discord.TextStyle.paragraph
                    if question.get("style") == "paragraph"
                    else discord.TextStyle.short
                ),
                placeholder=truncate(question.get("placeholder") or "", 100) or None,
                required=bool(question.get("required", True)),
                max_length=1000,
            )
            self.inputs.append(text_input)
            self.add_item(text_input)

    async def on_submit(self, interaction: discord.Interaction):
        panel = get_panel(interaction.guild_id, self.panel_id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Panel", "This ticket panel no longer exists."),
                ephemeral=True,
            )
            return

        answers = [
            {"question": question.get("label", "Question"), "answer": text_input.value.strip()}
            for question, text_input in zip(self.questions, self.inputs)
        ]
        await interaction.response.defer(ephemeral=True, thinking=True)
        _, message = await create_ticket(
            interaction.client,
            interaction.guild,
            interaction.user,
            panel,
            form_answers=answers,
        )
        await interaction.followup.send(embed=info_embed("Ticket", message), ephemeral=True)


async def start_ticket(interaction: discord.Interaction, panel: Optional[dict]):
    if panel and panel.get("form"):
        await interaction.response.send_modal(TicketFormModal(panel))
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    channel, message = await create_ticket(interaction.client, interaction.guild, interaction.user, panel)
    embed = info_embed("Ticket", message) if channel else error_embed("Unable To Open Ticket", message)
    await interaction.followup.send(embed=embed, ephemeral=True)


class PanelOpenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"tkt:open:(?P<pid>[a-f0-9]+)"):
    def __init__(self, panel: dict):
        self.panel_id = panel["id"]
        emoji = None
        if panel.get("button_emoji"):
            try:
                emoji = discord.PartialEmoji.from_str(panel["button_emoji"])
            except (ValueError, TypeError):
                emoji = None
        super().__init__(
            discord.ui.Button(
                label=truncate(panel.get("button_label") or panel["name"] or "Open Ticket", 80),
                style=BUTTON_STYLES.get(panel.get("button_style", "primary"), discord.ButtonStyle.primary),
                emoji=emoji,
                custom_id=f"tkt:open:{panel['id']}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        panel = get_panel(interaction.guild_id, match["pid"]) or {**copy.deepcopy(DEFAULT_PANEL), "id": match["pid"]}
        return cls(panel)

    async def callback(self, interaction: discord.Interaction):
        panel = get_panel(interaction.guild_id, self.panel_id)
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Panel", "This ticket panel no longer exists."),
                ephemeral=True,
            )
            return
        await start_ticket(interaction, panel)


class MultiPanelSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"tkt:mpanel:(?P<mid>[a-f0-9]+)"):
    def __init__(self, multipanel_id: str, options: list[discord.SelectOption]):
        self.multipanel_id = multipanel_id
        super().__init__(
            discord.ui.Select(
                placeholder="Select a ticket type...",
                options=options,
                min_values=1,
                max_values=1,
                custom_id=f"tkt:mpanel:{multipanel_id}",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match: re.Match[str]):
        return cls(match["mid"], item.options)

    async def callback(self, interaction: discord.Interaction):
        panel = get_panel(interaction.guild_id, self.item.values[0])
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Panel", "This ticket panel no longer exists."),
                ephemeral=True,
            )
            return
        await start_ticket(interaction, panel)


def build_panel_embed(guild: discord.Guild, panel: dict) -> discord.Embed:
    embed = discord.Embed(
        title=panel.get("title") or panel["name"],
        description=panel.get("description") or "Click the button below to open a ticket.",
        color=panel_colour(panel),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    if panel.get("image"):
        embed.set_image(url=panel["image"])
    if panel.get("footer"):
        embed.set_footer(text=panel["footer"], icon_url=LAPD_ICON)
    else:
        brand_footer(embed)
    return embed


def build_panel_view(panel: dict) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(PanelOpenButton(panel))
    return view


def build_multipanel_embed(guild: discord.Guild, multipanel: dict) -> discord.Embed:
    panels = [get_panel(guild.id, panel_id) for panel_id in multipanel.get("panels", [])]
    panels = [panel for panel in panels if panel is not None]

    listing = "\n".join(
        f"> **{panel['name']}** — {'`Disabled`' if panel.get('disabled') else '`Open`'}"
        for panel in panels
    ) or "> No ticket panels are attached to this multi-panel."

    embed = discord.Embed(
        title=multipanel["name"],
        description=embed_description(
            multipanel.get("description") or "Select an option below to open a ticket.",
            listing,
        ),
        color=BLANK_COLOR,
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    if multipanel.get("image"):
        embed.set_image(url=multipanel["image"])
    if multipanel.get("footer"):
        embed.set_footer(text=multipanel["footer"], icon_url=LAPD_ICON)
    else:
        brand_footer(embed)
    return embed


def build_multipanel_view(guild: discord.Guild, multipanel: dict) -> Optional[discord.ui.View]:
    panels = [get_panel(guild.id, panel_id) for panel_id in multipanel.get("panels", [])]
    panels = [panel for panel in panels if panel is not None]
    if not panels:
        return None

    view = discord.ui.View(timeout=None)
    if multipanel.get("style") == "dropdown":
        options = [
            discord.SelectOption(
                label=truncate(panel["name"], 100),
                value=panel["id"],
                description=truncate(panel.get("description") or "", 100) or None,
            )
            for panel in panels[:25]
        ]
        view.add_item(MultiPanelSelect(multipanel["id"], options))
    else:
        for panel in panels[:MAX_PANEL_BUTTONS]:
            view.add_item(PanelOpenButton(panel))
    return view


async def _post_panel_message(
    bot: commands.Bot,
    guild: discord.Guild,
    record: dict,
    embed: discord.Embed,
    view: discord.ui.View,
    save,
) -> tuple[bool, str]:
    channel = guild.get_channel(int(record["channel"])) if record.get("channel") else None
    if channel is None:
        return False, "This panel has no valid channel configured."

    previous_message_id = record.get("message_id")
    previous_channel_id = record.get("message_channel_id") or record.get("channel")

    try:
        message = await channel.send(embed=embed, view=view)
    except discord.Forbidden:
        return False, f"I do not have permission to send messages in {channel.mention}."
    except discord.HTTPException:
        return False, "Discord rejected the panel message."

    if previous_message_id and previous_channel_id:
        old_channel = guild.get_channel(int(previous_channel_id))
        if old_channel is not None:
            try:
                previous = await old_channel.fetch_message(int(previous_message_id))
                await previous.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

    record["message_id"] = message.id
    record["message_channel_id"] = channel.id
    save(guild.id, record)
    return True, f"Panel sent to {channel.mention}."


async def send_panel(bot: commands.Bot, guild: discord.Guild, panel: dict) -> tuple[bool, str]:
    return await _post_panel_message(
        bot,
        guild,
        panel,
        build_panel_embed(guild, panel),
        build_panel_view(panel),
        save_panel,
    )


async def send_multipanel(bot: commands.Bot, guild: discord.Guild, multipanel: dict) -> tuple[bool, str]:
    view = build_multipanel_view(guild, multipanel)
    if view is None:
        return False, "Attach at least one ticket panel to this multi-panel before sending it."
    return await _post_panel_message(
        bot,
        guild,
        multipanel,
        build_multipanel_embed(guild, multipanel),
        view,
        save_multipanel,
    )


# --- Management UI ---------------------------------------------------------

class BaseTicketView(discord.ui.View):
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


class BasePanelView(BaseTicketView):
    def __init__(self, guild, author, panel_id: str, *, timeout: float = 300):
        super().__init__(guild, author, timeout=timeout)
        self.panel_id = panel_id

    @property
    def panel(self) -> Optional[dict]:
        return get_panel(self.guild.id, self.panel_id)


async def _render(interaction: discord.Interaction, view: BaseTicketView):
    await interaction.response.edit_message(embed=view.get_embed(), view=view)


async def _render_deleted(interaction: discord.Interaction, guild, author):
    view = TicketsHomeView(guild, author)
    await interaction.response.edit_message(
        embed=error_embed("Unknown Panel", "That ticket panel no longer exists."),
        view=view,
    )


class _ChannelPicker(discord.ui.ChannelSelect):
    def __init__(self, channel_types: list[discord.ChannelType]):
        super().__init__(placeholder="Select a channel...", channel_types=channel_types, row=0)

    async def callback(self, interaction: discord.Interaction):
        self.view.selected = self.values[0].id
        await interaction.response.defer()


class _RolePicker(discord.ui.RoleSelect):
    def __init__(self, defaults: list[discord.Role]):
        super().__init__(placeholder="Select roles...", min_values=0, max_values=25, row=0)
        if defaults:
            self.default_values = defaults[:25]

    async def callback(self, interaction: discord.Interaction):
        self.view.selected = [role.id for role in self.values]
        await interaction.response.defer()


class ChannelSettingView(BaseTicketView):
    """Reusable channel picker that writes the chosen channel through ``apply``."""

    def __init__(self, guild, author, *, label, description, current, apply, parent, channel_types=None):
        super().__init__(guild, author, timeout=180)
        self.label = label
        self.description = description
        self.selected = current
        self.apply = apply
        self.parent = parent
        self.add_item(_ChannelPicker(channel_types or [discord.ChannelType.text]))

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Configure: {self.label}",
            description=embed_description(
                self.description,
                f"> **Current:** {_display_channel(self.guild, self.selected)}",
                "Select a channel below, then press **Save**.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.selected is None:
            await interaction.response.send_message(
                embed=error_embed("No Channel", "Select a channel first."), ephemeral=True
            )
            return
        self.apply(self.selected)
        await _render(interaction, self.parent)

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.apply(None)
        await _render(interaction, self.parent)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, self.parent)


class RoleSettingView(BaseTicketView):
    """Reusable role-list picker that writes the chosen roles through ``apply``."""

    def __init__(self, guild, author, *, label, description, current, apply, parent):
        super().__init__(guild, author, timeout=180)
        self.label = label
        self.description = description
        self.selected = [int(role_id) for role_id in current or []]
        self.apply = apply
        self.parent = parent

        defaults = [guild.get_role(role_id) for role_id in self.selected]
        self.add_item(_RolePicker([role for role in defaults if role is not None]))

    def get_embed(self) -> discord.Embed:
        embed = discord.Embed(
            title=f"Configure: {self.label}",
            description=embed_description(
                self.description,
                f"> **Current:** {_display_roles(self.guild, self.selected)}",
                "Select roles below, then press **Save**.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Save", style=discord.ButtonStyle.green, row=1)
    async def save_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.apply(self.selected)
        await _render(interaction, self.parent)

    @discord.ui.button(label="Clear", style=discord.ButtonStyle.danger, row=1)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.apply([])
        await _render(interaction, self.parent)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, self.parent)


class UserIdsModal(discord.ui.Modal):
    user_ids = discord.ui.TextInput(
        label="User IDs",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=1500,
        placeholder="Comma or space separated user IDs. Leave empty to clear.",
    )

    def __init__(self, *, title: str, current: list[int], apply, parent: BaseTicketView):
        super().__init__(title=truncate(title, 45))
        self.user_ids.default = ", ".join(str(user_id) for user_id in current or [])
        self.apply = apply
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.user_ids.value or ""
        parsed = [int(match) for match in re.findall(r"\d{15,20}", raw)]
        self.apply(list(dict.fromkeys(parsed)))
        await _render(interaction, self.parent)


class TextSettingModal(discord.ui.Modal):
    """Single free-text setting; ``apply`` returns an error string when invalid."""

    def __init__(self, *, title: str, label: str, current: str, apply, parent: BaseTicketView,
                 style: discord.TextStyle = discord.TextStyle.short, required: bool = False,
                 placeholder: Optional[str] = None, max_length: int = 500):
        super().__init__(title=truncate(title, 45))
        self.apply = apply
        self.parent = parent
        self.field = discord.ui.TextInput(
            label=truncate(label, 45),
            style=style,
            required=required,
            max_length=max_length,
            placeholder=truncate(placeholder or "", 100) or None,
            default=truncate(current or "", max_length) or None,
        )
        self.add_item(self.field)

    async def on_submit(self, interaction: discord.Interaction):
        error = self.apply((self.field.value or "").strip())
        if error:
            await interaction.response.send_message(embed=error_embed("Invalid Value", error), ephemeral=True)
            return
        await _render(interaction, self.parent)


class CreatePanelModal(discord.ui.Modal, title="Create Ticket Panel"):
    name = discord.ui.TextInput(label="Panel name", max_length=80, placeholder="General Support")

    def __init__(self, guild, author):
        super().__init__()
        self.guild = guild
        self.author = author

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        if find_panel_by_name(self.guild.id, name):
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"A panel named **{name}** already exists."),
                ephemeral=True,
            )
            return
        panel = create_panel(self.guild.id, name)
        view = PanelManageView(self.guild, self.author, panel["id"])
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EditPanelModal(discord.ui.Modal, title="Edit Ticket Panel"):
    name = discord.ui.TextInput(label="Panel name", max_length=80)
    embed_title = discord.ui.TextInput(label="Embed title", max_length=200, required=False)
    description = discord.ui.TextInput(
        label="Embed description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=2000,
    )

    def __init__(self, guild, author, panel: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.panel_id = panel["id"]
        self.name.default = panel["name"]
        self.embed_title.default = panel.get("title") or ""
        self.description.default = panel.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        name = self.name.value.strip()
        existing = find_panel_by_name(self.guild.id, name)
        if existing and existing["id"] != self.panel_id:
            await interaction.response.send_message(
                embed=error_embed("Duplicate Name", f"A panel named **{name}** already exists."),
                ephemeral=True,
            )
            return

        panel = get_panel(self.guild.id, self.panel_id)
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        panel["name"] = name
        panel["title"] = self.embed_title.value.strip() or name
        panel["description"] = self.description.value.strip()
        save_panel(self.guild.id, panel)
        await _render(interaction, PanelGeneralView(self.guild, self.author, self.panel_id))


class TicketsHomeView(BaseTicketView):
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
                        description=truncate(
                            f"{'Disabled' if panel.get('disabled') else 'Enabled'} • "
                            f"{len(panel.get('form', []))} form question(s)",
                            100,
                        ),
                    )
                    for panel in panels[:25]
                ],
                row=0,
            )
            select.callback = self._select_panel
            self.add_item(select)
            self._select = select

    async def _select_panel(self, interaction: discord.Interaction):
        panel_id = self._select.values[0]
        if get_panel(self.guild.id, panel_id) is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await _render(interaction, PanelManageView(self.guild, self.author, panel_id))

    def get_embed(self) -> discord.Embed:
        panels = list_panels(self.guild.id)
        config = get_config(self.guild.id)
        open_tickets = len(list_tickets(self.guild.id, only_open=True))

        listing = "\n".join(
            f"> **{panel['name']}** — {'`Disabled`' if panel.get('disabled') else '`Enabled`'} • "
            f"Category: {_display_channel(self.guild, panel.get('category') or config.get('category'))}"
            for panel in panels[:25]
        ) or "> No ticket panels have been created yet."

        embed = discord.Embed(
            title="Ticket Panels",
            description=embed_description(
                "Create and manage ticket panels, multi-panels, and server-wide ticket settings.",
                listing,
                f"> **Open Tickets:** `{open_tickets}`\n"
                f"> **Support Roles:** {_display_roles(self.guild, config.get('support_roles', []))}\n"
                f"> **Transcript Channel:** {_display_channel(self.guild, config.get('transcript_channel'))}",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=self.guild.name, icon_url=self.guild.icon.url if self.guild.icon else LAPD_ICON)
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Create Panel", style=discord.ButtonStyle.green, row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreatePanelModal(self.guild, self.author))

    @discord.ui.button(label="Multi-Panels", style=discord.ButtonStyle.primary, row=1)
    async def multipanels_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, MultiPanelsHomeView(self.guild, self.author))

    @discord.ui.button(label="Server Settings", style=discord.ButtonStyle.primary, row=1)
    async def settings_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketSettingsView(self.guild, self.author))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketsHomeView(self.guild, self.author))


class PanelManageView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        config = get_config(self.guild.id)

        embed = discord.Embed(
            title=f"Panel: {panel['name']}",
            description=embed_description(
                panel.get("description") or "No description set.",
                f"> **Status:** {'`Disabled`' if panel.get('disabled') else '`Enabled`'}\n"
                f"> **Panel Channel:** {_display_channel(self.guild, panel.get('channel'))}\n"
                f"> **Ticket Category:** {_display_channel(self.guild, panel.get('category') or config.get('category'))}\n"
                f"> **Support Roles:** {_display_roles(self.guild, panel.get('support_roles', []))}\n"
                f"> **Form Questions:** `{len(panel.get('form', []))}`",
                "Use the dropdown below to configure this panel.",
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Choose a category...",
        options=[
            discord.SelectOption(label="General", value="general", description="Name, channel, category, naming, limits"),
            discord.SelectOption(label="Access", value="access", description="Support roles, pings, transcripts"),
            discord.SelectOption(label="Messages & Form", value="messages", description="Welcome message and form questions"),
            discord.SelectOption(label="Appearance", value="appearance", description="Button, colour, image, footer"),
        ],
        row=0,
    )
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        if self.panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        choice = select.values[0]
        views = {
            "general": PanelGeneralView,
            "access": PanelAccessView,
            "messages": PanelMessagesView,
            "appearance": PanelAppearanceView,
        }
        await _render(interaction, views[choice](self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Send Panel", style=discord.ButtonStyle.green, row=1)
    async def send_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.defer()
        ok, message = await send_panel(interaction.client, self.guild, panel)
        await interaction.followup.send(
            embed=success_embed("Panel Sent", message) if ok else error_embed("Unable To Send Panel", message),
            ephemeral=True,
        )

    @discord.ui.button(label="Back to Panels", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketsHomeView(self.guild, self.author))


class PanelGeneralView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        config = get_config(self.guild.id)
        limit = panel.get("max_open_per_user")
        embed = discord.Embed(
            title=f"General: {panel['name']}",
            description=embed_description(
                f"> **Embed Title:** {panel.get('title') or '`Not set`'}\n"
                f"> **Panel Channel:** {_display_channel(self.guild, panel.get('channel'))}\n"
                f"> **Ticket Category:** {_display_channel(self.guild, panel.get('category'))}\n"
                f"> **Naming Scheme:** `{panel.get('naming_scheme') or config.get('naming_scheme')}`"
                f"{'' if panel.get('naming_scheme') else ' (inherited)'}\n"
                f"> **Max Open Per User:** `{limit if limit is not None else config.get('max_open_per_user')}`"
                f"{'' if limit is not None else ' (inherited)'}\n"
                f"> **Status:** {'`Disabled`' if panel.get('disabled') else '`Enabled`'}",
                f"Naming placeholders: {NAMING_PLACEHOLDERS}",
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(EditPanelModal(self.guild, self.author, panel))

    @discord.ui.button(label="Panel Channel", style=discord.ButtonStyle.primary, row=0)
    async def channel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        view = ChannelSettingView(
            self.guild,
            self.author,
            label="Panel Channel",
            description="The channel the panel message is posted in.",
            current=panel.get("channel"),
            apply=lambda value: update_panel_field(self.guild.id, self.panel_id, "channel", value),
            parent=PanelGeneralView(self.guild, self.author, self.panel_id),
        )
        await _render(interaction, view)

    @discord.ui.button(label="Ticket Category", style=discord.ButtonStyle.primary, row=0)
    async def category_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        view = ChannelSettingView(
            self.guild,
            self.author,
            label="Ticket Category",
            description="New ticket channels for this panel are created here.",
            current=panel.get("category"),
            apply=lambda value: update_panel_field(self.guild.id, self.panel_id, "category", value),
            parent=PanelGeneralView(self.guild, self.author, self.panel_id),
            channel_types=[discord.ChannelType.category],
        )
        await _render(interaction, view)

    @discord.ui.button(label="Naming Scheme", style=discord.ButtonStyle.secondary, row=1)
    async def naming_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            update_panel_field(self.guild.id, self.panel_id, "naming_scheme", value or None)
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Panel Naming Scheme",
                label="Naming scheme",
                current=panel.get("naming_scheme") or "",
                placeholder="ticket-{id} • leave empty to inherit",
                apply=apply,
                parent=PanelGeneralView(self.guild, self.author, self.panel_id),
                max_length=100,
            )
        )

    @discord.ui.button(label="Max Open Per User", style=discord.ButtonStyle.secondary, row=1)
    async def max_open_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            if not value:
                update_panel_field(self.guild.id, self.panel_id, "max_open_per_user", None)
                return None
            if not value.isdigit():
                return "Enter a whole number, or leave the field empty to inherit the server setting."
            update_panel_field(self.guild.id, self.panel_id, "max_open_per_user", int(value))
            return None

        limit = panel.get("max_open_per_user")
        await interaction.response.send_modal(
            TextSettingModal(
                title="Max Open Tickets",
                label="Max open tickets per user",
                current="" if limit is None else str(limit),
                placeholder="0 for unlimited • empty to inherit",
                apply=apply,
                parent=PanelGeneralView(self.guild, self.author, self.panel_id),
                max_length=4,
            )
        )

    @discord.ui.button(label="Toggle Enabled", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        update_panel_field(self.guild.id, self.panel_id, "disabled", not panel.get("disabled"))
        await _render(interaction, PanelGeneralView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Delete Panel", style=discord.ButtonStyle.danger, row=2)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await _render(interaction, ConfirmDeletePanelView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))


class ConfirmDeletePanelView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        name = panel["name"] if panel else "this panel"
        embed = warning_embed(
            "Delete Panel",
            f"Are you sure you want to delete **{name}**? Existing tickets are not affected.",
        )
        return embed

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        delete_panel(self.guild.id, self.panel_id)
        await _render(interaction, TicketsHomeView(self.guild, self.author))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelGeneralView(self.guild, self.author, self.panel_id))


PANEL_ROLE_SETTINGS = {
    "support_roles": ("Support Roles", "These roles can see and manage tickets opened from this panel."),
    "ping_roles": ("Ping Roles", "These roles are mentioned when a ticket is opened from this panel."),
}


class PanelAccessView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        embed = discord.Embed(
            title=f"Access: {panel['name']}",
            description=embed_description(
                f"> **Support Roles:** {_display_roles(self.guild, panel.get('support_roles', []))}\n"
                f"> **Support Users:** {_display_users(panel.get('support_users', []))}\n"
                f"> **Ping Roles:** {_display_roles(self.guild, panel.get('ping_roles', []))}\n"
                f"> **Mention Opener:** {'`Yes`' if panel.get('mention_opener', True) else '`No`'}\n"
                f"> **Transcript Channel:** {_display_channel(self.guild, panel.get('transcript_channel'))}",
                "Server-wide support roles always have access in addition to these.",
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a role setting to configure...",
        options=[
            discord.SelectOption(label=label, value=key, description=truncate(description, 100))
            for key, (label, description) in PANEL_ROLE_SETTINGS.items()
        ],
        row=0,
    )
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        key = select.values[0]
        label, description = PANEL_ROLE_SETTINGS[key]
        view = RoleSettingView(
            self.guild,
            self.author,
            label=label,
            description=description,
            current=panel.get(key, []),
            apply=lambda value: update_panel_field(self.guild.id, self.panel_id, key, value),
            parent=PanelAccessView(self.guild, self.author, self.panel_id),
        )
        await _render(interaction, view)

    @discord.ui.button(label="Support Users", style=discord.ButtonStyle.primary, row=1)
    async def users_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(
            UserIdsModal(
                title="Panel Support Users",
                current=panel.get("support_users", []),
                apply=lambda value: update_panel_field(self.guild.id, self.panel_id, "support_users", value),
                parent=PanelAccessView(self.guild, self.author, self.panel_id),
            )
        )

    @discord.ui.button(label="Transcript Channel", style=discord.ButtonStyle.primary, row=1)
    async def transcript_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        view = ChannelSettingView(
            self.guild,
            self.author,
            label="Panel Transcript Channel",
            description="Transcripts for this panel's tickets are archived here. Falls back to the server setting.",
            current=panel.get("transcript_channel"),
            apply=lambda value: update_panel_field(self.guild.id, self.panel_id, "transcript_channel", value),
            parent=PanelAccessView(self.guild, self.author, self.panel_id),
        )
        await _render(interaction, view)

    @discord.ui.button(label="Toggle Mention Opener", style=discord.ButtonStyle.secondary, row=1)
    async def mention_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        update_panel_field(self.guild.id, self.panel_id, "mention_opener", not panel.get("mention_opener", True))
        await _render(interaction, PanelAccessView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))


class PanelMessagesView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        questions = panel.get("form", [])
        listing = "\n".join(
            f"> `{index + 1}.` **{truncate(question.get('label', 'Question'), 60)}** — "
            f"{QUESTION_STYLES.get(question.get('style'), 'Short Text')}"
            f"{'' if question.get('required', True) else ' • Optional'}"
            for index, question in enumerate(questions)
        ) or "> No form questions. Tickets open immediately when the button is pressed."

        embed = discord.Embed(
            title=f"Messages & Form: {panel['name']}",
            description=embed_description(
                "**Welcome Message**",
                truncate(panel.get("welcome_message") or DEFAULT_WELCOME_MESSAGE, 700),
                "**Form Questions**",
                listing,
                "Placeholders: `{user}`, `{user_mention}`, `{user_id}`, `{server}`, `{panel}`, `{ticket_id}`, `{subject}`",
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Welcome Message", style=discord.ButtonStyle.primary, row=0)
    async def welcome_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            update_panel_field(
                self.guild.id, self.panel_id, "welcome_message", value or DEFAULT_WELCOME_MESSAGE
            )
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Welcome Message",
                label="Message shown in new tickets",
                current=panel.get("welcome_message") or DEFAULT_WELCOME_MESSAGE,
                style=discord.TextStyle.paragraph,
                apply=apply,
                parent=PanelMessagesView(self.guild, self.author, self.panel_id),
                max_length=2000,
            )
        )

    @discord.ui.button(label="Manage Form", style=discord.ButtonStyle.primary, row=0)
    async def form_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))


class FormQuestionModal(discord.ui.Modal):
    label = discord.ui.TextInput(label="Question", max_length=45, placeholder="What do you need help with?")
    style = discord.ui.TextInput(
        label="Style (short / paragraph)",
        max_length=10,
        default="short",
    )
    placeholder = discord.ui.TextInput(label="Placeholder", max_length=100, required=False)
    required = discord.ui.TextInput(label="Required? (yes / no)", max_length=3, default="yes")

    def __init__(self, guild, author, panel_id: str, index: Optional[int] = None, question: Optional[dict] = None):
        super().__init__(title="Edit Question" if question else "Add Question")
        self.guild = guild
        self.author = author
        self.panel_id = panel_id
        self.index = index
        if question:
            self.label.default = question.get("label", "")
            self.style.default = question.get("style", "short")
            self.placeholder.default = question.get("placeholder") or ""
            self.required.default = "yes" if question.get("required", True) else "no"

    async def on_submit(self, interaction: discord.Interaction):
        panel = get_panel(self.guild.id, self.panel_id)
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        style = self.style.value.strip().lower()
        if style not in QUESTION_STYLES:
            await interaction.response.send_message(
                embed=error_embed("Invalid Style", "Style must be `short` or `paragraph`."),
                ephemeral=True,
            )
            return

        question = {
            "label": self.label.value.strip(),
            "style": style,
            "placeholder": self.placeholder.value.strip(),
            "required": self.required.value.strip().lower() not in {"no", "n", "false", "0"},
        }

        questions = panel.get("form", [])
        if self.index is None:
            if len(questions) >= MAX_FORM_QUESTIONS:
                await interaction.response.send_message(
                    embed=error_embed(
                        "Form Full",
                        f"A ticket form can hold at most **{MAX_FORM_QUESTIONS}** questions.",
                    ),
                    ephemeral=True,
                )
                return
            questions.append(question)
        else:
            questions[self.index] = question

        panel["form"] = questions
        save_panel(self.guild.id, panel)
        await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))


class PanelFormView(BasePanelView):
    def __init__(self, guild, author, panel_id):
        super().__init__(guild, author, panel_id)
        panel = self.panel
        questions = (panel or {}).get("form", [])
        if questions:
            select = discord.ui.Select(
                placeholder="Select a question to edit...",
                options=[
                    discord.SelectOption(
                        label=truncate(f"{index + 1}. {question.get('label', 'Question')}", 100),
                        value=str(index),
                        description=truncate(QUESTION_STYLES.get(question.get("style"), "Short Text"), 100),
                    )
                    for index, question in enumerate(questions)
                ],
                row=0,
            )
            select.callback = self._select_question
            self.add_item(select)
            self._select = select

    async def _select_question(self, interaction: discord.Interaction):
        index = int(self._select.values[0])
        panel = self.panel
        if panel is None or index >= len(panel.get("form", [])):
            await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))
            return
        await _render(interaction, FormQuestionView(self.guild, self.author, self.panel_id, index))

    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        questions = panel.get("form", [])
        listing = "\n".join(
            f"> `{index + 1}.` **{truncate(question.get('label', 'Question'), 60)}** — "
            f"{QUESTION_STYLES.get(question.get('style'), 'Short Text')}"
            f"{'' if question.get('required', True) else ' • Optional'}"
            for index, question in enumerate(questions)
        ) or "> No questions yet."

        embed = discord.Embed(
            title=f"Form: {panel['name']}",
            description=embed_description(
                f"Questions are asked in a pop-up form when a member opens a ticket "
                f"(maximum {MAX_FORM_QUESTIONS}).",
                listing,
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Add Question", style=discord.ButtonStyle.green, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        if len(panel.get("form", [])) >= MAX_FORM_QUESTIONS:
            await interaction.response.send_message(
                embed=error_embed("Form Full", f"A ticket form can hold at most **{MAX_FORM_QUESTIONS}** questions."),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(FormQuestionModal(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelMessagesView(self.guild, self.author, self.panel_id))


class FormQuestionView(BasePanelView):
    def __init__(self, guild, author, panel_id, index: int):
        super().__init__(guild, author, panel_id)
        self.index = index

    def _question(self) -> Optional[dict]:
        panel = self.panel
        if panel is None:
            return None
        questions = panel.get("form", [])
        if self.index >= len(questions):
            return None
        return questions[self.index]

    def get_embed(self) -> discord.Embed:
        question = self._question()
        if question is None:
            return error_embed("Unknown Question", "That question no longer exists.")
        embed = discord.Embed(
            title=f"Question {self.index + 1}",
            description=embed_description(
                f"> **Question:** {question.get('label')}\n"
                f"> **Style:** {QUESTION_STYLES.get(question.get('style'), 'Short Text')}\n"
                f"> **Placeholder:** {question.get('placeholder') or '`None`'}\n"
                f"> **Required:** {'`Yes`' if question.get('required', True) else '`No`'}",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    def _move(self, offset: int) -> bool:
        panel = self.panel
        if panel is None:
            return False
        questions = panel.get("form", [])
        target = self.index + offset
        if target < 0 or target >= len(questions):
            return False
        questions[self.index], questions[target] = questions[target], questions[self.index]
        panel["form"] = questions
        save_panel(self.guild.id, panel)
        self.index = target
        return True

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        question = self._question()
        if question is None:
            await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))
            return
        await interaction.response.send_modal(
            FormQuestionModal(self.guild, self.author, self.panel_id, self.index, question)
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
        panel = self.panel
        if panel is not None:
            questions = panel.get("form", [])
            if self.index < len(questions):
                questions.pop(self.index)
                panel["form"] = questions
                save_panel(self.guild.id, panel)
        await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelFormView(self.guild, self.author, self.panel_id))


class PanelButtonModal(discord.ui.Modal, title="Edit Panel Button"):
    label = discord.ui.TextInput(label="Button label", max_length=80)
    emoji = discord.ui.TextInput(label="Button emoji", max_length=60, required=False, placeholder="🎫 or <:name:id>")

    def __init__(self, guild, author, panel: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.panel_id = panel["id"]
        self.label.default = panel.get("button_label") or "Open Ticket"
        self.emoji.default = panel.get("button_emoji") or ""

    async def on_submit(self, interaction: discord.Interaction):
        emoji = self.emoji.value.strip()
        if emoji:
            try:
                discord.PartialEmoji.from_str(emoji)
            except (ValueError, TypeError):
                await interaction.response.send_message(
                    embed=error_embed("Invalid Emoji", "That emoji could not be parsed."),
                    ephemeral=True,
                )
                return

        panel = get_panel(self.guild.id, self.panel_id)
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        panel["button_label"] = self.label.value.strip() or "Open Ticket"
        panel["button_emoji"] = emoji or None
        save_panel(self.guild.id, panel)
        await _render(interaction, PanelAppearanceView(self.guild, self.author, self.panel_id))


class PanelAppearanceView(BasePanelView):
    def get_embed(self) -> discord.Embed:
        panel = self.panel
        if panel is None:
            return error_embed("Unknown Panel", "That ticket panel no longer exists.")
        embed = discord.Embed(
            title=f"Appearance: {panel['name']}",
            description=embed_description(
                f"> **Button Label:** {panel.get('button_label') or '`Not set`'}\n"
                f"> **Button Emoji:** {panel.get('button_emoji') or '`None`'}\n"
                f"> **Button Style:** `{BUTTON_STYLE_LABELS.get(panel.get('button_style', 'primary'))}`\n"
                f"> **Embed Colour:** `#{panel_colour(panel):06X}`\n"
                f"> **Image:** {panel.get('image') or '`None`'}\n"
                f"> **Footer:** {panel.get('footer') or '`LAPD Management`'}",
                "Re-send the panel after changing its appearance.",
            ),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a button style...",
        options=[
            discord.SelectOption(label=label, value=key)
            for key, label in BUTTON_STYLE_LABELS.items()
        ],
        row=0,
    )
    async def style_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        if self.panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        update_panel_field(self.guild.id, self.panel_id, "button_style", select.values[0])
        await _render(interaction, PanelAppearanceView(self.guild, self.author, self.panel_id))

    @discord.ui.button(label="Edit Button", style=discord.ButtonStyle.primary, row=1)
    async def button_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return
        await interaction.response.send_modal(PanelButtonModal(self.guild, self.author, panel))

    @discord.ui.button(label="Embed Colour", style=discord.ButtonStyle.primary, row=1)
    async def colour_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            if not value:
                update_panel_field(self.guild.id, self.panel_id, "colour", BLANK_COLOR)
                return None
            try:
                colour = int(value.lstrip("#"), 16)
            except ValueError:
                return "Enter a hex colour such as `#2B2D31`."
            if not 0 <= colour <= 0xFFFFFF:
                return "Enter a hex colour such as `#2B2D31`."
            update_panel_field(self.guild.id, self.panel_id, "colour", colour)
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Embed Colour",
                label="Hex colour",
                current=f"#{panel_colour(panel):06X}",
                placeholder="#2B2D31",
                apply=apply,
                parent=PanelAppearanceView(self.guild, self.author, self.panel_id),
                max_length=9,
            )
        )

    @discord.ui.button(label="Image", style=discord.ButtonStyle.secondary, row=1)
    async def image_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            if value and not value.startswith(("http://", "https://")):
                return "Enter a valid image URL, or leave the field empty to remove it."
            update_panel_field(self.guild.id, self.panel_id, "image", value or None)
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Panel Image",
                label="Image URL",
                current=panel.get("image") or "",
                placeholder="https://...",
                apply=apply,
                parent=PanelAppearanceView(self.guild, self.author, self.panel_id),
                max_length=400,
            )
        )

    @discord.ui.button(label="Footer", style=discord.ButtonStyle.secondary, row=1)
    async def footer_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        panel = self.panel
        if panel is None:
            await _render_deleted(interaction, self.guild, self.author)
            return

        def apply(value: str) -> Optional[str]:
            update_panel_field(self.guild.id, self.panel_id, "footer", value or None)
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Panel Footer",
                label="Footer text",
                current=panel.get("footer") or "",
                apply=apply,
                parent=PanelAppearanceView(self.guild, self.author, self.panel_id),
                max_length=200,
            )
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, PanelManageView(self.guild, self.author, self.panel_id))


# --- Multi-panel management ------------------------------------------------

class CreateMultiPanelModal(discord.ui.Modal, title="Create Multi-Panel"):
    name = discord.ui.TextInput(label="Multi-panel name", max_length=80, placeholder="Support")

    def __init__(self, guild, author):
        super().__init__()
        self.guild = guild
        self.author = author

    async def on_submit(self, interaction: discord.Interaction):
        multipanel = create_multipanel(self.guild.id, self.name.value.strip())
        view = MultiPanelManageView(self.guild, self.author, multipanel["id"])
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class EditMultiPanelModal(discord.ui.Modal, title="Edit Multi-Panel"):
    name = discord.ui.TextInput(label="Multi-panel name", max_length=80)
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=2000,
    )

    def __init__(self, guild, author, multipanel: dict):
        super().__init__()
        self.guild = guild
        self.author = author
        self.multipanel_id = multipanel["id"]
        self.name.default = multipanel["name"]
        self.description.default = multipanel.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        multipanel = get_multipanel(self.guild.id, self.multipanel_id)
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return
        multipanel["name"] = self.name.value.strip()
        multipanel["description"] = self.description.value.strip()
        save_multipanel(self.guild.id, multipanel)
        await _render(interaction, MultiPanelManageView(self.guild, self.author, self.multipanel_id))


class MultiPanelsHomeView(BaseTicketView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        multipanels = list_multipanels(guild.id)
        if multipanels:
            select = discord.ui.Select(
                placeholder="Select a multi-panel to manage...",
                options=[
                    discord.SelectOption(
                        label=truncate(multipanel["name"], 100),
                        value=multipanel["id"],
                        description=truncate(f"{len(multipanel.get('panels', []))} panel(s)", 100),
                    )
                    for multipanel in multipanels[:25]
                ],
                row=0,
            )
            select.callback = self._select_multipanel
            self.add_item(select)
            self._select = select

    async def _select_multipanel(self, interaction: discord.Interaction):
        await _render(interaction, MultiPanelManageView(self.guild, self.author, self._select.values[0]))

    def get_embed(self) -> discord.Embed:
        multipanels = list_multipanels(self.guild.id)
        listing = "\n".join(
            f"> **{multipanel['name']}** — `{len(multipanel.get('panels', []))}` panel(s) • "
            f"{_display_channel(self.guild, multipanel.get('channel'))}"
            for multipanel in multipanels[:25]
        ) or "> No multi-panels have been created yet."

        embed = discord.Embed(
            title="Multi-Panels",
            description=embed_description(
                "A multi-panel posts several ticket panels in one message, as buttons or a dropdown.",
                listing,
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Create Multi-Panel", style=discord.ButtonStyle.green, row=1)
    async def create_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(CreateMultiPanelModal(self.guild, self.author))

    @discord.ui.button(label="Back to Panels", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketsHomeView(self.guild, self.author))


class MultiPanelManageView(BaseTicketView):
    def __init__(self, guild, author, multipanel_id: str):
        super().__init__(guild, author)
        self.multipanel_id = multipanel_id

        panels = list_panels(guild.id)
        multipanel = self.multipanel
        if panels and multipanel is not None:
            attached = set(multipanel.get("panels", []))
            select = discord.ui.Select(
                placeholder="Select the panels in this multi-panel...",
                min_values=0,
                max_values=min(len(panels), 25),
                options=[
                    discord.SelectOption(
                        label=truncate(panel["name"], 100),
                        value=panel["id"],
                        default=panel["id"] in attached,
                    )
                    for panel in panels[:25]
                ],
                row=0,
            )
            select.callback = self._select_panels
            self.add_item(select)
            self._select = select

    @property
    def multipanel(self) -> Optional[dict]:
        return get_multipanel(self.guild.id, self.multipanel_id)

    async def _select_panels(self, interaction: discord.Interaction):
        multipanel = self.multipanel
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return
        multipanel["panels"] = list(self._select.values)
        save_multipanel(self.guild.id, multipanel)
        await _render(interaction, MultiPanelManageView(self.guild, self.author, self.multipanel_id))

    def get_embed(self) -> discord.Embed:
        multipanel = self.multipanel
        if multipanel is None:
            return error_embed("Unknown Multi-Panel", "That multi-panel no longer exists.")

        panels = [get_panel(self.guild.id, panel_id) for panel_id in multipanel.get("panels", [])]
        listing = "\n".join(
            f"> **{panel['name']}**" for panel in panels if panel is not None
        ) or "> No panels attached yet."

        embed = discord.Embed(
            title=f"Multi-Panel: {multipanel['name']}",
            description=embed_description(
                multipanel.get("description") or "No description set.",
                listing,
                f"> **Channel:** {_display_channel(self.guild, multipanel.get('channel'))}\n"
                f"> **Style:** `{'Dropdown' if multipanel.get('style') == 'dropdown' else 'Buttons'}`",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Edit Details", style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        multipanel = self.multipanel
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return
        await interaction.response.send_modal(EditMultiPanelModal(self.guild, self.author, multipanel))

    @discord.ui.button(label="Set Channel", style=discord.ButtonStyle.primary, row=1)
    async def channel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        multipanel = self.multipanel
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return

        def apply(value):
            record = get_multipanel(self.guild.id, self.multipanel_id)
            if record is None:
                return
            record["channel"] = value
            save_multipanel(self.guild.id, record)

        view = ChannelSettingView(
            self.guild,
            self.author,
            label="Multi-Panel Channel",
            description="The channel the multi-panel message is posted in.",
            current=multipanel.get("channel"),
            apply=apply,
            parent=MultiPanelManageView(self.guild, self.author, self.multipanel_id),
        )
        await _render(interaction, view)

    @discord.ui.button(label="Toggle Style", style=discord.ButtonStyle.secondary, row=1)
    async def style_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        multipanel = self.multipanel
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return
        multipanel["style"] = "dropdown" if multipanel.get("style") != "dropdown" else "button"
        save_multipanel(self.guild.id, multipanel)
        await _render(interaction, MultiPanelManageView(self.guild, self.author, self.multipanel_id))

    @discord.ui.button(label="Send Multi-Panel", style=discord.ButtonStyle.green, row=2)
    async def send_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        multipanel = self.multipanel
        if multipanel is None:
            await _render(interaction, MultiPanelsHomeView(self.guild, self.author))
            return
        await interaction.response.defer()
        ok, message = await send_multipanel(interaction.client, self.guild, multipanel)
        await interaction.followup.send(
            embed=success_embed("Multi-Panel Sent", message) if ok else error_embed("Unable To Send", message),
            ephemeral=True,
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger, row=2)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        delete_multipanel(self.guild.id, self.multipanel_id)
        await _render(interaction, MultiPanelsHomeView(self.guild, self.author))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, MultiPanelsHomeView(self.guild, self.author))


# --- Server-wide ticket settings -------------------------------------------

CONFIG_CHANNEL_SETTINGS = {
    "category": ("Default Ticket Category", "New ticket channels are created here unless a panel overrides it.", True),
    "transcript_channel": ("Transcript Channel", "Closed ticket transcripts are archived here.", False),
    "log_channel": ("Ticket Log Channel", "Ticket opens and closes are logged here.", False),
}

CONFIG_ROLE_SETTINGS = {
    "support_roles": ("Support Roles", "These roles can see and manage every ticket."),
    "admin_roles": ("Ticket Administrators", "These roles can manage panels, settings and every ticket."),
    "blacklisted_roles": ("Blacklisted Roles", "Members with these roles cannot open tickets."),
}


class TicketSettingsView(BaseTicketView):
    def get_embed(self) -> discord.Embed:
        config = get_config(self.guild.id)
        embed = discord.Embed(
            title="Ticket Settings",
            description=embed_description(
                f"> **Default Category:** {_display_channel(self.guild, config.get('category'))}\n"
                f"> **Transcript Channel:** {_display_channel(self.guild, config.get('transcript_channel'))}\n"
                f"> **Log Channel:** {_display_channel(self.guild, config.get('log_channel'))}\n"
                f"> **Support Roles:** {_display_roles(self.guild, config.get('support_roles', []))}\n"
                f"> **Ticket Administrators:** {_display_roles(self.guild, config.get('admin_roles', []))}\n"
                f"> **Naming Scheme:** `{config.get('naming_scheme')}`\n"
                f"> **Max Open Per User:** `{config.get('max_open_per_user')}`",
                "Use the dropdown below to configure ticket behaviour for the whole server.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Choose a category...",
        options=[
            discord.SelectOption(label="Channels", value="channels", description="Category, transcripts, logs"),
            discord.SelectOption(label="Roles", value="roles", description="Support, administrators, blacklist"),
            discord.SelectOption(label="Users", value="users", description="Support users and blacklisted users"),
            discord.SelectOption(label="General", value="general", description="Naming, limits, confirmations, claiming"),
        ],
        row=0,
    )
    async def category_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        views = {
            "channels": SettingsChannelsView,
            "roles": SettingsRolesView,
            "users": SettingsUsersView,
            "general": SettingsGeneralView,
        }
        await _render(interaction, views[select.values[0]](self.guild, self.author))

    @discord.ui.button(label="Back to Panels", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketsHomeView(self.guild, self.author))


class SettingsChannelsView(BaseTicketView):
    def get_embed(self) -> discord.Embed:
        config = get_config(self.guild.id)
        lines = "\n".join(
            f"> **{label}:** {_display_channel(self.guild, config.get(key))}"
            for key, (label, _, _) in CONFIG_CHANNEL_SETTINGS.items()
        )
        embed = discord.Embed(
            title="Ticket Settings: Channels",
            description=f"Select a channel setting to configure.\n\n{lines}",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a channel setting...",
        options=[
            discord.SelectOption(label=label, value=key, description=truncate(description, 100))
            for key, (label, description, _) in CONFIG_CHANNEL_SETTINGS.items()
        ],
        row=0,
    )
    async def setting_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        label, description, is_category = CONFIG_CHANNEL_SETTINGS[key]
        view = ChannelSettingView(
            self.guild,
            self.author,
            label=label,
            description=description,
            current=get_config(self.guild.id).get(key),
            apply=lambda value: update_config(self.guild.id, key, value),
            parent=SettingsChannelsView(self.guild, self.author),
            channel_types=[discord.ChannelType.category] if is_category else [discord.ChannelType.text],
        )
        await _render(interaction, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketSettingsView(self.guild, self.author))


class SettingsRolesView(BaseTicketView):
    def get_embed(self) -> discord.Embed:
        config = get_config(self.guild.id)
        lines = "\n".join(
            f"> **{label}:** {_display_roles(self.guild, config.get(key, []))}"
            for key, (label, _) in CONFIG_ROLE_SETTINGS.items()
        )
        embed = discord.Embed(
            title="Ticket Settings: Roles",
            description=f"Select a role setting to configure.\n\n{lines}",
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.select(
        placeholder="Select a role setting...",
        options=[
            discord.SelectOption(label=label, value=key, description=truncate(description, 100))
            for key, (label, description) in CONFIG_ROLE_SETTINGS.items()
        ],
        row=0,
    )
    async def setting_select(self, interaction: discord.Interaction, select: discord.ui.Select):
        key = select.values[0]
        label, description = CONFIG_ROLE_SETTINGS[key]
        view = RoleSettingView(
            self.guild,
            self.author,
            label=label,
            description=description,
            current=get_config(self.guild.id).get(key, []),
            apply=lambda value: update_config(self.guild.id, key, value),
            parent=SettingsRolesView(self.guild, self.author),
        )
        await _render(interaction, view)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketSettingsView(self.guild, self.author))


class SettingsUsersView(BaseTicketView):
    def get_embed(self) -> discord.Embed:
        config = get_config(self.guild.id)
        embed = discord.Embed(
            title="Ticket Settings: Users",
            description=embed_description(
                f"> **Support Users:** {_display_users(config.get('support_users', []))}\n"
                f"> **Blacklisted Users:** {_display_users(config.get('blacklisted_users', []))}",
                "Support users get access to every ticket. Blacklisted users cannot open tickets.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Support Users", style=discord.ButtonStyle.primary, row=0)
    async def support_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            UserIdsModal(
                title="Ticket Support Users",
                current=get_config(self.guild.id).get("support_users", []),
                apply=lambda value: update_config(self.guild.id, "support_users", value),
                parent=SettingsUsersView(self.guild, self.author),
            )
        )

    @discord.ui.button(label="Blacklisted Users", style=discord.ButtonStyle.danger, row=0)
    async def blacklist_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(
            UserIdsModal(
                title="Blacklisted Users",
                current=get_config(self.guild.id).get("blacklisted_users", []),
                apply=lambda value: update_config(self.guild.id, "blacklisted_users", value),
                parent=SettingsUsersView(self.guild, self.author),
            )
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketSettingsView(self.guild, self.author))


class SettingsGeneralView(BaseTicketView):
    def get_embed(self) -> discord.Embed:
        config = get_config(self.guild.id)
        embed = discord.Embed(
            title="Ticket Settings: General",
            description=embed_description(
                f"> **Naming Scheme:** `{config.get('naming_scheme')}`\n"
                f"> **Max Open Per User:** `{config.get('max_open_per_user')}` (0 = unlimited)\n"
                f"> **Close Confirmation:** {'`Enabled`' if config.get('close_confirmation') else '`Disabled`'}\n"
                f"> **DM Transcript To Opener:** {'`Enabled`' if config.get('dm_transcript') else '`Disabled`'}\n"
                f"> **Claim Restrictions:** {'`Enabled`' if config.get('claim_restricts') else '`Disabled`'}\n"
                f"> **Open Command:** {'`Enabled`' if config.get('open_command_enabled') else '`Disabled`'}\n"
                f"> **Auto Close After:** "
                f"`{_duration_text(config.get('auto_close_after', 0)) if config.get('auto_close_after') else 'Disabled'}`",
                f"Naming placeholders: {NAMING_PLACEHOLDERS}\n"
                "Claim restrictions stop other support members from replying once a ticket is claimed.",
            ),
            color=BLANK_COLOR,
        )
        brand_footer(embed)
        return embed

    @discord.ui.button(label="Naming Scheme", style=discord.ButtonStyle.primary, row=0)
    async def naming_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        def apply(value: str) -> Optional[str]:
            update_config(self.guild.id, "naming_scheme", value or DEFAULT_NAMING_SCHEME)
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Ticket Naming Scheme",
                label="Naming scheme",
                current=get_config(self.guild.id).get("naming_scheme") or DEFAULT_NAMING_SCHEME,
                placeholder="ticket-{id}",
                apply=apply,
                parent=SettingsGeneralView(self.guild, self.author),
                max_length=100,
            )
        )

    @discord.ui.button(label="Max Open Per User", style=discord.ButtonStyle.primary, row=0)
    async def max_open_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        def apply(value: str) -> Optional[str]:
            if not value.isdigit():
                return "Enter a whole number. Use `0` for unlimited."
            update_config(self.guild.id, "max_open_per_user", int(value))
            return None

        await interaction.response.send_modal(
            TextSettingModal(
                title="Max Open Tickets",
                label="Max open tickets per user",
                current=str(get_config(self.guild.id).get("max_open_per_user", 3)),
                placeholder="3",
                apply=apply,
                parent=SettingsGeneralView(self.guild, self.author),
                required=True,
                max_length=4,
            )
        )

    @discord.ui.button(label="Auto Close After", style=discord.ButtonStyle.primary, row=0)
    async def auto_close_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        def apply(value: str) -> Optional[str]:
            seconds = parse_duration(value)
            if seconds is None:
                return "Enter a duration such as `48h`, or `0` to disable."
            update_config(self.guild.id, "auto_close_after", seconds)
            return None

        current = get_config(self.guild.id).get("auto_close_after", 0)
        await interaction.response.send_modal(
            TextSettingModal(
                title="Auto Close After Inactivity",
                label="Inactivity before auto-close",
                current=_duration_text(current) if current else "0",
                placeholder="48h • 0 to disable",
                apply=apply,
                parent=SettingsGeneralView(self.guild, self.author),
                max_length=20,
            )
        )

    @discord.ui.button(label="Toggle Close Confirmation", style=discord.ButtonStyle.secondary, row=1)
    async def confirmation_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = get_config(self.guild.id)
        update_config(self.guild.id, "close_confirmation", not config.get("close_confirmation"))
        await _render(interaction, SettingsGeneralView(self.guild, self.author))

    @discord.ui.button(label="Toggle DM Transcript", style=discord.ButtonStyle.secondary, row=1)
    async def dm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = get_config(self.guild.id)
        update_config(self.guild.id, "dm_transcript", not config.get("dm_transcript"))
        await _render(interaction, SettingsGeneralView(self.guild, self.author))

    @discord.ui.button(label="Toggle Claim Restrictions", style=discord.ButtonStyle.secondary, row=1)
    async def claim_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = get_config(self.guild.id)
        update_config(self.guild.id, "claim_restricts", not config.get("claim_restricts"))
        await _render(interaction, SettingsGeneralView(self.guild, self.author))

    @discord.ui.button(label="Toggle Open Command", style=discord.ButtonStyle.secondary, row=2)
    async def open_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        config = get_config(self.guild.id)
        update_config(self.guild.id, "open_command_enabled", not config.get("open_command_enabled"))
        await _render(interaction, SettingsGeneralView(self.guild, self.author))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _render(interaction, TicketSettingsView(self.guild, self.author))


class OpenTicketSelectView(BaseTicketView):
    """Ephemeral panel picker used by the open command when several panels exist."""

    def __init__(self, guild, author, panels: list[dict]):
        super().__init__(guild, author, timeout=120)
        select = discord.ui.Select(
            placeholder="Select a ticket type...",
            options=[
                discord.SelectOption(
                    label=truncate(panel["name"], 100),
                    value=panel["id"],
                    description=truncate(panel.get("description") or "", 100) or None,
                )
                for panel in panels[:25]
            ],
        )
        select.callback = self._select_panel
        self.add_item(select)
        self._select = select

    async def _select_panel(self, interaction: discord.Interaction):
        panel = get_panel(self.guild.id, self._select.values[0])
        if panel is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Panel", "This ticket panel no longer exists."),
                ephemeral=True,
            )
            return
        await start_ticket(interaction, panel)


class Tickets(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._auto_close_tasks: set[asyncio.Task] = set()

    async def cog_load(self):
        self.bot.add_dynamic_items(
            PanelOpenButton, MultiPanelSelect, TicketActionButton, CloseRequestButton,
            TranscriptViewButton, TranscriptCloseButton,
        )
        self.close_request_loop.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(
            PanelOpenButton, MultiPanelSelect, TicketActionButton, CloseRequestButton,
            TranscriptViewButton, TranscriptCloseButton,
        )
        self.close_request_loop.cancel()

    # --- helpers -----------------------------------------------------------

    async def _resolve_ticket(self, ctx: commands.Context) -> Optional[tuple[dict, Optional[dict]]]:
        ticket = get_ticket_by_channel(ctx.guild.id, ctx.channel.id)
        if ticket is None or not ticket.get("open"):
            await ctx.send(
                embed=error_embed("Not A Ticket", "This command can only be used inside a ticket channel."),
                ephemeral=True,
            )
            return None
        panel = get_panel(ctx.guild.id, ticket["panel_id"]) if ticket.get("panel_id") else None
        return ticket, panel

    async def _require_support(self, ctx: commands.Context, panel: Optional[dict]) -> bool:
        if is_support(ctx.author, panel):
            return True
        await ctx.send(
            embed=error_embed("Not Permitted", "Only the support team can use this command."),
            ephemeral=True,
        )
        return False

    async def panel_autocomplete(self, interaction: discord.Interaction, current: str):
        if interaction.guild is None:
            return []
        current = current.lower()
        return [
            app_commands.Choice(name=truncate(panel["name"], 100), value=panel["name"])
            for panel in list_panels(interaction.guild.id)
            if not panel.get("disabled") and current in panel["name"].lower()
        ][:25]

    # --- management --------------------------------------------------------

    @commands.hybrid_command(name="tickets", description="Create and manage ticket panels and settings.")
    @commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def tickets(self, ctx: commands.Context):
        if not can_manage_tickets(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "You do not have permission to manage tickets."),
                ephemeral=True,
            )
            return
        view = TicketsHomeView(ctx.guild, ctx.author)
        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=NO_MENTIONS)

    @commands.hybrid_command(name="ticketlist", description="List open tickets.")
    @commands.guild_only()
    @app_commands.describe(user="Only show tickets opened by this member", status="Which tickets to show")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Open", value="open"),
            app_commands.Choice(name="Closed", value="closed"),
            app_commands.Choice(name="All", value="all"),
        ]
    )
    async def ticketlist(
        self,
        ctx: commands.Context,
        user: Optional[discord.Member] = None,
        status: Optional[str] = "open",
    ):
        if not is_support(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "Only the support team can list tickets."),
                ephemeral=True,
            )
            return

        only_open = None if status == "all" else status != "closed"
        tickets = list_tickets(ctx.guild.id, opener_id=user.id if user else None, only_open=only_open)
        if not tickets:
            await ctx.send(embed=info_embed("No Tickets", "No tickets matched that filter."), ephemeral=True)
            return

        lines = []
        for ticket in tickets[-25:]:
            state = "`Open`" if ticket.get("open") else "`Closed`"
            location = f"<#{ticket['channel_id']}>" if ticket.get("open") else f"`#{ticket.get('channel_name')}`"
            claimed = f" • Claimed by <@{ticket['claimed_by']}>" if ticket.get("claimed_by") else ""
            lines.append(
                f"> **#{ticket['id']}** — {state} • {location} • <@{ticket['opener_id']}>{claimed}"
            )

        embed = discord.Embed(
            title="Tickets",
            description="\n".join(lines),
            color=BLANK_COLOR,
        )
        embed.set_footer(text=f"Showing {len(lines)} of {len(tickets)} ticket(s)", icon_url=LAPD_ICON)
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS, ephemeral=True)

    @commands.group(name="ticket", invoke_without_command=True, help="Ticket tools. Try -ticket lookup <id>.")
    @commands.guild_only()
    async def ticket_group(self, ctx: commands.Context):
        await ctx.send(
            embed=info_embed(
                "Ticket Tools",
                embed_description(
                    "> `-ticket lookup <id>` — everything on file for one ticket.",
                    "> Every ticket has an ID; it is in the channel topic and on the close log.",
                ),
            )
        )

    @ticket_group.command(name="lookup", aliases=["info", "view"], help="Look a ticket up by its ID.")
    async def ticket_lookup(self, ctx: commands.Context, ticket_id: str):
        if not is_support(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "Only the support team can look tickets up."),
                ephemeral=True,
            )
            return

        digits = ticket_id.strip().lstrip("#").strip()
        if not digits.isdigit():
            await ctx.send(
                embed=error_embed("Invalid Ticket ID", "Use the ticket's number, for example `-ticket lookup 42`."),
                ephemeral=True,
            )
            return

        ticket = get_ticket(ctx.guild.id, int(digits))
        if ticket is None:
            await ctx.send(
                embed=error_embed("Unknown Ticket", f"No ticket **#{digits}** exists in this server."),
                ephemeral=True,
            )
            return

        panel = get_panel(ctx.guild.id, ticket["panel_id"]) if ticket.get("panel_id") else None
        is_open = bool(ticket.get("open"))
        created_at = int(ticket.get("created_at") or 0)
        closed_at = int(ticket.get("closed_at") or 0)
        end = closed_at or int(time.time())

        overview = [
            f"> **Status:** `{'Open' if is_open else 'Closed'}`",
            "> **Channel:** " + (f"<#{ticket['channel_id']}>" if is_open else f"`#{ticket.get('channel_name') or 'deleted'}`"),
            f"> **Opened By:** <@{ticket['opener_id']}>",
            f"> **Opened:** <t:{created_at}:F> (<t:{created_at}:R>)",
            f"> **Panel:** {(panel or {}).get('name') or 'Default'}",
            f"> **{'Open For' if is_open else 'Was Open For'}:** {_duration_text(max(0, end - created_at))}",
        ]
        if ticket.get("subject"):
            overview.append(f"> **Subject:** {truncate(str(ticket['subject']), 300)}")
        overview.append(
            "> **Claimed By:** " + (f"<@{ticket['claimed_by']}>" if ticket.get("claimed_by") else "`Unclaimed`")
        )

        if not is_open:
            overview.extend(
                [
                    f"> **Closed:** <t:{closed_at}:F> (<t:{closed_at}:R>)",
                    "> **Closed By:** " + (f"<@{ticket['closed_by']}>" if ticket.get("closed_by") else "`System`"),
                    f"> **Close Reason:** {truncate(ticket.get('close_reason') or 'No reason provided', 400)}",
                ]
            )

        sections = ["\n".join(overview)]

        participants = []
        if ticket.get("added_users"):
            participants.append("> **Added Members:** " + _display_users([int(uid) for uid in ticket["added_users"]]))
        if ticket.get("added_roles"):
            participants.append("> **Added Roles:** " + _display_roles(ctx.guild, [int(rid) for rid in ticket["added_roles"]]))
        if ticket.get("speakers"):
            participants.append(f"> **Members Who Spoke:** `{len(ticket['speakers'])}`")
        if ticket.get("message_count"):
            participants.append(f"> **Messages In Transcript:** `{ticket['message_count']}`")
        if participants:
            sections.append("\n".join(participants))

        if ticket.get("form_answers"):
            answers = "\n".join(
                f"> **{truncate(str(answer.get('question', 'Question')), 100)}**\n> {truncate(str(answer.get('answer', '')), 300)}"
                for answer in ticket["form_answers"][:MAX_FORM_QUESTIONS]
            )
            sections.append(answers)

        hosted_url = ticket.get("transcript_url")
        if is_open:
            sections.append("> The transcript is written when the ticket closes. Run `-transcript` inside it for a copy now.")
        elif ticket.get("transcript_archive"):
            sections.append("> **Transcript:** press **View Transcript** to reopen it read-only.")
        elif hosted_url:
            sections.append(f"> **Transcript:** [Open in browser]({hosted_url})")
        else:
            sections.append("> **Transcript:** `Not available — this ticket closed before transcripts were hosted.`")

        embed = discord.Embed(
            title=f"Ticket #{ticket['id']}",
            description=embed_description(*sections),
            color=panel_colour(panel),
        )
        brand_footer(embed)
        await ctx.send(
            embed=embed,
            view=transcript_view(hosted_url, ticket["id"]) if not is_open else None,
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(name="ticketblacklist", help="Blacklist or unblacklist a member or role from tickets.")
    @commands.guild_only()
    async def ticketblacklist(self, ctx: commands.Context, target: Union[discord.Member, discord.Role]):
        if not can_manage_tickets(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "You do not have permission to manage tickets."),
                ephemeral=True,
            )
            return

        key = "blacklisted_roles" if isinstance(target, discord.Role) else "blacklisted_users"
        current = [int(stored) for stored in get_config(ctx.guild.id).get(key, [])]
        if target.id in current:
            current.remove(target.id)
            action = "removed from"
        else:
            current.append(target.id)
            action = "added to"
        update_config(ctx.guild.id, key, current)

        await ctx.send(
            embed=success_embed(
                "Ticket Blacklist",
                f"{target.mention} has been {action} the ticket blacklist.",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    # --- ticket lifecycle commands ----------------------------------------

    @commands.hybrid_command(name="open", description="Open a support ticket.")
    @commands.guild_only()
    @app_commands.describe(subject="What your ticket is about", panel="The ticket type to open")
    @app_commands.autocomplete(panel=panel_autocomplete)
    async def open_ticket(
        self,
        ctx: commands.Context,
        panel: Optional[str] = None,
        *,
        subject: Optional[str] = None,
    ):
        config = get_config(ctx.guild.id)
        if not config.get("open_command_enabled"):
            await ctx.send(
                embed=error_embed("Command Disabled", "Please use a ticket panel to open a ticket."),
                ephemeral=True,
            )
            return

        panels = [item for item in list_panels(ctx.guild.id) if not item.get("disabled")]
        selected = None
        if panel:
            selected = find_panel_by_name(ctx.guild.id, panel)
            if selected is None:
                await ctx.send(
                    embed=error_embed("Unknown Panel", f"No ticket panel named **{panel}** exists."),
                    ephemeral=True,
                )
                return
        elif len(panels) == 1:
            selected = panels[0]
        elif len(panels) > 1:
            view = OpenTicketSelectView(ctx.guild, ctx.author, panels)
            await ctx.send(
                embed=info_embed("Open Ticket", "Select the type of ticket you would like to open."),
                view=view,
                ephemeral=True,
            )
            return

        if selected and selected.get("form") and ctx.interaction is not None:
            await ctx.interaction.response.send_modal(TicketFormModal(selected))
            return

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

        channel, message = await create_ticket(self.bot, ctx.guild, ctx.author, selected, subject=subject)
        await ctx.send(
            embed=info_embed("Ticket", message) if channel else error_embed("Unable To Open Ticket", message),
            ephemeral=True,
        )

    @commands.hybrid_command(name="close", description="Close the current ticket.")
    @commands.guild_only()
    @app_commands.describe(reason="Why the ticket is being closed")
    async def close(self, ctx: commands.Context, *, reason: Optional[str] = None):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if ctx.author.id != ticket["opener_id"] and not is_support(ctx.author, panel):
            await ctx.send(
                embed=error_embed("Not Permitted", "Only the ticket opener or support team can close this ticket."),
                ephemeral=True,
            )
            return

        if ctx.interaction is not None:
            await ctx.send(embed=info_embed("Closing Ticket", "This ticket is being closed."), ephemeral=True)
        await close_ticket(self.bot, ctx.channel, ticket, ctx.author, reason)

    @commands.hybrid_command(
        name="closerequest",
        aliases=["close-request", "creq"],
        description="Ask the ticket opener to confirm closing this ticket.",
    )
    @commands.guild_only()
    @app_commands.describe(
        delay="Auto-close after this long without a response, e.g. 1h (default: 12h)",
        reason="Why the ticket should be closed",
    )
    async def closerequest(
        self,
        ctx: commands.Context,
        delay: Optional[str] = None,
        *,
        reason: Optional[str] = None,
    ):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        seconds = 43200 if delay is None else parse_duration(delay)
        if seconds is None:
            # Not a duration, so treat the whole argument as part of the reason.
            reason = f"{delay} {reason}".strip() if reason else delay
            seconds = 43200

        if ticket.get("close_request"):
            await clear_close_request(ctx.channel, ticket)

        await send_close_request(ctx.channel, ticket, ctx.author, reason, seconds)
        if ctx.interaction is not None:
            await ctx.send(embed=success_embed("Close Request Sent", "The ticket opener has been asked to confirm."), ephemeral=True)

    @commands.command(name="inactive", help="Warn the ticket opener that this ticket is going quiet.")
    @commands.guild_only()
    async def inactive(self, ctx: commands.Context, *, reason: Optional[str] = None):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        handler_id = ticket.get("claimed_by")
        description = [
            "This ticket has been inactive, so it will be closed soon.",
            f"> **Opened By:** <@{ticket['opener_id']}>",
            f"> **Handled By:** {f'<@{handler_id}>' if handler_id else '`Unclaimed`'}",
            "> Reply here if you still need help and we will keep it open.",
        ]
        if reason:
            description.insert(3, f"> **Note:** {truncate(reason.strip(), 900)}")

        embed = discord.Embed(
            title="Inactive Ticket",
            description="\n".join(description),
            color=BLANK_COLOR,
        )
        brand_footer(embed)

        # Both sides get pinged: the opener so they answer, the handler so they follow up.
        mentions = [f"<@{ticket['opener_id']}>"]
        if handler_id and handler_id != ticket["opener_id"]:
            mentions.append(f"<@{handler_id}>")

        await ctx.send(
            content=" ".join(mentions),
            embed=embed,
            allowed_mentions=PING_MENTIONS,
        )

    @commands.hybrid_command(name="add", description="Add a member or role to this ticket.")
    @commands.guild_only()
    @app_commands.describe(target="The member or role to add to this ticket")
    async def add(self, ctx: commands.Context, target: Union[discord.Member, discord.Role]):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if ctx.author.id != ticket["opener_id"] and not is_support(ctx.author, panel):
            await ctx.send(
                embed=error_embed("Not Permitted", "Only the ticket opener or support team can add members."),
                ephemeral=True,
            )
            return

        if isinstance(target, discord.Role) and target.is_default():
            await ctx.send(
                embed=error_embed("Invalid Role", "The @everyone role cannot be added to a ticket."),
                ephemeral=True,
            )
            return

        try:
            await add_to_ticket(ctx.channel, ticket, target, actor=ctx.author)
        except discord.Forbidden:
            await ctx.send(
                embed=error_embed("Missing Permissions", "I cannot edit the permissions of this channel."),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await ctx.send(embed=error_embed("Failed", "Discord rejected the permission update."), ephemeral=True)
            return

        await ctx.send(
            embed=success_embed("Added To Ticket", f"{target.mention} now has access to this ticket."),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.hybrid_command(name="remove", description="Remove a member or role from this ticket.")
    @commands.guild_only()
    @app_commands.describe(target="The member or role to remove from this ticket")
    async def remove(self, ctx: commands.Context, target: Union[discord.Member, discord.Role]):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if isinstance(target, discord.Member) and target.id == ticket["opener_id"]:
            await ctx.send(
                embed=error_embed(
                    "Cannot Remove Opener",
                    "The ticket opener cannot be removed from their own ticket. Close the ticket instead.",
                ),
                ephemeral=True,
            )
            return

        if isinstance(target, discord.Member) and target.id == self.bot.user.id:
            await ctx.send(embed=error_embed("Invalid Target", "I cannot remove myself from a ticket."), ephemeral=True)
            return

        if isinstance(target, discord.Role) and target.is_default():
            await ctx.send(
                embed=error_embed("Invalid Role", "The @everyone role cannot be removed from a ticket."),
                ephemeral=True,
            )
            return

        try:
            await remove_from_ticket(ctx.channel, ticket, target, actor=ctx.author)
        except discord.Forbidden:
            await ctx.send(
                embed=error_embed("Missing Permissions", "I cannot edit the permissions of this channel."),
                ephemeral=True,
            )
            return
        except discord.HTTPException:
            await ctx.send(embed=error_embed("Failed", "Discord rejected the permission update."), ephemeral=True)
            return

        if ticket.get("claimed_by") and isinstance(target, discord.Member) and target.id == ticket["claimed_by"]:
            ticket["claimed_by"] = None
            save_ticket(ticket)
            await refresh_ticket_controls(ctx.channel, ticket)

        await ctx.send(
            embed=success_embed(
                "Removed From Ticket",
                f"{target.mention} can no longer see this ticket.",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(name="rename", help="Rename this ticket channel.")
    @commands.guild_only()
    async def rename(self, ctx: commands.Context, *, name: str):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        cleaned = sanitize_channel_name(name)
        if not has_speakable_name(cleaned):
            await ctx.send(
                embed=error_embed("Invalid Name", "Channel names need at least one letter, number, or emoji."),
                ephemeral=True,
            )
            return

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer()

        try:
            await ctx.channel.edit(name=cleaned, reason=f"Ticket #{ticket['id']} renamed by {ctx.author}")
        except discord.Forbidden:
            await ctx.send(embed=error_embed("Missing Permissions", "I cannot rename this channel."), ephemeral=True)
            return
        except discord.HTTPException:
            await ctx.send(
                embed=error_embed(
                    "Rename Failed",
                    "Discord rejected the rename. Channels can only be renamed twice every 10 minutes.",
                ),
                ephemeral=True,
            )
            return

        ticket["channel_name"] = cleaned
        save_ticket(ticket)
        await ctx.send(embed=success_embed("Ticket Renamed", f"This ticket is now `#{cleaned}`."))

    @commands.hybrid_command(name="stats", description="Show a member's ticket statistics.")
    @app_commands.describe(member="The staff member to look up — defaults to you.")
    @commands.guild_only()
    async def stats(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        member = member or ctx.author
        if member.id != ctx.author.id and not is_support(ctx.author):
            await ctx.send(
                embed=error_embed("Not Permitted", "Only the support team can look up another member's stats."),
                ephemeral=True,
            )
            return

        stats = get_staff_stats(ctx.guild.id, member.id)

        def section(claimed: int, spoken: int) -> str:
            return (
                f"> **Tickets Claimed:** `{claimed}`\n"
                f"> **Tickets Spoken In:** `{spoken}`"
            )

        embed = discord.Embed(
            title="Ticket Statistics",
            description=embed_description(f"> Statistics for {member.mention}."),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.add_field(
            name="This Week",
            value=(
                f"{section(stats['week_claims'], stats['week_speaks'])}\n"
                f"> **Resets:** <t:{int(stats['week_reset'].timestamp())}:R>"
            ),
            inline=False,
        )
        embed.add_field(
            name="This Month",
            value=(
                f"{section(stats['month_claims'], stats['month_speaks'])}\n"
                f"> **Resets:** <t:{int(stats['month_reset'].timestamp())}:R>"
            ),
            inline=False,
        )
        embed.add_field(name="All Time", value=section(stats["all_claims"], stats["all_speaks"]), inline=False)
        embed.set_footer(
            text="Weekly resets Friday 10PM GMT • Monthly resets the 1st at 10PM GMT • LAPD Management",
            icon_url=LAPD_ICON,
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @commands.hybrid_command(name="claim", description="Claim the current ticket.")
    @commands.guild_only()
    async def claim(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if ticket.get("claimed_by"):
            await ctx.send(
                embed=warning_embed("Already Claimed", f"This ticket is already claimed by <@{ticket['claimed_by']}>."),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        ticket["claimed_by"] = ctx.author.id
        ticket["claimed_at"] = record_claim(
            ctx.guild.id, ctx.author.id, excluded=bool(ticket.get("quota_excluded"))
        )
        save_ticket(ticket)
        await set_claim_restrictions(ctx.channel, ticket, ctx.author)
        await refresh_ticket_controls(ctx.channel, ticket)
        await ctx.send(
            embed=success_embed("Ticket Claimed", f"{ctx.author.mention} has claimed this ticket."),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.hybrid_command(name="unclaim", description="Unclaim the current ticket.")
    @commands.guild_only()
    async def unclaim(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        claimer_id = ticket.get("claimed_by")
        if not claimer_id:
            await ctx.send(embed=warning_embed("Not Claimed", "This ticket is not claimed."), ephemeral=True)
            return
        if claimer_id != ctx.author.id and not can_manage_tickets(ctx.author):
            await ctx.send(
                embed=error_embed(
                    "Not Permitted",
                    f"This ticket is claimed by <@{claimer_id}>. Only they or an administrator can unclaim it.",
                ),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        ticket["claimed_by"] = None
        save_ticket(ticket)
        await set_claim_restrictions(ctx.channel, ticket, None)
        await refresh_ticket_controls(ctx.channel, ticket)
        await ctx.send(
            embed=success_embed("Ticket Unclaimed", f"{ctx.author.mention} has unclaimed this ticket."),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.hybrid_command(name="transfer", description="Transfer the claim on this ticket to another support member.")
    @commands.guild_only()
    @app_commands.describe(member="The support member to transfer this ticket to")
    async def transfer(self, ctx: commands.Context, member: discord.Member):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if not is_support(member, panel):
            await ctx.send(
                embed=error_embed("Not Support", f"{member.mention} is not a member of the support team."),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        ticket["claimed_by"] = member.id
        save_ticket(ticket)
        await set_claim_restrictions(ctx.channel, ticket, member)
        await refresh_ticket_controls(ctx.channel, ticket)
        await ctx.send(
            embed=success_embed("Ticket Transferred", f"This ticket is now claimed by {member.mention}."),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.hybrid_command(name="transcript", description="Save a transcript of this ticket without closing it.")
    @commands.guild_only()
    async def transcript(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if ctx.interaction is not None and not ctx.interaction.response.is_done():
            await ctx.defer(ephemeral=True)

        document, message_count, records = await build_transcript(ctx.channel, ticket)
        hosted_url = await upload_transcript(document, ticket)
        # Keep the newest snapshot on the ticket so a lookup before it closes still works.
        ticket["transcript_url"] = hosted_url
        ticket["message_count"] = message_count
        ticket["transcript_archive"] = await store_ticket_archive(records, ticket)
        save_ticket(ticket)

        await ctx.send(
            embed=info_embed(
                "Ticket Transcript",
                f"Transcript of ticket **#{ticket['id']}** with `{message_count}` message(s).",
            ),
            file=transcript_file(document, ticket, ctx.channel.name),
            view=transcript_view(hosted_url),
            ephemeral=True,
        )

    # --- inactivity auto-close ---------------------------------------------

    @commands.group(
        name="autoclose",
        aliases=["Autoclose", "AutoClose", "autoClose"],
        invoke_without_command=True,
        help="Control the inactivity auto-close on this ticket.",
    )
    @commands.guild_only()
    async def autoclose_group(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        exempt = bool(ticket.get("autoclose_exempt"))
        auto_close_after = (
            int(get_config(ctx.guild.id).get("auto_close_after", 0) or 0) or DEFAULT_AUTO_CLOSE_AFTER
        )
        last_activity = int(ticket.get("last_activity") or ticket.get("created_at") or 0)
        await ctx.send(
            embed=info_embed(
                "Auto-Close",
                embed_description(
                    f"> **Status:** `{'Excluded' if exempt else 'Active'}`",
                    (
                        f"> **Closes After:** {_duration_text(auto_close_after)} without a message\n"
                        f"> **Last Message:** <t:{last_activity}:R>\n"
                        + (
                            "> This ticket will never be auto-closed."
                            if exempt
                            else f"> **Would Close:** <t:{last_activity + auto_close_after}:R>"
                        )
                    ),
                    "> `-autoclose exclude` to opt this ticket out, `-autoclose include` to put it back.",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @autoclose_group.command(name="exclude", help="Stop this ticket from ever being auto-closed.")
    async def autoclose_exclude(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if ticket.get("autoclose_exempt"):
            await ctx.send(
                embed=info_embed("Already Excluded", "This ticket is already excluded from auto-closing."),
                allowed_mentions=NO_MENTIONS,
            )
            return

        ticket["autoclose_exempt"] = True
        save_ticket(ticket)
        await ctx.send(
            embed=success_embed(
                "Auto-Close Disabled",
                embed_description(
                    f"Ticket **#{ticket['id']}** will not be auto-closed, no matter how long it sits idle.",
                    f"> **Excluded By:** {ctx.author.mention}\n"
                    f"> **Undo With:** `-autoclose include`",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @autoclose_group.command(name="include", aliases=["unexclude"], help="Put this ticket back on the inactivity clock.")
    async def autoclose_include(self, ctx: commands.Context):
        resolved = await self._resolve_ticket(ctx)
        if resolved is None:
            return
        ticket, panel = resolved

        if not await self._require_support(ctx, panel):
            return

        if not ticket.get("autoclose_exempt"):
            await ctx.send(
                embed=info_embed("Already Active", "This ticket is already on the inactivity clock."),
                allowed_mentions=NO_MENTIONS,
            )
            return

        ticket["autoclose_exempt"] = False
        # Idle time accrued while excluded does not count, or the ticket would close
        # the moment it is put back on the clock.
        ticket["last_activity"] = int(time.time())
        save_ticket(ticket)
        await ctx.send(
            embed=success_embed(
                "Auto-Close Enabled",
                f"Ticket **#{ticket['id']}** will close itself again after "
                f"{_duration_text(int(get_config(ctx.guild.id).get('auto_close_after', 0) or 0) or DEFAULT_AUTO_CLOSE_AFTER)} "
                "without a message.",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    # --- background tasks and listeners ------------------------------------

    def _schedule_close(self, channel: discord.TextChannel, ticket: dict, closer, reason: str):
        task = asyncio.create_task(close_ticket(self.bot, channel, ticket, closer, reason))
        self._auto_close_tasks.add(task)
        task.add_done_callback(self._auto_close_tasks.discard)

    @tasks.loop(seconds=30)
    async def close_request_loop(self):
        now = int(time.time())
        for guild in self.bot.guilds:
            # An unset (or zeroed) `auto_close_after` still gets the 48 hour default;
            # a ticket only escapes the clock through `-autoclose exclude`.
            auto_close_after = (
                int(get_config(guild.id).get("auto_close_after", 0) or 0) or DEFAULT_AUTO_CLOSE_AFTER
            )
            for ticket in list_tickets(guild.id, only_open=True):
                channel = guild.get_channel(ticket["channel_id"])
                if channel is None:
                    continue

                request = ticket.get("close_request") or {}
                expires_at = request.get("expires_at")
                if expires_at and expires_at <= now:
                    ticket["close_request"] = None
                    save_ticket(ticket)
                    self._schedule_close(
                        channel,
                        ticket,
                        guild.get_member(int(request.get("requested_by", 0))),
                        f"{request.get('reason') or 'No reason provided'} (close request timed out)",
                    )
                    continue

                if ticket.get("autoclose_exempt"):
                    continue

                last_activity = int(ticket.get("last_activity") or ticket.get("created_at") or 0)
                if last_activity and last_activity + auto_close_after <= now:
                    self._schedule_close(channel, ticket, None, AUTO_CLOSE_REASON)

    @close_request_loop.before_loop
    async def before_close_request_loop(self):
        await self.bot.wait_until_ready()

    @close_request_loop.error
    async def close_request_loop_error(self, error: Exception):
        logging.exception("Ticket close request loop failed: %s", error)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Track who speaks in a ticket, and keep the inactivity clock up to date."""
        if message.guild is None or message.author.bot:
            return

        ticket = get_ticket_by_channel(message.guild.id, message.channel.id)
        if ticket is None or not ticket.get("open"):
            return

        # Only the first message a member sends in a ticket counts towards their stats,
        # so a long conversation is still one ticket "spoken in".
        counted = record_speaker(ticket, message.author.id)

        now = int(time.time())
        # Skip the write when the activity clock was refreshed moments ago, unless
        # this message already forced a save for the speaker stats.
        if counted or now - int(ticket.get("last_activity") or 0) >= 60:
            ticket["last_activity"] = now
            save_ticket(ticket)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        ticket = get_ticket_by_channel(channel.guild.id, channel.id)
        if ticket is None or not ticket.get("open"):
            return
        ticket["open"] = False
        ticket["closed_at"] = int(time.time())
        ticket["close_reason"] = ticket.get("close_reason") or "Channel deleted"
        ticket["close_request"] = None
        save_ticket(ticket)


async def setup(bot):
    await bot.add_cog(Tickets(bot))
