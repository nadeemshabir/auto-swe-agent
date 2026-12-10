"""
agent/reviewer.py
The Reviewer agent — third stage of the multi-agent pipeline.

After the Coder produces a diff, the Reviewer examines it with a fresh context
(deliberately NOT sharing the Coder's conversation) and produces a structured
ReviewerOutput (approve / request_changes). If changes are requested, the
orchestrator feeds the concerns back to the Coder for another round (capped
at MAX_REVIEW_ROUNDS).

Design:
  - Fresh context: A model reviewing its own work in the same context tends
    to rubber-stamp it. A fresh context with adversarial framing catches more.
  - Single LLM call per review (not a ReAct loop).
  - Uses REVIEWER_PROVIDER / REVIEWER_MODEL env vars for per-agent config,
    falling back to PLANNER_PROVIDER / LLM_PROVIDER.
  - If JSON parsing fails, defaults to 'approve' — a parsing failure should
    not block the PR.
  - Checks the shared run budget before every model call. Once a cap is
    reached it makes no call (and tries no fallback model) and fails open the
    same way, with review_status='unavailable' as on a provider error, and
    with budget_exhausted naming the cap: the one field that tells a refused
    review, which called no model, from a failed one.

Offline self-test:  python -m agent.reviewer   (no API key needed)
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

# Load .env (same pattern as agent/loop.py).
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:
    pass

try:
    from .providers import (
        ProviderError, Usage, get_fallback_for_role, get_provider_for_role,
    )
    from .schemas import PlannerOutput, ReviewerOutput
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from agent.providers import (
        ProviderError, Usage, get_fallback_for_role, get_provider_for_role,
    )
    from agent.schemas import PlannerOutput, ReviewerOutput

log = logging.getLogger("agent.reviewer")

# How much of the diff (the Reviewer's, and the prior diff in a feedback task)
# and of the test output a prompt carries. A longer text is cut, and the cut is
# marked (_clip), so whoever reads the prompt knows it saw only part.
MAX_DIFF_CHARS = 8000
MAX_TEST_OUTPUT_CHARS = 4000


def _clip(text: str, limit: int, what: str) -> str:
    """`text` cut to its first `limit` characters, followed by a line saying
    so when anything was cut."""
    if len(text) <= limit:
        return text
    return (f"{text[:limit]}\n"
            f"[{what} truncated: first {limit} of {len(text)} characters shown]")


# ── system prompt ────────────────────────────────────────────────────────────

REVIEWER_SYSTEM = """\
You are a senior code reviewer performing a correctness and security audit.

You are reviewing an automated fix for a GitHub issue. You have NOT seen the
conversation that produced this fix — you are a fresh pair of eyes.

You will receive:
1. The original issue
2. The repair plan that was followed
3. The git diff of the changes
4. Test results (pass/fail)

Your job is to find problems the Coder missed. Look for:
- Correctness: Does the fix actually address the root cause?
- Completeness: Are there edge cases not handled?
- Regressions: Could this break existing functionality?
- Security: Any new attack surface?
- Style: Major deviations from the repo's conventions?
- Test-first compliance: Does the diff include a new test that would have
  failed before the fix? If the plan included a test_strategy and the diff
  has no new tests, flag this as a concern.

Respond with ONLY a JSON object (no extra text, no markdown fences):
{
  "verdict": "approve" or "request_changes",
  "concerns": ["specific issue 1", "specific issue 2"],
  "testable_concerns": ["the subset of concerns a test could prove fixed"],
  "confidence": "high" or "medium" or "low",
  "summary": "1-2 sentence overall assessment"
}

About "testable_concerns" — this field is load-bearing, not decoration.
Copy into it, VERBATIM, every concern from "concerns" that a regression test
could demonstrate: unhandled edge cases (empty input, zero, negative, None,
boundary values), wrong error handling, incorrect behaviour under specific
inputs. These become a hard requirement on the next round: the Coder is
required to add a test for each one, and the orchestrator checks mechanically
that the test count actually grew — a claim of "handled it" with no new test
is caught and reported in the pull request.

Leave out of "testable_concerns" anything a test cannot settle: naming,
structure, readability, documentation, or stylistic preference. Those are
still reported, but as explicitly unverified.

If the fix is correct and complete, verdict should be "approve" with an empty
concerns list. Be rigorous but not pedantic — don't request changes for style
nits or minor formatting in an automated fix.
"""


# ═════════════════════════════════════════════════════════════════════════════
# Provider helper
# ═════════════════════════════════════════════════════════════════════════════

def _accrue(budget, provider, usage) -> None:
    """Record one model call against the shared run Budget.

    Reviewer calls are real spend and must count toward the run's step/token/USD
    caps exactly like a Coder step. `budget` is duck-typed (`.record()` and
    `.exhausted()`) so this module stays standalone for its offline self-test.
    """
    if budget is None:
        return
    try:
        cost = provider.cost_usd(usage)
    except Exception:
        cost = 0.0   # a pricing glitch must never break a run
    try:
        budget.record(usage, cost)
    except Exception:
        log.warning("reviewer: could not record usage into budget", exc_info=True)


def _budget_exhausted(budget) -> str | None:
    """Which cap of the shared run Budget is reached (e.g. "max_steps"), or None.

    Checked before EVERY Reviewer model call, the fallback model's included —
    the rule the Coder applies before each step (agent/loop.py,
    ReActAgent.run). Recording alone (_accrue) let a review round call the
    model after a cap was hit. No budget means no caps; a budget that cannot
    answer is logged and, like one that cannot record, never breaks a review.
    """
    if budget is None:
        return None
    try:
        return budget.exhausted()
    except Exception:
        log.warning("reviewer: could not check the budget", exc_info=True)
        return None


def _get_reviewer_provider():
    """Get the LLM provider for the Reviewer agent.

    Resolution lives in agent.providers.resolve_role — REVIEWER_PROVIDER /
    REVIEWER_MODEL, then LLM_PROVIDER / LLM_MODEL, then a hardcoded default that
    is never empty.

    Note this no longer chains through PLANNER_*. Inheriting the Planner's
    config was surprising (setting one agent silently reconfigured another) and
    made the three roles behave inconsistently. If you want the Reviewer on the
    Planner's model, say so explicitly — review quality matters as much as
    planning quality, so it deserves its own line in .env.
    """
    return get_provider_for_role("reviewer")


# ═════════════════════════════════════════════════════════════════════════════
# The Reviewer
# ═════════════════════════════════════════════════════════════════════════════

def run_reviewer(
    issue_text: str,
    plan: PlannerOutput,
    diff: str,
    test_output: str,
    *,
    provider=None,
    max_tokens: int = 1024,
    budget=None,
    fallback_provider=None,
    on_model_switch=None,
) -> tuple[ReviewerOutput, Usage]:
    """Run the Reviewer agent on the Coder's output.

    Parameters
    ----------
    issue_text : str
        The original task string (from Issue.to_task()).
    plan : PlannerOutput
        The Planner's structured plan that the Coder followed.
    diff : str
        The git diff of the Coder's changes. MUST be captured against a staged
        index (`git add -A && git diff --cached`) so files the Coder created —
        typically the new test — are visible. A plain `git diff` omits untracked
        files entirely. The prompt carries its first MAX_DIFF_CHARS
        characters, and says so when there are more.
    test_output : str
        Real test output, never the Coder's prose summary: the orchestrator's
        independent verification run when one ran, else the Coder's last
        `run_tests` result. The prompt carries its first
        MAX_TEST_OUTPUT_CHARS characters, and says so when there are more.
    provider : LLMProvider, optional
        Override the provider. If None, uses REVIEWER_PROVIDER / LLM_PROVIDER.
    max_tokens : int
        Max output tokens for the LLM call.
    budget : Budget, optional
        Shared run budget. When given, every Reviewer model call is accrued
        into it so Reviewer spend counts toward the run's caps, and it is
        checked before each call: once `budget.exhausted()` names a cap, no
        call is made (nor a fallback tried) and the review fails open as
        verdict 'approve' with review_status='unavailable', as on a provider
        error, and with `budget_exhausted` set to that cap.
    fallback_provider : LLMProvider, optional
        Model to retry on when the configured one returns no usable review. If
        omitted, one is resolved from FALLBACK_MODELS — but ONLY when `provider`
        was not supplied by the caller, matching run_planner.
    on_model_switch : callable, optional
        Called as (agent_name, old_model, new_model, reason) when the Reviewer
        falls back, so the caller can make the degradation visible.

    Returns
    -------
    tuple[ReviewerOutput, Usage]
        The review verdict and token usage for budget tracking.
    """
    caller_supplied_provider = provider is not None
    provider = provider or _get_reviewer_provider()

    # Build the user message with all context the Reviewer needs.
    parts = [
        "=== ORIGINAL ISSUE ===",
        issue_text,
        "",
        "=== REPAIR PLAN ===",
        f"Understanding: {plan.understanding}",
        f"Root cause hypothesis: {plan.root_cause_hypothesis}",
        f"Files to touch: {', '.join(plan.files_to_touch) if plan.files_to_touch else 'not specified'}",
        f"Plan steps:",
    ]
    for i, step in enumerate(plan.plan_steps, 1):
        parts.append(f"  {i}. {step}")
    parts.append(f"Risk notes: {plan.risk_notes}")

    parts.extend([
        "",
        "=== GIT DIFF ===",
        _clip(diff, MAX_DIFF_CHARS, "diff") if diff else "(no diff available)",
        "",
        "=== TEST RESULTS ===",
        (_clip(test_output, MAX_TEST_OUTPUT_CHARS, "test output")
         if test_output else "(no test output available)"),
    ])

    user_text = "\n".join(parts)

    total_usage = Usage()

    # Attempt with the configured model, then — if that produced no usable
    # review — once more on the fallback model.
    #
    # The Reviewer needs this MORE than the Planner does, not less. An
    # unparseable plan is loudly empty; an unparseable review silently becomes
    # `approve` with review_status="unavailable", so the pipeline opens a PR
    # that nothing actually reviewed. That is the failure mode the gate exists
    # to prevent, so it is worth one retry on a duller model that answers in
    # clean JSON before we give up and fail open — budget permitting: the
    # retry is another model call, so a spent budget rules it out (checked
    # before resolving or announcing a switch that would not run).
    review, usage, err = _attempt(provider, user_text, max_tokens, budget, "configured")
    total_usage = total_usage + usage

    if not review.was_reviewed:
        fallback = fallback_provider
        cap = _budget_exhausted(budget)
        if cap:
            log.warning("reviewer: budget exhausted (%s) — no fallback "
                        "attempt", cap)
            fallback = None
        elif fallback is None and not caller_supplied_provider:
            fallback = get_fallback_for_role("reviewer")
        if fallback is not None:
            old_model = getattr(provider, "model", "?")
            new_model = getattr(fallback, "model", "?")
            reason = f"provider error ({err})" if err else "returned no usable review"
            log.warning("reviewer: configured model %s — retrying on the "
                        "fallback model", reason)
            if on_model_switch is not None:
                # Never let a notification failure affect the run.
                try:
                    on_model_switch("Reviewer", old_model, new_model, reason)
                except Exception:
                    log.warning("reviewer: could not announce model switch",
                                exc_info=True)
            fb_review, fb_usage, fb_err = _attempt(
                fallback, user_text, max_tokens, budget, "fallback")
            total_usage = total_usage + fb_usage
            if fb_review.was_reviewed:
                review = fb_review
            elif fb_err and not err:
                # Keep whichever attempt at least produced text to look at.
                review = review
            else:
                review = fb_review

    log.info("reviewer: verdict=%s, confidence=%s, concerns=%d, status=%s",
             review.verdict, review.confidence, len(review.concerns),
             review.review_status)
    return review, total_usage


def _attempt(provider, user_text: str, max_tokens: int, budget,
             label: str) -> tuple[ReviewerOutput, Usage, str]:
    """One model's shot at reviewing.

    Returns (review, usage, error). `error` is a non-empty string only when the
    provider itself failed, which the caller uses to describe the switch.
    Never raises: a failed attempt returns a review flagged `unavailable`, so
    the pipeline fails open (a broken reviewer must never block a PR) while
    the PR body still says plainly that no review happened. An attempt refused
    because the run's budget is exhausted fails the same way, without calling
    the model, and carries the cap in `budget_exhausted`.
    """
    cap = _budget_exhausted(budget)
    if cap:
        log.warning("reviewer[%s]: budget exhausted (%s) — not calling the "
                    "model", label, cap)
        return ReviewerOutput(
            verdict="approve",
            summary=f"Review skipped because the run budget is exhausted ({cap}).",
            confidence="low",
            review_status="unavailable",
            budget_exhausted=cap,
        ), Usage(), ""

    try:
        resp = provider.complete(
            system=REVIEWER_SYSTEM,
            messages=[provider.user_message(user_text)],
            tools=[],  # Reviewer doesn't use tools
            max_tokens=max_tokens,
        )
    except ProviderError as e:
        log.error("reviewer[%s]: provider error: %s", label, e)
        return ReviewerOutput(
            verdict="approve",
            summary=f"Review skipped due to provider error: {e}",
            confidence="low",
            review_status="unavailable",
        ), Usage(), str(e)

    _accrue(budget, provider, resp.usage)
    review = ReviewerOutput.from_llm_text(resp.text)
    if not review.was_reviewed:
        log.warning("reviewer[%s]: unparseable output%s", label,
                    " (cut off at the token limit)"
                    if resp.stop_reason == "max_tokens" else "")
    return review, resp.usage, ""


def build_feedback_task(
    issue_text: str,
    plan: PlannerOutput,
    review: ReviewerOutput,
    prior_diff: str = "",
    prior_summary: str = "",
) -> str:
    """Build a task string for the Coder that incorporates reviewer feedback.

    When the Reviewer requests changes, the orchestrator calls this to create
    the feedback prompt for a second pass.

    `prior_diff` and `prior_summary` matter: the Coder re-runs through a fresh
    ReAct loop with an empty message history, so without them it has no memory
    of what it just did and has to re-derive the whole change from scratch —
    burning budget that the run may not have, and risking undoing its own work.
    Passing the diff makes the second pass an edit rather than a rediscovery.
    Its first MAX_DIFF_CHARS characters go in, with a line saying so when
    there are more.
    """
    lines = [
        "You previously made a fix, and a code reviewer has requested changes.",
        "The changes you already made are ALREADY APPLIED to the working tree —",
        "do not redo them. Read the diff below, then make only the additional",
        "edits needed to address the reviewer's concerns.",
        "",
        "=== REVIEWER FEEDBACK ===",
        f"Verdict: {review.verdict}",
        f"Confidence: {review.confidence}",
        f"Summary: {review.summary}",
    ]
    if review.concerns:
        testable = set(review.testable_concerns or [])
        lines.append("Concerns:")
        for i, concern in enumerate(review.concerns, 1):
            marker = "  [TEST REQUIRED]" if concern in testable else ""
            lines.append(f"  {i}. {concern}{marker}")

    if prior_summary:
        lines.extend(["", "=== WHAT YOU DID LAST ROUND ===", prior_summary.strip()])

    if prior_diff:
        lines.extend([
            "",
            "=== YOUR CHANGES SO FAR (already on disk) ===",
            _clip(prior_diff, MAX_DIFF_CHARS, "diff"),
        ])

    lines.extend([
        "",
        "Address EACH concern listed above, then run the tests again.",
    ])

    if review.testable_concerns:
        lines.extend([
            "",
            f"MANDATORY: {len(review.testable_concerns)} concern(s) are marked "
            "[TEST REQUIRED]. For each one you must ADD a test case that fails "
            "against the current behaviour and passes after your fix. Fixing the "
            "code without adding the test does not count as addressing it — the "
            "orchestrator runs the suite itself and checks whether the test count "
            "grew, and reports in the pull request when it did not.",
            "Add the tests to the existing test file where possible, and run the "
            "suite with run_tests before you finish.",
        ])

    lines.extend([
        "Keep the Red→Green evidence headings in your final summary if you have them.",
        "",
        "=== ORIGINAL CONTEXT ===",
        issue_text,
    ])
    return "\n".join(lines)


# ═════════════════════════════════════════════════════════════════════════════
# Offline self-test
# ═════════════════════════════════════════════════════════════════════════════

def _selftest() -> int:
    """Exercise the Reviewer with a mock provider (no API key needed)."""

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    failures: list[str] = []

    def check(name: str, cond: bool, extra: str = "") -> None:
        status = "ok  " if cond else "FAIL"
        print(f"  [{status}] {name}" + (f" — {extra}" if extra and not cond else ""))
        if not cond:
            failures.append(name)

    print("agent/reviewer.py self-test")
    print()

    # ── Mock provider ────────────────────────────────────────────────────

    class MockResponse:
        def __init__(self, text):
            self.text = text
            self.tool_calls = []
            self.stop_reason = "end_turn"
            self.usage = Usage(input_tokens=300, output_tokens=150)
            self.raw = None

    class MockProvider:
        name = "mock"
        model = "mock-model"

        def __init__(self, text):
            self._text = text

        def complete(self, *, system, messages, tools, max_tokens):
            return MockResponse(self._text)

        def user_message(self, text):
            return {"role": "user", "content": text}

        def assistant_turn(self, resp):
            return {"role": "assistant", "content": resp.text}

        def tool_result_message(self, results):
            return {"role": "user", "content": "tool results"}

        def count_tokens(self, *, system, messages, tools):
            return 100

        def cost_usd(self, usage):
            return 0.001

    # ── Test plan for all tests ──────────────────────────────────────────
    test_plan = PlannerOutput(
        understanding="The issue reports a crash on empty input.",
        root_cause_hypothesis="parse() doesn't check for None.",
        files_to_touch=["src/parser.py"],
        plan_steps=["Add a None check"],
        test_strategy="Run pytest",
        risk_notes="None",
    )
    test_diff = "diff --git a/src/parser.py\n+    if data is None: return []\n"
    test_output = "exit code: 0\n1 passed"

    # ── Test 1: Approve ──────────────────────────────────────────────────
    print("approve verdict")
    approve_json = json.dumps({
        "verdict": "approve",
        "concerns": [],
        "confidence": "high",
        "summary": "LGTM. The fix correctly addresses the null case.",
    })
    review, usage = run_reviewer(
        "Fix the crash.", test_plan, test_diff, test_output,
        provider=MockProvider(approve_json),
    )
    check("verdict is approve", review.approved)
    check("no concerns", len(review.concerns) == 0)
    check("confidence is high", review.confidence == "high")
    check("usage tracked", usage.input_tokens == 300)

    # ── Test 2: Request changes ──────────────────────────────────────────
    print("request_changes verdict")
    changes_json = json.dumps({
        "verdict": "request_changes",
        "concerns": ["Missing edge case for empty string", "No test added"],
        "confidence": "medium",
        "summary": "The fix handles None but not empty string.",
    })
    review, usage = run_reviewer(
        "Fix the crash.", test_plan, test_diff, test_output,
        provider=MockProvider(changes_json),
    )
    check("verdict is request_changes", not review.approved)
    check("has 2 concerns", len(review.concerns) == 2)
    check("confidence is medium", review.confidence == "medium")

    # ── Test 3: Malformed JSON → defaults to approve ─────────────────────
    print("malformed JSON fallback")
    review, _ = run_reviewer(
        "Fix it.", test_plan, test_diff, test_output,
        provider=MockProvider("Looks good to me!"),
    )
    check("fallback → approve", review.approved)

    # ── Test 4: Provider error → approve ─────────────────────────────────
    print("provider error fallback")

    class FailingProvider(MockProvider):
        def complete(self, **kwargs):
            raise ProviderError("API is down")

    review, usage = run_reviewer(
        "Fix it.", test_plan, test_diff, test_output,
        provider=FailingProvider(""),
    )
    check("error → approve", review.approved)
    check("error → low confidence", review.confidence == "low")
    check("error → zero usage", usage.input_tokens == 0)
    check("error → not marked as a budget refusal", review.budget_exhausted is None)

    # ── Test 4b: Spent budget → no call, marked as a refusal ─────────────
    print("spent budget")

    class SpentBudget:
        def exhausted(self):
            return "max_steps"

        def record(self, usage, cost):
            pass

    class CountingProvider(MockProvider):
        calls = 0

        def complete(self, **kwargs):
            CountingProvider.calls += 1
            return super().complete(**kwargs)

    review, _ = run_reviewer(
        "Fix it.", test_plan, test_diff, test_output,
        provider=CountingProvider(approve_json), budget=SpentBudget(),
    )
    check("spent budget → no model call", CountingProvider.calls == 0)
    check("spent budget → unavailable", not review.was_reviewed)
    check("spent budget → budget_exhausted names the cap",
          review.budget_exhausted == "max_steps")

    # ── Test 5: build_feedback_task ──────────────────────────────────────
    print("feedback task builder")
    feedback_review = ReviewerOutput(
        verdict="request_changes",
        concerns=["Missing edge case", "No test"],
        confidence="medium",
        summary="Incomplete fix.",
    )
    feedback = build_feedback_task("Fix the crash.", test_plan, feedback_review)
    check("feedback mentions concerns", "Missing edge case" in feedback)
    check("feedback mentions verdict", "request_changes" in feedback)
    check("feedback includes original issue", "Fix the crash" in feedback)

    # ── Test 6: Provider resolution ──────────────────────────────────────
    print("provider resolution")
    check("_get_reviewer_provider is callable", callable(_get_reviewer_provider))

    print()
    if failures:
        print(f"SELF-TEST FAILED: {len(failures)} check(s) failed → {failures}")
        return 1
    print("self-test OK — reviewer approve, request_changes, fallback, feedback builder all work.")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
