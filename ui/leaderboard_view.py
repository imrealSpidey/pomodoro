from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from db.database import get_study_date, get_week_bounds
from services.duration_parser import format_seconds

if TYPE_CHECKING:
    from bot import StudyBot

PAGE_SIZE = 10


async def build_leaderboard_embed(
    bot: StudyBot,
    guild: discord.Guild,
    viewer: discord.Member,
    category: str = "today",  # 'today' | 'week' | 'total' | 'mcq'
    mcq_period: str = "week",  # 'today' | 'week' | 'total'
    page: int = 0,
) -> tuple[discord.Embed, int]:
    gs = await bot.db.get_guild_settings(guild.id)
    today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    today_str = today_obj.isoformat()
    week_start, week_end = get_week_bounds(today_obj)

    if category == "mcq":
        if mcq_period == "today":
            rows = await bot.db.get_mcq_leaderboard(guild.id, today_str, today_str)
            subtitle = f"Today ({today_str})"
        elif mcq_period == "week":
            rows = await bot.db.get_mcq_leaderboard(guild.id, week_start, week_end)
            subtitle = f"This Week ({week_start} → {week_end})"
        else:
            rows = await bot.db.get_mcq_leaderboard(guild.id)
            subtitle = "All-Time"

        total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        embed = discord.Embed(
            title=f"🎯 MCQ Accuracy & Volume Leaderboard — {subtitle}",
            colour=discord.Colour.green(),
        )
        if not chunk:
            embed.description = (
                "No MCQ results logged yet for this period.\n"
                "Tick off a QBank task in `/plan` and tap **📊 Log My Score** to join!"
            )
        else:
            lines: list[str] = []
            for idx, r in enumerate(chunk, start=page * PAGE_SIZE + 1):
                uid = int(r["user_id"])
                member = guild.get_member(uid)
                name = member.display_name if member else (r.get("display_name") or f"Student {uid}")
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx}`")
                lines.append(
                    f"{medal} **{name}** — **{r['accuracy_pct']}%** "
                    f"({r['correct_answers']}/{r['total_questions']} MCQs)"
                )
            embed.description = "\n".join(lines)

        viewer_rank = next((i for i, r in enumerate(rows, start=1) if int(r["user_id"]) == viewer.id), None)
        if viewer_rank is not None:
            vr = rows[viewer_rank - 1]
            footer_rank = f"Your Rank: #{viewer_rank} • {vr['accuracy_pct']}% ({vr['correct_answers']}/{vr['total_questions']} MCQs)"
        else:
            footer_rank = "You haven't logged public MCQ scores for this period yet."
        embed.set_footer(text=f"{footer_rank}  |  Page {page + 1}/{total_pages}")
        return embed, total_pages

    # Focus-hours categories: 'today', 'week', 'total'
    rows = await bot.tracker.get_focus_leaderboard_with_live(guild.id, category)
    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    titles = {
        "today": f"📅 Today Focused Hours Leaderboard ({today_str})",
        "week": f"📆 Weekly Focused Hours Leaderboard ({week_start} → {week_end})",
        "total": "🏆 Total All-Time Focused Hours Leaderboard",
    }
    embed = discord.Embed(
        title=titles.get(category, "🏆 Focus Leaderboard"),
        colour=discord.Colour.gold() if category == "total" else discord.Colour.blurple(),
    )

    if not chunk:
        embed.description = "No focused hours logged yet for this category. Hop into a study VC to get started!"
    else:
        live_map = await bot.tracker.get_live_focus_by_user(guild.id)
        lines = []
        for idx, r in enumerate(chunk, start=page * PAGE_SIZE + 1):
            uid = int(r["user_id"])
            member = guild.get_member(uid)
            name = member.display_name if member else (r.get("display_name") or f"Student {uid}")
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx}`")
            live_dot = ""
            if uid in live_map:
                info = await bot.tracker.get_live_session_info(guild.id, uid)
                if info and info["stage"] == "focus":
                    subj = f" ({info['subject_tag']})" if info.get("subject_tag") else ""
                    live_dot = f" 🟢{subj}"
            lines.append(f"{medal} **{name}** — **{format_seconds(int(r['focus_secs']))}**{live_dot}")
        embed.description = "\n".join(lines)

    viewer_rank = next((i for i, r in enumerate(rows, start=1) if int(r["user_id"]) == viewer.id), None)
    if viewer_rank is not None:
        v_secs = int(rows[viewer_rank - 1]["focus_secs"])
        footer_rank = f"Your Rank: #{viewer_rank} • {format_seconds(v_secs)} focused"
    else:
        footer_rank = "Your Rank: Unranked (0m focused yet)"
    embed.set_footer(text=f"{footer_rank}  |  Page {page + 1}/{total_pages} • Counts strict Focus time only")
    return embed, total_pages


class LeaderboardView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild: discord.Guild,
        viewer: discord.Member,
        category: str = "today",
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.viewer = viewer
        self.category = category
        self.mcq_period = "week"
        self.page = 0
        self.total_pages = 1
        self._sync_styles()

    def _sync_styles(self) -> None:
        self.btn_today.style = discord.ButtonStyle.primary if self.category == "today" else discord.ButtonStyle.secondary
        self.btn_week.style = discord.ButtonStyle.primary if self.category == "week" else discord.ButtonStyle.secondary
        self.btn_total.style = discord.ButtonStyle.primary if self.category == "total" else discord.ButtonStyle.secondary
        self.btn_mcq.style = discord.ButtonStyle.success if self.category == "mcq" else discord.ButtonStyle.secondary
        self.btn_mcq_period.disabled = self.category != "mcq"
        self.btn_mcq_period.label = f"Period: {self.mcq_period.title()}"
        self.btn_prev.disabled = self.page <= 0
        self.btn_next.disabled = self.page >= self.total_pages - 1

    async def render_and_edit(self, interaction: discord.Interaction) -> None:
        embed, total_pages = await build_leaderboard_embed(
            self.bot,
            self.guild,
            self.viewer,
            category=self.category,
            mcq_period=self.mcq_period,
            page=self.page,
        )
        self.total_pages = total_pages
        self._sync_styles()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="📅 Today Focused", row=0)
    async def btn_today(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.category = "today"
        self.page = 0
        await self.render_and_edit(interaction)

    @discord.ui.button(label="📆 Weekly Focused", row=0)
    async def btn_week(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.category = "week"
        self.page = 0
        await self.render_and_edit(interaction)

    @discord.ui.button(label="🏆 Total Focused", row=0)
    async def btn_total(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.category = "total"
        self.page = 0
        await self.render_and_edit(interaction)

    @discord.ui.button(label="🎯 MCQ Accuracy", row=0)
    async def btn_mcq(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.category = "mcq"
        self.page = 0
        await self.render_and_edit(interaction)

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary, row=1)
    async def btn_prev(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        await self.render_and_edit(interaction)

    @discord.ui.button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=1)
    async def btn_refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.render_and_edit(interaction)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary, row=1)
    async def btn_next(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page += 1
        await self.render_and_edit(interaction)

    @discord.ui.button(label="Period: Week", style=discord.ButtonStyle.secondary, row=1)
    async def btn_mcq_period(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        order = ["today", "week", "total"]
        self.mcq_period = order[(order.index(self.mcq_period) + 1) % len(order)]
        self.page = 0
        await self.render_and_edit(interaction)
