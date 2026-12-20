from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.database import Database, get_study_date_str
from services.study_tracker import StudyTracker, split_session_by_study_days


def test_study_date_4am_reset_boundary():
    # 01:30 IST on Dec 20 (20:00 UTC Dec 19) -> still belongs to Dec 19 study day!
    dt_before_4am = datetime(2026, 12, 19, 20, 0, tzinfo=timezone.utc)
    assert get_study_date_str(dt_before_4am, tz_name="Asia/Kolkata", reset_hour=4) == "2026-12-19"

    # 04:05 IST on Dec 20 (22:35 UTC Dec 19) -> belongs to Dec 20 study day!
    dt_after_4am = datetime(2026, 12, 19, 22, 35, tzinfo=timezone.utc)
    assert get_study_date_str(dt_after_4am, tz_name="Asia/Kolkata", reset_hour=4) == "2026-12-20"


def test_split_session_across_4am_ist():
    # 03:00 IST to 05:00 IST on Dec 20 (2 hours total: 1h before 4AM, 1h after 4AM)
    start_utc = datetime(2026, 12, 19, 21, 30, tzinfo=timezone.utc)
    end_utc = datetime(2026, 12, 19, 23, 30, tzinfo=timezone.utc)
    slices = split_session_by_study_days(
        started_at=start_utc,
        ended_at=end_utc,
        focus_secs=6000,
        break_secs=1200,
        tz_name="Asia/Kolkata",
        reset_hour=4,
    )
    assert len(slices) == 2
    assert slices[0][0] == "2026-12-19"
    assert slices[1][0] == "2026-12-20"
    assert slices[0][4] + slices[1][4] == 6000
    assert slices[0][5] + slices[1][5] == 1200


@pytest.mark.asyncio
async def test_focus_only_tracking_and_leaderboards(tmp_path: Path):
    db = Database(tmp_path / "tracker.db")
    await db.connect()
    try:
        tracker = StudyTracker(db, join_debounce_secs=0)
        await db.create_room(channel_id=10, guild_id=1, room_name="Study Hall")
        await db.update_room(10, state="focus")
        await db.update_user_prefs(100, display_name="Rahul")
        await db.update_user_prefs(200, display_name="Priya")

        t0 = datetime(2026, 12, 20, 5, 0, tzinfo=timezone.utc)
        await db.upsert_active_session(1, 100, 10, t0.isoformat(), t0.isoformat(), "focus", subject_tag="Pathology")
        await db.upsert_active_session(1, 200, 10, t0.isoformat(), t0.isoformat(), "focus", subject_tag="Medicine")

        # 50 min focus -> transition to break
        t1 = t0 + timedelta(minutes=50)
        await tracker.checkpoint_room(10, "focus", "break", at_utc=t1)
        # 10 min break -> Priya leaves at t2
        t2 = t1 + timedelta(minutes=10)
        await tracker.checkpoint_room(10, "break", "focus", at_utc=t2)
        await tracker.handle_voice_leave(1, 200, at_utc=t2)

        # Rahul stays another 25 min focus then leaves
        t3 = t2 + timedelta(minutes=25)
        await db.update_room(10, state="focus")
        await tracker.handle_voice_leave(1, 100, at_utc=t3)

        # Total leaderboard should show Rahul (75m = 4500s) above Priya (50m = 3000s), excluding breaks!
        ranked = await db.get_focus_leaderboard(1)
        assert len(ranked) == 2
        assert ranked[0]["user_id"] == 100
        assert ranked[0]["focus_secs"] == 4500
        assert ranked[0]["display_name"] == "Rahul"
        assert ranked[1]["user_id"] == 200
        assert ranked[1]["focus_secs"] == 3000
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_startup_reconciliation_closes_stale_sessions(tmp_path: Path):
    db = Database(tmp_path / "reconcile.db")
    await db.connect()
    try:
        tracker = StudyTracker(db, join_debounce_secs=0)
        await db.create_room(channel_id=10, guild_id=1, room_name="Study Hall")
        await db.update_room(10, state="focus")

        past = datetime.now(timezone.utc) - timedelta(minutes=30)
        await db.upsert_active_session(1, 100, 10, past.isoformat(), past.isoformat(), "focus")

        # User 100 is no longer in VC on startup; User 200 IS in VC
        await tracker.reconcile_on_startup({10: [(1, 200)]})

        assert await db.get_active_session(1, 100) is None
        assert await db.get_active_session(1, 200) is not None
        logs = await db.get_focus_leaderboard(1)
        assert len(logs) == 1 and logs[0]["user_id"] == 100 and logs[0]["focus_secs"] >= 1700
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_live_todo_focus_deduction_and_no_double_counting(tmp_path: Path):
    db = Database(tmp_path / "deduct.db")
    await db.connect()
    try:
        tracker = StudyTracker(db, join_debounce_secs=0)
        await db.create_room(channel_id=10, guild_id=1, room_name="Public Hall", is_temporary=False)
        plan = await db.get_or_create_daily_plan(1, 100, "2026-12-20")
        t1 = await db.add_plan_task(int(plan["id"]), "video", "Pharma Lect", "Pharma", total_mins=120)
        t2 = await db.add_plan_task(int(plan["id"]), "qbank", "Path QBank", "Pathology", total_mins=60)

        t0 = datetime(2026, 12, 20, 6, 0, tzinfo=timezone.utc)
        await db.upsert_personal_timer(1, 100, 10, state="focus", linked_task_id=int(t1["id"]))
        await db.upsert_active_session(
            1, 100, 10, t0.isoformat(), t0.isoformat(), "focus",
            subject_tag="Pharma Lect", linked_task_id=int(t1["id"]),
        )

        # Periodic 30m checkpoint flushes 1800s to t1
        t_30 = t0 + timedelta(minutes=30)
        await tracker.checkpoint_all_live(at_utc=t_30)
        fresh_t1 = await db.get_plan_task(int(t1["id"]))
        assert fresh_t1 is not None and fresh_t1["logged_focus_secs"] == 1800

        # Switch mid-session after another 20m focus -> flushes remaining 1200s to t1 (total 3000s), links t2
        t_50 = t_30 + timedelta(minutes=20)
        await tracker.set_subject(1, 100, "Path QBank", linked_task_id=int(t2["id"]), at_utc=t_50)
        fresh_t1 = await db.get_plan_task(int(t1["id"]))
        assert fresh_t1 is not None and fresh_t1["logged_focus_secs"] == 3000

        # User goes on 10m break -> breaks must NOT deduct from t2!
        t_60 = t_50 + timedelta(minutes=10)
        await tracker.checkpoint_user(1, 100, "focus", "break", at_utc=t_50)
        await db.update_personal_timer(1, 100, state="break")
        await tracker.handle_voice_leave(1, 100, at_utc=t_60)

        fresh_t1 = await db.get_plan_task(int(t1["id"]))
        fresh_t2 = await db.get_plan_task(int(t2["id"]))
        assert fresh_t1 is not None and fresh_t1["logged_focus_secs"] == 3000
        assert fresh_t2 is not None and fresh_t2["logged_focus_secs"] == 0
    finally:
        await db.close()
