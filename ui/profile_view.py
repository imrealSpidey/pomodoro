from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

import discord

from db.database import get_study_date, get_week_bounds
from services.duration_parser import format_hhmm_12h, format_minutes, format_seconds
from ui.stats_embed import make_progress_bar

if TYPE_CHECKING:
    from bot import StudyBot


async def build_profile_report_embed(
    bot: StudyBot,
    guild: discord.Guild,
    target: discord.Member,
    viewer: discord.Member,
    day_offset: int = 0,  # 0 = today, -1 = yesterday
) -> tuple[discord.Embed, bool]:
    """
    Build a shareable daily study report embed for target.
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
    day_logs = await bot.db.get_user_daily_breakdown(guild.id, target.id, report_date_str, report_date_str)
    day_focus_secs = sum(int(r["focus_secs"]) for r in day_logs)
    if day_offset == 0 and summary["live"]:
        day_focus_secs += summary["live"]["focus_secs"]

    goal_mins = int(prefs.get("daily_goal_mins", 600))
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
        subj = f" on **{live['subject_tag']}**" if live.get("subject_tag") else ""
        status_line = f"🟢 Currently in study VC{subj} ({format_seconds(live['focus_secs'])} focused this session)\n"

    embed.description = (
        f"{status_line}"
        f"⏱️ **{day_title} Focused:** `{bar}` **{pct}%** ({format_seconds(day_focus_secs)} / {format_minutes(goal_mins)})\n"
        f"📆 **This Week:** {format_seconds(totals['week_focus_secs'])}  •  "
        f"🏆 **Total:** {format_seconds(totals['total_focus_secs'])}"
    )

    if not is_self and not is_public:
        embed.add_field(
            name="🔒 Private To-Do & MCQ Scores",
            value=f"{target.display_name} has set their personal to-do list and MCQ scores to private.",
            inline=False,
        )
        return embed, True

    # To-Do Tasks for report_date_str
    plan = await bot.db.get_daily_plan(guild.id, target.id, report_date_str)
    tasks = await bot.db.get_plan_tasks(plan["id"]) if plan else []
    if tasks:
        done_count = sum(1 for t in tasks if t["status"] == "done")
        todo_lines: list[str] = []
        for t in tasks[:12]:
            st = t["status"]
            icon = {"done": "✅", "in_progress": "▶️", "pending": "⬜", "deferred": "⏭️"}.get(st, "⬜")
            time_win = ""
            if t.get("scheduled_start") and t.get("scheduled_end"):
                time_win = f"`{format_hhmm_12h(t['scheduled_start'])}` "
            extra = f"({format_minutes(int(t['total_mins']))})"
            if t["task_type"] == "qbank":
                res = await bot.db.get_mcq_result_for_task(int(t["id"]))
                if res:
                    extra = f"— **{res['correct_answers']}/{res['total_questions']} ({res['accuracy_pct']}%)**"
            todo_lines.append(f"{icon} {time_win}**{t['title']}** {extra}")
        if len(tasks) > 12:
            todo_lines.append(f"*+ {len(tasks) - 12} more tasks*")
        embed.add_field(
            name=f"📋 To-Do Checklist ({done_count}/{len(tasks)} Done)",
            value="\n".join(todo_lines),
            inline=False,
        )
    else:
        embed.add_field(
            name="📋 To-Do Checklist",
            value=f"No daily plan set for {day_title.lower()} yet.",
            inline=False,
        )

    # MCQ Performance
    mcq_summary = await bot.db.get_user_mcq_summary(guild.id, target.id, report_date_str, week_start, week_end)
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
    def __init__(self, bot: StudyBot, guild: discord.Guild, target: discord.Member, viewer: discord.Member):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.target = target
        self.viewer = viewer
        self.day_offset = 0
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        is_self = self.target.id == self.viewer.id
        self.share_public.disabled = not is_self
        self.toggle_privacy.disabled = not is_self
        self.open_planner.disabled = not is_self
        self.toggle_day.label = "📆 Yesterday" if self.day_offset == 0 else "📅 Today"

    @discord.ui.button(label="📤 Share Report in Chat", style=discord.ButtonStyle.success, row=0)
    async def share_public(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.target.id:
            await interaction.response.send_message("Only the owner can share this report.", ephemeral=True)
            return
        embed, _ = await build_profile_report_embed(
            self.bot, self.guild, self.target, self.viewer, day_offset=self.day_offset
        )
        embed.set_footer(text=f"Shared by {self.target.display_name} • Compare plans & encourage each other!")
        await interaction.response.send_message(embed=embed, ephemeral=False)

    @discord.ui.button(label="📆 Yesterday", style=discord.ButtonStyle.secondary, row=0)
    async def toggle_day(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.day_offset = -1 if self.day_offset == 0 else 0
        self._sync_buttons()
        embed, _ = await build_profile_report_embed(
            self.bot, self.guild, self.target, self.viewer, day_offset=self.day_offset
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🔒 Privacy", style=discord.ButtonStyle.secondary, row=0)
    async def toggle_privacy(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.target.id:
            await interaction.response.send_message("Only you can change your privacy setting.", ephemeral=True)
            return
        prefs = await self.bot.db.get_user_prefs(self.target.id)
        new_pub = 0 if int(prefs.get("profile_public", 1)) else 1
        await self.bot.db.update_user_prefs(self.target.id, profile_public=new_pub, mcq_leaderboard_public=new_pub)
        embed, _ = await build_profile_report_embed(
            self.bot, self.guild, self.target, self.viewer, day_offset=self.day_offset
        )
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="🗓️ Open Planner", style=discord.ButtonStyle.primary, row=0)
    async def open_planner(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.planner_view import open_planner_for_user
        await open_planner_for_user(self.bot, interaction)
