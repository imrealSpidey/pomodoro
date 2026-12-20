from __future__ import annotations

import logging
from typing import Any

import discord

from db.database import Database
from services.study_tracker import StudyTracker
from services.timer_engine import TimerEngine

logger = logging.getLogger(__name__)


class JTCManager:
    """Manages Join-to-Create personal study VCs, friend access permissions, and cleanup."""

    def __init__(self, bot: discord.Client, db: Database, engine: TimerEngine, tracker: StudyTracker):
        self.bot = bot
        self.db = db
        self.engine = engine
        self.tracker = tracker
        self.engine.on_empty_temporary_room = self.cleanup_empty_room
        self.creating_channels: set[int] = set()

    async def handle_hub_join(self, member: discord.Member, hub_channel: discord.VoiceChannel) -> None:
        """Create a personal study VC for member (or move them into their existing personal VC)."""
        guild = member.guild
        gs = await self.db.get_guild_settings(guild.id)

        # If user already owns a temporary room in this guild, move them there instead of spawning duplicates
        rooms = await self.db.get_guild_rooms(guild.id)
        for room in rooms:
            if room["is_temporary"] and room.get("owner_id") == member.id:
                existing_ch = guild.get_channel(int(room["channel_id"]))
                if isinstance(existing_ch, discord.VoiceChannel):
                    try:
                        await member.move_to(existing_ch, reason="Returning to existing personal study room")
                        return
                    except discord.HTTPException:
                        pass

        locked_by_default = bool(gs.get("jtc_default_locked", 1))
        category: discord.CategoryChannel | None = None
        if gs.get("jtc_category_id"):
            cat = guild.get_channel(int(gs["jtc_category_id"]))
            if isinstance(cat, discord.CategoryChannel):
                category = cat
        if category is None:
            category = hub_channel.category

        me = guild.me
        base_perms = category.permissions_for(me) if (me and category) else (me.guild_permissions if me else None)
        if me is None or base_perms is None or not base_perms.manage_channels:
            logger.warning("Missing Manage Channels permission to create JTC VC in guild %s", guild.id)
            await self._notify_jtc_error(
                guild,
                hub_channel,
                "⚠️ I need the **Manage Channels** permission to create personal study rooms!",
            )
            return

        if not base_perms.move_members:
            logger.warning("Missing Move Members permission for JTC in guild %s", guild.id)
            await self._notify_jtc_error(
                guild,
                hub_channel,
                "⚠️ I need the **Move Members** permission to move you into your personal study room!",
            )
            return

        # Only include permissions in `me`'s overwrite that `me` actually holds to avoid 403 errors
        me_overwrite_kwargs: dict[str, bool] = {"view_channel": True, "connect": True}
        for perm_name in ("speak", "manage_channels", "move_members", "send_messages", "embed_links", "attach_files", "manage_messages"):
            if base_perms.administrator or getattr(base_perms, perm_name, False):
                me_overwrite_kwargs[perm_name] = True

        overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
            me: discord.PermissionOverwrite(**me_overwrite_kwargs),
            member: discord.PermissionOverwrite(
                view_channel=True,
                connect=True,
                speak=True,
                send_messages=True,
            ),
        }
        if locked_by_default:
            overwrites[guild.default_role] = discord.PermissionOverwrite(
                view_channel=True,
                connect=False,
            )

        base_name = f"{member.display_name[:18]}'s Study"
        try:
            new_vc = await guild.create_voice_channel(
                name=base_name,
                category=category,
                overwrites=overwrites,
                reason=f"Join-to-Create personal study VC for {member.display_name}",
            )
        except discord.HTTPException as exc:
            logger.warning("Failed to create JTC VC for %s: %s", member.id, exc)
            await self._notify_jtc_error(
                guild,
                hub_channel,
                f"⚠️ Could not create your personal study room (`{exc}`). Check my **Manage Channels** permission.",
            )
            return

        self.creating_channels.add(new_vc.id)
        try:
            await self.db.create_room(
                channel_id=new_vc.id,
                guild_id=guild.id,
                room_name=base_name,
                notification_channel_id=None,  # Built-in Text-in-Voice chat
                focus_mins=50,
                break_mins=10,
                auto_start=True,
                voice_alerts=True,
                rename_channel=True,
                is_temporary=True,
                owner_id=member.id,
                is_locked=locked_by_default,
            )
            try:
                await member.move_to(new_vc, reason="Moving into personal study room")
            except discord.HTTPException as exc:
                logger.warning("Failed to move %s into JTC VC %s: %s", member.id, new_vc.id, exc)
                await self.db.delete_room(new_vc.id)
                try:
                    await new_vc.delete(reason="Owner could not be moved into JTC room")
                except discord.HTTPException:
                    pass
                return

            logger.info("Created JTC personal study VC %s (%s) for %s", new_vc.name, new_vc.id, member.display_name)
            await self.tracker.handle_voice_join(guild.id, member.id, new_vc.id, "idle")
            await self.engine.start_room(new_vc.id, channel=new_vc, welcome_owner_id=member.id)
        finally:
            self.creating_channels.discard(new_vc.id)

    async def _notify_jtc_error(
        self,
        guild: discord.Guild,
        hub_channel: discord.VoiceChannel,
        message: str,
    ) -> None:
        gs = await self.db.get_guild_settings(guild.id)
        for cid in (hub_channel.id, gs.get("planner_channel_id"), gs.get("checkin_channel_id")):
            if not cid:
                continue
            ch = guild.get_channel(int(cid))
            if ch is not None and guild.me and ch.permissions_for(guild.me).send_messages:
                try:
                    await ch.send(message)
                    return
                except discord.HTTPException:
                    pass

    async def set_allowed_friends(
        self,
        channel: discord.VoiceChannel,
        friend_ids: list[int],
    ) -> list[int]:
        room = await self.db.get_room(channel.id)
        if room is None:
            return []
        owner_id = room.get("owner_id")
        clean_ids = sorted({int(uid) for uid in friend_ids if int(uid) != owner_id})
        await self.db.set_room_allowed_users(channel.id, clean_ids)

        overwrites = dict(channel.overwrites)
        guild = channel.guild
        me = guild.me

        # Remove previous non-owner, non-bot member overwrites
        for target in list(overwrites.keys()):
            if isinstance(target, discord.Member):
                if target.id == owner_id or (me and target.id == me.id) or target.bot:
                    continue
                if target.id not in clean_ids:
                    overwrites.pop(target, None)

        for uid in clean_ids:
            m = guild.get_member(uid)
            if m is not None and not m.bot:
                overwrites[m] = discord.PermissionOverwrite(
                    view_channel=True,
                    connect=True,
                    speak=True,
                    send_messages=True,
                )

        try:
            await channel.edit(overwrites=overwrites, reason="Updated allowed study friends")
        except discord.HTTPException as exc:
            logger.warning("Could not update overwrites on JTC room %s: %s", channel.id, exc)
        return clean_ids

    async def toggle_lock(self, channel: discord.VoiceChannel) -> bool:
        room = await self.db.get_room(channel.id)
        if room is None:
            return False
        new_locked = not bool(room["is_locked"])
        await self.db.update_room(channel.id, is_locked=int(new_locked))

        overwrites = dict(channel.overwrites)
        default_role = channel.guild.default_role
        if new_locked:
            overwrites[default_role] = discord.PermissionOverwrite(view_channel=True, connect=False)
        else:
            overwrites.pop(default_role, None)

        try:
            await channel.edit(overwrites=overwrites, reason="Toggled personal room privacy")
        except discord.HTTPException as exc:
            logger.warning("Failed to toggle lock on %s: %s", channel.id, exc)

        await self.engine.refresh_status_message(channel.id, repost=False, ping_members=False)
        return new_locked

    async def rename_personal_room(self, channel: discord.VoiceChannel, new_base_name: str) -> None:
        clean = new_base_name.strip()[:45]
        if not clean:
            return
        room = await self.db.update_room(channel.id, room_name=clean)
        if room is None:
            return
        from services.timer_engine import format_vc_status_name
        self.engine.rename_limiter.schedule_rename(channel, format_vc_status_name(room))
        await self.engine.refresh_status_message(channel.id, repost=False, ping_members=False)

    async def handle_owner_leave(self, channel: discord.VoiceChannel, leaving_user_id: int) -> None:
        room = await self.db.get_room(channel.id)
        if room is None or not room["is_temporary"]:
            return
        if room.get("owner_id") != leaving_user_id:
            return

        remaining = [m for m in channel.members if not m.bot and m.id != leaving_user_id]
        if not remaining:
            return

        new_owner = remaining[0]
        await self.db.update_room(channel.id, owner_id=new_owner.id)
        overwrites = dict(channel.overwrites)
        overwrites[new_owner] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=True,
            send_messages=True,
        )
        try:
            await channel.edit(overwrites=overwrites, reason="Transferred personal study room host")
        except discord.HTTPException:
            pass
        try:
            await channel.send(f"👑 {new_owner.mention} is now the host of this study room.")
        except discord.HTTPException:
            pass
        await self.engine.refresh_status_message(channel.id, repost=False, ping_members=False)

    async def cleanup_empty_room(self, channel_id: int) -> None:
        room = await self.db.get_room(channel_id)
        if room is None:
            return
        self.engine.cleanup_room_runtime(channel_id)
        await self.tracker.checkpoint_room(channel_id, room["state"], "idle")

        # Close any stale session rows referencing this channel
        stale = await self.db.get_channel_active_sessions(channel_id)
        for s in stale:
            await self.tracker.handle_voice_leave(int(s["guild_id"]), int(s["user_id"]))
        await self.db.clear_channel_personal_timers(channel_id)

        await self.db.delete_room(channel_id)
        ch = self.bot.get_channel(channel_id)
        if not isinstance(ch, discord.VoiceChannel):
            guild = self.bot.get_guild(int(room["guild_id"]))
            if guild is not None:
                try:
                    fetched = await guild.fetch_channel(channel_id)
                    if isinstance(fetched, discord.VoiceChannel):
                        ch = fetched
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    ch = None
        if isinstance(ch, discord.VoiceChannel):
            try:
                await ch.delete(reason="Personal study room empty after grace period")
            except discord.HTTPException as exc:
                logger.debug("Could not delete empty JTC room %s: %s", channel_id, exc)

    async def sweep_empty_temp_rooms(self) -> None:
        """Safety net: remove any temporary JTC rooms that are empty and idle/untracked."""
        rooms = await self.db.get_all_rooms()
        for room in rooms:
            if not room.get("is_temporary"):
                continue
            cid = int(room["channel_id"])
            if cid in self.creating_channels or cid in self.engine._grace_tasks:
                continue
            ch = self.bot.get_channel(cid)
            if ch is None:
                await self.cleanup_empty_room(cid)
            elif isinstance(ch, discord.VoiceChannel) and not any(not m.bot for m in ch.members):
                await self.cleanup_empty_room(cid)
