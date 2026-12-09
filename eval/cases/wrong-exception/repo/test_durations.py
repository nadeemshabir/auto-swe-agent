from durations import load_schedule, parse_duration


def test_units():
    assert parse_duration("90s") == 90
    assert parse_duration("15m") == 900
    assert parse_duration("2h") == 7200


def test_schedule_from_settings():
    schedule = load_schedule({"retry_delay": "45s", "timeout": "1h"})
    assert schedule == {"retry_delay": 45, "timeout": 3600}
