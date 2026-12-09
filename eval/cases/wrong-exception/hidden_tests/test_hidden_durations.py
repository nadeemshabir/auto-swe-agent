"""Hidden acceptance tests — never shown to the agent."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from durations import load_schedule, parse_duration  # noqa: E402

INVALID = [
    pytest.param("1.5m", id="decimal"),
    pytest.param(" 1.5m ", id="padded-decimal"),   # quoted as passed in, not stripped
    pytest.param("", id="empty"),
    pytest.param("m", id="no-number"),
    pytest.param("5x", id="unknown-unit"),
    pytest.param("90", id="no-unit"),
    pytest.param("soon", id="word"),
]

VALID = [
    pytest.param("90s", 90, id="seconds"),
    pytest.param("15m", 900, id="minutes"),
    pytest.param("2h", 7200, id="hours"),
    pytest.param("1d", 86400, id="days"),
    pytest.param(" 5m ", 300, id="surrounding-whitespace"),
]


@pytest.mark.parametrize("value", INVALID)
def test_invalid_duration_raises_value_error(value):
    with pytest.raises(ValueError) as excinfo:
        parse_duration(value)
    assert f"invalid duration: {value!r}" in str(excinfo.value)


def test_bad_setting_stops_load_schedule():
    with pytest.raises(ValueError) as excinfo:
        load_schedule({"retry_delay": "1.5m"})
    assert "invalid duration: '1.5m'" in str(excinfo.value)


@pytest.mark.parametrize("value, seconds", VALID)
def test_valid_durations_unchanged(value, seconds):
    assert parse_duration(value) == seconds


def test_default_schedule_unchanged():
    assert load_schedule({}) == {"retry_delay": 30, "timeout": 600}
