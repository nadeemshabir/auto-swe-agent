"""
tests/test_eval_harness_parity.py
The eval harness must measure the pipeline production runs.

eval/harness.py:run_case re-creates run_issue (workers/tasks.py) stage by
stage, so an experiment's numbers are only as good as that re-creation. These
tests hold the two together and cover the harness's own record keeping:

  P1  parity     — on the same repository and issue, run_case gives the
                   Planner and the Coder (its first run and the review
                   re-run) exactly the inputs run_issue gives them, and its
                   review loop runs the same rounds, showing the Reviewer the
                   same diff and the same verification verdict each round,
                   keeps the same review when a follow-up round is refused,
                   and undoes a re-run that stops part-way as run_issue does.
                   Not compared yet: the issue text and plan the Reviewer
                   gets, which conftest's Reviewer spy does not record
  P2  review     — the verdict is recorded; requested changes go back to the
                   Coder; an incomplete Coder run is not reviewed; the Reviewer
                   sees created files and the independent verification run,
                   and each round's diff holds what that round's verification
                   run changed; a review refused for budget is neither a round
                   nor an approval; a re-run cut short by the budget is
                   undone, so the hidden tests score the reviewed edits
  P3  retrieval  — --no-retrieval removes semantic retrieval from the Coder;
                   retrieval=True is reported only for a non-empty index and
                   a model that loads, warm embedding cache or not, along with
                   the embedder's settings and identity; the case is indexed
                   where the Coder searches, also behind a symlinked temp dir
  P4  record     — provider and model per role, fallback switches, one JSONL
                   row per finished case, a provider that cannot be built
  P5  hidden tests run with production's scrubbed environment

All offline: scripted providers, stubbed Planner and Reviewer where a test is
not about them, and no embedding model (a private in-memory collection with
fixed vectors where the index matters).
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent.localize as localize_mod
import agent.loop as loop_mod
import agent.planner as planner_mod
import agent.repomap as repomap_mod
import agent.retrieval as retrieval_mod
import agent.reviewer as reviewer_mod
import conftest
import workers.tasks as wt
from agent.loop import DEFAULT_SYSTEM, Budget, ReActAgent
from agent.providers import LLMResponse, ProviderError, ToolCall, Usage
from agent.schemas import PlannerOutput, ReviewerOutput
from eval import harness
from eval.harness import CASES_DIR, CaseResult, EvalCase, run_case

# The real Planner signature, captured before any test patches the module.
REAL_RUN_PLANNER = planner_mod.run_planner
# The real embed_many, which reads and writes the embedding cache on disk, for
# the test that needs that cache (private_index replaces it with fixed vectors).
REAL_EMBED_MANY = retrieval_mod.embed_many

U = Usage(100, 100)


# ── scripted stand-ins ───────────────────────────────────────────────────────

class ScriptedProvider:
    """Replays scripted responses (the last repeats; an exception is raised)
    and records what each call was sent and each tool returned. Prices at $1
    per 1000 tokens."""

    def __init__(self, responses, name="scripted", model="scripted-1"):
        self._r = list(responses)
        self._i = 0
        self.name, self.model = name, model
        self.calls: list[dict] = []
        self.tool_results: list[str] = []

    def complete(self, *, system, messages, tools, max_tokens):
        self.calls.append({"system": system, "messages": list(messages),
                           "tools": [t.name for t in tools]})
        resp = self._r[min(self._i, len(self._r) - 1)]
        self._i += 1
        if isinstance(resp, Exception):
            raise resp
        return resp

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, resp):
        return {"role": "assistant", "content": resp.text}

    def tool_result_message(self, results):
        self.tool_results.extend(content for _call, content, _is_error in results)
        return {"role": "user", "content": "tool results"}

    def count_tokens(self, **kw):
        return 10

    def cost_usd(self, usage):
        return (usage.input_tokens + usage.output_tokens) / 1000.0

    def first_message(self, call: int = 0) -> str:
        return self.calls[call]["messages"][0]["content"]


def done(text="Done."):
    return LLMResponse(text=text, stop_reason="end_turn", usage=U, tool_calls=[])


def tool(name, **args):
    return LLMResponse(text="", stop_reason="tool_use", usage=U,
                       tool_calls=[ToolCall("t", name, args)])


class PlannerSpy:
    """Stands in for run_planner: records each call, accrues one call's usage
    into the shared budget, returns a fixed plan."""

    def __init__(self, plan=None):
        self.plan = plan if plan is not None else PlannerOutput(
            understanding="paginate() drops the last page.",
            files_to_touch=["paginator.py"], plan_steps=["Fix the loop bound"])
        self.calls: list[tuple] = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if kwargs.get("budget") is not None:
            kwargs["budget"].record(Usage(10, 10), 0.02)
        return self.plan, Usage(10, 10)


class ReviewerSpy:
    """Stands in for run_reviewer: returns the scripted verdicts in order
    (then approves), raising `concern` with each request for changes, and
    records what it was shown. A "budget_exhausted" verdict is the real
    run_reviewer's refusal for a spent budget (conftest.budget_refusal),
    which calls no model and spends nothing."""

    def __init__(self, verdicts=("approve",),
                 concern="the final partial page is still dropped"):
        self.verdicts = list(verdicts)
        self.concern = concern
        self.calls: list[dict] = []

    def __call__(self, issue_text, plan, diff, test_output, **kwargs):
        self.calls.append({"diff": diff, "test_output": test_output})
        verdict = self.verdicts.pop(0) if self.verdicts else "approve"
        if verdict == "budget_exhausted":
            return conftest.budget_refusal(issue_text, plan, diff, test_output)
        if kwargs.get("budget") is not None:
            kwargs["budget"].record(Usage(10, 10), 0.02)
        concerns = [] if verdict == "approve" else [self.concern]
        return ReviewerOutput(verdict=verdict, concerns=concerns,
                              confidence="high", summary=f"verdict={verdict}"), Usage(10, 10)


def fixed_vector(text: str) -> list[float]:
    """A stand-in embedding: three numbers, no model, the same every run."""
    return [float(len(text) % 7), 1.0, 0.5]


class FixedVectorModel:
    """Stands in for the model retrieval.get_embedder() loads: index_repo
    needs it for chunks missing from the embedding cache, every search for
    its query."""

    def encode(self, texts):
        if isinstance(texts, str):
            return np.array(fixed_vector(texts))
        return np.array([fixed_vector(t) for t in texts])


def diff_files(diff: str) -> list[str]:
    """Paths a `git diff` touches, from its `diff --git a/... b/...` headers."""
    return sorted(line.split(" b/", 1)[1] for line in diff.splitlines()
                  if line.startswith("diff --git "))


def bound_args(args, kwargs) -> dict:
    """A run_planner call as {parameter: value}, defaults filled in, so two
    calls compare whatever mix of positional and keyword arguments they used."""
    bound = inspect.signature(REAL_RUN_PLANNER).bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


@pytest.fixture
def offbyone():
    return EvalCase.load(CASES_DIR / "pagination-offbyone")


def paginate_fix(case: EvalCase) -> dict:
    """edit_file args that replace the planted bug with a correct paginate()."""
    buggy = (case.repo_dir / "paginator.py").read_text(encoding="utf-8")
    start, end = buggy.index("def paginate"), buggy.index("def page_count")
    return {
        "path": "paginator.py",
        "old_string": buggy[start:end].rstrip() + "\n",
        "new_string": (
            "def paginate(items, page_size):\n"
            "    if page_size <= 0:\n"
            '        raise ValueError("page_size must be positive")\n'
            "    return [items[i:i + page_size]\n"
            "            for i in range(0, len(items), page_size)]\n"
        ),
    }


# ═════════════════════════════════════════════════════════════════════════════
# P1 — parity with run_issue on the same repository and issue
# ═════════════════════════════════════════════════════════════════════════════

class ProductionRecorder:
    """Pass-through wrappers that record what run_issue does, installed before
    the `pipeline` fixture runs it (and still in place for run_case after).

    The first extract_locations call is run_issue's, on its fresh clone: that
    workspace is copied out and becomes the harness case's repository, so both
    sides see the same files and the same issue text.
    """

    def __init__(self, monkeypatch, tmp_path: Path):
        self.tmp = tmp_path
        self.repo = tmp_path / "clone-snapshot"
        self.issue: str | None = None
        self.context_calls = {"extract_locations": [], "build_repo_map": []}
        self.coder_inits: list[dict] = []
        self.coder_tasks: list[str] = []
        self.coder_plans: list = []

        real_extract = localize_mod.extract_locations
        real_map = repomap_mod.build_repo_map
        real_init = loop_mod.ReActAgent.__init__
        real_run = loop_mod.ReActAgent.run
        real_run_with_plan = loop_mod.ReActAgent.run_with_plan

        def extract(*args, **kwargs):
            call = inspect.signature(real_extract).bind(*args, **kwargs)
            call.apply_defaults()
            a = dict(call.arguments)
            workspace = Path(a.pop("workspace"))
            if self.issue is None:
                self.issue = a["issue_text"]
                shutil.copytree(workspace, self.repo, ignore=shutil.ignore_patterns(
                    ".git", "__pycache__", ".pytest_cache"))
            self.context_calls["extract_locations"].append(a)
            return real_extract(*args, **kwargs)

        def repo_map(*args, **kwargs):
            call = inspect.signature(real_map).bind(*args, **kwargs)
            call.apply_defaults()
            a = dict(call.arguments)
            a.pop("root")
            self.context_calls["build_repo_map"].append(a)
            return real_map(*args, **kwargs)

        def init(agent, *args, **kwargs):
            call = inspect.signature(real_init).bind(agent, *args, **kwargs)
            call.apply_defaults()
            a = dict(call.arguments)
            a.pop("self")
            self.coder_inits.append(a)
            real_init(agent, *args, **kwargs)

        def run(agent, task):
            self.coder_tasks.append(task)
            return real_run(agent, task)

        def run_with_plan(agent, task, plan, *a, **k):
            self.coder_plans.append(plan)
            return real_run_with_plan(agent, task, plan, *a, **k)

        monkeypatch.setattr(localize_mod, "extract_locations", extract)
        monkeypatch.setattr(repomap_mod, "build_repo_map", repo_map)
        monkeypatch.setattr(loop_mod.ReActAgent, "__init__", init)
        monkeypatch.setattr(loop_mod.ReActAgent, "run", run)
        monkeypatch.setattr(loop_mod.ReActAgent, "run_with_plan", run_with_plan)

    def case(self) -> EvalCase:
        """The harness case: run_issue's clone, its issue text, and a hidden
        test that always passes (resolution is not what these tests compare)."""
        assert self.issue is not None, "run_issue never built the KNOWN LOCATIONS block"
        hidden = self.tmp / "hidden"
        hidden.mkdir(exist_ok=True)
        (hidden / "test_ok.py").write_text("def test_ok():\n    pass\n")
        return EvalCase(name="parity", issue=self.issue, repo_dir=self.repo,
                        hidden_tests_dir=hidden)


def index_reports_chunks(monkeypatch):
    """Make the harness see a non-empty index without an embedding model, so
    its Planner call is the retrieval-on call run_issue makes."""
    class OneChunk:
        def get(self, **kw):
            return {"ids": ["chunk-1"]}

        def delete(self, **kw):
            pass

    monkeypatch.setattr(retrieval_mod, "index_repo", lambda root: 1)
    monkeypatch.setattr(retrieval_mod, "get_collection", lambda: OneChunk())
    monkeypatch.setattr(retrieval_mod, "drop_repo", lambda root: True)
    monkeypatch.setattr(retrieval_mod, "get_embedder", FixedVectorModel)


class TestParityWithRunIssue:
    def test_planner_and_coder_get_the_inputs_run_issue_gives_them(
            self, pipeline, monkeypatch, tmp_path):
        rec = ProductionRecorder(monkeypatch, tmp_path)
        result, cap = pipeline()
        assert result["status"] == "completed", result
        assert cap["planner_calls"], "run_issue never called the Planner"
        prod_call = cap["planner_calls"][0]
        # run_issue passes the issue text positionally; the conftest spy keeps
        # only the keyword arguments, and extract_locations saw the same text.
        prod = bound_args((rec.issue, prod_call["workspace"]), prod_call["kwargs"])
        prod_task = rec.coder_tasks[0]

        # The harness on the same clone and issue. Its Planner returns the
        # plan run_issue's did, so the Coder's task must come out identical.
        planner = PlannerSpy(plan=rec.coder_plans[0])
        monkeypatch.setattr(planner_mod, "run_planner", planner)
        index_reports_chunks(monkeypatch)
        run_case(rec.case(), provider=ScriptedProvider([done()]), use_reviewer=False)
        assert len(planner.calls) == 1, "run_case did not call the Planner once"
        ours = bound_args(*planner.calls[0])

        # The fixture carries real signal, so an omitted input cannot pass by
        # both sides being empty.
        assert "KNOWN LOCATIONS" in prod["known_locations"]
        assert prod["repo_map"].strip()

        # Set aside the arguments that are objects of each run rather than
        # inputs; every other argument, defaults included, must be equal.
        objects = {}
        for name in ("workspace", "budget", "on_model_switch", "provider"):
            objects[name] = (prod.pop(name), ours.pop(name))
        assert ours == prod
        assert all(isinstance(b, Budget) for b in objects["budget"])
        assert [callable(f) for f in objects["on_model_switch"]] == [True, True]
        # (`provider` is run_case's injection point; run_issue resolves its own.)

        # Both sides built the context with the same functions and arguments.
        for builder, calls in rec.context_calls.items():
            assert len(calls) == 2, f"{builder}: {len(calls)} calls, expected run_issue's and run_case's"
            assert calls[1] == calls[0], builder
        # The Coder is built the same way (the same run objects set aside)...
        assert len(rec.coder_inits) == 2
        prod_init, our_init = rec.coder_inits
        for name in ("workspace", "budget", "on_model_switch", "provider"):
            prod_init.pop(name), our_init.pop(name)
        assert our_init == prod_init
        # ...and its task is byte-for-byte run_issue's.
        assert rec.coder_tasks[1] == prod_task

    def test_review_loop_matches_run_issue(self, pipeline, monkeypatch, tmp_path):
        monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
        # Keeps .pyc files out of both staged diffs: one written by a test run
        # differs from run to run, and so does its blob hash in the diff.
        # _scrubbed_env passes this through to every test subprocess.
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        rec = ProductionRecorder(monkeypatch, tmp_path)
        result, cap = pipeline(reviewer_verdicts=("request_changes", "approve"),
                               verify_tests=True)
        assert result["status"] == "completed", result
        prod_reviews = cap["reviewer_calls"]
        assert len(prod_reviews) == 2, "run_issue should review, re-run the Coder, review again"

        monkeypatch.setattr(planner_mod, "run_planner", PlannerSpy(plan=rec.coder_plans[0]))
        # The concern conftest's Reviewer raises, so both feedback tasks quote
        # the same review.
        reviewer = ReviewerSpy(["request_changes", "approve"],
                               concern="handle the empty page case")
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        coder = ScriptedProvider(pipeline.coder_script())
        r = run_case(rec.case(), provider=coder, use_retrieval=False)

        assert len(reviewer.calls) == len(prod_reviews)
        for i, (prod, ours) in enumerate(zip(prod_reviews, reviewer.calls)):
            assert ours["diff"] == prod["diff"], f"round {i + 1}"
            assert (ours["test_output"].splitlines()[0]
                    == prod["test_output"].splitlines()[0]), f"round {i + 1}"
        # Both re-runs were feedback tasks: run_issue's Coder runs are tasks
        # 0-1, run_case's 2-3, and the harness's 4th model call opens the
        # re-run's conversation. The re-run's task, with the diff and summary
        # of the previous round, is byte-for-byte run_issue's.
        assert len(rec.coder_tasks) == 4
        assert rec.coder_tasks[3] == rec.coder_tasks[1]
        assert "REVIEWER FEEDBACK" in coder.first_message(3)
        assert (r.review_verdict, r.review_rounds, r.coder_reruns) == ("approve", 2, 1)

    def test_refused_follow_up_review_is_handled_as_run_issue_handles_it(
            self, pipeline, monkeypatch, tmp_path):
        """Round 1 asks for changes; the follow-up round is refused because
        the budget is spent. run_issue keeps round 1's review (its PR keeps
        the concern and says the re-run went unreviewed), so the harness must
        record round 1's review too, and count no call for the refusal."""
        monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
        rec = ProductionRecorder(monkeypatch, tmp_path)
        result, cap = pipeline(reviewer_verdicts=("request_changes", "budget_exhausted"))
        assert result["status"] == "completed", result
        assert len(cap["reviewer_calls"]) == 2
        assert "- handle the empty page case" in cap["pr_body"]
        assert "The Coder's latest changes were not reviewed." in cap["pr_body"]

        monkeypatch.setattr(planner_mod, "run_planner", PlannerSpy(plan=rec.coder_plans[0]))
        reviewer = ReviewerSpy(["request_changes", "budget_exhausted"],
                               concern="handle the empty page case")
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        r = run_case(rec.case(), provider=ScriptedProvider(pipeline.coder_script()),
                     use_retrieval=False)

        assert len(reviewer.calls) == 2
        assert (r.review_verdict, r.review_status) == ("request_changes", "reviewed")
        assert r.review_concerns == ["handle the empty page case"]
        assert (r.review_rounds, r.coder_reruns) == (1, 1)
        assert r.review_followup_skipped == (
            "Review skipped because the run budget is exhausted (max_steps).")

    def test_unfinished_rerun_is_undone_as_run_issue_undoes_it(
            self, pipeline, monkeypatch, tmp_path):
        """Round 1 asks for changes; the Coder's re-run edits paginate.py and
        creates a file, then its next model call fails (status 'error').
        run_issue undoes those edits before the PR, so the harness must score
        the edits round 1 reviewed: its hidden test checks the workspace."""
        monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)

        def script():
            return pipeline.coder_script() + [
                LLMResponse(text="", stop_reason="tool_use", usage=U, tool_calls=[
                    ToolCall("r1", "edit_file", {
                        "path": "paginate.py", "old_string": "return n // per",
                        "new_string": "raise RuntimeError('half-done refactor')"}),
                    ToolCall("r2", "edit_file", {
                        "path": "scratch.py", "old_string": "", "new_string": "x = 1\n"}),
                ]),
                RuntimeError("the provider SDK blew up"),
            ]

        rec = ProductionRecorder(monkeypatch, tmp_path)
        result, cap = pipeline(coder_calls=script(),
                               reviewer_verdicts=("request_changes", "approve"))
        assert result["status"] == "completed", result
        assert len(cap["reviewer_calls"]) == 1
        shipped = cap["submitted_files"]
        assert "half-done" not in shipped["paginate.py"]
        assert "scratch.py" not in shipped and "tests/test_paginate.py" in shipped
        assert "its edits were undone" in cap["pr_body"]

        assert rec.issue is not None, "run_issue never built the KNOWN LOCATIONS block"
        hidden = tmp_path / "hidden-reviewed"
        hidden.mkdir()
        (hidden / "test_reviewed_edits.py").write_text(
            "from pathlib import Path\n\n"
            "def test_scored_on_the_reviewed_edits():\n"
            "    assert 'half-done' not in Path('paginate.py').read_text()\n"
            "    assert not Path('scratch.py').exists()\n"
            "    assert Path('tests/test_paginate.py').exists()\n")
        case = EvalCase(name="parity", issue=rec.issue, repo_dir=rec.repo,
                        hidden_tests_dir=hidden)
        monkeypatch.setattr(planner_mod, "run_planner", PlannerSpy(plan=rec.coder_plans[0]))
        reviewer = ReviewerSpy(["request_changes", "approve"],
                               concern="handle the empty page case")
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        r = run_case(case, provider=ScriptedProvider(script()), use_retrieval=False)

        assert len(reviewer.calls) == 1
        assert r.resolved, r.hidden_test_tail
        assert r.coder_rerun_unfinished == "error"
        assert (r.review_verdict, r.review_rounds, r.coder_reruns) == ("request_changes", 1, 1)
        assert r.review_followup_skipped is None


# ═════════════════════════════════════════════════════════════════════════════
# P2 — the review stage
# ═════════════════════════════════════════════════════════════════════════════

class TestReviewStage:
    @pytest.fixture(autouse=True)
    def _settings(self, monkeypatch):
        monkeypatch.setattr(wt, "MAX_REVIEW_ROUNDS", 2)
        monkeypatch.setattr(wt, "VERIFY_TESTS", True)

    def test_requested_changes_go_back_to_the_coder(self, offbyone, monkeypatch):
        """The Coder claims success without a fix; the Reviewer objects; the
        re-run fixes it. The verdict is recorded and the review now changes
        `resolved`, which --no-reviewer can therefore measure."""
        def coder():
            return ScriptedProvider([
                done("All done, tests pass!"),                 # first pass: no fix
                tool("edit_file", **paginate_fix(offbyone)),   # re-run: the fix
                done("Fixed the last page."),
            ])

        reviewer = ReviewerSpy(["request_changes", "approve"])
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        scripted = coder()
        r = run_case(offbyone, provider=scripted, use_planner=False,
                     use_retrieval=False, max_steps=10)

        assert r.resolved, r.hidden_test_tail
        assert (r.review_verdict, r.review_status) == ("approve", "reviewed")
        assert (r.review_rounds, r.coder_reruns) == (2, 1)
        assert r.review_concerns == []
        assert r.review_followup_skipped is None     # the re-run was reviewed
        feedback = scripted.first_message(1)
        assert "REVIEWER FEEDBACK" in feedback
        assert "the final partial page is still dropped" in feedback
        # One budget: 3 Coder calls and 2 Reviewer calls.
        assert r.steps == 5

        # The same Coder without the Reviewer stops at its false claim.
        alone = run_case(offbyone, provider=coder(), use_planner=False,
                         use_reviewer=False, use_retrieval=False, max_steps=10)
        assert not alone.resolved and alone.false_completion
        assert (alone.review_verdict, alone.review_rounds) == (None, 0)

    def test_rounds_are_capped_and_the_last_verdict_kept(self, offbyone, monkeypatch):
        reviewer = ReviewerSpy(["request_changes"] * 5)
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        r = run_case(offbyone, provider=ScriptedProvider([done()]),
                     use_planner=False, use_retrieval=False)
        assert len(reviewer.calls) == 2
        assert (r.review_verdict, r.review_rounds, r.coder_reruns) == ("request_changes", 2, 1)
        assert r.review_concerns == ["the final partial page is still dropped"]

    def test_review_refused_for_budget_is_no_round_and_no_approval(self, offbyone,
                                                                    monkeypatch):
        """The Coder's finishing call uses up --max-steps, so the real
        run_reviewer refuses without calling a model. That is not a Reviewer
        call, and the case was not approved: it was not reviewed."""
        monkeypatch.setattr(wt, "VERIFY_TESTS", False)
        scripted = ScriptedProvider([done()])
        r = run_case(offbyone, provider=scripted, use_planner=False,
                     use_retrieval=False, max_steps=1)

        assert r.agent_status == "completed"
        assert len(scripted.calls) == 1, "a model was called on a spent budget"
        assert (r.review_verdict, r.review_status) == ("approve", "unavailable")
        assert (r.review_rounds, r.coder_reruns) == (0, 0)
        assert r.row().endswith(" review=unavailable"), r.row()

    def test_refused_follow_up_keeps_the_previous_review(self, offbyone, monkeypatch):
        """Round 1 (the real run_reviewer) asks for changes; the re-run's
        finishing call uses up the budget, so round 2 is refused. The case
        keeps round 1's review, as run_issue does, and counts one call."""
        monkeypatch.setattr(wt, "VERIFY_TESTS", False)
        request_changes = LLMResponse(text=json.dumps({
            "verdict": "request_changes",
            "concerns": ["the final partial page is still dropped"],
            "testable_concerns": [], "confidence": "high",
            "summary": "The fix is incomplete.",
        }), stop_reason="end_turn", usage=U, tool_calls=[])
        # One provider serves every stage: the Coder, round 1, the re-run.
        scripted = ScriptedProvider([done("first pass"), request_changes,
                                     done("second pass")])
        r = run_case(offbyone, provider=scripted, use_planner=False,
                     use_retrieval=False, max_steps=3)

        assert len(scripted.calls) == 3, "a model was called on a spent budget"
        assert (r.review_verdict, r.review_status) == ("request_changes", "reviewed")
        assert r.review_concerns == ["the final partial page is still dropped"]
        assert (r.review_rounds, r.coder_reruns) == (1, 1)
        assert "run budget is exhausted (max_steps)" in r.review_followup_skipped
        assert r.row().endswith(" review=request_changes"), r.row()

    def test_rerun_that_runs_out_of_budget_is_undone(self, offbyone, monkeypatch):
        """The first pass fixes the bug, the Reviewer still asks for changes,
        and the budget runs out after the re-run's first edit, which breaks
        paginate(). The hidden tests used to score that half-done edit; the
        case is scored on the reviewed fix, the one run_issue would ship."""
        monkeypatch.setattr(wt, "VERIFY_TESTS", False)
        reviewer = ReviewerSpy(["request_changes", "approve"])
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        scripted = ScriptedProvider([
            tool("edit_file", **paginate_fix(offbyone)),        # the fix
            done("Fixed."),
            tool("edit_file", path="paginator.py",               # the re-run
                 old_string="def paginate(items, page_size):\n",
                 new_string=("def paginate(items, page_size):\n"
                             "    raise RuntimeError('half-done refactor')\n")),
            done("never reached"),
        ])
        r = run_case(offbyone, provider=scripted, use_planner=False,
                     use_retrieval=False, max_steps=4)

        # 2 Coder calls + 1 review + the re-run's first call reach max_steps.
        assert len(scripted.calls) == 3
        assert r.agent_status == "completed"
        assert r.resolved, r.hidden_test_tail
        assert r.coder_rerun_unfinished == "max_steps"
        assert (r.review_verdict, r.review_rounds, r.coder_reruns) == ("request_changes", 1, 1)
        assert r.review_followup_skipped is None

    def test_incomplete_coder_run_is_not_reviewed(self, offbyone, monkeypatch):
        reviewer = ReviewerSpy()
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        r = run_case(offbyone, provider=ScriptedProvider([tool("list_dir", path=".")]),
                     use_planner=False, use_retrieval=False, max_steps=2)
        assert r.agent_status == "max_steps"
        assert reviewer.calls == [], "run_issue never reviews a run that did not complete"
        assert (r.review_verdict, r.review_status, r.review_rounds) == (None, None, 0)

    def test_each_rounds_diff_is_taken_after_its_verification_run(self, offbyone,
                                                                  monkeypatch):
        """run_issue's order: whatever a verification run changes in the
        workspace (the repository's tests run there, and the Coder's) is in
        the diff that round's Reviewer reads. The harness took round 2's
        diff before round 2's verification run. Here every verification run
        appends a line to a file."""
        real_verification = wt._run_verification
        runs = []

        def verification_with_a_side_effect(ws, sandbox, baseline_exit):
            outcome = real_verification(ws, sandbox, baseline_exit)
            runs.append(ws)
            with open(Path(ws) / "generated.txt", "a") as f:
                f.write(f"verification run {len(runs)}\n")
            return outcome

        monkeypatch.setattr(wt, "_run_verification", verification_with_a_side_effect)
        reviewer = ReviewerSpy(["request_changes", "approve"])
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        r = run_case(offbyone, provider=ScriptedProvider([done("first pass"),
                                                          done("second pass")]),
                     use_planner=False, use_retrieval=False, max_steps=10)

        assert (len(runs), len(reviewer.calls), r.coder_reruns) == (2, 2, 1)
        for n, call in enumerate(reviewer.calls, 1):
            assert f"+verification run {n}" in call["diff"], f"round {n}"

    def test_reviewer_sees_created_files_and_the_verification_run(self, offbyone, monkeypatch):
        reviewer = ReviewerSpy()
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        regression_test = (
            "import sys, pathlib\n"
            "sys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
            "from paginator import paginate\n\n"
            "def test_last_partial_page():\n"
            "    assert paginate([1, 2, 3], 2) == [[1, 2], [3]]\n"
        )
        run_case(offbyone, provider=ScriptedProvider([
            tool("edit_file", path="test_regression.py", old_string="",
                 new_string=regression_test),
            tool("edit_file", **paginate_fix(offbyone)),
            done("Fixed."),          # never called run_tests itself
        ]), use_planner=False, use_retrieval=False, max_steps=5)

        seen = reviewer.calls[0]
        assert {"paginator.py", "test_regression.py"} <= set(diff_files(seen["diff"]))
        assert seen["test_output"].startswith("[independent verification: passed, exit 0]")

    def test_without_verify_tests_reviewer_reads_the_coders_last_run(
            self, offbyone, monkeypatch):
        monkeypatch.setattr(wt, "VERIFY_TESTS", False)
        reviewer = ReviewerSpy()
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        run_case(offbyone, provider=ScriptedProvider([tool("run_tests"), done()]),
                 use_planner=False, use_retrieval=False, max_steps=5)
        assert reviewer.calls[0]["test_output"].startswith("exit code: 0")

    def test_no_reviewer_runs_none_of_the_review_stage(self, offbyone, monkeypatch):
        reviewer = ReviewerSpy()
        monkeypatch.setattr(reviewer_mod, "run_reviewer", reviewer)
        suite_runs = []
        real_suite = loop_mod.run_test_suite

        def counting_suite(*a, **k):
            suite_runs.append(a)
            return real_suite(*a, **k)

        monkeypatch.setattr(loop_mod, "run_test_suite", counting_suite)
        r = run_case(offbyone, provider=ScriptedProvider([done()]), use_planner=False,
                     use_reviewer=False, use_retrieval=False)
        assert reviewer.calls == [] and suite_runs == []
        assert (r.review_verdict, r.review_rounds, r.coder_reruns) == (None, 0, 0)


# ═════════════════════════════════════════════════════════════════════════════
# P1 (continued) — the Coder's task when the plan has no steps
# ═════════════════════════════════════════════════════════════════════════════

class TestCoderTask:
    def expected(self, case, plan):
        """run_issue's Coder task: run_with_plan(task, plan, repo_map=...,
        known_locations=...)."""
        repo_map = repomap_mod.build_repo_map(
            case.repo_dir, mention_text=case.issue,
            token_budget=int(os.getenv("REPO_MAP_TOKENS", "1500")))
        known = localize_mod.extract_locations(case.issue, case.repo_dir)
        assert repo_map and known   # the issue names `paginate()`
        return ReActAgent._build_planned_task(case.issue, plan, repo_map=repo_map,
                                              known_locations=known)

    def test_no_planner_arm_gets_the_empty_plan_task_with_the_map(self, offbyone):
        coder = ScriptedProvider([done()])
        run_case(offbyone, provider=coder, use_planner=False, use_reviewer=False,
                 use_retrieval=False)
        assert coder.first_message() == self.expected(offbyone, PlannerOutput())

    def test_plan_without_steps_still_goes_through_run_with_plan(self, offbyone, monkeypatch):
        """What run_planner returns when no model produced a usable plan."""
        stepless = PlannerOutput(understanding="(unparseable planner output)")
        monkeypatch.setattr(planner_mod, "run_planner", PlannerSpy(plan=stepless))
        coder = ScriptedProvider([done()])
        run_case(offbyone, provider=coder, use_reviewer=False, use_retrieval=False)
        assert coder.first_message() == self.expected(offbyone, stepless)


# ═════════════════════════════════════════════════════════════════════════════
# P3 — retrieval on and off
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def private_index(monkeypatch):
    """A fresh in-memory Chroma collection for this test alone (its own
    vector dimension), and an embedder that needs no model: fixed vectors for
    indexing, which bypass the embedding cache, and for search queries. The
    client takes default settings, as agent.retrieval's does: Chroma allows
    one in-memory system per process and refuses a second with different
    settings."""
    import chromadb

    client = chromadb.EphemeralClient()
    name = f"test-{uuid.uuid4().hex}"
    coll = client.get_or_create_collection(name)
    monkeypatch.setattr(retrieval_mod, "get_collection", lambda: coll)
    monkeypatch.setattr(retrieval_mod, "embed_many",
                        lambda codes: [fixed_vector(c) for c in codes])
    monkeypatch.setattr(retrieval_mod, "get_embedder", FixedVectorModel)
    yield coll
    client.delete_collection(name)


class TestRetrievalArms:
    def test_no_retrieval_arm_has_no_semantic_retrieval(self, offbyone, monkeypatch):
        loads = []

        class RecordingRetrieval:
            @staticmethod
            def index_file(path, root):
                loads.append(("index_file", path))
                return 1

            @staticmethod
            def assemble_context(*a, **k):
                loads.append(("assemble_context",))
                return ""

        monkeypatch.setattr(loop_mod, "_load_retrieval", lambda: RecordingRetrieval)
        coder = ScriptedProvider([tool("edit_file", **paginate_fix(offbyone)), done()])
        r = run_case(offbyone, provider=coder, use_planner=False, use_reviewer=False,
                     use_retrieval=False)

        assert "retrieve_context" not in coder.calls[0]["tools"]
        assert "retrieve_context" not in coder.calls[0]["system"]
        assert loads == [], "the edit re-indexed the file in the no-retrieval arm"
        assert r.resolved
        assert r.config["retrieval"] is False
        assert r.config["retrieval_requested"] is False
        assert r.config["chunks_indexed"] is None
        assert (r.config["embed_model"], r.config["embed_revision"],
                r.config["embed_trust_remote_code"],
                r.config["embedder_id"]) == (None, None, None, None)

    def test_retrieval_arm_reports_the_index_it_built(self, offbyone, private_index,
                                                      monkeypatch):
        # Dummy settings: the revision pin and the remote-code flag are part
        # of the embedder's identity (retrieval._embedder_id), so an E5 row
        # must say which were on.
        monkeypatch.setattr(retrieval_mod, "EMBED_MODEL_NAME", "dummy/embedder")
        monkeypatch.setattr(retrieval_mod, "EMBED_MODEL_REVISION", "0123abcd")
        monkeypatch.setattr(retrieval_mod, "EMBED_TRUST_REMOTE_CODE", True)
        coder = ScriptedProvider([done()])
        r = run_case(offbyone, provider=coder, use_planner=False, use_reviewer=False)

        # The Coder is production's: retrieve_context and the default prompt.
        assert "retrieve_context" in coder.calls[0]["tools"]
        assert coder.calls[0]["system"] == DEFAULT_SYSTEM
        assert r.config["retrieval"] is True
        assert r.config["chunks_indexed"] > 0
        assert r.config["embed_model"] == "dummy/embedder"
        assert r.config["embed_revision"] == "0123abcd"
        assert r.config["embed_trust_remote_code"] is True
        # The identity the indexer keys its vectors by, from its own function.
        assert r.config["embedder_id"] == retrieval_mod._embedder_id()
        assert r.config["embedder_id"] == "dummy/embedder@0123abcd+trust_remote_code"
        assert private_index.count() == 0, "the case's chunks were not dropped"

    def test_empty_index_is_not_reported_as_retrieval(self, offbyone, private_index,
                                                      monkeypatch):
        """An embedder that cannot load: index_repo logs a failure per file and
        returns normally, having indexed nothing."""
        def no_model(codes):
            raise RuntimeError("failed to load embedding model 'dummy/model'")

        monkeypatch.setattr(retrieval_mod, "embed_many", no_model)
        planner = PlannerSpy()
        monkeypatch.setattr(planner_mod, "run_planner", planner)
        r = run_case(offbyone, provider=ScriptedProvider([done()]), use_reviewer=False)

        assert r.config["retrieval"] is False
        assert r.config["retrieval_requested"] is True
        assert r.config["chunks_indexed"] == 0
        assert planner.calls[0][1]["skip_retrieval"] is True

    def test_model_that_cannot_load_is_not_retrieval_on_a_warm_cache(
            self, offbyone, private_index, monkeypatch, tmp_path):
        """index_repo needs the model only for chunks missing from the
        embedding cache; every search needs it for its query. After a run
        that cached the case's chunks, a model that no longer loads (offline,
        its download deleted, a library upgrade) still fills the index, and
        then every search fails."""
        monkeypatch.setattr(retrieval_mod, "CACHE_DIR", tmp_path / "embedding-cache")
        monkeypatch.setattr(retrieval_mod, "embed_many", REAL_EMBED_MANY)
        earlier_run = tmp_path / "earlier-run"
        shutil.copytree(offbyone.repo_dir, earlier_run)
        assert retrieval_mod.index_repo(str(earlier_run)) > 0
        retrieval_mod.drop_repo(str(earlier_run))

        def no_model():
            raise RuntimeError("failed to load embedding model 'dummy/model'")

        monkeypatch.setattr(retrieval_mod, "get_embedder", no_model)
        filled = []
        real_index_repo = retrieval_mod.index_repo

        def index_repo(root):
            filled.append(real_index_repo(root))
            return filled[-1]

        monkeypatch.setattr(retrieval_mod, "index_repo", index_repo)
        planner = PlannerSpy()
        monkeypatch.setattr(planner_mod, "run_planner", planner)
        r = run_case(offbyone, provider=ScriptedProvider([done()]), use_reviewer=False)

        assert filled and filled[0] > 0, "the cache did not fill the index"
        assert r.config["retrieval"] is False
        assert r.config["chunks_indexed"] == 0
        assert planner.calls[0][1]["skip_retrieval"] is True
        assert private_index.count() == 0, "the case's chunks were not dropped"

    def test_case_is_indexed_where_the_coder_searches_behind_a_symlinked_tmpdir(
            self, offbyone, private_index, monkeypatch, tmp_path):
        """The Coder resolves its workspace, so it searches and re-indexes
        under the resolved path. With the temp dir behind a symlink, as on
        macOS (/var links to /private/var), the case must be indexed and
        dropped under that path too."""
        real_tmp = tmp_path / "real-tmp"
        real_tmp.mkdir()
        linked_tmp = tmp_path / "linked-tmp"
        linked_tmp.symlink_to(real_tmp, target_is_directory=True)
        monkeypatch.setattr(tempfile, "tempdir", str(linked_tmp))
        monkeypatch.delenv("RETRIEVAL_MAX_DISTANCE", raising=False)
        coder = ScriptedProvider([
            tool("retrieve_context", query="paginate drops the last page"),
            tool("edit_file", **paginate_fix(offbyone)),   # re-indexes paginator.py
            done(),
        ])
        r = run_case(offbyone, provider=coder, use_planner=False, use_reviewer=False)

        assert r.config["retrieval"] is True
        assert "# paginator.py" in coder.tool_results[0], coder.tool_results[0]
        assert coder.tool_results[1].startswith("edited paginator.py")
        assert private_index.count() == 0, "chunks were left in the index"


# ═════════════════════════════════════════════════════════════════════════════
# P4 — what ran, and the record of it
# ═════════════════════════════════════════════════════════════════════════════

@pytest.fixture
def role_env(monkeypatch):
    """Dummy, deterministic model settings: whatever .env holds is masked."""
    for var in ("PLANNER_PROVIDER", "PLANNER_MODEL", "CODER_PROVIDER", "CODER_MODEL",
                "REVIEWER_PROVIDER", "REVIEWER_MODEL", "LLM_FALLBACK_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "gemini-eval-model")
    return monkeypatch


class TestRecord:
    def test_injected_provider_is_recorded_for_every_stage(self, offbyone, monkeypatch):
        monkeypatch.setattr(planner_mod, "run_planner", PlannerSpy())
        monkeypatch.setattr(reviewer_mod, "run_reviewer", ReviewerSpy())
        monkeypatch.setattr(wt, "VERIFY_TESTS", False)
        r = run_case(offbyone, provider=ScriptedProvider([done()]), use_retrieval=False)
        same = {"provider": "scripted", "model": "scripted-1"}
        assert (r.provider, r.model) == ("scripted", "scripted-1")
        assert r.models == {"planner": same, "coder": same, "reviewer": same}
        assert r.model_switches == []

    def test_roles_on_different_models_are_recorded_per_role(self, offbyone, role_env):
        role_env.setenv("PLANNER_PROVIDER", "anthropic")
        role_env.setenv("PLANNER_MODEL", "claude-eval-model")
        role_env.setattr(planner_mod, "run_planner", PlannerSpy())
        role_env.setattr(loop_mod, "get_provider_for_role",
                         lambda role, **k: ScriptedProvider([done()], "gemini", "gemini-eval-model"))
        r = run_case(offbyone, use_reviewer=False, use_retrieval=False)

        assert (r.provider, r.model) == ("mixed", "mixed")
        assert r.models == {
            "planner": {"provider": "anthropic", "model": "claude-eval-model"},
            "coder": {"provider": "gemini", "model": "gemini-eval-model"},
        }

    def test_fallback_switch_is_recorded(self, offbyone, role_env):
        primary = ScriptedProvider([ProviderError("503 model overloaded")],
                                   "gemini", "gemini-eval-model")
        fallback = ScriptedProvider([done()], "gemini", "gemini-eval-fallback")
        role_env.setattr(loop_mod, "get_provider_for_role", lambda role, **k: primary)
        role_env.setattr(loop_mod, "get_fallback_for_role", lambda role: fallback)
        r = run_case(offbyone, use_planner=False, use_reviewer=False, use_retrieval=False)

        assert r.agent_status == "completed"
        assert r.model_switches == [{"agent": "Coder", "from": "gemini-eval-model",
                                     "to": "gemini-eval-fallback",
                                     "reason": "503 model overloaded"}]

    def test_provider_that_cannot_be_built_is_a_recorded_failure(self, offbyone, role_env):
        def no_client(role, **k):
            raise ProviderError("could not initialize client: no API key (test)")

        role_env.setattr(loop_mod, "get_provider_for_role", no_client)
        r = run_case(offbyone, use_planner=False, use_reviewer=False, use_retrieval=False)
        assert r.agent_status == "provider_error"
        assert not r.resolved and not r.false_completion

    def test_each_jsonl_row_is_written_when_its_case_finishes(self, tmp_path, monkeypatch):
        cases = tmp_path / "cases"
        for name in ("a-first", "b-second"):
            (cases / name).mkdir(parents=True)
            (cases / name / "case.json").write_text(json.dumps({"issue": "x"}))

        def fake_run_case(case, **kw):
            if case.name == "b-second":
                raise RuntimeError("the sweep died here")
            return CaseResult(case.name, resolved=True, agent_status="completed",
                              false_completion=False, review_verdict="approve",
                              provider="scripted", model="scripted-1")

        monkeypatch.setattr(harness, "run_case", fake_run_case)
        out = tmp_path / "results.jsonl"
        with pytest.raises(RuntimeError):
            harness.main(["--cases", str(cases), "--json", str(out)])

        rows = [json.loads(line) for line in out.read_text().splitlines()]
        assert [row["case"] for row in rows] == ["a-first"]
        for key in ("review_verdict", "review_rounds", "review_concerns", "coder_reruns",
                    "review_followup_skipped", "coder_rerun_unfinished", "provider",
                    "model", "models", "model_switches"):
            assert key in rows[0]


# ═════════════════════════════════════════════════════════════════════════════
# P5 — hidden tests run with the scrubbed environment
# ═════════════════════════════════════════════════════════════════════════════

def test_hidden_tests_do_not_see_secrets(tmp_path, monkeypatch):
    """The hidden tests import code the model wrote; like every host-side test
    run in production, they must not find credentials in their environment."""
    case_dir = tmp_path / "case"
    (case_dir / "repo").mkdir(parents=True)
    (case_dir / "repo" / "mod.py").write_text("X = 1\n")
    (case_dir / "hidden_tests").mkdir()
    (case_dir / "hidden_tests" / "test_env.py").write_text(
        "import os\n\n"
        "def test_no_credentials_in_reach():\n"
        "    for name in ('GITHUB_TOKEN', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY',\n"
        "                 'EVAL_DUMMY_SECRET_TOKEN'):\n"
        "        assert name not in os.environ, name\n"
        "    assert os.environ.get('EVAL_HARMLESS_SETTING') == '1'\n"
    )
    (case_dir / "case.json").write_text(json.dumps({"issue": "x"}))
    monkeypatch.setenv("GITHUB_TOKEN", "dummy-github-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-anthropic-key")
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-gemini-key")
    monkeypatch.setenv("EVAL_DUMMY_SECRET_TOKEN", "dummy")
    monkeypatch.setenv("EVAL_HARMLESS_SETTING", "1")

    case = EvalCase.load(case_dir)
    ws = harness._init_workspace(case, tmp_path / "work")
    code, out = harness._run_hidden_tests(case, ws)
    assert code == 0, out


def test_the_fixture_workspace_ignores_what_running_the_code_writes(tmp_path):
    """As clone() does in production: bytecode a case directory holds from an
    earlier local run stays out of the baseline commit, and what the run
    writes stays out of the diff the Reviewer gets. Before, the Reviewer of
    one live run flagged the .pyc files in its diff."""
    import subprocess

    from workers.tasks import _capture_diff

    case_dir = tmp_path / "case"
    (case_dir / "repo" / "__pycache__").mkdir(parents=True)
    (case_dir / "repo" / "mod.py").write_text("X = 1\n")
    (case_dir / "repo" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"stale")
    (case_dir / "case.json").write_text(json.dumps({"issue": "x"}))

    ws = harness._init_workspace(EvalCase.load(case_dir), tmp_path / "work")
    tracked = subprocess.run(["git", "-C", str(ws), "ls-files"], capture_output=True,
                             text=True, check=True).stdout.split()
    assert tracked == ["mod.py"]

    (ws / "mod.py").write_text("X = 2\n")
    (ws / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"rewritten by the run")
    (ws / ".coverage").write_text("written by the run\n")
    diff = _capture_diff(ws)
    assert "+X = 2" in diff
    assert ".pyc" not in diff and ".coverage" not in diff


def _live_with(marker: str) -> list[int]:
    """Live processes whose command line contains `marker` (a zombie's is empty)."""
    pids = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            with contextlib.suppress(OSError):
                if marker.encode() in Path(f"/proc/{entry}/cmdline").read_bytes():
                    pids.append(int(entry))
    return pids


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_hidden_tests_leave_nothing_running_and_cannot_break_scoring(tmp_path, monkeypatch):
    """The hidden tests run as production's host-side test runs do: a process
    they leave in the background, holding the output pipes, neither stalls
    the run nor outlives it, and output that is not UTF-8 cannot stop the
    scoring of the case."""
    monkeypatch.setattr(harness, "HIDDEN_TEST_TIMEOUT", 30)
    marker = f"eval-leftover-{uuid.uuid4().hex}"
    case_dir = tmp_path / "case"
    (case_dir / "repo").mkdir(parents=True)
    (case_dir / "repo" / "mod.py").write_text("X = 1\n")
    hidden = case_dir / "hidden_tests"
    hidden.mkdir()
    # -s: pytest captures nothing, so the background process inherits the
    # pipes the harness reads, and the byte below reaches them as written.
    (hidden / "pytest.ini").write_text("[pytest]\naddopts = -s\n")
    (hidden / "test_leftover.py").write_text(
        "import subprocess, sys\n\n"
        "def test_starts_a_background_process():\n"
        f"    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', {marker!r}])\n"
        "    sys.stdout.buffer.write(b'\\x8d not utf-8\\n')\n"
        "    sys.stdout.flush()\n"
    )
    (case_dir / "case.json").write_text(json.dumps({"issue": "x"}))

    case = EvalCase.load(case_dir)
    ws = harness._init_workspace(case, tmp_path / "work")
    started = time.monotonic()
    try:
        code, out = harness._run_hidden_tests(case, ws)
        assert code == 0, out
        assert "not utf-8" in out
        assert time.monotonic() - started < 25, "the run waited for the background process"
        deadline = time.monotonic() + 5
        while _live_with(marker) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _live_with(marker), "the background process outlived the run"
    finally:
        for pid in _live_with(marker):
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
