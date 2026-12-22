from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timedelta
from typing import Any, Callable

import discord

from db.database import Database, get_study_date_str, parse_iso_utc, utc_now
from services.card_renderer import render_timer_card
from services.duration_parser import format_minutes, format_seconds
from services.scheduler import task_is_timed, task_remaining_mins
from services.study_tracker import StudyTracker
from services.syllabus import format_subject_topic, normalize_subject

logger = logging.getLogger(__name__)

ROSTER_MIN_INTERVAL_SECS = 4
PERSONAL_CARD_TICK_SECS = 20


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
        self.personal_clock_view_factory: Callable[
            [int, int, dict[str, Any], dict[str, Any] | None], discord.ui.View
        ] | None = None
        self.free_summary_view_factory: Callable[[int, int, int], discord.ui.View] | None = None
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
                ch_g = guild.get_channel(channel_id)
                if isinstance(ch_g, discord.VoiceChannel):
                    self._channel_cache[channel_id] = ch_g
                    return ch_g
                try:
                    fetched = await guild.fetch_channel(channel_id)
                    if isinstance(fetched, discord.VoiceChannel):
                        self._channel_cache[channel_id] = fetched
                        return fetched
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        return None

    async def _resolve_message_channel(
        self,
        channel_id: int,
        guild_id: int | None = None,
    ) -> discord.abc.Messageable | None:
        ch = self.bot.get_channel(channel_id)
        if ch is not None:
            return ch  # type: ignore[return-value]
        cached = self._channel_cache.get(channel_id)
        if cached is not None:
            return cached
        if guild_id is not None:
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                ch_g = guild.get_channel(channel_id)
                if ch_g is not None:
                    return ch_g  # type: ignore[return-value]
                try:
                    return await guild.fetch_channel(channel_id)  # type: ignore[return-value]
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    pass
        return None

    def _is_user_in_vc(self, channel: discord.VoiceChannel, user_id: int) -> bool:
        """Reliable VC membership check even when privileged Guild Members intent is disabled."""
        if any(m.id == user_id for m in channel.members):
            return True
        vs_map = getattr(channel, "voice_states", None)
        if isinstance(vs_map, dict) and user_id in vs_map:
            return True
        m = channel.guild.get_member(user_id)
        return bool(m and m.voice and m.voice.channel and m.voice.channel.id == channel.id)

    async def _resolve_member(
        self,
        guild_id: int,
        user_id: int,
        channel: discord.VoiceChannel | None = None,
    ) -> discord.Member | None:
        if channel is not None:
            for m in channel.members:
                if m.id == user_id:
                    return m
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return None
        m = guild.get_member(user_id)
        if m is not None:
            return m
        try:
            return await guild.fetch_member(user_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None

    async def _resolve_notification_target(self, room: dict[str, Any]) -> discord.abc.Messageable | None:
        guild_id = int(room["guild_id"])
        notif_id = room.get("notification_channel_id")
        if notif_id:
            ch = await self._resolve_message_channel(int(notif_id), guild_id=guild_id)
            if ch is not None:
                return ch
        return await self._resolve_voice_channel(int(room["channel_id"]), guild_id=guild_id)

    def _cancel_stage_task(self, guild_id: int, user_id: int) -> None:
        t = self._stage_tasks.pop((guild_id, user_id), None)
        if t is not None and not t.done() and t is not asyncio.current_task():
            t.cancel()

    def _cancel_auto_start_task(self, guild_id: int, user_id: int) -> None:
        t = self._auto_start_tasks.pop((guild_id, user_id), None)
        if t is not None and not t.done() and t is not asyncio.current_task():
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
            t["is_timed"] = task_is_timed(t)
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
        topic: str | None = None,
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
                    topic_tag=topic,
                    linked_task_id=linked_task_id,
                )

    def _compute_focus_block_mins(self, default_focus_mins: int, task: dict[str, Any] | None) -> int:
        if task is None or not task_is_timed(task):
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

        # Save display_name cleanly for card rendering even if gateway cache expires
        if prefs.get("display_name") != member.display_name:
            await self.db.update_user_prefs(user_id, display_name=member.display_name)

        # Post To-Do task prompt cleanly in the notification target
        room = await self.db.get_room(channel_id)
        pending_tasks = await self.get_pending_todo_tasks(guild_id, user_id)
        auto_at = utc_now() + timedelta(seconds=self.auto_start_delay_secs)
        if room is not None and self.join_prompt_view_factory is not None:
            target = await self._resolve_notification_target(room)
            if target is not None:
                if pending_tasks:
                    lines = []
                    for t in pending_tasks[:4]:
                        done_s = int(t.get("logged_focus_secs") or 0) // 60
                        if task_is_timed(t):
                            rem_str = format_minutes(int(t["remaining_mins"]))
                            prog = f" • `{format_minutes(done_s)} done`" if done_s > 0 else ""
                            lines.append(f"• **{t['title']}** — `{rem_str} left`{prog}")
                        else:
                            prog = f" — `{format_minutes(done_s)} focused`" if done_s > 0 else " — `untimed`"
                            lines.append(f"• **{t['title']}**{prog}")
                    desc = (
                        f"Welcome to **{channel.name}**, {member.mention}!\n"
                        f"Pick which task from Today's `/plan` you're working on—I'll run your **{focus_m}/{short_m}m** "
                        f"personal Pomodoro clock and credit your focus time automatically:\n\n"
                        + "\n".join(lines)
                        + f"\n\n*Tap one below — or **Free Study** starts automatically <t:{int(auto_at.timestamp())}:R>.*"
                    )
                else:
                    desc = (
                        f"Welcome to **{channel.name}**, {member.mention}!\n"
                        f"Your personal **{focus_m}/{short_m}m** Pomodoro clock starts automatically <t:{int(auto_at.timestamp())}:R>.\n"
                        f"Want to track a To-Do plan for today? Tap **📋 Open My /plan** anytime!"
                    )

                prompt_embed = discord.Embed(
                    title=f"🎯 Start Studying — {member.display_name}",
                    description=desc,
                    colour=discord.Colour.blurple(),
                )
                view = self.join_prompt_view_factory(guild_id, user_id, pending_tasks, channel_id)
                sent = None
                try:
                    sent = await target.send(content=member.mention, embed=prompt_embed, view=view)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    logger.warning(
                        "Failed sending join prompt for user %s to channel %s (%s); trying fallback target",
                        user_id,
                        getattr(target, "id", None),
                        exc,
                    )
                    fb = await self._resolve_fallback_target(guild_id, user_id, primary_id=getattr(target, "id", None))
                    if fb is not None:
                        try:
                            sent = await fb.send(content=member.mention, embed=prompt_embed, view=view)
                            target = fb
                        except (discord.Forbidden, discord.HTTPException) as fb_exc:
                            logger.warning("Fallback join prompt also failed for user %s: %s", user_id, fb_exc)

                if sent is not None:
                    ch_resolved_id = getattr(target, "id", None) or getattr(getattr(sent, "channel", None), "id", None)
                    await self.db.update_personal_timer(
                        guild_id,
                        user_id,
                        prompt_msg_id=sent.id,
                        prompt_channel_id=ch_resolved_id,
                    )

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
                if not self._is_user_in_vc(ch, user_id):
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
            await self._finalize_left_clock_card(guild_id, user_id, pt)
            await self.db.delete_personal_timer(guild_id, user_id)
        await self.refresh_room_roster(channel_id, repost=False)

    async def _finalize_left_clock_card(self, guild_id: int, user_id: int, pt: dict[str, Any]) -> None:
        msg_id = pt.get("prompt_msg_id")
        ch_id = pt.get("prompt_channel_id")
        if not msg_id or not ch_id:
            return
        ch = await self._resolve_message_channel(int(ch_id), guild_id=guild_id)
        if ch is None:
            return
        try:
            msg = await ch.fetch_message(int(msg_id))  # type: ignore[attr-defined]
        except Exception:
            return

        prefs = await self.db.get_user_prefs(user_id)
        name = prefs.get("display_name") or f"<@{user_id}>"
        free_secs = await self.tracker.get_unallocated_focus_secs_with_live(guild_id, user_id)
        pending = await self.get_pending_todo_tasks(guild_id, user_id)

        if free_secs >= 300 and pending and self.free_summary_view_factory is not None:
            free_m = free_secs // 60
            embed = discord.Embed(
                title=f"👋 Session Saved — {name}",
                description=(
                    f"Great work! You have **`{format_minutes(free_m)}` of General / Free Study** today "
                    f"that isn't assigned to your To-Do list yet.\n"
                    f"Want to allocate those **{format_minutes(free_m)}** to one of your pending tasks?"
                ),
                colour=discord.Colour.gold(),
            )
            view = self.free_summary_view_factory(guild_id, user_id, int(pt["channel_id"]))
            try:
                await msg.edit(content=f"<@{user_id}>", embed=embed, attachments=[], view=view)
                return
            except Exception:
                pass

        try:
            await msg.delete()
        except Exception:
            pass

    async def build_personal_clock_payload(
        self,
        guild_id: int,
        user_id: int,
        pt: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if pt is None:
            pt = await self.db.get_personal_timer(guild_id, user_id)
        if pt is None:
            return None

        cid = int(pt["channel_id"])
        room = await self.db.get_room(cid)
        ch = await self._resolve_voice_channel(cid, guild_id=guild_id)
        member = await self._resolve_member(guild_id, user_id, channel=ch)
        prefs = await self.db.get_user_prefs(user_id)
        display_name = (member.display_name if member else None) or prefs.get("display_name") or f"Student {user_id}"

        now = utc_now()
        state = str(pt["state"])
        pattern = f"{pt['focus_mins']}/{pt['break_mins']}"
        task_id = int(pt["linked_task_id"]) if pt.get("linked_task_id") else None
        task = await self.db.get_plan_task(task_id) if task_id else None

        ends_at = parse_iso_utc(pt.get("stage_ends_at")) or now
        if state == "focus":
            started_at = parse_iso_utc(pt.get("stage_started_at"))
            if started_at and ends_at > started_at:
                total_stage_secs = max(60, int((ends_at - started_at).total_seconds()))
            else:
                total_stage_secs = int(pt["focus_mins"]) * 60
            remaining_secs = max(0, int((ends_at - now).total_seconds()))
            colour = discord.Colour.from_rgb(239, 83, 80)
            title = f"🔴 FOCUS — {display_name} ({pattern})"
            desc = f"Stay locked in! **Break starts <t:{int(ends_at.timestamp())}:R>** (at <t:{int(ends_at.timestamp())}:t>)."
        elif state == "break":
            started_at = parse_iso_utc(pt.get("stage_started_at"))
            if started_at and ends_at > started_at:
                total_stage_secs = max(60, int((ends_at - started_at).total_seconds()))
            else:
                total_stage_secs = int(pt["break_mins"]) * 60
            remaining_secs = max(0, int((ends_at - now).total_seconds()))
            colour = discord.Colour.from_rgb(76, 175, 128)
            title = f"🟢 BREAK — {display_name} ({pattern})"
            desc = f"Rest your eyes! **Next Focus starts <t:{int(ends_at.timestamp())}:R>** (at <t:{int(ends_at.timestamp())}:t>)."
        elif state == "paused":
            from_state = str(pt.get("paused_from_state") or "focus")
            total_stage_secs = int(pt["focus_mins"] if from_state == "focus" else pt["break_mins"]) * 60
            remaining_secs = int(pt.get("paused_remaining_secs") or total_stage_secs)
            colour = discord.Colour.orange()
            title = f"⏸️ PAUSED — {display_name} ({pattern})"
            desc = f"Your personal timer is paused with **{format_seconds(remaining_secs)}** left."
        else:
            total_stage_secs = int(pt["focus_mins"]) * 60
            remaining_secs = total_stage_secs
            colour = discord.Colour.blurple()
            title = f"📚 READY — {display_name} ({pattern})"
            desc = "Tap **▶ Start** or link a To-Do task below to start your personal Pomodoro."

        info = await self.tracker.get_live_session_info(guild_id, user_id, at_utc=now)
        sess_focus = int(info["focus_secs"]) if info else 0
        if task is not None:
            logged_mins = int(task.get("logged_focus_secs", 0)) // 60
            if task_is_timed(task):
                rem_m = task_remaining_mins(task)
                task_line = (
                    f"\n📌 **Linked Task:** {task['title']} (`{format_minutes(logged_mins)} done` • **`{format_minutes(rem_m)} left`**)"
                )
                card_subj = f"{task['title'][:22]} ({format_minutes(rem_m)} left)"
            else:
                task_line = (
                    f"\n📌 **Linked Task:** {task['title']} (`{format_minutes(logged_mins)} focused`)"
                )
                card_subj = (
                    f"{task['title'][:22]} ({format_minutes(logged_mins)})"
                    if logged_mins > 0
                    else task["title"][:24]
                )
        else:
            subj_label = (
                format_subject_topic(info.get("subject_tag"), info.get("topic_tag"))
                if info and info.get("subject_tag")
                else "Free Study"
            )
            task_line = f"\n🎯 **Mode:** {subj_label} *(Free Study — use `📌 Switch` or `♻️ Allot` anytime)*"
            card_subj = subj_label[:24]

        free_secs = await self.tracker.get_unallocated_focus_secs_with_live(guild_id, user_id)
        free_line = (
            f"\n♻️ **Unallocated Free Study Today:** `{format_minutes(free_secs // 60)}`"
            if free_secs >= 60 and task is None
            else ""
        )

        room_lbl = room["room_name"] if room else "Study Hall"
        embed = discord.Embed(
            title=title,
            description=f"{desc}{task_line}{free_line}\n⏱️ **Session Focused:** `{format_seconds(sess_focus)}`  •  **Cycle:** `#{int(pt['cycle_count']) + (1 if state == 'focus' else 0)}`",
            colour=colour,
        )
        embed.set_footer(text=f"{room_lbl} • Clock card refreshes live every ~{PERSONAL_CARD_TICK_SECS}s • Buttons below control only your timer")

        file_obj: discord.File | None = None
        try:
            png_bytes = await render_timer_card(
                room_name=f"{display_name}'s Clock",
                state=state,
                paused_from_state=pt.get("paused_from_state"),
                pattern_str=pattern,
                remaining_secs=remaining_secs,
                total_stage_secs=total_stage_secs,
                cycle_count=int(pt["cycle_count"]),
                participants=[{"name": display_name, "subject": card_subj, "focus_secs": sess_focus}],
            )
            img_name = f"pclock_{user_id}_{int(now.timestamp())}.png"
            file_obj = discord.File(io.BytesIO(png_bytes), filename=img_name)
            embed.set_image(url=f"attachment://{img_name}")
        except Exception:
            logger.debug("Personal clock image render failed for user %s", user_id, exc_info=True)

        view = (
            self.personal_clock_view_factory(guild_id, user_id, pt, task)
            if self.personal_clock_view_factory
            else None
        )
        return {"embed": embed, "file": file_obj, "view": view}

    async def _resolve_fallback_target(
        self,
        guild_id: int,
        user_id: int,
        primary_id: int | None = None,
    ) -> discord.abc.Messageable | None:
        """Fallback destination if sending personal prompt/clock to the VC text chat fails."""
        gs = await self.db.get_guild_settings(guild_id)
        hub_cid = gs.get("planner_channel_id")
        if hub_cid and int(hub_cid) != primary_id:
            ch = await self._resolve_message_channel(int(hub_cid), guild_id=guild_id)
            if ch is not None:
                return ch
        return await self._resolve_member(guild_id, user_id)

    async def _send_fresh_personal_clock(
        self,
        ch: discord.abc.Messageable,
        guild_id: int,
        user_id: int,
        payload: dict[str, Any],
    ) -> bool:
        kwargs: dict[str, Any] = {
            "content": f"<@{user_id}>",
            "embed": payload["embed"],
            "view": payload["view"],
        }
        if payload.get("file") is not None:
            kwargs["file"] = payload["file"]
        try:
            sent = await ch.send(**kwargs)  # type: ignore[attr-defined]
        except (discord.Forbidden, discord.HTTPException) as exc:
            if payload.get("file") is None:
                logger.warning("Could not post personal clock card in channel %s: %s", getattr(ch, "id", None), exc)
                return False
            # Retry without image attachment in case Attach Files permission is disabled
            embed_no_img = payload["embed"].copy()
            embed_no_img.set_image(url=None)
            try:
                sent = await ch.send(
                    content=f"<@{user_id}>",
                    embed=embed_no_img,
                    view=payload["view"],
                )
            except (discord.Forbidden, discord.HTTPException) as exc2:
                logger.warning("Could not post fallback embed clock card in channel %s: %s", getattr(ch, "id", None), exc2)
                return False
        ch_resolved_id = getattr(ch, "id", None) or getattr(getattr(sent, "channel", None), "id", None)
        await self.db.update_personal_timer(
            guild_id,
            user_id,
            prompt_msg_id=sent.id,
            prompt_channel_id=ch_resolved_id,
        )
        return True

    async def refresh_personal_clock(
        self,
        guild_id: int,
        user_id: int,
        pt: dict[str, Any] | None = None,
        *,
        allow_repost: bool = False,
    ) -> None:
        if pt is None:
            pt = await self.db.get_personal_timer(guild_id, user_id)
        if pt is None:
            return
        payload = await self.build_personal_clock_payload(guild_id, user_id, pt=pt)
        if payload is None:
            return

        msg_id = pt.get("prompt_msg_id")
        ch_id = pt.get("prompt_channel_id")
        if msg_id and ch_id:
            ch = await self._resolve_message_channel(int(ch_id), guild_id=guild_id)
            if ch is not None:
                try:
                    msg = await ch.fetch_message(int(msg_id))  # type: ignore[attr-defined]
                    attachments = [payload["file"]] if payload.get("file") else []
                    try:
                        await msg.edit(
                            content=f"<@{user_id}>",
                            embed=payload["embed"],
                            attachments=attachments,
                            view=payload["view"],
                        )
                        return
                    except (discord.Forbidden, discord.HTTPException) as exc:
                        if attachments:
                            embed_no_img = payload["embed"].copy()
                            embed_no_img.set_image(url=None)
                            await msg.edit(
                                content=f"<@{user_id}>",
                                embed=embed_no_img,
                                attachments=[],
                                view=payload["view"],
                            )
                            return
                        raise exc
                except discord.NotFound:
                    logger.debug("Personal clock message %s missing for user %s", msg_id, user_id)
                except (discord.Forbidden, discord.HTTPException) as exc:
                    logger.warning(
                        "Failed updating personal clock message %s for user %s (%s)",
                        msg_id,
                        user_id,
                        exc,
                    )

        if not allow_repost:
            return

        room = await self.db.get_room(int(pt["channel_id"]))
        target = await self._resolve_notification_target(room) if room else None
        if target is not None and await self._send_fresh_personal_clock(target, guild_id, user_id, payload):
            return
        fb = await self._resolve_fallback_target(guild_id, user_id, primary_id=getattr(target, "id", None))
        if fb is not None:
            await self._send_fresh_personal_clock(fb, guild_id, user_id, payload)

    async def _update_prompt_started(
        self,
        pt: dict[str, Any],
        task: dict[str, Any] | None,
        ends_at: datetime,
    ) -> None:
        await self.refresh_personal_clock(
            int(pt["guild_id"]),
            int(pt["user_id"]),
            pt=pt,
            allow_repost=True,
        )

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

            if task is not None:
                raw_s = task.get("subject") or task["title"]
                subj: str | None = (normalize_subject(str(raw_s)) or str(raw_s).strip())[:80]
                topic: str | None = str(task["topic"]).strip()[:80] if task.get("topic") else None
            else:
                subj = prefs.get("last_subject")
                topic = prefs.get("last_topic")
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
                    topic=topic,
                )

            await self.tracker.set_subject(
                guild_id,
                user_id,
                subj,
                topic=topic,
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
            self._schedule_user_stage_wait(guild_id, user_id, int(updated["channel_id"]), ends_at)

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
            await self.refresh_personal_clock(guild_id, user_id, pt=updated)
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
            self._schedule_user_stage_wait(guild_id, user_id, int(updated["channel_id"]), ends_at)
        await self.refresh_personal_clock(guild_id, user_id, pt=updated)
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
            await self.refresh_personal_clock(guild_id, user_id, pt=updated)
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

    def _schedule_user_stage_wait(self, guild_id: int, user_id: int, channel_id: int, ends_at: datetime) -> None:
        key = (guild_id, user_id)
        self._cancel_stage_task(guild_id, user_id)

        async def _waiter() -> None:
            try:
                while True:
                    remaining = (ends_at - utc_now()).total_seconds()
                    if remaining <= 0:
                        await self._advance_user_stage(guild_id, user_id)
                        return
                    pts_in_ch = await self.db.get_channel_personal_timers(channel_id)
                    active_cnt = max(1, sum(1 for r in pts_in_ch if r["state"] in ("focus", "break")))
                    tick_secs = max(PERSONAL_CARD_TICK_SECS, active_cnt * 12)
                    step = min(remaining, float(tick_secs))
                    await asyncio.sleep(step)
                    rem_after = (ends_at - utc_now()).total_seconds()
                    if rem_after <= 0.5:
                        await self._advance_user_stage(guild_id, user_id)
                        return
                    pt = await self.db.get_personal_timer(guild_id, user_id)
                    if pt is None or pt["state"] not in ("focus", "break"):
                        return
                    ch = await self._resolve_voice_channel(channel_id, guild_id=guild_id)
                    if isinstance(ch, discord.VoiceChannel) and self._is_user_in_vc(ch, user_id):
                        await self.refresh_personal_clock(guild_id, user_id, pt=pt)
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
                if not self._is_user_in_vc(ch, user_id):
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
            self._schedule_user_stage_wait(guild_id, user_id, cid, ends_at)

        await self.refresh_personal_clock(guild_id, user_id, pt=updated)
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

        ch = await self._resolve_voice_channel(int(pt["channel_id"]), guild_id=guild_id)
        member = await self._resolve_member(guild_id, user_id, channel=ch)
        display_name = (member.display_name if member else None) or prefs.get("display_name") or f"<@{user_id}>"
        mention = member.mention if member else f"<@{user_id}>"

        state = str(pt["state"])
        if state == "break":
            title = f"🟢 {'Long ' if is_long_break else ''}Break Started — {display_name}"
            desc = f"Great Focus block! Rest until <t:{int(ends_at.timestamp())}:t> (<t:{int(ends_at.timestamp())}:R>)."
            colour = discord.Colour.from_rgb(76, 175, 128)
        else:
            title = f"🔴 Break Complete — Focus Time, {display_name}!"
            desc = f"New Focus block active until <t:{int(ends_at.timestamp())}:t> (<t:{int(ends_at.timestamp())}:R>)."
            colour = discord.Colour.from_rgb(239, 83, 80)

        if task is not None and prev_state == "focus":
            logged_m = int(task.get("logged_focus_secs", 0)) // 60
            if task_is_timed(task):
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
            else:
                desc += f"\n\n📌 **{task['title']}:** `{format_minutes(logged_m)} focused`"
        elif task is None and prev_state == "focus":
            free_secs = await self.tracker.get_unallocated_focus_secs_with_live(guild_id, user_id)
            pending = await self.get_pending_todo_tasks(guild_id, user_id)
            if free_secs >= 60 and pending:
                desc += (
                    f"\n\n💡 You have **`{format_minutes(free_secs // 60)}` of General / Free Study** today!\n"
                    f"Tap **♻️ Allot Free Time** or **📌 Switch Task** below to count it toward your To-Do list."
                )

        embed = discord.Embed(title=title, description=desc, colour=colour)
        view = (
            self.phase_alert_view_factory(guild_id, user_id, task, int(pt["channel_id"]))
            if self.phase_alert_view_factory
            else None
        )

        dm_ok = False
        if member is not None and mode in ("dm_and_chat", "dm"):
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
                        await target.send(content=mention, embed=embed, view=view)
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
            if (
                room is None
                or room.get("timer_mode", "individual") != "individual"
                or not isinstance(ch, discord.VoiceChannel)
                or not self._is_user_in_vc(ch, uid)
            ):
                await self.db.delete_personal_timer(gid, uid)
                continue

            if pt["state"] in ("focus", "break"):
                ends_at = parse_iso_utc(pt.get("stage_ends_at"))
                if ends_at is None or ends_at <= now:
                    await self._advance_user_stage(gid, uid, force=True)
                else:
                    self._schedule_user_stage_wait(gid, uid, cid, ends_at)
                    if not pt.get("prompt_msg_id"):
                        await self.refresh_personal_clock(gid, uid, pt=pt, allow_repost=True)
            elif pt["state"] == "idle":
                self._schedule_auto_free_start(gid, uid, cid)

        # Also start personal timers for any humans already sitting in individual rooms cleanly
        for room in await self.db.get_all_rooms():
            if room.get("timer_mode", "individual") != "individual":
                continue
            cid = int(room["channel_id"])
            gid = int(room["guild_id"])
            ch = await self._resolve_voice_channel(cid, guild_id=gid)
            if not isinstance(ch, discord.VoiceChannel):
                continue
            member_ids = {m.id for m in ch.members if not m.bot}
            vs_map = getattr(ch, "voice_states", None)
            if isinstance(vs_map, dict):
                member_ids.update(int(uid) for uid in vs_map.keys())
            for uid in member_ids:
                if await self.db.get_personal_timer(gid, uid) is None:
                    prefs = await self.db.get_user_prefs(uid)
                    now_s = utc_now()
                    f_m = int(prefs.get("pomo_focus_mins", 50))
                    created_pt = await self.db.upsert_personal_timer(
                        guild_id=gid,
                        user_id=uid,
                        channel_id=cid,
                        state="focus",
                        focus_mins=f_m,
                        break_mins=int(prefs.get("pomo_short_break_mins", 10)),
                        long_break_every=int(prefs.get("pomo_long_break_every", 3)),
                        long_break_mins=int(prefs.get("pomo_long_break_mins", 30)),
                        stage_started_at=now_s.isoformat(),
                        stage_ends_at=(now_s + timedelta(minutes=f_m)).isoformat(),
                    )
                    self._schedule_user_stage_wait(gid, uid, cid, now_s + timedelta(minutes=f_m))
                    await self.refresh_personal_clock(gid, uid, pt=created_pt, allow_repost=True)
            await self.refresh_room_roster(cid, repost=False)

    async def build_roster_payload(self, room: dict[str, Any]) -> dict[str, Any]:
        cid = int(room["channel_id"])
        guild_id = int(room["guild_id"])
        ch = await self._resolve_voice_channel(cid, guild_id=guild_id)
        pt_rows = await self.db.get_channel_personal_timers(cid)
        pt_map = {int(r["user_id"]): r for r in pt_rows}

        user_ids: list[int] = []
        seen_uids: set[int] = set()
        if isinstance(ch, discord.VoiceChannel):
            for m in ch.members:
                if not m.bot and m.id not in seen_uids:
                    seen_uids.add(m.id)
                    user_ids.append(m.id)
            vs_map = getattr(ch, "voice_states", None)
            if isinstance(vs_map, dict):
                for uid in vs_map:
                    if uid not in seen_uids:
                        seen_uids.add(uid)
                        user_ids.append(uid)
        for uid in pt_map:
            if uid not in seen_uids:
                seen_uids.add(uid)
                user_ids.append(uid)

        now = utc_now()
        cam_line = "\n📹 **Camera-Only Room:** Keep your camera enabled while studying." if room.get("require_video") else ""
        embed = discord.Embed(
            title=f"📚 {room['room_name']} — Individual Study Hall",
            description=(
                "Everyone gets their **own live Pomodoro Clock card & To-Do timer** here—join anytime without landing in someone else's break!\n"
                "All buttons below control **your personal timer** only."
                + cam_line
            ),
            colour=discord.Colour.teal() if user_ids else discord.Colour.blurple(),
        )

        lines: list[str] = []
        for uid in user_ids:
            pt = pt_map.get(uid)
            info = await self.tracker.get_live_session_info(guild_id, uid, at_utc=now)
            state = str(pt["state"]) if pt else (info["stage"] if info else "idle")
            badge = {"focus": "🔴", "break": "🟢", "paused": "⏸️"}.get(state, "⬜")

            task_part = ""
            if pt and pt.get("linked_task_id"):
                t = await self.db.get_plan_task(int(pt["linked_task_id"]))
                if t:
                    logged_m = int(t.get("logged_focus_secs", 0)) // 60
                    if task_is_timed(t):
                        rem_m = task_remaining_mins(t)
                        task_part = f" • **{t['title'][:32]}** (`{format_minutes(rem_m)} left`)"
                    else:
                        prog_s = f"{format_minutes(logged_m)} focused" if logged_m > 0 else "untimed"
                        task_part = f" • **{t['title'][:32]}** (`{prog_s}`)"
            elif info and info.get("subject_tag"):
                lbl = format_subject_topic(info.get("subject_tag"), info.get("topic_tag"))
                task_part = f" • `{lbl[:36]}`"

            if state in ("focus", "break") and pt and pt.get("stage_ends_at"):
                ends_at = parse_iso_utc(pt["stage_ends_at"]) or now
                timer_txt = f"{state.title()} ends <t:{int(ends_at.timestamp())}:R>"
            elif state == "paused" and pt:
                timer_txt = f"Paused (`{format_seconds(int(pt.get('paused_remaining_secs') or 0))}`)"
            else:
                timer_txt = "Picking To-Do / Auto-Starting"

            cycles = int(pt.get("cycle_count", 0)) if pt else 0
            f_secs = info["focus_secs"] if info else 0
            f_str = format_seconds(f_secs) if f_secs > 0 else "just joined"
            lines.append(f"{badge} <@{uid}>{task_part} — {timer_txt} *(Pomo {cycles + 1 if state == 'focus' else cycles} • {f_str})*")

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

        embed.set_footer(text="Customize your default Focus / Short & Long Breaks anytime in /plan → ⚙️ Preferences.")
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
