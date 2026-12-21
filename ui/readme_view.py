from __future__ import annotations

from typing import Any

import discord


def _format_hour_12h(hour: int) -> str:
    h = int(hour) % 24
    suffix = "AM" if h < 12 else "PM"
    disp = h % 12 or 12
    return f"{disp}:00 {suffix}"


def _resolve_channel_mention(
    guild: discord.Guild | None,
    channel_id: int | None,
    fallback: str,
) -> str:
    if guild is not None and channel_id is not None:
        ch = guild.get_channel(int(channel_id))
        if ch is not None:
            return ch.mention
    return fallback


def build_readme_embed(
    guild_name: str,
    gs: dict[str, Any] | None = None,
    rooms: list[dict[str, Any]] | None = None,
    guild: discord.Guild | None = None,
) -> discord.Embed:
    """Build a friendly, scannable student manual and FAQ embed for `/readme`."""
    settings = gs or {}
    exam_name = str(settings.get("exam_name") or "FMGE")
    tz_name = str(settings.get("timezone") or "Asia/Kolkata")
    reset_str = _format_hour_12h(int(settings.get("day_reset_hour", 4)))

    hub_mention = _resolve_channel_mention(guild, settings.get("planner_channel_id"), "**#study-hub**")
    checkin_mention = _resolve_channel_mention(guild, settings.get("checkin_channel_id"), "**#daily-checkin**")
    jtc_mention = _resolve_channel_mention(guild, settings.get("jtc_hub_channel_id"), "**➕ Create Study Room**")

    pub_rooms = [r for r in (rooms or []) if not r.get("is_temporary")]
    if pub_rooms:
        rendered_halls: list[str] = []
        for r in pub_rooms[:2]:
            cid = int(r["channel_id"])
            ch = guild.get_channel(cid) if guild is not None else None
            rendered_halls.append(ch.mention if ch is not None else f"**{r.get('room_name', 'Study Hall')}**")
        extra = len(pub_rooms) - 2
        hall_mention = ", ".join(rendered_halls) + (f" (+{extra} more)" if extra > 0 else "")
    else:
        hall_mention = "**Study Hall VC**"

    embed = discord.Embed(
        title=f"📖 {exam_name} Study Bot — Quick Guide & FAQs",
        description=(
            "Welcome! This bot tracks your **real focused study time**, runs your **daily `/plan` checklist**, "
            "logs **MCQs & accuracy**, and powers fair **per-topic leaderboards**.\n"
            "*No Discord experience needed — almost everything works with simple buttons.*\n\n"
            f"📍 **Server Shortcuts:** Hub {hub_mention} • Check-In {checkin_mention} • "
            f"Hall {hall_mention} • Private Room {jtc_mention}"
        ),
        colour=discord.Colour.blurple(),
    )

    embed.add_field(
        name="🚀 1. Start Studying in 10 Seconds",
        value=(
            f"1. Open {hub_mention} and tap a button (`📋 My /plan`, `📝 Log MCQs`, `🏆 Leaderboards`, `👤 Profile & Stats`).\n"
            f"2. Join {hall_mention} for your **own personal Pomodoro timer** (`50/10` default), "
            f"or join {jtc_mention} to spawn a private room & invite friends.\n"
            "3. When prompted in VC chat, link a **`/plan` task** or pick your **Subject & Topic** so your minutes log to the right subject!"
        ),
        inline=False,
    )

    embed.add_field(
        name="📋 2. Your Daily /plan Checklist",
        value=(
            "• **Manual Checklist (No Rigid Timetable):** Add **Video Lectures**, **QBank / MCQs**, **Custom Tasks**, "
            "or **Untimed Tasks** (`0m`) to **Today** or **Tomorrow**.\n"
            "• **Optional Helpers:** Video playback speeds (`0.75x–2.0x`) & Notes time (`0m` by default) are optional; "
            "QBank lets you choose solving pace or custom minutes.\n"
            "• **12:00 AM Sleep Guardrail:** If Today's remaining tasks + breaks project past **12:00 AM**, "
            "`/plan` warns you first so you can move overflow tasks to **Tomorrow** and protect your sleep cycle.\n"
            "• **♻️ Allot Free Time:** Studied first and added a task later? Tap **♻️ Allot Free Time** in `/plan`."
        ),
        inline=False,
    )

    embed.add_field(
        name="🏆 3. MCQs, Leaderboards & Profile",
        value=(
            "• **`/mcq` (or `📝 Log MCQs`):** Log questions + score (e.g. `68`, `75%`, or `68/90`) across "
            "**20 subjects** (19 MBBS subjects + `General / Mixed`) and **syllabus or custom topics**.\n"
            "• **`/leaderboard`:** Compare **⏱️ Focused Hours**, **📝 MCQs Solved**, and **🎯 MCQ Accuracy %** across "
            "**Today / Week / All-Time** — filtered by **Overall**, **Subject**, or **Topic**.\n"
            "• **`/profile`:** View Today's progress, 7-day trend, subject/topic hours, and goal bar (share in chat anytime!)."
        ),
        inline=False,
    )

    embed.add_field(
        name="🔔 4. Greetings, 12 AM Nudge & Opt-In Reminders",
        value=(
            f"• **Daily Welcome:** Greets you once per day in {checkin_mention} on your first message or VC join "
            f"*(study day resets at `{reset_str}` {tz_name})*.\n"
            "• **12:00 AM Sleep Nudge:** Active or studying in VC between **12:00 AM – 4:00 AM**? "
            "You'll receive one gentle nudge with a **📆 Move Tasks to Tomorrow** button.\n"
            "• **Zero Unsolicited Pings:** No hourly nag pings! Private **DM task reminders** only trigger if you enable them "
            "in `/plan` Preferences **and** set a time on a task."
        ),
        inline=False,
    )

    embed.add_field(
        name="🎛️ Quick Slash Commands (Optional)",
        value=(
            "• `/plan` — Today & Tomorrow's task checklist\n"
            "• `/mcq` — Quick-log MCQs solved & score\n"
            "• `/subject` — Change VC subject, topic, or linked task\n"
            "• `/timer` — Open VC Pomodoro clock & controls\n"
            "• `/leaderboard` — Hours, MCQs & Accuracy rankings\n"
            "• `/profile` — Report, 7-day stats & privacy"
        ),
        inline=False,
    )

    embed.add_field(
        name="❓ FAQs — Timers & Tasks",
        value=(
            "**Do break minutes inflate Focus hours?**\n"
            "No — only active **Focus** minutes count toward `/leaderboard` and `/profile`.\n"
            "**What if I switch subjects mid-session or disconnect?**\n"
            "Switch via `/subject` or VC buttons anytime — past minutes stay saved under your previous subject/topic.\n"
            "**What is an Untimed Task?**\n"
            "Leave time blank/`0m` — no midnight warnings, full Focus blocks (`50m`), and check it off whenever done."
        ),
        inline=False,
    )

    embed.add_field(
        name="❓ FAQs — Leaderboards, Camera & Privacy",
        value=(
            "**Why aren't my MCQs on Accuracy % yet?**\n"
            "MCQ Accuracy % requires **≥ 10 MCQs** in that filter; **📝 MCQs Solved** shows immediately from 1 MCQ.\n"
            "**Do I need my camera on?**\n"
            "Only in rooms marked **📹 Cam-Only** by admins (or if a private room host toggles **📹 Cam: ON**).\n"
            "**How do I hide my checklist or MCQ scores?**\n"
            "Tap **🔒 Privacy** inside `/profile` to hide your checklist, stats details & MCQ rankings *(Focused Hours stay public)*."
        ),
        inline=False,
    )

    hub_ch = guild.get_channel(int(settings["planner_channel_id"])) if (guild and settings.get("planner_channel_id")) else None
    hub_footer_name = f"#{hub_ch.name}" if hub_ch is not None else "#study-hub"
    embed.set_footer(text=f"Tip: Tap any button in {hub_footer_name} if you prefer clicking over typing commands!")
    return embed
