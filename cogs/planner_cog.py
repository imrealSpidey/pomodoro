from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from db.database import get_study_date_str
from services.duration_parser import parse_mcq_score
from services.syllabus import (
    filter_subject_choices,
    filter_topic_choices,
    format_subject_topic,
    infer_subject_from_topic,
    normalize_subject,
)
from ui.planner_view import PostMcqLoggedView, open_mcq_quick_log, open_planner_for_user

if TYPE_CHECKING:
    from bot import StudyBot

logger = logging.getLogger(__name__)


class PlannerCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.reminder_and_sleep_loop.start()
        self.checkpoint_loop.start()

    async def cog_unload(self) -> None:
        self.reminder_and_sleep_loop.cancel()
        self.checkpoint_loop.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or message.guild is None:
            return
        if isinstance(message.author, discord.Member):
            asyncio.create_task(self.bot.checkin.maybe_trigger_checkin(message.guild, message.author))

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        if interaction.user.bot:
            return
        silent = False
        if interaction.command and interaction.command.name in ("plan", "mcq"):
            silent = True
        elif interaction.data and isinstance(interaction.data, dict):
            cid = str(interaction.data.get("custom_id", ""))
            if cid.startswith("checkin:") or cid.startswith("hub:plan") or cid.startswith("hub:mcq"):
                silent = True
        asyncio.create_task(self.bot.checkin.maybe_trigger_checkin(interaction.guild, interaction.user, silent=silent))

    @tasks.loop(minutes=2)
    async def reminder_and_sleep_loop(self) -> None:
        try:
            await self.bot.checkin.run_task_reminder_tick()
            await self.bot.checkin.run_midnight_vc_sleep_sweep()
        except Exception:
            logger.exception("Error in reminder_and_sleep_loop")

    @reminder_and_sleep_loop.before_loop
    async def _before_rem_sleep(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(minutes=5)
    async def checkpoint_loop(self) -> None:
        try:
            await self.bot.tracker.checkpoint_all_live()
        except Exception:
            logger.exception("Error in checkpoint_loop")

    @checkpoint_loop.before_loop
    async def _before_cp(self) -> None:
        await self.bot.wait_until_ready()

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
        name="plan",
        description="Manage your manual daily study checklist (with optional helpers & 12:00 AM sleep guardrail).",
    )
    @app_commands.guild_only()
    async def cmd_plan(self, interaction: discord.Interaction) -> None:
        await open_planner_for_user(self.bot, interaction)

    @app_commands.command(
        name="mcq",
        description="Quickly log MCQs solved & your score per subject/topic for leaderboards.",
    )
    @app_commands.describe(
        subject="Subject (optional — opens guided picker if blank)",
        topic="Topic / Chapter (supports custom topics)",
        questions="Total questions solved (e.g. 90)",
        score="Correct answers, %, or fraction (e.g. 68, 75%, or 68/90)",
        notes="Optional test/note (e.g. Marrow GT-4)",
    )
    @app_commands.autocomplete(subject=_ac_subject, topic=_ac_topic)
    @app_commands.guild_only()
    async def cmd_mcq(
        self,
        interaction: discord.Interaction,
        subject: app_commands.Range[str, 1, 80] | None = None,
        topic: app_commands.Range[str, 1, 80] | None = None,
        questions: app_commands.Range[int, 1, 2000] | None = None,
        score: app_commands.Range[str, 1, 15] | None = None,
        notes: app_commands.Range[str, 1, 120] | None = None,
    ) -> None:
        if interaction.guild is None:
            return

        if questions is not None and score is not None:
            try:
                total_q, correct_q, pct = parse_mcq_score(score, questions)
            except ValueError as exc:
                await interaction.response.send_message(f"⚠️ {exc}", ephemeral=True)
                return

            prefs = await self.bot.db.get_user_prefs(interaction.user.id)
            clean_topic = topic.strip()[:80] if (topic and topic.strip()) else None
            if subject and subject.strip():
                canon_subj = normalize_subject(subject) or subject.strip()[:80]
            elif clean_topic:
                canon_subj = infer_subject_from_topic(clean_topic) or (
                    normalize_subject(prefs.get("last_subject")) or prefs.get("last_subject") or "General / Mixed"
                )
            else:
                canon_subj = normalize_subject(prefs.get("last_subject")) or prefs.get("last_subject") or "General / Mixed"

            if clean_topic:
                clean_topic, _ = await self.bot.db.add_or_use_custom_topic(
                    interaction.guild.id, canon_subj, clean_topic, interaction.user.id
                )

            gs = await self.bot.db.get_guild_settings(interaction.guild.id)
            study_date = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
            res = await self.bot.db.insert_mcq_result(
                guild_id=interaction.guild.id,
                user_id=interaction.user.id,
                plan_task_id=None,
                study_date=study_date,
                subject=canon_subj,
                topic=clean_topic,
                module_count=1,
                total_questions=total_q,
                correct_answers=correct_q,
                accuracy_pct=pct,
                notes=notes.strip() if notes else None,
            )
            await self.bot.db.update_user_prefs(interaction.user.id, last_subject=canon_subj, last_topic=clean_topic)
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
            view = PostMcqLoggedView(self.bot, interaction.guild.id, interaction.user.id, res, return_to_planner=False)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return

        if subject and subject.strip():
            from ui.modals import McqScoreModal

            canon_subj = normalize_subject(subject) or subject.strip()[:80]
            clean_topic = topic.strip()[:80] if (topic and topic.strip()) else None
            if clean_topic:
                clean_topic, _ = await self.bot.db.add_or_use_custom_topic(
                    interaction.guild.id, canon_subj, clean_topic, interaction.user.id
                )

            async def _after_modal(sub_inter: discord.Interaction, res: dict) -> None:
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
                v = PostMcqLoggedView(self.bot, interaction.guild.id, interaction.user.id, res, return_to_planner=False)
                await sub_inter.response.send_message(embed=embed, view=v, ephemeral=True)

            await interaction.response.send_modal(
                McqScoreModal(
                    self.bot,
                    interaction.guild.id,
                    subject=canon_subj,
                    topic=clean_topic,
                    prefill_mcqs=questions,
                    on_logged=_after_modal,
                )
            )
            return

        await open_mcq_quick_log(self.bot, interaction, return_to_planner=False)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(PlannerCog(bot))
