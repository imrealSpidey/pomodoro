from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from bot import COGS, StudyBot
from config import Config
from services.checkin_service import CheckInService
from services.personal_timer import PersonalTimerEngine
from services.study_tracker import get_study_date
from ui.checkin_view import CheckInButton, StartLateButton, TaskLateButton, build_task_late_view
from ui.planner_view import AllocateFreeTimeView, ChooseStartTimeView, TaskActionView, build_planner_embed
from ui.timer_view import (
    PersonalButton,
    build_free_summary_view,
    build_individual_roster_view,
    build_join_prompt_view,
    build_personal_clock_view,
    build_phase_alert_view,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _make_fake_vc(channel_id: int, guild: _FakeGuild, name: str = "Study Hall"):
    vc = MagicMock(spec=discord.VoiceChannel)
    vc.id = channel_id
    vc.guild = guild
    vc.name = name
    vc.members = []
    vc.voice_states = {}
    vc.mention = f"<#{channel_id}>"
    vc.sent_messages = []

    async def _send(content=None, *, embed=None, view=None, file=None, allowed_mentions=None):
        msg_id = 9000 + len(vc.sent_messages) + 1
        msg = _FakeMessage(vc, msg_id, content=content, embed=embed, view=view, file=file)
        vc.sent_messages.append(msg)
        return msg

    async def _fetch_message(message_id: int):
        for m in vc.sent_messages:
            if m.id == message_id:
                return m
        raise discord.NotFound(MagicMock(status=404), "Not found")

    vc.send = _send
    vc.fetch_message = _fetch_message
    return vc


class _FakeMessage:
    def __init__(self, channel, message_id: int, *, content=None, embed=None, view=None, file=None):
        self.channel = channel
        self.id = message_id
        self.content = content
        self.embed = embed
        self.view = view
        self.file = file
        self.edits: list[dict] = []

    async def edit(self, *, content=None, embed=None, view=None, attachments=None):
        self.content = content
        self.embed = embed
        self.view = view
        self.edits.append(
            {"content": content, "embed": embed, "view": view, "attachments": list(attachments or [])}
        )
        return self


class _FakeGuild:
    def __init__(self, guild_id: int = 1, name: str = "FMG Study Guild"):
        self.id = guild_id
        self.name = name
        self.channels: dict[int, object] = {}
        self.members_store: dict[int, SimpleNamespace] = {}
        # Force guild.get_member() to return None (simulates intents.members=False uncached member)
        self.return_none_on_get_member = True

    def get_channel(self, channel_id: int):
        return self.channels.get(channel_id)

    def get_member(self, user_id: int):
        if self.return_none_on_get_member:
            return None
        return self.members_store.get(user_id)

    async def fetch_member(self, user_id: int):
        if user_id in self.members_store and not self.return_none_on_get_member:
            return self.members_store[user_id]
        raise discord.NotFound(MagicMock(status=404), "Uncached test member")


class _FakeMember:
    def __init__(self, user_id: int, guild: _FakeGuild, display_name: str = "Dr. Ananya"):
        self.id = user_id
        self.guild = guild
        self.display_name = display_name
        self.mention = f"<@{user_id}>"
        self.bot = False
        self.voice = None

    async def send(self, *, embed=None, view=None, file=None):
        return None


@pytest.mark.asyncio
async def test_auto_free_study_starts_without_members_intent_and_renders_clock_card(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "clock.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        bot.personal = PersonalTimerEngine(bot, bot.db, bot.tracker, auto_start_delay_secs=0.05)
        bot.personal.personal_clock_view_factory = build_personal_clock_view
        bot.personal.free_summary_view_factory = build_free_summary_view
        bot.personal.phase_alert_view_factory = build_phase_alert_view
        bot.personal.roster_view_factory = build_individual_roster_view
        bot.personal.join_prompt_view_factory = build_join_prompt_view

        guild = _FakeGuild(1)
        vc = _make_fake_vc(555, guild, "Individual Hall")
        guild.channels[555] = vc
        member = _FakeMember(77, guild, "Dr. Ananya")
        # Only voice_states knows the user is inside VC (guild.get_member -> None, channel.members -> [])
        vc.voice_states[77] = SimpleNamespace(channel=vc, self_video=False, self_stream=False)

        bot.get_guild = lambda gid: guild if gid == 1 else None  # type: ignore[method-assign]

        await bot.db.create_room(555, 1, "Individual Hall", timer_mode="individual", is_temporary=False)

        # Student joins VC and does NOT click any task button
        await bot.personal.handle_member_joined(member, vc)  # type: ignore[arg-type]
        pt_initial = await bot.db.get_personal_timer(1, 77)
        assert pt_initial is not None and pt_initial["prompt_msg_id"] is not None
        prompt_msg = next((m for m in vc.sent_messages if m.id == int(pt_initial["prompt_msg_id"])), None)
        assert prompt_msg is not None

        # Wait past auto_start_delay_secs (50ms)
        await asyncio.sleep(0.18)

        pt = await bot.db.get_personal_timer(1, 77)
        assert pt is not None
        assert pt["state"] == "focus", "Free Study must auto-start even when guild.get_member() returns None!"
        assert pt["linked_task_id"] is None

        # Active focus tracking session started without a linked task
        sess = await bot.db.fetchone("SELECT * FROM active_voice_sessions WHERE guild_id = 1 AND user_id = 77")
        assert sess is not None
        assert sess["linked_task_id"] is None

        # Prompt message was upgraded into an individualized PNG Clock Card + interactive controls
        assert len(prompt_msg.edits) >= 1
        last_edit = prompt_msg.edits[-1]
        assert last_edit["embed"] is not None
        assert "FOCUS" in (last_edit["embed"].title or "")
        assert "Free Study" in (last_edit["embed"].description or "")
        assert "<t:" in (last_edit["embed"].description or "")
        assert len(last_edit["attachments"]) == 1
        assert last_edit["attachments"][0].filename.startswith("pclock_77_")
        assert last_edit["attachments"][0].filename.endswith(".png")
        assert last_edit["view"] is not None
        assert len(last_edit["view"].children) == 8  # row 0: 4 controls, row 1: 4 controls (no task)

        # Explicit payload builder also returns valid PNG bytes + view
        built = await bot.personal.build_personal_clock_payload(1, 77)
        assert built is not None
        assert built["file"].filename.startswith("pclock_77_")
        assert built["file"].filename.endswith(".png")
        assert all(0 <= (item.row or 0) <= 4 for item in built["view"].children)

        # Add a pending To-Do task for today + simulate 30m of tracked Free Study before leaving VC
        today = get_study_date(utc_now(), "Asia/Kolkata", 4).isoformat()
        plan = await bot.db.get_or_create_daily_plan(1, 77, today)
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="Anatomy Upper Limb",
            subject="Anatomy",
            estimated_study_mins=60,
            total_mins=60,
        )
        old_start = (utc_now() - timedelta(minutes=30)).isoformat()
        await bot.db.execute(
            "UPDATE active_voice_sessions SET focus_secs = 1800, started_at = ?, last_checkpoint_at = ? WHERE guild_id = 1 AND user_id = 77",
            (old_start, old_start),
        )
        vc.voice_states.pop(77, None)
        await bot.tracker.handle_voice_leave(1, 77)
        await bot.personal.handle_member_left(1, 77, 555)

        # Timer row cleaned up and Free Study summary posted on clock card with ♻️ Allot Free Time button
        assert await bot.db.get_personal_timer(1, 77) is None
        final_edit = prompt_msg.edits[-1]
        assert final_edit["embed"] is not None
        assert "Session Saved" in (final_edit["embed"].title or "")
        assert "General / Free Study" in (final_edit["embed"].description or "")
        assert final_edit["view"] is not None
        assert len(final_edit["view"].children) == 2


@pytest.mark.asyncio
async def test_reallocate_free_study_to_todo_without_double_counting(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "alloc.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        now = utc_now()
        today = get_study_date(now, "Asia/Kolkata", 4).isoformat()

        # 1. Create today's plan with two tasks
        plan = await bot.db.get_or_create_daily_plan(1, 100, today)
        task_a = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="video",
            title="Pathology Robbins Ch 1",
            subject="Pathology",
            raw_video_mins=120,
            playback_speed=1.5,
            notes_ratio=0.0,
            estimated_study_mins=90,
            total_mins=90,
        )
        task_b = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="qbank",
            title="Surgery 100 MCQs",
            subject="Surgery",
            module_count=2,
            mcq_count=100,
            mcq_pace_mins=0.6,
            estimated_study_mins=60,
            total_mins=60,
        )

        # 2. Seed 40m closed Free Study log + 20m active live unlinked VC session (total = 60m = 3600s)
        await bot.db.execute(
            """
            INSERT INTO study_logs (
                guild_id, user_id, channel_id, study_date, started_at, ended_at,
                duration_secs, focus_secs, break_secs, subject_tag, linked_task_id, allocated_focus_secs
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                100,
                555,
                today,
                (now - timedelta(minutes=80)).isoformat(),
                (now - timedelta(minutes=40)).isoformat(),
                2400,
                2400,
                0,
                None,
                None,
                0,
            ),
        )
        await bot.db.upsert_active_session(
            guild_id=1,
            user_id=100,
            channel_id=555,
            started_at=(now - timedelta(minutes=20)).isoformat(),
            last_checkpoint_at=now.isoformat(),
            last_stage_state="paused",  # fixed focus_secs=1200 so second boundary doesn't drift
            focus_secs=1200,
            break_secs=0,
            subject_tag=None,
            linked_task_id=None,
        )

        unalloc = await bot.tracker.get_unallocated_focus_secs_with_live(1, 100, study_date=today, at_utc=now)
        assert unalloc == 3600

        # Leaderboard shows 60m total before allocation
        lb_before = await bot.tracker.get_focus_leaderboard_with_live(1, "today")
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_before] == [(100, 3600)]

        # 3. Student reallocates 45m (2700s) of Free Study into task_a
        moved = await bot.tracker.flush_and_allocate_free_study(
            1, 100, int(task_a["id"]), max_secs=2700, study_date=today, at_utc=now
        )
        assert moved == 2700

        updated_a = await bot.db.get_plan_task(int(task_a["id"]))
        assert updated_a is not None
        assert int(updated_a["logged_focus_secs"]) == 2700
        assert updated_a["status"] == "in_progress"

        # 15m (900s) unallocated Free Study remains
        rem_unalloc = await bot.tracker.get_unallocated_focus_secs_with_live(1, 100, study_date=today, at_utc=now)
        assert rem_unalloc == 900

        # Leaderboard totals MUST remain identical (zero double-counting!)
        lb_after = await bot.tracker.get_focus_leaderboard_with_live(1, "today")
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_after] == [(100, 3600)]

        # Allocate the remaining 900s to task_b
        moved_b = await bot.tracker.flush_and_allocate_free_study(
            1, 100, int(task_b["id"]), max_secs=None, study_date=today, at_utc=now
        )
        assert moved_b == 900
        assert await bot.tracker.get_unallocated_focus_secs_with_live(1, 100, study_date=today, at_utc=now) == 0
        lb_final = await bot.tracker.get_focus_leaderboard_with_live(1, "today")
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_final] == [(100, 3600)]


@pytest.mark.asyncio
async def test_proactive_checkins_during_free_study_and_pending_todos(monkeypatch, tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "proactive.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        sent_payloads: list[dict] = []
        checkin_ch = MagicMock(spec=discord.TextChannel)

        async def _send(content=None, embed=None, view=None):
            sent_payloads.append({"content": content, "embed": embed, "view": view})
            return SimpleNamespace(id=1000 + len(sent_payloads))

        checkin_ch.send = _send
        guild = _FakeGuild(1)
        guild.channels[50] = checkin_ch

        await bot.db.update_guild_settings(
            1,
            checkin_channel_id=50,
            timezone="Asia/Kolkata",
            day_reset_hour=4,
            auto_checkin_enabled=1,
        )

        # 10:00 AM IST on 2026-12-20 = 04:30 UTC
        cur_now = [datetime(2026, 12, 20, 4, 30, tzinfo=timezone.utc)]
        monkeypatch.setattr("services.checkin_service.utc_now", lambda: cur_now[0])
        monkeypatch.setattr("db.database.utc_now", lambda: cur_now[0])
        monkeypatch.setattr("services.study_tracker.utc_now", lambda: cur_now[0])
        study_date = get_study_date(cur_now[0], "Asia/Kolkata", 4).isoformat()

        await bot.db.try_create_checkin(1, 100, study_date)
        await bot.db.execute(
            "UPDATE daily_checkins SET planned_start_at = ? WHERE guild_id = 1 AND user_id = 100 AND study_date = ?",
            ("08:00", study_date),
        )
        plan = await bot.db.get_or_create_daily_plan(1, 100, study_date)
        await bot.db.update_daily_plan(int(plan["id"]), start_time="08:00", is_generated=1)

        # Case A: An overdue task scheduled 08:00-09:30 while student IS in VC doing unlinked Free Study (30m)
        overdue_task = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="video",
            title="Biochemistry Enzymes",
            subject="Biochemistry",
            estimated_study_mins=90,
            total_mins=90,
        )
        await bot.db.update_plan_task(
            int(overdue_task["id"]),
            scheduled_start="08:00",
            scheduled_end="09:30",
        )
        await bot.db.upsert_active_session(
            guild_id=1,
            user_id=100,
            channel_id=555,
            started_at=(cur_now[0] - timedelta(minutes=30)).isoformat(),
            last_checkpoint_at=cur_now[0].isoformat(),
            last_stage_state="paused",
            focus_secs=1800,
            break_secs=0,
            subject_tag=None,
            linked_task_id=None,
        )

        fake_bot_for_svc = SimpleNamespace(
            db=bot.db,
            tracker=bot.tracker,
            guilds=[guild],
            get_guild=lambda gid: guild if gid == 1 else None,
            get_channel=lambda cid: guild.channels.get(cid),
        )
        svc = CheckInService(fake_bot_for_svc, bot.db)  # type: ignore[arg-type]
        svc.task_late_view_factory = build_task_late_view
        await svc.run_late_reminder_tick()

        assert len(sent_payloads) == 1
        assert "To-Do Check-In" in (sent_payloads[0]["embed"].title or "")
        assert "unallocated Free Study" in (sent_payloads[0]["embed"].description or "")
        cids = [getattr(c, "custom_id", "") for c in sent_payloads[0]["view"].children]
        assert any(cid.startswith("tasklate:allot:100:") for cid in cids)

        # Case B: Mark overdue task done, keep a future task (18:00-19:00) + 30m Free Study -> proactive Free Study nudge
        await bot.db.update_plan_task(int(overdue_task["id"]), status="done")
        future_task = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="qbank",
            title="Pharma MCQs",
            subject="Pharmacology",
            estimated_study_mins=60,
            total_mins=60,
        )
        await bot.db.update_plan_task(
            int(future_task["id"]),
            scheduled_start="18:00",
            scheduled_end="19:00",
        )
        cur_now[0] = cur_now[0] + timedelta(minutes=5)
        await svc.run_late_reminder_tick()
        assert len(sent_payloads) == 2
        assert "Unallocated Free Study" in (sent_payloads[1]["embed"].title or "")

        # Immediate second tick respects 90m free_nudge_at cooldown (no duplicate ping)
        cur_now[0] = cur_now[0] + timedelta(minutes=15)
        await svc.run_late_reminder_tick()
        assert len(sent_payloads) == 2


@pytest.mark.asyncio
async def test_allocate_view_and_planner_banner_wiring(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "views.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        bot.add_dynamic_items(PersonalButton, CheckInButton, StartLateButton, TaskLateButton)
        for ext in COGS:
            await bot.load_extension(ext)

        now = utc_now()
        today = get_study_date(now, "Asia/Kolkata", 4).isoformat()
        plan = await bot.db.get_or_create_daily_plan(1, 99, today)
        t = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="PSM Rapid Revision",
            subject="PSM",
            estimated_study_mins=90,
            total_mins=90,
        )
        await bot.db.execute(
            """
            INSERT INTO study_logs (
                guild_id, user_id, channel_id, study_date, started_at, ended_at,
                duration_secs, focus_secs, break_secs, subject_tag, linked_task_id, allocated_focus_secs
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                1,
                99,
                555,
                today,
                (now - timedelta(minutes=50)).isoformat(),
                now.isoformat(),
                3000,
                3000,
                0,
                None,
                None,
                0,
            ),
        )
        prefs = await bot.db.get_user_prefs(99)
        fake_user = SimpleNamespace(id=99, display_name="Student")
        embed, _, tasks, _ = await build_planner_embed(bot, 1, fake_user, 0)  # type: ignore[arg-type]
        assert "Unallocated Free Study" in (embed.description or "")

        pt = {
            "guild_id": 1,
            "user_id": 99,
            "channel_id": 555,
            "state": "focus",
            "cycle_count": 1,
        }
        views = (
            AllocateFreeTimeView(bot, 1, 99, today, 3000, tasks, return_to_planner=True),
            AllocateFreeTimeView(bot, 1, 99, today, 3000, tasks, selected_task_id=int(t["id"]), return_to_planner=False),
            TaskActionView(bot, 1, 99, t, 0),
            ChooseStartTimeView(bot, 1, 99, plan, prefs, "Asia/Kolkata", 0, mode="generate"),
            build_personal_clock_view(1, 99, pt, t),
            build_personal_clock_view(1, 99, dict(pt, state="idle"), None),
            build_free_summary_view(1, 99, 555),
            build_phase_alert_view(1, 99, None, 555),
        )
        for v in views:
            assert all(0 <= (item.row or 0) <= 4 for item in v.children)
            row_counts: dict[int, int] = {}
            cids: list[str] = []
            for item in v.children:
                r = int(item.row or 0)
                row_counts[r] = row_counts.get(r, 0) + 1
                cid = getattr(item, "custom_id", None)
                if cid:
                    cids.append(cid)
            assert all(cnt <= 5 for cnt in row_counts.values())
            assert len(cids) == len(set(cids))
