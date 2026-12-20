from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Callable

import discord

from db.database import Database, get_study_date_str, parse_iso_utc, utc_now
from services.duration_parser import format_minutes, format_seconds
from services.scheduler import task_remaining_mins
from services.study_tracker import StudyTracker

logger = logging.getLogger(__name__)

ROSTER_MIN_INTERVAL_SECS = 4


class PersonalTimerEngine:
    """Manages independent per-student Pomodoro timers and live To-Do deduction in Individual Study Halls."""

    def __init__(
        self,
        bot: discord.Client,
        db: Database,
        tracker: StudyTracker,
        auto_start_delay_secs: int = 20,
    ):
        self.bot = bot
        self.db = db
        self.tracker = tracker
        self.auto_start_delay_secs = auto_start_delay_secs

        self.roster_view_factory: Callable[[dict[str, Any]], discord.ui.View] | None = None
        self.join_prompt_view_factory: Callable[
            [int, int, list[dict[str, Any]], int], discord.ui.View
        ] | None = None
        self.phase_alert_view_factory: Callable[
            [int, int, dict[str, Any] | None, int], discord.ui.View
        ] | None = None

        self._stage_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._auto_start_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._roster_locks: dict[int, asyncio.Lock] = {}
        self._channel_cache: dict[int, discord.VoiceChannel] = {}

    def _get_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        key = (guild_id, user_id)
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    def _get_roster_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._roster_locks.get(channel_id)
        if lock is None:
            lock = self._roster_locks[channel_id] = asyncio.Lock()
        return lock

    def register_channel(self, channel: discord.VoiceChannel) -> None:
        self._channel_cache[channel.id] = channel

    async def _resolve_voice_channel(
        self,
        channel_id: int,
        guild_id: int | None = None,
    ) -> discord.VoiceChannel | None:
        ch = self.bot.get_channel(channel_id)
        if isinstance(ch, discord.VoiceChannel):
            self._channel_cache[channel_id] = ch
            return ch
        cached = self._channel_cache.get(channel_id)
        if cached is not None:
            return cached
        if guild_id is not None:
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                try:
                    fetched = await guild.fetch_channel(channel_id)
                    if isinstance(fetched, discord.VoiceChannel):
                        self._channel_cache[channel_id] = fetched
                        return fetched
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        return None

    async def _resolve_notification_target(self, room: dict[str, Any]) -> discord.abc.Messageable | None:
        guild_id = int(room["guild_id"])
        notif_id = room.get("notification_channel_id")
        if notif_id:
            ch = self.bot.get_channel(int(notif_id))
            if ch is not None:
                return ch  # type: ignore[return-value]
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                try:
                    return await guild.fetch_channel(int(notif_id))  # type: ignore[return-value]
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        return await self._resolve_voice_channel(int(room["channel_id"]), guild_id=guild_id)

    def _cancel_stage_task(self, guild_id: int, user_id: int) -> None:
        t = self._stage_tasks.pop((guild_id, user_id), None)
        if t is not None and not t.done():
            t.cancel()

    def _cancel_auto_start_task(self, guild_id: int, user_id: int) -> None:
        t = self._auto_start_tasks.pop((guild_id, user_id), None)
        if t is not None and not t.done():
            t.cancel()

    async def get_pending_todo_tasks(self, guild_id: int, user_id: int) -> list[dict[str, Any]]:
        gs = await self.db.get_guild_settings(guild_id)
        today_str = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        plan = await self.db.get_daily_plan(guild_id, user_id, today_str)
        if plan is None:
            return []
        tasks = await self.db.get_plan_tasks(int(plan["id"]))
        active = [dict(t) for t in tasks if t["status"] in ("pending", "in_progress")]
        active.sort(key=lambda t: (0 if t["status"] == "in_progress" else 1, int(t.get("sort_order", 0)), int(t["id"])))
        for t in active:
            t["remaining_mins"] = task_remaining_mins(t)
        return active

    async def ensure_active_voice_session_now(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        stage_state: str,
        linked_task_id: int | None,
        subject: str | None,
    ) -> None:
        """Promote a pending debounced join into a live session right when a user explicitly starts studying."""
        key = (guild_id, user_id)
        pending = self.tracker._pending_joins.pop(key, None)
        if pending is not None and not pending.done():
            pending.cancel()

        async with self.tracker._lock:
            existing = await self.db.get_active_session(guild_id, user_id)
            now_iso = utc_now().isoformat()
            if existing is None:
                await self.db.upsert_active_session(
                    guild_id=guild_id,
                    user_id=user_id,
                    channel_id=channel_id,
                    started_at=now_iso,
                    last_checkpoint_at=now_iso,
                    last_stage_state=stage_state,
                    focus_secs=0,
                    break_secs=0,
                    subject_tag=subject,
                    linked_task_id=linked_task_id,
                )

    def _compute_focus_block_mins(self, default_focus_mins: int, task: dict[str, Any] | None) -> int:
        if task is None:
            return max(1, int(default_focus_mins))
        rem = task_remaining_mins(task)
        if rem <= 0 or rem >= default_focus_mins:
            return max(1, int(default_focus_mins))
        return max(5, rem)

    async def handle_member_joined(self, member: discord.Member, channel: discord.VoiceChannel) -> None:
        self.register_channel(channel)
        guild_id = member.guild.id
        user_id = member.id
        channel_id = channel.id

        self._cancel_stage_task(guild_id, user_id)
        self._cancel_auto_start_task(guild_id, user_id)

        prefs = await self.db.get_user_prefs(user_id)
        focus_m = int(prefs.get("pomo_focus_mins", 50))
        short_m = int(prefs.get("pomo_short_break_mins", 10))
        long_every = int(prefs.get("pomo_long_break_every", 3))
        long_m = int(prefs.get("pomo_long_break_mins", 30))

        await self.db.upsert_personal_timer(
            guild_id=guild_id,
            user_id=user_id,
            channel_id=channel_id,
            state="idle",
            focus_mins=focus_m,
            break_mins=short_m,
            long_break_every=long_every,
            long_break_mins=long_m,
            cycle_count=0,
        )

        # Post To-Do task prompt cleanly in the notification target
        room = await self.db.get_room(channel_id)
        pending_tasks = await self.get_pending_todo_tasks(guild_id, user_id)
        if room is not None and self.join_prompt_view_factory is not None:
            target = await self._resolve_notification_target(room)
            if target is not None:
                if pending_tasks:
                    lines = []
                    for t in pending_tasks[:4]:
                        rem_str = format_minutes(int(t["remaining_mins"]))
                        done_s = int(t.get("logged_focus_secs", 0)) // 60
                        prog = f" • `{format_minutes(done_s)} done`" if done_s > 0 else ""
                        lines.append(f"• **{t['title']}** — `{rem_str} left`{prog}")
                    desc = (
                        f"Welcome to **{channel.name}**, {member.mention}!\n"
                        f"Which task from Today's To-Do are you working on? I'll run your **{focus_m}/{short_m}m** "
                        f"personal Pomodoro and deduct your focus time automatically:\n\n"
                        + "\n".join(lines)
                        + "\n\n*Tap one below (or Free Study starts automatically in 20s so your hours still count).*"
                    )
                else:
                    desc = (
                        f"Welcome to **{channel.name}**, {member.mention}!\n"
                        f"Your personal **{focus_m}/{short_m}m** Pomodoro will auto-start in 20s.\n"
                        f"Want to track a To-Do plan for today? Tap **🗓️ Open My /plan** anytime!"
                    )

                prompt_embed = discord.Embed(
                    title=f"🎯 Start Studying — {member.display_name}",
                    description=desc,
                    colour=discord.Colour.blurple(),
                )
                view = self.join_prompt_view_factory(guild_id, user_id, pending_tasks, channel_id)
                try:
                    sent = await target.send(content=member.mention, embed=prompt_embed, view=view)
                    await self.db.update_personal_timer(
                        guild_id,
                        user_id,
                        prompt_msg_id=sent.id,
                        prompt_channel_id=getattr(target, "id", None),
                    )
                except (discord.Forbidden, discord.HTTPException):
                    pass

        self._schedule_auto_free_start(guild_id, user_id, channel_id)
        await self.refresh_room_roster(channel_id, repost=False)

    def _schedule_auto_free_start(self, guild_id: int, user_id: int, channel_id: int) -> None:
        key = (guild_id, user_id)
        self._cancel_auto_start_task(guild_id, user_id)

        async def _runner() -> None:
            try:
                if self.auto_start_delay_secs > 0:
                    await asyncio.sleep(self.auto_start_delay_secs)
                ch = await self._resolve_voice_channel(channel_id, guild_id=guild_id)
                if not isinstance(ch, discord.VoiceChannel):
                    return
                member = ch.guild.get_member(user_id)
                if member is None or not member.voice or member.voice.channel is None or member.voice.channel.id != channel_id:
                    return
                pt = await self.db.get_personal_timer(guild_id, user_id)
                if pt is None or pt["state"] != "idle":
                    return
                await self.start_user_focus(guild_id, user_id, task_id=None, credit_existing=False, edit_prompt=True)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Error in personal timer auto-start for user %s", user_id)
            finally:
                if self._auto_start_tasks.get(key) is asyncio.current_task():
                    self._auto_start_tasks.pop(key, None)

        self._auto_start_tasks[key] = asyncio.create_task(_runner())

    async def handle_member_left(self, guild_id: int, user_id: int, channel_id: int) -> None:
        """Stop user's personal timer after StudyTracker has flushed final Focus/To-Do seconds."""
        self._cancel_stage_task(guild_id, user_id)
        self._cancel_auto_start_task(guild_id, user_id)
        pt = await self.db.get_personal_timer(guild_id, user_id)
        if pt is not None:
            await self._try_delete_prompt(pt)
            await self.db.delete_personal_timer(guild_id, user_id)
        await self.refresh_room_roster(channel_id, repost=False)

    async def _try_delete_prompt(self, pt: dict[str, Any]) -> None:
        msg_id = pt.get("prompt_msg_id")
        ch_id = pt.get("prompt_channel_id")
        if not msg_id or not ch_id:
            return
        ch = self.bot.get_channel(int(ch_id))
        if ch is None:
            return
        try:
            msg = await ch.fetch_message(int(msg_id))  # type: ignore[attr-defined]
            await msg.delete()
        except Exception:
            pass

    async def _update_prompt_started(
        self,
        pt: dict[str, Any],
        task: dict[str, Any] | None,
        ends_at: datetime,
    ) -> None:
        msg_id = pt.get("prompt_msg_id")
        ch_id = pt.get("prompt_channel_id")
        if not msg_id or not ch_id:
            return
        ch = self.bot.get_channel(int(ch_id))
        if ch is None:
            return
        label = f"**{task['title']}**" if task else "**Free Study**"
        embed = discord.Embed(
            title="🔴 Personal Timer Started",
            description=f"Studying {label} (`{pt['focus_mins']}/{pt['break_mins']}m`) — break <t:{int(ends_at.timestamp())}:R>.",
            colour=discord.Colour.from_rgb(239, 83, 80),
        )
        try:
            msg = await ch.fetch_message(int(msg_id))  # type: ignore[attr-defined]
            await msg.edit(content=None, embed=embed, view=None)
        except Exception:
            pass

    async def start_user_focus(
        self,
        guild_id: int,
        user_id: int,
        task_id: int | None = None,
        credit_existing: bool = False,
        edit_prompt: bool = True,
    ) -> dict[str, Any] | None:
        self._cancel_auto_start_task(guild_id, user_id)
        async with self._get_lock(guild_id, user_id):
            pt = await self.db.get_personal_timer(guild_id, user_id)
            if pt is None:
                return None

            prefs = await self.db.get_user_prefs(user_id)
            task = await self.db.get_plan_task(int(task_id)) if task_id is not None else None
            if task is not None and task["status"] == "pending":
                task = await self.db.update_plan_task(int(task["id"]), status="in_progress")

            subj = task["title"][:40] if task is not None else prefs.get("last_subject")
            prev_state = str(pt["state"])
            if prev_state in ("focus", "break"):
                await self.tracker.checkpoint_user(guild_id, user_id, prev_state, "focus")
            else:
                await self.ensure_active_voice_session_now(
                    guild_id,
                    user_id,
                    int(pt["channel_id"]),
                    "focus",
                    int(task["id"]) if task else None,
                    subj,
                )

            await self.tracker.set_subject(
                guild_id,
                user_id,
                subj,
                linked_task_id=int(task["id"]) if task else None,
                credit_existing_focus=credit_existing,
            )

            focus_mins = self._compute_focus_block_mins(int(pt["focus_mins"]), task)
            now = utc_now()
            ends_at = now + timedelta(minutes=focus_mins)
            updated = await self.db.update_personal_timer(
                guild_id,
                user_id,
                state="focus",
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
                linked_task_id=int(task["id"]) if task else None,
            )
            assert updated is not None
            self._schedule_user_stage_wait(guild_id, user_id, ends_at)

        if edit_prompt:
            await self._update_prompt_started(updated, task, ends_at)
        await self.refresh_room_roster(int(updated["channel_id"]), repost=False)
        return updated

    async def pause_user(self, guild_id: int, user_id: int) -> bool:
        async with self._get_lock(guild_id, user_id):
            pt = await self.db.get_personal_timer(guild_id, user_id)
            if pt is None or pt["state"] not in ("focus", "break"):
                return False
            now = utc_now()
            ends_at = parse_iso_utc(pt.get("stage_ends_at")) or now
            rem = max(1, int((ends_at - now).total_seconds()))
            prev_state = str(pt["state"])
            self._cancel_stage_task(guild_id, user_id)
            await self.tracker.checkpoint_user(guild_id, user_id, prev_state, "paused", at_utc=now)
            updated = await self.db.update_personal_timer(
                guild_id,
                user_id,
                state="paused",
                paused_from_state=prev_state,
                paused_remaining_secs=rem,
                stage_ends_at=None,
            )
        if updated:
            await self.refresh_room_roster(int(updated["channel_id"]), repost=False)
        return True

    async def resume_user(self, guild_id: int, user_id: int) -> bool:
        async with self._get_lock(guild_id, user_id):
            pt = await self.db.get_personal_timer(guild_id, user_id)
            if pt is None or pt["state"] != "paused":
                return False
            now = utc_now()
            target_state = str(pt.get("paused_from_state") or "focus")
            rem = int(pt.get("paused_remaining_secs") or int(pt["focus_mins"]) * 60)
            ends_at = now + timedelta(seconds=rem)
            await self.tracker.checkpoint_user(guild_id, user_id, "paused", target_state, at_utc=now)
            updated = await self.db.update_personal_timer(
                guild_id,
                user_id,
                state=target_state,
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
            )
            assert updated is not None
            self._schedule_user_stage_wait(guild_id, user_id, ends_at)
        await self.refresh_room_roster(int(updated["channel_id"]), repost=False)
        return True

    async def stop_user_to_idle(self, guild_id: int, user_id: int) -> None:
        async with self._get_lock(guild_id, user_id):
            pt = await self.db.get_personal_timer(guild_id, user_id)
            if pt is None:
                return
            now = utc_now()
            prev_state = str(pt["state"])
            self._cancel_stage_task(guild_id, user_id)
            self._cancel_auto_start_task(guild_id, user_id)
            await self.tracker.checkpoint_user(guild_id, user_id, prev_state, "idle", at_utc=now)
            updated = await self.db.update_personal_timer(
                guild_id,
                user_id,
                state="idle",
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=None,
                stage_ends_at=None,
                cycle_count=0,
            )
        if updated:
            await self.refresh_room_roster(int(updated["channel_id"]), repost=False)

    async def update_user_preset(
        self,
        guild_id: int,
        user_id: int,
        focus_mins: int,
        break_mins: int,
    ) -> dict[str, Any] | None:
        pt = await self.db.get_personal_timer(guild_id, user_id)
        if pt is None:
            return None
        updated = await self.db.update_personal_timer(
            guild_id,
            user_id,
            focus_mins=focus_mins,
            break_mins=break_mins,
        )
        if updated and updated["state"] in ("focus", "break", "paused"):
            task_id = int(updated["linked_task_id"]) if updated.get("linked_task_id") else None
            await self.start_user_focus(guild_id, user_id, task_id=task_id, credit_existing=False, edit_prompt=False)
        else:
            await self.refresh_room_roster(int(pt["channel_id"]), repost=False)
        return await self.db.get_personal_timer(guild_id, user_id)

    async def skip_user_stage(self, guild_id: int, user_id: int) -> None:
        await self._advance_user_stage(guild_id, user_id, force=True)

    def _schedule_user_stage_wait(self, guild_id: int, user_id: int, ends_at: datetime) -> None:
        key = (guild_id, user_id)
        self._cancel_stage_task(guild_id, user_id)

        async def _waiter() -> None:
            try:
                while True:
                    remaining = (ends_at - utc_now()).total_seconds()
                    if remaining <= 0:
                        await self._advance_user_stage(guild_id, user_id)
                        return
                    await asyncio.sleep(remaining)
                    if (ends_at - utc_now()).total_seconds() <= 0.5:
                        await self._advance_user_stage(guild_id, user_id)
                        return
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Error in personal stage loop for (%s, %s)", guild_id, user_id)

        self._stage_tasks[key] = asyncio.create_task(_waiter())

    async def _advance_user_stage(self, guild_id: int, user_id: int, force: bool = False) -> None:
        async with self._get_lock(guild_id, user_id):
            pt = await self.db.get_personal_timer(guild_id, user_id)
            if pt is None:
                return
            cid = int(pt["channel_id"])
            ch = await self._resolve_voice_channel(cid, guild_id=guild_id)
            if not force and isinstance(ch, discord.VoiceChannel):
                member = ch.guild.get_member(user_id)
                if member is None or not member.voice or member.voice.channel is None or member.voice.channel.id != cid:
                    await self.db.delete_personal_timer(guild_id, user_id)
                    return

            now = utc_now()
            prev_state = str(pt["state"])
            cycle_count = int(pt["cycle_count"])
            task_id = int(pt["linked_task_id"]) if pt.get("linked_task_id") else None
            task = await self.db.get_plan_task(task_id) if task_id else None
            is_long_break = False

            if prev_state == "focus" or (prev_state == "paused" and pt.get("paused_from_state") == "focus"):
                next_state = "break"
                cycle_count += 1
                long_every = int(pt.get("long_break_every", 3))
                long_mins = int(pt.get("long_break_mins", 30))
                if long_every > 0 and long_mins > 0 and (cycle_count % long_every == 0):
                    duration_mins = long_mins
                    is_long_break = True
                else:
                    duration_mins = int(pt.get("break_mins", 10))
            else:
                next_state = "focus"
                duration_mins = self._compute_focus_block_mins(int(pt.get("focus_mins", 50)), task)

            await self.tracker.checkpoint_user(guild_id, user_id, prev_state, next_state, at_utc=now)
            # Re-fetch task after checkpoint so logged_focus_secs reflects newly flushed focus seconds
            if task_id:
                task = await self.db.get_plan_task(task_id)

            ends_at = now + timedelta(minutes=duration_mins)
            updated = await self.db.update_personal_timer(
                guild_id,
                user_id,
                state=next_state,
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
                cycle_count=cycle_count,
            )
            assert updated is not None
            self._schedule_user_stage_wait(guild_id, user_id, ends_at)

        await self._send_phase_alert(guild_id, user_id, updated, prev_state, is_long_break, ends_at, task)
        await self.refresh_room_roster(cid, repost=False)

    async def _send_phase_alert(
        self,
        guild_id: int,
        user_id: int,
        pt: dict[str, Any],
        prev_state: str,
        is_long_break: bool,
        ends_at: datetime,
        task: dict[str, Any] | None,
    ) -> None:
        prefs = await self.db.get_user_prefs(user_id)
        mode = str(prefs.get("phase_alert_mode", "dm_and_chat"))
        if mode == "silent":
            return

        guild = self.bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if member is None:
            return

        state = str(pt["state"])
        if state == "break":
            title = f"🟢 {'Long ' if is_long_break else ''}Break Started — {member.display_name}"
            desc = f"Great Focus block! Rest until <t:{int(ends_at.timestamp())}:t> (<t:{int(ends_at.timestamp())}:R>)."
            colour = discord.Colour.from_rgb(76, 175, 128)
        else:
            title = f"🔴 Break Complete — Focus Time, {member.display_name}!"
            desc = f"New Focus block active until <t:{int(ends_at.timestamp())}:t> (<t:{int(ends_at.timestamp())}:R>)."
            colour = discord.Colour.from_rgb(239, 83, 80)

        if task is not None and prev_state == "focus":
            logged_m = int(task.get("logged_focus_secs", 0)) // 60
            rem_m = task_remaining_mins(task)
            if rem_m <= 0:
                desc += (
                    f"\n\n🎉 **Planned time reached for `{task['title']}`!** "
                    f"({format_minutes(logged_m)} logged)\n"
                    "Tap **✅ Mark Task Done** below, or **➕ +15m Extra** if still wrapping up."
                )
            else:
                desc += (
                    f"\n\n📌 **{task['title']}:** `{format_minutes(logged_m)} done` • "
                    f"**`{format_minutes(rem_m)} left`**"
                )

        embed = discord.Embed(title=title, description=desc, colour=colour)
        view = (
            self.phase_alert_view_factory(guild_id, user_id, task, int(pt["channel_id"]))
            if self.phase_alert_view_factory
            else None
        )

        dm_ok = False
        if mode in ("dm_and_chat", "dm"):
            try:
                await member.send(embed=embed, view=view)
                dm_ok = True
            except (discord.Forbidden, discord.HTTPException):
                dm_ok = False

        if mode in ("dm_and_chat", "chat") or (mode == "dm" and not dm_ok):
            room = await self.db.get_room(int(pt["channel_id"]))
            if room is not None:
                target = await self._resolve_notification_target(room)
                if target is not None:
                    try:
                        await target.send(content=member.mention, embed=embed, view=view)
                    except (discord.Forbidden, discord.HTTPException):
                        pass

    async def restore_all_personal_timers(self) -> None:
        now = utc_now()
        rows = await self.db.get_all_personal_timers()
        for pt in rows:
            gid = int(pt["guild_id"])
            uid = int(pt["user_id"])
            cid = int(pt["channel_id"])
            room = await self.db.get_room(cid)
            ch = await self._resolve_voice_channel(cid, guild_id=gid)
            member = ch.guild.get_member(uid) if isinstance(ch, discord.VoiceChannel) else None
            if (
                room is None
                or room.get("timer_mode", "individual") != "individual"
                or member is None
                or not member.voice
                or member.voice.channel is None
                or member.voice.channel.id != cid
            ):
                await self.db.delete_personal_timer(gid, uid)
                continue

            if pt["state"] in ("focus", "break"):
                ends_at = parse_iso_utc(pt.get("stage_ends_at"))
                if ends_at is None or ends_at <= now:
                    await self._advance_user_stage(gid, uid, force=True)
                else:
                    self._schedule_user_stage_wait(gid, uid, ends_at)

        # Also start personal timers for any humans already sitting in individual rooms cleanly
        for room in await self.db.get_all_rooms():
            if room.get("timer_mode", "individual") != "individual":
                continue
            cid = int(room["channel_id"])
            ch = await self._resolve_voice_channel(cid, guild_id=int(room["guild_id"]))
            if not isinstance(ch, discord.VoiceChannel):
                continue
            for m in ch.members:
                if m.bot:
                    continue
                if await self.db.get_personal_timer(int(room["guild_id"]), m.id) is None:
                    prefs = await self.db.get_user_prefs(m.id)
                    now_s = utc_now()
                    f_m = int(prefs.get("pomo_focus_mins", 50))
                    await self.db.upsert_personal_timer(
                        guild_id=int(room["guild_id"]),
                        user_id=m.id,
                        channel_id=cid,
                        state="focus",
                        focus_mins=f_m,
                        break_mins=int(prefs.get("pomo_short_break_mins", 10)),
                        long_break_every=int(prefs.get("pomo_long_break_every", 3)),
                        long_break_mins=int(prefs.get("pomo_long_break_mins", 30)),
                        stage_started_at=now_s.isoformat(),
                        stage_ends_at=(now_s + timedelta(minutes=f_m)).isoformat(),
                    )
                    self._schedule_user_stage_wait(int(room["guild_id"]), m.id, now_s + timedelta(minutes=f_m))
            await self.refresh_room_roster(cid, repost=False)

    async def build_roster_payload(self, room: dict[str, Any]) -> dict[str, Any]:
        cid = int(room["channel_id"])
        guild_id = int(room["guild_id"])
        ch = await self._resolve_voice_channel(cid, guild_id=guild_id)
        humans = [m for m in ch.members if not m.bot] if isinstance(ch, discord.VoiceChannel) else []
        now = utc_now()
        pt_map = {int(r["user_id"]): r for r in await self.db.get_channel_personal_timers(cid)}

        cam_line = "\n📹 **Camera-Only Room:** Keep your camera enabled while studying." if room.get("require_video") else ""
        embed = discord.Embed(
            title=f"📚 {room['room_name']} — Individual Study Hall",
            description=(
                "Everyone runs their **own Pomodoro & To-Do timer** here—join anytime without landing in someone else's break!\n"
                "All buttons below control **your personal timer** only."
                + cam_line
            ),
            colour=discord.Colour.teal() if humans else discord.Colour.blurple(),
        )

        lines: list[str] = []
        for m in humans:
            pt = pt_map.get(m.id)
            info = await self.tracker.get_live_session_info(guild_id, m.id, at_utc=now)
            state = str(pt["state"]) if pt else (info["stage"] if info else "idle")
            badge = {"focus": "🔴", "break": "🟢", "paused": "⏸️"}.get(state, "⬜")

            task_part = ""
            if pt and pt.get("linked_task_id"):
                t = await self.db.get_plan_task(int(pt["linked_task_id"]))
                if t:
                    live_extra = info["focus_secs"] if (info and state == "focus") else 0
                    # Display task name & remaining minutes safely
                    logged_total_secs = int(t.get("logged_focus_secs", 0))
                    rem_m = max(0, int(t["total_mins"]) - (logged_total_secs // 60))
                    task_part = f" • **{t['title'][:32]}** (`{format_minutes(rem_m)} left`)"
            elif info and info.get("subject_tag"):
                task_part = f" • `{info['subject_tag']}`"

            if state in ("focus", "break") and pt and pt.get("stage_ends_at"):
                ends_at = parse_iso_utc(pt["stage_ends_at"]) or now
                timer_txt = f"{state.title()} ends <t:{int(ends_at.timestamp())}:R>"
            elif state == "paused" and pt:
                timer_txt = f"Paused (`{format_seconds(int(pt.get('paused_remaining_secs') or 0))}`)"
            else:
                timer_txt = "Picking To-Do / Ready"

            cycles = int(pt.get("cycle_count", 0)) if pt else 0
            f_secs = info["focus_secs"] if info else 0
            f_str = format_seconds(f_secs) if f_secs > 0 else "just joined"
            lines.append(f"{badge} {m.mention}{task_part} — {timer_txt} *(Pomo {cycles + 1 if state == 'focus' else cycles} • {f_str})*")

        if lines:
            embed.add_field(
                name=f"Studying Now ({len(lines)})",
                value="\n".join(lines[:15]) + (f"\n*+ {len(lines) - 15} more*" if len(lines) > 15 else ""),
                inline=False,
            )
        else:
            embed.add_field(
                name="Waiting for Students",
                value="Join this voice channel to get your personal Pomodoro prompt & To-Do tracker!",
                inline=False,
            )

        embed.set_footer(text="Customize your default Focus / Short & Long Breaks anytime in /plan → ⚙️ Routine.")
        view = self.roster_view_factory(room) if self.roster_view_factory else None
        return {"embed": embed, "view": view}

    async def refresh_room_roster(self, channel_id: int, repost: bool = False) -> None:
        room = await self.db.get_room(channel_id)
        if room is None or room.get("timer_mode", "individual") != "individual":
            return
        async with self._get_roster_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None:
                return
            target = await self._resolve_notification_target(room)
            if target is None:
                return
            payload = await self.build_roster_payload(room)
            last_msg_id = room.get("last_message_id")

            if not repost and last_msg_id:
                try:
                    msg = await target.fetch_message(int(last_msg_id))  # type: ignore[attr-defined]
                    await msg.edit(content=None, embed=payload["embed"], attachments=[], view=payload["view"])
                    return
                except discord.NotFound:
                    repost = True
                except (discord.Forbidden, discord.HTTPException):
                    repost = True

            if last_msg_id:
                try:
                    old = await target.fetch_message(int(last_msg_id))  # type: ignore[attr-defined]
                    await old.delete()
                except Exception:
                    pass

            try:
                sent = await target.send(embed=payload["embed"], view=payload["view"])  # type: ignore[attr-defined]
                await self.db.update_room(channel_id, last_message_id=sent.id)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Could not send individual hall card to %s: %s", getattr(target, "id", None), exc)

    def cleanup_room_runtime(self, channel_id: int) -> None:
        self._channel_cache.pop(channel_id, None)
