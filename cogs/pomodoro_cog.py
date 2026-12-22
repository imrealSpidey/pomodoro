from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.syllabus import (
    filter_subject_choices,
    filter_topic_choices,
    format_subject_topic,
    infer_subject_from_topic,
    normalize_subject,
)

if TYPE_CHECKING:
    from bot import StudyBot

logger = logging.getLogger(__name__)


class PomodoroCog(commands.Cog):
    def __init__(self, bot: StudyBot):
        self.bot = bot

    async def cog_load(self) -> None:
        self.jtc_sweeper_loop.start()
        self.video_watchdog_loop.start()

    async def cog_unload(self) -> None:
        self.jtc_sweeper_loop.cancel()
        self.video_watchdog_loop.cancel()

    @tasks.loop(minutes=1)
    async def jtc_sweeper_loop(self) -> None:
        try:
            await self.bot.jtc.sweep_empty_temp_rooms()
        except Exception:
            logger.exception("Error in jtc_sweeper_loop")

    @jtc_sweeper_loop.before_loop
    async def _before_jtc_sweep(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=20)
    async def video_watchdog_loop(self) -> None:
        try:
            await self.bot.video_watchdog.sweep_enforced_rooms()
        except Exception:
            logger.exception("Error in video_watchdog_loop")

    @video_watchdog_loop.before_loop
    async def _before_video_watchdog_sweep(self) -> None:
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        # Enforce camera-only rooms on both channel joins and self_video toggles
        try:
            await self.bot.video_watchdog.handle_voice_update(member, before, after)
        except Exception:
            logger.exception("Error in video_watchdog.handle_voice_update for %s", member.id)

        if before.channel == after.channel:
            return

        guild = member.guild

        # Trigger automatic wake-up check-in on VC join (non-blocking)
        if after.channel is not None:
            asyncio.create_task(self.bot.checkin.maybe_trigger_checkin(guild, member))

        # Handle leaving old channel (flush tracker BEFORE deleting personal_study_timers row!)
        if before.channel is not None and isinstance(before.channel, discord.VoiceChannel):
            try:
                if before.channel.id not in self.bot.jtc.creating_channels:
                    before_room = await self.bot.db.get_room(before.channel.id)
                    if before_room is not None:
                        await self.bot.tracker.handle_voice_leave(guild.id, member.id)
                        if before_room.get("timer_mode", "individual") == "individual":
                            await self.bot.personal.handle_member_left(guild.id, member.id, before.channel.id)
                        if before_room["is_temporary"]:
                            await self.bot.jtc.handle_owner_leave(before.channel, member.id)
                        await self.bot.engine.handle_member_left_room(before.channel)
            except Exception:
                logger.exception("Error handling voice leave for %s in %s", member.id, before.channel.id)

        # Handle joining new channel
        if after.channel is not None and isinstance(after.channel, discord.VoiceChannel):
            try:
                gs = await self.bot.db.get_guild_settings(guild.id)
                hub_id = gs.get("jtc_hub_channel_id")
                if hub_id and after.channel.id == int(hub_id):
                    await self.bot.jtc.handle_hub_join(member, after.channel)
                    return

                if after.channel.id not in self.bot.jtc.creating_channels:
                    after_room = await self.bot.db.get_room(after.channel.id)
                    if after_room is not None:
                        await self.bot.tracker.handle_voice_join(
                            guild.id,
                            member.id,
                            after.channel.id,
                            after_room["state"],
                        )
                        if after_room.get("timer_mode", "individual") == "individual":
                            await self.bot.personal.handle_member_joined(member, after.channel)
                        else:
                            await self.bot.engine.handle_member_joined_room(after.channel)
                    else:
                        logger.debug(
                            "Member %s joined unregistered VC %s (%s); run /setup to attach a Pomodoro timer.",
                            member.id,
                            after.channel.name,
                            after.channel.id,
                        )
            except Exception:
                logger.exception("Error handling voice join for %s in %s", member.id, after.channel.id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if isinstance(channel, discord.VoiceChannel):
            self.bot.video_watchdog.cancel_channel(channel.id)
            room = await self.bot.db.get_room(channel.id)
            if room is not None:
                self.bot.engine.cleanup_room_runtime(channel.id)
                self.bot.personal.cleanup_room_runtime(channel.id)
                stale = await self.bot.db.get_channel_active_sessions(channel.id)
                for s in stale:
                    await self.bot.tracker.handle_voice_leave(int(s["guild_id"]), int(s["user_id"]))
                await self.bot.db.clear_channel_personal_timers(channel.id)
                await self.bot.db.delete_room(channel.id)

    @app_commands.command(name="timer", description="Show the current study room's Pomodoro timer and controls.")
    @app_commands.describe(channel="Optional study voice channel (defaults to the voice channel you are in)")
    @app_commands.guild_only()
    async def cmd_timer(
        self,
        interaction: discord.Interaction,
        channel: discord.VoiceChannel | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return

        target_ch = channel
        if target_ch is None and interaction.user.voice and isinstance(interaction.user.voice.channel, discord.VoiceChannel):
            target_ch = interaction.user.voice.channel

        if target_ch is None:
            rooms = await self.bot.db.get_guild_rooms(interaction.guild.id)
            visible = [
                r for r in rooms
                if (ch := interaction.guild.get_channel(int(r["channel_id"])))
                and isinstance(ch, discord.VoiceChannel)
                and ch.permissions_for(interaction.user).connect
            ]
            if not visible:
                await interaction.response.send_message(
                    "No study rooms are set up yet! Ask an admin to run `/setup`.",
                    ephemeral=True,
                )
                return
            lines = [f"• <#{r['channel_id']}> — `{r['focus_mins']}/{r['break_mins']}` ({r['state'].upper()})" for r in visible]
            embed = discord.Embed(
                title="📚 Available Study Rooms",
                description="Join any voice channel below to start studying:\n\n" + "\n".join(lines),
                colour=discord.Colour.blurple(),
            )
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        room = await self.bot.db.get_room(target_ch.id)
        if room is None:
            await interaction.response.send_message(
                f"{target_ch.mention} doesn't have a Pomodoro timer attached.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if room.get("timer_mode", "individual") == "individual":
            pt = await self.bot.db.get_personal_timer(interaction.guild.id, interaction.user.id)
            if pt is not None and int(pt["channel_id"]) == int(room["channel_id"]):
                p_payload = await self.bot.personal.build_personal_clock_payload(
                    interaction.guild.id, interaction.user.id, pt=pt
                )
                if p_payload is not None:
                    kwargs_p: dict = {"embed": p_payload["embed"], "view": p_payload["view"], "ephemeral": True}
                    if p_payload.get("file") is not None:
                        kwargs_p["file"] = p_payload["file"]
                    await interaction.followup.send(**kwargs_p)
                    return
            payload = await self.bot.personal.build_roster_payload(room)
            await interaction.followup.send(embed=payload["embed"], view=payload["view"], ephemeral=True)
        else:
            payload = await self.bot.engine.build_status_payload(room, ping_members=False)
            kwargs: dict = {"embed": payload["embed"], "view": payload["view"], "ephemeral": True}
            if payload["file"] is not None:
                kwargs["file"] = payload["file"]
            await interaction.followup.send(**kwargs)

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

    @app_commands.command(name="subject", description="Set or clear what subject & topic you are studying in voice chat.")
    @app_commands.describe(
        subject="Subject (leave both blank to clear)",
        topic="Optional chapter / topic (supports custom topics)",
    )
    @app_commands.autocomplete(subject=_ac_subject, topic=_ac_topic)
    @app_commands.guild_only()
    async def cmd_subject(
        self,
        interaction: discord.Interaction,
        subject: app_commands.Range[str, 1, 80] | None = None,
        topic: app_commands.Range[str, 1, 80] | None = None,
    ) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return

        clean_subj: str | None = None
        clean_topic: str | None = topic.strip()[:80] if (topic and topic.strip()) else None

        if subject and subject.strip():
            clean_subj = normalize_subject(subject) or subject.strip()[:80]
        elif clean_topic:
            clean_subj = infer_subject_from_topic(clean_topic) or "General / Mixed"

        if clean_subj and clean_topic:
            clean_topic, _ = await self.bot.db.add_or_use_custom_topic(
                interaction.guild.id, clean_subj, clean_topic, interaction.user.id
            )

        await self.bot.tracker.set_subject(
            interaction.guild.id,
            interaction.user.id,
            clean_subj,
            topic=clean_topic,
            linked_task_id=None,
            credit_existing_focus=True,
        )
        if interaction.user.voice and interaction.user.voice.channel:
            room = await self.bot.db.get_room(interaction.user.voice.channel.id)
            if room is not None:
                if room.get("timer_mode", "individual") == "individual":
                    await self.bot.db.update_personal_timer(
                        interaction.guild.id, interaction.user.id, linked_task_id=None
                    )
                await self.bot.engine.refresh_status_message(
                    interaction.user.voice.channel.id,
                    repost=False,
                    ping_members=False,
                )
                if room.get("timer_mode", "individual") == "individual":
                    await self.bot.personal.refresh_personal_clock(
                        interaction.guild.id, interaction.user.id
                    )
        if clean_subj:
            lbl = format_subject_topic(clean_subj, clean_topic)
            msg = f"📚 Study subject set to **{lbl}**."
        else:
            msg = "🧹 Study subject cleared."
        await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot: StudyBot) -> None:
    await bot.add_cog(PomodoroCog(bot))
