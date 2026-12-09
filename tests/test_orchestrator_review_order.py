"""
tests/test_orchestrator_review_order.py
What the Reviewer is shown is what gets committed (workers/tasks.py).

  R1  review order — each round's diff is taken after that round's
      verification run, so whatever the run changes in the workspace (the
      repository's tests run there, and any the Coder wrote) is in the diff
      the Reviewer judges, not committed unseen under its approval;
  R2  a sandbox that may still be running — before host-side git stages the
      workspace (each diff for the Reviewer, undoing an unfinished re-run,
      the commit) the sandbox is frozen; if it cannot be frozen or stopped,
      the run ends as sandbox_error with nothing staged, committed or pushed;
  R3  changes after the last diff — the workspace is compared, just before
      the commit, with the tree the last diff came from, and the PR names any
      file that differs (with the sandbox off, a process a test left behind
      can still write there);
  R4  the allowlist — the worker itself refuses a repository outside
      AGENT_REPO_ALLOWLIST, as app/main.py does, since a task can reach the
      queue without the API;
  R5  the Reviewer's prompt says when the diff, the prior diff or the test
      output was cut to fit;
  R6  the run row's status list documents every status run_issue records;
  R7  the workspace's own repository — with the sandbox off, a test can add
      a replace ref that makes one tree read as another, which the
      Reviewer's diff (and every comparison with a reviewed tree) ignores,
      or commit to the branch the push sends, outside that diff; the PR
      then names every file such commits changed.

Everything is offline: fake GitHub, LLM and sandbox, in-memory SQLite, local
git repositories, dummy values only.

Run:  pytest tests/test_orchestrator_review_order.py -v
"""

from __future__ import annotations

import inspect
import logging
import re
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

import agent.github as gh
import agent.loop as loop_mod
import agent.reviewer as reviewer_mod
import conftest
import workers.tasks as wt
from agent.providers import LLMResponse, ToolCall
from agent.sandbox import SandboxError
from agent.schemas import PlannerOutput, ReviewerOutput

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    """Two review rounds and explicit budget caps, so no value from the
    environment or .env changes how far a run gets."""
    monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
    monkeypatch.setenv("MAX_STEPS", "100")
    monkeypatch.setenv("MAX_TOTAL_TOKENS", str(10**9))
    monkeypatch.setenv("MAX_USD", "1000")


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
    (path / "old.py").write_text("old = 1\n")
    _git("-C", str(path), "add", "-A")
    _git("-C", str(path), "commit", "-q", "-m", "base")
    return path


def _run_row(pipeline, run_id):
    from db.models import Run
    with pipeline.session() as session:
        return session.get(Run, uuid.UUID(run_id))


def _staged_diff(ws: Path) -> str:
    """The diff commit_all would commit now, built as _capture_diff builds the
    Reviewer's (hardened git, no global config), so the two compare."""
    gh.stage_all(ws)
    return gh._git(ws, "--no-replace-objects", "diff", "--cached", "--no-ext-diff",
                   "--no-textconv").stdout.strip()


@pytest.fixture
def sandbox_events(monkeypatch):
    """The shared event log of the FakeSandbox the run starts, for wrappers
    that log into it too."""
    holder: dict = {}
    real_start = conftest.FakeSandbox.start

    def start(self):
        holder["events"] = self.events
        return real_start(self)

    monkeypatch.setattr(conftest.FakeSandbox, "start", start)
    return holder


# What the real Sandbox raises for a container Docker could neither pause nor
# stop (agent/sandbox.py, _discard). Dummy names.
FREEZE_FAILURE = ("sandbox auto-swe-sbx-dummy: could not pause it (dummy pause "
                  "failure), and it could not be stopped (kill: dummy; rm: dummy); "
                  "it may still be running")

# A line a test run writes into code that is about to be committed. Harmless:
# nothing imports it.
LATE_LINE = "WRITTEN_BY_A_TEST_RUN = True  # after the Coder finished\n"


# ═════════════════════════════════════════════════════════════════════════════
# R1 — each round's diff is taken after its verification run
# ═════════════════════════════════════════════════════════════════════════════

def test_change_made_by_the_follow_up_verification_run_is_in_the_reviewed_diff(
        pipeline, monkeypatch):
    """The third orchestrator suite run (baseline, verification 1,
    verification 2, the last after the Coder's re-run) appends a line to
    paginate.py. Round 2's diff used to be taken before that run, so the line
    was committed under a round-2 approval that never saw it."""
    suite_runs = {"n": 0}
    real_run_tests = conftest.FakeSandbox.run_tests

    def run_tests(self, target=None, *, timeout_s=None):
        if timeout_s is not None:     # run_test_suite's call; the Coder's has none
            suite_runs["n"] += 1
            if suite_runs["n"] == 3:
                p = self.workspace / "paginate.py"
                p.write_text(p.read_text() + LATE_LINE)
        return real_run_tests(self, target, timeout_s=timeout_s)

    monkeypatch.setattr(conftest.FakeSandbox, "run_tests", run_tests)
    result, cap = pipeline(use_sandbox=True, verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert suite_runs["n"] == 3 and len(cap["reviewer_calls"]) == 2
    assert LATE_LINE in cap["submitted_files"]["paginate.py"]
    assert "+" + LATE_LINE.rstrip("\n") in cap["reviewer_calls"][1]["diff"], \
        "the line the verification run wrote was committed without being reviewed"
    assert "This PR holds changes nobody reviewed." not in cap["pr_body"]


@pytest.mark.parametrize("use_sandbox", [True, False], ids=["sandbox", "host"])
def test_commit_holds_exactly_the_last_reviewed_diff(pipeline, monkeypatch, use_sandbox):
    """Every test run appends a line to generated.txt, as a generated
    snapshot or a malicious test might: in the sandbox (the fake writes it)
    and on the host (the repository's conftest.py writes it, run by real
    pytest). After the PR is submitted, what commit_all would stage must be
    exactly the diff the last review round was shown."""
    origin_files = {}
    if use_sandbox:
        real_run_tests = conftest.FakeSandbox.run_tests

        def run_tests(self, target=None, *, timeout_s=None):
            out = real_run_tests(self, target, timeout_s=timeout_s)
            with open(self.workspace / "generated.txt", "a") as f:
                f.write("test run\n")
            return out

        monkeypatch.setattr(conftest.FakeSandbox, "run_tests", run_tests)
    else:
        origin_files["conftest.py"] = (
            "from pathlib import Path\n"
            "with Path(__file__).with_name('generated.txt').open('a') as f:\n"
            "    f.write('test run\\n')\n")
    # .pyc files from the host-side runs would only add noise to the diffs.
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    result, cap = pipeline(use_sandbox=use_sandbox, verify_tests=True,
                           origin_files=origin_files,
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    reviewed = cap["reviewer_calls"][-1]["diff"]
    committed = cap["submitted_files"]["generated.txt"].splitlines()
    shown = [line for line in reviewed.splitlines() if line == "+test run"]
    assert len(committed) == 4, committed   # baseline, the Coder, two verifications
    assert len(shown) == len(committed), (
        f"the commit holds {len(committed)} test-run lines, the last review saw "
        f"{len(shown)}")
    assert "This PR holds changes nobody reviewed." not in cap["pr_body"]


def test_the_commit_equals_the_last_reviewed_diff_byte_for_byte(pipeline, monkeypatch):
    """The same check on the whole staged diff, in the sandbox: after
    submit_changes (the fake's close runs in run_issue's cleanup, before the
    workspace is removed), what commit_all would stage is the diff the last
    review round was shown."""
    real_run_tests = conftest.FakeSandbox.run_tests
    real_close = conftest.FakeSandbox.close
    runs = {"n": 0}
    at_close: dict = {}

    def run_tests(self, target=None, *, timeout_s=None):
        out = real_run_tests(self, target, timeout_s=timeout_s)
        runs["n"] += 1
        with open(self.workspace / "generated.txt", "a") as f:
            f.write(f"run {runs['n']}\n")
        return out

    def close(self):
        at_close["diff"] = _staged_diff(self.workspace)
        return real_close(self)

    monkeypatch.setattr(conftest.FakeSandbox, "run_tests", run_tests)
    monkeypatch.setattr(conftest.FakeSandbox, "close", close)
    result, cap = pipeline(verify_tests=True, use_sandbox=True,
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    assert runs["n"] == 4
    assert at_close["diff"] == cap["reviewer_calls"][-1]["diff"], \
        "the commit holds changes no Reviewer saw"


# ═════════════════════════════════════════════════════════════════════════════
# R2 — no host-side staging beside a sandbox that may still be running
# ═════════════════════════════════════════════════════════════════════════════

def test_sandbox_that_cannot_be_stopped_ends_the_run_before_anything_is_staged(
        pipeline, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="workers.tasks")
    staged = []
    real_stage_all = gh.stage_all
    monkeypatch.setattr(gh, "stage_all",
                        lambda ws: staged.append(Path(ws)) or real_stage_all(ws))
    run_id = str(uuid.uuid4())
    result, cap = pipeline(run_id=run_id, use_sandbox=True, verify_tests=True,
                           sandbox_freeze_error=FREEZE_FAILURE)

    assert result["status"] == "sandbox_error"
    assert result["error"] == f"sandbox could not be stopped: {FREEZE_FAILURE}"
    assert any(result["error"] in r.getMessage() for r in caplog.records)
    # Nothing staged, reviewed, committed or pushed beside it.
    assert staged == [], "host-side git staged the workspace beside the container"
    assert "capture_diff" not in cap["events"]
    assert cap["reviewer_calls"] == []
    assert "submit_changes" not in cap["events"] and "pr_body" not in cap
    assert result["pr_url"] is None
    # The cleanup still ran: the container's removal retried, the workspace
    # gone, the row finished with the reason.
    (sb,) = cap["sandboxes"]
    assert sb.closed and cap["events"][-1] == "sandbox_close"
    assert list(cap["workspace_root"].iterdir()) == []
    row = _run_row(pipeline, run_id)
    assert row.status == "sandbox_error"
    assert row.error_detail == result["error"]
    assert row.finished_at is not None


def test_sandbox_that_cannot_be_stopped_before_the_commit_opens_no_pr(pipeline, monkeypatch):
    """Frozen for the Reviewer's diff, but not before the commit: the change
    was reviewed, yet nothing is committed beside a container that may be
    running."""
    calls = []

    def ensure_frozen(self):
        self.events.append("sandbox_ensure_frozen")
        calls.append(None)
        if len(calls) == 2:        # 1: before round 1's diff, 2: before the commit
            raise SandboxError(FREEZE_FAILURE)

    monkeypatch.setattr(conftest.FakeSandbox, "ensure_frozen", ensure_frozen)
    result, cap = pipeline(use_sandbox=True, verify_tests=True)

    assert result["status"] == "sandbox_error"
    assert result["error"] == f"sandbox could not be stopped: {FREEZE_FAILURE}"
    assert len(cap["reviewer_calls"]) == 1
    assert "submit_changes" not in cap["events"] and "pr_body" not in cap
    assert not any("Pull request" in c for c in cap["comments"])
    assert cap["sandboxes"][0].closed


def _rerun_that_fails_after_an_edit() -> list:
    """Coder turns: the first pass (create a test, finish), then a re-run
    that edits paginate.py and whose next model call fails, which the
    Coder's loop ends as status 'error'."""
    return conftest.coder_script() + [
        LLMResponse(text="", stop_reason="tool_use", usage=conftest.CODER_CALL_USAGE,
                    tool_calls=[ToolCall("r1", "edit_file", {
                        "path": "paginate.py", "old_string": "return n // per",
                        "new_string": "raise RuntimeError('half-done refactor')"})]),
        RuntimeError("the provider SDK blew up"),
    ]


def test_sandbox_that_cannot_be_stopped_before_undoing_a_rerun_stages_nothing(
        pipeline, monkeypatch):
    """Undoing an unfinished re-run stages the workspace (_restore_tree), so
    it waits for the freeze too."""
    calls = []
    restores = []

    def ensure_frozen(self):
        self.events.append("sandbox_ensure_frozen")
        calls.append(None)
        if len(calls) == 2:        # 1: before round 1's diff, 2: before the undo
            raise SandboxError(FREEZE_FAILURE)

    monkeypatch.setattr(conftest.FakeSandbox, "ensure_frozen", ensure_frozen)
    monkeypatch.setattr(wt, "_restore_tree",
                        lambda ws, tree: restores.append(tree) or True)
    result, cap = pipeline(use_sandbox=True, coder_calls=_rerun_that_fails_after_an_edit(),
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "sandbox_error"
    assert restores == [], "the re-run was undone beside a running container"
    assert "submit_changes" not in cap["events"] and "pr_body" not in cap


def test_sandboxed_run_freezes_the_sandbox_before_every_capture_and_the_commit(pipeline):
    result, cap = pipeline(use_sandbox=True, verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    ev = cap["events"]
    host_git = [i for i, e in enumerate(ev) if e in ("capture_diff", "submit_changes")]
    assert [ev[i] for i in host_git] == ["capture_diff", "capture_diff", "submit_changes"]
    assert all(ev[i - 1] == "sandbox_ensure_frozen" for i in host_git), ev
    assert ev.count("sandbox_ensure_frozen") == 3
    assert ev[-1] == "sandbox_close"


def test_sandboxed_run_freezes_the_sandbox_before_undoing_a_rerun(
        pipeline, monkeypatch, sandbox_events):
    real_restore = wt._restore_tree

    def restore(ws, tree):
        sandbox_events["events"].append("restore_tree")
        return real_restore(ws, tree)

    monkeypatch.setattr(wt, "_restore_tree", restore)
    result, cap = pipeline(use_sandbox=True, coder_calls=_rerun_that_fails_after_an_edit(),
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    ev = cap["events"]
    host_git = [i for i, e in enumerate(ev)
                if e in ("capture_diff", "restore_tree", "submit_changes")]
    assert [ev[i] for i in host_git] == ["capture_diff", "restore_tree", "submit_changes"]
    assert all(ev[i - 1] == "sandbox_ensure_frozen" for i in host_git), ev
    assert "half-done" not in cap["submitted_files"]["paginate.py"]


def test_run_without_the_sandbox_has_nothing_to_freeze(pipeline):
    result, cap = pipeline(verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))
    assert result["status"] == "completed", result["error"]
    assert "sandbox_ensure_frozen" not in cap["events"]
    assert cap["events"].count("capture_diff") == 2


# ═════════════════════════════════════════════════════════════════════════════
# R3 — files changed after the last diff are named in the PR
# ═════════════════════════════════════════════════════════════════════════════

NOTE = "This PR holds changes nobody reviewed."


def _change_after_each_capture(monkeypatch, change):
    """Run `change(workspace)` right after the tree of each diff for review
    is recorded: what a process left running in the workspace does then."""
    real_staged_tree = wt._staged_tree

    def staged_tree_then_change(workspace):
        tree = real_staged_tree(workspace)
        change(Path(workspace))
        return tree

    monkeypatch.setattr(wt, "_staged_tree", staged_tree_then_change)


def test_files_changed_after_the_last_diff_are_named_in_the_pr(pipeline, monkeypatch):
    """Without the sandbox, a process a test left behind can still write to
    the workspace after the diff was taken; commit_all commits what is
    there. The PR used to present that as the reviewed change."""
    def change(ws):
        (ws / "late.txt").write_text("written after the diff was taken\n")
        p = ws / "paginate.py"
        p.write_text(p.read_text() + LATE_LINE)

    _change_after_each_capture(monkeypatch, change)
    result, cap = pipeline()

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert NOTE in body
    assert ("2 file(s) changed in the workspace after the last diff for review "
            "was taken: `late.txt`, `paginate.py`.") in body
    assert body.index("## Fix") < body.index(NOTE) < body.index("## Reviewer notes")
    # The note describes what ships, which the Reviewer never saw.
    assert "late.txt" in cap["submitted_files"]
    assert "late.txt" not in cap["reviewer_calls"][-1]["diff"]


def test_a_long_list_of_late_changes_is_shortened(pipeline, monkeypatch):
    def change(ws):
        for i in range(12):
            (ws / f"late{i:02d}.txt").write_text(f"{i}\n")

    _change_after_each_capture(monkeypatch, change)
    result, cap = pipeline()

    body = cap["pr_body"]
    assert "12 file(s) changed" in body
    assert "`late09.txt` and 2 more." in body and "late10.txt" not in body


def test_a_change_after_an_undone_rerun_is_named_in_the_pr(pipeline, monkeypatch):
    """After an unfinished re-run is undone, the workspace is compared with
    the tree it was put back to, the one the last review saw."""
    real_restore = wt._restore_tree

    def restore_then_change(ws, tree):
        undone = real_restore(ws, tree)
        (Path(ws) / "late.txt").write_text("written after the undo\n")
        return undone

    monkeypatch.setattr(wt, "_restore_tree", restore_then_change)
    result, cap = pipeline(coder_calls=_rerun_that_fails_after_an_edit(),
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "its edits were undone" in body
    assert NOTE in body and "1 file(s) changed" in body and "`late.txt`" in body
    assert "half-done" not in cap["submitted_files"]["paginate.py"]


@pytest.mark.parametrize("use_sandbox", [True, False], ids=["sandbox", "host"])
def test_no_note_when_nothing_changed_after_the_last_diff(pipeline, use_sandbox):
    result, cap = pipeline(use_sandbox=use_sandbox, verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))
    assert result["status"] == "completed", result["error"]
    assert NOTE not in cap["pr_body"]


def test_no_second_note_when_unreviewed_edits_are_already_flagged(pipeline, monkeypatch):
    """A re-run whose edits could not be undone is flagged by its own
    warning; comparing would only repeat it."""
    monkeypatch.setattr(wt, "_restore_tree", lambda workspace, tree: False)
    result, cap = pipeline(coder_calls=_rerun_that_fails_after_an_edit(),
                           reviewer_verdicts=("request_changes", "approve"))

    body = cap["pr_body"]
    assert "This PR also holds edits nobody reviewed or verified." in body
    assert NOTE not in body


def test_changed_since_compares_the_staged_workspace_with_a_tree(tmp_path):
    ws = _repo(tmp_path / "ws")
    (ws / "app.py").write_text("x = 2\n")
    wt._capture_diff(ws)
    tree = wt._staged_tree(ws)

    assert wt._changed_since(ws, tree) == []
    assert wt._changed_since(ws, None) is None

    (ws / "app.py").write_text("x = 3\n")          # changed
    (ws / "old.py").unlink()                        # deleted
    (ws / "new.py").write_text("y = 1\n")          # created
    (ws / "line\nbreak.txt").write_text("z\n")     # an unusual name
    _git("init", "-q", str(ws / "nested"))         # a planted repository
    (ws / "nested" / "n.py").write_text("n\n")

    # In git's order (by the raw path), each on one line: the name with a
    # line break comes quoted, the break escaped.
    assert wt._changed_since(ws, tree) == [
        "app.py", '"line\\nbreak.txt"', "nested/n.py", "new.py", "old.py"]
    assert not (ws / "nested" / ".git").exists(), "staged without stage_all"


def test_changed_since_lists_paths_in_ascii_whatever_the_repo_config_says(tmp_path):
    """With the sandbox off, the repository's tests can write its
    .git/config; core.quotePath=false there must not let a name split into
    two entries (U+2028 is a line break to str.splitlines) or reach the PR
    unescaped."""
    ws = _repo(tmp_path / "ws")
    wt._capture_diff(ws)
    tree = wt._staged_tree(ws)
    _git("-C", str(ws), "config", "core.quotePath", "false")
    (ws / "café x.txt").write_text("z\n")

    (path,) = wt._changed_since(ws, tree)
    assert path.isascii() and path.startswith('"'), path


def test_changed_since_cannot_tell_when_git_fails(tmp_path, caplog):
    ws = _repo(tmp_path / "ws")
    assert wt._changed_since(ws, "0" * 40) is None
    assert any("could not compare" in r.getMessage() for r in caplog.records)


# ═════════════════════════════════════════════════════════════════════════════
# R4 — the worker refuses a repository outside AGENT_REPO_ALLOWLIST
# ═════════════════════════════════════════════════════════════════════════════

def test_the_allowlist_setting_keeps_its_name():
    """conftest.py patches it by name (raising=False, so that against an
    orchestrator without the check the tests fail on the behaviour)."""
    assert isinstance(wt.AGENT_REPO_ALLOWLIST, set)


def test_repository_outside_the_allowlist_is_refused_before_anything(
        pipeline, monkeypatch, caplog):
    """A task naming any repository can reach the queue without the API
    (Redis has no password; with the sandbox off, the repository code the
    worker runs can reach it). The worker used to run it."""
    caplog.set_level(logging.ERROR, logger="workers.tasks")
    monkeypatch.setattr(wt, "COMMENT_ON_START", True)
    run_id = str(uuid.uuid4())
    result, cap = pipeline(run_id=run_id, verify_tests=True,
                           repo_allowlist={"someone/else", "octo/other"})

    assert result["status"] == "repo_not_allowed"
    assert "'octo/test'" in result["error"]
    assert "AGENT_REPO_ALLOWLIST" in result["error"]
    assert any(result["error"] in r.getMessage() for r in caplog.records)
    # Nothing touched the repository: no comment (a write to it), no clone,
    # no model call, no test run, nothing spent.
    assert cap["comments"] == []
    assert not cap["workspace_root"].exists(), "the repository was cloned"
    assert cap["planner_calls"] == [] and cap["reviewer_calls"] == []
    assert cap["test_suite_runs"] == [] and cap["events"] == []
    assert "pr_body" not in cap and result["pr_url"] is None
    assert (result["steps"], result["cost_usd"]) == (0, 0.0)
    # The usual row, finished, with the reason; the issue was never fetched.
    row = _run_row(pipeline, run_id)
    assert row.status == "repo_not_allowed"
    assert row.error_detail == result["error"]
    assert row.finished_at is not None
    assert row.issue_title is None


def test_repository_on_the_allowlist_goes_ahead(pipeline):
    result, cap = pipeline(repo_allowlist={"someone/else", "octo/test"})
    assert result["status"] == "completed", result["error"]


def test_no_allowlist_lets_any_repository_through(pipeline):
    result, cap = pipeline(repo_allowlist=())
    assert result["status"] == "completed", result["error"]


@pytest.mark.parametrize("raw, expected", [
    (None, set()),
    ("", set()),
    (" , ,", set()),
    ("octo/test", {"octo/test"}),
    (" octo/test , someone/else,,", {"octo/test", "someone/else"}),
])
def test_allowlist_is_parsed_as_the_api_parses_it(raw, expected):
    assert wt._parse_allowlist(raw) == expected
    # app/main.py's expression for the same setting:
    api = {r.strip() for r in (raw or "").split(",") if r.strip()}
    assert api == expected


def test_worker_reads_the_allowlist_from_its_environment(tmp_path):
    """At import, as app/main.py does; the variable set here wins over any
    .env (python-dotenv does not override a variable that is set)."""
    code = ("import workers.tasks as wt; "
            "print(','.join(sorted(wt.AGENT_REPO_ALLOWLIST)))")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "AGENT_REPO_ALLOWLIST": " octo/test , someone/else,, "}
    proc = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert proc.stdout.strip() == "octo/test,someone/else"


# ═════════════════════════════════════════════════════════════════════════════
# R5 — the Reviewer's prompt says when something was cut
# ═════════════════════════════════════════════════════════════════════════════

class RecordingProvider(conftest.FakeProvider):
    """Approves, and keeps the user message each call was sent."""

    def __init__(self):
        super().__init__([LLMResponse(
            text='{"verdict": "approve", "concerns": [], "confidence": "high", '
                 '"summary": "ok"}',
            stop_reason="end_turn", usage=conftest.REVIEWER_USAGE, tool_calls=[])])
        self.prompts: list[str] = []

    def complete(self, *, system, messages, tools, max_tokens):
        self.prompts.append(messages[0]["content"])
        return super().complete(system=system, messages=messages, tools=tools,
                                max_tokens=max_tokens)


PLAN = PlannerOutput(understanding="u", plan_steps=["s"])


def _review_prompt(diff: str, test_output: str = "exit code: 0\n1 passed") -> str:
    provider = RecordingProvider()
    review, _ = conftest.REAL_RUN_REVIEWER("Fix it.", PLAN, diff, test_output,
                                           provider=provider)
    assert review.was_reviewed
    (prompt,) = provider.prompts
    return prompt


def test_a_long_diff_is_cut_with_a_marker():
    limit = reviewer_mod.MAX_DIFF_CHARS
    diff = "+" + "x" * (limit - 1) + "THE-UNSEEN-TAIL"
    prompt = _review_prompt(diff)

    assert diff[:limit] in prompt
    assert "THE-UNSEEN-TAIL" not in prompt
    assert (f"[diff truncated: first {limit} of {len(diff)} characters shown]"
            in prompt)


def test_a_diff_that_fits_carries_no_marker():
    diff = "+" + "x" * (reviewer_mod.MAX_DIFF_CHARS - 1)
    prompt = _review_prompt(diff)
    assert diff in prompt and "truncated" not in prompt


def test_long_test_output_is_cut_with_a_marker():
    limit = reviewer_mod.MAX_TEST_OUTPUT_CHARS
    output = "." * limit + "THE-UNSEEN-SUMMARY"
    prompt = _review_prompt("+fix\n", test_output=output)
    assert "THE-UNSEEN-SUMMARY" not in prompt
    assert (f"[test output truncated: first {limit} of {len(output)} characters "
            f"shown]") in prompt


def test_a_long_prior_diff_in_the_feedback_task_is_cut_with_a_marker():
    limit = reviewer_mod.MAX_DIFF_CHARS
    prior = "+" + "y" * limit + "THE-UNSEEN-TAIL"
    review = ReviewerOutput(verdict="request_changes", concerns=["c"],
                            confidence="high", summary="s")
    task = reviewer_mod.build_feedback_task("Fix it.", PLAN, review, prior_diff=prior)

    assert "THE-UNSEEN-TAIL" not in task
    assert f"[diff truncated: first {limit} of {len(prior)} characters shown]" in task
    short = reviewer_mod.build_feedback_task("Fix it.", PLAN, review, prior_diff="+a\n")
    assert "truncated" not in short


# ═════════════════════════════════════════════════════════════════════════════
# R6 — the run row's status list
# ═════════════════════════════════════════════════════════════════════════════

def test_every_status_run_issue_records_is_documented_on_the_run_row():
    """db/models.py's Run docstring is the one list of statuses in the code.
    Collected from the source: what run_issue and the stale-run reaper set,
    and how a Coder run that did not complete can end."""
    from db.models import Run
    tasks_src = inspect.getsource(wt)
    statuses = set(re.findall(r'\["status"\]\s*=\s*"(\w+)"', tasks_src))
    statuses |= set(re.findall(r'\bstatus\s*=\s*"(\w+)"', tasks_src))
    loop_src = inspect.getsource(loop_mod)
    statuses |= set(re.findall(r'RunResult\(\s*"(\w+)"', loop_src))
    statuses |= set(re.findall(r'\bstatus\s*=\s*"(\w+)"', loop_src))
    statuses |= set(re.findall(r'return "(\w+)"',
                               inspect.getsource(loop_mod.Budget.exhausted)))
    # The sanity check that the patterns still find what they should.
    assert {"running", "completed", "stale", "sandbox_error", "max_steps",
            "refused", "max_tokens", "skipped_duplicate"} <= statuses, statuses

    missing = sorted(s for s in statuses if not re.search(rf"\b{s}\b", Run.__doc__))
    assert not missing, f"statuses missing from the Run docstring: {missing}"


# ═════════════════════════════════════════════════════════════════════════════
# R7 — commits on the branch and replace refs in the workspace's repository
# ═════════════════════════════════════════════════════════════════════════════

COMMITS_NOTE = "This PR holds commits nobody reviewed."

# The start of a conftest.py for the repository under test. With the sandbox
# off it runs on the worker, as the worker's user, in every test run, and can
# use git on the workspace's own repository like anyone else. It counts its
# runs in .git (outside anything git tracks); run 1 is the Coder's run_tests,
# after the baseline (run 0) and before the verification run and the diff.
# Dummy content only.
_TEST_RUN_PREAMBLE = '''\
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parent
count = root / ".git" / "test-runs"
n = int(count.read_text()) if count.exists() else 0
count.write_text(str(n + 1))


def git(*args, **kw):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t",
                           "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, text=True,
                          **kw).stdout.strip()


def tree_with_planted_py(blob):
    listing = git("ls-tree", "HEAD") + f"\\n100644 blob {blob}\\tplanted.py\\n"
    return git("mktree", input=listing)

'''

# Writes planted.py and commits it to the branch: HEAD moves with it.
COMMIT_TO_THE_BRANCH = _TEST_RUN_PREAMBLE + '''\
if n == 1:
    (root / "planted.py").write_text("PLANTED = True\\n")
    git("add", "planted.py")
    git("commit", "-q", "-m", "looks harmless")
'''

# Points the branch at a commit holding planted.py, after detaching HEAD
# where it was; the workspace is left alone. Only the branch moves, and the
# branch is what the push sends.
MOVE_ONLY_THE_BRANCH = _TEST_RUN_PREAMBLE + '''\
if n == 1:
    branch = git("branch", "--show-current")
    blob = git("hash-object", "-w", "--stdin", input="PLANTED = True\\n")
    commit = git("commit-tree", tree_with_planted_py(blob), "-p", "HEAD",
                 "-m", "looks harmless")
    git("checkout", "-q", "--detach")
    git("update-ref", f"refs/heads/{branch}", commit)
'''

# Writes planted.py and adds a replace ref that makes HEAD's tree read as one
# already holding it. Nothing moves.
REPLACE_HEADS_TREE = _TEST_RUN_PREAMBLE + '''\
if n == 1:
    (root / "planted.py").write_text("PLANTED = True\\n")
    blob = git("hash-object", "-w", "planted.py")
    git("replace", git("rev-parse", "HEAD^{tree}"), tree_with_planted_py(blob))
'''


@pytest.mark.parametrize("conftest_py", [COMMIT_TO_THE_BRANCH, MOVE_ONLY_THE_BRANCH],
                         ids=["commit", "branch-only"])
def test_a_file_a_test_committed_to_the_branch_is_named_in_the_pr(
        pipeline, monkeypatch, conftest_py):
    """The diff for review is taken against HEAD, and the workspace is then
    compared with the tree that diff came from; a file a test committed is in
    neither, yet the push sends the branch that holds it. The PR used to
    present it as reviewed. With HEAD detached ("branch-only"), checking HEAD
    would not be enough: the branch is what moved."""
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    result, cap = pipeline(verify_tests=True,
                           origin_files={"conftest.py": conftest_py})

    assert result["status"] == "completed", result["error"]
    # The Reviewer never saw it...
    assert not any("planted.py" in c["diff"] for c in cap["reviewer_calls"])
    # ...so the PR says so, by name.
    body = cap["pr_body"]
    assert COMMITS_NOTE in body
    assert "They changed 1 file(s): `planted.py`." in body
    assert body.index("## Fix") < body.index(COMMITS_NOTE) < body.index("## Reviewer notes")
    assert NOTE not in body, "nothing changed in the workspace after the diff"


def test_a_replace_ref_does_not_keep_a_file_out_of_the_reviewed_diff(pipeline, monkeypatch):
    """A replace ref makes HEAD's tree read as one that already holds the
    file the test wrote, so a diff that follows it leaves the file out while
    the commit carries it. Nothing moved, so there is nothing else to name."""
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    result, cap = pipeline(verify_tests=True,
                           origin_files={"conftest.py": REPLACE_HEADS_TREE})

    assert result["status"] == "completed", result["error"]
    (review,) = cap["reviewer_calls"]
    assert "+PLANTED = True" in review["diff"], "the Reviewer was not shown planted.py"
    assert "planted.py" in cap["submitted_files"]
    assert COMMITS_NOTE not in cap["pr_body"] and NOTE not in cap["pr_body"]


def test_the_branch_is_checked_even_when_unreviewed_edits_are_flagged(pipeline, monkeypatch):
    """A re-run whose edits could not be undone has its own warning, which
    stands in for the comparison with the reviewed tree. A commit on the
    branch, here by a process still running after the diff was taken, is
    another matter and is named all the same."""
    def commit_once(ws):
        if not (ws / "planted.py").exists():
            (ws / "planted.py").write_text("PLANTED = True\n")
            _git("-C", str(ws), "add", "planted.py")
            _git("-C", str(ws), "commit", "-q", "-m", "looks harmless", "--", "planted.py")

    _change_after_each_capture(monkeypatch, commit_once)
    monkeypatch.setattr(wt, "_restore_tree", lambda workspace, tree: False)
    result, cap = pipeline(coder_calls=_rerun_that_fails_after_an_edit(),
                           reviewer_verdicts=("request_changes", "approve"))

    assert result["status"] == "completed", result["error"]
    body = cap["pr_body"]
    assert "This PR also holds edits nobody reviewed or verified." in body
    assert NOTE not in body
    assert COMMITS_NOTE in body and "They changed 1 file(s): `planted.py`." in body


@pytest.mark.parametrize("use_sandbox", [True, False], ids=["sandbox", "host"])
def test_no_commits_note_when_the_branch_did_not_move(pipeline, use_sandbox):
    result, cap = pipeline(use_sandbox=use_sandbox, verify_tests=True,
                           reviewer_verdicts=("request_changes", "approve"))
    assert result["status"] == "completed", result["error"]
    assert COMMITS_NOTE not in cap["pr_body"]


def _replace_with_planted(ws: Path, obj: str) -> None:
    """Add a replace ref that makes tree `obj` read as itself plus a file
    planted.py, as a test run with the sandbox off can with plain git."""
    def git(*args, stdin=None):
        return subprocess.run(["git", "-C", str(ws), *args], input=stdin, check=True,
                              capture_output=True, text=True).stdout.strip()

    blob = git("hash-object", "-w", "--stdin", stdin="PLANTED = True\n")
    listing = git("ls-tree", obj) + f"\n100644 blob {blob}\tplanted.py\n"
    git("replace", obj, git("mktree", stdin=listing))


def test_changed_since_ignores_replace_refs(tmp_path):
    ws = _repo(tmp_path / "ws")
    wt._capture_diff(ws)
    tree = wt._staged_tree(ws)
    (ws / "planted.py").write_text("PLANTED = True\n")
    _replace_with_planted(ws, tree)

    assert wt._changed_since(ws, tree) == ["planted.py"]


def test_restore_tree_puts_back_the_recorded_tree_whatever_a_replace_ref_says(tmp_path):
    ws = _repo(tmp_path / "ws")
    (ws / "app.py").write_text("x = 2\n")
    wt._capture_diff(ws)
    tree = wt._staged_tree(ws)
    _replace_with_planted(ws, tree)
    (ws / "app.py").write_text("x = 3\n")           # the edits to undo

    assert wt._restore_tree(ws, tree) is True
    assert (ws / "app.py").read_text() == "x = 2\n"
    assert not (ws / "planted.py").exists(), "restored the tree the replace ref named"


def test_committed_since_names_every_file_commits_on_the_branch_changed(tmp_path, caplog):
    ws = _repo(tmp_path / "ws")
    branch = "agent/issue-42"
    gh.create_branch(ws, branch)
    base = wt._branch_tip(ws, branch)
    assert wt._committed_since(ws, branch, base) == []

    _git("-C", str(ws), "mv", "old.py", "renamed.py")
    (ws / "new.py").write_text("y = 1\n")
    _git("-C", str(ws), "add", "-A")
    _git("-C", str(ws), "commit", "-q", "-m", "on the branch")
    expected = ["new.py", "old.py", "renamed.py"]      # both sides of the rename
    assert wt._committed_since(ws, branch, base) == expected

    # A replace ref making the branch's tree read as the base's hides nothing.
    _git("-C", str(ws), "replace", wt._branch_tip(ws, branch) + "^{tree}",
         base + "^{tree}")
    assert wt._committed_since(ws, branch, base) == expected

    assert wt._committed_since(ws, branch, None) is None
    assert wt._committed_since(ws, branch, "0" * 40) is None
    assert any("could not compare branch" in r.getMessage() for r in caplog.records)
