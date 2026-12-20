from services.scheduler import (
    build_schedule_advisory,
    estimate_qbank_task,
    estimate_video_task,
    generate_schedule,
    resolve_meals_for_day,
    split_into_pomodoro_chunks,
    task_remaining_mins,
)


def test_video_estimation_speeds_and_independent_notes():
    # 120m raw video: notes should be 50% of 120 = 60m regardless of playback speed!
    w1, n1, t1 = estimate_video_task(120, playback_speed=1.0, notes_ratio=0.5)
    assert (w1, n1, t1) == (120, 60, 180)

    w2, n2, t2 = estimate_video_task(120, playback_speed=1.5, notes_ratio=0.5)
    assert (w2, n2, t2) == (80, 60, 140)

    w3, n3, t3 = estimate_video_task(120, playback_speed=1.7, notes_ratio=0.5)
    assert (w3, n3, t3) == (71, 60, 131)

    w4, n4, t4 = estimate_video_task(120, playback_speed=2.0, notes_ratio=0.5)
    assert (w4, n4, t4) == (60, 60, 120)

    w5, n5, t5 = estimate_video_task(120, playback_speed=0.75, notes_ratio=0.25)
    assert (w5, n5, t5) == (160, 30, 190)


def test_qbank_solve_only_estimation():
    # Default: solve only, 0 automatic heavy review
    solve, total = estimate_qbank_task(90, mcq_pace_mins=1.0, quick_review_mins=0)
    assert (solve, total) == (90, 90)

    solve2, total2 = estimate_qbank_task(90, mcq_pace_mins=1.2, quick_review_mins=15)
    assert (solve2, total2) == (108, 123)


def test_schedule_generation_energy_order_meals_and_advisory():
    tasks = [
        {
            "id": 1,
            "task_type": "qbank",
            "title": "Pharm QBank",
            "module_count": 2,
            "mcq_count": 90,
            "quick_review_mins": 0,
            "total_mins": 90,
            "status": "pending",
            "sort_order": 1,
        },
        {
            "id": 2,
            "task_type": "video",
            "title": "Pathology Lecture",
            "playback_speed": 1.5,
            "estimated_study_mins": 80,
            "estimated_notes_mins": 60,
            "total_mins": 140,
            "status": "pending",
            "sort_order": 2,
        },
    ]
    res = generate_schedule(
        tasks=tasks,
        start_hhmm="07:45",
        wake_hhmm="06:00",
        target_sleep_mins=480,
        include_meals=True,
        energy_order=True,
    )
    task_slots = [s for s in res.slots if s.kind == "task"]
    meal_slots = [s for s in res.slots if s.kind == "meal"]
    short_breaks = [s for s in res.slots if s.kind == "short_break"]
    # Energy order places Video Lecture Pomodoro blocks before QBank Pomodoro blocks!
    first_qbank_idx = next(i for i, s in enumerate(task_slots) if s.task_type == "qbank")
    assert all(s.task_type == "video" for s in task_slots[:first_qbank_idx])
    assert all(s.task_type == "qbank" for s in task_slots[first_qbank_idx:])
    assert res.pomodoro_count == len(task_slots)
    assert len(short_breaks) >= 1
    # Breakfast slot inserted around 8 AM (between Pomodoro chunks!)
    assert any("Breakfast" in m.title for m in meal_slots)
    assert not res.is_past_midnight

    # Advisory never blocks late risers or heavy schedules, only advises gently
    tip, past_mid, tight = build_schedule_advisory(projected_end_mins=24 * 60 + 40, wake_hhmm="06:00")
    assert past_mid is True
    assert tight is True
    assert "12:40 AM" in tip


def test_split_into_pomodoro_chunks():
    assert split_into_pomodoro_chunks(140, 50) == [50, 50, 40]
    assert split_into_pomodoro_chunks(298, 50) == [50, 50, 50, 50, 50, 48]
    # Small <=10m tail is absorbed cleanly rather than creating a 10m block
    assert split_into_pomodoro_chunks(60, 50) == [60]
    assert split_into_pomodoro_chunks(61, 50) == [50, 11]


def test_human_pomodoro_long_tasks_breaks_and_meals():
    # Mirrors real 10:50 AM day: ~5h lecture + 400 MCQs (5h 20m)
    tasks = [
        {
            "id": 10,
            "task_type": "video",
            "title": "Surgery Day 5.5 and Day 6",
            "playback_speed": 1.7,
            "estimated_study_mins": 298,
            "estimated_notes_mins": 0,
            "total_mins": 298,
            "status": "pending",
            "sort_order": 1,
        },
        {
            "id": 11,
            "task_type": "qbank",
            "title": "Surgery",
            "module_count": 4,
            "mcq_count": 400,
            "quick_review_mins": 0,
            "total_mins": 320,
            "status": "pending",
            "sort_order": 2,
        },
    ]
    res = generate_schedule(
        tasks=tasks,
        start_hhmm="10:50",
        wake_hhmm="06:00",
        target_sleep_mins=480,
        include_meals=True,
        energy_order=True,
        pomo_focus_mins=50,
        pomo_short_break_mins=10,
        pomo_long_break_every=3,
        pomo_long_break_mins=30,
    )
    task_slots = [s for s in res.slots if s.kind == "task"]
    short_breaks = [s for s in res.slots if s.kind == "short_break"]
    long_breaks = [s for s in res.slots if s.kind == "long_break"]
    meal_slots = [s for s in res.slots if s.kind == "meal"]

    assert res.total_study_mins == 618
    assert res.pomodoro_count == len(task_slots) >= 12
    # Every focus session stays human-sized (no 5-hour unbroken blocks!)
    assert all((s.end_mins - s.start_mins) <= 60 for s in task_slots)
    # Short breaks and periodic long breaks exist
    assert len(short_breaks) >= 4
    assert len(long_breaks) >= 1 or any("Long Break" in m.title for m in meal_slots)
    # Lunch, Evening Chai, and Dinner are properly scheduled inside the long day
    meal_titles = " | ".join(m.title for m in meal_slots)
    assert "Lunch" in meal_titles
    assert "Evening Chai" in meal_titles
    assert "Dinner" in meal_titles
    # Meals/breaks reflect real human rest (>2 hours across a 10h+ study day, not 10m!)
    assert res.total_break_meal_mins >= 120

    # Disabling long breaks (interval = 0) produces no long_break slots
    res_no_long = generate_schedule(
        tasks=tasks,
        start_hhmm="10:50",
        include_meals=False,
        pomo_focus_mins=50,
        pomo_short_break_mins=10,
        pomo_long_break_every=0,
        pomo_long_break_mins=30,
    )
    assert all(s.kind != "long_break" for s in res_no_long.slots)


def test_custom_meals_and_logged_focus_remaining_deduction():
    tasks = [
        {
            "id": 21,
            "task_type": "video",
            "title": "Anatomy Lecture",
            "playback_speed": 1.5,
            "estimated_study_mins": 180,
            "estimated_notes_mins": 120,
            "total_mins": 300,
            "logged_focus_secs": 120 * 60,  # 2h already deducted from VC -> 180m left
            "status": "in_progress",
            "sort_order": 1,
        }
    ]
    assert task_remaining_mins(tasks[0]) == 180

    # Student starts at 2:00 PM: Breakfast & Lunch auto-suggest as already_had, Dinner customized to 8:45 PM for 25m
    meals = resolve_meals_for_day(None, None, "14:00", include_meals=True)
    by_key = {m["key"]: m for m in meals}
    assert by_key["breakfast"]["status"] == "already_had"
    assert by_key["lunch"]["status"] == "already_had"
    assert by_key["tea"]["status"] == "scheduled"
    assert by_key["dinner"]["status"] == "scheduled"

    # Skip chai, schedule Lunch late at 2:55 PM (25m) and keep Dinner at 8:45 PM (25m)
    by_key["tea"]["status"] = "skipped"
    by_key["lunch"]["status"] = "scheduled"
    by_key["lunch"]["time_hhmm"] = "14:55"
    by_key["lunch"]["duration_mins"] = 25
    by_key["dinner"]["time_hhmm"] = "20:45"
    by_key["dinner"]["duration_mins"] = 25

    res = generate_schedule(
        tasks=tasks,
        start_hhmm="14:00",
        pomo_focus_mins=50,
        pomo_short_break_mins=10,
        pomo_long_break_every=3,
        pomo_long_break_mins=30,
        custom_meals=meals,
    )
    # Only remaining 180m of Anatomy scheduled (not the original 300m)
    assert res.total_study_mins == 180
    meal_slots = [s for s in res.slots if s.kind == "meal"]
    meal_titles = " | ".join(m.title for m in meal_slots)
    assert "Lunch" in meal_titles
    assert "Chai" not in meal_titles
    assert "Breakfast" not in meal_titles
    lunch_slot = next(m for m in meal_slots if "Lunch" in m.title)
    assert lunch_slot.end_mins - lunch_slot.start_mins == 25
