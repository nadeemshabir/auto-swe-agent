"""The agenda: what is left to do, soonest first."""


def agenda(tasks):
    """Open tasks, ordered by due date."""
    pending = [task for task in tasks if not task.done]
    return sorted(pending, key=lambda task: task.due)
