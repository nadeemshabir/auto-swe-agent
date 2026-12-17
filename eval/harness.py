"""
eval/harness.py
End-to-end evaluation harness — the measuring instrument for the whole pipeline.

Why this exists: every architectural claim about this system — "the Planner
helps", "the Reviewer catches bugs", "retrieval matters" — is a hypothesis
until a number is attached to it. This harness attaches the number. The cases,
metrics and planned experiments are described in docs/evaluation.md.

Design (SWE-bench-style, scaled down):

  • A CASE is a directory under eval/cases/<name>/ containing:
        case.json       {"issue": "..."}; the optional "expect_files" (the
                        file holding the bug) and "notes" keys are not read
        repo/           a small buggy repository (its own tests may even pass)
        hidden_tests/   tests the agent NEVER sees; they define "resolved"
  • The harness copies repo/ into a temp git workspace, runs the pipeline
    (Planner → Coder → Reviewer, each stage switchable for ablations), then
    copies hidden_tests/ in and runs ONLY those. Exit 0 = resolved.
  • "The agent says it finished" and "the hidden tests pass" are measured
    separately, so FALSE COMPLETIONS (completed but unresolved) are a
    first-class metric — the failure mode that erodes trust fastest.

Metrics per case: resolved, agent_status, false_completion, steps, tokens,
cost_usd, wall_s, the Reviewer's verdict with its concerns, its calls and a
follow-up round it skipped, a Coder re-run that stopped part-way (its edits
undone), the provider and model each stage ran on, and,
with retrieval, the embedder's identity. The summary aggregates
resolution rate, false-completion rate, and cost per resolved issue (the
number that makes model choices decidable).

Ablations:
    python -m eval.harness                         # full pipeline
    python -m eval.harness --no-planner            # Coder without a plan
    python -m eval.harness --no-reviewer           # skip the review stage
    python -m eval.harness --no-retrieval          # no semantic index
    python -m eval.harness --json results.jsonl    # machine-readable output

Same pipeline as production: run_case() follows run_issue in workers/tasks.py
stage by stage and reuses its functions with the same arguments. The Planner
gets the KNOWN LOCATIONS block and the repo map; the Coder's task carries the
map whether or not the plan has steps; the Reviewer gets the staged diff (files
the Coder created included) and, with VERIFY_TESTS on, the independent
verification output; and requested changes go back to the same Coder, on the
same budget, for up to MAX_REVIEW_ROUNDS reviews.
tests/test_eval_harness_parity.py fails if the Planner's inputs, the Coder's
tasks (its first run and its re-run after a review), or the review loop's
rounds, diffs and verification verdicts drift from run_issue's. It does not
yet compare the issue text and plan the Reviewer gets: the shared pipeline
fixture (tests/conftest.py) does not record them. What still differs
(docs/evaluation.md covers it in more detail):
  • No GitHub, database or PR: the hidden tests decide the outcome.
  • No sandbox: the Coder's run_tests and the verification runs execute on
    the host with the scrubbed environment, as in run_issue with use_sandbox
    off (the default). The hidden tests get the same scrubbed environment.
    run_issue refuses such a run while the worker can reach a Docker daemon
    (unless ALLOW_UNSANDBOXED_RUNS is set); the harness does not check, so
    code the model writes can use whatever Docker access its user has.
  • The baseline and verification runs only feed the Reviewer here, so they
    happen only when it is on (and VERIFY_TESTS is on, the default).
  • When nothing was indexed, or the embedding model cannot load, the
    Planner skips semantic search; run_issue searches anyway and gets
    nothing back.
  • The ablations remove what run_issue always has: --no-planner gives the
    Coder production's empty-plan task (repo map included); --no-retrieval
    builds no index and gives the Coder no retrieve_context tool.

Needs an LLM key for real runs (it drives the live pipeline). The harness
MECHANICS are testable offline with an injected scripted provider — see
tests/test_audit_improvements.py and tests/test_eval_harness_parity.py — so
harness bugs never masquerade as agent results.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

log = logging.getLogger("eval.harness")

CASES_DIR = HERE / "cases"
HIDDEN_TEST_TIMEOUT = 120


# ─────────────────────────────────────────────────────────────────────────────
# Case loading
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class EvalCase:
    name: str
    issue: str
    repo_dir: Path
    hidden_tests_dir: Path

    @classmethod
    def load(cls, case_dir: Path) -> "EvalCase":
        meta = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
        return cls(
            name=case_dir.name,
            issue=meta["issue"],
            repo_dir=case_dir / "repo",
            hidden_tests_dir=case_dir / "hidden_tests",
        )


def discover_cases(cases_dir: Path = CASES_DIR) -> list[EvalCase]:
    if not cases_dir.is_dir():
        return []
    out = []
    for d in sorted(cases_dir.iterdir()):
        if d.is_dir() and (d / "case.json").exists():
            out.append(EvalCase.load(d))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Result
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class CaseResult:
    case: str
    resolved: bool            # hidden tests pass after the run
    agent_status: str         # what the pipeline believed happened
    false_completion: bool    # agent said "completed" but hidden tests fail
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    wall_s: float = 0.0
    hidden_test_exit: int | None = None
    hidden_test_tail: str = ""
    config: dict = field(default_factory=dict)
    # The review stage. Empty when no review ran: --no-reviewer, or a Coder
    # run that did not complete (run_issue reviews only completed runs).
    # The review of record is the final round's, except that a follow-up
    # round that judged nothing (refused for budget, a provider error,
    # unusable output) does not replace the previous round's, as in run_issue.
    review_verdict: str | None = None   # that review's: approve | request_changes
    review_status: str | None = None    # reviewed | unavailable (it failed open)
    # Reviewer calls, up to MAX_REVIEW_ROUNDS: a round refused because the
    # budget was spent called no model and is not counted.
    review_rounds: int = 0
    review_concerns: list = field(default_factory=list)   # that review's
    coder_reruns: int = 0               # Coder re-runs on requested changes
    # Why the last Coder re-run went unreviewed: the summary of the follow-up
    # round that judged nothing; None when every completed re-run was
    # reviewed. (A re-run that raised or did not complete is not reviewed;
    # see coder_rerun_unfinished.)
    review_followup_skipped: str | None = None
    # How a Coder re-run that raised or did not complete ended ("raised", or
    # its status). Its edits are undone, as in run_issue, so the hidden tests
    # score what the last review saw; the value ends in "(not undone)" if
    # that failed. None when no re-run ended that way.
    coder_rerun_unfinished: str | None = None
    # What ran. `provider` / `model` hold the value every stage shares, or
    # "mixed" when stages differ; `models` has them per role. A fallback
    # taken mid-case (the stage then ran on another model) is listed in
    # `model_switches` as {"agent", "from", "to", "reason"}.
    provider: str = ""
    model: str = ""
    models: dict = field(default_factory=dict)
    model_switches: list = field(default_factory=list)

    def row(self) -> str:
        mark = "✓" if self.resolved else ("✗ FALSE-COMPLETE" if self.false_completion else "✗")
        # An unavailable review reads 'approve' (it failed open): never show
        # that as an approval.
        verdict = ("unavailable" if self.review_status == "unavailable"
                   else self.review_verdict)
        review = f" review={verdict}" if verdict else ""
        return (f"  {self.case:24} {mark:18} status={self.agent_status:14} "
                f"steps={self.steps:3} cost=${self.cost_usd:.4f} t={self.wall_s:.0f}s"
                f"{review}")


# ─────────────────────────────────────────────────────────────────────────────
# Running one case
# ─────────────────────────────────────────────────────────────────────────────

def _git(ws: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(ws), *args], capture_output=True, timeout=60)


def _init_workspace(case: EvalCase, tmp: Path) -> Path:
    """Copy the fixture repo into a throwaway git workspace (mirrors a clone)."""
    ws = tmp / "repo"
    shutil.copytree(case.repo_dir, ws)
    subprocess.run(["git", "init", "-q", str(ws)], capture_output=True, timeout=60)
    _git(ws, "config", "user.name", "eval-harness")
    _git(ws, "config", "user.email", "eval@localhost")
    # As clone() does: the bytecode and test caches the run writes are
    # ignored, so they reach neither the baseline nor the Reviewer's diff.
    from agent.github import ignore_run_artifacts
    ignore_run_artifacts(ws)
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "fixture baseline")
    return ws


def _run_hidden_tests(case: EvalCase, ws: Path) -> tuple[int, str]:
    """Copy the hidden tests in and run ONLY them. The agent never saw these,
    so they are the ground truth for 'resolved'.

    They import code the model wrote, so they run the way production runs
    every host-side test run (agent.loop._run_host_tests): with the scrubbed
    copy of the environment (GITHUB_TOKEN, the LLM keys and other
    secret-looking variables are not in it), in a process group of their own
    that is killed when the run ends, so nothing they start outlives the
    case, and with output that is decoded leniently, so a byte that is not
    UTF-8 cannot stop the scoring."""
    from agent.loop import _run_host_tests
    hidden = ws / "_eval_hidden"
    shutil.copytree(case.hidden_tests_dir, hidden)
    try:
        code, out = _run_host_tests([sys.executable, "-m", "pytest", "-q", str(hidden)],
                                    ws, HIDDEN_TEST_TIMEOUT)
        return code, out[-1500:]
    except subprocess.TimeoutExpired:
        return -1, f"hidden tests timed out after {HIDDEN_TEST_TIMEOUT}s"
    except OSError as e:
        return -1, f"could not launch pytest for the hidden tests: {e}"


def _localize(issue: str, ws: Path) -> tuple[str, str]:
    """The KNOWN LOCATIONS block and the repo map, built as run_issue builds
    them (same functions, same arguments); each is '' on failure."""
    known_locations = ""
    repo_map = ""
    try:
        from agent.localize import extract_locations
        known_locations = extract_locations(issue, ws)
    except Exception as e:
        log.warning("localization failed (non-fatal): %s", e)
    try:
        from agent.repomap import build_repo_map
        repo_map = build_repo_map(
            ws, mention_text=issue,
            token_budget=int(os.getenv("REPO_MAP_TOKENS", "1500")),
        )
    except Exception as e:
        log.warning("repo map failed (non-fatal): %s", e)
    return known_locations, repo_map


def _build_index(case: EvalCase, ws: Path) -> tuple[int, dict]:
    """Index the workspace. Returns (chunks semantic search can use, the
    embedder's settings for the record, {} when agent.retrieval cannot be
    imported).

    The count is read back from the vector store rather than inferred from
    index_repo() returning: it logs each file it fails to index and carries
    on, so an embedding model that cannot load leaves an empty index behind a
    normal return when the embedding cache is cold. When the cache already
    holds the case's chunks (an earlier run embedded them), index_repo() never
    needs the model and fills the index anyway, but every search still embeds
    its query and fails. So the model is loaded here, through the
    get_embedder() every search calls, and a model that cannot load counts as
    0 chunks either way.

    The settings are what agent.retrieval identifies an embedder by (its cache
    key, _embedder_id): the model name, the revision pin and the remote-code
    flag, since the last two can change the vectors for the same name. The
    identity string itself is recorded too, read from the same function the
    indexer keys its vectors by.
    """
    try:
        from agent import retrieval
    except Exception as e:
        log.warning("[%s] semantic retrieval unavailable: %s", case.name, e)
        return 0, {}
    embedder = {
        "embed_model": retrieval.EMBED_MODEL_NAME,
        "embed_revision": retrieval.EMBED_MODEL_REVISION,
        "embed_trust_remote_code": retrieval.EMBED_TRUST_REMOTE_CODE,
        "embedder_id": retrieval._embedder_id(),
    }
    try:
        retrieval.index_repo(str(ws))
    except Exception as e:
        log.warning("[%s] indexing failed: %s", case.name, e)
    try:
        held = retrieval.get_collection().get(
            where={"repo": os.path.abspath(str(ws))}, include=[])
        chunks = len(held.get("ids") or [])
    except Exception as e:
        log.warning("[%s] could not read the index back: %s", case.name, e)
        chunks = 0
    if not chunks:
        log.warning("[%s] nothing was indexed: the case runs without semantic "
                    "retrieval and is recorded with retrieval=False", case.name)
        return 0, embedder
    try:
        retrieval.get_embedder()
    except Exception as e:
        log.warning("[%s] the embedding model cannot load, so every semantic "
                    "search fails: the case is recorded with retrieval=False "
                    "(%s)", case.name, e)
        return 0, embedder
    return chunks, embedder


def _drop_index(ws: Path) -> None:
    """Drop the case's chunks from the in-memory index, whatever the arm, as
    run_issue's cleanup does. Chunks can exist only if agent.retrieval was
    imported, so an arm that never loaded it does not load it here."""
    retrieval = sys.modules.get("agent.retrieval")
    if retrieval is None:
        return
    try:
        retrieval.drop_repo(str(ws))
    except Exception:
        pass


def _models_in_use(provider, roles: list[str]) -> dict[str, dict]:
    """The provider and model each stage is set to run on.

    An injected provider serves every stage. Otherwise each role resolves as
    the agents resolve it (agent.providers.resolve_role: *_PROVIDER /
    *_MODEL, then LLM_PROVIDER / LLM_MODEL, then the defaults). A switch to a
    fallback model mid-case is recorded separately, in model_switches.
    """
    out: dict[str, dict] = {}
    for role in roles:
        if provider is not None:
            out[role] = {
                "provider": str(getattr(provider, "name", "") or type(provider).__name__),
                "model": str(getattr(provider, "model", "")),
            }
            continue
        try:
            from agent.providers import resolve_role
            name, model = resolve_role(role)
            out[role] = {"provider": name, "model": model}
        except Exception as e:      # the stage itself fails the same way
            out[role] = {"provider": "", "model": "", "error": str(e)}
    return out


def _shared(models: dict[str, dict], key: str) -> str:
    """The value of `key` every stage shares, or "mixed"."""
    values = {m.get(key, "") for m in models.values()}
    return values.pop() if len(values) == 1 else "mixed"


def _reviewer_test_output(agent, verification: dict | None) -> str:
    """The test output run_issue gives the Reviewer: the independent
    verification run, labelled with its verdict, when one ran; otherwise the
    Coder's last run_tests output."""
    if verification is None:
        return agent.last_test_output
    return (f"[independent verification: {verification['verdict']}, "
            f"exit {verification['exit_code']}]\n{verification['output']}")


def _review_loop(case: EvalCase, ws: Path, agent, coder_result, plan, budget,
                 provider, verify: bool, baseline_exit: int | None,
                 on_model_switch, orchestrator) -> tuple:
    """run_issue's verification and review stages, on its own helpers.

    The Reviewer reads the staged diff (_capture_diff, so files the Coder
    created are in it) and, with `verify` on, the output of an independent
    verification run (_run_verification) rather than the Coder's last
    run_tests output. Each round's diff is taken after its verification run,
    so whatever that run changed is in it. Requested changes go back to the
    same agent, and so to the same budget, as a build_feedback_task prompt,
    for up to MAX_REVIEW_ROUNDS reviews. A re-run that raises or does not
    complete ends the loop and, as in run_issue, its edits are undone
    (_restore_tree), so the hidden tests score the edits the last review saw.
    A follow-up round that judged nothing (refused because the budget is
    spent, a provider error, unusable output) ends it too: as in run_issue,
    it does not replace the previous round's review.

    Returns (the review of record or None, Reviewer calls, Coder re-runs, the
    skipped follow-up's summary or None, how an unfinished re-run ended or
    None). A round refused for budget (ReviewerOutput.budget_exhausted)
    called no model, so it is not counted.
    """
    from agent.reviewer import build_feedback_task, run_reviewer

    verification = (orchestrator._run_verification(ws, None, baseline_exit)
                    if verify else None)
    diff_text = orchestrator._capture_diff(ws)
    # What the Reviewer is shown: the tree _capture_diff staged.
    captured_tree = orchestrator._staged_tree(ws)
    test_output = _reviewer_test_output(agent, verification)
    best = coder_result
    review = followup_skipped = unfinished = None
    rounds = reruns = 0
    max_rounds = orchestrator.MAX_REVIEW_ROUNDS
    for review_round in range(max_rounds):
        try:
            reviewed, _ = run_reviewer(case.issue, plan, diff_text, test_output,
                                       budget=budget, provider=provider,
                                       on_model_switch=on_model_switch)
        except Exception as e:
            log.warning("[%s] reviewer failed: %s", case.name, e)
            break
        if not reviewed.budget_exhausted:
            rounds += 1
        if review_round > 0 and not reviewed.was_reviewed:
            followup_skipped = reviewed.summary or "unknown"
            log.warning("[%s] follow-up review did not happen (%s); keeping "
                        "the previous round's review", case.name, followup_skipped)
            break
        review = reviewed
        if review.approved or review_round == max_rounds - 1:
            break
        feedback_task = build_feedback_task(
            case.issue, plan, review,
            prior_diff=diff_text, prior_summary=best.final_text,
        )
        reruns += 1
        # What this round reviewed: the tree _capture_diff staged.
        reviewed_tree = captured_tree
        try:
            rerun = agent.run(feedback_task)
            unfinished = None if rerun.status == "completed" else rerun.status
        except Exception as e:
            log.warning("[%s] coder re-run raised: %s", case.name, e)
            unfinished = "raised"
        if unfinished:
            log.warning("[%s] coder re-run ended as %r; undoing its edits",
                        case.name, unfinished)
            if not orchestrator._restore_tree(ws, reviewed_tree):
                unfinished += " (not undone)"
            break
        best = rerun
        if verify:
            verification = orchestrator._run_verification(ws, None, baseline_exit)
        # The diff after the verification run, as in run_issue: whatever the
        # tests changed in the workspace is in the diff the Reviewer judges.
        diff_text = orchestrator._capture_diff(ws)
        captured_tree = orchestrator._staged_tree(ws)
        test_output = _reviewer_test_output(agent, verification)
    return review, rounds, reruns, followup_skipped, unfinished


def run_case(
    case: EvalCase,
    *,
    use_planner: bool = True,
    use_reviewer: bool = True,
    use_retrieval: bool = True,
    provider=None,
    max_steps: int | None = None,
    max_usd: float | None = None,
) -> CaseResult:
    """Run the pipeline on one case and score it against the hidden tests.

    The stages are run_issue's (workers/tasks.py), with its helpers and
    settings (VERIFY_TESTS, MAX_REVIEW_ROUNDS); the module docstring lists
    what differs. `provider` is injectable so the harness itself can be
    tested offline with a scripted provider; None resolves per-role
    providers from .env as the real pipeline does.
    """
    import workers.tasks as orchestrator
    from agent.loop import Budget, ReActAgent, run_test_suite
    from agent.providers import ProviderError
    from agent.schemas import PlannerOutput

    t0 = time.monotonic()
    roles = ["coder"]
    if use_planner:
        roles.insert(0, "planner")
    if use_reviewer:
        roles.append("reviewer")
    models = _models_in_use(provider, roles)
    log.info("[%s] models: %s", case.name, models)
    model_switches: list[dict] = []

    def record_switch(agent_name, old_model, new_model, reason):
        """on_model_switch for every stage. run_issue comments on the issue;
        here the switch goes into the result, since the stage then ran on a
        model other than the one configured."""
        model_switches.append({"agent": agent_name, "from": old_model,
                               "to": new_model, "reason": str(reason)})

    chunks_indexed: int | None = None
    embedder: dict = {}
    review = followup_skipped = rerun_unfinished = None
    review_rounds = coder_reruns = 0

    with tempfile.TemporaryDirectory() as tmpdir:
        # Resolved, because ReActAgent resolves its workspace and the Coder
        # searches and re-indexes under that path: indexing and _drop_index
        # must use the same one when the temp dir sits behind a symlink (as
        # on macOS, where /var links to /private/var).
        ws = _init_workspace(case, Path(tmpdir).resolve())
        try:
            budget_kwargs = {}
            if max_steps is not None:
                budget_kwargs["max_steps"] = max_steps
            if max_usd is not None:
                budget_kwargs["max_usd"] = max_usd
            budget = Budget(**budget_kwargs)

            # Code context, as in run_issue: exact locations, the repo map,
            # then the semantic index. retrieval=True is recorded only when
            # the index holds something for this workspace and the embedding
            # model loads.
            known_locations, repo_map = _localize(case.issue, ws)
            if use_retrieval:
                chunks_indexed, embedder = _build_index(case, ws)
            indexed = bool(chunks_indexed)

            # Baseline test run, before any agent. Here it only feeds the
            # verification verdict the Reviewer reads, so it runs only when
            # the Reviewer is on.
            verify = use_reviewer and orchestrator.VERIFY_TESTS
            baseline_exit = None
            if verify:
                baseline_exit, _ = run_test_suite(ws)

            # Planner.
            plan = PlannerOutput()      # run_issue's empty default
            if use_planner:
                try:
                    from agent.planner import run_planner
                    plan, _ = run_planner(
                        case.issue, ws, budget=budget, provider=provider,
                        skip_retrieval=not indexed,
                        on_model_switch=record_switch,
                        repo_map=repo_map, known_locations=known_locations,
                    )
                except Exception as e:
                    log.warning("[%s] planner failed: %s", case.name, e)

            # Coder. Always run_with_plan, as run_issue does, so the task
            # carries the repo map even when the plan has no steps.
            agent = coder_result = None
            try:
                agent = ReActAgent(workspace=ws, budget=budget, provider=provider,
                                   on_model_switch=record_switch,
                                   retrieval=use_retrieval)
                coder_result = agent.run_with_plan(case.issue, plan,
                                                   repo_map=repo_map,
                                                   known_locations=known_locations)
                agent_status = coder_result.status
            except (ProviderError, ValueError) as e:
                log.error("[%s] coder setup/run failed: %s", case.name, e)
                agent_status = "provider_error"
            except Exception as e:
                log.error("[%s] coder crashed: %s", case.name, e)
                agent_status = "error"

            # Verification and review: only a completed Coder run gets them.
            if use_reviewer and agent_status == "completed":
                (review, review_rounds, coder_reruns, followup_skipped,
                 rerun_unfinished) = _review_loop(
                    case, ws, agent, coder_result, plan, budget, provider,
                    verify, baseline_exit, record_switch, orchestrator)

            # Ground truth.
            exit_code, tail = _run_hidden_tests(case, ws)
        finally:
            _drop_index(ws)

    resolved = exit_code == 0
    config = {
        "planner": use_planner,
        "reviewer": use_reviewer,
        "retrieval": indexed,                  # a non-empty index and a model that loads
        "retrieval_requested": use_retrieval,
        # None when not requested; 0 also when the model cannot load.
        "chunks_indexed": chunks_indexed,
        # The embedder, as agent.retrieval identifies it; None when retrieval
        # was not requested or agent.retrieval could not be imported.
        "embed_model": embedder.get("embed_model"),
        "embed_revision": embedder.get("embed_revision"),
        "embed_trust_remote_code": embedder.get("embed_trust_remote_code"),
        "embedder_id": embedder.get("embedder_id"),   # retrieval._embedder_id()
    }
    return CaseResult(
        case=case.name,
        resolved=resolved,
        agent_status=agent_status,
        false_completion=(agent_status == "completed" and not resolved),
        steps=budget.steps,
        input_tokens=budget.total.input_tokens,
        output_tokens=budget.total.output_tokens,
        cost_usd=round(budget.spent_usd, 6),
        wall_s=round(time.monotonic() - t0, 1),
        hidden_test_exit=exit_code,
        hidden_test_tail=tail,
        config=config,
        review_verdict=review.verdict if review else None,
        review_status=review.review_status if review else None,
        review_rounds=review_rounds,
        review_concerns=list(review.concerns) if review else [],
        coder_reruns=coder_reruns,
        review_followup_skipped=followup_skipped,
        coder_rerun_unfinished=rerun_unfinished,
        provider=_shared(models, "provider"),
        model=_shared(models, "model"),
        models=models,
        model_switches=model_switches,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Aggregation + CLI
# ─────────────────────────────────────────────────────────────────────────────

def summarize(results: list[CaseResult]) -> dict:
    n = len(results)
    resolved = sum(r.resolved for r in results)
    false_c = sum(r.false_completion for r in results)
    cost = sum(r.cost_usd for r in results)
    return {
        "cases": n,
        "resolved": resolved,
        "resolution_rate": round(resolved / n, 3) if n else 0.0,
        "false_completions": false_c,
        "false_completion_rate": round(false_c / n, 3) if n else 0.0,
        "total_cost_usd": round(cost, 4),
        "cost_per_resolved_usd": round(cost / resolved, 4) if resolved else None,
        "total_steps": sum(r.steps for r in results),
        "total_tokens": sum(r.input_tokens + r.output_tokens for r in results),
    }


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description="Evaluate the pipeline on fixture cases.")
    p.add_argument("--cases", default=str(CASES_DIR), help="Cases directory.")
    p.add_argument("--only", help="Run a single case by name.")
    p.add_argument("--no-planner", action="store_true")
    p.add_argument("--no-reviewer", action="store_true")
    p.add_argument("--no-retrieval", action="store_true")
    p.add_argument("--max-steps", type=int, default=None)
    p.add_argument("--max-usd", type=float, default=None)
    p.add_argument("--json", help="Append per-case results (JSONL) to this file.")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")

    cases = discover_cases(Path(args.cases))
    if args.only:
        cases = [c for c in cases if c.name == args.only]
    if not cases:
        print("no cases found — add some under eval/cases/<name>/ "
              "(case.json + repo/ + hidden_tests/)", file=sys.stderr)
        return 2

    results = []
    for case in cases:
        print(f"\n=== {case.name} ===")
        r = run_case(
            case,
            use_planner=not args.no_planner,
            use_reviewer=not args.no_reviewer,
            use_retrieval=not args.no_retrieval,
            max_steps=args.max_steps,
            max_usd=args.max_usd,
        )
        print(r.row())
        results.append(r)
        if args.json:
            # Each row as soon as its case finishes, so a sweep that dies
            # part-way keeps the cases it has already paid for.
            with open(args.json, "a", encoding="utf-8") as f:
                f.write(json.dumps(asdict(r)) + "\n")

    print("\n=== summary ===")
    for k, v in summarize(results).items():
        print(f"  {k:26} {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
