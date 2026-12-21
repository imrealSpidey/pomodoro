from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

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


def task_is_timed(task: dict[str, Any]) -> bool:
    return int(task.get("total_mins") or 0) > 0


def task_remaining_mins(task: dict[str, Any]) -> int:
    total = int(task.get("total_mins") or 0)
    if total <= 0:
        return 0
    logged_mins = max(0, int(task.get("logged_focus_secs") or 0) // 60)
    return max(0, total - logged_mins)


def estimate_video_task(
    raw_video_mins: int,
    playback_speed: float = 1.5,
    notes_ratio: float = 0.0,
    explicit_notes_mins: int | None = None,
) -> tuple[int, int, int]:
    """
    Estimate watch time + optional notes reading time.
    Returns (watch_mins, notes_mins, total_mins).
    """
    raw_video_mins = max(1, int(raw_video_mins))
    speed = max(0.5, float(playback_speed))
    watch_mins = max(5, int(round(raw_video_mins / speed)))
    if explicit_notes_mins is not None:
        notes_mins = max(0, int(explicit_notes_mins))
    else:
        ratio = max(0.0, float(notes_ratio))
        notes_mins = int(round(raw_video_mins * ratio))
    return watch_mins, notes_mins, watch_mins + notes_mins


def estimate_qbank_task(
    mcq_count: int,
    mcq_pace_mins: float = 1.0,
    quick_review_mins: int = 0,
) -> tuple[int, int]:
    """
    Estimate MCQ solving time + optional quick review minutes.
    Returns (solve_mins, total_mins).
    """
    mcq_count = max(1, int(mcq_count))
    pace = max(0.3, float(mcq_pace_mins))
    solve_mins = max(5, int(round(mcq_count * pace)))
    review = max(0, int(quick_review_mins))
    return solve_mins, solve_mins + review


def estimate_pomodoro_break_mins(
    study_mins: int,
    pomo_focus_mins: int = 50,
    pomo_short_break_mins: int = 10,
    pomo_long_break_every: int = 3,
    pomo_long_break_mins: int = 30,
) -> int:
    """
    Calculate realistic Pomodoro short + long break minutes for `study_mins` of focus.
    Between N focus blocks there are N - 1 breaks, with every `long_break_every`-th
    break using `long_break_mins`.
    """
    study_mins = max(0, int(study_mins))
    if study_mins <= 0:
        return 0
    focus = max(10, int(pomo_focus_mins))
    short_b = max(0, int(pomo_short_break_mins))
    long_every = max(0, int(pomo_long_break_every))
    long_b = max(0, int(pomo_long_break_mins))

    num_pomos = max(1, math.ceil(study_mins / focus))
    breaks_total = 0
    for block_idx in range(1, num_pomos):
        if long_every > 0 and long_b > 0 and (block_idx % long_every == 0):
            breaks_total += max(short_b, long_b)
        else:
            breaks_total += short_b
    return breaks_total


@dataclass(frozen=True)
class MidnightLoadAssessment:
    remaining_study_mins: int
    break_mins: int
    total_mins_with_breaks: int
    projected_end_local: datetime
    is_past_11pm: bool
    is_past_midnight: bool


def evaluate_midnight_load(
    now_local: datetime,
    remaining_study_mins: int,
    *,
    day_reset_hour: int = 4,
    pomo_focus_mins: int = 50,
    pomo_short_break_mins: int = 10,
    pomo_long_break_every: int = 3,
    pomo_long_break_mins: int = 30,
) -> MidnightLoadAssessment:
    """
    Evaluate whether `remaining_study_mins` (+ realistic short/long Pomodoro breaks)
    pushes past 11:00 PM or 12:00 AM midnight relative to `now_local`.
    """
    rem = max(0, int(remaining_study_mins))
    brk = estimate_pomodoro_break_mins(
        rem,
        pomo_focus_mins=pomo_focus_mins,
        pomo_short_break_mins=pomo_short_break_mins,
        pomo_long_break_every=pomo_long_break_every,
        pomo_long_break_mins=pomo_long_break_mins,
    )
    total = rem + brk
    projected_end = now_local + timedelta(minutes=total)

    effective_reset = max(1, int(day_reset_hour))
    if now_local.hour < effective_reset:
        # Already past 12:00 AM of the current study night
        is_past_midnight = rem > 0
        is_past_11pm = rem > 0
    else:
        midnight_tonight = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        eleven_pm = now_local.replace(hour=23, minute=0, second=0, microsecond=0)
        is_past_midnight = rem > 0 and projected_end > midnight_tonight
        is_past_11pm = rem > 0 and projected_end >= eleven_pm

    return MidnightLoadAssessment(
        remaining_study_mins=rem,
        break_mins=brk,
        total_mins_with_breaks=total,
        projected_end_local=projected_end,
        is_past_11pm=is_past_11pm,
        is_past_midnight=is_past_midnight,
    )
