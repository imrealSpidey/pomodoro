from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest

from db.database import Database, get_study_date_str
from services.checkin_service import CheckInService, classify_activity_window
from ui.checkin_view import build_checkin_greeting_view, build_night_nudge_view, build_task_reminder_view
from ui.leaderboard_view import MCQ_ACCURACY_MIN_QUESTIONS


def test_activity_window_classification_midnight_threshold():
    ist = ZoneInfo("Asia/Kolkata")
    # 11:30 PM is still daytime evening (12:00 AM starts the midnight sleep reminder)
    assert classify_activity_window(datetime(2026, 12, 21, 23, 30, tzinfo=ist), reset_hour=4) == "evening"
    assert classify_activity_window(datetime(2026, 12, 22, 0, 10, tzinfo=ist), reset_hour=4) == "night_nudge"
    assert classify_activity_window(datetime(2026, 12, 22, 2, 5, tzinfo=ist), reset_hour=4) == "night_nudge"
    # Even when day_reset_hour == 0, 12:00 AM - 3:59 AM still triggers sleep reminder
    assert classify_activity_window(datetime(2026, 12, 22, 1, 30, tzinfo=ist), reset_hour=0) == "night_nudge"
    assert classify_activity_window(datetime(2026, 12, 21, 6, 30, tzinfo=ist), reset_hour=4) == "morning"
    assert classify_activity_window(datetime(2026, 12, 21, 14, 0, tzinfo=ist), reset_hour=4) == "afternoon"


@pytest.mark.asyncio
async def test_midnight_sleep_nudge_vc_sweep_and_bulk_defer(tmp_path: Path):
    db = Database(tmp_path / "night.db")
    await db.connect()
    try:
        sent_embeds = []
        checkin_ch = MagicMock(spec=discord.TextChannel)

        async def _send(content=None, embed=None, view=None):
            sent_embeds.append(embed)
            return SimpleNamespace(id=999)

        checkin_ch.send = _send
        member = SimpleNamespace(id=100, bot=False, display_name="Rahul", mention="<@100>")
        guild = SimpleNamespace(
            id=1,
            name="FMGE Guild",
            get_channel=lambda cid: checkin_ch if cid == 50 else None,
            get_member=lambda uid: member if uid == 100 else None,
        )
        await db.update_guild_settings(1, checkin_channel_id=50, timezone="Asia/Kolkata", day_reset_hour=4)

        bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 1 else None, get_user=lambda uid: None)
        svc = CheckInService(bot, db)  # type: ignore[arg-type]
        svc.checkin_view_factory = build_checkin_greeting_view
        svc.night_nudge_view_factory = build_night_nudge_view

        # Active VC student at 12:15 AM IST (= 18:45 UTC previous day)
        at_midnight_15 = datetime(2026, 12, 21, 18, 45, tzinfo=timezone.utc)
        await db.upsert_active_session(
            1, 100, 10, at_midnight_15.isoformat(), at_midnight_15.isoformat(), "focus"
        )
        nudged = await svc.run_midnight_vc_sleep_sweep(now_utc=at_midnight_15)
        assert nudged == 1
        assert len(sent_embeds) == 1
        assert "Past Midnight" in sent_embeds[0].title

        # Subsequent text message at 02:05 AM IST does NOT double-nudge
        at_2am_ist = datetime(2026, 12, 21, 20, 35, tzinfo=timezone.utc)
        assert await svc.maybe_trigger_checkin(guild, member, now_utc=at_2am_ist) is False  # type: ignore[arg-type]

        # At 09:00 AM IST next morning (= 03:30 UTC Dec 22), Good Morning triggers once
        at_9am_ist = datetime(2026, 12, 22, 3, 30, tzinfo=timezone.utc)
        assert await svc.maybe_trigger_checkin(guild, member, now_utc=at_9am_ist) is True  # type: ignore[arg-type]
        assert len(sent_embeds) == 2
        assert "Good Morning" in sent_embeds[1].title

        # Verify bulk_defer_pending_tasks moves Today's pending tasks to Tomorrow cleanly
        plan_today = await db.get_or_create_daily_plan(1, 100, "2026-12-21")
        await db.add_plan_task(int(plan_today["id"]), "custom", "Pending Task 1", "Pathology", total_mins=60)
        await db.add_plan_task(int(plan_today["id"]), "custom", "Done Task 2", "Anatomy", total_mins=30, status="done")
        moved = await db.bulk_defer_pending_tasks(1, 100, "2026-12-21", "2026-12-22")
        assert moved == 1
        tmrw_plan = await db.get_daily_plan(1, 100, "2026-12-22")
        assert tmrw_plan is not None
        tmrw_tasks = await db.get_plan_tasks(int(tmrw_plan["id"]))
        assert len(tmrw_tasks) == 1 and tmrw_tasks[0]["title"] == "Pending Task 1"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_opt_in_user_task_reminders_dm_only(tmp_path: Path):
    db = Database(tmp_path / "reminders.db")
    await db.connect()
    try:
        dms: list[dict] = []

        class FakeUser:
            id = 100
            bot = False
            display_name = "Rahul"
            mention = "<@100>"

            async def send(self, embed=None, view=None):
                dms.append({"embed": embed, "view": view})

        user = FakeUser()
        guild = SimpleNamespace(
            id=1,
            name="FMGE Study",
            get_member=lambda uid: user if uid == 100 else None,
        )
        bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 1 else None, get_user=lambda uid: None)
        svc = CheckInService(bot, db)  # type: ignore[arg-type]
        svc.task_reminder_view_factory = build_task_reminder_view

        await db.update_guild_settings(1, timezone="Asia/Kolkata", day_reset_hour=4)
        now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
        plan = await db.get_or_create_daily_plan(1, 100, "2026-12-21")

        # Task 1: due reminder, but user has task_reminders_enabled=0 (default OFF)
        t1 = await db.add_plan_task(
            int(plan["id"]),
            "custom",
            "Revise Renal",
            "Pathology",
            user_reminder_at=(now - timedelta(minutes=5)).isoformat(),
        )
        # Task 2: NO reminder set at all
        await db.add_plan_task(int(plan["id"]), "custom", "No Reminder Task", "Anatomy")

        assert await svc.run_task_reminder_tick(now_utc=now) == 0
        assert len(dms) == 0

        # User opts IN to task reminders -> Task 1 sends ONE private DM, Task 2 never pings!
        await db.update_user_prefs(100, task_reminders_enabled=1)
        assert await svc.run_task_reminder_tick(now_utc=now) == 1
        assert len(dms) == 1
        assert "Revise Renal" in (dms[0]["embed"].title or "")

        # Second tick never repeats
        assert await svc.run_task_reminder_tick(now_utc=now + timedelta(minutes=10)) == 0
        assert len(dms) == 1

        # Task 3: actively studying this task in VC -> skips silently and marks sent
        t3 = await db.add_plan_task(
            int(plan["id"]),
            "custom",
            "Active VC Task",
            "General Surgery",
            user_reminder_at=(now - timedelta(minutes=1)).isoformat(),
        )
        await db.upsert_active_session(
            1, 100, 10, now.isoformat(), now.isoformat(), "focus", linked_task_id=int(t3["id"])
        )
        assert await svc.run_task_reminder_tick(now_utc=now) == 0
        fresh_t3 = await db.get_plan_task(int(t3["id"]))
        assert fresh_t3 is not None and fresh_t3["reminder_sent"] == 1
        assert t1 is not None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_per_topic_mcq_leaderboards_volume_and_accuracy(tmp_path: Path):
    db = Database(tmp_path / "mcq_topic.db")
    await db.connect()
    try:
        await db.update_user_prefs(100, display_name="Rahul", mcq_leaderboard_public=1)
        await db.update_user_prefs(200, display_name="Priya", mcq_leaderboard_public=1)
        await db.update_user_prefs(300, display_name="SmallSample", mcq_leaderboard_public=1)
        await db.update_user_prefs(400, display_name="Hidden", mcq_leaderboard_public=0)

        # Custom topic creation
        t_name, row = await db.add_or_use_custom_topic(1, "Pathology", "BTR Rapid Revision", 100)
        assert t_name == "BTR Rapid Revision" and row is not None

        # Rahul: 50 MCQs Pathology (Neoplasia) @ 80%, 30 MCQs Surgery @ 90%
        await db.insert_mcq_result(1, 100, None, "2026-12-21", "Pathology", 1, 50, 40, 80.0, topic="Neoplasia")
        await db.insert_mcq_result(1, 100, None, "2026-12-21", "Surgery", 1, 30, 27, 90.0, topic="Breast")
        # Priya: 20 MCQs Pathology (Neoplasia) @ 90%
        await db.insert_mcq_result(1, 200, None, "2026-12-21", "Pathology", 1, 20, 18, 90.0, topic="Neoplasia")
        # SmallSample: 5/5 (100%) on Pathology (Neoplasia) -> qualifies on volume, NOT on Accuracy (min 10)
        await db.insert_mcq_result(1, 300, None, "2026-12-21", "Pathology", 1, 5, 5, 100.0, topic="Neoplasia")
        # Hidden: private user
        await db.insert_mcq_result(1, 400, None, "2026-12-21", "Pathology", 1, 50, 49, 98.0, topic="Neoplasia")

        # Accuracy tab with min_questions=10 for Pathology -> Neoplasia: Priya (90%) > Rahul (80%), SmallSample excluded
        acc_lb = await db.get_mcq_leaderboard(
            1,
            "2026-12-21",
            "2026-12-21",
            subject="Pathology",
            topic="Neoplasia",
            sort_by="accuracy",
            min_questions=MCQ_ACCURACY_MIN_QUESTIONS,
        )
        assert [r["user_id"] for r in acc_lb] == [200, 100]

        # Volume tab (no minimum): Rahul (50) > Priya (20) > SmallSample (5)
        vol_lb = await db.get_mcq_leaderboard(
            1,
            "2026-12-21",
            "2026-12-21",
            subject="Pathology",
            topic="Neoplasia",
            sort_by="volume",
            min_questions=0,
        )
        assert [r["user_id"] for r in vol_lb] == [100, 200, 300]

        # Legacy "Surgery" normalized cleanly into "General Surgery"
        surg_lb = await db.get_mcq_leaderboard(1, subject="General Surgery", sort_by="volume")
        assert [(r["user_id"], r["total_questions"]) for r in surg_lb] == [(100, 30)]
    finally:
        await db.close()
