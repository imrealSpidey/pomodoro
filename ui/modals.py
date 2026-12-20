from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import discord

from db.database import get_study_date_str, utc_now
from services.duration_parser import format_hhmm_12h, format_minutes, parse_clock_time, parse_duration_minutes, parse_mcq_score
from services.scheduler import estimate_qbank_task, estimate_video_task

if TYPE_CHECKING:
    from bot import StudyBot


async def _send_modal_error(interaction: discord.Interaction, message: str) -> None:
    embed = discord.Embed(title="⚠️ Invalid Input", description=message, colour=discord.Colour.brand_red())
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=True)


class SubjectModal(discord.ui.Modal, title="Set Current Study Subject"):
    subject = discord.ui.TextInput(
        label="What are you studying right now?",
        placeholder="e.g. Pathology - Inflammation, Marrow QBank (leave blank to clear)",
        required=False,
        max_length=40,
    )

    def __init__(self, bot: StudyBot, guild_id: int, channel_id: int):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.channel_id = channel_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        val = self.subject.value.strip() or None
        await self.bot.tracker.set_subject(self.guild_id, interaction.user.id, val)
        await self.bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
        msg = f"📚 Study subject set to **{val}**." if val else "🧹 Study subject cleared."
        await interaction.response.send_message(msg, ephemeral=True)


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


class VideoLectureModal(discord.ui.Modal, title="Add Video Lectures (+ Auto Notes Time)"):
    topic = discord.ui.TextInput(
        label="Subject / Lecture Topic",
        placeholder="e.g. Pathology - Cell Injury & Necrosis",
        max_length=80,
    )
    duration = discord.ui.TextInput(
        label="Total Raw Video Length",
        placeholder="e.g. 2h 30m, 150m, 1.5h, or 2:30",
        max_length=25,
    )

    def __init__(
        self,
        bot: StudyBot,
        plan_id: int,
        user_id: int,
        on_done: Callable[[discord.Interaction], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.plan_id = plan_id
        self.user_id = user_id
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            raw_mins = parse_duration_minutes(self.duration.value)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        prefs = await self.bot.db.get_user_prefs(self.user_id)
        speed = float(prefs.get("video_speed", 1.5))
        notes_ratio = float(prefs.get("video_notes_ratio", 0.5))
        watch_mins, notes_mins, total_mins = estimate_video_task(raw_mins, speed, notes_ratio)

        title = self.topic.value.strip()
        subject = title.split("-")[0].split(":")[0].strip()[:35] or title[:35]

        await self.bot.db.add_plan_task(
            plan_id=self.plan_id,
            task_type="video",
            title=title,
            subject=subject,
            raw_video_mins=raw_mins,
            playback_speed=speed,
            notes_ratio=notes_ratio,
            estimated_study_mins=watch_mins,
            estimated_notes_mins=notes_mins,
            total_mins=total_mins,
        )
        await self.on_done(interaction)


class QBankModal(discord.ui.Modal, title="Add QBank / MCQ Modules"):
    topic = discord.ui.TextInput(
        label="Subject / QBank Module",
        placeholder="e.g. Pharmacology - CVS & ANS",
        max_length=80,
    )
    modules = discord.ui.TextInput(
        label="How many modules?",
        placeholder="e.g. 2",
        default="1",
        max_length=3,
    )
    mcqs = discord.ui.TextInput(
        label="Approx. total MCQs across these modules",
        placeholder="e.g. 90",
        max_length=4,
    )

    def __init__(
        self,
        bot: StudyBot,
        plan_id: int,
        user_id: int,
        on_done: Callable[[discord.Interaction], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.plan_id = plan_id
        self.user_id = user_id
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            mod_count = int(self.modules.value.strip())
            mcq_count = int(self.mcqs.value.strip())
            if mod_count <= 0 or mcq_count <= 0 or mcq_count > 2000:
                raise ValueError
        except ValueError:
            await _send_modal_error(
                interaction,
                "Modules and total MCQs must be positive whole numbers (for example: `2` modules, `90` MCQs).",
            )
            return

        prefs = await self.bot.db.get_user_prefs(self.user_id)
        pace = float(prefs.get("mcq_pace_mins", 1.0))
        solve_mins, total_mins = estimate_qbank_task(mcq_count, pace, quick_review_mins=0)

        title = self.topic.value.strip()
        subject = title.split("-")[0].split(":")[0].strip()[:35] or title[:35]

        await self.bot.db.add_plan_task(
            plan_id=self.plan_id,
            task_type="qbank",
            title=title,
            subject=subject,
            module_count=mod_count,
            mcq_count=mcq_count,
            mcq_pace_mins=pace,
            quick_review_mins=0,
            estimated_study_mins=solve_mins,
            estimated_notes_mins=0,
            total_mins=total_mins,
        )
        await self.on_done(interaction)


class CustomTaskModal(discord.ui.Modal, title="Add Revision / Grand Test / Custom Task"):
    task_name = discord.ui.TextInput(
        label="Task Name",
        placeholder="e.g. Anki Flashcards, Grand Test, PSM Notes Revision",
        max_length=80,
    )
    duration = discord.ui.TextInput(
        label="Estimated Duration",
        placeholder="e.g. 45m, 1h 30m, 3.5h",
        max_length=25,
    )

    def __init__(
        self,
        bot: StudyBot,
        plan_id: int,
        on_done: Callable[[discord.Interaction], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.plan_id = plan_id
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            mins = parse_duration_minutes(self.duration.value)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        title = self.task_name.value.strip()
        subject = title.split("-")[0].split(":")[0].strip()[:35] or title[:35]
        await self.bot.db.add_plan_task(
            plan_id=self.plan_id,
            task_type="custom",
            title=title,
            subject=subject,
            estimated_study_mins=mins,
            total_mins=mins,
        )
        await self.on_done(interaction)


class McqScoreModal(discord.ui.Modal, title="Log Your MCQ Result (Optional)"):
    attempted = discord.ui.TextInput(
        label="Questions Attempted",
        placeholder="e.g. 90",
        max_length=4,
    )
    score = discord.ui.TextInput(
        label="Correct Answers OR Percentage",
        placeholder="e.g. 68  or  75.5%  or  68/90",
        max_length=15,
    )
    notes = discord.ui.TextInput(
        label="Weak Topic / Note (Optional)",
        placeholder="e.g. Revise antiarrhythmics & heart failure drugs",
        required=False,
        max_length=120,
    )

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        task: dict[str, Any],
        on_logged: Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.task = task
        self.on_logged = on_logged
        if int(task.get("mcq_count", 0)) > 0:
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
        subject = (self.task.get("subject") or self.task.get("title") or "QBank")[:40]
        mod_count = max(1, int(self.task.get("module_count") or 1))

        res = await self.bot.db.insert_mcq_result(
            guild_id=self.guild_id,
            user_id=interaction.user.id,
            plan_task_id=int(self.task["id"]),
            study_date=study_date,
            subject=subject,
            module_count=mod_count,
            total_questions=total_q,
            correct_answers=correct_q,
            accuracy_pct=pct,
            notes=note_val,
        )
        await self.on_logged(interaction, res)


class StartTimeModal(discord.ui.Modal, title="When Will You Start Studying?"):
    start_time = discord.ui.TextInput(
        label="Start time (or type 'now')",
        placeholder="e.g. 6:30 AM, 9:00 AM, 14:30, or now",
        default="now",
        max_length=20,
    )

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        study_date: str,
        on_done: Callable[[discord.Interaction, str], Awaitable[None]],
    ):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.study_date = study_date
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = self.start_time.value.strip().lower()
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        tz = ZoneInfo(gs["timezone"])
        now_local = utc_now().astimezone(tz)

        if raw == "now":
            # Round up cleanly to nearest 5 minutes
            rem = (5 - (now_local.minute % 5)) % 5
            rounded = (now_local + timedelta(minutes=rem)).replace(second=0, microsecond=0)
            hhmm = f"{rounded.hour:02d}:{rounded.minute:02d}"
            start_dt_utc = rounded.astimezone(ZoneInfo("UTC"))
        else:
            try:
                parsed_t = parse_clock_time(raw)
            except ValueError as exc:
                await _send_modal_error(interaction, str(exc))
                return
            hhmm = f"{parsed_t.hour:02d}:{parsed_t.minute:02d}"
            target_local = now_local.replace(hour=parsed_t.hour, minute=parsed_t.minute, second=0, microsecond=0)
            # If user is planning before midnight for tomorrow or entered early AM while after midnight
            if target_local < now_local - timedelta(hours=12):
                target_local += timedelta(days=1)
            start_dt_utc = target_local.astimezone(ZoneInfo("UTC"))

        await self.bot.db.try_create_checkin(self.guild_id, interaction.user.id, self.study_date)
        await self.bot.db.update_checkin(
            self.guild_id,
            interaction.user.id,
            self.study_date,
            planned_start_at=start_dt_utc.isoformat(),
            start_reminder_sent=0,
        )
        plan = await self.bot.db.get_daily_plan(self.guild_id, interaction.user.id, self.study_date)
        if plan is not None:
            await self.bot.db.update_daily_plan(plan["id"], start_time=hhmm)

        await self.on_done(interaction, hhmm)


class RoutineSettingsModal(discord.ui.Modal, title="My Routine & Daily Goal"):
    wake_time = discord.ui.TextInput(
        label="Usual Wake-Up Time (advisory)",
        placeholder="e.g. 6:00 AM",
        default="6:00 AM",
        max_length=15,
    )
    sleep_hours = discord.ui.TextInput(
        label="Target Sleep Hours",
        placeholder="e.g. 8",
        default="8",
        max_length=4,
    )
    daily_goal = discord.ui.TextInput(
        label="Daily Focus Goal (Hours)",
        placeholder="e.g. 10",
        default="10",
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
            wt = parse_clock_time(self.wake_time.value)
            sleep_h = float(self.sleep_hours.value.strip())
            goal_h = float(self.daily_goal.value.strip())
            if not (4.0 <= sleep_h <= 12.0 and 1.0 <= goal_h <= 18.0):
                raise ValueError("Sleep must be `4–12` hours and Daily Goal must be `1–18` hours.")
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        await self.bot.db.update_user_prefs(
            interaction.user.id,
            wake_time=f"{wt.hour:02d}:{wt.minute:02d}",
            target_sleep_mins=int(round(sleep_h * 60)),
            daily_goal_mins=int(round(goal_h * 60)),
        )
        await self.on_done(interaction)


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
        placeholder="e.g. 10 (water, stretch, rest eyes)",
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
        placeholder="e.g. 30 (proper rest & recharge)",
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
                "Long break duration should be at least as long as your short break (or set interval to `0` to turn off long breaks).",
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


class MealEditModal(discord.ui.Modal, title="Customize Meal Time & Duration"):
    time_input = discord.ui.TextInput(
        label="Meal Time (e.g. 1:30 PM, or 'skip')",
        placeholder="e.g. 1:30 PM, 9:00 PM, or skip",
        default="1:30 PM",
        max_length=20,
    )
    duration_input = discord.ui.TextInput(
        label="Duration in minutes (0 to skip)",
        placeholder="e.g. 30 or 45",
        default="35",
        max_length=3,
    )

    def __init__(
        self,
        meal: dict[str, Any],
        on_done: Callable[[discord.Interaction, str, str, int], Awaitable[None]],
    ):
        super().__init__(title=f"Edit {meal['label']}"[:45])
        self.meal = meal
        self.on_done = on_done
        self.time_input.default = format_hhmm_12h(meal["time_hhmm"])
        self.duration_input.default = str(int(meal["duration_mins"]))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_t = self.time_input.value.strip().lower()
        raw_d = self.duration_input.value.strip().lower()

        if raw_t in ("skip", "none", "off", "no"):
            await self.on_done(interaction, "skipped", self.meal["time_hhmm"], int(self.meal["duration_mins"]))
            return
        if raw_t in ("had", "done", "already", "already had"):
            await self.on_done(interaction, "already_had", self.meal["time_hhmm"], int(self.meal["duration_mins"]))
            return

        try:
            parsed_t = parse_clock_time(raw_t)
        except ValueError as exc:
            await _send_modal_error(interaction, str(exc))
            return

        try:
            dur = int(raw_d)
            if not (0 <= dur <= 180):
                raise ValueError
        except ValueError:
            await _send_modal_error(interaction, "Duration must be between `0` and `180` minutes (`0` skips this meal).")
            return

        hhmm = f"{parsed_t.hour:02d}:{parsed_t.minute:02d}"
        if dur == 0:
            await self.on_done(interaction, "skipped", hhmm, int(self.meal["duration_mins"]))
            return
        await self.on_done(interaction, "scheduled", hhmm, dur)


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


