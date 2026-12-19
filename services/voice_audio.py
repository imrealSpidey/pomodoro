from __future__ import annotations

import asyncio
import io
import logging
import wave
from pathlib import Path

import discord

from config import AUDIO_DIR

logger = logging.getLogger(__name__)


class VoiceAudioService:
    """Serialized per-guild voice chime player using bundled 48 kHz PCM audio."""

    def __init__(self, audio_dir: Path = AUDIO_DIR):
        self.audio_dir = audio_dir
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._pcm_cache: dict[str, bytes] = {}

    def _get_lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._guild_locks.get(guild_id)
        if lock is None:
            lock = self._guild_locks[guild_id] = asyncio.Lock()
        return lock

    def _load_pcm_bytes(self, stage: str) -> bytes | None:
        filename = "focus_chime.wav" if stage == "focus" else "break_chime.wav"
        if filename in self._pcm_cache:
            return self._pcm_cache[filename]

        path = self.audio_dir / filename
        if not path.exists():
            logger.warning("Audio chime file not found: %s", path)
            return None

        with wave.open(str(path), "rb") as wf:
            if wf.getnchannels() != 2 or wf.getsampwidth() != 2 or wf.getframerate() != 48000:
                logger.warning(
                    "Unexpected WAV format for %s (ch=%s, width=%s, rate=%s); expected 2ch 16-bit 48kHz",
                    path,
                    wf.getnchannels(),
                    wf.getsampwidth(),
                    wf.getframerate(),
                )
            pcm = wf.readframes(wf.getnframes())
        self._pcm_cache[filename] = pcm
        return pcm

    async def play_stage_chime(self, channel: discord.VoiceChannel, stage: str) -> None:
        """Connect briefly to play the stage chime and disconnect cleanly."""
        guild = channel.guild
        me = guild.me
        if me is None:
            return
        perms = channel.permissions_for(me)
        if not (perms.connect and perms.speak):
            return
        # Skip if no human members are listening
        if not any(not m.bot for m in channel.members):
            return

        pcm = self._load_pcm_bytes(stage)
        if not pcm:
            return

        lock = self._get_lock(guild.id)
        async with lock:
            voice_client: discord.VoiceClient | None = None
            try:
                if guild.voice_client is not None:
                    await guild.voice_client.disconnect(force=True)

                voice_client = await asyncio.wait_for(
                    channel.connect(timeout=15.0, reconnect=False),
                    timeout=20.0,
                )

                finished = asyncio.Event()
                loop = asyncio.get_running_loop()

                def _after(err: Exception | None) -> None:
                    if err:
                        logger.warning("Voice playback error in channel %s: %s", channel.id, err)
                    loop.call_soon_threadsafe(finished.set)

                source = discord.PCMAudio(io.BytesIO(pcm))
                voice_client.play(source, after=_after)
                await asyncio.wait_for(finished.wait(), timeout=8.0)
            except asyncio.TimeoutError:
                logger.warning("Voice chime timed out for channel %s", channel.id)
            except (discord.ClientException, discord.HTTPException, OSError) as exc:
                logger.warning("Could not play voice chime in channel %s: %s", channel.id, exc)
            finally:
                try:
                    vc = voice_client or guild.voice_client
                    if vc is not None and vc.is_connected():
                        await vc.disconnect(force=True)
                except Exception:
                    logger.debug("Ignoring disconnect error in channel %s", channel.id, exc_info=True)
