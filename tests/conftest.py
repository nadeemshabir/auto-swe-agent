"""
tests/conftest.py
Shared integration-test harness for the orchestrator.

Provides the `pipeline` fixture: it drives the REAL workers.tasks.run_issue
against fakes for GitHub and the LLM, with a real temporary git repository and
an in-memory SQLite database. With use_sandbox=True a FakeSandbox stands in
for agent.sandbox.Sandbox, so sandbox runs need no Docker. Runs without the
sandbox are not refused for this machine's own Docker access: the worker's
guard sees a Docker daemon only when a test asks for one (docker_reachable).
Nor are they refused by an AGENT_REPO_ALLOWLIST in the environment or .env:
the worker's allowlist is the one a test passes (repo_allowlist, default
none).

Every module in this project has a good offline self-test, and not one of them
crosses a module boundary — which is exactly why bugs in the handoffs between
modules went unnoticed. This harness exists to cover that gap.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent.github as gh
import agent.loop as loop_mod
import agent.planner as planner_mod
import agent.retrieval as retrieval_mod
import agent.reviewer as reviewer_mod
import agent.sandbox as sandbox_mod
from agent.providers import LLMResponse, ToolCall, Usage
from agent.sandbox import SandboxError
from agent.schemas import PlannerOutput, ReviewerOutput

# Fake pricing: $1 per 1000 tokens, so accounting assertions read plainly.
PLANNER_USAGE = Usage(500, 500)      # 1000 tokens -> $1.00
REVIEWER_USAGE = Usage(250, 250)     # 500 tokens  -> $0.50
CODER_CALL_USAGE = Usage(100, 100)   # 200 tokens  -> $0.20 per model call

PR_URL = "https://github.com/octo/test/pull/7"

# What FakeSandbox.run_tests answers by default: a green suite, in the
# "exit code: N\n<output>" shape the real Sandbox returns.
FAKE_SANDBOX_OUTPUT = "exit code: 0\n1 passed in 0.01s\n"

# The real Reviewer, captured before any test patches the module: a scripted
# "budget_exhausted" round returns its genuine refusal.
REAL_RUN_REVIEWER = reviewer_mod.run_reviewer


# ── fakes ────────────────────────────────────────────────────────────────────

class FakeIssue:
    repo, number, title = "octo/test", 42, "paginate() drops the last page"
    body, labels, author = "Off-by-one in paginate().", ["bug"], "alice"

    def to_task(self) -> str:
        return f"Issue #42: {self.title}\n\n{self.body}"


class FakePR:
    number = 7
    html_url = PR_URL
    created = True   # False: a re-run adopted the PR an earlier run opened


class FakeClient:
    def __init__(self, *a, **k):
        self.comments: list[str] = []

    def get_issue(self, repo, number):
        return FakeIssue()

    def comment_on_issue(self, repo, number, body):
        self.comments.append(body)
        return "https://github.com/octo/test/issues/42#comment"


class FakeProvider:
    """Replays a scripted list of LLMResponses (an Exception entry is raised
    instead); prices at $1 per 1000 tokens."""

    name, model = "fake", "fake-1"

    def __init__(self, scripted):
        self._scripted = scripted
        self._i = 0

    def complete(self, *, system, messages, tools, max_tokens):
        resp = self._scripted[min(self._i, len(self._scripted) - 1)]
        self._i += 1
        if isinstance(resp, Exception):
            raise resp
        return resp

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, resp):
        return {"role": "assistant", "content": resp.text}

    def tool_result_message(self, results):
        return {"role": "user", "content": "tool results"}

    def count_tokens(self, **kwargs):
        return 10

    def cost_usd(self, usage):
        return (usage.input_tokens + usage.output_tokens) / 1000.0


class FakeSandbox:
    """Stands in for agent.sandbox.Sandbox: no Docker, and nothing executes.

    Records its lifecycle in the shared `events` list and answers every
    run_tests call with `output`. Like the real one, it refuses to run tests
    before start(). `start_error` makes start() raise SandboxError, the way a
    missing image or a refused `docker run` does. `freeze_error` makes every
    ensure_frozen() raise SandboxError, the way the real one reports a
    container Docker could neither pause nor stop.
    """

    def __init__(self, workspace, *, output=FAKE_SANDBOX_OUTPUT,
                 start_error=None, freeze_error=None, events=None):
        self.workspace = Path(workspace)
        self.output = output
        self.start_error = start_error
        self.freeze_error = freeze_error
        self.events = events if events is not None else []
        self.started = False
        self.closed = False
        self.test_runs: list = []   # the target of each run_tests call

    def start(self):
        self.events.append("sandbox_start")
        if self.start_error:
            raise SandboxError(self.start_error)
        self.started = True
        return self

    def is_running(self):
        return self.started and not self.closed

    def run_tests(self, target=None, *, timeout_s=None):
        if not self.is_running():
            raise SandboxError("sandbox is not started")
        self.events.append("sandbox_run_tests")
        self.test_runs.append(target)
        return self.output

    def ensure_frozen(self):
        self.events.append("sandbox_ensure_frozen")
        if self.freeze_error:
            raise SandboxError(self.freeze_error)

    def close(self):
        self.events.append("sandbox_close")
        self.closed = True


def budget_refusal(issue_text, plan, diff, test_output):
    """What run_reviewer returns for a round that the run's spent budget
    refuses: the real function's refusal, made against a throwaway budget
    whose step cap is already reached, so no model is asked and nothing is
    spent (FakeProvider([]) would fail if it were called)."""
    spent = loop_mod.Budget(max_steps=1, steps=1, max_total_tokens=10**9,
                            max_usd=10**6)
    review, usage = REAL_RUN_REVIEWER(issue_text, plan, diff, test_output,
                                      provider=FakeProvider([]), budget=spent)
    assert not review.was_reviewed and (usage.input_tokens, usage.output_tokens) == (0, 0)
    return review, usage


def coder_script() -> list[LLMResponse]:
    """Coder turns: create a NEW test file, run tests, summarize with Red/Green.

    The file is *created* rather than modified on purpose: `git diff` without
    staging would not show it, which once hid new files from the Reviewer.
    """
    return [
        LLMResponse(
            text="", stop_reason="tool_use", usage=CODER_CALL_USAGE,
            tool_calls=[ToolCall("t1", "edit_file", {
                "path": "tests/test_paginate.py",
                "old_string": "",
                "new_string": "def test_last_page():\n    assert paginate(10, 3) == 4\n",
            })],
        ),
        LLMResponse(
            text="", stop_reason="tool_use", usage=CODER_CALL_USAGE,
            tool_calls=[ToolCall("t2", "run_tests", {})],
        ),
        LLMResponse(
            text=("Fixed the off-by-one in paginate().\n"
                  "### Red (before fix)\nE   assert 3 == 4\n1 failed\n"
                  "### Green (after fix)\n1 passed\n"),
            stop_reason="end_turn", usage=CODER_CALL_USAGE, tool_calls=[],
        ),
    ]


# ── harness ──────────────────────────────────────────────────────────────────

class Harness:
    """Callable test harness. `pipeline(...)` runs one full issue→PR pipeline."""

    PR_URL = PR_URL
    coder_script = staticmethod(coder_script)

    def __init__(self, tmp: Path, monkeypatch):
        self._tmp = tmp
        self._mp = monkeypatch
        self._n = 0

    def session(self):
        """A DB session against the harness's in-memory database."""
        from db.session import _get_session_factory
        return _get_session_factory()()

    def __call__(self, coder_calls=None, reviewer_verdicts=("approve",),
                 run_id=None, name=None, planner_files=None,
                 reviewer_unavailable=False, verify_tests=False,
                 reviewer_testable=False, use_sandbox=False, docker_up=True,
                 sandbox_start_error=None, sandbox_output=FAKE_SANDBOX_OUTPUT,
                 origin_files=None, pr_created=True, docker_reachable=False,
                 allow_unsandboxed=False, sandbox_freeze_error=None,
                 repo_allowlist=()):
        """Run one pipeline.

        reviewer_verdicts    each review round's outcome, in order (then
                             approve): "approve", "request_changes",
                             "unavailable" (as reviewer_unavailable, for that
                             round only) or "budget_exhausted" (the real
                             run_reviewer's refusal for a spent budget: no
                             model call, nothing spent)
        planner_files        override the plan's files_to_touch (plan-deviation tests)
        reviewer_unavailable make the Reviewer report review_status='unavailable'
        verify_tests         enable the orchestrator's independent verification
                             gate (runs real pytest twice; off by default so the
                             scripted-Coder tests keep their original semantics)
        reviewer_testable    mark the Reviewer's concerns as testable, which
                             triggers the concern audit (test-count delta)
        use_sandbox          run with use_sandbox=True against a FakeSandbox
        docker_up            what docker_available() reports
        sandbox_start_error  make FakeSandbox.start() raise SandboxError(this)
        sandbox_output       what FakeSandbox.run_tests() answers
        origin_files         extra {relative path: text} committed to the
                             origin repo, e.g. a conftest.py tripwire
        pr_created           what the submitted PR's `created` says; False is
                             a re-run adopting the PR an earlier run opened
        docker_reachable     how the worker can reach a Docker daemon, as the
                             unsandboxed-run guard (workers.tasks._docker_access)
                             sees it: False (it cannot, whatever this machine
                             has), "socket" (a docker.sock it may read and
                             write) or "docker_host" (DOCKER_HOST is set)
        allow_unsandboxed    what ALLOW_UNSANDBOXED_RUNS says
        sandbox_freeze_error make FakeSandbox.ensure_frozen() raise
                             SandboxError(this) every time
        repo_allowlist       the repositories AGENT_REPO_ALLOWLIST names, as
                             the worker parsed it (empty: no allowlist); the
                             run is for "octo/test"

        Besides the outputs, `captured` records "events" (an ordered log of
        sandbox_start / sandbox_run_tests / sandbox_ensure_frozen /
        sandbox_close, planner, run_test_suite:<sandbox|host>, capture_diff
        (each workers.tasks._capture_diff call) and submit_changes),
        "test_suite_runs" (one entry per agent.loop.run_test_suite call, with
        the sandbox it was given), "sandboxes" (every FakeSandbox created),
        "comments" (every issue comment the run posted, in order),
        "workspace_root" and, once submit_changes is called,
        "submitted_files" ({relative path: text} of every file in the
        workspace outside .git at that moment).
        """
        self._n += 1
        name = name or f"run{self._n}"
        coder_calls = coder_calls if coder_calls is not None else coder_script()
        captured: dict = {"planner_calls": [], "reviewer_calls": [],
                          "indexed": False, "dropped_index": [],
                          "events": [], "test_suite_runs": [], "sandboxes": [],
                          "comments": [],
                          "workspace_root": self._tmp / f"{name}-ws"}

        # A real git repo to clone from — _capture_diff runs real git against it.
        origin = self._tmp / f"{name}-origin"
        origin.mkdir(parents=True, exist_ok=True)
        (origin / "paginate.py").write_text("def paginate(n, per):\n    return n // per\n")
        for rel, text in (origin_files or {}).items():
            (origin / rel).parent.mkdir(parents=True, exist_ok=True)
            (origin / rel).write_text(text)
        subprocess.run(["git", "init", "-q", str(origin)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(origin), "config", "user.email", "t@t.c"], check=True)
        subprocess.run(["git", "-C", str(origin), "config", "user.name", "tester"], check=True)
        subprocess.run(["git", "-C", str(origin), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(origin), "commit", "-qm", "init"], check=True)

        def fake_clone(repo, dest, **k):
            dest = Path(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(dest)],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(dest), "config", "user.email", "a@a.c"], check=True)
            subprocess.run(["git", "-C", str(dest), "config", "user.name", "agent"], check=True)
            gh.ignore_run_artifacts(dest)       # as the real clone() does
            return dest

        def fake_submit(workspace, *, repo, branch, base, title, body, **k):
            captured["events"].append("submit_changes")
            captured["pr_body"] = body
            captured["pr_title"] = title
            # What the real submit_changes would commit from: the finally
            # block deletes the workspace afterwards.
            ws = Path(workspace)
            captured["submitted_files"] = {
                p.relative_to(ws).as_posix(): p.read_text(errors="replace")
                for p in ws.rglob("*")
                if p.is_file() and ".git" not in p.relative_to(ws).parts
            }
            pr = FakePR()
            pr.created = pr_created
            return pr

        def spy_index(root):
            captured["indexed"] = True
            return 0

        def spy_drop(root):
            captured["dropped_index"].append(str(root))
            return True

        def spy_planner(issue_text, workspace, **kw):
            captured["events"].append("planner")
            captured["planner_calls"].append({
                "workspace": str(workspace),
                "exists": Path(workspace).is_dir(),
                "is_git_repo": (Path(workspace) / ".git").exists(),
                "indexed_first": captured["indexed"],
                "kwargs": dict(kw),
            })
            if kw.get("budget") is not None:
                kw["budget"].record(PLANNER_USAGE, 1.0)
            return PlannerOutput(
                understanding="paginate() drops the last page.",
                root_cause_hypothesis="Integer division truncates the remainder.",
                files_to_touch=(list(planner_files) if planner_files is not None
                                else ["paginate.py", "tests/test_paginate.py"]),
                plan_steps=["Use ceiling division in paginate()"],
                test_strategy="Add test_last_page() in tests/test_paginate.py",
                risk_notes="None",
            ), PLANNER_USAGE

        verdicts = list(reviewer_verdicts)

        def spy_reviewer(issue_text, plan, diff, test_output, **kw):
            captured["reviewer_calls"].append({"diff": diff, "test_output": test_output})
            scripted = None if reviewer_unavailable else (
                verdicts.pop(0) if verdicts else "approve")
            if scripted == "budget_exhausted":
                return budget_refusal(issue_text, plan, diff, test_output)
            if kw.get("budget") is not None:
                kw["budget"].record(REVIEWER_USAGE, 0.5)
            if reviewer_unavailable or scripted == "unavailable":
                # What run_reviewer() returns when the provider is down.
                return ReviewerOutput(
                    verdict="approve",
                    summary="Review skipped due to provider error: API is down",
                    confidence="low",
                    review_status="unavailable",
                ), REVIEWER_USAGE
            verdict = scripted
            concerns = [] if verdict == "approve" else ["handle the empty page case"]
            # reviewer_testable lets a test exercise the concern-audit path:
            # a concern marked testable obliges the Coder to add a regression
            # test, and the orchestrator checks the suite actually grew.
            testable = list(concerns) if (reviewer_testable and concerns) else []
            return ReviewerOutput(
                verdict=verdict,
                concerns=concerns,
                testable_concerns=testable,
                confidence="high",
                summary=f"verdict={verdict}",
            ), REVIEWER_USAGE

        # Transparent spy: every orchestrator test run (baseline and
        # verification) still executes, and records where it was sent. A
        # second pipeline() in the same test wraps the real function, not the
        # first run's spy.
        real_run_test_suite = getattr(loop_mod.run_test_suite, "harness_real",
                                      loop_mod.run_test_suite)

        def spy_run_test_suite(workspace, sandbox=None,
                               timeout=loop_mod.RUN_TESTS_TIMEOUT):
            where = "host" if sandbox is None else "sandbox"
            captured["events"].append(f"run_test_suite:{where}")
            captured["test_suite_runs"].append(
                {"workspace": str(workspace), "sandbox": sandbox})
            return real_run_test_suite(workspace, sandbox=sandbox, timeout=timeout)

        spy_run_test_suite.harness_real = real_run_test_suite

        import workers.tasks as wt

        # Transparent as well: the real staging and diff, logged in "events"
        # so a test can tell what happened before each capture.
        real_capture_diff = getattr(wt._capture_diff, "harness_real", wt._capture_diff)

        def spy_capture_diff(workspace):
            captured["events"].append("capture_diff")
            return real_capture_diff(workspace)

        spy_capture_diff.harness_real = real_capture_diff

        def fake_sandbox(workspace, **kw):
            sb = FakeSandbox(workspace, output=sandbox_output,
                             start_error=sandbox_start_error,
                             freeze_error=sandbox_freeze_error,
                             events=captured["events"])
            captured["sandboxes"].append(sb)
            return sb

        class RecordingClient(FakeClient):
            def __init__(self, *a, **k):
                self.comments = captured["comments"]

        mp = self._mp
        mp.setattr(gh, "GitHubClient", RecordingClient)
        mp.setattr(gh, "clone", fake_clone)
        mp.setattr(gh, "submit_changes", fake_submit)
        mp.setattr(retrieval_mod, "index_repo", spy_index)
        mp.setattr(retrieval_mod, "drop_repo", spy_drop)
        mp.setattr(planner_mod, "run_planner", spy_planner)
        mp.setattr(reviewer_mod, "run_reviewer", spy_reviewer)
        mp.setattr(loop_mod, "get_provider_for_role",
                   lambda *a, **k: FakeProvider(coder_calls))
        mp.setattr(loop_mod, "run_test_suite", spy_run_test_suite)
        mp.setattr(sandbox_mod, "Sandbox", fake_sandbox)
        mp.setattr(sandbox_mod, "docker_available", lambda *a, **k: docker_up)

        mp.setattr(wt, "WORKSPACE_ROOT", captured["workspace_root"])
        mp.setattr(wt, "VERIFY_TESTS", bool(verify_tests))
        mp.setattr(wt, "_capture_diff", spy_capture_diff)
        # The allowlist the test asks for, never the environment's or .env's
        # (raising=False, as for the guard settings below).
        mp.setattr(wt, "AGENT_REPO_ALLOWLIST", set(repo_allowlist), raising=False)

        # The unsandboxed-run guard sees only what the test asks for, never
        # this machine's own Docker socket or DOCKER_HOST, nor .env's flag.
        # raising=False: against an orchestrator without the guard, tests fail
        # on the behaviour; tests/test_orchestrator_hardening.py pins the names.
        if docker_reachable not in (False, "socket", "docker_host"):
            raise ValueError(f"docker_reachable={docker_reachable!r}")
        socket_path = self._tmp / f"{name}-docker.sock"
        if docker_reachable == "socket":
            socket_path.write_text("")   # a file this process may read and write
        mp.setattr(wt, "DOCKER_SOCKET", str(socket_path), raising=False)
        if docker_reachable == "docker_host":
            mp.setenv("DOCKER_HOST", "tcp://docker.invalid:2375")
        else:
            mp.delenv("DOCKER_HOST", raising=False)
        mp.setattr(wt, "ALLOW_UNSANDBOXED_RUNS", bool(allow_unsandboxed), raising=False)

        # .run() executes the task body synchronously — no broker needed.
        result = wt.run_issue.run("octo/test", 42, use_sandbox, run_id)
        return result, captured


@pytest.fixture
def pipeline(monkeypatch):
    """Yields a Harness bound to a fresh in-memory database and temp directory."""
    from db.session import _get_engine, _get_session_factory, init_db, reset_singletons

    tmpdir = tempfile.TemporaryDirectory()

    reset_singletons()
    _get_engine("sqlite:///:memory:")
    _get_session_factory("sqlite:///:memory:")
    init_db()

    yield Harness(Path(tmpdir.name), monkeypatch)

    reset_singletons()
    tmpdir.cleanup()
