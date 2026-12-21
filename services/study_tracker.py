from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from db.database import (
    Database,
    get_study_date,
    get_study_date_str,
    get_week_bounds,
    parse_iso_utc,
    utc_now,
)
from services.syllabus import normalize_subject, normalize_topic_key

logger = logging.getLogger(__name__)

JOIN_DEBOUNCE_SECS = 20


def split_session_by_study_days(
    started_at: datetime,
    ended_at: datetime,
    focus_secs: int,
    break_secs: int,
    tz_name: str = "Asia/Kolkata",
    reset_hour: int = 4,
) -> list[tuple[str, datetime, datetime, int, int, int]]:
    """
    Split a study session across local study-day boundaries (e.g. 04:00 AM IST).
    Returns a list of (study_date_str, slice_start_utc, slice_end_utc, duration_secs, focus_secs, break_secs).
    """
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    if ended_at.tzinfo is None:
        ended_at = ended_at.replace(tzinfo=timezone.utc)

    total_wall = max(0, int((ended_at - started_at).total_seconds()))
    if total_wall <= 0 or (focus_secs <= 0 and break_secs <= 0):
        return []

    tz = ZoneInfo(tz_name)
    start_local = started_at.astimezone(tz)
    end_local = ended_at.astimezone(tz)

    # Walk day-by-day boundaries at `reset_hour:00` local time
    slices: list[tuple[str, datetime, datetime, int]] = []
    cursor = start_local
    while cursor < end_local:
        study_day = (cursor - timedelta(hours=reset_hour)).date()
        next_boundary_date = study_day + timedelta(days=1)
        next_boundary_local = datetime(
            next_boundary_date.year,
            next_boundary_date.month,
            next_boundary_date.day,
            reset_hour,
            0,
            0,
            tzinfo=tz,
        )
        slice_end = min(end_local, next_boundary_local)
        wall = max(0, int((slice_end - cursor).total_seconds()))
        if wall > 0:
            slices.append((study_day.isoformat(), cursor.astimezone(timezone.utc), slice_end.astimezone(timezone.utc), wall))
        cursor = slice_end

    if not slices:
        return []

    total_slice_wall = sum(s[3] for s in slices)
    if total_slice_wall <= 0:
        return []

    # Distribute focus_secs and break_secs proportionally, preserving exact totals
    results: list[tuple[str, datetime, datetime, int, int, int]] = []
    rem_focus = int(focus_secs)
    rem_break = int(break_secs)
    for idx, (sdate, s_utc, e_utc, wall) in enumerate(slices):
        if idx == len(slices) - 1:
            s_focus = max(0, rem_focus)
            s_break = max(0, rem_break)
        else:
            ratio = wall / total_slice_wall
            s_focus = min(rem_focus, int(round(focus_secs * ratio)))
            s_break = min(rem_break, int(round(break_secs * ratio)))
            rem_focus -= s_focus
            rem_break -= s_break
        results.append((sdate, s_utc, e_utc, wall, s_focus, s_break))
    return results


class StudyTracker:
    """Tracks actual VC study sessions with 20s join debounce and Focus/Break attribution."""

    def __init__(self, db: Database, join_debounce_secs: int = JOIN_DEBOUNCE_SECS):
        self.db = db
        self.join_debounce_secs = join_debounce_secs
        self._pending_joins: dict[tuple[int, int], asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def _get_live_stage_for_session(self, session: dict) -> str:
        channel_id = int(session["channel_id"])
        room = await self.db.get_room(channel_id)
        if room is not None and room.get("timer_mode", "individual") == "individual":
            pt = await self.db.get_personal_timer(int(session["guild_id"]), int(session["user_id"]))
            if pt is not None:
                return str(pt["state"])
        if room is not None:
            return str(room["state"])
        return str(session["last_stage_state"])

    async def handle_voice_join(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        room_state: str,
        linked_task_id: int | None = None,
        subject_override: str | None = None,
        topic_override: str | None = None,
    ) -> None:
        """Schedule a debounced session start for a member joining a tracked VC."""
        key = (guild_id, user_id)
        old = self._pending_joins.pop(key, None)
        if old is not None and not old.done():
            old.cancel()

        async def _confirm_join() -> None:
            try:
                if self.join_debounce_secs > 0:
                    await asyncio.sleep(self.join_debounce_secs)
                async with self._lock:
                    existing = await self.db.get_active_session(guild_id, user_id)
                    if existing is not None:
                        await self._close_session_row(existing, utc_now())
                    room = await self.db.get_room(channel_id)
                    if room is None:
                        return
                    prefs = await self.db.get_user_prefs(user_id)
                    pt = (
                        await self.db.get_personal_timer(guild_id, user_id)
                        if room.get("timer_mode", "individual") == "individual"
                        else None
                    )
                    initial_stage = str(pt["state"]) if pt is not None else str(room["state"])
                    eff_task_id = linked_task_id if linked_task_id is not None else (
                        pt.get("linked_task_id") if pt is not None else None
                    )
                    subj = subject_override if subject_override is not None else prefs.get("last_subject")
                    topic = topic_override if topic_override is not None else prefs.get("last_topic")
                    now_iso = utc_now().isoformat()
                    await self.db.upsert_active_session(
                        guild_id=guild_id,
                        user_id=user_id,
                        channel_id=channel_id,
                        started_at=now_iso,
                        last_checkpoint_at=now_iso,
                        last_stage_state=initial_stage,
                        focus_secs=0,
                        break_secs=0,
                        subject_tag=subj,
                        topic_tag=topic,
                        linked_task_id=eff_task_id,
                    )
            except asyncio.CancelledError:
                return
            finally:
                self._pending_joins.pop(key, None)

        if self.join_debounce_secs <= 0:
            await _confirm_join()
        else:
            self._pending_joins[key] = asyncio.create_task(_confirm_join())

    async def handle_voice_leave(
        self,
        guild_id: int,
        user_id: int,
        at_utc: datetime | None = None,
    ) -> None:
        """Cancel pending join or close and persist the active voice session."""
        key = (guild_id, user_id)
        pending = self._pending_joins.pop(key, None)
        if pending is not None and not pending.done():
            pending.cancel()

        async with self._lock:
            session = await self.db.get_active_session(guild_id, user_id)
            if session is not None:
                await self._close_session_row(session, at_utc or utc_now())

    async def _flush_session_delta_unlocked(
        self,
        session: dict,
        stage_state: str,
        now: datetime,
    ) -> tuple[int, int]:
        last_cp = parse_iso_utc(session["last_checkpoint_at"]) or now
        elapsed = max(0, int((now - last_cp).total_seconds()))
        focus_secs = int(session["focus_secs"])
        break_secs = int(session["break_secs"])
        if stage_state == "focus":
            focus_secs += elapsed
            if elapsed > 0 and session.get("linked_task_id"):
                await self.db.increment_task_focus_secs(int(session["linked_task_id"]), elapsed)
        elif stage_state == "break":
            break_secs += elapsed
        return focus_secs, break_secs

    async def checkpoint_user(
        self,
        guild_id: int,
        user_id: int,
        previous_state: str,
        new_state: str,
        at_utc: datetime | None = None,
    ) -> None:
        """Flush elapsed seconds for a single user's active session (individual timer mode)."""
        now = at_utc or utc_now()
        async with self._lock:
            session = await self.db.get_active_session(guild_id, user_id)
            if session is None:
                return
            focus_secs, break_secs = await self._flush_session_delta_unlocked(session, previous_state, now)
            await self.db.update_active_session(
                guild_id,
                user_id,
                last_checkpoint_at=now.isoformat(),
                last_stage_state=new_state,
                focus_secs=focus_secs,
                break_secs=break_secs,
            )

    async def checkpoint_room(
        self,
        channel_id: int,
        previous_state: str,
        new_state: str,
        at_utc: datetime | None = None,
    ) -> None:
        """Flush elapsed seconds under previous_state and transition active sessions to new_state."""
        now = at_utc or utc_now()
        async with self._lock:
            sessions = await self.db.get_channel_active_sessions(channel_id)
            for session in sessions:
                focus_secs, break_secs = await self._flush_session_delta_unlocked(session, previous_state, now)
                await self.db.update_active_session(
                    session["guild_id"],
                    session["user_id"],
                    last_checkpoint_at=now.isoformat(),
                    last_stage_state=new_state,
                    focus_secs=focus_secs,
                    break_secs=break_secs,
                )

    async def checkpoint_all_live(self, at_utc: datetime | None = None) -> None:
        """Periodically flush active session counters to SQLite for crash safety and To-Do deduction."""
        now = at_utc or utc_now()
        async with self._lock:
            sessions = await self.db.get_all_active_sessions()
            for session in sessions:
                stage = await self._get_live_stage_for_session(session)
                focus_secs, break_secs = await self._flush_session_delta_unlocked(session, stage, now)
                await self.db.update_active_session(
                    session["guild_id"],
                    session["user_id"],
                    last_checkpoint_at=now.isoformat(),
                    last_stage_state=stage,
                    focus_secs=focus_secs,
                    break_secs=break_secs,
                )

    async def _close_session_row(self, session: dict, ended_at: datetime) -> None:
        guild_id = int(session["guild_id"])
        user_id = int(session["user_id"])
        channel_id = int(session["channel_id"])
        started_at = parse_iso_utc(session["started_at"]) or ended_at
        current_stage = await self._get_live_stage_for_session(session)
        focus_secs, break_secs = await self._flush_session_delta_unlocked(session, current_stage, ended_at)

        await self.db.delete_active_session(guild_id, user_id)

        if focus_secs <= 0 and break_secs <= 0:
            return

        gs = await self.db.get_guild_settings(guild_id)
        tz_name = gs["timezone"]
        reset_hour = int(gs["day_reset_hour"])

        slices = split_session_by_study_days(
            started_at=started_at,
            ended_at=ended_at,
            focus_secs=focus_secs,
            break_secs=break_secs,
            tz_name=tz_name,
            reset_hour=reset_hour,
        )
        linked_tid = int(session["linked_task_id"]) if session.get("linked_task_id") else None
        for sdate, s_utc, e_utc, wall, s_focus, s_break in slices:
            if s_focus <= 0 and s_break <= 0:
                continue
            await self.db.insert_study_log(
                guild_id=guild_id,
                user_id=user_id,
                channel_id=channel_id,
                study_date=sdate,
                started_at=s_utc.isoformat(),
                ended_at=e_utc.isoformat(),
                duration_secs=wall,
                focus_secs=s_focus,
                break_secs=s_break,
                subject_tag=session.get("subject_tag"),
                topic_tag=session.get("topic_tag"),
                linked_task_id=linked_tid,
                allocated_focus_secs=s_focus if linked_tid is not None else 0,
            )

    async def reconcile_on_startup(self, live_members_by_channel: dict[int, list[tuple[int, int]]]) -> None:
        """
        Reconcile leftover active_voice_sessions after a bot restart.
        live_members_by_channel: {channel_id: [(guild_id, user_id), ...]}
        """
        now = utc_now()
        live_lookup: dict[tuple[int, int], int] = {}
        for cid, members in live_members_by_channel.items():
            for gid, uid in members:
                live_lookup[(gid, uid)] = cid

        async with self._lock:
            existing = await self.db.get_all_active_sessions()
            seen_keys: set[tuple[int, int]] = set()
            for session in existing:
                key = (int(session["guild_id"]), int(session["user_id"]))
                live_cid = live_lookup.get(key)
                if live_cid is None or live_cid != int(session["channel_id"]):
                    # User left while bot was down: close cleanly at max(last_checkpoint + 1h, now) cap
                    last_cp = parse_iso_utc(session["last_checkpoint_at"]) or now
                    cap_end = min(now, last_cp + timedelta(hours=1))
                    await self._close_session_row(session, cap_end)
                else:
                    seen_keys.add(key)

            # Start tracking anyone currently in a tracked VC who didn't have a row yet
            for (gid, uid), cid in live_lookup.items():
                if (gid, uid) in seen_keys:
                    continue
                room = await self.db.get_room(cid)
                if room is None:
                    continue
                prefs = await self.db.get_user_prefs(uid)
                now_iso = now.isoformat()
                await self.db.upsert_active_session(
                    guild_id=gid,
                    user_id=uid,
                    channel_id=cid,
                    started_at=now_iso,
                    last_checkpoint_at=now_iso,
                    last_stage_state=room["state"],
                    focus_secs=0,
                    break_secs=0,
                    subject_tag=prefs.get("last_subject"),
                    topic_tag=prefs.get("last_topic"),
                    linked_task_id=None,
                )

    async def set_subject(
        self,
        guild_id: int,
        user_id: int,
        subject: str | None,
        topic: str | None = None,
        linked_task_id: int | None = None,
        at_utc: datetime | None = None,
        credit_existing_focus: bool = False,
    ) -> None:
        raw_s = " ".join(subject.strip().split()) if subject else ""
        clean = ((normalize_subject(raw_s) or raw_s)[:80]) if raw_s else None
        clean_topic = (" ".join(topic.strip().split())[:80]) if (topic and topic.strip()) else None
        await self.db.update_user_prefs(user_id, last_subject=clean, last_topic=clean_topic)
        now = at_utc or utc_now()
        async with self._lock:
            session = await self.db.get_active_session(guild_id, user_id)
            if session is not None:
                stage = await self._get_live_stage_for_session(session)
                old_task_id = int(session["linked_task_id"]) if session.get("linked_task_id") else None
                new_task_id = int(linked_task_id) if linked_task_id is not None else None
                old_subj = session.get("subject_tag")
                old_topic = session.get("topic_tag")

                if old_task_id is None and new_task_id is not None and credit_existing_focus:
                    focus_secs, break_secs = await self._flush_session_delta_unlocked(session, stage, now)
                    if focus_secs > 0:
                        await self.db.increment_task_focus_secs(new_task_id, focus_secs)
                    await self.db.update_active_session(
                        guild_id,
                        user_id,
                        subject_tag=clean,
                        topic_tag=clean_topic,
                        linked_task_id=new_task_id,
                        last_checkpoint_at=now.isoformat(),
                        last_stage_state=stage,
                        focus_secs=focus_secs,
                        break_secs=break_secs,
                    )
                elif old_task_id != new_task_id or (old_subj or None) != clean or (old_topic or None) != clean_topic:
                    # Flush & close previous segment cleanly so task/subject/topic logs never bleed together
                    cid = int(session["channel_id"])
                    await self._close_session_row(session, now)
                    await self.db.upsert_active_session(
                        guild_id=guild_id,
                        user_id=user_id,
                        channel_id=cid,
                        started_at=now.isoformat(),
                        last_checkpoint_at=now.isoformat(),
                        last_stage_state=stage,
                        focus_secs=0,
                        break_secs=0,
                        subject_tag=clean,
                        topic_tag=clean_topic,
                        linked_task_id=new_task_id,
                    )
                else:
                    focus_secs, break_secs = await self._flush_session_delta_unlocked(session, stage, now)
                    await self.db.update_active_session(
                        guild_id,
                        user_id,
                        subject_tag=clean,
                        topic_tag=clean_topic,
                        linked_task_id=new_task_id,
                        last_checkpoint_at=now.isoformat(),
                        last_stage_state=stage,
                        focus_secs=focus_secs,
                        break_secs=break_secs,
                    )
        pt = await self.db.get_personal_timer(guild_id, user_id)
        if pt is not None:
            await self.db.update_personal_timer(guild_id, user_id, linked_task_id=linked_task_id)

    async def get_unallocated_focus_secs_with_live(
        self,
        guild_id: int,
        user_id: int,
        study_date: str | None = None,
        at_utc: datetime | None = None,
    ) -> int:
        now = at_utc or utc_now()
        if study_date is None:
            gs = await self.db.get_guild_settings(guild_id)
            study_date = get_study_date_str(now, tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))
        saved_free = await self.db.get_unallocated_focus_secs(guild_id, user_id, study_date)
        live = await self.get_live_session_info(guild_id, user_id, at_utc=now)
        live_free = 0
        if live and live.get("linked_task_id") is None and int(live.get("focus_secs", 0)) > 0:
            live_free = int(live["focus_secs"])
        return saved_free + live_free

    async def flush_and_allocate_free_study(
        self,
        guild_id: int,
        user_id: int,
        task_id: int,
        max_secs: int | None = None,
        study_date: str | None = None,
        at_utc: datetime | None = None,
    ) -> int:
        """Flush any live unlinked Free Study into study_logs and allocate free seconds to task_id."""
        now = at_utc or utc_now()
        if study_date is None:
            gs = await self.db.get_guild_settings(guild_id)
            study_date = get_study_date_str(now, tz_name=gs["timezone"], reset_hour=int(gs["day_reset_hour"]))

        async with self._lock:
            session = await self.db.get_active_session(guild_id, user_id)
            if session is not None and session.get("linked_task_id") is None:
                stage = await self._get_live_stage_for_session(session)
                cid = int(session["channel_id"])
                subj = session.get("subject_tag")
                topic_tag = session.get("topic_tag")
                await self._close_session_row(session, now)
                await self.db.upsert_active_session(
                    guild_id=guild_id,
                    user_id=user_id,
                    channel_id=cid,
                    started_at=now.isoformat(),
                    last_checkpoint_at=now.isoformat(),
                    last_stage_state=stage,
                    focus_secs=0,
                    break_secs=0,
                    subject_tag=subj,
                    topic_tag=topic_tag,
                    linked_task_id=None,
                )

        allocated = await self.db.allocate_free_study_to_task(
            guild_id, user_id, study_date, int(task_id), max_secs=max_secs
        )
        if allocated > 0:
            task = await self.db.get_plan_task(int(task_id))
            if task and task["status"] == "pending":
                await self.db.update_plan_task(int(task_id), status="in_progress")
        return allocated

    async def get_live_focus_by_user(
        self,
        guild_id: int,
        at_utc: datetime | None = None,
        subject: str | None = None,
        topic: str | None = None,
    ) -> dict[int, int]:
        """Return currently accruing (unflushed) focus seconds per user in the guild."""
        now = at_utc or utc_now()
        sessions = await self.db.get_all_active_sessions()
        target_subj = (normalize_subject(subject) or subject.strip()) if subject else None
        target_topic_key = normalize_topic_key(topic) if topic else None
        result: dict[int, int] = {}
        for s in sessions:
            if int(s["guild_id"]) != guild_id:
                continue
            if target_subj is not None:
                raw_s = (s.get("subject_tag") or "").strip()
                row_subj = normalize_subject(raw_s) or (raw_s if raw_s else None)
                if row_subj is None or row_subj.lower() != target_subj.lower():
                    continue
            if target_topic_key is not None:
                row_t = normalize_topic_key(str(s.get("topic_tag") or ""))
                if row_t != target_topic_key:
                    continue
            stage = await self._get_live_stage_for_session(s)
            last_cp = parse_iso_utc(s["last_checkpoint_at"]) or now
            extra = max(0, int((now - last_cp).total_seconds())) if stage == "focus" else 0
            live = int(s["focus_secs"]) + extra
            if live > 0:
                result[int(s["user_id"])] = result.get(int(s["user_id"]), 0) + live
        return result

    async def get_live_session_info(self, guild_id: int, user_id: int, at_utc: datetime | None = None) -> dict | None:
        now = at_utc or utc_now()
        s = await self.db.get_active_session(guild_id, user_id)
        if s is None:
            return None
        stage = await self._get_live_stage_for_session(s)
        last_cp = parse_iso_utc(s["last_checkpoint_at"]) or now
        started_at = parse_iso_utc(s["started_at"]) or now
        extra = max(0, int((now - last_cp).total_seconds()))
        focus_secs = int(s["focus_secs"]) + (extra if stage == "focus" else 0)
        break_secs = int(s["break_secs"]) + (extra if stage == "break" else 0)
        return {
            "channel_id": int(s["channel_id"]),
            "subject_tag": s.get("subject_tag"),
            "topic_tag": s.get("topic_tag"),
            "linked_task_id": s.get("linked_task_id"),
            "stage": stage,
            "focus_secs": focus_secs,
            "break_secs": break_secs,
            "wall_secs": max(0, int((now - started_at).total_seconds())),
        }

    async def get_focus_leaderboard_with_live(
        self,
        guild_id: int,
        category: str,  # 'today' | 'week' | 'total'
        subject: str | None = None,
        topic: str | None = None,
    ) -> list[dict]:
        gs = await self.db.get_guild_settings(guild_id)
        tz_name = gs["timezone"]
        reset_hour = int(gs["day_reset_hour"])
        today_obj = get_study_date(tz_name=tz_name, reset_hour=reset_hour)
        today_str = today_obj.isoformat()
        week_start, week_end = get_week_bounds(today_obj)

        if category == "today":
            rows = await self.db.get_focus_leaderboard(guild_id, today_str, today_str, subject=subject, topic=topic)
        elif category == "week":
            rows = await self.db.get_focus_leaderboard(guild_id, week_start, week_end, subject=subject, topic=topic)
        else:
            rows = await self.db.get_focus_leaderboard(guild_id, subject=subject, topic=topic)

        totals: dict[int, int] = {int(r["user_id"]): int(r["focus_secs"]) for r in rows}
        names: dict[int, str | None] = {int(r["user_id"]): r.get("display_name") for r in rows}
        live_map = await self.get_live_focus_by_user(guild_id, subject=subject, topic=topic)
        for uid, live_secs in live_map.items():
            totals[uid] = totals.get(uid, 0) + live_secs
            if uid not in names:
                p = await self.db.get_user_prefs(uid)
                names[uid] = p.get("display_name")

        ranked = [
            {"user_id": uid, "focus_secs": secs, "display_name": names.get(uid)}
            for uid, secs in totals.items()
            if secs > 0
        ]
        ranked.sort(key=lambda r: r["focus_secs"], reverse=True)
        return ranked

    async def get_user_summary(self, guild_id: int, user_id: int) -> dict:
        gs = await self.db.get_guild_settings(guild_id)
        tz_name = gs["timezone"]
        reset_hour = int(gs["day_reset_hour"])
        today_obj = get_study_date(tz_name=tz_name, reset_hour=reset_hour)
        today_str = today_obj.isoformat()
        week_start, week_end = get_week_bounds(today_obj)

        totals = await self.db.get_user_focus_totals(guild_id, user_id, today_str, week_start, week_end)
        live = await self.get_live_session_info(guild_id, user_id)
        if live:
            totals["today_focus_secs"] += live["focus_secs"]
            totals["week_focus_secs"] += live["focus_secs"]
            totals["total_focus_secs"] += live["focus_secs"]
            totals["today_break_secs"] += live["break_secs"]
            totals["week_break_secs"] += live["break_secs"]
            totals["total_break_secs"] += live["break_secs"]

        daily_rows = await self.db.get_user_daily_breakdown(guild_id, user_id, week_start, week_end)
        subject_rows = await self.db.get_user_subject_breakdown(guild_id, user_id, week_start, week_end)
        topic_rows = await self.db.get_user_topic_breakdown(guild_id, user_id, week_start, week_end)

        # Merge live subject, topic & today into breakdowns
        if live and live["focus_secs"] > 0:
            found_day = False
            for r in daily_rows:
                if r["study_date"] == today_str:
                    r["focus_secs"] += live["focus_secs"]
                    found_day = True
                    break
            if not found_day:
                daily_rows.append({"study_date": today_str, "focus_secs": live["focus_secs"], "break_secs": live["break_secs"]})

            raw_s = (live.get("subject_tag") or "").strip()
            subj = (normalize_subject(raw_s) or raw_s) if raw_s else "Free / Untagged"
            found_subj = False
            for r in subject_rows:
                if r["subject"] == subj:
                    r["focus_secs"] += live["focus_secs"]
                    found_subj = True
                    break
            if not found_subj:
                subject_rows.append({"subject": subj, "focus_secs": live["focus_secs"]})
            subject_rows.sort(key=lambda r: r["focus_secs"], reverse=True)

            live_topic = (live.get("topic_tag") or "").strip() or None
            found_topic = False
            for r in topic_rows:
                if r["subject"] == subj and r.get("topic") == live_topic:
                    r["focus_secs"] += live["focus_secs"]
                    found_topic = True
                    break
            if not found_topic:
                topic_rows.append({"subject": subj, "topic": live_topic, "focus_secs": live["focus_secs"]})
            topic_rows.sort(key=lambda r: r["focus_secs"], reverse=True)

        return {
            "today_date": today_str,
            "week_start": week_start,
            "week_end": week_end,
            "totals": totals,
            "daily_rows": daily_rows,
            "subject_rows": subject_rows,
            "topic_rows": topic_rows,
            "live": live,
        }
