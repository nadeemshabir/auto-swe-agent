"""The agenda: what is left to do, soonest first."""


def agenda(tasks):
    """Open tasks, ordered by due date; tasks without one come last."""
    pending = [task for task in tasks if not task.done]
    dated = [task for task in pending if task.due is not None]
    undated = [task for task in pending if task.due is None]
    return sorted(dated, key=lambda task: task.due) + undated
