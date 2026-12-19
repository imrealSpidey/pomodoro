from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from db.database import get_study_date_str, utc_now
from services.duration_parser import format_seconds
from ui.planner_view import open_planner_for_user

if TYPE_CHECKING:
    from bot import StudyBot

logger = logging.getLogger(__name__)


class PlannerCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot
        self._sent_dm_keys: set[tuple[int, int, str, str]] = set()

    async def cog_load(self) -> None:
        self.late_reminder_loop.start()
        self.checkpoint_loop.start()
        self.dm_nudge_loop.start()

    async def cog_unload(self) -> None:
        self.late_reminder_loop.cancel()
        self.checkpoint_loop.cancel()
        self.dm_nudge_loop.cancel()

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
        # If user is already clicking a check-in button or /plan, mark silently to avoid double greeting
        silent = False
        if interaction.command and interaction.command.name == "plan":
            silent = True
        elif interaction.data and isinstance(interaction.data, dict):
            cid = str(interaction.data.get("custom_id", ""))
            if cid.startswith("checkin:") or cid.startswith("hub:plan"):
                silent = True
        asyncio.create_task(self.bot.checkin.maybe_trigger_checkin(interaction.guild, interaction.user, silent=silent))

    @tasks.loop(minutes=2)
    async def late_reminder_loop(self) -> None:
        try:
            await self.bot.checkin.run_late_reminder_tick()
        except Exception:
            logger.exception("Error in late_reminder_loop")

    @late_reminder_loop.before_loop
    async def _before_late(self) -> None:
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

    @tasks.loop(minutes=5)
    async def dm_nudge_loop(self) -> None:
        """Optional opt-in Morning (06:00) and Evening Wind-Down (21:30) DM nudges."""
        try:
            now = utc_now()
            all_gs = await self.bot.db.list_all_guild_settings()
            for gs in all_gs:
                guild_id = int(gs["guild_id"])
                guild = self.bot.get_guild(guild_id)
                if guild is None:
                    continue
                tz = ZoneInfo(gs["timezone"])
                now_local = now.astimezone(tz)
                study_date = get_study_date_str(now, tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))

                is_morning_window = now_local.hour == 6 and 0 <= now_local.minute < 10
                is_winddown_window = now_local.hour == 21 and 30 <= now_local.minute < 40
                if not (is_morning_window or is_winddown_window):
                    continue

                if is_morning_window:
                    users = await self.bot.db.fetchall(
                        "SELECT user_id FROM user_preferences WHERE morning_dm_enabled = 1"
                    )
                    for row in users:
                        uid = int(row["user_id"])
                        key = (guild_id, uid, study_date, "morning")
                        if key in self._sent_dm_keys:
                            continue
                        member = guild.get_member(uid)
                        if member is None or member.bot:
                            continue
                        self._sent_dm_keys.add(key)
                        plan = await self.bot.db.get_daily_plan(guild_id, uid, study_date)
                        tasks_list = await self.bot.db.get_plan_tasks(int(plan["id"])) if plan else []
                        pending_cnt = sum(1 for t in tasks_list if t["status"] in ("pending", "in_progress"))
                        msg = (
                            f"☀️ **Good morning {member.display_name}!** Ready for a strong study day in **{guild.name}**?\n"
                            + (
                                f"You already have **{pending_cnt} task(s)** lined up for `{study_date}`."
                                if pending_cnt
                                else f"Run `/plan` in the server to set today's agenda!"
                            )
                        )
                        try:
                            await member.send(msg)
                        except (discord.Forbidden, discord.HTTPException):
                            pass

                if is_winddown_window:
                    users = await self.bot.db.fetchall(
                        "SELECT user_id FROM user_preferences WHERE winddown_dm_enabled = 1"
                    )
                    for row in users:
                        uid = int(row["user_id"])
                        key = (guild_id, uid, study_date, "winddown")
                        if key in self._sent_dm_keys:
                            continue
                        member = guild.get_member(uid)
                        if member is None or member.bot:
                            continue
                        self._sent_dm_keys.add(key)
                        summary = await self.bot.tracker.get_user_summary(guild_id, uid)
                        focus_str = format_seconds(summary["totals"]["today_focus_secs"])
                        plan = await self.bot.db.get_daily_plan(guild_id, uid, study_date)
                        tasks_list = await self.bot.db.get_plan_tasks(int(plan["id"])) if plan else []
                        done_cnt = sum(1 for t in tasks_list if t["status"] == "done")
                        pending_cnt = sum(1 for t in tasks_list if t["status"] in ("pending", "in_progress"))
                        msg = (
                            f"🌙 **Evening Wind-Down Recap ({study_date})**\n"
                            f"• **Focused Today:** {focus_str}\n"
                            f"• **To-Do Tasks Done:** {done_cnt}/{len(tasks_list)}\n"
                            + (
                                f"You still have **{pending_cnt} task(s)** left—if you're tired, open `/plan` and move leftovers to tomorrow so you can get a full 8h sleep!"
                                if pending_cnt
                                else "Great discipline today—wrap up cleanly and rest well!"
                            )
                        )
                        try:
                            await member.send(msg)
                        except (discord.Forbidden, discord.HTTPException):
                            pass
        except Exception:
            logger.exception("Error in dm_nudge_loop")

    @dm_nudge_loop.before_loop
    async def _before_dm(self) -> None:
        await self.bot.wait_until_ready()

    @app_commands.command(
        name="plan",
        description="Build your daily FMG study schedule (Video + Notes, QBank, Revision) and interactive To-Do list.",
    )
    @app_commands.guild_only()
    async def cmd_plan(self, interaction: discord.Interaction) -> None:
        await open_planner_for_user(self.bot, interaction)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(PlannerCog(bot))
