from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import discord

from db.database import Database, get_study_date_str, utc_now

logger = logging.getLogger(__name__)


def night_window_end_hour(reset_hour: int = 4) -> int:
    """Ensure 12:00 AM – 3:59 AM triggers sleep reminder even if day_reset_hour == 0."""
    return int(reset_hour) if int(reset_hour) > 0 else 4


def classify_activity_window(local_dt: datetime, reset_hour: int = 4) -> str:
    """
    Classify local hour into 'night_nudge' (12:00 AM – 3:59 AM) or 'morning'/'afternoon'/'evening'.
    """
    hour = local_dt.hour
    if 0 <= hour < night_window_end_hour(reset_hour):
        return "night_nudge"
    if hour < 12:
        return "morning"
    if hour < 17:
        return "afternoon"
    return "evening"


def sleep_night_key(local_dt: datetime) -> str:
    """Consistent sleep-night date key for 12:00 AM – 3:59 AM regardless of reset_hour."""
    return (local_dt - timedelta(hours=4)).date().isoformat()


class CheckInService:
    """Handles once-daily greetings, 12:00 AM sleep reminders, and opt-in user task reminders."""

    def __init__(self, bot: discord.Client, db: Database):
        self.bot = bot
        self.db = db
        self.checkin_view_factory: Callable[[int, str], discord.ui.View] | None = None
        self.night_nudge_view_factory: Callable[[int, str], discord.ui.View] | None = None
        self.task_reminder_view_factory: Callable[[int, int, int], discord.ui.View] | None = None

    async def _resolve_user(self, guild: discord.Guild, user_id: int) -> discord.Member | discord.User | None:
        m = guild.get_member(user_id)
        if m is not None:
            return None if m.bot else m
        try:
            m = await guild.fetch_member(user_id)
            return None if m.bot else m
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
        u = self.bot.get_user(user_id)
        if u is not None:
            return None if u.bot else u
        try:
            u = await self.bot.fetch_user(user_id)
            return None if u.bot else u
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def _send_night_nudge(
        self,
        guild: discord.Guild,
        member_or_user: discord.Member | discord.User,
        study_date: str,
        local_dt: datetime,
        checkin_cid: int | None,
    ) -> bool:
        time_str = local_dt.strftime("%I:%M %p").lstrip("0")
        embed = discord.Embed(
            title=f"🌙 Past Midnight ({time_str}) — Protect Your Sleep, {member_or_user.display_name}",
            description=(
                f"It's **{time_str}**—getting ~7–8 hours of sleep locks in memory and keeps you sharp "
                f"for early-morning exam hours.\n"
                f"Wrap up your session when ready, or move any leftover Today tasks to Tomorrow in 1 click!"
            ),
            colour=discord.Colour.dark_purple(),
        )
        embed.set_footer(text="Sent at most once per night after 12:00 AM • Tap 'Mute Check-Ins' anytime.")
        view = self.night_nudge_view_factory(member_or_user.id, study_date) if self.night_nudge_view_factory else None

        channel = guild.get_channel(int(checkin_cid)) if checkin_cid else None
        if isinstance(channel, discord.TextChannel):
            try:
                await channel.send(content=member_or_user.mention, embed=embed, view=view)
                return True
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Could not send night nudge in channel %s: %s", checkin_cid, exc)
        try:
            await member_or_user.send(embed=embed, view=view)
            return True
        except (discord.Forbidden, discord.HTTPException):
            return False

    async def maybe_trigger_checkin(
        self,
        guild: discord.Guild,
        member: discord.Member,
        silent: bool = False,
        now_utc: datetime | None = None,
    ) -> bool:
        """
        Trigger once-per-day greeting on first daytime activity,
        or a gentle 12:00 AM sleep nudge if active between 12:00 AM and 3:59 AM.
        """
        if member.bot:
            return False

        prefs = await self.db.get_user_prefs(member.id)
        if prefs.get("display_name") != member.display_name:
            prefs = await self.db.update_user_prefs(member.id, display_name=member.display_name)

        gs = await self.db.get_guild_settings(guild.id)
        if not gs.get("auto_checkin_enabled", 1):
            return False

        checkin_cid = gs.get("checkin_channel_id")
        if not checkin_cid and not silent:
            return False

        if not prefs.get("auto_checkin_enabled", 1):
            return False

        now = now_utc or utc_now()
        tz = ZoneInfo(gs["timezone"])
        local_dt = now.astimezone(tz)
        reset_hour = int(gs["day_reset_hour"])
        window = classify_activity_window(local_dt, reset_hour=reset_hour)
        study_date = get_study_date_str(now, tz_name=gs["timezone"], reset_hour=reset_hour)

        if window == "night_nudge":
            if silent or not checkin_cid:
                return False
            night_key = sleep_night_key(local_dt)
            created_nudge = await self.db.try_create_night_nudge(guild.id, member.id, night_key, now.isoformat())
            if not created_nudge:
                return False
            await self._send_night_nudge(guild, member, study_date, local_dt, int(checkin_cid))
            return True

        created = await self.db.try_create_checkin(guild.id, member.id, study_date, now.isoformat())
        if not created:
            return False

        if silent or not checkin_cid:
            return True

        channel = guild.get_channel(int(checkin_cid))
        if not isinstance(channel, discord.TextChannel):
            return True

        existing_plan = await self.db.get_daily_plan(guild.id, member.id, study_date)
        tasks = await self.db.get_plan_tasks(existing_plan["id"]) if existing_plan else []
        pending = [t for t in tasks if t["status"] in ("pending", "in_progress")]

        greeting_title = {
            "morning": f"☀️ Good Morning, {member.display_name}!",
            "afternoon": f"🌤️ Good Afternoon, {member.display_name}!",
            "evening": f"🌆 Good Evening, {member.display_name}!",
        }[window]

        embed = discord.Embed(title=greeting_title, colour=discord.Colour.gold())
        if pending:
            embed.description = (
                f"Checked in for **{study_date}**! You have **{len(pending)} pending task(s)** on today's `/plan`.\n"
                f"Hop into a Study Hall VC whenever you're ready!"
            )
        else:
            embed.description = (
                f"You're checked in for **{study_date}**! Ready for a focused study session?\n"
                f"Tap below to open your `/plan` checklist or quick-log MCQs."
            )
        embed.set_footer(text="Sent once per day • Zero spam — tap Mute Check-Ins anytime.")

        view = self.checkin_view_factory(member.id, study_date) if self.checkin_view_factory else None
        try:
            msg = await channel.send(content=member.mention, embed=embed, view=view)
            await self.db.update_checkin(guild.id, member.id, study_date, message_id=msg.id)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Could not send check-in greeting in channel %s: %s", checkin_cid, exc)

        return True

    async def run_midnight_vc_sleep_sweep(self, now_utc: datetime | None = None) -> int:
        """Send at most one 12:00 AM sleep nudge to students actively sitting in Study Hall VCs past midnight."""
        now = now_utc or utc_now()
        sent_count = 0
        all_gs = await self.db.list_all_guild_settings()
        for gs in all_gs:
            if not gs.get("auto_checkin_enabled", 1):
                continue
            guild_id = int(gs["guild_id"])
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue

            tz_name = gs["timezone"]
            reset_hour = int(gs["day_reset_hour"])
            local_dt = now.astimezone(ZoneInfo(tz_name))
            if classify_activity_window(local_dt, reset_hour=reset_hour) != "night_nudge":
                continue

            study_date = get_study_date_str(now, tz_name=tz_name, reset_hour=reset_hour)
            night_key = sleep_night_key(local_dt)
            checkin_cid = gs.get("checkin_channel_id")

            sessions = await self.db.fetchall(
                "SELECT DISTINCT user_id FROM active_voice_sessions WHERE guild_id = ?",
                (guild_id,),
            )
            for row in sessions:
                uid = int(row["user_id"])
                prefs = await self.db.get_user_prefs(uid)
                if not prefs.get("auto_checkin_enabled", 1):
                    continue
                created = await self.db.try_create_night_nudge(guild_id, uid, night_key, now.isoformat())
                if not created:
                    continue
                target_user = await self._resolve_user(guild, uid)
                if target_user is None:
                    continue
                ok = await self._send_night_nudge(guild, target_user, study_date, local_dt, checkin_cid)
                if ok:
                    sent_count += 1
        return sent_count

    async def run_task_reminder_tick(self, now_utc: datetime | None = None) -> int:
        """
        Send private DMs ONLY for tasks where the student opted into task reminders
        AND manually set a reminder time themselves (`user_reminder_at`).
        """
        now = now_utc or utc_now()
        sent_count = 0
        all_gs = await self.db.list_all_guild_settings()
        for gs in all_gs:
            guild_id = int(gs["guild_id"])
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue

            due_tasks = await self.db.get_pending_user_task_reminders(guild_id, now.isoformat())
            for task in due_tasks:
                uid = int(task["user_id"])
                task_id = int(task["id"])

                # Mark sent up front so reminders fire strictly once
                await self.db.update_plan_task(task_id, reminder_sent=1)

                active = await self.db.get_active_session(guild_id, uid)
                if active is not None and active.get("linked_task_id") and int(active["linked_task_id"]) == task_id:
                    # Already studying this exact task in VC — don't interrupt!
                    continue

                user_obj = await self._resolve_user(guild, uid)
                if user_obj is None:
                    continue

                subj_line = task.get("subject") or "Study Task"
                if task.get("topic"):
                    subj_line += f" · {task['topic']}"

                embed = discord.Embed(
                    title=f"⏰ Task Reminder — {task['title']}",
                    description=(
                        f"You asked me to remind you about **{task['title']}** (`{subj_line}`).\n"
                        f"Mark it done if finished, or snooze `+30m` if you're getting to it shortly."
                    ),
                    colour=discord.Colour.blurple(),
                )
                embed.set_footer(text=f"From {guild.name} • Opt-in personal reminder")
                view = (
                    self.task_reminder_view_factory(guild_id, uid, task_id)
                    if self.task_reminder_view_factory
                    else None
                )
                try:
                    await user_obj.send(embed=embed, view=view)
                    sent_count += 1
                except (discord.Forbidden, discord.HTTPException):
                    pass
        return sent_count
