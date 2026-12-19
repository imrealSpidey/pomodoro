from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from db.database import Database
from services.card_renderer import render_timer_card
from services.study_tracker import StudyTracker
from services.timer_engine import ChannelRenameLimiter, TimerEngine, format_vc_status_name
from services.voice_audio import VoiceAudioService


def test_channel_rename_rate_limiter():
    limiter = ChannelRenameLimiter(window_secs=600, max_renames=2)
    t0 = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)

    assert limiter.can_rename_now(123, t0) == (True, 0.0)
    limiter.record_rename(123, t0)
    assert limiter.can_rename_now(123, t0 + timedelta(seconds=30)) == (True, 0.0)
    limiter.record_rename(123, t0 + timedelta(seconds=30))

    can_third, wait = limiter.can_rename_now(123, t0 + timedelta(seconds=60))
    assert can_third is False
    assert wait > 500

    # After window passes, quota opens back up
    assert limiter.can_rename_now(123, t0 + timedelta(seconds=605))[0] is True


def test_vc_status_name_formatting():
    room = {"room_name": "Study Hall", "focus_mins": 50, "break_mins": 10, "state": "focus"}
    assert "Focus (50/10)" in format_vc_status_name(room)
    room["state"] = "break"
    assert "Break (50/10)" in format_vc_status_name(room)
    room["state"] = "paused"
    assert "Paused (50/10)" in format_vc_status_name(room)
    room["state"] = "idle"
    assert format_vc_status_name(room) == "Study Hall"


@pytest.mark.asyncio
async def test_pause_resume_and_card_render(tmp_path: Path):
    db = Database(tmp_path / "timer.db")
    await db.connect()
    try:
        bot = SimpleNamespace(get_channel=lambda cid: None, get_guild=lambda gid: None)
        tracker = StudyTracker(db, join_debounce_secs=0)
        audio = VoiceAudioService()
        engine = TimerEngine(bot, db, tracker, audio)  # type: ignore[arg-type]

        await db.create_room(channel_id=777, guild_id=1, room_name="Test Room", focus_mins=50, break_mins=10)
        await engine.start_room(777)
        room = await db.get_room(777)
        assert room is not None and room["state"] == "focus"

        assert await engine.pause_room(777) is True
        paused = await db.get_room(777)
        assert paused is not None
        assert paused["state"] == "paused"
        assert paused["paused_from_state"] == "focus"
        assert 2900 <= paused["paused_remaining_secs"] <= 3000

        assert await engine.resume_room(777) is True
        resumed = await db.get_room(777)
        assert resumed is not None and resumed["state"] == "focus"
        engine.cleanup_room_runtime(777)

        # Render a PNG status card cleanly
        png = await render_timer_card(
            room_name="Study Hall",
            state="focus",
            paused_from_state=None,
            pattern_str="50/10",
            remaining_secs=2400,
            total_stage_secs=3000,
            cycle_count=2,
            participants=[{"name": "Rahul", "subject": "Pathology", "focus_secs": 5400}],
        )
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_jtc_start_posts_panel_even_before_gateway_cache_syncs(tmp_path: Path):
    db = Database(tmp_path / "jtc_cache.db")
    await db.connect()
    try:
        sent_payloads = []
        vc = MagicMock(spec=discord.VoiceChannel)
        vc.id = 888
        vc.name = "Rahul's Study"
        vc.members = []
        vc.guild = SimpleNamespace(me=None)

        async def _send(**kwargs):
            sent_payloads.append(kwargs)
            return SimpleNamespace(id=4321)

        vc.send = _send

        # Simulate gateway cache NOT having channel 888 yet (get_channel returns None!)
        bot = SimpleNamespace(get_channel=lambda cid: None, get_guild=lambda gid: None)
        tracker = StudyTracker(db, join_debounce_secs=0)
        audio = VoiceAudioService()
        engine = TimerEngine(bot, db, tracker, audio)  # type: ignore[arg-type]

        await db.create_room(
            channel_id=888,
            guild_id=1,
            room_name="Rahul's Study",
            is_temporary=True,
            owner_id=42,
            is_locked=True,
            voice_alerts=False,
            rename_channel=False,
        )
        await engine.start_room(888, channel=vc, welcome_owner_id=42)
        engine.cleanup_room_runtime(888)

        assert len(sent_payloads) == 1
        assert "<@42>" in sent_payloads[0]["content"]
        assert sent_payloads[0]["file"] is not None
    finally:
        await db.close()
