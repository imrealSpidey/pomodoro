from datetime import datetime
from zoneinfo import ZoneInfo

from services.scheduler import (
    estimate_pomodoro_break_mins,
    estimate_qbank_task,
    estimate_video_task,
    evaluate_midnight_load,
    task_is_timed,
    task_remaining_mins,
)


def test_video_estimation_optional_notes_and_speeds():
    # Default notes ratio is 0.0 (strictly optional)
    w0, n0, t0 = estimate_video_task(120, playback_speed=1.5)
    assert (w0, n0, t0) == (80, 0, 80)

    # Optional percentage notes
    w1, n1, t1 = estimate_video_task(120, playback_speed=1.5, notes_ratio=0.5)
    assert (w1, n1, t1) == (80, 60, 140)

    # Explicit notes minutes
    w2, n2, t2 = estimate_video_task(120, playback_speed=2.0, explicit_notes_mins=25)
    assert (w2, n2, t2) == (60, 25, 85)


def test_qbank_estimation_and_untimed_tasks():
    solve, total = estimate_qbank_task(90, mcq_pace_mins=1.0, quick_review_mins=0)
    assert (solve, total) == (90, 90)

    solve2, total2 = estimate_qbank_task(90, mcq_pace_mins=1.2, quick_review_mins=15)
    assert (solve2, total2) == (108, 123)

    untimed = {"total_mins": 0, "logged_focus_secs": 1800}
    assert task_is_timed(untimed) is False
    assert task_remaining_mins(untimed) == 0

    timed = {"total_mins": 120, "logged_focus_secs": 1800}
    assert task_is_timed(timed) is True
    assert task_remaining_mins(timed) == 90


def test_pomodoro_break_overhead_includes_short_and_long_breaks():
    # 120m @ 50/10 -> 3 Pomos -> 2 short breaks = 20m
    assert estimate_pomodoro_break_mins(120, 50, 10, 3, 30) == 20
    # 300m @ 50/10, 30m long every 3 -> 6 Pomos -> breaks at 1(10), 2(10), 3(30), 4(10), 5(10) = 70m
    assert estimate_pomodoro_break_mins(300, 50, 10, 3, 30) == 70


def test_midnight_load_assessment_thresholds():
    ist = ZoneInfo("Asia/Kolkata")

    # 8:00 PM + 100m study (+10m break = 110m -> 9:50 PM): safe!
    early = evaluate_midnight_load(datetime(2026, 12, 21, 20, 0, tzinfo=ist), 100)
    assert not early.is_past_11pm
    assert not early.is_past_midnight

    # 9:30 PM + 100m study (+10m break = 110m -> 11:20 PM): past 11 PM tip, not past 12 AM!
    tight = evaluate_midnight_load(datetime(2026, 12, 21, 21, 30, tzinfo=ist), 100)
    assert tight.is_past_11pm is True
    assert tight.is_past_midnight is False

    # 10:00 PM + 150m study (+20m break = 170m -> 12:50 AM): crosses 12:00 AM!
    overshoot = evaluate_midnight_load(datetime(2026, 12, 21, 22, 0, tzinfo=ist), 150)
    assert overshoot.is_past_11pm is True
    assert overshoot.is_past_midnight is True

    # Already past midnight (12:30 AM): any timed task warns, untimed (0m) does not!
    late_timed = evaluate_midnight_load(datetime(2026, 12, 22, 0, 30, tzinfo=ist), 30, day_reset_hour=4)
    assert late_timed.is_past_midnight is True
    late_untimed = evaluate_midnight_load(datetime(2026, 12, 22, 0, 30, tzinfo=ist), 0, day_reset_hour=4)
    assert late_untimed.is_past_midnight is False
