from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from ui.leaderboard_view import LeaderboardView, build_leaderboard_embed
from ui.profile_view import ProfileReportView, build_profile_report_embed
from ui.stats_embed import StatsView, build_stats_embed

if TYPE_CHECKING:
    from bot import StudyBot


class StatsCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot

    @app_commands.command(
        name="leaderboard",
        description="View Daily, Weekly, Total Focused Hours, and MCQ Accuracy leaderboards.",
    )
    @app_commands.describe(category="Which leaderboard category to open")
    @app_commands.guild_only()
    async def cmd_leaderboard(
        self,
        interaction: discord.Interaction,
        category: Literal["today", "week", "total", "mcq"] = "today",
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        embed, total_pages = await build_leaderboard_embed(
            self.bot, interaction.guild, interaction.user, category=category
        )
        view = LeaderboardView(self.bot, interaction.guild, interaction.user, category=category)
        view.total_pages = total_pages
        view._sync_styles()
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(
        name="profile",
        description="View your (or a friend's) daily study report, to-do list, focus hours, and MCQ scores.",
    )
    @app_commands.describe(member="Leave blank to view and optionally share your own report")
    @app_commands.guild_only()
    async def cmd_profile(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        target = member or interaction.user
        if target.bot:
            await interaction.response.send_message("Bots don't have study reports!", ephemeral=True)
            return

        embed, _ = await build_profile_report_embed(self.bot, interaction.guild, target, interaction.user)
        view = ProfileReportView(self.bot, interaction.guild, target, interaction.user)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @app_commands.command(
        name="stats",
        description="View your private study hours, 7-day breakdown, subjects, and set your daily focus goal.",
    )
    @app_commands.describe(goal_hours="Optional new daily focus goal in hours (e.g. 10)")
    @app_commands.guild_only()
    async def cmd_stats(
        self,
        interaction: discord.Interaction,
        goal_hours: app_commands.Range[float, 1.0, 18.0] | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        if goal_hours is not None:
            await self.bot.db.update_user_prefs(interaction.user.id, daily_goal_mins=int(round(goal_hours * 60)))
        embed = await build_stats_embed(self.bot, interaction.guild.id, interaction.user)
        view = StatsView(self.bot, interaction.guild.id, interaction.user)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(StatsCog(bot))
