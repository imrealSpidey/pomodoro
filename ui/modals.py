from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import discord

from db.database import get_study_date_str, parse_iso_utc, utc_now
from services.duration_parser import (
    parse_duration_minutes,
    parse_mcq_score,
    parse_optional_notes_input,
    parse_reminder_datetime,
)
from services.scheduler import estimate_qbank_task, estimate_video_task
from services.syllabus import normalize_subject

if TYPE_CHECKING:
    from bot import StudyBot


async def _send_modal_error(interaction: discord.Interaction, message: str) -> None:
    embed = discord.Embed(title="⚠️ Invalid Input", description=message, colour=discord.Colour.brand_red())
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


def _target_local_date(plan_date_str: str, tz_name: str, day_offset: int) -> tuple[datetime, datetime | None]:
    tz = ZoneInfo(tz_name)
    now_local = utc_now().astimezone(tz)
    if day_offset <= 0:
        return now_local, None
    d = date.fromisoformat(plan_date_str)
    return now_local, datetime(d.year, d.month, d.day, 9, 0, tzinfo=tz)


class CustomPomodoroModal(discord.ui.Modal, title="Custom Pomodoro Intervals"):
    focus_mins = discord.ui.TextInput(
        label="Focus duration (minutes)",
        placeholder="e.g. 50",
        default="50",
        max_length=3,
    )
    break_mins = discord.ui.TextInput(
        label="Break duration (minutes)",
        placeholder="e.g. 10",
        default="10",
        max_length=3,
    )

    def __init__(self, bot: StudyBot, channel_id: int, is_personal: bool = False):
        super().__init__()
        self.bot = bot
        self.channel_id = channel_id
        self.is_personal = is_personal

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            f = int(self.focus_mins.value.strip())
            b = int(self.break_mins.value.strip())
            if not (1 <= f <= 240 and 1 <= b <= 120):
                raise ValueError
        except ValueError:
            await _send_modal_error(
                interaction,
                "Focus must be `1–240` minutes and Break must be `1–120` minutes.",
            )
            return

        await interaction.response.defer(ephemeral=True)
        if self.is_personal and interaction.guild is not None:
            await self.bot.personal.update_user_preset(interaction.guild.id, interaction.user.id, f, b)
            await interaction.followup.send(f"⏱️ Updated your personal session timer to **{f}/{b} min**.", ephemeral=True)
        else:
            await self.bot.engine.update_preset(self.channel_id, f, b)
            await interaction.followup.send(f"⏱️ Updated room timer to **{f}/{b} min**.", ephemeral=True)


class RenameRoomModal(discord.ui.Modal, title="Rename Study Room"):
    room_name = discord.ui.TextInput(
        label="New room name",
        placeholder="e.g. Rahul's Pathology Room",
        max_length=45,
    )

    def __init__(self, bot: StudyBot, channel: discord.VoiceChannel):
        super().__init__()
        self.bot = bot
        self.channel = channel

    async def on_submit(self, interaction: discord.Interaction) -> None:
        name = self.room_name.value.strip()
        if not name:
            await _send_modal_error(interaction, "Room name cannot be empty.")
            return
        await interaction.response.defer(ephemeral=True)
        await self.bot.jtc.rename_personal_room(self.channel, name)
        await interaction.followup.send(f"✏️ Room name updated to **{name}**.", ephemeral=True)


class CustomTopicModal(discord.ui.Modal, title="Create Custom Topic"):
    topic_name = discord.ui.TextInput(
        label="New Topic Name",
        placeholder="e.g. Marrow GT-12, BTR Rapid Revision, CNS Strokes",
        max_length=80,
    )

    def __init__(
        self,
        subject: str,
        on_done: Callable[[discord.Interaction, str], Awaitable[None]],
    ):
        super().__init__(title=f"New Topic in {subject}"[:45])
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        clean = " ".join(self.topic_name.value.strip().split())
        if not clean:
            await _send_modal_error(interaction, "Topic name cannot be empty.")
            return
        await self.on_done(interaction, clean[:80])


class QuickTaskModal(discord.ui.Modal, title="Add Study Task to /plan"):
    task_title = discord.ui.TextInput(
        label="Task / Chapter Name",
        placeholder="e.g. Cell Injury & Necrosis, Anki Flashcards",
        max_length=80,
    )
    duration = discord.ui.TextInput(
        label="Estimated Time (optional, blank = untimed)",
        placeholder="e.g. 1h 30m, 45m — leave blank for untimed",
        required=False,
        max_length=25,
    )
    reminder = discord.ui.TextInput(
        label="Reminder Time (optional, blank = no ping)",
        placeholder="e.g. 7:30 PM or +1h — blank = none",
        required=False,
        max_length=20,
    )

    def __init__(
        self,
        subject: str,
        topic: str | None,
        plan_date: str,
        tz_name: str,
        day_offset: int,
        on_submit_payload: Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]],
    ):
        super().__init__(title=f"Add Task ({subject[:25]})"[:45])
        self.subject = subject
        self.topic = topic
        self.plan_date = plan_date
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.on_submit_payload = on_submit_payload
        if topic:
            self.task_title.default = topic[:80]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = self.task_title.value.strip()
        if not title:
            await _send_modal_error(interaction, "Task title cannot be empty.")
            return

        dur_raw = self.duration.value.strip()
        est_mins = 0
        if dur_raw and dur_raw.lower() not in ("0", "0m", "none", "untimed"):
            try:
                est_mins = parse_duration_minutes(dur_raw)
            except ValueError as exc:
                await _send_modal_error(interaction, str(exc))
                return

        now_local, target_ref = _target_local_date(self.plan_date, self.tz_name, self.day_offset)
        try:
            rem_local = parse_reminder_datetime(self.reminder.value, now_local, target_ref)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        payload = {
            "task_type": "custom",
            "title": title[:80],
            "subject": self.subject,
            "topic": self.topic,
            "estimated_study_mins": est_mins,
            "total_mins": est_mins,
            "user_reminder_at": rem_local.astimezone(ZoneInfo("UTC")).isoformat() if rem_local else None,
        }
        await self.on_submit_payload(interaction, payload)


class VideoLectureModal(discord.ui.Modal, title="Add Video Lecture (Optional Speed/Notes)"):
    topic_title = discord.ui.TextInput(
        label="Lecture Title",
        placeholder="e.g. Pathology - Cell Injury & Necrosis",
        max_length=80,
    )
    duration = discord.ui.TextInput(
        label="Total Raw Video Length",
        placeholder="e.g. 2h 30m, 150m, 1.5h, or 2:30",
        max_length=25,
    )
    speed = discord.ui.TextInput(
        label="Playback Speed (e.g. 1.0, 1.5, 1.7, 2.0)",
        default="1.5",
        required=False,
        max_length=6,
    )
    notes_time = discord.ui.TextInput(
        label="Extra Notes Time (0 = none, 30m, or 50%)",
        default="0",
        required=False,
        max_length=15,
    )
    reminder = discord.ui.TextInput(
        label="Reminder Time (optional, blank = no ping)",
        placeholder="e.g. 7:30 PM or +1h — blank = none",
        required=False,
        max_length=20,
    )

    def __init__(
        self,
        subject: str,
        topic: str | None,
        plan_date: str,
        tz_name: str,
        day_offset: int,
        default_speed: float,
        default_notes_ratio: float,
        on_submit_payload: Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]],
    ):
        super().__init__(title=f"Add Video ({subject[:24]})"[:45])
        self.subject = subject
        self.topic = topic
        self.plan_date = plan_date
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.on_submit_payload = on_submit_payload
        if topic:
            self.topic_title.default = topic[:80]
        self.speed.default = f"{float(default_speed):g}"
        self.notes_time.default = (
            f"{int(round(float(default_notes_ratio) * 100))}%" if float(default_notes_ratio) > 0 else "0"
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = self.topic_title.value.strip()
        if not title:
            await _send_modal_error(interaction, "Lecture title cannot be empty.")
            return

        try:
            raw_mins = parse_duration_minutes(self.duration.value)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        raw_spd = self.speed.value.strip().rstrip("xX")
        try:
            spd = float(raw_spd) if raw_spd else 1.5
            if not (0.5 <= spd <= 3.0):
                raise ValueError
        except ValueError:
            await _send_modal_error(interaction, "Playback speed must be between `0.5` and `3.0` (e.g. `1.5`).")
            return

        try:
            notes_ratio, notes_mins = parse_optional_notes_input(self.notes_time.value, raw_mins)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        now_local, target_ref = _target_local_date(self.plan_date, self.tz_name, self.day_offset)
        try:
            rem_local = parse_reminder_datetime(self.reminder.value, now_local, target_ref)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        watch_mins, notes_mins, total_mins = estimate_video_task(
            raw_mins, playback_speed=spd, notes_ratio=notes_ratio, explicit_notes_mins=notes_mins
        )
        payload = {
            "task_type": "video",
            "title": title[:80],
            "subject": self.subject,
            "topic": self.topic,
            "raw_video_mins": raw_mins,
            "playback_speed": spd,
            "notes_ratio": notes_ratio,
            "estimated_study_mins": watch_mins,
            "estimated_notes_mins": notes_mins,
            "total_mins": total_mins,
            "user_reminder_at": rem_local.astimezone(ZoneInfo("UTC")).isoformat() if rem_local else None,
        }
        await self.on_submit_payload(interaction, payload)


class QBankModal(discord.ui.Modal, title="Add QBank / MCQs (Optional Pace)"):
    topic_title = discord.ui.TextInput(
        label="QBank / Module Title",
        placeholder="e.g. CVS & ANS QBank, Marrow GT-4",
        max_length=80,
    )
    mcqs = discord.ui.TextInput(
        label="Total MCQs",
        placeholder="e.g. 90",
        max_length=4,
    )
    pace = discord.ui.TextInput(
        label="Solving Pace (mins/MCQ, or 'skip')",
        placeholder="e.g. 1.0, 0.8, 1.2 — or 'skip' if untimed",
        default="1.0",
        required=False,
        max_length=10,
    )
    fixed_or_review = discord.ui.TextInput(
        label="Fixed Total Mins OR +Review (optional)",
        placeholder="e.g. 60m (fixed time) or +15m (extra review)",
        required=False,
        max_length=20,
    )
    reminder = discord.ui.TextInput(
        label="Reminder Time (optional, blank = no ping)",
        placeholder="e.g. 7:30 PM or +1h — blank = none",
        required=False,
        max_length=20,
    )

    def __init__(
        self,
        subject: str,
        topic: str | None,
        plan_date: str,
        tz_name: str,
        day_offset: int,
        default_pace: float,
        on_submit_payload: Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]],
    ):
        super().__init__(title=f"Add QBank ({subject[:24]})"[:45])
        self.subject = subject
        self.topic = topic
        self.plan_date = plan_date
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.default_pace = float(default_pace)
        self.on_submit_payload = on_submit_payload
        if topic:
            self.topic_title.default = topic[:80]
        self.pace.default = f"{self.default_pace:g}"

    async def on_submit(self, interaction: discord.Interaction) -> None:
        title = self.topic_title.value.strip()
        if not title:
            await _send_modal_error(interaction, "Module / QBank title cannot be empty.")
            return

        try:
            mcq_count = int(self.mcqs.value.strip())
            if not (1 <= mcq_count <= 2000):
                raise ValueError
        except ValueError:
            await _send_modal_error(interaction, "Total MCQs must be a whole number from `1` to `2000`.")
            return

        raw_extra = self.fixed_or_review.value.strip()
        override_mins: int | None = None
        review_mins = 0
        if raw_extra:
            if raw_extra.startswith("+"):
                try:
                    review_mins = parse_duration_minutes(raw_extra[1:].strip())
                except ValueError as exc:
                    await _send_modal_error(interaction, f"Review time: {exc}")
                    return
            else:
                try:
                    override_mins = parse_duration_minutes(raw_extra)
                except ValueError as exc:
                    await _send_modal_error(interaction, f"Fixed duration: {exc}")
                    return

        raw_pace = self.pace.value.strip().lower()
        if override_mins is not None:
            solve_mins = override_mins
            total_mins = override_mins
            pace_val = round(override_mins / mcq_count, 2)
        elif not raw_pace or raw_pace in ("skip", "none", "off", "0", "untimed"):
            solve_mins = 0
            total_mins = review_mins
            pace_val = self.default_pace
        else:
            try:
                pace_val = float(raw_pace.rstrip("m"))
                if not (0.2 <= pace_val <= 10.0):
                    raise ValueError
            except ValueError:
                await _send_modal_error(
                    interaction,
                    "Pace must be minutes per MCQ between `0.2` and `10.0` (e.g. `1.0`), or `skip`.",
                )
                return
            solve_mins, total_mins = estimate_qbank_task(mcq_count, pace_val, quick_review_mins=review_mins)

        now_local, target_ref = _target_local_date(self.plan_date, self.tz_name, self.day_offset)
        try:
            rem_local = parse_reminder_datetime(self.reminder.value, now_local, target_ref)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        payload = {
            "task_type": "qbank",
            "title": title[:80],
            "subject": self.subject,
            "topic": self.topic,
            "module_count": 1,
            "mcq_count": mcq_count,
            "mcq_pace_mins": pace_val,
            "quick_review_mins": review_mins,
            "estimated_study_mins": solve_mins,
            "total_mins": total_mins,
            "user_reminder_at": rem_local.astimezone(ZoneInfo("UTC")).isoformat() if rem_local else None,
        }
        await self.on_submit_payload(interaction, payload)


class EditTaskModal(discord.ui.Modal, title="Edit Task Details"):
    title_input = discord.ui.TextInput(label="Task Title", max_length=80)
    duration_input = discord.ui.TextInput(
        label="Estimated Total Time (0 = untimed)",
        placeholder="e.g. 1h 30m, 45m, or 0 for untimed",
        required=False,
        max_length=25,
    )
    reminder_input = discord.ui.TextInput(
        label="Reminder Time (e.g. 7:30 PM, or 'off')",
        placeholder="e.g. 7:30 PM, +30m, or 'off' to clear",
        required=False,
        max_length=20,
    )

    def __init__(
        self,
        task: dict[str, Any],
        plan_date: str,
        tz_name: str,
        day_offset: int,
        on_submit_edit: Callable[[discord.Interaction, str, int, str | None], Awaitable[None]],
    ):
        super().__init__()
        self.plan_date = plan_date
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.on_submit_edit = on_submit_edit

        self.title_input.default = str(task["title"])[:80]
        tot = int(task.get("total_mins") or 0)
        self.duration_input.default = f"{tot}m" if tot > 0 else "0"
        if task.get("user_reminder_at"):
            dt_utc = parse_iso_utc(task["user_reminder_at"])
            if dt_utc is not None:
                dt_loc = dt_utc.astimezone(ZoneInfo(tz_name))
                self.reminder_input.default = dt_loc.strftime("%I:%M %p").lstrip("0")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        new_title = self.title_input.value.strip()
        if not new_title:
            await _send_modal_error(interaction, "Task title cannot be empty.")
            return

        dur_raw = self.duration_input.value.strip()
        new_total_mins = 0
        if dur_raw and dur_raw.lower() not in ("0", "0m", "none", "untimed"):
            try:
                new_total_mins = parse_duration_minutes(dur_raw)
            except ValueError as exc:
                await _send_modal_error(interaction, str(exc))
                return

        now_local, target_ref = _target_local_date(self.plan_date, self.tz_name, self.day_offset)
        try:
            rem_local = parse_reminder_datetime(self.reminder_input.value, now_local, target_ref)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        rem_iso = rem_local.astimezone(ZoneInfo("UTC")).isoformat() if rem_local else None
        await self.on_submit_edit(interaction, new_title[:80], new_total_mins, rem_iso)


class McqScoreModal(discord.ui.Modal, title="Log Your MCQ Result"):
    attempted = discord.ui.TextInput(
        label="Questions Solved",
        placeholder="e.g. 90",
        max_length=4,
    )
    score = discord.ui.TextInput(
        label="Correct Answers OR % (or e.g. 68/90)",
        placeholder="e.g. 68  or  75.5%  or  68/90",
        max_length=15,
    )
    notes = discord.ui.TextInput(
        label="Topic / Weak-Area Note (Optional)",
        placeholder="e.g. Marrow GT-4, Revise antiarrhythmics",
        required=False,
        max_length=120,
    )

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        subject: str | None = None,
        topic: str | None = None,
        task: dict[str, Any] | None = None,
        prefill_mcqs: int | None = None,
        on_logged: Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]] | None = None,
    ):
        title_subj = (subject or (task.get("subject") if task else None) or "MCQ")[:24]
        super().__init__(title=f"Log MCQs — {title_subj}"[:45])
        self.bot = bot
        self.guild_id = guild_id
        self.subject = subject
        self.topic = topic
        self.task = task
        self.on_logged = on_logged
        if prefill_mcqs and prefill_mcqs > 0:
            self.attempted.default = str(int(prefill_mcqs))
        elif task and int(task.get("mcq_count", 0)) > 0:
            self.attempted.default = str(int(task["mcq_count"]))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            att = int(self.attempted.value.strip())
            total_q, correct_q, pct = parse_mcq_score(self.score.value, att)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        gs = await self.bot.db.get_guild_settings(self.guild_id)
        study_date = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        note_val = self.notes.value.strip() or None

        raw_subj = self.subject or (self.task.get("subject") if self.task else None) or "General / Mixed"
        canon_subj = normalize_subject(raw_subj) or raw_subj[:80]
        eff_topic = self.topic if self.topic is not None else (self.task.get("topic") if self.task else None)
        plan_task_id = int(self.task["id"]) if self.task else None
        mod_count = max(1, int(self.task.get("module_count") or 1)) if self.task else 1

        res = await self.bot.db.insert_mcq_result(
            guild_id=self.guild_id,
            user_id=interaction.user.id,
            plan_task_id=plan_task_id,
            study_date=study_date,
            subject=canon_subj,
            topic=eff_topic,
            module_count=mod_count,
            total_questions=total_q,
            correct_answers=correct_q,
            accuracy_pct=pct,
            notes=note_val,
        )
        await self.bot.db.update_user_prefs(interaction.user.id, last_subject=canon_subj, last_topic=eff_topic)
        if self.on_logged is not None:
            await self.on_logged(interaction, res)


class DailyGoalModal(discord.ui.Modal, title="Set Daily Focus Goal"):
    goal_hours = discord.ui.TextInput(
        label="Daily Focus Target (hours)",
        placeholder="e.g. 10 or 10.5",
        default="10",
        max_length=5,
    )

    def __init__(self, bot: StudyBot, on_done: Callable[[discord.Interaction], Awaitable[None]]):
        super().__init__()
        self.bot = bot
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            h = float(self.goal_hours.value.strip())
            if not (1.0 <= h <= 18.0):
                raise ValueError
        except ValueError:
            await _send_modal_error(interaction, "Please enter a number between `1` and `18` hours.")
            return
        await self.bot.db.update_user_prefs(interaction.user.id, daily_goal_mins=int(round(h * 60)))
        await self.on_done(interaction)


class PomodoroRoutineModal(discord.ui.Modal, title="Pomodoro & Short/Long Breaks"):
    focus_mins = discord.ui.TextInput(
        label="Focus Session Length (minutes)",
        placeholder="e.g. 50 (common: 25, 45, 50, or 60)",
        default="50",
        max_length=3,
    )
    short_break_mins = discord.ui.TextInput(
        label="Short Break After Each Focus (minutes)",
        placeholder="e.g. 10",
        default="10",
        max_length=2,
    )
    long_break_every = discord.ui.TextInput(
        label="Long Break After How Many Pomodoros?",
        placeholder="e.g. 3 (or 0 to turn off long breaks)",
        default="3",
        max_length=2,
    )
    long_break_mins = discord.ui.TextInput(
        label="Long Break Duration (minutes)",
        placeholder="e.g. 30",
        default="30",
        max_length=3,
    )

    def __init__(
        self,
        bot: StudyBot,
        on_done: Callable[[discord.Interaction], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            focus = int(self.focus_mins.value.strip())
            short_brk = int(self.short_break_mins.value.strip())
            every_n = int(self.long_break_every.value.strip())
            long_brk = int(self.long_break_mins.value.strip())
        except ValueError:
            await _send_modal_error(
                interaction,
                "Please enter whole numbers for all fields (e.g. `50`, `10`, `3`, `30`).",
            )
            return

        if not (10 <= focus <= 180):
            await _send_modal_error(interaction, "Focus session must be `10–180` minutes.")
            return
        if not (1 <= short_brk <= 60):
            await _send_modal_error(interaction, "Short break must be `1–60` minutes.")
            return
        if not (0 <= every_n <= 12):
            await _send_modal_error(interaction, "Long break interval must be `0–12` Pomodoros (`0` disables long breaks).")
            return
        if not (0 <= long_brk <= 120):
            await _send_modal_error(interaction, "Long break duration must be `0–120` minutes.")
            return
        if every_n > 0 and long_brk < short_brk:
            await _send_modal_error(
                interaction,
                "Long break duration should be at least as long as your short break (or set interval to `0`).",
            )
            return

        await self.bot.db.update_user_prefs(
            interaction.user.id,
            pomo_focus_mins=focus,
            pomo_short_break_mins=short_brk,
            pomo_long_break_every=every_n,
            pomo_long_break_mins=long_brk,
        )
        await self.on_done(interaction)


class VideoMcqDefaultsModal(discord.ui.Modal, title="Default Video & MCQ Helpers"):
    video_speed = discord.ui.TextInput(
        label="Default Video Playback Speed",
        placeholder="e.g. 1.0, 1.5, 1.7, 2.0",
        default="1.5",
        max_length=6,
    )
    notes_pct = discord.ui.TextInput(
        label="Default Extra Notes % (0 = none)",
        placeholder="e.g. 0, 25, 50, or 75",
        default="0",
        max_length=5,
    )
    mcq_pace = discord.ui.TextInput(
        label="Default MCQ Pace (mins per MCQ)",
        placeholder="e.g. 0.8, 1.0, or 1.2",
        default="1.0",
        max_length=5,
    )

    def __init__(
        self,
        bot: StudyBot,
        on_done: Callable[[discord.Interaction], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            spd = float(self.video_speed.value.strip().rstrip("xX"))
            if not (0.5 <= spd <= 3.0):
                raise ValueError("Video speed must be between `0.5` and `3.0`.")

            raw_n = self.notes_pct.value.strip().rstrip("%")
            n_pct = float(raw_n) if raw_n else 0.0
            if not (0.0 <= n_pct <= 200.0):
                raise ValueError("Notes % must be between `0` and `200`.")

            pace = float(self.mcq_pace.value.strip().rstrip("m"))
            if not (0.2 <= pace <= 10.0):
                raise ValueError("MCQ pace must be between `0.2` and `10.0` mins/MCQ.")
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        await self.bot.db.update_user_prefs(
            interaction.user.id,
            video_speed=spd,
            video_notes_ratio=round(n_pct / 100.0, 3),
            mcq_pace_mins=pace,
        )
        await self.on_done(interaction)


class CustomAllocateMinsModal(discord.ui.Modal, title="Allocate Custom Free Study Minutes"):
    mins_input = discord.ui.TextInput(
        label="How many minutes to assign to this task?",
        placeholder="e.g. 30 or 45",
        default="30",
        max_length=4,
    )

    def __init__(
        self,
        max_mins: int,
        task_title: str,
        on_done: Callable[[discord.Interaction, int], Awaitable[None]],
    ):
        super().__init__(title=f"Allot Free Mins → {task_title[:20]}"[:45])
        self.max_mins = max(1, int(max_mins))
        self.on_done = on_done
        self.mins_input.default = str(self.max_mins)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            mins = int(self.mins_input.value.strip())
            if not (1 <= mins <= self.max_mins):
                raise ValueError
        except ValueError:
            await _send_modal_error(
                interaction,
                f"Please enter a whole number between `1` and `{self.max_mins}` minutes.",
            )
            return
        await self.on_done(interaction, mins)
