from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord

from db.database import get_study_date, get_study_date_str, parse_iso_utc, utc_now
from services.duration_parser import format_minutes
from services.scheduler import (
    evaluate_midnight_load,
    task_is_timed,
    task_remaining_mins,
)
from services.syllabus import (
    SUBJECTS,
    build_topic_dropdown_choices,
    format_subject_topic,
    normalize_subject,
)

if TYPE_CHECKING:
    from bot import StudyBot


async def _assess_today_load(
    bot: StudyBot,
    guild_id: int,
    user_id: int,
    tasks: list[dict[str, Any]],
    *,
    extra_study_mins: int = 0,
    replacing_task_id: int | None = None,
):
    gs = await bot.db.get_guild_settings(guild_id)
    prefs = await bot.db.get_user_prefs(user_id)
    tz = ZoneInfo(gs["timezone"])
    now_local = utc_now().astimezone(tz)

    rem_mins = 0
    for t in tasks:
        if replacing_task_id is not None and int(t["id"]) == replacing_task_id:
            continue
        if t["status"] in ("pending", "in_progress") and task_is_timed(t):
            rem_mins += task_remaining_mins(t)
    rem_mins += max(0, int(extra_study_mins))

    return evaluate_midnight_load(
        now_local,
        rem_mins,
        day_reset_hour=int(gs["day_reset_hour"]),
        pomo_focus_mins=int(prefs.get("pomo_focus_mins", 50)),
        pomo_short_break_mins=int(prefs.get("pomo_short_break_mins", 10)),
        pomo_long_break_every=int(prefs.get("pomo_long_break_every", 3)),
        pomo_long_break_mins=int(prefs.get("pomo_long_break_mins", 30)),
    )


async def build_planner_embed(
    bot: StudyBot,
    guild_id: int,
    user: discord.abc.User,
    day_offset: int = 0,
) -> tuple[discord.Embed, dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    gs = await bot.db.get_guild_settings(guild_id)
    prefs = await bot.db.get_user_prefs(user.id)
    today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    target_date = (today_obj + timedelta(days=day_offset)).isoformat()

    plan = await bot.db.get_or_create_daily_plan(
        guild_id,
        user.id,
        target_date,
        start_time=prefs.get("wake_time", "06:00"),
        target_bedtime="23:00",
    )
    tasks = await bot.db.get_plan_tasks(int(plan["id"]))

    day_label = "Today" if day_offset == 0 else "Tomorrow"
    exam_tag = ""
    if gs.get("exam_date"):
        try:
            days_left = (date.fromisoformat(gs["exam_date"]) - today_obj).days
            if days_left >= 0:
                exam_tag = f" • 📅 {days_left}d to {gs.get('exam_name', 'FMGE')}"
        except ValueError:
            pass

    pomo_focus = int(prefs.get("pomo_focus_mins", 50))
    pomo_short = int(prefs.get("pomo_short_break_mins", 10))
    pomo_every = int(prefs.get("pomo_long_break_every", 3))
    pomo_long = int(prefs.get("pomo_long_break_mins", 30))
    pomo_str = f"{pomo_focus}/{pomo_short}m"
    if pomo_every > 0 and pomo_long > 0:
        pomo_str += f" • {pomo_long}m after {pomo_every}"
    rem_mode = "ON" if prefs.get("task_reminders_enabled", 0) else "OFF"

    embed = discord.Embed(
        title=f"📋 {day_label}'s Study Plan ({target_date}){exam_tag}",
        colour=discord.Colour.teal(),
    )

    header_meta = f"**Pomodoro:** `{pomo_str}`  •  **Opt-In Task Reminders:** `{rem_mode}`"
    free_banner = ""
    if day_offset == 0:
        free_secs = await bot.tracker.get_unallocated_focus_secs_with_live(guild_id, user.id, target_date)
        if free_secs >= 60:
            free_banner = (
                f"\n♻️ **Unallocated Free Study Today:** `{format_minutes(free_secs // 60)}` "
                f"*(Tap **Allot Free Study** below to count it toward a task!)*"
            )

    if not tasks:
        embed.description = (
            f"{header_meta}{free_banner}\n\n"
            "Your checklist is empty! Tap **📖 + Task**, **🎬 + Video**, or **📝 + QBank** below to add what you're studying—no forced timetable."
        )
        embed.set_footer(text="Tip: Join any Study Hall VC to link a task and track focused hours automatically.")
        return embed, plan, tasks, prefs

    active_tasks = [t for t in tasks if t["status"] in ("pending", "in_progress")]
    done_tasks = [t for t in tasks if t["status"] == "done"]
    deferred_tasks = [t for t in tasks if t["status"] == "deferred"]

    sleep_banner = ""
    timed_summary = ""
    if day_offset == 0:
        assessment = await _assess_today_load(bot, guild_id, user.id, tasks)
        if assessment.remaining_study_mins > 0:
            end_str = assessment.projected_end_local.strftime("%I:%M %p").lstrip("0")
            timed_summary = (
                f"\n**Remaining Timed Load:** `{format_minutes(assessment.remaining_study_mins)}` study "
                f"+ `~{format_minutes(assessment.break_mins)}` breaks → Finish ~`{end_str}`"
            )
            if assessment.is_past_midnight:
                sleep_banner = (
                    f"\n🌙 **Sleep Cycle Warning:** Remaining timed tasks finish around **{end_str}** (past **12:00 AM**). "
                    f"Consider moving 1 task to Tomorrow so you wake fresh for early-morning exam hours!"
                )
            elif assessment.is_past_11pm:
                sleep_banner = (
                    f"\n💡 **Bedtime Tip:** Projected finish is around **{end_str}**—try wrapping up by **11:00 PM – 12:00 AM**."
                )
    else:
        tmrw_timed = sum(task_remaining_mins(t) for t in active_tasks if task_is_timed(t))
        if tmrw_timed > 0:
            timed_summary = f"\n**Planned Timed Load:** `{format_minutes(tmrw_timed)}`"

    embed.description = f"{header_meta}{timed_summary}{sleep_banner}{free_banner}"

    if active_tasks:
        tz = ZoneInfo(gs["timezone"])
        lines: list[str] = []
        for idx, t in enumerate(active_tasks, start=1):
            icon = "▶️" if t["status"] == "in_progress" else "⬜"
            type_icon = {"video": "🎬", "qbank": "📝", "custom": "📖"}.get(t["task_type"], "📖")
            subj_lbl = format_subject_topic(t.get("subject"), t.get("topic")) if t.get("subject") else ""
            subj_part = f" `[{subj_lbl}]`" if subj_lbl else ""

            logged_m = int(t.get("logged_focus_secs", 0)) // 60
            if task_is_timed(t):
                rem_m = task_remaining_mins(t)
                if logged_m > 0:
                    time_part = f" — `{format_minutes(logged_m)}/{format_minutes(int(t['total_mins']))}` (**{format_minutes(rem_m)} left**)"
                else:
                    time_part = f" — **{format_minutes(int(t['total_mins']))}**"
            else:
                if logged_m > 0:
                    time_part = f" — `{format_minutes(logged_m)} focused`"
                else:
                    time_part = " — *untimed*"

            if t["task_type"] == "qbank" and int(t.get("mcq_count", 0)) > 0:
                time_part = f" ({t['mcq_count']} MCQs)" + time_part

            rem_part = ""
            if t.get("user_reminder_at") and not t.get("reminder_sent"):
                dt_utc = parse_iso_utc(t["user_reminder_at"])
                if dt_utc is not None:
                    dt_loc = dt_utc.astimezone(tz)
                    t_str = dt_loc.strftime("%I:%M %p").lstrip("0")
                    off_note = " *(reminders OFF)*" if not prefs.get("task_reminders_enabled", 0) else ""
                    rem_part = f" • ⏰ `{t_str}`{off_note}"

            lines.append(f"`{idx}.` {icon} {type_icon} **{t['title']}**{subj_part}{time_part}{rem_part}")

        # Split safely to stay under Discord's 1024-char field limit
        chunks: list[list[str]] = []
        cur_chunk: list[str] = []
        cur_len = 0
        for line in lines:
            add_len = len(line) + (1 if cur_chunk else 0)
            if cur_chunk and cur_len + add_len > 950:
                chunks.append(cur_chunk)
                cur_chunk = [line]
                cur_len = len(line)
            else:
                cur_chunk.append(line)
                cur_len += add_len
        if cur_chunk:
            chunks.append(cur_chunk)
        for idx, chunk in enumerate(chunks[:5]):
            fname = f"📌 To-Do List ({len(active_tasks)} left)" if idx == 0 else f"📌 To-Do List (cont. {idx + 1})"
            embed.add_field(name=fname, value="\n".join(chunk), inline=False)

    if done_tasks:
        done_lines: list[str] = []
        for t in done_tasks:
            logged_m = int(t.get("logged_focus_secs", 0)) // 60
            extra = format_minutes(logged_m) if logged_m > 0 else (
                format_minutes(int(t["total_mins"])) if task_is_timed(t) else "done"
            )
            if t["task_type"] == "qbank":
                res = await bot.db.get_mcq_result_for_task(int(t["id"]))
                if res:
                    extra = f"**{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
            done_lines.append(f"✅ ~~{t['title']}~~ ({extra})")
        embed.add_field(
            name=f"Completed ({len(done_tasks)}/{len(tasks)})",
            value="\n".join(done_lines[:10]),
            inline=False,
        )

    if deferred_tasks:
        def_lines = [f"⏭️ {t['title']}" for t in deferred_tasks[:5]]
        embed.add_field(name="Moved to Tomorrow", value="\n".join(def_lines), inline=False)

    embed.set_footer(
        text="Pick any task in the dropdown to Edit, Mark Done, Apply Free Study, or Move to Tomorrow."
    )
    return embed, plan, tasks, prefs


async def open_planner_for_user(
    bot: StudyBot,
    interaction: discord.Interaction,
    day_offset: int = 0,
    edit_existing: bool = False,
) -> None:
    if interaction.guild is None:
        return
    if isinstance(interaction.user, discord.Member):
        await bot.checkin.maybe_trigger_checkin(interaction.guild, interaction.user, silent=True)

    embed, plan, tasks, prefs = await build_planner_embed(bot, interaction.guild.id, interaction.user, day_offset)
    view = PlannerView(bot, interaction.guild.id, interaction.user.id, plan, tasks, prefs, day_offset)
    if edit_existing:
        await interaction.response.edit_message(embed=embed, view=view)
    elif interaction.response.is_done():
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)
    else:
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def _reopen_task_to_pending(
    bot: StudyBot,
    guild_id: int,
    user_id: int,
    task: dict[str, Any],
    delete_mcq_result_id: int | None = None,
) -> None:
    if delete_mcq_result_id is not None:
        await bot.db.delete_mcq_result(int(delete_mcq_result_id))
    await bot.db.update_plan_task(
        int(task["id"]),
        status="pending",
        completed_at=None,
        reminder_sent=0,
    )


async def _save_task_payload_to_plan(
    bot: StudyBot,
    guild_id: int,
    user_id: int,
    plan_date: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    prefs = await bot.db.get_user_prefs(user_id)
    plan = await bot.db.get_or_create_daily_plan(
        guild_id,
        user_id,
        plan_date,
        start_time=prefs.get("wake_time", "06:00"),
        target_bedtime="23:00",
    )
    canon_subj = normalize_subject(payload.get("subject")) or payload.get("subject") or "General / Mixed"
    clean_topic = payload.get("topic")
    if canon_subj and clean_topic:
        clean_topic, _ = await bot.db.add_or_use_custom_topic(guild_id, canon_subj, clean_topic, user_id)
    await bot.db.update_user_prefs(user_id, last_subject=canon_subj, last_topic=clean_topic)

    return await bot.db.add_plan_task(
        plan_id=int(plan["id"]),
        task_type=payload["task_type"],
        title=payload["title"],
        subject=canon_subj,
        topic=clean_topic,
        raw_video_mins=int(payload.get("raw_video_mins", 0)),
        playback_speed=float(payload.get("playback_speed", 1.5)),
        notes_ratio=float(payload.get("notes_ratio", 0.0)),
        module_count=int(payload.get("module_count", 0)),
        mcq_count=int(payload.get("mcq_count", 0)),
        mcq_pace_mins=float(payload.get("mcq_pace_mins", 1.0)),
        quick_review_mins=int(payload.get("quick_review_mins", 0)),
        estimated_study_mins=int(payload.get("estimated_study_mins", 0)),
        estimated_notes_mins=int(payload.get("estimated_notes_mins", 0)),
        total_mins=int(payload.get("total_mins", 0)),
        user_reminder_at=payload.get("user_reminder_at"),
        reminder_sent=0,
    )


class ReminderEnablePromptView(discord.ui.View):
    """Shown if user sets a reminder time on a task while global Task Reminders are OFF."""

    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task_title: str, day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task_title = task_title
        self.day_offset = day_offset

    @discord.ui.button(label="✅ Enable Task Reminders (DM)", style=discord.ButtonStyle.success, row=0)
    async def enable_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.update_user_prefs(self.user_id, task_reminders_enabled=1)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="Keep OFF & Back to /plan", style=discord.ButtonStyle.secondary, row=0)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


async def _after_task_saved_reply(
    bot: StudyBot,
    interaction: discord.Interaction,
    guild_id: int,
    user_id: int,
    title: str,
    user_reminder_at: str | None,
    day_offset: int,
) -> None:
    if user_reminder_at:
        prefs = await bot.db.get_user_prefs(user_id)
        if not prefs.get("task_reminders_enabled", 0):
            dt_utc = parse_iso_utc(user_reminder_at)
            ts_str = f"<t:{int(dt_utc.timestamp())}:t>" if dt_utc else "that time"
            embed = discord.Embed(
                title=f"⏰ Saved: {title}",
                description=(
                    f"Your task is saved with a reminder for **{ts_str}**, but your **Task Reminders** toggle is currently **OFF**.\n\n"
                    f"Tap **✅ Enable Task Reminders (DM)** below if you'd like me to DM you when your tasks are due!"
                ),
                colour=discord.Colour.gold(),
            )
            view = ReminderEnablePromptView(bot, guild_id, user_id, title, day_offset)
            if interaction.response.is_done():
                await interaction.followup.send(embed=embed, view=view, ephemeral=True)
            else:
                await interaction.response.edit_message(embed=embed, view=view)
            return

    await open_planner_for_user(bot, interaction, day_offset=day_offset, edit_existing=True)


class MidnightConfirmView(discord.ui.View):
    """Confirms whether to keep an ambitious timed task on Today when it pushes past 12:00 AM."""

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        today_date: str,
        tomorrow_date: str,
        payload: dict[str, Any],
        day_offset: int = 0,
        editing_task_id: int | None = None,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.today_date = today_date
        self.tomorrow_date = tomorrow_date
        self.payload = payload
        self.day_offset = day_offset
        self.editing_task_id = editing_task_id

    @discord.ui.button(label="✅ Add to Today Anyway", style=discord.ButtonStyle.danger, row=0)
    async def keep_today(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.editing_task_id is not None:
            await self.bot.db.update_plan_task(
                self.editing_task_id,
                title=self.payload["title"],
                total_mins=int(self.payload["total_mins"]),
                estimated_study_mins=int(self.payload["total_mins"]),
                user_reminder_at=self.payload.get("user_reminder_at"),
                reminder_sent=0,
            )
        else:
            await _save_task_payload_to_plan(self.bot, self.guild_id, self.user_id, self.today_date, self.payload)
        await _after_task_saved_reply(
            self.bot,
            interaction,
            self.guild_id,
            self.user_id,
            self.payload["title"],
            self.payload.get("user_reminder_at"),
            self.day_offset,
        )

    @discord.ui.button(label="📆 Move to Tomorrow Instead", style=discord.ButtonStyle.success, row=0)
    async def move_tomorrow(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rem = self.payload.get("user_reminder_at")
        shifted_rem = rem
        if rem:
            dt = parse_iso_utc(rem)
            if dt is not None:
                shifted_rem = (dt + timedelta(days=1)).isoformat()

        tmrw_payload = dict(self.payload, user_reminder_at=shifted_rem)
        if self.editing_task_id is not None:
            orig = await self.bot.db.get_plan_task(self.editing_task_id)
            if orig is not None:
                tmrw_payload = {
                    "task_type": orig["task_type"],
                    "title": self.payload["title"],
                    "subject": orig.get("subject"),
                    "topic": orig.get("topic"),
                    "raw_video_mins": int(orig.get("raw_video_mins", 0)),
                    "playback_speed": float(orig.get("playback_speed", 1.5)),
                    "notes_ratio": float(orig.get("notes_ratio", 0.0)),
                    "module_count": int(orig.get("module_count", 0)),
                    "mcq_count": int(orig.get("mcq_count", 0)),
                    "mcq_pace_mins": float(orig.get("mcq_pace_mins", 1.0)),
                    "quick_review_mins": int(orig.get("quick_review_mins", 0)),
                    "estimated_study_mins": int(self.payload["total_mins"]),
                    "estimated_notes_mins": int(orig.get("estimated_notes_mins", 0)),
                    "total_mins": int(self.payload["total_mins"]),
                    "user_reminder_at": shifted_rem,
                }
                await self.bot.db.update_plan_task(self.editing_task_id, status="deferred")
        await _save_task_payload_to_plan(self.bot, self.guild_id, self.user_id, self.tomorrow_date, tmrw_payload)
        await _after_task_saved_reply(
            self.bot,
            interaction,
            self.guild_id,
            self.user_id,
            tmrw_payload["title"],
            shifted_rem,
            1,
        )

    @discord.ui.button(label="❌ Cancel", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


async def _handle_task_payload_submit(
    bot: StudyBot,
    interaction: discord.Interaction,
    guild_id: int,
    user_id: int,
    day_offset: int,
    payload: dict[str, Any],
    editing_task_id: int | None = None,
) -> None:
    gs = await bot.db.get_guild_settings(guild_id)
    today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    today_date = today_obj.isoformat()
    tomorrow_date = (today_obj + timedelta(days=1)).isoformat()
    target_date = (today_obj + timedelta(days=day_offset)).isoformat()

    cand_mins = int(payload.get("total_mins") or 0)
    if day_offset == 0 and cand_mins > 0:
        plan = await bot.db.get_or_create_daily_plan(guild_id, user_id, today_date)
        tasks = await bot.db.get_plan_tasks(int(plan["id"]))
        assessment = await _assess_today_load(
            bot,
            guild_id,
            user_id,
            tasks,
            extra_study_mins=cand_mins,
            replacing_task_id=editing_task_id,
        )
        if assessment.is_past_midnight:
            end_str = assessment.projected_end_local.strftime("%I:%M %p").lstrip("0")
            embed = discord.Embed(
                title="⚠️ Too Ambitious for Today (Past 12:00 AM)",
                description=(
                    f"Adding **{payload['title']}** (`{format_minutes(cand_mins)}`) brings Today's remaining workload to "
                    f"**{format_minutes(assessment.remaining_study_mins)}** (+ `~{format_minutes(assessment.break_mins)}` Pomodoro breaks), "
                    f"pushing your finish around **{end_str}** (past **12:00 AM**).\n\n"
                    f"Sleeping by **11:00 PM – 12:00 AM** protects your memory & early-morning exam alertness. "
                    f"Are you sure you want to keep this on Today?"
                ),
                colour=discord.Colour.orange(),
            )
            view = MidnightConfirmView(
                bot,
                guild_id,
                user_id,
                today_date,
                tomorrow_date,
                payload,
                day_offset=day_offset,
                editing_task_id=editing_task_id,
            )
            await interaction.response.edit_message(embed=embed, view=view)
            return

    if editing_task_id is not None:
        await bot.db.update_plan_task(
            editing_task_id,
            title=payload["title"],
            total_mins=int(payload["total_mins"]),
            estimated_study_mins=int(payload["total_mins"]),
            user_reminder_at=payload.get("user_reminder_at"),
            reminder_sent=0,
        )
    else:
        await _save_task_payload_to_plan(bot, guild_id, user_id, target_date, payload)

    await _after_task_saved_reply(
        bot,
        interaction,
        guild_id,
        user_id,
        payload["title"],
        payload.get("user_reminder_at"),
        day_offset,
    )


class PostMcqLoggedView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        logged_result: dict[str, Any],
        return_to_planner: bool = False,
        day_offset: int = 0,
    ):
        super().__init__(timeout=240)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.logged_result = logged_result
        self.return_to_planner = return_to_planner
        self.day_offset = day_offset
        if not return_to_planner:
            self.back_plan.label = "📋 Open My /plan"

    @discord.ui.button(label="📣 Share Score with Friends", style=discord.ButtonStyle.primary, row=0)
    async def share_score(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        res = self.logged_result
        subj_lbl = format_subject_topic(res.get("subject"), res.get("topic"))
        embed = discord.Embed(
            title=f"📝 {interaction.user.display_name} logged an MCQ Session!",
            description=(
                f"**Topic:** {subj_lbl}\n"
                f"**Score:** **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
                + (f"\n**Note:** {res['notes']}" if res.get("notes") else "")
            ),
            colour=discord.Colour.green(),
        )
        button.disabled = True
        await interaction.response.send_message(embed=embed, ephemeral=False)

    @discord.ui.button(label="📝 Log Another", style=discord.ButtonStyle.success, row=0)
    async def log_another(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_mcq_quick_log(
            self.bot,
            interaction,
            return_to_planner=self.return_to_planner,
            day_offset=self.day_offset,
            edit_existing=True,
        )

    @discord.ui.button(label="← Back to /plan", style=discord.ButtonStyle.secondary, row=0)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class SubjectTopicPickerView(discord.ui.View):
    """
    1-step fast path + Subject/Topic dropdown picker for:
      - purpose='custom' | 'video' | 'qbank'
      - purpose='mcq' (standalone quick-log)
      - purpose='edit_subject' (updating an existing task's subject & topic)
    """

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        prefs: dict[str, Any],
        plan_date: str,
        tz_name: str,
        day_offset: int = 0,
        purpose: str = "custom",
        selected_subject: str | None = None,
        custom_topic_names: list[str] | None = None,
        edit_task: dict[str, Any] | None = None,
        return_to_planner: bool = True,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.prefs = prefs
        self.plan_date = plan_date
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.purpose = purpose
        self.selected_subject = selected_subject
        self.custom_topic_names = list(custom_topic_names or [])
        self.edit_task = edit_task
        self.return_to_planner = return_to_planner
        self._rebuild()

    def build_embed(self) -> discord.Embed:
        titles = {
            "custom": "📖 Add Study Task — Pick Subject & Topic",
            "video": "🎬 Add Video Lecture — Pick Subject & Topic",
            "qbank": "📝 Add QBank / MCQs — Pick Subject & Topic",
            "mcq": "📝 Quick Log MCQs — Pick Subject & Topic",
            "edit_subject": f"🏷️ Update Subject & Topic — {self.edit_task['title'][:40] if self.edit_task else 'Task'}",
        }
        desc = (
            "Tap **⚡ Quick** to reuse your last subject/topic in 1 click, "
            "or choose a **Subject** and **Topic** below so your hours & MCQs count on per-topic leaderboards!"
        )
        if self.selected_subject:
            desc += f"\n\n**Selected Subject:** `{self.selected_subject}` — pick a topic below (or `Full Subject`)."
        return discord.Embed(title=titles.get(self.purpose, "Pick Subject & Topic"), description=desc, colour=discord.Colour.blurple())

    async def _launch_for_choice(self, interaction: discord.Interaction, subject: str, topic: str | None) -> None:
        from ui.modals import McqScoreModal, QBankModal, QuickTaskModal, VideoLectureModal

        if self.purpose == "edit_subject" and self.edit_task is not None:
            canon_s = normalize_subject(subject) or subject
            clean_t = topic
            if canon_s and clean_t:
                clean_t, _ = await self.bot.db.add_or_use_custom_topic(
                    self.guild_id, canon_s, clean_t, self.user_id
                )
            await self.bot.db.update_plan_task(int(self.edit_task["id"]), subject=canon_s, topic=clean_t)
            await self.bot.db.update_user_prefs(self.user_id, last_subject=canon_s, last_topic=clean_t)
            fresh = await self.bot.db.get_plan_task(int(self.edit_task["id"]))
            if fresh:
                embed = discord.Embed(
                    title=f"Manage Task: {fresh['title']}",
                    description=(
                        f"**Subject / Topic:** `{format_subject_topic(fresh.get('subject'), fresh.get('topic'))}`\n"
                        f"**Type:** `{fresh['task_type'].upper()}`  •  "
                        f"**Duration:** `{format_minutes(int(fresh['total_mins'])) if task_is_timed(fresh) else 'Untimed'}`"
                    ),
                    colour=discord.Colour.blurple(),
                )
                await interaction.response.edit_message(
                    embed=embed,
                    view=TaskActionView(self.bot, self.guild_id, self.user_id, fresh, self.day_offset),
                )
                return
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return

        if self.purpose == "mcq":
            async def _after_mcq(sub_inter: discord.Interaction, res: dict[str, Any]) -> None:
                subj_lbl = format_subject_topic(res.get("subject"), res.get("topic"))
                embed = discord.Embed(
                    title="🎯 MCQ Result Logged!",
                    description=(
                        f"**Topic:** {subj_lbl}\n"
                        f"**Score:** **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
                        + (f"\n**Note:** {res['notes']}" if res.get("notes") else "")
                    ),
                    colour=discord.Colour.green(),
                )
                v = PostMcqLoggedView(
                    self.bot,
                    self.guild_id,
                    self.user_id,
                    res,
                    return_to_planner=self.return_to_planner,
                    day_offset=self.day_offset,
                )
                if sub_inter.response.is_done():
                    await sub_inter.followup.send(embed=embed, view=v, ephemeral=True)
                elif sub_inter.message is not None:
                    await sub_inter.response.edit_message(embed=embed, view=v)
                else:
                    await sub_inter.response.send_message(embed=embed, view=v, ephemeral=True)

            await interaction.response.send_modal(
                McqScoreModal(self.bot, self.guild_id, subject=subject, topic=topic, on_logged=_after_mcq)
            )
            return

        async def _on_payload(sub_inter: discord.Interaction, payload: dict[str, Any]) -> None:
            await _handle_task_payload_submit(
                self.bot,
                sub_inter,
                self.guild_id,
                self.user_id,
                self.day_offset,
                payload,
            )

        if self.purpose == "video":
            await interaction.response.send_modal(
                VideoLectureModal(
                    subject,
                    topic,
                    self.plan_date,
                    self.tz_name,
                    self.day_offset,
                    float(self.prefs.get("video_speed", 1.5)),
                    float(self.prefs.get("video_notes_ratio", 0.0)),
                    _on_payload,
                )
            )
        elif self.purpose == "qbank":
            await interaction.response.send_modal(
                QBankModal(
                    subject,
                    topic,
                    self.plan_date,
                    self.tz_name,
                    self.day_offset,
                    float(self.prefs.get("mcq_pace_mins", 1.0)),
                    _on_payload,
                )
            )
        else:
            await interaction.response.send_modal(
                QuickTaskModal(subject, topic, self.plan_date, self.tz_name, self.day_offset, _on_payload)
            )

    def _rebuild(self) -> None:
        self.clear_items()

        # Row 0: Fast paths + Back
        last_s = normalize_subject(self.prefs.get("last_subject")) or self.prefs.get("last_subject")
        last_t = self.prefs.get("last_topic")
        if last_s:
            q_lbl = f"⚡ {format_subject_topic(last_s, last_t)}"[:78]
            quick_btn = discord.ui.Button(label=q_lbl, style=discord.ButtonStyle.success, row=0)

            async def _quick_cb(inter: discord.Interaction, s: str = last_s, t: str | None = last_t) -> None:
                await self._launch_for_choice(inter, s, t)

            quick_btn.callback = _quick_cb
            self.add_item(quick_btn)

        skip_btn = discord.ui.Button(label="⏭️ General / Mixed", style=discord.ButtonStyle.primary, row=0)

        async def _skip_cb(inter: discord.Interaction) -> None:
            await self._launch_for_choice(inter, "General / Mixed", None)

        skip_btn.callback = _skip_cb
        self.add_item(skip_btn)

        if self.return_to_planner or self.edit_task is not None:
            back_btn = discord.ui.Button(label="← Back", style=discord.ButtonStyle.secondary, row=0)

            async def _back_cb(inter: discord.Interaction) -> None:
                await open_planner_for_user(self.bot, inter, day_offset=self.day_offset, edit_existing=True)

            back_btn.callback = _back_cb
            self.add_item(back_btn)

        # Row 1: Canonical 20-subject Select
        subj_opts = [
            discord.SelectOption(label=s, value=s, default=(self.selected_subject == s))
            for s in SUBJECTS[:25]
        ]
        subj_sel = discord.ui.Select(placeholder="📚 Pick a Subject...", options=subj_opts, row=1)

        async def _subj_cb(inter: discord.Interaction) -> None:
            chosen_s = subj_sel.values[0]
            self.selected_subject = chosen_s
            customs = await self.bot.db.list_custom_topics(self.guild_id, chosen_s, limit=20)
            self.custom_topic_names = [str(r["topic_name"]) for r in customs]
            self._rebuild()
            await inter.response.edit_message(embed=self.build_embed(), view=self)

        subj_sel.callback = _subj_cb
        self.add_item(subj_sel)

        # Row 2: Topic Select once Subject is picked
        if self.selected_subject:
            choices = build_topic_dropdown_choices(
                self.selected_subject,
                self.custom_topic_names,
                include_full_subject=True,
                include_create_option=True,
                max_total=25,
            )
            t_opts = [
                discord.SelectOption(
                    label=lbl,
                    value=val,
                    description="Server custom topic" if is_cust else None,
                )
                for lbl, val, is_cust in choices
            ]
            t_sel = discord.ui.Select(
                placeholder=f"🏷️ Pick Topic in {self.selected_subject}...",
                options=t_opts[:25],
                row=2,
            )

            async def _topic_cb(inter: discord.Interaction) -> None:
                assert self.selected_subject is not None
                val = t_sel.values[0]
                if val == "__custom__":
                    from ui.modals import CustomTopicModal

                    async def _after_custom(sub_inter: discord.Interaction, new_topic: str) -> None:
                        assert self.selected_subject is not None
                        saved_topic, _ = await self.bot.db.add_or_use_custom_topic(
                            self.guild_id, self.selected_subject, new_topic, self.user_id
                        )
                        if self.purpose == "edit_subject":
                            await self._launch_for_choice(sub_inter, self.selected_subject, saved_topic)
                            return
                        # Discord forbids opening a second modal from modal submit — provide 1-click Continue
                        cont_v = discord.ui.View(timeout=120)
                        cont_btn = discord.ui.Button(
                            label=f"▶ Continue ({saved_topic[:45]})",
                            style=discord.ButtonStyle.success,
                            row=0,
                        )

                        async def _cont_cb(c_inter: discord.Interaction) -> None:
                            assert self.selected_subject is not None
                            await self._launch_for_choice(c_inter, self.selected_subject, saved_topic)

                        cont_btn.callback = _cont_cb
                        cont_v.add_item(cont_btn)
                        await sub_inter.response.edit_message(
                            embed=discord.Embed(
                                title="✅ Custom Topic Ready",
                                description=f"Saved **{format_subject_topic(self.selected_subject, saved_topic)}**! Tap below to enter details:",
                                colour=discord.Colour.green(),
                            ),
                            view=cont_v,
                        )

                    await inter.response.send_modal(CustomTopicModal(self.selected_subject, _after_custom))
                    return

                chosen_t = None if val == "__full__" else val
                await self._launch_for_choice(inter, self.selected_subject, chosen_t)

            t_sel.callback = _topic_cb
            self.add_item(t_sel)


async def open_mcq_quick_log(
    bot: StudyBot,
    interaction: discord.Interaction,
    return_to_planner: bool = False,
    day_offset: int = 0,
    edit_existing: bool = False,
) -> None:
    if interaction.guild is None:
        return
    gs = await bot.db.get_guild_settings(interaction.guild.id)
    prefs = await bot.db.get_user_prefs(interaction.user.id)
    today_str = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    view = SubjectTopicPickerView(
        bot=bot,
        guild_id=interaction.guild.id,
        user_id=interaction.user.id,
        prefs=prefs,
        plan_date=today_str,
        tz_name=gs["timezone"],
        day_offset=day_offset,
        purpose="mcq",
        return_to_planner=return_to_planner,
    )
    if edit_existing:
        await interaction.response.edit_message(embed=view.build_embed(), view=view)
    elif interaction.response.is_done():
        await interaction.followup.send(embed=view.build_embed(), view=view, ephemeral=True)
    else:
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


class ConfirmCompleteTaskView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset

    @discord.ui.button(label="✅ Yes, Mark Complete", style=discord.ButtonStyle.success, row=0)
    async def confirm_done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        fresh = await self.bot.db.get_plan_task(int(self.task["id"]))
        if fresh is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        await _complete_task_flow(self.bot, interaction, self.guild_id, self.user_id, fresh, self.day_offset)

    @discord.ui.button(label="← Cancel, Keep in /plan", style=discord.ButtonStyle.secondary, row=0)
    async def cancel_done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class PostCustomCompleteView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset

    @discord.ui.button(label="↩️ Undo (Mark Incomplete)", style=discord.ButtonStyle.danger, row=0)
    async def undo_complete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _reopen_task_to_pending(self.bot, self.guild_id, self.user_id, self.task)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="← Back to My /plan", style=discord.ButtonStyle.secondary, row=0)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class PostQBankCompleteView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=240)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset
        self.logged_result: dict[str, Any] | None = None

    @discord.ui.button(label="📊 Log My MCQ Score (Optional)", style=discord.ButtonStyle.success)
    async def log_score(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import McqScoreModal

        async def _after_log(sub_inter: discord.Interaction, res: dict[str, Any]) -> None:
            self.logged_result = res
            subj_lbl = format_subject_topic(res.get("subject"), res.get("topic"))
            embed = discord.Embed(
                title="🎯 MCQ Score Logged!",
                description=(
                    f"**Topic:** {subj_lbl}\n"
                    f"**Score:** **{res['correct_answers']} / {res['total_questions']} ({res['accuracy_pct']}%)**"
                    + (f"\n**Note:** {res['notes']}" if res.get("notes") else "")
                ),
                colour=discord.Colour.green(),
            )
            self.clear_items()
            self.add_item(self.share_score)
            self.add_item(self.undo_complete)
            self.back_plan.label = "← Back to /plan"
            self.add_item(self.back_plan)
            self.share_score.disabled = False
            await sub_inter.response.edit_message(embed=embed, view=self)

        await interaction.response.send_modal(
            McqScoreModal(
                self.bot,
                self.guild_id,
                subject=self.task.get("subject"),
                topic=self.task.get("topic"),
                task=self.task,
                on_logged=_after_log,
            )
        )

    @discord.ui.button(label="📣 Share Score with Friends", style=discord.ButtonStyle.primary, disabled=True)
    async def share_score(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.logged_result:
            await interaction.response.send_message("Log a score first to share it!", ephemeral=True)
            return
        res = self.logged_result
        subj_lbl = format_subject_topic(res.get("subject"), res.get("topic"))
        embed = discord.Embed(
            title=f"📝 {interaction.user.display_name} completed an MCQ Block!",
            description=(
                f"**Topic:** {subj_lbl}\n"
                f"**Score:** **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
                + (f"\n**Note:** {res['notes']}" if res.get("notes") else "")
            ),
            colour=discord.Colour.green(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=False)

    @discord.ui.button(label="↩️ Undo (Mark Incomplete)", style=discord.ButtonStyle.danger)
    async def undo_complete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        del_id = int(self.logged_result["id"]) if self.logged_result else None
        await _reopen_task_to_pending(
            self.bot, self.guild_id, self.user_id, self.task, delete_mcq_result_id=del_id
        )
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="⏭️ Skip & Back to /plan", style=discord.ButtonStyle.secondary)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


async def _complete_task_flow(
    bot: StudyBot,
    interaction: discord.Interaction,
    guild_id: int,
    user_id: int,
    task: dict[str, Any],
    day_offset: int,
) -> None:
    await bot.db.update_plan_task(int(task["id"]), status="done", completed_at=utc_now().isoformat())
    if task["task_type"] == "qbank":
        embed = discord.Embed(
            title=f"✅ Completed: {task['title']}",
            description=(
                f"Nice work finishing **{task['mcq_count']} MCQs**!\n"
                "Want to log your score so it counts on per-topic leaderboards? *(Optional)*"
            ),
            colour=discord.Colour.green(),
        )
        view: discord.ui.View = PostQBankCompleteView(bot, guild_id, user_id, task, day_offset)
        await interaction.response.edit_message(embed=embed, view=view)
    else:
        dur_str = format_minutes(int(task["total_mins"])) if task_is_timed(task) else "Completed"
        embed = discord.Embed(
            title=f"✅ Completed: {task['title']}",
            description=(
                f"Checked off **{task['title']}** ({dur_str})!\n"
                "Clicked by mistake? Tap **Undo** below, or head back to your `/plan`."
            ),
            colour=discord.Colour.green(),
        )
        view = PostCustomCompleteView(bot, guild_id, user_id, task, day_offset)
        await interaction.response.edit_message(embed=embed, view=view)


class AllocateFreeTimeView(discord.ui.View):
    """Lets a student assign unallocated General/Free Study minutes to any /plan task."""

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        study_date: str,
        free_secs: int,
        pending_tasks: list[dict[str, Any]],
        selected_task_id: int | None = None,
        day_offset: int = 0,
        return_to_planner: bool = True,
        channel_id: int | None = None,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.study_date = study_date
        self.free_secs = max(0, int(free_secs))
        self.pending_tasks = pending_tasks
        self.day_offset = day_offset
        self.return_to_planner = return_to_planner
        self.channel_id = channel_id

        valid_ids = [int(t["id"]) for t in pending_tasks]
        if selected_task_id in valid_ids:
            self.selected_task_id: int | None = selected_task_id
        else:
            self.selected_task_id = valid_ids[0] if valid_ids else None
        self._rebuild()

    def _selected_task(self) -> dict[str, Any] | None:
        if self.selected_task_id is None:
            return None
        return next((t for t in self.pending_tasks if int(t["id"]) == self.selected_task_id), None)

    def build_embed(self) -> discord.Embed:
        free_m = self.free_secs // 60
        if self.free_secs < 60:
            return discord.Embed(
                title="♻️ Allot Free / General Study",
                description=(
                    "You have **`0m` of unallocated Free Study** left for today.\n"
                    "*(Any time linked to a task is already credited automatically!)*"
                ),
                colour=discord.Colour.light_grey(),
            )
        if not self.pending_tasks:
            return discord.Embed(
                title="♻️ Allot Free / General Study",
                description=(
                    f"You have **`{format_minutes(free_m)}` of Free Study** today, "
                    "but no pending tasks on Today's `/plan` yet.\nAdd a task first!"
                ),
                colour=discord.Colour.blurple(),
            )

        sel = self._selected_task()
        sel_line = ""
        if sel:
            if task_is_timed(sel):
                rem_m = task_remaining_mins(sel)
                sel_line = f"\n📌 **Selected Task:** {sel['title']} (`{format_minutes(rem_m)}` left)"
            else:
                done_m = int(sel.get("logged_focus_secs", 0)) // 60
                sel_line = f"\n📌 **Selected Task:** {sel['title']} (`{format_minutes(done_m)}` focused so far)"

        return discord.Embed(
            title="♻️ Assign Free Study Hours to Your /plan",
            description=(
                f"You have **`{format_minutes(free_m)}` (`{free_m}` mins)** of unallocated Free Study today.\n"
                f"Pick a task below and choose how many minutes to credit toward it:{sel_line}\n\n"
                "*This updates your task progress & per-topic hours without double-counting total leaderboard time.*"
            ),
            colour=discord.Colour.gold(),
        )

    def _rebuild(self) -> None:
        self.clear_items()
        free_m = self.free_secs // 60

        if self.pending_tasks and free_m >= 1:
            options = []
            for t in self.pending_tasks[:25]:
                if task_is_timed(t):
                    lbl_tail = f"({format_minutes(task_remaining_mins(t))} left)"
                    desc_s = f"Target: {format_minutes(int(t['total_mins']))}"
                else:
                    done_m = int(t.get("logged_focus_secs", 0)) // 60
                    lbl_tail = f"({format_minutes(done_m)} focused)" if done_m > 0 else "(untimed)"
                    desc_s = "Untimed task"
                subj_tag = format_subject_topic(t.get("subject"), t.get("topic")) if t.get("subject") else t["task_type"].upper()
                options.append(
                    discord.SelectOption(
                        label=f"{t['title'][:70]} {lbl_tail}"[:100],
                        description=f"{desc_s} • {subj_tag}"[:100],
                        value=str(t["id"]),
                        default=(int(t["id"]) == self.selected_task_id),
                    )
                )
            sel = discord.ui.Select(placeholder="Pick target /plan task...", options=options, row=0)

            async def _on_task_pick(inter: discord.Interaction) -> None:
                self.selected_task_id = int(sel.values[0])
                self._rebuild()
                await inter.response.edit_message(embed=self.build_embed(), view=self)

            sel.callback = _on_task_pick
            self.add_item(sel)

            target = self._selected_task()
            is_timed = target is not None and task_is_timed(target)
            rem_m = task_remaining_mins(target) if (target and is_timed) else 0

            all_btn = discord.ui.Button(
                label=f"✅ Allot All ({format_minutes(free_m)})",
                style=discord.ButtonStyle.success,
                row=1,
            )

            async def _all_cb(inter: discord.Interaction) -> None:
                await self._do_allocate(inter, max_secs=None)

            all_btn.callback = _all_cb
            self.add_item(all_btn)

            if is_timed and 0 < rem_m < free_m:
                fill_btn = discord.ui.Button(
                    label=f"🎯 Fill Remainder ({format_minutes(rem_m)})",
                    style=discord.ButtonStyle.primary,
                    row=1,
                )

                async def _fill_cb(inter: discord.Interaction, cap_s: int = rem_m * 60) -> None:
                    await self._do_allocate(inter, max_secs=cap_s)

                fill_btn.callback = _fill_cb
                self.add_item(fill_btn)

            custom_btn = discord.ui.Button(label="⌨️ Custom Minutes...", style=discord.ButtonStyle.secondary, row=1)

            async def _custom_cb(inter: discord.Interaction) -> None:
                t_obj = self._selected_task()
                if not t_obj:
                    return
                from ui.modals import CustomAllocateMinsModal

                async def _after_modal(sub_inter: discord.Interaction, chosen_mins: int) -> None:
                    await self._do_allocate(sub_inter, max_secs=chosen_mins * 60)

                await inter.response.send_modal(CustomAllocateMinsModal(free_m, t_obj["title"], _after_modal))

            custom_btn.callback = _custom_cb
            self.add_item(custom_btn)

        if self.return_to_planner:
            back_btn = discord.ui.Button(label="← Back to My /plan", style=discord.ButtonStyle.secondary, row=1)

            async def _back_cb(inter: discord.Interaction) -> None:
                await open_planner_for_user(self.bot, inter, day_offset=self.day_offset, edit_existing=True)

            back_btn.callback = _back_cb
            self.add_item(back_btn)

    async def _do_allocate(self, interaction: discord.Interaction, max_secs: int | None) -> None:
        if self.selected_task_id is None:
            return
        alloc_secs = await self.bot.tracker.flush_and_allocate_free_study(
            self.guild_id,
            self.user_id,
            self.selected_task_id,
            max_secs=max_secs,
            study_date=self.study_date,
        )
        task = await self.bot.db.get_plan_task(self.selected_task_id)
        if self.channel_id is not None:
            await self.bot.personal.refresh_personal_clock(self.guild_id, self.user_id)
            await self.bot.personal.refresh_room_roster(self.channel_id, repost=False)

        is_timed = task is not None and task_is_timed(task)
        rem_m = task_remaining_mins(task) if (task and is_timed) else 0

        if self.return_to_planner and task and (not is_timed or rem_m > 0):
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return

        alloc_m = alloc_secs // 60
        title_t = task["title"] if task else "Selected Task"
        desc = f"Applied **`{format_minutes(alloc_m)}`** of Free Study to **{title_t}**!\n"
        if task and is_timed and rem_m == 0:
            desc += "🎉 **Planned time for this task is now complete!** Mark it done below?"
        elif task and is_timed:
            desc += f"Remaining budget: **`{format_minutes(rem_m)}`**."

        done_v = discord.ui.View(timeout=120)
        if task and is_timed and rem_m == 0:
            mark_btn = discord.ui.Button(label="✅ Mark Task Done", style=discord.ButtonStyle.success, row=0)

            async def _mark_cb(inter: discord.Interaction) -> None:
                fresh = await self.bot.db.get_plan_task(int(task["id"]))
                if fresh:
                    await _complete_task_flow(self.bot, inter, self.guild_id, self.user_id, fresh, self.day_offset)

            mark_btn.callback = _mark_cb
            done_v.add_item(mark_btn)

        if self.return_to_planner:
            back_btn = discord.ui.Button(label="← Back to My /plan", style=discord.ButtonStyle.secondary, row=0)

            async def _b_cb(inter: discord.Interaction) -> None:
                await open_planner_for_user(self.bot, inter, day_offset=self.day_offset, edit_existing=True)

            back_btn.callback = _b_cb
            done_v.add_item(back_btn)

        await interaction.response.edit_message(
            embed=discord.Embed(title="✅ Free Study Allocated!", description=desc, colour=discord.Colour.green()),
            view=done_v if done_v.children else None,
        )


async def open_allocate_free_time_view(
    bot: StudyBot,
    interaction: discord.Interaction,
    guild_id: int,
    user_id: int,
    preselect_task_id: int | None = None,
    day_offset: int = 0,
    return_to_planner: bool = True,
    channel_id: int | None = None,
) -> None:
    gs = await bot.db.get_guild_settings(guild_id)
    study_date = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    free_secs = await bot.tracker.get_unallocated_focus_secs_with_live(guild_id, user_id, study_date)
    plan = await bot.db.get_daily_plan(guild_id, user_id, study_date)
    all_tasks = await bot.db.get_plan_tasks(int(plan["id"])) if plan else []
    pending = [t for t in all_tasks if t["status"] in ("pending", "in_progress")]

    view = AllocateFreeTimeView(
        bot=bot,
        guild_id=guild_id,
        user_id=user_id,
        study_date=study_date,
        free_secs=free_secs,
        pending_tasks=pending,
        selected_task_id=preselect_task_id,
        day_offset=day_offset,
        return_to_planner=return_to_planner,
        channel_id=channel_id,
    )
    use_ephemeral = interaction.guild is not None
    if interaction.message and interaction.message.flags.ephemeral and return_to_planner:
        await interaction.response.edit_message(embed=view.build_embed(), view=view)
    else:
        await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=use_ephemeral)


class ConfirmResetPlanView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        plan: dict[str, Any],
        tasks: list[dict[str, Any]],
        day_offset: int,
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.plan = plan
        self.tasks = tasks
        self.day_offset = day_offset
        if not tasks:
            self.confirm_clear_btn.disabled = True

    @discord.ui.button(label="🗑️ YES, DELETE ALL TASKS", style=discord.ButtonStyle.danger, row=0)
    async def confirm_clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.clear_plan_tasks(int(self.plan["id"]))
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="← Cancel, Keep My /plan", style=discord.ButtonStyle.success, row=0)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class TaskActionView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset
        self._is_reopen = task["status"] in ("done", "deferred")
        if self._is_reopen:
            self.mark_done.label = "↩️ Undo / Reopen"
            self.mark_done.style = discord.ButtonStyle.primary
        if task["status"] == "deferred":
            self.defer_tomorrow.disabled = True
        if task["status"] not in ("pending", "in_progress") or day_offset != 0:
            self.apply_free.disabled = True

    @discord.ui.button(label="✅ Mark Done", style=discord.ButtonStyle.success, row=0)
    async def mark_done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self._is_reopen:
            await _reopen_task_to_pending(self.bot, self.guild_id, self.user_id, self.task)
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        await _complete_task_flow(self.bot, interaction, self.guild_id, self.user_id, self.task, self.day_offset)

    @discord.ui.button(label="✏️ Edit Task", style=discord.ButtonStyle.primary, row=0)
    async def edit_task_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import EditTaskModal

        gs = await self.bot.db.get_guild_settings(self.guild_id)
        p_row = await self.bot.db.fetchone("SELECT plan_date FROM daily_plans WHERE id = ?", (self.task["plan_id"],))
        plan_date = str(p_row["plan_date"]) if p_row else get_study_date_str(
            tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"])
        )

        async def _after_edit(
            sub_inter: discord.Interaction,
            new_title: str,
            new_total_mins: int,
            rem_iso: str | None,
        ) -> None:
            payload = {
                "title": new_title,
                "total_mins": new_total_mins,
                "user_reminder_at": rem_iso,
            }
            await _handle_task_payload_submit(
                self.bot,
                sub_inter,
                self.guild_id,
                self.user_id,
                self.day_offset,
                payload,
                editing_task_id=int(self.task["id"]),
            )

        await interaction.response.send_modal(
            EditTaskModal(self.task, plan_date, gs["timezone"], self.day_offset, _after_edit)
        )

    @discord.ui.button(label="🏷️ Subject / Topic", style=discord.ButtonStyle.secondary, row=0)
    async def edit_subj_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        p_row = await self.bot.db.fetchone("SELECT plan_date FROM daily_plans WHERE id = ?", (self.task["plan_id"],))
        plan_date = str(p_row["plan_date"]) if p_row else get_study_date_str(
            tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"])
        )
        sel_s = normalize_subject(self.task.get("subject")) or self.task.get("subject")
        custom_names: list[str] = []
        if sel_s:
            customs = await self.bot.db.list_custom_topics(self.guild_id, sel_s, limit=20)
            custom_names = [str(r["topic_name"]) for r in customs]

        view = SubjectTopicPickerView(
            self.bot,
            self.guild_id,
            self.user_id,
            prefs,
            plan_date,
            gs["timezone"],
            day_offset=self.day_offset,
            purpose="edit_subject",
            selected_subject=sel_s,
            custom_topic_names=custom_names,
            edit_task=self.task,
            return_to_planner=True,
        )
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="▶️ In Progress", style=discord.ButtonStyle.primary, row=0)
    async def mark_in_progress(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.update_plan_task(int(self.task["id"]), status="in_progress", completed_at=None)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="♻️ Apply Free Study", style=discord.ButtonStyle.primary, row=0)
    async def apply_free(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_allocate_free_time_view(
            self.bot,
            interaction,
            self.guild_id,
            self.user_id,
            preselect_task_id=int(self.task["id"]),
            day_offset=self.day_offset,
            return_to_planner=True,
        )

    @discord.ui.button(label="⏭️ Move to Tomorrow", style=discord.ButtonStyle.secondary, row=1)
    async def defer_tomorrow(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        tmrw_str = (today_obj + timedelta(days=self.day_offset + 1)).isoformat()
        tmrw_plan = await self.bot.db.get_or_create_daily_plan(
            self.guild_id,
            self.user_id,
            tmrw_str,
            start_time=prefs.get("wake_time", "06:00"),
            target_bedtime="23:00",
        )
        t = self.task
        shifted_rem = None
        if t.get("user_reminder_at"):
            dt = parse_iso_utc(t["user_reminder_at"])
            if dt is not None:
                shifted_rem = (dt + timedelta(days=1)).isoformat()

        await self.bot.db.add_plan_task(
            plan_id=int(tmrw_plan["id"]),
            task_type=t["task_type"],
            title=t["title"],
            subject=t.get("subject"),
            topic=t.get("topic"),
            raw_video_mins=int(t.get("raw_video_mins", 0)),
            playback_speed=float(t.get("playback_speed", 1.5)),
            notes_ratio=float(t.get("notes_ratio", 0.0)),
            module_count=int(t.get("module_count", 0)),
            mcq_count=int(t.get("mcq_count", 0)),
            mcq_pace_mins=float(t.get("mcq_pace_mins", 1.0)),
            quick_review_mins=int(t.get("quick_review_mins", 0)),
            estimated_study_mins=int(t.get("estimated_study_mins", 0)),
            estimated_notes_mins=int(t.get("estimated_notes_mins", 0)),
            total_mins=int(t.get("total_mins", 0)),
            logged_focus_secs=int(t.get("logged_focus_secs", 0)),
            user_reminder_at=shifted_rem,
            reminder_sent=0,
        )
        await self.bot.db.update_plan_task(int(t["id"]), status="deferred")
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="🗑️ Delete", style=discord.ButtonStyle.danger, row=1)
    async def delete_task(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.delete_plan_task(int(self.task["id"]))
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.secondary, row=1)
    async def go_back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


def build_preferences_embed(prefs: dict[str, Any]) -> discord.Embed:
    pomo_focus = int(prefs.get("pomo_focus_mins", 50))
    pomo_short = int(prefs.get("pomo_short_break_mins", 10))
    pomo_every = int(prefs.get("pomo_long_break_every", 3))
    pomo_long = int(prefs.get("pomo_long_break_mins", 30))
    goal_h = int(prefs.get("daily_goal_mins", 600)) / 60

    speed = float(prefs.get("video_speed", 1.5))
    notes_pct = int(round(float(prefs.get("video_notes_ratio", 0.0)) * 100))
    mcq_pace = float(prefs.get("mcq_pace_mins", 1.0))

    alert_labels = {
        "dm_and_chat": "DM + Hall Chat",
        "dm": "DM Only",
        "chat": "Hall Chat Only",
        "silent": "Silent",
    }
    alert_str = alert_labels.get(str(prefs.get("phase_alert_mode", "dm_and_chat")), "DM + Hall Chat")
    long_brk_str = (
        f"**{pomo_long}m** after every **{pomo_every}** Pomodoros"
        if pomo_every > 0 and pomo_long > 0
        else "Disabled"
    )
    return discord.Embed(
        title="⚙️ My Study Preferences",
        description=(
            "Keep your setup minimal—adjust only what helps you:\n\n"
            f"⏱️ **Pomodoro:** `{pomo_focus}m Focus` / `{pomo_short}m Short Break` • **Long:** {long_brk_str}\n"
            f"🎬 **Optional Helper Defaults:** Video `{speed:g}x` + `{notes_pct}% notes` • MCQ `{mcq_pace:g}m/Q`\n"
            f"🔔 **Task Reminders (Opt-In DM):** `{'ON' if prefs.get('task_reminders_enabled', 0) else 'OFF'}`\n"
            f"☀️ **Daily Greetings & 12 AM Sleep Nudge:** `{'ON' if prefs.get('auto_checkin_enabled', 1) else 'OFF'}`\n"
            f"🔊 **VC Phase Alerts:** `{alert_str}`  •  🎯 **Daily Focus Goal:** `{goal_h:g}h`"
        ),
        colour=discord.Colour.blurple(),
    )


class PreferencesView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, prefs: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.prefs = prefs
        self.day_offset = day_offset
        self._sync_labels()

    def _sync_labels(self) -> None:
        self.toggle_task_rem.label = (
            f"🔔 Task Reminders: {'ON' if self.prefs.get('task_reminders_enabled', 0) else 'OFF'}"
        )
        self.toggle_task_rem.style = (
            discord.ButtonStyle.success if self.prefs.get("task_reminders_enabled", 0) else discord.ButtonStyle.secondary
        )
        self.toggle_checkin.label = (
            f"☀️ Daily Greetings: {'ON' if self.prefs.get('auto_checkin_enabled', 1) else 'OFF'}"
        )
        mode_map = {"dm_and_chat": "DM+Chat", "dm": "DM", "chat": "Chat", "silent": "Silent"}
        cur_m = str(self.prefs.get("phase_alert_mode", "dm_and_chat"))
        self.cycle_vc_alert.label = f"🔊 VC Alerts: {mode_map.get(cur_m, 'DM+Chat')}"

    @discord.ui.button(label="⏱️ Pomodoro & Breaks", style=discord.ButtonStyle.primary, row=0)
    async def edit_pomo(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import PomodoroRoutineModal

        async def _after(sub_inter: discord.Interaction) -> None:
            self.prefs = await self.bot.db.get_user_prefs(self.user_id)
            self._sync_labels()
            await sub_inter.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

        modal = PomodoroRoutineModal(self.bot, _after)
        modal.focus_mins.default = str(int(self.prefs.get("pomo_focus_mins", 50)))
        modal.short_break_mins.default = str(int(self.prefs.get("pomo_short_break_mins", 10)))
        modal.long_break_every.default = str(int(self.prefs.get("pomo_long_break_every", 3)))
        modal.long_break_mins.default = str(int(self.prefs.get("pomo_long_break_mins", 30)))
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🎬 Video & MCQ Defaults", style=discord.ButtonStyle.primary, row=0)
    async def edit_helpers(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import VideoMcqDefaultsModal

        async def _after(sub_inter: discord.Interaction) -> None:
            self.prefs = await self.bot.db.get_user_prefs(self.user_id)
            self._sync_labels()
            await sub_inter.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

        modal = VideoMcqDefaultsModal(self.bot, _after)
        modal.video_speed.default = f"{float(self.prefs.get('video_speed', 1.5)):g}"
        modal.notes_pct.default = f"{int(round(float(self.prefs.get('video_notes_ratio', 0.0)) * 100))}"
        modal.mcq_pace.default = f"{float(self.prefs.get('mcq_pace_mins', 1.0)):g}"
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🎯 Daily Goal", style=discord.ButtonStyle.primary, row=0)
    async def edit_goal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import DailyGoalModal

        async def _after(sub_inter: discord.Interaction) -> None:
            self.prefs = await self.bot.db.get_user_prefs(self.user_id)
            self._sync_labels()
            await sub_inter.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

        modal = DailyGoalModal(self.bot, _after)
        modal.goal_hours.default = f"{int(self.prefs.get('daily_goal_mins', 600)) / 60:g}"
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🔔 Task Reminders: OFF", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_task_rem(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("task_reminders_enabled", 0) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, task_reminders_enabled=val)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

    @discord.ui.button(label="☀️ Daily Greetings: ON", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_checkin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("auto_checkin_enabled", 1) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, auto_checkin_enabled=val)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

    @discord.ui.button(label="🔊 VC Alerts", style=discord.ButtonStyle.secondary, row=1)
    async def cycle_vc_alert(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        order = ["dm_and_chat", "dm", "chat", "silent"]
        cur = str(self.prefs.get("phase_alert_mode", "dm_and_chat"))
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "dm_and_chat"
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, phase_alert_mode=nxt)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_preferences_embed(self.prefs), view=self)

    @discord.ui.button(label="← Back to /plan", style=discord.ButtonStyle.success, row=1)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class PlannerView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        plan: dict[str, Any],
        tasks: list[dict[str, Any]],
        prefs: dict[str, Any],
        day_offset: int = 0,
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.plan = plan
        self.tasks = tasks
        self.prefs = prefs
        self.day_offset = day_offset
        self._build_dynamic_controls()

    def _build_dynamic_controls(self) -> None:
        pending_or_active = [t for t in self.tasks if t["status"] in ("pending", "in_progress")]
        self.done_next_btn.disabled = len(pending_or_active) == 0
        self.reset_plan_btn.disabled = len(self.tasks) == 0
        self.toggle_day_btn.label = "📆 Plan Tomorrow" if self.day_offset == 0 else "📅 Back to Today"

        if self.tasks:
            options = []
            for t in self.tasks[:25]:
                icon = {"done": "✅", "in_progress": "▶️", "pending": "⬜", "deferred": "⏭️"}.get(t["status"], "⬜")
                logged_m = int(t.get("logged_focus_secs", 0)) // 60
                if task_is_timed(t):
                    rem_m = task_remaining_mins(t)
                    prog = f"{format_minutes(rem_m)} left" if (logged_m > 0 and t["status"] in ("pending", "in_progress")) else format_minutes(int(t["total_mins"]))
                else:
                    prog = f"{format_minutes(logged_m)} focused" if logged_m > 0 else "untimed"
                subj_tag = format_subject_topic(t.get("subject"), t.get("topic")) if t.get("subject") else t["task_type"].upper()
                options.append(
                    discord.SelectOption(
                        label=f"{icon} {t['title'][:80]}",
                        description=f"{prog} • {subj_tag}"[:100],
                        value=str(t["id"]),
                    )
                )
            self.task_select.options = options
        else:
            self.remove_item(self.task_select)

    async def _open_picker(self, interaction: discord.Interaction, purpose: str) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        view = SubjectTopicPickerView(
            bot=self.bot,
            guild_id=self.guild_id,
            user_id=self.user_id,
            prefs=prefs,
            plan_date=self.plan["plan_date"],
            tz_name=gs["timezone"],
            day_offset=self.day_offset,
            purpose=purpose,
            return_to_planner=True,
        )
        await interaction.response.edit_message(embed=view.build_embed(), view=view)

    @discord.ui.button(label="📖 + Task", style=discord.ButtonStyle.primary, row=0)
    async def add_custom_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open_picker(interaction, "custom")

    @discord.ui.button(label="🎬 + Video", style=discord.ButtonStyle.primary, row=0)
    async def add_video_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open_picker(interaction, "video")

    @discord.ui.button(label="📝 + QBank", style=discord.ButtonStyle.primary, row=0)
    async def add_qbank_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._open_picker(interaction, "qbank")

    @discord.ui.button(label="✅ Mark Next Done", style=discord.ButtonStyle.success, row=0)
    async def done_next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        nxt = next((t for t in tasks if t["status"] == "in_progress"), None)
        if nxt is None:
            nxt = next((t for t in tasks if t["status"] == "pending"), None)
        if nxt is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        type_icon = {"video": "🎬", "qbank": "📝", "custom": "📖"}.get(nxt["task_type"], "📌")
        dur_str = format_minutes(int(nxt["total_mins"])) if task_is_timed(nxt) else "untimed"
        embed = discord.Embed(
            title="❓ Mark This Task as Complete?",
            description=(
                f"You are about to check off:\n\n"
                f"{type_icon} **{nxt['title']}** *({dur_str})*\n\n"
                "Confirm below if finished, or tap **Cancel** to keep it on your `/plan`."
            ),
            colour=discord.Colour.gold(),
        )
        view = ConfirmCompleteTaskView(self.bot, self.guild_id, self.user_id, nxt, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="📝 Log MCQs", style=discord.ButtonStyle.success, row=0)
    async def log_mcq_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_mcq_quick_log(
            self.bot,
            interaction,
            return_to_planner=True,
            day_offset=self.day_offset,
            edit_existing=True,
        )

    @discord.ui.select(placeholder="Manage a task (Done / Edit / Subject / Allot / Tomorrow / Delete)...", row=1)
    async def task_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        task_id = int(select.values[0])
        task = await self.bot.db.get_plan_task(task_id)
        if task is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        subj_lbl = format_subject_topic(task.get("subject"), task.get("topic")) if task.get("subject") else "General / Mixed"
        dur_lbl = format_minutes(int(task["total_mins"])) if task_is_timed(task) else "Untimed"
        embed = discord.Embed(
            title=f"Manage Task: {task['title']}",
            description=(
                f"**Subject / Topic:** `{subj_lbl}`\n"
                f"**Type:** `{task['task_type'].upper()}`  •  "
                f"**Estimate:** `{dur_lbl}`  •  "
                f"**Status:** `{task['status']}`"
            ),
            colour=discord.Colour.blurple(),
        )
        view = TaskActionView(self.bot, self.guild_id, self.user_id, task, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="♻️ Allot Free Study", style=discord.ButtonStyle.secondary, row=2)
    async def allot_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_allocate_free_time_view(
            self.bot,
            interaction,
            self.guild_id,
            self.user_id,
            day_offset=self.day_offset,
            return_to_planner=True,
        )

    @discord.ui.button(label="⚙️ Preferences", style=discord.ButtonStyle.secondary, row=2)
    async def prefs_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        embed = build_preferences_embed(prefs)
        view = PreferencesView(self.bot, self.guild_id, self.user_id, prefs, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="👤 My Profile", style=discord.ButtonStyle.secondary, row=2)
    async def report_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        from ui.profile_view import ProfileReportView, build_profile_report_embed

        embed, _ = await build_profile_report_embed(
            self.bot, interaction.guild, interaction.user, interaction.user
        )
        view = ProfileReportView(self.bot, interaction.guild, interaction.user, interaction.user)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="📆 Plan Tomorrow", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        next_offset = 1 if self.day_offset == 0 else 0
        await open_planner_for_user(self.bot, interaction, day_offset=next_offset, edit_existing=True)

    @discord.ui.button(label="🗑️ Clear", style=discord.ButtonStyle.danger, row=2)
    async def reset_plan_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or self.plan
        done_cnt = sum(1 for t in tasks if t["status"] == "done")
        day_label = "Today" if self.day_offset == 0 else "Tomorrow"
        embed = discord.Embed(
            title=f"⚠️ Clear {day_label}'s /plan Checklist?",
            description=(
                f"This will **permanently delete all {len(tasks)} task(s)** "
                f"(including {done_cnt} completed) from **{day_label} ({fresh_plan['plan_date']})**.\n\n"
                "*Your logged Study Hall hours on `/leaderboard` and MCQ history on `/profile` are safe and will NOT be deleted.*"
            ),
            colour=discord.Colour.brand_red(),
        )
        view = ConfirmResetPlanView(self.bot, self.guild_id, self.user_id, fresh_plan, tasks, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)
