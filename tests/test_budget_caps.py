"""
tests/test_budget_caps.py
The run's budget caps bind the Planner and the Reviewer, not just the Coder.

One Budget is shared by all three agents (workers/tasks.py), and the Coder
checks `budget.exhausted()` before every model call (agent/loop.py,
ReActAgent.run). The Planner and Reviewer used to record their spend into the
same Budget without ever checking it, so MAX_STEPS / MAX_TOTAL_TOKENS /
MAX_USD were not hard ceilings: once a cap was hit, the Planner could still
make up to 4 calls (configured model + JSON nudge, fallback model + nudge) and
each review round up to 2.

The contract pinned here:
  * a spent budget means NO further Planner/Reviewer model call — not the
    first attempt, not the JSON nudge, not the fallback model — and no
    "switching models" announcement for a fallback that will not run;
  * the refusal comes back in the shapes these functions already return
    when no model gives a usable answer: the Planner's non-fatal "no plan"
    outcome, and the Reviewer's fail-open approve with
    review_status='unavailable' — marked with budget_exhausted (the cap),
    which only a refusal carries, so callers can tell a review that called
    no model from one that failed;
  * budget=None, or a budget with room left, behaves exactly as before.

Everything is offline: providers are scripted and always passed explicitly,
so no fallback model is ever resolved from the environment.
"""

from __future__ import annotations

import logging

import pytest

from agent.loop import Budget
from agent.planner import run_planner
from agent.providers import ProviderError, Usage
from agent.reviewer import run_reviewer
from agent.schemas import PlannerOutput

# Each scripted model call costs exactly this much.
CALL_USAGE = Usage(100, 50)   # 150 tokens
CALL_COST = 0.001             # USD

GOOD_PLAN = ('{"understanding":"u","root_cause_hypothesis":"r",'
             '"files_to_touch":["a.py"],"plan_steps":["s1"],'
             '"test_strategy":"t","risk_notes":"n"}')
APPROVE = ('{"verdict":"approve","concerns":[],"testable_concerns":[],'
           '"confidence":"high","summary":"looks right"}')
GARBAGE = "thinking out loud, no JSON here"

ROOMY = dict(max_steps=1_000, max_total_tokens=10**9, max_usd=1_000.0)

# A budget that is already spent, one per cap — each cap is its own reason.
ALREADY_SPENT = [
    pytest.param({"max_steps": 1, "steps": 1}, "max_steps", id="max_steps"),
    pytest.param({"max_total_tokens": 150, "total": Usage(100, 50)},
                 "token_budget", id="token_budget"),
    pytest.param({"max_usd": 0.001, "spent_usd": 0.001},
                 "usd_budget", id="usd_budget"),
]

# A budget that ONE scripted call uses up, one per cap.
ONE_CALL_LEFT = [
    pytest.param({"max_steps": 1}, "max_steps", id="max_steps"),
    pytest.param({"max_total_tokens": 150}, "token_budget", id="token_budget"),
    pytest.param({"max_usd": CALL_COST}, "usd_budget", id="usd_budget"),
]


def _budget(**over) -> Budget:
    """A real Budget with explicit caps, so no .env value can change a test."""
    return Budget(**{**ROOMY, **over})


def _snapshot(b: Budget) -> tuple:
    return (b.steps, b.total.input_tokens, b.total.output_tokens, b.spent_usd)


class _Resp:
    def __init__(self, text):
        self.text, self.tool_calls, self.stop_reason = text, [], "end_turn"
        self.usage, self.raw = CALL_USAGE, None


class _Prov:
    """Scripted provider: plays `texts` in order (the last one repeats);
    an Exception entry is raised instead. Counts every model call."""
    name = "scripted"

    def __init__(self, model, texts):
        self.model, self._texts, self.calls = model, list(texts), 0

    def complete(self, **kw):
        t = self._texts[min(self.calls, len(self._texts) - 1)]
        self.calls += 1
        if isinstance(t, Exception):
            raise t
        return _Resp(t)

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, r):
        return {"role": "assistant", "content": r.text}

    def tool_result_message(self, results):
        return {"role": "user", "content": "r"}

    def cost_usd(self, usage):
        return CALL_COST


class _Switches(list):
    """on_model_switch spy: records every announced fallback."""
    def __call__(self, *args):
        self.append(args)


def _plan(budget, primary, backup, switches):
    return run_planner("Fix it.", ".", provider=primary,
                       fallback_provider=backup, skip_retrieval=True,
                       budget=budget, on_model_switch=switches)


def _review(budget, primary, backup, switches):
    return run_reviewer("Fix it.", PlannerOutput(understanding="u"),
                        "diff --git a/a.py b/a.py", "1 passed",
                        provider=primary, fallback_provider=backup,
                        budget=budget, on_model_switch=switches)


def _logged(caplog, logger_name: str, reason: str) -> bool:
    return any(r.name == logger_name and r.levelno >= logging.WARNING
               and reason in r.getMessage() for r in caplog.records)


# ═════════════════════════════════════════════════════════════════════════════
# Planner
# ═════════════════════════════════════════════════════════════════════════════

class TestPlannerBudget:
    @pytest.mark.parametrize("spent, reason", ALREADY_SPENT)
    def test_spent_budget_means_no_model_call(self, spent, reason, caplog):
        caplog.set_level(logging.WARNING)
        b = _budget(**spent)
        before = _snapshot(b)
        primary, backup = _Prov("primary", [GOOD_PLAN]), _Prov("backup", [GOOD_PLAN])
        switches = _Switches()

        plan, usage = _plan(b, primary, backup, switches)

        assert (primary.calls, backup.calls) == (0, 0), "model called on a spent budget"
        assert switches == [], "announced a fallback that never runs"
        # The orchestrator's existing non-fatal "no plan" outcome.
        assert plan.plan_steps == [] and plan.files_to_touch == []
        assert plan.understanding == "No plan generated."
        assert (usage.input_tokens, usage.output_tokens) == (0, 0)
        assert _snapshot(b) == before
        assert _logged(caplog, "agent.planner", reason), "refusal reason not logged"

    @pytest.mark.parametrize("room, reason", ONE_CALL_LEFT)
    def test_no_nudge_and_no_fallback_once_first_call_spends_budget(
            self, room, reason, caplog):
        caplog.set_level(logging.WARNING)
        b = _budget(**room)
        primary = _Prov("primary", [GARBAGE, GOOD_PLAN])   # the nudge would succeed
        backup = _Prov("backup", [GOOD_PLAN])
        switches = _Switches()

        plan, usage = _plan(b, primary, backup, switches)

        assert primary.calls == 1, "JSON nudge sent on a spent budget"
        assert backup.calls == 0, "fallback model called on a spent budget"
        assert switches == []
        # Existing outcome for an unusable answer: raw text as understanding.
        assert plan.plan_steps == [] and plan.understanding == GARBAGE
        assert usage.input_tokens == CALL_USAGE.input_tokens
        assert b.steps == 1 and b.exhausted() == reason
        assert _logged(caplog, "agent.planner", reason)

    def test_no_fallback_once_configured_model_and_nudge_spend_budget(self):
        b = _budget(max_steps=2)
        primary = _Prov("primary", [GARBAGE])
        backup = _Prov("backup", [GOOD_PLAN])
        switches = _Switches()

        plan, _ = _plan(b, primary, backup, switches)

        assert primary.calls == 2       # first attempt + nudge: within budget
        assert backup.calls == 0, "fallback model called on a spent budget"
        assert switches == []
        assert plan.plan_steps == []
        assert b.steps == 2

    def test_no_fallback_nudge_once_fallback_spends_budget(self):
        b = _budget(max_steps=3)
        primary, backup = _Prov("primary", [GARBAGE]), _Prov("backup", [GARBAGE])
        switches = _Switches()

        _plan(b, primary, backup, switches)

        assert (primary.calls, backup.calls) == (2, 1)
        assert len(switches) == 1       # this fallback really ran
        assert b.steps == 3

    def test_without_budget_every_attempt_still_runs(self):
        """budget=None: no check at all — configured model, nudge, fallback
        model and its nudge, exactly as before."""
        primary, backup = _Prov("primary", [GARBAGE]), _Prov("backup", [GARBAGE])
        switches = _Switches()

        plan, usage = _plan(None, primary, backup, switches)

        assert (primary.calls, backup.calls) == (2, 2)
        assert len(switches) == 1
        assert plan.plan_steps == [] and plan.understanding == GARBAGE
        assert usage.input_tokens == 4 * CALL_USAGE.input_tokens

    def test_budget_with_room_changes_nothing(self):
        b = _budget()
        primary = _Prov("primary", [GARBAGE])
        backup = _Prov("backup", [GOOD_PLAN])
        switches = _Switches()

        plan, _ = _plan(b, primary, backup, switches)

        assert plan.plan_steps == ["s1"], "fallback model's plan was not used"
        assert (primary.calls, backup.calls) == (2, 1)
        assert len(switches) == 1
        assert b.steps == 3 and b.spent_usd == pytest.approx(3 * CALL_COST)

    def test_provider_error_does_not_spend_budget_so_fallback_still_runs(self):
        """A failed call records nothing, so the last unit of budget is still
        there for the fallback model."""
        b = _budget(max_steps=1)
        primary = _Prov("primary", [ProviderError("503 UNAVAILABLE")])
        backup = _Prov("backup", [GOOD_PLAN])
        switches = _Switches()

        plan, _ = _plan(b, primary, backup, switches)

        assert plan.plan_steps == ["s1"]
        assert (primary.calls, backup.calls) == (1, 1)
        assert len(switches) == 1


# ═════════════════════════════════════════════════════════════════════════════
# Reviewer
# ═════════════════════════════════════════════════════════════════════════════

class TestReviewerBudget:
    @pytest.mark.parametrize("spent, reason", ALREADY_SPENT)
    def test_spent_budget_means_no_model_call(self, spent, reason, caplog):
        caplog.set_level(logging.WARNING)
        b = _budget(**spent)
        before = _snapshot(b)
        primary, backup = _Prov("primary", [APPROVE]), _Prov("backup", [APPROVE])
        switches = _Switches()

        review, usage = _review(b, primary, backup, switches)

        assert (primary.calls, backup.calls) == (0, 0), "model called on a spent budget"
        assert switches == [], "announced a fallback that never runs"
        # The existing fail-open shape, as on a provider error: approve, but
        # plainly NOT reviewed.
        assert review.approved
        assert review.review_status == "unavailable" and not review.was_reviewed
        assert review.budget_exhausted == reason
        assert review.confidence == "low"
        assert review.concerns == []
        assert "budget" in review.summary and reason in review.summary
        assert (usage.input_tokens, usage.output_tokens) == (0, 0)
        assert _snapshot(b) == before
        assert _logged(caplog, "agent.reviewer", reason), "refusal reason not logged"

    @pytest.mark.parametrize("room, reason", ONE_CALL_LEFT)
    def test_no_fallback_once_first_call_spends_budget(self, room, reason, caplog):
        caplog.set_level(logging.WARNING)
        b = _budget(**room)
        primary = _Prov("primary", [GARBAGE])
        backup = _Prov("backup", [APPROVE])      # the fallback would succeed
        switches = _Switches()

        review, usage = _review(b, primary, backup, switches)

        assert primary.calls == 1
        assert backup.calls == 0, "fallback model called on a spent budget"
        assert switches == []
        assert review.approved and review.review_status == "unavailable"
        # The configured model WAS called: a failed review, not a refusal.
        assert review.budget_exhausted is None
        assert usage.input_tokens == CALL_USAGE.input_tokens
        assert b.steps == 1 and b.exhausted() == reason
        assert _logged(caplog, "agent.reviewer", reason)

    def test_without_budget_fallback_still_runs(self):
        primary = _Prov("primary", [GARBAGE])
        backup = _Prov("backup", [APPROVE])
        switches = _Switches()

        review, usage = _review(None, primary, backup, switches)

        assert (primary.calls, backup.calls) == (1, 1)
        assert len(switches) == 1
        assert review.was_reviewed and review.approved
        assert usage.input_tokens == 2 * CALL_USAGE.input_tokens

    def test_budget_with_room_changes_nothing(self):
        b = _budget()
        primary, backup = _Prov("primary", [GARBAGE]), _Prov("backup", [APPROVE])
        switches = _Switches()

        review, _ = _review(b, primary, backup, switches)

        assert (primary.calls, backup.calls) == (1, 1)
        assert len(switches) == 1
        assert review.was_reviewed and review.summary == "looks right"
        assert b.steps == 2

    def test_provider_error_does_not_spend_budget_so_fallback_still_runs(self):
        b = _budget(max_steps=1)
        primary = _Prov("primary", [ProviderError("503 UNAVAILABLE")])
        backup = _Prov("backup", [APPROVE])
        switches = _Switches()

        review, _ = _review(b, primary, backup, switches)

        assert (primary.calls, backup.calls) == (1, 1)
        assert review.was_reviewed
        assert review.budget_exhausted is None

    def test_provider_error_is_not_marked_as_a_refusal(self):
        """Unavailable too, and failing open the same way, but a model was
        asked: only a refusal carries budget_exhausted."""
        b = _budget()
        primary = _Prov("primary", [ProviderError("503 UNAVAILABLE")])

        review, _ = _review(b, primary, None, _Switches())

        assert primary.calls == 1
        assert review.approved and not review.was_reviewed
        assert review.budget_exhausted is None


# ═════════════════════════════════════════════════════════════════════════════
# A budget that cannot answer must not break planning or review
# ═════════════════════════════════════════════════════════════════════════════

class _UnanswerableBudget:
    """Duck-typed budget whose exhausted() raises — treated like a budget that
    cannot record (see _accrue): logged, never fatal."""
    def __init__(self):
        self.recorded = 0

    def record(self, usage, cost):
        self.recorded += 1

    def exhausted(self):
        raise RuntimeError("broken budget")


def test_unanswerable_budget_is_not_fatal_to_planner_or_reviewer():
    b = _UnanswerableBudget()
    plan, _ = _plan(b, _Prov("primary", [GOOD_PLAN]), None, _Switches())
    review, _ = _review(b, _Prov("primary", [APPROVE]), None, _Switches())
    assert plan.plan_steps == ["s1"]
    assert review.was_reviewed
    assert b.recorded == 2
