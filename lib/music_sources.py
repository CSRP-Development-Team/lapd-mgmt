"""Track lookup for the music player.

Audio streams from YouTube or SoundCloud, whichever can actually serve the track.
Spotify and Apple Music are DRM protected and expose nothing longer than a 30 second
preview outside of their own apps, so links to those services are read for their
metadata (artist, title, duration) and matched to the closest upload on a streamable
service when the track is about to play. Radio stations skip all of this: they are
plain HTTP streams that play straight through.

Neither streaming service is reliable on its own — SoundCloud refuses major-label
uploads as DRM protected, and YouTube demands sign-in from datacenter IP ranges — so
every lookup walks an ordered list of candidates across both, and only reports failure
once all of them are exhausted.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import aiohttp
import yt_dlp

STREAM_URL_TTL = 1800
MAX_PLAYLIST_TRACKS = 200
SEARCH_CANDIDATES = 8
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

SOURCE_LABELS = {
    "soundcloud": "SoundCloud",
    "youtube": "YouTube",
    "spotify": "Spotify",
    "apple": "Apple Music",
    "radio": "Radio",
}

# Services we can actually pull audio from, in the order they get tried. SoundCloud
# leads by default because it answers without credentials; YouTube covers everything
# SoundCloud rejects, provided cookies are configured (see YTDLP_COOKIES below).
STREAMABLE_SOURCES = ("soundcloud", "youtube")
BACKEND_ORDER = tuple(
    name.strip().lower()
    for name in os.getenv("MUSIC_BACKENDS", "soundcloud,youtube").split(",")
    if name.strip().lower() in STREAMABLE_SOURCES
) or STREAMABLE_SOURCES

SEARCH_PREFIXES = {"soundcloud": "scsearch", "youtube": "ytsearch"}

YTDL_OPTS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
    "ignoreerrors": False,  # we need the exception to know *why* a candidate failed
    "skip_download": True,
    "source_address": "0.0.0.0",
    "default_search": "scsearch",
    "retries": 2,
    "socket_timeout": 20,
    # `android_vr` is the client least likely to be challenged for sign-in; the others
    # are kept as fallbacks for videos it cannot describe.
    "extractor_args": {"youtube": {"player_client": ["android_vr", "tv", "web_safari"]}},
}

YTDLP_PROXY = os.getenv("YTDLP_PROXY")
if YTDLP_PROXY:
    YTDL_OPTS["proxy"] = YTDLP_PROXY

# YouTube challenges datacenter IPs for sign-in. Point YTDLP_COOKIES at a Netscape
# cookies.txt exported from a logged-in browser to lift that.
YTDLP_COOKIES = os.getenv("YTDLP_COOKIES")
if YTDLP_COOKIES and os.path.exists(YTDLP_COOKIES):
    YTDL_OPTS["cookiefile"] = YTDLP_COOKIES
elif YTDLP_COOKIES:
    logging.warning("YTDLP_COOKIES points at %s, which does not exist", YTDLP_COOKIES)

# Search and set listings only need the flat listing; each entry is fully extracted
# later, once we have picked the one we actually want to play.
YTDL_FLAT_OPTS = {**YTDL_OPTS, "extract_flat": True, "noplaylist": False, "ignoreerrors": True}

SOUNDCLOUD_RE = re.compile(r"^https?://(?:www\.|m\.|on\.)?soundcloud\.com/", re.I)
YOUTUBE_RE = re.compile(
    r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch|playlist|shorts|live|embed)|youtu\.be/)", re.I
)

# Errors that mean "this particular upload will never play" — move to the next
# candidate rather than giving up on the track.
UNPLAYABLE_MARKERS = (
    "drm", "sign in", "not a bot", "private", "unavailable", "removed", "deleted",
    "geo", "copyright", "age", "members-only", "premieres", "404", "403",
)
SPOTIFY_URL_RE = re.compile(
    r"https?://open\.spotify\.com/(?:intl-[a-z]{2}/)?(track|album|playlist|artist)/([A-Za-z0-9]+)", re.I
)
SPOTIFY_URI_RE = re.compile(r"spotify:(track|album|playlist|artist):([A-Za-z0-9]+)", re.I)
APPLE_URL_RE = re.compile(
    r"https?://(?:embed\.)?music\.apple\.com/(?:([a-z]{2})/)?(album|song|playlist|artist)/[^/]*/?([^/?#]+)", re.I
)

_PUNCTUATION_RE = re.compile(r"[^\w\s]+")
_NOISE_RE = re.compile(
    r"\b(official\s+(music\s+)?video|official\s+audio|official|lyrics?\s*(video)?|"
    r"audio|visuali[sz]er|explicit|hd|hq|remaster(ed)?(\s+\d{4})?|free\s+download)\b",
    re.I,
)
# Uploads that are rarely what somebody asked for, unless they asked for them.
_VARIANT_WORDS = (
    "remix", "remixed", "sped up", "speed up", "spedup", "slowed", "reverb", "nightcore",
    "cover", "covered", "live", "8d", "mashup", "edit", "instrumental", "karaoke",
    "acapella", "a capella", "snippet", "teaser", "preview", "loop", "looped", "tiktok",
    "bootleg", "flip", "type beat", "ai", "mix", "extended", "concert", "tour",
)
# Whole words only: "edit" must not match "credits", "ai" must not match "said".
_VARIANT_RE = re.compile(r"\b(?:%s)\b" % "|".join(re.escape(word) for word in _VARIANT_WORDS))

# Channels that carry an artist's own releases. YouTube auto-generates a "<artist> -
# Topic" channel for every official upload, which is the cleanest source there is.
# Matched against the raw channel name: Vevo channels run the words together
# ("ArianaGrandeVevo"), so that one cannot ask for a word boundary.
_OFFICIAL_UPLOADER_RE = re.compile(r"vevo|\btopic\b|\bofficial\b", re.I)
# What an officially released song looks like, in seconds. Anything outside this is a
# snippet, an extended mix, or a full-album upload.
OFFICIAL_DURATION_RANGE = (60, 600)


# --- helpers ---


def _normalize(text: str) -> str:
    text = _NOISE_RE.sub(" ", (text or "").lower())
    text = _PUNCTUATION_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _tokens(text: str) -> set[str]:
    return {token for token in _normalize(text).split() if len(token) > 1}


def _extract_sync(query: str, opts: dict) -> Optional[dict]:
    with yt_dlp.YoutubeDL(opts) as ydl:
        try:
            return ydl.extract_info(query, download=False)
        except Exception as error:
            logging.warning(f"yt-dlp failed for {query!r}: {error}")
            return None


async def _extract(query: str, opts: dict) -> Optional[dict]:
    return await asyncio.to_thread(_extract_sync, query, opts)


async def _fetch_text(url: str, headers: Optional[dict] = None) -> Optional[str]:
    request_headers = {"User-Agent": USER_AGENT, **(headers or {})}
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.get(url, headers=request_headers) as response:
                if response.status != 200:
                    logging.warning(f"{url} returned HTTP {response.status}")
                    return None
                return await response.text()
    except Exception as error:
        logging.warning(f"Request to {url} failed: {error}")
        return None


async def _fetch_json(url: str, headers: Optional[dict] = None) -> Optional[Any]:
    body = await _fetch_text(url, headers)
    if body is None:
        return None
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        logging.warning(f"{url} did not return JSON")
        return None


def format_duration(seconds) -> str:
    if not seconds:
        return "Unknown"
    minutes, secs = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# --- tracks ---


@dataclass
class Track:
    """A queued song. The stream URL is resolved lazily so it never goes stale."""

    title: str
    artist: str = ""
    source: str = "soundcloud"
    permalink: Optional[str] = None  # the page we stream from, up front or after matching
    origin_url: Optional[str] = None  # the Spotify/Apple/SoundCloud link the user gave
    duration: Optional[float] = None
    thumbnail: Optional[str] = None
    requester: Any = None
    stream_url: Optional[str] = None
    http_headers: dict = field(default_factory=dict)
    resolved_at: float = 0.0
    is_live: bool = False  # radio and livestreams: no duration, never ends on its own
    failure: Optional[str] = None  # why the last resolve attempt gave up
    # Play the artist's own recording or nothing at all: no remixes, covers, sped-up
    # edits or fan uploads. Used by `-ari`.
    official_only: bool = False

    @property
    def display(self) -> str:
        if self.artist and self.artist.lower() not in self.title.lower():
            return f"{self.artist} - {self.title}"
        return self.title

    @property
    def search_terms(self) -> str:
        terms = f"{self.artist} {self.title}".strip() if self.artist else self.title
        # Steers the search at the official release rather than whatever edit of it is
        # trending; the words themselves are stripped again before anything is scored.
        return f"{terms} official audio" if self.official_only else terms

    @property
    def url(self) -> Optional[str]:
        return self.origin_url or self.permalink

    @property
    def link(self) -> str:
        return f"[{self.display}]({self.url})" if self.url else self.display

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, "SoundCloud")


@dataclass
class Resolution:
    """What a `-play` query turned into."""

    tracks: list[Track]
    source: str = "soundcloud"
    kind: str = "track"  # track | album | playlist | artist | search
    name: Optional[str] = None
    error: Optional[str] = None

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, "SoundCloud")


# --- soundcloud ---


def _track_from_soundcloud(info: dict, requester=None, origin_url: Optional[str] = None) -> Track:
    return Track(
        title=info.get("title") or "Unknown Track",
        artist=info.get("uploader") or info.get("uploader_id") or "",
        source="soundcloud",
        permalink=info.get("webpage_url") or info.get("original_url"),
        origin_url=origin_url or info.get("webpage_url"),
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        requester=requester,
    )


async def search_candidates(terms: str, backend: str, limit: int = SEARCH_CANDIDATES) -> list[dict]:
    """Flat search results from one backend, best-ranked first, as yt-dlp entries."""
    prefix = SEARCH_PREFIXES.get(backend)
    if not prefix:
        return []
    info = await _extract(f"{prefix}{limit}:{terms}", YTDL_FLAT_OPTS)
    if not info:
        return []
    return [
        {**entry, "source": backend}
        for entry in info.get("entries") or []
        if entry and (entry.get("webpage_url") or entry.get("url"))
    ]


async def soundcloud_candidates(terms: str, limit: int = SEARCH_CANDIDATES) -> list[dict]:
    return await search_candidates(terms, "soundcloud", limit)


def score_candidate(entry: dict, track: Track, position: int) -> float:
    """How well a SoundCloud upload matches the track we are looking for."""
    wanted_title = _tokens(track.title)
    wanted_artist = _tokens(track.artist)
    entry_title = entry.get("title") or ""
    entry_artist = entry.get("uploader") or ""
    haystack = _normalize(f"{entry_title} {entry_artist}")
    haystack_tokens = set(haystack.split())

    score = -0.1 * position  # keep SoundCloud's own ranking as the tie-breaker

    if wanted_title:
        score += 3.0 * len(wanted_title & haystack_tokens) / len(wanted_title)
    if wanted_artist:
        score += 2.0 * len(wanted_artist & haystack_tokens) / len(wanted_artist)

    # Reward uploads that are *only* the song, not the song plus a pile of extra words.
    title_tokens = _tokens(entry_title)
    if title_tokens:
        score += len((wanted_title | wanted_artist) & title_tokens) / len(title_tokens)

    duration = entry.get("duration")
    if track.duration and duration:
        difference = abs(duration - track.duration)
        if difference <= 3:
            score += 3.0
        elif difference <= 10:
            score += 1.5
        elif difference > 45:
            score -= 2.0
        # Labels upload 30 second previews of their own catalogue to SoundCloud.
        if duration <= 35 and track.duration > 60:
            score -= 4.0
    elif duration:
        # Nothing to compare against, so fall back to what a song usually looks like:
        # not a 30 second preview, not an hour-long mix.
        if duration < 60:
            score -= 2.0
        elif duration > 600:
            score -= 2.5
        elif duration > 420:
            score -= 1.0

    asked_for = _normalize(f"{track.title} {track.artist}")
    variants = {word for word in _VARIANT_RE.findall(haystack) if word not in asked_for}
    score -= min(len(variants), 2) * 2.0

    if track.official_only and _OFFICIAL_UPLOADER_RE.search(entry_artist):
        score += 3.0

    return score


def rejects_candidate(entry: dict, track: Track) -> bool:
    """True when an upload cannot be the artist's own recording of ``track``.

    Only consulted for `official_only` tracks. Scoring alone is not enough there: when
    every result is a remix, the least bad remix still wins, and that is exactly what
    `-ari` is not allowed to play.
    """
    if not track.official_only:
        return False

    entry_title = entry.get("title") or ""
    entry_artist = entry.get("uploader") or entry.get("channel") or ""
    haystack = _normalize(f"{entry_title} {entry_artist}")
    asked_for = _normalize(f"{track.title} {track.artist}")

    if any(word not in asked_for for word in _VARIANT_RE.findall(haystack)):
        return True

    # The upload has to be the artist's own: their channel, their Vevo, or the "- Topic"
    # channel YouTube generates for a release. A fan re-upload naming them in the title
    # is not the same thing, and is where the mashups and edits come from.
    wanted_artist = _tokens(track.artist)
    uploader = _normalize(entry_artist)
    if wanted_artist and not wanted_artist <= set(uploader.split()):
        # Vevo runs the name together into one word ("ArianaGrandeVevo").
        if _normalize(track.artist).replace(" ", "") not in uploader.replace(" ", ""):
            return True

    # And it has to be this song, not another one off the same record.
    wanted_title = _tokens(track.title)
    if wanted_title and len(wanted_title & _tokens(entry_title)) < len(wanted_title):
        return True

    duration = entry.get("duration")
    low, high = OFFICIAL_DURATION_RANGE
    if duration and not low <= duration <= high:
        return True
    return False


async def _match_on(track: Track, backend: str, limit: int = 3) -> list[str]:
    """Ordered permalinks on ``backend`` worth trying for ``track``."""
    entries = await search_candidates(track.search_terms, backend)
    entries = [entry for entry in entries if not rejects_candidate(entry, track)]
    if not entries:
        return []
    ranked = sorted(
        enumerate(entries), key=lambda pair: score_candidate(pair[1], track, pair[0]), reverse=True
    )
    urls = [entry.get("webpage_url") or entry.get("url") for _, entry in ranked]
    return [url for url in urls if url][:limit]


async def _match_on_soundcloud(track: Track) -> list[str]:
    return await _match_on(track, "soundcloud")


def _backend_of(url: str) -> str:
    if YOUTUBE_RE.match(url):
        return "youtube"
    if SOUNDCLOUD_RE.match(url):
        return "soundcloud"
    return "soundcloud"


async def _try_stream(track: Track, url: str) -> Optional[str]:
    """Attempt to turn ``url`` into a stream. Returns None on success, else the reason."""
    try:
        info = await asyncio.to_thread(_extract_strict, url)
    except Exception as error:
        reason = str(error)
        logging.info("Candidate %s unusable: %s", url, reason[:160])
        return reason

    while info and "entries" in info:
        entries = [entry for entry in info["entries"] if entry]
        info = entries[0] if entries else None
    if not info:
        return "no result"
    if not info.get("url"):
        return "no playable audio format"

    track.permalink = info.get("webpage_url") or url
    track.stream_url = info["url"]
    track.http_headers = info.get("http_headers") or {}
    track.resolved_at = time.monotonic()
    track.thumbnail = track.thumbnail or info.get("thumbnail")
    track.is_live = bool(info.get("is_live"))

    matched = _backend_of(track.permalink)
    if track.source in STREAMABLE_SOURCES:
        # The user asked for this exact upload, so let it define the metadata.
        track.source = matched
        track.title = info.get("title") or track.title
        track.artist = info.get("uploader") or track.artist
        track.duration = info.get("duration") or track.duration
        track.origin_url = track.origin_url or track.permalink
    elif not track.duration:
        # Spotify/Apple keep their own title and artist; only fill in what is missing.
        track.duration = info.get("duration")
    return None


def _extract_strict(url: str) -> Optional[dict]:
    """yt-dlp extraction that raises instead of swallowing the error."""
    with yt_dlp.YoutubeDL(YTDL_OPTS) as ydl:
        return ydl.extract_info(url, download=False)


def _describe_failure(reasons: list[str], official_only: bool = False) -> str:
    """Turn raw yt-dlp errors into something worth showing in Discord."""
    if not reasons and official_only:
        return "no official upload of it could be found"
    joined = " ".join(reasons).lower()
    if "drm" in joined:
        return "every match is DRM protected"
    if "not a bot" in joined or "sign in" in joined:
        return "YouTube is asking this server to sign in"
    if "private" in joined or "unavailable" in joined:
        return "the matching uploads are private or unavailable"
    return "no service could stream it"


async def resolve_track(track: Track) -> bool:
    """Fill in a fresh stream URL. Returns False when nothing playable was found.

    Walks the track's own link first, then searches each streaming backend in turn, so
    a DRM-locked SoundCloud upload or a sign-in-walled YouTube video falls through to
    the next candidate instead of failing the whole track.
    """
    if track.source == "radio":
        return bool(track.stream_url)
    if track.stream_url and not track.is_live and (time.monotonic() - track.resolved_at) < STREAM_URL_TTL:
        return True

    tried: set[str] = set()
    reasons: list[str] = []

    async def attempt(url: Optional[str]) -> bool:
        if not url or url in tried:
            return False
        tried.add(url)
        reason = await _try_stream(track, url)
        if reason is None:
            track.failure = None
            return True
        reasons.append(reason)
        return False

    if await attempt(track.permalink):
        return True

    # A permalink that failed is a dead end; search for another copy of the song. Put
    # the backend the link came from last, since it just turned us down.
    order = list(BACKEND_ORDER)
    if track.official_only:
        # SoundCloud search is mostly fan re-uploads and remixes; YouTube has the
        # artist's own channel and the auto-generated Topic releases.
        order = [name for name in order if name == "youtube"] + [name for name in order if name != "youtube"]
    if track.permalink:
        origin = _backend_of(track.permalink)
        order = [name for name in order if name != origin] + [name for name in order if name == origin]

    for backend in order:
        for url in await _match_on(track, backend):
            if await attempt(url):
                return True

    track.failure = _describe_failure(reasons, track.official_only)
    logging.warning("Could not resolve %s: %s", track.display, track.failure)
    return False


def _track_from_url_slug(url: str, source: str, requester=None) -> Track:
    """Last-resort track built from the words in a link.

    Used when a service refuses to describe its own page (DRM, sign-in walls). The
    slug is usually the artist and title, which is enough for the resolver to go and
    find a playable copy somewhere else.
    """
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    words = re.sub(r"[-_]+", " ", slug).strip()
    return Track(
        title=words or "Unknown Track",
        source=source,
        origin_url=url,
        requester=requester,
    )


async def _soundcloud_resolution(url: str, requester=None) -> Resolution:
    info = await _extract(url, YTDL_FLAT_OPTS)
    if not info:
        # The link itself may be DRM protected; keep the title and let resolve_track
        # look for a copy that will actually stream.
        return Resolution([_track_from_url_slug(url, "soundcloud", requester)], "soundcloud", "track")

    entries = [entry for entry in info.get("entries") or [] if entry]
    if not entries:
        return Resolution([_track_from_soundcloud(info, requester, url)], "soundcloud", "track")

    tracks = []
    for entry in entries[:MAX_PLAYLIST_TRACKS]:
        url_for_entry = entry.get("webpage_url") or entry.get("url")
        if not url_for_entry or not url_for_entry.startswith("http"):
            continue
        tracks.append(_track_from_soundcloud({**entry, "webpage_url": url_for_entry}, requester))
    if not tracks:
        return Resolution([], "soundcloud", error="That SoundCloud set has no playable tracks.")
    return Resolution(tracks, "soundcloud", "playlist", info.get("title"))


async def _search_resolution(query: str, requester=None) -> Resolution:
    """Find one track by name, asking each backend until something turns up."""
    wanted = Track(title=query, requester=requester)
    for backend in BACKEND_ORDER:
        entries = await search_candidates(query, backend)
        if not entries:
            continue
        best = max(enumerate(entries), key=lambda pair: score_candidate(pair[1], wanted, pair[0]))[1]
        return Resolution([_track_from_entry(best, requester)], backend, "search")
    return Resolution([], BACKEND_ORDER[0], error="Could not find that song on SoundCloud or YouTube.")


async def search_options(query: str, limit: int = 5, requester=None) -> list[Track]:
    """Top results for a query across the streaming backends, for the `-search` picker."""
    wanted = Track(title=query)
    collected: list[tuple[float, Track]] = []
    for backend in BACKEND_ORDER:
        entries = await search_candidates(query, backend, limit=max(limit, SEARCH_CANDIDATES))
        collected.extend(
            (score_candidate(entry, wanted, position), _track_from_entry(entry, requester))
            for position, entry in enumerate(entries)
        )
    collected.sort(key=lambda pair: pair[0], reverse=True)
    return [track for _, track in collected[:limit]]


# --- youtube ---


def _youtube_url(entry: dict) -> Optional[str]:
    url = entry.get("webpage_url") or entry.get("url")
    if url and url.startswith("http"):
        return url
    video_id = entry.get("id")
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else None


def _track_from_youtube(info: dict, requester=None, origin_url: Optional[str] = None) -> Track:
    url = _youtube_url(info)
    return Track(
        title=info.get("title") or "Unknown Track",
        artist=info.get("artist") or info.get("uploader") or info.get("channel") or "",
        source="youtube",
        permalink=url,
        origin_url=origin_url or url,
        duration=info.get("duration"),
        thumbnail=info.get("thumbnail"),
        requester=requester,
        is_live=bool(info.get("is_live")),
    )


def _track_from_entry(entry: dict, requester=None) -> Track:
    """Build a track from a flat search entry, whichever backend produced it."""
    if entry.get("source") == "youtube" or entry.get("ie_key") in ("Youtube", "YoutubeTab"):
        return _track_from_youtube(entry, requester)
    return _track_from_soundcloud(entry, requester)


async def _youtube_resolution(url: str, requester=None) -> Resolution:
    info = await _extract(url, YTDL_FLAT_OPTS)
    if not info:
        # Unlike SoundCloud, a YouTube URL carries no title to fall back on.
        return Resolution(
            [],
            "youtube",
            error="Could not load that YouTube link. It may be private, age restricted, or blocked for this server.",
        )

    entries = [entry for entry in info.get("entries") or [] if entry]
    if not entries:
        return Resolution([_track_from_youtube(info, requester, url)], "youtube", "track")

    tracks = []
    for entry in entries[:MAX_PLAYLIST_TRACKS]:
        if _youtube_url(entry):
            tracks.append(_track_from_youtube(entry, requester))
    if not tracks:
        return Resolution([], "youtube", error="That YouTube playlist has no playable videos.")
    return Resolution(tracks, "youtube", "playlist", info.get("title"))


# --- radio ---

# Public 24/7 streams. These are ordinary HTTP audio, so they need no lookup at all —
# FFmpeg opens them directly and they play until somebody stops them. Every URL here
# was checked from the host; BBC stations are deliberately absent because they answer
# 410 Gone outside the UK.
RADIO_STATIONS: dict[str, dict[str, str]] = {
    "capital fm": {
        "name": "Capital FM",
        "url": "https://media-ssl.musicradio.com/CapitalMP3",
        "genre": "Pop / Chart",
    },
    "heart": {
        "name": "Heart UK",
        "url": "https://media-ssl.musicradio.com/HeartUK",
        "genre": "Pop",
    },
    "heart dance": {
        "name": "Heart Dance",
        "url": "https://media-ssl.musicradio.com/HeartDance",
        "genre": "Dance",
    },
    "radio x": {
        "name": "Radio X",
        "url": "https://media-ssl.musicradio.com/RadioXUK",
        "genre": "Rock / Indie",
    },
    "smooth": {
        "name": "Smooth Radio",
        "url": "https://media-ssl.musicradio.com/SmoothUK",
        "genre": "Easy Listening",
    },
    "gold": {
        "name": "Gold Radio",
        "url": "https://media-ssl.musicradio.com/GoldMP3",
        "genre": "Oldies",
    },
    "classic fm": {
        "name": "Classic FM",
        "url": "https://media-ssl.musicradio.com/ClassicFMMP3",
        "genre": "Classical",
    },
    "lofi": {
        "name": "Lofi Radio",
        "url": "https://usa9.fastcast4u.com/proxy/jamz?mp=/1",
        "genre": "Lo-fi Hip-Hop",
    },
    "chillhop": {
        "name": "Chillhop Radio",
        "url": "http://stream.zeno.fm/0r0xa792kwzuv",
        "genre": "Chillhop",
    },
    "hip hop": {
        "name": "Hip-Hop Radio",
        "url": "http://stream.zeno.fm/f3wvbbqmdg8uv",
        "genre": "Hip-Hop / Rap",
    },
    "jazz": {
        "name": "Smooth Jazz",
        "url": "https://smoothjazz.cdnstream1.com/2585_128.mp3",
        "genre": "Jazz",
    },
    "synthwave": {
        "name": "Nightride FM",
        "url": "https://stream.nightride.fm/nightride.mp3",
        "genre": "Synthwave",
    },
    "groove salad": {
        "name": "SomaFM Groove Salad",
        "url": "https://ice1.somafm.com/groovesalad-128-mp3",
        "genre": "Downtempo / Ambient",
    },
    "lush": {
        "name": "SomaFM Lush",
        "url": "https://ice1.somafm.com/lush-128-mp3",
        "genre": "Dream Pop",
    },
    "80s": {
        "name": "SomaFM Underground 80s",
        "url": "https://ice1.somafm.com/u80s-128-mp3",
        "genre": "80s / New Wave",
    },
    "radio paradise": {
        "name": "Radio Paradise",
        "url": "https://stream.radioparadise.com/aac-320",
        "genre": "Eclectic Rock",
    },
    "rock": {
        "name": "Radio Paradise Rock",
        "url": "https://stream.radioparadise.com/rock-192",
        "genre": "Rock",
    },
    "kexp": {
        "name": "KEXP Seattle",
        "url": "https://kexp-mp3-128.streamguys1.com/kexp128.mp3",
        "genre": "Indie / Alternative",
    },
}

RADIO_ALIASES = {
    "capital": "capital fm",
    "classic": "classic fm", "classical": "classic fm",
    "lo-fi": "lofi", "lofi hip hop": "lofi", "study": "lofi",
    "chill": "chillhop", "chillout": "chillhop",
    "rap": "hip hop", "hiphop": "hip hop",
    "smooth jazz": "jazz",
    "retro": "80s", "eighties": "80s",
    "indie": "kexp",
    "dance": "heart dance",
    "ambient": "groove salad", "soma": "groove salad",
    "paradise": "radio paradise",
}


def find_station(name: str) -> Optional[tuple[str, dict]]:
    """Look a station up by key, alias, or a close-enough name match."""
    wanted = re.sub(r"\s+", " ", (name or "").strip().lower())
    if not wanted:
        return None
    wanted = RADIO_ALIASES.get(wanted, wanted)
    if wanted in RADIO_STATIONS:
        return wanted, RADIO_STATIONS[wanted]
    for key, station in RADIO_STATIONS.items():
        if wanted in key or wanted in station["name"].lower():
            return key, station
    return None


def radio_track(key: str, station: dict, requester=None) -> Track:
    return Track(
        title=station["name"],
        artist=station.get("genre", "Radio"),
        source="radio",
        permalink=station["url"],
        origin_url=station["url"],
        stream_url=station["url"],
        requester=requester,
        is_live=True,
        resolved_at=time.monotonic(),
    )


# --- spotify ---

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
_spotify_token: dict[str, Any] = {"value": None, "expires_at": 0.0}


async def _spotify_access_token() -> Optional[str]:
    """Client-credentials token, if the bot has Spotify API credentials configured."""
    if not SPOTIFY_CLIENT_ID or not SPOTIFY_CLIENT_SECRET:
        return None
    if _spotify_token["value"] and time.monotonic() < _spotify_token["expires_at"]:
        return _spotify_token["value"]

    secret = base64.b64encode(f"{SPOTIFY_CLIENT_ID}:{SPOTIFY_CLIENT_SECRET}".encode()).decode()
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as session:
            async with session.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                headers={"Authorization": f"Basic {secret}"},
            ) as response:
                if response.status != 200:
                    logging.warning(f"Spotify token request returned HTTP {response.status}")
                    return None
                payload = await response.json()
    except Exception as error:
        logging.warning(f"Spotify token request failed: {error}")
        return None

    _spotify_token["value"] = payload.get("access_token")
    _spotify_token["expires_at"] = time.monotonic() + payload.get("expires_in", 3600) - 60
    return _spotify_token["value"]


def _spotify_api_track(item: dict, requester=None, thumbnail: Optional[str] = None) -> Track:
    album = item.get("album") or {}
    images = album.get("images") or []
    return Track(
        title=item.get("name") or "Unknown Track",
        artist=", ".join(artist["name"] for artist in item.get("artists") or [] if artist.get("name")),
        source="spotify",
        origin_url=(item.get("external_urls") or {}).get("spotify"),
        duration=(item.get("duration_ms") or 0) / 1000 or None,
        thumbnail=images[0]["url"] if images else thumbnail,
        requester=requester,
    )


async def _spotify_api_resolution(kind: str, ident: str, requester=None) -> Optional[Resolution]:
    token = await _spotify_access_token()
    if not token:
        return None
    headers = {"Authorization": f"Bearer {token}"}

    if kind == "track":
        payload = await _fetch_json(f"https://api.spotify.com/v1/tracks/{ident}", headers)
        if not payload or not payload.get("name"):
            return None
        return Resolution([_spotify_api_track(payload, requester)], "spotify", "track")

    if kind == "artist":
        payload = await _fetch_json(
            f"https://api.spotify.com/v1/artists/{ident}/top-tracks?market=US", headers
        )
        if not payload:
            return None
        tracks = [_spotify_api_track(item, requester) for item in payload.get("tracks") or []]
        return Resolution(tracks, "spotify", "artist") if tracks else None

    if kind == "album":
        album = await _fetch_json(f"https://api.spotify.com/v1/albums/{ident}", headers)
        if not album:
            return None
        images = album.get("images") or []
        thumbnail = images[0]["url"] if images else None
        tracks = [
            _spotify_api_track(item, requester, thumbnail)
            for item in (album.get("tracks") or {}).get("items") or []
        ]
        return Resolution(tracks, "spotify", "album", album.get("name")) if tracks else None

    if kind == "playlist":
        playlist = await _fetch_json(f"https://api.spotify.com/v1/playlists/{ident}", headers)
        if not playlist:
            return None
        tracks: list[Track] = []
        page = playlist.get("tracks") or {}
        while page and len(tracks) < MAX_PLAYLIST_TRACKS:
            for item in page.get("items") or []:
                item_track = item.get("track") or {}
                if item_track.get("name"):
                    tracks.append(_spotify_api_track(item_track, requester))
            next_url = page.get("next")
            page = await _fetch_json(next_url, headers) if next_url else None
        return Resolution(tracks[:MAX_PLAYLIST_TRACKS], "spotify", "playlist", playlist.get("name")) if tracks else None

    return None


async def _spotify_embed_resolution(kind: str, ident: str, requester=None) -> Resolution:
    """Read Spotify's public embed payload — no API credentials needed."""
    html = await _fetch_text(f"https://open.spotify.com/embed/{kind}/{ident}")
    entity = None
    if html:
        match = re.search(
            r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S
        )
        if match:
            try:
                data = json.loads(match.group(1))
                entity = data["props"]["pageProps"]["state"]["data"]["entity"]
            except (KeyError, ValueError, TypeError):
                entity = None

    if not entity:
        return Resolution(
            [], "spotify", error="Could not read that Spotify link. It may be private or region locked."
        )

    images = (entity.get("visualIdentity") or {}).get("image") or []
    thumbnail = images[0].get("url") if images else None
    track_list = entity.get("trackList") or []

    if track_list:
        tracks = [
            Track(
                title=item.get("title") or "Unknown Track",
                artist=item.get("subtitle") or "",
                source="spotify",
                duration=(item.get("duration") or 0) / 1000 or None,
                thumbnail=thumbnail,
                requester=requester,
            )
            for item in track_list[:MAX_PLAYLIST_TRACKS]
            if item.get("title")
        ]
        kind_label = "album" if kind == "album" else "playlist"
        return Resolution(tracks, "spotify", kind_label, entity.get("name"))

    track = Track(
        title=entity.get("name") or entity.get("title") or "Unknown Track",
        artist=", ".join(artist.get("name", "") for artist in entity.get("artists") or []).strip(", "),
        source="spotify",
        origin_url=f"https://open.spotify.com/{kind}/{ident}",
        duration=(entity.get("duration") or 0) / 1000 or None,
        thumbnail=thumbnail,
        requester=requester,
    )
    return Resolution([track], "spotify", "track")


async def _spotify_resolution(kind: str, ident: str, requester=None) -> Resolution:
    resolution = await _spotify_api_resolution(kind, ident, requester)
    if resolution and resolution.tracks:
        return resolution
    return await _spotify_embed_resolution(kind, ident, requester)


# --- apple music ---


def _itunes_track(item: dict, requester=None) -> Track:
    artwork = item.get("artworkUrl100") or item.get("artworkUrl60") or ""
    return Track(
        title=item.get("trackName") or item.get("collectionName") or "Unknown Track",
        artist=item.get("artistName") or "",
        source="apple",
        origin_url=item.get("trackViewUrl") or item.get("collectionViewUrl"),
        duration=(item.get("trackTimeMillis") or 0) / 1000 or None,
        thumbnail=artwork.replace("100x100", "300x300") if artwork else None,
        requester=requester,
    )


def _apple_scraped_tracks(html: str, requester=None) -> tuple[Optional[str], list[Track]]:
    """Pull title/artist pairs out of an Apple Music page's serialized data."""
    match = re.search(
        r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', html, re.S
    )
    if not match:
        return None, []
    try:
        data = json.loads(match.group(1))
    except ValueError:
        return None, []

    found: list[tuple[str, str]] = []

    def walk(node: Any) -> None:
        if len(found) >= MAX_PLAYLIST_TRACKS:
            return
        if isinstance(node, dict):
            title, artist = node.get("title"), node.get("artistName")
            if isinstance(title, str) and isinstance(artist, str):
                pair = (title, artist)
                if pair not in found:
                    found.append(pair)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(data)

    name_match = re.search(r'<meta property="og:title" content="([^"]*)"', html)
    name = name_match.group(1) if name_match else None
    tracks = [
        Track(title=title, artist=artist, source="apple", requester=requester)
        for title, artist in found
    ]
    return name, tracks


async def _apple_resolution(url: str, requester=None) -> Resolution:
    match = APPLE_URL_RE.search(url)
    if not match:
        return Resolution([], "apple", error="That does not look like an Apple Music link.")

    kind, ident = match.group(2).lower(), match.group(3)
    song_id = parse_qs(urlparse(url).query).get("i", [None])[0]

    if song_id or kind == "song":
        lookup_id = song_id or ident
        payload = await _fetch_json(f"https://itunes.apple.com/lookup?id={lookup_id}&entity=song")
        results = (payload or {}).get("results") or []
        songs = [item for item in results if item.get("wrapperType") == "track"]
        if songs:
            return Resolution([_itunes_track(songs[0], requester)], "apple", "track")

    if kind in ("album", "artist"):
        limit = MAX_PLAYLIST_TRACKS if kind == "album" else 25
        payload = await _fetch_json(
            f"https://itunes.apple.com/lookup?id={ident}&entity=song&limit={limit}"
        )
        results = (payload or {}).get("results") or []
        collection = next((item for item in results if item.get("wrapperType") != "track"), {})
        tracks = [_itunes_track(item, requester) for item in results if item.get("wrapperType") == "track"]
        if tracks:
            name = collection.get("collectionName") or collection.get("artistName")
            return Resolution(tracks, "apple", "album" if kind == "album" else "artist", name)

    # Playlists (and anything the iTunes API will not answer for) come off the page.
    html = await _fetch_text(url)
    if html:
        name, tracks = _apple_scraped_tracks(html, requester)
        if tracks:
            return Resolution(tracks, "apple", "playlist" if kind == "playlist" else kind, name)

    return Resolution([], "apple", error="Could not read any tracks from that Apple Music link.")


# --- entry point ---


async def resolve_query(query: str, requester=None) -> Resolution:
    """Turn a user query into tracks.

    Accepts YouTube, SoundCloud, Spotify and Apple Music links, a radio station name,
    or plain text to search for.
    """
    query = query.strip()

    if YOUTUBE_RE.match(query):
        return await _youtube_resolution(query, requester)

    if SOUNDCLOUD_RE.match(query):
        return await _soundcloud_resolution(query, requester)

    spotify = SPOTIFY_URL_RE.search(query) or SPOTIFY_URI_RE.search(query)
    if spotify:
        return await _spotify_resolution(spotify.group(1).lower(), spotify.group(2), requester)

    if APPLE_URL_RE.search(query):
        return await _apple_resolution(query, requester)

    if query.startswith(("http://", "https://")):
        return Resolution(
            [],
            error=(
                "Only YouTube, SoundCloud, Spotify, and Apple Music links are supported. "
                "Search by name instead and I'll find it for you."
            ),
        )

    # `-play bbc radio 1` should start the station rather than hunt for a song about it.
    station = find_station(query)
    if station is not None:
        key, details = station
        return Resolution([radio_track(key, details, requester)], "radio", "radio", details["name"])

    return await _search_resolution(query, requester)
