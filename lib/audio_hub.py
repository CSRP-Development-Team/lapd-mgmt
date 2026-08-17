"""Per-guild audio hub.

discord.py plays exactly one source at a time, so text-to-speech and music would
otherwise fight over the voice client. The hub *is* that single source: it stays
attached for the whole voice session, feeding silence while idle, and mixing speech
over the music (ducking the music) whenever somebody is being read out.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Callable, Optional

import discord
from discord.opus import Encoder

FRAME_SIZE = Encoder.FRAME_SIZE
SILENCE = b"\x00" * FRAME_SIZE
DUCKED_MUSIC_VOLUME = 0.25
MAX_SPEECH_QUEUE = 10

try:  # audioop is deprecated in 3.12 and gone in 3.13
    import audioop
except ImportError:  # pragma: no cover - depends on interpreter version
    audioop = None
    import numpy


def _scale(frame: bytes, factor: float) -> bytes:
    """Multiply a 16-bit PCM frame by ``factor``."""
    if factor == 1.0:
        return frame
    if audioop is not None:
        return audioop.mul(frame, 2, factor)
    samples = numpy.frombuffer(frame, dtype="<i2") * factor
    return numpy.clip(samples, -32768, 32767).astype("<i2").tobytes()


def _mix(first: bytes, second: bytes) -> bytes:
    """Sum two 16-bit PCM frames, clipping instead of wrapping."""
    if len(first) != len(second):
        length = min(len(first), len(second))
        first, second = first[:length], second[:length]
    if audioop is not None:
        return audioop.add(first, second, 2)
    samples = numpy.frombuffer(first, dtype="<i2").astype("<i4") + numpy.frombuffer(second, dtype="<i2")
    return numpy.clip(samples, -32768, 32767).astype("<i2").tobytes()


def _pad(frame: bytes) -> bytes:
    return frame if len(frame) == FRAME_SIZE else frame + b"\x00" * (FRAME_SIZE - len(frame))


class AudioHub(discord.AudioSource):
    """The one source a voice client plays: music underneath, speech on top."""

    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self._lock = threading.Lock()

        self._music: Optional[discord.AudioSource] = None
        self._music_after: Optional[Callable[[Optional[Exception]], None]] = None
        self._music_paused = False

        self._speech: Optional[discord.AudioSource] = None
        self._speech_after: Optional[Callable[[], None]] = None
        self._speech_queue: deque[tuple[discord.AudioSource, Optional[Callable[[], None]]]] = deque()

    # --- music ---

    def play_music(self, source: discord.AudioSource, after: Optional[Callable] = None) -> None:
        with self._lock:
            self._finish_music(None, fire_callback=False)
            self._music = source
            self._music_after = after
            self._music_paused = False

    def stop_music(self) -> None:
        """End the current track; its ``after`` callback still fires."""
        with self._lock:
            self._finish_music(None)

    def pause_music(self) -> bool:
        with self._lock:
            if self._music is None or self._music_paused:
                return False
            self._music_paused = True
            return True

    def resume_music(self) -> bool:
        with self._lock:
            if self._music is None or not self._music_paused:
                return False
            self._music_paused = False
            return True

    @property
    def music_source(self) -> Optional[discord.AudioSource]:
        return self._music

    @property
    def is_music_playing(self) -> bool:
        return self._music is not None and not self._music_paused

    @property
    def is_music_paused(self) -> bool:
        return self._music is not None and self._music_paused

    def _finish_music(self, error: Optional[Exception], fire_callback: bool = True) -> None:
        source, after = self._music, self._music_after
        self._music = None
        self._music_after = None
        self._music_paused = False
        if source is not None:
            try:
                source.cleanup()
            except Exception:
                logging.debug("Music source cleanup failed", exc_info=True)
        if after is not None and fire_callback:
            try:
                after(error)
            except Exception:
                logging.exception("Music after-callback failed")

    # --- speech ---

    def queue_speech(self, source: discord.AudioSource, after: Optional[Callable] = None) -> bool:
        """Queue a spoken clip. Returns False when the backlog is already full."""
        with self._lock:
            if len(self._speech_queue) >= MAX_SPEECH_QUEUE:
                return False
            self._speech_queue.append((source, after))
            return True

    def skip_speech(self) -> bool:
        """Drop the clip being spoken, leaving the rest of the queue alone."""
        with self._lock:
            if self._speech is None:
                return False
            self._finish_speech()
            return True

    def clear_speech(self) -> int:
        """Drop everything queued to be spoken. Returns how many clips were dropped."""
        with self._lock:
            dropped = len(self._speech_queue) + (1 if self._speech is not None else 0)
            self._finish_speech()
            while self._speech_queue:
                source, _ = self._speech_queue.popleft()
                try:
                    source.cleanup()
                except Exception:
                    logging.debug("Speech source cleanup failed", exc_info=True)
            return dropped

    @property
    def speech_backlog(self) -> int:
        return len(self._speech_queue) + (1 if self._speech is not None else 0)

    @property
    def is_speaking(self) -> bool:
        return self._speech is not None or bool(self._speech_queue)

    def _finish_speech(self) -> None:
        source, after = self._speech, self._speech_after
        self._speech = None
        self._speech_after = None
        if source is not None:
            try:
                source.cleanup()
            except Exception:
                logging.debug("Speech source cleanup failed", exc_info=True)
        if after is not None:
            try:
                after()
            except Exception:
                logging.exception("Speech after-callback failed")

    # --- mixing ---

    def _read_music(self) -> bytes:
        if self._music is None or self._music_paused:
            return b""
        try:
            data = self._music.read()
        except Exception as error:
            logging.warning(f"Music source failed in guild {self.guild_id}: {error}")
            self._finish_music(error if isinstance(error, Exception) else None)
            return b""
        if not data:
            self._finish_music(None)
            return b""
        return _pad(data)

    def _read_speech(self) -> bytes:
        while True:
            if self._speech is None:
                if not self._speech_queue:
                    return b""
                self._speech, self._speech_after = self._speech_queue.popleft()
            try:
                data = self._speech.read()
            except Exception as error:
                logging.warning(f"Speech source failed in guild {self.guild_id}: {error}")
                data = b""
            if data:
                return _pad(data)
            self._finish_speech()

    def read(self) -> bytes:
        with self._lock:
            speech = self._read_speech()
            music = self._read_music()
        if speech and music:
            return _mix(_scale(music, DUCKED_MUSIC_VOLUME), speech)
        return speech or music or SILENCE

    def cleanup(self) -> None:
        # Deliberately a no-op: the voice client calls this whenever playback stops
        # (moves, reconnects), and the hub has to survive those. Use close() instead.
        pass

    def close(self) -> None:
        with self._lock:
            self._finish_music(None, fire_callback=False)
        self.clear_speech()


_hubs: dict[int, AudioHub] = {}


def get_hub(guild_id: int) -> AudioHub:
    hub = _hubs.get(guild_id)
    if hub is None:
        hub = AudioHub(guild_id)
        _hubs[guild_id] = hub
    return hub


def peek_hub(guild_id: int) -> Optional[AudioHub]:
    return _hubs.get(guild_id)


def drop_hub(guild_id: int) -> None:
    hub = _hubs.pop(guild_id, None)
    if hub is not None:
        hub.close()


def attach_hub(voice: discord.VoiceClient) -> AudioHub:
    """Make sure ``voice`` is playing this guild's hub, and return it."""
    hub = get_hub(voice.guild.id)
    if voice.source is hub:
        if voice.is_paused():
            voice.resume()
        if voice.is_playing():
            return hub
    elif voice.is_playing() or voice.is_paused():
        voice.stop()
    voice.play(hub)
    return hub
