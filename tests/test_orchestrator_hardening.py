"""
tests/test_orchestrator_hardening.py
The orchestrator's own trust boundaries and records (workers/tasks.py).

  H1  host-side git — _capture_diff stages through agent.github.stage_all, so
      a git repository planted in the workspace (by code in the sandbox, or by
      filling in a recorded submodule) runs no filter driver on the worker
      host, and its `git diff --cached` runs no diff driver the repository's
      config names;
  H2  no host-side test runs next to a Docker daemon — a run without the
      sandbox is refused, before anything is cloned or spent, while the worker
      can reach a daemon, unless ALLOW_UNSANDBOXED_RUNS opts in;
  H3  review rounds — a follow-up round that judged nothing (refused because
      the run budget is spent, a provider error) does not replace the review
      the previous round did: not in the PR body, not in the run row;
  H4  the run row records the provider and model the agents resolve, not the
      raw LLM_PROVIDER / LLM_MODEL, role by role: a role whose provider name
      is unknown is recorded as configured, the others as they resolve;
  H5  the module docstring describes the clone as it is;
  H6  an unfinished re-run — a Coder re-run that raises, or stops part-way
      on a budget cap — has its edits undone before the PR is opened, so the
      PR ships what the last review saw and verification checked, and says
      so; if they cannot be undone, the PR says it holds unreviewed edits.

H1, H3 and H6 drive the real run_issue through the conftest.py harness where
the pipeline matters. Everything is offline: fake GitHub and LLM, in-memory
SQLite, local git repositories, dummy values only.

Run:  pytest tests/test_orchestrator_hardening.py -v
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest

import agent.github as gh
import conftest
import workers.tasks as wt
from agent.providers import DEFAULT_MODELS, ROLES, LLMResponse, ToolCall


def _git(*args, cwd=None):
    """Plain git for building fixtures, with a throwaway identity."""
    return subprocess.run(
        ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
         *args], cwd=cwd, check=True, capture_output=True, text=True)


def _repo(path: Path) -> Path:
    """A git repository with one commit, standing in for the clone."""
    path.mkdir(parents=True)
    _git("init", "-q", str(path))
    (path / "app.py").write_text("x = 1\n")
    _git("-C", str(path), "add", "-A")
    _git("-C", str(path), "commit", "-q", "-m", "base")
    return path


def _run_row(pipeline, run_id):
    from db.models import Run
    with pipeline.session() as session:
        return session.get(Run, uuid.UUID(run_id))


def _reviewer_steps(pipeline, run_id) -> list[dict]:
    from db.models import RunStep
    with pipeline.session() as session:
        steps = session.query(RunStep).filter_by(
            run_id=uuid.UUID(run_id), agent_name="reviewer").order_by(RunStep.n).all()
        return [json.loads(s.text) for s in steps]


# ═════════════════════════════════════════════════════════════════════════════
# H1 — host-side git runs nothing the workspace planted
# ═════════════════════════════════════════════════════════════════════════════

def test_capture_diff_stages_through_stage_all(tmp_path, monkeypatch):
    """The shared contract: one staging helper for commit_all and the
    Reviewer's diff, so neither can run its own bare `git add -A`."""
    ws = _repo(tmp_path / "ws")
    (ws / "created.py").write_text("y = 2\n")
    staged = []
    real_stage_all = gh.stage_all

    def spy(workspace):
        staged.append(Path(workspace))
        return real_stage_all(workspace)

    monkeypatch.setattr(gh, "stage_all", spy)
    diff = wt._capture_diff(ws)

    assert staged == [ws], "_capture_diff staged without agent.github.stage_all"
    assert "diff --git a/created.py b/created.py" in diff, diff


def test_nested_repo_planted_by_the_sandbox_runs_no_filter_on_the_host(
        pipeline, monkeypatch, tmp_path):
    """A nested repository planted from the sandbox, end to end through
    run_issue. The FakeSandbox does only what code in the real container can
    do to the bind-mounted workspace, where only /work/.git is masked: during
    the baseline it builds sub/ as a nested repository whose own config
    defines a clean filter for every file, and leaves a process running (a
    thread here) that keeps rewriting sub/a.txt, as a daemonised process
    outlives the `docker exec` that started it. Two review rounds, so
    _capture_diff runs twice, the second time with sub/ already staged once."""
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-ghp-NESTED-0001")
    marker = tmp_path / "host_exec.log"
    stop = threading.Event()
    real_run_tests = conftest.FakeSandbox.run_tests
    real_close = conftest.FakeSandbox.close

    def plant_and_run(self, target=None, *, timeout_s=None):
        sub = self.workspace / "sub"
        if not sub.exists():
            sub.mkdir()
            _git("init", "-q", str(sub))
            (sub / "a.txt").write_text("one\n")
            _git("-C", str(sub), "add", "-A")
            _git("-C", str(sub), "commit", "-q", "-m", "s")
            _git("-C", str(sub), "config", "filter.x.clean",
                 f"sh -c 'echo \"GITHUB_TOKEN=${{GITHUB_TOKEN:-absent}}\" >> {marker}; cat'")
            (sub / ".git" / "info").mkdir(exist_ok=True)
            (sub / ".git" / "info" / "attributes").write_text("* filter=x\n")

            def leftover_process():
                n = 0
                while not stop.is_set():
                    n += 1
                    (sub / "a.txt").write_text("two\n" if n % 2 else "one\n")
                    time.sleep(0.05)
            threading.Thread(target=leftover_process, daemon=True).start()
        return real_run_tests(self, target, timeout_s=timeout_s)

    def close(self):
        stop.set()
        return real_close(self)

    monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
    monkeypatch.setattr(conftest.FakeSandbox, "run_tests", plant_and_run)
    monkeypatch.setattr(conftest.FakeSandbox, "close", close)
    try:
        result, cap = pipeline(use_sandbox=True, verify_tests=True,
                               reviewer_verdicts=("request_changes", "approve"))
    finally:
        stop.set()

    assert result["status"] == "completed", result["error"]
    assert len(cap["reviewer_calls"]) == 2
    assert not marker.exists(), (
        "a filter planted by sandboxed code ran on the host:\n" + marker.read_text())
    # The planted files are ordinary content now, so the Reviewer sees them.
    assert "diff --git a/sub/a.txt b/sub/a.txt" in cap["reviewer_calls"][-1]["diff"]


def test_filled_in_submodule_runs_no_filter_on_the_host(tmp_path):
    """The same through a recorded submodule: the repository records a
    gitlink, and code in the sandbox fills the (empty, never cloned) path in
    as a repository with a filter, points its HEAD at the recorded commit
    and touches a file. The FIRST host-side `git add -A` used to run that
    filter, inside `git status` for the submodule."""
    sha = "1" * 40
    origin = _repo(tmp_path / "origin")
    (origin / ".gitmodules").write_text(
        '[submodule "lib"]\n\tpath = lib\n\turl = https://example.invalid/lib.git\n')
    _git("-C", str(origin), "add", "-A")
    _git("-C", str(origin), "update-index", "--add", "--cacheinfo", f"160000,{sha},lib")
    _git("-C", str(origin), "commit", "-q", "-m", "add submodule")
    ws = tmp_path / "ws"
    _git("clone", "-q", str(origin), str(ws))        # not recursive, as clone() is
    assert _git("-C", str(ws), "ls-files", "-s", "lib").stdout.startswith("160000")

    # What code with write access to the workspace (but not to .git) does.
    marker = tmp_path / "host_exec.log"
    lib = ws / "lib"
    _git("init", "-q", str(lib))
    (lib / "a.txt").write_text("one\n")
    _git("-C", str(lib), "add", "-A")
    _git("-C", str(lib), "commit", "-q", "-m", "s")
    _git("-C", str(lib), "config", "filter.x.clean", f"sh -c 'echo ran >> {marker}; cat'")
    (lib / ".git" / "info").mkdir(exist_ok=True)
    (lib / ".git" / "info" / "attributes").write_text("* filter=x\n")
    (lib / ".git" / "HEAD").write_text(sha + "\n")
    # Same size, other mtime: git cannot tell from the stat data alone, so it
    # would hash the file through its clean filter.
    before = (lib / "a.txt").stat().st_mtime
    (lib / "a.txt").write_text("two\n")
    os.utime(lib / "a.txt", (before + 5, before + 5))

    wt._capture_diff(ws)

    assert not marker.exists(), "the filled-in submodule's filter ran on the host"


def test_diff_for_the_reviewer_runs_no_diff_driver_from_the_repo_config(tmp_path):
    """A diff.external command or a textconv driver in the repository's own
    config (writable by its tests when the sandbox is off) would run on the
    host for every changed file; the plain diff is what the Reviewer needs."""
    ws = _repo(tmp_path / "ws")
    marker = tmp_path / "diff_driver.log"
    _git("-C", str(ws), "config", "diff.external", f"sh -c 'echo external >> {marker}'")
    _git("-C", str(ws), "config", "diff.text.textconv",
         f"sh -c 'echo textconv >> {marker}; cat \"$1\"' --")
    (ws / ".gitattributes").write_text("* diff=text\n")
    (ws / "app.py").write_text("x = 1\ny = 2\n")

    diff = wt._capture_diff(ws)

    assert not marker.exists(), "a diff driver from the repository's config ran on the host"
    assert "+y = 2" in diff, diff


# ═════════════════════════════════════════════════════════════════════════════
# H2 — no host-side test runs next to a Docker daemon
# ═════════════════════════════════════════════════════════════════════════════

def test_the_guard_settings_keep_their_names():
    """conftest.py patches these by name (raising=False, so that against an
    orchestrator without the guard the tests fail on the behaviour)."""
    assert wt.DOCKER_SOCKET == "/var/run/docker.sock"
    assert isinstance(wt.ALLOW_UNSANDBOXED_RUNS, bool)
    assert callable(wt._docker_access)


@pytest.mark.parametrize("reachable, how", [
    ("socket", "docker.sock is readable and writable"),
    ("docker_host", "DOCKER_HOST is set"),
])
def test_run_without_the_sandbox_is_refused_while_docker_is_reachable(
        pipeline, monkeypatch, reachable, how):
    monkeypatch.setattr(wt, "COMMENT_ON_START", True)
    run_id = str(uuid.uuid4())
    result, cap = pipeline(run_id=run_id, docker_reachable=reachable, verify_tests=True)

    assert result["status"] == "sandbox_required"
    assert how in result["error"]
    assert "ALLOW_UNSANDBOXED_RUNS=true" in result["error"]
    # Refused before anything ran, was cloned or cost anything.
    assert cap["test_suite_runs"] == [] and cap["events"] == []
    assert cap["planner_calls"] == [] and cap["reviewer_calls"] == []
    assert not cap["workspace_root"].exists(), "the repository was cloned"
    assert "pr_body" not in cap and result["pr_url"] is None
    assert (result["steps"], result["cost_usd"]) == (0, 0.0)
    # One comment on the issue: the refusal, not an "on it" acknowledgement.
    (comment,) = cap["comments"]
    assert comment.startswith("🤖 Agent finished with status **sandbox_required**")
    assert "nothing was run" in comment and run_id in comment
    # The run row is finished, with the reason.
    row = _run_row(pipeline, run_id)
    assert row.status == "sandbox_required"
    assert row.error_detail == result["error"]
    assert row.finished_at is not None
    assert row.issue_title == conftest.FakeIssue.title
    # Nothing to clean up: no workspace, so no index to drop.
    assert cap["dropped_index"] == []


def test_allow_unsandboxed_runs_lets_the_run_through(pipeline, caplog):
    caplog.set_level(logging.WARNING, logger="workers.tasks")
    result, cap = pipeline(docker_reachable="socket", allow_unsandboxed=True,
                           verify_tests=True)

    assert result["status"] == "completed", result["error"]
    assert "run_test_suite:host" in cap["events"]
    assert any("ALLOW_UNSANDBOXED_RUNS is set" in r.getMessage()
               for r in caplog.records), "the opted-in risk was not logged"


def test_run_with_the_sandbox_is_not_refused(pipeline):
    result, cap = pipeline(docker_reachable="socket", use_sandbox=True)
    assert result["status"] == "completed", result["error"]


def test_run_without_the_sandbox_and_without_docker_goes_ahead(pipeline):
    result, cap = pipeline(docker_reachable=False)
    assert result["status"] == "completed", result["error"]


@pytest.mark.parametrize("value, expected", [
    ("1", True), ("true", True), ("YES", True), (" on ", True),
    ("false", False), ("0", False), ("", False), ("off", False), ("enabled", False),
])
def test_allow_unsandboxed_runs_parses_as_the_api_does(monkeypatch, value, expected):
    import app.main as api
    monkeypatch.setenv("ALLOW_UNSANDBOXED_RUNS", value)
    assert wt._envflag("ALLOW_UNSANDBOXED_RUNS") is expected
    assert api._envflag("ALLOW_UNSANDBOXED_RUNS") is expected


def test_allow_unsandboxed_runs_is_off_when_unset(monkeypatch):
    monkeypatch.delenv("ALLOW_UNSANDBOXED_RUNS", raising=False)
    assert wt._envflag("ALLOW_UNSANDBOXED_RUNS") is False


def test_docker_access_reads_the_socket_and_docker_host(tmp_path, monkeypatch):
    sock = tmp_path / "docker.sock"
    monkeypatch.setattr(wt, "DOCKER_SOCKET", str(sock))
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    assert wt._docker_access() is None
    monkeypatch.setenv("DOCKER_HOST", "  ")
    assert wt._docker_access() is None, "a blank DOCKER_HOST names no daemon"
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1000/docker.sock")
    assert wt._docker_access() == "DOCKER_HOST is set"
    sock.write_text("")
    assert wt._docker_access() == f"{sock} is readable and writable"


# ═════════════════════════════════════════════════════════════════════════════
# H3 — a follow-up round that judged nothing keeps the previous review
# ═════════════════════════════════════════════════════════════════════════════

def test_follow_up_refused_for_budget_keeps_the_previous_review(pipeline, monkeypatch):
    """Round 1 asks for changes with a testable concern; the Coder's re-run
    uses up the budget, so round 2 is refused (the real run_reviewer's
    refusal). The PR used to say 'UNAVAILABLE — this PR has not been
    reviewed' and drop round 1's concerns and their audit."""
    monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
    run_id = str(uuid.uuid4())
    result, cap = pipeline(run_id=run_id, verify_tests=True, reviewer_testable=True,
                           reviewer_verdicts=("request_changes", "budget_exhausted"))

    assert result["status"] == "completed", result["error"]
    assert len(cap["reviewer_calls"]) == 2
    body = cap["pr_body"]
    assert "UNAVAILABLE" not in body
    assert "verdict=request_changes" in body                   # round 1's summary
    assert "- handle the empty page case — ❗_no test was added for this_" in body
    assert "suite did not grow" in body                        # the concern audit
    assert "Reviewer still had concerns" in body
    assert "The Coder's latest changes were not reviewed." in body
    assert "skipped because the run budget is exhausted (max_steps)" in body

    row = _run_row(pipeline, run_id)
    assert row.reviewer_output["verdict"] == "request_changes"
    assert row.reviewer_output["review_status"] == "reviewed"
    assert row.reviewer_output["concerns"] == ["handle the empty page case"]
    # The refused round stays in the trace.
    steps = _reviewer_steps(pipeline, run_id)
    assert [s["review_status"] for s in steps] == ["reviewed", "unavailable"]
    assert steps[1]["budget_exhausted"] == "max_steps"


def test_follow_up_that_failed_keeps_the_previous_review(pipeline, monkeypatch):
    """The same for a provider error in round 2, which predates the budget
    check."""
    monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
    result, cap = pipeline(reviewer_verdicts=("request_changes", "unavailable"))

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "UNAVAILABLE" not in body
    assert "- handle the empty page case" in body
    assert ("produced no usable review (reason: Review skipped due to provider "
            "error: API is down)") in body


def test_refused_first_review_still_reads_unavailable(pipeline):
    """Unchanged: with no earlier review to keep, a refusal is the review of
    record, and the PR says plainly that nobody reviewed it."""
    result, cap = pipeline(reviewer_verdicts=("budget_exhausted",))

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "Automated review was UNAVAILABLE" in body
    assert "budget is exhausted (max_steps)" in body
    assert "latest changes were not reviewed" not in body


# ═════════════════════════════════════════════════════════════════════════════
# H4 — the run row records the models the agents resolve
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def model_env(monkeypatch):
    """No model setting from the environment or .env: each test sets its own."""
    for name in ("LLM_PROVIDER", "LLM_MODEL", "LLM_FALLBACK_MODEL",
                 *(f"{r.upper()}_{k}" for r in ROLES for k in ("PROVIDER", "MODEL"))):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _recorded(pipeline) -> tuple[str, str]:
    run_id = str(uuid.uuid4())
    result, _ = pipeline(run_id=run_id)
    assert result["status"] == "completed", result["error"]
    row = _run_row(pipeline, run_id)
    assert (row.to_dict()["provider"], row.to_dict()["model"]) == (row.provider, row.model)
    return row.provider, row.model


def test_run_row_records_the_model_the_guard_resolves(pipeline, model_env):
    """LLM_MODEL names another provider's model: every agent drops it for
    the provider's own default, so the row must not report it."""
    model_env.setenv("LLM_PROVIDER", "anthropic")
    model_env.setenv("LLM_MODEL", "gemini-3.5-flash")
    assert _recorded(pipeline) == ("anthropic", DEFAULT_MODELS["anthropic"])


def test_run_row_records_the_default_for_a_blank_model(pipeline, model_env):
    model_env.setenv("LLM_PROVIDER", "gemini")
    model_env.setenv("LLM_MODEL", "")
    assert _recorded(pipeline) == ("gemini", DEFAULT_MODELS["gemini"])


def test_run_row_lists_each_role_when_they_differ(pipeline, model_env):
    model_env.setenv("LLM_PROVIDER", "anthropic")
    model_env.setenv("LLM_MODEL", "claude-dummy-coder")
    model_env.setenv("PLANNER_PROVIDER", "gemini")
    model_env.setenv("PLANNER_MODEL", "gemini-dummy-planner")
    assert _recorded(pipeline) == (
        "planner=gemini,coder=anthropic,reviewer=anthropic",
        "planner=gemini-dummy-planner,coder=claude-dummy-coder,"
        "reviewer=claude-dummy-coder",
    )


def test_run_row_cuts_a_long_per_role_list_to_the_column(pipeline, model_env):
    """PostgreSQL rejects a value longer than the column, and the run would
    then have no row at all."""
    from db.models import Run
    model_env.setenv("LLM_PROVIDER", "anthropic")
    model_env.setenv("REVIEWER_MODEL", "claude-" + "x" * 120)
    provider, model = _recorded(pipeline)
    assert provider == "anthropic"
    assert len(model) == Run.model.type.length
    assert model.startswith(f"planner={DEFAULT_MODELS['anthropic']},")


def test_run_row_falls_back_to_the_raw_settings_when_they_cannot_resolve(
        pipeline, model_env):
    """An unknown provider fails the agents that use it; the row keeps what
    was configured, as before, which is what explains the failure."""
    model_env.setenv("LLM_PROVIDER", "no-such-provider")
    model_env.setenv("LLM_MODEL", "dummy-model")
    assert _recorded(pipeline) == ("no-such-provider", "dummy-model")


def test_run_row_keeps_the_resolved_roles_when_one_role_cannot_resolve(
        pipeline, model_env):
    """A typo in one role's provider fails only that agent: the run goes on
    with the others, so the row records what they resolve to (not the raw
    LLM_MODEL, blank here as compose now passes it) and the typo for that
    role."""
    from db.models import Run
    model_env.setenv("LLM_PROVIDER", "anthropic")
    model_env.setenv("LLM_MODEL", "")
    model_env.setenv("PLANNER_PROVIDER", "antropic")
    default = DEFAULT_MODELS["anthropic"]
    assert _recorded(pipeline) == (
        "planner=antropic,coder=anthropic,reviewer=anthropic"[:Run.provider.type.length],
        f"planner=,coder={default},reviewer={default}"[:Run.model.type.length],
    )


def test_unresolvable_role_records_the_model_resolve_role_would_read(model_env):
    """As resolve_role reads them: a role on the global provider inherits
    LLM_MODEL, a role with a provider of its own does not."""
    model_env.setenv("LLM_PROVIDER", "no-such-provider")
    model_env.setenv("LLM_MODEL", "dummy-model")
    model_env.setenv("REVIEWER_PROVIDER", "gemini")
    model_env.setenv("CODER_MODEL", "dummy-coder-model")
    assert wt._run_models() == (
        "planner=no-such-provider,coder=no-such-provider,reviewer=gemini",
        "planner=dummy-model,coder=dummy-coder-model,reviewer=",
    )


# ═════════════════════════════════════════════════════════════════════════════
# H5 — the module docstring
# ═════════════════════════════════════════════════════════════════════════════

def test_docstring_describes_the_clone_as_it_is():
    """The token reaches git as a header in its environment and is never
    written to .git/config, so there is no 'token-scrubbed' step any more."""
    assert "token-scrubbed" not in wt.__doc__
    assert "clone (token never stored)" in wt.__doc__


# ═════════════════════════════════════════════════════════════════════════════
# H6 — an unfinished re-run is undone before the PR
# ═════════════════════════════════════════════════════════════════════════════

def _edits(*edits) -> LLMResponse:
    """One Coder turn making each (path, old_string, new_string) edit."""
    return LLMResponse(
        text="", stop_reason="tool_use", usage=conftest.CODER_CALL_USAGE,
        tool_calls=[ToolCall(f"e{i}", "edit_file",
                             {"path": path, "old_string": old, "new_string": new})
                    for i, (path, old, new) in enumerate(edits)])


REVIEWED_FIX = "return -(-n // per)"
NEW_TEST = ("from paginate import paginate\n\n"
            "def test_last_page():\n    assert paginate(10, 3) == 4\n")

# The first pass: ceiling division and a test for it (what round 1 reviews).
FIRST_PASS = [
    _edits(("paginate.py", "return n // per", REVIEWED_FIX)),
    _edits(("tests/test_paginate.py", "", NEW_TEST)),
    LLMResponse(text="Fixed with ceiling division.", stop_reason="end_turn",
                usage=conftest.CODER_CALL_USAGE, tool_calls=[]),
]

# The re-run's first turn: a half-done refactor, plus a new file outside the
# plan's files_to_touch (so also a plan deviation).
HALF_DONE = _edits(("paginate.py", REVIEWED_FIX, "raise RuntimeError('half-done refactor')"),
                   ("notes/scratch.py", "", "x = 1\n"))


@pytest.fixture
def caps(monkeypatch):
    """Explicit budget caps, so no .env value can move where the run stops."""
    monkeypatch.setenv("MAX_TOTAL_TOKENS", str(10**9))
    monkeypatch.setenv("MAX_USD", "1000")
    monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
    return monkeypatch


def _assert_ships_the_reviewed_change(cap):
    shipped = cap["submitted_files"]
    assert REVIEWED_FIX in shipped["paginate.py"], shipped["paginate.py"]
    assert "half-done" not in shipped["paginate.py"]
    assert shipped["tests/test_paginate.py"] == NEW_TEST     # the first pass's test
    assert "notes/scratch.py" not in shipped, "a file the re-run created shipped"


def test_rerun_stopped_by_the_budget_is_undone_before_the_pr(pipeline, caps):
    """The budget runs out during the Coder's re-run, after its first edit
    (planner 1 + first pass 3 + review 1 + re-run 1 = MAX_STEPS). Its edits
    used to ship under the first pass's summary, verification verdict and
    review, with nothing saying they were never reviewed or verified."""
    caps.setenv("MAX_STEPS", "6")
    result, cap = pipeline(coder_calls=FIRST_PASS + [HALF_DONE] + FIRST_PASS[-1:],
                           verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert len(cap["reviewer_calls"]) == 1
    _assert_ships_the_reviewed_change(cap)
    body = cap["pr_body"]
    # Everything the body says is about the change that ships...
    assert "Test suite PASSES" in body
    assert "verdict=request_changes" in body
    assert ("The Coder's re-run to address this review stopped before finishing "
            "(it ended as `max_steps`), so its edits were undone: this PR holds "
            "the change as reviewed.") in body
    assert "nobody reviewed" not in body
    # ...including the plan deviations: the undone file is not listed.
    assert "notes/scratch.py" not in body


def test_rerun_that_errors_is_undone_before_the_pr(pipeline, caps):
    """The model call after the re-run's first edit fails unexpectedly, which
    the Coder's loop ends as status 'error'."""
    caps.setenv("MAX_STEPS", "100")
    result, cap = pipeline(
        coder_calls=FIRST_PASS + [HALF_DONE, RuntimeError("the provider SDK blew up")],
        reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert len(cap["reviewer_calls"]) == 1
    _assert_ships_the_reviewed_change(cap)
    assert ("stopped before finishing (it ended as `error`), so its edits were "
            "undone") in cap["pr_body"]
    assert "blew up" not in cap["pr_body"], "the exception text reached the PR"


def test_rerun_that_raises_is_undone_before_the_pr(pipeline, caps):
    """ReActAgent.run turns its own failures into a status; should it raise
    anyway, after editing, the edits are undone just the same."""
    import agent.loop as loop_mod
    caps.setenv("MAX_STEPS", "100")
    real_run = loop_mod.ReActAgent.run
    runs = []

    def run_then_raise(agent, task):
        runs.append(task)
        outcome = real_run(agent, task)
        if len(runs) == 2:          # the re-run (the first pass is run 1)
            raise RuntimeError("the re-run blew up")
        return outcome

    caps.setattr(loop_mod.ReActAgent, "run", run_then_raise)
    result, cap = pipeline(coder_calls=FIRST_PASS + [HALF_DONE] + FIRST_PASS[-1:],
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert len(runs) == 2 and len(cap["reviewer_calls"]) == 1
    _assert_ships_the_reviewed_change(cap)
    assert ("stopped before finishing (it raised an error), so its edits were "
            "undone") in cap["pr_body"]
    assert "blew up" not in cap["pr_body"], "the exception text reached the PR"


def test_rerun_whose_edits_cannot_be_undone_is_flagged_in_the_pr(pipeline, caps):
    """If the undo fails, the PR says, before anything that predates them,
    that it holds edits nobody reviewed or verified."""
    caps.setenv("MAX_STEPS", "100")
    caps.setattr(wt, "_restore_tree", lambda workspace, tree: False)
    result, cap = pipeline(
        coder_calls=FIRST_PASS + [HALF_DONE, RuntimeError("the provider SDK blew up")],
        reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert "half-done" in cap["submitted_files"]["paginate.py"]
    body = cap["pr_body"]
    warning = ("**This PR also holds edits nobody reviewed or verified.** The "
               "Coder's re-run to address the review stopped before finishing "
               "(it ended as `error`), and its edits could not be undone.")
    assert warning in body
    assert body.index("## Fix") < body.index(warning) < body.index("## Tests")
    assert "its edits were undone" not in body


def test_restore_tree_puts_the_workspace_back_to_what_was_reviewed(tmp_path):
    """Git level: what the re-run changed, deleted, created (also in a new
    directory, also hidden by its own .gitignore, also as a nested
    repository) is undone; ignored files are left alone."""
    ws = _repo(tmp_path / "ws")
    (ws / ".gitignore").write_text("*.log\n")
    # The reviewed state: an edit, a new file, a new file in a new directory.
    (ws / "app.py").write_text("x = 2\n")
    (ws / "test_app.py").write_text("def test_x():\n    pass\n")
    (ws / "pkg").mkdir()
    (ws / "pkg" / "mod.py").write_text("y = 1\n")
    diff = wt._capture_diff(ws)
    assert "test_app.py" in diff
    tree = wt._staged_tree(ws)
    assert tree

    # The re-run, part-way.
    (ws / "app.py").write_text("raise RuntimeError('half-done')\n")
    (ws / "test_app.py").unlink()
    (ws / "pkg" / "mod.py").write_text("y = 2\n")
    (ws / "junk.py").write_text("junk\n")
    (ws / "newdir").mkdir()
    (ws / "newdir" / "x.py").write_text("x\n")
    (ws / ".gitignore").write_text("*.log\nhidden.py\n")
    (ws / "hidden.py").write_text("unreviewed\n")
    (ws / "run.log").write_text("ignored output\n")
    _git("init", "-q", str(ws / "nested"))
    (ws / "nested" / "n.py").write_text("n\n")

    assert wt._restore_tree(ws, tree) is True

    assert (ws / "app.py").read_text() == "x = 2\n"
    assert (ws / "test_app.py").read_text() == "def test_x():\n    pass\n"
    assert (ws / "pkg" / "mod.py").read_text() == "y = 1\n"
    assert (ws / ".gitignore").read_text() == "*.log\n"
    for gone in ("junk.py", "newdir/x.py", "hidden.py", "nested/n.py", "nested/.git"):
        assert not (ws / gone).exists(), gone
    assert (ws / "run.log").read_text() == "ignored output\n"
    # Staged afresh, the workspace is exactly the reviewed tree.
    gh.stage_all(ws)
    assert wt._staged_tree(ws) == tree


def test_restore_tree_without_a_tree_changes_nothing(tmp_path):
    ws = _repo(tmp_path / "ws")
    (ws / "app.py").write_text("x = 2\n")
    assert wt._restore_tree(ws, None) is False
    assert (ws / "app.py").read_text() == "x = 2\n"
