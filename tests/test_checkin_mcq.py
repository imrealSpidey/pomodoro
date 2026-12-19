from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from db.database import Database
from services.checkin_service import CheckInService, classify_activity_window
from ui.checkin_view import build_checkin_greeting_view, build_night_nudge_view


def test_activity_window_classification():
    from zoneinfo import ZoneInfo
    ist = ZoneInfo("Asia/Kolkata")
    assert classify_activity_window(datetime(2026, 12, 20, 2, 5, tzinfo=ist), reset_hour=4) == "night_nudge"
    assert classify_activity_window(datetime(2026, 12, 19, 23, 30, tzinfo=ist), reset_hour=4) == "night_nudge"
    assert classify_activity_window(datetime(2026, 12, 20, 6, 30, tzinfo=ist), reset_hour=4) == "morning"
    assert classify_activity_window(datetime(2026, 12, 20, 14, 0, tzinfo=ist), reset_hour=4) == "afternoon"
    assert classify_activity_window(datetime(2026, 12, 20, 19, 0, tzinfo=ist), reset_hour=4) == "evening"


@pytest.mark.asyncio
async def test_late_night_2am_sends_sleep_nudge_not_good_morning(tmp_path: Path):
    db = Database(tmp_path / "night.db")
    await db.connect()
    try:
        sent_embeds = []
        checkin_ch = MagicMock(spec=discord.TextChannel)

        async def _send(content=None, embed=None, view=None):
            sent_embeds.append(embed)
            return SimpleNamespace(id=999)

        checkin_ch.send = _send
        guild = SimpleNamespace(id=1, get_channel=lambda cid: checkin_ch if cid == 50 else None)
        member = SimpleNamespace(id=100, bot=False, display_name="Rahul", mention="<@100>")
        await db.update_guild_settings(1, checkin_channel_id=50, timezone="Asia/Kolkata", day_reset_hour=4)

        bot = SimpleNamespace()
        svc = CheckInService(bot, db)  # type: ignore[arg-type]
        svc.checkin_view_factory = build_checkin_greeting_view
        svc.night_nudge_view_factory = build_night_nudge_view

        # 02:05 AM IST on Dec 20 = 20:35 UTC Dec 19
        at_2am_ist = datetime(2026, 12, 19, 20, 35, tzinfo=timezone.utc)
        assert await svc.maybe_trigger_checkin(guild, member, now_utc=at_2am_ist) is True  # type: ignore[arg-type]
        assert len(sent_embeds) == 1
        assert "Getting Late" in sent_embeds[0].title

        # Second message at 02:20 AM does not double-nudge
        assert await svc.maybe_trigger_checkin(guild, member, now_utc=datetime(2026, 12, 19, 20, 50, tzinfo=timezone.utc)) is False  # type: ignore[arg-type]

        # At 09:00 AM IST on Dec 20 = 03:30 UTC Dec 20, genuine Good Morning triggers!
        at_9am_ist = datetime(2026, 12, 20, 3, 30, tzinfo=timezone.utc)
        assert await svc.maybe_trigger_checkin(guild, member, now_utc=at_9am_ist) is True  # type: ignore[arg-type]
        assert len(sent_embeds) == 2
        assert "Good Morning" in sent_embeds[1].title
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_checkin_once_per_day_and_mcq_leaderboard(tmp_path: Path):
    db = Database(tmp_path / "checkin_mcq.db")
    await db.connect()
    try:
        # First check-in today returns True; second returns False (no double-tagging!)
        assert await db.try_create_checkin(1, 100, "2026-12-20") is True
        assert await db.try_create_checkin(1, 100, "2026-12-20") is False
        assert await db.try_create_checkin(1, 100, "2026-12-21") is True

        # MCQ score logging & accuracy ranking
        await db.update_user_prefs(100, display_name="Rahul", mcq_leaderboard_public=1)
        await db.update_user_prefs(200, display_name="Priya", mcq_leaderboard_public=1)
        await db.update_user_prefs(300, display_name="Hidden", mcq_leaderboard_public=0)

        await db.insert_mcq_result(1, 100, None, "2026-12-20", "Pathology", 2, 100, 75, 75.0)
        await db.insert_mcq_result(1, 200, None, "2026-12-20", "Medicine", 2, 100, 82, 82.0)
        await db.insert_mcq_result(1, 300, None, "2026-12-20", "OBG", 1, 50, 49, 98.0)

        lb = await db.get_mcq_leaderboard(1, "2026-12-20", "2026-12-20")
        # User 300 opted private, so only Priya (#1, 82%) and Rahul (#2, 75%) appear
        assert [r["user_id"] for r in lb] == [200, 100]
        assert lb[0]["accuracy_pct"] == 82.0
        assert lb[1]["accuracy_pct"] == 75.0
    finally:
        await db.close()
