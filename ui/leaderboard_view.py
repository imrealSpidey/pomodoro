from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from db.database import get_study_date, get_week_bounds
from services.duration_parser import format_seconds
from services.syllabus import (
    SUBJECTS,
    build_topic_dropdown_choices,
    format_subject_topic,
    normalize_subject,
    normalize_topic_key,
)

if TYPE_CHECKING:
    from bot import StudyBot

PAGE_SIZE = 10
MCQ_ACCURACY_MIN_QUESTIONS = 10


async def build_leaderboard_embed(
    bot: StudyBot,
    guild: discord.Guild,
    viewer: discord.Member,
    category: str = "focus",  # 'focus' | 'mcq_volume' | 'mcq_accuracy' (plus legacy aliases)
    period: str = "today",  # 'today' | 'week' | 'total'
    subject: str | None = None,
    topic: str | None = None,
    page: int = 0,
) -> tuple[discord.Embed, int]:
    # Support legacy category values gracefully
    if category in ("today", "week", "total"):
        period = category
        category = "focus"
    elif category == "mcq":
        category = "mcq_accuracy"

    gs = await bot.db.get_guild_settings(guild.id)
    today_obj = get_study_date(tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
    today_str = today_obj.isoformat()
    week_start, week_end = get_week_bounds(today_obj)

    canon_subj = (normalize_subject(subject) or subject.strip()) if subject else None
    clean_topic = topic.strip() if (topic and topic.strip()) else None

    if period == "today":
        start_d, end_d = today_str, today_str
        period_lbl = f"Today ({today_str})"
    elif period == "week":
        start_d, end_d = week_start, week_end
        period_lbl = f"This Week ({week_start} → {week_end})"
    else:
        start_d, end_d = None, None
        period_lbl = "All-Time"

    scope_lbl = format_subject_topic(canon_subj, clean_topic) if canon_subj else "All Subjects (Overall)"

    if category in ("mcq_volume", "mcq_accuracy"):
        is_acc = category == "mcq_accuracy"
        min_q = MCQ_ACCURACY_MIN_QUESTIONS if is_acc else 0
        sort_by = "accuracy" if is_acc else "volume"
        rows = await bot.db.get_mcq_leaderboard(
            guild.id,
            start_d,
            end_d,
            subject=canon_subj,
            topic=clean_topic,
            sort_by=sort_by,
            min_questions=min_q,
        )
        total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        title_prefix = "🎯 MCQ Accuracy %" if is_acc else "📝 MCQs Solved"
        embed = discord.Embed(
            title=f"{title_prefix} — {scope_lbl}",
            description=f"**Period:** `{period_lbl}`" + (f" • *Min {min_q} MCQs to qualify*" if is_acc else ""),
            colour=discord.Colour.green() if is_acc else discord.Colour.teal(),
        )
        if not chunk:
            empty_msg = (
                f"\n\nNo public MCQ entries qualify for **{scope_lbl}** ({period_lbl})"
                + (f" with at least **{min_q} MCQs**." if is_acc else ".")
                + "\nRun `/mcq` to log your questions & score!"
            )
            embed.description = (embed.description or "") + empty_msg
        else:
            lines: list[str] = []
            for idx, r in enumerate(chunk, start=page * PAGE_SIZE + 1):
                uid = int(r["user_id"])
                member = guild.get_member(uid)
                name = member.display_name if member else (r.get("display_name") or f"Student {uid}")
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx}`")
                if is_acc:
                    lines.append(
                        f"{medal} **{name}** — **{r['accuracy_pct']}%** "
                        f"({r['correct_answers']}/{r['total_questions']} MCQs)"
                    )
                else:
                    lines.append(
                        f"{medal} **{name}** — **{r['total_questions']} MCQs** "
                        f"({r['accuracy_pct']}% • {r['correct_answers']} correct)"
                    )
            embed.description = (embed.description or "") + "\n\n" + "\n".join(lines)

        viewer_rank = next((i for i, r in enumerate(rows, start=1) if int(r["user_id"]) == viewer.id), None)
        if viewer_rank is not None:
            vr = rows[viewer_rank - 1]
            footer_rank = f"Your Rank: #{viewer_rank} • {vr['total_questions']} MCQs ({vr['accuracy_pct']}%)"
        else:
            footer_rank = (
                f"Need {min_q}+ public MCQs in this filter to rank on Accuracy"
                if is_acc
                else "No public MCQs logged for this filter yet"
            )
        embed.set_footer(text=f"{footer_rank}  |  Page {page + 1}/{total_pages}")
        return embed, total_pages

    # Focus-hours leaderboard
    rows = await bot.tracker.get_focus_leaderboard_with_live(
        guild.id,
        period,
        subject=canon_subj,
        topic=clean_topic,
    )
    total_pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

    embed = discord.Embed(
        title=f"⏱️ Focused Hours — {scope_lbl}",
        description=f"**Period:** `{period_lbl}`",
        colour=discord.Colour.gold() if period == "total" else discord.Colour.blurple(),
    )

    if not chunk:
        embed.description = (
            (embed.description or "")
            + f"\n\nNo focused hours logged yet for **{scope_lbl}** ({period_lbl}).\n"
            "Tag your `/subject` or link a `/plan` task in any Study Hall VC!"
        )
    else:
        live_map = await bot.tracker.get_live_focus_by_user(guild.id, subject=canon_subj, topic=clean_topic)
        lines = []
        for idx, r in enumerate(chunk, start=page * PAGE_SIZE + 1):
            uid = int(r["user_id"])
            member = guild.get_member(uid)
            name = member.display_name if member else (r.get("display_name") or f"Student {uid}")
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"`#{idx}`")
            live_dot = ""
            if uid in live_map:
                info = await bot.tracker.get_live_session_info(guild.id, uid)
                if info and info["stage"] == "focus":
                    tag = format_subject_topic(info.get("subject_tag"), info.get("topic_tag")) if info.get("subject_tag") else ""
                    live_dot = f" 🟢 ({tag})" if tag else " 🟢"
            lines.append(f"{medal} **{name}** — **{format_seconds(int(r['focus_secs']))}**{live_dot}")
        embed.description = (embed.description or "") + "\n\n" + "\n".join(lines)

    viewer_rank = next((i for i, r in enumerate(rows, start=1) if int(r["user_id"]) == viewer.id), None)
    if viewer_rank is not None:
        v_secs = int(rows[viewer_rank - 1]["focus_secs"])
        footer_rank = f"Your Rank: #{viewer_rank} • {format_seconds(v_secs)} focused"
    else:
        footer_rank = "Your Rank: Unranked (0m focused in this filter)"
    embed.set_footer(text=f"{footer_rank}  |  Page {page + 1}/{total_pages} • Strict Focus time only")
    return embed, total_pages


class LeaderboardView(discord.ui.View):
    def __init__(
        self,
        bot: StudyBot,
        guild: discord.Guild,
        viewer: discord.Member,
        category: str = "focus",
        period: str = "today",
        subject: str | None = None,
        topic: str | None = None,
        custom_topics_for_subject: list[dict[str, Any]] | None = None,
    ):
        super().__init__(timeout=300)
        self.bot = bot
        self.guild = guild
        self.viewer = viewer
        if category in ("today", "week", "total"):
            self.period = category
            self.category = "focus"
        elif category == "mcq":
            self.category = "mcq_accuracy"
            self.period = period
        else:
            self.category = category
            self.period = period
        self.subject = (normalize_subject(subject) or subject.strip()) if subject else None
        self.topic = topic.strip() if (topic and topic.strip()) else None
        self.custom_topics_rows: list[dict[str, Any]] = list(custom_topics_for_subject or [])
        self.page = 0
        self.total_pages = 1
        self._rebuild_items()

    def _active_custom_row(self) -> dict[str, Any] | None:
        if not self.subject or not self.topic:
            return None
        key = normalize_topic_key(self.topic)
        return next(
            (r for r in self.custom_topics_rows if normalize_topic_key(str(r["topic_name"])) == key),
            None,
        )

    def _can_delete_active_custom(self) -> bool:
        row = self._active_custom_row()
        if row is None:
            return False
        if int(row["created_by"]) == self.viewer.id:
            return True
        perms = self.viewer.guild_permissions
        return bool(perms.administrator or perms.manage_guild)

    def _rebuild_items(self) -> None:
        self.clear_items()

        # Row 0: Metric tabs
        metrics = [
            ("focus", "⏱️ Focused Hours"),
            ("mcq_volume", "📝 MCQs Solved"),
            ("mcq_accuracy", "🎯 Accuracy % (10+ Q)"),
        ]
        for key, lbl in metrics:
            style = discord.ButtonStyle.success if (self.category == key and key != "focus") else (
                discord.ButtonStyle.primary if self.category == key else discord.ButtonStyle.secondary
            )
            btn = discord.ui.Button(label=lbl, style=style, row=0)

            async def _m_cb(inter: discord.Interaction, m_key: str = key) -> None:
                self.category = m_key
                self.page = 0
                await self.render_and_edit(inter)

            btn.callback = _m_cb
            self.add_item(btn)

        # Row 1: Period toggles + pagination (5/5 buttons)
        for p_key, p_lbl in (("today", "Today"), ("week", "This Week"), ("total", "All-Time")):
            p_btn = discord.ui.Button(
                label=p_lbl,
                style=discord.ButtonStyle.primary if self.period == p_key else discord.ButtonStyle.secondary,
                row=1,
            )

            async def _p_cb(inter: discord.Interaction, pv: str = p_key) -> None:
                self.period = pv
                self.page = 0
                await self.render_and_edit(inter)

            p_btn.callback = _p_cb
            self.add_item(p_btn)

        prev_btn = discord.ui.Button(label="◀ Prev", style=discord.ButtonStyle.secondary, disabled=(self.page <= 0), row=1)

        async def _prev_cb(inter: discord.Interaction) -> None:
            self.page = max(0, self.page - 1)
            await self.render_and_edit(inter)

        prev_btn.callback = _prev_cb
        self.add_item(prev_btn)

        next_btn = discord.ui.Button(
            label="Next ▶",
            style=discord.ButtonStyle.secondary,
            disabled=(self.page >= self.total_pages - 1),
            row=1,
        )

        async def _next_cb(inter: discord.Interaction) -> None:
            self.page += 1
            await self.render_and_edit(inter)

        next_btn.callback = _next_cb
        self.add_item(next_btn)

        # Row 2: Subject filter (21 options <= 25)
        subj_opts = [
            discord.SelectOption(label="🌐 All Subjects (Overall)", value="__all__", default=(self.subject is None))
        ]
        for s in SUBJECTS:
            subj_opts.append(discord.SelectOption(label=s[:100], value=s, default=(self.subject == s)))
        subj_sel = discord.ui.Select(placeholder="📚 Filter by Subject...", options=subj_opts[:25], row=2)

        async def _subj_cb(inter: discord.Interaction) -> None:
            val = subj_sel.values[0]
            self.subject = None if val == "__all__" else val
            self.topic = None
            self.page = 0
            if self.subject:
                self.custom_topics_rows = await self.bot.db.list_custom_topics(self.guild.id, self.subject, limit=25)
            else:
                self.custom_topics_rows = []
            await self.render_and_edit(inter)

        subj_sel.callback = _subj_cb
        self.add_item(subj_sel)

        # Row 3: Topic filter when a Subject is selected
        if self.subject:
            custom_names = [str(r["topic_name"]) for r in self.custom_topics_rows]
            choices = build_topic_dropdown_choices(
                self.subject,
                custom_names,
                include_full_subject=True,
                include_create_option=False,
                max_total=25,
            )
            t_opts = []
            for lbl, val, is_cust in choices:
                is_def = (val == "__full__" and self.topic is None) or (
                    self.topic is not None and val != "__full__" and normalize_topic_key(val) == normalize_topic_key(self.topic)
                )
                t_opts.append(
                    discord.SelectOption(
                        label=lbl,
                        value=val,
                        description="Custom topic" if is_cust else None,
                        default=is_def,
                    )
                )
            t_sel = discord.ui.Select(placeholder=f"🏷️ Filter by Topic in {self.subject}...", options=t_opts[:25], row=3)

            async def _topic_cb(inter: discord.Interaction) -> None:
                val = t_sel.values[0]
                self.topic = None if val == "__full__" else val
                self.page = 0
                await self.render_and_edit(inter)

            t_sel.callback = _topic_cb
            self.add_item(t_sel)

        # Row 4: Utility actions
        action_row = 4 if self.subject else 3
        ref_btn = discord.ui.Button(label="🔄 Refresh", style=discord.ButtonStyle.secondary, row=action_row)

        async def _ref_cb(inter: discord.Interaction) -> None:
            await self.render_and_edit(inter)

        ref_btn.callback = _ref_cb
        self.add_item(ref_btn)

        reset_btn = discord.ui.Button(
            label="🌐 Reset Filters",
            style=discord.ButtonStyle.secondary,
            disabled=(self.subject is None and self.topic is None),
            row=action_row,
        )

        async def _reset_cb(inter: discord.Interaction) -> None:
            self.subject = None
            self.topic = None
            self.custom_topics_rows = []
            self.page = 0
            await self.render_and_edit(inter)

        reset_btn.callback = _reset_cb
        self.add_item(reset_btn)

        if self._can_delete_active_custom():
            del_btn = discord.ui.Button(label="🗑️ Delete Custom Topic", style=discord.ButtonStyle.danger, row=action_row)

            async def _del_cb(inter: discord.Interaction) -> None:
                row = self._active_custom_row()
                if row is not None:
                    await self.bot.db.delete_custom_topic(int(row["id"]))
                    self.topic = None
                    if self.subject:
                        self.custom_topics_rows = await self.bot.db.list_custom_topics(
                            self.guild.id, self.subject, limit=25
                        )
                await self.render_and_edit(inter)

            del_btn.callback = _del_cb
            self.add_item(del_btn)

    def _sync_styles(self) -> None:
        self._rebuild_items()

    async def render_and_edit(self, interaction: discord.Interaction) -> None:
        embed, total_pages = await build_leaderboard_embed(
            self.bot,
            self.guild,
            self.viewer,
            category=self.category,
            period=self.period,
            subject=self.subject,
            topic=self.topic,
            page=self.page,
        )
        self.total_pages = total_pages
        self._rebuild_items()
        await interaction.response.edit_message(embed=embed, view=self)
