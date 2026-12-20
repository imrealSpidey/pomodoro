from __future__ import annotations

import asyncio
import glob
import io
import logging
import sysconfig
import wave
from pathlib import Path

import discord

from config import AUDIO_DIR

logger = logging.getLogger(__name__)


def _find_candidate_opus_paths() -> list[str]:
    candidates = [
        "libopus.so.0",
        "libopus.so.1",
        "libopus.so",
        "opus",
        "/usr/lib/x86_64-linux-gnu/libopus.so.0",
        "/usr/lib/aarch64-linux-gnu/libopus.so.0",
        "/usr/lib/libopus.so.0",
        "/usr/local/lib/libopus.so.0",
    ]
    roots = [
        sysconfig.get_path("purelib"),
        sysconfig.get_path("platlib"),
        str(Path.home() / ".local" / "lib"),
    ]
    for root in roots:
        if not root:
            continue
        for match in glob.glob(str(Path(root) / "**" / "*libopus*.so*"), recursive=True):
            if match not in candidates:
                candidates.append(match)
    return candidates


def ensure_opus_loaded() -> bool:
    """Attempt to ensure discord.opus is loaded across Windows and slim Linux Docker containers."""
    if discord.opus.is_loaded():
        return True
    try:
        discord.opus._load_default()
        if discord.opus.is_loaded():
            return True
    except Exception:
        pass

    for cand in _find_candidate_opus_paths():
        try:
            discord.opus.load_opus(cand)
            if discord.opus.is_loaded():
                logger.info("Loaded Opus library from %s", cand)
                return True
        except OSError:
            continue
    return discord.opus.is_loaded()


class VoiceAudioService:
    """Serialized per-guild voice chime player using bundled 48 kHz PCM audio."""

    def __init__(self, audio_dir: Path = AUDIO_DIR, settle_secs: float = 0.6):
        self.audio_dir = audio_dir
        self.settle_secs = settle_secs
        self._guild_locks: dict[int, asyncio.Lock] = {}
        self._pcm_cache: dict[str, bytes] = {}
        self._warned_missing_opus: bool = False

    def probe_audio_status(self) -> tuple[bool, str]:
        """Return (is_ready, diagnostic_summary) for audio chimes."""
        if not ensure_opus_loaded():
            return False, "Missing `libopus` shared library in container (`discord.opus.is_loaded() == False`)."
        missing_files = [fn for fn in ("focus_chime.wav", "break_chime.wav") if not (self.audio_dir / fn).exists()]
        if missing_files:
            return False, f"Missing chime audio file(s): {', '.join(missing_files)}"
        return True, "Audio chimes ready (Opus loaded & WAV chimes present)."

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

    async def play_stage_chime(self, channel: discord.VoiceChannel, stage: str) -> bool:
        """Connect briefly to play the stage chime and disconnect cleanly."""
        ok, _ = await self._play_chime_with_status(channel, stage, require_human=True)
        return ok

    async def test_chime(self, channel: discord.VoiceChannel, stage: str = "focus") -> tuple[bool, str]:
        """Diagnostic playback helper triggered from /setup."""
        return await self._play_chime_with_status(channel, stage, require_human=False)

    async def _play_chime_with_status(
        self,
        channel: discord.VoiceChannel,
        stage: str,
        *,
        require_human: bool = True,
    ) -> tuple[bool, str]:
        guild = channel.guild
        me = guild.me
        if me is None:
            return False, "Bot guild member cache not ready."
        perms = channel.permissions_for(me)
        if not (perms.connect and perms.speak):
            return False, f"Missing **Connect** or **Speak** permission in {channel.mention}."
        if require_human and not any(not m.bot for m in channel.members):
            return False, "No human listeners in channel."

        if not ensure_opus_loaded():
            if not self._warned_missing_opus:
                self._warned_missing_opus = True
                logger.warning(
                    "Voice chime skipped: libopus C library is not installed on this system "
                    "(on Linux Docker containers like yolks:python_3.13, libopus0 is needed for discord.py voice audio)."
                )
            return (
                False,
                "`libopus` is not installed in this Linux host container (`discord.opus.is_loaded()` is `False`). "
                "Your host needs `libopus0` installed in the Python image for VC chimes, while DM & text pings still work.",
            )

        pcm = self._load_pcm_bytes(stage)
        if not pcm:
            return False, f"Chime WAV file missing for stage `{stage}`."

        lock = self._get_lock(guild.id)
        async with lock:
            voice_client: discord.VoiceClient | None = None
            try:
                if guild.voice_client is not None:
                    await guild.voice_client.disconnect(force=True)
                    if self.settle_secs > 0:
                        await asyncio.sleep(0.25)

                voice_client = await asyncio.wait_for(
                    channel.connect(timeout=15.0, reconnect=False),
                    timeout=20.0,
                )
                # Give Discord DAVE E2EE + UDP transport a moment to settle before streaming frames
                if self.settle_secs > 0:
                    await asyncio.sleep(self.settle_secs)

                finished = asyncio.Event()
                loop = asyncio.get_running_loop()
                playback_err: list[Exception] = []

                def _after(err: Exception | None) -> None:
                    if err:
                        playback_err.append(err)
                        logger.warning("Voice playback error in channel %s: %s", channel.id, err)
                    loop.call_soon_threadsafe(finished.set)

                source = discord.PCMAudio(io.BytesIO(pcm))
                voice_client.play(source, after=_after)
                await asyncio.wait_for(finished.wait(), timeout=10.0)
                if self.settle_secs > 0:
                    await asyncio.sleep(0.35)
                if playback_err:
                    return False, f"Voice playback callback error: `{playback_err[0]}`"
                return True, f"Played `{stage}` chime cleanly in {channel.mention}!"
            except asyncio.TimeoutError:
                logger.warning("Voice chime timed out for channel %s", channel.id)
                return False, f"Timed out connecting/playing audio in {channel.mention}."
            except (discord.DiscordException, OSError) as exc:
                logger.warning("Could not play voice chime in channel %s: %s", channel.id, exc)
                return False, f"Voice error ({type(exc).__name__}): `{exc}`"
            finally:
                try:
                    vc = voice_client or guild.voice_client
                    if vc is not None and vc.is_connected():
                        await vc.disconnect(force=True)
                except Exception:
                    logger.debug("Ignoring disconnect error in channel %s", channel.id, exc_info=True)
