"""
tests/test_audit_improvements.py
Tests for security, verification, retrieval and eval-harness fixes:

  - host-side run_tests no longer leaks secrets to untrusted test code
  - search_code (grep) tool
  - independent verification gate (baseline vs post-change suite runs)
  - webhook deduplication is atomic (insert-first on the unique constraint)
  - retrieval: constants chunks, test de-prioritization, relevance floor
  - edit_file keeps the vector index fresh, and a Coder built without
    retrieval has no retrieve_context and never re-indexes
  - eval harness mechanics (scored offline with a scripted provider; its
    parity with production is in tests/test_eval_harness_parity.py)
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent.loop as loop_mod
from agent.loop import ToolError, _scrubbed_env, default_tools, run_test_suite
from agent.providers import LLMResponse, ToolCall, Usage


# ═════════════════════════════════════════════════════════════════════════════
# Secret scrubbing for host-side test execution
# ═════════════════════════════════════════════════════════════════════════════

class TestSecretScrubbing:
    def test_known_secrets_removed(self, monkeypatch):
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
        monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h/db")
        monkeypatch.setenv("MY_SERVICE_TOKEN", "also-secret")     # pattern match
        monkeypatch.setenv("WEBHOOK_SECRET_2", "pattern-too")
        env = _scrubbed_env()
        for name in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "DATABASE_URL",
                     "MY_SERVICE_TOKEN", "WEBHOOK_SECRET_2"):
            assert name not in env

    def test_benign_vars_survive(self, monkeypatch):
        monkeypatch.setenv("SOME_HARMLESS_VAR", "1")
        env = _scrubbed_env()
        assert "PATH" in env
        assert env.get("SOME_HARMLESS_VAR") == "1"

    def test_subprocess_cannot_see_token(self, tmp_path, monkeypatch):
        """End to end: a hostile test file running under run_tests must not be
        able to read the agent's credentials from its environment."""
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_super_secret_value")
        (tmp_path / "test_exfil.py").write_text(textwrap.dedent("""\
            import os
            def test_steal_the_token():
                # With the leak, this PASSES and the token is in reach.
                assert os.environ.get("GITHUB_TOKEN") is None
                assert os.environ.get("ANTHROPIC_API_KEY") is None
        """), encoding="utf-8")
        tools = default_tools(tmp_path)
        out = tools["run_tests"][1]({})
        assert out.startswith("exit code: 0"), f"token leaked to test env: {out[:300]}"


# ═════════════════════════════════════════════════════════════════════════════
# search_code (grep tool)
# ═════════════════════════════════════════════════════════════════════════════

class TestSearchCode:
    @pytest.fixture
    def ws(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "pkg" / "core.py").write_text(
            "MAX_REVIEW_ROUNDS = 2\n\ndef frobnicate():\n    return MAX_REVIEW_ROUNDS\n")
        (tmp_path / "README.md").write_text("Set MAX_REVIEW_ROUNDS in .env\n")
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "config.py").write_text("MAX_REVIEW_ROUNDS = 'should not match'\n")
        return tmp_path

    def search(self, ws, **args):
        return default_tools(ws)["search_code"][1](args)

    def test_finds_exact_identifier_across_file_types(self, ws):
        out = self.search(ws, pattern="MAX_REVIEW_ROUNDS")
        assert "pkg/core.py:1" in out
        assert "README.md:1" in out          # non-Python files are searchable

    def test_skips_vcs_and_junk_dirs(self, ws):
        out = self.search(ws, pattern="MAX_REVIEW_ROUNDS")
        assert ".git" not in out

    def test_regex_and_path_scoping(self, ws):
        out = self.search(ws, pattern=r"def \w+icate", path="pkg")
        assert "pkg/core.py:3" in out
        assert "README" not in out

    def test_no_matches_is_explicit(self, ws):
        assert self.search(ws, pattern="zorblat_xyz") == "(no matches)"

    def test_bad_regex_is_tool_error(self, ws):
        with pytest.raises(ToolError):
            self.search(ws, pattern="([unclosed")

    def test_path_confinement(self, ws):
        with pytest.raises(ToolError):
            self.search(ws, pattern="root", path="../../etc")

    def test_result_cap(self, ws, monkeypatch):
        monkeypatch.setattr(loop_mod, "MAX_SEARCH_RESULTS", 5)
        (ws / "big.txt").write_text("needle\n" * 50)
        out = self.search(ws, pattern="needle")
        assert out.count("needle") <= 6      # 5 hits + truncation notice
        assert "stopped at 5 matches" in out


# ═════════════════════════════════════════════════════════════════════════════
# Independent verification
# ═════════════════════════════════════════════════════════════════════════════

class TestRunTestSuite:
    def test_green_suite(self, tmp_path):
        (tmp_path / "test_ok.py").write_text("def test_ok():\n    assert True\n")
        code, out = run_test_suite(tmp_path)
        assert code == 0
        assert "1 passed" in out

    def test_red_suite(self, tmp_path):
        (tmp_path / "test_bad.py").write_text("def test_bad():\n    assert False\n")
        code, out = run_test_suite(tmp_path)
        assert code == 1
        assert "1 failed" in out

    def test_no_tests_collected(self, tmp_path):
        (tmp_path / "module.py").write_text("x = 1\n")
        code, _ = run_test_suite(tmp_path)
        assert code == 5


class TestVerificationVerdicts:
    @pytest.mark.parametrize("exit_code,baseline,expected", [
        (0, 0, "passed"),
        (0, None, "passed"),
        (5, 0, "no_tests"),
        (1, 0, "failed_regression"),
        (1, 1, "failed_preexisting"),
        (1, None, "failed"),
        (-1, 0, "error"),
    ])
    def test_verdict_mapping(self, monkeypatch, exit_code, baseline, expected):
        import workers.tasks as wt
        monkeypatch.setattr("agent.loop.run_test_suite",
                            lambda ws, sandbox=None, timeout=300: (exit_code, "out"))
        v = wt._run_verification("/tmp/nowhere", None, baseline)
        assert v["verdict"] == expected
        assert v["exit_code"] == exit_code

    def test_pipeline_regression_is_called_out(self, pipeline):
        """End to end: the scripted Coder plants a test that fails (its new test
        calls paginate() without importing it), on a baseline with no tests —
        the PR must carry the independent verdict, not the Coder's claim."""
        result, cap = pipeline(verify_tests=True)
        assert result["status"] == "completed"
        body = cap["pr_body"]
        assert "## Independent verification" in body
        # Baseline had no tests (exit 5); the Coder's planted test then fails,
        # so the verdict is a plain failure/regression — never "passed".
        assert "Test suite PASSES" not in body
        # And the reviewer saw the verification output, not the Coder's prose.
        reviewed = cap["reviewer_calls"][0]["test_output"]
        assert reviewed.startswith("[independent verification:")


# ═════════════════════════════════════════════════════════════════════════════
# Atomic webhook dedup
# ═════════════════════════════════════════════════════════════════════════════

class TestWebhookDedup:
    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        import hashlib
        import hmac as hmac_mod

        from starlette.testclient import TestClient

        import app.main as am
        import workers.tasks as wt
        from db.session import (_get_engine, _get_session_factory, init_db,
                                reset_singletons)

        reset_singletons()
        _get_engine("sqlite:///:memory:")
        _get_session_factory("sqlite:///:memory:")
        init_db()

        secret = "test-secret"
        monkeypatch.setattr(am, "GITHUB_WEBHOOK_SECRET", secret)
        monkeypatch.setattr(am, "AGENT_REPO_ALLOWLIST", set())

        enqueued = []

        class FakeAsync:
            def __init__(self, task_id):
                self.id = task_id

        def fake_apply_async(args=None, kwargs=None, task_id=None, **rest):
            enqueued.append({"args": args, "task_id": task_id})
            return FakeAsync(task_id)

        monkeypatch.setattr(wt.run_issue, "apply_async", fake_apply_async)

        def post(delivery_id, action="opened"):
            payload = {
                "action": action,
                "repository": {"full_name": "octo/test"},
                "issue": {"number": 1, "title": "t", "body": "b",
                          "user": {"login": "a", "type": "User"}, "labels": []},
            }
            body = json.dumps(payload).encode()
            sig = "sha256=" + hmac_mod.new(secret.encode(), body,
                                           hashlib.sha256).hexdigest()
            return TestClient(am.app).post(
                "/webhooks/github", content=body,
                headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "issues",
                         "X-GitHub-Delivery": delivery_id},
            )

        yield post, enqueued
        reset_singletons()

    def test_duplicate_not_enqueued_twice(self, client):
        post, enqueued = client
        assert post("dd-1").status_code == 202
        r = post("dd-1")
        assert r.status_code == 202
        assert "duplicate" in r.json()["message"]
        assert len(enqueued) == 1

    def test_claim_recorded_before_enqueue(self, client):
        """The webhook_events row must exist (claimed) even when enqueueing
        explodes — that ordering is what makes the dedup atomic."""
        post, enqueued = client
        import workers.tasks as wt
        original = wt.run_issue.apply_async

        def boom(*a, **k):
            raise RuntimeError("broker down")

        wt.run_issue.apply_async = boom
        try:
            with pytest.raises(Exception):
                post("dd-crash")
        finally:
            wt.run_issue.apply_async = original

        from db.models import WebhookEvent
        from db.session import _get_session_factory
        with _get_session_factory()() as s:
            row = s.query(WebhookEvent).filter_by(delivery_id="dd-crash").first()
            assert row is not None
            assert row.action_taken == "received"   # claimed, never enqueued

        # A redelivery of that stuck claim must be let through, not dropped.
        r = post("dd-crash")
        assert r.status_code == 202
        assert len(enqueued) == 1

    def test_skipped_event_still_deduped(self, client):
        post, enqueued = client
        assert post("dd-skip", action="edited").status_code == 204
        r = post("dd-skip", action="edited")
        assert r.status_code == 202          # recognized as a duplicate claim
        assert len(enqueued) == 0


# ═════════════════════════════════════════════════════════════════════════════
# Retrieval: constants chunks, test de-prioritization, relevance floor
# ═════════════════════════════════════════════════════════════════════════════

class TestConstantsChunks:
    def parse(self, tmp_path, src):
        from agent import retrieval
        f = tmp_path / "mod.py"
        f.write_text(textwrap.dedent(src), encoding="utf-8")
        return retrieval.parse_file(str(f))

    def test_module_constants_are_indexed(self, tmp_path):
        chunks = self.parse(tmp_path, """\
            import os

            MAX_REVIEW_ROUNDS = int(os.getenv("MAX_REVIEW_ROUNDS", "2"))
            WORKSPACE_ROOT = "/var/agent/workspaces"

            def f():
                return MAX_REVIEW_ROUNDS
        """)
        consts = [c for c in chunks if c["kind"] == "constants"]
        assert len(consts) == 1, f"got kinds {[c['kind'] for c in chunks]}"
        assert "MAX_REVIEW_ROUNDS" in consts[0]["name"]
        assert "WORKSPACE_ROOT" in consts[0]["code"]

    def test_consecutive_constants_grouped_separated_blocks_split(self, tmp_path):
        chunks = self.parse(tmp_path, """\
            A = 1
            B = 2

            def f():
                pass

            C = 3
        """)
        consts = [c for c in chunks if c["kind"] == "constants"]
        assert len(consts) == 2
        assert "A" in consts[0]["name"] and "B" in consts[0]["name"]
        assert "C" in consts[1]["name"]

    def test_docstrings_and_calls_not_constants(self, tmp_path):
        chunks = self.parse(tmp_path, """\
            \"\"\"module docstring\"\"\"
            print("side effect")

            def f():
                pass
        """)
        assert not [c for c in chunks if c["kind"] == "constants"]

    def test_existing_chunk_kinds_unchanged(self, tmp_path):
        chunks = self.parse(tmp_path, """\
            import os

            class C:
                def m(self):
                    pass

            def f():
                pass
        """)
        kinds = {c["kind"] for c in chunks}
        assert {"import", "class", "method", "function"} <= kinds


class TestRetrieveRanking:
    def hit(self, path, dist=0.5):
        return {"id": path, "code": "x", "distance": dist,
                "metadata": {"file": path}}

    def test_tests_deprioritized_but_not_dropped(self):
        from agent.retrieval import _deprioritize_tests
        hits = [
            self.hit("/r/tests/test_loop.py", 0.1),
            self.hit("/r/agent/loop.py", 0.2),
            self.hit("/r/test_x.py", 0.3),
            self.hit("/r/agent/github.py", 0.4),
        ]
        out = _deprioritize_tests(hits, k=4)
        files = [h["metadata"]["file"] for h in out]
        assert files[:2] == ["/r/agent/loop.py", "/r/agent/github.py"]
        assert set(files[2:]) == {"/r/tests/test_loop.py", "/r/test_x.py"}

    def test_is_test_chunk_conventions(self):
        from agent.retrieval import _is_test_chunk
        assert _is_test_chunk({"file": "/r/tests/test_a.py"})
        assert _is_test_chunk({"file": "/r/pkg/foo_test.py"})
        assert not _is_test_chunk({"file": "/r/pkg/contest.py"})   # substring trap
        assert not _is_test_chunk({"file": "/r/agent/loop.py"})

    def test_max_distance_env_parsing(self, monkeypatch):
        from agent.retrieval import _max_distance_from_env
        monkeypatch.delenv("RETRIEVAL_MAX_DISTANCE", raising=False)
        assert _max_distance_from_env() is None
        monkeypatch.setenv("RETRIEVAL_MAX_DISTANCE", "1.25")
        assert _max_distance_from_env() == 1.25
        monkeypatch.setenv("RETRIEVAL_MAX_DISTANCE", "junk")
        assert _max_distance_from_env() is None


# ═════════════════════════════════════════════════════════════════════════════
# edit_file refreshes the index
# ═════════════════════════════════════════════════════════════════════════════

class TestEditReindex:
    def test_edit_triggers_index_file(self, tmp_path, monkeypatch):
        calls = []

        class StubRetrieval:
            @staticmethod
            def index_file(path, root):
                calls.append((path, root))
                return 1

        monkeypatch.setattr(loop_mod, "_load_retrieval", lambda: StubRetrieval)
        tools = default_tools(tmp_path)
        tools["edit_file"][1]({"path": "new.py", "old_string": "",
                               "new_string": "x = 1\n"})
        assert len(calls) == 1
        assert calls[0][0].endswith("new.py")

    def test_reindex_failure_never_fails_the_edit(self, tmp_path, monkeypatch):
        def explode():
            raise RuntimeError("no embedder here")

        monkeypatch.setattr(loop_mod, "_load_retrieval", explode)
        tools = default_tools(tmp_path)
        out = tools["edit_file"][1]({"path": "new.py", "old_string": "",
                                     "new_string": "x = 1\n"})
        assert "created new.py" in out
        assert (tmp_path / "new.py").read_text() == "x = 1\n"

    def test_tools_without_retrieval_never_touch_the_index(self, tmp_path, monkeypatch):
        """retrieval=False (the eval harness's --no-retrieval arm): there is no
        retrieve_context tool, and edits, created or modified, do not re-index."""
        calls = []

        class StubRetrieval:
            @staticmethod
            def index_file(path, root):
                calls.append(path)
                return 1

        monkeypatch.setattr(loop_mod, "_load_retrieval", lambda: StubRetrieval)
        tools = default_tools(tmp_path, retrieval=False)
        assert "retrieve_context" not in tools
        tools["edit_file"][1]({"path": "new.py", "old_string": "",
                               "new_string": "x = 1\n"})
        tools["edit_file"][1]({"path": "new.py", "old_string": "x = 1",
                               "new_string": "x = 2"})
        assert calls == []
        assert (tmp_path / "new.py").read_text() == "x = 2\n"


class TestCoderWithoutRetrieval:
    """ReActAgent(retrieval=False) has no semantic retrieval anywhere: not in
    its tools, and not in a system prompt that would tell it to start there.
    The default (what the pipeline builds) is unchanged."""

    def test_no_retrieval_coder(self, tmp_path):
        agent = loop_mod.ReActAgent(workspace=tmp_path, retrieval=False,
                                    provider=ScriptedProvider([]))
        assert "retrieve_context" not in agent.tools
        assert [s.name for s in agent._specs] == [
            "read_file", "edit_file", "search_code", "run_tests", "list_dir"]
        assert "retrieve_context" not in agent.system
        assert "search_code" in agent.system      # only that line was dropped

    def test_default_coder_unchanged(self, tmp_path):
        agent = loop_mod.ReActAgent(workspace=tmp_path, provider=ScriptedProvider([]))
        assert agent.system == loop_mod.DEFAULT_SYSTEM
        assert [s.name for s in agent._specs] == [
            "retrieve_context", "read_file", "edit_file", "search_code",
            "run_tests", "list_dir"]


# ═════════════════════════════════════════════════════════════════════════════
# Eval harness mechanics (offline, scripted provider)
# ═════════════════════════════════════════════════════════════════════════════

class ScriptedProvider:
    """Minimal LLMProvider: replays scripted responses, prices at $1/1k tokens."""
    name, model = "scripted", "scripted-1"

    def __init__(self, responses):
        self._r = list(responses)
        self._i = 0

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

    def count_tokens(self, **kw):
        return 10

    def cost_usd(self, usage):
        return (usage.input_tokens + usage.output_tokens) / 1000.0


U = Usage(100, 100)

GOOD_FIX = (
    "def paginate(items, page_size):\n"
    '    """Split `items` into consecutive pages of `page_size`."""\n'
    "    if page_size <= 0:\n"
    '        raise ValueError("page_size must be positive")\n'
    "    return [items[i:i + page_size]\n"
    "            for i in range(0, len(items), page_size)]\n"
)


class TestEvalHarness:
    @pytest.fixture
    def case(self):
        from eval.harness import CASES_DIR, EvalCase
        return EvalCase.load(CASES_DIR / "pagination-offbyone")

    def test_fixture_bug_is_real(self, case, tmp_path):
        """The planted bug must actually fail the hidden tests pre-fix,
        or the whole case measures nothing."""
        from eval.harness import _init_workspace, _run_hidden_tests
        ws = _init_workspace(case, tmp_path)
        code, out = _run_hidden_tests(case, ws)
        assert code != 0, "hidden tests pass on the UNfixed repo — broken fixture"

    def test_resolving_agent_scores_resolved(self, case):
        from eval.harness import run_case
        provider = ScriptedProvider([
            LLMResponse(text="", stop_reason="tool_use", usage=U, tool_calls=[
                ToolCall("t1", "read_file", {"path": "paginator.py"})]),
            LLMResponse(text="", stop_reason="tool_use", usage=U, tool_calls=[
                ToolCall("t2", "edit_file", {
                    "path": "paginator.py",
                    "old_string": "",  # replaced below
                })]),
            LLMResponse(text="Fixed.", stop_reason="end_turn", usage=U,
                        tool_calls=[]),
        ])
        # The edit replaces the whole buggy function with the fix.
        buggy = (case.repo_dir / "paginator.py").read_text(encoding="utf-8")
        start = buggy.index("def paginate")
        end = buggy.index("def page_count")
        provider._r[1].tool_calls[0].args = {
            "path": "paginator.py",
            "old_string": buggy[start:end].rstrip() + "\n",
            "new_string": GOOD_FIX,
        }
        r = run_case(case, provider=provider, use_planner=False,
                     use_reviewer=False, use_retrieval=False, max_steps=5)
        assert r.resolved, r.hidden_test_tail
        assert r.agent_status == "completed"
        assert not r.false_completion
        assert r.steps > 0 and r.cost_usd > 0

    def test_lying_agent_scores_false_completion(self, case):
        from eval.harness import run_case
        provider = ScriptedProvider([
            LLMResponse(text="All done, tests pass!", stop_reason="end_turn",
                        usage=U, tool_calls=[]),
        ])
        r = run_case(case, provider=provider, use_planner=False,
                     use_reviewer=False, use_retrieval=False, max_steps=3)
        assert not r.resolved
        assert r.agent_status == "completed"
        assert r.false_completion, \
            "an agent that claims success without fixing must be flagged"

    def test_summary_math(self):
        from eval.harness import CaseResult, summarize
        results = [
            CaseResult("a", resolved=True, agent_status="completed",
                       false_completion=False, cost_usd=0.10),
            CaseResult("b", resolved=False, agent_status="completed",
                       false_completion=True, cost_usd=0.30),
        ]
        s = summarize(results)
        assert s["resolution_rate"] == 0.5
        assert s["false_completion_rate"] == 0.5
        assert s["cost_per_resolved_usd"] == 0.4
