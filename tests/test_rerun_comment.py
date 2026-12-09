"""
tests/test_rerun_comment.py
A re-run that adopts the PR an earlier run opened says "updated" on the issue.

On a re-run for the same issue, submit_changes() pushes over the agent's
branch, finds the PR the earlier run opened (`created=False`) and rewrites its
title and body. The orchestrator ignored `created` and announced that PR as
"Pull request opened", a second time on the same issue.

These tests drive the real run_issue through the conftest.py harness.

Run:  pytest tests/test_rerun_comment.py -v
"""

from __future__ import annotations


def _result_comments(cap) -> list[str]:
    """The run's closing comments on the issue (the acknowledgement and the
    plan come before them)."""
    return [c for c in cap["comments"] if c.startswith("🤖")]


def test_first_run_announces_the_pr_as_opened(pipeline):
    result, cap = pipeline()

    assert result["status"] == "completed", result["error"]
    assert result["pr_created"] is True
    (comment,) = _result_comments(cap)
    assert comment.startswith(f"🤖 Pull request opened: {pipeline.PR_URL}\n")


def test_rerun_that_adopts_the_existing_pr_announces_an_update(pipeline):
    result, cap = pipeline(pr_created=False)

    assert result["status"] == "completed", result["error"]
    assert result["pr_url"] == pipeline.PR_URL
    (comment,) = _result_comments(cap)
    assert comment.startswith(f"🤖 Pull request updated: {pipeline.PR_URL}\n")
    assert not any("Pull request opened" in c for c in cap["comments"])
    assert result["pr_created"] is False
