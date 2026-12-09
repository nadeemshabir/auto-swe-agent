from datetime import date

from todo.agenda import agenda
from todo.model import Task, parse_line


def test_soonest_first():
    tasks = [Task("Renew passport", date(2026, 3, 9)), Task("Pay rent", date(2026, 3, 1))]
    assert [task.title for task in agenda(tasks)] == ["Pay rent", "Renew passport"]


def test_done_tasks_are_hidden():
    tasks = [Task("File taxes", date(2026, 3, 1), done=True), Task("Pay rent", date(2026, 3, 2))]
    assert [task.title for task in agenda(tasks)] == ["Pay rent"]


def test_parse_line():
    assert parse_line("[x] 2026-03-01 File taxes") == Task("File taxes", date(2026, 3, 1), True)
    assert parse_line("2026-03-05 Pay rent") == Task("Pay rent", date(2026, 3, 5), False)
    assert parse_line("Call the plumber") == Task("Call the plumber", None, False)
