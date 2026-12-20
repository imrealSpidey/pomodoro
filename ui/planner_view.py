from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord

from db.database import get_study_date, utc_now
from services.duration_parser import format_hhmm_12h, format_minutes
from services.scheduler import (
    MCQ_PACE_CHOICES,
    NOTES_RATIO_CHOICES,
    VIDEO_SPEED_CHOICES,
    ScheduleResult,
    estimate_qbank_task,
    estimate_video_task,
    format_offset_mins_12h,
    generate_schedule,
    hhmm_to_mins,
)

if TYPE_CHECKING:
    from bot import StudyBot


def _default_start_hhmm(tz_name: str, reset_hour: int, day_offset: int, wake_time: str) -> str:
    if day_offset > 0:
        return wake_time
    tz = ZoneInfo(tz_name)
    now_local = utc_now().astimezone(tz)
    wake_mins = hhmm_to_mins(wake_time)
    now_mins = now_local.hour * 60 + now_local.minute
    if now_local.hour < reset_hour:
        return wake_time
    if now_mins <= wake_mins:
        return wake_time
    # Round up to next 5-minute mark
    rem = (5 - (now_local.minute % 5)) % 5
    rounded = (now_local + timedelta(minutes=rem)).replace(second=0, microsecond=0)
    return f"{rounded.hour:02d}:{rounded.minute:02d}"


async def _sync_plan_schedule_to_db(
    bot: StudyBot,
    guild_id: int,
    user_id: int,
    plan: dict[str, Any],
    tasks: list[dict[str, Any]],
    prefs: dict[str, Any],
    start_hhmm: str | None = None,
) -> ScheduleResult:
    use_start = start_hhmm or plan["start_time"]
    res = generate_schedule(
        tasks=tasks,
        start_hhmm=use_start,
        wake_hhmm=prefs.get("wake_time", "06:00"),
        target_sleep_mins=int(prefs.get("target_sleep_mins", 480)),
        include_meals=bool(prefs.get("include_meals", 1)),
        energy_order=bool(prefs.get("energy_order", 1)),
        pomo_focus_mins=int(prefs.get("pomo_focus_mins", 50)),
        pomo_short_break_mins=int(prefs.get("pomo_short_break_mins", 10)),
        pomo_long_break_every=int(prefs.get("pomo_long_break_every", 3)),
        pomo_long_break_mins=int(prefs.get("pomo_long_break_mins", 30)),
    )
    await bot.db.update_daily_plan(
        int(plan["id"]),
        start_time=use_start,
        is_generated=1,
    )
    for task_id, s_start, s_end, order in res.task_updates:
        await bot.db.update_plan_task(
            task_id,
            scheduled_start=s_start,
            scheduled_end=s_end,
            sort_order=order,
            late_reminder_sent=0,
        )

    # Sync planned_start_at to daily_checkins for running-late reminders
    gs = await bot.db.get_guild_settings(guild_id)
    tz = ZoneInfo(gs["timezone"])
    plan_d = date.fromisoformat(plan["plan_date"])
    s_h, s_m = map(int, use_start.split(":", 1))
    start_local = datetime(plan_d.year, plan_d.month, plan_d.day, s_h, s_m, tzinfo=tz)
    if s_h < int(gs["day_reset_hour"]):
        start_local += timedelta(days=1)
    await bot.db.try_create_checkin(guild_id, user_id, plan["plan_date"])
    await bot.db.update_checkin(
        guild_id,
        user_id,
        plan["plan_date"],
        planned_start_at=start_local.astimezone(ZoneInfo("UTC")).isoformat(),
        start_reminder_sent=0,
    )
    return res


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
    default_start = _default_start_hhmm(
        gs["timezone"],
        int(gs["day_reset_hour"]),
        day_offset,
        prefs.get("wake_time", "06:00"),
    )

    plan = await bot.db.get_or_create_daily_plan(
        guild_id,
        user.id,
        target_date,
        start_time=default_start,
        target_bedtime="22:00",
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

    speed = float(prefs.get("video_speed", 1.5))
    notes_pct = int(round(float(prefs.get("video_notes_ratio", 0.5)) * 100))
    mcq_pace = float(prefs.get("mcq_pace_mins", 1.0))
    meals_str = "On" if prefs.get("include_meals", 1) else "Off"
    pomo_focus = int(prefs.get("pomo_focus_mins", 50))
    pomo_short = int(prefs.get("pomo_short_break_mins", 10))
    pomo_every = int(prefs.get("pomo_long_break_every", 3))
    pomo_long = int(prefs.get("pomo_long_break_mins", 30))
    pomo_str = f"{pomo_focus}/{pomo_short}m"
    if pomo_every > 0 and pomo_long > 0:
        pomo_str += f" • {pomo_long}m after {pomo_every}"

    embed = discord.Embed(
        title=f"🗓️ {day_label}'s Study Planner ({target_date}){exam_tag}",
        colour=discord.Colour.blurple() if not plan["is_generated"] else discord.Colour.teal(),
    )

    header_meta = (
        f"**Start:** `{format_hhmm_12h(plan['start_time'])}`  •  "
        f"**Pomodoro:** `{pomo_str}`  •  "
        f"**Meals:** `{meals_str}`\n"
        f"**Video:** `{speed:g}x + {notes_pct}% notes`  •  "
        f"**MCQ:** `{mcq_pace:g}m/Q`"
    )

    if not tasks:
        embed.description = (
            f"{header_meta}\n\n"
            "Your agenda is empty! Tap the buttons below to add today's **Video Lectures**, "
            "**QBank Modules**, or **Revision Tasks**, then tap **✨ Generate** to build your timetable."
        )
        embed.set_footer(text="Tip: Set your Pomodoro focus & short/long breaks under ⚙️ Routine.")
        return embed, plan, tasks, prefs

    # Compute preview/active schedule
    sched = generate_schedule(
        tasks=tasks,
        start_hhmm=plan["start_time"],
        wake_hhmm=prefs.get("wake_time", "06:00"),
        target_sleep_mins=int(prefs.get("target_sleep_mins", 480)),
        include_meals=bool(prefs.get("include_meals", 1)),
        energy_order=bool(prefs.get("energy_order", 1)),
        pomo_focus_mins=pomo_focus,
        pomo_short_break_mins=pomo_short,
        pomo_long_break_every=pomo_every,
        pomo_long_break_mins=pomo_long,
    )

    done_tasks = [t for t in tasks if t["status"] == "done"]
    deferred_tasks = [t for t in tasks if t["status"] == "deferred"]

    summary_line = (
        f"{header_meta}\n"
        f"**Study:** `{format_minutes(sched.total_study_mins)}` ({sched.pomodoro_count} Pomos)  •  "
        f"**Breaks/Meals:** `{format_minutes(sched.total_break_meal_mins)}`  •  "
        f"**Finish:** `{format_offset_mins_12h(sched.projected_end_mins)}`\n\n"
        f"{sched.advisory_tip}"
    )
    embed.description = summary_line

    if done_tasks:
        done_lines: list[str] = []
        for t in done_tasks:
            extra = format_minutes(int(t["total_mins"]))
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

    if plan["is_generated"]:
        timeline_lines: list[str] = []
        task_map = {int(t["id"]): t for t in tasks}
        slots = sched.slots
        i = 0
        while i < len(slots):
            slot = slots[i]
            win = f"`{format_offset_mins_12h(slot.start_mins)} – {format_offset_mins_12h(slot.end_mins)}`"
            if slot.kind in ("meal", "long_break"):
                dur_str = format_minutes(slot.end_mins - slot.start_mins)
                timeline_lines.append(f"{win} | **{slot.title}** *({dur_str})*")
                i += 1
            elif slot.kind == "short_break":
                timeline_lines.append(f"{win} | *{slot.title}*")
                i += 1
            else:
                t = task_map.get(slot.task_id or -1)
                icon = "▶️" if (t and t["status"] == "in_progress") else "⬜"
                block_tag = f" `[Pomo {slot.block_index}/{slot.block_total}]`" if slot.block_total > 1 else ""
                dur_mins = slot.end_mins - slot.start_mins
                break_suffix = ""
                if i + 1 < len(slots) and slots[i + 1].kind == "short_break":
                    sb = slots[i + 1]
                    break_suffix = f" · ☕ `{sb.end_mins - sb.start_mins}m`"
                    i += 2
                else:
                    i += 1
                timeline_lines.append(
                    f"{icon} {win} | **{slot.title}**{block_tag} *({dur_mins}m)*{break_suffix}"
                )

        if not timeline_lines:
            embed.add_field(
                name="📋 Today's Timetable & To-Do",
                value="All tasks complete! 🎉",
                inline=False,
            )
        else:
            chunks: list[list[str]] = []
            cur_chunk: list[str] = []
            cur_len = 0
            for line in timeline_lines:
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

            for idx, chunk in enumerate(chunks[:6]):
                field_name = "📋 Today's Timetable & To-Do" if idx == 0 else f"📋 Timetable (cont. {idx + 1})"
                embed.add_field(name=field_name, value="\n".join(chunk), inline=False)
    else:
        draft_lines: list[str] = []
        for idx, t in enumerate(tasks, start=1):
            if t["status"] in ("done", "deferred"):
                continue
            if t["task_type"] == "video":
                icon = "🎬"
                detail = (
                    f"{format_minutes(int(t['raw_video_mins']))} raw @ {float(t['playback_speed']):g}x "
                    f"= {format_minutes(int(t['estimated_study_mins']))} watch + "
                    f"{format_minutes(int(t['estimated_notes_mins']))} notes → **{format_minutes(int(t['total_mins']))}**"
                )
            elif t["task_type"] == "qbank":
                icon = "📝"
                detail = f"{t['module_count']} mod(s), {t['mcq_count']} MCQs → **{format_minutes(int(t['total_mins']))}**"
            else:
                icon = "📖"
                detail = f"**{format_minutes(int(t['total_mins']))}**"
            draft_lines.append(f"`{idx}.` {icon} **{t['title']}** — {detail}")
        if draft_lines:
            embed.add_field(
                name="📝 Draft Agenda (Tap ✨ Generate to time-block)",
                value="\n".join(draft_lines[:12]),
                inline=False,
            )

    if deferred_tasks:
        def_lines = [f"⏭️ {t['title']}" for t in deferred_tasks[:5]]
        embed.add_field(name="Moved to Tomorrow", value="\n".join(def_lines), inline=False)

    embed.set_footer(text="Tap '✅ Done Next' as you finish blocks, or use the dropdown below to manage any task.")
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


class PostVideoCompleteView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset

    @discord.ui.button(label="🔁 Add 20m Notes Revision Tomorrow", style=discord.ButtonStyle.primary)
    async def add_tomorrow_rev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        tmrw_str = (today_obj + timedelta(days=1)).isoformat()
        tmrw_plan = await self.bot.db.get_or_create_daily_plan(
            self.guild_id,
            self.user_id,
            tmrw_str,
            start_time=prefs.get("wake_time", "06:00"),
            target_bedtime="22:00",
        )
        await self.bot.db.add_plan_task(
            plan_id=int(tmrw_plan["id"]),
            task_type="custom",
            title=f"Quick Notes Revision: {self.task['title'][:55]}",
            subject=self.task.get("subject"),
            estimated_study_mins=20,
            total_mins=20,
        )
        button.disabled = True
        button.label = "✅ Added 20m Revision to Tomorrow"
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="← Back to My Plan", style=discord.ButtonStyle.secondary)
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
            embed = discord.Embed(
                title="🎯 MCQ Score Logged!",
                description=(
                    f"**Subject:** {res['subject']}\n"
                    f"**Score:** **{res['correct_answers']} / {res['total_questions']} ({res['accuracy_pct']}%)**"
                    + (f"\n**Note:** {res['notes']}" if res.get("notes") else "")
                ),
                colour=discord.Colour.green(),
            )
            self.clear_items()
            self.add_item(self.share_score)
            self.add_item(self.back_plan)
            self.share_score.disabled = False
            await sub_inter.response.edit_message(embed=embed, view=self)

        await interaction.response.send_modal(McqScoreModal(self.bot, self.guild_id, self.task, _after_log))

    @discord.ui.button(label="📣 Share Score with Friends", style=discord.ButtonStyle.primary, disabled=True)
    async def share_score(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not self.logged_result:
            await interaction.response.send_message("Log a score first to share it!", ephemeral=True)
            return
        res = self.logged_result
        embed = discord.Embed(
            title=f"📝 {interaction.user.display_name} completed an MCQ Block!",
            description=(
                f"**Topic:** {res['subject']}\n"
                f"**Score:** **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
                + (f"\n**Focus Note:** {res['notes']}" if res.get("notes") else "")
            ),
            colour=discord.Colour.green(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=False)

    @discord.ui.button(label="⏭️ Skip & Back to Plan", style=discord.ButtonStyle.secondary)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class TaskActionView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset
        if task["task_type"] != "qbank":
            self.add_review.label = "➕ Add 15m Buffer"

    @discord.ui.button(label="✅ Mark Done", style=discord.ButtonStyle.success, row=0)
    async def mark_done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await _complete_task_flow(self.bot, interaction, self.guild_id, self.user_id, self.task, self.day_offset)

    @discord.ui.button(label="▶️ Mark In Progress", style=discord.ButtonStyle.primary, row=0)
    async def mark_in_progress(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.update_plan_task(int(self.task["id"]), status="in_progress")
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="➕ Add 15m Doubt Review", style=discord.ButtonStyle.secondary, row=0)
    async def add_review(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        new_rev = int(self.task.get("quick_review_mins", 0)) + 15
        new_tot = int(self.task["total_mins"]) + 15
        await self.bot.db.update_plan_task(
            int(self.task["id"]),
            quick_review_mins=new_rev,
            total_mins=new_tot,
        )
        plan = await self.bot.db.get_plan_task(int(self.task["id"]))
        if plan:
            p_row = await self.bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (plan["plan_id"],))
            if p_row and p_row["is_generated"]:
                all_tasks = await self.bot.db.get_plan_tasks(int(p_row["id"]))
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, p_row, all_tasks, prefs)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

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
            target_bedtime="22:00",
        )
        t = self.task
        await self.bot.db.add_plan_task(
            plan_id=int(tmrw_plan["id"]),
            task_type=t["task_type"],
            title=t["title"],
            subject=t.get("subject"),
            raw_video_mins=int(t.get("raw_video_mins", 0)),
            playback_speed=float(t.get("playback_speed", 1.5)),
            notes_ratio=float(t.get("notes_ratio", 0.5)),
            module_count=int(t.get("module_count", 0)),
            mcq_count=int(t.get("mcq_count", 0)),
            mcq_pace_mins=float(t.get("mcq_pace_mins", 1.0)),
            quick_review_mins=int(t.get("quick_review_mins", 0)),
            estimated_study_mins=int(t.get("estimated_study_mins", 0)),
            estimated_notes_mins=int(t.get("estimated_notes_mins", 0)),
            total_mins=int(t.get("total_mins", 0)),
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
                "Want to log how you scored so you can track accuracy and compare with friends? *(Completely optional)*"
            ),
            colour=discord.Colour.green(),
        )
        view = PostQBankCompleteView(bot, guild_id, user_id, task, day_offset)
        await interaction.response.edit_message(embed=embed, view=view)
    elif task["task_type"] == "video":
        embed = discord.Embed(
            title=f"✅ Completed: {task['title']}",
            description=(
                "Great job finishing the lecture and reading your notes!\n"
                "Want to add a quick **20-minute revision** of these notes to tomorrow's agenda?"
            ),
            colour=discord.Colour.green(),
        )
        view = PostVideoCompleteView(bot, guild_id, user_id, task, day_offset)
        await interaction.response.edit_message(embed=embed, view=view)
    else:
        await open_planner_for_user(bot, interaction, day_offset=day_offset, edit_existing=True)


def build_routine_embed(prefs: dict[str, Any]) -> discord.Embed:
    pomo_focus = int(prefs.get("pomo_focus_mins", 50))
    pomo_short = int(prefs.get("pomo_short_break_mins", 10))
    pomo_every = int(prefs.get("pomo_long_break_every", 3))
    pomo_long = int(prefs.get("pomo_long_break_mins", 30))
    wake_str = format_hhmm_12h(prefs.get("wake_time", "06:00"))
    sleep_h = int(prefs.get("target_sleep_mins", 480)) / 60
    goal_h = int(prefs.get("daily_goal_mins", 600)) / 60

    long_brk_str = (
        f"**{pomo_long}m** after every **{pomo_every}** Pomodoros"
        if pomo_every > 0 and pomo_long > 0
        else "Disabled"
    )
    embed = discord.Embed(
        title="⚙️ My Routine & Study Pace Preferences",
        description=(
            "Customize your **Pomodoro cycles**, **short/long breaks**, **MCQ speed**, **meal breaks**, "
            "and optional DM nudges. Healthy sleep (~8h) is encouraged, never forced.\n\n"
            f"⏱️ **Focus / Short Break:** `{pomo_focus}m Focus` / `{pomo_short}m Short Break`\n"
            f"🌿 **Long Break:** {long_brk_str}\n"
            f"🛏️ **Routine Targets:** Wake `{wake_str}` • Sleep `{sleep_h:g}h` • Goal `{goal_h:g}h/day`"
        ),
        colour=discord.Colour.blurple(),
    )
    return embed


class RoutineOptionsView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, prefs: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.prefs = prefs
        self.day_offset = day_offset
        self._sync_labels()

    async def _maybe_resync_generated_plan(self) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        target_date = (today_obj + timedelta(days=self.day_offset)).isoformat()
        plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, target_date)
        if plan and plan["is_generated"]:
            tasks = await self.bot.db.get_plan_tasks(int(plan["id"]))
            await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, plan, tasks, self.prefs)

    def _sync_labels(self) -> None:
        self.toggle_meals.label = f"🍽️ Meal Breaks: {'ON' if self.prefs.get('include_meals', 1) else 'OFF'}"
        self.toggle_energy.label = f"⚡ Videos-First Order: {'ON' if self.prefs.get('energy_order', 1) else 'OFF'}"
        self.toggle_morning_dm.label = f"☀️ 6 AM DM Nudge: {'ON' if self.prefs.get('morning_dm_enabled', 0) else 'OFF'}"
        self.toggle_winddown_dm.label = f"🌙 9:30 PM Wind-Down DM: {'ON' if self.prefs.get('winddown_dm_enabled', 0) else 'OFF'}"
        self.toggle_late.label = f"⏰ Late Nudges: {'ON' if self.prefs.get('late_reminders_enabled', 1) else 'OFF'}"

        cur_pace = float(self.prefs.get("mcq_pace_mins", 1.0))
        self.mcq_pace_select.options = [
            discord.SelectOption(label=lbl, value=str(val), default=abs(val - cur_pace) < 0.05)
            for val, lbl in MCQ_PACE_CHOICES
        ]

    @discord.ui.select(placeholder="MCQ Solving Pace...", row=0)
    async def mcq_pace_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        pace = float(select.values[0])
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, mcq_pace_mins=pace)
        # Update pending qbank tasks in today's plan
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        target_date = (today_obj + timedelta(days=self.day_offset)).isoformat()
        plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, target_date)
        if plan:
            tasks = await self.bot.db.get_plan_tasks(int(plan["id"]))
            for t in tasks:
                if t["task_type"] == "qbank" and t["status"] == "pending":
                    solve_m, total_m = estimate_qbank_task(
                        int(t["mcq_count"]), pace, int(t.get("quick_review_mins", 0))
                    )
                    await self.bot.db.update_plan_task(
                        int(t["id"]), mcq_pace_mins=pace, estimated_study_mins=solve_m, total_mins=total_m
                    )
        await self._maybe_resync_generated_plan()
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="🍽️ Meal Breaks", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_meals(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("include_meals", 1) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, include_meals=val)
        await self._maybe_resync_generated_plan()
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="⚡ Videos-First Order", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_energy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("energy_order", 1) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, energy_order=val)
        await self._maybe_resync_generated_plan()
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="⏰ Late Nudges", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_late(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("late_reminders_enabled", 1) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, late_reminders_enabled=val)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="☀️ 6 AM DM Nudge", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_morning_dm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("morning_dm_enabled", 0) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, morning_dm_enabled=val)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="🌙 9:30 PM Wind-Down DM", style=discord.ButtonStyle.secondary, row=2)
    async def toggle_winddown_dm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        val = 0 if self.prefs.get("winddown_dm_enabled", 0) else 1
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, winddown_dm_enabled=val)
        self._sync_labels()
        await interaction.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

    @discord.ui.button(label="⏱️ Pomodoro & Breaks", style=discord.ButtonStyle.primary, row=3)
    async def edit_pomo_breaks(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import PomodoroRoutineModal

        async def _after(sub_inter: discord.Interaction) -> None:
            self.prefs = await self.bot.db.get_user_prefs(self.user_id)
            await self._maybe_resync_generated_plan()
            self._sync_labels()
            await sub_inter.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

        modal = PomodoroRoutineModal(self.bot, _after)
        modal.focus_mins.default = str(int(self.prefs.get("pomo_focus_mins", 50)))
        modal.short_break_mins.default = str(int(self.prefs.get("pomo_short_break_mins", 10)))
        modal.long_break_every.default = str(int(self.prefs.get("pomo_long_break_every", 3)))
        modal.long_break_mins.default = str(int(self.prefs.get("pomo_long_break_mins", 30)))
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🛏️ Wake / Sleep / Goal", style=discord.ButtonStyle.primary, row=3)
    async def edit_wake_sleep(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import RoutineSettingsModal

        async def _after(sub_inter: discord.Interaction) -> None:
            self.prefs = await self.bot.db.get_user_prefs(self.user_id)
            await self._maybe_resync_generated_plan()
            self._sync_labels()
            await sub_inter.response.edit_message(embed=build_routine_embed(self.prefs), view=self)

        modal = RoutineSettingsModal(self.bot, _after)
        modal.wake_time.default = format_hhmm_12h(self.prefs.get("wake_time", "06:00"))
        modal.sleep_hours.default = f"{int(self.prefs.get('target_sleep_mins', 480)) / 60:g}"
        modal.daily_goal.default = f"{int(self.prefs.get('daily_goal_mins', 600)) / 60:g}"
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="← Back to My Plan", style=discord.ButtonStyle.success, row=3)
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
        self.generate_btn.disabled = len(pending_or_active) == 0
        self.rebalance_btn.disabled = len(pending_or_active) == 0
        self.toggle_day_btn.label = "📆 Plan Tomorrow" if self.day_offset == 0 else "📅 Back to Today"

        # Task select menu (Row 1) — only include when tasks exist
        if self.tasks:
            options = []
            for t in self.tasks[:25]:
                icon = {"done": "✅", "in_progress": "▶️", "pending": "⬜", "deferred": "⏭️"}.get(t["status"], "⬜")
                options.append(
                    discord.SelectOption(
                        label=f"{icon} {t['title'][:80]}",
                        description=f"{format_minutes(int(t['total_mins']))} • {t['task_type'].upper()}",
                        value=str(t["id"]),
                    )
                )
            self.task_select.options = options
        else:
            self.remove_item(self.task_select)

        cur_speed = float(self.prefs.get("video_speed", 1.5))
        self.speed_select.options = [
            discord.SelectOption(label=f"Video Speed: {lbl}", value=str(val), default=abs(val - cur_speed) < 0.02)
            for val, lbl in VIDEO_SPEED_CHOICES
        ]

        cur_notes = float(self.prefs.get("video_notes_ratio", 0.5))
        self.notes_select.options = [
            discord.SelectOption(label=f"Notes Reading: {lbl}", value=str(val), default=abs(val - cur_notes) < 0.02)
            for val, lbl in NOTES_RATIO_CHOICES
        ]

    @discord.ui.button(label="🎬 + Video", style=discord.ButtonStyle.primary, row=0)
    async def add_video_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import VideoLectureModal

        async def _after(sub_inter: discord.Interaction) -> None:
            await open_planner_for_user(self.bot, sub_inter, day_offset=self.day_offset, edit_existing=True)

        await interaction.response.send_modal(VideoLectureModal(self.bot, int(self.plan["id"]), self.user_id, _after))

    @discord.ui.button(label="📝 + QBank", style=discord.ButtonStyle.primary, row=0)
    async def add_qbank_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import QBankModal

        async def _after(sub_inter: discord.Interaction) -> None:
            await open_planner_for_user(self.bot, sub_inter, day_offset=self.day_offset, edit_existing=True)

        await interaction.response.send_modal(QBankModal(self.bot, int(self.plan["id"]), self.user_id, _after))

    @discord.ui.button(label="📖 + Revision", style=discord.ButtonStyle.primary, row=0)
    async def add_custom_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import CustomTaskModal

        async def _after(sub_inter: discord.Interaction) -> None:
            await open_planner_for_user(self.bot, sub_inter, day_offset=self.day_offset, edit_existing=True)

        await interaction.response.send_modal(CustomTaskModal(self.bot, int(self.plan["id"]), _after))

    @discord.ui.button(label="✅ Done Next", style=discord.ButtonStyle.success, row=0)
    async def done_next_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        nxt = next((t for t in tasks if t["status"] == "in_progress"), None)
        if nxt is None:
            nxt = next((t for t in tasks if t["status"] == "pending"), None)
        if nxt is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        await _complete_task_flow(self.bot, interaction, self.guild_id, self.user_id, nxt, self.day_offset)

    @discord.ui.button(label="✨ Generate", style=discord.ButtonStyle.success, row=0)
    async def generate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, self.plan, tasks, prefs)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.select(placeholder="Manage a task (Mark Done / Start / Review / Defer / Delete)...", row=1)
    async def task_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        task_id = int(select.values[0])
        task = await self.bot.db.get_plan_task(task_id)
        if task is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        embed = discord.Embed(
            title=f"Manage Task: {task['title']}",
            description=(
                f"**Type:** `{task['task_type'].upper()}`  •  "
                f"**Duration:** `{format_minutes(int(task['total_mins']))}`  •  "
                f"**Status:** `{task['status']}`"
            ),
            colour=discord.Colour.blurple(),
        )
        view = TaskActionView(self.bot, self.guild_id, self.user_id, task, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.select(placeholder="Video Playback Speed...", row=2)
    async def speed_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        new_speed = float(select.values[0])
        prefs = await self.bot.db.update_user_prefs(self.user_id, video_speed=new_speed)
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        for t in tasks:
            if t["task_type"] == "video" and t["status"] == "pending":
                w_m, n_m, tot_m = estimate_video_task(
                    int(t["raw_video_mins"]), new_speed, float(t.get("notes_ratio", prefs["video_notes_ratio"]))
                )
                await self.bot.db.update_plan_task(
                    int(t["id"]),
                    playback_speed=new_speed,
                    estimated_study_mins=w_m,
                    estimated_notes_mins=n_m,
                    total_mins=tot_m,
                )
        if self.plan["is_generated"]:
            fresh_tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
            await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, self.plan, fresh_tasks, prefs)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.select(placeholder="Notes Reading Time...", row=3)
    async def notes_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        new_ratio = float(select.values[0])
        prefs = await self.bot.db.update_user_prefs(self.user_id, video_notes_ratio=new_ratio)
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        for t in tasks:
            if t["task_type"] == "video" and t["status"] == "pending":
                w_m, n_m, tot_m = estimate_video_task(
                    int(t["raw_video_mins"]), float(t.get("playback_speed", prefs["video_speed"])), new_ratio
                )
                await self.bot.db.update_plan_task(
                    int(t["id"]),
                    notes_ratio=new_ratio,
                    estimated_study_mins=w_m,
                    estimated_notes_mins=n_m,
                    total_mins=tot_m,
                )
        if self.plan["is_generated"]:
            fresh_tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
            await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, self.plan, fresh_tasks, prefs)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="🔄 Rebalance Now", style=discord.ButtonStyle.secondary, row=4)
    async def rebalance_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        now_hhmm = _default_start_hhmm(
            gs["timezone"], int(gs["day_reset_hour"]), self.day_offset, prefs.get("wake_time", "06:00")
        )
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        await _sync_plan_schedule_to_db(
            self.bot, self.guild_id, self.user_id, self.plan, tasks, prefs, start_hhmm=now_hhmm
        )
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="⏰ Start Time", style=discord.ButtonStyle.secondary, row=4)
    async def start_time_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import StartTimeModal

        async def _after(sub_inter: discord.Interaction, hhmm: str) -> None:
            fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"])
            if fresh_plan and fresh_plan["is_generated"]:
                tasks = await self.bot.db.get_plan_tasks(int(fresh_plan["id"]))
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                await _sync_plan_schedule_to_db(
                    self.bot, self.guild_id, self.user_id, fresh_plan, tasks, prefs, start_hhmm=hhmm
                )
            await open_planner_for_user(self.bot, sub_inter, day_offset=self.day_offset, edit_existing=True)

        await interaction.response.send_modal(
            StartTimeModal(self.bot, self.guild_id, self.plan["plan_date"], _after)
        )

    @discord.ui.button(label="⚙️ Routine", style=discord.ButtonStyle.secondary, row=4)
    async def routine_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        embed = build_routine_embed(prefs)
        view = RoutineOptionsView(self.bot, self.guild_id, self.user_id, prefs, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="👤 My Report", style=discord.ButtonStyle.secondary, row=4)
    async def report_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        from ui.profile_view import ProfileReportView, build_profile_report_embed

        embed, _ = await build_profile_report_embed(
            self.bot, interaction.guild, interaction.user, interaction.user
        )
        view = ProfileReportView(self.bot, interaction.guild, interaction.user, interaction.user)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="📆 Plan Tomorrow", style=discord.ButtonStyle.secondary, row=4)
    async def toggle_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        next_offset = 1 if self.day_offset == 0 else 0
        await open_planner_for_user(self.bot, interaction, day_offset=next_offset, edit_existing=True)
