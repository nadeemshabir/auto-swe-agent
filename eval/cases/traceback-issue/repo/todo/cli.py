"""Print the agenda for a task file:  python -m todo.cli TASKFILE"""
import sys

from todo.agenda import agenda
from todo.model import parse_line


def main(argv):
    with open(argv[0], encoding="utf-8") as fh:
        tasks = [parse_line(line.strip()) for line in fh if line.strip()]
    for task in agenda(tasks):
        when = task.due.isoformat() if task.due else "(no date)"
        print(f"{when}  {task.title}")


if __name__ == "__main__":
    main(sys.argv[1:])
