from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import discord

from db.database import Database, parse_iso_utc, utc_now
from services.card_renderer import render_timer_card
from services.duration_parser import format_minutes, format_seconds
from services.scheduler import task_is_timed, task_remaining_mins
from services.study_tracker import StudyTracker
from services.syllabus import format_subject_topic
from services.voice_audio import VoiceAudioService

logger = logging.getLogger(__name__)

EMPTY_GRACE_SECS = 60
JTC_EMPTY_GRACE_SECS = 10
CARD_TICK_SECS = 15
RENAME_WINDOW_SECS = 605  # Discord allows 2 channel renames per 10 minutes
RENAME_MAX_IN_WINDOW = 2


class ChannelRenameLimiter:
    """Tracks per-channel Discord rename quota (2 per 10 minutes) without blocking timer alerts."""

    def __init__(self, window_secs: int = RENAME_WINDOW_SECS, max_renames: int = RENAME_MAX_IN_WINDOW):
        self.window_secs = window_secs
        self.max_renames = max_renames
        self._history: dict[int, deque[datetime]] = {}
        self._pending_tasks: dict[int, asyncio.Task] = {}
        self._latest_names: dict[int, str] = {}

    def _prune(self, channel_id: int, now: datetime) -> deque[datetime]:
        dq = self._history.setdefault(channel_id, deque())
        cutoff = now - timedelta(seconds=self.window_secs)
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def can_rename_now(self, channel_id: int, now: datetime | None = None) -> tuple[bool, float]:
        now = now or utc_now()
        dq = self._prune(channel_id, now)
        if len(dq) < self.max_renames:
            return True, 0.0
        wait = (dq[0] + timedelta(seconds=self.window_secs) - now).total_seconds()
        return False, max(1.0, wait)

    def record_rename(self, channel_id: int, now: datetime | None = None) -> None:
        now = now or utc_now()
        dq = self._prune(channel_id, now)
        dq.append(now)

    def schedule_rename(self, channel: discord.VoiceChannel, target_name: str) -> None:
        target_name = target_name[:100]
        if channel.name == target_name:
            return
        me = channel.guild.me
        if me is None or not channel.permissions_for(me).manage_channels:
            return

        self._latest_names[channel.id] = target_name
        existing = self._pending_tasks.pop(channel.id, None)
        if existing is not None and not existing.done():
            existing.cancel()

        async def _runner() -> None:
            try:
                can_now, wait_secs = self.can_rename_now(channel.id)
                if not can_now:
                    await asyncio.sleep(wait_secs)
                desired = self._latest_names.get(channel.id)
                if not desired or channel.name == desired:
                    return
                self.record_rename(channel.id)
                await channel.edit(name=desired, reason="Pomodoro stage indicator")
            except asyncio.CancelledError:
                return
            except discord.HTTPException as exc:
                logger.debug("Skipping/deferring channel rename for %s: %s", channel.id, exc)
            finally:
                self._pending_tasks.pop(channel.id, None)

        self._pending_tasks[channel.id] = asyncio.create_task(_runner())

    def cancel(self, channel_id: int) -> None:
        task = self._pending_tasks.pop(channel_id, None)
        if task is not None and not task.done():
            task.cancel()


def format_vc_status_name(room: dict[str, Any]) -> str:
    base = room["room_name"]
    cam = "📹 " if room.get("require_video") else ""
    if room.get("timer_mode") == "individual":
        return f"{cam}{base}"[:100]
    pattern = f"{room['focus_mins']}/{room['break_mins']}"
    state = room["state"]
    if state == "focus":
        return f"🔴 Focus ({pattern}) • {cam}{base}"[:100]
    if state == "break":
        return f"🟢 Break ({pattern}) • {cam}{base}"[:100]
    if state == "paused":
        return f"⏸️ Paused ({pattern}) • {cam}{base}"[:100]
    return f"{cam}{base}"[:100]


class TimerEngine:
    """Manages shared Pomodoro state machines for public and temporary personal VCs."""

    def __init__(
        self,
        bot: discord.Client,
        db: Database,
        tracker: StudyTracker,
        audio: VoiceAudioService,
    ):
        self.bot = bot
        self.db = db
        self.tracker = tracker
        self.audio = audio
        self.rename_limiter = ChannelRenameLimiter()
        self.view_factory: Callable[[dict[str, Any]], discord.ui.View] | None = None
        self.on_empty_temporary_room: Callable[[int], Awaitable[None]] | None = None
        self.on_individual_refresh: Callable[[int, bool], Awaitable[None]] | None = None

        self._stage_tasks: dict[int, asyncio.Task] = {}
        self._grace_tasks: dict[int, asyncio.Task] = {}
        self._room_locks: dict[int, asyncio.Lock] = {}
        self._channel_cache: dict[int, discord.VoiceChannel] = {}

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

    def _get_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._room_locks.get(channel_id)
        if lock is None:
            lock = self._room_locks[channel_id] = asyncio.Lock()
        return lock

    def _human_members(self, channel: discord.VoiceChannel | None) -> list[discord.Member]:
        if channel is None:
            return []
        return [m for m in channel.members if not m.bot]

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

    def _cancel_stage_task(self, channel_id: int) -> None:
        task = self._stage_tasks.pop(channel_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _cancel_grace_task(self, channel_id: int) -> None:
        task = self._grace_tasks.pop(channel_id, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_stage_wait(self, channel_id: int, ends_at: datetime) -> None:
        self._cancel_stage_task(channel_id)

        async def _wait_and_advance() -> None:
            try:
                while True:
                    remaining = (ends_at - utc_now()).total_seconds()
                    if remaining <= 0:
                        await self._advance_stage_on_timer_end(channel_id)
                        return
                    step = min(remaining, float(CARD_TICK_SECS))
                    await asyncio.sleep(step)
                    rem_after = (ends_at - utc_now()).total_seconds()
                    if rem_after <= 0.5:
                        await self._advance_stage_on_timer_end(channel_id)
                        return
                    room = await self.db.get_room(channel_id)
                    if room is None or room["state"] not in ("focus", "break"):
                        return
                    ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
                    if isinstance(ch, discord.VoiceChannel) and self._human_members(ch):
                        await self.refresh_status_message(channel_id, repost=False, ping_members=False)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Unhandled error in Pomodoro stage loop for channel %s", channel_id)

        self._stage_tasks[channel_id] = asyncio.create_task(_wait_and_advance())

    def schedule_empty_grace(self, channel_id: int, delay_secs: int = EMPTY_GRACE_SECS) -> None:
        self._cancel_grace_task(channel_id)

        async def _grace() -> None:
            try:
                await asyncio.sleep(delay_secs)
                ch = self.bot.get_channel(channel_id)
                if isinstance(ch, discord.VoiceChannel) and self._human_members(ch):
                    return
                room = await self.db.get_room(channel_id)
                if room is None:
                    return
                if room["is_temporary"] and self.on_empty_temporary_room is not None:
                    await self.on_empty_temporary_room(channel_id)
                else:
                    await self.stop_to_idle(channel_id)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Error during empty-room grace cleanup for %s", channel_id)
            finally:
                self._grace_tasks.pop(channel_id, None)

        self._grace_tasks[channel_id] = asyncio.create_task(_grace())

    async def can_control_room(self, room: dict[str, Any], member: discord.Member) -> bool:
        if member.guild_permissions.administrator or member.guild_permissions.manage_channels:
            return True
        if room.get("owner_id") and int(room["owner_id"]) == member.id:
            return True
        gs = await self.db.get_guild_settings(int(room["guild_id"]))
        if gs.get("control_mode", "vc_members") == "vc_members":
            return bool(member.voice and member.voice.channel and member.voice.channel.id == int(room["channel_id"]))
        return False

    async def restore_all_rooms(self) -> None:
        """Restore running timers on bot startup and clean up missing channels."""
        rooms = await self.db.get_all_rooms()
        now = utc_now()
        for room in rooms:
            cid = int(room["channel_id"])
            ch = self.bot.get_channel(cid)
            if not isinstance(ch, discord.VoiceChannel):
                await self.db.delete_room(cid)
                continue

            if room.get("timer_mode", "individual") != "pod":
                if room["is_temporary"] and not self._human_members(ch):
                    self.schedule_empty_grace(cid, delay_secs=10)
                continue

            humans = self._human_members(ch)
            if room["is_temporary"] and not humans:
                self.schedule_empty_grace(cid, delay_secs=10)
                continue

            if room["state"] in ("focus", "break"):
                if not humans:
                    await self.stop_to_idle(cid)
                    continue
                ends_at = parse_iso_utc(room.get("stage_ends_at"))
                if ends_at is None or ends_at <= now:
                    # Fast-forward cleanly to the current stage slot
                    await self._resync_elapsed_stage(room, now)
                else:
                    self._schedule_stage_wait(cid, ends_at)
                    await self.refresh_status_message(cid, repost=False, ping_members=False)
            elif room["state"] == "paused":
                await self.refresh_status_message(cid, repost=False, ping_members=False)
            elif room["state"] == "idle" and humans and room["auto_start"]:
                await self.start_room(cid)

    async def _resync_elapsed_stage(self, room: dict[str, Any], now: datetime) -> None:
        cid = int(room["channel_id"])
        started_at = parse_iso_utc(room.get("stage_started_at")) or now
        focus_s = int(room["focus_mins"]) * 60
        break_s = int(room["break_mins"]) * 60
        total_cycle = max(60, focus_s + break_s)

        elapsed = max(0, int((now - started_at).total_seconds()))
        in_cycle = elapsed % total_cycle
        if in_cycle < focus_s:
            new_state = "focus"
            s_start = now - timedelta(seconds=in_cycle)
            s_end = s_start + timedelta(seconds=focus_s)
        else:
            new_state = "break"
            s_start = now - timedelta(seconds=(in_cycle - focus_s))
            s_end = s_start + timedelta(seconds=break_s)

        await self.tracker.checkpoint_room(cid, room["state"], new_state, at_utc=now)
        updated = await self.db.update_room(
            cid,
            state=new_state,
            stage_started_at=s_start.isoformat(),
            stage_ends_at=s_end.isoformat(),
        )
        assert updated is not None
        self._schedule_stage_wait(cid, s_end)
        await self.refresh_status_message(cid, repost=False, ping_members=False)

    async def handle_member_joined_room(self, channel: discord.VoiceChannel) -> None:
        cid = channel.id
        self._cancel_grace_task(cid)
        room = await self.db.get_room(cid)
        if room is None or room.get("timer_mode", "individual") != "pod":
            return
        if room["state"] == "idle" and room["auto_start"]:
            await self.start_room(cid)
        else:
            await self.refresh_status_message(cid, repost=False, ping_members=False)

    async def handle_member_left_room(self, channel: discord.VoiceChannel) -> None:
        cid = channel.id
        room = await self.db.get_room(cid)
        if room is None:
            return
        humans = self._human_members(channel)
        if not humans:
            delay = JTC_EMPTY_GRACE_SECS if room.get("is_temporary") else EMPTY_GRACE_SECS
            self.schedule_empty_grace(cid, delay_secs=delay)
        elif room.get("timer_mode", "individual") == "pod":
            await self.refresh_status_message(cid, repost=False, ping_members=False)

    async def start_room(
        self,
        channel_id: int,
        channel: discord.VoiceChannel | None = None,
        welcome_owner_id: int | None = None,
    ) -> None:
        if channel is not None:
            self.register_channel(channel)
        async with self._get_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None:
                return
            now = utc_now()
            ends_at = now + timedelta(minutes=int(room["focus_mins"]))
            prev_state = room["state"]
            await self.tracker.checkpoint_room(channel_id, prev_state, "focus", at_utc=now)
            room = await self.db.update_room(
                channel_id,
                state="focus",
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
            )
            assert room is not None
            self._schedule_stage_wait(channel_id, ends_at)

        ch = channel or await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
        if isinstance(ch, discord.VoiceChannel):
            logger.info("Started Pomodoro Focus (%sm/%sm) in VC %s (%s)", room["focus_mins"], room["break_mins"], ch.name, ch.id)
            if room["rename_channel"]:
                self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
            if room["voice_alerts"]:
                asyncio.create_task(self.audio.play_stage_chime(ch, "focus"))
        await self.refresh_status_message(
            channel_id,
            repost=True,
            ping_members=False,
            welcome_owner_id=welcome_owner_id,
        )

    async def pause_room(self, channel_id: int) -> bool:
        async with self._get_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None or room["state"] not in ("focus", "break"):
                return False
            now = utc_now()
            ends_at = parse_iso_utc(room.get("stage_ends_at")) or now
            remaining = max(1, int((ends_at - now).total_seconds()))
            prev_state = room["state"]

            self._cancel_stage_task(channel_id)
            await self.tracker.checkpoint_room(channel_id, prev_state, "paused", at_utc=now)
            room = await self.db.update_room(
                channel_id,
                state="paused",
                paused_from_state=prev_state,
                paused_remaining_secs=remaining,
                stage_ends_at=None,
            )
            assert room is not None

        ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
        if isinstance(ch, discord.VoiceChannel) and room["rename_channel"]:
            self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
        await self.refresh_status_message(channel_id, repost=False, ping_members=False)
        return True

    async def resume_room(self, channel_id: int) -> bool:
        async with self._get_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None or room["state"] != "paused":
                return False
            now = utc_now()
            target_state = room.get("paused_from_state") or "focus"
            remaining = int(room.get("paused_remaining_secs") or int(room["focus_mins"]) * 60)
            ends_at = now + timedelta(seconds=remaining)

            await self.tracker.checkpoint_room(channel_id, "paused", target_state, at_utc=now)
            room = await self.db.update_room(
                channel_id,
                state=target_state,
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
            )
            assert room is not None
            self._schedule_stage_wait(channel_id, ends_at)

        ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
        if isinstance(ch, discord.VoiceChannel) and room["rename_channel"]:
            self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
        await self.refresh_status_message(channel_id, repost=False, ping_members=False)
        return True

    async def stop_to_idle(self, channel_id: int) -> None:
        async with self._get_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None:
                return
            now = utc_now()
            prev_state = room["state"]
            self._cancel_stage_task(channel_id)
            await self.tracker.checkpoint_room(channel_id, prev_state, "idle", at_utc=now)
            room = await self.db.update_room(
                channel_id,
                state="idle",
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=None,
                stage_ends_at=None,
                cycle_count=0,
            )
            assert room is not None

        ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
        if isinstance(ch, discord.VoiceChannel) and room["rename_channel"]:
            self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
        await self.refresh_status_message(channel_id, repost=False, ping_members=False)

    async def skip_stage(self, channel_id: int) -> None:
        await self._advance_stage_on_timer_end(channel_id, force=True)

    async def update_preset(self, channel_id: int, focus_mins: int, break_mins: int) -> dict[str, Any] | None:
        async with self._get_lock(channel_id):
            room = await self.db.update_room(
                channel_id,
                focus_mins=focus_mins,
                break_mins=break_mins,
            )
        if room is None:
            return None
        if room["state"] in ("focus", "break", "paused"):
            await self.start_room(channel_id)
        else:
            ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
            if isinstance(ch, discord.VoiceChannel) and room["rename_channel"]:
                self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
            await self.refresh_status_message(channel_id, repost=False, ping_members=False)
        return await self.db.get_room(channel_id)

    async def _advance_stage_on_timer_end(self, channel_id: int, force: bool = False) -> None:
        async with self._get_lock(channel_id):
            room = await self.db.get_room(channel_id)
            if room is None:
                return
            ch = await self._resolve_voice_channel(channel_id, int(room["guild_id"]))
            if not isinstance(ch, discord.VoiceChannel):
                return
            humans = self._human_members(ch)
            if not humans and not force:
                await self._reset_idle_unlocked(room)
                return

            now = utc_now()
            prev_state = room["state"]
            cycle_count = int(room["cycle_count"])
            if prev_state == "focus":
                next_state = "break"
                duration_mins = int(room["break_mins"])
            elif prev_state == "break":
                next_state = "focus"
                duration_mins = int(room["focus_mins"])
                cycle_count += 1
            elif prev_state == "paused":
                if room.get("paused_from_state") == "focus":
                    next_state = "break"
                    duration_mins = int(room["break_mins"])
                else:
                    next_state = "focus"
                    duration_mins = int(room["focus_mins"])
                    cycle_count += 1
            else:
                next_state = "focus"
                duration_mins = int(room["focus_mins"])

            ends_at = now + timedelta(minutes=duration_mins)
            await self.tracker.checkpoint_room(channel_id, prev_state, next_state, at_utc=now)
            room = await self.db.update_room(
                channel_id,
                state=next_state,
                paused_from_state=None,
                paused_remaining_secs=None,
                stage_started_at=now.isoformat(),
                stage_ends_at=ends_at.isoformat(),
                cycle_count=cycle_count,
            )
            assert room is not None
            self._schedule_stage_wait(channel_id, ends_at)

        if room["rename_channel"]:
            self.rename_limiter.schedule_rename(ch, format_vc_status_name(room))
        if room["voice_alerts"]:
            asyncio.create_task(self.audio.play_stage_chime(ch, next_state))
        await self.refresh_status_message(channel_id, repost=True, ping_members=True)

    async def _reset_idle_unlocked(self, room: dict[str, Any]) -> None:
        cid = int(room["channel_id"])
        self._cancel_stage_task(cid)
        await self.tracker.checkpoint_room(cid, room["state"], "idle", at_utc=utc_now())
        updated = await self.db.update_room(
            cid,
            state="idle",
            paused_from_state=None,
            paused_remaining_secs=None,
            stage_started_at=None,
            stage_ends_at=None,
            cycle_count=0,
        )
        ch = self.bot.get_channel(cid)
        if isinstance(ch, discord.VoiceChannel) and updated and updated["rename_channel"]:
            self.rename_limiter.schedule_rename(ch, format_vc_status_name(updated))

    async def build_status_payload(
        self,
        room: dict[str, Any],
        ping_members: bool = False,
        welcome_owner_id: int | None = None,
    ) -> dict[str, Any]:
        cid = int(room["channel_id"])
        ch = await self._resolve_voice_channel(cid, int(room["guild_id"]))
        humans = self._human_members(ch) if isinstance(ch, discord.VoiceChannel) else []
        if not humans and welcome_owner_id is not None and isinstance(ch, discord.VoiceChannel):
            owner_m = ch.guild.get_member(welcome_owner_id)
            if owner_m is not None and not owner_m.bot:
                humans = [owner_m]
        now = utc_now()

        state = room["state"]
        pattern = f"{room['focus_mins']}/{room['break_mins']}"
        if state == "focus":
            ends_at = parse_iso_utc(room.get("stage_ends_at")) or now
            total_stage_secs = int(room["focus_mins"]) * 60
            remaining_secs = max(0, int((ends_at - now).total_seconds()))
            colour = discord.Colour.from_rgb(239, 83, 80)
            title = f"🔴 FOCUS — {room['room_name']} ({pattern})"
            desc = (
                f"Stay locked in! **Break starts <t:{int(ends_at.timestamp())}:R>** "
                f"(at <t:{int(ends_at.timestamp())}:t>)."
            )
        elif state == "break":
            ends_at = parse_iso_utc(room.get("stage_ends_at")) or now
            total_stage_secs = int(room["break_mins"]) * 60
            remaining_secs = max(0, int((ends_at - now).total_seconds()))
            colour = discord.Colour.from_rgb(76, 175, 128)
            title = f"🟢 BREAK — {room['room_name']} ({pattern})"
            desc = (
                f"Stretch, hydrate, and rest your eyes! **Next Focus starts <t:{int(ends_at.timestamp())}:R>** "
                f"(at <t:{int(ends_at.timestamp())}:t>)."
            )
        elif state == "paused":
            from_state = room.get("paused_from_state") or "focus"
            total_stage_secs = int(room["focus_mins"] if from_state == "focus" else room["break_mins"]) * 60
            remaining_secs = int(room.get("paused_remaining_secs") or total_stage_secs)
            colour = discord.Colour.orange()
            title = f"⏸️ PAUSED — {room['room_name']} ({pattern})"
            desc = f"Timer paused with **{format_seconds(remaining_secs)}** remaining. Press **Resume** when ready."
        else:
            total_stage_secs = int(room["focus_mins"]) * 60
            remaining_secs = total_stage_secs
            colour = discord.Colour.blurple()
            title = f"📚 {room['room_name']} ({pattern})"
            desc = "Join the voice channel or press **Start** to begin a Focus block."

        if room.get("require_video"):
            desc += "\n📹 **Camera-Only Room:** Keep your camera enabled while studying here."

        if room["is_temporary"]:
            lock_label = "🔒 Friends Only" if room["is_locked"] else "🔓 Open Room"
            owner_mention = f"<@{room['owner_id']}>" if room.get("owner_id") else "Host"
            mode_label = "Synced Pod" if room.get("timer_mode", "pod") == "pod" else "Individual Timers"
            desc += f"\n**Personal Room** ({lock_label} • {mode_label} • Host: {owner_mention})"

        participants: list[dict[str, Any]] = []
        lines: list[str] = []
        mention_list: list[str] = []
        for m in humans:
            info = await self.tracker.get_live_session_info(int(room["guild_id"]), m.id, at_utc=now)
            prefs = await self.db.get_user_prefs(m.id)
            raw_subj = info.get("subject_tag") if info else prefs.get("last_subject")
            raw_topic = info.get("topic_tag") if info else prefs.get("last_topic")
            subj = format_subject_topic(raw_subj, raw_topic) if raw_subj else ""
            f_secs = info["focus_secs"] if info else 0
            linked_tid = info.get("linked_task_id") if info else None
            todo_extra = ""
            if linked_tid:
                lt = await self.db.get_plan_task(int(linked_tid))
                if lt:
                    if task_is_timed(lt):
                        rem_m = task_remaining_mins(lt)
                        todo_extra = f" (`{rem_m}m left`)"
                    else:
                        done_m = int(lt.get("logged_focus_secs", 0)) // 60
                        if done_m > 0:
                            todo_extra = f" (`{format_minutes(done_m)}`)"
            participants.append({"name": m.display_name, "subject": subj, "focus_secs": f_secs})
            subj_str = f" — `{subj}`{todo_extra}" if subj else ""
            f_str = format_seconds(f_secs) if f_secs > 0 else "just joined"
            lines.append(f"• {m.mention}{subj_str} ({f_str} focused)")
            if ping_members and prefs.get("ping_on_stage", 1):
                mention_list.append(m.mention)

        embed = discord.Embed(title=title, description=desc, colour=colour)
        if lines:
            embed.add_field(
                name=f"Studying Now ({len(lines)})",
                value="\n".join(lines[:12]) + (f"\n*+ {len(lines) - 12} more*" if len(lines) > 12 else ""),
                inline=False,
            )
        embed.set_footer(
            text=f"Completed Cycles: {room['cycle_count']} • Use buttons below to set subject, presets, or view your To-Do"
        )

        file_obj: discord.File | None = None
        try:
            png_bytes = await render_timer_card(
                room_name=room["room_name"],
                state=state,
                paused_from_state=room.get("paused_from_state"),
                pattern_str=pattern,
                remaining_secs=remaining_secs,
                total_stage_secs=total_stage_secs,
                cycle_count=int(room["cycle_count"]),
                participants=participants,
            )
            import io
            img_name = f"timer_{cid}_{int(now.timestamp())}.png"
            file_obj = discord.File(io.BytesIO(png_bytes), filename=img_name)
            embed.set_image(url=f"attachment://{img_name}")
        except Exception:
            logger.debug("Card rendering failed for channel %s; falling back to embed-only", cid, exc_info=True)

        if welcome_owner_id is not None:
            content = (
                f"👋 <@{welcome_owner_id}>, welcome to your personal study room! "
                f"Use the buttons below to control your clock, invite friends, or lock/unlock access."
            )
        else:
            content = " ".join(mention_list) if mention_list else None
        view = self.view_factory(room) if self.view_factory else None
        return {"content": content, "embed": embed, "file": file_obj, "view": view}

    async def refresh_status_message(
        self,
        channel_id: int,
        repost: bool = False,
        ping_members: bool = False,
        welcome_owner_id: int | None = None,
    ) -> None:
        room = await self.db.get_room(channel_id)
        if room is None:
            return
        if room.get("timer_mode", "individual") == "individual" and self.on_individual_refresh is not None:
            await self.on_individual_refresh(channel_id, repost)
            return
        target = await self._resolve_notification_target(room)
        if target is None:
            return

        payload = await self.build_status_payload(
            room,
            ping_members=ping_members,
            welcome_owner_id=welcome_owner_id,
        )
        last_msg_id = room.get("last_message_id")

        if not repost and last_msg_id:
            try:
                msg = await target.fetch_message(int(last_msg_id))
                attachments = [payload["file"]] if payload["file"] else []
                await msg.edit(
                    content=payload["content"],
                    embed=payload["embed"],
                    attachments=attachments,
                    view=payload["view"],
                )
                return
            except discord.NotFound:
                repost = True
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Could not edit Pomodoro card %s in %s (%s); reposting", last_msg_id, getattr(target, "id", None), exc)
                repost = True

        if last_msg_id:
            try:
                old_msg = await target.fetch_message(int(last_msg_id))
                await old_msg.delete()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass

        try:
            kwargs: dict[str, Any] = {
                "content": payload["content"],
                "embed": payload["embed"],
                "view": payload["view"],
            }
            if payload["file"] is not None:
                kwargs["file"] = payload["file"]
            sent = await target.send(**kwargs)
            await self.db.update_room(channel_id, last_message_id=sent.id)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Could not send Pomodoro status card to %s: %s", getattr(target, "id", None), exc)

    def cleanup_room_runtime(self, channel_id: int) -> None:
        self._cancel_stage_task(channel_id)
        self._cancel_grace_task(channel_id)
        self.rename_limiter.cancel(channel_id)
        self._channel_cache.pop(channel_id, None)
