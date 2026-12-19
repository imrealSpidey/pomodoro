from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date_str

if TYPE_CHECKING:
    from bot import StudyBot

PRESETS: list[tuple[int, int, str]] = [
    (25, 5, "25/5 Classic"),
    (50, 10, "50/10 FMG Standard"),
    (60, 10, "60/10 Deep Block"),
    (90, 15, "90/15 Marathon"),
]


class PresetPickerView(discord.ui.View):
    def __init__(self, bot: StudyBot, channel_id: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.channel_id = channel_id

        for focus_m, break_m, label in PRESETS:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)

            async def _cb(interaction: discord.Interaction, f=focus_m, b=break_m, lbl=label) -> None:
                await interaction.response.defer(ephemeral=True)
                await self.bot.engine.update_preset(self.channel_id, f, b)
                await interaction.edit_original_response(
                    content=f"⏱️ Timer updated to **{lbl}** (`{f}m focus / {b}m break`).",
                    view=None,
                )

            btn.callback = _cb
            self.add_item(btn)

        custom_btn = discord.ui.Button(label="⚙️ Custom...", style=discord.ButtonStyle.secondary)

        async def _custom_cb(interaction: discord.Interaction) -> None:
            from ui.modals import CustomPomodoroModal
            await interaction.response.send_modal(CustomPomodoroModal(self.bot, self.channel_id))

        custom_btn.callback = _custom_cb
        self.add_item(custom_btn)


class SubjectQuickView(discord.ui.View):
    """Lets students 1-click pick a pending Today's To-Do task as their VC subject, or type custom."""

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        channel_id: int,
        pending_tasks: list[dict[str, Any]],
    ):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.channel_id = channel_id

        if pending_tasks:
            options = [
                discord.SelectOption(
                    label=t["title"][:95],
                    description=f"Link to {t['task_type'].upper()} task",
                    value=f"{t['id']}|{t['title'][:40]}",
                )
                for t in pending_tasks[:20]
            ]
            select = discord.ui.Select(placeholder="Pick a task from Today's To-Do list...", options=options)

            async def _sel_cb(interaction: discord.Interaction) -> None:
                raw = select.values[0]
                tid_s, subj = raw.split("|", 1)
                await self.bot.tracker.set_subject(self.guild_id, interaction.user.id, subj, linked_task_id=int(tid_s))
                await self.bot.db.update_plan_task(int(tid_s), status="in_progress")
                await self.bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
                await interaction.response.edit_message(
                    content=f"📚 Now studying **{subj}** (marked In Progress in your To-Do!).",
                    view=None,
                )

            select.callback = _sel_cb
            self.add_item(select)

    @discord.ui.button(label="✍️ Type Custom Subject", style=discord.ButtonStyle.primary, row=1)
    async def custom_subj(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import SubjectModal
        await interaction.response.send_modal(SubjectModal(self.bot, self.guild_id, self.channel_id))

    @discord.ui.button(label="🧹 Clear Subject", style=discord.ButtonStyle.secondary, row=1)
    async def clear_subj(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.bot.tracker.set_subject(self.guild_id, interaction.user.id, None)
        await self.bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
        await interaction.response.edit_message(content="🧹 Study subject cleared.", view=None)


class FriendAccessView(discord.ui.View):
    def __init__(self, bot: StudyBot, channel: discord.VoiceChannel, current_friend_ids: list[int]):
        super().__init__(timeout=180)
        self.bot = bot
        self.channel = channel

        defaults = [discord.Object(id=uid) for uid in current_friend_ids[:20]]
        user_select = discord.ui.UserSelect(
            placeholder="Select friends allowed to join this personal VC...",
            min_values=0,
            max_values=20,
            default_values=defaults,
        )

        async def _on_select(interaction: discord.Interaction) -> None:
            selected_ids = [u.id for u in user_select.values if not u.bot]
            await interaction.response.defer(ephemeral=True)
            saved = await self.bot.jtc.set_allowed_friends(self.channel, selected_ids)
            if saved:
                mentions = ", ".join(f"<@{uid}>" for uid in saved)
                msg = f"👥 Allowed friends updated: {mentions}"
            else:
                msg = "👥 Cleared invited friend list (only you can join while room is locked)."
            await interaction.edit_original_response(content=msg, view=None)

        user_select.callback = _on_select
        self.add_item(user_select)


class PomoButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^pomo:(?P<action>[a-z]+):(?P<channel_id>\d+)$",
):
    def __init__(
        self,
        action: str,
        channel_id: int,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.channel_id = channel_id
        if item is None:
            item = discord.ui.Button(label=label, style=style, custom_id=f"pomo:{action}:{channel_id}")
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> PomoButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            channel_id=int(match.group("channel_id")),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        room = await bot.db.get_room(self.channel_id)
        if room is None:
            await interaction.response.send_message("This study room no longer exists.", ephemeral=True)
            return

        action = self.action
        member = interaction.user

        # Student personal actions (allowed for anyone)
        if action == "subject":
            gs = await bot.db.get_guild_settings(interaction.guild.id)
            today_str = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
            plan = await bot.db.get_daily_plan(interaction.guild.id, member.id, today_str)
            tasks = await bot.db.get_plan_tasks(int(plan["id"])) if plan else []
            pending = [t for t in tasks if t["status"] in ("pending", "in_progress")]
            view = SubjectQuickView(bot, interaction.guild.id, self.channel_id, pending)
            await interaction.response.send_message(
                "📚 Pick a task from your To-Do list or enter a custom subject:",
                view=view,
                ephemeral=True,
            )
            return

        if action == "ping":
            prefs = await bot.db.get_user_prefs(member.id)
            new_val = 0 if prefs.get("ping_on_stage", 1) else 1
            await bot.db.update_user_prefs(member.id, ping_on_stage=new_val)
            txt = (
                "🔔 Stage transition pings are now **ON** for you."
                if new_val
                else "🔕 Stage transition pings are now **OFF** for you (VC audio chime remains unchanged)."
            )
            await interaction.response.send_message(txt, ephemeral=True)
            return

        if action == "todo":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if action == "report":
            from ui.profile_view import ProfileReportView, build_profile_report_embed
            embed, _ = await build_profile_report_embed(bot, interaction.guild, member, member)
            view = ProfileReportView(bot, interaction.guild, member, member)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return

        # Host-only JTC actions
        if action in ("friends", "lock", "rename", "cam", "chime"):
            is_owner = room.get("owner_id") and int(room["owner_id"]) == member.id
            if not (is_owner or member.guild_permissions.administrator or member.guild_permissions.manage_channels):
                await interaction.response.send_message(
                    f"Only the room host (<@{room.get('owner_id')}>) or an admin can manage room access.",
                    ephemeral=True,
                )
                return
            vc = interaction.guild.get_channel(self.channel_id)
            if not isinstance(vc, discord.VoiceChannel):
                await interaction.response.send_message("Voice channel not found.", ephemeral=True)
                return

            if action == "friends":
                allowed = await bot.db.get_room_allowed_users(self.channel_id)
                view = FriendAccessView(bot, vc, allowed)
                await interaction.response.send_message(
                    "👥 Select which friends can join your personal study room:",
                    view=view,
                    ephemeral=True,
                )
                return
            if action == "lock":
                await interaction.response.defer(ephemeral=True)
                locked = await bot.jtc.toggle_lock(vc)
                msg = "🔒 Room is now **Locked (Invited Friends Only)**." if locked else "🔓 Room is now **Open** to server members."
                await interaction.followup.send(msg, ephemeral=True)
                return
            if action == "rename":
                from ui.modals import RenameRoomModal
                modal = RenameRoomModal(bot, vc)
                modal.room_name.default = room["room_name"]
                await interaction.response.send_modal(modal)
                return
            if action == "cam":
                from services.timer_engine import format_vc_status_name
                await interaction.response.defer(ephemeral=True)
                new_cam = 0 if room.get("require_video") else 1
                updated = await bot.db.update_room(self.channel_id, require_video=new_cam)
                if updated and updated["rename_channel"]:
                    bot.engine.rename_limiter.schedule_rename(vc, format_vc_status_name(updated))
                if new_cam:
                    await bot.video_watchdog.enforce_channel_members(vc)
                    msg = "📹 **Camera-Only mode ON** for this room (members without video will be warned)."
                else:
                    bot.video_watchdog.cancel_channel(self.channel_id)
                    msg = "📹 **Camera-Only mode OFF** for this room."
                await bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
                await interaction.followup.send(msg, ephemeral=True)
                return
            if action == "chime":
                await interaction.response.defer(ephemeral=True)
                new_val = 0 if room.get("voice_alerts", 1) else 1
                await bot.db.update_room(self.channel_id, voice_alerts=new_val)
                await bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
                msg = "🔊 **Voice chimes ON** for this room." if new_val else "🔇 **Voice chimes OFF** for this room."
                await interaction.followup.send(msg, ephemeral=True)
                return

        # Room Pomodoro controls
        if not await bot.engine.can_control_room(room, member):
            await interaction.response.send_message(
                "Join this voice channel (or ask an admin) to control its timer!",
                ephemeral=True,
            )
            return

        if action == "preset":
            await interaction.response.send_message(
                "⏱️ Choose a Pomodoro preset or set custom minutes:",
                view=PresetPickerView(bot, self.channel_id),
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        if action == "toggle":
            state = room["state"]
            if state == "idle":
                await bot.engine.start_room(self.channel_id)
                await interaction.followup.send("▶️ Pomodoro timer started!", ephemeral=True)
            elif state in ("focus", "break"):
                await bot.engine.pause_room(self.channel_id)
                await interaction.followup.send("⏸️ Timer paused.", ephemeral=True)
            elif state == "paused":
                await bot.engine.resume_room(self.channel_id)
                await interaction.followup.send("▶️ Timer resumed!", ephemeral=True)
        elif action == "reset":
            await bot.engine.stop_to_idle(self.channel_id)
            await interaction.followup.send("⏹️ Timer reset to ready.", ephemeral=True)
        elif action == "skip":
            await bot.engine.skip_stage(self.channel_id)
            await interaction.followup.send("⏭️ Skipped to next stage.", ephemeral=True)


def build_timer_view(room: dict[str, Any]) -> discord.ui.View:
    cid = int(room["channel_id"])
    state = room["state"]
    view = discord.ui.View(timeout=None)

    if state == "idle":
        toggle_label, toggle_style = "▶ Start", discord.ButtonStyle.success
    elif state == "paused":
        toggle_label, toggle_style = "▶ Resume", discord.ButtonStyle.success
    else:
        toggle_label, toggle_style = "⏸ Pause", discord.ButtonStyle.secondary

    # Row 0: Timer controls
    view.add_item(PomoButton("toggle", cid, label=toggle_label, style=toggle_style, row=0))
    view.add_item(PomoButton("reset", cid, label="⏹ Reset", style=discord.ButtonStyle.danger, row=0))
    view.add_item(PomoButton("skip", cid, label="⏭ Skip", style=discord.ButtonStyle.secondary, row=0))
    view.add_item(PomoButton("preset", cid, label="⏱️ Preset", style=discord.ButtonStyle.primary, row=0))

    # Row 1: Student actions
    view.add_item(PomoButton("subject", cid, label="📚 Subject", style=discord.ButtonStyle.primary, row=1))
    view.add_item(PomoButton("ping", cid, label="🔔 Pings", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PomoButton("todo", cid, label="🗓️ My To-Do", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PomoButton("report", cid, label="👤 Report", style=discord.ButtonStyle.secondary, row=1))

    # Row 2: Join-to-Create Personal Host controls
    if room.get("is_temporary"):
        lock_lbl = "🔓 Open Room" if room.get("is_locked") else "🔒 Lock Room"
        cam_lbl = "📹 Cam: ON" if room.get("require_video") else "📹 Cam: OFF"
        chime_lbl = "🔊 Chime: ON" if room.get("voice_alerts", 1) else "🔇 Chime: OFF"
        view.add_item(PomoButton("friends", cid, label="👥 Invite Friends", style=discord.ButtonStyle.success, row=2))
        view.add_item(PomoButton("lock", cid, label=lock_lbl, style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("cam", cid, label=cam_lbl, style=discord.ButtonStyle.primary if room.get("require_video") else discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("chime", cid, label=chime_lbl, style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("rename", cid, label="✏️ Rename", style=discord.ButtonStyle.secondary, row=2))

    return view
