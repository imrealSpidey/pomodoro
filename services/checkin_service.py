from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

import discord

from db.database import Database, get_study_date_str, parse_iso_utc, utc_now
from services.duration_parser import format_hhmm_12h
from services.scheduler import hhmm_to_mins

logger = logging.getLogger(__name__)

LATE_GRACE_MINS = 15


def classify_activity_window(local_dt: datetime, reset_hour: int = 4) -> str:
    """
    Classify local hour into 'night_nudge' or 'morning'/'afternoon'/'evening' check-in.
    Late night (23:00..23:59 or 00:00..reset_hour-1) triggers a sleep tip instead of 'Good Morning!'.
    """
    hour = local_dt.hour
    if hour < reset_hour or hour >= 23:
        return "night_nudge"
    if hour < 12:
        return "morning"
    if hour < 17:
        return "afternoon"
    return "evening"


class CheckInService:
    """Handles time-aware daily wake-up check-ins, late-night sleep tips, and running-late reminders."""

    def __init__(self, bot: discord.Client, db: Database):
        self.bot = bot
        self.db = db
        self.checkin_view_factory: Callable[[int, str], discord.ui.View] | None = None
        self.night_nudge_view_factory: Callable[[int, str], discord.ui.View] | None = None
        self.start_late_view_factory: Callable[[int, str], discord.ui.View] | None = None
        self.task_late_view_factory: Callable[[int, int], discord.ui.View] | None = None

    async def maybe_trigger_checkin(
        self,
        guild: discord.Guild,
        member: discord.Member,
        silent: bool = False,
        now_utc: datetime | None = None,
    ) -> bool:
        """
        Trigger once-per-day wake-up acknowledgment on first daytime activity,
        or a gentle sleep nudge if active late at night (23:00 - 03:59).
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

        # Late-night window (e.g., 11 PM - 4 AM): send a gentle sleep/plan-tomorrow nudge, NOT "Good Morning!"
        if window == "night_nudge":
            if silent or not checkin_cid:
                return False
            cal_night_key = study_date  # Groups 11 PM..3:59 AM under the same sleep night
            created_nudge = await self.db.try_create_night_nudge(guild.id, member.id, cal_night_key, now.isoformat())
            if not created_nudge:
                return False
            channel = guild.get_channel(int(checkin_cid))
            if not isinstance(channel, discord.TextChannel):
                return False

            time_str = local_dt.strftime("%I:%M %p").lstrip("0")
            embed = discord.Embed(
                title=f"🌙 Getting Late, {member.display_name} ({time_str})",
                description=(
                    f"It's **{time_str}**—getting ~7–8 hours of sleep helps lock in everything you studied.\n"
                    f"Try wrapping up soon, or tap below to queue tomorrow's agenda before bed!"
                ),
                colour=discord.Colour.dark_purple(),
            )
            embed.set_footer(text="Only sent once per late night • Tap 'Mute Check-Ins' if you study night shifts.")
            view = self.night_nudge_view_factory(member.id, study_date) if self.night_nudge_view_factory else None
            try:
                await channel.send(content=member.mention, embed=embed, view=view)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Could not send night nudge in channel %s: %s", checkin_cid, exc)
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

        greeting_title = {
            "morning": f"☀️ Good Morning, {member.display_name}!",
            "afternoon": f"🌤️ Good Afternoon, {member.display_name}!",
            "evening": f"🌆 Evening Study Check-In, {member.display_name}!",
        }[window]

        embed = discord.Embed(title=greeting_title, colour=discord.Colour.gold())
        if tasks:
            pending = [t for t in tasks if t["status"] in ("pending", "in_progress")]
            embed.description = (
                f"Checked in for **{study_date}**! You already have **{len(pending)} task(s)** lined up today.\n"
                f"When are you starting your next study block?"
            )
        else:
            embed.description = (
                f"You're checked in for **{study_date}**! "
                f"What are today's study goals, and when are you starting?"
            )
        embed.set_footer(text="Take 30 seconds to set your plan — buttons below are private to you.")

        view = self.checkin_view_factory(member.id, study_date) if self.checkin_view_factory else None
        try:
            msg = await channel.send(content=member.mention, embed=embed, view=view)
            await self.db.update_checkin(guild.id, member.id, study_date, message_id=msg.id)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Could not send check-in greeting in channel %s: %s", checkin_cid, exc)

        return True

    async def _resolve_mention(self, guild: discord.Guild, user_id: int) -> str | None:
        m = guild.get_member(user_id)
        if m is None:
            try:
                m = await guild.fetch_member(user_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                m = None
        if m is not None:
            return None if m.bot else m.mention
        return f"<@{user_id}>"

    async def _get_free_study_secs(self, guild_id: int, user_id: int, study_date: str, now: datetime) -> int:
        tracker = getattr(self.bot, "tracker", None)
        if tracker is not None:
            return await tracker.get_unallocated_focus_secs_with_live(
                guild_id, user_id, study_date=study_date, at_utc=now
            )
        return await self.db.get_unallocated_focus_secs(guild_id, user_id, study_date)

    async def run_late_reminder_tick(self) -> None:
        """Check for students running late for their planned start time or scheduled task blocks."""
        now = utc_now()
        all_gs = await self.db.list_all_guild_settings()
        for gs in all_gs:
            guild_id = int(gs["guild_id"])
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue

            checkin_cid = gs.get("checkin_channel_id")
            if not checkin_cid:
                continue
            channel = guild.get_channel(int(checkin_cid))
            if not isinstance(channel, discord.TextChannel):
                continue

            tz_name = gs["timezone"]
            reset_hour = int(gs["day_reset_hour"])
            study_date = get_study_date_str(now, tz_name=tz_name, reset_hour=reset_hour)

            # 1) Planned start-time late check
            cutoff_iso = (now - timedelta(minutes=LATE_GRACE_MINS)).isoformat()
            pending_starts = await self.db.get_pending_start_reminders(guild_id, study_date, cutoff_iso)
            for row in pending_starts:
                uid = int(row["user_id"])
                await self.db.update_checkin(guild_id, uid, study_date, start_reminder_sent=1)
                prefs = await self.db.get_user_prefs(uid)
                if not prefs.get("late_reminders_enabled", 1):
                    continue

                active = await self.db.get_active_session(guild_id, uid)
                if active is not None:
                    continue
                logs = await self.db.get_user_daily_breakdown(guild_id, uid, study_date, study_date)
                if logs and sum(int(r["focus_secs"]) for r in logs) > 0:
                    continue

                plan = await self.db.get_daily_plan(guild_id, uid, study_date)
                tasks = await self.db.get_plan_tasks(plan["id"]) if plan else []
                if any(t["status"] in ("in_progress", "done") for t in tasks):
                    continue

                mention = await self._resolve_mention(guild, uid)
                if mention is None:
                    continue

                planned_dt = parse_iso_utc(row.get("planned_start_at"))
                planned_str = f"<t:{int(planned_dt.timestamp())}:t>" if planned_dt else "earlier"
                first_task = next((t["title"] for t in tasks if t["status"] == "pending"), None)
                first_line = f"\nFirst up: **{first_task}**" if first_task else ""

                embed = discord.Embed(
                    title="⏰ Gentle Start-Time Nudge",
                    description=(
                        f"Hey {mention}, you planned to start studying around {planned_str}.{first_line}\n"
                        f"Hop into a study VC when ready, or push your start time back!"
                    ),
                    colour=discord.Colour.orange(),
                )
                view = self.start_late_view_factory(uid, study_date) if self.start_late_view_factory else None
                try:
                    await channel.send(content=mention, embed=embed, view=view)
                except (discord.Forbidden, discord.HTTPException):
                    pass

            # 2) Mid-day scheduled task lag check (checks even if studying unlinked Free Study in VC!)
            tz = ZoneInfo(tz_name)
            now_local = now.astimezone(tz)
            now_local_mins = now_local.hour * 60 + now_local.minute
            if now_local.hour < reset_hour:
                now_local_mins += 24 * 60

            pending_tasks = await self.db.get_pending_tasks_for_late_check(guild_id, study_date)
            notified_users: set[int] = set()
            for task in pending_tasks:
                uid = int(task["user_id"])
                if uid in notified_users:
                    continue
                sched_end = task.get("scheduled_end")
                if not sched_end:
                    continue
                end_mins = hhmm_to_mins(sched_end)
                if end_mins < reset_hour * 60:
                    end_mins += 24 * 60
                if now_local_mins < end_mins + LATE_GRACE_MINS:
                    continue

                active = await self.db.get_active_session(guild_id, uid)
                if active is not None and active.get("linked_task_id") and int(active["linked_task_id"]) == int(task["id"]):
                    # Student is actively working on this exact task right now — don't nag them
                    continue

                await self.db.update_plan_task(int(task["id"]), late_reminder_sent=1)
                prefs = await self.db.get_user_prefs(uid)
                if not prefs.get("late_reminders_enabled", 1):
                    continue

                mention = await self._resolve_mention(guild, uid)
                if mention is None:
                    continue

                free_secs = await self._get_free_study_secs(guild_id, uid, study_date, now)
                free_note = ""
                if free_secs >= 300:
                    free_note = (
                        f"\n♻️ You also have **`{free_secs // 60}m` of unallocated Free Study** today — "
                        f"did you study this during Free Study?"
                    )

                notified_users.add(uid)
                embed = discord.Embed(
                    title="📋 To-Do Check-In",
                    description=(
                        f"Hey {mention}, your scheduled block **{task['title']}** "
                        f"(ended around **{format_hhmm_12h(sched_end)}**) is still unmarked.{free_note}\n"
                        f"Did you finish it, want to allot Free Study time, or rebalance your remaining day?"
                    ),
                    colour=discord.Colour.blurple(),
                )
                view = (
                    self.task_late_view_factory(uid, int(task["id"]))
                    if self.task_late_view_factory
                    else None
                )
                try:
                    await channel.send(content=mention, embed=embed, view=view)
                except (discord.Forbidden, discord.HTTPException):
                    pass

            # 3) Proactive nudge when student has >= 25m unallocated Free Study and pending To-Do tasks
            plan_rows = await self.db.fetchall(
                """
                SELECT dp.user_id, dp.id AS plan_id
                FROM daily_plans dp
                WHERE dp.guild_id = ? AND dp.plan_date = ?
                  AND EXISTS (
                      SELECT 1 FROM plan_tasks pt
                      WHERE pt.plan_id = dp.id AND pt.status IN ('pending', 'in_progress')
                  )
                """,
                (guild_id, study_date),
            )
            for pr in plan_rows:
                uid = int(pr["user_id"])
                if uid in notified_users:
                    continue
                free_secs = await self._get_free_study_secs(guild_id, uid, study_date, now)
                if free_secs < 1500:  # >= 25 minutes unallocated Free Study
                    continue
                prefs = await self.db.get_user_prefs(uid)
                if not prefs.get("late_reminders_enabled", 1):
                    continue
                checkin = await self.db.get_checkin(guild_id, uid, study_date)
                if checkin and checkin.get("free_nudge_at"):
                    last_fn = parse_iso_utc(checkin["free_nudge_at"])
                    if last_fn and (now - last_fn).total_seconds() < 90 * 60:
                        continue
                mention = await self._resolve_mention(guild, uid)
                if mention is None:
                    continue

                await self.db.try_create_checkin(guild_id, uid, study_date)
                await self.db.update_checkin(guild_id, uid, study_date, free_nudge_at=now.isoformat())
                tasks_list = await self.db.get_plan_tasks(int(pr["plan_id"]))
                pending = [t for t in tasks_list if t["status"] in ("pending", "in_progress")]
                if not pending:
                    continue
                top_names = ", ".join(f"**{t['title']}**" for t in pending[:2])
                embed = discord.Embed(
                    title="♻️ Unallocated Free Study Time Check",
                    description=(
                        f"Hey {mention}! You've logged **`{free_secs // 60}m` of General / Free Study** today "
                        f"that isn't tied to a To-Do item yet.\n\n"
                        f"Pending on today's agenda: {top_names}\n"
                        f"Want to count those **{free_secs // 60}m** toward one of your tasks or mark one complete?"
                    ),
                    colour=discord.Colour.gold(),
                )
                first_tid = int(pending[0]["id"])
                view = self.task_late_view_factory(uid, first_tid) if self.task_late_view_factory else None
                try:
                    await channel.send(content=mention, embed=embed, view=view)
                except (discord.Forbidden, discord.HTTPException):
                    pass
