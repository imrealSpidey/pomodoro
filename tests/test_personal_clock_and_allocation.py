from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import discord
import pytest

from bot import COGS, StudyBot
from config import Config
from services.personal_timer import PersonalTimerEngine
from services.study_tracker import get_study_date
from ui.checkin_view import CheckInButton, TaskReminderButton
from ui.planner_view import AllocateFreeTimeView, TaskActionView, build_planner_embed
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
        vc.voice_states[77] = SimpleNamespace(channel=vc, self_video=False, self_stream=False)

        bot.get_guild = lambda gid: guild if gid == 1 else None  # type: ignore[method-assign]
        await bot.db.create_room(555, 1, "Individual Hall", timer_mode="individual", is_temporary=False)

        await bot.personal.handle_member_joined(member, vc)  # type: ignore[arg-type]
        pt_initial = await bot.db.get_personal_timer(1, 77)
        assert pt_initial is not None and pt_initial["prompt_msg_id"] is not None
        prompt_msg = next((m for m in vc.sent_messages if m.id == int(pt_initial["prompt_msg_id"])), None)
        assert prompt_msg is not None

        for _ in range(25):
            if prompt_msg.edits:
                break
            await asyncio.sleep(0.05)

        pt = await bot.db.get_personal_timer(1, 77)
        assert pt is not None
        assert pt["state"] == "focus"
        assert pt["linked_task_id"] is None

        last_edit = prompt_msg.edits[-1]
        assert last_edit["embed"] is not None
        assert "FOCUS" in (last_edit["embed"].title or "")
        assert "Free Study" in (last_edit["embed"].description or "")
        assert len(last_edit["attachments"]) == 1
        assert last_edit["attachments"][0].filename.endswith(".png")

        today = get_study_date(utc_now(), "Asia/Kolkata", 4).isoformat()
        plan = await bot.db.get_or_create_daily_plan(1, 77, today)
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="Anatomy Upper Limb",
            subject="Anatomy",
            topic="Upper Limb & Brachial Plexus",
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

        assert await bot.db.get_personal_timer(1, 77) is None
        final_edit = prompt_msg.edits[-1]
        assert "Session Saved" in (final_edit["embed"].title or "")
        assert len(final_edit["view"].children) == 2


@pytest.mark.asyncio
async def test_partial_free_study_split_and_per_topic_leaderboard(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "alloc_split.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        now = utc_now()
        today = get_study_date(now, "Asia/Kolkata", 4).isoformat()

        plan = await bot.db.get_or_create_daily_plan(1, 100, today)
        task_a = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="video",
            title="Pathology Robbins Ch 1",
            subject="Pathology",
            topic="Cell Injury & Adaptation",
            raw_video_mins=120,
            playback_speed=1.5,
            notes_ratio=0.0,
            estimated_study_mins=90,
            total_mins=90,
        )
        task_b = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="qbank",
            title="Surgery Breast MCQs",
            subject="General Surgery",
            topic="Breast",
            module_count=1,
            mcq_count=60,
            mcq_pace_mins=1.0,
            estimated_study_mins=60,
            total_mins=60,
        )

        # Single 60m (3600s) unlinked Free Study log
        await bot.db.insert_study_log(
            guild_id=1,
            user_id=100,
            channel_id=555,
            study_date=today,
            started_at=(now - timedelta(minutes=60)).isoformat(),
            ended_at=now.isoformat(),
            duration_secs=3600,
            focus_secs=3600,
            break_secs=0,
            subject_tag=None,
            topic_tag=None,
            linked_task_id=None,
            allocated_focus_secs=0,
        )

        # Allot 20m (1200s) to Pathology -> Cell Injury & Adaptation
        moved_a = await bot.tracker.flush_and_allocate_free_study(
            1, 100, int(task_a["id"]), max_secs=1200, study_date=today, at_utc=now
        )
        assert moved_a == 1200
        assert await bot.tracker.get_unallocated_focus_secs_with_live(1, 100, study_date=today, at_utc=now) == 2400

        # Allot remaining 40m (2400s) to General Surgery -> Breast
        moved_b = await bot.tracker.flush_and_allocate_free_study(
            1, 100, int(task_b["id"]), max_secs=None, study_date=today, at_utc=now
        )
        assert moved_b == 2400
        assert await bot.tracker.get_unallocated_focus_secs_with_live(1, 100, study_date=today, at_utc=now) == 0

        # Overall total MUST still be 3600s (zero double-counting!)
        lb_overall = await bot.tracker.get_focus_leaderboard_with_live(1, "today")
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_overall] == [(100, 3600)]

        # Per-subject & per-topic leaderboards MUST reflect exact 1200s and 2400s splits!
        lb_path = await bot.tracker.get_focus_leaderboard_with_live(
            1, "today", subject="Pathology", topic="Cell Injury & Adaptation"
        )
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_path] == [(100, 1200)]

        lb_surg = await bot.tracker.get_focus_leaderboard_with_live(
            1, "today", subject="General Surgery", topic="Breast"
        )
        assert [(int(r["user_id"]), int(r["focus_secs"])) for r in lb_surg] == [(100, 2400)]


@pytest.mark.asyncio
async def test_untimed_task_vc_tracking_and_mid_session_subject_split(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "untimed.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        bot.personal = PersonalTimerEngine(bot, bot.db, bot.tracker, auto_start_delay_secs=10)
        bot.personal.personal_clock_view_factory = build_personal_clock_view
        bot.personal.phase_alert_view_factory = build_phase_alert_view
        bot.personal.roster_view_factory = build_individual_roster_view
        bot.personal.join_prompt_view_factory = build_join_prompt_view

        await bot.db.create_room(555, 1, "Individual Hall", timer_mode="individual", is_temporary=False)
        today = get_study_date(utc_now(), "Asia/Kolkata", 4).isoformat()
        plan = await bot.db.get_or_create_daily_plan(1, 77, today)
        untimed = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="PSM Rapid Revision",
            subject="Community Medicine (PSM)",
            topic="Biostatistics & Tests",
            total_mins=0,
        )

        # Untimed task runs full default focus_mins (50m), not clamped to 5m!
        assert bot.personal._compute_focus_block_mins(50, untimed) == 50

        # Untimed phase alert must NOT offer "+15m Extra"
        alert_view = build_phase_alert_view(1, 77, untimed, 555)
        labels = [getattr(c, "label", "") for c in alert_view.children]
        assert not any("+15m Extra" in lbl for lbl in labels)

        # Mid-session subject change flushes prior segment without retroactive overwrite
        today_obj = get_study_date(utc_now(), "Asia/Kolkata", 4)
        t0 = datetime(
            today_obj.year, today_obj.month, today_obj.day, 6, 0,
            tzinfo=ZoneInfo("Asia/Kolkata"),
        ).astimezone(timezone.utc)
        await bot.db.upsert_personal_timer(
            1, 77, 555,
            state="focus",
            stage_started_at=t0.isoformat(),
            stage_ends_at=(t0 + timedelta(minutes=50)).isoformat(),
        )
        await bot.db.upsert_active_session(
            1, 77, 555, t0.isoformat(), t0.isoformat(), "focus",
            subject_tag="Anatomy", topic_tag="Thorax",
        )
        t1 = t0 + timedelta(minutes=25)
        await bot.tracker.set_subject(1, 77, "Physiology", topic="Renal Physiology & Acid-Base", at_utc=t1)
        await bot.tracker.handle_voice_leave(1, 77, at_utc=t1 + timedelta(minutes=20))

        lb_anat = await bot.tracker.get_focus_leaderboard_with_live(1, "today", subject="Anatomy", topic="Thorax")
        lb_phys = await bot.tracker.get_focus_leaderboard_with_live(1, "today", subject="Physiology", topic="Renal Physiology & Acid-Base")
        assert lb_anat and lb_anat[0]["focus_secs"] == 1500
        assert lb_phys and lb_phys[0]["focus_secs"] == 1200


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
        bot.add_dynamic_items(PersonalButton, CheckInButton, TaskReminderButton)
        for ext in COGS:
            await bot.load_extension(ext)

        now = utc_now()
        today = get_study_date(now, "Asia/Kolkata", 4).isoformat()
        plan = await bot.db.get_or_create_daily_plan(1, 99, today)
        t = await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="PSM Rapid Revision",
            subject="Community Medicine (PSM)",
            estimated_study_mins=90,
            total_mins=90,
        )
        await bot.db.insert_study_log(
            guild_id=1,
            user_id=99,
            channel_id=555,
            study_date=today,
            started_at=(now - timedelta(minutes=50)).isoformat(),
            ended_at=now.isoformat(),
            duration_secs=3000,
            focus_secs=3000,
            break_secs=0,
        )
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


@pytest.mark.asyncio
async def test_study_hall_vc_join_autostart_and_clock_card_fallback(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "vc_join.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        bot.tracker.join_debounce_secs = 0
        bot.personal.auto_start_delay_secs = 0
        await bot.load_extension("cogs.pomodoro_cog")
        cog = bot.get_cog("PomodoroCog")
        assert cog is not None

        guild = _FakeGuild()
        vc = _make_fake_vc(555, guild, name="Study Hall")
        guild.channels[555] = vc
        member = _FakeMember(88, guild, display_name="Dr. Kabir")
        member.voice = SimpleNamespace(channel=vc, self_video=False)
        vc.members = [member]

        await bot.db.create_room(555, 1, "Study Hall", timer_mode="individual", is_temporary=False)
        await cog.on_voice_state_update(  # type: ignore[union-attr]
            member,  # type: ignore[arg-type]
            SimpleNamespace(channel=None, self_video=False),  # type: ignore[arg-type]
            SimpleNamespace(channel=vc, self_video=False),  # type: ignore[arg-type]
        )
        await asyncio.sleep(0.3)

        pt = await bot.db.get_personal_timer(1, 88)
        assert pt is not None
        assert pt["state"] == "focus"
        prompt_msg = vc.sent_messages[0]
        assert any("FOCUS" in (e["embed"].title or "") for e in prompt_msg.edits)

        # Simulate deleted prompt message + Attach Files Forbidden: refresh must repost embed-only clock card!
        vc.sent_messages.clear()

        async def _send_no_files(content=None, *, embed=None, view=None, file=None, allowed_mentions=None):
            if file is not None:
                raise discord.Forbidden(MagicMock(status=403), "Cannot attach files")
            msg_id = 9500 + len(vc.sent_messages)
            m = _FakeMessage(vc, msg_id, content=content, embed=embed, view=view, file=None)
            vc.sent_messages.append(m)
            return m

        vc.send = _send_no_files
        await bot.personal.refresh_personal_clock(1, 88, pt=pt, allow_repost=True)
        updated_pt = await bot.db.get_personal_timer(1, 88)
        assert updated_pt is not None
        assert int(updated_pt["prompt_msg_id"]) == 9500
        assert any("FOCUS" in (m.embed.title or "") for m in vc.sent_messages)
