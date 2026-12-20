from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date_str, utc_now

if TYPE_CHECKING:
    from bot import StudyBot


class QuickStartPickerView(discord.ui.View):
    def __init__(self, bot: StudyBot, guild_id: int, user_id: int, study_date: str):
        super().__init__(timeout=180)
        self.bot = bot
        self.guild_id = guild_id
        self.user_id = user_id
        self.study_date = study_date

    async def _set_offset_mins(
        self,
        interaction: discord.Interaction,
        delay_mins: int,
        edit_message: bool = True,
    ) -> None:
        gs = await self.bot.db.get_guild_settings(self.guild_id)
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(gs["timezone"])
        target_utc = utc_now() + timedelta(minutes=delay_mins)
        target_local = target_utc.astimezone(tz)
        hhmm = f"{target_local.hour:02d}:{target_local.minute:02d}"

        await self.bot.db.try_create_checkin(self.guild_id, self.user_id, self.study_date)
        await self.bot.db.update_checkin(
            self.guild_id,
            self.user_id,
            self.study_date,
            planned_start_at=target_utc.isoformat(),
            start_reminder_sent=0,
        )
        plan = await self.bot.db.get_daily_plan(self.guild_id, self.user_id, self.study_date)
        if plan:
            await self.bot.db.update_daily_plan(int(plan["id"]), start_time=hhmm)

        embed = discord.Embed(
            title="⏰ Start Time Saved!",
            description=(
                f"Great — I've noted your study start around <t:{int(target_utc.timestamp())}:t>.\n"
                f"Want to quickly add your lectures or QBank modules now?"
            ),
            colour=discord.Colour.green(),
        )
        v = discord.ui.View(timeout=120)
        open_btn = discord.ui.Button(label="🗓️ Add Tasks to Today's Plan", style=discord.ButtonStyle.primary)

        async def _open_cb(sub_inter: discord.Interaction) -> None:
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(self.bot, sub_inter, edit_existing=True)

        open_btn.callback = _open_cb
        v.add_item(open_btn)
        if edit_message:
            await interaction.response.edit_message(embed=embed, view=v)
        else:
            await interaction.response.send_message(embed=embed, view=v, ephemeral=True)

    @discord.ui.button(label="⚡ Now", style=discord.ButtonStyle.success)
    async def start_now(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_offset_mins(interaction, 0)

    @discord.ui.button(label="In 15 mins", style=discord.ButtonStyle.primary)
    async def in_15(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_offset_mins(interaction, 15)

    @discord.ui.button(label="In 30 mins", style=discord.ButtonStyle.primary)
    async def in_30(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_offset_mins(interaction, 30)

    @discord.ui.button(label="In 1 hour", style=discord.ButtonStyle.primary)
    async def in_60(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._set_offset_mins(interaction, 60)

    @discord.ui.button(label="🕒 Custom Time", style=discord.ButtonStyle.secondary)
    async def custom(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        from ui.modals import StartTimeModal
        from ui.planner_view import open_planner_for_user

        async def _after(sub_inter: discord.Interaction, hhmm: str) -> None:
            await open_planner_for_user(self.bot, sub_inter, edit_existing=True)

        await interaction.response.send_modal(
            StartTimeModal(self.bot, self.guild_id, self.study_date, _after)
        )


class CheckInButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^checkin:(?P<action>[a-z0-9_]+):(?P<user_id>\d+):(?P<study_date>\d{4}-\d{2}-\d{2})$",
):
    def __init__(
        self,
        action: str,
        user_id: int,
        study_date: str,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.user_id = user_id
        self.study_date = study_date
        if item is None:
            item = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"checkin:{action}:{user_id}:{study_date}",
            )
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> CheckInButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            user_id=int(match.group("user_id")),
            study_date=match.group("study_date"),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        caller = interaction.user

        # Compute caller's current study_date cleanly so even if another student clicks, it opens THEIR planner
        gs = await bot.db.get_guild_settings(interaction.guild.id)
        caller_date = get_study_date_str(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))

        if self.action == "plan":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if self.action == "plantmrw":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction, day_offset=1)
            return

        if self.action == "wrapup":
            await interaction.response.send_message(
                "🌙 Good call! Rest well and come back strong tomorrow morning.",
                ephemeral=True,
            )
            return

        if self.action == "now":
            view = QuickStartPickerView(bot, interaction.guild.id, caller.id, caller_date)
            await view._set_offset_mins(interaction, 0, edit_message=False)
            return

        if self.action == "pick":
            view = QuickStartPickerView(bot, interaction.guild.id, caller.id, caller_date)
            await interaction.response.send_message(
                "⏰ When do you plan to start your first study block today?",
                view=view,
                ephemeral=True,
            )
            return

        if self.action == "mute":
            prefs = await bot.db.get_user_prefs(caller.id)
            new_val = 0 if prefs.get("auto_checkin_enabled", 1) else 1
            await bot.db.update_user_prefs(caller.id, auto_checkin_enabled=new_val)
            msg = (
                "☀️ Auto morning check-ins are **ON** for you."
                if new_val
                else "🔕 Auto morning check-ins are now **muted** for you. Use `/plan` anytime to plan your day!"
            )
            await interaction.response.send_message(msg, ephemeral=True)


class StartLateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^late:(?P<action>[a-z0-9_]+):(?P<user_id>\d+):(?P<study_date>\d{4}-\d{2}-\d{2})$",
):
    def __init__(
        self,
        action: str,
        user_id: int,
        study_date: str,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.user_id = user_id
        self.study_date = study_date
        if item is None:
            item = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"late:{action}:{user_id}:{study_date}",
            )
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> StartLateButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            user_id=int(match.group("user_id")),
            study_date=match.group("study_date"),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        caller = interaction.user

        if self.action == "openplan":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if caller.id != self.user_id:
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if self.action == "startnow":
            await bot.db.update_checkin(
                interaction.guild.id,
                caller.id,
                self.study_date,
                planned_start_at=utc_now().isoformat(),
                start_reminder_sent=1,
            )
            await interaction.response.send_message(
                "▶️ Awesome! Join a study VC whenever you're ready—your Pomodoro clock will track your focus!",
                ephemeral=True,
            )
        elif self.action == "push30":
            new_start = utc_now() + timedelta(minutes=30)
            await bot.db.update_checkin(
                interaction.guild.id,
                caller.id,
                self.study_date,
                planned_start_at=new_start.isoformat(),
                start_reminder_sent=0,
            )
            await interaction.response.send_message(
                f"⏰ Start time pushed! I'll check back if you haven't started after <t:{int(new_start.timestamp())}:t>.",
                ephemeral=True,
            )


class TaskLateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^tasklate:(?P<action>[a-z0-9_]+):(?P<user_id>\d+):(?P<task_id>\d+)$",
):
    def __init__(
        self,
        action: str,
        user_id: int,
        task_id: int,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.user_id = user_id
        self.task_id = task_id
        if item is None:
            item = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"tasklate:{action}:{user_id}:{task_id}",
            )
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> TaskLateButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            user_id=int(match.group("user_id")),
            task_id=int(match.group("task_id")),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        caller = interaction.user

        if caller.id != self.user_id:
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        task = await bot.db.get_plan_task(self.task_id)
        if task is None:
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if self.action == "done":
            from ui.planner_view import PostQBankCompleteView, PostVideoCompleteView, open_planner_for_user
            await bot.db.update_plan_task(self.task_id, status="done", completed_at=utc_now().isoformat())
            if task["task_type"] == "qbank":
                embed = discord.Embed(
                    title=f"✅ Completed: {task['title']}",
                    description="Want to log your MCQ score? *(Optional)*",
                    colour=discord.Colour.green(),
                )
                await interaction.response.send_message(
                    embed=embed,
                    view=PostQBankCompleteView(bot, interaction.guild.id, caller.id, task, 0),
                    ephemeral=True,
                )
            elif task["task_type"] == "video":
                embed = discord.Embed(
                    title=f"✅ Completed: {task['title']}",
                    description="Want to add a quick 20m notes revision tomorrow?",
                    colour=discord.Colour.green(),
                )
                await interaction.response.send_message(
                    embed=embed,
                    view=PostVideoCompleteView(bot, interaction.guild.id, caller.id, task, 0),
                    ephemeral=True,
                )
            else:
                await open_planner_for_user(bot, interaction)
        elif self.action == "add30":
            from services.scheduler import hhmm_to_mins, mins_to_hhmm
            new_tot = int(task["total_mins"]) + 30
            new_end = mins_to_hhmm(hhmm_to_mins(task["scheduled_end"]) + 30) if task.get("scheduled_end") else None
            await bot.db.update_plan_task(
                self.task_id,
                total_mins=new_tot,
                scheduled_end=new_end,
                late_reminder_sent=0,
            )
            await interaction.response.send_message("➕ Added 30 minutes to that task block.", ephemeral=True)
        elif self.action == "allot":
            from ui.planner_view import open_allocate_free_time_view
            await open_allocate_free_time_view(
                bot,
                interaction,
                interaction.guild.id,
                caller.id,
                preselect_task_id=self.task_id if self.task_id > 0 else None,
                return_to_planner=True,
            )
        elif self.action == "rebal":
            from ui.planner_view import _default_start_hhmm, _sync_plan_schedule_to_db, open_planner_for_user
            gs = await bot.db.get_guild_settings(interaction.guild.id)
            prefs = await bot.db.get_user_prefs(caller.id)
            plan = await bot.db.fetchone("SELECT * FROM daily_plans WHERE id = ?", (task["plan_id"],))
            if plan:
                tasks = await bot.db.get_plan_tasks(int(plan["id"]))
                now_hhmm = _default_start_hhmm(
                    gs["timezone"], int(gs["day_reset_hour"]), 0, prefs.get("wake_time", "06:00")
                )
                await _sync_plan_schedule_to_db(bot, interaction.guild.id, caller.id, plan, tasks, prefs, now_hhmm)
            await open_planner_for_user(bot, interaction)


def build_checkin_greeting_view(user_id: int, study_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CheckInButton("plan", user_id, study_date, label="🗓️ Plan My Day & Start Time", style=discord.ButtonStyle.success, row=0))
    view.add_item(CheckInButton("now", user_id, study_date, label="⚡ Starting Now", style=discord.ButtonStyle.primary, row=0))
    view.add_item(CheckInButton("pick", user_id, study_date, label="⏰ Pick Start Time", style=discord.ButtonStyle.secondary, row=0))
    view.add_item(CheckInButton("mute", user_id, study_date, label="🔕 Mute Check-Ins", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_night_nudge_view(user_id: int, study_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CheckInButton("plantmrw", user_id, study_date, label="🗓️ Plan Tomorrow (6 AM)", style=discord.ButtonStyle.primary, row=0))
    view.add_item(CheckInButton("wrapup", user_id, study_date, label="🌙 Wrapping Up Now", style=discord.ButtonStyle.success, row=0))
    view.add_item(CheckInButton("mute", user_id, study_date, label="🔕 Mute Check-Ins", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_start_late_view(user_id: int, study_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(StartLateButton("startnow", user_id, study_date, label="▶ Starting Now", style=discord.ButtonStyle.success, row=0))
    view.add_item(StartLateButton("push30", user_id, study_date, label="⏰ Push +30m", style=discord.ButtonStyle.primary, row=0))
    view.add_item(StartLateButton("openplan", user_id, study_date, label="🗓️ Open My Plan", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_task_late_view(user_id: int, task_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    if task_id > 0:
        view.add_item(TaskLateButton("done", user_id, task_id, label="✅ Mark Done", style=discord.ButtonStyle.success, row=0))
        view.add_item(TaskLateButton("add30", user_id, task_id, label="➕ Add 30m", style=discord.ButtonStyle.primary, row=0))
    view.add_item(TaskLateButton("allot", user_id, max(0, task_id), label="♻️ Allot Free Time", style=discord.ButtonStyle.primary, row=0))
    view.add_item(TaskLateButton("rebal", user_id, max(0, task_id), label="🔄 Rebalance Day", style=discord.ButtonStyle.secondary, row=0))
    return view
