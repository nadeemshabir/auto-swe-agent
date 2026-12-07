"""
eval/harness.py
End-to-end evaluation harness — the measuring instrument for the whole pipeline.

Why this exists (docs/future-goals.md §1): every architectural claim about this
system — "the Planner helps", "the Reviewer catches bugs", "retrieval matters" —
is a hypothesis until a number is attached to it. This harness attaches the
number.

Design (SWE-bench-style, scaled down):

  • A CASE is a directory under eval/cases/<name>/ containing:
        case.json       {"issue": "...", "expect_files": [...] (optional)}
        repo/           a small buggy repository (its own tests may even pass)
        hidden_tests/   tests the agent NEVER sees; they define "resolved"
  • The harness copies repo/ into a temp git workspace, runs the pipeline
    (Planner → Coder → Reviewer, each stage switchable for ablations), then
    copies hidden_tests/ in and runs ONLY those. Exit 0 = resolved.
  • "The agent says it finished" and "the hidden tests pass" are measured
    separately, so FALSE COMPLETIONS (completed but unresolved) are a
    first-class metric — the failure mode that erodes trust fastest.

Metrics per case: resolved, agent_status, false_completion, steps, tokens,
cost_usd, wall_s. The summary aggregates resolution rate, false-completion
rate, and cost per resolved issue (the number that makes model choices
decidable).

Ablations:
    python -m eval.harness                         # full pipeline
    python -m eval.harness --no-planner            # Coder without a plan
    python -m eval.harness --no-reviewer           # skip the review stage
    python -m eval.harness --no-retrieval          # no semantic index
    python -m eval.harness --json results.jsonl    # machine-readable output

Needs an LLM key for real runs (it drives the live pipeline). The harness
MECHANICS are testable offline with an injected scripted provider — see
tests/test_eval_harness.py — so harness bugs never masquerade as agent results.
"""

from __future__ import annotations

import argparse
import json
import logging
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

    def row(self) -> str:
        mark = "✓" if self.resolved else ("✗ FALSE-COMPLETE" if self.false_completion else "✗")
        return (f"  {self.case:24} {mark:18} status={self.agent_status:14} "
                f"steps={self.steps:3} cost=${self.cost_usd:.4f} t={self.wall_s:.0f}s")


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
    _git(ws, "add", "-A")
    _git(ws, "commit", "-q", "-m", "fixture baseline")
    return ws


def _run_hidden_tests(case: EvalCase, ws: Path) -> tuple[int, str]:
    """Copy the hidden tests in and run ONLY them. The agent never saw these,
    so they are the ground truth for 'resolved'."""
    hidden = ws / "_eval_hidden"
    shutil.copytree(case.hidden_tests_dir, hidden)
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", str(hidden)],
            cwd=str(ws), capture_output=True, text=True,
            timeout=HIDDEN_TEST_TIMEOUT,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, out[-1500:]
    except subprocess.TimeoutExpired:
        return -1, f"hidden tests timed out after {HIDDEN_TEST_TIMEOUT}s"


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

    `provider` is injectable so the harness itself can be tested offline with
    a scripted provider; None resolves per-role providers from .env as the
    real pipeline does.
    """
    from agent.loop import Budget, ReActAgent

    config = {"planner": use_planner, "reviewer": use_reviewer,
              "retrieval": use_retrieval}
    t0 = time.monotonic()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        ws = _init_workspace(case, tmp)

        budget_kwargs = {}
        if max_steps is not None:
            budget_kwargs["max_steps"] = max_steps
        if max_usd is not None:
            budget_kwargs["max_usd"] = max_usd
        budget = Budget(**budget_kwargs)

        # Index (optional, degrades gracefully: without it the agent works
        # from search_code / read_file alone, which is itself an ablation).
        indexed = False
        if use_retrieval:
            try:
                from agent import retrieval
                retrieval.index_repo(str(ws))
                indexed = True
            except Exception as e:
                log.warning("[%s] indexing unavailable (%s) — continuing "
                            "without retrieval", case.name, e)

        # Planner.
        plan = None
        if use_planner:
            try:
                from agent.planner import run_planner
                plan, _ = run_planner(case.issue, ws, budget=budget,
                                      provider=provider,
                                      skip_retrieval=not indexed)
            except Exception as e:
                log.warning("[%s] planner failed: %s", case.name, e)

        # Coder.
        agent = ReActAgent(workspace=ws, budget=budget, provider=provider)
        try:
            if plan is not None and getattr(plan, "plan_steps", None):
                agent_result = agent.run_with_plan(case.issue, plan)
            else:
                agent_result = agent.run(case.issue)
            agent_status = agent_result.status
        except Exception as e:
            log.error("[%s] coder crashed: %s", case.name, e)
            agent_status = "error"

        # Reviewer (verdict recorded; the harness does not re-run the Coder —
        # review-loop ablations are about whether review CATCHES problems,
        # which the hidden tests measure independently).
        if use_reviewer:
            try:
                from agent.github import _git as _hardened_git
                diff = _hardened_git(ws, "diff").stdout or ""
                from agent.reviewer import run_reviewer
                from agent.schemas import PlannerOutput
                run_reviewer(case.issue, plan or PlannerOutput(), diff,
                             agent.last_test_output, budget=budget,
                             provider=provider)
            except Exception as e:
                log.warning("[%s] reviewer failed: %s", case.name, e)

        # Ground truth.
        exit_code, tail = _run_hidden_tests(case, ws)
        resolved = exit_code == 0

        if use_retrieval and indexed:
            try:
                from agent import retrieval
                retrieval.drop_repo(str(ws))
            except Exception:
                pass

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
        with open(args.json, "a", encoding="utf-8") as f:
            for r in results:
                f.write(json.dumps(asdict(r)) + "\n")

    print("\n=== summary ===")
    for k, v in summarize(results).items():
        print(f"  {k:26} {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
