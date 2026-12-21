PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    timezone TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    day_reset_hour INTEGER NOT NULL DEFAULT 4,
    checkin_channel_id INTEGER,
    planner_channel_id INTEGER,
    leaderboard_channel_id INTEGER,
    jtc_hub_channel_id INTEGER,
    jtc_category_id INTEGER,
    default_pomodoro_channel_id INTEGER,
    control_mode TEXT NOT NULL DEFAULT 'vc_members',
    jtc_default_locked INTEGER NOT NULL DEFAULT 1,
    afk_max_cycles INTEGER NOT NULL DEFAULT 0,
    video_grace_secs INTEGER NOT NULL DEFAULT 60,
    video_exempt_role_id INTEGER,
    exam_name TEXT NOT NULL DEFAULT 'FMGE',
    exam_date TEXT,
    auto_checkin_enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS pomodoro_rooms (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    room_name TEXT NOT NULL,
    notification_channel_id INTEGER,
    focus_mins INTEGER NOT NULL DEFAULT 50,
    break_mins INTEGER NOT NULL DEFAULT 10,
    auto_start INTEGER NOT NULL DEFAULT 1,
    voice_alerts INTEGER NOT NULL DEFAULT 1,
    rename_channel INTEGER NOT NULL DEFAULT 1,
    require_video INTEGER NOT NULL DEFAULT 0,
    timer_mode TEXT NOT NULL DEFAULT 'individual',
    is_temporary INTEGER NOT NULL DEFAULT 0,
    owner_id INTEGER,
    is_locked INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'idle',
    paused_from_state TEXT,
    stage_started_at TEXT,
    stage_ends_at TEXT,
    paused_remaining_secs INTEGER,
    cycle_count INTEGER NOT NULL DEFAULT 0,
    last_message_id INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pomodoro_rooms_guild ON pomodoro_rooms (guild_id);

CREATE TABLE IF NOT EXISTS room_allowed_users (
    channel_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (channel_id, user_id),
    FOREIGN KEY (channel_id) REFERENCES pomodoro_rooms (channel_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_preferences (
    user_id INTEGER PRIMARY KEY,
    display_name TEXT,
    ping_on_stage INTEGER NOT NULL DEFAULT 1,
    auto_checkin_enabled INTEGER NOT NULL DEFAULT 1,
    late_reminders_enabled INTEGER NOT NULL DEFAULT 1,
    task_reminders_enabled INTEGER NOT NULL DEFAULT 0,
    profile_public INTEGER NOT NULL DEFAULT 1,
    mcq_leaderboard_public INTEGER NOT NULL DEFAULT 1,
    daily_goal_mins INTEGER NOT NULL DEFAULT 600,
    wake_time TEXT NOT NULL DEFAULT '06:00',
    target_sleep_mins INTEGER NOT NULL DEFAULT 480,
    video_speed REAL NOT NULL DEFAULT 1.5,
    video_notes_ratio REAL NOT NULL DEFAULT 0.0,
    mcq_pace_mins REAL NOT NULL DEFAULT 1.0,
    include_meals INTEGER NOT NULL DEFAULT 1,
    energy_order INTEGER NOT NULL DEFAULT 1,
    pomo_focus_mins INTEGER NOT NULL DEFAULT 50,
    pomo_short_break_mins INTEGER NOT NULL DEFAULT 10,
    pomo_long_break_every INTEGER NOT NULL DEFAULT 3,
    pomo_long_break_mins INTEGER NOT NULL DEFAULT 30,
    morning_dm_enabled INTEGER NOT NULL DEFAULT 0,
    winddown_dm_enabled INTEGER NOT NULL DEFAULT 0,
    meal_config_json TEXT,
    phase_alert_mode TEXT NOT NULL DEFAULT 'dm_and_chat',
    last_subject TEXT,
    last_topic TEXT
);

CREATE TABLE IF NOT EXISTS daily_checkins (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    study_date TEXT NOT NULL,
    checked_in_at TEXT NOT NULL,
    planned_start_at TEXT,
    start_reminder_sent INTEGER NOT NULL DEFAULT 0,
    free_nudge_at TEXT,
    message_id INTEGER,
    PRIMARY KEY (guild_id, user_id, study_date)
);

CREATE TABLE IF NOT EXISTS night_nudges (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    calendar_date TEXT NOT NULL,
    nudged_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id, calendar_date)
);

CREATE TABLE IF NOT EXISTS active_voice_sessions (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    last_checkpoint_at TEXT NOT NULL,
    last_stage_state TEXT NOT NULL DEFAULT 'idle',
    focus_secs INTEGER NOT NULL DEFAULT 0,
    break_secs INTEGER NOT NULL DEFAULT 0,
    subject_tag TEXT,
    topic_tag TEXT,
    linked_task_id INTEGER,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS study_logs (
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
    topic_tag TEXT,
    linked_task_id INTEGER,
    allocated_focus_secs INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_study_logs_guild_date ON study_logs (guild_id, study_date, user_id);
CREATE INDEX IF NOT EXISTS idx_study_logs_user ON study_logs (guild_id, user_id, study_date);
CREATE INDEX IF NOT EXISTS idx_study_logs_subject ON study_logs (guild_id, study_date, subject_tag);

CREATE TABLE IF NOT EXISTS daily_plans (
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

CREATE TABLE IF NOT EXISTS plan_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id INTEGER NOT NULL,
    task_type TEXT NOT NULL,
    title TEXT NOT NULL,
    subject TEXT,
    topic TEXT,
    raw_video_mins INTEGER NOT NULL DEFAULT 0,
    playback_speed REAL NOT NULL DEFAULT 1.5,
    notes_ratio REAL NOT NULL DEFAULT 0.0,
    module_count INTEGER NOT NULL DEFAULT 0,
    mcq_count INTEGER NOT NULL DEFAULT 0,
    mcq_pace_mins REAL NOT NULL DEFAULT 1.0,
    quick_review_mins INTEGER NOT NULL DEFAULT 0,
    estimated_study_mins INTEGER NOT NULL DEFAULT 0,
    estimated_notes_mins INTEGER NOT NULL DEFAULT 0,
    total_mins INTEGER NOT NULL DEFAULT 0,
    logged_focus_secs INTEGER NOT NULL DEFAULT 0,
    scheduled_start TEXT,
    scheduled_end TEXT,
    user_reminder_at TEXT,
    reminder_sent INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    late_reminder_sent INTEGER NOT NULL DEFAULT 0,
    completed_at TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (plan_id) REFERENCES daily_plans (id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_plan_tasks_plan ON plan_tasks (plan_id, sort_order);

CREATE TABLE IF NOT EXISTS mcq_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    plan_task_id INTEGER,
    study_date TEXT NOT NULL,
    subject TEXT NOT NULL,
    topic TEXT,
    module_count INTEGER NOT NULL DEFAULT 1,
    total_questions INTEGER NOT NULL,
    correct_answers INTEGER NOT NULL,
    accuracy_pct REAL NOT NULL,
    notes TEXT,
    logged_at TEXT NOT NULL,
    FOREIGN KEY (plan_task_id) REFERENCES plan_tasks (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_mcq_results_guild_date ON mcq_results (guild_id, study_date, user_id);
CREATE INDEX IF NOT EXISTS idx_mcq_results_user ON mcq_results (guild_id, user_id);
CREATE INDEX IF NOT EXISTS idx_mcq_results_subject ON mcq_results (guild_id, study_date, subject);

CREATE TABLE IF NOT EXISTS custom_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    topic_name TEXT NOT NULL,
    topic_key TEXT NOT NULL,
    created_by INTEGER NOT NULL,
    use_count INTEGER NOT NULL DEFAULT 1,
    last_used_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (guild_id, subject, topic_key)
);
CREATE INDEX IF NOT EXISTS idx_custom_topics_lookup ON custom_topics (guild_id, subject, use_count DESC, last_used_at DESC);

CREATE TABLE IF NOT EXISTS personal_study_timers (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    channel_id INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'idle',
    paused_from_state TEXT,
    focus_mins INTEGER NOT NULL DEFAULT 50,
    break_mins INTEGER NOT NULL DEFAULT 10,
    long_break_every INTEGER NOT NULL DEFAULT 3,
    long_break_mins INTEGER NOT NULL DEFAULT 30,
    cycle_count INTEGER NOT NULL DEFAULT 0,
    stage_started_at TEXT,
    stage_ends_at TEXT,
    paused_remaining_secs INTEGER,
    linked_task_id INTEGER,
    prompt_msg_id INTEGER,
    prompt_channel_id INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_personal_timers_channel ON personal_study_timers (channel_id);
