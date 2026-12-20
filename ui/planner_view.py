from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord

from db.database import get_study_date, get_study_date_str, utc_now
from services.duration_parser import format_hhmm_12h, format_minutes
from services.scheduler import (
    MCQ_PACE_CHOICES,
    NOTES_RATIO_CHOICES,
    VIDEO_SPEED_CHOICES,
    ScheduleResult,
    dump_meal_configs,
    estimate_qbank_task,
    estimate_video_task,
    format_offset_mins_12h,
    generate_schedule,
    hhmm_to_mins,
    parse_meal_configs,
    resolve_meals_for_day,
    task_remaining_mins,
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
    meals = resolve_meals_for_day(
        plan.get("meals_json"),
        prefs.get("meal_config_json"),
        use_start,
        include_meals=bool(prefs.get("include_meals", 1)),
    )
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
        custom_meals=meals,
    )
    update_kwargs: dict[str, Any] = {"start_time": use_start, "is_generated": 1}
    if not plan.get("meals_json"):
        update_kwargs["meals_json"] = dump_meal_configs(meals)
    await bot.db.update_daily_plan(int(plan["id"]), **update_kwargs)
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

    # Compute preview/active schedule using day's customized meals & remaining task budgets
    meals = resolve_meals_for_day(
        plan.get("meals_json"),
        prefs.get("meal_config_json"),
        plan["start_time"],
        include_meals=bool(prefs.get("include_meals", 1)),
    )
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
        custom_meals=meals,
    )

    done_tasks = [t for t in tasks if t["status"] == "done"]
    deferred_tasks = [t for t in tasks if t["status"] == "deferred"]

    free_banner = ""
    if day_offset == 0:
        free_secs = await bot.tracker.get_unallocated_focus_secs_with_live(guild_id, user.id, target_date)
        if free_secs >= 60:
            free_banner = (
                f"\n♻️ **Unallocated Free Study Today:** `{format_minutes(free_secs // 60)}` "
                f"*(Apply it via **⏰ Start / Rebalance** or **Manage a task**!)*"
            )

    summary_line = (
        f"{header_meta}{free_banner}\n"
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
            logged_s = int(t.get("logged_focus_secs", 0))
            if logged_s > 0:
                rem_m = task_remaining_mins(t)
                detail += f" *({format_minutes(logged_s // 60)} done in VC • **{format_minutes(rem_m)} left**)*"
            draft_lines.append(f"`{idx}.` {icon} **{t['title']}** — {detail}")
        if draft_lines:
            embed.add_field(
                name="📝 Draft Agenda (Tap ✨ Generate to pick Start Time & time-block)",
                value="\n".join(draft_lines[:12]),
                inline=False,
            )

    if deferred_tasks:
        def_lines = [f"⏭️ {t['title']}" for t in deferred_tasks[:5]]
        embed.add_field(name="Moved to Tomorrow", value="\n".join(def_lines), inline=False)

    if done_tasks:
        embed.set_footer(
            text="Made a mistake? Pick any ✅ task in 'Manage a task' to Undo, or tap '🗑️ Reset / Clear'."
        )
    else:
        embed.set_footer(
            text="Tap '✅ Mark Next Done' to check off blocks, '⏰ Start / Rebalance' to shift start time, or '🗑️ Reset / Clear'."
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
        late_reminder_sent=0,
    )
    p_row = await bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (task["plan_id"],))
    if p_row and p_row["is_generated"]:
        all_tasks = await bot.db.get_plan_tasks(int(p_row["id"]))
        prefs = await bot.db.get_user_prefs(user_id)
        await _sync_plan_schedule_to_db(bot, guild_id, user_id, p_row, all_tasks, prefs)


def _rounded_offset_hhmm(tz_name: str, offset_mins: int = 0) -> str:
    tz = ZoneInfo(tz_name)
    now_local = utc_now().astimezone(tz) + timedelta(minutes=offset_mins)
    rem = (5 - (now_local.minute % 5)) % 5
    rounded = (now_local + timedelta(minutes=rem)).replace(second=0, microsecond=0)
    return f"{rounded.hour:02d}:{rounded.minute:02d}"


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

    @discord.ui.button(label="← Cancel, Keep in Plan", style=discord.ButtonStyle.secondary, row=0)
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

    @discord.ui.button(label="← Back to My Plan", style=discord.ButtonStyle.secondary, row=0)
    async def back_plan(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class ChooseStartTimeView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        plan: dict[str, Any],
        prefs: dict[str, Any],
        tz_name: str,
        day_offset: int,
        mode: str = "set",
    ):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.plan = plan
        self.prefs = prefs
        self.tz_name = tz_name
        self.day_offset = day_offset
        self.mode = mode  # "generate" or "set"
        self._build_buttons()

    def _build_buttons(self) -> None:
        if self.day_offset == 0:
            presets = [
                ("⚡ Now", _rounded_offset_hhmm(self.tz_name, 0), discord.ButtonStyle.success),
                ("🕒 +15m", _rounded_offset_hhmm(self.tz_name, 15), discord.ButtonStyle.primary),
                ("🕒 +30m", _rounded_offset_hhmm(self.tz_name, 30), discord.ButtonStyle.primary),
                ("🕒 +1h", _rounded_offset_hhmm(self.tz_name, 60), discord.ButtonStyle.primary),
            ]
        else:
            wake_hhmm = self.prefs.get("wake_time", "06:00")
            presets = [
                ("🌅 Wake", wake_hhmm, discord.ButtonStyle.success),
                ("🕖 7:00 AM", "07:00", discord.ButtonStyle.primary),
                ("🕗 8:00 AM", "08:00", discord.ButtonStyle.primary),
                ("🕘 9:00 AM", "09:00", discord.ButtonStyle.primary),
            ]

        for prefix, hhmm, style in presets:
            lbl = f"{prefix} ({format_hhmm_12h(hhmm)})" if "(" not in prefix and ":" not in prefix else prefix
            if prefix in ("⚡ Now", "🕒 +15m", "🕒 +30m", "🕒 +1h", "🌅 Wake"):
                lbl = f"{prefix} ({format_hhmm_12h(hhmm)})"
            btn = discord.ui.Button(label=lbl[:80], style=style, row=0)

            async def _preset_cb(inter: discord.Interaction, chosen_hhmm: str = hhmm) -> None:
                await self._apply_start_hhmm(inter, chosen_hhmm)

            btn.callback = _preset_cb
            self.add_item(btn)

        # If in generate mode and user already picked a start time differing from first preset, allow keeping it
        if self.mode == "generate" and self.plan.get("start_time") and self.plan["start_time"] != presets[0][1]:
            cur_hhmm = self.plan["start_time"]
            keep_btn = discord.ui.Button(
                label=f"✅ Keep {format_hhmm_12h(cur_hhmm)} & Generate",
                style=discord.ButtonStyle.success,
                row=1,
            )

            async def _keep_cb(inter: discord.Interaction, chosen_hhmm: str = cur_hhmm) -> None:
                await self._apply_start_hhmm(inter, chosen_hhmm)

            keep_btn.callback = _keep_cb
            self.add_item(keep_btn)

        custom_btn = discord.ui.Button(label="⌨️ Pick Custom Time...", style=discord.ButtonStyle.secondary, row=1)
        custom_btn.callback = self._custom_cb
        self.add_item(custom_btn)

        if self.mode == "set" and self.day_offset == 0:
            allot_btn = discord.ui.Button(label="♻️ Allot Free Study", style=discord.ButtonStyle.primary, row=1)
            allot_btn.callback = self._allot_cb
            self.add_item(allot_btn)

        back_btn = discord.ui.Button(label="← Cancel / Back", style=discord.ButtonStyle.secondary, row=1)
        back_btn.callback = self._back_cb
        self.add_item(back_btn)

    async def _allot_cb(self, interaction: discord.Interaction) -> None:
        await open_allocate_free_time_view(
            self.bot,
            interaction,
            self.guild_id,
            self.user_id,
            day_offset=self.day_offset,
            return_to_planner=True,
        )

    async def _apply_start_hhmm(self, interaction: discord.Interaction, hhmm: str) -> None:
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"])
        if fresh_plan is None:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return

        await self.bot.db.update_daily_plan(int(fresh_plan["id"]), start_time=hhmm)
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or fresh_plan
        tasks = await self.bot.db.get_plan_tasks(int(fresh_plan["id"]))
        prefs = await self.bot.db.get_user_prefs(self.user_id)

        # Always keep morning check-in planned_start_at synced cleanly
        tz = ZoneInfo(self.tz_name)
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        plan_d = date.fromisoformat(fresh_plan["plan_date"])
        s_h, s_m = map(int, hhmm.split(":", 1))
        start_local = datetime(plan_d.year, plan_d.month, plan_d.day, s_h, s_m, tzinfo=tz)
        if s_h < int(gs["day_reset_hour"]):
            start_local += timedelta(days=1)
        await self.bot.db.try_create_checkin(self.guild_id, self.user_id, fresh_plan["plan_date"])
        await self.bot.db.update_checkin(
            self.guild_id,
            self.user_id,
            fresh_plan["plan_date"],
            planned_start_at=start_local.astimezone(ZoneInfo("UTC")).isoformat(),
            start_reminder_sent=0,
        )

        if self.mode == "generate":
            meals_view = ConfigureMealsView(
                self.bot,
                self.guild_id,
                self.user_id,
                fresh_plan,
                prefs,
                self.day_offset,
                edit_defaults_mode=False,
            )
            await interaction.response.edit_message(embed=meals_view.build_embed(), view=meals_view)
            return

        if fresh_plan["is_generated"]:
            await _sync_plan_schedule_to_db(
                self.bot, self.guild_id, self.user_id, fresh_plan, tasks, prefs, start_hhmm=hhmm
            )
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    async def _custom_cb(self, interaction: discord.Interaction) -> None:
        from ui.modals import StartTimeModal

        async def _after(sub_inter: discord.Interaction, hhmm: str) -> None:
            fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"])
            if fresh_plan and self.mode == "generate":
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                meals_view = ConfigureMealsView(
                    self.bot,
                    self.guild_id,
                    self.user_id,
                    fresh_plan,
                    prefs,
                    self.day_offset,
                    edit_defaults_mode=False,
                )
                await sub_inter.response.edit_message(embed=meals_view.build_embed(), view=meals_view)
                return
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

    async def _back_cb(self, interaction: discord.Interaction) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class ConfigureMealsView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        user_id: int,
        plan: dict[str, Any] | None,
        prefs: dict[str, Any],
        day_offset: int,
        edit_defaults_mode: bool = False,
    ):
        super().__init__(timeout=240)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.plan = plan
        self.prefs = prefs
        self.day_offset = day_offset
        self.edit_defaults_mode = edit_defaults_mode

        if edit_defaults_mode or plan is None:
            self.meals = parse_meal_configs(prefs.get("meal_config_json"))
        else:
            self.meals = resolve_meals_for_day(
                plan.get("meals_json"),
                prefs.get("meal_config_json"),
                plan["start_time"],
                include_meals=bool(prefs.get("include_meals", 1)),
            )
        self._rebuild()

    def build_embed(self) -> discord.Embed:
        if self.edit_defaults_mode:
            title = "🍽️ Default Meal Times & Durations"
            intro = (
                "Set your **usual meal schedule** used as defaults whenever planning a day.\n"
                "Tap any meal button below to toggle it ON/OFF, or use the dropdown to set exact time & minutes:"
            )
        else:
            start_lbl = format_hhmm_12h(self.plan["start_time"]) if self.plan else "6:00 AM"
            title = "🍽️ Customize Meals for This Schedule"
            intro = (
                f"**Planned Start:** `{start_lbl}`\n"
                "Tell me which meals you want scheduled today, when you'll eat, and for how many minutes.\n"
                "Tap any meal button to toggle **Scheduled ↔ Already Had / Skip**, or edit exact time & duration below:"
            )

        lines: list[str] = []
        for m in self.meals:
            st = m["status"]
            if st == "scheduled":
                lines.append(f"🟢 **{m['label']}:** `{format_hhmm_12h(m['time_hhmm'])}` • **{m['duration_mins']}m**")
            elif st == "already_had":
                lines.append(f"✅ **{m['label']}:** *Already had / before start*")
            else:
                lines.append(f"⏭️ **{m['label']}:** *Skipped / Not planned*")

        return discord.Embed(
            title=title,
            description=intro + "\n\n" + "\n".join(lines),
            colour=discord.Colour.blurple(),
        )

    def _rebuild(self) -> None:
        self.clear_items()
        short_names = {"breakfast": "Breakfast", "lunch": "Lunch", "tea": "Chai/Snack", "dinner": "Dinner"}
        for idx, m in enumerate(self.meals):
            st = m["status"]
            sname = short_names.get(m["key"], m["key"].title())
            if st == "scheduled":
                lbl = f"🟢 {sname}: {format_hhmm_12h(m['time_hhmm'])}"
                style = discord.ButtonStyle.primary
            elif st == "already_had":
                lbl = f"✅ {sname}: Had"
                style = discord.ButtonStyle.secondary
            else:
                lbl = f"⏭️ {sname}: Skip"
                style = discord.ButtonStyle.secondary

            btn = discord.ui.Button(label=lbl[:80], style=style, row=0)

            async def _toggle_cb(inter: discord.Interaction, meal_idx: int = idx) -> None:
                cur_m = self.meals[meal_idx]
                cur_st = cur_m["status"]
                if self.edit_defaults_mode:
                    cur_m["status"] = "skipped" if cur_st == "scheduled" else "scheduled"
                else:
                    # Cycle: scheduled -> already_had -> skipped -> scheduled
                    nxt = {"scheduled": "already_had", "already_had": "skipped", "skipped": "scheduled"}[cur_st]
                    cur_m["status"] = nxt
                await self._save_meals()
                self._rebuild()
                await inter.response.edit_message(embed=self.build_embed(), view=self)

            btn.callback = _toggle_cb
            self.add_item(btn)

        # Row 1: Select dropdown to edit exact time & duration via modal
        options = [
            discord.SelectOption(
                label=f"✏️ Edit {m['label']} ({format_hhmm_12h(m['time_hhmm'])}, {m['duration_mins']}m)",
                value=m["key"],
            )
            for m in self.meals
        ]
        sel = discord.ui.Select(placeholder="✏️ Pick a meal to customize time & minutes...", options=options, row=1)

        async def _edit_select_cb(inter: discord.Interaction) -> None:
            key = sel.values[0]
            target_idx = next((i for i, item in enumerate(self.meals) if item["key"] == key), 0)
            from ui.modals import MealEditModal

            async def _after_modal(sub_inter: discord.Interaction, st: str, hhmm: str, dur: int) -> None:
                self.meals[target_idx]["status"] = st
                self.meals[target_idx]["time_hhmm"] = hhmm
                self.meals[target_idx]["duration_mins"] = dur
                await self._save_meals()
                self._rebuild()
                await sub_inter.response.edit_message(embed=self.build_embed(), view=self)

            await inter.response.send_modal(MealEditModal(self.meals[target_idx], _after_modal))

        sel.callback = _edit_select_cb
        self.add_item(sel)

        # Row 2: Actions
        if self.edit_defaults_mode:
            done_btn = discord.ui.Button(label="✅ Back to Routine", style=discord.ButtonStyle.success, row=2)

            async def _done_cb(inter: discord.Interaction) -> None:
                self.prefs = await self.bot.db.get_user_prefs(self.user_id)
                rv = RoutineOptionsView(self.bot, self.guild_id, self.user_id, self.prefs, self.day_offset)
                await rv._maybe_resync_generated_plan()
                await inter.response.edit_message(embed=build_routine_embed(self.prefs), view=rv)

            done_btn.callback = _done_cb
            self.add_item(done_btn)
        else:
            gen_btn = discord.ui.Button(label="✨ Build My Timetable", style=discord.ButtonStyle.success, row=2)

            async def _gen_cb(inter: discord.Interaction) -> None:
                assert self.plan is not None
                await self._save_meals()
                fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or self.plan
                tasks = await self.bot.db.get_plan_tasks(int(fresh_plan["id"]))
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                # Respect include_meals=1 if at least one meal is scheduled for this day
                if any(m["status"] == "scheduled" for m in self.meals) and not prefs.get("include_meals", 1):
                    prefs = await self.bot.db.update_user_prefs(self.user_id, include_meals=1)
                await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, fresh_plan, tasks, prefs)
                await open_planner_for_user(self.bot, inter, day_offset=self.day_offset, edit_existing=True)

            gen_btn.callback = _gen_cb
            self.add_item(gen_btn)

            save_def_btn = discord.ui.Button(label="💾 Save as My Defaults", style=discord.ButtonStyle.primary, row=2)

            async def _save_def_cb(inter: discord.Interaction) -> None:
                clean_defaults = [
                    {
                        "key": m["key"],
                        "label": m["label"],
                        "status": "skipped" if m["status"] == "skipped" else "scheduled",
                        "time_hhmm": m["time_hhmm"],
                        "duration_mins": m["duration_mins"],
                    }
                    for m in self.meals
                ]
                self.prefs = await self.bot.db.update_user_prefs(
                    self.user_id,
                    meal_config_json=dump_meal_configs(clean_defaults),
                )
                save_def_btn.label = "✅ Saved as Defaults"
                save_def_btn.disabled = True
                await inter.response.edit_message(embed=self.build_embed(), view=self)

            save_def_btn.callback = _save_def_cb
            self.add_item(save_def_btn)

            back_btn = discord.ui.Button(label="← Cancel", style=discord.ButtonStyle.secondary, row=2)

            async def _back_plan_cb(inter: discord.Interaction) -> None:
                await open_planner_for_user(self.bot, inter, day_offset=self.day_offset, edit_existing=True)

            back_btn.callback = _back_plan_cb
            self.add_item(back_btn)

    async def _save_meals(self) -> None:
        raw = dump_meal_configs(self.meals)
        if self.edit_defaults_mode or self.plan is None:
            self.prefs = await self.bot.db.update_user_prefs(self.user_id, meal_config_json=raw)
        else:
            await self.bot.db.update_daily_plan(int(self.plan["id"]), meals_json=raw)


class AllocateFreeTimeView(discord.ui.View):
    """Lets a student assign unallocated General/Free Study minutes to any To-Do task."""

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
                    "You have **`0m` of unallocated General Study** left for today.\n"
                    "*(Any time linked to a task is already deducted automatically!)*"
                ),
                colour=discord.Colour.light_grey(),
            )
        if not self.pending_tasks:
            return discord.Embed(
                title="♻️ Allot Free / General Study",
                description=(
                    f"You have **`{format_minutes(free_m)}` of Free Study** today, "
                    "but no pending tasks in Today's To-Do list yet.\nRun `/plan` to add a task first!"
                ),
                colour=discord.Colour.blurple(),
            )

        sel = self._selected_task()
        sel_line = ""
        if sel:
            rem_m = task_remaining_mins(sel)
            sel_line = f"\n📌 **Selected Task:** {sel['title']} (`{format_minutes(rem_m)}` left)"

        return discord.Embed(
            title="♻️ Assign Free Study Hours to Your To-Do List",
            description=(
                f"You have **`{format_minutes(free_m)}` (`{free_m}` mins)** of unallocated General Study today.\n"
                f"Pick a task below and choose how many minutes to credit toward it:{sel_line}\n\n"
                "*This updates your To-Do progress & Subject breakdown without changing leaderboard totals.*"
            ),
            colour=discord.Colour.gold(),
        )

    def _rebuild(self) -> None:
        self.clear_items()
        free_m = self.free_secs // 60

        if self.pending_tasks and free_m >= 1:
            options = [
                discord.SelectOption(
                    label=f"{t['title'][:70]} ({format_minutes(task_remaining_mins(t))} left)",
                    description=f"Total: {format_minutes(int(t['total_mins']))} • {t['task_type'].upper()}",
                    value=str(t["id"]),
                    default=(int(t["id"]) == self.selected_task_id),
                )
                for t in self.pending_tasks[:25]
            ]
            sel = discord.ui.Select(placeholder="Pick target To-Do task...", options=options, row=0)

            async def _on_task_pick(inter: discord.Interaction) -> None:
                self.selected_task_id = int(sel.values[0])
                self._rebuild()
                await inter.response.edit_message(embed=self.build_embed(), view=self)

            sel.callback = _on_task_pick
            self.add_item(sel)

            target = self._selected_task()
            rem_m = task_remaining_mins(target) if target else 0

            all_btn = discord.ui.Button(
                label=f"✅ Allot All ({format_minutes(free_m)})",
                style=discord.ButtonStyle.success,
                row=1,
            )

            async def _all_cb(inter: discord.Interaction) -> None:
                await self._do_allocate(inter, max_secs=None)

            all_btn.callback = _all_cb
            self.add_item(all_btn)

            if 0 < rem_m < free_m:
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
            back_btn = discord.ui.Button(label="← Back to My Plan", style=discord.ButtonStyle.secondary, row=1)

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
        if task:
            p_row = await self.bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if p_row and p_row["is_generated"]:
                all_tasks = await self.bot.db.get_plan_tasks(int(p_row["id"]))
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, p_row, all_tasks, prefs)
        if self.channel_id is not None:
            await self.bot.personal.refresh_personal_clock(self.guild_id, self.user_id)
            await self.bot.personal.refresh_room_roster(self.channel_id, repost=False)

        if self.return_to_planner and task and task_remaining_mins(task) > 0:
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return

        alloc_m = alloc_secs // 60
        rem_m = task_remaining_mins(task) if task else 0
        title_t = task["title"] if task else "Selected Task"
        desc = f"Applied **`{format_minutes(alloc_m)}`** of Free Study to **{title_t}**!\n"
        if task and rem_m == 0:
            desc += "🎉 **Planned time for this task is now complete!** Mark it done below?"
        elif task:
            desc += f"Remaining budget: **`{format_minutes(rem_m)}`**."

        done_v = discord.ui.View(timeout=120)
        if task and rem_m == 0:
            mark_btn = discord.ui.Button(label="✅ Mark Task Done", style=discord.ButtonStyle.success, row=0)

            async def _mark_cb(inter: discord.Interaction) -> None:
                fresh = await self.bot.db.get_plan_task(int(task["id"]))
                if fresh:
                    await _complete_task_flow(self.bot, inter, self.guild_id, self.user_id, fresh, self.day_offset)

            mark_btn.callback = _mark_cb
            done_v.add_item(mark_btn)

        if self.return_to_planner:
            back_btn = discord.ui.Button(label="← Back to My Plan", style=discord.ButtonStyle.secondary, row=0)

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
            self.reset_draft_btn.disabled = True
            if not plan.get("is_generated"):
                self.confirm_clear_btn.disabled = True

    @discord.ui.button(label="🗑️ YES, DELETE ALL & CLEAR", style=discord.ButtonStyle.danger, row=0)
    async def confirm_clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.clear_plan_tasks(int(self.plan["id"]))
        checkin = await self.bot.db.get_checkin(self.guild_id, self.user_id, self.plan["plan_date"])
        if checkin is not None:
            await self.bot.db.update_checkin(
                self.guild_id,
                self.user_id,
                self.plan["plan_date"],
                planned_start_at=None,
                start_reminder_sent=0,
            )
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="🔄 Reset to Draft (Keep Tasks)", style=discord.ButtonStyle.primary, row=0)
    async def reset_draft_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.db.reset_plan_tasks_to_draft(int(self.plan["id"]))
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="← Cancel, Keep My Plan", style=discord.ButtonStyle.success, row=0)
    async def cancel_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)


class PostVideoCompleteView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, task: dict[str, Any], day_offset: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.task = task
        self.day_offset = day_offset
        self.created_tmrw_task_id: int | None = None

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
        tmrw_task = await self.bot.db.add_plan_task(
            plan_id=int(tmrw_plan["id"]),
            task_type="custom",
            title=f"Quick Notes Revision: {self.task['title'][:55]}",
            subject=self.task.get("subject"),
            estimated_study_mins=20,
            total_mins=20,
        )
        self.created_tmrw_task_id = int(tmrw_task["id"])
        button.disabled = True
        button.label = "✅ Added 20m Revision to Tomorrow"
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="↩️ Undo (Mark Incomplete)", style=discord.ButtonStyle.danger)
    async def undo_complete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.created_tmrw_task_id is not None:
            await self.bot.db.delete_plan_task(self.created_tmrw_task_id)
        await _reopen_task_to_pending(self.bot, self.guild_id, self.user_id, self.task)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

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
            self.add_item(self.undo_complete)
            self.back_plan.label = "← Back to Plan"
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

    @discord.ui.button(label="↩️ Undo (Mark Incomplete)", style=discord.ButtonStyle.danger)
    async def undo_complete(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        del_id = int(self.logged_result["id"]) if self.logged_result else None
        await _reopen_task_to_pending(
            self.bot, self.guild_id, self.user_id, self.task, delete_mcq_result_id=del_id
        )
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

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
        self._is_reopen = task["status"] in ("done", "deferred")
        if self._is_reopen:
            self.mark_done.label = "↩️ Undo / Reopen Task"
            self.mark_done.style = discord.ButtonStyle.primary
        if task["status"] == "deferred":
            self.defer_tomorrow.disabled = True
        if task["task_type"] != "qbank":
            self.add_review.label = "➕ Add 15m Buffer"
        if task["status"] not in ("pending", "in_progress") or day_offset != 0:
            self.apply_free.disabled = True

    @discord.ui.button(label="✅ Mark Done", style=discord.ButtonStyle.success, row=0)
    async def mark_done(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self._is_reopen:
            await _reopen_task_to_pending(self.bot, self.guild_id, self.user_id, self.task)
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return
        await _complete_task_flow(self.bot, interaction, self.guild_id, self.user_id, self.task, self.day_offset)

    @discord.ui.button(label="▶️ Mark In Progress", style=discord.ButtonStyle.primary, row=0)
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
        p_row = await self.bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (t["plan_id"],))
        if p_row and p_row["is_generated"]:
            rem_tasks = await self.bot.db.get_plan_tasks(int(p_row["id"]))
            if any(rt["status"] in ("pending", "in_progress") for rt in rem_tasks):
                await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, p_row, rem_tasks, prefs)
        await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)

    @discord.ui.button(label="🗑️ Delete", style=discord.ButtonStyle.danger, row=1)
    async def delete_task(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        plan_id = int(self.task["plan_id"])
        await self.bot.db.delete_plan_task(int(self.task["id"]))
        p_row = await self.bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (plan_id,))
        if p_row and p_row["is_generated"]:
            rem_tasks = await self.bot.db.get_plan_tasks(plan_id)
            if not rem_tasks:
                await self.bot.db.update_daily_plan(plan_id, is_generated=0)
            elif any(rt["status"] in ("pending", "in_progress") for rt in rem_tasks):
                prefs = await self.bot.db.get_user_prefs(self.user_id)
                await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, p_row, rem_tasks, prefs)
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
        embed = discord.Embed(
            title=f"✅ Completed: {task['title']}",
            description=(
                f"Checked off **{task['title']}** ({format_minutes(int(task['total_mins']))})!\n"
                "Clicked by mistake? Tap **Undo** below, or head back to your timetable."
            ),
            colour=discord.Colour.green(),
        )
        view = PostCustomCompleteView(bot, guild_id, user_id, task, day_offset)
        await interaction.response.edit_message(embed=embed, view=view)


def build_routine_embed(prefs: dict[str, Any]) -> discord.Embed:
    pomo_focus = int(prefs.get("pomo_focus_mins", 50))
    pomo_short = int(prefs.get("pomo_short_break_mins", 10))
    pomo_every = int(prefs.get("pomo_long_break_every", 3))
    pomo_long = int(prefs.get("pomo_long_break_mins", 30))
    wake_str = format_hhmm_12h(prefs.get("wake_time", "06:00"))
    sleep_h = int(prefs.get("target_sleep_mins", 480)) / 60
    goal_h = int(prefs.get("daily_goal_mins", 600)) / 60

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
    embed = discord.Embed(
        title="⚙️ My Routine & Study Pace Preferences",
        description=(
            "Customize your **Pomodoro cycles**, **short/long breaks**, **default meal times**, **MCQ speed**, "
            "and **VC phase alerts**. Healthy sleep (~8h) is encouraged, never forced.\n\n"
            f"⏱️ **Focus / Short Break:** `{pomo_focus}m Focus` / `{pomo_short}m Short Break`\n"
            f"🌿 **Long Break:** {long_brk_str}\n"
            f"🔔 **VC Phase Alerts:** `{alert_str}`\n"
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

    @discord.ui.button(label="🍽️ Default Meal Times", style=discord.ButtonStyle.primary, row=2)
    async def edit_default_meals(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        mv = ConfigureMealsView(
            self.bot,
            self.guild_id,
            self.user_id,
            None,
            self.prefs,
            self.day_offset,
            edit_defaults_mode=True,
        )
        await interaction.response.edit_message(embed=mv.build_embed(), view=mv)

    @discord.ui.button(label="🔔 VC Phase Alerts", style=discord.ButtonStyle.secondary, row=2)
    async def cycle_phase_alert_mode(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        order = ["dm_and_chat", "dm", "chat", "silent"]
        cur = str(self.prefs.get("phase_alert_mode", "dm_and_chat"))
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else "dm_and_chat"
        self.prefs = await self.bot.db.update_user_prefs(self.user_id, phase_alert_mode=nxt)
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
        self.generate_btn.label = "✨ Regenerate" if self.plan["is_generated"] else "✨ Generate"
        self.reset_plan_btn.disabled = len(self.tasks) == 0 and not self.plan["is_generated"]
        self.toggle_day_btn.label = "📆 Plan Tomorrow" if self.day_offset == 0 else "📅 Back to Today"

        # Task select menu (Row 1) — only include when tasks exist
        if self.tasks:
            options = []
            for t in self.tasks[:25]:
                icon = {"done": "✅", "in_progress": "▶️", "pending": "⬜", "deferred": "⏭️"}.get(t["status"], "⬜")
                rem_m = task_remaining_mins(t)
                logged_s = int(t.get("logged_focus_secs", 0))
                prog = f" • {format_minutes(rem_m)} left" if (logged_s > 0 and t["status"] in ("pending", "in_progress")) else ""
                options.append(
                    discord.SelectOption(
                        label=f"{icon} {t['title'][:80]}",
                        description=f"{format_minutes(int(t['total_mins']))}{prog} • {t['task_type'].upper()}"[:100],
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
        embed = discord.Embed(
            title="❓ Mark This Task as Complete?",
            description=(
                f"You are about to check off:\n\n"
                f"{type_icon} **{nxt['title']}** *({format_minutes(int(nxt['total_mins']))})*\n\n"
                "No changes have been saved yet. Confirm below if you finished it, or tap **Cancel** to keep it on your timetable."
            ),
            colour=discord.Colour.gold(),
        )
        view = ConfirmCompleteTaskView(self.bot, self.guild_id, self.user_id, nxt, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="✨ Generate", style=discord.ButtonStyle.success, row=0)
    async def generate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or self.plan
        if fresh_plan["is_generated"]:
            await _sync_plan_schedule_to_db(self.bot, self.guild_id, self.user_id, fresh_plan, tasks, prefs)
            await open_planner_for_user(self.bot, interaction, day_offset=self.day_offset, edit_existing=True)
            return

        gs = await self.bot.db.get_guild_settings(self.guild_id)
        pending_mins = sum(int(t["total_mins"]) for t in tasks if t["status"] in ("pending", "in_progress"))
        day_name = "Today" if self.day_offset == 0 else "Tomorrow"
        embed = discord.Embed(
            title=f"⏰ When Will You Start {day_name}'s Schedule?",
            description=(
                f"You have **{format_minutes(pending_mins)}** of study planned.\n"
                "Pick when you want your first Pomodoro block to begin—I'll split long tasks into Pomodoros "
                "with short breaks, long breaks, and meals automatically:"
            ),
            colour=discord.Colour.blurple(),
        )
        view = ChooseStartTimeView(
            self.bot,
            self.guild_id,
            self.user_id,
            fresh_plan,
            prefs,
            gs["timezone"],
            self.day_offset,
            mode="generate",
        )
        await interaction.response.edit_message(embed=embed, view=view)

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

    @discord.ui.button(label="⏰ Start / Rebalance", style=discord.ButtonStyle.secondary, row=4)
    async def start_time_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        prefs = await self.bot.db.get_user_prefs(self.user_id)
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or self.plan
        cur_12h = format_hhmm_12h(fresh_plan["start_time"])
        embed = discord.Embed(
            title="⏰ Change Start Time / Rebalance Now",
            description=(
                f"**Current Planned Start:** `{cur_12h}`\n\n"
                "Choose a quick option below (like **⚡ Now** to rebalance your timetable from this minute) "
                "or tap **⌨️ Pick Custom Time...** to enter any clock time (e.g. `2:00 PM`, `6:30 AM`)."
            ),
            colour=discord.Colour.blurple(),
        )
        view = ChooseStartTimeView(
            self.bot,
            self.guild_id,
            self.user_id,
            fresh_plan,
            prefs,
            gs["timezone"],
            self.day_offset,
            mode="set",
        )
        await interaction.response.edit_message(embed=embed, view=view)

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

    @discord.ui.button(label="🗑️ Reset / Clear", style=discord.ButtonStyle.danger, row=4)
    async def reset_plan_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        tasks = await self.bot.db.get_plan_tasks(int(self.plan["id"]))
        fresh_plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.plan["plan_date"]) or self.plan
        done_cnt = sum(1 for t in tasks if t["status"] == "done")
        day_label = "Today" if self.day_offset == 0 else "Tomorrow"
        embed = discord.Embed(
            title=f"⚠️ WARNING: Reset or Clear {day_label}'s Schedule?",
            description=(
                f"**Careful!** Choose what you want to do with your **{day_label} ({fresh_plan['plan_date']})** plan:\n\n"
                f"• **🔄 Reset to Draft (Safer):** Keeps all **{len(tasks)}** task(s), reopens any completed/deferred tasks "
                f"back to pending, and unlocks your timetable so you can change Start Time or edit tasks.\n"
                f"• **🗑️ YES, DELETE ALL & CLEAR:** **Permanently deletes ALL {len(tasks)} task(s)** "
                f"(including {done_cnt} completed) and wipes this entire schedule clean. *(Cannot be undone!)*\n\n"
                "*Your logged VC study hours on `/leaderboard` and MCQ history on `/profile` are safe and will NOT be deleted.*"
            ),
            colour=discord.Colour.brand_red(),
        )
        view = ConfirmResetPlanView(self.bot, self.guild_id, self.user_id, fresh_plan, tasks, self.day_offset)
        await interaction.response.edit_message(embed=embed, view=view)

    @discord.ui.button(label="📆 Plan Tomorrow", style=discord.ButtonStyle.secondary, row=4)
    async def toggle_day_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        next_offset = 1 if self.day_offset == 0 else 0
        await open_planner_for_user(self.bot, interaction, day_offset=next_offset, edit_existing=True)
