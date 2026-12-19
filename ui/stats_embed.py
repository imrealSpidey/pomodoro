from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date, get_week_bounds
from services.duration_parser import format_minutes, format_seconds

if TYPE_CHECKING:
    from bot import StudyBot


def make_progress_bar(current: float, target: float, width: int = 12) -> str:
    if target <= 0:
        return "░" * width
    ratio = max(0.0, min(1.0, current / target))
    filled = int(round(ratio * width))
    return "█" * filled + "░" * (width - filled)


async def build_stats_embed(bot: StudyBot, guild_id: int, member: discord.Member) -> discord.Embed:
    prefs = await bot.db.get_user_prefs(member.id)
    gs = await bot.db.get_guild_settings(guild_id)
    summary = await bot.tracker.get_user_summary(guild_id, member.id)
    totals = summary["totals"]

    today_obj = date.fromisoformat(summary["today_date"])
    week_start, week_end = summary["week_start"], summary["week_end"]
    mcq_summary = await bot.db.get_user_mcq_summary(guild_id, member.id, summary["today_date"], week_start, week_end)

    goal_mins = int(prefs.get("daily_goal_mins", 600))
    today_focus_mins = totals["today_focus_secs"] // 60
    pct = int(round((today_focus_mins / goal_mins) * 100)) if goal_mins > 0 else 0
    bar = make_progress_bar(today_focus_mins, goal_mins)

    embed = discord.Embed(
        title=f"📊 Study Stats — {member.display_name}",
        colour=discord.Colour.blurple(),
    )
    if gs.get("exam_date"):
        try:
            ex_d = date.fromisoformat(gs["exam_date"])
            days_left = (ex_d - today_obj).days
            if days_left >= 0:
                embed.description = f"📅 **{days_left} days** left for **{gs.get('exam_name', 'FMGE')}**"
        except ValueError:
            pass

    embed.add_field(
        name="🎯 Today's Focus Target",
        value=(
            f"`{bar}` **{pct}%**\n"
            f"**{format_seconds(totals['today_focus_secs'])}** / **{format_minutes(goal_mins)}** focused"
            + (f" *(+{format_seconds(totals['today_break_secs'])} break)*" if totals["today_break_secs"] else "")
        ),
        inline=False,
    )

    embed.add_field(
        name="⏱️ Cumulative Focused Time",
        value=(
            f"• **Today:** {format_seconds(totals['today_focus_secs'])}\n"
            f"• **This Week:** {format_seconds(totals['week_focus_secs'])}\n"
            f"• **All-Time:** {format_seconds(totals['total_focus_secs'])}"
        ),
        inline=True,
    )

    t_mcq = mcq_summary["today"]
    w_mcq = mcq_summary["week"]
    embed.add_field(
        name="📝 MCQ Performance",
        value=(
            f"• **Today:** {t_mcq['correct']}/{t_mcq['questions']} ({t_mcq['accuracy_pct']}%)\n"
            f"• **This Week:** {w_mcq['correct']}/{w_mcq['questions']} ({w_mcq['accuracy_pct']}%)\n"
            f"• **All-Time:** {mcq_summary['total']['questions']} MCQs"
        ),
        inline=True,
    )

    # 7-day trend
    daily_map = {r["study_date"]: int(r["focus_secs"]) for r in summary["daily_rows"]}
    monday = date.fromisoformat(week_start)
    day_lines: list[str] = []
    for i in range(7):
        d = monday + timedelta(days=i)
        if d > today_obj:
            continue
        f_secs = daily_map.get(d.isoformat(), 0)
        mini = make_progress_bar(f_secs // 60, goal_mins, width=8)
        day_label = d.strftime("%a %d")
        day_lines.append(f"`{day_label}` `{mini}` {format_seconds(f_secs) if f_secs else '0m'}")
    if day_lines:
        embed.add_field(name="📆 This Week Day-by-Day", value="\n".join(day_lines), inline=False)

    if summary["subject_rows"]:
        subj_lines = [
            f"• **{r['subject']}**: {format_seconds(int(r['focus_secs']))}"
            for r in summary["subject_rows"][:6]
        ]
        embed.add_field(name="📚 Top Subjects This Week", value="\n".join(subj_lines), inline=False)

    embed.set_footer(text=f"Timezone: {gs['timezone']} • Study day resets at {int(gs['day_reset_hour']):02d}:00")
    return embed


class StatsView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, member: discord.Member):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.member = member

    @discord.ui.button(label="🎯 Change Daily Goal", style=discord.ButtonStyle.primary)
    async def change_goal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import DailyGoalModal

        async def _refresh(submit_inter: discord.Interaction) -> None:
            embed = await build_stats_embed(self.bot, self.guild_id, self.member)
            await submit_inter.response.edit_message(embed=embed, view=self)

        await interaction.response.send_modal(DailyGoalModal(self.bot, _refresh))

    @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await build_stats_embed(self.bot, self.guild_id, self.member)
        await interaction.response.edit_message(embed=embed, view=self)
