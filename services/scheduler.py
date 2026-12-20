from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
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
    # Fallback default meal windows when custom_meals is omitted
    ("🍳 Breakfast", 8 * 60, 30, 9 * 60 + 30),
    ("🍱 Lunch", 13 * 60, 45, 14 * 60 + 30),
    ("☕ Evening Chai / Rest", 17 * 60 + 15, 20, 18 * 60 + 30),
    ("🍽️ Dinner", 20 * 60 + 30, 45, 22 * 60),
]

DEFAULT_MEAL_CONFIGS: list[dict[str, Any]] = [
    {"key": "breakfast", "label": "🍳 Breakfast", "status": "scheduled", "time_hhmm": "08:00", "duration_mins": 30},
    {"key": "lunch", "label": "🍱 Lunch", "status": "scheduled", "time_hhmm": "13:00", "duration_mins": 35},
    {"key": "tea", "label": "☕ Evening Chai / Snack", "status": "scheduled", "time_hhmm": "17:15", "duration_mins": 20},
    {"key": "dinner", "label": "🍽️ Dinner", "status": "scheduled", "time_hhmm": "20:30", "duration_mins": 40},
]


def default_meal_configs() -> list[dict[str, Any]]:
    return copy.deepcopy(DEFAULT_MEAL_CONFIGS)


def parse_meal_configs(raw_json: str | None) -> list[dict[str, Any]]:
    defaults = default_meal_configs()
    if not raw_json:
        return defaults
    try:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            return defaults
    except (ValueError, TypeError):
        return defaults

    by_key = {str(item.get("key")): item for item in parsed if isinstance(item, dict) and item.get("key")}
    out: list[dict[str, Any]] = []
    for base in defaults:
        item = by_key.get(base["key"])
        if item is None:
            out.append(base)
            continue
        status = str(item.get("status", "scheduled"))
        if status not in ("scheduled", "already_had", "skipped"):
            status = "scheduled"
        time_hhmm = str(item.get("time_hhmm", base["time_hhmm"]))
        try:
            hhmm_to_mins(time_hhmm)
        except Exception:
            time_hhmm = base["time_hhmm"]
        dur = max(0, min(180, int(item.get("duration_mins", base["duration_mins"]))))
        out.append(
            {
                "key": base["key"],
                "label": str(item.get("label") or base["label"]),
                "status": status,
                "time_hhmm": time_hhmm,
                "duration_mins": dur,
            }
        )
    return out


def dump_meal_configs(meals: list[dict[str, Any]]) -> str:
    return json.dumps(meals, ensure_ascii=False)


def resolve_meals_for_day(
    plan_meals_json: str | None,
    pref_meals_json: str | None,
    start_hhmm: str,
    include_meals: bool = True,
) -> list[dict[str, Any]]:
    if plan_meals_json:
        meals = parse_meal_configs(plan_meals_json)
    else:
        meals = parse_meal_configs(pref_meals_json)
        start_m = hhmm_to_mins(start_hhmm)
        for m in meals:
            if m["status"] == "scheduled" and hhmm_to_mins(m["time_hhmm"]) <= start_m - 25:
                m["status"] = "already_had"
    if not include_meals:
        for m in meals:
            if m["status"] == "scheduled":
                m["status"] = "skipped"
    return meals


def task_remaining_mins(task: dict[str, Any]) -> int:
    total = max(1, int(task.get("total_mins", 0)))
    logged_mins = max(0, int(task.get("logged_focus_secs", 0)) // 60)
    return max(0, total - logged_mins)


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


def split_into_pomodoro_chunks(total_mins: int, focus_mins: int) -> list[int]:
    """
    Split a task duration into human Pomodoro Focus blocks of <= focus_mins.
    Absorbs tiny <=10m tails into the final block to avoid awkward 5m micro-blocks.
    """
    total_mins = max(5, int(total_mins))
    focus_mins = max(10, int(focus_mins))
    if total_mins <= focus_mins + 10:
        return [total_mins]

    chunks: list[int] = []
    rem = total_mins
    while rem > focus_mins + 10:
        chunks.append(focus_mins)
        rem -= focus_mins
    if rem > 0:
        if rem <= focus_mins:
            chunks.append(rem)
        else:
            chunks.append(focus_mins)
            chunks.append(rem - focus_mins)
    return chunks


@dataclass
class ScheduleSlot:
    kind: str  # 'task' | 'short_break' | 'long_break' | 'meal'
    title: str
    start_mins: int
    end_mins: int
    task_id: int | None = None
    task_type: str | None = None
    breakdown: str | None = None
    block_index: int = 1
    block_total: int = 1


@dataclass
class ScheduleResult:
    slots: list[ScheduleSlot]
    task_updates: list[tuple[int, str, str, int]]  # (task_id, scheduled_start, scheduled_end, sort_order)
    start_mins: int
    projected_end_mins: int
    total_study_mins: int
    total_break_meal_mins: int
    pomodoro_count: int
    advisory_tip: str
    is_past_midnight: bool
    is_tight_sleep: bool
    task_windows: dict[int, tuple[int, int, int]] = field(default_factory=dict)  # task_id -> (start_m, end_m, blocks)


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
            f"🌙 **Sleep & Pacing Tip:** With realistic Pomodoro, meal, and long breaks, this finishes around **{end_label}** "
            f"(leaving ~{avail_str} before {wake_label}). Consistent sleep locks in memory from today's lectures—"
            f"consider moving 1 task to tomorrow if today feels heavy!",
            True,
            True,
        )

    if sleep_available_mins < target_sleep_mins - 30:
        return (
            f"💡 **Routine Tip:** Projected finish is **{end_label}** "
            f"(~{avail_str} before {wake_label}; ideal wind-down is around {ideal_label}). "
            f"Protect your rest when you can—defer non-essential items if tired!",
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
    pomo_focus_mins: int = 50,
    pomo_short_break_mins: int = 10,
    pomo_long_break_every: int = 3,
    pomo_long_break_mins: int = 30,
    custom_meals: list[dict[str, Any]] | None = None,
) -> ScheduleResult:
    """
    Allocate pending/in_progress tasks into human Pomodoro focus chunks with personalized
    short breaks, periodic long breaks, and timely meal windows.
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
    task_windows: dict[int, tuple[int, int, int]] = {}

    used_meals: set[str] = set()
    total_study_mins = 0
    total_break_meal_mins = 0
    pomodoro_count = 0
    blocks_since_long = 0

    active_meal_windows: list[tuple[str, int, int, int]] = []
    if include_meals:
        if custom_meals is not None:
            for m in custom_meals:
                if m.get("status", "scheduled") != "scheduled":
                    continue
                m_dur = max(0, int(m.get("duration_mins", 0)))
                if m_dur <= 0:
                    continue
                m_pref = hhmm_to_mins(str(m.get("time_hhmm", "13:00")))
                # Also handle post-midnight custom meal entries gracefully if before start_hhmm? Keep direct if after start
                active_meal_windows.append((str(m.get("label", "🍽️ Meal")), m_pref, m_dur, m_pref + 90))
            active_meal_windows.sort(key=lambda w: w[1])
        else:
            active_meal_windows = list(MEAL_WINDOWS)

    def _due_meal(cur: int) -> tuple[str, int, int] | None:
        if not include_meals:
            return None
        for label, meal_pref, meal_dur, meal_latest in active_meal_windows:
            if label in used_meals:
                continue
            if start_mins <= meal_latest and (meal_pref - 25) <= cur <= meal_latest:
                return label, meal_pref, meal_dur
        return None

    # Expand ordered tasks into individual Pomodoro focus blocks using remaining unlogged minutes
    flat_blocks: list[tuple[int, dict[str, Any], int, int, int, str | None]] = []
    for order_idx, task in enumerate(ordered, start=1):
        rem_mins = task_remaining_mins(task)
        if int(task.get("logged_focus_secs", 0)) > 0 and rem_mins <= 0:
            continue
        dur = max(5, rem_mins if rem_mins > 0 else int(task["total_mins"]))
        chunks = split_into_pomodoro_chunks(dur, pomo_focus_mins)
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

        for b_idx, c_mins in enumerate(chunks, start=1):
            flat_blocks.append((order_idx, task, b_idx, len(chunks), c_mins, breakdown))

    task_start_map: dict[int, int] = {}
    task_end_map: dict[int, int] = {}
    task_order_map: dict[int, int] = {}
    task_blocks_map: dict[int, int] = {}

    for flat_idx, (order_idx, task, b_idx, b_total, chunk_mins, breakdown) in enumerate(flat_blocks):
        tid = int(task["id"])
        # Insert meal right at start if already inside a meal window before beginning
        if flat_idx == 0:
            due = _due_meal(cursor)
            if due is not None and cursor >= due[1] - 5:
                m_label, _, m_dur = due
                used_meals.add(m_label)
                slots.append(ScheduleSlot(kind="meal", title=m_label, start_mins=cursor, end_mins=cursor + m_dur))
                total_break_meal_mins += m_dur
                cursor += m_dur

        b_start = cursor
        b_end = b_start + chunk_mins
        slots.append(
            ScheduleSlot(
                kind="task",
                title=task["title"],
                start_mins=b_start,
                end_mins=b_end,
                task_id=tid,
                task_type=task["task_type"],
                breakdown=breakdown,
                block_index=b_idx,
                block_total=b_total,
            )
        )
        if tid not in task_start_map:
            task_start_map[tid] = b_start
            task_order_map[tid] = order_idx
            task_blocks_map[tid] = b_total
        task_end_map[tid] = b_end

        cursor = b_end
        total_study_mins += chunk_mins
        pomodoro_count += 1
        blocks_since_long += 1

        # Insert appropriate break after each Focus block except the final block of the day
        is_last_block = flat_idx == len(flat_blocks) - 1
        if not is_last_block:
            long_due = pomo_long_break_every > 0 and blocks_since_long >= pomo_long_break_every and pomo_long_break_mins > 0
            due = _due_meal(cursor)
            if due is not None:
                m_label, _, m_dur = due
                used_meals.add(m_label)
                if long_due:
                    brk_dur = max(m_dur, pomo_long_break_mins)
                    title = f"{m_label} & Long Break"
                    blocks_since_long = 0
                else:
                    brk_dur = m_dur
                    title = m_label
                    blocks_since_long = 0  # Meal naturally resets short-break cycle
                slots.append(ScheduleSlot(kind="meal", title=title, start_mins=cursor, end_mins=cursor + brk_dur))
                total_break_meal_mins += brk_dur
                cursor += brk_dur
            elif long_due:
                brk_dur = pomo_long_break_mins
                slots.append(
                    ScheduleSlot(
                        kind="long_break",
                        title=f"🛋️ Long Break ({brk_dur}m)",
                        start_mins=cursor,
                        end_mins=cursor + brk_dur,
                    )
                )
                total_break_meal_mins += brk_dur
                cursor += brk_dur
                blocks_since_long = 0
            elif pomo_short_break_mins > 0:
                brk_dur = pomo_short_break_mins
                slots.append(
                    ScheduleSlot(
                        kind="short_break",
                        title=f"☕ Short Break ({brk_dur}m)",
                        start_mins=cursor,
                        end_mins=cursor + brk_dur,
                    )
                )
                total_break_meal_mins += brk_dur
                cursor += brk_dur

    for tid in task_start_map:
        s_m = task_start_map[tid]
        e_m = task_end_map[tid]
        task_updates.append((tid, mins_to_hhmm(s_m), mins_to_hhmm(e_m), task_order_map[tid]))
        task_windows[tid] = (s_m, e_m, task_blocks_map[tid])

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
        pomodoro_count=pomodoro_count,
        advisory_tip=advisory_tip,
        is_past_midnight=is_past_midnight,
        is_tight_sleep=is_tight_sleep,
        task_windows=task_windows,
    )
