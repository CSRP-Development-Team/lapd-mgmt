"""The document register: who is allowed to edit what.

`-document log` prints the register — every document the department keeps, and the name,
email and Discord ID of everybody with access to it. Nothing in it is hard-coded: the
documents, the people on them and what each person is allowed to do are all managed from
`-document manage`, the same way ticket panels and application forms are.

    -document log                    every document and everybody on it
    -document log Roster             one document
    -document manage                 the panel: add documents, add people, edit access
    -document post #channel          post the register as plain messages

Who may change the register is set under `-settings` → Permissions → Document Register;
server managers and bot administrators can always change it.
"""

import json
import logging
import re
import secrets
import time
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON, PaginatorView,
    embed_description, error_embed, info_embed, success_embed, warning_embed,
)
from cogs.settings import member_has_permission
from config import is_bot_admin

DOCUMENTS_FILE = Path(__file__).resolve().parent.parent / "documents.json"

NO_MENTIONS = discord.AllowedMentions.none()

MAX_DOCUMENTS = 50
MAX_PEOPLE_PER_DOCUMENT = 200
MESSAGE_LIMIT = 1900
PAGE_SIZE = 8

# What somebody is allowed to do with a document. The register is about who can edit
# what, so "Editor" is the default, but the field is free text — a department that wants
# "Owner" or "Read Only" can simply type it.
DEFAULT_ACCESS = "Editor"

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")


def parse_colour(value: Optional[str]) -> Optional[int]:
    if not value:
        return None
    match = HEX_RE.match(value.strip())
    if match is None:
        return None
    digits = match.group(1)
    if len(digits) == 3:
        digits = "".join(char * 2 for char in digits)
    return int(digits, 16)


# --- Storage ---------------------------------------------------------------


def _read_state() -> dict:
    try:
        with open(DOCUMENTS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_state(data: dict) -> None:
    tmp = DOCUMENTS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(DOCUMENTS_FILE)


def _guild_bucket(data: dict, guild_id: int) -> dict:
    bucket = data.setdefault(str(guild_id), {})
    bucket.setdefault("documents", [])
    return bucket


def list_documents(guild_id: int) -> list[dict]:
    return _guild_bucket(_read_state(), guild_id)["documents"]


def find_document(guild_id: int, needle: str) -> Optional[dict]:
    """Look a document up by its short ID first, then by name."""
    wanted = (needle or "").strip().lower()
    documents = list_documents(guild_id)
    for document in documents:
        if document["id"] == needle.strip():
            return document
    for document in documents:
        if document["name"].strip().lower() == wanted:
            return document
    # A partial name is enough as long as it only matches one document.
    matches = [document for document in documents if wanted and wanted in document["name"].lower()]
    return matches[0] if len(matches) == 1 else None


def get_document(guild_id: int, document_id: str) -> Optional[dict]:
    return next((d for d in list_documents(guild_id) if d["id"] == document_id), None)


def add_document(guild_id: int, **fields) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    if len(bucket["documents"]) >= MAX_DOCUMENTS:
        return None
    document = {
        "id": secrets.token_hex(4),
        "name": (fields.get("name") or "Untitled")[:100],
        "description": (fields.get("description") or "")[:500],
        "link": (fields.get("link") or "")[:400],
        "colour": fields.get("colour"),
        "people": [],
        "created_at": int(time.time()),
    }
    bucket["documents"].append(document)
    _write_state(data)
    return document


def update_document(guild_id: int, document_id: str, **changes) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    for document in bucket["documents"]:
        if document["id"] == document_id:
            document.update(changes)
            _write_state(data)
            return document
    return None


def remove_document(guild_id: int, document_id: str) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    for index, document in enumerate(bucket["documents"]):
        if document["id"] == document_id:
            removed = bucket["documents"].pop(index)
            _write_state(data)
            return removed
    return None


def add_person(guild_id: int, document_id: str, **fields) -> tuple[Optional[dict], str]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    document = next((d for d in bucket["documents"] if d["id"] == document_id), None)
    if document is None:
        return None, "That document no longer exists."
    people = document.setdefault("people", [])
    if len(people) >= MAX_PEOPLE_PER_DOCUMENT:
        return None, f"That document already lists {MAX_PEOPLE_PER_DOCUMENT} people."

    person = {
        "id": secrets.token_hex(3),
        "name": (fields.get("name") or "Unknown")[:100],
        "email": (fields.get("email") or "")[:150],
        "user_id": (fields.get("user_id") or "")[:25],
        "access": (fields.get("access") or DEFAULT_ACCESS)[:60],
        "note": (fields.get("note") or "")[:200],
        "added_at": int(time.time()),
    }
    people.append(person)
    _write_state(data)
    return person, "Added."


def update_person(guild_id: int, document_id: str, person_id: str, **changes) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    for document in bucket["documents"]:
        if document["id"] != document_id:
            continue
        for person in document.get("people", []):
            if person["id"] == person_id:
                person.update(changes)
                _write_state(data)
                return person
    return None


def remove_person(guild_id: int, document_id: str, person_id: str) -> Optional[dict]:
    data = _read_state()
    bucket = _guild_bucket(data, guild_id)
    for document in bucket["documents"]:
        if document["id"] != document_id:
            continue
        people = document.get("people", [])
        for index, person in enumerate(people):
            if person["id"] == person_id:
                removed = people.pop(index)
                _write_state(data)
                return removed
    return None


# --- Permissions -----------------------------------------------------------


def can_manage_documents(member: discord.Member) -> bool:
    if is_bot_admin(member):
        return True
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.manage_guild:
        return True
    return member_has_permission(member, role_keys=["documents"], user_keys=["documents"])


# --- Presentation ----------------------------------------------------------


def document_colour(document: dict) -> int:
    colour = document.get("colour")
    return int(colour) if colour else BLANK_COLOR


def person_line(person: dict) -> str:
    """One person as a single line: name, access, email, Discord ID."""
    parts = [f"**{person.get('name') or 'Unknown'}**"]
    if person.get("access"):
        parts.append(f"`{person['access']}`")
    if person.get("email"):
        parts.append(person["email"])
    if person.get("user_id"):
        parts.append(f"<@{person['user_id']}> (`{person['user_id']}`)")
    line = "> " + " • ".join(parts)
    if person.get("note"):
        line += f"\n> ↳ {person['note']}"
    return line


def document_embed(guild: discord.Guild, document: dict) -> discord.Embed:
    people = document.get("people", [])
    body = "\n".join(person_line(person) for person in people) or "> Nobody has access yet."

    header = []
    if document.get("description"):
        header.append(f"> {document['description']}")
    if document.get("link"):
        header.append(f"> **Document:** [Open]({document['link']})")
    header.append(f"> **People With Access:** `{len(people)}`")

    embed = discord.Embed(
        title=document["name"],
        description=embed_description("\n".join(header), body),
        color=document_colour(document),
    )
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else LAPD_ICON)
    embed.set_footer(text=f"Document ID: {document['id']}", icon_url=LAPD_ICON)
    return embed


def register_pages(guild: discord.Guild, documents: list[dict]) -> list[discord.Embed]:
    """The whole register, a page at a time, so a long one still fits in an embed."""
    pages: list[discord.Embed] = []
    for document in documents:
        people = document.get("people", [])
        chunks = [people[start : start + PAGE_SIZE] for start in range(0, len(people), PAGE_SIZE)] or [[]]
        for index, chunk in enumerate(chunks):
            body = "\n".join(person_line(person) for person in chunk) or "> Nobody has access yet."
            title = document["name"] if len(chunks) == 1 else f"{document['name']} ({index + 1}/{len(chunks)})"
            embed = discord.Embed(
                title=title,
                description=embed_description(
                    (f"> {document['description']}\n" if document.get("description") else "")
                    + (f"> **Document:** [Open]({document['link']})\n" if document.get("link") else "")
                    + f"> **People With Access:** `{len(people)}`",
                    body,
                ),
                color=document_colour(document),
            )
            embed.set_author(name=f"{guild.name} — Document Register", icon_url=guild.icon.url if guild.icon else LAPD_ICON)
            embed.set_footer(text=f"Document ID: {document['id']}", icon_url=LAPD_ICON)
            pages.append(embed)
    return pages


def register_lines(guild: discord.Guild, documents: list[dict]) -> list[str]:
    lines = [
        "# Document Register",
        "",
        f"Every document **{guild.name}** keeps, and who can edit it.",
        "",
    ]
    for document in documents:
        people = document.get("people", [])
        lines.append(f"## {document['name']}")
        if document.get("description"):
            lines.append(document["description"])
        if document.get("link"):
            lines.append(f"Document: {document['link']}")
        lines.append(f"Access: {len(people)} person(s)")
        for person in people:
            detail = [person.get("name") or "Unknown"]
            if person.get("access"):
                detail.append(person["access"])
            if person.get("email"):
                detail.append(person["email"])
            if person.get("user_id"):
                detail.append(str(person["user_id"]))
            lines.append("- " + " — ".join(detail))
        lines.append("")
    return lines


def chunk_lines(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    messages: list[str] = []
    current: list[str] = []
    length = 0
    for line in lines:
        addition = len(line) + 1
        if current and length + addition > limit:
            messages.append("\n".join(current))
            current, length = [line], addition
        else:
            current.append(line)
            length += addition
    if current:
        messages.append("\n".join(current))
    return messages


# --- Management panel ------------------------------------------------------


class BaseDocumentView(discord.ui.View):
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


async def render(interaction: discord.Interaction, view: BaseDocumentView) -> None:
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=view.get_embed(), view=view)
    else:
        await interaction.response.edit_message(embed=view.get_embed(), view=view)


class DocumentModal(discord.ui.Modal):
    name = discord.ui.TextInput(label="Document name", max_length=100, placeholder="LAPD Roster")
    description = discord.ui.TextInput(
        label="Description",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )
    link = discord.ui.TextInput(label="Link to the document", required=False, max_length=400)
    colour = discord.ui.TextInput(
        label="Colour", required=False, max_length=9, placeholder="#1a3d7c"
    )

    def __init__(self, parent: BaseDocumentView, document: Optional[dict] = None):
        super().__init__(title="Edit Document" if document else "Add Document")
        self.parent = parent
        self.document_id = (document or {}).get("id")
        if document:
            self.name.default = document["name"]
            self.description.default = document.get("description") or ""
            self.link.default = document.get("link") or ""
            existing = document.get("colour")
            self.colour.default = f"#{int(existing):06x}" if existing else ""

    async def on_submit(self, interaction: discord.Interaction):
        colour = None
        if self.colour.value.strip():
            colour = parse_colour(self.colour.value)
            if colour is None:
                await interaction.response.send_message(
                    embed=error_embed("Invalid Colour", "> Use a hex colour such as `#1a3d7c`."),
                    ephemeral=True,
                )
                return

        fields = {
            "name": self.name.value.strip(),
            "description": self.description.value.strip(),
            "link": self.link.value.strip(),
            "colour": colour,
        }

        if self.document_id:
            update_document(interaction.guild_id, self.document_id, **fields)
            await render(interaction, DocumentManageView(self.parent.guild, self.parent.author, self.document_id))
            return

        document = add_document(interaction.guild_id, **fields)
        if document is None:
            await interaction.response.send_message(
                embed=error_embed("Too Many Documents", f"> The register holds at most {MAX_DOCUMENTS} documents."),
                ephemeral=True,
            )
            return
        await render(interaction, DocumentManageView(self.parent.guild, self.parent.author, document["id"]))


class PersonModal(discord.ui.Modal):
    person_name = discord.ui.TextInput(label="Name", max_length=100, placeholder="Jane Doe")
    email = discord.ui.TextInput(label="Email", required=False, max_length=150, placeholder="jane.doe@lapd.gov")
    user_id = discord.ui.TextInput(
        label="Discord user ID", required=False, max_length=25, placeholder="1023342592001310751"
    )
    access = discord.ui.TextInput(
        label="Access", required=False, max_length=60, placeholder="Editor, Owner, Read Only..."
    )
    note = discord.ui.TextInput(label="Note", required=False, max_length=200)

    def __init__(self, parent: "DocumentManageView", person: Optional[dict] = None):
        super().__init__(title="Edit Access" if person else "Add Access")
        self.parent = parent
        self.person_id = (person or {}).get("id")
        if person:
            self.person_name.default = person.get("name") or ""
            self.email.default = person.get("email") or ""
            self.user_id.default = str(person.get("user_id") or "")
            self.access.default = person.get("access") or DEFAULT_ACCESS
            self.note.default = person.get("note") or ""
        else:
            self.access.default = DEFAULT_ACCESS

    async def on_submit(self, interaction: discord.Interaction):
        raw_id = self.user_id.value.strip().strip("<@!>")
        if raw_id and not raw_id.isdigit():
            await interaction.response.send_message(
                embed=error_embed("Invalid User ID", f"> `{raw_id[:40]}` is not a Discord user ID."),
                ephemeral=True,
            )
            return

        email = self.email.value.strip()
        if email and not EMAIL_RE.match(email):
            await interaction.response.send_message(
                embed=error_embed("Invalid Email", f"> `{email[:60]}` does not look like an email address."),
                ephemeral=True,
            )
            return

        fields = {
            "name": self.person_name.value.strip(),
            "email": email,
            "user_id": raw_id,
            "access": self.access.value.strip() or DEFAULT_ACCESS,
            "note": self.note.value.strip(),
        }

        if self.person_id:
            update_person(interaction.guild_id, self.parent.document_id, self.person_id, **fields)
            await render(interaction, PersonManageView(self.parent.guild, self.parent.author, self.parent.document_id, self.person_id))
            return

        person, message = add_person(interaction.guild_id, self.parent.document_id, **fields)
        if person is None:
            await interaction.response.send_message(
                embed=error_embed("Could Not Add", f"> {message}"), ephemeral=True
            )
            return
        await render(interaction, DocumentManageView(self.parent.guild, self.parent.author, self.parent.document_id))


class DocumentsHomeView(BaseDocumentView):
    def __init__(self, guild, author):
        super().__init__(guild, author)
        documents = list_documents(guild.id)
        self._select = None
        if documents:
            options = [
                discord.SelectOption(
                    label=document["name"][:100],
                    value=document["id"],
                    description=f"{len(document.get('people', []))} person(s) with access"[:100],
                )
                for document in documents[:25]
            ]
            self._select = discord.ui.Select(placeholder="Manage a document...", options=options)
            self._select.callback = self._pick
            self.add_item(self._select)

    async def _pick(self, interaction: discord.Interaction):
        await render(interaction, DocumentManageView(self.guild, self.author, self._select.values[0]))

    def get_embed(self) -> discord.Embed:
        documents = list_documents(self.guild.id)
        if documents:
            body = "\n".join(
                f"> **{document['name']}** (`{document['id']}`) — "
                f"`{len(document.get('people', []))}` person(s)"
                for document in documents
            )
        else:
            body = "> The register is empty. Add the first document below."

        return info_embed(
            "Document Register",
            embed_description(
                body,
                "> Pick a document to manage who can edit it, or add a new one.\n"
                "> `-document log` prints the whole register.",
            ),
        )

    @discord.ui.button(label="Add Document", style=discord.ButtonStyle.success, row=1)
    async def add_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(DocumentModal(self))

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, DocumentsHomeView(self.guild, self.author))


class DocumentManageView(BaseDocumentView):
    def __init__(self, guild, author, document_id: str):
        super().__init__(guild, author)
        self.document_id = document_id
        document = self.document
        self._select = None
        people = (document or {}).get("people", [])
        if people:
            options = [
                discord.SelectOption(
                    label=(person.get("name") or "Unknown")[:100],
                    value=person["id"],
                    description=(person.get("access") or DEFAULT_ACCESS)[:100],
                )
                for person in people[:25]
            ]
            self._select = discord.ui.Select(placeholder="Manage somebody's access...", options=options)
            self._select.callback = self._pick
            self.add_item(self._select)

    @property
    def document(self) -> Optional[dict]:
        return get_document(self.guild.id, self.document_id)

    async def _pick(self, interaction: discord.Interaction):
        await render(
            interaction,
            PersonManageView(self.guild, self.author, self.document_id, self._select.values[0]),
        )

    def get_embed(self) -> discord.Embed:
        document = self.document
        if document is None:
            return error_embed("Document Removed", "> This document no longer exists.")
        embed = document_embed(self.guild, document)
        if len(document.get("people", [])) > 25:
            embed.description = (embed.description or "") + (
                "\n\n> Only the first `25` people can be picked from the dropdown; "
                "`-document log` shows everybody."
            )
        return embed

    @discord.ui.button(label="Add Person", style=discord.ButtonStyle.success, row=1)
    async def add_person_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.document is None:
            await render(interaction, DocumentsHomeView(self.guild, self.author))
            return
        await interaction.response.send_modal(PersonModal(self))

    @discord.ui.button(label="Edit Document", style=discord.ButtonStyle.primary, row=1)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        document = self.document
        if document is None:
            await render(interaction, DocumentsHomeView(self.guild, self.author))
            return
        await interaction.response.send_modal(DocumentModal(self, document))

    @discord.ui.button(label="Delete Document", style=discord.ButtonStyle.danger, row=1)
    async def delete_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, ConfirmDeleteView(self.guild, self.author, self.document_id))

    @discord.ui.button(label="Post Here", style=discord.ButtonStyle.secondary, row=2)
    async def post_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        document = self.document
        if document is None:
            await render(interaction, DocumentsHomeView(self.guild, self.author))
            return
        await interaction.response.defer()
        try:
            await interaction.channel.send(
                embed=document_embed(self.guild, document), allowed_mentions=NO_MENTIONS
            )
        except (discord.Forbidden, discord.HTTPException):
            await interaction.followup.send(
                embed=error_embed("Could Not Post", "> I cannot send messages here."), ephemeral=True
            )
            return
        await interaction.followup.send(
            embed=success_embed("Posted", f"> **{document['name']}** has been posted here."),
            ephemeral=True,
        )

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary, row=2)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, DocumentsHomeView(self.guild, self.author))


class ConfirmDeleteView(BaseDocumentView):
    def __init__(self, guild, author, document_id: str):
        super().__init__(guild, author)
        self.document_id = document_id

    def get_embed(self) -> discord.Embed:
        document = get_document(self.guild.id, self.document_id)
        if document is None:
            return error_embed("Document Removed", "> This document no longer exists.")
        return warning_embed(
            "Delete Document",
            f"> Delete **{document['name']}** and the `{len(document.get('people', []))}` "
            "person(s) listed on it? This cannot be undone.",
        )

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        remove_document(self.guild.id, self.document_id)
        await render(interaction, DocumentsHomeView(self.guild, self.author))

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, DocumentManageView(self.guild, self.author, self.document_id))


class PersonManageView(BaseDocumentView):
    def __init__(self, guild, author, document_id: str, person_id: str):
        super().__init__(guild, author)
        self.document_id = document_id
        self.person_id = person_id

    @property
    def person(self) -> Optional[dict]:
        document = get_document(self.guild.id, self.document_id)
        if document is None:
            return None
        return next((p for p in document.get("people", []) if p["id"] == self.person_id), None)

    def get_embed(self) -> discord.Embed:
        person = self.person
        if person is None:
            return error_embed("Not Listed", "> That person is no longer on this document.")
        document = get_document(self.guild.id, self.document_id) or {}
        return info_embed(
            f"Access — {person.get('name') or 'Unknown'}",
            (
                f"> **Document:** {document.get('name', 'Unknown')}\n"
                f"> **Name:** {person.get('name') or '`Not set`'}\n"
                f"> **Email:** {person.get('email') or '`Not set`'}\n"
                f"> **Discord:** "
                + (f"<@{person['user_id']}> (`{person['user_id']}`)" if person.get("user_id") else "`Not set`")
                + f"\n> **Access:** `{person.get('access') or DEFAULT_ACCESS}`\n"
                f"> **Note:** {person.get('note') or '`None`'}\n"
                f"> **Added:** <t:{int(person.get('added_at') or 0)}:R>"
            ),
        )

    @discord.ui.button(label="Edit", style=discord.ButtonStyle.primary)
    async def edit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        person = self.person
        if person is None:
            await render(interaction, DocumentManageView(self.guild, self.author, self.document_id))
            return
        await interaction.response.send_modal(
            PersonModal(DocumentManageView(self.guild, self.author, self.document_id), person)
        )

    @discord.ui.button(label="Remove Access", style=discord.ButtonStyle.danger)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        remove_person(self.guild.id, self.document_id, self.person_id)
        await render(interaction, DocumentManageView(self.guild, self.author, self.document_id))

    @discord.ui.button(label="Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await render(interaction, DocumentManageView(self.guild, self.author, self.document_id))


# --- Cog -------------------------------------------------------------------


class Documents(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _deny(self, ctx: commands.Context) -> None:
        await ctx.send(
            embed=error_embed(
                "Not Permitted",
                "> You do not have permission to change the document register.\n"
                "> Set who can under `-settings` → Permissions → Document Register.",
            ),
            ephemeral=True,
        )

    @commands.group(
        name="document",
        aliases=["documents", "docs"],
        invoke_without_command=True,
        help="The document register. Try -document log.",
    )
    @commands.guild_only()
    async def document(self, ctx: commands.Context, *, name: Optional[str] = None):
        await self.document_log(ctx, name=name)

    @document.command(
        name="log",
        aliases=["list", "access"],
        help="Show every document and who can edit it: -document log [name]",
    )
    @commands.guild_only()
    async def document_log(self, ctx: commands.Context, *, name: Optional[str] = None):
        documents = list_documents(ctx.guild.id)
        if not documents:
            await ctx.send(
                embed=info_embed(
                    "Document Register",
                    embed_description(
                        "> No documents have been added yet.",
                        "> Add the first one with `-document manage`.",
                    ),
                )
            )
            return

        if name:
            document = find_document(ctx.guild.id, name)
            if document is None:
                known = ", ".join(f"`{d['name']}`" for d in documents[:10])
                await ctx.send(
                    embed=error_embed(
                        "Unknown Document",
                        embed_description(
                            f"> No document called **{name[:80]}**.",
                            f"> **Known:** {known}",
                        ),
                    ),
                    ephemeral=True,
                )
                return
            documents = [document]

        pages = register_pages(ctx.guild, documents)
        if len(pages) == 1:
            await ctx.send(embed=pages[0], allowed_mentions=NO_MENTIONS)
            return
        view = PaginatorView(pages, ctx.author)
        view.message = await ctx.send(embed=pages[0], view=view, allowed_mentions=NO_MENTIONS)

    @document.command(name="manage", aliases=["edit", "config"], help="Open the document register panel.")
    @commands.guild_only()
    async def document_manage(self, ctx: commands.Context, *, name: Optional[str] = None):
        if not can_manage_documents(ctx.author):
            await self._deny(ctx)
            return

        if name:
            document = find_document(ctx.guild.id, name)
            if document is None:
                await ctx.send(
                    embed=error_embed("Unknown Document", f"> No document called **{name[:80]}**."),
                    ephemeral=True,
                )
                return
            view = DocumentManageView(ctx.guild, ctx.author, document["id"])
        else:
            view = DocumentsHomeView(ctx.guild, ctx.author)

        await ctx.send(embed=view.get_embed(), view=view, allowed_mentions=NO_MENTIONS)

    @document.command(
        name="post",
        help="Post the whole register as plain messages: -document post [#channel]",
    )
    @commands.guild_only()
    async def document_post(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        if not can_manage_documents(ctx.author):
            await self._deny(ctx)
            return

        documents = list_documents(ctx.guild.id)
        if not documents:
            await ctx.send(embed=info_embed("Document Register", "> There is nothing to post yet."))
            return

        target = channel or ctx.channel
        try:
            for content in chunk_lines(register_lines(ctx.guild, documents)):
                await target.send(content, allowed_mentions=NO_MENTIONS)
        except (discord.Forbidden, discord.HTTPException):
            logging.exception("Could not post the document register to %s", target.id)
            await ctx.send(embed=error_embed("Not Posted", f"> I could not post in {target.mention}."))
            return

        if target.id != ctx.channel.id:
            await ctx.send(
                embed=success_embed(
                    "Register Posted",
                    f"> `{len(documents)}` document(s) posted in {target.mention}.",
                )
            )


async def setup(bot):
    await bot.add_cog(Documents(bot))
