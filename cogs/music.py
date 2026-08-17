import discord
from discord.ext import commands
from discord import app_commands
import asyncio
import logging
import random
import time
from collections import deque
from typing import Optional

from cogs.helpers import (
    BLANK_COLOR, LAPD_ICON,
    success_embed, error_embed, info_embed, brand_footer, embed_description,
)
from lib.audio_hub import attach_hub, drop_hub, peek_hub
from lib.music_sources import (
    RADIO_STATIONS, Track, find_station, format_duration, radio_track,
    resolve_query, resolve_track, search_options,
)

# Users permitted to end an -ari session.
ARI_END_USER_IDS = {1023342592001310751}


def ari_owner_mention() -> str:
    return " or ".join(f"<@{user_id}>" for user_id in ARI_END_USER_IDS)


IDLE_TIMEOUT = 300
MAX_CONSECUTIVE_FAILURES = 5

FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
# A radio stream has no end, so a dropped connection has to be reopened rather than
# treated as the track finishing.
FFMPEG_LIVE_OPTIONS = f"{FFMPEG_BEFORE_OPTIONS} -reconnect_at_eof 1 -rw_timeout 15000000"

# Ariana Grande's own releases, played by -ari on repeat, forever. Every one is
# resolved with `official_only`, so a remix, cover or sped-up edit is skipped rather
# than played.
ARI_ARTIST = "Ariana Grande"
ARI_SONGS = [
    "Side To Side",
    "Be Alright",
    "thank u, next",
    "7 rings",
    "no tears left to cry",
    "God is a woman",
    "positions",
    "Into You",
    "Dangerous Woman",
    "break up with your girlfriend, i'm bored",
    "34+35",
    "problem",
    "Break Free",
    "One Last Time",
    "bloodline",
    "NASA",
    "Focus",
    "Everyday",
    "The Way",
    "Love Me Harder",
    "needy",
    "imagine",
    "Bang Bang",
    "we can't be friends (wait for your love)",
    "yes, and?",
]


def ffmpeg_source(track: Track) -> discord.FFmpegPCMAudio:
    """FFmpeg reader for a resolved track, carrying yt-dlp's headers through."""
    before_options = FFMPEG_LIVE_OPTIONS if track.is_live else FFMPEG_BEFORE_OPTIONS
    user_agent = (track.http_headers or {}).get("User-Agent")
    if user_agent:
        before_options = f'-user_agent "{user_agent}" {before_options}'
    return discord.FFmpegPCMAudio(track.stream_url, before_options=before_options, options="-vn")


class Player:
    """One playback loop per guild."""

    def __init__(self, cog: "Music", guild: discord.Guild, channel: discord.abc.Messageable):
        self.cog = cog
        self.bot = cog.bot
        self.guild = guild
        self.channel = channel

        self.queue: deque[Track] = deque()
        self.current: Optional[Track] = None
        self.loop_mode = "off"  # off | track | queue
        self.volume = 0.5
        self.ari_mode = False

        self.next = asyncio.Event()
        self.added = asyncio.Event()
        self._skipped = False
        self._failures = 0
        self.task = self.bot.loop.create_task(self.runner())

    # --- queue management ---

    def add(self, *tracks: Track):
        self.queue.extend(tracks)
        self.added.set()

    def refill_ari(self):
        songs = ARI_SONGS[:]
        random.shuffle(songs)
        for title in songs:
            self.queue.append(Track(title=title, artist=ARI_ARTIST, official_only=True))
        self.added.set()

    @property
    def voice(self) -> Optional[discord.VoiceClient]:
        return self.guild.voice_client

    @property
    def hub(self):
        return peek_hub(self.guild.id)

    # --- playback ---

    async def runner(self):
        await self.bot.wait_until_ready()
        try:
            while not self.bot.is_closed():
                self.next.clear()

                if not self.queue:
                    if self.ari_mode:
                        self.refill_ari()
                    else:
                        self.added.clear()
                        try:
                            await asyncio.wait_for(self.added.wait(), timeout=IDLE_TIMEOUT)
                        except asyncio.TimeoutError:
                            await self.notify(info_embed("Disconnected", "Left the voice channel after 5 minutes of inactivity."))
                            return self.bot.loop.create_task(self.cog.destroy_player(self.guild))
                        continue

                track = self.queue.popleft()

                if not await resolve_track(track):
                    self._failures += 1
                    await self.notify(error_embed(
                        "Playback Failed",
                        f"Skipping **{track.display}** — {track.failure or 'no service could stream it'}.",
                    ))
                    if self._failures >= MAX_CONSECUTIVE_FAILURES:
                        self._failures = 0
                        if self.ari_mode:
                            await self.notify(error_embed(
                                "Ari Mode Stopped",
                                embed_description(
                                    "> Ari mode only plays Ariana Grande's own uploads, and none of them could be streamed.",
                                    "> The official releases live on YouTube, which is asking this server to sign in. "
                                    "Point `YTDLP_COOKIES` at an exported `cookies.txt` to restore them.",
                                ),
                            ))
                        else:
                            await self.notify(error_embed("Playback Stopped", "Too many tracks failed to load in a row."))
                        return self.bot.loop.create_task(self.cog.destroy_player(self.guild))
                    await asyncio.sleep(2)
                    continue

                voice = self.voice
                if voice is None or not voice.is_connected():
                    # Ari mode rejoins on its own (see on_voice_state_update), so give it a
                    # moment to come back instead of tearing the player down.
                    voice = await self.wait_for_reconnect() if self.ari_mode else None
                    if voice is None:
                        return self.bot.loop.create_task(self.cog.destroy_player(self.guild))

                source = discord.PCMVolumeTransformer(ffmpeg_source(track), volume=self.volume)
                self.current = track
                self._failures = 0
                hub = attach_hub(voice)
                hub.play_music(source, after=lambda error: self.bot.loop.call_soon_threadsafe(self.next.set))
                await self.notify(self.now_playing_embed(track))

                await self.next.wait()

                if not self._skipped:
                    if track.is_live:
                        # A live stream only "finishes" when the connection drops, so
                        # put it straight back on to reconnect.
                        track.stream_url = track.origin_url if track.source == "radio" else None
                        self.queue.appendleft(track)
                    elif self.loop_mode == "track":
                        self.queue.appendleft(track)
                    elif self.loop_mode == "queue":
                        self.queue.append(track)
                self._skipped = False
                self.current = None
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.notify(error_embed("Player Error", f"The player stopped unexpectedly: `{error}`"))
            self.bot.loop.create_task(self.cog.destroy_player(self.guild))

    async def wait_for_reconnect(self, timeout: float = 60) -> Optional[discord.VoiceClient]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            voice = self.voice
            if voice and voice.is_connected():
                return voice
            await asyncio.sleep(1)
        return None

    async def notify(self, embed: discord.Embed):
        if self.channel is None:
            return
        try:
            await self.channel.send(embed=embed)
        except discord.HTTPException:
            pass

    def now_playing_embed(self, track: Track) -> discord.Embed:
        upcoming = self.queue[0].display if self.queue else None
        details = [
            f"> **Duration:** `{'Live' if track.is_live else format_duration(track.duration)}`",
            f"> **Source:** `{track.source_label}`",
        ]
        if track.requester:
            details.append(f"> **Requested By:** {track.requester.mention}")
        if self.loop_mode != "off":
            details.append(f"> **Loop:** `{self.loop_mode}`")
        if self.ari_mode:
            details.append("> **Ari Mode:** `active`")
        if upcoming:
            details.append(f"> **Up Next:** {upcoming}")

        embed = discord.Embed(
            title="Now Playing",
            description=embed_description(f"> {track.link}", "\n".join(details)),
            color=BLANK_COLOR,
        )
        embed.set_author(name=self.guild.name, icon_url=self.guild.icon.url if self.guild.icon else "")
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        return brand_footer(embed)

    def skip(self):
        self._skipped = True
        hub = self.hub
        if hub is not None and hub.music_source is not None:
            hub.stop_music()
        else:
            self.next.set()

    def teardown(self):
        self.ari_mode = False
        self.queue.clear()
        self.task.cancel()


class TrackSelect(discord.ui.Select):
    def __init__(self, cog: "Music", ctx: commands.Context, tracks: list[Track]):
        self.cog = cog
        self.ctx = ctx
        self.tracks = tracks
        super().__init__(
            placeholder="Pick a track to queue...",
            options=[
                discord.SelectOption(
                    label=track.title[:100],
                    description=f"{track.artist} • {format_duration(track.duration)}"[:100],
                    value=str(index),
                )
                for index, track in enumerate(tracks)
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                embed=error_embed("Not Your Search", "Only the person who ran the search can pick a track."),
                ephemeral=True,
            )
            return

        track = self.tracks[int(self.values[0])]
        track.requester = interaction.user
        voice = await self.cog.ensure_voice(self.ctx)
        if voice is None:
            return
        player = self.cog.get_player(self.ctx)
        player.add(track)

        self.disabled = True
        await interaction.response.edit_message(
            embed=success_embed("Added to Queue", f"Queued {track.link} — `#{len(player.queue)}`"),
            view=self.view,
        )


class SearchView(discord.ui.View):
    def __init__(self, cog: "Music", ctx: commands.Context, tracks: list[Track]):
        super().__init__(timeout=60)
        self.add_item(TrackSelect(cog, ctx, tracks))


class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.players: dict[int, Player] = {}

    async def cog_unload(self):
        for guild_id in list(self.players):
            guild = self.bot.get_guild(guild_id)
            if guild:
                await self.destroy_player(guild)

    # --- player lifecycle ---

    def get_player(self, ctx: commands.Context) -> Player:
        player = self.players.get(ctx.guild.id)
        if player is None or player.task.done():
            player = Player(self, ctx.guild, ctx.channel)
            self.players[ctx.guild.id] = player
        else:
            player.channel = ctx.channel
        return player

    async def destroy_player(self, guild: discord.Guild):
        player = self.players.pop(guild.id, None)
        if player:
            player.teardown()
        tts = self.bot.get_cog("TextToSpeech")
        if tts:
            tts.unbind(guild.id)
        drop_hub(guild.id)
        if guild.voice_client:
            try:
                await guild.voice_client.disconnect(force=True)
            except Exception:
                pass

    async def ensure_voice(self, ctx: commands.Context) -> Optional[discord.VoiceClient]:
        """Connect to the author's voice channel, returning None (after replying) on failure."""
        if ctx.author.voice is None or ctx.author.voice.channel is None:
            await ctx.reply(embed=error_embed("Not in Voice Channel", "You need to be in a voice channel to use this command."))
            return None

        channel = ctx.author.voice.channel
        voice = ctx.guild.voice_client
        if voice and voice.is_connected():
            if voice.channel.id != channel.id and not self.is_ari_locked(ctx):
                await voice.move_to(channel)
            attach_hub(voice)
            return voice

        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.connect or not permissions.speak:
            await ctx.reply(embed=error_embed("Missing Permissions", f"I can't connect to or speak in {channel.mention}."))
            return None

        try:
            voice = await channel.connect(self_deaf=True)
        except Exception as error:
            await ctx.reply(embed=error_embed("Connection Failed", f"Could not join {channel.mention}: `{error}`"))
            return None

        attach_hub(voice)
        return voice

    # --- ari mode guards ---

    def is_ari_locked(self, ctx: commands.Context) -> bool:
        player = self.players.get(ctx.guild.id)
        return bool(player and player.ari_mode and ctx.author.id not in ARI_END_USER_IDS)

    async def ari_block(self, ctx: commands.Context) -> bool:
        """Reply and return True when an -ari session blocks this command."""
        if not self.is_ari_locked(ctx):
            return False
        await ctx.reply(
            embed=error_embed(
                "Ari Mode Active",
                embed_description(
                    "> Ariana Grande is playing and will not stop.",
                    f"> Only {ari_owner_mention()} can end it with `-endari`.",
                ),
            )
        )
        return True

    async def require_player(self, ctx: commands.Context) -> Optional[Player]:
        player = self.players.get(ctx.guild.id)
        if player is None or ctx.guild.voice_client is None:
            await ctx.reply(embed=error_embed("Not Connected", "I'm not playing anything in this server."))
            return None
        return player

    # --- commands ---

    @commands.command(name="join", aliases=["summon", "connect"], help="Join your voice channel and read out messages.")
    @commands.guild_only()
    async def join(self, ctx: commands.Context):
        if await self.ari_block(ctx):
            return
        voice = await self.ensure_voice(ctx)
        if voice is None:
            return
        self.get_player(ctx)

        details = [f"> Joined {voice.channel.mention}."]
        tts = self.bot.get_cog("TextToSpeech")
        # Bind the voice channel's own chat as well, so it reads out whichever of the
        # two people actually type in.
        if tts and tts.bind(ctx.guild.id, ctx.channel.id, voice.channel.id):
            channels = {ctx.channel.mention, voice.channel.mention}
            details.append(
                f"> Reading out messages sent in {' and '.join(sorted(channels))}. Turn it off with `-tts off`."
            )
        await ctx.reply(embed=success_embed("Connected", "\n".join(details)))

    @commands.command(name="leave", aliases=["dc", "disconnect"], help="Leave the voice channel and clear the queue.")
    @commands.guild_only()
    async def leave(self, ctx: commands.Context):
        if await self.ari_block(ctx):
            return
        if ctx.guild.voice_client is None:
            await ctx.reply(embed=error_embed("Not Connected", "I'm not connected to a voice channel."))
            return
        await self.destroy_player(ctx.guild)
        await ctx.reply(embed=success_embed("Disconnected", "Left the voice channel and cleared the queue."))

    @commands.hybrid_command(name="play", aliases=["p"], description="Play from YouTube, Spotify, Apple Music, SoundCloud, or radio.")
    @app_commands.describe(query="A song name, a radio station, or a YouTube/Spotify/Apple Music/SoundCloud link.")
    @commands.guild_only()
    async def play(self, ctx: commands.Context, *, query: str):
        if await self.ari_block(ctx):
            return

        voice = await self.ensure_voice(ctx)
        if voice is None:
            return

        await ctx.defer()
        resolution = await resolve_query(query, ctx.author)
        if not resolution.tracks:
            await ctx.reply(embed=error_embed("Nothing Found", resolution.error or "Could not find anything for that query."))
            return

        player = self.get_player(ctx)

        if len(resolution.tracks) > 1:
            position = len(player.queue) + 1
            player.add(*resolution.tracks)
            embed = discord.Embed(
                title=f"{resolution.kind.title()} Queued",
                description=embed_description(
                    f"> Added `{len(resolution.tracks)}` tracks from **{resolution.name or resolution.source_label}**.",
                    (
                        f"> **Source:** `{resolution.source_label}`\n"
                        f"> **First Track:** {resolution.tracks[0].display}\n"
                        f"> **Position:** `#{position}`"
                    ),
                ),
                color=BLANK_COLOR,
            )
            embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
            if resolution.tracks[0].thumbnail:
                embed.set_thumbnail(url=resolution.tracks[0].thumbnail)
            await ctx.reply(embed=brand_footer(embed))
            return

        track = resolution.tracks[0]
        was_idle = not player.queue and player.current is None
        player.add(track)
        if was_idle:
            await ctx.reply(embed=success_embed("Queued", f"Loading **{track.display}**..."))
            return

        embed = discord.Embed(
            title="Added to Queue",
            description=embed_description(
                f"> {track.link}",
                (
                    f"> **Duration:** `{format_duration(track.duration)}`\n"
                    f"> **Source:** `{track.source_label}`\n"
                    f"> **Position:** `#{len(player.queue)}`\n"
                    f"> **Requested By:** {ctx.author.mention}"
                ),
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        await ctx.reply(embed=brand_footer(embed))

    @commands.command(name="radio", aliases=["stations"], help="Play a live radio station.")
    @commands.guild_only()
    async def radio(self, ctx: commands.Context, *, station: Optional[str] = None):
        if station is None:
            lines = "\n".join(
                f"> **{details['name']}** — `{details['genre']}` · `-radio {key}`"
                for key, details in RADIO_STATIONS.items()
            )
            embed = discord.Embed(
                title="Radio Stations",
                description=embed_description(f"> `{len(RADIO_STATIONS)}` stations available.", lines),
                color=BLANK_COLOR,
            )
            embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
            await ctx.reply(embed=brand_footer(embed))
            return

        if await self.ari_block(ctx):
            return

        found = find_station(station)
        if found is None:
            await ctx.reply(
                embed=error_embed(
                    "Unknown Station",
                    f"> No station matches **{station}**.\n> Run `-radio` to see the full list.",
                )
            )
            return

        voice = await self.ensure_voice(ctx)
        if voice is None:
            return

        key, details = found
        track = radio_track(key, details, ctx.author)
        player = self.get_player(ctx)
        # A station plays until it is stopped, so it replaces whatever is queued
        # rather than waiting behind it.
        player.queue.clear()
        player.loop_mode = "off"
        player.add(track)
        player.skip()

        embed = discord.Embed(
            title="Radio Tuned",
            description=embed_description(
                f"> Now playing **{details['name']}**.",
                (
                    f"> **Genre:** `{details['genre']}`\n"
                    f"> **Channel:** {voice.channel.mention}\n"
                    f"> **Requested By:** {ctx.author.mention}"
                ),
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        await ctx.reply(embed=brand_footer(embed))

    @commands.command(name="search", help="Search YouTube and SoundCloud and pick which result to queue.")
    @commands.guild_only()
    async def search(self, ctx: commands.Context, *, query: str):
        if await self.ari_block(ctx):
            return
        await ctx.defer()
        tracks = await search_options(query, limit=5, requester=ctx.author)
        if not tracks:
            await ctx.reply(embed=error_embed("Nothing Found", "Could not find anything for that search."))
            return

        lines = "\n".join(
            f"**{index}.** {track.link} — `{format_duration(track.duration)}`"
            for index, track in enumerate(tracks, start=1)
        )
        embed = discord.Embed(
            title="Search Results",
            description=embed_description(f"> Results for **{query}**.", lines),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        await ctx.reply(embed=brand_footer(embed), view=SearchView(self, ctx, tracks))

    @commands.hybrid_command(name="skip", aliases=["s", "next"], description="Skip the current song.")
    @commands.guild_only()
    async def skip(self, ctx: commands.Context):
        player = await self.require_player(ctx)
        if player is None:
            return
        if player.current is None:
            await ctx.reply(embed=error_embed("Nothing Playing", "No song is currently playing."))
            return
        skipped = player.current
        player.skip()
        await ctx.reply(embed=success_embed("Song Skipped", f"Skipped **{skipped.display}**."))

    @commands.command(name="pause", help="Pause playback.")
    @commands.guild_only()
    async def pause(self, ctx: commands.Context):
        if await self.ari_block(ctx):
            return
        hub = peek_hub(ctx.guild.id)
        if hub and hub.pause_music():
            await ctx.reply(embed=success_embed("Playback Paused", "Playback has been paused."))
        else:
            await ctx.reply(embed=error_embed("Nothing Playing", "No song is currently playing."))

    @commands.command(name="resume", aliases=["unpause"], help="Resume playback.")
    @commands.guild_only()
    async def resume(self, ctx: commands.Context):
        hub = peek_hub(ctx.guild.id)
        if hub and hub.resume_music():
            await ctx.reply(embed=success_embed("Playback Resumed", "Playback has been resumed."))
        else:
            await ctx.reply(embed=error_embed("Nothing Paused", "No song is currently paused."))

    @commands.hybrid_command(name="stop", description="Stop playback, clear the queue, and disconnect.")
    @commands.guild_only()
    async def stop(self, ctx: commands.Context):
        if await self.ari_block(ctx):
            return
        if ctx.guild.voice_client is None:
            await ctx.reply(embed=error_embed("Not Connected", "I'm not connected to a voice channel."))
            return
        await self.destroy_player(ctx.guild)
        await ctx.reply(embed=success_embed("Playback Stopped", "Stopped playback and cleared the queue."))

    @commands.hybrid_command(name="queue", aliases=["q"], description="Show the current song queue.")
    @commands.guild_only()
    async def queue(self, ctx: commands.Context):
        player = self.players.get(ctx.guild.id)
        if player is None or (not player.queue and player.current is None):
            await ctx.reply(embed=info_embed("Song Queue", "The queue is empty."))
            return

        lines = []
        if player.current:
            lines.append(
                f"**Now Playing**\n> {player.current.link} — "
                f"`{'Live' if player.current.is_live else format_duration(player.current.duration)}`"
            )
        upcoming = list(player.queue)[:10]
        if upcoming:
            lines.append(
                "\n".join(
                    f"**{index}.** {track.link} — `{'Live' if track.is_live else format_duration(track.duration)}`"
                    for index, track in enumerate(upcoming, start=1)
                )
            )

        embed = discord.Embed(title="Song Queue", description=embed_description(*lines), color=BLANK_COLOR)
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        total = len(player.queue)
        footer = f"{total} song{'s' if total != 1 else ''} in queue"
        if total > 10:
            footer += " (showing first 10)"
        embed.set_footer(text=f"{footer} • LAPD Management", icon_url=LAPD_ICON)
        await ctx.reply(embed=embed)

    @commands.command(name="nowplaying", aliases=["np", "current"], help="Show the currently playing song.")
    @commands.guild_only()
    async def nowplaying(self, ctx: commands.Context):
        player = self.players.get(ctx.guild.id)
        if player is None or player.current is None:
            await ctx.reply(embed=info_embed("Now Playing", "No song is currently playing."))
            return
        await ctx.reply(embed=player.now_playing_embed(player.current))

    @commands.command(name="loop", aliases=["repeat"], help="Loop the current track or the whole queue.")
    @commands.guild_only()
    async def loop(self, ctx: commands.Context, mode: Optional[str] = None):
        player = await self.require_player(ctx)
        if player is None:
            return
        if mode is None:
            mode = "track" if player.loop_mode == "off" else "off"
        mode = mode.lower()
        if mode not in ("off", "track", "queue"):
            await ctx.reply(embed=error_embed("Invalid Mode", "Choose one of `off`, `track`, or `queue`."))
            return
        player.loop_mode = mode
        await ctx.reply(embed=success_embed("Loop Updated", f"Loop mode is now `{mode}`."))

    @commands.command(name="shuffle", help="Shuffle the queue.")
    @commands.guild_only()
    async def shuffle(self, ctx: commands.Context):
        player = await self.require_player(ctx)
        if player is None:
            return
        if len(player.queue) < 2:
            await ctx.reply(embed=error_embed("Not Enough Songs", "There aren't enough songs queued to shuffle."))
            return
        tracks = list(player.queue)
        random.shuffle(tracks)
        player.queue = deque(tracks)
        await ctx.reply(embed=success_embed("Queue Shuffled", f"Shuffled `{len(tracks)}` songs."))

    @commands.command(name="removesong", aliases=["rmsong"], help="Remove a song from the queue by its position.")
    @commands.guild_only()
    async def removesong(self, ctx: commands.Context, position: int):
        if await self.ari_block(ctx):
            return
        player = await self.require_player(ctx)
        if player is None:
            return
        if position < 1 or position > len(player.queue):
            await ctx.reply(embed=error_embed("Invalid Position", f"Pick a position between `1` and `{len(player.queue)}`."))
            return
        track = player.queue[position - 1]
        del player.queue[position - 1]
        await ctx.reply(embed=success_embed("Song Removed", f"Removed **{track.display}** from the queue."))

    @commands.command(name="clear", help="Clear the queue without disconnecting.")
    @commands.guild_only()
    async def clear(self, ctx: commands.Context):
        if await self.ari_block(ctx):
            return
        player = await self.require_player(ctx)
        if player is None:
            return
        count = len(player.queue)
        player.queue.clear()
        await ctx.reply(embed=success_embed("Queue Cleared", f"Removed `{count}` song{'s' if count != 1 else ''} from the queue."))

    @commands.command(name="volume", aliases=["vol"], help="Set playback volume (1-200).")
    @commands.guild_only()
    async def volume(self, ctx: commands.Context, percent: Optional[int] = None):
        player = await self.require_player(ctx)
        if player is None:
            return
        if percent is None:
            await ctx.reply(embed=info_embed("Volume", f"Volume is currently `{int(player.volume * 100)}%`."))
            return
        if await self.ari_block(ctx):
            return
        if not 1 <= percent <= 200:
            await ctx.reply(embed=error_embed("Invalid Volume", "Volume must be between `1` and `200`."))
            return
        player.volume = percent / 100
        hub = peek_hub(ctx.guild.id)
        source = hub.music_source if hub else None
        if isinstance(source, discord.PCMVolumeTransformer):
            source.volume = player.volume
        await ctx.reply(embed=success_embed("Volume Updated", f"Volume set to `{percent}%`."))

    # --- ari mode ---

    @commands.command(name="ari", help="Play Ariana Grande on repeat until it is ended.")
    @commands.guild_only()
    async def ari(self, ctx: commands.Context):
        player = self.players.get(ctx.guild.id)
        if player and player.ari_mode:
            await ctx.reply(
                embed=info_embed(
                    "Ari Mode Already Active",
                    f"Ariana Grande is already on repeat. Only {ari_owner_mention()} can end it with `-endari`.",
                )
            )
            return

        voice = await self.ensure_voice(ctx)
        if voice is None:
            return

        player = self.get_player(ctx)
        player.queue.clear()
        player.loop_mode = "off"
        player.ari_mode = True
        player.refill_ari()
        player.skip()

        embed = discord.Embed(
            title="Ari Mode Activated",
            description=embed_description(
                "> Now playing **Side To Side**, **Be Alright**, and every other Ariana Grande hit on repeat, non-stop.\n"
                "> Official releases only — remixes, covers and sped-up edits are skipped.",
                f"> This will not stop until {ari_owner_mention()} runs `-endari`.",
            ),
            color=BLANK_COLOR,
        )
        embed.set_author(name=ctx.guild.name, icon_url=ctx.guild.icon.url if ctx.guild.icon else "")
        await ctx.reply(embed=brand_footer(embed))

    @commands.command(name="endari", help="End the Ariana Grande session.")
    @commands.guild_only()
    async def endari(self, ctx: commands.Context):
        if ctx.author.id not in ARI_END_USER_IDS:
            await ctx.reply(
                embed=error_embed(
                    "Not Permitted",
                    f"Only {ari_owner_mention()} can end Ari mode.",
                )
            )
            return

        player = self.players.get(ctx.guild.id)
        if player is None or not player.ari_mode:
            await ctx.reply(embed=error_embed("Not Active", "Ari mode isn't running in this server."))
            return

        await self.destroy_player(ctx.guild)
        await ctx.reply(embed=success_embed("Ari Mode Ended", "Stopped the Ariana Grande marathon and disconnected."))

    # --- events ---

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.id != self.bot.user.id:
            return
        player = self.players.get(member.guild.id)
        if player is None or before.channel is None or after.channel is not None:
            return

        # Ari mode is non-stop: rejoin if the bot gets disconnected. The player loop is
        # already waiting on the voice client, so it resumes as soon as we are back.
        if player.ari_mode:
            await asyncio.sleep(3)
            if member.guild.voice_client is None and player.ari_mode:
                try:
                    voice = await before.channel.connect(self_deaf=True)
                    # The stream we were mid-way through died with the old connection,
                    # so end it and let the player loop start the next song.
                    attach_hub(voice).stop_music()
                except Exception as error:
                    logging.warning(f"Ari mode failed to rejoin {before.channel}: {error}")
            return

        await self.destroy_player(member.guild)


async def setup(bot):
    await bot.add_cog(Music(bot))
