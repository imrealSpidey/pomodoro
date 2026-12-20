from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from services.voice_audio import VoiceAudioService


@pytest.mark.asyncio
async def test_voice_audio_probe_and_missing_opus_graceful(monkeypatch):
    audio = VoiceAudioService(settle_secs=0.0)
    monkeypatch.setattr("services.voice_audio.ensure_opus_loaded", lambda: False)
    ok, msg = audio.probe_audio_status()
    assert ok is False
    assert "libopus" in msg

    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=999), voice_client=None)
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = 10
    ch.guild = guild
    ch.mention = "<#10>"
    ch.members = [SimpleNamespace(bot=False)]
    ch.permissions_for = lambda m: SimpleNamespace(connect=True, speak=True)

    played, detail = await audio.test_chime(ch, stage="focus")
    assert played is False
    assert "libopus" in detail


@pytest.mark.asyncio
async def test_voice_audio_plays_when_opus_loaded(monkeypatch):
    audio = VoiceAudioService(settle_secs=0.0)
    monkeypatch.setattr("services.voice_audio.ensure_opus_loaded", lambda: True)
    ok, _ = audio.probe_audio_status()
    assert ok is True

    events = []

    class FakeVC:
        def is_connected(self):
            return True

        def play(self, source, after=None):
            events.append(("play", type(source).__name__))
            if after:
                after(None)

        async def disconnect(self, force=False):
            events.append(("disconnect", force))

    async def fake_connect(timeout=15.0, reconnect=False):
        events.append(("connect", reconnect))
        return FakeVC()

    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=999), voice_client=None)
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = 10
    ch.guild = guild
    ch.mention = "<#10>"
    ch.members = [SimpleNamespace(bot=False)]
    ch.permissions_for = lambda m: SimpleNamespace(connect=True, speak=True)
    ch.connect = fake_connect

    played, detail = await audio.test_chime(ch, stage="focus")
    assert played is True
    assert "Played" in detail
    assert events == [("connect", False), ("play", "PCMAudio"), ("disconnect", True)]
