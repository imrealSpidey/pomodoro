from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date_str, utc_now
from services.duration_parser import format_minutes
from services.scheduler import task_is_timed, task_remaining_mins
from services.syllabus import (
    FULL_SUBJECT_LABEL,
    SUBJECTS,
    build_topic_dropdown_choices,
    format_subject_topic,
    normalize_subject,
)

if TYPE_CHECKING:
    from bot import StudyBot

PRESETS: list[tuple[int, int, str]] = [
    (25, 5, "25/5 Classic"),
    (50, 10, "50/10 FMG Standard"),
    (60, 10, "60/10 Deep Block"),
    (90, 15, "90/15 Marathon"),
]


class PresetPickerView(discord.ui.View):
    def __init__(self, bot: StudyBot, channel_id: int, is_personal: bool = False):
        super().__init__(timeout=120)
        self.bot = bot
        self.channel_id = channel_id
        self.is_personal = is_personal

        for focus_m, break_m, label in PRESETS:
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)

            async def _cb(interaction: discord.Interaction, f=focus_m, b=break_m, lbl=label) -> None:
                await interaction.response.defer(ephemeral=True)
                if self.is_personal and interaction.guild is not None:
                    await self.bot.personal.update_user_preset(interaction.guild.id, interaction.user.id, f, b)
                else:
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
            await interaction.response.send_modal(CustomPomodoroModal(self.bot, self.channel_id, is_personal=self.is_personal))

        custom_btn.callback = _custom_cb
        self.add_item(custom_btn)


async def _apply_vc_subject_topic(
    bot: StudyBot,
    guild_id: int,
    user_id: int,
    channel_id: int,
    subject: str | None,
    topic: str | None = None,
) -> None:
    room = await bot.db.get_room(channel_id)
    if room and room.get("timer_mode", "individual") == "individual":
        await bot.tracker.set_subject(
            guild_id,
            user_id,
            subject,
            topic=topic,
            linked_task_id=None,
            credit_existing_focus=True,
        )
        await bot.db.update_personal_timer(guild_id, user_id, linked_task_id=None)
        await bot.personal.refresh_room_roster(channel_id, repost=False)
        await bot.personal.refresh_personal_clock(guild_id, user_id)
    else:
        await bot.tracker.set_subject(guild_id, user_id, subject, topic=topic)
        await bot.engine.refresh_status_message(channel_id, repost=False, ping_members=False)


class VcTopicPickerView(discord.ui.View):
    """Optional step 2 after selecting a Subject in VC: narrow to a syllabus/custom topic."""

    def __init__(
        self,
        bot: StudyBot,
        guild_id: int,
        channel_id: int,
        subject: str,
        custom_topic_names: list[str],
    ):
        super().__init__(timeout=120)
        self.bot = bot
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.subject = subject

        choices = build_topic_dropdown_choices(
            subject,
            custom_topic_names,
            include_full_subject=True,
            include_create_option=True,
            max_total=25,
        )
        options = [
            discord.SelectOption(
                label=lbl,
                value=val,
                description="Server custom topic" if is_cust else None,
            )
            for lbl, val, is_cust in choices
        ]
        sel = discord.ui.Select(placeholder=f"Optional: Pick a topic in {subject}...", options=options, row=0)

        async def _topic_cb(interaction: discord.Interaction) -> None:
            val = sel.values[0]
            if val == "__custom__":
                from ui.modals import CustomTopicModal

                async def _after_custom(sub_inter: discord.Interaction, topic_name: str) -> None:
                    saved_topic, _ = await self.bot.db.add_or_use_custom_topic(
                        self.guild_id, self.subject, topic_name, sub_inter.user.id
                    )
                    await _apply_vc_subject_topic(
                        self.bot,
                        self.guild_id,
                        sub_inter.user.id,
                        self.channel_id,
                        self.subject,
                        saved_topic,
                    )
                    await sub_inter.response.edit_message(
                        content=f"📚 Now studying **{format_subject_topic(self.subject, saved_topic)}**!",
                        view=None,
                    )

                await interaction.response.send_modal(CustomTopicModal(self.subject, _after_custom))
                return

            chosen_topic = None if val == "__full__" else val
            if chosen_topic and chosen_topic in custom_topic_names:
                await self.bot.db.add_or_use_custom_topic(
                    self.guild_id, self.subject, chosen_topic, interaction.user.id
                )
            await _apply_vc_subject_topic(
                self.bot,
                self.guild_id,
                interaction.user.id,
                self.channel_id,
                self.subject,
                chosen_topic,
            )
            await interaction.response.edit_message(
                content=f"📚 Now studying **{format_subject_topic(self.subject, chosen_topic)}**!",
                view=None,
            )

        sel.callback = _topic_cb
        self.add_item(sel)

    @discord.ui.button(label="✅ Done (Keep Full Subject)", style=discord.ButtonStyle.success, row=1)
    async def keep_full(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(
            content=f"📚 Now studying **{self.subject}**!",
            view=None,
        )


class SubjectQuickView(discord.ui.View):
    """Lets students 1-click link a Today /plan task OR pick a canonical FMGE Subject & Topic in VC."""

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
            task_opts = []
            for t in pending_tasks[:25]:
                subj_lbl = format_subject_topic(t.get("subject"), t.get("topic"))
                task_opts.append(
                    discord.SelectOption(
                        label=t["title"][:95],
                        description=f"{subj_lbl[:65]} • {t['task_type'].upper()}"[:100],
                        value=str(t["id"]),
                    )
                )
            select = discord.ui.Select(placeholder="📌 Link a task from Today's /plan...", options=task_opts, row=0)

            async def _sel_cb(interaction: discord.Interaction) -> None:
                tid = int(select.values[0])
                task = await self.bot.db.get_plan_task(tid)
                if task is None:
                    await interaction.response.edit_message(content="That task no longer exists.", view=None)
                    return
                room = await self.bot.db.get_room(self.channel_id)
                if room and room.get("timer_mode", "individual") == "individual":
                    await self.bot.personal.start_user_focus(
                        self.guild_id,
                        interaction.user.id,
                        task_id=tid,
                        credit_existing=True,
                        edit_prompt=True,
                    )
                else:
                    raw_s = task.get("subject") or task["title"]
                    canon_s = (normalize_subject(str(raw_s)) or str(raw_s).strip())[:80]
                    t_topic = str(task["topic"]).strip()[:80] if task.get("topic") else None
                    await self.bot.tracker.set_subject(
                        self.guild_id,
                        interaction.user.id,
                        canon_s,
                        topic=t_topic,
                        linked_task_id=tid,
                        credit_existing_focus=True,
                    )
                    await self.bot.db.update_plan_task(tid, status="in_progress")
                    await self.bot.engine.refresh_status_message(self.channel_id, repost=False, ping_members=False)
                await interaction.response.edit_message(
                    content=f"📚 Now studying **{task['title']}** — Focus time will credit your `/plan` & topic stats automatically!",
                    view=None,
                )

            select.callback = _sel_cb
            self.add_item(select)

        subj_row = 1 if pending_tasks else 0
        subj_opts = [discord.SelectOption(label=s, value=s) for s in SUBJECTS[:25]]
        subj_select = discord.ui.Select(
            placeholder="📚 Or pick a Subject for Free Study (counts on leaderboard)...",
            options=subj_opts,
            row=subj_row,
        )

        async def _subj_cb(interaction: discord.Interaction) -> None:
            chosen_subj = subj_select.values[0]
            await _apply_vc_subject_topic(
                self.bot,
                self.guild_id,
                interaction.user.id,
                self.channel_id,
                chosen_subj,
                topic=None,
            )
            custom_rows = await self.bot.db.list_custom_topics(self.guild_id, chosen_subj, limit=20)
            custom_names = [str(r["topic_name"]) for r in custom_rows]
            topic_view = VcTopicPickerView(self.bot, self.guild_id, self.channel_id, chosen_subj, custom_names)
            await interaction.response.edit_message(
                content=(
                    f"📚 Subject set to **{chosen_subj}**!\n"
                    f"Want to narrow down to a specific topic (optional)?"
                ),
                view=topic_view,
            )

        subj_select.callback = _subj_cb
        self.add_item(subj_select)

        clear_row = 2 if pending_tasks else 1
        clear_btn = discord.ui.Button(label="🧹 Clear Subject (General Free Study)", style=discord.ButtonStyle.secondary, row=clear_row)

        async def _clear_cb(interaction: discord.Interaction) -> None:
            await _apply_vc_subject_topic(
                self.bot,
                self.guild_id,
                interaction.user.id,
                self.channel_id,
                None,
                topic=None,
            )
            await interaction.response.edit_message(content="🧹 Study subject cleared.", view=None)

        clear_btn.callback = _clear_cb
        self.add_item(clear_btn)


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
                "📚 Pick a task from your `/plan` or choose a Subject for leaderboard tracking:",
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
        if action in ("friends", "lock", "rename", "cam", "chime", "mode"):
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

            if action == "mode":
                from services.timer_engine import format_vc_status_name
                await interaction.response.defer(ephemeral=True)
                cur_mode = room.get("timer_mode", "pod")
                if cur_mode == "pod":
                    await bot.engine.stop_to_idle(self.channel_id)
                    updated = await bot.db.update_room(self.channel_id, timer_mode="individual")
                    if updated and updated["rename_channel"]:
                        bot.engine.rename_limiter.schedule_rename(vc, format_vc_status_name(updated))
                    for m in [m for m in vc.members if not m.bot]:
                        await bot.personal.handle_member_joined(m, vc)
                    await bot.personal.refresh_room_roster(self.channel_id, repost=True)
                    await interaction.followup.send(
                        "🔀 Switched room to **Individual Timers Mode** (each person runs their own Pomodoro & To-Do).",
                        ephemeral=True,
                    )
                else:
                    for pt in await bot.db.get_channel_personal_timers(self.channel_id):
                        await bot.tracker.checkpoint_user(interaction.guild.id, int(pt["user_id"]), str(pt["state"]), "idle")
                        bot.personal._cancel_stage_task(interaction.guild.id, int(pt["user_id"]))
                        bot.personal._cancel_auto_start_task(interaction.guild.id, int(pt["user_id"]))
                    await bot.db.clear_channel_personal_timers(self.channel_id)
                    updated = await bot.db.update_room(self.channel_id, timer_mode="pod")
                    await bot.engine.start_room(self.channel_id, channel=vc)
                    await interaction.followup.send(
                        "🔀 Switched room to **Synced Pod Mode** (shared timer + VC voice chimes).",
                        ephemeral=True,
                    )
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

    view.add_item(PomoButton("toggle", cid, label=toggle_label, style=toggle_style, row=0))
    view.add_item(PomoButton("reset", cid, label="⏹ Reset", style=discord.ButtonStyle.danger, row=0))
    view.add_item(PomoButton("skip", cid, label="⏭ Skip", style=discord.ButtonStyle.secondary, row=0))
    view.add_item(PomoButton("preset", cid, label="⏱️ Preset", style=discord.ButtonStyle.primary, row=0))

    view.add_item(PomoButton("subject", cid, label="📚 Subject", style=discord.ButtonStyle.primary, row=1))
    view.add_item(PomoButton("ping", cid, label="🔔 Pings", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PomoButton("todo", cid, label="📋 My /plan", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PomoButton("report", cid, label="👤 Profile", style=discord.ButtonStyle.secondary, row=1))

    if room.get("is_temporary"):
        lock_lbl = "🔓 Open Room" if room.get("is_locked") else "🔒 Lock Room"
        cam_lbl = "📹 Cam: ON" if room.get("require_video") else "📹 Cam: OFF"
        chime_lbl = "🔊 Chime: ON" if room.get("voice_alerts", 1) else "🔇 Chime: OFF"
        view.add_item(PomoButton("friends", cid, label="👥 Invite Friends", style=discord.ButtonStyle.success, row=2))
        view.add_item(PomoButton("lock", cid, label=lock_lbl, style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("cam", cid, label=cam_lbl, style=discord.ButtonStyle.primary if room.get("require_video") else discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("chime", cid, label=chime_lbl, style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("rename", cid, label="✏️ Rename", style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("mode", cid, label="🔀 Mode: Synced Pod", style=discord.ButtonStyle.secondary, row=3))

    return view


class AlertModePickerView(discord.ui.View):
    def __init__(self, bot: StudyBot, user_id: int, current_mode: str):
        super().__init__(timeout=120)
        self.bot = bot
        self.user_id = user_id
        self.current_mode = current_mode
        choices = [
            ("dm_and_chat", "📬 DM + Hall Chat"),
            ("dm", "📩 DM Only (Quiet Hall)"),
            ("chat", "💬 Hall Chat Only"),
            ("silent", "🔕 Silent"),
        ]
        for key, lbl in choices:
            btn = discord.ui.Button(
                label=lbl,
                style=discord.ButtonStyle.success if key == current_mode else discord.ButtonStyle.secondary,
                row=0,
            )

            async def _cb(inter: discord.Interaction, mode_val: str = key, text_lbl: str = lbl) -> None:
                await self.bot.db.update_user_prefs(self.user_id, phase_alert_mode=mode_val)
                await inter.response.edit_message(
                    content=f"🔔 Phase alerts updated to **{text_lbl}**!",
                    view=None,
                )

            btn.callback = _cb
            self.add_item(btn)


class PersonalButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^pers:(?P<action>[a-z0-9_]+):(?P<channel_id>\d+):(?P<target_id>\d+)$",
):
    def __init__(
        self,
        action: str,
        channel_id: int,
        target_id: int = 0,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.channel_id = channel_id
        self.target_id = target_id
        if item is None:
            item = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"pers:{action}:{channel_id}:{target_id}",
            )
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> PersonalButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            channel_id=int(match.group("channel_id")),
            target_id=int(match.group("target_id")),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        room = await bot.db.get_room(self.channel_id)
        guild_id = interaction.guild.id if interaction.guild else (int(room["guild_id"]) if room else None)
        if guild_id is None:
            await interaction.response.send_message("This study room no longer exists.", ephemeral=True)
            return

        guild = interaction.guild or bot.get_guild(guild_id)
        member: discord.Member | None = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else (guild.get_member(interaction.user.id) if guild else None)
        )
        vc = guild.get_channel(self.channel_id) if guild else None
        in_target_vc = (
            isinstance(vc, (discord.VoiceChannel, discord.StageChannel))
            and bot.personal._is_user_in_vc(vc, interaction.user.id)
        ) or bool(member and member.voice and member.voice.channel and member.voice.channel.id == self.channel_id)
        is_ephemeral_ctx = interaction.guild is not None
        action = self.action

        if action == "allot":
            from ui.planner_view import open_allocate_free_time_view
            await open_allocate_free_time_view(
                bot,
                interaction,
                guild_id,
                interaction.user.id,
                return_to_planner=False,
                channel_id=self.channel_id,
            )
            return

        if action == "alerts":
            prefs = await bot.db.get_user_prefs(interaction.user.id)
            cur = str(prefs.get("phase_alert_mode", "dm_and_chat"))
            await interaction.response.send_message(
                "🔔 Choose how I notify you when your personal Focus or Break finishes:",
                view=AlertModePickerView(bot, interaction.user.id, cur),
                ephemeral=is_ephemeral_ctx,
            )
            return

        if action == "todo":
            if interaction.guild is None:
                await interaction.response.send_message(
                    "Run `/plan` inside the server to open your interactive `/plan` checklist!",
                )
                return
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if action == "report":
            if guild is None or member is None:
                await interaction.response.send_message("Open `/profile` in the server to view your study report.")
                return
            from ui.profile_view import ProfileReportView, build_profile_report_embed
            embed, _ = await build_profile_report_embed(bot, guild, member, member)
            view = ProfileReportView(bot, guild, member, member)
            await interaction.response.send_message(embed=embed, view=view, ephemeral=is_ephemeral_ctx)
            return

        if action == "starttask":
            task = await bot.db.get_plan_task(self.target_id)
            if task is None:
                await interaction.response.send_message("That task no longer exists.", ephemeral=is_ephemeral_ctx)
                return
            p_row = await bot.db.fetchone("SELECT user_id FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if not p_row or int(p_row["user_id"]) != interaction.user.id:
                await interaction.response.send_message(
                    "That button belongs to another student's `/plan`! Tap **📌 Link / Switch Task** on the hall card for your own tasks.",
                    ephemeral=is_ephemeral_ctx,
                )
                return
            if not in_target_vc:
                await interaction.response.send_message(
                    f"Join <#{self.channel_id}> in voice chat first so I can track your session!",
                    ephemeral=is_ephemeral_ctx,
                )
                return
            await interaction.response.defer(ephemeral=is_ephemeral_ctx)
            await bot.personal.start_user_focus(guild_id, interaction.user.id, task_id=self.target_id, credit_existing=True, edit_prompt=True)
            await interaction.followup.send(
                f"🔴 Started **{task['title']}**! Focus time will automatically log to your `/plan` & topic leaderboard.",
                ephemeral=is_ephemeral_ctx,
            )
            return

        if action == "startfree":
            if not in_target_vc:
                await interaction.response.send_message(
                    f"Join <#{self.channel_id}> in voice chat first!",
                    ephemeral=is_ephemeral_ctx,
                )
                return
            await interaction.response.defer(ephemeral=is_ephemeral_ctx)
            await bot.personal.start_user_focus(
                guild_id,
                interaction.user.id,
                task_id=None,
                credit_existing=False,
                edit_prompt=(interaction.user.id == self.target_id),
            )
            await interaction.followup.send("🔴 Personal **Free Study** timer started!", ephemeral=is_ephemeral_ctx)
            return

        if action == "done":
            task = await bot.db.get_plan_task(self.target_id)
            if task is None:
                await interaction.response.send_message("Task no longer exists.", ephemeral=is_ephemeral_ctx)
                return
            p_row = await bot.db.fetchone("SELECT user_id FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if not p_row or int(p_row["user_id"]) != interaction.user.id:
                await interaction.response.send_message("That notification is for another student.", ephemeral=is_ephemeral_ctx)
                return
            await bot.db.update_plan_task(int(task["id"]), status="done", completed_at=utc_now().isoformat())
            await bot.tracker.set_subject(guild_id, interaction.user.id, None, topic=None, linked_task_id=None)
            await bot.personal.refresh_room_roster(self.channel_id, repost=False)
            await bot.personal.refresh_personal_clock(guild_id, interaction.user.id)
            if interaction.guild is None:
                dm_view = discord.ui.View(timeout=None)
                dm_view.add_item(PersonalButton("undone", self.channel_id, self.target_id, label="↩️ Undo (Mark Incomplete)", style=discord.ButtonStyle.danger, row=0))
                await interaction.response.edit_message(
                    embed=discord.Embed(
                        title=f"✅ Marked Complete: {task['title']}",
                        description="Saved to your `/plan`! Use `/mcq` inside the server anytime to log MCQ scores.",
                        colour=discord.Colour.green(),
                    ),
                    view=dm_view,
                )
            else:
                from ui.planner_view import PostCustomCompleteView, PostQBankCompleteView
                if task["task_type"] == "qbank":
                    v: discord.ui.View = PostQBankCompleteView(bot, guild_id, interaction.user.id, task, 0)
                else:
                    v = PostCustomCompleteView(bot, guild_id, interaction.user.id, task, 0)
                await interaction.response.send_message(
                    embed=discord.Embed(
                        title=f"✅ Completed: {task['title']}",
                        description="Checked off! You can log a score or undo right here:",
                        colour=discord.Colour.green(),
                    ),
                    view=v,
                    ephemeral=True,
                )
            return

        if action == "undone":
            task = await bot.db.get_plan_task(self.target_id)
            if task is None:
                await interaction.response.send_message("Task no longer exists.", ephemeral=is_ephemeral_ctx)
                return
            p_row = await bot.db.fetchone("SELECT user_id FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if not p_row or int(p_row["user_id"]) != interaction.user.id:
                await interaction.response.send_message("Not authorized.", ephemeral=is_ephemeral_ctx)
                return
            from ui.planner_view import _reopen_task_to_pending
            await _reopen_task_to_pending(bot, guild_id, interaction.user.id, task)
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title=f"↩️ Reopened: {task['title']}",
                    description="Restored back to pending in your `/plan` checklist!",
                    colour=discord.Colour.blurple(),
                ),
                view=None,
            )
            return

        if action == "add15":
            task = await bot.db.get_plan_task(self.target_id)
            if task is None:
                await interaction.response.send_message("Task no longer exists.", ephemeral=is_ephemeral_ctx)
                return
            p_row = await bot.db.fetchone("SELECT user_id FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if not p_row or int(p_row["user_id"]) != interaction.user.id:
                await interaction.response.send_message("That notification is for another student.", ephemeral=is_ephemeral_ctx)
                return
            new_rev = int(task.get("quick_review_mins", 0)) + 15
            new_tot = int(task["total_mins"]) + 15
            updated_t = await bot.db.update_plan_task(int(task["id"]), quick_review_mins=new_rev, total_mins=new_tot)
            rem_m = task_remaining_mins(updated_t or task)
            await bot.personal.refresh_room_roster(self.channel_id, repost=False)
            await bot.personal.refresh_personal_clock(guild_id, interaction.user.id)
            await interaction.response.send_message(
                f"➕ Added **15 minutes** to **{task['title']}** (`{format_minutes(rem_m)}` remaining).",
                ephemeral=is_ephemeral_ctx,
            )
            return

        # Timer-specific personal actions (toggle, skip, reset, preset, task)
        if self.target_id and self.target_id != interaction.user.id:
            await interaction.response.send_message(
                "That clock card belongs to another student! Use your own clock card or the room roster controls.",
                ephemeral=is_ephemeral_ctx,
            )
            return

        pt = await bot.db.get_personal_timer(guild_id, interaction.user.id)
        if action == "task":
            pending = await bot.personal.get_pending_todo_tasks(guild_id, interaction.user.id)
            view = SubjectQuickView(bot, guild_id, self.channel_id, pending)
            await interaction.response.send_message(
                "📌 Link a `/plan` task or choose a Subject for leaderboard tracking:",
                view=view,
                ephemeral=is_ephemeral_ctx,
            )
            return

        if pt is None:
            if in_target_vc and isinstance(vc, (discord.VoiceChannel, discord.StageChannel)):
                vc_chan = vc if isinstance(vc, discord.VoiceChannel) else None
                resolved_member = member or await bot.personal._resolve_member(guild_id, interaction.user.id, channel=vc_chan)
                if resolved_member is not None:
                    await bot.personal.handle_member_joined(resolved_member, vc)  # type: ignore[arg-type]
                    pt = await bot.db.get_personal_timer(guild_id, interaction.user.id)
            if pt is None:
                await interaction.response.send_message(
                    f"Join <#{self.channel_id}> in voice chat to start your personal Pomodoro timer!",
                    ephemeral=is_ephemeral_ctx,
                )
                return

        if action == "preset":
            await interaction.response.send_message(
                "⏱️ Choose your **personal Pomodoro** interval for this session:",
                view=PresetPickerView(bot, self.channel_id, is_personal=True),
                ephemeral=is_ephemeral_ctx,
            )
            return

        await interaction.response.defer(ephemeral=is_ephemeral_ctx)
        if action == "toggle":
            st = pt["state"] if pt else "idle"
            if st == "idle":
                tid = int(pt["linked_task_id"]) if (pt and pt.get("linked_task_id")) else None
                await bot.personal.start_user_focus(guild_id, interaction.user.id, task_id=tid, credit_existing=True, edit_prompt=True)
                await interaction.followup.send("🔴 Personal Focus started!", ephemeral=is_ephemeral_ctx)
            elif st in ("focus", "break"):
                await bot.personal.pause_user(guild_id, interaction.user.id)
                await interaction.followup.send("⏸️ Your personal timer is paused.", ephemeral=is_ephemeral_ctx)
            elif st == "paused":
                await bot.personal.resume_user(guild_id, interaction.user.id)
                await interaction.followup.send("▶️ Your personal timer resumed!", ephemeral=is_ephemeral_ctx)
        elif action == "skip":
            await bot.personal.skip_user_stage(guild_id, interaction.user.id)
            await interaction.followup.send("⏭️ Moved to your next phase!", ephemeral=is_ephemeral_ctx)
        elif action == "reset":
            await bot.personal.stop_user_to_idle(guild_id, interaction.user.id)
            await interaction.followup.send("⏹️ Stopped your personal timer.", ephemeral=is_ephemeral_ctx)


def build_individual_roster_view(room: dict[str, Any]) -> discord.ui.View:
    cid = int(room["channel_id"])
    view = discord.ui.View(timeout=None)
    view.add_item(PersonalButton("toggle", cid, 0, label="▶ Start / Pause Mine", style=discord.ButtonStyle.success, row=0))
    view.add_item(PersonalButton("skip", cid, 0, label="⏭ My Next Phase", style=discord.ButtonStyle.secondary, row=0))
    view.add_item(PersonalButton("reset", cid, 0, label="⏹ Stop Mine", style=discord.ButtonStyle.danger, row=0))
    view.add_item(PersonalButton("preset", cid, 0, label="⏱️ My Preset", style=discord.ButtonStyle.primary, row=0))

    view.add_item(PersonalButton("task", cid, 0, label="📌 Link / Switch Task", style=discord.ButtonStyle.primary, row=1))
    view.add_item(PersonalButton("todo", cid, 0, label="📋 My /plan", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PersonalButton("alerts", cid, 0, label="🔔 My Alerts", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PersonalButton("report", cid, 0, label="👤 Profile", style=discord.ButtonStyle.secondary, row=1))

    if room.get("is_temporary"):
        lock_lbl = "🔓 Open Room" if room.get("is_locked") else "🔒 Lock Room"
        cam_lbl = "📹 Cam: ON" if room.get("require_video") else "📹 Cam: OFF"
        view.add_item(PomoButton("friends", cid, label="👥 Invite Friends", style=discord.ButtonStyle.success, row=2))
        view.add_item(PomoButton("lock", cid, label=lock_lbl, style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("cam", cid, label=cam_lbl, style=discord.ButtonStyle.primary if room.get("require_video") else discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("mode", cid, label="🔀 Mode: Individual", style=discord.ButtonStyle.secondary, row=2))
        view.add_item(PomoButton("rename", cid, label="✏️ Rename", style=discord.ButtonStyle.secondary, row=2))

    return view


def build_join_prompt_view(
    guild_id: int,
    user_id: int,
    pending_tasks: list[dict[str, Any]],
    channel_id: int,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for t in pending_tasks[:4]:
        icon = {"video": "🎬", "qbank": "📝", "custom": "📖"}.get(t["task_type"], "▶")
        if task_is_timed(t):
            rem = task_remaining_mins(t)
            tail = format_minutes(rem)
        else:
            done_m = int(t.get("logged_focus_secs", 0)) // 60
            tail = f"{format_minutes(done_m)} done" if done_m > 0 else "untimed"
        lbl = f"{icon} {t['title'][:22]} ({tail})"
        view.add_item(
            PersonalButton("starttask", channel_id, int(t["id"]), label=lbl[:80], style=discord.ButtonStyle.primary, row=0)
        )
    view.add_item(
        PersonalButton("startfree", channel_id, user_id, label="🎯 Free Study (No Task)", style=discord.ButtonStyle.success, row=1)
    )
    view.add_item(
        PersonalButton("todo", channel_id, 0, label="📋 Open My /plan", style=discord.ButtonStyle.secondary, row=1)
    )
    return view


def build_phase_alert_view(
    guild_id: int,
    user_id: int,
    task: dict[str, Any] | None,
    channel_id: int,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if task is not None:
        is_timed = task_is_timed(task)
        rem = task_remaining_mins(task)
        done_style = discord.ButtonStyle.success if (is_timed and rem == 0) else discord.ButtonStyle.secondary
        view.add_item(
            PersonalButton("done", channel_id, int(task["id"]), label="✅ Mark Task Done", style=done_style, row=0)
        )
        if is_timed and rem == 0:
            view.add_item(
                PersonalButton("add15", channel_id, int(task["id"]), label="➕ +15m Extra", style=discord.ButtonStyle.primary, row=0)
            )
    else:
        view.add_item(
            PersonalButton("allot", channel_id, 0, label="♻️ Allot Free Time", style=discord.ButtonStyle.primary, row=0)
        )
    view.add_item(PersonalButton("skip", channel_id, 0, label="⏭ Next Phase", style=discord.ButtonStyle.primary, row=1))
    view.add_item(PersonalButton("toggle", channel_id, 0, label="⏸ Pause / Resume", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PersonalButton("task", channel_id, 0, label="📌 Switch Task", style=discord.ButtonStyle.secondary, row=1))
    return view


def build_personal_clock_view(
    guild_id: int,
    user_id: int,
    pt: dict[str, Any],
    task: dict[str, Any] | None,
) -> discord.ui.View:
    cid = int(pt["channel_id"])
    st = str(pt.get("state", "idle"))
    view = discord.ui.View(timeout=None)
    if st == "idle":
        toggle_lbl, toggle_style = "▶ Start Focus", discord.ButtonStyle.success
    elif st == "paused":
        toggle_lbl, toggle_style = "▶ Resume", discord.ButtonStyle.success
    else:
        toggle_lbl, toggle_style = "⏸ Pause", discord.ButtonStyle.primary
    view.add_item(PersonalButton("toggle", cid, user_id, label=toggle_lbl, style=toggle_style, row=0))
    view.add_item(PersonalButton("skip", cid, user_id, label="⏭ Next Phase", style=discord.ButtonStyle.secondary, row=0))
    view.add_item(PersonalButton("reset", cid, user_id, label="⏹ Stop", style=discord.ButtonStyle.danger, row=0))
    view.add_item(PersonalButton("preset", cid, user_id, label="⏱️ My Preset", style=discord.ButtonStyle.secondary, row=0))

    view.add_item(PersonalButton("task", cid, user_id, label="📌 Switch Task", style=discord.ButtonStyle.primary, row=1))
    view.add_item(PersonalButton("allot", cid, 0, label="♻️ Allot Free Time", style=discord.ButtonStyle.secondary, row=1))
    if task is not None:
        is_timed = task_is_timed(task)
        rem = task_remaining_mins(task)
        done_style = discord.ButtonStyle.success if (is_timed and rem == 0) else discord.ButtonStyle.secondary
        view.add_item(PersonalButton("done", cid, int(task["id"]), label="✅ Mark Done", style=done_style, row=1))
    view.add_item(PersonalButton("alerts", cid, 0, label="🔔 Alerts", style=discord.ButtonStyle.secondary, row=1))
    view.add_item(PersonalButton("todo", cid, 0, label="📋 My /plan", style=discord.ButtonStyle.secondary, row=1))
    return view


def build_free_summary_view(
    guild_id: int,
    user_id: int,
    channel_id: int,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        PersonalButton("allot", channel_id, 0, label="♻️ Allot Free Time to /plan", style=discord.ButtonStyle.success, row=0)
    )
    view.add_item(
        PersonalButton("todo", channel_id, 0, label="📋 Open My /plan", style=discord.ButtonStyle.secondary, row=0)
    )
    return view
