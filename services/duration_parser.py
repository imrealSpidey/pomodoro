from __future__ import annotations

import re
from datetime import datetime, time, timedelta

_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|h|minutes?|mins?|m)\b",
    re.IGNORECASE,
)


def parse_duration_minutes(raw: str) -> int:
    """
    Parse user-friendly duration strings into positive integer minutes.

    Supported formats:
      - '2h 30m', '2hr 30min', '2 hours'
      - '1.5h', '2.5 hours'
      - '90m', '150 mins', '90' (plain integer treated as minutes)
      - '2:30' (H:MM)
    """
    text = raw.strip()
    if not text:
        raise ValueError("Please enter a duration (for example: `2h 30m`, `90m`, or `1.5h`).")

    # H:MM format
    if ":" in text and re.fullmatch(r"\d{1,2}:\d{1,2}", text):
        h_str, m_str = text.split(":", 1)
        hours, mins = int(h_str), int(m_str)
        if mins >= 60:
            raise ValueError("Minutes in `H:MM` format must be less than 60 (for example: `2:30`).")
        total = hours * 60 + mins
        if total <= 0:
            raise ValueError("Duration must be greater than 0 minutes.")
        return total

    # Plain integer -> minutes
    if re.fullmatch(r"\d+", text):
        total = int(text)
        if total <= 0:
            raise ValueError("Duration must be greater than 0 minutes.")
        return total

    # Tokenized e.g. "2h 30m", "1.5h", "45 mins"
    matches = list(_DURATION_TOKEN_RE.finditer(text))
    if matches:
        remainder = _DURATION_TOKEN_RE.sub("", text).replace(",", "").strip()
        if remainder:
            raise ValueError(
                f"Couldn't understand `{text}`. Try formats like `2h 30m`, `150m`, `1.5h`, or `2:30`."
            )
        total_mins = 0.0
        for m in matches:
            val = float(m.group(1))
            unit = m.group(2).lower()
            if unit.startswith("h"):
                total_mins += val * 60.0
            else:
                total_mins += val
        rounded = int(round(total_mins))
        if rounded <= 0:
            raise ValueError("Duration must be greater than 0 minutes.")
        return rounded

    raise ValueError(
        f"Couldn't understand `{text}`. Try formats like `2h 30m`, `90m`, `1.5h`, or `2:30`."
    )


def parse_clock_time(raw: str) -> time:
    """
    Parse clock times like '6:00 AM', '06:00', '9:30 pm', '21:45', '6am', '10 pm'.
    """
    text = raw.strip().lower()
    if not text:
        raise ValueError("Please enter a time such as `6:30 AM`, `9:00 PM`, or `21:00`.")

    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text)
    if not m:
        raise ValueError(
            f"Couldn't understand `{raw}`. Use formats like `6:30 AM`, `10:00 PM`, or `21:30`."
        )

    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = m.group(3)

    if minute < 0 or minute > 59:
        raise ValueError("Minutes must be between 00 and 59.")

    if ampm is not None:
        if hour < 1 or hour > 12:
            raise ValueError("12-hour clock hour must be between 1 and 12.")
        if ampm == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    else:
        if hour < 0 or hour > 23:
            raise ValueError("24-hour clock hour must be between 0 and 23.")

    return time(hour=hour, minute=minute)


def parse_reminder_datetime(
    raw: str,
    now_local: datetime,
    target_date_local: datetime | None = None,
) -> datetime | None:
    """
    Parse an optional task reminder input ('7:30 PM', '19:30', '+30m', 'in 1h')
    into a timezone-aware local datetime. Returns None if blank or 'none'/'off'.
    """
    text = raw.strip().lower()
    if not text or text in ("none", "no", "off", "clear", "0"):
        return None

    if text.startswith("+") or text.startswith("in "):
        dur_str = text[1:].strip() if text.startswith("+") else text[3:].strip()
        mins = parse_duration_minutes(dur_str)
        base = now_local
        return base + timedelta(minutes=mins)

    parsed_t = parse_clock_time(text)
    ref_day = target_date_local or now_local
    candidate = ref_day.replace(hour=parsed_t.hour, minute=parsed_t.minute, second=0, microsecond=0)
    if target_date_local is None and candidate <= now_local - timedelta(minutes=5):
        # If clock time already passed today (e.g. it's 10 PM and they typed 12:30 AM), assume next calendar day
        if candidate + timedelta(days=1) - now_local <= timedelta(hours=18):
            candidate += timedelta(days=1)
    return candidate


def parse_optional_notes_input(raw: str, raw_video_mins: int) -> tuple[float, int]:
    """
    Parse optional video notes reading input:
      - blank / '0' / '0m' / '0%' / 'none' -> (0.0, 0)
      - '50%' -> (0.5, round(raw_video_mins * 0.5))
      - '30m' / '45' / '1h' -> (ratio, exact_mins)
    """
    text = raw.strip().lower()
    if not text or text in ("0", "0m", "0%", "none", "no", "off"):
        return 0.0, 0

    if text.endswith("%"):
        num_str = text[:-1].strip()
        try:
            pct = float(num_str)
        except ValueError as exc:
            raise ValueError("Percentage for notes should look like `25%`, `50%`, or `0`.") from exc
        if pct < 0.0 or pct > 300.0:
            raise ValueError("Notes percentage must be between `0%` and `300%`.")
        ratio = round(pct / 100.0, 3)
        mins = int(round(max(1, raw_video_mins) * ratio))
        return ratio, mins

    mins = parse_duration_minutes(text)
    ratio = round(mins / max(1, raw_video_mins), 3)
    return ratio, mins


def parse_mcq_score(raw_score: str, attempted: int) -> tuple[int, int, float]:
    """
    Parse an MCQ result input ('68', '75%', '75.5 %', or '68/90').
    Returns (attempted, correct_answers, accuracy_pct).
    """
    if attempted <= 0:
        raise ValueError("Questions attempted must be at least 1.")

    text = raw_score.strip()
    if not text:
        raise ValueError("Please enter your score (e.g., `68`, `75%`, or `68/90`).")

    if "/" in text:
        m = re.fullmatch(r"(\d+)\s*/\s*(\d+)", text)
        if not m:
            raise ValueError("Fraction format should look like `68/90`.")
        correct = int(m.group(1))
        total = int(m.group(2))
        if total <= 0:
            raise ValueError("Total questions must be at least 1.")
        if correct < 0 or correct > total:
            raise ValueError(f"Correct answers ({correct}) cannot exceed total questions ({total}).")
        return total, correct, round((correct / total) * 100.0, 1)

    if text.endswith("%"):
        num_str = text[:-1].strip()
        try:
            pct = float(num_str)
        except ValueError as exc:
            raise ValueError("Percentage should look like `75%` or `72.5%`.") from exc
        if pct < 0.0 or pct > 100.0:
            raise ValueError("Percentage must be between `0%` and `100%`.")
        correct = int(round(attempted * (pct / 100.0)))
        correct = max(0, min(attempted, correct))
        return attempted, correct, round(pct, 1)

    if re.fullmatch(r"\d+", text):
        correct = int(text)
        if correct < 0 or correct > attempted:
            raise ValueError(f"Correct answers ({correct}) cannot exceed attempted questions ({attempted}).")
        return attempted, correct, round((correct / attempted) * 100.0, 1)

    raise ValueError("Enter correct answers (like `68`), a percentage (like `75%`), or `68/90`.")


def format_minutes(mins: int) -> str:
    mins = max(0, int(mins))
    h, m = divmod(mins, 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


def format_seconds(secs: int) -> str:
    total_mins = max(0, int(round(secs / 60))) if secs >= 60 else 0
    if secs > 0 and total_mins == 0:
        return f"{int(secs)}s"
    return format_minutes(total_mins)


def format_hhmm_12h(hhmm: str) -> str:
    hour_s, min_s = hhmm.split(":", 1)
    hour, minute = int(hour_s), int(min_s)
    suffix = "AM" if hour < 12 else "PM"
    disp_h = hour % 12 or 12
    return f"{disp_h}:{minute:02d} {suffix}"
