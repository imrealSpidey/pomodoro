from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from services.duration_parser import (
    format_hhmm_12h,
    format_minutes,
    parse_clock_time,
    parse_duration_minutes,
    parse_mcq_score,
    parse_optional_notes_input,
    parse_reminder_datetime,
)


def test_parse_duration_minutes():
    assert parse_duration_minutes("2h 30m") == 150
    assert parse_duration_minutes("2hr 15min") == 135
    assert parse_duration_minutes("1.5h") == 90
    assert parse_duration_minutes("90m") == 90
    assert parse_duration_minutes("45") == 45
    assert parse_duration_minutes("2:30") == 150

    with pytest.raises(ValueError):
        parse_duration_minutes("")
    with pytest.raises(ValueError):
        parse_duration_minutes("2:75")
    with pytest.raises(ValueError):
        parse_duration_minutes("abc")


def test_parse_clock_time():
    assert (parse_clock_time("6:00 AM").hour, parse_clock_time("6:00 AM").minute) == (6, 0)
    assert (parse_clock_time("9:30 pm").hour, parse_clock_time("9:30 pm").minute) == (21, 30)
    assert (parse_clock_time("12:00 am").hour, parse_clock_time("12:00 am").minute) == (0, 0)
    assert (parse_clock_time("21:45").hour, parse_clock_time("21:45").minute) == (21, 45)
    assert (parse_clock_time("7am").hour, parse_clock_time("7am").minute) == (7, 0)

    with pytest.raises(ValueError):
        parse_clock_time("13:00 pm")


def test_parse_mcq_score():
    assert parse_mcq_score("68", 90) == (90, 68, 75.6)
    assert parse_mcq_score("75%", 100) == (100, 75, 75.0)
    assert parse_mcq_score("68/90", 50) == (90, 68, 75.6)

    with pytest.raises(ValueError):
        parse_mcq_score("95", 90)
    with pytest.raises(ValueError):
        parse_mcq_score("110%", 90)


def test_formatting():
    assert format_minutes(150) == "2h 30m"
    assert format_minutes(60) == "1h"
    assert format_minutes(45) == "45m"
    assert format_hhmm_12h("06:00") == "6:00 AM"
    assert format_hhmm_12h("22:15") == "10:15 PM"


def test_optional_notes_and_reminder_parsers():
    assert parse_optional_notes_input("", 120) == (0.0, 0)
    assert parse_optional_notes_input("0", 120) == (0.0, 0)
    assert parse_optional_notes_input("50%", 120) == (0.5, 60)
    assert parse_optional_notes_input("30m", 120) == (0.25, 30)

    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 21, 14, 0, tzinfo=ist)
    assert parse_reminder_datetime("", now) is None
    assert parse_reminder_datetime("off", now) is None
    rel = parse_reminder_datetime("+30m", now)
    assert rel is not None and rel.hour == 14 and rel.minute == 30
    clk = parse_reminder_datetime("7:30 PM", now)
    assert clk is not None and clk.hour == 19 and clk.minute == 30

