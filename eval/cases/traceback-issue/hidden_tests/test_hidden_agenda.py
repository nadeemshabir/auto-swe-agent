"""Hidden acceptance tests — never shown to the agent."""
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from todo.agenda import agenda  # noqa: E402
from todo.cli import main  # noqa: E402
from todo.model import Task  # noqa: E402

TASKS_FROM_THE_ISSUE = (
    "2026-03-05 Pay rent\n"
    "Call the plumber\n"
    "[x] 2026-03-01 File taxes\n"
    "2026-03-02 Renew passport\n"
    "Buy stamps\n"
)


def _titles(tasks):
    return [task.title for task in tasks]


def test_cli_prints_the_expected_agenda(tmp_path, capsys):
    task_file = tmp_path / "tasks.txt"
    task_file.write_text(TASKS_FROM_THE_ISSUE, encoding="utf-8")
    main([str(task_file)])
    assert capsys.readouterr().out == (
        "2026-03-02  Renew passport\n"
        "2026-03-05  Pay rent\n"
        "(no date)  Call the plumber\n"
        "(no date)  Buy stamps\n"
    )


def test_undated_tasks_follow_dated_ones_in_file_order():
    tasks = [
        Task("c"),
        Task("x", date(2026, 4, 1)),
        Task("a"),
        Task("y", date(2026, 1, 15)),
        Task("b"),
        Task("z", date(2099, 1, 1)),
    ]
    assert _titles(agenda(tasks)) == ["y", "x", "z", "c", "a", "b"]


def test_only_undated_tasks_keep_file_order():
    tasks = [Task("Water plants"), Task("Call mom"), Task("Back up laptop")]
    assert _titles(agenda(tasks)) == ["Water plants", "Call mom", "Back up laptop"]


def test_done_tasks_stay_hidden_with_or_without_a_date():
    tasks = [
        Task("done, dated", date(2026, 3, 1), done=True),
        Task("done, undated", done=True),
        Task("open, undated"),
        Task("open, dated", date(2026, 3, 3)),
    ]
    assert _titles(agenda(tasks)) == ["open, dated", "open, undated"]


def test_dated_tasks_still_soonest_first():
    tasks = [
        Task("later", date(2026, 5, 2)),
        Task("soonest", date(2026, 4, 30)),
        Task("sooner", date(2026, 5, 1)),
    ]
    assert _titles(agenda(tasks)) == ["soonest", "sooner", "later"]
