from __future__ import annotations

import re
from datetime import date
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import discord

if TYPE_CHECKING:
    from bot import StudyBot


class HubButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^hub:(?P<action>[a-z_]+)$",
):
    def __init__(
        self,
        action: str,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        if item is None:
            item = discord.ui.Button(label=label, style=style, custom_id=f"hub:{action}")
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> HubButton:
        assert isinstance(item, discord.ui.Button)
        return cls(action=match.group("action"), item=item)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        bot: StudyBot = interaction.client  # type: ignore[assignment]

        if self.action == "plan":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
        elif self.action == "mcq":
            from ui.planner_view import open_mcq_quick_log
            await open_mcq_quick_log(bot, interaction)
        elif self.action == "report":
            from ui.profile_view import ProfileReportView, build_profile_report_embed
            embed, _ = await build_profile_report_embed(bot, interaction.guild, interaction.user, interaction.user, tab="today")
            view = ProfileReportView(bot, interaction.guild, interaction.user, interaction.user, initial_tab="today")
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        elif self.action == "leaderboard":
            from ui.leaderboard_view import LeaderboardView, build_leaderboard_embed
            embed, total_pages = await build_leaderboard_embed(bot, interaction.guild, interaction.user, category="focus", period="today")
            view = LeaderboardView(bot, interaction.guild, interaction.user, category="focus", period="today")
            view.total_pages = total_pages
            view._sync_styles()
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        elif self.action == "stats":
            # Backward-compatible hub:stats button routes directly to Tab 2 of merged /profile
            from ui.profile_view import ProfileReportView, build_profile_report_embed
            embed, _ = await build_profile_report_embed(bot, interaction.guild, interaction.user, interaction.user, tab="stats")
            view = ProfileReportView(bot, interaction.guild, interaction.user, interaction.user, initial_tab="stats")
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)


def build_pinned_hub_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(HubButton("plan", label="📋 My /plan", style=discord.ButtonStyle.success, row=0))
    view.add_item(HubButton("mcq", label="📝 Log MCQs", style=discord.ButtonStyle.primary, row=0))
    view.add_item(HubButton("leaderboard", label="🏆 Leaderboards", style=discord.ButtonStyle.primary, row=0))
    view.add_item(HubButton("report", label="👤 Profile & Stats", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_pinned_hub_embed(guild_name: str) -> discord.Embed:
    return discord.Embed(
        title=f"📚 {guild_name} — Student Study Hub",
        description=(
            "Welcome! No Discord commands needed — just tap any button below:\n\n"
            "• **📋 My /plan:** Manage Today's & Tomorrow's manual checklist, link tasks in Study Halls, and allot Free Study.\n"
            "• **📝 Log MCQs:** Quickly record how many MCQs you solved & your score per subject/topic.\n"
            "• **🏆 Leaderboards:** Compete by **Focused Hours**, **MCQs Solved**, or **Accuracy %** per subject & topic.\n"
            "• **👤 Profile & Stats:** View or share Today's report, 7-day trend, subject/topic breakdown, and daily goal.\n\n"
            "**Studying Together:** Join a **Study Hall VC**, or join **➕ Create Study Room** for your own room with friends!"
        ),
        colour=discord.Colour.blurple(),
    )


class ExamConfigModal(discord.ui.Modal, title="Server Settings (Timezone & Exam)"):
    timezone = discord.ui.TextInput(
        label="Server Timezone (IANA format)",
        placeholder="Asia/Kolkata",
        default="Asia/Kolkata",
        max_length=40,
    )
    reset_hour = discord.ui.TextInput(
        label="Study Day Reset Hour (0–6 AM)",
        placeholder="4",
        default="4",
        max_length=2,
    )
    exam_name = discord.ui.TextInput(
        label="Exam Name",
        placeholder="FMGE",
        default="FMGE",
        max_length=30,
    )
    exam_date = discord.ui.TextInput(
        label="Exam Date (YYYY-MM-DD, optional)",
        placeholder="2027-01-20",
        required=False,
        max_length=12,
    )

    def __init__(self, bot: StudyBot, guild_id: int, on_done):
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        tz_str = self.timezone.value.strip() or "Asia/Kolkata"
        try:
            ZoneInfo(tz_str)
        except Exception:
            await interaction.response.send_message(
                f"⚠️ `{tz_str}` is not a valid IANA timezone (example: `Asia/Kolkata`, `UTC`, `Asia/Dubai`).",
                ephemeral=True,
            )
            return

        try:
            rh = int(self.reset_hour.value.strip())
            if not (0 <= rh <= 8):
                raise ValueError
        except ValueError:
            await interaction.response.send_message(
                "⚠️ Reset hour must be a whole number from `0` to `8` (default `4` = 4:00 AM).",
                ephemeral=True,
            )
            return

        ex_date = self.exam_date.value.strip() or None
        if ex_date:
            try:
                date.fromisoformat(ex_date)
            except ValueError:
                await interaction.response.send_message(
                    "⚠️ Exam date must use `YYYY-MM-DD` format (for example `2027-01-20`).",
                    ephemeral=True,
                )
                return

        await self.bot.db.update_guild_settings(
            self.guild_id,
            timezone=tz_str,
            day_reset_hour=rh,
            exam_name=self.exam_name.value.strip() or "FMGE",
            exam_date=ex_date,
        )
        await self.on_done(interaction)


class AddPublicRoomModal(discord.ui.Modal, title="Add Public Pomodoro Voice Channel"):
    room_name = discord.ui.TextInput(label="Room Name", placeholder="e.g. Marathon Hall", max_length=45)
    focus_mins = discord.ui.TextInput(label="Focus Minutes", default="60", max_length=3)
    break_mins = discord.ui.TextInput(label="Break Minutes", default="10", max_length=3)
    camera_only = discord.ui.TextInput(
        label="Camera Required? (yes / no)",
        default="no",
        required=False,
        max_length=5,
    )

    def __init__(self, bot: StudyBot, guild: discord.Guild, on_done):
        super().__init__()
        self.bot = bot
        self.guild = guild
        self.on_done = on_done

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            f = int(self.focus_mins.value.strip())
            b = int(self.break_mins.value.strip())
            if not (1 <= f <= 240 and 1 <= b <= 120):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("Focus must be `1–240`m and Break `1–120`m.", ephemeral=True)
            return

        name = self.room_name.value.strip()
        if not name:
            await interaction.response.send_message("Room name cannot be empty.", ephemeral=True)
            return

        cam_raw = (self.camera_only.value or "no").strip().lower()
        require_video = cam_raw in ("yes", "y", "true", "1", "on")

        gs = await self.bot.db.get_guild_settings(self.guild.id)
        cat = self.guild.get_channel(int(gs["jtc_category_id"])) if gs.get("jtc_category_id") else None
        if not isinstance(cat, discord.CategoryChannel):
            cat = None

        await interaction.response.defer(ephemeral=True)
        disp_name = f"📹 {name}" if require_video else name
        vc = await self.guild.create_voice_channel(name=disp_name[:100], category=cat, reason="Added public Pomodoro study room")
        self.bot.engine.register_channel(vc)
        await self.bot.db.create_room(
            channel_id=vc.id,
            guild_id=self.guild.id,
            room_name=name,
            focus_mins=f,
            break_mins=b,
            auto_start=True,
            voice_alerts=True,
            rename_channel=True,
            require_video=require_video,
            is_temporary=False,
        )
        await self.bot.engine.refresh_status_message(vc.id, repost=True, ping_members=False)
        cam_note = " • 📹 Camera-Only" if require_video else ""
        await self.on_done(interaction, f"✅ Created public Pomodoro VC {vc.mention} (`{f}/{b}m`{cam_note})!")


async def build_setup_embed(bot: StudyBot, guild: discord.Guild) -> discord.Embed:
    gs = await bot.db.get_guild_settings(guild.id)
    rooms = [r for r in await bot.db.get_guild_rooms(guild.id) if not r["is_temporary"]]

    def _ch_str(cid: int | None) -> str:
        if not cid:
            return "`Not Set`"
        ch = guild.get_channel(int(cid))
        return ch.mention if ch else f"`Missing ({cid})`"

    pub_lines = []
    for r in rooms:
        mode_tag = "Individual" if r.get("timer_mode", "individual") == "individual" else f"Pod {r['focus_mins']}/{r['break_mins']}"
        cam_tag = " • 📹 Cam-Only" if r.get("require_video") else ""
        pub_lines.append(f"• <#{r['channel_id']}> (`{mode_tag}`{cam_tag})")
    if not pub_lines:
        pub_lines = ["`None yet — use Quick Auto-Setup or Add Public VC`"]

    exempt_rid = gs.get("video_exempt_role_id")
    exempt_str = f"<@&{exempt_rid}>" if exempt_rid else "`None`"

    missing_perms: list[str] = []
    if guild.me is not None:
        gp = guild.me.guild_permissions
        checks = [
            ("Manage Channels", gp.manage_channels),
            ("Move Members", gp.move_members),
            ("Send Messages", gp.send_messages),
            ("Embed Links", gp.embed_links),
            ("Attach Files", gp.attach_files),
            ("Manage Messages", gp.manage_messages),
            ("Connect", gp.connect),
            ("Speak", gp.speak),
        ]
        missing_perms = [lbl for lbl, ok in checks if not ok]

    embed = discord.Embed(
        title=f"⚙️ Study Bot Setup — {guild.name}",
        description=(
            "Use **⚡ Quick Auto-Setup** to create/link a clean minimal channel layout in one click, "
            "or use **📚 Public Study VCs** and the dropdowns below to select **existing** channels.\n"
            "💡 Run `/readme` inside your guide/rules channel anytime to post a student User Manual & FAQ embed."
        ),
        colour=discord.Colour.blurple(),
    )
    embed.add_field(name="📚 Public Pomodoro VCs", value="\n".join(pub_lines), inline=False)
    embed.add_field(name="➕ Join-to-Create Hub VC", value=_ch_str(gs.get("jtc_hub_channel_id")), inline=True)
    embed.add_field(name="☀️ Daily Check-In Channel", value=_ch_str(gs.get("checkin_channel_id")), inline=True)
    embed.add_field(name="🗓️ Planner Hub Channel", value=_ch_str(gs.get("planner_channel_id")), inline=True)
    embed.add_field(
        name="🎛️ Behavior & Defaults",
        value=(
            f"• **Timezone:** `{gs['timezone']}` (Reset `{int(gs['day_reset_hour']):02d}:00`)\n"
            f"• **Timer Controls:** `{'Anyone in VC' if gs['control_mode'] == 'vc_members' else 'Admins Only'}`\n"
            f"• **Personal Rooms Default:** `{'Locked (Friends Only)' if gs['jtc_default_locked'] else 'Open to Server'}`\n"
            f"• **Auto Check-Ins:** `{'ON' if gs['auto_checkin_enabled'] else 'OFF'}`\n"
            f"• **Camera-Only Grace:** `{int(gs.get('video_grace_secs', 60))}s` (Exempt role: {exempt_str})\n"
            f"• **Exam Countdown:** `{gs.get('exam_name', 'FMGE')}` ({gs.get('exam_date') or 'Not set'})"
        ),
        inline=False,
    )
    if missing_perms:
        embed.add_field(
            name="⚠️ Missing Bot Permissions",
            value="Please grant these in Server Settings → Roles: `" + "`, `".join(missing_perms) + "`",
            inline=False,
        )
    return embed


class CamRoomConfigView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild: discord.Guild, rooms: list[dict[str, Any]], gs: dict[str, Any]):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.rooms = rooms
        self.gs = gs
        self._sync()

    def _sync(self) -> None:
        grace = int(self.gs.get("video_grace_secs", 60))
        self.cycle_grace.label = f"⏱️ Grace Period: {grace}s"
        if self.rooms:
            self.room_select.options = [
                discord.SelectOption(
                    label=f"{'📹' if r.get('require_video') else '🔈'} {r['room_name'][:75]}",
                    description=f"Currently: {'Camera-Only ON' if r.get('require_video') else 'Camera Optional'}",
                    value=str(r["channel_id"]),
                )
                for r in self.rooms[:25]
            ]
        else:
            self.remove_item(self.room_select)

    def _build_embed(self) -> discord.Embed:
        lines = [
            f"• <#{r['channel_id']}> — **{'📹 Camera Required' if r.get('require_video') else '🔈 Camera Optional'}**"
            for r in self.rooms
        ] or ["`No public Pomodoro rooms configured yet.`"]
        exempt_rid = self.gs.get("video_exempt_role_id")
        exempt_str = f"<@&{exempt_rid}>" if exempt_rid else "`None`"
        return discord.Embed(
            title="📹 Camera-Only Room Settings",
            description=(
                "Select any public study room below to toggle **Camera-Only mode**.\n"
                "Members without camera enabled receive a friendly warning and countdown before being moved out.\n\n"
                + "\n".join(lines)
                + f"\n\n**Grace Period:** `{int(self.gs.get('video_grace_secs', 60))}s`  •  **Exempt Role:** {exempt_str}"
            ),
            colour=discord.Colour.orange(),
        )

    @discord.ui.select(placeholder="Pick a public room to toggle Camera-Only ON/OFF...", row=0)
    async def room_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        from services.timer_engine import format_vc_status_name
        cid = int(select.values[0])
        room = await self.bot.db.get_room(cid)
        if room is None:
            await interaction.response.send_message("Room not found.", ephemeral=True)
            return
        new_val = 0 if room.get("require_video") else 1
        updated = await self.bot.db.update_room(cid, require_video=new_val)
        ch = self.guild.get_channel(cid)
        if isinstance(ch, discord.VoiceChannel) and updated:
            if updated["rename_channel"]:
                self.bot.engine.rename_limiter.schedule_rename(ch, format_vc_status_name(updated))
            if new_val:
                await self.bot.video_watchdog.enforce_channel_members(ch)
            else:
                self.bot.video_watchdog.cancel_channel(cid)
        await self.bot.engine.refresh_status_message(cid, repost=False, ping_members=False)
        self.rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        self._sync()
        await interaction.response.edit_message(embed=self._build_embed(), view=self)

    @discord.ui.select(
        cls=discord.ui.RoleSelect,
        placeholder="Optional: Select a role exempt from Camera-Only rule...",
        min_values=0,
        max_values=1,
        row=1,
    )
    async def exempt_select(self, interaction: discord.Interaction, select: discord.ui.RoleSelect) -> None:
        rid = select.values[0].id if select.values else None
        self.gs = await self.bot.db.update_guild_settings(self.guild.id, video_exempt_role_id=rid)
        self._sync()
        await interaction.response.edit_message(embed=self._build_embed(), view=self)

    @discord.ui.button(label="⏱️ Grace Period: 60s", style=discord.ButtonStyle.secondary, row=2)
    async def cycle_grace(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        choices = [30, 60, 90, 120]
        cur = int(self.gs.get("video_grace_secs", 60))
        nxt = choices[(choices.index(cur) + 1) % len(choices)] if cur in choices else 60
        self.gs = await self.bot.db.update_guild_settings(self.guild.id, video_grace_secs=nxt)
        self._sync()
        await interaction.response.edit_message(embed=self._build_embed(), view=self)

    @discord.ui.button(label="← Back to Setup", style=discord.ButtonStyle.primary, row=2)
    async def back_setup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await build_setup_embed(self.bot, self.guild)
        view = SetupWizardView(self.bot, self.guild, self.gs)
        await interaction.response.edit_message(embed=embed, view=view)


class EditPublicRoomView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild: discord.Guild, room: dict[str, Any]):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.room = room
        self._sync()

    def _sync(self) -> None:
        r = self.room
        mode = r.get("timer_mode", "individual")
        self.toggle_mode.label = f"🔀 Mode: {'Individual' if mode == 'individual' else 'Synced Pod'}"
        self.toggle_autostart.label = f"⚡ Auto-Start: {'ON' if r.get('auto_start', 1) else 'OFF'}"
        self.toggle_chimes.label = f"🔊 Chimes: {'ON' if r.get('voice_alerts', 1) else 'OFF'}"
        self.toggle_cam.label = f"📹 Cam-Only: {'ON' if r.get('require_video') else 'OFF'}"
        self.toggle_rename.label = f"🏷️ VC Rename: {'ON' if r.get('rename_channel', 1) else 'OFF'}"

    def _build_embed(self) -> discord.Embed:
        r = self.room
        notif_id = r.get("notification_channel_id")
        notif_str = f"<#{notif_id}>" if notif_id else f"<#{r['channel_id']}> *(VC's built-in chat)*"
        mode_str = (
            "Individual Timers *(each student runs their own clock & To-Do)*"
            if r.get("timer_mode", "individual") == "individual"
            else "Synced Group Pod *(everyone shares one clock + VC chimes)*"
        )
        return discord.Embed(
            title=f"📚 Configure Public Room: {r['room_name']}",
            description=(
                f"• **Voice Channel:** <#{r['channel_id']}>\n"
                f"• **Timer Mode:** {mode_str}\n"
                f"• **Pod Fallback Interval:** `{r['focus_mins']}m Focus / {r['break_mins']}m Break`\n"
                f"• **Timer Card Channel:** {notif_str}\n"
                f"• **Auto-Start on Join:** `{'ON' if r.get('auto_start', 1) else 'OFF'}`\n"
                f"• **Voice Audio Chimes (Pod mode):** `{'ON' if r.get('voice_alerts', 1) else 'OFF'}`\n"
                f"• **Camera-Only Enforced:** `{'ON' if r.get('require_video') else 'OFF'}`\n"
                f"• **VC Name Status:** `{'ON' if r.get('rename_channel', 1) else 'OFF'}`"
            ),
            colour=discord.Colour.blurple(),
        )

    async def _reload_and_edit(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        fresh = await self.bot.db.get_room(int(self.room["channel_id"]))
        if fresh is not None:
            self.room = fresh
        self._sync()
        if interaction.response.is_done():
            await interaction.edit_original_response(content=notice, embed=self._build_embed(), view=self)
        else:
            await interaction.response.edit_message(content=notice, embed=self._build_embed(), view=self)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text, discord.ChannelType.voice],
        placeholder="Where to send timer cards? (Unselect = VC's built-in chat)",
        min_values=0,
        max_values=1,
        row=0,
    )
    async def notif_select(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        cid = int(self.room["channel_id"])
        notif_id = select.values[0].id if select.values else None
        if notif_id == cid:
            notif_id = None
        await self.bot.db.update_room(cid, notification_channel_id=notif_id, last_message_id=None)
        await self.bot.engine.refresh_status_message(cid, repost=True, ping_members=False)
        await self._reload_and_edit(interaction, notice="✅ Updated timer notification channel.")

    @discord.ui.button(label="⏱️ Change Interval", style=discord.ButtonStyle.primary, row=1)
    async def change_interval(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import CustomPomodoroModal
        modal = CustomPomodoroModal(self.bot, int(self.room["channel_id"]))
        modal.focus_mins.default = str(self.room["focus_mins"])
        modal.break_mins.default = str(self.room["break_mins"])
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="⚡ Auto-Start: ON", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_autostart(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = int(self.room["channel_id"])
        await self.bot.db.update_room(cid, auto_start=0 if self.room.get("auto_start", 1) else 1)
        await self._reload_and_edit(interaction)

    @discord.ui.button(label="🔊 Chimes: ON", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_chimes(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = int(self.room["channel_id"])
        await self.bot.db.update_room(cid, voice_alerts=0 if self.room.get("voice_alerts", 1) else 1)
        await self._reload_and_edit(interaction)

    @discord.ui.button(label="📹 Cam-Only: OFF", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_cam(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from services.timer_engine import format_vc_status_name
        cid = int(self.room["channel_id"])
        new_val = 0 if self.room.get("require_video") else 1
        updated = await self.bot.db.update_room(cid, require_video=new_val)
        ch = self.guild.get_channel(cid)
        if isinstance(ch, discord.VoiceChannel) and updated:
            if updated["rename_channel"]:
                self.bot.engine.rename_limiter.schedule_rename(ch, format_vc_status_name(updated))
            if new_val:
                await self.bot.video_watchdog.enforce_channel_members(ch)
            else:
                self.bot.video_watchdog.cancel_channel(cid)
        await self.bot.engine.refresh_status_message(cid, repost=False, ping_members=False)
        await self._reload_and_edit(interaction)

    @discord.ui.button(label="🏷️ VC Rename: ON", style=discord.ButtonStyle.secondary, row=1)
    async def toggle_rename(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = int(self.room["channel_id"])
        await self.bot.db.update_room(cid, rename_channel=0 if self.room.get("rename_channel", 1) else 1)
        await self._reload_and_edit(interaction)

    @discord.ui.button(label="🔀 Mode: Individual", style=discord.ButtonStyle.primary, row=2)
    async def toggle_mode(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from services.timer_engine import format_vc_status_name
        cid = int(self.room["channel_id"])
        cur = self.room.get("timer_mode", "individual")
        nxt = "pod" if cur == "individual" else "individual"
        await interaction.response.defer(ephemeral=True)
        ch = self.guild.get_channel(cid)
        if cur == "pod":
            await self.bot.engine.stop_to_idle(cid)
        else:
            for pt in await self.bot.db.get_channel_personal_timers(cid):
                await self.bot.tracker.checkpoint_user(self.guild.id, int(pt["user_id"]), str(pt["state"]), "idle")
                self.bot.personal._cancel_stage_task(self.guild.id, int(pt["user_id"]))
                self.bot.personal._cancel_auto_start_task(self.guild.id, int(pt["user_id"]))
            await self.bot.db.clear_channel_personal_timers(cid)
        updated = await self.bot.db.update_room(cid, timer_mode=nxt)
        if isinstance(ch, discord.VoiceChannel) and updated:
            if updated["rename_channel"]:
                self.bot.engine.rename_limiter.schedule_rename(ch, format_vc_status_name(updated))
            humans = [m for m in ch.members if not m.bot]
            if nxt == "individual":
                for m in humans:
                    await self.bot.personal.handle_member_joined(m, ch)
                await self.bot.personal.refresh_room_roster(cid, repost=True)
            else:
                if humans:
                    await self.bot.engine.start_room(cid, channel=ch)
                else:
                    await self.bot.engine.refresh_status_message(cid, repost=True, ping_members=False)
        await self._reload_and_edit(interaction, notice=f"🔀 Room timer mode switched to **{nxt.title()}**.")

    @discord.ui.button(label="📌 Post / Refresh Widget", style=discord.ButtonStyle.success, row=2)
    async def post_widget(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = int(self.room["channel_id"])
        await interaction.response.defer(ephemeral=True)
        await self.bot.engine.refresh_status_message(cid, repost=True, ping_members=False)
        await self._reload_and_edit(interaction, notice="📌 Posted fresh Pomodoro widget!")

    @discord.ui.button(label="🗑️ Remove Timer from VC", style=discord.ButtonStyle.danger, row=2)
    async def remove_timer(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = int(self.room["channel_id"])
        self.bot.video_watchdog.cancel_channel(cid)
        self.bot.engine.cleanup_room_runtime(cid)
        stale = await self.bot.db.get_channel_active_sessions(cid)
        for s in stale:
            await self.bot.tracker.handle_voice_leave(int(s["guild_id"]), int(s["user_id"]))
        await self.bot.db.delete_room(cid)

        rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        gs = await self.bot.db.get_guild_settings(self.guild.id)
        view = PublicRoomsConfigView(self.bot, self.guild, rooms, gs)
        await interaction.response.edit_message(
            content=f"🗑️ Removed Pomodoro timer from <#{cid}> (voice channel kept intact).",
            embed=view._build_embed(),
            view=view,
        )

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.secondary, row=2)
    async def go_back(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        gs = await self.bot.db.get_guild_settings(self.guild.id)
        view = PublicRoomsConfigView(self.bot, self.guild, rooms, gs)
        await interaction.response.edit_message(content=None, embed=view._build_embed(), view=view)


class PublicRoomsConfigView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild: discord.Guild, rooms: list[dict[str, Any]], gs: dict[str, Any]):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild = guild
        self.rooms = rooms
        self.gs = gs
        self._sync()

    def _sync(self) -> None:
        if self.rooms:
            self.edit_existing_select.options = [
                discord.SelectOption(
                    label=f"{r['room_name'][:75]} ({r['focus_mins']}/{r['break_mins']})",
                    description="Cam-Only" if r.get("require_video") else "Standard Study Room",
                    value=str(r["channel_id"]),
                )
                for r in self.rooms[:25]
            ]
        else:
            self.remove_item(self.edit_existing_select)

    def _build_embed(self) -> discord.Embed:
        lines = [
            f"• <#{r['channel_id']}> (`{r['focus_mins']}/{r['break_mins']}`"
            + (" • 📹 Cam-Only" if r.get("require_video") else "")
            + (f" • Widget in <#{r['notification_channel_id']}>" if r.get("notification_channel_id") else " • Widget in VC chat")
            + ")"
            for r in self.rooms
        ] or ["`No public Pomodoro study rooms yet. Select an existing VC below or create a new one!`"]
        return discord.Embed(
            title="📚 Manage Public Study VCs",
            description=(
                "Use the first dropdown to **attach a Pomodoro timer to an already-existing Voice Channel**.\n"
                "Use the second dropdown to configure intervals, notification channel, Camera-Only mode, or remove a timer.\n\n"
                "**Current Public Study Rooms:**\n" + "\n".join(lines)
            ),
            colour=discord.Colour.blurple(),
        )

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.voice],
        placeholder="Select an EXISTING Voice Channel to add as a Public Study Room...",
        row=0,
    )
    async def attach_existing_vc(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        selected = select.values[0]
        if self.gs.get("jtc_hub_channel_id") and selected.id == int(self.gs["jtc_hub_channel_id"]):
            await interaction.response.send_message(
                "⚠️ That channel is your **Join-to-Create Hub**! Pick a different voice channel for a shared Public Study Room.",
                ephemeral=True,
            )
            return

        existing = await self.bot.db.get_room(selected.id)
        if existing is not None:
            view = EditPublicRoomView(self.bot, self.guild, existing)
            await interaction.response.edit_message(
                content=f"<#{selected.id}> is already configured! Adjust its options below:",
                embed=view._build_embed(),
                view=view,
            )
            return

        await interaction.response.defer(ephemeral=True)
        ch = self.guild.get_channel(selected.id)
        room_name = ch.name if isinstance(ch, discord.VoiceChannel) else selected.name
        room = await self.bot.db.create_room(
            channel_id=selected.id,
            guild_id=self.guild.id,
            room_name=room_name[:45],
            focus_mins=50,
            break_mins=10,
            auto_start=True,
            voice_alerts=True,
            rename_channel=True,
            is_temporary=False,
        )
        if isinstance(ch, discord.VoiceChannel):
            self.bot.engine.register_channel(ch)
            self.bot.personal.register_channel(ch)
            humans = [m for m in ch.members if not m.bot]
            for m in humans:
                await self.bot.tracker.handle_voice_join(self.guild.id, m.id, ch.id, room["state"])
                await self.bot.personal.handle_member_joined(m, ch)
            await self.bot.personal.refresh_room_roster(ch.id, repost=True)

        fresh = await self.bot.db.get_room(selected.id)
        view = EditPublicRoomView(self.bot, self.guild, fresh or room)
        await interaction.edit_original_response(
            content=f"✅ Attached Individual Study Hall controls to <#{selected.id}>! (Switch to Synced Pod in options below if needed.)",
            embed=view._build_embed(),
            view=view,
        )

    @discord.ui.select(placeholder="Configure or remove an already-added Public Room...", row=1)
    async def edit_existing_select(self, interaction: discord.Interaction, select: discord.ui.Select) -> None:
        cid = int(select.values[0])
        room = await self.bot.db.get_room(cid)
        if room is None:
            await interaction.response.send_message("Room not found.", ephemeral=True)
            return
        view = EditPublicRoomView(self.bot, self.guild, room)
        await interaction.response.edit_message(content=None, embed=view._build_embed(), view=view)

    @discord.ui.button(label="➕ Create New Public VC", style=discord.ButtonStyle.primary, row=2)
    async def create_new_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        async def _done(sub_inter: discord.Interaction, notice: str) -> None:
            rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
            gs = await self.bot.db.get_guild_settings(self.guild.id)
            view = PublicRoomsConfigView(self.bot, self.guild, rooms, gs)
            await sub_inter.edit_original_response(content=notice, embed=view._build_embed(), view=view)

        await interaction.response.send_modal(AddPublicRoomModal(self.bot, self.guild, _done))

    @discord.ui.button(label="← Back to Setup", style=discord.ButtonStyle.secondary, row=2)
    async def back_setup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = await build_setup_embed(self.bot, self.guild)
        gs = await self.bot.db.get_guild_settings(self.guild.id)
        view = SetupWizardView(self.bot, self.guild, gs)
        await interaction.response.edit_message(content=None, embed=embed, view=view)


class SetupWizardView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild: discord.Guild, gs: dict[str, Any]):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.gs = gs
        self._sync_labels()

    def _sync_labels(self) -> None:
        self.toggle_ctrl.label = (
            "Controls: Anyone in VC" if self.gs["control_mode"] == "vc_members" else "Controls: Admins Only"
        )
        self.toggle_jtc_lock.label = (
            "New JTC Rooms: Locked" if self.gs["jtc_default_locked"] else "New JTC Rooms: Open"
        )
        self.toggle_checkin.label = f"Auto Check-In: {'ON' if self.gs['auto_checkin_enabled'] else 'OFF'}"

    async def _refresh(self, interaction: discord.Interaction, notice: str | None = None) -> None:
        self.gs = await self.bot.db.get_guild_settings(self.guild.id)
        self._sync_labels()
        embed = await build_setup_embed(self.bot, self.guild)
        if interaction.response.is_done():
            await interaction.edit_original_response(content=notice, embed=embed, view=self)
        else:
            await interaction.response.edit_message(content=notice, embed=embed, view=self)

    @discord.ui.button(label="⚡ Quick Auto-Setup (Recommended)", style=discord.ButtonStyle.success, row=0)
    async def quick_setup(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        me = self.guild.me
        if me is None or not me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "⚠️ I need the **Manage Channels** server permission to create channels automatically.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)

        category = discord.utils.get(self.guild.categories, name="📚 Study Space")
        if category is None:
            category = await self.guild.create_category("📚 Study Space", reason="FMG Study Bot auto-setup")

        checkin_ch = discord.utils.get(self.guild.text_channels, name="daily-checkin")
        if checkin_ch is None:
            checkin_ch = await self.guild.create_text_channel("daily-checkin", category=category, reason="FMG Study Bot auto-setup")

        planner_ch = discord.utils.get(self.guild.text_channels, name="study-hub")
        if planner_ch is None:
            planner_ch = await self.guild.create_text_channel("study-hub", category=category, reason="FMG Study Bot auto-setup")

        pub_vc = None
        existing_rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        if existing_rooms:
            ch = self.guild.get_channel(int(existing_rooms[0]["channel_id"]))
            if isinstance(ch, discord.VoiceChannel):
                pub_vc = ch
        if pub_vc is None:
            pub_vc = discord.utils.get(self.guild.voice_channels, name="Study Hall")
        if pub_vc is None:
            pub_vc = await self.guild.create_voice_channel("Study Hall", category=category, reason="FMG Study Bot auto-setup")
        self.bot.engine.register_channel(pub_vc)
        self.bot.personal.register_channel(pub_vc)
        if await self.bot.db.get_room(pub_vc.id) is None:
            await self.bot.db.create_room(
                channel_id=pub_vc.id,
                guild_id=self.guild.id,
                room_name="Study Hall",
                focus_mins=50,
                break_mins=10,
                auto_start=True,
                voice_alerts=True,
                rename_channel=True,
                timer_mode="individual",
                is_temporary=False,
            )
            humans = [m for m in pub_vc.members if not m.bot]
            for m in humans:
                await self.bot.tracker.handle_voice_join(self.guild.id, m.id, pub_vc.id, "idle")
                await self.bot.personal.handle_member_joined(m, pub_vc)
            await self.bot.personal.refresh_room_roster(pub_vc.id, repost=True)

        jtc_hub = None
        if self.gs.get("jtc_hub_channel_id"):
            ch = self.guild.get_channel(int(self.gs["jtc_hub_channel_id"]))
            if isinstance(ch, discord.VoiceChannel):
                jtc_hub = ch
        if jtc_hub is None:
            jtc_hub = discord.utils.get(self.guild.voice_channels, name="➕ Create Study Room")
        if jtc_hub is None:
            jtc_hub = await self.guild.create_voice_channel("➕ Create Study Room", category=category, reason="FMG Study Bot auto-setup")

        await self.bot.db.update_guild_settings(
            self.guild.id,
            jtc_category_id=category.id,
            jtc_hub_channel_id=jtc_hub.id,
            checkin_channel_id=checkin_ch.id,
            planner_channel_id=planner_ch.id,
            default_pomodoro_channel_id=pub_vc.id,
        )

        # If someone is already sitting in the newly linked JTC hub, create their room now
        for m in [m for m in jtc_hub.members if not m.bot]:
            await self.bot.jtc.handle_hub_join(m, jtc_hub)

        # Post the pinned hub panel cleanly
        await planner_ch.send(embed=build_pinned_hub_embed(self.guild.name), view=build_pinned_hub_view())

        await self._refresh(
            interaction,
            notice=(
                f"✅ Auto-setup complete! Created/linked {pub_vc.mention}, {jtc_hub.mention}, "
                f"{checkin_ch.mention}, and posted the Student Hub panel in {planner_ch.mention}."
            ),
        )

    @discord.ui.button(label="📚 Public Study VCs", style=discord.ButtonStyle.primary, row=0)
    async def manage_public_vcs(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        gs = await self.bot.db.get_guild_settings(self.guild.id)
        view = PublicRoomsConfigView(self.bot, self.guild, rooms, gs)
        await interaction.response.edit_message(content=None, embed=view._build_embed(), view=view)

    @discord.ui.button(label="📌 Post Hub Buttons", style=discord.ButtonStyle.primary, row=0)
    async def post_hub(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cid = self.gs.get("planner_channel_id")
        target = self.guild.get_channel(int(cid)) if cid else interaction.channel
        if not isinstance(target, discord.TextChannel):
            await interaction.response.send_message("Select a text channel first.", ephemeral=True)
            return
        await target.send(embed=build_pinned_hub_embed(self.guild.name), view=build_pinned_hub_view())
        await interaction.response.send_message(f"📌 Posted the Student Hub buttons in {target.mention}.", ephemeral=True)

    @discord.ui.button(label="📹 Cam-Only Rooms", style=discord.ButtonStyle.secondary, row=0)
    async def cam_rooms_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        rooms = [r for r in await self.bot.db.get_guild_rooms(self.guild.id) if not r["is_temporary"]]
        gs = await self.bot.db.get_guild_settings(self.guild.id)
        view = CamRoomConfigView(self.bot, self.guild, rooms, gs)
        await interaction.response.edit_message(embed=view._build_embed(), view=view)

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="Set Daily Check-In Channel...",
        row=1,
    )
    async def select_checkin(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        ch = select.values[0]
        await self.bot.db.update_guild_settings(self.guild.id, checkin_channel_id=ch.id)
        await self._refresh(interaction, notice=f"☀️ Check-in channel set to <#{ch.id}>.")

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.voice],
        placeholder="Set Join-to-Create Hub Voice Channel...",
        row=2,
    )
    async def select_jtc(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        ch = select.values[0]
        cat_id = ch.category_id if hasattr(ch, "category_id") else None
        # Ensure the JTC hub isn't also registered as a public Pomodoro room
        if await self.bot.db.get_room(ch.id) is not None:
            self.bot.engine.cleanup_room_runtime(ch.id)
            await self.bot.db.delete_room(ch.id)
        await self.bot.db.update_guild_settings(
            self.guild.id,
            jtc_hub_channel_id=ch.id,
            jtc_category_id=cat_id,
        )
        resolved = self.guild.get_channel(ch.id)
        if isinstance(resolved, discord.VoiceChannel):
            for m in [m for m in resolved.members if not m.bot]:
                await self.bot.jtc.handle_hub_join(m, resolved)
        await self._refresh(interaction, notice=f"➕ Join-to-Create Hub set to <#{ch.id}>.")

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="Set Student Hub / Planner Channel...",
        row=3,
    )
    async def select_planner(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect) -> None:
        ch = select.values[0]
        await self.bot.db.update_guild_settings(self.guild.id, planner_channel_id=ch.id)
        await self._refresh(interaction, notice=f"🗓️ Student Hub channel set to <#{ch.id}>.")

    @discord.ui.button(label="Controls: Anyone in VC", style=discord.ButtonStyle.secondary, row=4)
    async def toggle_ctrl(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        nxt = "admins_only" if self.gs["control_mode"] == "vc_members" else "vc_members"
        await self.bot.db.update_guild_settings(self.guild.id, control_mode=nxt)
        await self._refresh(interaction)

    @discord.ui.button(label="New JTC Rooms: Locked", style=discord.ButtonStyle.secondary, row=4)
    async def toggle_jtc_lock(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        nxt = 0 if self.gs["jtc_default_locked"] else 1
        await self.bot.db.update_guild_settings(self.guild.id, jtc_default_locked=nxt)
        await self._refresh(interaction)

    @discord.ui.button(label="Auto Check-In: ON", style=discord.ButtonStyle.secondary, row=4)
    async def toggle_checkin(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        nxt = 0 if self.gs["auto_checkin_enabled"] else 1
        await self.bot.db.update_guild_settings(self.guild.id, auto_checkin_enabled=nxt)
        await self._refresh(interaction)

    @discord.ui.button(label="📅 Timezone & Exam", style=discord.ButtonStyle.primary, row=4)
    async def edit_exam(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        async def _done(sub_inter: discord.Interaction) -> None:
            await self._refresh(sub_inter, notice="✅ Updated timezone & exam settings.")

        modal = ExamConfigModal(self.bot, self.guild.id, _done)
        modal.timezone.default = self.gs["timezone"]
        modal.reset_hour.default = str(self.gs["day_reset_hour"])
        modal.exam_name.default = self.gs.get("exam_name", "FMGE")
        modal.exam_date.default = self.gs.get("exam_date") or ""
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🔊 Test Chime", style=discord.ButtonStyle.secondary, row=4)
    async def test_chime_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        target_vc: discord.VoiceChannel | None = None
        if isinstance(interaction.user, discord.Member) and interaction.user.voice and isinstance(interaction.user.voice.channel, discord.VoiceChannel):
            target_vc = interaction.user.voice.channel
        if target_vc is None:
            rooms = await self.bot.db.get_guild_rooms(self.guild.id)
            for r in rooms:
                ch = self.guild.get_channel(int(r["channel_id"]))
                if isinstance(ch, discord.VoiceChannel):
                    target_vc = ch
                    break
        if target_vc is None and self.guild.voice_channels:
            target_vc = self.guild.voice_channels[0]
        if target_vc is None:
            await interaction.response.send_message(
                "Create or join a Voice Channel first so I have a channel to test audio in.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        ok, detail = await self.bot.audio.test_chime(target_vc, stage="focus")
        prefix = "✅" if ok else "⚠️"
        await interaction.followup.send(f"{prefix} **Voice Audio Check:** {detail}", ephemeral=True)
