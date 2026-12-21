from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from config import SCHEMA_PATH
from services.syllabus import (
    SUBJECTS,
    normalize_subject,
    normalize_topic_key,
    resolve_builtin_topic,
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_study_date(
    at_utc: datetime | None = None,
    tz_name: str = "Asia/Kolkata",
    reset_hour: int = 4,
) -> date:
    """Return the local study date, treating times before reset_hour as previous day."""
    at_utc = at_utc or utc_now()
    if at_utc.tzinfo is None:
        at_utc = at_utc.replace(tzinfo=timezone.utc)
    local_dt = at_utc.astimezone(ZoneInfo(tz_name))
    shifted = local_dt - timedelta(hours=reset_hour)
    return shifted.date()


def get_study_date_str(
    at_utc: datetime | None = None,
    tz_name: str = "Asia/Kolkata",
    reset_hour: int = 4,
) -> str:
    return get_study_date(at_utc, tz_name, reset_hour).isoformat()


def get_week_bounds(study_day: date) -> tuple[str, str]:
    """Return (monday_iso, sunday_iso) for the given study_day."""
    monday = study_day - timedelta(days=study_day.weekday())
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


class Database:
    """Async SQLite repository wrapper with WAL mode and serialized writes."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.db_path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA busy_timeout = 5000;")
        schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
        await self.conn.executescript(schema_sql)
        await self._ensure_migrations()
        await self.conn.commit()

    async def _ensure_migrations(self) -> None:
        """Add new columns safely if upgrading an existing SQLite database file."""
        conn = self._require_conn()
        migrations = [
            ("guild_settings", "video_grace_secs", "INTEGER NOT NULL DEFAULT 60"),
            ("guild_settings", "video_exempt_role_id", "INTEGER"),
            ("pomodoro_rooms", "require_video", "INTEGER NOT NULL DEFAULT 0"),
            ("pomodoro_rooms", "timer_mode", "TEXT NOT NULL DEFAULT 'individual'"),
            ("user_preferences", "display_name", "TEXT"),
            ("user_preferences", "last_topic", "TEXT"),
            ("user_preferences", "task_reminders_enabled", "INTEGER NOT NULL DEFAULT 0"),
            ("user_preferences", "pomo_focus_mins", "INTEGER NOT NULL DEFAULT 50"),
            ("user_preferences", "pomo_short_break_mins", "INTEGER NOT NULL DEFAULT 10"),
            ("user_preferences", "pomo_long_break_every", "INTEGER NOT NULL DEFAULT 3"),
            ("user_preferences", "pomo_long_break_mins", "INTEGER NOT NULL DEFAULT 30"),
            ("user_preferences", "meal_config_json", "TEXT"),
            ("user_preferences", "phase_alert_mode", "TEXT NOT NULL DEFAULT 'dm_and_chat'"),
            ("daily_plans", "meals_json", "TEXT"),
            ("plan_tasks", "topic", "TEXT"),
            ("plan_tasks", "logged_focus_secs", "INTEGER NOT NULL DEFAULT 0"),
            ("plan_tasks", "user_reminder_at", "TEXT"),
            ("plan_tasks", "reminder_sent", "INTEGER NOT NULL DEFAULT 0"),
            ("daily_checkins", "free_nudge_at", "TEXT"),
            ("active_voice_sessions", "topic_tag", "TEXT"),
            ("study_logs", "topic_tag", "TEXT"),
            ("study_logs", "linked_task_id", "INTEGER"),
            ("study_logs", "allocated_focus_secs", "INTEGER NOT NULL DEFAULT 0"),
            ("mcq_results", "topic", "TEXT"),
        ]
        migrated_timer_mode = False
        for table, column, col_def in migrations:
            async with conn.execute(f"PRAGMA table_info({table})") as cur:
                cols = {row[1] for row in await cur.fetchall()}
            if column not in cols:
                await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
                if table == "pomodoro_rooms" and column == "timer_mode":
                    migrated_timer_mode = True
        if migrated_timer_mode:
            await conn.execute("UPDATE pomodoro_rooms SET timer_mode = 'pod' WHERE is_temporary = 1")

    async def close(self) -> None:
        if self.conn is not None:
            await self.conn.close()
            self.conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self.conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self.conn

    async def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        conn = self._require_conn()
        async with conn.execute(query, params) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row is not None else None

    async def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._require_conn()
        async with conn.execute(query, params) as cursor:
            rows = await cursor.fetchall()
            return [dict(r) for r in rows]

    async def execute(self, query: str, params: tuple[Any, ...] = ()) -> int:
        conn = self._require_conn()
        async with self._write_lock:
            async with conn.execute(query, params) as cursor:
                await conn.commit()
                return cursor.lastrowid or 0

    async def executemany(self, query: str, seq: list[tuple[Any, ...]]) -> None:
        conn = self._require_conn()
        async with self._write_lock:
            await conn.executemany(query, seq)
            await conn.commit()

    # ----- Guild Settings -----

    async def get_guild_settings(self, guild_id: int) -> dict[str, Any]:
        row = await self.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        if row is not None:
            return row
        await self.execute("INSERT OR IGNORE INTO guild_settings (guild_id) VALUES (?)", (guild_id,))
        row = await self.fetchone("SELECT * FROM guild_settings WHERE guild_id = ?", (guild_id,))
        assert row is not None
        return row

    async def update_guild_settings(self, guild_id: int, **fields: Any) -> dict[str, Any]:
        await self.get_guild_settings(guild_id)
        if not fields:
            return await self.get_guild_settings(guild_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (guild_id,)
        await self.execute(f"UPDATE guild_settings SET {cols} WHERE guild_id = ?", vals)
        return await self.get_guild_settings(guild_id)

    async def list_all_guild_settings(self) -> list[dict[str, Any]]:
        return await self.fetchall("SELECT * FROM guild_settings")

    # ----- User Preferences -----

    async def get_user_prefs(self, user_id: int) -> dict[str, Any]:
        row = await self.fetchone("SELECT * FROM user_preferences WHERE user_id = ?", (user_id,))
        if row is not None:
            return row
        await self.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (user_id,))
        row = await self.fetchone("SELECT * FROM user_preferences WHERE user_id = ?", (user_id,))
        assert row is not None
        return row

    async def update_user_prefs(self, user_id: int, **fields: Any) -> dict[str, Any]:
        await self.get_user_prefs(user_id)
        if not fields:
            return await self.get_user_prefs(user_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (user_id,)
        await self.execute(f"UPDATE user_preferences SET {cols} WHERE user_id = ?", vals)
        return await self.get_user_prefs(user_id)

    # ----- Pomodoro Rooms & JTC Permissions -----

    async def create_room(
        self,
        channel_id: int,
        guild_id: int,
        room_name: str,
        notification_channel_id: int | None = None,
        focus_mins: int = 50,
        break_mins: int = 10,
        auto_start: bool = True,
        voice_alerts: bool = True,
        rename_channel: bool = True,
        require_video: bool = False,
        timer_mode: str | None = None,
        is_temporary: bool = False,
        owner_id: int | None = None,
        is_locked: bool = False,
    ) -> dict[str, Any]:
        await self.get_guild_settings(guild_id)
        mode = timer_mode or ("pod" if is_temporary else "individual")
        await self.execute(
            """
            INSERT OR REPLACE INTO pomodoro_rooms (
                channel_id, guild_id, room_name, notification_channel_id,
                focus_mins, break_mins, auto_start, voice_alerts, rename_channel,
                require_video, timer_mode, is_temporary, owner_id, is_locked, state, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'idle', ?)
            """,
            (
                channel_id,
                guild_id,
                room_name,
                notification_channel_id,
                focus_mins,
                break_mins,
                int(auto_start),
                int(voice_alerts),
                int(rename_channel),
                int(require_video),
                mode,
                int(is_temporary),
                owner_id,
                int(is_locked),
                utc_now_iso(),
            ),
        )
        room = await self.get_room(channel_id)
        assert room is not None
        return room

    async def get_room(self, channel_id: int) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM pomodoro_rooms WHERE channel_id = ?", (channel_id,))

    async def get_guild_rooms(self, guild_id: int) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT * FROM pomodoro_rooms WHERE guild_id = ? ORDER BY is_temporary ASC, created_at ASC",
            (guild_id,),
        )

    async def get_all_rooms(self) -> list[dict[str, Any]]:
        return await self.fetchall("SELECT * FROM pomodoro_rooms ORDER BY created_at ASC")

    async def update_room(self, channel_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_room(channel_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (channel_id,)
        await self.execute(f"UPDATE pomodoro_rooms SET {cols} WHERE channel_id = ?", vals)
        return await self.get_room(channel_id)

    async def delete_room(self, channel_id: int) -> None:
        await self.execute("DELETE FROM pomodoro_rooms WHERE channel_id = ?", (channel_id,))

    async def set_room_allowed_users(self, channel_id: int, user_ids: list[int]) -> None:
        conn = self._require_conn()
        async with self._write_lock:
            await conn.execute("DELETE FROM room_allowed_users WHERE channel_id = ?", (channel_id,))
            if user_ids:
                await conn.executemany(
                    "INSERT OR IGNORE INTO room_allowed_users (channel_id, user_id) VALUES (?, ?)",
                    [(channel_id, uid) for uid in user_ids],
                )
            await conn.commit()

    async def add_room_allowed_user(self, channel_id: int, user_id: int) -> None:
        await self.execute(
            "INSERT OR IGNORE INTO room_allowed_users (channel_id, user_id) VALUES (?, ?)",
            (channel_id, user_id),
        )

    async def remove_room_allowed_user(self, channel_id: int, user_id: int) -> None:
        await self.execute(
            "DELETE FROM room_allowed_users WHERE channel_id = ? AND user_id = ?",
            (channel_id, user_id),
        )

    async def get_room_allowed_users(self, channel_id: int) -> list[int]:
        rows = await self.fetchall(
            "SELECT user_id FROM room_allowed_users WHERE channel_id = ?",
            (channel_id,),
        )
        return [int(r["user_id"]) for r in rows]

    # ----- Daily Check-Ins -----

    async def try_create_checkin(
        self,
        guild_id: int,
        user_id: int,
        study_date: str,
        checked_in_at: str | None = None,
    ) -> bool:
        """Insert a check-in atomically. Returns True only if newly created today."""
        checked_in_at = checked_in_at or utc_now_iso()
        conn = self._require_conn()
        async with self._write_lock:
            async with conn.execute(
                """
                INSERT OR IGNORE INTO daily_checkins (guild_id, user_id, study_date, checked_in_at)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, user_id, study_date, checked_in_at),
            ) as cursor:
                await conn.commit()
                return cursor.rowcount > 0

    async def get_checkin(self, guild_id: int, user_id: int, study_date: str) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM daily_checkins WHERE guild_id = ? AND user_id = ? AND study_date = ?",
            (guild_id, user_id, study_date),
        )

    async def update_checkin(self, guild_id: int, user_id: int, study_date: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (guild_id, user_id, study_date)
        await self.execute(
            f"UPDATE daily_checkins SET {cols} WHERE guild_id = ? AND user_id = ? AND study_date = ?",
            vals,
        )

    async def get_pending_start_reminders(self, guild_id: int, study_date: str, cutoff_iso: str) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT * FROM daily_checkins
            WHERE guild_id = ? AND study_date = ?
              AND planned_start_at IS NOT NULL
              AND planned_start_at <= ?
              AND start_reminder_sent = 0
            """,
            (guild_id, study_date, cutoff_iso),
        )

    async def try_create_night_nudge(
        self,
        guild_id: int,
        user_id: int,
        calendar_date: str,
        nudged_at: str | None = None,
    ) -> bool:
        """Record a late-night sleep nudge once per calendar night."""
        nudged_at = nudged_at or utc_now_iso()
        conn = self._require_conn()
        async with self._write_lock:
            async with conn.execute(
                """
                INSERT OR IGNORE INTO night_nudges (guild_id, user_id, calendar_date, nudged_at)
                VALUES (?, ?, ?, ?)
                """,
                (guild_id, user_id, calendar_date, nudged_at),
            ) as cursor:
                await conn.commit()
                return cursor.rowcount > 0

    # ----- Voice Sessions & Study Logs -----

    async def upsert_active_session(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        started_at: str,
        last_checkpoint_at: str,
        last_stage_state: str,
        focus_secs: int = 0,
        break_secs: int = 0,
        subject_tag: str | None = None,
        topic_tag: str | None = None,
        linked_task_id: int | None = None,
    ) -> None:
        await self.execute(
            """
            INSERT OR REPLACE INTO active_voice_sessions (
                guild_id, user_id, channel_id, started_at, last_checkpoint_at,
                last_stage_state, focus_secs, break_secs, subject_tag, topic_tag, linked_task_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                channel_id,
                started_at,
                last_checkpoint_at,
                last_stage_state,
                focus_secs,
                break_secs,
                subject_tag,
                topic_tag,
                linked_task_id,
            ),
        )

    async def get_active_session(self, guild_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM active_voice_sessions WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )

    async def get_all_active_sessions(self) -> list[dict[str, Any]]:
        return await self.fetchall("SELECT * FROM active_voice_sessions")

    async def get_channel_active_sessions(self, channel_id: int) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT * FROM active_voice_sessions WHERE channel_id = ?",
            (channel_id,),
        )

    async def update_active_session(self, guild_id: int, user_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (guild_id, user_id)
        await self.execute(
            f"UPDATE active_voice_sessions SET {cols} WHERE guild_id = ? AND user_id = ?",
            vals,
        )

    async def delete_active_session(self, guild_id: int, user_id: int) -> None:
        await self.execute(
            "DELETE FROM active_voice_sessions WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )

    async def insert_study_log(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        study_date: str,
        started_at: str,
        ended_at: str,
        duration_secs: int,
        focus_secs: int,
        break_secs: int,
        subject_tag: str | None = None,
        topic_tag: str | None = None,
        linked_task_id: int | None = None,
        allocated_focus_secs: int = 0,
    ) -> int:
        return await self.execute(
            """
            INSERT INTO study_logs (
                guild_id, user_id, channel_id, study_date, started_at,
                ended_at, duration_secs, focus_secs, break_secs, subject_tag,
                topic_tag, linked_task_id, allocated_focus_secs
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                channel_id,
                study_date,
                started_at,
                ended_at,
                duration_secs,
                focus_secs,
                break_secs,
                subject_tag,
                topic_tag,
                linked_task_id,
                allocated_focus_secs,
            ),
        )

    async def get_unallocated_focus_secs(self, guild_id: int, user_id: int, study_date: str) -> int:
        row = await self.fetchone(
            """
            SELECT COALESCE(SUM(MAX(0, focus_secs - COALESCE(allocated_focus_secs, 0))), 0) AS free_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date = ?
              AND linked_task_id IS NULL
              AND focus_secs > COALESCE(allocated_focus_secs, 0)
            """,
            (guild_id, user_id, study_date),
        )
        return int((row or {}).get("free_secs", 0))

    async def allocate_free_study_to_task(
        self,
        guild_id: int,
        user_id: int,
        study_date: str,
        task_id: int,
        max_secs: int | None = None,
    ) -> int:
        """
        Atomically allocate unallocated Free Study logs from study_date onto a To-Do task.
        Splits study_logs rows cleanly on partial allocation so per-subject & per-topic
        leaderboards reflect exact minutes with zero double-counting.
        """
        conn = self._require_conn()
        async with self._write_lock:
            async with conn.execute(
                "SELECT id, title, subject, topic FROM plan_tasks WHERE id = ?",
                (int(task_id),),
            ) as cur:
                t_row = await cur.fetchone()
            if t_row is None:
                return 0
            raw_subj = t_row["subject"] or t_row["title"] or "General / Mixed"
            task_subj = (normalize_subject(str(raw_subj)) or str(raw_subj).strip())[:80]
            task_topic = str(t_row["topic"]).strip()[:80] if t_row["topic"] else None

            async with conn.execute(
                """
                SELECT id, channel_id, study_date, started_at, ended_at, duration_secs,
                       focus_secs, break_secs, COALESCE(allocated_focus_secs, 0) AS alloc,
                       subject_tag, topic_tag
                FROM study_logs
                WHERE guild_id = ? AND user_id = ? AND study_date = ?
                  AND linked_task_id IS NULL
                  AND focus_secs > COALESCE(allocated_focus_secs, 0)
                ORDER BY id ASC
                """,
                (guild_id, user_id, study_date),
            ) as cur:
                logs = await cur.fetchall()

            rem_budget = max_secs if max_secs is not None else 10**9
            total_taken = 0
            for log in logs:
                if rem_budget <= 0:
                    break
                orig_focus = int(log["focus_secs"])
                orig_alloc = int(log["alloc"])
                avail = orig_focus - orig_alloc
                if avail <= 0:
                    continue
                take = min(avail, rem_budget)
                if take == avail and orig_alloc == 0:
                    await conn.execute(
                        """
                        UPDATE study_logs
                        SET allocated_focus_secs = ?, linked_task_id = ?, subject_tag = ?, topic_tag = ?
                        WHERE id = ?
                        """,
                        (orig_focus, int(task_id), task_subj, task_topic, int(log["id"])),
                    )
                else:
                    # Split row: subtract `take` from original unlinked row and insert an allocated slice
                    new_orig_focus = orig_focus - take
                    new_orig_dur = max(0, int(log["duration_secs"]) - take)
                    await conn.execute(
                        "UPDATE study_logs SET focus_secs = ?, duration_secs = ? WHERE id = ?",
                        (new_orig_focus, new_orig_dur, int(log["id"])),
                    )
                    await conn.execute(
                        """
                        INSERT INTO study_logs (
                            guild_id, user_id, channel_id, study_date, started_at, ended_at,
                            duration_secs, focus_secs, break_secs, subject_tag, topic_tag,
                            linked_task_id, allocated_focus_secs
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                        """,
                        (
                            guild_id,
                            user_id,
                            int(log["channel_id"]),
                            str(log["study_date"]),
                            str(log["started_at"]),
                            str(log["ended_at"]),
                            take,
                            take,
                            task_subj,
                            task_topic,
                            int(task_id),
                            take,
                        ),
                    )
                total_taken += take
                rem_budget -= take

            if total_taken > 0:
                await conn.execute(
                    "UPDATE plan_tasks SET logged_focus_secs = COALESCE(logged_focus_secs, 0) + ? WHERE id = ?",
                    (total_taken, int(task_id)),
                )
            await conn.commit()
            return total_taken

    async def get_user_focus_totals(
        self,
        guild_id: int,
        user_id: int,
        today_date: str,
        week_start: str,
        week_end: str,
    ) -> dict[str, int]:
        today_row = await self.fetchone(
            """
            SELECT COALESCE(SUM(focus_secs), 0) AS focus_secs,
                   COALESCE(SUM(break_secs), 0) AS break_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date = ?
            """,
            (guild_id, user_id, today_date),
        )
        week_row = await self.fetchone(
            """
            SELECT COALESCE(SUM(focus_secs), 0) AS focus_secs,
                   COALESCE(SUM(break_secs), 0) AS break_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ?
            """,
            (guild_id, user_id, week_start, week_end),
        )
        total_row = await self.fetchone(
            """
            SELECT COALESCE(SUM(focus_secs), 0) AS focus_secs,
                   COALESCE(SUM(break_secs), 0) AS break_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        )
        return {
            "today_focus_secs": int((today_row or {}).get("focus_secs", 0)),
            "today_break_secs": int((today_row or {}).get("break_secs", 0)),
            "week_focus_secs": int((week_row or {}).get("focus_secs", 0)),
            "week_break_secs": int((week_row or {}).get("break_secs", 0)),
            "total_focus_secs": int((total_row or {}).get("focus_secs", 0)),
            "total_break_secs": int((total_row or {}).get("break_secs", 0)),
        }

    async def get_user_daily_breakdown(
        self, guild_id: int, user_id: int, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        return await self.fetchall(
            """
            SELECT study_date,
                   COALESCE(SUM(focus_secs), 0) AS focus_secs,
                   COALESCE(SUM(break_secs), 0) AS break_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ?
            GROUP BY study_date
            ORDER BY study_date ASC
            """,
            (guild_id, user_id, start_date, end_date),
        )

    async def get_user_subject_breakdown(
        self, guild_id: int, user_id: int, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT subject_tag, COALESCE(SUM(focus_secs), 0) AS focus_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ? AND focus_secs > 0
            GROUP BY subject_tag
            """,
            (guild_id, user_id, start_date, end_date),
        )
        totals: dict[str, int] = {}
        for r in rows:
            raw = (r.get("subject_tag") or "").strip()
            subj = (normalize_subject(raw) or raw) if raw else "Free / Untagged"
            totals[subj] = totals.get(subj, 0) + int(r["focus_secs"])
        out = [{"subject": k, "focus_secs": v} for k, v in totals.items() if v > 0]
        out.sort(key=lambda r: r["focus_secs"], reverse=True)
        return out

    async def get_user_topic_breakdown(
        self, guild_id: int, user_id: int, start_date: str, end_date: str
    ) -> list[dict[str, Any]]:
        rows = await self.fetchall(
            """
            SELECT subject_tag, topic_tag, COALESCE(SUM(focus_secs), 0) AS focus_secs
            FROM study_logs
            WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ? AND focus_secs > 0
            GROUP BY subject_tag, topic_tag
            """,
            (guild_id, user_id, start_date, end_date),
        )
        totals: dict[tuple[str, str | None], int] = {}
        for r in rows:
            raw_s = (r.get("subject_tag") or "").strip()
            subj = (normalize_subject(raw_s) or raw_s) if raw_s else "Free / Untagged"
            raw_t = (r.get("topic_tag") or "").strip() or None
            key = (subj, raw_t)
            totals[key] = totals.get(key, 0) + int(r["focus_secs"])
        out = [
            {"subject": k[0], "topic": k[1], "focus_secs": v}
            for k, v in totals.items()
            if v > 0
        ]
        out.sort(key=lambda r: r["focus_secs"], reverse=True)
        return out

    async def get_focus_leaderboard(
        self,
        guild_id: int,
        start_date: str | None = None,
        end_date: str | None = None,
        subject: str | None = None,
        topic: str | None = None,
    ) -> list[dict[str, Any]]:
        if not subject and not topic:
            if start_date and end_date:
                return await self.fetchall(
                    """
                    SELECT s.user_id,
                           COALESCE(SUM(s.focus_secs), 0) AS focus_secs,
                           MAX(up.display_name) AS display_name
                    FROM study_logs s
                    LEFT JOIN user_preferences up ON up.user_id = s.user_id
                    WHERE s.guild_id = ? AND s.study_date BETWEEN ? AND ? AND s.focus_secs > 0
                    GROUP BY s.user_id
                    ORDER BY focus_secs DESC
                    """,
                    (guild_id, start_date, end_date),
                )
            return await self.fetchall(
                """
                SELECT s.user_id,
                       COALESCE(SUM(s.focus_secs), 0) AS focus_secs,
                       MAX(up.display_name) AS display_name
                FROM study_logs s
                LEFT JOIN user_preferences up ON up.user_id = s.user_id
                WHERE s.guild_id = ? AND s.focus_secs > 0
                GROUP BY s.user_id
                ORDER BY focus_secs DESC
                """,
                (guild_id,),
            )

        if start_date and end_date:
            raw_rows = await self.fetchall(
                """
                SELECT s.user_id, s.focus_secs, s.subject_tag, s.topic_tag, up.display_name
                FROM study_logs s
                LEFT JOIN user_preferences up ON up.user_id = s.user_id
                WHERE s.guild_id = ? AND s.study_date BETWEEN ? AND ? AND s.focus_secs > 0
                """,
                (guild_id, start_date, end_date),
            )
        else:
            raw_rows = await self.fetchall(
                """
                SELECT s.user_id, s.focus_secs, s.subject_tag, s.topic_tag, up.display_name
                FROM study_logs s
                LEFT JOIN user_preferences up ON up.user_id = s.user_id
                WHERE s.guild_id = ? AND s.focus_secs > 0
                """,
                (guild_id,),
            )

        target_subj = normalize_subject(subject) or (subject.strip() if subject else None)
        target_topic_key = normalize_topic_key(topic) if topic else None

        user_totals: dict[int, int] = {}
        user_names: dict[int, str | None] = {}
        for r in raw_rows:
            raw_s = (r.get("subject_tag") or "").strip()
            row_subj = normalize_subject(raw_s) or (raw_s if raw_s else None)
            if target_subj is not None:
                if row_subj is None or row_subj.lower() != target_subj.lower():
                    continue
            if target_topic_key is not None:
                row_t = normalize_topic_key(str(r.get("topic_tag") or ""))
                if row_t != target_topic_key:
                    continue
            uid = int(r["user_id"])
            user_totals[uid] = user_totals.get(uid, 0) + int(r["focus_secs"])
            if uid not in user_names or not user_names[uid]:
                user_names[uid] = r.get("display_name")

        ranked = [
            {"user_id": uid, "focus_secs": secs, "display_name": user_names.get(uid)}
            for uid, secs in user_totals.items()
            if secs > 0
        ]
        ranked.sort(key=lambda r: r["focus_secs"], reverse=True)
        return ranked

    # ----- Daily Plans & To-Do Tasks -----

    async def get_or_create_daily_plan(
        self,
        guild_id: int,
        user_id: int,
        plan_date: str,
        start_time: str = "06:00",
        target_bedtime: str = "22:00",
    ) -> dict[str, Any]:
        row = await self.fetchone(
            "SELECT * FROM daily_plans WHERE guild_id = ? AND user_id = ? AND plan_date = ?",
            (guild_id, user_id, plan_date),
        )
        if row is not None:
            return row
        await self.execute(
            """
            INSERT OR IGNORE INTO daily_plans (
                guild_id, user_id, plan_date, start_time, target_bedtime, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, plan_date, start_time, target_bedtime, utc_now_iso()),
        )
        row = await self.fetchone(
            "SELECT * FROM daily_plans WHERE guild_id = ? AND user_id = ? AND plan_date = ?",
            (guild_id, user_id, plan_date),
        )
        assert row is not None
        return row

    async def get_daily_plan(self, guild_id: int, user_id: int, plan_date: str) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM daily_plans WHERE guild_id = ? AND user_id = ? AND plan_date = ?",
            (guild_id, user_id, plan_date),
        )

    async def update_daily_plan(self, plan_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (plan_id,)
        await self.execute(f"UPDATE daily_plans SET {cols} WHERE id = ?", vals)

    async def add_plan_task(
        self,
        plan_id: int,
        task_type: str,
        title: str,
        subject: str | None,
        topic: str | None = None,
        raw_video_mins: int = 0,
        playback_speed: float = 1.5,
        notes_ratio: float = 0.0,
        module_count: int = 0,
        mcq_count: int = 0,
        mcq_pace_mins: float = 1.0,
        quick_review_mins: int = 0,
        estimated_study_mins: int = 0,
        estimated_notes_mins: int = 0,
        total_mins: int = 0,
        user_reminder_at: str | None = None,
        reminder_sent: int = 0,
        logged_focus_secs: int = 0,
        status: str = "pending",
    ) -> dict[str, Any]:
        row = await self.fetchone(
            "SELECT COALESCE(MAX(sort_order), 0) AS max_order FROM plan_tasks WHERE plan_id = ?",
            (plan_id,),
        )
        next_order = int((row or {}).get("max_order", 0)) + 1
        task_id = await self.execute(
            """
            INSERT INTO plan_tasks (
                plan_id, task_type, title, subject, topic, raw_video_mins, playback_speed,
                notes_ratio, module_count, mcq_count, mcq_pace_mins, quick_review_mins,
                estimated_study_mins, estimated_notes_mins, total_mins, logged_focus_secs,
                user_reminder_at, reminder_sent, status, sort_order
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                plan_id,
                task_type,
                title,
                subject,
                topic,
                raw_video_mins,
                playback_speed,
                notes_ratio,
                module_count,
                mcq_count,
                mcq_pace_mins,
                quick_review_mins,
                estimated_study_mins,
                estimated_notes_mins,
                total_mins,
                logged_focus_secs,
                user_reminder_at,
                reminder_sent,
                status,
                next_order,
            ),
        )
        task = await self.get_plan_task(task_id)
        assert task is not None
        return task

    async def get_plan_task(self, task_id: int) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM plan_tasks WHERE id = ?", (task_id,))

    async def get_plan_tasks(self, plan_id: int) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT * FROM plan_tasks WHERE plan_id = ? ORDER BY sort_order ASC, id ASC",
            (plan_id,),
        )

    async def update_plan_task(self, task_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_plan_task(task_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (task_id,)
        await self.execute(f"UPDATE plan_tasks SET {cols} WHERE id = ?", vals)
        return await self.get_plan_task(task_id)

    async def delete_plan_task(self, task_id: int) -> None:
        await self.execute("DELETE FROM plan_tasks WHERE id = ?", (task_id,))

    async def increment_task_focus_secs(self, task_id: int, delta_secs: int) -> dict[str, Any] | None:
        if delta_secs <= 0:
            return await self.get_plan_task(task_id)
        await self.execute(
            "UPDATE plan_tasks SET logged_focus_secs = COALESCE(logged_focus_secs, 0) + ? WHERE id = ?",
            (int(delta_secs), int(task_id)),
        )
        return await self.get_plan_task(task_id)

    async def clear_plan_tasks(self, plan_id: int) -> None:
        await self.execute("DELETE FROM plan_tasks WHERE plan_id = ?", (plan_id,))
        await self.execute("UPDATE daily_plans SET is_generated = 0 WHERE id = ?", (plan_id,))

    async def reset_plan_tasks_to_draft(self, plan_id: int) -> None:
        await self.execute(
            """
            UPDATE plan_tasks
            SET status = 'pending',
                scheduled_start = NULL,
                scheduled_end = NULL,
                late_reminder_sent = 0,
                completed_at = NULL
            WHERE plan_id = ?
            """,
            (plan_id,),
        )
        await self.execute("UPDATE daily_plans SET is_generated = 0 WHERE id = ?", (plan_id,))

    async def get_pending_user_task_reminders(self, guild_id: int, now_iso: str) -> list[dict[str, Any]]:
        """Return opt-in user-designated task reminders that are due and not yet sent."""
        return await self.fetchall(
            """
            SELECT pt.*, dp.guild_id, dp.user_id, dp.plan_date
            FROM plan_tasks pt
            JOIN daily_plans dp ON dp.id = pt.plan_id
            JOIN user_preferences up ON up.user_id = dp.user_id
            WHERE dp.guild_id = ?
              AND pt.status IN ('pending', 'in_progress')
              AND pt.user_reminder_at IS NOT NULL
              AND pt.user_reminder_at <= ?
              AND COALESCE(pt.reminder_sent, 0) = 0
              AND COALESCE(up.task_reminders_enabled, 0) = 1
            ORDER BY pt.user_reminder_at ASC
            """,
            (guild_id, now_iso),
        )

    async def bulk_defer_pending_tasks(
        self,
        guild_id: int,
        user_id: int,
        from_date: str,
        to_date: str,
    ) -> int:
        """Bulk-move pending/in_progress tasks from `from_date` to `to_date` cleanly."""
        src_plan = await self.get_daily_plan(guild_id, user_id, from_date)
        if src_plan is None:
            return 0
        src_tasks = await self.get_plan_tasks(int(src_plan["id"]))
        to_move = [t for t in src_tasks if t["status"] in ("pending", "in_progress")]
        if not to_move:
            return 0
        prefs = await self.get_user_prefs(user_id)
        dst_plan = await self.get_or_create_daily_plan(
            guild_id,
            user_id,
            to_date,
            start_time=prefs.get("wake_time", "06:00"),
            target_bedtime="23:00",
        )
        moved = 0
        for t in to_move:
            shifted_rem: str | None = None
            if t.get("user_reminder_at"):
                dt = parse_iso_utc(t["user_reminder_at"])
                if dt is not None:
                    shifted_rem = (dt + timedelta(days=1)).isoformat()
            await self.add_plan_task(
                plan_id=int(dst_plan["id"]),
                task_type=t["task_type"],
                title=t["title"],
                subject=t.get("subject"),
                topic=t.get("topic"),
                raw_video_mins=int(t.get("raw_video_mins", 0)),
                playback_speed=float(t.get("playback_speed", 1.5)),
                notes_ratio=float(t.get("notes_ratio", 0.0)),
                module_count=int(t.get("module_count", 0)),
                mcq_count=int(t.get("mcq_count", 0)),
                mcq_pace_mins=float(t.get("mcq_pace_mins", 1.0)),
                quick_review_mins=int(t.get("quick_review_mins", 0)),
                estimated_study_mins=int(t.get("estimated_study_mins", 0)),
                estimated_notes_mins=int(t.get("estimated_notes_mins", 0)),
                total_mins=int(t.get("total_mins", 0)),
                logged_focus_secs=int(t.get("logged_focus_secs", 0)),
                user_reminder_at=shifted_rem,
                reminder_sent=0,
            )
            await self.update_plan_task(int(t["id"]), status="deferred")
            moved += 1
        return moved

    # ----- Custom Topics -----

    async def add_or_use_custom_topic(
        self,
        guild_id: int,
        subject: str,
        topic_name: str,
        user_id: int,
    ) -> tuple[str, dict[str, Any] | None]:
        """
        Save or bump usage of a custom topic under `subject`.
        Returns (canonical_topic_name, custom_row_or_none_if_builtin).
        """
        canon_subj = normalize_subject(subject) or subject.strip()
        clean = " ".join(topic_name.strip().split())[:80]
        if not clean:
            raise ValueError("Topic name cannot be empty.")
        key = normalize_topic_key(clean)
        # Check if it already matches a built-in syllabus topic
        resolved = resolve_builtin_topic(canon_subj, clean)
        from services.syllabus import get_builtin_topics
        for bt in get_builtin_topics(canon_subj):
            if normalize_topic_key(bt) == key:
                return bt, None

        now_iso = utc_now_iso()
        await self.execute(
            """
            INSERT INTO custom_topics (
                guild_id, subject, topic_name, topic_key, created_by, use_count, last_used_at, created_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
            ON CONFLICT (guild_id, subject, topic_key) DO UPDATE SET
                use_count = custom_topics.use_count + 1,
                last_used_at = excluded.last_used_at
            """,
            (guild_id, canon_subj, clean, key, user_id, now_iso, now_iso),
        )
        row = await self.fetchone(
            "SELECT * FROM custom_topics WHERE guild_id = ? AND subject = ? AND topic_key = ?",
            (guild_id, canon_subj, key),
        )
        return (str(row["topic_name"]) if row else clean), row

    async def list_custom_topics(
        self,
        guild_id: int,
        subject: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if subject:
            canon_subj = normalize_subject(subject) or subject.strip()
            return await self.fetchall(
                """
                SELECT * FROM custom_topics
                WHERE guild_id = ? AND subject = ?
                ORDER BY use_count DESC, last_used_at DESC, id DESC
                LIMIT ?
                """,
                (guild_id, canon_subj, limit),
            )
        return await self.fetchall(
            """
            SELECT * FROM custom_topics
            WHERE guild_id = ?
            ORDER BY use_count DESC, last_used_at DESC, id DESC
            LIMIT ?
            """,
            (guild_id, limit),
        )

    async def get_custom_topic(self, topic_id: int) -> dict[str, Any] | None:
        return await self.fetchone("SELECT * FROM custom_topics WHERE id = ?", (int(topic_id),))

    async def delete_custom_topic(self, topic_id: int) -> None:
        await self.execute("DELETE FROM custom_topics WHERE id = ?", (int(topic_id),))

    # ----- MCQ Results -----

    async def insert_mcq_result(
        self,
        guild_id: int,
        user_id: int,
        plan_task_id: int | None,
        study_date: str,
        subject: str,
        module_count: int,
        total_questions: int,
        correct_answers: int,
        accuracy_pct: float,
        notes: str | None = None,
        topic: str | None = None,
    ) -> dict[str, Any]:
        canon_subj = normalize_subject(subject) or subject.strip()[:80]
        clean_topic = " ".join(topic.strip().split())[:80] if topic else None
        rid = await self.execute(
            """
            INSERT INTO mcq_results (
                guild_id, user_id, plan_task_id, study_date, subject, topic,
                module_count, total_questions, correct_answers, accuracy_pct, notes, logged_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                plan_task_id,
                study_date,
                canon_subj,
                clean_topic,
                module_count,
                total_questions,
                correct_answers,
                accuracy_pct,
                notes,
                utc_now_iso(),
            ),
        )
        row = await self.fetchone("SELECT * FROM mcq_results WHERE id = ?", (rid,))
        assert row is not None
        return row

    async def get_mcq_result_for_task(self, plan_task_id: int) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM mcq_results WHERE plan_task_id = ? ORDER BY id DESC LIMIT 1",
            (plan_task_id,),
        )

    async def delete_mcq_result(self, result_id: int) -> None:
        await self.execute("DELETE FROM mcq_results WHERE id = ?", (result_id,))

    # ----- Personal Study Timers -----

    async def upsert_personal_timer(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        state: str = "idle",
        paused_from_state: str | None = None,
        focus_mins: int = 50,
        break_mins: int = 10,
        long_break_every: int = 3,
        long_break_mins: int = 30,
        cycle_count: int = 0,
        stage_started_at: str | None = None,
        stage_ends_at: str | None = None,
        paused_remaining_secs: int | None = None,
        linked_task_id: int | None = None,
        prompt_msg_id: int | None = None,
        prompt_channel_id: int | None = None,
    ) -> dict[str, Any]:
        await self.execute(
            """
            INSERT OR REPLACE INTO personal_study_timers (
                guild_id, user_id, channel_id, state, paused_from_state,
                focus_mins, break_mins, long_break_every, long_break_mins,
                cycle_count, stage_started_at, stage_ends_at, paused_remaining_secs,
                linked_task_id, prompt_msg_id, prompt_channel_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                guild_id,
                user_id,
                channel_id,
                state,
                paused_from_state,
                focus_mins,
                break_mins,
                long_break_every,
                long_break_mins,
                cycle_count,
                stage_started_at,
                stage_ends_at,
                paused_remaining_secs,
                linked_task_id,
                prompt_msg_id,
                prompt_channel_id,
                utc_now_iso(),
            ),
        )
        row = await self.get_personal_timer(guild_id, user_id)
        assert row is not None
        return row

    async def get_personal_timer(self, guild_id: int, user_id: int) -> dict[str, Any] | None:
        return await self.fetchone(
            "SELECT * FROM personal_study_timers WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )

    async def get_channel_personal_timers(self, channel_id: int) -> list[dict[str, Any]]:
        return await self.fetchall(
            "SELECT * FROM personal_study_timers WHERE channel_id = ? ORDER BY created_at ASC",
            (channel_id,),
        )

    async def get_all_personal_timers(self) -> list[dict[str, Any]]:
        return await self.fetchall("SELECT * FROM personal_study_timers")

    async def update_personal_timer(self, guild_id: int, user_id: int, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_personal_timer(guild_id, user_id)
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = tuple(fields.values()) + (guild_id, user_id)
        await self.execute(
            f"UPDATE personal_study_timers SET {cols} WHERE guild_id = ? AND user_id = ?",
            vals,
        )
        return await self.get_personal_timer(guild_id, user_id)

    async def delete_personal_timer(self, guild_id: int, user_id: int) -> None:
        await self.execute(
            "DELETE FROM personal_study_timers WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        )

    async def clear_channel_personal_timers(self, channel_id: int) -> None:
        await self.execute(
            "DELETE FROM personal_study_timers WHERE channel_id = ?",
            (channel_id,),
        )

    async def get_user_mcq_summary(
        self,
        guild_id: int,
        user_id: int,
        today_date: str,
        week_start: str,
        week_end: str,
    ) -> dict[str, Any]:
        today = await self.fetchone(
            """
            SELECT COALESCE(SUM(total_questions), 0) AS questions,
                   COALESCE(SUM(correct_answers), 0) AS correct,
                   COUNT(*) AS entries
            FROM mcq_results
            WHERE guild_id = ? AND user_id = ? AND study_date = ?
            """,
            (guild_id, user_id, today_date),
        )
        week = await self.fetchone(
            """
            SELECT COALESCE(SUM(total_questions), 0) AS questions,
                   COALESCE(SUM(correct_answers), 0) AS correct,
                   COUNT(*) AS entries
            FROM mcq_results
            WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ?
            """,
            (guild_id, user_id, week_start, week_end),
        )
        total = await self.fetchone(
            """
            SELECT COALESCE(SUM(total_questions), 0) AS questions,
                   COALESCE(SUM(correct_answers), 0) AS correct,
                   COUNT(*) AS entries
            FROM mcq_results
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        )

        def _pack(r: dict[str, Any] | None) -> dict[str, Any]:
            q = int((r or {}).get("questions", 0))
            c = int((r or {}).get("correct", 0))
            pct = round((c / q) * 100.0, 1) if q > 0 else 0.0
            return {"questions": q, "correct": c, "accuracy_pct": pct, "entries": int((r or {}).get("entries", 0))}

        return {"today": _pack(today), "week": _pack(week), "total": _pack(total)}

    async def get_user_mcq_subject_breakdown(
        self,
        guild_id: int,
        user_id: int,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, Any]]:
        if start_date and end_date:
            rows = await self.fetchall(
                """
                SELECT subject, topic, total_questions, correct_answers
                FROM mcq_results
                WHERE guild_id = ? AND user_id = ? AND study_date BETWEEN ? AND ?
                """,
                (guild_id, user_id, start_date, end_date),
            )
        else:
            rows = await self.fetchall(
                """
                SELECT subject, topic, total_questions, correct_answers
                FROM mcq_results
                WHERE guild_id = ? AND user_id = ?
                """,
                (guild_id, user_id),
            )
        by_subj: dict[str, list[int]] = {}
        for r in rows:
            raw_s = str(r.get("subject") or "").strip()
            subj = normalize_subject(raw_s) or raw_s or "General / Mixed"
            pair = by_subj.setdefault(subj, [0, 0])
            pair[0] += int(r["total_questions"])
            pair[1] += int(r["correct_answers"])
        out = []
        for subj, (q, c) in by_subj.items():
            if q > 0:
                out.append(
                    {
                        "subject": subj,
                        "questions": q,
                        "correct": c,
                        "accuracy_pct": round((c / q) * 100.0, 1),
                    }
                )
        out.sort(key=lambda r: (r["questions"], r["accuracy_pct"]), reverse=True)
        return out

    async def get_mcq_leaderboard(
        self,
        guild_id: int,
        start_date: str | None = None,
        end_date: str | None = None,
        subject: str | None = None,
        topic: str | None = None,
        sort_by: str = "accuracy",  # 'accuracy' | 'volume'
        min_questions: int = 0,
    ) -> list[dict[str, Any]]:
        if start_date and end_date:
            raw_rows = await self.fetchall(
                """
                SELECT m.user_id,
                       m.subject,
                       m.topic,
                       m.total_questions,
                       m.correct_answers,
                       up.display_name
                FROM mcq_results m
                LEFT JOIN user_preferences up ON up.user_id = m.user_id
                WHERE m.guild_id = ? AND m.study_date BETWEEN ? AND ?
                  AND COALESCE(up.mcq_leaderboard_public, 1) = 1
                """,
                (guild_id, start_date, end_date),
            )
        else:
            raw_rows = await self.fetchall(
                """
                SELECT m.user_id,
                       m.subject,
                       m.topic,
                       m.total_questions,
                       m.correct_answers,
                       up.display_name
                FROM mcq_results m
                LEFT JOIN user_preferences up ON up.user_id = m.user_id
                WHERE m.guild_id = ?
                  AND COALESCE(up.mcq_leaderboard_public, 1) = 1
                """,
                (guild_id,),
            )

        target_subj = normalize_subject(subject) or (subject.strip() if subject else None)
        target_topic_key = normalize_topic_key(topic) if topic else None

        agg: dict[int, dict[str, Any]] = {}
        for r in raw_rows:
            raw_s = str(r.get("subject") or "").strip()
            row_subj = normalize_subject(raw_s) or (raw_s if raw_s else None)
            if target_subj is not None:
                if row_subj is None or row_subj.lower() != target_subj.lower():
                    continue
            if target_topic_key is not None:
                row_t = normalize_topic_key(str(r.get("topic") or ""))
                if row_t != target_topic_key:
                    continue
            uid = int(r["user_id"])
            entry = agg.setdefault(
                uid,
                {
                    "user_id": uid,
                    "total_questions": 0,
                    "correct_answers": 0,
                    "entries": 0,
                    "display_name": r.get("display_name"),
                },
            )
            entry["total_questions"] += int(r["total_questions"])
            entry["correct_answers"] += int(r["correct_answers"])
            entry["entries"] += 1
            if not entry["display_name"] and r.get("display_name"):
                entry["display_name"] = r.get("display_name")

        rows: list[dict[str, Any]] = []
        for entry in agg.values():
            q = int(entry["total_questions"])
            c = int(entry["correct_answers"])
            if q <= 0 or q < min_questions:
                continue
            entry["accuracy_pct"] = round((c / q) * 100.0, 1)
            rows.append(entry)

        if sort_by == "volume":
            rows.sort(key=lambda r: (r["total_questions"], r["accuracy_pct"]), reverse=True)
        else:
            rows.sort(key=lambda r: (r["accuracy_pct"], r["total_questions"]), reverse=True)
        return rows
