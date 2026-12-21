from pathlib import Path
from types import SimpleNamespace
import discord
import pytest

from bot import COGS, StudyBot
from config import Config
from db.database import get_study_date_str
from ui.checkin_view import (
    CheckInButton,
    StartLateButton,
    TaskLateButton,
    TaskReminderButton,
    build_checkin_greeting_view,
    build_night_nudge_view,
    build_task_reminder_view,
)
from ui.leaderboard_view import LeaderboardView, build_leaderboard_embed
from ui.planner_view import (
    ConfirmCompleteTaskView,
    ConfirmResetPlanView,
    MidnightConfirmView,
    PlannerView,
    PostCustomCompleteView,
    PostQBankCompleteView,
    PreferencesView,
    SubjectTopicPickerView,
    TaskActionView,
    build_planner_embed,
)
from ui.profile_view import ProfileReportView, build_profile_report_embed
from ui.readme_view import build_readme_embed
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
    SubjectQuickView,
    VcTopicPickerView,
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
        bot.add_dynamic_items(
            PomoButton,
            PersonalButton,
            CheckInButton,
            TaskReminderButton,
            StartLateButton,
            TaskLateButton,
            HubButton,
        )
        for ext in COGS:
            await bot.load_extension(ext)

        cmds = sorted(c.name for c in bot.tree.get_commands())
        assert cmds == ["leaderboard", "mcq", "plan", "profile", "readme", "setup", "subject", "timer"]

        room_pub = await bot.db.create_room(111, 1, "Study Hall", is_temporary=False)
        room_jtc = await bot.db.create_room(222, 1, "Personal", is_temporary=True, owner_id=99, is_locked=True)
        assert room_pub["timer_mode"] == "individual"
        assert room_jtc["timer_mode"] == "pod"

        assert len(build_timer_view(room_pub).children) == 8
        assert len(build_timer_view(room_jtc).children) == 14
        assert len(build_individual_roster_view(room_pub).children) == 8
        room_jtc_ind = dict(room_jtc, timer_mode="individual")
        assert len(build_individual_roster_view(room_jtc_ind).children) == 13
        assert len(build_checkin_greeting_view(99, "2026-12-21").children) == 3
        assert len(build_night_nudge_view(99, "2026-12-21").children) == 3
        assert len(build_task_reminder_view(1, 99, 1).children) == 3
        assert bot.personal.personal_clock_view_factory is not None
        assert bot.personal.free_summary_view_factory is not None
        assert len(build_pinned_hub_view().children) == 4

        gs = await bot.db.get_guild_settings(1)
        today_str = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        fake_guild = SimpleNamespace(
            id=1,
            name="Test Guild",
            me=None,
            get_channel=lambda cid: None,
            get_member=lambda uid: None,
        )
        for v in (
            SetupWizardView(bot, fake_guild, gs),  # type: ignore[arg-type]
            PublicRoomsConfigView(bot, fake_guild, [room_pub], gs),  # type: ignore[arg-type]
            EditPublicRoomView(bot, fake_guild, room_pub),  # type: ignore[arg-type]
            CamRoomConfigView(bot, fake_guild, [room_pub], gs),  # type: ignore[arg-type]
        ):
            assert all(0 <= (item.row or 0) <= 4 for item in v.children)

        plan = await bot.db.get_or_create_daily_plan(1, 99, today_str)
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="video",
            title="Pathology Lecture",
            subject="Pathology",
            topic="Cell Injury & Adaptation",
            raw_video_mins=120,
            playback_speed=1.5,
            notes_ratio=0.0,
            estimated_study_mins=80,
            estimated_notes_mins=0,
            total_mins=80,
        )
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="qbank",
            title="Surgery 200 MCQs",
            subject="General Surgery",
            topic="Breast",
            module_count=1,
            mcq_count=200,
            mcq_pace_mins=0.8,
            estimated_study_mins=160,
            total_mins=160,
        )
        await bot.db.add_plan_task(
            plan_id=int(plan["id"]),
            task_type="custom",
            title="Anki Flashcards",
            subject="Pharmacology",
            total_mins=0,  # Untimed!
        )

        tasks = await bot.db.get_plan_tasks(int(plan["id"]))
        prefs = await bot.db.get_user_prefs(99)
        fake_user = SimpleNamespace(
            id=99,
            display_name="Student",
            display_avatar=SimpleNamespace(url="https://example.com/a.png"),
            guild_permissions=SimpleNamespace(administrator=False, manage_guild=False),
        )
        embed, _, _, _ = await build_planner_embed(bot, 1, fake_user, 0)  # type: ignore[arg-type]
        assert embed.fields
        assert all(len(f.value or "") <= 1024 for f in embed.fields)
        field_text = "\n".join(f.value or "" for f in embed.fields)
        assert "untimed" in field_text

        # Profile tabs & Leaderboard views
        p_today, _ = await build_profile_report_embed(bot, fake_guild, fake_user, fake_user, tab="today")  # type: ignore[arg-type]
        p_stats, _ = await build_profile_report_embed(bot, fake_guild, fake_user, fake_user, tab="stats")  # type: ignore[arg-type]
        assert "Study Report" in (p_today.title or "")
        assert "7-Day & Topic Breakdown" in (p_stats.title or "")

        lb_embed, _ = await build_leaderboard_embed(
            bot, fake_guild, fake_user, category="mcq_accuracy", period="week", subject="Pathology"  # type: ignore[arg-type]
        )
        assert "Pathology" in (lb_embed.title or "")

        views_to_check = (
            PlannerView(bot, 1, 99, plan, tasks, prefs, 0),
            PreferencesView(bot, 1, 99, prefs, 0),
            SubjectTopicPickerView(
                bot, 1, 99, prefs, today_str, "Asia/Kolkata", 0, purpose="video", selected_subject="Pathology"
            ),
            MidnightConfirmView(
                bot, 1, 99, today_str, "2026-12-22", {"title": "Late Task", "task_type": "custom", "total_mins": 120}
            ),
            ConfirmCompleteTaskView(bot, 1, 99, tasks[0], 0),
            PostQBankCompleteView(bot, 1, 99, tasks[1], 0),
            PostCustomCompleteView(bot, 1, 99, tasks[2], 0),
            ConfirmResetPlanView(bot, 1, 99, plan, tasks, 0),
            TaskActionView(bot, 1, 99, tasks[0], 0),
            ProfileReportView(bot, fake_guild, fake_user, fake_user, initial_tab="today"),  # type: ignore[arg-type]
            ProfileReportView(bot, fake_guild, fake_user, fake_user, initial_tab="stats"),  # type: ignore[arg-type]
            LeaderboardView(bot, fake_guild, fake_user, category="focus", period="today"),  # type: ignore[arg-type]
            LeaderboardView(bot, fake_guild, fake_user, category="mcq_accuracy", period="week", subject="Pathology"),  # type: ignore[arg-type]
            SubjectQuickView(bot, 1, 111, tasks),
            VcTopicPickerView(bot, 1, 111, "Pathology", ["Custom BTR"]),
            build_join_prompt_view(1, 99, tasks, 111),
            build_phase_alert_view(1, 99, tasks[0], 111),
            build_phase_alert_view(1, 99, tasks[2], 111),
        )
        for v in views_to_check:
            row_counts: dict[int, int] = {}
            for item in v.children:
                r = int(item.row or 0)
                assert 0 <= r <= 4
                row_counts[r] = row_counts.get(r, 0) + 1
                opts = getattr(item, "options", None)
                if opts is not None:
                    assert 1 <= len(opts) <= 25
            assert all(cnt <= 5 for cnt in row_counts.values())

        await bot.db.clear_plan_tasks(int(plan["id"]))
        assert await bot.db.get_plan_tasks(int(plan["id"])) == []


@pytest.mark.asyncio
async def test_readme_embed_and_admin_command(tmp_path: Path):
    cfg = Config(
        discord_token="dummy",
        db_path=tmp_path / "readme.db",
        default_timezone="Asia/Kolkata",
        dev_guild_id=None,
    )
    bot = StudyBot(cfg)
    async with bot:
        await bot.db.connect()
        await bot.load_extension("cogs.admin_cog")
        admin_cog = bot.get_cog("AdminCog")
        assert admin_cog is not None

        await bot.db.update_guild_settings(
            1,
            exam_name="FMGE",
            timezone="Asia/Kolkata",
            day_reset_hour=0,
            planner_channel_id=301,
            checkin_channel_id=302,
            jtc_hub_channel_id=303,
        )
        await bot.db.create_room(304, 1, "Study Hall", is_temporary=False)
        gs = await bot.db.get_guild_settings(1)
        rooms = await bot.db.get_guild_rooms(1)

        sent_embeds: list[discord.Embed] = []

        class _FakeTextCh:
            def __init__(self, cid: int, name: str, *, allow_send: bool = True, allow_embed: bool = True):
                self.id = cid
                self.name = name
                self.mention = f"<#{cid}>"
                self._allow_send = allow_send
                self._allow_embed = allow_embed

            def permissions_for(self, _member):
                return SimpleNamespace(
                    view_channel=True,
                    send_messages=self._allow_send,
                    send_messages_in_threads=self._allow_send,
                    embed_links=self._allow_embed,
                )

            async def send(self, *, embed: discord.Embed):
                sent_embeds.append(embed)
                return SimpleNamespace(id=999)

        ch_map = {
            301: _FakeTextCh(301, "study-hub"),
            302: _FakeTextCh(302, "daily-checkin"),
            303: _FakeTextCh(303, "create-room"),
            304: _FakeTextCh(304, "study-hall"),
            305: _FakeTextCh(305, "read-only-guide"),
        }
        fake_guild = SimpleNamespace(
            id=1,
            name="FMGE Medicos",
            me=SimpleNamespace(id=888),
            get_channel=lambda cid: ch_map.get(cid),
        )

        # Standalone embed checks (limits + midnight reset hour formatting + channel mentions)
        embed = build_readme_embed("FMGE Medicos", gs=gs, rooms=rooms, guild=fake_guild)  # type: ignore[arg-type]
        assert len(embed) <= 6000
        assert len(embed.title or "") <= 256
        assert len(embed.description or "") <= 4096
        assert 1 <= len(embed.fields) <= 25
        assert all(len(f.name) <= 256 and len(f.value or "") <= 1024 for f in embed.fields)
        assert "12:00 AM" in "\n".join(f.value or "" for f in embed.fields)
        assert "<#301>" in (embed.description or "")
        assert "#study-hub" in (embed.footer.text or "")

        def _make_inter(user, channel):
            replies: list[dict] = []
            followups: list[dict] = []

            async def _send_msg(content=None, *, embed=None, ephemeral=False):
                replies.append({"content": content, "embed": embed, "ephemeral": ephemeral})

            async def _defer(*, ephemeral=False):
                replies.append({"deferred": True, "ephemeral": ephemeral})

            async def _followup(content=None, *, embed=None, ephemeral=False):
                followups.append({"content": content, "embed": embed, "ephemeral": ephemeral})

            inter = SimpleNamespace(
                guild=fake_guild,
                user=user,
                channel=channel,
                response=SimpleNamespace(send_message=_send_msg, defer=_defer),
                followup=SimpleNamespace(send=_followup),
            )
            return inter, replies, followups

        # Non-admin member cannot run /readme
        from unittest.mock import MagicMock

        non_admin = MagicMock(spec=discord.Member)
        non_admin.guild_permissions = SimpleNamespace(manage_guild=False, administrator=False)
        inter_denied, replies_denied, _ = _make_inter(non_admin, ch_map[305])
        await admin_cog.cmd_readme.callback(admin_cog, inter_denied)  # type: ignore[arg-type]
        assert replies_denied and replies_denied[0]["ephemeral"] is True
        assert len(sent_embeds) == 0

        # Admin without Embed Links gets helpful ephemeral error
        admin_user = MagicMock(spec=discord.Member)
        admin_user.guild_permissions = SimpleNamespace(manage_guild=True, administrator=False)
        no_perm_ch = _FakeTextCh(306, "locked", allow_send=True, allow_embed=False)
        inter_noperms, replies_noperms, _ = _make_inter(admin_user, no_perm_ch)
        await admin_cog.cmd_readme.callback(admin_cog, inter_noperms)  # type: ignore[arg-type]
        assert "Embed Links" in (replies_noperms[0]["content"] or "")
        assert replies_noperms[0]["ephemeral"] is True

        # Admin posting in read-only channel defers ephemerally and sends standalone embed to channel
        inter_ok, replies_ok, followups_ok = _make_inter(admin_user, ch_map[305])
        await admin_cog.cmd_readme.callback(admin_cog, inter_ok)  # type: ignore[arg-type]
        assert replies_ok and replies_ok[0].get("deferred") is True and replies_ok[0]["ephemeral"] is True
        assert len(sent_embeds) == 1
        assert len(sent_embeds[0]) <= 6000
        assert followups_ok and "<#305>" in (followups_ok[0]["content"] or "")
        assert followups_ok[0]["ephemeral"] is True
