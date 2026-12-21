from pathlib import Path
import aiosqlite
import pytest

from db.database import Database
from services.syllabus import (
    SUBJECTS,
    build_topic_dropdown_choices,
    get_builtin_topics,
    infer_subject_from_topic,
    normalize_subject,
)


def test_syllabus_completeness_aliases_and_25_select_cap():
    # 19 official FMGE/NEET-PG subjects + General / Mixed
    assert len(SUBJECTS) == 20
    for subj in SUBJECTS:
        topics = get_builtin_topics(subj)
        assert len(topics) >= 4
        # Even with 30 custom topics, Discord Select dropdown stays strictly <= 25
        fake_customs = [f"Custom Topic {i}" for i in range(30)]
        choices = build_topic_dropdown_choices(
            subj, fake_customs, include_full_subject=True, include_create_option=True, max_total=25
        )
        assert len(choices) <= 25
        assert choices[0][1] == "__full__"
        assert choices[-1][1] == "__custom__"

    assert normalize_subject("Surgery") == "General Surgery"
    assert normalize_subject("Medicine") == "General Medicine"
    assert normalize_subject("Pediatrics") == "Paediatrics"
    assert normalize_subject("Orthopedics") == "Orthopaedics"
    assert normalize_subject("Pathology - Cell Injury") == "Pathology"
    assert normalize_subject("PSM") == "Community Medicine (PSM)"
    assert infer_subject_from_topic("Neoplasia") == "Pathology"


@pytest.mark.asyncio
async def test_legacy_main_db_migration_and_custom_topic_usage(tmp_path: Path):
    db_file = tmp_path / "legacy.db"
    # Simulate an older main-branch SQLite database missing new experimental columns/tables
    conn = await aiosqlite.connect(db_file)
    await conn.executescript(
        """
        CREATE TABLE guild_settings (
            guild_id INTEGER PRIMARY KEY,
            timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
            day_reset_hour INTEGER NOT NULL DEFAULT 4
        );
        CREATE TABLE user_preferences (
            user_id INTEGER PRIMARY KEY,
            display_name TEXT
        );
        CREATE TABLE active_voice_sessions (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            started_at TEXT NOT NULL,
            last_checkpoint_at TEXT NOT NULL,
            last_stage_state TEXT NOT NULL DEFAULT 'idle',
            focus_secs INTEGER NOT NULL DEFAULT 0,
            break_secs INTEGER NOT NULL DEFAULT 0,
            subject_tag TEXT,
            linked_task_id INTEGER,
            PRIMARY KEY (guild_id, user_id)
        );
        CREATE TABLE study_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            study_date TEXT NOT NULL,
            started_at TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            duration_secs INTEGER NOT NULL,
            focus_secs INTEGER NOT NULL,
            break_secs INTEGER NOT NULL,
            subject_tag TEXT,
            linked_task_id INTEGER,
            allocated_focus_secs INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE daily_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            plan_date TEXT NOT NULL,
            start_time TEXT NOT NULL,
            target_bedtime TEXT NOT NULL,
            is_generated INTEGER NOT NULL DEFAULT 0,
            meals_json TEXT,
            created_at TEXT NOT NULL,
            UNIQUE (guild_id, user_id, plan_date)
        );
        CREATE TABLE plan_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            plan_id INTEGER NOT NULL,
            task_type TEXT NOT NULL,
            title TEXT NOT NULL,
            subject TEXT,
            total_mins INTEGER NOT NULL DEFAULT 0,
            logged_focus_secs INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            sort_order INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE mcq_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            plan_task_id INTEGER,
            study_date TEXT NOT NULL,
            subject TEXT NOT NULL,
            module_count INTEGER NOT NULL DEFAULT 1,
            total_questions INTEGER NOT NULL,
            correct_answers INTEGER NOT NULL,
            accuracy_pct REAL NOT NULL,
            notes TEXT,
            logged_at TEXT NOT NULL
        );
        INSERT INTO study_logs (
            guild_id, user_id, channel_id, study_date, started_at, ended_at,
            duration_secs, focus_secs, break_secs, subject_tag
        ) VALUES (1, 100, 10, '2026-12-20', '2026-12-20T05:00:00Z', '2026-12-20T06:00:00Z', 3600, 3600, 0, 'Surgery');
        """
    )
    await conn.commit()
    await conn.close()

    db = Database(db_file)
    await db.connect()
    try:
        # Legacy 'Surgery' log is preserved and aggregated under canonical 'General Surgery'
        lb = await db.get_focus_leaderboard(1, subject="General Surgery")
        assert [(r["user_id"], r["focus_secs"]) for r in lb] == [(100, 3600)]

        # Custom topics deduplicate & track use_count
        name1, row1 = await db.add_or_use_custom_topic(1, "General / Mixed", "Marrow GT-15", 100)
        name2, row2 = await db.add_or_use_custom_topic(1, "General / Mixed", "  marrow gt-15 ", 200)
        assert name1 == "Marrow GT-15" and name2 == "Marrow GT-15"
        assert row1 is not None and row2 is not None and row2["use_count"] == 2
    finally:
        await db.close()
