from services.scheduler import (
    build_schedule_advisory,
    estimate_qbank_task,
    estimate_video_task,
    generate_schedule,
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
    # Energy order places Video Lecture before QBank!
    assert task_slots[0].task_type == "video"
    assert task_slots[1].task_type == "qbank"
    # Breakfast slot inserted around 8 AM
    assert any("Breakfast" in m.title for m in meal_slots)
    assert not res.is_past_midnight

    # Advisory never blocks late risers or heavy schedules, only advises gently
    tip, past_mid, tight = build_schedule_advisory(projected_end_mins=24 * 60 + 40, wake_hhmm="06:00")
    assert past_mid is True
    assert tight is True
    assert "12:40 AM" in tip
