from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from services.duration_parser import format_hhmm_12h, format_minutes

VIDEO_SPEED_CHOICES: list[tuple[float, str]] = [
    (0.75, "0.75x (Slow / Careful)"),
    (1.0, "1.0x (Normal)"),
    (1.25, "1.25x (Moderate)"),
    (1.5, "1.5x (Fast)"),
    (1.7, "1.7x (Very Fast)"),
    (2.0, "2.0x (Rapid)"),
]

NOTES_RATIO_CHOICES: list[tuple[float, str]] = [
    (0.0, "None (0% — Video only)"),
    (0.25, "Light (+25% — Quick skim)"),
    (0.5, "Standard (+50% — Read & annotate)"),
    (0.75, "Thorough (+75% — Deep study)"),
]

MCQ_PACE_CHOICES: list[tuple[float, str]] = [
    (0.8, "Fast (~0.8m / MCQ)"),
    (1.0, "Standard (~1.0m / MCQ)"),
    (1.2, "Careful (~1.2m / MCQ)"),
]

MEAL_WINDOWS: list[tuple[str, int, int, int]] = [
    # (label, preferred_start_mins, duration_mins, latest_trigger_mins)
    ("🍳 Breakfast & Reset", 8 * 60, 30, 9 * 60),
    ("🍱 Lunch & Rest", 13 * 60, 45, 14 * 60 + 30),
    ("☕ Evening Chai / Stretch", 17 * 60 + 15, 20, 18 * 60 + 15),
    ("🍽️ Dinner & Break", 20 * 60 + 30, 45, 21 * 60 + 30),
]


def hhmm_to_mins(hhmm: str) -> int:
    h_s, m_s = hhmm.split(":", 1)
    return int(h_s) * 60 + int(m_s)


def mins_to_hhmm(total_mins: int) -> str:
    wrapped = total_mins % (24 * 60)
    h, m = divmod(wrapped, 60)
    return f"{h:02d}:{m:02d}"


def format_offset_mins_12h(total_mins: int) -> str:
    label = format_hhmm_12h(mins_to_hhmm(total_mins))
    if total_mins >= 24 * 60:
        return f"{label} (+1d)"
    return label


def estimate_video_task(
    raw_video_mins: int,
    playback_speed: float = 1.5,
    notes_ratio: float = 0.5,
) -> tuple[int, int, int]:
    """
    Estimate watch time + independent raw-lecture-based notes reading time.
    Returns (watch_mins, notes_mins, total_mins).
    """
    raw_video_mins = max(1, int(raw_video_mins))
    speed = max(0.5, float(playback_speed))
    ratio = max(0.0, float(notes_ratio))
    watch_mins = max(5, int(round(raw_video_mins / speed)))
    notes_mins = int(round(raw_video_mins * ratio))
    return watch_mins, notes_mins, watch_mins + notes_mins


def estimate_qbank_task(
    mcq_count: int,
    mcq_pace_mins: float = 1.0,
    quick_review_mins: int = 0,
) -> tuple[int, int]:
    """
    Estimate MCQ solving time (excluding automatic heavy review).
    Returns (solve_mins, total_mins).
    """
    mcq_count = max(1, int(mcq_count))
    pace = max(0.3, float(mcq_pace_mins))
    solve_mins = max(5, int(round(mcq_count * pace)))
    review = max(0, int(quick_review_mins))
    return solve_mins, solve_mins + review


@dataclass
class ScheduleSlot:
    kind: str  # 'task' | 'meal' | 'break'
    title: str
    start_mins: int
    end_mins: int
    task_id: int | None = None
    task_type: str | None = None
    breakdown: str | None = None

    @property
    def start_hhmm(self) -> str:
        return mins_to_hhmm(self.start_mins)

    @property
    def end_hhmm(self) -> str:
        return mins_to_hhmm(self.end_mins)


@dataclass
class ScheduleResult:
    slots: list[ScheduleSlot]
    task_updates: list[tuple[int, str, str, int]]  # (task_id, scheduled_start, scheduled_end, sort_order)
    start_mins: int
    projected_end_mins: int
    total_study_mins: int
    total_break_meal_mins: int
    advisory_tip: str
    is_past_midnight: bool
    is_tight_sleep: bool


def build_schedule_advisory(
    projected_end_mins: int,
    wake_hhmm: str = "06:00",
    target_sleep_mins: int = 480,
) -> tuple[str, bool, bool]:
    """
    Build encouraging, non-forceful sleep & habit guidance.
    Returns (advisory_message, is_past_midnight, is_tight_sleep).
    """
    wake_mins = hhmm_to_mins(wake_hhmm)
    next_wake_mins = wake_mins + 24 * 60
    sleep_available_mins = max(0, next_wake_mins - projected_end_mins)
    ideal_bedtime_mins = next_wake_mins - target_sleep_mins

    end_label = format_offset_mins_12h(projected_end_mins)
    avail_str = format_minutes(sleep_available_mins)
    wake_label = format_hhmm_12h(wake_hhmm)
    ideal_label = format_offset_mins_12h(ideal_bedtime_mins)

    if projected_end_mins > 24 * 60:
        return (
            f"🌙 **Sleep & Pacing Tip:** At this load, your day finishes around **{end_label}** "
            f"(leaving ~{avail_str} before {wake_label}). Consistent sleep locks in memory from today's lectures—"
            f"feel free to move 1 task to tomorrow or adjust lecture speed if today feels heavy!",
            True,
            True,
        )

    if sleep_available_mins < target_sleep_mins - 30:
        return (
            f"💡 **Routine Tip:** You're projected to wrap up around **{end_label}** "
            f"(~{avail_str} before a {wake_label} wake-up; ideal wind-down is around {ideal_label}). "
            f"Protect your rest when you can—skip non-essential tasks if you get tired!",
            False,
            True,
        )

    return (
        f"✅ **Balanced Schedule:** Projected finish is **{end_label}**, leaving plenty of time "
        f"for **~8h sleep** and a fresh start tomorrow!",
        False,
        False,
    )


def generate_schedule(
    tasks: list[dict[str, Any]],
    start_hhmm: str = "06:00",
    wake_hhmm: str = "06:00",
    target_sleep_mins: int = 480,
    include_meals: bool = True,
    energy_order: bool = True,
) -> ScheduleResult:
    """
    Allocate pending/in_progress tasks onto a realistic FMG timetable starting at start_hhmm.
    """
    active_tasks = [t for t in tasks if t["status"] in ("pending", "in_progress")]

    if energy_order:
        priority = {"video": 0, "custom": 1, "qbank": 2}
        ordered = sorted(
            active_tasks,
            key=lambda t: (
                0 if t["status"] == "in_progress" else 1,
                priority.get(t["task_type"], 1),
                int(t.get("sort_order", 0)),
                int(t["id"]),
            ),
        )
    else:
        ordered = sorted(active_tasks, key=lambda t: (int(t.get("sort_order", 0)), int(t["id"])))

    start_mins = hhmm_to_mins(start_hhmm)
    cursor = start_mins
    slots: list[ScheduleSlot] = []
    task_updates: list[tuple[int, str, str, int]] = []

    used_meals: set[str] = set()
    total_study_mins = 0
    total_break_meal_mins = 0

    def _maybe_insert_meal(cur: int) -> int:
        if not include_meals:
            return cur
        for label, meal_pref, meal_dur, meal_latest in MEAL_WINDOWS:
            if label in used_meals:
                continue
            # If the meal is happening right now or just came due within the active window
            if start_mins <= meal_latest and cur >= meal_pref - 15 and cur <= meal_latest + 30:
                used_meals.add(label)
                m_start = max(cur, meal_pref) if cur < meal_pref and (meal_pref - cur) <= 15 else cur
                m_end = m_start + meal_dur
                slots.append(ScheduleSlot(kind="meal", title=label, start_mins=m_start, end_mins=m_end))
                nonlocal total_break_meal_mins
                total_break_meal_mins += meal_dur
                return m_end
        return cur

    for idx, task in enumerate(ordered):
        cursor = _maybe_insert_meal(cursor)
        dur = max(5, int(task["total_mins"]))
        t_start = cursor
        t_end = t_start + dur

        # Build concise breakdown text for display
        breakdown: str | None = None
        if task["task_type"] == "video":
            w_m = int(task.get("estimated_study_mins", 0))
            n_m = int(task.get("estimated_notes_mins", 0))
            spd = float(task.get("playback_speed", 1.5))
            breakdown = f"Watch {format_minutes(w_m)} @ {spd:g}x + Notes {format_minutes(n_m)}"
        elif task["task_type"] == "qbank":
            mcqs = int(task.get("mcq_count", 0))
            mods = int(task.get("module_count", 0))
            qrev = int(task.get("quick_review_mins", 0))
            part = f"{mods} mod(s), {mcqs} MCQs" if mods else f"{mcqs} MCQs"
            if qrev > 0:
                part += f" + {qrev}m review"
            breakdown = part

        slots.append(
            ScheduleSlot(
                kind="task",
                title=task["title"],
                start_mins=t_start,
                end_mins=t_end,
                task_id=int(task["id"]),
                task_type=task["task_type"],
                breakdown=breakdown,
            )
        )
        task_updates.append((int(task["id"]), mins_to_hhmm(t_start), mins_to_hhmm(t_end), idx + 1))
        total_study_mins += dur
        cursor = t_end

        # Insert a 10m break between consecutive study tasks unless a meal immediately follows
        if idx < len(ordered) - 1:
            after_meal = _maybe_insert_meal(cursor)
            if after_meal > cursor:
                cursor = after_meal
            else:
                b_end = cursor + 10
                slots.append(ScheduleSlot(kind="break", title="💧 Stretch & Water Break", start_mins=cursor, end_mins=b_end))
                total_break_meal_mins += 10
                cursor = b_end

    advisory_tip, is_past_midnight, is_tight_sleep = build_schedule_advisory(
        projected_end_mins=cursor,
        wake_hhmm=wake_hhmm,
        target_sleep_mins=target_sleep_mins,
    )

    return ScheduleResult(
        slots=slots,
        task_updates=task_updates,
        start_mins=start_mins,
        projected_end_mins=cursor,
        total_study_mins=total_study_mins,
        total_break_meal_mins=total_break_meal_mins,
        advisory_tip=advisory_tip,
        is_past_midnight=is_past_midnight,
        is_tight_sleep=is_tight_sleep,
    )
