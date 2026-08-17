"""Text-to-speech relay.

Run `-join` and the bot joins your voice channel and reads out everything sent in that
channel — both the text channel the command came from and the voice channel's own chat.
Speech is mixed over any music that happens to be playing, so the two never fight over
the connection.

Two engines render the speech. `natural` is the default and sounds like the TTS bot
everyone knows: real recorded-sounding speech, picked by language and accent. `espeak`
is the offline synthesiser, kept as the fallback for when the network is unavailable —
it is robotic, but it always works.

Every command is a hybrid command, so each one works as `-command` and as `/command`.
"""

import asyncio
import io
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON,
    brand_footer, success_embed, error_embed, info_embed, embed_description,
)
from lib.audio_hub import attach_hub, peek_hub

ESPEAK = shutil.which("espeak-ng") or shutil.which("espeak")
SETTINGS_FILE = Path(__file__).resolve().parent.parent / "tts_settings.json"

ENGINE_NATURAL = "natural"
ENGINE_ESPEAK = "espeak"
DEFAULT_ENGINE = ENGINE_NATURAL

DEFAULT_VOICE = "en-gb-scotland"
DEFAULT_LANGUAGE = "en-US"
DEFAULT_RATE = 165  # words per minute
DEFAULT_PITCH = 45
DEFAULT_VOLUME = 175
MAX_SPOKEN_CHARS = 300
# Re-announce who is talking once a conversation has gone quiet for this long.
SPEAKER_RESET_SECONDS = 120

RATE_RANGE = (80, 450)
PITCH_RANGE = (0, 99)
VOLUME_RANGE = (0, 200)

# --- natural engine ---
# The endpoint every "TTS bot" uses: Google Translate's speech service. It takes about
# 200 characters per request, so anything longer is spoken in pieces and the MP3 frames
# are joined back together.
NATURAL_ENDPOINT = "https://translate.google.com/translate_tts"
NATURAL_CHUNK_CHARS = 190
NATURAL_TIMEOUT = aiohttp.ClientTimeout(total=12)
NATURAL_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
# Accents and languages worth naming. Any other Google language code also works.
NATURAL_LANGUAGES = {
    "en-US": "English (United States)",
    "en-GB": "English (United Kingdom)",
    "en-AU": "English (Australia)",
    "en-IN": "English (India)",
    "en-CA": "English (Canada)",
    "en-IE": "English (Ireland)",
    "es": "Spanish",
    "es-US": "Spanish (United States)",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt-BR": "Portuguese (Brazil)",
    "nl": "Dutch",
    "pl": "Polish",
    "ru": "Russian",
    "ja": "Japanese",
    "ko": "Korean",
    "zh-CN": "Chinese (Mandarin)",
    "hi": "Hindi",
    "ar": "Arabic",
}
# espeak bakes speed and volume into the audio; the natural engine gets them applied by
# FFmpeg on the way out instead. atempo only accepts this range in one pass.
ATEMPO_RANGE = (0.5, 2.0)

URL_RE = re.compile(r"(https?://\S+|www\.\S+)")
CUSTOM_EMOJI_RE = re.compile(r"<a?:(\w+):\d+>")
MENTION_RE = re.compile(r"<[@#][!&]?\d+>")
CODE_BLOCK_RE = re.compile(r"```.*?```", re.S)
INLINE_CODE_RE = re.compile(r"`([^`]*)`")
MARKDOWN_RE = re.compile(r"[*_~`|#>@]+")
# espeak only makes sense of Latin text; emoji and other scripts just produce noise.
UNSPEAKABLE_RE = re.compile(r"[^\x20-\x7EÀ-ɏ\n]")

DEFAULT_SETTINGS = {
    "engine": DEFAULT_ENGINE,
    "voice": DEFAULT_VOICE,          # espeak engine
    "language": DEFAULT_LANGUAGE,    # natural engine
    "rate": DEFAULT_RATE,
    "pitch": DEFAULT_PITCH,
    "volume": DEFAULT_VOLUME,
    "ignored": [],
}


def find_language(name: str) -> Optional[str]:
    """Resolve user input to a natural-engine language code."""
    wanted = (name or "").strip()
    if not wanted:
        return None
    lowered = wanted.lower()
    for code, display in NATURAL_LANGUAGES.items():
        if lowered in (code.lower(), display.lower()):
            return code
    for code, display in NATURAL_LANGUAGES.items():
        if lowered in display.lower():
            return code
    # Not one we list, but Google may still speak it: accept anything that looks like a
    # language tag rather than refusing it.
    return wanted if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,4})?", wanted) else None


# --- voices ----------------------------------------------------------------

def _load_voices() -> dict[str, str]:
    """Map every espeak voice identifier to a readable name."""
    if not ESPEAK:
        return {}
    try:
        output = subprocess.run(
            [ESPEAK, "--voices"], capture_output=True, text=True, timeout=15
        ).stdout
    except Exception as error:
        logging.warning("Could not list espeak voices: %s", error)
        return {}

    voices: dict[str, str] = {}
    for line in output.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        identifier, display = parts[1], parts[3].replace("_", " ")
        voices.setdefault(identifier.lower(), display)
    return voices


VOICES = _load_voices()


def find_voice(name: str) -> Optional[str]:
    """Resolve user input to a voice identifier, by id or by display name."""
    wanted = (name or "").strip().lower()
    if not wanted:
        return None
    if wanted in VOICES:
        return wanted
    for identifier, display in VOICES.items():
        if wanted == display.lower():
            return identifier
    for identifier, display in VOICES.items():
        if wanted in identifier or wanted in display.lower():
            return identifier
    return None


# --- settings --------------------------------------------------------------

def _read_settings() -> dict:
    try:
        with open(SETTINGS_FILE, "r") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _write_settings(data: dict) -> None:
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.replace(SETTINGS_FILE)


def get_settings(guild_id: int) -> dict:
    stored = _read_settings().get(str(guild_id)) or {}
    return {**DEFAULT_SETTINGS, **stored}


def update_settings(guild_id: int, **changes) -> dict:
    data = _read_settings()
    bucket = {**DEFAULT_SETTINGS, **(data.get(str(guild_id)) or {}), **changes}
    data[str(guild_id)] = bucket
    _write_settings(data)
    return bucket


# --- text preparation ------------------------------------------------------

def spoken_text(message: discord.Message, *, latin_only: bool = True) -> str:
    """Flatten a Discord message into something worth reading aloud.

    ``latin_only`` strips anything espeak would turn into noise. The natural engine
    speaks other scripts properly, so it keeps them.
    """
    content = message.clean_content or ""
    content = CODE_BLOCK_RE.sub(" code block ", content)
    content = INLINE_CODE_RE.sub(r"\1", content)
    content = URL_RE.sub(" link ", content)
    content = CUSTOM_EMOJI_RE.sub(r" \1 ", content)
    content = MARKDOWN_RE.sub(" ", content)
    if latin_only:
        content = UNSPEAKABLE_RE.sub(" ", content)
    content = re.sub(r"\s+", " ", content).strip()

    if not content and message.attachments:
        content = "sent an attachment" if len(message.attachments) == 1 else "sent some attachments"
    if len(content) > MAX_SPOKEN_CHARS:
        content = content[:MAX_SPOKEN_CHARS].rsplit(" ", 1)[0] + ", and so on"
    return content


def clean_for_speech(text: str, *, latin_only: bool = True) -> str:
    """Strip a raw string down to speakable text, the same way messages are treated."""
    text = CODE_BLOCK_RE.sub(" code block ", text or "")
    text = INLINE_CODE_RE.sub(r"\1", text)
    text = URL_RE.sub(" link ", text)
    text = CUSTOM_EMOJI_RE.sub(r" \1 ", text)
    text = MENTION_RE.sub(" ", text)
    text = MARKDOWN_RE.sub(" ", text)
    if latin_only:
        text = UNSPEAKABLE_RE.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()[:MAX_SPOKEN_CHARS]


def _fix_wav_header(audio: bytes) -> bytes:
    """espeak streams WAV with placeholder chunk sizes; fill in the real ones."""
    if not audio.startswith(b"RIFF") or len(audio) < 44:
        return audio
    offset = 12
    while offset + 8 <= len(audio):
        chunk_id = audio[offset:offset + 4]
        chunk_size = int.from_bytes(audio[offset + 4:offset + 8], "little")
        if chunk_id == b"data":
            data_size = len(audio) - (offset + 8)
            patched = bytearray(audio)
            patched[4:8] = (len(audio) - 8).to_bytes(4, "little")
            patched[offset + 4:offset + 8] = data_size.to_bytes(4, "little")
            return bytes(patched)
        offset += 8 + chunk_size
    return audio


def _chunk_for_natural(text: str, limit: int = NATURAL_CHUNK_CHARS) -> list[str]:
    """Split text into request-sized pieces, breaking on sentences then words."""
    pieces: list[str] = []
    remaining = text.strip()
    while len(remaining) > limit:
        window = remaining[:limit]
        # Prefer to break where a listener would: end of sentence, then any space.
        split_at = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
        split_at = split_at + 1 if split_at > limit // 3 else window.rfind(" ")
        if split_at <= 0:
            split_at = limit
        pieces.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    if remaining:
        pieces.append(remaining)
    return [piece for piece in pieces if piece]


async def synthesize_natural(text: str, settings: dict) -> Optional[bytes]:
    """Render ``text`` with the natural voice. Returns None if the service is unreachable."""
    language = str(settings.get("language") or DEFAULT_LANGUAGE)
    chunks = _chunk_for_natural(text)
    if not chunks:
        return None

    audio = bytearray()
    try:
        async with aiohttp.ClientSession(timeout=NATURAL_TIMEOUT) as session:
            for index, chunk in enumerate(chunks):
                query = urlencode({
                    "ie": "UTF-8",
                    "q": chunk,
                    "tl": language,
                    "client": "tw-ob",
                    "idx": index,
                    "total": len(chunks),
                    "textlen": len(chunk),
                })
                async with session.get(
                    f"{NATURAL_ENDPOINT}?{query}",
                    headers={"User-Agent": NATURAL_USER_AGENT},
                ) as response:
                    if response.status != 200:
                        logging.warning("Natural TTS returned HTTP %s for %r", response.status, language)
                        return None
                    audio.extend(await response.read())
    except Exception as error:
        logging.warning("Natural TTS request failed: %s", error)
        return None
    # MP3 frames concatenate cleanly, so the pieces play as one clip.
    return bytes(audio) or None


def _natural_filters(settings: dict) -> str:
    """FFmpeg options carrying the guild's speed and volume onto natural speech."""
    tempo = (settings.get("rate") or DEFAULT_RATE) / DEFAULT_RATE
    tempo = min(max(tempo, ATEMPO_RANGE[0]), ATEMPO_RANGE[1])
    gain = (settings.get("volume") if settings.get("volume") is not None else DEFAULT_VOLUME) / DEFAULT_VOLUME
    gain = min(max(gain, 0.0), 2.0)

    filters = []
    if abs(tempo - 1.0) > 0.01:
        filters.append(f"atempo={tempo:.3f}")
    if abs(gain - 1.0) > 0.01:
        filters.append(f"volume={gain:.3f}")
    return f"-filter:a {','.join(filters)}" if filters else ""


async def synthesize(text: str, settings: dict) -> Optional[tuple[bytes, str]]:
    """Render ``text`` to audio plus the FFmpeg options it should be played with.

    The natural engine falls back to espeak rather than staying silent, so losing the
    network downgrades the voice instead of breaking text-to-speech altogether.
    """
    if (settings.get("engine") or DEFAULT_ENGINE) == ENGINE_NATURAL:
        audio = await synthesize_natural(text, settings)
        if audio is not None:
            return audio, _natural_filters(settings)
        logging.warning("Falling back to espeak for this clip")

    audio = await synthesize_espeak(text, settings)
    return (audio, "") if audio is not None else None


async def synthesize_espeak(text: str, settings: dict) -> Optional[bytes]:
    """Render ``text`` to WAV audio using a guild's configured espeak voice."""
    if not ESPEAK:
        return None
    try:
        process = await asyncio.create_subprocess_exec(
            ESPEAK,
            "-v", str(settings.get("voice") or DEFAULT_VOICE),
            "-s", str(settings.get("rate") or DEFAULT_RATE),
            "-p", str(settings.get("pitch", DEFAULT_PITCH)),
            "-a", str(settings.get("volume") or DEFAULT_VOLUME),
            "--stdout",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        audio, stderr = await process.communicate(text.encode("utf-8", "ignore"))
    except Exception as error:
        logging.warning(f"espeak failed: {error}")
        return None

    if process.returncode != 0 or not audio:
        logging.warning(f"espeak returned {process.returncode}: {stderr.decode(errors='ignore').strip()}")
        return None
    return _fix_wav_header(audio)


class SpeechSource(discord.AudioSource):
    """A clip held in memory, decoded by FFmpeg only once it is its turn to play."""

    def __init__(self, audio: bytes, options: str = ""):
        self.audio = audio
        self.options = options
        self._source: Optional[discord.FFmpegPCMAudio] = None
        self._finished = False

    def read(self) -> bytes:
        if self._finished:
            return b""
        if self._source is None:
            try:
                self._source = discord.FFmpegPCMAudio(
                    io.BytesIO(self.audio), pipe=True, options=self.options or None
                )
            except Exception as error:
                logging.warning(f"Could not start FFmpeg for speech: {error}")
                self._finished = True
                return b""
        data = self._source.read()
        if not data:
            self.cleanup()
        return data

    def cleanup(self) -> None:
        self._finished = True
        if self._source is not None:
            self._source.cleanup()
            self._source = None


class TextToSpeech(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # guild id -> the channel ids being read out
        self.bound: dict[int, set[int]] = {}
        # guild id -> (last speaker id, when they last spoke)
        self.last_speaker: dict[int, tuple[int, float]] = {}

    # --- session state, also used by the music cog's -join/-leave ---

    @staticmethod
    def engine_ready(guild_id: int) -> bool:
        """The natural engine needs nothing installed; espeak needs the binary."""
        return get_settings(guild_id)["engine"] == ENGINE_NATURAL or bool(ESPEAK)

    def bind(self, guild_id: int, *channel_ids: int) -> bool:
        if not self.engine_ready(guild_id):
            return False
        channels = self.bound.setdefault(guild_id, set())
        channels.update(channel_id for channel_id in channel_ids if channel_id)
        self.last_speaker.pop(guild_id, None)
        return True

    def unbind(self, guild_id: int) -> None:
        self.bound.pop(guild_id, None)
        self.last_speaker.pop(guild_id, None)

    def is_bound(self, guild_id: int, channel_id: Optional[int] = None) -> bool:
        channels = self.bound.get(guild_id)
        if not channels:
            return False
        return channel_id is None or channel_id in channels

    # --- speaking ---

    async def connect(self, ctx: commands.Context) -> Optional[discord.VoiceClient]:
        """Reuse the existing voice connection, or join through the music cog."""
        voice = ctx.guild.voice_client
        if voice and voice.is_connected():
            return voice
        music = self.bot.get_cog("Music")
        if music is None:
            await ctx.reply(embed=error_embed("Not Connected", "I'm not connected to a voice channel."))
            return None
        voice = await music.ensure_voice(ctx)
        if voice is not None:
            music.get_player(ctx)
        return voice

    async def speak(self, guild: discord.Guild, text: str) -> bool:
        voice = guild.voice_client
        if voice is None or not voice.is_connected():
            return False
        rendered = await synthesize(text, get_settings(guild.id))
        if rendered is None:
            return False
        audio, options = rendered
        hub = attach_hub(voice)
        return hub.queue_speech(SpeechSource(audio, options))

    def prefixes(self) -> tuple[str, ...]:
        prefix = self.bot.command_prefix
        if isinstance(prefix, str):
            return (prefix,)
        if isinstance(prefix, (list, tuple)):
            return tuple(prefix)
        return ()

    async def _require_engine(self, ctx: commands.Context) -> bool:
        if self.engine_ready(ctx.guild.id):
            return True
        await ctx.reply(
            embed=error_embed(
                "Unavailable",
                embed_description(
                    "> The `espeak` engine isn't available: `espeak-ng` isn't installed on the host.",
                    "> Switch to the natural voice with `-ttsengine natural`.",
                ),
            )
        )
        return False

    # --- session commands ---

    @commands.hybrid_command(name="tts", description="Toggle reading out messages sent in this channel.")
    @app_commands.describe(mode="on or off — leave empty to toggle.")
    @app_commands.choices(
        mode=[
            app_commands.Choice(name="on", value="on"),
            app_commands.Choice(name="off", value="off"),
        ]
    )
    @commands.guild_only()
    async def tts(self, ctx: commands.Context, mode: Optional[str] = None):
        if not await self._require_engine(ctx):
            return

        mode = (mode or ("off" if self.is_bound(ctx.guild.id) else "on")).lower()
        if mode not in ("on", "off"):
            await ctx.reply(embed=error_embed("Invalid Mode", "Choose either `on` or `off`."))
            return

        if mode == "off":
            if not self.is_bound(ctx.guild.id):
                await ctx.reply(embed=error_embed("Not Active", "I'm not reading out any channel in this server."))
                return
            self.unbind(ctx.guild.id)
            await ctx.reply(embed=success_embed("Text-to-Speech Off", "I'll stop reading out messages."))
            return

        voice = await self.connect(ctx)
        if voice is None:
            return
        self.bind(ctx.guild.id, ctx.channel.id, voice.channel.id)
        await ctx.reply(
            embed=success_embed(
                "Text-to-Speech On",
                embed_description(
                    f"> Reading out messages sent in {ctx.channel.mention} and {voice.channel.mention}.",
                    "> Turn it off with `-tts off`.",
                ),
            )
        )

    @commands.command(name="speak", aliases=["vctts", "ttssay"], help="Speak a message in your voice channel.")
    @commands.guild_only()
    async def speak_command(self, ctx: commands.Context, *, message: str):
        if not await self._require_engine(ctx):
            return

        voice = await self.connect(ctx)
        if voice is None:
            return

        await ctx.defer()
        settings = get_settings(ctx.guild.id)
        text = clean_for_speech(message, latin_only=settings["engine"] != ENGINE_NATURAL)
        if not text:
            await ctx.reply(embed=error_embed("Nothing to Say", "There's nothing readable in that message."))
            return
        if not await self.speak(ctx.guild, text):
            await ctx.reply(embed=error_embed("Speech Failed", "I couldn't speak that message."))
            return
        await ctx.reply(embed=success_embed("Message Spoken", f"Speaking in {voice.channel.mention}."))

    @commands.command(name="ttsskip", help="Skip the message currently being read out.")
    @commands.guild_only()
    async def ttsskip(self, ctx: commands.Context):
        hub = peek_hub(ctx.guild.id)
        if hub is not None and hub.skip_speech():
            await ctx.reply(embed=success_embed("Speech Skipped", "Skipped the message being read out."))
            return
        await ctx.reply(embed=error_embed("Nothing Speaking", "I'm not reading anything out right now."))

    @commands.command(name="ttsclear", help="Clear everything waiting to be read out.")
    @commands.guild_only()
    async def ttsclear(self, ctx: commands.Context):
        hub = peek_hub(ctx.guild.id)
        dropped = hub.clear_speech() if hub is not None else 0
        if not dropped:
            await ctx.reply(embed=error_embed("Nothing Queued", "There's nothing waiting to be read out."))
            return
        await ctx.reply(embed=success_embed("Speech Cleared", f"Dropped `{dropped}` queued message(s)."))

    # --- voice configuration ---

    @commands.command(name="ttsengine", help="Switch between the natural voice and the offline espeak voice.")
    @commands.guild_only()
    async def ttsengine(self, ctx: commands.Context, engine: Optional[str] = None):
        settings = get_settings(ctx.guild.id)
        if engine is None:
            await ctx.reply(
                embed=info_embed(
                    "Text-to-Speech Engine",
                    embed_description(
                        f"> The current engine is `{settings['engine']}`.",
                        "> `natural` — real-sounding speech, set the accent with `-ttslang`\n"
                        "> `espeak` — offline and robotic, set the voice with `-ttsvoice`",
                    ),
                )
            )
            return

        engine = engine.strip().lower()
        if engine not in (ENGINE_NATURAL, ENGINE_ESPEAK):
            await ctx.reply(embed=error_embed("Unknown Engine", "Choose either `natural` or `espeak`."))
            return
        if engine == ENGINE_ESPEAK and not ESPEAK:
            await ctx.reply(embed=error_embed("Unavailable", "`espeak-ng` isn't installed on the host."))
            return

        update_settings(ctx.guild.id, engine=engine)
        detail = (
            f"> Using the natural voice in **{NATURAL_LANGUAGES.get(settings['language'], settings['language'])}**."
            if engine == ENGINE_NATURAL
            else f"> Using espeak's **{VOICES.get(settings['voice'], settings['voice'])}** voice."
        )
        await ctx.reply(embed=success_embed("Engine Updated", embed_description(f"> Text-to-speech now uses `{engine}`.", detail)))

    @commands.command(name="ttslang", aliases=["ttsaccent"], help="Set the language and accent of the natural voice.")
    @commands.guild_only()
    async def ttslang(self, ctx: commands.Context, *, language: Optional[str] = None):
        settings = get_settings(ctx.guild.id)
        if language is None:
            listed = "\n".join(f"> `{code}` — {display}" for code, display in NATURAL_LANGUAGES.items())
            current = settings["language"]
            await ctx.reply(
                embed=info_embed(
                    "Text-to-Speech Language",
                    embed_description(
                        f"> The natural voice speaks **{NATURAL_LANGUAGES.get(current, current)}** (`{current}`).",
                        listed,
                        "> Change it with `-ttslang <language>`.",
                    ),
                )
            )
            return

        resolved = find_language(language)
        if resolved is None:
            await ctx.reply(
                embed=error_embed(
                    "Unknown Language",
                    f"> No language matches **{language}**.\n> Run `-ttslang` to see the list.",
                )
            )
            return

        update_settings(ctx.guild.id, language=resolved)
        note = (
            "" if settings["engine"] == ENGINE_NATURAL
            else "\n> This only applies to the natural engine — switch with `-ttsengine natural`."
        )
        await ctx.reply(
            embed=success_embed(
                "Language Updated",
                f"> The natural voice now speaks **{NATURAL_LANGUAGES.get(resolved, resolved)}** (`{resolved}`).{note}",
            )
        )

    @commands.hybrid_command(name="ttsvoice", description="Set the voice used for text-to-speech.")
    @app_commands.describe(voice="A voice name or code, for example en-us or English (Scotland).")
    @commands.guild_only()
    async def ttsvoice(self, ctx: commands.Context, *, voice: Optional[str] = None):
        if not await self._require_engine(ctx):
            return

        settings = get_settings(ctx.guild.id)
        if voice is None:
            current = settings["voice"]
            await ctx.reply(
                embed=info_embed(
                    "Text-to-Speech Voice",
                    embed_description(
                        f"> The current voice is **{VOICES.get(current, current)}** (`{current}`).",
                        "> Change it with `-ttsvoice <name>`, or browse `-ttsvoices`.",
                    ),
                )
            )
            return

        resolved = find_voice(voice)
        if resolved is None:
            await ctx.reply(
                embed=error_embed(
                    "Unknown Voice",
                    f"> No voice matches **{voice}**.\n> Run `-ttsvoices` to see what's available.",
                )
            )
            return

        update_settings(ctx.guild.id, voice=resolved)
        await ctx.reply(
            embed=success_embed(
                "Voice Updated",
                f"> Text-to-speech now uses **{VOICES.get(resolved, resolved)}** (`{resolved}`).",
            )
        )

    @commands.command(name="ttsvoices", help="List the available text-to-speech voices.")
    @commands.guild_only()
    async def ttsvoices(self, ctx: commands.Context, *, search: Optional[str] = None):
        if not await self._require_engine(ctx):
            return

        wanted = (search or "").strip().lower()
        matches = [
            (identifier, display)
            for identifier, display in sorted(VOICES.items())
            if not wanted or wanted in identifier or wanted in display.lower()
        ]
        if not matches:
            await ctx.reply(embed=error_embed("No Voices", f"> Nothing matches **{search}**."))
            return

        shown = matches[:40]
        lines = "\n".join(f"> `{identifier}` — {display}" for identifier, display in shown)
        note = f"\n> ...and `{len(matches) - len(shown)}` more. Narrow it down with `-ttsvoices <search>`." if len(matches) > len(shown) else ""
        embed = discord.Embed(
            title="Text-to-Speech Voices",
            description=embed_description(f"> `{len(matches)}` voice(s) available.", lines + note),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        await ctx.reply(embed=brand_footer(embed))

    @commands.command(name="ttsspeed", help="Set how fast messages are read out.")
    @commands.guild_only()
    async def ttsspeed(self, ctx: commands.Context, words_per_minute: Optional[int] = None):
        await self._numeric_setting(
            ctx, "rate", words_per_minute, RATE_RANGE, "Speed", "words per minute"
        )

    @commands.command(name="ttspitch", help="Set the pitch of the text-to-speech voice.")
    @commands.guild_only()
    async def ttspitch(self, ctx: commands.Context, pitch: Optional[int] = None):
        await self._numeric_setting(ctx, "pitch", pitch, PITCH_RANGE, "Pitch", "")

    @commands.command(name="ttsvolume", help="Set how loud text-to-speech is.")
    @commands.guild_only()
    async def ttsvolume(self, ctx: commands.Context, volume: Optional[int] = None):
        await self._numeric_setting(ctx, "volume", volume, VOLUME_RANGE, "Volume", "")

    async def _numeric_setting(self, ctx, key: str, value: Optional[int], bounds: tuple[int, int], label: str, unit: str):
        if not await self._require_engine(ctx):
            return
        suffix = f" {unit}" if unit else ""
        if value is None:
            current = get_settings(ctx.guild.id)[key]
            await ctx.reply(embed=info_embed(f"Text-to-Speech {label}", f"> {label} is currently `{current}`{suffix}."))
            return

        low, high = bounds
        if not low <= value <= high:
            await ctx.reply(embed=error_embed(f"Invalid {label}", f"> {label} must be between `{low}` and `{high}`."))
            return

        update_settings(ctx.guild.id, **{key: value})
        await ctx.reply(embed=success_embed(f"{label} Updated", f"> {label} is now `{value}`{suffix}."))

    # --- ignore list ---

    @commands.command(name="ttsignore", help="Stop reading out a specific member.")
    @commands.guild_only()
    async def ttsignore(self, ctx: commands.Context, member: discord.Member):
        settings = get_settings(ctx.guild.id)
        ignored = set(settings["ignored"])
        if member.id in ignored:
            await ctx.reply(embed=error_embed("Already Ignored", f"> {member.mention} is already ignored."))
            return
        ignored.add(member.id)
        update_settings(ctx.guild.id, ignored=sorted(ignored))
        await ctx.reply(embed=success_embed("Member Ignored", f"> I'll stop reading out {member.mention}."))

    @commands.command(name="ttsunignore", help="Start reading out a member again.")
    @commands.guild_only()
    async def ttsunignore(self, ctx: commands.Context, member: discord.Member):
        settings = get_settings(ctx.guild.id)
        ignored = set(settings["ignored"])
        if member.id not in ignored:
            await ctx.reply(embed=error_embed("Not Ignored", f"> {member.mention} isn't ignored."))
            return
        ignored.discard(member.id)
        update_settings(ctx.guild.id, ignored=sorted(ignored))
        await ctx.reply(embed=success_embed("Member Unignored", f"> I'll read out {member.mention} again."))

    # --- status ---

    @commands.command(name="ttssettings", aliases=["ttsstatus"], help="Show the text-to-speech configuration.")
    @commands.guild_only()
    async def ttssettings(self, ctx: commands.Context):
        settings = get_settings(ctx.guild.id)
        channels = self.bound.get(ctx.guild.id) or set()
        voice_client = ctx.guild.voice_client
        hub = peek_hub(ctx.guild.id)
        ignored = settings["ignored"]

        embed = discord.Embed(
            title="Text-to-Speech",
            description=embed_description(
                "> Reading out messages." if channels else "> Not reading out any channel. Start with `-join` or `-tts on`.",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        embed.add_field(
            name="Session",
            value=(
                f"> **Channels:** {', '.join(f'<#{cid}>' for cid in channels) if channels else '`none`'}\n"
                f"> **Speaking In:** {voice_client.channel.mention if voice_client else '`not connected`'}\n"
                f"> **Queued:** `{hub.speech_backlog if hub else 0}`"
            ),
            inline=False,
        )
        natural = settings["engine"] == ENGINE_NATURAL
        language = settings["language"]
        embed.add_field(
            name="Voice",
            value=(
                f"> **Engine:** `{settings['engine']}`\n"
                + (
                    f"> **Language:** `{NATURAL_LANGUAGES.get(language, language)}` (`{language}`)\n"
                    if natural
                    else f"> **Voice:** `{VOICES.get(settings['voice'], settings['voice'])}` (`{settings['voice']}`)\n"
                )
                + f"> **Speed:** `{settings['rate']}` wpm\n"
                + ("" if natural else f"> **Pitch:** `{settings['pitch']}`\n")
                + f"> **Volume:** `{settings['volume']}`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Ignored",
            value="> " + (", ".join(f"<@{uid}>" for uid in ignored[:15]) if ignored else "`nobody`"),
            inline=False,
        )
        await ctx.reply(embed=brand_footer(embed), allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="ttshelp", help="Show every text-to-speech command.")
    @commands.guild_only()
    async def ttshelp(self, ctx: commands.Context):
        embed = discord.Embed(
            title="Text-to-Speech Commands",
            description="> Every command below also works as a slash command.",
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        embed.add_field(
            name="Session",
            value=(
                "> `-join` — join your voice channel and start reading messages out\n"
                "> `-leave` — leave the voice channel\n"
                "> `-tts [on|off]` — toggle reading out this channel\n"
                "> `-speak <message>` — read one message out\n"
                "> `-ttsskip` — skip what is being read\n"
                "> `-ttsclear` — clear everything queued"
            ),
            inline=False,
        )
        embed.add_field(
            name="Voice",
            value=(
                "> `-ttsengine [natural|espeak]` — show or set the engine\n"
                "> `-ttslang [language]` — show or set the natural voice's accent\n"
                "> `-ttsvoice [name]` — show or set the espeak voice\n"
                "> `-ttsvoices [search]` — list the espeak voices\n"
                "> `-ttsspeed [wpm]` — show or set the speed\n"
                "> `-ttspitch [0-99]` — show or set the pitch (espeak only)\n"
                "> `-ttsvolume [0-200]` — show or set the volume"
            ),
            inline=False,
        )
        embed.add_field(
            name="Members",
            value=(
                "> `-ttsignore @user` — stop reading a member out\n"
                "> `-ttsunignore @user` — start reading them again\n"
                "> `-ttssettings` — show the current configuration"
            ),
            inline=False,
        )
        await ctx.reply(embed=brand_footer(embed))

    # --- events ---

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.guild is None or message.author.bot or message.webhook_id:
            return
        if not self.is_bound(message.guild.id, message.channel.id):
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        settings = get_settings(message.guild.id)
        if message.author.id in set(settings["ignored"]):
            return

        raw = (message.content or "").strip()
        prefixes = self.prefixes()
        if prefixes and raw.startswith(prefixes):
            return

        voice = message.guild.voice_client
        if voice is None or not voice.is_connected():
            self.unbind(message.guild.id)
            return

        latin_only = settings["engine"] != ENGINE_NATURAL
        text = spoken_text(message, latin_only=latin_only)
        if not text:
            return

        # Only name the speaker when it changes, so back-and-forth stays listenable.
        speaker, spoke_at = self.last_speaker.get(message.guild.id, (None, 0.0))
        now = message.created_at.timestamp()
        if speaker != message.author.id or now - spoke_at > SPEAKER_RESET_SECONDS:
            name = clean_for_speech(message.author.display_name, latin_only=latin_only)
            text = f"{name} says, {text}" if name else text
        self.last_speaker[message.guild.id] = (message.author.id, now)

        await self.speak(message.guild, text)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.id == self.bot.user.id and before.channel is not None and after.channel is None:
            self.unbind(member.guild.id)


async def setup(bot):
    if ESPEAK is None:
        logging.warning(
            "espeak-ng is not installed; the natural voice still works, but there is no offline fallback"
        )
    await bot.add_cog(TextToSpeech(bot))
