from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

import discord

from db.database import get_study_date, get_week_bounds
from services.duration_parser import format_minutes, format_seconds
from services.scheduler import task_is_timed
from services.syllabus import format_subject_topic

if TYPE_CHECKING:
    from bot import StudyBot


def make_progress_bar(current: float, target: float, width: int = 12) -> str:
    if target <= 0:
        return "░" * width
    ratio = max(0.0, min(1.0, current / target))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


async def build_profile_report_embed(
    bot: StudyBot,
    guild: discord.Guild,
    target: discord.Member,
    viewer: discord.Member,
    day_offset: int = 0,  # 0 = today, -1 = yesterday
    tab: str = "today",  # 'today' | 'stats'
) -> tuple[discord.Embed, bool]:
    """
    Build the unified `/profile` embed with two tabs:
      - 'today': Daily study report, Today/Yesterday To-Do list, and MCQs
      - 'stats': 7-day trend, per-subject & per-topic hours + MCQ accuracy
    Returns (embed, is_hidden_from_viewer).
    """
    gs = await bot.db.get_guild_settings(guild.id)
    prefs = await bot.db.get_user_prefs(target.id)
    is_self = target.id == viewer.id
    is_public = bool(prefs.get("profile_public", 1))

    today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    report_day = today_obj + timedelta(days=day_offset)
    report_date_str = report_day.isoformat()
    week_start, week_end = get_week_bounds(today_obj)

    summary = await bot.tracker.get_user_summary(guild.id, target.id)
    totals = summary["totals"]
    goal_mins = int(prefs.get("daily_goal_mins", 600))
    mcq_summary = await bot.db.get_user_mcq_summary(guild.id, target.id, report_date_str, week_start, week_end)

    if tab == "stats":
        embed = discord.Embed(
            title=f"📊 {target.display_name} — 7-Day & Topic Breakdown",
            colour=discord.Colour.blurple(),
        )
        embed.set_thumbnail(url=target.display_avatar.url)

        exam_line = ""
        if gs.get("exam_date"):
            try:
                ex_d = date.fromisoformat(gs["exam_date"])
                days_left = (ex_d - today_obj).days
                if days_left >= 0:
                    exam_line = f"📅 **{days_left} days** left for **{gs.get('exam_name', 'FMGE')}**\n"
            except ValueError:
                pass

        today_focus_mins = totals["today_focus_secs"] // 60
        pct = int(round((today_focus_mins / goal_mins) * 100)) if goal_mins > 0 else 0
        bar = make_progress_bar(today_focus_mins, goal_mins)
        embed.description = (
            f"{exam_line}"
            f"🎯 **Today:** `{bar}` **{pct}%** ({format_seconds(totals['today_focus_secs'])} / {format_minutes(goal_mins)})\n"
            f"📆 **This Week:** {format_seconds(totals['week_focus_secs'])}  •  "
            f"🏆 **All-Time:** {format_seconds(totals['total_focus_secs'])}"
        )

        # 7-day trend (public hours, same as leaderboards)
        daily_map = {r["study_date"]: int(r["focus_secs"]) for r in summary["daily_rows"]}
        monday = date.fromisoformat(week_start)
        day_lines: list[str] = []
        for i in range(7):
            d = monday + timedelta(days=i)
            if d > today_obj:
                continue
            f_secs = daily_map.get(d.isoformat(), 0)
            mini = make_progress_bar(f_secs // 60, goal_mins, width=8)
            day_lines.append(f"`{d.strftime('%a %d')}` `{mini}` {format_seconds(f_secs) if f_secs else '0m'}")
        if day_lines:
            embed.add_field(name="📆 This Week Day-by-Day", value="\n".join(day_lines), inline=False)

        if not is_self and not is_public:
            embed.add_field(
                name="🔒 Private Topic & MCQ Breakdown",
                value=f"{target.display_name} has set their detailed subject/topic breakdown and MCQ scores to private.",
                inline=False,
            )
            embed.set_footer(text=f"Timezone: {gs['timezone']} • Privacy: Private")
            return embed, True

        topic_rows = summary.get("topic_rows") or []
        if topic_rows:
            t_lines = [
                f"• **{format_subject_topic(r['subject'], r.get('topic'))}**: {format_seconds(int(r['focus_secs']))}"
                for r in topic_rows[:8]
            ]
            embed.add_field(name="📚 Top Subjects & Topics (This Week)", value="\n".join(t_lines), inline=False)

        mcq_subj_rows = await bot.db.get_user_mcq_subject_breakdown(guild.id, target.id, week_start, week_end)
        if mcq_subj_rows:
            m_lines = [
                f"• **{r['subject']}**: {r['correct']}/{r['questions']} (**{r['accuracy_pct']}%**)"
                for r in mcq_subj_rows[:8]
            ]
            embed.add_field(name="📝 Weekly MCQs by Subject", value="\n".join(m_lines), inline=False)
        else:
            w_mcq = mcq_summary["week"]
            embed.add_field(
                name="📝 MCQ Summary",
                value=(
                    f"• **This Week:** {w_mcq['correct']}/{w_mcq['questions']} ({w_mcq['accuracy_pct']}%)\n"
                    f"• **All-Time:** {mcq_summary['total']['questions']} MCQs"
                ),
                inline=False,
            )

        privacy_label = "Public" if is_public else "Private"
        embed.set_footer(text=f"Timezone: {gs['timezone']} • Reset {int(gs['day_reset_hour']):02d}:00 • Visibility: {privacy_label}")
        return embed, False

    # Tab 1: Today / Yesterday Study Report
    day_logs = await bot.db.get_user_daily_breakdown(guild.id, target.id, report_date_str, report_date_str)
    day_focus_secs = sum(int(r["focus_secs"]) for r in day_logs)
    if day_offset == 0 and summary["live"]:
        day_focus_secs += summary["live"]["focus_secs"]

    day_focus_mins = day_focus_secs // 60
    bar = make_progress_bar(day_focus_mins, goal_mins)
    pct = int(round((day_focus_mins / goal_mins) * 100)) if goal_mins > 0 else 0

    day_title = "Today" if day_offset == 0 else "Yesterday"
    embed = discord.Embed(
        title=f"👤 {target.display_name} — {day_title}'s Study Report ({report_date_str})",
        colour=discord.Colour.teal(),
    )
    embed.set_thumbnail(url=target.display_avatar.url)

    live = summary["live"]
    status_line = ""
    if day_offset == 0 and live:
        if live.get("subject_tag"):
            lbl = format_subject_topic(live.get("subject_tag"), live.get("topic_tag"))
            subj = f" on **{lbl}**"
        else:
            subj = ""
        status_line = f"🟢 Currently in study VC{subj} ({format_seconds(live['focus_secs'])} focused this session)\n"

    embed.description = (
        f"{status_line}"
        f"⏱️ **{day_title} Focused:** `{bar}` **{pct}%** ({format_seconds(day_focus_secs)} / {format_minutes(goal_mins)})\n"
        f"📆 **This Week:** {format_seconds(totals['week_focus_secs'])}  •  "
        f"🏆 **Total:** {format_seconds(totals['total_focus_secs'])}"
    )

    if not is_self and not is_public:
        embed.add_field(
            name="🔒 Private /plan & MCQ Scores",
            value=f"{target.display_name} has set their personal `/plan` checklist and MCQ scores to private.",
            inline=False,
        )
        return embed, True

    plan = await bot.db.get_daily_plan(guild.id, target.id, report_date_str)
    tasks = await bot.db.get_plan_tasks(plan["id"]) if plan else []
    if tasks:
        done_count = sum(1 for t in tasks if t["status"] == "done")
        todo_lines: list[str] = []
        for t in tasks[:12]:
            st = t["status"]
            icon = {"done": "✅", "in_progress": "▶️", "pending": "⬜", "deferred": "⏭️"}.get(st, "⬜")
            subj_tag = f"[{format_subject_topic(t.get('subject'), t.get('topic'))}] " if t.get("subject") else ""
            logged_m = int(t.get("logged_focus_secs", 0)) // 60
            if t["task_type"] == "qbank":
                res = await bot.db.get_mcq_result_for_task(int(t["id"]))
                if res:
                    extra = f"— **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
                elif task_is_timed(t):
                    extra = f"({format_minutes(int(t['total_mins']))})"
                else:
                    extra = f"({format_minutes(logged_m)} focused)" if logged_m > 0 else "(untimed)"
            elif task_is_timed(t):
                extra = f"({format_minutes(logged_m)}/{format_minutes(int(t['total_mins']))})" if logged_m > 0 else f"({format_minutes(int(t['total_mins']))})"
            else:
                extra = f"({format_minutes(logged_m)} focused)" if logged_m > 0 else "(untimed)"
            todo_lines.append(f"{icon} {subj_tag}**{t['title']}** {extra}")
        if len(tasks) > 12:
            todo_lines.append(f"*+ {len(tasks) - 12} more tasks*")
        embed.add_field(
            name=f"📋 /plan Checklist ({done_count}/{len(tasks)} Done)",
            value="\n".join(todo_lines),
            inline=False,
        )
    else:
        embed.add_field(
            name="📋 /plan Checklist",
            value=f"No tasks added for {day_title.lower()} yet.",
            inline=False,
        )

    d_mcq = mcq_summary["today"]
    w_mcq = mcq_summary["week"]
    if d_mcq["questions"] > 0 or w_mcq["questions"] > 0:
        embed.add_field(
            name="🎯 MCQ Scores",
            value=(
                f"• **{day_title}:** {d_mcq['correct']}/{d_mcq['questions']} (**{d_mcq['accuracy_pct']}%**)\n"
                f"• **This Week:** {w_mcq['correct']}/{w_mcq['questions']} (**{w_mcq['accuracy_pct']}%**)"
            ),
            inline=True,
        )

    if summary["subject_rows"]:
        subj_str = " • ".join(
            f"{r['subject']} ({format_seconds(int(r['focus_secs']))})"
            for r in summary["subject_rows"][:4]
        )
        embed.add_field(name="📚 Weekly Subjects", value=subj_str, inline=True)

    privacy_label = "Public (Friends can view)" if is_public else "Private (Only you)"
    embed.set_footer(text=f"Report Visibility: {privacy_label}")
    return embed, False


class ProfileReportView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild: discord.Guild,
        target: discord.Member,
        viewer: discord.Member,
        initial_tab: str = "today",
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.target = target
        self.viewer = viewer
        self.day_offset = 0
        self.tab = initial_tab if initial_tab in ("today", "stats") else "today"
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        is_self = self.target.id == self.viewer.id
        self.tab_today_btn.style = discord.ButtonStyle.primary if self.tab == "today" else discord.ButtonStyle.secondary
        self.tab_stats_btn.style = discord.ButtonStyle.primary if self.tab == "stats" else discord.ButtonStyle.secondary
        self.toggle_day.disabled = self.tab != "today"
        self.toggle_day.label = "📆 Yesterday" if self.day_offset == 0 else "📅 Today"
        self.edit_goal_btn.disabled = not is_self
        self.share_public.disabled = not is_self
        self.toggle_privacy.disabled = not is_self
        self.open_planner.disabled = not is_self

    async def _render(self, interaction: discord.Interaction) -> None:
        self._sync_buttons()
        embed, _ = await build_profile_report_embed(
            self.bot,
            self.guild,
            self.target,
            self.viewer,
            day_offset=self.day_offset,
            tab=self.tab,
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="📋 Today's Report", style=discord.ButtonStyle.primary, row=0)
    async def tab_today_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.tab = "today"
        await self._render(interaction)

    @discord.ui.button(label="📊 7-Day & Topics", style=discord.ButtonStyle.secondary, row=0)
    async def tab_stats_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.tab = "stats"
        await self._render(interaction)

    @discord.ui.button(label="📆 Yesterday", style=discord.ButtonStyle.secondary, row=0)
    async def toggle_day(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.day_offset = -1 if self.day_offset == 0 else 0
        await self._render(interaction)

    @discord.ui.button(label="🎯 Edit Goal", style=discord.ButtonStyle.secondary, row=0)
    async def edit_goal_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.target.id:
            await interaction.response.send_message("Only you can change your daily goal.", ephemeral=True)
            return
        from ui.modals import DailyGoalModal

        async def _after(submit_inter: discord.Interaction) -> None:
            self._sync_buttons()
            embed, _ = await build_profile_report_embed(
                self.bot,
                self.guild,
                self.target,
                self.viewer,
                day_offset=self.day_offset,
                tab=self.tab,
            )
            await submit_inter.response.edit_message(embed=embed, view=self)

        prefs = await self.bot.db.get_user_prefs(self.target.id)
        modal = DailyGoalModal(self.bot, _after)
        modal.goal_hours.default = f"{int(prefs.get('daily_goal_mins', 600)) / 60:g}"
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="📤 Share in Chat", style=discord.ButtonStyle.success, row=1)
    async def share_public(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.target.id:
            await interaction.response.send_message("Only the owner can share this report.", ephemeral=True)
            return
        embed, _ = await build_profile_report_embed(
            self.bot,
            self.guild,
            self.target,
            self.viewer,
            day_offset=self.day_offset,
            tab=self.tab,
        )
        embed.set_footer(text=f"Shared by {self.target.display_name} • Keep going!")
        await interaction.response.send_message(embed=embed, ephemeral=False)

    @discord.ui.button(label="🔒 Privacy", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_privacy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.target.id:
            await interaction.response.send_message("Only you can change your privacy setting.", ephemeral=True)
            return
        prefs = await self.bot.db.get_user_prefs(self.target.id)
        new_pub = 0 if int(prefs.get("profile_public", 1)) else 1
        await self.bot.db.update_user_prefs(self.target.id, profile_public=new_pub, mcq_leaderboard_public=new_pub)
        await self._render(interaction)

    @discord.ui.button(label="📋 Open /plan", style=discord.ButtonStyle.primary, row=1)
    async def open_planner(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.planner_view import open_planner_for_user
        await open_planner_for_user(self.bot, interaction)
