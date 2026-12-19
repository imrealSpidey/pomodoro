from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

import discord

from db.database import Database, utc_now

logger = logging.getLogger(__name__)


class VideoWatchdog:
    """Enforces camera-on study rooms with a friendly warning and configurable grace period."""

    def __init__(self, bot: discord.Client, db: Database, initial_wait_secs: int = 15):
        self.bot = bot
        self.db = db
        self.initial_wait_secs = initial_wait_secs
        self._tasks: dict[tuple[int, int], asyncio.Task] = {}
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

    def cancel_member(self, guild_id: int, user_id: int) -> None:
        task = self._tasks.pop((guild_id, user_id), None)
        if task is not None and not task.done():
            task.cancel()

    def cancel_channel(self, channel_id: int) -> None:
        ch = self.bot.get_channel(channel_id)
        if not isinstance(ch, discord.VoiceChannel):
            return
        for m in ch.members:
            self.cancel_member(ch.guild.id, m.id)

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
                    self._start_grace_task(member, after.channel, initial_wait=self.initial_wait_secs)
            elif isinstance(after.channel, discord.VoiceChannel) and before.self_video != after.self_video:
                if after.self_video:
                    self.cancel_member(member.guild.id, member.id)
                elif await self.is_video_enforced(after.channel.id) and not await self.is_member_exempt(
                    member.guild.id, member
                ):
                    existing = self._tasks.get(key)
                    if existing is None or existing.done():
                        self._start_grace_task(member, after.channel, initial_wait=min(10, self.initial_wait_secs))

    async def enforce_channel_members(self, channel: discord.VoiceChannel) -> None:
        if not await self.is_video_enforced(channel.id):
            return
        for member in list(channel.members):
            if member.bot or not member.voice or member.voice.self_video:
                continue
            if await self.is_member_exempt(channel.guild.id, member):
                continue
            key = (channel.guild.id, member.id)
            if key not in self._tasks or self._tasks[key].done():
                self._start_grace_task(member, channel, initial_wait=min(10, self.initial_wait_secs))

    async def reconcile_on_startup(self) -> None:
        rooms = await self.db.get_all_rooms()
        for room in rooms:
            if not room.get("require_video"):
                continue
            ch = self.bot.get_channel(int(room["channel_id"]))
            if isinstance(ch, discord.VoiceChannel):
                await self.enforce_channel_members(ch)

    def _start_grace_task(self, member: discord.Member, channel: discord.VoiceChannel, initial_wait: int) -> None:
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
                grace_secs = max(15, int(gs.get("video_grace_secs", 60)))
                disconnect_at = utc_now() + timedelta(seconds=grace_secs)

                warn_embed = discord.Embed(
                    title="📹 Camera Required in This Room",
                    description=(
                        f"Hey {fresh_member.mention}, **{channel.name}** is a camera-only study room.\n"
                        f"Please turn your camera **ON** <t:{int(disconnect_at.timestamp())}:R>, "
                        f"or I'll gently disconnect you so you can join a non-video study room instead."
                    ),
                    colour=discord.Colour.orange(),
                )
                warn_msg = await self._send_warning(channel, fresh_member, warn_embed)

                await asyncio.sleep(grace_secs)

                # Final check before disconnecting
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
