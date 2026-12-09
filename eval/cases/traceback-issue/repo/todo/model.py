"""Tasks and the one-task-per-line file format."""
from dataclasses import dataclass
from datetime import date


@dataclass
class Task:
    title: str
    due: date | None = None
    done: bool = False


def parse_line(line):
    """Parse '[x] 2026-03-01 File taxes'; the '[x] ' and the date are optional."""
    done = line.startswith("[x] ")
    if done:
        line = line[4:]
    first, _, rest = line.partition(" ")
    try:
        return Task(rest, date.fromisoformat(first), done)
    except ValueError:
        return Task(line, None, done)
