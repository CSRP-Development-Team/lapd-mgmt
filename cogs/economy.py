"""Currency, shop, work shifts and role income.

Balances work the way UnbelievaBoat's do: staff hand money out with `-payout` and take
it back with `-tax`, members earn it with `-work`, and everybody spends it with `-buy`.

    -payout @NotJensyy 500
    -tax @NotJensyy 100
    -balance lb
    -work
    -buy Custom Role
    -buy 3f9a1c04

The shop itself is a single message with a dropdown of sections; picking one shows that
section's items in a reply only the person who clicked can see, with a **Buy** dropdown
under it. Sections, items, prices, stock and whether something is on sale at all are
managed from `-shop manage`, which can also post the shop panel into any channel; the
same jobs are also available one at a time as `-shop ...` subcommands. Only the shop
manager role may change any of it.

Every item carries a short ID as well as a name, and `-buy` takes either.

Roles can be paid for working a shift — `-payment manage` sets what each role earns and
how often — and put on a payroll with `-income set @role 500 daily`, paid out by a
background loop that runs every half hour.
"""

import json
import logging
import random
import re
import secrets
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands, tasks

from cogs.helpers import (
    ConfirmView, PaginatorView, brand_footer, embed_description, error_embed, info_embed,
    send_management_log, success_embed, user_tag, warning_embed,
)
from cogs.settings import member_has_permission
from config import JENSYY_ID, is_bot_admin

ECONOMY_FILE = Path(__file__).resolve().parent.parent / "economy.json"

CURRENCY = "$"
SHOP_COLOR = 0x2ECC71

NO_MENTIONS = discord.AllowedMentions.none()

# Roles that may hand out and take away money, on top of bot administrators and
# anything configured under `-settings` → Permissions → Economy.
ECONOMY_STAFF_ROLE_NAMES = frozenset({"office of the chief"})

# The one role that may change the shop. Handing out money is a separate permission.
SHOP_MANAGER_ROLE_ID = 1246283518158438430

# Everything the shop does — a purchase, a price change, a restock — is logged here
# rather than in the catch-all management log.
SHOP_LOG_CHANNEL_ID = 1538623599898927124

# NotJensyy is the department's richest officer by decree: his balance is topped up to
# this the first time the economy sees him, and `-rob` will not touch him.
JENSYY_STARTING_BALANCE = 1_000_003_729_395

INCOME_PERIODS = {
    "daily": 86400,
    "weekly": 604800,
    "monthly": 2592000,  # 30 days
}

MAX_AMOUNT = 1_000_000_000
MAX_SECTIONS = 25
MAX_ITEMS_PER_SECTION = 25

# How often a role can claim a shift with `-work`, until `-payment manage` says otherwise.
DEFAULT_WORK_COOLDOWN = 3600
MAX_WORK_COOLDOWN = 30 * 86400

LEADERBOARD_PAGE_SIZE = 10

# --- Crime -----------------------------------------------------------------
#
# `-crime` and `-scavenge` are a straight coin flip: half the time the job pays, half
# the time it costs. A fine is a share of what somebody is carrying rather than a flat
# number, so a new officer cannot be wiped out by one bad roll.

CRIME_COOLDOWN = 30 * 60
HUSTLE_COOLDOWN = 10 * 60

CRIME_MIN_PAYOUT = 250
CRIME_MAX_PAYOUT = 2500
CRIME_MIN_FINE = 50

ROB_COOLDOWN = 60 * 60
ROB_MIN_TARGET_BALANCE = 500
ROB_MIN_OWN_BALANCE = 250

# Name, what a success reads like, what a failure reads like.
CRIMES = (
    ("Rob a liquor store", "You cleared the till before anybody looked up.", "The clerk hit the silent alarm and units were two blocks away."),
    ("Boost a car", "It was in a container before the owner finished dinner.", "The tracker was still live and you were pulled over at the lights."),
    ("Run a chop shop", "Every part sold clean and nothing traced back.", "Vice had the unit under watch and walked in mid-strip."),
    ("Hit an ATM", "The machine came apart quietly and you walked away heavy.", "The dye pack went off and half of Skid Row watched you run."),
    ("Sell counterfeit permits", "Nobody checked the watermark.", "The buyer was an undercover officer with a body cam."),
    ("Skim the evidence locker", "Nobody counts what they never logged.", "Internal Affairs counts everything, and they counted this."),
    ("Fence stolen jewellery", "The buyer paid cash and asked nothing.", "The pieces were flagged and the shop called it in."),
    ("Rig a poker night", "You took the table for everything it had.", "Somebody spotted the marked deck and the table took it out of you."),
)

HUSTLES = (
    ("Wash cars in the impound lot", "A queue formed and you cleared it.", "You soaked a captain's cruiser and paid for the detail."),
    ("Sell hot dogs outside the station", "The night shift bought you out.", "Health inspection turned up and the cart went with them."),
    ("Tow an abandoned vehicle", "The yard paid out on the spot.", "It was not abandoned, and the owner billed you for it."),
    ("Busk on the pier", "The crowd was generous.", "A busking permit costs more than the hat took."),
    ("Return lost property for a reward", "The owner was grateful and generous.", "The owner claimed you took it in the first place."),
    ("Run overtime paperwork", "Payroll pushed it through without a word.", "Payroll caught the padded hours and clawed them back."),
)


def money(amount: int) -> str:
    return f"**{CURRENCY}{int(amount):,}**"


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(ECONOMY_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = ECONOMY_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(ECONOMY_FILE)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("balances", {})
    bucket.setdefault("sections", [])
    bucket.setdefault("income", [])
    bucket.setdefault("income_paid", {})
    bucket.setdefault("purchases", [])
    bucket.setdefault("payments", [])
    bucket.setdefault("work_claims", {})
    bucket.setdefault("raises", {})
    bucket.setdefault("crime_claims", {})
    bucket.setdefault("rob_claims", {})
    if bucket["balances"].get(str(JENSYY_ID), 0) < JENSYY_STARTING_BALANCE:
        bucket["balances"][str(JENSYY_ID)] = JENSYY_STARTING_BALANCE
    return bucket


def get_bucket(guild_id: int) -> dict:
    return _guild_bucket(_read_state(), guild_id)


def get_balance(guild_id: int, user_id: int) -> int:
    return int(get_bucket(guild_id)["balances"].get(str(user_id), 0))


def adjust_balance(guild_id: int, user_id: int, delta: int) -> int:
    """Move a balance by ``delta`` and return the new total. Never goes below zero."""
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    current = int(bucket["balances"].get(str(user_id), 0))
    new_total = max(0, current + int(delta))
    bucket["balances"][str(user_id)] = new_total
    _write_state(data)
    return new_total


def leaderboard(guild_id: int, limit: Optional[int] = 10) -> list[tuple[int, int]]:
    """Everybody with a balance, richest first. ``limit=None`` for the whole server."""
    balances = get_bucket(guild_id)["balances"].items()
    ranked = sorted(((int(user_id), int(amount)) for user_id, amount in balances), key=lambda row: -row[1])
    return ranked if limit is None else ranked[:limit]


def reset_balances(guild_id: int) -> int:
    """Zero every balance on the server. Returns how many were reset."""
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    reset = len(bucket["balances"])
    bucket["balances"] = {}
    # `_guild_bucket` puts NotJensyy back on top; do it here too so the write is one pass.
    bucket["balances"][str(JENSYY_ID)] = JENSYY_STARTING_BALANCE
    _write_state(data)
    return reset


# --- Personal pay raises ---------------------------------------------------
#
# A raise is a percentage on top of whatever somebody already earns from `-work`, their
# role income, a successful crime or a successful robbery. It belongs to the one member
# it was given to — nobody else's pay moves because of it.

MIN_RAISE = 0.01
MAX_RAISE = 99.99


def get_raise(guild_id: int, user_id: int) -> float:
    return float(get_bucket(guild_id)["raises"].get(str(user_id), 0.0))


def set_raise(guild_id: int, user_id: int, percent: float) -> float:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    if percent <= 0:
        bucket["raises"].pop(str(user_id), None)
    else:
        bucket["raises"][str(user_id)] = round(float(percent), 2)
    _write_state(data)
    return percent


def list_raises(guild_id: int) -> dict[int, float]:
    return {int(user_id): float(percent) for user_id, percent in get_bucket(guild_id)["raises"].items()}


def with_raise(guild_id: int, user_id: int, amount: int) -> tuple[int, int]:
    """``amount`` after the member's personal raise. Returns (total, bonus)."""
    percent = get_raise(guild_id, user_id)
    if percent <= 0:
        return int(amount), 0
    bonus = int(int(amount) * percent / 100)
    return int(amount) + bonus, bonus


# --- Cooldown claims -------------------------------------------------------


def last_claim(guild_id: int, bucket_name: str, user_id: int) -> int:
    return int(get_bucket(guild_id)[bucket_name].get(str(user_id), 0))


def mark_claim(guild_id: int, bucket_name: str, user_id: int, when: int) -> None:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    bucket[bucket_name][str(user_id)] = int(when)
    _write_state(data)


# --- Shop storage ----------------------------------------------------------


def list_sections(guild_id: int) -> list[dict]:
    return get_bucket(guild_id)["sections"]


def find_section(guild_id: int, name_or_id: str) -> Optional[dict]:
    needle = name_or_id.strip().lower()
    for section in list_sections(guild_id):
        if section["id"] == name_or_id or section["name"].strip().lower() == needle:
            return section
    return None


def find_item(guild_id: int, name: str) -> tuple[Optional[dict], Optional[dict]]:
    """Look an item up by name across every section. Returns (item, section)."""
    needle = name.strip().lower()
    for section in list_sections(guild_id):
        for item in section.get("items", []):
            if item["name"].strip().lower() == needle:
                return item, section
    return None, None


def find_item_by_id(guild_id: int, item_id: str) -> tuple[Optional[dict], Optional[dict]]:
    for section in list_sections(guild_id):
        for item in section.get("items", []):
            if item["id"] == item_id:
                return item, section
    return None, None


def is_listed(item: dict) -> bool:
    """Items are on sale unless somebody has taken them off it."""
    return bool(item.get("listed", True))


def listed_items(section: dict) -> list[dict]:
    return [item for item in section.get("items", []) if is_listed(item)]


def update_item(guild_id: int, item_id: str, **changes) -> Optional[dict]:
    """Apply ``changes`` to one item and return it."""
    data, bucket = mutate(guild_id)
    for section in bucket["sections"]:
        for item in section.get("items", []):
            if item["id"] == item_id:
                item.update(changes)
                _write_state(data)
                return item
    return None


def update_section(guild_id: int, section_id: str, **changes) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    for section in bucket["sections"]:
        if section["id"] == section_id:
            section.update(changes)
            _write_state(data)
            return section
    return None


def remove_item_by_id(guild_id: int, item_id: str) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    for section in bucket["sections"]:
        for index, item in enumerate(section.get("items", [])):
            if item["id"] == item_id:
                removed = section["items"].pop(index)
                _write_state(data)
                return removed
    return None


def mutate(guild_id: int):
    """Context-manager-free helper: read, hand back the bucket, caller calls save."""
    data = _read_state()
    return data, _guild_bucket(data, guild_id)


def add_section(guild_id: int, name: str, description: str, emoji: Optional[str]) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    if len(bucket["sections"]) >= MAX_SECTIONS:
        return None
    section = {
        "id": secrets.token_hex(4),
        "name": name[:80],
        "description": (description or "")[:100],
        "emoji": emoji,
        "items": [],
    }
    bucket["sections"].append(section)
    _write_state(data)
    return section


def remove_section(guild_id: int, name_or_id: str) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    needle = name_or_id.strip().lower()
    for index, section in enumerate(bucket["sections"]):
        if section["id"] == name_or_id or section["name"].strip().lower() == needle:
            removed = bucket["sections"].pop(index)
            _write_state(data)
            return removed
    return None


def add_item(
    guild_id: int,
    section_name: str,
    name: str,
    price: int,
    description: str,
    role_id: Optional[int],
    stock: int,
) -> tuple[Optional[dict], str]:
    data, bucket = mutate(guild_id)
    needle = section_name.strip().lower()
    section = next(
        (s for s in bucket["sections"] if s["id"] == section_name or s["name"].strip().lower() == needle),
        None,
    )
    if section is None:
        return None, "There is no shop section by that name."
    if len(section.get("items", [])) >= MAX_ITEMS_PER_SECTION:
        return None, f"That section already holds {MAX_ITEMS_PER_SECTION} items."
    if any(item["name"].strip().lower() == name.strip().lower() for s in bucket["sections"] for item in s.get("items", [])):
        return None, "An item with that name already exists."

    item = {
        "id": secrets.token_hex(4),
        "name": name[:80],
        "price": int(price),
        "description": (description or "")[:200],
        "role_id": int(role_id) if role_id else None,
        # -1 is unlimited; anything else is how many are left to buy.
        "stock": int(stock),
        "listed": True,
    }
    section.setdefault("items", []).append(item)
    _write_state(data)
    return item, "Added."


def remove_item(guild_id: int, name: str) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    needle = name.strip().lower()
    for section in bucket["sections"]:
        for index, item in enumerate(section.get("items", [])):
            if item["name"].strip().lower() == needle:
                removed = section["items"].pop(index)
                _write_state(data)
                return removed
    return None


def set_price(guild_id: int, name: str, price: int) -> Optional[dict]:
    data, bucket = mutate(guild_id)
    needle = name.strip().lower()
    for section in bucket["sections"]:
        for item in section.get("items", []):
            if item["name"].strip().lower() == needle:
                item["price"] = int(price)
                _write_state(data)
                return item
    return None


def take_stock(guild_id: int, item_id: str) -> bool:
    """Decrement stock for a purchase. False when it just sold out under us."""
    data, bucket = mutate(guild_id)
    for section in bucket["sections"]:
        for item in section.get("items", []):
            if item["id"] == item_id:
                stock = int(item.get("stock", -1))
                if stock == 0:
                    return False
                if stock > 0:
                    item["stock"] = stock - 1
                    _write_state(data)
                return True
    return False


def change_stock(guild_id: int, item_id: str, delta: int) -> tuple[Optional[dict], Optional[int]]:
    """Add to or take off an item's stock. Returns (item, stock before the change).

    An unlimited item has no stock to move, so it is handed back untouched with a
    ``before`` of ``-1`` for the caller to report on.
    """
    data, bucket = mutate(guild_id)
    for section in bucket["sections"]:
        for item in section.get("items", []):
            if item["id"] != item_id:
                continue
            before = int(item.get("stock", -1))
            if before < 0:
                return item, -1
            item["stock"] = max(0, before + int(delta))
            _write_state(data)
            return item, before
    return None, None


def record_purchase(guild_id: int, user_id: int, item: dict) -> None:
    data, bucket = mutate(guild_id)
    bucket["purchases"].append(
        {"user_id": user_id, "item": item["name"], "price": int(item["price"]), "at": int(time.time())}
    )
    bucket["purchases"] = bucket["purchases"][-500:]
    _write_state(data)


# --- Buying ----------------------------------------------------------------


def resolve_item(guild_id: int, needle: str) -> tuple[Optional[dict], Optional[dict]]:
    """Find an item by its ID first, then by name, so `-buy` takes either."""
    item, section = find_item_by_id(guild_id, needle.strip())
    if item is not None:
        return item, section
    return find_item(guild_id, needle)


async def purchase_item(
    guild: discord.Guild, member: discord.Member, item_id: str
) -> tuple[bool, discord.Embed]:
    """Buy one item for ``member``. The item is re-read here so a stale panel cannot
    sell something at yesterday's price or past its last unit."""
    item, section = find_item_by_id(guild.id, item_id)
    if item is None or not is_listed(item):
        return False, error_embed("Unknown Item", "> That item is no longer for sale.")

    if int(item.get("stock", -1)) == 0:
        return False, error_embed("Out Of Stock", f"> **{item['name']}** is sold out.")

    price = int(item["price"])
    balance = get_balance(guild.id, member.id)
    if balance < price:
        return False, error_embed(
            "Not Enough Money",
            f"> **{item['name']}** costs {money(price)} and you have {money(balance)}.",
        )

    role = guild.get_role(int(item["role_id"])) if item.get("role_id") else None
    if role is not None:
        if role in member.roles:
            return False, error_embed("Already Owned", f"> You already have {role.mention}.")
        if role >= guild.me.top_role:
            return False, error_embed(
                "Cannot Grant", f"> {role.mention} is above me, so I cannot hand it out."
            )

    if not take_stock(guild.id, item["id"]):
        return False, error_embed("Out Of Stock", f"> **{item['name']}** just sold out.")

    new_total = adjust_balance(guild.id, member.id, -price)
    record_purchase(guild.id, member.id, item)

    granted = ""
    if role is not None:
        try:
            await member.add_roles(role, reason=f"Purchased {item['name']}")
            granted = f"\n> **Role Given:** {role.mention}"
        except discord.HTTPException:
            granted = "\n> **Role:** `Could not be given — ask an administrator.`"

    left = int(item.get("stock", -1))
    remaining = "" if left < 0 else f"\n> **Left In Stock:** `{max(0, left - 1)}`"

    await send_management_log(
        guild,
        info_embed(
            "Shop Purchase",
            embed_description(
                f"> **Buyer:** {member.mention} {user_tag(member)}",
                f"> **Item:** {item['name']} (`{item['id']}`)\n"
                f"> **Section:** {(section or {}).get('name', 'Unknown')}\n"
                f"> **Paid:** {money(price)}\n"
                f"> **Balance Left:** {money(new_total)}"
                + (f"\n> **Left In Stock:** `{max(0, left - 1)}`" if left >= 0 else "")
                + (f"\n> **Role Given:** {role.mention}" if role is not None else ""),
            ),
        ),
        channel_id=SHOP_LOG_CHANNEL_ID,
    )

    return True, success_embed(
        "Purchase Complete",
        f"> **Item:** {item['name']} (`{item['id']}`)\n"
        f"> **Section:** {(section or {}).get('name', 'Unknown')}\n"
        f"> **Paid:** {money(price)}\n"
        f"> **Balance Left:** {money(new_total)}{remaining}{granted}",
    )


# --- Income storage --------------------------------------------------------


def set_income(guild_id: int, role_id: int, amount: int, interval: str) -> None:
    data, bucket = mutate(guild_id)
    for entry in bucket["income"]:
        if int(entry["role_id"]) == int(role_id):
            entry.update({"amount": int(amount), "interval": interval})
            break
    else:
        bucket["income"].append({"role_id": int(role_id), "amount": int(amount), "interval": interval})
    _write_state(data)


def remove_income(guild_id: int, role_id: int) -> bool:
    data, bucket = mutate(guild_id)
    before = len(bucket["income"])
    bucket["income"] = [entry for entry in bucket["income"] if int(entry["role_id"]) != int(role_id)]
    if len(bucket["income"]) == before:
        return False
    _write_state(data)
    return True


def list_income(guild_id: int) -> list[dict]:
    return get_bucket(guild_id)["income"]


# --- Work storage ----------------------------------------------------------
#
# A payment is what one role earns for a shift, and how long it has to wait before the
# next one. Somebody holding two paid roles works the better paying of the two.


def list_payments(guild_id: int) -> list[dict]:
    return get_bucket(guild_id)["payments"]


def set_payment(guild_id: int, role_id: int, amount: int, cooldown: int) -> dict:
    data, bucket = mutate(guild_id)
    entry = {"role_id": int(role_id), "amount": int(amount), "cooldown": int(cooldown)}
    for existing in bucket["payments"]:
        if int(existing["role_id"]) == int(role_id):
            existing.update(entry)
            entry = existing
            break
    else:
        bucket["payments"].append(entry)
    _write_state(data)
    return entry


def remove_payment(guild_id: int, role_id: int) -> bool:
    data, bucket = mutate(guild_id)
    before = len(bucket["payments"])
    bucket["payments"] = [e for e in bucket["payments"] if int(e["role_id"]) != int(role_id)]
    if len(bucket["payments"]) == before:
        return False
    _write_state(data)
    return True


def payment_for(member: discord.Member) -> Optional[dict]:
    """The best paying shift a member's roles entitle them to."""
    role_ids = {role.id for role in member.roles}
    entitled = [entry for entry in list_payments(member.guild.id) if int(entry["role_id"]) in role_ids]
    return max(entitled, key=lambda entry: int(entry["amount"])) if entitled else None


def last_worked(guild_id: int, user_id: int) -> int:
    return int(get_bucket(guild_id)["work_claims"].get(str(user_id), 0))


def mark_worked(guild_id: int, user_id: int, when: int) -> None:
    data, bucket = mutate(guild_id)
    bucket["work_claims"][str(user_id)] = int(when)
    _write_state(data)


def parse_duration(raw: str) -> Optional[int]:
    """`30m`, `2h`, `1d`, or a bare number of hours — the cooldown between shifts."""
    value = (raw or "").strip().lower().replace(" ", "")
    if not value:
        return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if value[-1] in units and value[:-1].isdigit():
        seconds = int(value[:-1]) * units[value[-1]]
    elif value.isdigit():
        seconds = int(value) * 3600
    else:
        return None
    return seconds if 0 < seconds <= MAX_WORK_COOLDOWN else None


def duration_text(seconds: int) -> str:
    seconds = int(seconds)
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        if seconds >= size and seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}{'s' if count != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


# --- Permissions -----------------------------------------------------------


def can_manage_shop(member: discord.Member) -> bool:
    """Only the shop manager role, and bot administrators, may change the shop."""
    if is_bot_admin(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    return any(role.id == SHOP_MANAGER_ROLE_ID for role in member.roles)


def is_rob_immune(member: discord.abc.User) -> bool:
    """NotJensyy keeps what he has; nobody else is off limits."""
    return getattr(member, "id", member) == JENSYY_ID


def can_manage_money(member: discord.Member) -> bool:
    if is_bot_admin(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    if any(role.name.strip().lower() in ECONOMY_STAFF_ROLE_NAMES for role in member.roles):
        return True
    return member_has_permission(member, role_keys=["economy"], user_keys=["economy"])


# --- Shop panel ------------------------------------------------------------


def section_options(guild_id: int) -> list[discord.SelectOption]:
    options = []
    for section in list_sections(guild_id):
        emoji = None
        if section.get("emoji"):
            try:
                emoji = discord.PartialEmoji.from_str(section["emoji"])
            except (ValueError, TypeError):
                emoji = None
        options.append(
            discord.SelectOption(
                label=section["name"][:100],
                value=section["id"],
                description=(section.get("description") or f"{len(listed_items(section))} item(s)")[:100],
                emoji=emoji,
            )
        )
    return options


def shop_embed(guild: discord.Guild) -> discord.Embed:
    sections = list_sections(guild.id)
    if sections:
        listing = "\n".join(
            f"> **{section['name']}** — `{len(listed_items(section))}` item(s)" for section in sections
        )
        body = embed_description(
            "> Pick a section below to see what it sells. Only you will see the list.",
            listing,
            "> Buy from the dropdown that comes back, or with `-buy <item name or ID>`.\n"
            "> Check your balance with `-balance`.",
        )
    else:
        body = "> The shop is empty. An administrator can add sections with `-shop addsection`."

    embed = discord.Embed(title="Shop", description=body, color=SHOP_COLOR)
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else "")
    brand_footer(embed)
    return embed


def section_embed(guild: discord.Guild, section: dict, balance: int) -> discord.Embed:
    items = listed_items(section)
    if items:
        lines = []
        for item in items:
            stock = int(item.get("stock", -1))
            extras = [f"ID `{item['id']}`"]
            if item.get("description"):
                extras.append(item["description"])
            if item.get("role_id"):
                extras.append(f"Grants <@&{item['role_id']}>")
            if stock == 0:
                extras.append("**Sold out**")
            elif stock > 0:
                extras.append(f"`{stock}` left")
            detail = f"\n> {' • '.join(extras)}"
            lines.append(f"> **{item['name']}** — {money(item['price'])}{detail}")
        body = "\n\n".join(lines)
    else:
        body = "> Nothing is for sale in this section yet."

    embed = discord.Embed(
        title=f"Shop — {section['name']}",
        description=embed_description(
            body,
            f"> **Your Balance:** {money(balance)}\n"
            "> Buy from the dropdown below, or with `-buy <item name or ID>`.",
        ),
        color=SHOP_COLOR,
    )
    brand_footer(embed)
    return embed


class SectionBuyView(discord.ui.View):
    """The **Buy** dropdown under a section listing. Ephemeral, so it is already
    private to whoever opened it; the purchase itself re-checks price and stock."""

    def __init__(self, section: dict, *, timeout: float = 600):
        super().__init__(timeout=timeout)
        self.section_id = section["id"]

        options = [
            discord.SelectOption(
                label=item["name"][:100],
                value=item["id"],
                description=f"{CURRENCY}{int(item['price']):,} • {'Sold out' if int(item.get('stock', -1)) == 0 else stock_text(item) + ' available'}"[:100],
            )
            for item in listed_items(section)[:25]
        ]
        if not options:
            return

        self._select = discord.ui.Select(placeholder="Buy an item...", options=options)
        self._select.callback = self._buy
        self.add_item(self._select)

    async def _buy(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        _bought, embed = await purchase_item(
            interaction.guild, interaction.user, self._select.values[0]
        )
        await interaction.followup.send(embed=embed, ephemeral=True, allowed_mentions=NO_MENTIONS)


class ShopSectionSelect(discord.ui.DynamicItem[discord.ui.Select], template=r"shop:sections"):
    def __init__(self, options: list[discord.SelectOption]):
        super().__init__(
            discord.ui.Select(
                placeholder="Browse a shop section...",
                options=options or [discord.SelectOption(label="No sections yet", value="none")],
                min_values=1,
                max_values=1,
                custom_id="shop:sections",
            )
        )

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match: re.Match[str]):
        # Rebuilt from storage rather than the message, so an old panel still shows
        # whatever the shop sells right now.
        return cls(section_options(interaction.guild_id))

    async def callback(self, interaction: discord.Interaction):
        value = self.item.values[0]
        section = next((s for s in list_sections(interaction.guild_id) if s["id"] == value), None)
        if section is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Section", "> That shop section no longer exists."),
                ephemeral=True,
            )
            return
        balance = get_balance(interaction.guild_id, interaction.user.id)
        await interaction.response.send_message(
            embed=section_embed(interaction.guild, section, balance),
            view=SectionBuyView(section),
            ephemeral=True,
            allowed_mentions=NO_MENTIONS,
        )


def shop_view(guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(ShopSectionSelect(section_options(guild_id)))
    return view


# --- Management UI ---------------------------------------------------------
#
# `/shop manage` opens this. Every screen rebuilds itself from storage on each render,
# so two people managing the shop at once never see a stale price or a deleted item.


def stock_text(item: dict) -> str:
    stock = int(item.get("stock", -1))
    return "Unlimited" if stock < 0 else str(stock)


def parse_stock(raw: str) -> Optional[int]:
    """`unlimited`, `-1` and `∞` all mean no limit. Anything else must be a count."""
    value = raw.strip().lower()
    if value in {"unlimited", "-1", "∞", "none", "inf"}:
        return -1
    if value.isdigit():
        return int(value)
    return None


class BaseShopView(discord.ui.View):
    def __init__(self, guild: discord.Guild, author: discord.Member, *, timeout: float = 300):
        super().__init__(timeout=timeout)
        self.guild = guild
        self.author = author

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author.id:
            await interaction.response.send_message(
                embed=error_embed("Not Permitted", "> This panel belongs to somebody else."),
                ephemeral=True,
            )
            return False
        return True

    def get_embed(self) -> discord.Embed:
        raise NotImplementedError


async def render(interaction: discord.Interaction, view: BaseShopView):
    """Swap the message over to ``view``, whichever kind of response is still open."""
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=view.get_embed(), view=view)
    else:
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


async def log_shop_change(interaction: discord.Interaction, action: str, detail: str) -> None:
    """Record a shop edit in the shop log, since the panel leaves no trace."""
    if interaction.guild is None:
        return
    await log_shop_action(interaction.guild, interaction.user, action, detail)


async def log_shop_action(
    guild: discord.Guild, actor: discord.abc.User, action: str, detail: str
) -> None:
    await send_management_log(
        guild,
        info_embed(
            "Shop Updated",
            embed_description(
                f"> **Action:** {action}",
                detail,
                f"> **By:** {actor.mention} {user_tag(actor)}",
            ),
        ),
        channel_id=SHOP_LOG_CHANNEL_ID,
    )


class AddSectionModal(discord.ui.Modal, title="Add Shop Section"):
    name = discord.ui.TextInput(label="Name", max_length=80, placeholder="Roles")
    emoji = discord.ui.TextInput(label="Emoji", required=False, max_length=32, placeholder="🎭")
    description = discord.ui.TextInput(label="Description", required=False, max_length=100)

    def __init__(self, parent: "ShopManageView"):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        if find_section(interaction.guild_id, self.name.value) is not None:
            await interaction.response.send_message(
                embed=error_embed("Already Exists", f"> A section called **{self.name.value}** already exists."),
                ephemeral=True,
            )
            return
        section = add_section(
            interaction.guild_id, self.name.value, self.description.value, self.emoji.value or None
        )
        if section is None:
            await interaction.response.send_message(
                embed=error_embed("Too Many Sections", f"> The shop holds at most {MAX_SECTIONS} sections."),
                ephemeral=True,
            )
            return
        await render(interaction, self.parent)
        await log_shop_change(interaction, "Section Added", f"> **Section:** {section['name']}")


class EditSectionModal(discord.ui.Modal, title="Edit Shop Section"):
    name = discord.ui.TextInput(label="Name", max_length=80)
    emoji = discord.ui.TextInput(label="Emoji", required=False, max_length=32)
    description = discord.ui.TextInput(label="Description", required=False, max_length=100)

    def __init__(self, parent: "SectionManageView", section: dict):
        super().__init__()
        self.parent = parent
        self.name.default = section["name"]
        self.emoji.default = section.get("emoji") or ""
        self.description.default = section.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        update_section(
            interaction.guild_id,
            self.parent.section_id,
            name=self.name.value[:80],
            emoji=self.emoji.value or None,
            description=self.description.value[:100],
        )
        await render(interaction, self.parent)
        await log_shop_change(interaction, "Section Edited", f"> **Section:** {self.name.value[:80]}")


class AddItemModal(discord.ui.Modal, title="Add Shop Item"):
    name = discord.ui.TextInput(label="Name", max_length=80, placeholder="Custom Role")
    price = discord.ui.TextInput(label="Price", max_length=12, placeholder="5000")
    stock = discord.ui.TextInput(
        label="Amount That Can Be Purchased",
        max_length=12,
        default="unlimited",
        placeholder="unlimited, or a number like 10",
    )
    description = discord.ui.TextInput(label="Description", required=False, max_length=200)

    def __init__(self, parent: "SectionManageView"):
        super().__init__()
        self.parent = parent

    async def on_submit(self, interaction: discord.Interaction):
        if not self.price.value.strip().isdigit() or not 0 <= int(self.price.value) <= MAX_AMOUNT:
            await interaction.response.send_message(
                embed=error_embed("Invalid Price", f"> Price must be a whole number between `0` and `{MAX_AMOUNT:,}`."),
                ephemeral=True,
            )
            return

        stock = parse_stock(self.stock.value)
        if stock is None:
            await interaction.response.send_message(
                embed=error_embed("Invalid Amount", "> Use a whole number, or `unlimited`."),
                ephemeral=True,
            )
            return

        item, message = add_item(
            interaction.guild_id,
            self.parent.section_id,
            self.name.value,
            int(self.price.value),
            self.description.value,
            None,
            stock,
        )
        if item is None:
            await interaction.response.send_message(
                embed=error_embed("Could Not Add Item", f"> {message}"), ephemeral=True
            )
            return
        await render(interaction, ItemManageView(self.parent.guild, self.parent.author, self.parent.section_id, item["id"]))
        await log_shop_change(
            interaction,
            "Item Added",
            f"> **Item:** {item['name']}\n> **Price:** {money(item['price'])}\n"
            f"> **Amount:** `{stock_text(item)}`",
        )


class EditItemModal(discord.ui.Modal, title="Edit Shop Item"):
    name = discord.ui.TextInput(label="Name", max_length=80)
    price = discord.ui.TextInput(label="Price", max_length=12)
    stock = discord.ui.TextInput(label="Amount That Can Be Purchased", max_length=12)
    description = discord.ui.TextInput(label="Description", required=False, max_length=200)

    def __init__(self, parent: "ItemManageView", item: dict):
        super().__init__()
        self.parent = parent
        self.name.default = item["name"]
        self.price.default = str(item["price"])
        self.stock.default = stock_text(item)
        self.description.default = item.get("description") or ""

    async def on_submit(self, interaction: discord.Interaction):
        if not self.price.value.strip().isdigit() or not 0 <= int(self.price.value) <= MAX_AMOUNT:
            await interaction.response.send_message(
                embed=error_embed("Invalid Price", f"> Price must be a whole number between `0` and `{MAX_AMOUNT:,}`."),
                ephemeral=True,
            )
            return

        stock = parse_stock(self.stock.value)
        if stock is None:
            await interaction.response.send_message(
                embed=error_embed("Invalid Amount", "> Use a whole number, or `unlimited`."),
                ephemeral=True,
            )
            return

        item = update_item(
            interaction.guild_id,
            self.parent.item_id,
            name=self.name.value[:80],
            price=int(self.price.value),
            stock=stock,
            description=self.description.value[:200],
        )
        await render(interaction, self.parent)
        await log_shop_change(
            interaction,
            "Item Edited",
            f"> **Item:** {self.name.value[:80]}\n> **Price:** {money(int(self.price.value))}\n"
            f"> **Amount:** `{stock_text(item or {})}`",
        )


class ItemRolePicker(discord.ui.RoleSelect):
    def __init__(self, parent: "ItemManageView"):
        super().__init__(placeholder="Role this item grants (pick to set)...", min_values=0, max_values=1)
        self.parent = parent

    async def callback(self, interaction: discord.Interaction):
        role = self.values[0] if self.values else None
        item = update_item(interaction.guild_id, self.parent.item_id, role_id=role.id if role else None)
        await render(interaction, self.parent)
        await log_shop_change(
            interaction,
            "Item Role Changed",
            f"> **Item:** {(item or {}).get('name', 'Unknown')}\n"
            f"> **Grants:** {role.mention if role else '`None`'}",
        )


class ShopManageView(BaseShopView):
    """Home screen: every section, plus the controls that create and post them."""

    def __init__(self, guild, author):
        super().__init__(guild, author)
        options = [
            discord.SelectOption(
                label=section["name"][:100],
                value=section["id"],
                description=f"{len(section.get('items', []))} item(s)"[:100],
            )
            for section in list_sections(guild.id)
        ]
        self._select = None
        if options:
            self._select = discord.ui.Select(placeholder="Manage a section...", options=options[:25])
            self._select.callback = self._pick_section
            self.add_item(self._select)

    async def _pick_section(self, interaction: discord.Interaction):
        await render(interaction, SectionManageView(self.guild, self.author, self._select.values[0]))

    def get_embed(self) -> discord.Embed:
        sections = list_sections(self.guild.id)
        if sections:
            lines = []
            for section in sections:
                items = section.get("items", [])
                off_sale = len(items) - len(listed_items(section))
                note = f" • `{off_sale}` off sale" if off_sale else ""
                lines.append(f"> **{section['name']}** — `{len(items)}` item(s){note}")
            body = "\n".join(lines)
        else:
            body = "> The shop has no sections yet. Add one to get started."

        return info_embed(
            "Shop Management",
            embed_description(
                body,
                "> Pick a section to manage its items, or add a new one.\n"
                "> **Post Shop Panel** drops the public shop message in this channel; the "
                "channel dropdown posts it somewhere else.",
            ),
        )

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Post the shop panel to a channel...",
        channel_types=[discord.ChannelType.text],
        row=2,
    )
    async def post_channel_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        channel = self.guild.get_channel(select.values[0].id)
        if channel is None:
            await interaction.response.send_message(
                embed=error_embed("Unknown Channel", "> That channel could not be found."), ephemeral=True
            )
            return
        await self._post_panel(interaction, channel)

    @discord.ui.button(label="Add Section", style=discord.ButtonStyle.success, row=1)
    async def add_section_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(AddSectionModal(self))

    @discord.ui.button(label="Post Shop Panel", style=discord.ButtonStyle.primary, row=1)
    async def post_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._post_panel(interaction, interaction.channel)

    async def _post_panel(self, interaction: discord.Interaction, channel) -> None:
        await interaction.response.defer()
        try:
            await channel.send(
                embed=shop_embed(self.guild),
                view=shop_view(self.guild.id),
                allowed_mentions=NO_MENTIONS,
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send(
                embed=error_embed("Could Not Post", f"> I cannot send messages in {channel.mention}."),
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=success_embed("Shop Posted", f"> The shop panel is in {channel.mention}."),
            ephemeral=True,
        )
        await log_shop_change(interaction, "Shop Panel Posted", f"> **Channel:** {channel.mention}")

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, ShopManageView(self.guild, self.author))


class SectionManageView(BaseShopView):
    """One section: its items, and the controls that edit or delete the section."""

    def __init__(self, guild, author, section_id: str):
        super().__init__(guild, author)
        self.section_id = section_id
        section = self.section
        options = [
            discord.SelectOption(
                label=item["name"][:100],
                value=item["id"],
                description=f"{CURRENCY}{item['price']:,} • {stock_text(item)}"[:100],
                emoji="🟢" if is_listed(item) else "🔴",
            )
            for item in (section or {}).get("items", [])
        ]
        self._select = None
        if options:
            self._select = discord.ui.Select(placeholder="Manage an item...", options=options[:25])
            self._select.callback = self._pick_item
            self.add_item(self._select)

    @property
    def section(self) -> Optional[dict]:
        return next((s for s in list_sections(self.guild.id) if s["id"] == self.section_id), None)

    async def _pick_item(self, interaction: discord.Interaction):
        await render(interaction, ItemManageView(self.guild, self.author, self.section_id, self._select.values[0]))

    def get_embed(self) -> discord.Embed:
        section = self.section
        if section is None:
            return error_embed("Section Removed", "> This section no longer exists.")

        items = section.get("items", [])
        if items:
            lines = [
                f"> {'🟢' if is_listed(item) else '🔴'} **{item['name']}** — {money(item['price'])} • "
                f"`{stock_text(item)}` available"
                + (f" • grants <@&{item['role_id']}>" if item.get("role_id") else "")
                for item in items
            ]
            body = "\n".join(lines)
        else:
            body = "> This section has no items yet."

        return info_embed(
            f"Section — {section['name']}",
            embed_description(
                body,
                (
                    f"> **Emoji:** {section.get('emoji') or '`None`'}\n"
                    f"> **Description:** {section.get('description') or '`None`'}"
                ),
                "> 🟢 on sale • 🔴 off sale",
            ),
        )

    @discord.ui.button(label="Add Item", style=discord.ButtonStyle.success, row=1)
    async def add_item_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        section = self.section
        if section is None:
            await render(interaction, ShopManageView(self.guild, self.author))
            return
        if len(section.get("items", [])) >= MAX_ITEMS_PER_SECTION:
            await interaction.response.send_message(
                embed=error_embed("Section Full", f"> A section holds at most {MAX_ITEMS_PER_SECTION} items."),
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(AddItemModal(self))

    @discord.ui.button(label="Edit Section", style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        section = self.section
        if section is None:
            await render(interaction, ShopManageView(self.guild, self.author))
            return
        await interaction.response.send_modal(EditSectionModal(self, section))

    @discord.ui.button(label="Delete Section", style=discord.ButtonStyle.danger, row=1)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, ConfirmDeleteSectionView(self.guild, self.author, self.section_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, ShopManageView(self.guild, self.author))


class ConfirmDeleteSectionView(BaseShopView):
    def __init__(self, guild, author, section_id: str):
        super().__init__(guild, author)
        self.section_id = section_id

    def get_embed(self) -> discord.Embed:
        section = next((s for s in list_sections(self.guild.id) if s["id"] == self.section_id), None)
        if section is None:
            return error_embed("Section Removed", "> This section no longer exists.")
        return warning_embed(
            "Delete Section",
            f"> Delete **{section['name']}** and its `{len(section.get('items', []))}` item(s)? This cannot be undone.",
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        removed = remove_section(self.guild.id, self.section_id)
        await render(interaction, ShopManageView(self.guild, self.author))
        await log_shop_change(
            interaction,
            "Section Removed",
            f"> **Section:** {(removed or {}).get('name', 'Unknown')}\n"
            f"> **Items Removed:** `{len((removed or {}).get('items', []))}`",
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, SectionManageView(self.guild, self.author, self.section_id))


class ItemManageView(BaseShopView):
    """One item: price, stock, the role it grants, and whether it is on sale."""

    def __init__(self, guild, author, section_id: str, item_id: str):
        super().__init__(guild, author)
        self.section_id = section_id
        self.item_id = item_id
        self.add_item(ItemRolePicker(self))

        item = self.item
        if item is not None:
            self.sale_btn.label = "Take Off Sale" if is_listed(item) else "Put On Sale"
            self.sale_btn.style = discord.ButtonStyle.danger if is_listed(item) else discord.ButtonStyle.success

    @property
    def item(self) -> Optional[dict]:
        item, _ = find_item_by_id(self.guild.id, self.item_id)
        return item

    def get_embed(self) -> discord.Embed:
        item = self.item
        if item is None:
            return error_embed("Item Removed", "> This item no longer exists.")

        role = self.guild.get_role(int(item["role_id"])) if item.get("role_id") else None
        return info_embed(
            f"Item — {item['name']}",
            embed_description(
                (
                    f"> **Price:** {money(item['price'])}\n"
                    f"> **Amount That Can Be Purchased:** `{stock_text(item)}`\n"
                    f"> **On Sale:** `{'Yes' if is_listed(item) else 'No'}`\n"
                    f"> **Grants Role:** {role.mention if role else '`None`'}\n"
                    f"> **Description:** {item.get('description') or '`None`'}"
                ),
                "> **Edit Item** changes the name, price, amount and description together.",
            ),
        )

    @discord.ui.button(label="Edit Item", style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        item = self.item
        if item is None:
            await render(interaction, SectionManageView(self.guild, self.author, self.section_id))
            return
        await interaction.response.send_modal(EditItemModal(self, item))

    @discord.ui.button(label="Take Off Sale", style=discord.ButtonStyle.danger, row=1)
    async def sale_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        item = self.item
        if item is None:
            await render(interaction, SectionManageView(self.guild, self.author, self.section_id))
            return
        now_listed = not is_listed(item)
        update_item(self.guild.id, self.item_id, listed=now_listed)
        await render(interaction, ItemManageView(self.guild, self.author, self.section_id, self.item_id))
        await log_shop_change(
            interaction,
            "Put On Sale" if now_listed else "Taken Off Sale",
            f"> **Item:** {item['name']}",
        )

    @discord.ui.button(label="Clear Role", style=discord.ButtonStyle.secondary, row=1)
    async def clear_role_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        item = update_item(self.guild.id, self.item_id, role_id=None)
        await render(interaction, ItemManageView(self.guild, self.author, self.section_id, self.item_id))
        await log_shop_change(
            interaction, "Item Role Cleared", f"> **Item:** {(item or {}).get('name', 'Unknown')}"
        )

    @discord.ui.button(label="Delete Item", style=discord.ButtonStyle.danger, row=2)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        removed = remove_item_by_id(self.guild.id, self.item_id)
        await render(interaction, SectionManageView(self.guild, self.author, self.section_id))
        await log_shop_change(
            interaction, "Item Removed", f"> **Item:** {(removed or {}).get('name', 'Unknown')}"
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, SectionManageView(self.guild, self.author, self.section_id))


# --- Payment panel ---------------------------------------------------------
#
# `-payment manage` sets what each role earns for a shift of `-work`, and how long that
# role has to wait between shifts. It shares the shop panel's base view, so it behaves
# the same way: one owner, rebuilt from storage on every render.


def payment_table(guild: discord.Guild) -> str:
    entries = sorted(list_payments(guild.id), key=lambda entry: -int(entry["amount"]))
    if not entries:
        return "> No roles are paid for working yet."
    return "\n".join(
        f"> <@&{entry['role_id']}> — {money(entry['amount'])} every "
        f"`{duration_text(entry.get('cooldown') or DEFAULT_WORK_COOLDOWN)}`"
        for entry in entries
    )


class PaymentAmountModal(discord.ui.Modal, title="Set Work Pay"):
    amount = discord.ui.TextInput(label="Pay per shift", max_length=12, placeholder="250")
    cooldown = discord.ui.TextInput(
        label="Wait between shifts",
        max_length=12,
        default="1h",
        placeholder="30m, 2h, 1d, or a number of hours",
    )

    def __init__(self, parent: "PaymentManageView", role_ids: list[int], current: Optional[dict] = None):
        super().__init__()
        self.parent = parent
        self.role_ids = role_ids
        if current is not None:
            self.amount.default = str(int(current["amount"]))
            self.cooldown.default = duration_text(current.get("cooldown") or DEFAULT_WORK_COOLDOWN)

    async def on_submit(self, interaction: discord.Interaction):
        raw = self.amount.value.strip()
        if not raw.isdigit() or not 0 < int(raw) <= MAX_AMOUNT:
            await interaction.response.send_message(
                embed=error_embed("Invalid Amount", f"> Pay between `1` and `{MAX_AMOUNT:,}`."),
                ephemeral=True,
            )
            return

        cooldown = parse_duration(self.cooldown.value)
        if cooldown is None:
            await interaction.response.send_message(
                embed=error_embed(
                    "Invalid Wait",
                    "> Use something like `30m`, `2h` or `1d`, up to 30 days.",
                ),
                ephemeral=True,
            )
            return

        for role_id in self.role_ids:
            set_payment(interaction.guild_id, role_id, int(raw), cooldown)

        view = PaymentManageView(self.parent.guild, self.parent.author)
        await render(interaction, view)
        await log_shop_change(
            interaction,
            "Work Pay Set",
            f"> **Roles:** {', '.join(f'<@&{role_id}>' for role_id in self.role_ids)}\n"
            f"> **Pay:** {money(int(raw))} every `{duration_text(cooldown)}`",
        )


class PaymentManageView(BaseShopView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        entries = sorted(list_payments(guild.id), key=lambda entry: -int(entry["amount"]))
        self._select = None
        if entries:
            options = [
                discord.SelectOption(
                    label=(
                        guild.get_role(int(entry["role_id"])).name
                        if guild.get_role(int(entry["role_id"]))
                        else f"Deleted role {entry['role_id']}"
                    )[:100],
                    value=str(entry["role_id"]),
                    description=f"{CURRENCY}{int(entry['amount']):,} every "
                    f"{duration_text(entry.get('cooldown') or DEFAULT_WORK_COOLDOWN)}"[:100],
                )
                for entry in entries[:25]
            ]
            self._select = discord.ui.Select(placeholder="Edit a paid role...", options=options, row=0)
            self._select.callback = self._pick
            self.add_item(self._select)

    async def _pick(self, interaction: discord.Interaction):
        await render(interaction, PaymentEditView(self.guild, self.author, int(self._select.values[0])))

    def get_embed(self) -> discord.Embed:
        return info_embed(
            "Work Pay",
            embed_description(
                payment_table(self.guild),
                "> Pick roles below to set what they earn from `-work`. Somebody holding "
                "two paid roles works the better paying of the two.",
            ),
        )

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Set the pay for roles...",
        min_values=1,
        max_values=10,
        row=1,
    )
    async def role_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        await interaction.response.send_modal(
            PaymentAmountModal(self, [role.id for role in select.values])
        )

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=2)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, PaymentManageView(self.guild, self.author))


class PaymentEditView(BaseShopView):
    def __init__(self, guild, author, role_id: int):
        super().__init__(guild, author)
        self.role_id = role_id

    @property
    def entry(self) -> Optional[dict]:
        return next(
            (e for e in list_payments(self.guild.id) if int(e["role_id"]) == self.role_id), None
        )

    def get_embed(self) -> discord.Embed:
        entry = self.entry
        if entry is None:
            return error_embed("Not Paid", "> That role is no longer paid for working.")
        role = self.guild.get_role(self.role_id)
        holders = len([m for m in role.members if not m.bot]) if role else 0
        return info_embed(
            "Work Pay — Role",
            (
                f"> **Role:** {role.mention if role else f'`Deleted role ({self.role_id})`'}\n"
                f"> **Pay Per Shift:** {money(entry['amount'])}\n"
                f"> **Wait Between Shifts:** `{duration_text(entry.get('cooldown') or DEFAULT_WORK_COOLDOWN)}`\n"
                f"> **Members:** `{holders}`"
            ),
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary, row=0)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        entry = self.entry
        if entry is None:
            await render(interaction, PaymentManageView(self.guild, self.author))
            return
        await interaction.response.send_modal(
            PaymentAmountModal(PaymentManageView(self.guild, self.author), [self.role_id], entry)
        )

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger, row=0)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        remove_payment(self.guild.id, self.role_id)
        await render(interaction, PaymentManageView(self.guild, self.author))
        await log_shop_change(interaction, "Work Pay Removed", f"> **Role:** <@&{self.role_id}>")

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=1)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, PaymentManageView(self.guild, self.author))


# --- Cog -------------------------------------------------------------------


class Economy(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.bot.add_dynamic_items(ShopSectionSelect)
        self.income_loop.start()

    async def cog_unload(self):
        self.bot.remove_dynamic_items(ShopSectionSelect)
        self.income_loop.cancel()

    # --- balances ---

    @commands.group(
        name="balance",
        aliases=["bal"],
        invoke_without_command=True,
        help="Show a balance. Try -balance lb for the leaderboard.",
    )
    @commands.guild_only()
    async def balance(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        member = member or ctx.author
        rows = leaderboard(ctx.guild.id, limit=None)
        place = next(
            (index for index, (user_id, _) in enumerate(rows, start=1) if user_id == member.id), None
        )
        embed = info_embed(
            "Balance",
            f"> **User:** {member.mention}\n"
            f"> **Balance:** {money(get_balance(ctx.guild.id, member.id))}"
            + (f"\n> **Rank:** `#{place}` of `{len(rows)}`" if place else ""),
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @balance.command(
        name="lb",
        aliases=["leaderboard", "top"],
        help="Everybody on the server, richest first.",
    )
    @commands.guild_only()
    async def balance_leaderboard(self, ctx: commands.Context):
        await self._send_leaderboard(ctx)

    @commands.command(name="leaderboard", aliases=["rich"], help="Show the richest members.")
    @commands.guild_only()
    async def leaderboard_command(self, ctx: commands.Context):
        await self._send_leaderboard(ctx)

    async def _send_leaderboard(self, ctx: commands.Context) -> None:
        """Every balance on the server, richest first, ten to a page."""
        rows = leaderboard(ctx.guild.id, limit=None)
        if not rows:
            await ctx.send(embed=info_embed("Leaderboard", "> Nobody has any money yet."))
            return

        total = sum(amount for _, amount in rows)
        pages = []
        for start in range(0, len(rows), LEADERBOARD_PAGE_SIZE):
            chunk = rows[start : start + LEADERBOARD_PAGE_SIZE]
            lines = [
                f"> `{start + offset}.` <@{user_id}> — {money(amount)}"
                for offset, (user_id, amount) in enumerate(chunk, start=1)
            ]
            pages.append(
                info_embed(
                    "Balance Leaderboard",
                    embed_description(
                        "\n".join(lines),
                        f"> **Members:** `{len(rows)}`\n> **In Circulation:** {money(total)}",
                    ),
                )
            )

        if len(pages) == 1:
            await ctx.send(embed=pages[0], allowed_mentions=NO_MENTIONS)
            return

        view = PaginatorView(pages, ctx.author)
        view.message = await ctx.send(embed=pages[0], view=view, allowed_mentions=NO_MENTIONS)

    async def _require_money_permission(self, ctx: commands.Context) -> bool:
        if can_manage_money(ctx.author):
            return True
        await ctx.send(
            embed=error_embed(
                "Not Permitted",
                "> Only the Office of The Chief can hand out or take away money.",
            ),
            ephemeral=True,
        )
        return False

    @commands.command(name="payout", help="Give a member money: -payout @user 500")
    @commands.guild_only()
    async def payout(
        self,
        ctx: commands.Context,
        member: discord.Member,
        amount: int,
        *,
        reason: Optional[str] = None,
    ):
        if not await self._require_money_permission(ctx):
            return
        if not 0 < amount <= MAX_AMOUNT:
            await ctx.send(
                embed=error_embed("Invalid Amount", f"> Pay between `1` and `{MAX_AMOUNT:,}`."),
                ephemeral=True,
            )
            return

        new_total = adjust_balance(ctx.guild.id, member.id, amount)
        embed = success_embed(
            "Payout",
            f"> **Member:** {member.mention}\n"
            f"> **Paid:** {money(amount)}\n"
            f"> **New Balance:** {money(new_total)}\n"
            f"> **By:** {ctx.author.mention}"
            + (f"\n> **Reason:** {reason}" if reason else ""),
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @commands.command(name="tax", help="Take money off a member: -tax @user 500")
    @commands.guild_only()
    async def tax(
        self,
        ctx: commands.Context,
        member: discord.Member,
        amount: int,
        *,
        reason: Optional[str] = None,
    ):
        if not await self._require_money_permission(ctx):
            return
        if not 0 < amount <= MAX_AMOUNT:
            await ctx.send(
                embed=error_embed("Invalid Amount", f"> Tax between `1` and `{MAX_AMOUNT:,}`."),
                ephemeral=True,
            )
            return

        before = get_balance(ctx.guild.id, member.id)
        new_total = adjust_balance(ctx.guild.id, member.id, -amount)
        embed = success_embed(
            "Tax",
            f"> **Member:** {member.mention}\n"
            f"> **Taken:** {money(min(amount, before))}\n"
            f"> **New Balance:** {money(new_total)}\n"
            f"> **By:** {ctx.author.mention}"
            + (f"\n> **Reason:** {reason}" if reason else ""),
        )
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    @commands.group(
        name="reset",
        invoke_without_command=True,
        help="Reset economy figures. Try -reset money.",
    )
    @commands.guild_only()
    async def reset(self, ctx: commands.Context):
        await ctx.send(
            embed=info_embed("Reset", "> Wipe every balance on the server with `-reset money`."),
        )

    @reset.command(name="money", aliases=["balances", "economy"], help="Set everybody's balance to zero.")
    @commands.guild_only()
    async def reset_money(self, ctx: commands.Context):
        if not await self._require_money_permission(ctx):
            return

        rows = leaderboard(ctx.guild.id, limit=None)
        confirm = ConfirmView(ctx.author)
        confirm.message = await ctx.send(
            embed=warning_embed(
                "Reset Every Balance",
                embed_description(
                    f"> This sets all `{len(rows)}` balance(s) on the server to {money(0)}.",
                    "> Purchases, shop stock and pay rates are left alone. This cannot be undone.",
                ),
            ),
            view=confirm,
        )
        await confirm.wait()
        if not confirm.value:
            await ctx.send(embed=info_embed("Cancelled", "> No balances were changed."))
            return

        reset = reset_balances(ctx.guild.id)
        await ctx.send(
            embed=success_embed(
                "Balances Reset",
                f"> `{reset}` balance(s) are now {money(0)}.\n"
                f"> **By:** {ctx.author.mention}",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(
        name="payraise",
        aliases=["raise"],
        help="Give one member a personal pay raise: -payraise @user 12.5",
    )
    @commands.guild_only()
    async def payraise(self, ctx: commands.Context, member: discord.Member, percent: float):
        if not await self._require_money_permission(ctx):
            return
        if not MIN_RAISE <= percent <= MAX_RAISE:
            await ctx.send(
                embed=error_embed(
                    "Invalid Raise",
                    f"> A raise is between `{MIN_RAISE}%` and `{MAX_RAISE}%`.\n"
                    "> Take a raise away with `-removeraise @user`.",
                ),
                ephemeral=True,
            )
            return

        previous = get_raise(ctx.guild.id, member.id)
        set_raise(ctx.guild.id, member.id, percent)
        await ctx.send(
            embed=success_embed(
                "Pay Raise Given",
                embed_description(
                    f"> **Member:** {member.mention} {user_tag(member)}\n"
                    f"> **Raise:** `+{percent:.2f}%`"
                    + (f"\n> **Previously:** `+{previous:.2f}%`" if previous else "")
                    + f"\n> **By:** {ctx.author.mention}",
                    "> This raise is theirs alone. It is added to what they earn from "
                    "`-work`, their role income, `-crime` and `-rob`.",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(name="payraises", help="Everybody who is on a personal pay raise.")
    @commands.guild_only()
    async def payraises(self, ctx: commands.Context):
        raises = list_raises(ctx.guild.id)
        if not raises:
            await ctx.send(embed=info_embed("Pay Raises", "> Nobody is on a personal pay raise."))
            return
        lines = [
            f"> <@{user_id}> — `+{percent:.2f}%`"
            for user_id, percent in sorted(raises.items(), key=lambda row: -row[1])
        ]
        await ctx.send(embed=info_embed("Pay Raises", "\n".join(lines)), allowed_mentions=NO_MENTIONS)

    @commands.command(name="removeraise", aliases=["unraise"], help="Take somebody's pay raise away.")
    @commands.guild_only()
    async def removeraise(self, ctx: commands.Context, member: discord.Member):
        if not await self._require_money_permission(ctx):
            return
        previous = get_raise(ctx.guild.id, member.id)
        if not previous:
            await ctx.send(
                embed=error_embed("No Raise", f"> {member.mention} is not on a pay raise."),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return
        set_raise(ctx.guild.id, member.id, 0)
        await ctx.send(
            embed=success_embed(
                "Pay Raise Removed",
                f"> **Member:** {member.mention}\n"
                f"> **Was:** `+{previous:.2f}%`\n"
                f"> **By:** {ctx.author.mention}",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    # --- buying ---

    @commands.command(name="buy", help="Buy something from the shop: -buy <item name or ID>")
    @commands.guild_only()
    async def buy(self, ctx: commands.Context, *, item_name: str):
        item, _section = resolve_item(ctx.guild.id, item_name)
        if item is None or not is_listed(item):
            await ctx.send(
                embed=error_embed(
                    "Unknown Item",
                    f"> Nothing in the shop is called `{item_name.strip()[:80]}`. Run `-shop` to browse.",
                ),
                ephemeral=True,
            )
            return

        _bought, embed = await purchase_item(ctx.guild, ctx.author, item["id"])
        await ctx.send(embed=embed, allowed_mentions=NO_MENTIONS)

    # --- work ---

    @commands.command(name="work", help="Work a shift and claim what your rank earns.")
    @commands.guild_only()
    async def work(self, ctx: commands.Context):
        entry = payment_for(ctx.author)
        if entry is None:
            await ctx.send(
                embed=error_embed(
                    "No Pay Rate",
                    "> None of your roles earn a wage. An administrator can set one with "
                    "`-payment manage`.",
                ),
                ephemeral=True,
            )
            return

        cooldown = int(entry.get("cooldown") or DEFAULT_WORK_COOLDOWN)
        last = last_worked(ctx.guild.id, ctx.author.id)
        now = int(time.time())
        if last and now - last < cooldown:
            await ctx.send(
                embed=error_embed(
                    "Still On Break",
                    f"> You can work again <t:{last + cooldown}:R>.",
                ),
                ephemeral=True,
            )
            return

        amount, bonus = with_raise(ctx.guild.id, ctx.author.id, int(entry["amount"]))
        mark_worked(ctx.guild.id, ctx.author.id, now)
        new_total = adjust_balance(ctx.guild.id, ctx.author.id, amount)
        await ctx.send(
            embed=success_embed(
                "Shift Complete",
                f"> **Earned:** {money(amount)}\n"
                + (
                    f"> **Pay Raise:** `+{get_raise(ctx.guild.id, ctx.author.id):.2f}%` "
                    f"({money(bonus)})\n"
                    if bonus
                    else ""
                )
                + f"> **Rank:** <@&{entry['role_id']}>\n"
                f"> **Balance:** {money(new_total)}\n"
                f"> **Next Shift:** <t:{now + cooldown}:R>",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    # --- crime ---

    @commands.command(
        name="crime",
        aliases=["crimes"],
        help="Commit a crime for money. Half the time it goes wrong and costs you.",
    )
    @commands.guild_only()
    async def crime(self, ctx: commands.Context):
        await self._run_crime(ctx, CRIMES, "crime_claims", CRIME_COOLDOWN, "Crime")

    @commands.command(
        name="scavenge",
        aliases=["search", "hustle"],
        help="Turn something up for a smaller, safer payout. Still a coin flip.",
    )
    @commands.guild_only()
    async def scavenge(self, ctx: commands.Context):
        await self._run_crime(ctx, HUSTLES, "crime_claims", HUSTLE_COOLDOWN, "Hustle")

    async def _run_crime(
        self,
        ctx: commands.Context,
        jobs: tuple[tuple[str, str, str], ...],
        claim_bucket: str,
        cooldown: int,
        noun: str,
    ) -> None:
        """One coin flip: half the jobs pay, half of them cost."""
        now = int(time.time())
        last = last_claim(ctx.guild.id, claim_bucket, ctx.author.id)
        if last and now - last < cooldown:
            await ctx.send(
                embed=error_embed("Lay Low", f"> Things are still hot. Try again <t:{last + cooldown}:R>."),
                ephemeral=True,
            )
            return

        balance = get_balance(ctx.guild.id, ctx.author.id)
        name, success_text, failure_text = random.choice(jobs)
        mark_claim(ctx.guild.id, claim_bucket, ctx.author.id, now)

        # An even coin flip, exactly as asked: half of these end badly.
        if random.random() < 0.5:
            payout = random.randint(CRIME_MIN_PAYOUT, CRIME_MAX_PAYOUT)
            payout, bonus = with_raise(ctx.guild.id, ctx.author.id, payout)
            new_total = adjust_balance(ctx.guild.id, ctx.author.id, payout)
            await ctx.send(
                embed=success_embed(
                    f"{noun} — Got Away With It",
                    embed_description(
                        f"> {success_text}",
                        f"> **Job:** {name}\n"
                        f"> **Earned:** {money(payout)}"
                        + (f" (`+{get_raise(ctx.guild.id, ctx.author.id):.2f}%` raise)" if bonus else "")
                        + f"\n> **Balance:** {money(new_total)}\n"
                        f"> **Next {noun}:** <t:{now + cooldown}:R>",
                    ),
                ),
                allowed_mentions=NO_MENTIONS,
            )
            return

        # A fine is a share of what they are actually carrying, so somebody with nothing
        # cannot be driven into a hole and somebody rich has something to lose.
        fine = min(balance, max(CRIME_MIN_FINE, int(balance * random.uniform(0.05, 0.25))))
        new_total = adjust_balance(ctx.guild.id, ctx.author.id, -fine)
        await ctx.send(
            embed=error_embed(
                f"{noun} — Caught",
                embed_description(
                    f"> {failure_text}",
                    f"> **Job:** {name}\n"
                    f"> **Lost:** {money(fine)}\n"
                    f"> **Balance:** {money(new_total)}\n"
                    f"> **Next {noun}:** <t:{now + cooldown}:R>",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @commands.command(name="rob", aliases=["steal"], help="Try to rob another member: -rob @user")
    @commands.guild_only()
    async def rob(self, ctx: commands.Context, member: discord.Member):
        if member.id == ctx.author.id:
            await ctx.send(embed=error_embed("Invalid Target", "> You cannot rob yourself."), ephemeral=True)
            return
        if member.bot:
            await ctx.send(embed=error_embed("Invalid Target", "> Bots carry no money."), ephemeral=True)
            return
        if is_rob_immune(member):
            await ctx.send(
                embed=error_embed(
                    "Bad Idea",
                    f"> {member.mention} cannot be robbed. Pick somebody else.",
                ),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        now = int(time.time())
        last = last_claim(ctx.guild.id, "rob_claims", ctx.author.id)
        if last and now - last < ROB_COOLDOWN:
            await ctx.send(
                embed=error_embed("Too Soon", f"> You can try another robbery <t:{last + ROB_COOLDOWN}:R>."),
                ephemeral=True,
            )
            return

        target_balance = get_balance(ctx.guild.id, member.id)
        if target_balance < ROB_MIN_TARGET_BALANCE:
            await ctx.send(
                embed=error_embed(
                    "Not Worth It",
                    f"> {member.mention} is carrying less than {money(ROB_MIN_TARGET_BALANCE)}.",
                ),
                allowed_mentions=NO_MENTIONS,
                ephemeral=True,
            )
            return

        own_balance = get_balance(ctx.guild.id, ctx.author.id)
        if own_balance < ROB_MIN_OWN_BALANCE:
            await ctx.send(
                embed=error_embed(
                    "Nothing To Lose",
                    f"> You need at least {money(ROB_MIN_OWN_BALANCE)} of your own before you can "
                    "risk a robbery.",
                ),
                ephemeral=True,
            )
            return

        mark_claim(ctx.guild.id, "rob_claims", ctx.author.id, now)

        if random.random() < 0.5:
            taken = max(1, int(target_balance * random.uniform(0.05, 0.20)))
            taken, bonus = with_raise(ctx.guild.id, ctx.author.id, taken)
            taken = min(taken, target_balance)
            adjust_balance(ctx.guild.id, member.id, -taken)
            new_total = adjust_balance(ctx.guild.id, ctx.author.id, taken)
            await ctx.send(
                embed=success_embed(
                    "Robbery Successful",
                    f"> You took {money(taken)} off {member.mention} and disappeared into the night."
                    + (f"\n> **Raise Applied:** `+{get_raise(ctx.guild.id, ctx.author.id):.2f}%`" if bonus else "")
                    + f"\n> **Balance:** {money(new_total)}\n"
                    f"> **Next Robbery:** <t:{now + ROB_COOLDOWN}:R>",
                ),
                allowed_mentions=NO_MENTIONS,
            )
            return

        # Failed robberies pay the victim, so being robbed at is not purely a downside.
        fine = min(own_balance, max(CRIME_MIN_FINE, int(own_balance * random.uniform(0.05, 0.20))))
        new_total = adjust_balance(ctx.guild.id, ctx.author.id, -fine)
        adjust_balance(ctx.guild.id, member.id, fine)
        await ctx.send(
            embed=error_embed(
                "Robbery Failed",
                f"> {member.mention} saw you coming. You dropped {money(fine)} getting away, and "
                "they picked it up.\n"
                f"> **Balance:** {money(new_total)}\n"
                f"> **Next Robbery:** <t:{now + ROB_COOLDOWN}:R>",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    # --- shop management ---

    # A hybrid group so `/shop manage` exists as a slash command. The rest of the
    # subcommands stay prefix-only — they are the same job the panel does, and slash
    # slots are scarce.
    @commands.hybrid_group(name="shop", description="Browse the shop.", invoke_without_command=True)
    @commands.guild_only()
    async def shop(self, ctx: commands.Context):
        """`-shop` on its own posts the shop panel."""
        await ctx.send(
            embed=shop_embed(ctx.guild),
            view=shop_view(ctx.guild.id),
            allowed_mentions=NO_MENTIONS,
        )

    async def _require_shop_permission(self, ctx: commands.Context) -> bool:
        if can_manage_shop(ctx.author):
            return True
        await ctx.send(
            embed=error_embed(
                "Not Permitted",
                f"> Only <@&{SHOP_MANAGER_ROLE_ID}> can change the shop.",
            ),
            allowed_mentions=NO_MENTIONS,
            ephemeral=True,
        )
        return False

    # No `default_permissions` here: Discord only honours those on a top-level command,
    # and the shop manager role is the gate either way.
    @shop.command(name="manage", description="Manage shop sections, items, prices and stock.")
    async def shop_manage(self, ctx: commands.Context):
        if not await self._require_shop_permission(ctx):
            return
        view = ShopManageView(ctx.guild, ctx.author)
        await ctx.send(embed=view.get_embed(), view=view, ephemeral=True)

    @shop.command(name="addsection", help="Add a shop section.", with_app_command=False)
    async def shop_addsection(
        self,
        ctx: commands.Context,
        name: str,
        emoji: Optional[str] = None,
        *,
        description: Optional[str] = None,
    ):
        if not await self._require_shop_permission(ctx):
            return
        if find_section(ctx.guild.id, name) is not None:
            await ctx.send(embed=error_embed("Already Exists", f"> A section called **{name}** already exists."), ephemeral=True)
            return
        section = add_section(ctx.guild.id, name, description or "", emoji)
        if section is None:
            await ctx.send(embed=error_embed("Too Many Sections", f"> The shop holds at most {MAX_SECTIONS} sections."), ephemeral=True)
            return
        await ctx.send(embed=success_embed("Section Added", f"> **{section['name']}** is now in the shop."))

    @shop.command(name="removesection", help="Remove a shop section and everything in it.", with_app_command=False)
    async def shop_removesection(self, ctx: commands.Context, *, name: str):
        if not await self._require_shop_permission(ctx):
            return
        removed = remove_section(ctx.guild.id, name)
        if removed is None:
            await ctx.send(embed=error_embed("Unknown Section", f"> No section called **{name}**."), ephemeral=True)
            return
        await ctx.send(
            embed=success_embed(
                "Section Removed",
                f"> **{removed['name']}** and its `{len(removed.get('items', []))}` item(s) are gone.",
            )
        )

    @shop.command(
        name="additem",
        help='Add an item: -shop additem "Roles" "Custom Role" 5000 [@role] [stock] [description]',
        with_app_command=False,
    )
    async def shop_additem(
        self,
        ctx: commands.Context,
        section: str,
        name: str,
        price: int,
        role: Optional[discord.Role] = None,
        stock: int = -1,
        *,
        description: Optional[str] = None,
    ):
        if not await self._require_shop_permission(ctx):
            return
        if not 0 <= price <= MAX_AMOUNT:
            await ctx.send(embed=error_embed("Invalid Price", f"> Price between `0` and `{MAX_AMOUNT:,}`."), ephemeral=True)
            return

        item, message = add_item(
            ctx.guild.id, section, name, price, description or "", role.id if role else None, stock
        )
        if item is None:
            await ctx.send(embed=error_embed("Could Not Add Item", f"> {message}"), ephemeral=True)
            return

        await ctx.send(
            embed=success_embed(
                "Item Added",
                f"> **{item['name']}** — {money(item['price'])}\n"
                f"> **Section:** {section}\n"
                f"> **Stock:** `{'Unlimited' if item['stock'] < 0 else item['stock']}`"
                + (f"\n> **Role:** {role.mention}" if role else ""),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @shop.command(name="removeitem", help="Remove an item from the shop.", with_app_command=False)
    async def shop_removeitem(self, ctx: commands.Context, *, name: str):
        if not await self._require_shop_permission(ctx):
            return
        removed = remove_item(ctx.guild.id, name)
        if removed is None:
            await ctx.send(embed=error_embed("Unknown Item", f"> No item called **{name}**."), ephemeral=True)
            return
        await ctx.send(embed=success_embed("Item Removed", f"> **{removed['name']}** is no longer for sale."))

    @shop.command(name="setprice", help="Change an item's price: -shop setprice 5000 Custom Role", with_app_command=False)
    async def shop_setprice(self, ctx: commands.Context, price: int, *, name: str):
        if not await self._require_shop_permission(ctx):
            return
        if not 0 <= price <= MAX_AMOUNT:
            await ctx.send(embed=error_embed("Invalid Price", f"> Price between `0` and `{MAX_AMOUNT:,}`."), ephemeral=True)
            return
        item = set_price(ctx.guild.id, name, price)
        if item is None:
            await ctx.send(embed=error_embed("Unknown Item", f"> No item called **{name}**."), ephemeral=True)
            return
        await ctx.send(embed=success_embed("Price Updated", f"> **{item['name']}** now costs {money(price)}."))

    @commands.command(
        name="restock",
        help="Put more of an item back on the shelf: -restock 10 Custom Role",
    )
    @commands.guild_only()
    async def restock(self, ctx: commands.Context, amount: int, *, name: str):
        await self._change_stock(ctx, amount, name, adding=True)

    @commands.command(
        name="removestock",
        aliases=["unstock", "destock"],
        help="Take some of an item back off the shelf: -removestock 5 Custom Role",
    )
    @commands.guild_only()
    async def removestock(self, ctx: commands.Context, amount: int, *, name: str):
        await self._change_stock(ctx, amount, name, adding=False)

    async def _change_stock(
        self, ctx: commands.Context, amount: int, name: str, *, adding: bool
    ) -> None:
        if not await self._require_shop_permission(ctx):
            return
        if not 0 < amount <= MAX_AMOUNT:
            await ctx.send(
                embed=error_embed("Invalid Amount", f"> Move between `1` and `{MAX_AMOUNT:,}` units."),
                ephemeral=True,
            )
            return

        item, section = resolve_item(ctx.guild.id, name)
        if item is None:
            await ctx.send(
                embed=error_embed("Unknown Item", f"> Nothing in the shop is called `{name.strip()[:80]}`."),
                ephemeral=True,
            )
            return

        item, before = change_stock(ctx.guild.id, item["id"], amount if adding else -amount)
        if before is None:
            await ctx.send(embed=error_embed("Unknown Item", "> That item no longer exists."), ephemeral=True)
            return
        if before < 0:
            await ctx.send(
                embed=error_embed(
                    "Unlimited Stock",
                    f"> **{item['name']}** has unlimited stock, so there is nothing to move.\n"
                    "> Give it a fixed amount from `-shop manage` first.",
                ),
                ephemeral=True,
            )
            return

        after = int(item.get("stock", 0))
        action = "Restocked" if adding else "Stock Removed"
        await ctx.send(
            embed=success_embed(
                action,
                f"> **Item:** {item['name']} (`{item['id']}`)\n"
                f"> **Section:** {(section or {}).get('name', 'Unknown')}\n"
                f"> **Was:** `{before}`\n"
                f"> **Now:** `{after}`",
            ),
            allowed_mentions=NO_MENTIONS,
        )
        await log_shop_action(
            ctx.guild,
            ctx.author,
            action,
            f"> **Item:** {item['name']}\n"
            f"> **Change:** `{'+' if adding else '-'}{amount}`\n"
            f"> **Stock:** `{before}` → `{after}`",
        )

    @shop.command(name="list", help="List every section and item.", with_app_command=False)
    async def shop_list(self, ctx: commands.Context):
        sections = list_sections(ctx.guild.id)
        if not sections:
            await ctx.send(embed=info_embed("Shop", "> The shop is empty."), ephemeral=True)
            return
        blocks = []
        for section in sections:
            items = section.get("items", [])
            listing = "\n".join(
                f"> • **{item['name']}** (`{item['id']}`) — {money(item['price'])} • "
                f"`{'Sold out' if int(item.get('stock', -1)) == 0 else stock_text(item)}`"
                for item in items
            ) or "> • Empty"
            blocks.append(f"> **{section['name']}** (`{section['id']}`)\n{listing}")
        await ctx.send(embed=info_embed("Shop", "\n\n".join(blocks)), ephemeral=True)

    # --- work pay ---

    @commands.group(
        name="payment",
        aliases=["payments"],
        invoke_without_command=True,
        help="What each role earns from -work. Try -payment manage.",
    )
    @commands.guild_only()
    async def payment(self, ctx: commands.Context):
        await ctx.send(
            embed=info_embed(
                "Work Pay",
                embed_description(
                    payment_table(ctx.guild),
                    "> Change these with `-payment manage`.",
                ),
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @payment.command(name="manage", help="Set what each role earns for working a shift.")
    @commands.guild_only()
    async def payment_manage(self, ctx: commands.Context):
        if not await self._require_money_permission(ctx):
            return
        view = PaymentManageView(ctx.guild, ctx.author)
        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=NO_MENTIONS)

    # --- role income ---

    @commands.group(name="income", help="Role payroll.", invoke_without_command=True)
    @commands.guild_only()
    async def income(self, ctx: commands.Context):
        await self.income_list(ctx)

    @income.command(name="set", help="Pay a role an income: -income set @role 500 daily")
    async def income_set(self, ctx: commands.Context, role: discord.Role, amount: int, interval: str = "daily"):
        if not await self._require_money_permission(ctx):
            return
        interval = interval.strip().lower()
        if interval not in INCOME_PERIODS:
            await ctx.send(
                embed=error_embed("Invalid Interval", "> Pick one of `daily`, `weekly` or `monthly`."),
                ephemeral=True,
            )
            return
        if not 0 < amount <= MAX_AMOUNT:
            await ctx.send(embed=error_embed("Invalid Amount", f"> Between `1` and `{MAX_AMOUNT:,}`."), ephemeral=True)
            return

        set_income(ctx.guild.id, role.id, amount, interval)
        await ctx.send(
            embed=success_embed(
                "Income Set",
                f"> {role.mention} now earns {money(amount)} **{interval}**.",
            ),
            allowed_mentions=NO_MENTIONS,
        )

    @income.command(name="remove", help="Stop paying a role.")
    async def income_remove(self, ctx: commands.Context, role: discord.Role):
        if not await self._require_money_permission(ctx):
            return
        if not remove_income(ctx.guild.id, role.id):
            await ctx.send(embed=error_embed("Not On Payroll", f"> {role.mention} has no income set."), ephemeral=True, allowed_mentions=NO_MENTIONS)
            return
        await ctx.send(embed=success_embed("Income Removed", f"> {role.mention} no longer earns an income."), allowed_mentions=NO_MENTIONS)

    @income.command(name="list", help="Show every role on the payroll.")
    async def income_list(self, ctx: commands.Context):
        entries = list_income(ctx.guild.id)
        if not entries:
            await ctx.send(embed=info_embed("Payroll", "> No roles earn an income yet. Set one with `-income set @role 500 daily`."))
            return
        lines = [
            f"> <@&{entry['role_id']}> — {money(entry['amount'])} **{entry['interval']}**"
            for entry in entries
        ]
        await ctx.send(embed=info_embed("Payroll", "\n".join(lines)), allowed_mentions=NO_MENTIONS)

    @tasks.loop(minutes=30)
    async def income_loop(self):
        """Pay everybody whose last payout for a role is a full period old."""
        now = int(time.time())
        for guild in self.bot.guilds:
            entries = list_income(guild.id)
            if not entries:
                continue

            data = _read_state()
            bucket = _guild_bucket(data, guild.id)
            paid_state = bucket["income_paid"]
            changed = False

            for entry in entries:
                role = guild.get_role(int(entry["role_id"]))
                period = INCOME_PERIODS.get(entry.get("interval", "daily"))
                if role is None or not period:
                    continue
                for member in role.members:
                    if member.bot:
                        continue
                    key = f"{entry['role_id']}:{member.id}"
                    last = int(paid_state.get(key, 0))
                    if last and now - last < period:
                        continue
                    paid_state[key] = now
                    changed = True
                    if not last:
                        # First time we have seen them: start the clock, pay next round.
                        continue
                    percent = float(bucket["raises"].get(str(member.id), 0.0))
                    payment = int(entry["amount"])
                    payment += int(payment * percent / 100)
                    current = int(bucket["balances"].get(str(member.id), 0))
                    bucket["balances"][str(member.id)] = current + payment

            if changed:
                _write_state(data)

    @income_loop.before_loop
    async def before_income_loop(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(Economy(bot))
