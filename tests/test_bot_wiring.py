from types import SimpleNamespace
from pathlib import Path
import pytest

from bot import COGS, StudyBot
from config import Config
from ui.checkin_view import (
    CheckInButton,
    StartLateButton,
    TaskLateButton,
    build_checkin_greeting_view,
    build_night_nudge_view,
    build_start_late_view,
    build_task_late_view,
)
from ui.planner_view import (
    ChooseStartTimeView,
    ConfigureMealsView,
    ConfirmCompleteTaskView,
    ConfirmResetPlanView,
    PlannerView,
    PostCustomCompleteView,
    PostQBankCompleteView,
    PostVideoCompleteView,
    RoutineOptionsView,
    TaskActionView,
    build_planner_embed,
)
from ui.setup_view import (
    CamRoomConfigView,
    EditPublicRoomView,
    HubButton,
    PublicRoomsConfigView,
    SetupWizardView,
    build_pinned_hub_view,
)
from ui.timer_view import (
    PersonalButton,
    PomoButton,
    build_individual_roster_view,
    build_join_prompt_view,
    build_phase_alert_view,
    build_timer_view,
)


@pytest.mark.asyncio
async def test_bot_wiring_commands_and_views(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "wiring.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        bot.add_dynamic_items(PomoButton, PersonalButton, CheckInButton, StartLateButton, TaskLateButton, HubButton)
        for ext in COGS:
            await bot.load_extension(ext)

        cmds = sorted(c.name for c in bot.tree.get_commands())
        assert cmds == ["leaderboard", "plan", "profile", "setup", "stats", "subject", "timer"]

        room_pub = await bot.db.create_room(111, 1, "Study Hall", is_temporary=False)
        room_jtc = await bot.db.create_room(222, 1, "Personal", is_temporary=True, owner_id=99, is_locked=True)
        assert room_pub["timer_mode"] == "individual"
        assert room_jtc["timer_mode"] == "pod"

        assert len(build_timer_view(room_pub).children) == 8
        assert len(build_timer_view(room_jtc).children) == 14
        assert len(build_individual_roster_view(room_pub).children) == 8
        room_jtc_ind = dict(room_jtc, timer_mode="individual")
        assert len(build_individual_roster_view(room_jtc_ind).children) == 13
        assert len(build_checkin_greeting_view(99, "2026-12-20").children) == 4
        assert len(build_night_nudge_view(99, "2026-12-20").children) == 3
        assert len(build_start_late_view(99, "2026-12-20").children) == 3
        assert len(build_task_late_view(99, 1).children) == 4
        assert len(build_task_late_view(99, 0).children) == 2
        assert bot.personal.personal_clock_view_factory is not None
        assert bot.personal.free_summary_view_factory is not None
        assert len(build_pinned_hub_view().children) == 4

        gs = await bot.db.get_guild_settings(1)
        fake_guild = SimpleNamespace(id=1, name="Test Guild", me=None, get_channel=lambda cid: None)
        for v in (
            SetupWizardView(bot, fake_guild, gs),  # type: ignore[arg-type]
            PublicRoomsConfigView(bot, fake_guild, [room_pub], gs),  # type: ignore[arg-type]
            EditPublicRoomView(bot, fake_guild, room_pub),  # type: ignore[arg-type]
            CamRoomConfigView(bot, fake_guild, [room_pub], gs),  # type: ignore[arg-type]
        ):
            assert all(0 <= (item.row or 0) <= 4 for item in v.children)

        plan = await bot.db.get_or_create_daily_plan(1, 99, "2026-12-20")
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="video",
            title="Pathology Lecture",
            subject="Pathology",
            raw_video_mins=120,
            playback_speed=1.5,
            notes_ratio=0.5,
            estimated_study_mins=80,
            estimated_notes_mins=60,
            total_mins=140,
        )
        tasks = await bot.db.get_plan_tasks(int(plan["id"]))
        prefs = await bot.db.get_user_prefs(99)
        assert (
            prefs["pomo_focus_mins"],
            prefs["pomo_short_break_mins"],
            prefs["pomo_long_break_every"],
            prefs["pomo_long_break_mins"],
        ) == (50, 10, 3, 30)
        routine_view = RoutineOptionsView(bot, 1, 99, prefs, 0)
        assert len(routine_view.children) == 11
        assert all(0 <= (item.row or 0) <= 4 for item in routine_view.children)
        planner_view = PlannerView(bot, 1, 99, plan, tasks, prefs, 0)
        # With task_select added on Row 1, all 13 items fit cleanly across Discord rows 0..4
        assert len(planner_view.children) == 13
        assert all(0 <= (item.row or 0) <= 4 for item in planner_view.children)

        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="qbank",
            title="Surgery 400 MCQs",
            subject="Surgery",
            module_count=4,
            mcq_count=400,
            mcq_pace_mins=0.8,
            estimated_study_mins=320,
            total_mins=320,
        )
        await bot.db.update_daily_plan(int(plan["id"]), start_time="10:50", is_generated=1)
        fake_user = SimpleNamespace(id=99, display_name="Student")
        embed, _, _, _ = await build_planner_embed(bot, 1, fake_user, 0)  # type: ignore[arg-type]
        assert embed.fields
        assert all(len(f.value or "") <= 1024 for f in embed.fields)
        assert "Pomo" in (embed.description or "") and "[Pomo 1/" in "\n".join(f.value or "" for f in embed.fields)

        # Verify confirmation, undo, start-time picker, and clear/reset views stay within row bounds
        updated_tasks = await bot.db.get_plan_tasks(int(plan["id"]))
        for v in (
            ConfirmCompleteTaskView(bot, 1, 99, updated_tasks[0], 0),
            PostVideoCompleteView(bot, 1, 99, updated_tasks[0], 0),
            PostQBankCompleteView(bot, 1, 99, updated_tasks[1], 0),
            PostCustomCompleteView(bot, 1, 99, updated_tasks[0], 0),
            ChooseStartTimeView(bot, 1, 99, plan, prefs, "Asia/Kolkata", 0, mode="generate"),
            ChooseStartTimeView(bot, 1, 99, plan, prefs, "Asia/Kolkata", 1, mode="set"),
            ConfigureMealsView(bot, 1, 99, plan, prefs, 0, edit_defaults_mode=False),
            ConfigureMealsView(bot, 1, 99, None, prefs, 0, edit_defaults_mode=True),
            ConfirmResetPlanView(bot, 1, 99, plan, updated_tasks, 0),
            build_join_prompt_view(1, 99, updated_tasks, 111),
            build_phase_alert_view(1, 99, updated_tasks[0], 111),
        ):
            assert all(0 <= (item.row or 0) <= 4 for item in v.children)

        done_task = await bot.db.update_plan_task(int(updated_tasks[0]["id"]), status="done")
        assert done_task is not None
        reopen_view = TaskActionView(bot, 1, 99, done_task, 0)
        assert reopen_view._is_reopen is True
        assert "Undo" in (reopen_view.mark_done.label or "")

        await bot.db.reset_plan_tasks_to_draft(int(plan["id"]))
        draft_plan = await bot.db.get_daily_plan(1, 99, "2026-12-20")
        assert draft_plan is not None and draft_plan["is_generated"] == 0
        draft_tasks = await bot.db.get_plan_tasks(int(plan["id"]))
        assert len(draft_tasks) == 2 and all(t["status"] == "pending" for t in draft_tasks)

        await bot.db.clear_plan_tasks(int(plan["id"]))
        assert await bot.db.get_plan_tasks(int(plan["id"])) == []
