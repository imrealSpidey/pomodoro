from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from services.syllabus import filter_subject_choices, filter_topic_choices, normalize_subject
from ui.leaderboard_view import LeaderboardView, build_leaderboard_embed
from ui.profile_view import ProfileReportView, build_profile_report_embed

if TYPE_CHECKING:
    from bot import StudyBot


class StatsCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot

    async def _ac_subject(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return [app_commands.Choice(name=s, value=s) for s in filter_subject_choices(current)]

    async def _ac_topic(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        ns = getattr(interaction, "namespace", None)
        raw_subj = getattr(ns, "subject", None) if ns else None
        gid = interaction.guild.id if interaction.guild else None
        topics = await filter_topic_choices(self.bot.db, gid, raw_subj, current)
        return [app_commands.Choice(name=t[:100], value=t) for t in topics]

    @app_commands.command(
        name="leaderboard",
        description="Compete on Focused Hours, MCQs Solved, and Accuracy % overall or per subject/topic.",
    )
    @app_commands.describe(
        category="Ranking metric (Focused Hours, MCQs Solved, or MCQ Accuracy %)",
        period="Time window (Today, This Week, or All-Time)",
        subject="Optional subject filter",
        topic="Optional topic / chapter filter (supports custom topics)",
    )
    @app_commands.autocomplete(subject=_ac_subject, topic=_ac_topic)
    @app_commands.guild_only()
    async def cmd_leaderboard(
        self,
        interaction: discord.Interaction,
        category: Literal["focus", "mcq_volume", "mcq_accuracy"] = "focus",
        period: Literal["today", "week", "total"] = "today",
        subject: app_commands.Range[str, 1, 80] | None = None,
        topic: app_commands.Range[str, 1, 80] | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        canon_subj = (normalize_subject(subject) or subject.strip()) if subject else None
        custom_rows = (
            await self.bot.db.list_custom_topics(interaction.guild.id, canon_subj, limit=25)
            if canon_subj
            else []
        )
        embed, total_pages = await build_leaderboard_embed(
            self.bot,
            interaction.guild,
            interaction.user,
            category=category,
            period=period,
            subject=canon_subj,
            topic=topic,
        )
        view = LeaderboardView(
            self.bot,
            interaction.guild,
            interaction.user,
            category=category,
            period=period,
            subject=canon_subj,
            topic=topic,
            custom_topics_for_subject=custom_rows,
        )
        view.total_pages = total_pages
        view._sync_styles()
        await interaction.response.send_message(embed=embed, view=view)

    @app_commands.command(
        name="profile",
        description="View your (or a friend's) daily report, /plan checklist, 7-day trend, topic hours & MCQ scores.",
    )
    @app_commands.describe(
        member="Leave blank to view and optionally share your own profile",
        tab="Which tab to open first (Today's Report or 7-Day & Topics)",
    )
    @app_commands.guild_only()
    async def cmd_profile(
        self,
        interaction: discord.Interaction,
        member: discord.Member | None = None,
        tab: Literal["today", "stats"] = "today",
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        target = member or interaction.user
        if target.bot:
            await interaction.response.send_message("Bots don't have study profiles!", ephemeral=True)
            return

        embed, _ = await build_profile_report_embed(
            self.bot, interaction.guild, target, interaction.user, tab=tab
        )
        view = ProfileReportView(self.bot, interaction.guild, target, interaction.user, initial_tab=tab)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(StatsCog(bot))
