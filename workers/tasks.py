"""
workers/tasks.py
The orchestrator — a single Celery task that drives the full issue→PR pipeline.

It glues the components together. In outline, on the happy path (run_issue's
numbered stage comments have the detail):

    issue → clone (token never stored) → create_branch → start sandbox†
          → known locations + repo map + index_repo → baseline test run*
          → Planner → Coder (ReActAgent.run_with_plan) → verification run*
          → Reviewer (up to MAX_REVIEW_ROUNDS reviews; between them, requested
            changes re-run the Coder via ReActAgent.run, then verification*)
          → submit_changes (commit → push → PR) → result comment on the issue

    * only while VERIFY_TESTS is on (the default).
    † only with use_sandbox.

The orchestrator runs on the HOST (never inside the sandbox). It calls the
LLM provider from the host, dispatches only test-execution into the sandbox
(when enabled), and interacts with GitHub via the REST client + git helpers.
A repository outside AGENT_REPO_ALLOWLIST, when that is set, is refused
first, as repo_not_allowed, before anything touches it.
The sandbox starts before anything runs the repository's code, so with it
enabled every test run (baseline, the Coder's run_tests, verification)
happens inside it; if it cannot start, the run ends as sandbox_error. So
does a run whose container may still be running when host-side git is about
to stage the workspace (the Reviewer's diff, the commit): it is frozen
first (Sandbox.ensure_frozen), and nothing is committed beside it.
Without it those runs happen in the worker itself, so a run without the
sandbox is refused before the clone, as sandbox_required, while the worker
can reach a Docker daemon (that daemon is root on its host), unless
ALLOW_UNSANDBOXED_RUNS is set.

Persistence and idempotency:
    - Every run is persisted to PostgreSQL (`runs` table).
    - Every ReAct step is written incrementally (`run_steps` table).
    - Idempotency guard: a second webhook for the same (repo, issue_number)
      while a run is active is silently skipped.

Run a worker:
    celery -A workers worker --loglevel=info

Enqueue programmatically:
    from workers.tasks import run_issue
    result = run_issue.delay("owner/repo", 42)
    print(result.get(timeout=300))

Offline self-test (no Redis, no API key):
    python -m workers.tasks
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Load .env early (same pattern as agent/loop.py).
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

from . import app  # the Celery app from workers/__init__.py 

log = logging.getLogger("workers.tasks")

# ── configuration ────────────────────────────────────────────────────────────

WORKSPACE_ROOT = Path(os.getenv("WORKSPACE_ROOT", "/var/agent/workspaces"))
COMMENT_ON_START = os.getenv("COMMENT_ON_START", "true").lower() in ("1", "true", "yes")
MAX_WALLCLOCK_S = int(os.getenv("MAX_WALLCLOCK_S", "1800"))

# Independent verification gate: the orchestrator runs the suite itself — once
# after the clone (baseline) and again after each completed Coder pass
# (verification) — and compares each verification run with the baseline.
# "The Coder says the tests pass" and "the tests pass" are different facts;
# this makes the PR carry the second one. Costs up to three extra pytest runs
# per issue with the default MAX_REVIEW_ROUNDS=2; disable for speed with
# VERIFY_TESTS=false.
VERIFY_TESTS = os.getenv("VERIFY_TESTS", "true").lower() in ("1", "true", "yes")


def _envflag(name: str, default: str = "false") -> bool:
    """A boolean setting, parsed as app/main.py parses its flags."""
    return (os.getenv(name, default) or "").strip().lower() in ("1", "true", "yes", "on")


def _env(name: str) -> str:
    """A setting, a blank value read as unset (as agent.providers reads them)."""
    return (os.getenv(name) or "").strip()


def _parse_allowlist(value: str | None) -> set[str]:
    """The "owner/repo" slugs of a comma-separated AGENT_REPO_ALLOWLIST, read
    as app/main.py reads it: blanks dropped, so an empty value is no
    allowlist."""
    return {r.strip() for r in (value or "").split(",") if r.strip()}


# The repositories this deployment may work on; empty means any. app/main.py
# refuses others before it enqueues a run, and the worker checks again: Redis
# accepts tasks from whatever can reach it (compose gives it no password),
# which with the sandbox off includes the repository code this worker runs.
AGENT_REPO_ALLOWLIST = _parse_allowlist(os.getenv("AGENT_REPO_ALLOWLIST"))


# Without the sandbox, the repository's tests (and whatever the Coder wrote,
# steered by the issue text) run in the worker itself, with every credential
# it holds. If the worker can also reach a Docker daemon, that code can drive
# it, and the daemon is root on its host. So a run without the sandbox is
# refused while a daemon is reachable (_docker_access), unless the operator
# sets this; app/main.py reads the same flag for POST /runs opting out of the
# sandbox while USE_SANDBOX is on.
ALLOW_UNSANDBOXED_RUNS = _envflag("ALLOW_UNSANDBOXED_RUNS")

# Where the Docker socket is mounted in the worker (docker-compose.yml).
DOCKER_SOCKET = "/var/run/docker.sock"


def _docker_access() -> str | None:
    """How this worker could reach a Docker daemon, or None if it cannot.

    The socket counts when this process may read and write it (os.access
    uses its real uid and groups, so compose's group_add counts). DOCKER_HOST
    counts whenever it is set: it names a daemon this worker is set up to
    use, and host-side test runs inherit it (the scrubbed environment keeps
    it). Nothing is probed, so a socket or address whose daemon happens to be
    down still counts."""
    if os.access(DOCKER_SOCKET, os.R_OK | os.W_OK):
        return f"{DOCKER_SOCKET} is readable and writable"
    if (os.getenv("DOCKER_HOST") or "").strip():
        return "DOCKER_HOST is set"
    return None


# ── database helpers ─────────────────────────────────────────────────────────

def _persist_step(session, run_id, step_n, step_data, agent_name: str = "coder"):
    """Write one ReAct step to the run_steps table (incremental).

    Called after each agent step so a crashed run still has partial trace.
    agent_name tags the row as 'planner', 'coder', or 'reviewer'.

    The key is "tools" — that is what ReActAgent.run() puts in each step dict.
    This used to read "tool_calls", a key the loop never sets, so run_steps.tools
    was NULL for every Coder step ever recorded and the trace table was hollow.
    """
    try:
        from db.models import RunStep
        tools_json = None
        if step_data.get("tools"):
            tools_json = [
                {
                    "name": tc.get("name", ""),
                    "args": tc.get("args", {}),
                    "result": str(tc.get("result", ""))[:2000],
                    "is_error": tc.get("is_error", False),
                }
                for tc in step_data["tools"]
            ]

        step = RunStep(
            run_id=run_id,
            n=step_n,
            agent_name=agent_name,
            stop_reason=step_data.get("stop_reason"),
            text=(step_data.get("text") or "")[:5000],
            input_tokens=step_data.get("input_tokens", 0),
            output_tokens=step_data.get("output_tokens", 0),
            tools=tools_json,
        )
        session.add(step)
        session.commit()
    except Exception as e:
        log.warning("DB step persist failed (non-fatal): %s", e)
        try:
            session.rollback()
        except Exception:
            pass


def _persist_agent_step(session, run_id, step_n, agent_name: str, output_dict: dict,
                        usage=None):
    """Persist a single-call agent output (Planner or Reviewer) as a RunStep."""
    try:
        from db.models import RunStep
        import json
        step = RunStep(
            run_id=run_id,
            n=step_n,
            agent_name=agent_name,
            stop_reason="end_turn",
            text=json.dumps(output_dict)[:5000],
            input_tokens=getattr(usage, 'input_tokens', 0) if usage else 0,
            output_tokens=getattr(usage, 'output_tokens', 0) if usage else 0,
            tools=None,
        )
        session.add(step)
        session.commit()
    except Exception as e:
        log.warning("DB agent step persist failed (non-fatal): %s", e)
        try:
            session.rollback()
        except Exception:
            pass


def _resolve_run_id(explicit, task_self) -> uuid.UUID:
    """Decide which UUID this run is recorded under.

    Order: the id the caller passed, then the Celery task id, then a fresh UUID.
    The API passes the same value for both, which is what makes the run_id a
    caller receives resolvable at GET /runs/{id}. The fallbacks keep
    `run_issue.delay(repo, n)` and direct `.run()` calls working.
    """
    if explicit:
        try:
            return uuid.UUID(str(explicit))
        except (ValueError, AttributeError, TypeError):
            log.warning("run_id %r is not a UUID; generating one", explicit)

    try:
        task_id = getattr(getattr(task_self, "request", None), "id", None)
        if task_id:
            return uuid.UUID(str(task_id))
    except (ValueError, AttributeError, TypeError):
        pass   # eager/local invocation, or a non-UUID task id

    return uuid.uuid4()


def _reap_stale_runs(session, repo: str, issue_number: int) -> int:
    """Mark abandoned 'running' rows as 'stale' so a new run can proceed.

    A worker that crashes mid-run leaves its row in 'running' forever. With the
    partial unique index on active runs, such a row would block the issue
    permanently, so anything older than the wall-clock ceiling plus a grace
    margin is presumed dead.

    Returns the number of rows reaped.
    """
    try:
        from db.models import Run
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=MAX_WALLCLOCK_S + 300)
        stale = session.query(Run).filter(
            Run.repo == repo,
            Run.issue_number == issue_number,
            Run.status == "running",
            Run.started_at < cutoff,
        ).all()
        for row in stale:
            log.warning("reaping stale run %s for %s#%d (started %s)",
                        row.id, repo, issue_number, row.started_at)
            row.status = "stale"
            row.error_detail = "abandoned by a crashed worker; reaped"
            row.finished_at = datetime.now(timezone.utc)
        if stale:
            session.commit()
        return len(stale)
    except Exception as e:
        log.warning("stale-run reaping failed (non-fatal): %s", e)
        try:
            session.rollback()
        except Exception:
            pass
        return 0


def _capture_diff(workspace) -> str:
    """Capture the Coder's changes as a diff the Reviewer can actually read.

    Stages first and diffs the index, because a plain `git diff` omits
    untracked files — so any file the Coder *created*, which in the
    Red→Green workflow is normally the new test, would be invisible to a
    Reviewer that is explicitly asked whether a test was added.

    Staging is safe and costs nothing: submit_changes() stages everything
    before committing anyway, and the workspace is deleted at the end of the
    run.

    Host-side git is a trust boundary here: by this point the repo's own
    tests have run against this workspace, in the sandbox or not. So staging
    goes through agent.github.stage_all, as commit_all's does: it removes any
    nested .git first (a repository planted in the workspace, whose own
    config — a filter driver, say — `git add -A` would otherwise run on the
    host) and runs `git add -A` through the hardened _git (no hooks,
    fsmonitor, ext:: transport, user-level attributes or ignore files, nor
    global or system config, and a scrubbed environment). The diff passes
    --no-ext-diff --no-textconv, so no diff command the repository's config
    names runs either. If stage_all refuses (a nested .git it could not
    remove), nothing is staged and the Reviewer gets no diff; commit_all
    will refuse the same way.

    Objects are read with replace refs ignored (--no-replace-objects). With
    the sandbox off, a test can add a replace ref (refs/replace) that makes
    HEAD's tree read as another holding a file of its own; the diff would
    then leave that file out while the commit still carried it. The diff is
    taken against HEAD, so it can also miss what a commit something else
    made on the branch changed: run_issue checks the branch itself before
    the commit (_committed_since).
    """
    from agent.github import _git, stage_all   # hardened git helpers
    try:
        stage_all(workspace)
        proc = _git(workspace, "--no-replace-objects", "diff", "--cached",
                    "--no-ext-diff", "--no-textconv")
        return (proc.stdout or "").strip()
    except Exception as e:
        log.warning("could not capture diff for reviewer: %s", e)
        return ""


def _staged_tree(workspace) -> str | None:
    """The id of the tree the workspace's index holds (`git write-tree`), or
    None if git cannot write it.

    Taken once _capture_diff has staged the whole workspace, it names
    exactly what the Reviewer was shown, so _restore_tree can put the
    workspace back to it and _changed_since can tell what changed after."""
    from agent.github import _git   # hardened git helper
    try:
        return _git(workspace, "write-tree").stdout.strip() or None
    except Exception as e:
        log.warning("could not record the reviewed tree: %s", e)
        return None


def _restore_tree(workspace, tree: str | None) -> bool:
    """Put the workspace back to `tree` (from _staged_tree), undoing every
    edit made since: changed files get their content back, deleted files
    return and created files are removed. Returns False when there is no
    tree (_staged_tree logged why) or git fails (logged here); the workspace
    may then still hold those edits.

    Staging first (stage_all, which removes any nested .git, then the
    hardened `git add -A`) puts created files in the index, so
    `git read-tree --reset -u` removes them along with every other entry
    the tree lacks. A file that only the edits' own .gitignore hid is
    untracked once the tree's .gitignore is back; it is removed too, or
    commit_all would commit a file the Reviewer never saw. Ignored files are
    left alone: nothing commits them. The tree is read with replace refs
    ignored, so what comes back is the recorded tree, not one a test made it
    read as (see _capture_diff)."""
    if not tree:
        return False
    from agent.github import _git, stage_all   # hardened git helpers
    try:
        stage_all(workspace)
        _git(workspace, "--no-replace-objects", "read-tree", "--reset", "-u", tree)
        hidden = _git(workspace, "ls-files", "--others", "--exclude-standard", "-z").stdout
        for rel in filter(None, hidden.split("\0")):
            (Path(workspace) / rel).unlink(missing_ok=True)
        return True
    except Exception as e:
        log.warning("could not restore the workspace to tree %s: %s", tree, e)
        return False


def _changed_since(workspace, tree: str | None) -> list[str] | None:
    """The paths at which the workspace, staged as commit_all will stage it
    (stage_all), differs from `tree` (from _staged_tree); [] when it matches.

    The comparison itself (`git diff-index --cached`) reads only the index
    and git's objects, with replace refs ignored (see _capture_diff). Paths
    come as git prints them with core.quotePath on, whatever the
    repository's config says: ASCII, one per line, and a path holding
    control characters or non-ASCII bytes quoted, those escaped. None when
    it cannot tell (no tree, or git failed; logged); if staging failed,
    commit_all fails the same way."""
    if not tree:
        return None
    from agent.github import _git, stage_all   # hardened git helpers
    try:
        stage_all(workspace)
        out = _git(workspace, "--no-replace-objects", "-c", "core.quotePath=true",
                   "diff-index", "--cached", "--name-only", tree).stdout
    except Exception as e:
        log.warning("could not compare the workspace with the reviewed tree %s: %s",
                    tree, e)
        return None
    return [line for line in out.split("\n") if line]


def _branch_tip(workspace, branch: str) -> str:
    """The commit `branch` points at in the workspace's repository. push()
    sends the branch: normally this commit with the one commit_all adds on
    top of it. Raises GitHubError if git cannot tell."""
    from agent.github import _git   # hardened git helper
    return _git(workspace, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()


def _committed_since(workspace, branch: str, base: str | None) -> list[str] | None:
    """The paths at which the commit `branch` points at now differs from
    `base`, the commit it pointed at when run_issue created it, before any of
    the repository's code ran; [] when the branch has not moved.

    The agent itself commits only in submit_changes, after this is checked,
    so a branch that moved was moved by something else: with the sandbox off,
    a test can commit to the workspace's repository like any git user (the
    sandbox masks its .git). The diff for review is taken against HEAD, and
    _changed_since compares the workspace with the tree that diff came from,
    so either can leave out what such a commit changed; the push still
    carries it. The branch is checked rather than HEAD because the push
    sends the branch, wherever HEAD points. Trees are read with replace refs
    ignored (see _capture_diff), and the plumbing diff-tree lists both paths
    of a rename. Paths come as _changed_since gives them. None when it
    cannot tell (no base, or git failed; logged)."""
    if not base:
        return None
    from agent.github import _git   # hardened git helper
    try:
        tip = _branch_tip(workspace, branch)
        if tip == base:
            return []
        out = _git(workspace, "--no-replace-objects", "-c", "core.quotePath=true",
                   "diff-tree", "-r", "--name-only", base, tip).stdout
    except Exception as e:
        log.warning("could not compare branch %s with the commit it was created "
                    "at (%s): %s", branch, base, e)
        return None
    return [line for line in out.split("\n") if line]


def _run_models() -> tuple[str, str]:
    """(provider, model) for the run row: what the agents are set to call.

    Each role is resolved by agent.providers.resolve_role, as the Planner,
    Coder and Reviewer resolve it when they build their providers, rather
    than read from LLM_PROVIDER / LLM_MODEL: per-role settings override
    those, and the provider guard drops an LLM_MODEL that names another
    provider's model. A value every role shares is recorded as it is; one
    that differs lists each role, e.g. "planner=anthropic,coder=gemini,
    reviewer=gemini". A role that cannot be resolved (an unknown provider
    name, which fails that agent too) is recorded as configured, which
    explains the failure: its provider setting as written (*_PROVIDER, else
    LLM_PROVIDER, else the default), and its *_MODEL, else LLM_MODEL when it
    shares the global provider, else "". The other roles still record what
    they resolve to. A switch to the fallback model during the run is not
    reflected; the run announces it on the issue.
    """
    try:
        from agent.providers import DEFAULT_PROVIDER, ROLES, resolve_role
    except Exception as e:
        log.debug("could not resolve the agents' models for the run row: %s", e)
        return os.getenv("LLM_PROVIDER", "anthropic"), os.getenv("LLM_MODEL", "")

    resolved: dict[str, tuple[str, str]] = {}
    for role in ROLES:
        try:
            resolved[role] = resolve_role(role)
        except Exception as e:
            log.debug("could not resolve the %s's model for the run row: %s", role, e)
            prefix = role.upper()
            global_provider = _env("LLM_PROVIDER") or DEFAULT_PROVIDER
            provider = _env(f"{prefix}_PROVIDER") or global_provider
            model = _env(f"{prefix}_MODEL")
            if not model and provider.lower() == global_provider.lower():
                model = _env("LLM_MODEL")
            resolved[role] = (provider, model)

    def column(i: int) -> str:
        values = {role: pair[i] for role, pair in resolved.items()}
        if len(set(values.values())) == 1:
            return next(iter(values.values()))
        return ",".join(f"{role}={value}" for role, value in values.items())

    return column(0), column(1)


def _sync_budget(result: dict, budget) -> None:
    """Copy the shared Budget's running totals into the result dict.

    All three agents accrue into one Budget, so totals are read straight off it
    rather than accumulated per stage. The previous code did
    `result["steps"] += b.steps` against an already-cumulative Budget, which
    counted the Coder's first round twice.
    """
    result["steps"] = budget.steps
    result["input_tokens"] = budget.total.input_tokens
    result["output_tokens"] = budget.total.output_tokens
    result["cost_usd"] = round(budget.spent_usd, 6)


MAX_REVIEW_ROUNDS = int(os.getenv("MAX_REVIEW_ROUNDS", "2"))


_PYTEST_COUNT_RE = re.compile(
    r"(?:^|\s)(\d+)\s+(passed|failed|error|errors|skipped|xfailed|xpassed)\b")


def _count_tests(pytest_output: str) -> int | None:
    """Total tests pytest accounted for in a run, from its summary line.

    Sums every outcome ("3 passed, 1 failed" → 4), because the number that
    matters for concern auditing is how many test cases EXIST, not how many
    are green. Returns None when no summary is parseable (timeout, crash,
    collection error) — the caller must treat that as "unknown", never as
    zero, or a broken run would masquerade as "no tests added".
    """
    if not pytest_output:
        return None
    matches = _PYTEST_COUNT_RE.findall(pytest_output)
    if not matches:
        return None
    return sum(int(n) for n, _ in matches)


def _audit_concerns(review, tests_before: int | None,
                    tests_after: int | None) -> dict:
    """Check mechanically whether the Reviewer's testable concerns produced
    tests, and classify the outcome.

    This closes the gap where a concern was 'addressed' by assertion only: the
    Reviewer flags an unhandled edge case, the Coder says it handled it, the
    suite passes — but the suite never gained a case for it, so nothing was
    verified. Comparing the suite's test count across the review round is
    deterministic, cheap, and needs no extra model call.

    It proves that tests were ADDED, not that they cover the specific concern
    — that would need each new test run against the pre-fix code. Wording in
    the PR is kept accordingly modest.

    verdict:
      not_applicable  — no testable concerns were raised
      unknown         — test counts unavailable (timeout/crash): cannot judge
      tests_added     — the suite grew; concerns plausibly covered
      no_tests_added  — testable concerns raised and the suite did NOT grow
    """
    testable = list(getattr(review, "testable_concerns", []) or [])
    if not testable:
        verdict = "not_applicable"
    elif tests_before is None or tests_after is None:
        verdict = "unknown"
    elif tests_after > tests_before:
        verdict = "tests_added"
    else:
        verdict = "no_tests_added"
    return {
        "verdict": verdict,
        "testable_concerns": testable,
        "tests_before": tests_before,
        "tests_after": tests_after,
        "tests_delta": (tests_after - tests_before
                        if tests_before is not None and tests_after is not None
                        else None),
    }


def _run_verification(workspace, sandbox, baseline_exit: int | None) -> dict:
    """Run the suite independently and interpret the result against baseline.

    Returns {"exit_code", "output", "verdict"} with verdict one of:
      passed               — suite green after the change
      no_tests             — pytest collected nothing (exit 5)
      failed_regression    — red now, was green at baseline: the change broke it
      failed_preexisting   — red now, was already red at baseline
      failed               — red now, no baseline to compare against
      error                — the verification run itself could not execute
    """
    from agent.loop import run_test_suite
    exit_code, output = run_test_suite(workspace, sandbox=sandbox)
    if exit_code == 0:
        verdict = "passed"
    elif exit_code == 5:
        verdict = "no_tests"
    elif exit_code == -1:
        verdict = "error"
    elif baseline_exit == 0:
        verdict = "failed_regression"
    elif baseline_exit is not None and baseline_exit > 0:
        verdict = "failed_preexisting"
    else:
        verdict = "failed"
    return {"exit_code": exit_code, "output": output, "verdict": verdict,
            "test_count": _count_tests(output)}


# ═════════════════════════════════════════════════════════════════════════════
# The orchestrator task
# ═════════════════════════════════════════════════════════════════════════════

@app.task(
    bind=True,
    name="workers.run_issue",
    time_limit=MAX_WALLCLOCK_S,
    soft_time_limit=MAX_WALLCLOCK_S - 60,  # graceful shutdown 60s before hard kill
    acks_late=True,
)
def run_issue(
    self,
    repo: str,
    issue_number: int,
    use_sandbox: bool = False,
    run_id: str | None = None,
) -> dict:
    """Execute the full issue→PR pipeline for a single GitHub issue.

    This is the only Celery task. One invocation = one autonomous run.
    Returns a result dict with status, cost, PR URL (if any), and trace.

    Persists the run and each step to PostgreSQL for durable observability.
    The DB writes are best-effort — a DB failure does not prevent the agent
    from doing its work.

    Parameters
    ----------
    repo : str
        The "owner/repo" slug (e.g. "octo-org/widget"). When
        AGENT_REPO_ALLOWLIST is set and does not name it, the run ends as
        repo_not_allowed before anything touches the repository.
    issue_number : int
        The GitHub issue number to resolve.
    use_sandbox : bool
        If True, every test run (baseline, the Coder's run_tests,
        verification) happens inside a hardened Docker container, started
        once the clone and branch exist. Requires a running Docker daemon and a
        pre-built sandbox image; if the container cannot start, the run ends
        as sandbox_error before any of the repository's code has run. It also
        ends as sandbox_error, with nothing committed or pushed, if the
        container cannot be frozen or stopped before host-side git stages
        the workspace.
    run_id : str, optional
        The UUID this run is recorded under. The API mints it and passes it as
        BOTH this argument and Celery's `task_id`, so the id a caller is handed
        resolves in the database *and* in the Celery result backend. Previously
        the task minted its own UUID, so the id returned by the API could never
        match a `runs` row and the read endpoints were unreachable. Falls back
        to the Celery task id, then to a fresh UUID, so a bare
        `run_issue.delay(repo, n)` still works.
    """
    # Lazy imports — heavy deps (LLM SDKs, sentence-transformers, chromadb)
    # should only load inside the worker, not when the Celery app starts.
    from agent.github import (
        GitHubClient,
        GitHubError,
        Issue,
        branch_for_issue,
        clone,
        create_branch,
        submit_changes,
    )
    from agent.loop import Budget, ReActAgent, RunResult
    from agent.providers import ProviderError, get_provider

    run_id = _resolve_run_id(run_id, self)
    run_id_str = str(run_id)
    workspace: Path | None = None
    sandbox = None
    client = GitHubClient()

    result = {
        "run_id": run_id_str,
        "repo": repo,
        "issue_number": issue_number,
        "status": "error",
        "steps": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "pr_number": None,
        "pr_url": None,
        "error": None,
        "final_text": "",
    }

    # ── Open the DB session and insert the run row ────────────────────────
    # The `runs` table is append-only: every attempt inserts a NEW row, so a
    # re-run never overwrites the previous attempt's record or orphans its
    # run_steps. Idempotency comes from the partial unique index on active runs
    # rather than from mutating rows in place.
    db_session = None
    run_db = None
    try:
        from sqlalchemy.exc import IntegrityError

        from db.models import Run
        # We manage the session manually (not via context manager) because
        # we need it open across the whole pipeline for incremental writes.
        from db.session import _get_session_factory
        db_session = _get_session_factory()()

        # Clear out runs abandoned by a crashed worker; otherwise their
        # 'running' row would block this issue forever.
        _reap_stale_runs(db_session, repo, issue_number)

        # Idempotency: is another run already active for this issue?
        active = db_session.query(Run).filter_by(
            repo=repo, issue_number=issue_number, status="running",
        ).first()

        if active:
            log.info("[%s] skipping — a run is already active for %s#%d (run %s)",
                     run_id_str, repo, issue_number, active.id)
            result["status"] = "skipped_duplicate"
            result["error"] = f"run {active.id} is already active"
            db_session.close()
            return result

        run_provider, run_model = _run_models()
        run_db = Run(
            id=run_id,
            repo=repo,
            issue_number=issue_number,
            status="running",
            # Cut to the columns' widths: a per-role list can outgrow them,
            # and PostgreSQL rejects an over-long value, which would leave the
            # run with no row at all.
            provider=run_provider[:Run.provider.type.length],
            model=run_model[:Run.model.type.length],
        )
        try:
            db_session.add(run_db)
            db_session.commit()
            log.info("[%s] inserted run row for %s#%d", run_id_str, repo, issue_number)
        except IntegrityError:
            # Lost the race: another worker inserted its 'running' row between
            # our SELECT above and this INSERT. The partial unique index is the
            # arbiter, so no application-level lock is needed — we simply
            # stand down.
            db_session.rollback()
            log.info("[%s] skipping — lost the insert race for %s#%d",
                     run_id_str, repo, issue_number)
            result["status"] = "skipped_duplicate"
            result["error"] = "another run for this issue started concurrently"
            db_session.close()
            return result

    except Exception as e:
        log.warning("[%s] DB setup failed (non-fatal, continuing without DB): %s", run_id_str, e)
        run_db = None
        if db_session:
            try:
                db_session.rollback()
            except Exception:
                pass

    try:
        # ── 0. Only repositories this deployment allows ──────────────────
        # app/main.py refuses the others before enqueueing, but a task can
        # reach Redis without the API (see AGENT_REPO_ALLOWLIST above). So it
        # is refused here before anything touches the repository: no issue
        # fetch, clone or model call, and no comment on the issue, which would
        # itself be a write to a repository the operator did not allow.
        if AGENT_REPO_ALLOWLIST and repo not in AGENT_REPO_ALLOWLIST:
            result["status"] = "repo_not_allowed"
            result["error"] = (f"repository {repo!r} is not in AGENT_REPO_ALLOWLIST; "
                               f"nothing was done")
            log.error("[%s] %s", run_id_str, result["error"])
            return result

        # Step counter shared across all agents so step numbers are globally unique.
        _global_step_n = 0

        # ONE budget for the whole run. Planner, Coder, and Reviewer all accrue
        # into it, so the caps in .env bound the run's *total* spend rather than
        # just the Coder's, and the totals are read straight off it at the end
        # instead of being summed per stage.
        budget = Budget()
        # ── 1. Fetch the issue ────────────────────────────────────────────
        log.info("[%s] fetching issue %s#%d", run_id_str, repo, issue_number)
        try:
            issue = client.get_issue(repo, issue_number)
        except GitHubError as e:
            result["status"] = "github_error"
            result["error"] = f"could not fetch issue: {e}"
            log.error("[%s] %s", run_id_str, result["error"])
            return result

        # Update the run row with issue title.
        if run_db and db_session:
            try:
                run_db.issue_title = issue.title
                db_session.commit()
            except Exception:
                try:
                    db_session.rollback()
                except Exception:
                    pass

        from agent.planner import run_planner
        from agent.reviewer import build_feedback_task, run_reviewer
        from agent.schemas import PlannerOutput, ReviewerOutput

        # ── 1b. Acknowledge immediately ──────────────────────────────────
        # Posted BEFORE the clone and index, which together take a while. The
        # plan comment cannot appear until the Planner has actually read the
        # code, so without this the issue sits silent long enough to look
        # broken. Cheap, and it is the first signal a human gets.
        def _say(body: str) -> None:
            """Comment on the issue. Never let a comment failure affect a run."""
            try:
                client.comment_on_issue(repo, issue_number, body)
            except Exception as e:
                log.warning("[%s] could not comment: %s", run_id_str, e)

        def _announce_model_switch(agent_name, old_model, new_model, reason):
            """Surface a mid-run model swap on the issue.

            Passed to the Planner and Coder as `on_model_switch`. They know
            nothing about GitHub — this keeps that knowledge in the orchestrator
            while still making a silent degradation visible to whoever is
            watching the issue.
            """
            _say(
                f"⚠️ **{agent_name}: switching models.**\n\n"
                f"`{old_model}` is unavailable — {reason}\n\n"
                f"Retrying on `{new_model}`. This may affect quality, and the "
                f"PR will note it if anything looks off."
            )

        def _sandbox_frozen() -> bool:
            """Called before host-side git stages the workspace
            (_capture_diff, _restore_tree, and submit_changes, which commits):
            with a sandbox, nothing in it may run beside that, so it is frozen
            first (Sandbox.ensure_frozen). Returns False, with the run set to
            end as sandbox_error, if the container may still be running; the
            caller then returns without staging, committing or pushing, and
            the cleanup below tries again to remove the container."""
            if sandbox is None:
                return True
            from agent.sandbox import SandboxError
            try:
                sandbox.ensure_frozen()
            except SandboxError as e:
                result["status"] = "sandbox_error"
                result["error"] = f"sandbox could not be stopped: {e}"
                log.error("[%s] %s", run_id_str, result["error"])
                return False
            return True

        # ── 1a. No host-side test runs next to a Docker daemon ───────────
        # Without the sandbox, every test run below (the baseline, the
        # Coder's run_tests, verification) executes the repository's code in
        # this worker, where it could drive any Docker daemon the worker can
        # reach — root on that daemon's host. Refused before the
        # acknowledgement, the clone or any model call, so a refused run
        # costs nothing; ALLOW_UNSANDBOXED_RUNS is the operator's opt-in.
        if not use_sandbox:
            docker_access = _docker_access()
            if docker_access and not ALLOW_UNSANDBOXED_RUNS:
                result["status"] = "sandbox_required"
                result["error"] = (
                    f"refused to run without the sandbox: the worker can reach "
                    f"a Docker daemon ({docker_access}), and the repository's "
                    f"tests would run in the worker, able to control the host "
                    f"through it. Run with the sandbox (USE_SANDBOX=true), or "
                    f"set ALLOW_UNSANDBOXED_RUNS=true to allow such runs."
                )
                log.error("[%s] %s", run_id_str, result["error"])
                _say(
                    "🤖 Agent finished with status **sandbox_required** — "
                    "nothing was run.\n\n"
                    "Reason: this run has the sandbox off, and this deployment "
                    "does not run a repository's tests outside the sandbox while "
                    "the worker can reach a Docker daemon. An operator can turn "
                    "the sandbox on (USE_SANDBOX=true) or allow such runs "
                    "(ALLOW_UNSANDBOXED_RUNS=true).\n\n"
                    f"*(run `{run_id_str}`)*"
                )
                return result
            if docker_access:
                log.warning("[%s] running without the sandbox although the "
                            "worker can reach a Docker daemon (%s): "
                            "ALLOW_UNSANDBOXED_RUNS is set", run_id_str, docker_access)

        if COMMENT_ON_START:
            _say(
                "👋 **Got it — I'm on this.**\n\n"
                "Cloning the repository and indexing the codebase now, then my "
                "Planner will work out what needs to change. I'll post its "
                "analysis here shortly, then open a PR.\n\n"
                f"*(run `{run_id_str}`)*"
            )

        # ── 2. Clone ─────────────────────────────────────────────────────
        workspace = WORKSPACE_ROOT / run_id_str / "repo"
        log.info("[%s] cloning %s into %s", run_id_str, repo, workspace)
        try:
            clone(repo, workspace)
        except GitHubError as e:
            result["status"] = "github_error"
            result["error"] = f"clone failed: {e}"
            log.error("[%s] %s", run_id_str, result["error"])
            return result

        # ── 3. Create branch ─────────────────────────────────────────────
        branch = branch_for_issue(issue_number)
        log.info("[%s] creating branch %s", run_id_str, branch)
        try:
            base = create_branch(workspace, branch)
            # The commit the branch starts at, read before anything runs the
            # repository's code: step 10 checks the branch against it.
            base_head = _branch_tip(workspace, branch)
        except GitHubError as e:
            result["status"] = "github_error"
            result["error"] = f"branch creation failed: {e}"
            log.error("[%s] %s", run_id_str, result["error"])
            return result

        # Update branch in DB.
        if run_db and db_session:
            try:
                run_db.branch = branch
                db_session.commit()
            except Exception:
                try:
                    db_session.rollback()
                except Exception:
                    pass

        # ── 3b. (Optional) Start sandbox ─────────────────────────────────
        # Before anything executes the repository's code. With use_sandbox,
        # every test run (the baseline in 4b, the Coder's run_tests, the
        # verification runs in 8b) happens in this one container and none in
        # the worker, and the baseline shares an environment with the runs it
        # is compared against. If the sandbox cannot start, the run ends here
        # as sandbox_error; nothing falls back to the host. (This used to be
        # step 7, after the Planner, which left the baseline running in the
        # worker even with the sandbox on.)
        if use_sandbox:
            log.info("[%s] starting hardened sandbox", run_id_str)
            try:
                from agent.sandbox import Sandbox, SandboxError, docker_available
                if not docker_available():
                    result["status"] = "sandbox_error"
                    result["error"] = "Docker daemon is not reachable"
                    log.error("[%s] %s", run_id_str, result["error"])
                    return result
                sandbox = Sandbox(str(workspace))
                sandbox.start()
            except Exception as e:
                result["status"] = "sandbox_error"
                result["error"] = f"sandbox start failed: {e}"
                log.error("[%s] %s", run_id_str, result["error"])
                return result

        # ── 4. Build code context: locations, map, semantic index ────────
        # Three signals, by trust (docs/retrieval.md):
        #   1. KNOWN LOCATIONS — exact file:line parsed from the issue
        #      (tracebacks, named identifiers). Deterministic.
        #   2. REPO MAP — files ranked by structural importance (defs/refs +
        #      personalized PageRank). Works whatever the code is named.
        #   3. Semantic index — similarity search, now a *helper* rather than
        #      the backbone: an indexing failure degrades the run (the agents
        #      still have 1+2 and search_code) instead of killing it. The old
        #      behaviour ended the run as index_error, which made the least
        #      trustworthy signal the only load-bearing one.
        known_locations = ""
        repo_map = ""
        try:
            from agent.localize import extract_locations
            known_locations = extract_locations(issue.to_task(), workspace)
            if known_locations:
                log.info("[%s] issue carries exact locations:\n%s",
                         run_id_str, known_locations)
        except Exception as e:
            log.warning("[%s] localization failed (non-fatal): %s", run_id_str, e)

        try:
            from agent.repomap import build_repo_map
            repo_map = build_repo_map(
                workspace, mention_text=issue.to_task(),
                token_budget=int(os.getenv("REPO_MAP_TOKENS", "1500")),
            )
        except Exception as e:
            log.warning("[%s] repo map failed (non-fatal): %s", run_id_str, e)

        log.info("[%s] indexing codebase for semantic search", run_id_str)
        try:
            from agent import retrieval
            retrieval.index_repo(str(workspace))
        except Exception as e:
            log.warning("[%s] semantic indexing failed (non-fatal — agents "
                        "fall back to the repo map and search_code): %s",
                        run_id_str, e)

        # ── 4b. Baseline test run ─────────────────────────────────────────
        # The suite's state BEFORE the agent touches anything. Verification
        # after the Coder is only meaningful against this: "exit 1 after" is a
        # regression if the baseline was green, and pre-existing breakage if
        # it was already red. It runs where verification will: in the sandbox
        # from step 3b when there is one, otherwise host-side with the
        # scrubbed environment. The agent has not edited anything yet, so
        # this executes exactly the code the maintainer pushed.
        baseline_exit: int | None = None
        baseline_output = ""
        if VERIFY_TESTS:
            from agent.loop import run_test_suite
            log.info("[%s] baseline test run", run_id_str)
            baseline_exit, baseline_output = run_test_suite(workspace, sandbox=sandbox)
            log.info("[%s] baseline suite exit code: %s", run_id_str, baseline_exit)

        # ── 5. Planner — structured analysis of the issue ─────────────────
        # MUST run after the clone and the index: the Planner retrieves real
        # code for the issue, so `files_to_touch` is grounded in the repository
        # instead of guessed from the issue title. Retrieval is left enabled; a
        # retrieval failure degrades to issue-text-only planning inside
        # run_planner() rather than failing the run.
        plan = PlannerOutput()   # safe empty default
        planner_usage = None
        log.info("[%s] running Planner agent (with codebase retrieval)", run_id_str)
        try:
            plan, planner_usage = run_planner(
                issue.to_task(),
                workspace,
                budget=budget,
                on_model_switch=_announce_model_switch,
                repo_map=repo_map,
                known_locations=known_locations,
            )
            _persist_agent_step(db_session, run_id, _global_step_n, "planner",
                                plan.to_dict(), planner_usage)
            _global_step_n += 1
            # Store planner output on the run row.
            if run_db and db_session:
                try:
                    run_db.planner_output = plan.to_dict()
                    db_session.commit()
                except Exception:
                    try:
                        db_session.rollback()
                    except Exception:
                        pass
        except Exception as e:
            log.warning("[%s] Planner failed (continuing with empty plan): %s", run_id_str, e)

        # ── 6. Post the plan — the follow-up to the acknowledgement ───────
        if COMMENT_ON_START:
            if plan.plan_steps:
                steps_str = "\n".join(f"{i}. {s}" for i, s in
                                      enumerate(plan.plan_steps, 1))
                root_cause = (
                    f"\n\n**Why I think it's happening:**\n{plan.root_cause_hypothesis}"
                    if plan.root_cause_hypothesis else ""
                )
                files_str = (
                    "\n\n**Files I expect to touch:** "
                    + ", ".join(f"`{f}`" for f in plan.files_to_touch)
                    if plan.files_to_touch else ""
                )
                _say(
                    f"🔍 **Here's what I found.**\n\n"
                    f"**What I think you're asking for:**\n{plan.understanding}"
                    f"{root_cause}{files_str}\n\n"
                    f"**My plan:**\n{steps_str}\n\n"
                    f"Writing the code now — I'll open a PR when the tests pass."
                )
            else:
                # The Planner produced nothing usable even after its fallback.
                # Say so rather than posting a confident-looking empty plan —
                # the Coder is about to work without one, and that is worth
                # knowing when reviewing whatever PR appears.
                _say(
                    "🔍 **I couldn't produce a structured plan for this one.**\n\n"
                    "I'll still attempt a fix, working straight from the issue "
                    "text — but treat the resulting PR with extra scepticism, "
                    "and consider rewording the issue to be narrower and more "
                    "specific if the result misses the mark."
                )

        # ── 8. Coder — ReAct agent guided by the plan ────────────────────
        log.info("[%s] starting Coder agent (plan has %d steps)",
                 run_id_str, len(plan.plan_steps))
        try:
            agent = ReActAgent(
                workspace=workspace,
                auto_index=False,   # already indexed in step 4
                sandbox=sandbox,
                budget=budget,      # shared with Planner + Reviewer
                on_model_switch=_announce_model_switch,
            )
            agent_result: RunResult = agent.run_with_plan(
                issue.to_task(), plan, repo_map=repo_map,
                known_locations=known_locations)
        except (ProviderError, ValueError) as e:
            result["status"] = "provider_error"
            result["error"] = f"agent setup/run failed: {e}"
            log.error("[%s] %s", run_id_str, result["error"])
            return result

        _sync_budget(result, budget)
        result["final_text"] = agent_result.final_text[:2000]

        log.info("[%s] Coder finished: %s", run_id_str, agent_result.summary())

        # The best result we can still ship. A later review round may improve on
        # it, but must never destroy it: if a re-run exhausts its budget or
        # errors, its edits are undone and we open a PR from this one rather
        # than discarding the work and deleting the workspace with it in the
        # finally block.
        best_result: RunResult | None = (
            agent_result if agent_result.status == "completed" else None
        )

        # Extract Red/Green test evidence from the Coder's final summary.
        test_evidence = ReActAgent.extract_test_evidence(agent_result.final_text)

        # Persist Coder steps.
        if db_session and run_db:
            for step_data in agent_result.steps:
                _persist_step(db_session, run_id, _global_step_n, step_data, "coder")
                _global_step_n += 1

        # ── 8b. Independent verification ──────────────────────────────────
        # The orchestrator runs the suite itself rather than trusting the
        # Coder's trace: "completed" only means the model stopped, and
        # last_test_output may predate its final edit. The verdict is compared
        # against the baseline from step 4b and shipped in the PR.
        verification: dict | None = None
        if VERIFY_TESTS and best_result is not None:
            log.info("[%s] independent verification run", run_id_str)
            verification = _run_verification(workspace, sandbox, baseline_exit)
            log.info("[%s] verification verdict: %s (exit %s)",
                     run_id_str, verification["verdict"], verification["exit_code"])

        # ── 9. Reviewer — fresh-context audit of the diff ────────────────
        last_review = ReviewerOutput(verdict="approve", summary="No review performed.")
        # A follow-up review round that judged nothing (refused because the
        # budget is spent, a provider error, unusable output): it is kept
        # here for the PR note, and never replaces last_review.
        followup_skipped: ReviewerOutput | None = None
        # A Coder re-run that raised or did not complete: how it ended, for
        # the PR note, and whether its edits were undone (_restore_tree).
        rerun_unfinished: str | None = None
        rerun_undone = False
        # The tree whose diff the Reviewer was last given (_staged_tree, right
        # after each _capture_diff): what the PR describes.
        captured_tree: str | None = None
        if best_result is not None:
            # Staged diff, so files the Coder CREATED (typically the new test)
            # are visible to the Reviewer, and the real run_tests output rather
            # than the Coder's prose summary. When the independent verification
            # ran, its output supersedes the Coder's trace — it is guaranteed to
            # postdate the final edit. The diff is taken after that run (step
            # 8b), so whatever it changed in the workspace is in the diff too.
            if not _sandbox_frozen():
                return result
            diff_text = _capture_diff(workspace)
            captured_tree = _staged_tree(workspace)
            test_output = agent.last_test_output
            if verification is not None:
                test_output = (
                    f"[independent verification: {verification['verdict']}, "
                    f"exit {verification['exit_code']}]\n{verification['output']}"
                )

            # Test-count bookkeeping for the concern audit: how many test
            # cases existed when the Reviewer raised its concerns, versus
            # after the Coder's feedback round.
            concern_audit: dict | None = None
            tests_at_review = (verification or {}).get("test_count")

            for review_round in range(MAX_REVIEW_ROUNDS):
                log.info("[%s] running Reviewer (round %d/%d)",
                         run_id_str, review_round + 1, MAX_REVIEW_ROUNDS)
                try:
                    review, rev_usage = run_reviewer(
                        issue.to_task(), plan, diff_text, test_output,
                        budget=budget,
                        on_model_switch=_announce_model_switch,
                    )
                    # Every round goes into the trace, a refused one included.
                    _persist_agent_step(db_session, run_id, _global_step_n,
                                        "reviewer", review.to_dict(), rev_usage)
                    _global_step_n += 1
                    _sync_budget(result, budget)
                except Exception as e:
                    log.warning("[%s] Reviewer failed (skipping): %s", run_id_str, e)
                    break

                if review_round > 0 and not review.was_reviewed:
                    # The previous round reviewed the change and asked for
                    # more; this one judged nothing. Replacing that review
                    # would make the PR call a reviewed change unreviewed and
                    # drop its concerns and their audit, so it stays the
                    # review of record (PR body, runs.reviewer_output), and
                    # the PR says the Coder's latest edits went unreviewed.
                    followup_skipped = review
                    log.warning("[%s] follow-up review did not happen (%s) — "
                                "keeping round %d's review", run_id_str,
                                review.summary, review_round)
                    break

                last_review = review
                # Update reviewer output on the run row.
                if run_db and db_session:
                    try:
                        run_db.reviewer_output = last_review.to_dict()
                        db_session.commit()
                    except Exception:
                        try:
                            db_session.rollback()
                        except Exception:
                            pass

                if last_review.approved:
                    log.info("[%s] Reviewer approved (round %d)",
                             run_id_str, review_round + 1)
                    break

                if review_round < MAX_REVIEW_ROUNDS - 1:
                    # Re-run the Coder with reviewer feedback.
                    log.info("[%s] Reviewer requested changes — re-running Coder",
                             run_id_str)
                    # Hand the Coder its own prior work — the re-run starts from
                    # an empty message history.
                    feedback_task = build_feedback_task(
                        issue.to_task(), plan, last_review,
                        prior_diff=diff_text,
                        prior_summary=best_result.final_text if best_result else "",
                    )
                    # What this round reviewed and verification checked: the
                    # tree _capture_diff staged (captured_tree). A re-run that
                    # stops part-way leaves its edits on disk, where
                    # submit_changes would commit them under the earlier
                    # pass's summary, verification and review; they are
                    # undone instead.
                    reviewed_tree = captured_tree
                    reviewed_deviations = len(getattr(agent, "plan_deviations", []))
                    try:
                        rerun: RunResult = agent.run(feedback_task)
                    except Exception as e:
                        log.warning("[%s] Coder re-run raised (%s) — undoing its "
                                    "edits and keeping the previous completed "
                                    "result", run_id_str, e)
                        rerun_unfinished = "it raised an error"
                        if not _sandbox_frozen():
                            return result
                        rerun_undone = _restore_tree(workspace, reviewed_tree)
                        break

                    _sync_budget(result, budget)
                    if db_session and run_db:
                        for step_data in rerun.steps:
                            _persist_step(db_session, run_id,
                                          _global_step_n, step_data, "coder")
                            _global_step_n += 1

                    if rerun.status != "completed":
                        # Budget exhausted, refusal, provider error. Its edits
                        # so far were never reviewed or verified: undo them,
                        # so the PR ships the earlier, reviewed fix.
                        log.warning("[%s] Coder re-run ended as '%s' — undoing its "
                                    "edits and keeping the previous completed "
                                    "result", run_id_str, rerun.status)
                        rerun_unfinished = f"it ended as `{rerun.status}`"
                        if not _sandbox_frozen():
                            return result
                        rerun_undone = _restore_tree(workspace, reviewed_tree)
                        break

                    best_result = rerun
                    result["final_text"] = rerun.final_text[:2000]
                    test_evidence = ReActAgent.extract_test_evidence(rerun.final_text)
                    # Refresh test output + diff for the next review round.
                    test_output = agent.last_test_output
                    if VERIFY_TESTS:
                        verification = _run_verification(workspace, sandbox,
                                                         baseline_exit)
                        test_output = (
                            f"[independent verification: {verification['verdict']}, "
                            f"exit {verification['exit_code']}]\n{verification['output']}"
                        )
                        # Did the testable concerns actually produce tests?
                        concern_audit = _audit_concerns(
                            last_review, tests_at_review,
                            verification.get("test_count"))
                        log.info("[%s] concern audit: %s (tests %s → %s)",
                                 run_id_str, concern_audit["verdict"],
                                 concern_audit["tests_before"],
                                 concern_audit["tests_after"])
                        tests_at_review = verification.get("test_count")
                    # The diff after the verification run, as in round 1: that
                    # run executes the repository's tests (and any the Coder
                    # wrote), which can change the workspace, and whatever
                    # they change must be in the diff the Reviewer judges,
                    # not committed unseen.
                    if not _sandbox_frozen():
                        return result
                    diff_text = _capture_diff(workspace)
                    captured_tree = _staged_tree(workspace)
                else:
                    log.warning(
                        "[%s] max review rounds reached with outstanding concerns — "
                        "opening PR with 'needs-human-review' note", run_id_str
                    )

        # ── 10. Submit changes (commit → push → PR) ─────────────────────
        # Gated on best_result, not on the latest attempt: a failed review
        # re-run must not discard an earlier good fix. Committing stages the
        # workspace with host-side git, so the sandbox is frozen first.
        if best_result is not None:
            if not _sandbox_frozen():
                return result
            log.info("[%s] agent completed — submitting changes", run_id_str)
            try:
                pr_title = f"Fix #{issue_number}: {issue.title}"

                # Build rich PR body deterministically from agent outputs
                # (no extra LLM call needed — we already have all the data).
                # Say plainly when review did not actually happen, so an
                # "approved" PR is never confused with an unreviewed one.
                if not last_review.was_reviewed:
                    reviewer_section = (
                        f"\n\n## Reviewer notes\n"
                        f"> ⚠️ **Automated review was UNAVAILABLE for this run** — "
                        f"this PR has not been reviewed. Please review it manually.\n\n"
                        f"Reason: {last_review.summary or 'unknown'}"
                    )
                else:
                    reviewer_section = (
                        f"\n\n## Reviewer notes\n"
                        f"{last_review.summary}  "
                        f"*(confidence: {last_review.confidence})*"
                    )
                    if followup_skipped is not None:
                        if followup_skipped.budget_exhausted:
                            why = ("was skipped because the run budget is "
                                   f"exhausted ({followup_skipped.budget_exhausted})")
                        else:
                            reason = " ".join((followup_skipped.summary or "unknown").split())
                            why = f"produced no usable review (reason: {reason})"
                        reviewer_section += (
                            f"\n\n> ⚠️ **The Coder's latest changes were not "
                            f"reviewed.** The follow-up review {why}. These notes "
                            f"are from the previous round, which reviewed the "
                            f"change before those edits; please check the edits "
                            f"by hand."
                        )
                    if last_review.concerns:
                        # Label honestly. These are the concerns from the last
                        # review round that judged the diff (the final round,
                        # unless a follow-up was skipped as noted above);
                        # nothing here proves any of them was fixed, so the old
                        # "Concerns addressed" heading was a claim the system
                        # never checked. Each concern is now marked with what
                        # IS known about it.
                        testable = set(last_review.testable_concerns or [])
                        audited = (concern_audit or {}).get("verdict")
                        lines_out = []
                        for c in last_review.concerns:
                            if c in testable:
                                if audited == "tests_added":
                                    tag = " — _test coverage was added this round_"
                                elif audited == "no_tests_added":
                                    tag = " — ❗_no test was added for this_"
                                else:
                                    tag = " — _test coverage unverified_"
                            else:
                                tag = " — _not verifiable by test_"
                            lines_out.append(f"- {c}{tag}")
                        heading = ("Concerns raised by the reviewer"
                                   if not last_review.approved
                                   else "Concerns noted (reviewer approved)")
                        reviewer_section += (
                            f"\n\n**{heading}:**\n" + "\n".join(lines_out))

                    if concern_audit and concern_audit["verdict"] == "no_tests_added":
                        n = len(concern_audit["testable_concerns"])
                        reviewer_section += (
                            f"\n\n> ❗ **{n} concern(s) should have gained a regression "
                            f"test and the suite did not grow** "
                            f"({concern_audit['tests_before']} → "
                            f"{concern_audit['tests_after']} tests). The fix may be "
                            f"correct, but nothing here demonstrates it. Please check "
                            f"these cases by hand."
                        )
                    elif concern_audit and concern_audit["verdict"] == "tests_added":
                        reviewer_section += (
                            f"\n\n> ✅ Test count grew {concern_audit['tests_before']} → "
                            f"{concern_audit['tests_after']} while addressing the "
                            f"reviewer's testable concerns. (Confirms tests were added, "
                            f"not that they cover every concern.)"
                        )

                    if not last_review.approved:
                        reviewer_section += "\n\n> ⚠️ Reviewer still had concerns — human review recommended."

                if rerun_unfinished and rerun_undone:
                    reviewer_section += (
                        f"\n\n> ⚠️ The Coder's re-run to address this review "
                        f"stopped before finishing ({rerun_unfinished}), so its "
                        f"edits were undone: this PR holds the change as reviewed."
                    )

                # Plan deviations: files the Coder edited that the Planner did
                # not list. Non-blocking, but a reviewer should see them. An
                # undone re-run's edits are not in the PR, so neither are its.
                deviations = getattr(agent, "plan_deviations", [])
                if rerun_undone:
                    deviations = deviations[:reviewed_deviations]
                if deviations:
                    dev_str = "\n".join(f"- {d}" for d in dict.fromkeys(deviations))
                    reviewer_section += (
                        f"\n\n**Plan deviations** *(files changed outside the "
                        f"Planner's `files_to_touch`)*:\n{dev_str}"
                    )

                # Independent verification: the orchestrator's own suite run,
                # compared against the pre-change baseline. This is evidence
                # the agent did not write — the Red/Green section below is the
                # Coder's own account, this one is ground truth.
                verification_section = ""
                if verification is not None:
                    _VERDICT_LINES = {
                        "passed": "✅ **Test suite PASSES** after this change (independent run by the orchestrator).",
                        "no_tests": "⚠️ pytest collected **no tests** in this repository — nothing to verify against.",
                        "failed_regression": "❌ **REGRESSION: the suite was green before this change and is red after it.** Do not merge without investigation.",
                        "failed_preexisting": "⚠️ The suite fails, but it **already failed before this change** "
                                              f"(baseline exit {baseline_exit}). Failures are pre-existing.",
                        "failed": "❌ The suite fails after this change (no baseline available to compare).",
                        "error": "⚠️ The verification run itself could not execute — treat test claims below as unverified.",
                    }
                    verification_section = (
                        f"## Independent verification\n"
                        f"{_VERDICT_LINES.get(verification['verdict'], verification['verdict'])}\n\n"
                        f"<details><summary>verification output (exit {verification['exit_code']})</summary>\n\n"
                        f"```\n{verification['output'][-2500:]}\n```\n</details>\n\n"
                    )

                # Test evidence section: show Red/Green if available,
                # otherwise fall back to the plan's test_strategy text.
                if test_evidence.get("red") or test_evidence.get("green"):
                    test_section = (
                        f"## Test Evidence\n\n"
                        f"### 🔴 Red (before fix)\n"
                        f"```\n{test_evidence.get('red', 'N/A')}\n```\n\n"
                        f"### 🟢 Green (after fix)\n"
                        f"```\n{test_evidence.get('green', 'N/A')}\n```\n"
                    )
                else:
                    test_section = f"## Tests\n{plan.test_strategy or 'See test results in CI.'}\n"

                # A re-run that stopped part-way and could not be undone: its
                # edits are in the commit, and nothing below describes them.
                unreviewed_edits = ""
                if rerun_unfinished and not rerun_undone:
                    unreviewed_edits = (
                        f"> ⚠️ **This PR also holds edits nobody reviewed or "
                        f"verified.** The Coder's re-run to address the review "
                        f"stopped before finishing ({rerun_unfinished}), and its "
                        f"edits could not be undone. The verification, test "
                        f"evidence and review below all predate them; please "
                        f"check the whole diff by hand.\n\n"
                    )

                def _listed(paths: list[str]) -> str:
                    """Up to ten paths as code spans, then how many more."""
                    # A backquote in a name would end the code span.
                    shown = ", ".join("`" + p.replace("`", "'") + "`"
                                      for p in paths[:10])
                    return shown + (f" and {len(paths) - 10} more"
                                    if len(paths) > 10 else "")

                # commit_all commits the workspace as it is now. That is what
                # the last diff for review showed only if nothing changed it
                # since: in the sandbox nothing can (frozen since that diff),
                # but with the sandbox off a process a test left behind can,
                # and so can a filter driver the tests wrote into .git/config
                # (it runs when git stages). So the staged tree is compared
                # with the one that diff came from, and the PR names any file
                # that differs. Without the sandbox that is no guarantee: both
                # can still change what commit_all stages after this check.
                changed_after_review = ""
                if not (rerun_unfinished and not rerun_undone):
                    changed = _changed_since(workspace, captured_tree) or []
                    if changed:
                        log.warning("[%s] %d file(s) changed after the last diff "
                                    "for review was taken: %s", run_id_str,
                                    len(changed), ", ".join(changed[:20]))
                        changed_after_review = (
                            f"> ⚠️ **This PR holds changes nobody reviewed.** "
                            f"{len(changed)} file(s) changed in the workspace "
                            f"after the last diff for review was taken: "
                            f"{_listed(changed)}. Something was still running "
                            f"there, such as a process a test left behind. The "
                            f"verification, test evidence and review below all "
                            f"predate those changes; please check them by hand.\n\n"
                        )

                # The push sends the branch, which should hold base_head (the
                # commit it was created at) and, on top, the one commit
                # commit_all adds. With the sandbox off, a test can commit to
                # it as well, or move it, and the diff for review is taken
                # against HEAD, so that diff can leave out what such a commit
                # changed, and so can the comparison above. So the branch is
                # checked against base_head too, whatever became of a re-run,
                # and the PR names every file those commits changed. No
                # comparison here follows replace refs, which could make one
                # tree read as another. In the sandbox the workspace's .git is
                # masked, so nothing there can commit. Without it this is no
                # guarantee either: the branch can still move after this
                # check, and code that can write .git can change it in ways
                # these checks do not look for.
                committed_unreviewed = ""
                committed = _committed_since(workspace, branch, base_head) or []
                if committed:
                    log.warning("[%s] branch %s no longer points at the commit it "
                                "was created at (%s); %d file(s) differ: %s",
                                run_id_str, branch, base_head, len(committed),
                                ", ".join(committed[:20]))
                    committed_unreviewed = (
                        f"> ⚠️ **This PR holds commits nobody reviewed.** "
                        f"Something other than the agent committed to this "
                        f"branch, or moved it, while the agent worked on it "
                        f"(a test it ran can, or a process a test left "
                        f"behind), and the diff for review can leave out what "
                        f"those commits change. They changed {len(committed)} "
                        f"file(s): {_listed(committed)}. The review below may "
                        f"not have seen those changes; please check them by "
                        f"hand.\n\n"
                    )

                pr_body = (
                    f"Closes #{issue_number}\n\n"
                    f"## Issue\n{plan.understanding or issue.title}\n\n"
                    f"## Root cause\n{plan.root_cause_hypothesis or 'See diff.'}\n\n"
                    f"## Fix\n{best_result.final_text[:1500]}\n\n"
                    f"{unreviewed_edits}"
                    f"{changed_after_review}"
                    f"{committed_unreviewed}"
                    f"{verification_section}"
                    f"{test_section}"
                    f"{reviewer_section}\n\n"
                    f"---\n"
                    f"*Automated by auto-swe-agent · run `{run_id_str}` · "
                    f"{result['steps']} steps · "
                    f"{result['input_tokens'] + result['output_tokens']} tokens · "
                    f"${result['cost_usd']:.4f}*"
                )

                pr = submit_changes(
                    workspace,
                    repo=repo,
                    branch=branch,
                    base=base,
                    title=pr_title,
                    body=pr_body,
                )
                if pr is not None:
                    result["status"] = "completed"
                    result["pr_number"] = pr.number
                    result["pr_url"] = pr.html_url
                    # False when a re-run adopted the PR an earlier run opened
                    # (submit_changes has rewritten its title and body).
                    result["pr_created"] = pr.created
                    log.info("[%s] PR %s: %s", run_id_str,
                             "opened" if pr.created else "updated", pr.html_url)
                else:
                    # Agent said "completed" but made no file changes.
                    result["status"] = "no_changes"
                    log.info("[%s] agent completed but no changes to commit", run_id_str)
            except GitHubError as e:
                result["status"] = "github_error"
                result["error"] = f"submit failed: {e}"
                log.error("[%s] %s", run_id_str, result["error"])
                return result
        else:
            # Agent didn't complete successfully (budget, refusal, error, etc.)
            result["status"] = agent_result.status
            if agent_result.status not in ("completed", "max_tokens"):
                result["error"] = agent_result.final_text[:500]

        # ── 11. Comment the result back on the issue ─────────────────────
        # Figures come from the shared budget, so they cover all three agents.
        _sync_budget(result, budget)
        _tokens = result["input_tokens"] + result["output_tokens"]
        try:
            if result["pr_url"]:
                verb = "opened" if result.get("pr_created", True) else "updated"
                client.comment_on_issue(
                    repo, issue_number,
                    f"🤖 Pull request {verb}: {result['pr_url']}\n\n"
                    f"*{result['steps']} steps · {_tokens} tokens · "
                    f"${result['cost_usd']:.4f}*"
                )
            elif result["status"] == "no_changes":
                client.comment_on_issue(
                    repo, issue_number,
                    f"🤖 Agent completed analysis but found no code changes needed.\n\n"
                    f"*{result['steps']} steps · ${result['cost_usd']:.4f}*"
                )
            else:
                client.comment_on_issue(
                    repo, issue_number,
                    f"🤖 Agent finished with status **{result['status']}**.\n\n"
                    # `error` is initialised to None, so .get()'s default never
                    # fires — use `or` so a None never gets subscripted. Reachable
                    # whenever the Coder ends as max_tokens, which sets a status
                    # but no error string.
                    f"Reason: {(result.get('error') or 'unknown')[:500]}\n\n"
                    f"*{result['steps']} steps · ${result['cost_usd']:.4f}*"
                )
        except GitHubError as e:
            # Non-fatal: the work is done even if the comment fails.
            log.warning("[%s] could not post result comment: %s", run_id_str, e)

    except Exception as e:
        # Catch-all for truly unexpected errors (import failures, etc.)
        result["status"] = "error"
        result["error"] = f"unexpected error: {e}"
        log.exception("[%s] unexpected error in run_issue", run_id_str)

    finally:
        # ── 12. Cleanup ──────────────────────────────────────────────────
        # Tear down the sandbox if it was started.
        if sandbox is not None:
            try:
                sandbox.close()
            except Exception as e:
                log.warning("[%s] sandbox cleanup failed: %s", run_id_str, e)

        # Drop this run's vectors. The workspace path is unique per run, so
        # without this every run would leave a full copy of the repo's chunks
        # in the worker's in-memory index until the process recycles.
        if workspace is not None:
            try:
                from agent import retrieval as _retrieval
                if _retrieval.drop_repo(str(workspace)):
                    log.info("[%s] dropped vector index for %s", run_id_str, workspace)
            except Exception as e:
                log.warning("[%s] vector index cleanup failed: %s", run_id_str, e)

        # Remove the workspace directory.
        if workspace is not None:
            run_dir = workspace.parent  # {WORKSPACE_ROOT}/{run_id}/
            if run_dir.exists():
                try:
                    shutil.rmtree(run_dir)
                    log.info("[%s] cleaned up workspace %s", run_id_str, run_dir)
                except OSError as e:
                    log.warning("[%s] workspace cleanup failed: %s", run_id_str, e)

        # ── Final DB update ──────────────────────────────────────────────
        if run_db and db_session:
            try:
                run_db.status = result["status"]
                run_db.steps_used = result["steps"]
                run_db.input_tokens = result["input_tokens"]
                run_db.output_tokens = result["output_tokens"]
                run_db.cost_usd = result["cost_usd"]
                run_db.pr_number = result.get("pr_number")
                run_db.pr_url = result.get("pr_url")
                run_db.error_detail = result.get("error")
                run_db.final_text = result.get("final_text", "")[:5000]
                run_db.finished_at = datetime.now(timezone.utc)
                # Persist test evidence if available, with the independent
                # verification verdict alongside the Coder's own Red/Green.
                if 'test_evidence' in dir():
                    _ev = dict(test_evidence or {})
                    if 'verification' in dir() and verification is not None:
                        _ev["verification"] = {
                            "verdict": verification["verdict"],
                            "exit_code": verification["exit_code"],
                            "baseline_exit": baseline_exit,
                            "test_count": verification.get("test_count"),
                        }
                    if 'concern_audit' in dir() and concern_audit is not None:
                        _ev["concern_audit"] = concern_audit
                    run_db.test_evidence = _ev
                db_session.commit()
            except Exception as e:
                log.warning("[%s] final DB update failed: %s", run_id_str, e)
                try:
                    db_session.rollback()
                except Exception:
                    pass
            finally:
                try:
                    db_session.close()
                except Exception:
                    pass

    log.info("[%s] final result: %s", run_id_str, {k: v for k, v in result.items() if k != "final_text"})
    return result


# ═════════════════════════════════════════════════════════════════════════════
# Offline self-test  (no Redis, no API key, no Docker)
# ═════════════════════════════════════════════════════════════════════════════

def _selftest() -> int:
    """Exercise the orchestrator's logic without any external services.

    Creates a temp workspace, mocks the GitHub client and the LLM provider,
    and runs through the pipeline steps to verify wiring. This mirrors the
    self-test pattern in agent/loop.py and agent/github.py.
    """
    import tempfile

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    failures: list[str] = []

    def check(name: str, cond: bool, extra: str = "") -> None:
        status = "ok  " if cond else "FAIL"
        print(f"  [{status}] {name}" + (f" — {extra}" if extra and not cond else ""))
        if not cond:
            failures.append(name)

    print("workers/tasks.py self-test")
    print()

    # ── 1. Verify imports ────────────────────────────────────────────────
    print("imports")
    try:
        from agent.github import (
            GitHubClient,
            GitHubError,
            Issue,
            branch_for_issue,
            clone,
            commit_all,
            configure_identity,
            create_branch,
            has_uncommitted_changes,
            submit_changes,
        )
        check("agent.github imports", True)
    except ImportError as e:
        check("agent.github imports", False, str(e))
        print(f"\nSELF-TEST ABORTED: missing agent.github — {e}")
        return 1

    try:
        from agent.loop import Budget, ReActAgent, RunResult
        from agent.providers import ProviderError
        from agent.providers.base import Usage
        check("agent.loop + providers imports", True)
    except ImportError as e:
        check("agent.loop + providers imports", False, str(e))
        print(f"\nSELF-TEST ABORTED: missing agent.loop/providers — {e}")
        return 1

    # ── 2. Test the pipeline logic (mocked, no network) ──────────────────
    print("pipeline wiring (mocked)")

    # Simulate: create a temp "workspace" that looks like a cloned repo
    # with a change the agent could have made.
    import subprocess
    try:
        subprocess.run(["git", "--version"], capture_output=True, timeout=5)
        git_available = True
    except (FileNotFoundError, subprocess.TimeoutExpired):
        git_available = False

    if git_available:
        with tempfile.TemporaryDirectory() as d:
            ws = Path(d) / "repo"
            ws.mkdir(parents=True)

            # Init a repo so git helpers work.
            subprocess.run(["git", "init", "-q", str(ws)], capture_output=True)
            configure_identity(ws)

            # Create an initial commit (mirrors a real clone).
            (ws / "README.md").write_text("# Test\n", encoding="utf-8")
            commit_all(ws, "initial commit")

            # Create the agent branch.
            base = create_branch(ws, branch_for_issue(99))
            check("branch created", base in ("main", "master"))

            # Simulate the agent editing a file.
            (ws / "fix.py").write_text("x = 42  # fixed\n", encoding="utf-8")
            check("agent edit detected", has_uncommitted_changes(ws))

            # Commit (simulating what submit_changes does internally).
            committed = commit_all(ws, "Fix #99: test fix")
            check("commit succeeded", committed is True)
            check("tree clean after commit", not has_uncommitted_changes(ws))

        # Verify Issue.to_task() produces a good task string.
        issue = Issue(
            repo="owner/test-repo",
            number=99,
            title="Off-by-one in pagination",
            body="The paginate() function skips the last page.",
            labels=["bug"],
            author="tester",
        )
        task = issue.to_task()
        check("to_task has issue number", "#99" in task)
        check("to_task has title", "Off-by-one" in task)
        check("to_task has body", "paginate()" in task)

        # Verify RunResult can be created and summarized.
        result = RunResult(
            status="completed",
            final_text="Fixed the off-by-one.",
            steps=[],
            budget=Budget(steps=5, total=Usage(input_tokens=1000, output_tokens=500), spent_usd=0.05),
        )
        summary = result.summary()
        check("RunResult summary works", "completed" in summary and "0.0500" in summary)
    else:
        print("  [skip] git not on PATH — skipping pipeline tests")

    # ── 3. Verify task registration ──────────────────────────────────────
    print("Celery task registration")
    check("run_issue is a Celery task", hasattr(run_issue, "delay"))
    check("run_issue has correct name", run_issue.name == "workers.run_issue")

    # ── 4. Test DB models (SQLite in-memory) ─────────────────────────────
    print("database persistence (SQLite in-memory)")
    try:
        from db.models import Run, RunStep, WebhookEvent, Base, _utcnow
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        engine = create_engine("sqlite:///:memory:", echo=False)
        Base.metadata.create_all(engine)

        test_run_id = uuid.uuid4()
        with Session(engine) as session:
            run = Run(
                id=test_run_id,
                repo="owner/test-repo",
                issue_number=42,
                status="running",
                provider="gemini",
                model="gemini-3.5-flash",
            )
            session.add(run)
            session.commit()

            # Add a step.
            step = RunStep(
                run_id=test_run_id,
                n=0,
                stop_reason="tool_use",
                text="Let me read the file.",
                input_tokens=500,
                output_tokens=100,
                tools=[{"name": "read_file", "args": {"path": "main.py"},
                        "result": "...", "is_error": False}],
            )
            session.add(step)
            session.commit()

            fetched = session.get(Run, test_run_id)
            check("run persisted to DB", fetched is not None)
            check("step linked to run", len(fetched.steps) == 1)
            check("step tools stored", fetched.steps[0].tools is not None)

            # Test idempotency: update existing run.
            fetched.status = "completed"
            fetched.pr_number = 7
            fetched.finished_at = _utcnow()
            session.commit()
            check("run updated (idempotent)", session.get(Run, test_run_id).status == "completed")

        check("DB persistence works", True)
    except Exception as e:
        check("DB persistence works", False, str(e))

    print()
    if failures:
        print(f"SELF-TEST FAILED: {len(failures)} check(s) failed → {failures}")
        return 1
    print("self-test OK — imports, pipeline wiring, task registration, and DB persistence all work.")
    print("Start Redis + a Celery worker to run a real issue end-to-end.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
