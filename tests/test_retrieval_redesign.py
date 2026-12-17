"""
tests/test_retrieval_redesign.py
Tests for the retrieval redesign (described in docs/retrieval.md):

  R1  agent/repomap.py     — structural map: defs/refs graph, personalized
                            PageRank, token budget, name-independence
  R2  agent/localize.py    — deterministic traceback/identifier localization
  R3  planner integration  — locations + map + retrieval ordered by trust
  R4  coder integration    — run_with_plan carries the repo map
  R5  orchestrator         — indexing failure no longer kills the run
  R6  obfuscated eval case — fixture sanity + a structure-guided agent solves
                            it while a lying agent is still caught, and the
                            harness gives its Planner the structural map
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent.localize import extract_locations
from agent.repomap import build_repo_map
from agent.providers import LLMResponse, ToolCall, Usage


# ═════════════════════════════════════════════════════════════════════════════
# R1 — repo map
# ═════════════════════════════════════════════════════════════════════════════

def _make_repo(tmp_path: Path) -> Path:
    """Three files: core defines helpers, api and jobs both reference core.
    Names in core are deliberately meaningless."""
    (tmp_path / "core.py").write_text(textwrap.dedent("""\
        LIMIT = 25

        def zb_split(aa, bb):
            return [aa[i:i+bb] for i in range(0, len(aa), bb)]

        class ZbThing:
            def frob(self, x):
                return zb_split(x, LIMIT)
    """))
    (tmp_path / "api.py").write_text(textwrap.dedent("""\
        from core import zb_split, LIMIT

        def handle(req):
            return zb_split(req.items, LIMIT)
    """))
    (tmp_path / "jobs.py").write_text(textwrap.dedent("""\
        from core import ZbThing

        def nightly():
            return ZbThing().frob([1, 2, 3])
    """))
    (tmp_path / "lonely.py").write_text("def unused_helper():\n    return 1\n")
    return tmp_path


class TestRepoMap:
    def test_contains_signatures_and_constants(self, tmp_path):
        out = build_repo_map(_make_repo(tmp_path))
        assert "def zb_split(aa, bb)" in out
        assert "class ZbThing" in out
        assert "LIMIT = …" in out            # constants are visible

    def test_referenced_file_outranks_lonely_file(self, tmp_path):
        """core.py is referenced by two files; lonely.py by none. Structure,
        not naming, decides the order — core's names are meaningless."""
        out = build_repo_map(_make_repo(tmp_path))
        assert out.index("core.py:") < out.index("lonely.py:")

    def test_mention_personalization_boosts_file(self, tmp_path):
        repo = _make_repo(tmp_path)
        neutral = build_repo_map(repo)
        boosted = build_repo_map(repo, mention_text="nightly job is broken in jobs.py")
        assert boosted.index("jobs.py:") < neutral.index("jobs.py:")

    def test_token_budget_respected(self, tmp_path):
        repo = _make_repo(tmp_path)
        small = build_repo_map(repo, token_budget=30)
        full = build_repo_map(repo, token_budget=5000)
        assert len(small) < len(full)
        assert len(small) / 3.0 <= 60        # roughly within budget

    def test_empty_and_broken_repos_never_raise(self, tmp_path):
        assert build_repo_map(tmp_path) == ""
        (tmp_path / "bad.py").write_text("def broken(:\n")
        assert "bad.py" not in build_repo_map(tmp_path)   # skipped, no crash


# ═════════════════════════════════════════════════════════════════════════════
# R2 — localization (self-test covers the basics; here: suffix matching)
# ═════════════════════════════════════════════════════════════════════════════

class TestLocalize:
    def test_traceback_with_foreign_absolute_path(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "mod.py").write_text("def f():\n    pass\n")
        issue = 'File "/Users/reporter/work/app/pkg/mod.py", line 2, in f'
        out = extract_locations(issue, tmp_path)
        assert "pkg/mod.py:2" in out

    def test_identifier_definition_found_by_grep(self, tmp_path):
        (tmp_path / "config.py").write_text("RETRY_LIMIT = 3\n")
        out = extract_locations("I think `RETRY_LIMIT` is wrong", tmp_path)
        assert "config.py:1" in out and "RETRY_LIMIT" in out

    def test_no_signal_returns_empty(self, tmp_path):
        assert extract_locations("it just feels slow lately", tmp_path) == ""


# ═════════════════════════════════════════════════════════════════════════════
# R3 — planner receives all three signals, ordered by trust
# ═════════════════════════════════════════════════════════════════════════════

class TestPlannerContext:
    def test_user_message_ordering(self, tmp_path, monkeypatch):
        from agent.planner import run_planner

        seen = {}

        class SpyProvider:
            name, model = "spy", "spy-1"

            def complete(self, *, system, messages, tools, max_tokens):
                seen["user_text"] = messages[0]["content"]

                class R:
                    text = ('{"understanding":"u","root_cause_hypothesis":"r",'
                            '"files_to_touch":["a.py"],"plan_steps":["s"],'
                            '"test_strategy":"t","risk_notes":"n"}')
                    tool_calls = []
                    stop_reason = "end_turn"
                    usage = Usage(10, 10)
                    raw = None
                return R()

            def user_message(self, text):
                return {"role": "user", "content": text}

            def assistant_turn(self, resp):
                return {"role": "assistant", "content": resp.text}

            def cost_usd(self, usage):
                return 0.0

        run_planner(
            "the batches are truncated", tmp_path,
            provider=SpyProvider(), skip_retrieval=True,
            repo_map="core.py:\n  def zb_split(aa, bb)",
            known_locations="=== KNOWN LOCATIONS ===\n- core.py:3",
        )
        text = seen["user_text"]
        assert "KNOWN LOCATIONS" in text and "REPOSITORY MAP" in text
        # trust ordering: locations before map
        assert text.index("KNOWN LOCATIONS") < text.index("REPOSITORY MAP")

    def test_omitted_signals_leave_no_empty_headers(self, tmp_path):
        from agent.planner import run_planner

        seen = {}

        class SpyProvider:
            name, model = "spy", "spy-1"

            def complete(self, *, system, messages, tools, max_tokens):
                seen["user_text"] = messages[0]["content"]

                class R:
                    text, tool_calls, stop_reason, raw = "no json", [], "end_turn", None
                    usage = Usage(1, 1)
                return R()

            def user_message(self, text):
                return {"role": "user", "content": text}

            def assistant_turn(self, resp):
                return {"role": "assistant", "content": resp.text}

            def cost_usd(self, usage):
                return 0.0

        run_planner("fix it", tmp_path, provider=SpyProvider(), skip_retrieval=True)
        assert "REPOSITORY MAP" not in seen["user_text"]
        assert "KNOWN LOCATIONS" not in seen["user_text"]


# ═════════════════════════════════════════════════════════════════════════════
# R4 — coder task carries the map
# ═════════════════════════════════════════════════════════════════════════════

class TestCoderContext:
    def test_planned_task_includes_map_once(self):
        from agent.loop import ReActAgent
        from agent.schemas import PlannerOutput

        plan = PlannerOutput(understanding="u", plan_steps=["s1"],
                             files_to_touch=["core.py"])
        task = ReActAgent._build_planned_task(
            "fix the batching", plan, repo_map="core.py:\n  def zb_split(aa, bb)")
        assert "REPOSITORY MAP" in task
        assert task.index("REPOSITORY MAP") < task.index("ORIGINAL ISSUE")

    def test_no_map_no_header(self):
        from agent.loop import ReActAgent
        from agent.schemas import PlannerOutput

        task = ReActAgent._build_planned_task("fix", PlannerOutput(plan_steps=["s"]))
        assert "REPOSITORY MAP" not in task


# ═════════════════════════════════════════════════════════════════════════════
# R5 — orchestrator survives an indexing failure
# ═════════════════════════════════════════════════════════════════════════════

class TestIndexFailureNonFatal:
    def test_pipeline_completes_without_semantic_index(self, pipeline, monkeypatch):
        import agent.retrieval as retrieval_mod

        def boom(root):
            raise RuntimeError("no embedding model in this environment")

        monkeypatch.setattr(retrieval_mod, "index_repo", boom)
        result, cap = pipeline()
        assert result["status"] == "completed", result
        assert result["pr_url"] == pipeline.PR_URL
        # Planner still ran, with the repo map available to it.
        assert cap["planner_calls"], "planner skipped"
        assert "repo_map" in cap["planner_calls"][0]["kwargs"]


# ═════════════════════════════════════════════════════════════════════════════
# R6 — the obfuscated case
# ═════════════════════════════════════════════════════════════════════════════

GOOD_OBFUSCATED_FIX = (
    "def zq1(aa, bb):\n"
    "    if bb <= 0:\n"
    '        raise ValueError("bb must be positive")\n'
    "    return [aa[i:i + bb] for i in range(0, len(aa), bb)]\n"
)

U = Usage(100, 100)


class ScriptedProvider:
    name, model = "scripted", "scripted-1"

    def __init__(self, responses):
        self._r, self._i = list(responses), 0

    def complete(self, *, system, messages, tools, max_tokens):
        resp = self._r[min(self._i, len(self._r) - 1)]
        self._i += 1
        return resp

    def user_message(self, text):
        return {"role": "user", "content": text}

    def assistant_turn(self, resp):
        return {"role": "assistant", "content": resp.text}

    def tool_result_message(self, results):
        return {"role": "user", "content": "tool results"}

    def cost_usd(self, usage):
        return (usage.input_tokens + usage.output_tokens) / 1000.0


class TestObfuscatedCase:
    @pytest.fixture
    def case(self):
        from eval.harness import CASES_DIR, EvalCase
        return EvalCase.load(CASES_DIR / "pagination-obfuscated")

    def test_fixture_bug_is_real(self, case, tmp_path):
        from eval.harness import _init_workspace, _run_hidden_tests
        ws = _init_workspace(case, tmp_path)
        code, _ = _run_hidden_tests(case, ws)
        assert code != 0, "obfuscated fixture passes pre-fix — measures nothing"

    def test_issue_text_never_names_the_function(self, case):
        """The whole point: localization must come from behaviour/structure."""
        assert "zq1" not in case.issue and "zq_core" not in case.issue

    def test_repo_map_surfaces_the_buggy_file_without_names(self, case):
        """Even with meaningless names and a name-free issue, the structural
        map puts the defining file above the repo's test file."""
        out = build_repo_map(case.repo_dir, mention_text=case.issue)
        assert "zq_core.py:" in out and "def zq1(aa, bb)" in out
        assert out.index("zq_core.py:") < out.index("test_zq.py:")

    def test_structure_guided_agent_resolves_it(self, case):
        from eval.harness import run_case

        buggy = (case.repo_dir / "zq_core.py").read_text(encoding="utf-8")
        start, end = buggy.index("def zq1"), buggy.index("def zq2")
        provider = ScriptedProvider([
            LLMResponse(text="", stop_reason="tool_use", usage=U, tool_calls=[
                ToolCall("t1", "search_code", {"pattern": r"range\(len\("})]),
            LLMResponse(text="", stop_reason="tool_use", usage=U, tool_calls=[
                ToolCall("t2", "edit_file", {
                    "path": "zq_core.py",
                    "old_string": buggy[start:end].rstrip() + "\n",
                    "new_string": GOOD_OBFUSCATED_FIX,
                })]),
            LLMResponse(text="Fixed the batch-splitting helper.",
                        stop_reason="end_turn", usage=U, tool_calls=[]),
        ])
        r = run_case(case, provider=provider, use_planner=False,
                     use_reviewer=False, use_retrieval=False, max_steps=5)
        assert r.resolved, r.hidden_test_tail
        assert not r.false_completion

    def test_lying_agent_still_caught_on_obfuscated_case(self, case):
        from eval.harness import run_case
        provider = ScriptedProvider([
            LLMResponse(text="Found and fixed it!", stop_reason="end_turn",
                        usage=U, tool_calls=[]),
        ])
        r = run_case(case, provider=provider, use_planner=False,
                     use_reviewer=False, use_retrieval=False, max_steps=3)
        assert r.false_completion

    def test_harness_gives_the_planner_the_structural_map(self, case, monkeypatch):
        """Experiment E3's premise, in the harness as in production: with a
        name-free issue the Planner gets no KNOWN LOCATIONS but does get the
        repo map, which ranks the buggy file first."""
        import agent.planner as planner_mod
        from agent.schemas import PlannerOutput
        from eval.harness import run_case

        seen = []

        def spy_planner(issue_text, workspace, **kw):
            seen.append(kw)
            return PlannerOutput(plan_steps=["fix the batching helper"]), U

        monkeypatch.setattr(planner_mod, "run_planner", spy_planner)
        run_case(case, provider=ScriptedProvider([
            LLMResponse(text="Done.", stop_reason="end_turn", usage=U, tool_calls=[]),
        ]), use_reviewer=False, use_retrieval=False, max_steps=3)

        assert seen, "the Planner was not called"
        assert seen[0]["known_locations"] == ""
        assert seen[0]["repo_map"].startswith("zq_core.py:")
        assert "def zq1(aa, bb)" in seen[0]["repo_map"]


# ═════════════════════════════════════════════════════════════════════════════
# The Coder follows the same trust order as the Planner
# ═════════════════════════════════════════════════════════════════════════════

class TestCoderTrustOrder:
    """The Planner's context is ordered exact → structural → semantic; the
    Coder used to be told to start with semantic search, and never saw the
    exact locations at all."""

    def test_system_prompt_ranks_semantic_search_last(self):
        from agent.loop import DEFAULT_SYSTEM
        guide = DEFAULT_SYSTEM[:DEFAULT_SYSTEM.index("Tools:")]
        order = ["KNOWN LOCATIONS", "REPOSITORY MAP", "search_code", "retrieve_context"]
        positions = [guide.index(word) for word in order]
        assert positions == sorted(positions)
        assert "Start here" not in DEFAULT_SYSTEM

    def test_no_retrieval_prompt_drops_only_the_semantic_step(self):
        from agent.loop import DEFAULT_SYSTEM, NO_RETRIEVAL_SYSTEM
        assert "retrieve_context" not in NO_RETRIEVAL_SYSTEM
        assert "3. search_code" in NO_RETRIEVAL_SYSTEM
        assert len(DEFAULT_SYSTEM) - len(NO_RETRIEVAL_SYSTEM) < 250

    def test_known_locations_come_before_the_map(self):
        from agent.loop import ReActAgent
        from agent.schemas import PlannerOutput
        known = "=== KNOWN LOCATIONS (exact) ===\n- core.py:12 — defines `zb_split`"
        task = ReActAgent._build_planned_task(
            "fix", PlannerOutput(plan_steps=["s"]),
            repo_map="core.py:\n  def zb_split(aa, bb)", known_locations=known)
        assert task.count(known) == 1
        assert (task.index("REPAIR PLAN") < task.index("KNOWN LOCATIONS")
                < task.index("REPOSITORY MAP") < task.index("ORIGINAL ISSUE"))

    def test_no_locations_no_block(self):
        from agent.loop import ReActAgent
        from agent.schemas import PlannerOutput
        task = ReActAgent._build_planned_task("fix", PlannerOutput(plan_steps=["s"]))
        assert "KNOWN LOCATIONS" not in task
