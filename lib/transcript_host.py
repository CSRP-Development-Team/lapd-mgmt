"""Serves ticket transcripts over HTTP so they open in a browser.

Transcripts used to be an HTML file attached to a Discord message. Discord will not
render those — you download the file and open it yourself — which is why the transcript
link button never appeared. This module writes each rendered transcript to disk and runs
a small aiohttp server in the bot process to hand it back, the same way TicketV2 does.

Set ``TRANSCRIPT_BASE_URL`` to whatever the outside world reaches this server on, for
example ``https://transcripts.example.com``. Without it the URL falls back to the
machine's own address, which only works from inside the network.
"""

import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from aiohttp import web
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
TRANSCRIPT_DIR = BASE_DIR / "transcripts"

# Read directly rather than through config: this module is imported from cogs, and
# whether config has been imported first is not something to rely on.
load_dotenv(dotenv_path=BASE_DIR / ".env")

TRANSCRIPT_PORT = int(os.getenv("TRANSCRIPT_PORT", "8080"))
TRANSCRIPT_HOST = os.getenv("TRANSCRIPT_HOST", "0.0.0.0")
TRANSCRIPT_BASE_URL = (os.getenv("TRANSCRIPT_BASE_URL") or "").rstrip("/")
TRANSCRIPT_ROUTE = "/transcripts"

# Tokens come out of `store_transcript` and go straight into a file path, so anything
# that is not one of ours is refused rather than resolved.
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")

_runner: Optional[web.AppRunner] = None


def store_transcript(document: str, guild_id: int, ticket_id: int) -> str:
    """Write a transcript to disk and return the token that serves it."""
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    token = f"{int(guild_id)}-{int(ticket_id)}-{secrets.token_hex(8)}"
    (TRANSCRIPT_DIR / f"{token}.html").write_text(document, encoding="utf-8")
    return token


def store_archive(records: list, guild_id: int, ticket_id: int) -> str:
    """Write a ticket's messages in replayable form and return the token that reads it.

    This sits next to the rendered HTML: the HTML is for a browser, the archive is what
    `View Transcript` replays back into Discord.
    """
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    token = f"{int(guild_id)}-{int(ticket_id)}-{secrets.token_hex(8)}"
    (TRANSCRIPT_DIR / f"{token}.json").write_text(
        json.dumps(records, ensure_ascii=False), encoding="utf-8"
    )
    return token


def read_archive(token: str) -> Optional[list]:
    if not TOKEN_RE.match(token or ""):
        return None
    try:
        records = json.loads((TRANSCRIPT_DIR / f"{token}.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return None
    return records if isinstance(records, list) else None


def transcript_url(token: str) -> str:
    base = TRANSCRIPT_BASE_URL or f"http://localhost:{TRANSCRIPT_PORT}"
    return f"{base}{TRANSCRIPT_ROUTE}/{token}"


def read_transcript(token: str) -> Optional[str]:
    if not TOKEN_RE.match(token):
        return None
    path = TRANSCRIPT_DIR / f"{token}.html"
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        return None


NOT_FOUND_PAGE = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Transcript Not Found</title>"
    "<style>body{background:#313338;color:#dbdee1;font-family:'gg sans','Segoe UI',sans-serif;"
    "display:flex;align-items:center;justify-content:center;height:100vh;margin:0;text-align:center}"
    "h1{color:#f2f3f5;margin:0 0 8px}</style></head><body><div>"
    "<h1>Transcript not found</h1><p>This transcript has expired or the link is wrong.</p>"
    "</div></body></html>"
)


async def _handle_transcript(request: web.Request) -> web.Response:
    document = read_transcript(request.match_info["token"])
    if document is None:
        return web.Response(text=NOT_FOUND_PAGE, content_type="text/html", status=404)
    return web.Response(text=document, content_type="text/html", charset="utf-8")


async def _handle_health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "transcripts": len(list(TRANSCRIPT_DIR.glob("*.html")))})


async def start_transcript_server() -> Optional[web.AppRunner]:
    """Start the transcript server. Returns ``None`` if it could not bind."""
    global _runner
    if _runner is not None:
        return _runner

    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
    app = web.Application()
    app.router.add_get(f"{TRANSCRIPT_ROUTE}/{{token}}", _handle_transcript)
    app.router.add_get("/health", _handle_health)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, TRANSCRIPT_HOST, TRANSCRIPT_PORT)
    try:
        await site.start()
    except OSError as error:
        # A stale process holding the port should not stop the bot from starting.
        logging.error("Transcript server could not bind %s:%s — %s", TRANSCRIPT_HOST, TRANSCRIPT_PORT, error)
        await runner.cleanup()
        return None

    _runner = runner
    if not TRANSCRIPT_BASE_URL:
        logging.warning(
            "TRANSCRIPT_BASE_URL is not set; transcript links will point at localhost:%s "
            "and will not open for anybody else.",
            TRANSCRIPT_PORT,
        )
    logging.info("Transcript server listening on %s:%s", TRANSCRIPT_HOST, TRANSCRIPT_PORT)
    return runner


async def stop_transcript_server() -> None:
    global _runner
    if _runner is not None:
        await _runner.cleanup()
        _runner = None
