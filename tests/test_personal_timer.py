import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from db.database import Database, get_study_date_str
from services.personal_timer import PersonalTimerEngine
from services.study_tracker import StudyTracker


class FakeSentMsg:
    def __init__(self, msg_id: int, content=None, embed=None, view=None):
        self.id = msg_id
        self.content = content
        self.embeds = [embed] if embed else []
        self.view = view

    async def edit(self, content=None, embed=None, attachments=None, view=None):
        self.content = content
        if embed is not None:
            self.embeds.append(embed)
        self.view = view

    async def delete(self):
        return None


def make_fake_vc(channel_id: int, guild, name: str = "Study Hall"):
    ch = MagicMock(spec=discord.VoiceChannel)
    ch.id = channel_id
    ch.guild = guild
    ch.name = name
    ch.members = []
    ch.messages = {}
    ch.sent = []
    next_id = [500]

    async def _send(content=None, embed=None, view=None, **kwargs):
        mid = next_id[0]
        next_id[0] += 1
        msg = FakeSentMsg(mid, content=content, embed=embed, view=view)
        ch.messages[mid] = msg
        ch.sent.append(msg)
        return msg

    async def _fetch(mid):
        if mid in ch.messages:
            return ch.messages[mid]
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Not found")

    ch.send = _send
    ch.fetch_message = _fetch
    return ch


class FakeMember:
    def __init__(self, uid: int, name: str, channel=None):
        self.id = uid
        self.display_name = name
        self.mention = f"<@{uid}>"
        self.bot = False
        self.guild = channel.guild if channel else None
        self.dms = []
        self.voice = SimpleNamespace(channel=channel, self_video=True) if channel else None

    async def send(self, content=None, embed=None, view=None):
        msg = FakeSentMsg(900 + len(self.dms), content=content, embed=embed, view=view)
        self.dms.append(msg)
        return msg


@pytest.mark.asyncio
async def test_individual_public_hall_independent_timers_and_task_deduction(tmp_path: Path):
    db = Database(tmp_path / "personal.db")
    await db.connect()
    try:
        tracker = StudyTracker(db, join_debounce_secs=0)
        guild = SimpleNamespace(id=1, me=SimpleNamespace(id=999))
        vc = make_fake_vc(10, guild, "Public Study Hall")
        m1 = FakeMember(101, "Spidey", channel=vc)
        m2 = FakeMember(202, "Priya", channel=vc)
        vc.members = [m1, m2]
        guild._members = {101: m1, 202: m2}
        guild.get_member = lambda uid: guild._members.get(uid)

        bot = SimpleNamespace(
            get_channel=lambda cid: vc if cid == 10 else None,
            get_guild=lambda gid: guild if gid == 1 else None,
        )
        engine = PersonalTimerEngine(bot, db, tracker, auto_start_delay_secs=10)  # type: ignore[arg-type]

        await db.create_room(channel_id=10, guild_id=1, room_name="Public Study Hall", timer_mode="individual")
        gs = await db.get_guild_settings(1)
        today = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))

        # Spidey has custom 50/10 prefs and a 40m task remaining in Today's To-Do
        await db.update_user_prefs(101, display_name="Spidey", pomo_focus_mins=50, pomo_short_break_mins=10, phase_alert_mode="dm_and_chat")
        plan1 = await db.get_or_create_daily_plan(1, 101, today)
        task1 = await db.add_plan_task(int(plan1["id"]), "video", "Surgery Lect 5", "Surgery", total_mins=40)

        # Priya has her own 25/5 Pomodoro prefs and no To-Do list
        await db.update_user_prefs(202, display_name="Priya", pomo_focus_mins=25, pomo_short_break_mins=5)

        await tracker.handle_voice_join(1, 101, 10, "idle")
        await engine.handle_member_joined(m1, vc)  # type: ignore[arg-type]

        await tracker.handle_voice_join(1, 202, 10, "idle")
        await engine.handle_member_joined(m2, vc)  # type: ignore[arg-type]

        # Spidey picks Surgery Lect 5 (40m left -> focus timer runs 40m matching To-Do remainder!)
        pt1 = await engine.start_user_focus(1, 101, task_id=int(task1["id"]), credit_existing=True)
        # Priya starts her independent 25/5 Free Study timer
        pt2 = await engine.start_user_focus(1, 202, task_id=None)

        assert pt1 is not None and pt1["state"] == "focus" and pt1["linked_task_id"] == int(task1["id"])
        assert pt2 is not None and pt2["state"] == "focus" and pt2["focus_mins"] == 25

        # Simulate Spidey focusing 40 minutes -> transition to break deducts 40m and alerts Spidey only!
        past_start = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()
        await db.update_active_session(1, 101, last_checkpoint_at=past_start)
        await engine._advance_user_stage(1, 101, force=True)

        fresh_t1 = await db.get_plan_task(int(task1["id"]))
        assert fresh_t1 is not None and fresh_t1["logged_focus_secs"] >= 2390
        pt1_after = await db.get_personal_timer(1, 101)
        pt2_after = await db.get_personal_timer(1, 202)
        assert pt1_after is not None and pt1_after["state"] == "break"
        # Priya's timer is STILL focusing independently!
        assert pt2_after is not None and pt2_after["state"] == "focus"
        # Spidey got private DM phase alert with task completion prompt; Priya did NOT
        assert len(m1.dms) == 1
        assert "Planned time reached" in (m1.dms[0].embeds[0].description or "")
        assert len(m2.dms) == 0

        # Build roster card showing both individual students cleanly
        room = await db.get_room(10)
        assert room is not None
        roster = await engine.build_roster_payload(room)
        field_val = roster["embed"].fields[0].value
        assert "<@101>" in field_val and "<@202>" in field_val
        assert "Surgery Lect 5" in field_val and "0m left" in field_val

        # Cleanup on leave stops stage tasks cleanly
        vc.members = [m2]
        await tracker.handle_voice_leave(1, 101)
        await engine.handle_member_left(1, 101, 10)
        await engine.handle_member_left(1, 202, 10)
        assert await db.get_personal_timer(1, 101) is None
    finally:
        await db.close()
