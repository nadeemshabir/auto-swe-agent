"""
tests/test_sandbox_baseline.py
With the sandbox on, no repository code runs in the worker.

The orchestrator's baseline test run used to happen before the sandbox existed,
so with use_sandbox=True the repo's default-branch test code (conftest.py,
plugins, a committed .venv/bin/python) still executed once per run in the
worker, with its network and its user's access to the worker's secrets. It
even ran on runs that then ended as sandbox_error. And because the
verification runs did happen in the sandbox, the verdict compared two
different environments, so a dependency missing from the sandbox image read
as a REGRESSION caused by the change.

These tests drive the real run_issue through the conftest.py harness. Its
FakeSandbox executes nothing, so a conftest.py tripwire in the target repo
proves whether any repo code ran on the host.

Run:  pytest tests/test_sandbox_baseline.py -v
"""

from __future__ import annotations

import uuid

import pytest


def _tripwire(tmp_path):
    """A conftest.py that logs, outside the workspace, each time it executes.

    pytest imports it before collecting anything, so the log exists if and
    only if the repo's code ran somewhere other than the (fake) sandbox. It
    also records whether GITHUB_TOKEN was in its environment.
    """
    log_path = tmp_path / "repo-code-ran-on-the-host.log"
    conftest = (
        "import os\n"
        f"with open({str(log_path)!r}, 'a') as f:\n"
        "    f.write('saw-token\\n' if 'GITHUB_TOKEN' in os.environ else 'ran\\n')\n"
    )
    return log_path, {"conftest.py": conftest}


def _run_row(pipeline, run_id):
    from db.models import Run
    with pipeline.session() as session:
        return session.get(Run, uuid.UUID(run_id))


# ── sandbox on: the baseline runs in the sandbox ─────────────────────────────

def test_sandbox_on_baseline_runs_in_the_sandbox_not_on_the_host(pipeline, tmp_path):
    host_log, files = _tripwire(tmp_path)
    result, cap = pipeline(verify_tests=True, use_sandbox=True, origin_files=files)

    assert result["status"] == "completed", result["error"]
    runs = cap["test_suite_runs"]
    assert len(runs) == 2, "expected a baseline and one verification run"
    assert all(r["sandbox"] is not None for r in runs), \
        "run_test_suite was called without the sandbox: a host-side test run"
    (sb,) = cap["sandboxes"]
    assert all(r["sandbox"] is sb for r in runs), \
        "baseline and verification must share one sandbox environment"

    ev = cap["events"]
    assert "run_test_suite:host" not in ev
    # sandbox up -> baseline inside it -> only then the Planner
    assert ev.index("sandbox_start") < ev.index("run_test_suite:sandbox") \
        < ev.index("planner")
    # baseline + the scripted Coder's run_tests + verification, all sandboxed
    assert ev.count("sandbox_run_tests") == 3
    assert ev[-1] == "sandbox_close" and sb.closed

    assert not host_log.exists(), \
        "the repository's conftest.py executed on the worker host"


def test_sandbox_on_without_verification_still_runs_nothing_on_the_host(pipeline, tmp_path):
    """VERIFY_TESTS off: no orchestrator runs, and the Coder's run_tests is
    still sandboxed."""
    host_log, files = _tripwire(tmp_path)
    result, cap = pipeline(use_sandbox=True, origin_files=files)

    assert result["status"] == "completed", result["error"]
    assert cap["test_suite_runs"] == []
    (sb,) = cap["sandboxes"]
    assert sb.test_runs == [None], "the Coder's run_tests did not reach the sandbox"
    assert sb.closed
    assert not host_log.exists()


# ── sandbox on but unavailable: stop before any repo code runs ───────────────

@pytest.mark.parametrize("kwargs,error", [
    ({"docker_up": False}, "Docker daemon is not reachable"),
    ({"sandbox_start_error": "No such image: auto-swe-sandbox:latest"},
     "sandbox start failed: No such image: auto-swe-sandbox:latest"),
], ids=["docker-unreachable", "start-fails"])
def test_sandbox_that_cannot_start_ends_the_run_before_any_test_run(
        pipeline, tmp_path, kwargs, error):
    host_log, files = _tripwire(tmp_path)
    result, cap = pipeline(verify_tests=True, use_sandbox=True,
                           origin_files=files, **kwargs)

    assert result["status"] == "sandbox_error"
    assert result["error"] == error
    assert cap["test_suite_runs"] == [], "a test run happened before the failure"
    assert not host_log.exists(), \
        "the repository's conftest.py executed although the sandbox never started"
    assert cap["planner_calls"] == [], "the Planner ran (and spent budget) first"
    assert "pr_body" not in cap

    # The finally block still cleans up: sandbox closed, workspace gone,
    # run row finalised.
    assert all(sb.closed for sb in cap["sandboxes"])
    assert list(cap["workspace_root"].iterdir()) == []
    row = _run_row(pipeline, result["run_id"])
    assert row.status == "sandbox_error"
    assert row.error_detail == error
    assert row.finished_at is not None


# ── sandbox off: unchanged, host-side with the scrubbed environment ──────────

def test_sandbox_off_baseline_still_runs_host_side(pipeline, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-ghp-not-a-real-token")
    host_log, files = _tripwire(tmp_path)
    result, cap = pipeline(verify_tests=True, origin_files=files)

    assert result["status"] == "completed", result["error"]
    assert cap["sandboxes"] == []
    runs = cap["test_suite_runs"]
    assert len(runs) == 2 and all(r["sandbox"] is None for r in runs)
    ev = cap["events"]
    assert ev.index("run_test_suite:host") < ev.index("planner"), \
        "the baseline must still run before the Planner"
    # Host-side, as before, and still with the scrubbed environment.
    lines = host_log.read_text().split()
    assert lines and set(lines) == {"ran"}, lines


# ── one environment for baseline and verification ────────────────────────────

SANDBOX_MISSING_DEPENDENCY = (
    "exit code: 2\n"
    "ImportError while loading conftest '/work/tests/conftest.py'.\n"
    "E   ModuleNotFoundError: No module named 'requests'\n"
    "1 error in 0.05s\n"
)


def test_sandbox_image_gap_is_not_reported_as_a_regression(pipeline):
    """The repo's suite is green with the worker's packages, but the sandbox
    image lacks a dependency. The Coder's change has nothing to do with it,
    so the PR must not blame the change."""
    files = {"tests/test_ok.py": "def test_ok():\n    assert True\n"}
    result, cap = pipeline(verify_tests=True, use_sandbox=True,
                           origin_files=files,
                           sandbox_output=SANDBOX_MISSING_DEPENDENCY)

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "REGRESSION" not in body, \
        "a gap in the sandbox image was reported as a regression"
    assert "already failed before this change" in body

    evidence = _run_row(pipeline, result["run_id"]).test_evidence["verification"]
    assert evidence["verdict"] == "failed_preexisting"
    assert evidence["baseline_exit"] == 2 and evidence["exit_code"] == 2


def test_harness_keeps_each_runs_record_separate(pipeline):
    """Harness check: a second pipeline() in the same test must not keep
    adding to the first run's record."""
    _, first = pipeline(verify_tests=True, use_sandbox=True)
    recorded = len(first["test_suite_runs"])
    _, second = pipeline(verify_tests=True, use_sandbox=True)
    assert len(first["test_suite_runs"]) == recorded == len(second["test_suite_runs"])


# ── a sandbox timeout is no result, not a red suite ──────────────────────────

SANDBOX_TIMEOUT = "TIMED OUT — exit code: 137\n"


def test_sandbox_timeout_is_no_baseline_not_a_preexisting_failure(pipeline):
    """The sandbox reports a run its time limit killed as 'TIMED OUT' with
    exit 137 (or 124); one killed sooner, out of memory say, keeps a plain
    137 (tests/test_exec_boundary.py). A baseline that never finished says
    nothing about the suite, so a failing verification must not be called
    pre-existing: run_test_suite reads a sandbox timeout as -1, as it does a
    host-side one."""
    result, cap = pipeline(verify_tests=True, use_sandbox=True,
                           sandbox_output=SANDBOX_TIMEOUT)

    assert result["status"] == "completed", result["error"]
    assert "pre-existing" not in cap["pr_body"]
    evidence = _run_row(pipeline, result["run_id"]).test_evidence["verification"]
    assert evidence["baseline_exit"] == -1
    assert evidence["verdict"] == "error"


def test_baseline_timeout_then_red_verification_is_not_called_preexisting(
        pipeline, monkeypatch):
    """The baseline times out in the sandbox, verification then fails for
    real. With no baseline to compare against, the PR must say so, not blame
    the failures on the code before the change."""
    import conftest

    outputs = iter([SANDBOX_TIMEOUT,                   # baseline
                    "exit code: 1\n1 failed\n",        # the Coder's run_tests
                    "exit code: 1\n1 failed\n"])       # verification
    real_run_tests = conftest.FakeSandbox.run_tests

    def scripted(self, target=None, *, timeout_s=None):
        real_run_tests(self, target, timeout_s=timeout_s)   # keep its event log
        return next(outputs)

    monkeypatch.setattr(conftest.FakeSandbox, "run_tests", scripted)
    result, cap = pipeline(verify_tests=True, use_sandbox=True)

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "pre-existing" not in body
    assert "no baseline available to compare" in body
    evidence = _run_row(pipeline, result["run_id"]).test_evidence["verification"]
    assert (evidence["baseline_exit"], evidence["exit_code"]) == (-1, 1)
    assert evidence["verdict"] == "failed"
