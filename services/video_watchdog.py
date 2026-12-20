from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

import discord

from db.database import Database, utc_now

logger = logging.getLogger(__name__)


class VideoWatchdog:
    """Enforces camera-on study rooms via live voice events AND periodic interval checks."""

    def __init__(
        self,
        bot: discord.Client,
        db: Database,
        initial_wait_secs: int = 15,
        verify_on_secs: float | None = None,
        repeat_window_secs: int = 180,
    ):
        self.bot = bot
        self.db = db
        self.initial_wait_secs = initial_wait_secs
        self.verify_on_secs = (
            float(5.0 if initial_wait_secs > 0 else 0.0) if verify_on_secs is None else float(verify_on_secs)
        )
        self.repeat_window_secs = repeat_window_secs
        self._tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._confirm_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._recent_clear_at: dict[tuple[int, int], datetime] = {}
        self._locks: dict[tuple[int, int], asyncio.Lock] = {}

    def _get_lock(self, key: tuple[int, int]) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock

    async def is_video_enforced(self, channel_id: int) -> bool:
        room = await self.db.get_room(channel_id)
        return bool(room and room.get("require_video", 0))

    async def is_member_exempt(self, guild_id: int, member: discord.Member) -> bool:
        if member.bot:
            return True
        gs = await self.db.get_guild_settings(guild_id)
        exempt_role_id = gs.get("video_exempt_role_id")
        if exempt_role_id and any(r.id == int(exempt_role_id) for r in member.roles):
            return True
        return False

    def _cancel_confirm(self, key: tuple[int, int]) -> None:
        ctask = self._confirm_tasks.pop(key, None)
        if ctask is not None and not ctask.done():
            ctask.cancel()

    def _is_repeat_offender(self, key: tuple[int, int]) -> bool:
        last_clear = self._recent_clear_at.get(key)
        if last_clear is None:
            return False
        return (utc_now() - last_clear).total_seconds() < self.repeat_window_secs

    def cancel_member(self, guild_id: int, user_id: int) -> None:
        key = (guild_id, user_id)
        self._cancel_confirm(key)
        task = self._tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()

    def cancel_channel(self, channel_id: int) -> None:
        ch = self.bot.get_channel(channel_id)
        if not isinstance(ch, discord.VoiceChannel):
            return
        for m in ch.members:
            self.cancel_member(ch.guild.id, m.id)

    def _schedule_confirm_clear(self, member: discord.Member, channel: discord.VoiceChannel) -> None:
        key = (member.guild.id, member.id)
        if self.verify_on_secs <= 0:
            self._recent_clear_at[key] = utc_now()
            self.cancel_member(member.guild.id, member.id)
            return

        existing_confirm = self._confirm_tasks.get(key)
        if existing_confirm is not None and not existing_confirm.done():
            return

        async def _confirm_runner() -> None:
            try:
                await asyncio.sleep(self.verify_on_secs)
                fresh_member = channel.guild.get_member(member.id) or member
                if (
                    fresh_member.voice
                    and fresh_member.voice.channel is not None
                    and fresh_member.voice.channel.id == channel.id
                    and fresh_member.voice.self_video
                ):
                    self._recent_clear_at[key] = utc_now()
                    task = self._tasks.pop(key, None)
                    if task is not None and not task.done():
                        task.cancel()
            finally:
                cur = self._confirm_tasks.get(key)
                if cur is asyncio.current_task():
                    self._confirm_tasks.pop(key, None)

        self._confirm_tasks[key] = asyncio.create_task(_confirm_runner())

    async def handle_voice_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        key = (member.guild.id, member.id)
        async with self._get_lock(key):
            if before.channel != after.channel:
                self.cancel_member(member.guild.id, member.id)
                if (
                    isinstance(after.channel, discord.VoiceChannel)
                    and not after.self_video
                    and await self.is_video_enforced(after.channel.id)
                    and not await self.is_member_exempt(member.guild.id, member)
                ):
                    repeat = self._is_repeat_offender(key)
                    wait_secs = 0 if repeat else self.initial_wait_secs
                    self._start_grace_task(member, after.channel, initial_wait=wait_secs, repeat_offense=repeat)
            elif isinstance(after.channel, discord.VoiceChannel) and before.self_video != after.self_video:
                if after.self_video:
                    active_task = self._tasks.get(key)
                    if active_task is not None and not active_task.done():
                        self._schedule_confirm_clear(member, after.channel)
                    else:
                        self._recent_clear_at[key] = utc_now()
                        self.cancel_member(member.guild.id, member.id)
                elif await self.is_video_enforced(after.channel.id) and not await self.is_member_exempt(
                    member.guild.id, member
                ):
                    # Cancelled stability check — do NOT reset an already running grace countdown
                    self._cancel_confirm(key)
                    existing = self._tasks.get(key)
                    if existing is None or existing.done():
                        repeat = self._is_repeat_offender(key)
                        wait_secs = 0 if repeat else min(10, self.initial_wait_secs)
                        self._start_grace_task(member, after.channel, initial_wait=wait_secs, repeat_offense=repeat)

    async def enforce_channel_members(self, channel: discord.VoiceChannel) -> None:
        if not await self.is_video_enforced(channel.id):
            return
        for member in list(channel.members):
            if member.bot:
                continue
            key = (channel.guild.id, member.id)
            if await self.is_member_exempt(channel.guild.id, member):
                self.cancel_member(channel.guild.id, member.id)
                continue
            if member.voice and member.voice.self_video:
                active = self._tasks.get(key)
                if active is not None and not active.done():
                    self._schedule_confirm_clear(member, channel)
                continue

            self._cancel_confirm(key)
            if key not in self._tasks or self._tasks[key].done():
                repeat = self._is_repeat_offender(key)
                wait_secs = 0 if repeat else min(5, self.initial_wait_secs)
                self._start_grace_task(member, channel, initial_wait=wait_secs, repeat_offense=repeat)

    async def sweep_enforced_rooms(self) -> None:
        """Periodic check across all camera-enforced voice channels so no cam-off user slips through."""
        rooms = await self.db.get_all_rooms()
        enforced_channels: dict[int, discord.VoiceChannel] = {}
        for room in rooms:
            if not room.get("require_video"):
                continue
            ch = self.bot.get_channel(int(room["channel_id"]))
            if isinstance(ch, discord.VoiceChannel):
                enforced_channels[ch.id] = ch

        active_keys: set[tuple[int, int]] = set()
        for ch in enforced_channels.values():
            for m in list(ch.members):
                if not m.bot:
                    active_keys.add((ch.guild.id, m.id))

        for key in list(self._tasks.keys()):
            if key not in active_keys:
                self.cancel_member(key[0], key[1])

        for ch in enforced_channels.values():
            if ch.members:
                await self.enforce_channel_members(ch)

    async def reconcile_on_startup(self) -> None:
        await self.sweep_enforced_rooms()

    def _start_grace_task(
        self,
        member: discord.Member,
        channel: discord.VoiceChannel,
        initial_wait: int,
        repeat_offense: bool = False,
    ) -> None:
        key = (member.guild.id, member.id)
        self.cancel_member(member.guild.id, member.id)

        async def _runner() -> None:
            warn_msg: discord.Message | None = None
            try:
                if initial_wait > 0:
                    await asyncio.sleep(initial_wait)

                fresh_member = channel.guild.get_member(member.id) or member
                if (
                    not fresh_member.voice
                    or fresh_member.voice.channel is None
                    or fresh_member.voice.channel.id != channel.id
                    or fresh_member.voice.self_video
                ):
                    return
                if not await self.is_video_enforced(channel.id):
                    return

                gs = await self.db.get_guild_settings(channel.guild.id)
                base_grace = max(15, int(gs.get("video_grace_secs", 60)))
                grace_secs = min(base_grace, 20) if repeat_offense else base_grace
                disconnect_at = utc_now() + timedelta(seconds=grace_secs)

                if repeat_offense:
                    warn_embed = discord.Embed(
                        title="📹 Camera Turned Off Again",
                        description=(
                            f"Hey {fresh_member.mention}, **{channel.name}** requires your camera to stay **ON continuously**.\n"
                            f"Turn your camera back **ON** <t:{int(disconnect_at.timestamp())}:R> and keep it on, "
                            f"or I'll move you out so you can use a non-video study room."
                        ),
                        colour=discord.Colour.red(),
                    )
                else:
                    warn_embed = discord.Embed(
                        title="📹 Camera Required in This Room",
                        description=(
                            f"Hey {fresh_member.mention}, **{channel.name}** is a camera-only study room.\n"
                            f"Please turn your camera **ON** <t:{int(disconnect_at.timestamp())}:R> (and keep it on), "
                            f"or I'll gently disconnect you so you can join a non-video study room instead."
                        ),
                        colour=discord.Colour.orange(),
                    )
                warn_msg = await self._send_warning(channel, fresh_member, warn_embed)

                await asyncio.sleep(grace_secs)

                # Final check before disconnecting — if cam just flickered ON, verify it stays ON briefly
                fresh_member = channel.guild.get_member(member.id) or member
                if (
                    not fresh_member.voice
                    or fresh_member.voice.channel is None
                    or fresh_member.voice.channel.id != channel.id
                ):
                    return
                if fresh_member.voice.self_video and self.verify_on_secs > 0:
                    await asyncio.sleep(self.verify_on_secs)
                    fresh_member = channel.guild.get_member(member.id) or member
                    if (
                        not fresh_member.voice
                        or fresh_member.voice.channel is None
                        or fresh_member.voice.channel.id != channel.id
                    ):
                        return
                if fresh_member.voice.self_video:
                    self._recent_clear_at[key] = utc_now()
                    if warn_msg is not None:
                        ok_embed = discord.Embed(
                            title="✅ Camera Enabled",
                            description=f"Thanks {fresh_member.mention}! Please keep your camera on while studying here.",
                            colour=discord.Colour.brand_green(),
                        )
                        try:
                            await warn_msg.edit(embed=ok_embed)
                        except discord.HTTPException:
                            pass
                    return
                if not await self.is_video_enforced(channel.id):
                    return

                try:
                    await fresh_member.move_to(
                        None,
                        reason="Camera-only study room requires video to be enabled",
                    )
                except discord.HTTPException as exc:
                    logger.warning("Could not disconnect member %s from video room %s: %s", member.id, channel.id, exc)
                    return

                removed_embed = discord.Embed(
                    title="📹 Disconnected (Camera Off)",
                    description=(
                        f"{fresh_member.mention} was moved out of **{channel.name}** because camera-only mode is active.\n"
                        f"Turn on your camera and rejoin anytime, or study in a non-camera room!"
                    ),
                    colour=discord.Colour.brand_red(),
                )
                if warn_msg is not None:
                    try:
                        await warn_msg.edit(embed=removed_embed)
                    except discord.HTTPException:
                        pass
            except asyncio.CancelledError:
                fresh_member = channel.guild.get_member(member.id)
                if warn_msg is not None and fresh_member is not None:
                    if fresh_member.voice and fresh_member.voice.channel and fresh_member.voice.channel.id == channel.id and fresh_member.voice.self_video:
                        ok_embed = discord.Embed(
                            title="✅ Camera Enabled",
                            description=f"Thanks {fresh_member.mention}! Happy studying.",
                            colour=discord.Colour.brand_green(),
                        )
                    else:
                        ok_embed = discord.Embed(
                            title="👋 Camera Check Cleared",
                            description=f"{fresh_member.mention} left **{channel.name}**.",
                            colour=discord.Colour.light_grey(),
                        )
                    try:
                        await warn_msg.edit(embed=ok_embed)
                    except discord.HTTPException:
                        pass
                return
            finally:
                cur = self._tasks.get(key)
                if cur is asyncio.current_task():
                    self._tasks.pop(key, None)

        self._tasks[key] = asyncio.create_task(_runner())

    async def _send_warning(
        self,
        channel: discord.VoiceChannel,
        member: discord.Member,
        embed: discord.Embed,
    ) -> discord.Message | None:
        me = channel.guild.me
        if me and channel.permissions_for(me).send_messages:
            try:
                return await channel.send(content=member.mention, embed=embed)
            except discord.HTTPException:
                pass
        try:
            return await member.send(embed=embed)
        except discord.HTTPException:
            return None
