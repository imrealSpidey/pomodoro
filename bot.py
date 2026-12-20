from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from config import Config, load_config
from db.database import Database
from services.checkin_service import CheckInService
from services.jtc_manager import JTCManager
from services.personal_timer import PersonalTimerEngine
from services.study_tracker import StudyTracker
from services.timer_engine import TimerEngine
from services.video_watchdog import VideoWatchdog
from services.voice_audio import VoiceAudioService
from ui.checkin_view import (
    CheckInButton,
    StartLateButton,
    TaskLateButton,
    build_checkin_greeting_view,
    build_night_nudge_view,
    build_start_late_view,
    build_task_late_view,
)
from ui.setup_view import HubButton
from ui.timer_view import (
    PersonalButton,
    PomoButton,
    build_free_summary_view,
    build_individual_roster_view,
    build_join_prompt_view,
    build_personal_clock_view,
    build_phase_alert_view,
    build_timer_view,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("fmg_study_bot")

COGS = (
    "cogs.pomodoro_cog",
    "cogs.planner_cog",
    "cogs.stats_cog",
    "cogs.admin_cog",
)


class StudyBot(commands.Bot):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True
        intents.guild_messages = True
        # Note: message_content and members privileged intents are NOT required!

        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)
        self.cfg = cfg
        self.db = Database(cfg.db_path)
        self.audio = VoiceAudioService()
        self.tracker = StudyTracker(self.db)
        self.engine = TimerEngine(self, self.db, self.tracker, self.audio)
        self.personal = PersonalTimerEngine(self, self.db, self.tracker)
        self.jtc = JTCManager(self, self.db, self.engine, self.tracker)
        self.checkin = CheckInService(self, self.db)
        self.video_watchdog = VideoWatchdog(self, self.db)

        self.engine.view_factory = build_timer_view
        self.engine.on_individual_refresh = self.personal.refresh_room_roster
        self.personal.roster_view_factory = build_individual_roster_view
        self.personal.join_prompt_view_factory = build_join_prompt_view
        self.personal.phase_alert_view_factory = build_phase_alert_view
        self.personal.personal_clock_view_factory = build_personal_clock_view
        self.personal.free_summary_view_factory = build_free_summary_view
        self.checkin.checkin_view_factory = build_checkin_greeting_view
        self.checkin.night_nudge_view_factory = build_night_nudge_view
        self.checkin.start_late_view_factory = build_start_late_view
        self.checkin.task_late_view_factory = build_task_late_view

        self._ready_synced = False

    async def setup_hook(self) -> None:
        await self.db.connect()
        audio_ok, audio_msg = self.audio.probe_audio_status()
        if audio_ok:
            logger.info("Voice audio status: %s", audio_msg)
        else:
            logger.warning("Voice audio status: %s", audio_msg)

        # Register persistent DynamicItems so all buttons survive bot restarts
        self.add_dynamic_items(
            PomoButton,
            PersonalButton,
            CheckInButton,
            StartLateButton,
            TaskLateButton,
            HubButton,
        )

        for ext in COGS:
            await self.load_extension(ext)

        if self.cfg.dev_guild_id:
            guild_obj = discord.Object(id=self.cfg.dev_guild_id)
            self.tree.copy_global_to(guild=guild_obj)
            await self.tree.sync(guild=guild_obj)
            logger.info("Synced slash commands to dev guild %s", self.cfg.dev_guild_id)
        else:
            await self.tree.sync()
            logger.info("Synced global slash commands")

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s) across %s guild(s)", self.user, self.user.id if self.user else "?", len(self.guilds))
        if not self._ready_synced:
            self._ready_synced = True
            await self._reconcile_state()

    async def _reconcile_state(self) -> None:
        live_members_by_channel: dict[int, list[tuple[int, int]]] = {}
        rooms = await self.db.get_all_rooms()
        room_ids = {int(r["channel_id"]) for r in rooms}

        for guild in self.guilds:
            gs = await self.db.get_guild_settings(guild.id)
            hub_id = gs.get("jtc_hub_channel_id")
            for vc in guild.voice_channels:
                if vc.id in room_ids:
                    humans = [(guild.id, m.id) for m in vc.members if not m.bot]
                    if humans:
                        live_members_by_channel[vc.id] = humans
                elif hub_id and vc.id == int(hub_id):
                    for m in [m for m in vc.members if not m.bot]:
                        await self.jtc.handle_hub_join(m, vc)

        await self.tracker.reconcile_on_startup(live_members_by_channel)
        await self.engine.restore_all_rooms()
        await self.personal.restore_all_personal_timers()
        await self.video_watchdog.reconcile_on_startup()
        logger.info("Reconciled %s room(s) and live voice sessions.", len(rooms))

    async def close(self) -> None:
        if self.db.conn is not None:
            try:
                await self.tracker.checkpoint_all_live()
            except Exception:
                logger.debug("Error checkpointing active sessions during shutdown", exc_info=True)
            try:
                for room in await self.db.get_all_rooms():
                    self.engine.cleanup_room_runtime(int(room["channel_id"]))
                    self.personal.cleanup_room_runtime(int(room["channel_id"]))
                for (gid, uid) in list(self.personal._stage_tasks.keys()):
                    self.personal._cancel_stage_task(gid, uid)
                for (gid, uid) in list(self.personal._auto_start_tasks.keys()):
                    self.personal._cancel_auto_start_task(gid, uid)
            except Exception:
                logger.debug("Error cleaning up room runtimes during shutdown", exc_info=True)
            await self.db.close()
        await super().close()


async def main() -> None:
    cfg = load_config()
    if not cfg.discord_token or cfg.discord_token == "your_discord_bot_token_here":
        raise SystemExit(
            "Missing DISCORD_TOKEN! Copy .env.example to .env and paste your Discord Bot Token."
        )
    bot = StudyBot(cfg)
    async with bot:
        await bot.start(cfg.discord_token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
