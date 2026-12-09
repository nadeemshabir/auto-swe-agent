"""Hidden acceptance tests — the agent never sees these. They define 'resolved'."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from headers import attachment_filename, parse_header  # noqa: E402


def test_semicolon_inside_quotes_is_part_of_the_value():
    assert parse_header('attachment; filename="Q1; Q2 report.pdf"') == (
        "attachment", {"filename": "Q1; Q2 report.pdf"})


def test_quoted_semicolons_between_other_parameters():
    assert parse_header('form-data; name="notes"; filename="a;b;c.txt"') == (
        "form-data", {"name": "notes", "filename": "a;b;c.txt"})


def test_quoted_text_that_looks_like_a_parameter_stays_in_the_value():
    assert parse_header('form-data; name="notes"; filename="minutes; v=2.txt"') == (
        "form-data", {"name": "notes", "filename": "minutes; v=2.txt"})


def test_attachment_filename_keeps_the_semicolon():
    assert attachment_filename('attachment; filename="Q1; Q2 report.pdf"') == \
        "Q1; Q2 report.pdf"


def test_existing_behaviour_unchanged():
    assert parse_header("Text/HTML; Charset=UTF-8") == ("text/html", {"charset": "UTF-8"})
    assert parse_header("inline") == ("inline", {})
    assert attachment_filename('inline; filename="logo.png"') is None
