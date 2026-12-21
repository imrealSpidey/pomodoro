from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date, get_study_date_str, utc_now

if TYPE_CHECKING:
    from bot import StudyBot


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

        if self.action == "plan":
            from ui.planner_view import open_planner_for_user
            await open_planner_for_user(bot, interaction)
            return

        if self.action == "mcq":
            from ui.planner_view import open_mcq_quick_log
            await open_mcq_quick_log(bot, interaction)
            return

        if self.action == "plantmrw":
            gs = await bot.db.get_guild_settings(interaction.guild.id)
            today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
            from_date = today_obj.isoformat()
            to_date = (today_obj + timedelta(days=1)).isoformat()
            moved = await bot.db.bulk_defer_pending_tasks(interaction.guild.id, caller.id, from_date, to_date)
            from ui.planner_view import open_planner_for_user
            if moved > 0:
                view = discord.ui.View(timeout=120)
                open_tmrw = discord.ui.Button(label="📆 Open Tomorrow's /plan", style=discord.ButtonStyle.primary)

                async def _open_cb(sub_inter: discord.Interaction) -> None:
                    await open_planner_for_user(bot, sub_inter, day_offset=1, edit_existing=True)

                open_tmrw.callback = _open_cb
                view.add_item(open_tmrw)
                await interaction.response.send_message(
                    f"📆 Moved **{moved} pending task(s)** from Today (`{from_date}`) to Tomorrow (`{to_date}`). Get a good night's sleep!",
                    view=view,
                    ephemeral=True,
                )
            else:
                await open_planner_for_user(bot, interaction, day_offset=1)
            return

        if self.action == "wrapup":
            await interaction.response.send_message(
                "🌙 Good call! Rest well and come back strong tomorrow morning.",
                ephemeral=True,
            )
            return

        if self.action == "mute":
            prefs = await bot.db.get_user_prefs(caller.id)
            new_val = 0 if prefs.get("auto_checkin_enabled", 1) else 1
            await bot.db.update_user_prefs(caller.id, auto_checkin_enabled=new_val)
            msg = (
                "☀️ Auto daily greetings & 12:00 AM sleep nudges are **ON** for you."
                if new_val
                else "🔕 Auto daily greetings & 12:00 AM sleep nudges are now **muted** for you. Use `/plan` anytime!"
            )
            await interaction.response.send_message(msg, ephemeral=True)
            return

        # Legacy action fallback ('now', 'pick') from older check-in cards
        from ui.planner_view import open_planner_for_user
        await open_planner_for_user(bot, interaction)


class TaskReminderButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^taskrem:(?P<action>[a-z0-9_]+):(?P<guild_id>\d+):(?P<user_id>\d+):(?P<task_id>\d+)$",
):
    def __init__(
        self,
        action: str,
        guild_id: int,
        user_id: int,
        task_id: int,
        *,
        label: str = "",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        row: int | None = None,
        item: discord.ui.Button | None = None,
    ):
        self.action = action
        self.guild_id = guild_id
        self.user_id = user_id
        self.task_id = task_id
        if item is None:
            item = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"taskrem:{action}:{guild_id}:{user_id}:{task_id}",
            )
        super().__init__(item, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> TaskReminderButton:
        assert isinstance(item, discord.ui.Button)
        return cls(
            action=match.group("action"),
            guild_id=int(match.group("guild_id")),
            user_id=int(match.group("user_id")),
            task_id=int(match.group("task_id")),
            item=item,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        caller = interaction.user
        is_eph = interaction.guild is not None

        if caller.id != self.user_id:
            await interaction.response.send_message("This reminder belongs to another student.", ephemeral=is_eph)
            return

        if self.action == "mute":
            await bot.db.update_user_prefs(caller.id, task_reminders_enabled=0)
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="🔕 Task Reminders Muted",
                    description="You won't receive opt-in task reminder DMs unless you re-enable them in `/plan` → ⚙️ Preferences.",
                    colour=discord.Colour.light_grey(),
                ),
                view=None,
            )
            return

        task = await bot.db.get_plan_task(self.task_id)
        if task is None:
            await interaction.response.send_message("That task no longer exists.", ephemeral=is_eph)
            return

        if self.action == "done":
            await bot.db.update_plan_task(self.task_id, status="done", completed_at=utc_now().isoformat())
            if task["task_type"] == "qbank":
                from ui.modals import McqScoreModal
                dm_view = discord.ui.View(timeout=180)
                log_btn = discord.ui.Button(label="📊 Log MCQ Score (Optional)", style=discord.ButtonStyle.success)

                async def _log_cb(sub_inter: discord.Interaction) -> None:
                    async def _after(m_inter: discord.Interaction, res: dict[str, Any]) -> None:
                        await m_inter.response.edit_message(
                            embed=discord.Embed(
                                title=f"🎯 MCQ Score Logged — {res['subject']}",
                                description=f"**Score:** {res['correct_answers']}/{res['total_questions']} (**{res['accuracy_pct']}%**)",
                                colour=discord.Colour.green(),
                            ),
                            view=None,
                        )

                    await sub_inter.response.send_modal(
                        McqScoreModal(
                            bot,
                            self.guild_id,
                            subject=task.get("subject"),
                            topic=task.get("topic"),
                            task=task,
                            on_logged=_after,
                        )
                    )

                log_btn.callback = _log_cb
                dm_view.add_item(log_btn)
                await interaction.response.edit_message(
                    embed=discord.Embed(
                        title=f"✅ Marked Complete: {task['title']}",
                        description="Great job! Tap below if you'd like to log your MCQ score:",
                        colour=discord.Colour.green(),
                    ),
                    view=dm_view,
                )
            else:
                await interaction.response.edit_message(
                    embed=discord.Embed(
                        title=f"✅ Marked Complete: {task['title']}",
                        description="Checked off your `/plan` list!",
                        colour=discord.Colour.green(),
                    ),
                    view=None,
                )
            return

        if self.action == "snooze":
            new_at = utc_now() + timedelta(minutes=30)
            await bot.db.update_plan_task(
                self.task_id,
                user_reminder_at=new_at.isoformat(),
                reminder_sent=0,
            )
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title=f"⏰ Snoozed +30m: {task['title']}",
                    description=f"I'll remind you again <t:{int(new_at.timestamp())}:R> (at <t:{int(new_at.timestamp())}:t>).",
                    colour=discord.Colour.blurple(),
                ),
                view=None,
            )


class StartLateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^late:(?P<action>[a-z0-9_]+):(?P<user_id>\d+):(?P<study_date>\d{4}-\d{2}-\d{2})$",
):
    """Backward-compatible stub for legacy start-late messages."""

    def __init__(self, action: str, user_id: int, study_date: str, *, item: discord.ui.Button):
        self.action = action
        self.user_id = user_id
        self.study_date = study_date
        super().__init__(item)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> StartLateButton:
        assert isinstance(item, discord.ui.Button)
        return cls(match.group("action"), int(match.group("user_id")), match.group("study_date"), item=item)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        from ui.planner_view import open_planner_for_user
        await open_planner_for_user(bot, interaction)


class TaskLateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"^tasklate:(?P<action>[a-z0-9_]+):(?P<user_id>\d+):(?P<task_id>\d+)$",
):
    """Backward-compatible stub for legacy task-late messages."""

    def __init__(self, action: str, user_id: int, task_id: int, *, item: discord.ui.Button):
        self.action = action
        self.user_id = user_id
        self.task_id = task_id
        super().__init__(item)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item[Any],
        match: re.Match[str],
        /,
    ) -> TaskLateButton:
        assert isinstance(item, discord.ui.Button)
        return cls(match.group("action"), int(match.group("user_id")), int(match.group("task_id")), item=item)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: StudyBot = interaction.client  # type: ignore[assignment]
        from ui.planner_view import open_planner_for_user
        await open_planner_for_user(bot, interaction)


def build_checkin_greeting_view(user_id: int, study_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CheckInButton("plan", user_id, study_date, label="📋 Open My /plan", style=discord.ButtonStyle.success, row=0))
    view.add_item(CheckInButton("mcq", user_id, study_date, label="📝 Log MCQs", style=discord.ButtonStyle.primary, row=0))
    view.add_item(CheckInButton("mute", user_id, study_date, label="🔕 Mute Check-Ins", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_night_nudge_view(user_id: int, study_date: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(CheckInButton("plantmrw", user_id, study_date, label="📆 Move Tasks to Tomorrow", style=discord.ButtonStyle.primary, row=0))
    view.add_item(CheckInButton("wrapup", user_id, study_date, label="🌙 Wrapping Up Now", style=discord.ButtonStyle.success, row=0))
    view.add_item(CheckInButton("mute", user_id, study_date, label="🔕 Mute Check-Ins", style=discord.ButtonStyle.secondary, row=0))
    return view


def build_task_reminder_view(guild_id: int, user_id: int, task_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TaskReminderButton("done", guild_id, user_id, task_id, label="✅ Mark Done", style=discord.ButtonStyle.success, row=0))
    view.add_item(TaskReminderButton("snooze", guild_id, user_id, task_id, label="⏰ Snooze +30m", style=discord.ButtonStyle.primary, row=0))
    view.add_item(TaskReminderButton("mute", guild_id, user_id, task_id, label="🔕 Mute Task Reminders", style=discord.ButtonStyle.secondary, row=0))
    return view
